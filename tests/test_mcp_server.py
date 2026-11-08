from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path

import pytest

from open_mechanic import mcp_server
from open_mechanic.fullscan import PhaseResult, ScanReport, save_scan

VEHICLE = {"year": 2016, "make": "VW", "model": "Passat", "mileage": 187000}


def _report(created_at: str, delta: float, name: str, diagnosis: dict | None = None) -> ScanReport:
    channels = {
        "DPF_BANK1_DELTA": {"unit": "kPa", "min": delta, "avg": delta, "max": delta, "count": 1}
    }
    report = ScanReport(
        created_at=created_at,
        vehicle=VEHICLE,
        port="sim://dpf",
        protocol="sim",
        phases=[PhaseResult("idle", "Leerlauf", created_at, 1.0, 1, channels, [], [])],
        diagnosis=diagnosis,
    )
    report.path = mcp_server.SCANS_DIR / name
    return report


@pytest.fixture
def in_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OBD_PORT", raising=False)
    yield tmp_path


def test_scan_tools_without_scans(in_tmp: Path) -> None:
    assert "Noch keine Scans" in mcp_server.tool_list_scans()
    assert "nicht gefunden" in mcp_server.tool_get_scan()
    assert "zwei gespeicherte" in mcp_server.tool_compare_scans()


def test_scan_tools_with_scans(in_tmp: Path) -> None:
    save_scan(_report("2026-10-15T10:00:00", 4.0, "scan-20261015-100000.json"))
    save_scan(
        _report(
            "2026-11-08T10:00:00",
            6.0,
            "scan-20261108-100000.json",
            {"severity": "critical", "summary": "DPF voll", "likely_causes": ["Kurzstrecke"]},
        )
    )
    (mcp_server.SCANS_DIR / "scan-broken.json").write_text("{", encoding="utf-8")

    listing = mcp_server.tool_list_scans()
    assert "scan-20261108-100000.json" in listing and "critical" in listing
    assert "keine Diagnose" in listing and "unlesbar" in listing

    latest = mcp_server.tool_get_scan("scan-20261108-100000.json")
    assert "DPF_BANK1_DELTA" in latest and "DPF voll" in latest and "Kurzstrecke" in latest
    assert "Gespeicherte KI-Diagnose" not in mcp_server.tool_get_scan("scan-20261015-100000.json")
    assert "kann nicht gelesen" in mcp_server.tool_get_scan("scan-broken.json")
    # path traversal is reduced to the file name inside the scans folder
    assert "nicht gefunden" in mcp_server.tool_get_scan("../../etc/passwd")

    trend = mcp_server.tool_compare_scans("scan-20261015-100000.json", "scan-20261108-100000.json")
    assert "+50.0 %" in trend
    assert "kann nicht gelesen" in mcp_server.tool_compare_scans(
        "scan-broken.json", "scan-20261108-100000.json"
    )


def test_default_compare_uses_two_latest(in_tmp: Path) -> None:
    save_scan(_report("2026-10-15T10:00:00", 4.0, "scan-1.json"))
    save_scan(_report("2026-11-08T10:00:00", 6.0, "scan-2.json"))
    assert "scan-1.json → scan-2.json" in mcp_server.tool_compare_scans()


def test_live_tools_with_simulator(in_tmp: Path) -> None:
    snapshot = mcp_server.tool_read_live_snapshot("sim://dpf")
    assert "P2002" in snapshot and "DPF_BANK1_DELTA" in snapshot and "kPa" in snapshot
    assert "FUEL_TYPE (Fuel Type): Diesel" in snapshot
    assert "P2002" in mcp_server.tool_read_live_fault_codes("sim://dpf")
    assert "Keine Fehlercodes" in mcp_server.tool_read_live_fault_codes("sim://healthy")


def test_live_tools_without_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_server, "_connect", lambda port: None)
    assert "Keine Verbindung" in mcp_server.tool_read_live_snapshot()
    assert "Keine Verbindung" in mcp_server.tool_read_live_fault_codes()


def test_connect_returns_none_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    class Failing:
        def __init__(self, **kwargs: object) -> None:
            pass

        def connect(self) -> bool:
            return False

    monkeypatch.setattr(mcp_server, "OBDConnection", Failing)
    assert mcp_server._connect("") is None


def test_build_server_registers_read_only_tools(in_tmp: Path) -> None:
    server = mcp_server.build_server()
    tools = asyncio.run(server.list_tools())
    names = {tool.name for tool in tools}
    assert names == {
        "list_scans",
        "get_scan",
        "compare_scans",
        "read_live_snapshot",
        "read_live_fault_codes",
    }
    assert all(tool.annotations.read_only_hint for tool in tools)

    for name, args in (
        ("list_scans", {}),
        ("get_scan", {}),
        ("compare_scans", {}),
        ("read_live_snapshot", {"port": "sim://healthy"}),
        ("read_live_fault_codes", {"port": "sim://healthy"}),
    ):
        result = asyncio.run(server.call_tool(name, args))
        assert result.is_error is False
