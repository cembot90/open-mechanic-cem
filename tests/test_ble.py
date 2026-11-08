"""BLE transport tests with a fake `bleak` module that behaves like an ELM327 BLE adapter.

The fake adapter answers with the same ELM327 text protocol as the TCP emulator,
so python-obd's real handshake runs over ble:// end to end.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import types
from io import StringIO
from types import SimpleNamespace
from typing import Any

import pytest
import serial
from rich.console import Console

from open_mechanic import ble, scan_cli, tools
from open_mechanic.connection import OBDConnection, normalize_port
from open_mechanic.dtc import DTCReader
from open_mechanic.sensors import discover_sensors, read_all
from open_mechanic.serial_handlers import protocol_ble
from tests.elm327_tcp_fake import respond

FFF0 = ble.PREFERRED_SERVICE


def _char(uuid: str, *props: str) -> SimpleNamespace:
    return SimpleNamespace(uuid=uuid, properties=list(props), max_write_without_response_size=20)


def _services(preferred: bool = True) -> list[SimpleNamespace]:
    other = SimpleNamespace(
        uuid="0000180a-0000-1000-8000-00805f9b34fb",
        characteristics=[_char("2a29", "read"), _char("x1", "notify"), _char("x2", "write")],
    )
    obd = SimpleNamespace(
        uuid=FFF0 if preferred else "custom",
        characteristics=[_char("fff1", "notify"), _char("fff2", "write-without-response")],
    )
    return [other, obd]


def make_fake_bleak(
    devices: list[SimpleNamespace], services: list[SimpleNamespace] | None = None
) -> types.ModuleType:
    module = types.ModuleType("bleak")
    log: dict[str, Any] = {"writes": [], "connected": [], "disconnected": 0}

    class BleakScanner:
        @staticmethod
        async def find_device_by_filter(filterfunc: Any, timeout: float = 10.0) -> Any:
            for device in devices:
                if filterfunc(device, SimpleNamespace(local_name=None)):
                    return device
            return None

        @staticmethod
        async def discover(timeout: float = 5.0) -> list[SimpleNamespace]:
            return devices

    class BleakClient:
        def __init__(self, device: Any) -> None:
            self.device = device
            self.services = services if services is not None else _services()
            self._callback: Any = None
            self._pending = b""

        async def connect(self) -> None:
            log["connected"].append(self.device)

        async def start_notify(self, char: Any, callback: Any) -> None:
            self._callback = callback

        async def stop_notify(self, char: Any) -> None:
            self._callback = None

        async def disconnect(self) -> None:
            log["disconnected"] += 1

        async def write_gatt_char(
            self, char: Any, data: bytes, response: bool | None = None
        ) -> None:
            log["writes"].append((char.uuid, bytes(data), response))
            self._pending += bytes(data)
            while b"\r" in self._pending:
                raw, self._pending = self._pending.split(b"\r", 1)
                command = raw.decode(errors="ignore").strip()
                reply = (
                    b"?\r\r>"
                    if not command or "\x7f" in command
                    else ("\r".join(respond(command)) + "\r\r>").encode()
                )
                # notifications arrive in small BLE-sized chunks
                for start in range(0, len(reply), 20):
                    self._callback(char, bytearray(reply[start : start + 20]))

    module.BleakScanner = BleakScanner  # type: ignore[attr-defined]
    module.BleakClient = BleakClient  # type: ignore[attr-defined]
    module.log = log  # type: ignore[attr-defined]
    return module


@pytest.fixture
def fake_bleak(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    logging.getLogger("obd").setLevel(logging.CRITICAL)
    module = make_fake_bleak([SimpleNamespace(name="OBDLink CX", address="AA:BB:CC:DD:EE:FF")])
    monkeypatch.setitem(sys.modules, "bleak", module)
    return module


def test_helpers() -> None:
    assert ble.looks_like_address("AA:BB:CC:DD:EE:FF")
    assert ble.looks_like_address("12345678-1234-1234-1234-123456789ABC")
    assert not ble.looks_like_address("OBDLink CX")
    assert ble.name_matches("OBDLink CX", "")
    assert ble.name_matches("OBDLink CX", "cx")
    assert not ble.name_matches("Kopfhörer", "")
    assert not ble.name_matches(None, "")
    assert normalize_port("ble") == "ble://"
    notify, write = ble.choose_characteristics(_services())
    assert (notify.uuid, write.uuid) == ("fff1", "fff2")
    notify, _ = ble.choose_characteristics(_services(preferred=False))
    assert notify.uuid == "x1"
    with pytest.raises(ble.BLEError, match="notify"):
        ble.choose_characteristics(
            [SimpleNamespace(uuid="a", characteristics=[_char("r", "read")])]
        )


def test_missing_bleak_gives_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "bleak", None)
    with pytest.raises(ble.BLEError, match="bleak"):
        ble.BLELink("x")


def test_obd_over_ble_end_to_end(
    fake_bleak: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OBD_PORT", raising=False)
    connection = OBDConnection(port="ble", max_retries=1, timeout=5)
    assert connection.get_port() == "ble://"
    assert connection.connect() is True
    raw = connection.get_connection()
    assert raw is not None and "15765-4" in raw.protocol_name()
    readings = read_all(raw, discover_sensors(raw))
    assert readings["RPM"].value == 2500.0
    assert readings["DPF_BANK1_DELTA"].value == 20.5
    assert [d.code for d in DTCReader(connection).get_dtcs()] == ["P2002"]
    connection.disconnect()

    log = fake_bleak.log  # type: ignore[attr-defined]
    assert log["disconnected"] == 1
    # writes go to the write characteristic, without response, in <= 20 byte chunks
    assert all(
        uuid == "fff2" and len(chunk) <= 20 and resp is False for uuid, chunk, resp in log["writes"]
    )


def test_ble_by_name_and_address(fake_bleak: types.ModuleType) -> None:
    link = ble.BLELink("cx", scan_timeout=1)
    link.open()
    assert link.device_name == "OBDLink CX"
    assert link.write(b"ATZ\r") == 4
    assert link.read(3, timeout=1) == b"ELM"
    assert link.in_waiting > 0
    link.reset_input()
    assert link.in_waiting == 0
    assert link.read(5, timeout=0.05) == b""
    link.close()

    by_address = ble.BLELink("AA:BB:CC:DD:EE:FF")
    by_address.open()
    assert by_address.device_name == "AA:BB:CC:DD:EE:FF"
    by_address.close()


def test_ble_device_not_found(
    fake_bleak: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = ble.BLELink("Gibtsnicht", scan_timeout=0.1)
    with pytest.raises(ble.BLEError, match="Gibtsnicht"):
        link.open()

    monkeypatch.setitem(
        sys.modules, "bleak", make_fake_bleak([SimpleNamespace(name="Uhr", address="1")])
    )
    with pytest.raises(ble.BLEError, match="OBD-Adapter"):
        ble.BLELink("").open()


def test_serial_handler(fake_bleak: types.ModuleType) -> None:
    port = serial.serial_for_url("ble://OBDLink%20CX", timeout=1)
    assert port.is_open
    with pytest.raises(serial.SerialException, match="already open"):
        port.open()
    assert port.write(b"ATRV\r") == 5
    assert port.read(5) == b"14.2V"
    assert port.in_waiting > 0
    port.reset_input_buffer()
    port.reset_output_buffer()
    port.flush()
    port.baudrate = 38400  # ignored over BLE
    port.close()
    assert not port.is_open
    port.close()  # closing twice is harmless
    with pytest.raises(serial.PortNotOpenError):
        port.read(1)

    with pytest.raises(serial.SerialException, match="nicht gefunden|Kein BLE"):
        serial.serial_for_url("ble://Fremd", timeout=1)

    unopened = protocol_ble.Serial()
    with pytest.raises(serial.SerialException, match="configured"):
        unopened.open()
    with pytest.raises(serial.SerialException, match="expected ble"):
        unopened.from_url("socket://x:1")


def test_discover_devices_and_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    module = make_fake_bleak(
        [
            SimpleNamespace(name="Kopfhörer", address="11"),
            SimpleNamespace(name="OBDLink CX", address="22"),
            SimpleNamespace(name=None, address="33"),
        ]
    )
    monkeypatch.setitem(sys.modules, "bleak", module)
    assert ble.discover_devices(0.1)[0] == ("OBDLink CX", "22", True)

    buffer = StringIO()
    console = Console(file=buffer, width=200)
    assert scan_cli.run_ble_scan(argparse.Namespace(timeout=0.1), console) == 0
    assert "wahrscheinlich" in buffer.getvalue() and "ble://NAME" in buffer.getvalue()

    monkeypatch.setitem(sys.modules, "bleak", make_fake_bleak([]))
    buffer = StringIO()
    assert scan_cli.run_ble_scan(argparse.Namespace(timeout=0.1), Console(file=buffer)) == 0
    assert "Keine BLE-Geräte" in buffer.getvalue()

    monkeypatch.setitem(sys.modules, "bleak", None)
    buffer = StringIO()
    assert scan_cli.run_ble_scan(argparse.Namespace(timeout=0.1), Console(file=buffer)) == 1


def test_tools_main_dispatches_ble_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tools, "ensure_local_dirs", lambda: None)
    monkeypatch.setattr(tools, "run_ble_scan", lambda args, console: 4)
    assert tools.main(["ble-scan"]) == 4


def test_open_failure_stops_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    services = [SimpleNamespace(uuid="a", characteristics=[_char("r", "read")])]
    module = make_fake_bleak([SimpleNamespace(name="OBD II", address="1")], services=services)
    monkeypatch.setitem(sys.modules, "bleak", module)
    link = ble.BLELink("")
    with pytest.raises(ble.BLEError):
        link.open()
    assert not link._loop.is_running()
    asyncio.set_event_loop(None)
