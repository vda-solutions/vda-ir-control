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
