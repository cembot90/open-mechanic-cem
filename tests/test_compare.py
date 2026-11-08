from __future__ import annotations

import argparse
from collections.abc import Iterator
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

from open_mechanic import compare, scan_cli, tools
from open_mechanic.ai.scan_diagnose import format_scan_for_prompt
from open_mechanic.fullscan import PhaseResult, ScanReport, save_scan
from open_mechanic.settings import Settings

VEHICLE = {"year": 2016, "make": "VW", "model": "Passat", "mileage": 187000}


def _phase(phase: str, channels: dict[str, dict[str, Any]]) -> PhaseResult:
    return PhaseResult(phase, phase, "2026-11-01T10:00:00", 1.0, 1, channels, [], [])


def _report(
    created_at: str,
    delta: float,
    *,
    vehicle: dict[str, Any] | None = VEHICLE,
    vin: str | None = None,
    extra: dict[str, dict[str, Any]] | None = None,
) -> ScanReport:
    channels: dict[str, dict[str, Any]] = {
        "DPF_BANK1_DELTA": {"unit": "kPa", "min": delta, "avg": delta, "max": delta, "count": 1},
        "RPM": {"unit": "rpm", "min": 800.0, "avg": 800.0, "max": 800.0, "count": 1},
        "ODOMETER": {"unit": "km", "min": 187000.0, "avg": 187000.0, "max": 187000.0, "count": 1},
        "FUEL_TYPE": {"unit": None, "avg": None, "values": ["Diesel"]},
        **(extra or {}),
    }
    return ScanReport(
        created_at=created_at,
        vehicle=vehicle,
        port="sim://dpf",
        protocol="sim",
        vin=vin,
        phases=[_phase("idle", channels), _phase("drive", {"RPM": {"avg": 2000.0}})],
    )


@pytest.fixture
def in_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.chdir(tmp_path)
    yield tmp_path


def _console() -> tuple[Console, StringIO]:
    buffer = StringIO()
    return Console(file=buffer, width=200), buffer


def test_channel_delta_properties() -> None:
    delta = compare.ChannelDelta("idle", "X", "kPa", 4.0, 5.0)
    assert delta.delta == 1.0
    assert delta.percent == 25.0
    assert compare.ChannelDelta("idle", "X", None, 0.0, 3.0).percent is None
    # fuel trim 0.05 % -> 0.6 %: measured against 10 percentage points, not +1000 %
    assert compare.ChannelDelta("idle", "TRIM", "%", 0.05, 0.6).percent == 5.5
    assert compare.ChannelDelta("idle", "TRIM", "%", 0.0, 3.0).percent == 30.0
    assert compare.ChannelDelta("idle", "LOAD", "%", 40.0, 50.0).percent == 25.0


def test_same_vehicle_prefers_vin_and_falls_back_to_profile() -> None:
    a = _report("2026-11-01T10:00:00", 4.0, vin="VIN1")
    b = _report("2026-11-02T10:00:00", 4.0, vin="VIN2")
    assert compare.same_vehicle(a, b) is False
    b.vin = "VIN1"
    assert compare.same_vehicle(a, b) is True
    assert compare.same_vehicle(_report("1", 1.0), _report("2", 1.0)) is True
    assert compare.same_vehicle(_report("1", 1.0, vehicle=None), _report("2", 1.0)) is False


def test_compare_scans_skips_ignored_text_and_missing_phases() -> None:
    old = _report("2026-11-01T10:00:00", 4.0)
    new = _report("2026-11-08T10:00:00", 6.0, extra={"NEW_ONLY": {"avg": 1.0}})
    new.phases.append(_phase("revved", {"RPM": {"avg": 2500.0}}))

    deltas = compare.compare_scans(old, new)
    names = {(d.phase, d.channel) for d in deltas}

    assert ("idle", "DPF_BANK1_DELTA") in names
    assert ("idle", "ODOMETER") not in names
    assert ("idle", "FUEL_TYPE") not in names
    assert ("idle", "NEW_ONLY") not in names
    assert all(d.phase != "revved" for d in deltas)


def test_significant_filters_and_sorts() -> None:
    deltas = [
        compare.ChannelDelta("idle", "SMALL", None, 100.0, 105.0),
        compare.ChannelDelta("idle", "BIG", None, 4.0, 6.0),
        compare.ChannelDelta("idle", "MID", None, 10.0, 12.0),
        compare.ChannelDelta("idle", "FROM_ZERO", None, 0.0, 3.0),
        compare.ChannelDelta("idle", "ZERO_ZERO", None, 0.0, 0.0),
    ]
    picked = compare.significant(deltas)
    assert [d.channel for d in picked] == ["BIG", "MID", "FROM_ZERO"]
    assert len(compare.significant(deltas, limit=1)) == 1


def test_find_previous_scan(in_tmp: Path) -> None:
    other_car = _report(
        "2026-10-01T10:00:00", 4.0, vehicle={"year": 2010, "make": "BMW", "model": "3"}
    )
    older = _report("2026-10-15T10:00:00", 4.0)
    newer = _report("2026-11-08T10:00:00", 6.0)
    for index, report in enumerate((other_car, older, newer)):
        report.path = in_tmp / f"scan-{index}.json"
        save_scan(report)
    broken = in_tmp / "scan-broken.json"
    broken.write_text("{", encoding="utf-8")
    paths = [other_car.path, older.path, newer.path, broken]

    found = compare.find_previous_scan(newer, [p for p in paths if p is not None])
    assert found is not None and found.created_at == older.created_at
    assert compare.find_previous_scan(older, [p for p in paths if p is not None]) is None


def test_find_previous_scan_uses_saved_scans_by_default(in_tmp: Path) -> None:
    older = _report("2026-10-15T10:00:00", 4.0)
    save_scan(older)
    newer = _report("2026-11-08T10:00:00", 6.0)
    assert compare.find_previous_scan(newer) is not None


def test_format_trend_for_prompt() -> None:
    previous = _report("2026-10-15T10:00:00", 4.0)
    deltas = [
        compare.ChannelDelta("idle", "DPF_BANK1_DELTA", "kPa", 4.0, 6.0),
        compare.ChannelDelta("idle", "X", None, 0.0, 2.0),
    ]
    text = compare.format_trend_for_prompt(previous, deltas)
    assert "2026-10-15" in text
    assert "187.000 km" in text
    assert "DPF_BANK1_DELTA: Ø 4 → 6 kPa (+50.0 %)" in text
    assert "neu ≠ 0" in text

    no_odo = _report("2026-10-15T10:00:00", 4.0)
    no_odo.phases = []
    assert "keine nennenswerten" in compare.format_trend_for_prompt(no_odo, [])


def test_prompt_includes_trend() -> None:
    report = _report("2026-11-08T10:00:00", 6.0)
    assert "TREND-TEXT" in format_scan_for_prompt(report, Settings(), "TREND-TEXT")


def test_trend_for_uses_previous_scan(in_tmp: Path) -> None:
    save_scan(_report("2026-10-15T10:00:00", 4.0))
    newer = _report("2026-11-08T10:00:00", 6.0)
    trend = scan_cli.trend_for(newer)
    assert trend is not None and "DPF_BANK1_DELTA" in trend
    assert scan_cli.trend_for(_report("2026-01-01T10:00:00", 1.0)) is None


def test_run_compare_paths(in_tmp: Path) -> None:
    console, buffer = _console()
    args = argparse.Namespace(old=None, new=None, all=False)
    assert scan_cli.run_compare(args, console) == 1
    assert "mindestens zwei" in buffer.getvalue()

    scans_dir = in_tmp / "local_data" / "scans"
    older = _report("2026-10-15T10:00:00", 4.0)
    older.path = scans_dir / "scan-20261015-100000.json"
    newer = _report("2026-11-08T10:00:00", 6.0)
    newer.path = scans_dir / "scan-20261108-100000.json"
    save_scan(older)
    save_scan(newer)

    console, buffer = _console()
    assert scan_cli.run_compare(args, console) == 0
    assert "Vergleich" in buffer.getvalue()
    assert "+50.0 %" in buffer.getvalue()

    console, buffer = _console()
    assert scan_cli.run_compare(argparse.Namespace(old=None, new=None, all=True), console) == 0
    assert "Drehzahl" in buffer.getvalue()


def test_run_compare_no_changes_other_vehicle_and_broken(in_tmp: Path) -> None:
    a = _report("2026-10-15T10:00:00", 4.0)
    a.path = in_tmp / "a.json"
    save_scan(a)
    b = _report("2026-11-08T10:00:00", 4.0, vehicle={"year": 1, "make": "X", "model": "Y"})
    b.path = in_tmp / "b.json"
    save_scan(b)
    zero = _report("2026-11-09T10:00:00", 4.0)
    zero.phases[0].channels["DPF_BANK1_DELTA"]["avg"] = 0.0
    zero.phases[0].channels["RPM"]["avg"] = 0.0
    zero.path = in_tmp / "z.json"
    save_scan(zero)

    console, buffer = _console()
    assert scan_cli.run_compare(argparse.Namespace(old=a.path, new=b.path, all=False), console) == 0
    assert "verschiedenen Fahrzeugen" in buffer.getvalue()
    assert "Keine nennenswerten" in buffer.getvalue()

    console, buffer = _console()
    assert (
        scan_cli.run_compare(argparse.Namespace(old=zero.path, new=a.path, all=True), console) == 0
    )
    assert "+4" in buffer.getvalue()

    broken = in_tmp / "broken.json"
    broken.write_text("{", encoding="utf-8")
    console, buffer = _console()
    assert scan_cli.run_compare(argparse.Namespace(old=broken, new=a.path, all=False), console) == 1


def test_tools_main_dispatches_compare(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tools, "ensure_local_dirs", lambda: None)
    monkeypatch.setattr(tools, "run_compare", lambda args, console: 5)
    assert tools.main(["compare"]) == 5


def test_diagnose_report_passes_trend_to_engine(in_tmp: Path) -> None:
    from open_mechanic.ai.scan_diagnose import ScanDiagnosis
    from tests.test_scan_cli import DIAGNOSIS, _FakeEngine

    save_scan(_report("2026-10-15T10:00:00", 4.0))
    engine = _FakeEngine(result=ScanDiagnosis.from_dict(DIAGNOSIS))
    console, buffer = _console()

    assert scan_cli.diagnose_report(_report("2026-11-08T10:00:00", 6.0), console, engine) == 0  # type: ignore[arg-type]
    assert "Vergleiche mit vorherigem Scan" in buffer.getvalue()
    assert engine.trends[0] is not None and "DPF_BANK1_DELTA" in engine.trends[0]
