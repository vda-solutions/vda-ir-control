"""Serial coordinator: library import fallback and polling task."""

import asyncio
import sys
import types
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.vda_ir_control import serial_coordinator as sc
from custom_components.vda_ir_control.models import DeviceCommand, SerialDevice


# ---------- import fallback ----------

def _fake_module(name, **attrs):
    mod = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    return mod


def test_prefers_existing_serial_asyncio(monkeypatch):
    fast = _fake_module("serial_asyncio_fast")
    old = _fake_module("serial_asyncio")
    monkeypatch.setitem(sys.modules, "serial_asyncio_fast", fast)
    monkeypatch.setitem(sys.modules, "serial_asyncio", old)
    assert sc._import_serial_asyncio() is old


def test_falls_back_to_serial_asyncio_fast(monkeypatch):
    fast = _fake_module("serial_asyncio_fast")
    monkeypatch.setitem(sys.modules, "serial_asyncio", None)  # forces ImportError
    monkeypatch.setitem(sys.modules, "serial_asyncio_fast", fast)
    assert sc._import_serial_asyncio() is fast


def test_import_error_when_neither_installed(monkeypatch):
    monkeypatch.setitem(sys.modules, "serial_asyncio_fast", None)
    monkeypatch.setitem(sys.modules, "serial_asyncio", None)
    with pytest.raises(ImportError):
        sc._import_serial_asyncio()


@pytest.mark.asyncio
async def test_list_ports_import_ok_and_missing(monkeypatch):
    port = types.SimpleNamespace(
        device="/dev/ttyUSB0", name="ttyUSB0", description="d", hwid="h",
        manufacturer="m", product="p", serial_number="s", vid=1, pid=2,
    )
    list_ports = _fake_module("serial.tools.list_ports", comports=lambda: [port])
    tools = _fake_module("serial.tools", list_ports=list_ports)
    serial = _fake_module("serial", tools=tools)
    monkeypatch.setitem(sys.modules, "serial", serial)
    monkeypatch.setitem(sys.modules, "serial.tools", tools)
    monkeypatch.setitem(sys.modules, "serial.tools.list_ports", list_ports)
    ports = await sc.get_available_serial_ports()
    assert ports[0]["device"] == "/dev/ttyUSB0"

    monkeypatch.setitem(sys.modules, "serial", None)
    monkeypatch.setitem(sys.modules, "serial.tools", None)
    monkeypatch.setitem(sys.modules, "serial.tools.list_ports", None)
    assert await sc.get_available_serial_ports() == []


# ---------- polling ----------

def _coordinator(monkeypatch, commands):
    monkeypatch.setattr(
        sc.DataUpdateCoordinator,
        "__init__",
        lambda self, hass, logger, name=None, update_interval=None: setattr(self, "hass", hass),
    )
    device = SerialDevice(device_id="d1", name="Dev")
    for cmd in commands:
        device.add_command(cmd)
    return sc.SerialDeviceCoordinator(MagicMock(), device)


def _query(cid, interval):
    return DeviceCommand(command_id=cid, name=cid, payload="PWR?", is_query=True, poll_interval=interval)


@pytest.mark.asyncio
async def test_no_poll_task_when_all_poll_intervals_are_zero(monkeypatch):
    coord = _coordinator(monkeypatch, [_query("q1", 0), _query("q2", 0.0), DeviceCommand(command_id="on", name="on")])
    coord._connect_direct = AsyncMock(return_value=True)
    coord.async_send_command = AsyncMock()
    assert await coord.async_connect() is True
    assert coord._poll_task is None
    await asyncio.sleep(0.05)
    coord.async_send_command.assert_not_awaited()
    await coord.async_disconnect()


@pytest.mark.asyncio
async def test_no_poll_task_when_connect_fails(monkeypatch):
    coord = _coordinator(monkeypatch, [_query("q1", 5)])
    coord._connect_direct = AsyncMock(return_value=False)
    assert await coord.async_connect() is False
    assert coord._poll_task is None


@pytest.mark.asyncio
async def test_poll_task_fires_at_per_command_interval_and_stops_on_disconnect(monkeypatch):
    monkeypatch.setattr(sc, "MIN_POLL_INTERVAL", 0.05)
    fast, slow = _query("fast", 0.05), _query("slow", 0.2)
    coord = _coordinator(monkeypatch, [fast, slow, _query("off", 0)])

    async def connect():
        coord._connected = True
        return True

    coord._connect_direct = connect
    coord.async_send_command = AsyncMock(return_value=None)
    assert await coord.async_connect() is True
    task = coord._poll_task
    assert task is not None and not task.done()

    await asyncio.sleep(0.5)
    sent = [c.args[0].command_id for c in coord.async_send_command.await_args_list]
    assert sent.count("fast") >= 3
    assert 1 <= sent.count("slow") < sent.count("fast")
    assert "off" not in sent
    assert all(c.kwargs.get("wait_for_response") for c in coord.async_send_command.await_args_list)

    await coord.async_disconnect()
    assert task.done()
    assert coord._poll_task is None
    count = coord.async_send_command.await_count
    await asyncio.sleep(0.2)
    assert coord.async_send_command.await_count == count


@pytest.mark.asyncio
async def test_poll_minimum_interval_enforced(monkeypatch):
    monkeypatch.setattr(sc, "MIN_POLL_INTERVAL", 0.3)
    coord = _coordinator(monkeypatch, [_query("q", 0.01)])
    coord._connected = True
    coord.async_send_command = AsyncMock(return_value=None)
    coord._start_polling()
    await asyncio.sleep(0.2)
    assert coord.async_send_command.await_count == 0  # 0.01 was raised to 0.3
    await coord.async_disconnect()


@pytest.mark.asyncio
async def test_polls_never_overlap_and_errors_are_swallowed(monkeypatch):
    monkeypatch.setattr(sc, "MIN_POLL_INTERVAL", 0.02)
    coord = _coordinator(monkeypatch, [_query("a", 0.02), _query("b", 0.02)])
    coord._connected = True
    active = peak = calls = 0

    async def send(cmd, wait_for_response=False, response_timeout=2.0):
        nonlocal active, peak, calls
        active += 1
        peak = max(peak, active)
        calls += 1
        try:
            await asyncio.sleep(0.05)
            if calls % 2:
                raise ConnectionError("boom")
        finally:
            active -= 1

    coord.async_send_command = send
    coord._start_polling()
    coord._start_polling()  # idempotent: still a single task
    await asyncio.sleep(0.5)
    assert peak == 1
    assert calls >= 4  # kept going despite errors
    await coord.async_disconnect()


@pytest.mark.asyncio
async def test_poll_skips_sending_while_disconnected(monkeypatch):
    monkeypatch.setattr(sc, "MIN_POLL_INTERVAL", 0.02)
    coord = _coordinator(monkeypatch, [_query("a", 0.02)])
    coord._connected = False
    coord.async_send_command = AsyncMock()
    coord._start_polling()
    await asyncio.sleep(0.15)
    coord.async_send_command.assert_not_awaited()
    await coord.async_disconnect()


# ---------- get_available_serial_ports ----------

def test_get_available_serial_ports_runs_off_event_loop(monkeypatch):
    import threading

    seen = {}
    port = types.SimpleNamespace(
        device="/dev/ttyUSB0", name="ttyUSB0", description="USB Serial",
        hwid="USB VID:PID=1:2", manufacturer="m", product="p",
        serial_number="s", vid=1, pid=2,
    )

    def fake_comports():
        seen["thread"] = threading.get_ident()
        return [port]

    monkeypatch.setattr(
        sc, "_import_list_ports", lambda: types.SimpleNamespace(comports=fake_comports)
    )

    async def run():
        return threading.get_ident(), await sc.get_available_serial_ports()

    loop_thread, result = asyncio.run(run())
    assert seen["thread"] != loop_thread
    assert result == [{
        "device": "/dev/ttyUSB0", "name": "ttyUSB0", "description": "USB Serial",
        "hwid": "USB VID:PID=1:2", "manufacturer": "m", "product": "p",
        "serial_number": "s", "vid": 1, "pid": 2,
    }]
