"""End-to-end: Wi-Fi style TCP adapter -> pyserial socket:// -> python-obd -> open-mechanic.

Nothing between the socket and our decoders is mocked: python-obd performs
its real ELM327 handshake, protocol detection and CAN/ISO-TP parsing.
"""

from __future__ import annotations

import argparse
import logging
from io import StringIO
from pathlib import Path

import pytest
from rich.console import Console

from open_mechanic import scan_cli
from open_mechanic.connection import OBDConnection
from open_mechanic.dtc import DTCReader
from open_mechanic.fullscan import latest_scan, load_scan
from open_mechanic.local_store import VehicleProfile
from open_mechanic.monitor_tests import is_near_limit, read_monitor_tests
from open_mechanic.sensors import discover_sensors, read_all
from tests.elm327_tcp_fake import FakeELM327Server, respond


@pytest.fixture(autouse=True)
def _quiet_obd() -> None:
    logging.getLogger("obd").setLevel(logging.CRITICAL)


def test_fake_adapter_helpers() -> None:
    assert respond("ATZ") == ["ELM327 v1.5"]
    assert respond("ATRV") == ["14.2V"]
    assert respond("AT SH 7E0") == ["OK"]
    assert respond("0199") == ["NO DATA"]
    assert respond("0902") == ["NO DATA"]
    assert respond("07") == ["7E8 02 47 00"]
    # long answers are split into ISO-TP first + consecutive frames
    assert [line.split()[1][0] for line in respond("017A")] == ["1", "2"]


def test_wifi_adapter_end_to_end(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OBD_PORT", raising=False)
    with FakeELM327Server() as server:
        connection = OBDConnection(port=f"127.0.0.1:{server.port}", max_retries=1, timeout=5)
        assert connection.is_network() is True
        assert connection.connect() is True
        raw = connection.get_connection()
        assert raw is not None
        assert "15765-4" in raw.protocol_name()

        sensors = discover_sensors(raw)
        names = {sensor.name for sensor in sensors}
        assert {"RPM", "COOLANT_TEMP", "FUEL_TYPE"} <= names
        assert {
            "BOOST_PRESSURE",
            "DPF_BANK1",
            "DPF_TEMP",
            "DIESEL_AFTERTREATMENT",
            "ODOMETER",
        } <= names

        readings = read_all(raw, sensors)
        assert readings["RPM"].value == 2500.0
        assert readings["COOLANT_TEMP"].value == 88.0
        assert readings["CONTROL_MODULE_VOLTAGE"].value == 14.1
        assert readings["FUEL_TYPE"].value == "Diesel"
        assert readings["BOOST_PRESSURE_ACTUAL_A"].value == 176.0
        assert readings["BOOST_PRESSURE_COMMANDED_A"].value == 180.0
        assert readings["DPF_BANK1_DELTA"].value == 20.5
        assert readings["DPF_BANK1_INLET"].value == 121.5
        assert readings["DPF_BANK1_OUTLET"].value == 101.0
        assert readings["DPF_TEMP_B1_INLET"].value == 360.0
        assert readings["DPF_TEMP_B1_OUTLET"].value == 340.0
        assert readings["DIESEL_AFTERTREATMENT_DPF_REGEN_TRIGGER"].value == pytest.approx(
            85.88, abs=0.01
        )
        assert readings["DIESEL_AFTERTREATMENT_AVG_DISTANCE_BETWEEN_REGEN"].value == 95.0
        assert readings["ODOMETER"].value == 187432.4
        assert readings["ODOMETER"].unit == "km"

        dtcs = DTCReader(connection).get_dtcs()
        assert [(d.code, d.status) for d in dtcs] == [("P2002", "confirmed")]

        tests = read_monitor_tests(raw)
        by_monitor = {row["monitor"]: row for row in tests}
        assert set(by_monitor) == {"MONITOR_CATALYST_B1", "MONITOR_PM_FILTER_B1"}
        pm = by_monitor["MONITOR_PM_FILTER_B1"]
        assert (pm["value"], pm["min"], pm["max"], pm["passed"]) == (92.0, 0.0, 100.0, True)
        assert pm["test"] == "TID_80" and pm["margin_percent"] == 8.0
        assert is_near_limit(pm) and not is_near_limit(by_monitor["MONITOR_CATALYST_B1"])
        connection.disconnect()

    assert "ATZ" in server.commands
    assert any(cmd.startswith("0160") for cmd in server.commands)


def test_full_scan_cli_over_tcp_adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OBD_PORT", raising=False)
    buffer = StringIO()
    console = Console(file=buffer, width=200)
    with FakeELM327Server() as server:
        args = argparse.Namespace(
            port=f"127.0.0.1:{server.port}",
            protocol="6",
            baudrate=115200,
            timeout=5.0,
            phases="idle,revved",
            duration=0.0,
            drive_duration=0.0,
            notes=None,
            no_ai=True,
            yes=True,
        )
        profile = VehicleProfile(2016, "VW", "Passat 2.0 TDI", 187000)
        assert scan_cli.run_scan(args, console, profile) == 0

    output = buffer.getvalue()
    assert "Fehlercodes: P2002" in output
    assert "Mode 06:" in output and "2 Prüfergebnisse" in output
    path = latest_scan()
    assert path is not None
    report = load_scan(path)
    assert report.protocol.startswith("ISO 15765-4")
    assert [phase.phase for phase in report.phases] == ["idle", "revved"]
    idle = report.phases[0].channels
    assert idle["DPF_BANK1_DELTA"]["avg"] == 20.5
    assert idle["RPM"]["avg"] == 2500.0
    # revved at a "constant" 2500 rpm on the fake adapter, idle flags high rpm
    assert any("Leerlauf" in warning for warning in report.phases[0].warnings)
    assert len(report.monitor_tests) == 2


def test_protocol_is_remembered_between_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    from open_mechanic import connection as conn_module

    monkeypatch.delenv("OBD_PORT", raising=False)
    with FakeELM327Server() as server:
        port = f"127.0.0.1:{server.port}"
        first = OBDConnection(port=port, max_retries=1, timeout=5)
        assert first.connect() is True
        first.disconnect()
        assert "ATSP0" in server.commands  # auto-detection the first time
        assert conn_module.cached_protocol(f"socket://{port}") == "6"

        server.commands.clear()
        second = OBDConnection(port=port, max_retries=1, timeout=5)
        assert second.connect() is True
        second.disconnect()
        assert "ATTP6" in server.commands and "ATSP0" not in server.commands
