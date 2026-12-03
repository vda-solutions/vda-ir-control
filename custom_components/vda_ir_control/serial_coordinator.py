"""Coordinator for bidirectional serial device communication."""

import asyncio
import logging
import re
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import DOMAIN
from .device_types import CommandFormat, LineEnding
from .models import (
    SerialDevice,
    SerialConfig,
    DeviceCommand,
    DeviceState,
    ResponsePattern,
)

_LOGGER = logging.getLogger(__name__)

def _import_serial_asyncio():
    """Import the asyncio serial library.

    Keeps using pyserial-asyncio where it is installed (the library this
    integration has always run on) and falls back to pyserial-asyncio-fast,
    which newer Home Assistant versions ship instead and which the manifest
    declares. Both expose the same ``open_serial_connection`` API. Raises
    ImportError if neither is installed.
    """
    try:
        import serial_asyncio
    except ImportError:
        import serial_asyncio_fast as serial_asyncio
    return serial_asyncio


def _import_list_ports():
    """Import pyserial's ``serial.tools.list_ports`` (raises ImportError)."""
    from serial.tools import list_ports

    return list_ports


# Minimum interval between polls of a single command (seconds)
MIN_POLL_INTERVAL = 2.0

# Line ending mappings
LINE_ENDINGS = {
    LineEnding.NONE: b"",
    LineEnding.CR: b"\r",
    LineEnding.LF: b"\n",
    LineEnding.CRLF: b"\r\n",
    LineEnding.EXCLAMATION: b"!",
}


class SerialDeviceCoordinator(DataUpdateCoordinator[DeviceState]):
    """Coordinator for bidirectional serial device communication.

    Supports two modes:
    1. Direct serial - Using pyserial-asyncio to communicate with local serial ports
    2. ESP32 Bridge - Using HTTP API to send/receive serial data via ESP32 board
    """

    def __init__(
        self,
        hass: HomeAssistant,
        device: SerialDevice,
    ) -> None:
        """Initialize the serial device coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=f"VDA Serial Device {device.name}",
            update_interval=timedelta(seconds=30),
        )
        self._device = device
        self._config = device.serial_config
        self._device_state = DeviceState()
        self._is_bridge_mode = bool(device.bridge_board_id)

        # Direct serial connection
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._listen_task: Optional[asyncio.Task] = None
        self._reconnect_task: Optional[asyncio.Task] = None
        self._poll_task: Optional[asyncio.Task] = None

        # State change listeners (for entities)
        self._state_listeners: List[Callable[[str, Any], None]] = []

        # Connection state
        self._connected = False
        self._connecting = False
        self._shutdown = False

        # Pending response future for synchronous command/response
        self._pending_response: Optional[asyncio.Future] = None

    @property
    def device(self) -> SerialDevice:
        """Return the device configuration."""
        return self._device

    @property
    def device_state(self) -> DeviceState:
        """Return current device state."""
        return self._device_state

    @property
    def is_connected(self) -> bool:
        """Return connection status."""
        return self._connected

    @property
    def is_bridge_mode(self) -> bool:
        """Return True if using ESP32 bridge mode."""
        return self._is_bridge_mode

    def add_state_listener(self, callback_fn: Callable[[str, Any], None]) -> Callable[[], None]:
        """Add a listener for state changes. Returns function to remove listener."""
        self._state_listeners.append(callback_fn)
        return lambda: self._state_listeners.remove(callback_fn)

    async def async_connect(self) -> bool:
        """Establish connection to the device."""
        if self._connecting or self._connected:
            return self._connected

        self._connecting = True
        self._shutdown = False

        try:
            if self._is_bridge_mode:
                connected = await self._connect_bridge()
            else:
                connected = await self._connect_direct()
            if connected:
                self._start_polling()
            return connected
        finally:
            self._connecting = False

    async def _connect_direct(self) -> bool:
        """Establish direct serial connection using pyserial-asyncio."""
        try:
            serial_asyncio = _import_serial_asyncio()

            _LOGGER.info(
                "Opening serial port %s at %d baud",
                self._config.port,
                self._config.baud_rate,
            )

            # Map parity string to serial constant
            parity_map = {"N": "N", "E": "E", "O": "O", "M": "M", "S": "S"}
            parity = parity_map.get(self._config.parity, "N")

            self._reader, self._writer = await serial_asyncio.open_serial_connection(
                url=self._config.port,
                baudrate=self._config.baud_rate,
                bytesize=self._config.data_bits,
                parity=parity,
                stopbits=self._config.stop_bits,
            )

            self._connected = True
            self._device_state.connected = True
            self._device_state.last_updated = datetime.now()

            # Start background listener for responses
            self._listen_task = asyncio.create_task(self._listen_serial())

            _LOGGER.info("Opened serial port %s", self._config.port)
            self._notify_state_change("connected", True)
            return True

        except ImportError:
            _LOGGER.error(
                "pyserial-asyncio-fast not installed. Install with: pip install pyserial-asyncio-fast"
            )
            return False
        except Exception as err:
            _LOGGER.error("Failed to open serial port %s: %s", self._config.port, err)
            return False

    async def _connect_bridge(self) -> bool:
        """Verify ESP32 bridge is available."""
        try:
            # Get the board coordinator to find the base URL
            board_coordinator = self._get_board_coordinator()
            if not board_coordinator:
                _LOGGER.error("ESP32 board %s not found", self._device.bridge_board_id)
                return False

            # Test connection by configuring the serial port on ESP32
            session = async_get_clientsession(self.hass)
            config_data = {
                "uart": self._config.uart_number,
                "baud": self._config.baud_rate,
                "rx_pin": self._config.rx_pin,
                "tx_pin": self._config.tx_pin,
            }

            async with session.post(
                f"{board_coordinator.base_url}/serial/config",
                json=config_data,
                timeout=5,
            ) as resp:
                if resp.status == 200:
                    self._connected = True
                    self._device_state.connected = True
                    self._device_state.last_updated = datetime.now()
                    _LOGGER.info(
                        "Connected to serial device via ESP32 bridge %s",
                        self._device.bridge_board_id,
                    )
                    self._notify_state_change("connected", True)
                    return True
                else:
                    _LOGGER.error(
                        "Failed to configure ESP32 serial: %s",
                        await resp.text(),
                    )
                    return False

        except Exception as err:
            _LOGGER.error("Failed to connect via ESP32 bridge: %s", err)
            return False

    def _get_board_coordinator(self):
        """Get the board coordinator for bridge mode."""
        for entry_id, coord in self.hass.data.get(DOMAIN, {}).items():
            if entry_id in ("storage", "network_coordinators", "serial_coordinators"):
                continue
            if hasattr(coord, "board_id") and coord.board_id == self._device.bridge_board_id:
                return coord
        return None

    async def async_disconnect(self) -> None:
        """Disconnect from the device."""
        self._shutdown = True

        # Cancel polling task
        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
        self._poll_task = None

        # Cancel listener task
        if self._listen_task and not self._listen_task.done():
            self._listen_task.cancel()
            try:
                await self._listen_task
            except asyncio.CancelledError:
                pass
            self._listen_task = None

        # Cancel reconnect task
        if self._reconnect_task and not self._reconnect_task.done():
            self._reconnect_task.cancel()
            try:
                await self._reconnect_task
            except asyncio.CancelledError:
                pass
            self._reconnect_task = None

        # Close serial connection
        if self._writer:
            try:
                self._writer.close()
                await asyncio.wait_for(self._writer.wait_closed(), timeout=2.0)
            except Exception:
                pass
            self._writer = None
            self._reader = None

        self._connected = False
        self._device_state.connected = False
        self._device_state.last_updated = datetime.now()
        self._notify_state_change("connected", False)
        _LOGGER.info("Disconnected from %s", self._device.name)

    async def _listen_serial(self) -> None:
        """Background task to listen for serial responses (direct mode only)."""
        _LOGGER.debug("Starting serial listener for %s", self._device.name)
        buffer = b""

        while not self._shutdown and self._reader:
            try:
                # Read available data (don't wait for newline - some devices use other terminators)
                data = await asyncio.wait_for(
                    self._reader.read(1024),
                    timeout=60.0,
                )

                if data:
                    buffer += data
                    # Check for complete responses (newline, CR, or ! terminated)
                    while b"\n" in buffer or b"\r" in buffer or b"!" in buffer:
                        # Find the first terminator
                        end_idx = -1
                        for term in [b"\n", b"\r", b"!"]:
                            idx = buffer.find(term)
                            if idx >= 0 and (end_idx < 0 or idx < end_idx):
                                end_idx = idx

                        if end_idx >= 0:
                            # Extract complete response (include terminator)
                            response = buffer[:end_idx + 1]
                            buffer = buffer[end_idx + 1:]
                            # Skip empty responses (just terminators)
                            if response.strip():
                                await self._handle_received_data(response)
                        else:
                            break

            except asyncio.TimeoutError:
                # No data received, flush any partial buffer
                if buffer.strip():
                    await self._handle_received_data(buffer)
                    buffer = b""
                continue
            except asyncio.CancelledError:
                _LOGGER.debug("Serial listener cancelled for %s", self._device.name)
                return
            except Exception as err:
                _LOGGER.error("Error reading from %s: %s", self._device.name, err)
                break

        # Connection lost, attempt reconnect if not shutting down
        if not self._shutdown:
            self._connected = False
            self._device_state.connected = False
            self._notify_state_change("connected", False)
            await self._schedule_reconnect()

    async def _handle_received_data(self, data: bytes) -> None:
        """Handle received data from device."""
        try:
            # Decode the data
            text = data.decode("utf-8", errors="replace").strip()
            if not text:
                return

            _LOGGER.debug("Received from %s: %s", self._device.name, text)

            # Store last response
            self._device_state.last_response = text
            self._device_state.last_updated = datetime.now()

            # If waiting for synchronous response, fulfill it
            if self._pending_response and not self._pending_response.done():
                self._pending_response.set_result(text)

            # Parse response against patterns
            await self._parse_response(text)

            # Trigger coordinator update
            self.async_set_updated_data(self._device_state)

        except Exception as err:
            _LOGGER.error("Error handling data from %s: %s", self._device.name, err)

    async def _parse_response(self, response: str) -> None:
        """Parse device response against registered patterns."""
        # Check global patterns first
        for pattern in self._device.global_response_patterns:
            self._match_pattern(pattern, response)

        # Check command-specific patterns
        for command in self._device.commands.values():
            for pattern in command.response_patterns:
                self._match_pattern(pattern, response)

    def _match_pattern(self, pattern: ResponsePattern, response: str) -> bool:
        """Match a response against a pattern and update state."""
        if not pattern.pattern:
            return False

        try:
            match = re.search(pattern.pattern, response, re.IGNORECASE)
            if match:
                value = match.group(pattern.value_group)

                # Apply value mapping if present
                if pattern.value_map:
                    value = pattern.value_map.get(value, value)

                # Update device state
                self._device_state.update(pattern.state_key, value)

                _LOGGER.debug(
                    "Pattern matched: %s = %s (from %s)",
                    pattern.state_key,
                    value,
                    response,
                )

                # Notify listeners
                self._notify_state_change(pattern.state_key, value)
                return True

        except re.error as err:
            _LOGGER.error("Invalid regex pattern '%s': %s", pattern.pattern, err)
        except IndexError:
            _LOGGER.error(
                "Pattern '%s' matched but group %d not found",
                pattern.pattern,
                pattern.value_group,
            )

        return False

    async def _schedule_reconnect(self) -> None:
        """Schedule a reconnection attempt."""
        if self._shutdown or self._reconnect_task:
            return

        async def reconnect():
            reconnect_interval = getattr(self._config, 'reconnect_interval', 30)
            while not self._shutdown and not self._connected:
                _LOGGER.info(
                    "Attempting to reconnect to %s in %d seconds",
                    self._device.name,
                    reconnect_interval,
                )
                await asyncio.sleep(reconnect_interval)

                if not self._shutdown:
                    if await self.async_connect():
                        _LOGGER.info("Reconnected to %s", self._device.name)
                        break

        self._reconnect_task = asyncio.create_task(reconnect())

    def _notify_state_change(self, key: str, value: Any) -> None:
        """Notify all listeners of a state change."""
        for listener in self._state_listeners:
            try:
                listener(key, value)
            except Exception as err:
                _LOGGER.error("Error in state listener: %s", err)

    async def async_send_command(
        self,
        command: DeviceCommand,
        wait_for_response: bool = False,
        response_timeout: float = 2.0,
    ) -> Optional[str]:
        """Send a command to the device."""
        if not self._connected:
            if not await self.async_connect():
                raise ConnectionError(f"Cannot connect to {self._device.name}")

        # Build the payload
        payload = self._build_payload(command)

        _LOGGER.debug("Sending to %s: %s", self._device.name, payload)

        try:
            if self._is_bridge_mode:
                return await self._send_bridge(payload, wait_for_response, response_timeout)
            else:
                return await self._send_direct(payload, wait_for_response, response_timeout)
        except Exception as err:
            _LOGGER.error("Error sending command to %s: %s", self._device.name, err)
            raise

    def _build_payload(self, command: DeviceCommand) -> bytes:
        """Build the payload bytes from a command."""
        if command.format == CommandFormat.HEX:
            # Convert hex string to bytes
            payload = bytes.fromhex(command.payload.replace(" ", ""))
        else:
            # Text command
            payload = command.payload.encode("utf-8")

        # Add line ending
        line_ending = LINE_ENDINGS.get(command.line_ending, b"")
        return payload + line_ending

    async def _send_direct(
        self,
        payload: bytes,
        wait_for_response: bool,
        timeout: float,
    ) -> Optional[str]:
        """Send command via direct serial connection."""
        if not self._writer:
            raise ConnectionError("Serial connection not established")

        # Set up response future if waiting
        if wait_for_response:
            self._pending_response = asyncio.Future()

        try:
            self._writer.write(payload)
            await self._writer.drain()

            if wait_for_response and self._pending_response:
                try:
                    return await asyncio.wait_for(self._pending_response, timeout)
                except asyncio.TimeoutError:
                    _LOGGER.warning("Timeout waiting for response from %s", self._device.name)
                    return None

            return None

        finally:
            self._pending_response = None

    async def _send_bridge(
        self,
        payload: bytes,
        wait_for_response: bool,
        timeout: float,
    ) -> Optional[str]:
        """Send command via ESP32 bridge."""
        board_coordinator = self._get_board_coordinator()
        if not board_coordinator:
            raise ConnectionError(f"ESP32 board {self._device.bridge_board_id} not found")

        session = async_get_clientsession(self.hass)

        # Convert payload to hex for transmission
        hex_data = payload.hex()

        try:
            async with session.post(
                f"{board_coordinator.base_url}/serial/send",
                json={
                    "data": hex_data,
                    "format": "hex",
                    "timeout": int(timeout * 1000) if wait_for_response else 0,
                },
                timeout=timeout + 2,
            ) as resp:
                if resp.status == 200:
                    result = await resp.json()
                    response = result.get("response", "")

                    # Parse response if present
                    if response:
                        await self._handle_received_data(response.encode())

                    return response if wait_for_response else None
                else:
                    error = await resp.text()
                    raise ConnectionError(f"Bridge send failed: {error}")

        except asyncio.TimeoutError:
            _LOGGER.warning("Timeout sending via bridge to %s", self._device.name)
            return None

    async def async_send_raw(
        self,
        payload: str,
        format_type: str = "text",
        line_ending: str = "none",
        wait_for_response: bool = False,
        response_timeout: float = 2.0,
    ) -> Optional[str]:
        """Send a raw command string to the device."""
        # Create a temporary command
        cmd = DeviceCommand(
            command_id="_raw",
            name="Raw Command",
            format=CommandFormat(format_type),
            payload=payload,
            line_ending=LineEnding(line_ending),
        )
        return await self.async_send_command(cmd, wait_for_response, response_timeout)

    async def async_query_state(self) -> None:
        """Send all query commands to refresh device state."""
        for command in self._device.get_query_commands():
            try:
                await self.async_send_command(command, wait_for_response=True)
            except Exception as err:
                _LOGGER.error(
                    "Error sending query command %s: %s",
                    command.command_id,
                    err,
                )

    def _pollable_commands(self) -> List[DeviceCommand]:
        """Query commands that are configured for automatic polling."""
        return [
            cmd for cmd in self._device.get_query_commands()
            if cmd.poll_interval and cmd.poll_interval > 0
        ]

    def _start_polling(self) -> None:
        """Start the background poll task if any command asks for polling.

        Completely inert (no task, no traffic) when no query command has
        poll_interval > 0.
        """
        if self._poll_task and not self._poll_task.done():
            return
        if not self._pollable_commands():
            return
        self._poll_task = asyncio.create_task(self._poll_loop())

    async def _poll_loop(self) -> None:
        """Send each pollable query command at its own interval.

        A single sequential task, so polls never overlap with each other.
        Skips polling while disconnected (the reconnect logic owns that) and
        never lets an error end the loop.
        """
        commands = self._pollable_commands()
        intervals = {
            cmd.command_id: max(MIN_POLL_INTERVAL, float(cmd.poll_interval))
            for cmd in commands
        }
        loop = asyncio.get_running_loop()
        now = loop.time()
        next_due = {cmd.command_id: now + intervals[cmd.command_id] for cmd in commands}

        _LOGGER.debug("Starting serial polling for %s", self._device.name)
        try:
            while not self._shutdown:
                now = loop.time()
                wait = min(next_due.values()) - now
                if wait > 0:
                    await asyncio.sleep(wait)
                    now = loop.time()

                for cmd in commands:
                    if next_due[cmd.command_id] > now:
                        continue
                    try:
                        if self._connected:
                            await self.async_send_command(cmd, wait_for_response=True)
                    except asyncio.CancelledError:
                        raise
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.warning("Error polling %s: %s", cmd.command_id, err)
                    # Schedule from completion so a slow command cannot cause
                    # back-to-back polls.
                    next_due[cmd.command_id] = loop.time() + intervals[cmd.command_id]
        except asyncio.CancelledError:
            _LOGGER.debug("Serial polling cancelled for %s", self._device.name)
            raise

    async def _async_update_data(self) -> DeviceState:
        """Return current state (polling is driven by the background poll task)."""
        return self._device_state


async def get_available_serial_ports() -> List[Dict[str, Any]]:
    """Get list of available serial ports on the system."""
    def _enumerate() -> List[Dict[str, Any]]:
        list_ports = _import_list_ports()

        ports = []
        for port in list_ports.comports():
            ports.append({
                "device": port.device,
                "name": port.name,
                "description": port.description,
                "hwid": port.hwid,
                "manufacturer": port.manufacturer,
                "product": port.product,
                "serial_number": port.serial_number,
                "vid": port.vid,
                "pid": port.pid,
            })
        return ports

    try:
        # comports() does blocking glob/open on /dev and /sys: run off the loop
        return await asyncio.get_running_loop().run_in_executor(None, _enumerate)
    except ImportError:
        _LOGGER.warning("pyserial not installed, cannot enumerate ports")
        return []
    except Exception as err:
        _LOGGER.error("Error enumerating serial ports: %s", err)
        return []


def get_serial_coordinator(
    hass: HomeAssistant,
    device_id: str,
) -> Optional[SerialDeviceCoordinator]:
    """Get the coordinator for a serial device."""
    coordinators = hass.data.get(DOMAIN, {}).get("serial_coordinators", {})
    return coordinators.get(device_id)


async def async_setup_serial_coordinator(
    hass: HomeAssistant,
    device: SerialDevice,
) -> SerialDeviceCoordinator:
    """Set up a serial device coordinator."""
    coordinator = SerialDeviceCoordinator(hass, device)

    # Store in hass.data
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN].setdefault("serial_coordinators", {})
    hass.data[DOMAIN]["serial_coordinators"][device.device_id] = coordinator

    # Connect to device
    await coordinator.async_connect()

    return coordinator


async def async_reload_serial_coordinator(
    hass: HomeAssistant,
    device_id: str,
) -> Optional[SerialDeviceCoordinator]:
    """Rebuild a serial coordinator so stored config changes take effect.

    A coordinator caches its SerialDevice -- commands, response patterns and
    serial settings -- from the moment it is created, and every other path that
    would build one is guarded by ``coordinator is None``. Without this, editing
    a serial device or its commands has no effect until Home Assistant restarts.

    Never raises: a failure to reconnect must not fail the write that triggered
    it. Returns the new coordinator, or None if the device is gone or offline.
    """
    from .storage import get_storage

    await async_remove_serial_coordinator(hass, device_id)

    device = await get_storage(hass).async_get_serial_device(device_id)
    if device is None:
        _LOGGER.debug("No stored serial device %s to reload", device_id)
        return None

    try:
        coordinator = await async_setup_serial_coordinator(hass, device)
        _LOGGER.info("Reloaded serial coordinator for %s", device_id)
        return coordinator
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Failed to reconnect serial device %s: %s", device_id, err)
        return None


async def async_remove_serial_coordinator(
    hass: HomeAssistant,
    device_id: str,
) -> None:
    """Remove and disconnect a serial device coordinator."""
    coordinators = hass.data.get(DOMAIN, {}).get("serial_coordinators", {})
    coordinator = coordinators.pop(device_id, None)

    if coordinator:
        await coordinator.async_disconnect()
