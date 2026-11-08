from __future__ import annotations

from types import SimpleNamespace

import pytest

from open_mechanic import connection
from open_mechanic.connection import ConnectionStatus, OBDConnection, get_default_port, scan_ports


def test_default_ports_by_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connection.platform, "system", lambda: "Linux")
    assert get_default_port() == "/dev/ttyUSB0"

    monkeypatch.setattr(connection.platform, "system", lambda: "Windows")
    assert get_default_port() == "COM3"

    monkeypatch.setattr(connection.platform, "system", lambda: "OtherOS")
    assert get_default_port() == "/dev/ttyUSB0"


def test_default_port_uses_first_macos_usbserial(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connection.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(
        connection.glob,
        "glob",
        lambda pattern: ["/dev/cu.usbserial-A"] if pattern.startswith("/dev/cu") else [],
    )

    assert get_default_port() == "/dev/cu.usbserial-A"


def test_default_port_uses_macos_tty_fallbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connection.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(
        connection.glob,
        "glob",
        lambda pattern: ["/dev/tty.usbserial-B"] if pattern.startswith("/dev/tty") else [],
    )

    assert get_default_port() == "/dev/tty.usbserial-B"

    monkeypatch.setattr(connection.glob, "glob", lambda pattern: [])
    assert get_default_port() == "/dev/cu.usbserial-0"


def test_scan_ports_by_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connection.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        connection.glob,
        "glob",
        lambda pattern: ["/dev/ttyUSB1"] if pattern == "/dev/ttyUSB*" else ["/dev/ttyACM0"],
    )
    assert scan_ports() == ["/dev/ttyACM0", "/dev/ttyUSB1"]

    monkeypatch.setattr(connection.platform, "system", lambda: "Windows")
    monkeypatch.setattr(
        connection.list_ports,
        "comports",
        lambda: [SimpleNamespace(device="COM4"), SimpleNamespace(device="COM3")],
    )
    assert scan_ports() == ["COM3", "COM4"]

    monkeypatch.setattr(connection.platform, "system", lambda: "OtherOS")
    assert scan_ports() == []


def test_connection_uses_env_port_and_protocol(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OBD_PORT", "/dev/test")
    monkeypatch.setenv("OBD_PROTOCOL", "6")
    monkeypatch.setattr(connection, "scan_ports", lambda: [])

    obd_connection = OBDConnection()

    assert obd_connection.get_port() == "/dev/test"


def test_connect_success_and_disconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeOBD:
        closed = False

        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

        def is_connected(self) -> bool:
            return True

        def protocol_name(self) -> str:
            return "CAN"

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(connection.obd, "OBD", FakeOBD)
    obd_connection = OBDConnection(port="/dev/test", max_retries=1)

    assert obd_connection.connect() is True
    assert obd_connection.is_connected() is True
    assert obd_connection.get_status() is ConnectionStatus.CONNECTED

    raw_connection = obd_connection.get_connection()
    obd_connection.disconnect()

    assert raw_connection is not None
    assert raw_connection.closed is True
    assert obd_connection.get_status() is ConnectionStatus.DISCONNECTED


def test_connect_failure_sets_failed_status(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeOBD:
        def __init__(self, **kwargs: object) -> None:
            pass

        def is_connected(self) -> bool:
            return False

    monkeypatch.setattr(connection.obd, "OBD", FakeOBD)
    obd_connection = OBDConnection(port="/dev/test", max_retries=1)

    assert obd_connection.connect() is False
    assert obd_connection.get_status() is ConnectionStatus.FAILED


def test_connect_uses_progressive_retry_delays(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeOBD:
        def __init__(self, **kwargs: object) -> None:
            pass

        def is_connected(self) -> bool:
            return False

    delays: list[float] = []
    monkeypatch.setattr(connection.obd, "OBD", FakeOBD)
    monkeypatch.setattr(connection.time, "sleep", delays.append)

    assert OBDConnection(port="/dev/test", max_retries=4).connect() is False
    assert delays == [0.5, 1.0, 2.0]


def test_connect_retries_after_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    class FakeOBD:
        def __init__(self, **kwargs: object) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("busy")

        def is_connected(self) -> bool:
            return True

        def protocol_name(self) -> str:
            return "CAN"

    monkeypatch.setattr(connection.obd, "OBD", FakeOBD)
    monkeypatch.setattr(connection.time, "sleep", lambda seconds: None)
    obd_connection = OBDConnection(port="/dev/test", max_retries=2)

    assert obd_connection.connect() is True
    assert attempts == 2


def test_connection_context_manager_disconnects(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeOBD:
        closed = False

        def __init__(self, **kwargs: object) -> None:
            pass

        def is_connected(self) -> bool:
            return True

        def protocol_name(self) -> str:
            return "CAN"

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(connection.obd, "OBD", FakeOBD)

    with OBDConnection(port="/dev/test", max_retries=1) as obd_connection:
        raw_connection = obd_connection.get_connection()

    assert raw_connection is not None
    assert raw_connection.closed is True


def test_scan_ports_macos_includes_common_usb_adapter_drivers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(connection.platform, "system", lambda: "Darwin")
    devices = {
        "/dev/cu.usbserial-*": ["/dev/cu.usbserial-A50285BI"],
        "/dev/tty.usbserial-*": [],
        "/dev/cu.wchusbserial*": ["/dev/cu.wchusbserial1410"],
        "/dev/cu.SLAB_USBtoUART*": ["/dev/cu.SLAB_USBtoUART"],
        "/dev/cu.usbmodem*": ["/dev/cu.usbmodem101"],
        "/dev/cu.OBD*": ["/dev/cu.OBDLinkMXPlus"],
    }
    monkeypatch.setattr(connection.glob, "glob", lambda pattern: devices[pattern])

    assert scan_ports() == [
        "/dev/cu.OBDLinkMXPlus",
        "/dev/cu.SLAB_USBtoUART",
        "/dev/cu.usbmodem101",
        "/dev/cu.usbserial-A50285BI",
        "/dev/cu.wchusbserial1410",
    ]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("192.168.0.10:35000", "socket://192.168.0.10:35000"),
        (" 192.168.4.1:35000 ", "socket://192.168.4.1:35000"),
        ("socket://192.168.0.10:35000", "socket://192.168.0.10:35000"),
        ("/dev/cu.usbserial-A", "/dev/cu.usbserial-A"),
        ("COM3", "COM3"),
    ],
)
def test_normalize_port(raw: str, expected: str) -> None:
    assert connection.normalize_port(raw) == expected


def test_is_network_port() -> None:
    assert connection.is_network_port("socket://192.168.0.10:35000") is True
    assert connection.is_network_port("RFC2217://host:2217") is True
    assert connection.is_network_port("/dev/ttyUSB0") is False


def test_probe_wifi_adapters_returns_reachable_addresses(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeSocket:
        def __enter__(self) -> FakeSocket:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def fake_create_connection(address: tuple[str, int], timeout: float) -> FakeSocket:
        if address[0] == "192.168.0.10":
            return FakeSocket()
        raise OSError("unreachable")

    monkeypatch.setattr(connection.socket, "create_connection", fake_create_connection)

    assert connection.probe_wifi_adapters() == ["socket://192.168.0.10:35000"]
    assert connection.probe_wifi_adapters([("10.0.0.1", 1)]) == []


def test_connection_normalizes_host_port_and_reports_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OBD_PORT", raising=False)
    obd_connection = OBDConnection(port="192.168.0.10:35000")

    assert obd_connection.get_port() == "socket://192.168.0.10:35000"
    assert obd_connection.is_network() is True
    assert OBDConnection(port="/dev/test").is_network() is False


def test_connection_uses_first_scanned_usb_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OBD_PORT", raising=False)
    monkeypatch.setattr(connection, "scan_ports", lambda: ["/dev/cu.usbserial-A"])

    assert OBDConnection().get_port() == "/dev/cu.usbserial-A"


def test_connect_probes_wifi_when_no_usb_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[object] = []

    class FakeOBD:
        def __init__(self, **kwargs: object) -> None:
            opened.append(kwargs["portstr"])

        def is_connected(self) -> bool:
            return True

        def protocol_name(self) -> str:
            return "CAN"

    monkeypatch.delenv("OBD_PORT", raising=False)
    monkeypatch.setattr(connection, "scan_ports", lambda: [])
    monkeypatch.setattr(connection, "probe_wifi_adapters", lambda: ["socket://192.168.0.10:35000"])
    monkeypatch.setattr(connection.obd, "OBD", FakeOBD)
    obd_connection = OBDConnection(max_retries=1)

    assert obd_connection.is_network() is False
    assert obd_connection.connect() is True
    assert opened == ["socket://192.168.0.10:35000"]
    assert obd_connection.is_network() is True


def test_wifi_keyword_skips_usb_scan_and_falls_back_to_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeOBD:
        def __init__(self, **kwargs: object) -> None:
            pass

        def is_connected(self) -> bool:
            return False

    def fail_scan() -> list[str]:
        raise AssertionError("USB scan should be skipped for OBD_PORT=wifi")

    monkeypatch.setenv("OBD_PORT", "WiFi")
    monkeypatch.setattr(connection, "scan_ports", fail_scan)
    monkeypatch.setattr(connection, "probe_wifi_adapters", lambda: [])
    monkeypatch.setattr(connection, "get_default_port", lambda: "/dev/default")
    monkeypatch.setattr(connection.obd, "OBD", FakeOBD)
    obd_connection = OBDConnection(max_retries=1)

    assert obd_connection.get_port() == "/dev/default"
    assert obd_connection.connect() is False
    assert obd_connection.get_port() == "/dev/default"


def test_connect_sim_port_uses_simulator(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_obd(**kwargs: object) -> None:
        raise AssertionError("real adapter must not be opened for sim://")

    monkeypatch.setattr(connection.obd, "OBD", fail_obd)
    obd_connection = OBDConnection(port="sim://dpf")

    assert obd_connection.connect() is True
    assert obd_connection.is_connected() is True
    raw = obd_connection.get_connection()
    assert raw is not None and raw.protocol_name() == "Simulator (dpf)"
    obd_connection.disconnect()
    assert obd_connection.get_status() is ConnectionStatus.DISCONNECTED


def test_protocol_cache_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    assert connection.cached_protocol("socket://x:1") is None
    connection.remember_protocol("socket://x:1", "6")
    connection.remember_protocol("socket://x:1", "6")  # unchanged -> no rewrite needed
    assert connection.cached_protocol("socket://x:1") == "6"

    connection.PROTOCOL_CACHE_PATH.write_text("[1]", encoding="utf-8")
    assert connection.cached_protocol("socket://x:1") is None

    def broken_write(*args: object, **kwargs: object) -> None:
        raise OSError("read-only")

    monkeypatch.setattr(type(connection.PROTOCOL_CACHE_PATH), "write_text", broken_write)
    connection.remember_protocol("socket://y:1", "7")  # logged, not raised


def test_failed_cached_protocol_falls_back_to_auto(monkeypatch: pytest.MonkeyPatch) -> None:
    protocols: list[object] = []

    class FakeOBD:
        def __init__(self, **kwargs: object) -> None:
            protocols.append(kwargs["protocol"])
            self.ok = kwargs["protocol"] is None

        def is_connected(self) -> bool:
            return self.ok

        def protocol_name(self) -> str:
            return "CAN"

        def protocol_id(self) -> str:
            return "8"

    monkeypatch.setattr(connection.obd, "OBD", FakeOBD)
    connection.remember_protocol("/dev/test", "6")
    assert OBDConnection(port="/dev/test", max_retries=1).connect() is True
    assert protocols == ["6", None]
    assert connection.cached_protocol("/dev/test") == "8"
