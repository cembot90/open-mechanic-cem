from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from open_mechanic import fullscan
from open_mechanic.fullscan import (
    ChannelStats,
    PhaseResult,
    ScanFileError,
    ScanReport,
    check_phase,
    export_csv,
    latest_scan,
    list_scans,
    load_scan,
    run_phase,
    save_scan,
)
from open_mechanic.sensors import Reading, discover_sensors
from open_mechanic.simulator import SimulatedOBD


def _stats(**avgs: tuple[float, float]) -> dict[str, ChannelStats]:
    channels: dict[str, ChannelStats] = {}
    for name, (avg, maximum) in avgs.items():
        stats = ChannelStats(None)
        stats.add(Reading(float(avg - (maximum - avg)), None))
        stats.add(Reading(float(maximum), None))
        channels[name] = stats
    return channels


class _Clock:
    def __init__(self, step: float) -> None:
        self.now = 0.0
        self.step = step

    def __call__(self) -> float:
        self.now += self.step
        return self.now


def test_channel_stats_numeric_and_text() -> None:
    stats = ChannelStats("kPa")
    for value in (1.0, 3.0, "x", 2.0, "x", "y"):
        stats.add(Reading(value, "kPa"))
    data = stats.to_dict()
    assert data["count"] == 6
    assert (data["min"], data["max"], data["avg"]) == (1.0, 3.0, 2.0)
    assert data["first"] == 1.0 and data["last"] == "y"
    assert data["values"] == ["x", "y"]
    assert "_sum" not in data and "_numeric" not in data

    numeric_only = ChannelStats(None)
    numeric_only.add(Reading(5.0, None))
    assert "values" not in numeric_only.to_dict()

    many = ChannelStats(None)
    for index in range(7):
        many.add(Reading(f"v{index}", None))
    assert len(many.values) == 5


def test_check_phase_rules() -> None:
    assert check_phase("idle", {}) == ["Keine Drehzahl gemessen - Phase nicht auswertbar."]
    assert check_phase("idle", _stats(RPM=(800, 820), SPEED=(0, 0), COOLANT_TEMP=(88, 90))) == []
    idle = check_phase("idle", _stats(RPM=(1500, 1600), SPEED=(2, 10), COOLANT_TEMP=(40, 45)))
    assert len(idle) == 3
    assert check_phase("idle", _stats(RPM=(800, 820))) == []
    assert check_phase("revved", _stats(RPM=(2500, 2600), SPEED=(0, 0))) == []
    assert len(check_phase("revved", _stats(RPM=(1000, 1100)))) == 1
    assert len(check_phase("revved", _stats(RPM=(4000, 4100)))) == 1
    assert check_phase("drive", _stats(RPM=(2000, 2500), SPEED=(60, 100))) == []
    assert len(check_phase("drive", _stats(RPM=(900, 950), SPEED=(5, 10)))) == 1
    assert len(check_phase("drive", _stats(RPM=(900, 950)))) == 1


def test_run_phase_with_simulator() -> None:
    sim = SimulatedOBD("dpf")
    sensors = discover_sensors(sim)
    sweeps: list[int] = []
    sleeps: list[float] = []

    result = run_phase(
        sim,
        sensors,
        "revved",
        duration=3.0,
        clock=_Clock(0.5),
        sleep=sleeps.append,
        on_sweep=lambda n, readings: sweeps.append(n),
        min_interval=2.0,
    )

    assert sim.phase == "revved"
    assert result.phase == "revved"
    assert result.title == "Erhöhte Drehzahl im Stand"
    assert result.sweeps == len(sweeps) >= 1
    assert sleeps and all(s > 0 for s in sleeps)
    assert result.warnings == []
    assert result.channels["DPF_BANK1_DELTA"]["avg"] > 10
    assert result.samples[0]["t"] >= 0


def test_run_phase_default_duration_and_conn_without_simulate_hook() -> None:
    class _Plain:
        supported_commands: set[object] = set()

    clock = _Clock(100.0)
    result = run_phase(_Plain(), [], "drive", clock=clock, sleep=lambda s: None)
    assert result.sweeps == 1
    assert result.channels == {}
    assert result.warnings == ["Keine Drehzahl gemessen - Phase nicht auswertbar."]


def test_run_phase_ctrl_c_keeps_data(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = iter([{"RPM": Reading(800.0, "rpm")}])

    def fake_read_all(conn: object, sensors: object) -> dict[str, Reading]:
        try:
            return next(calls)
        except StopIteration:
            raise KeyboardInterrupt from None

    monkeypatch.setattr(fullscan, "read_all", fake_read_all)
    result = run_phase(object(), [], "idle", duration=100.0, clock=_Clock(0.1))

    assert result.sweeps == 1
    assert result.warnings[-1] == "Phase vorzeitig beendet (Ctrl-C)."


def test_run_phase_ctrl_c_before_first_sweep_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupt(conn: object, sensors: object) -> dict[str, Reading]:
        raise KeyboardInterrupt

    monkeypatch.setattr(fullscan, "read_all", interrupt)
    with pytest.raises(KeyboardInterrupt):
        run_phase(object(), [], "idle", duration=1.0, clock=_Clock(0.1))


def _phase(name: str = "idle") -> PhaseResult:
    return PhaseResult(
        phase=name,
        title="Leerlauf",
        started_at="2026-11-08T10:00:00",
        duration_s=1.0,
        sweeps=2,
        channels={"RPM": {"unit": "rpm", "count": 2, "min": 1.0, "max": 2.0, "avg": 1.5}},
        warnings=[],
        samples=[{"t": 0.0, "RPM": 1.0}, {"t": 0.5, "RPM": 2.0, "FUEL_TYPE": "Diesel"}],
    )


@pytest.fixture
def in_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.chdir(tmp_path)
    yield tmp_path


def test_save_load_list_latest(in_tmp: Path) -> None:
    assert list_scans() == []
    assert latest_scan() is None

    report = ScanReport(
        created_at="2026-11-08T10:00:00", vehicle=None, port="sim://dpf", protocol="Sim"
    )
    report.phases.append(_phase())
    path = save_scan(report)
    assert path.name.startswith("scan-")
    assert save_scan(report) == path  # second save keeps the same file

    loaded = load_scan(path)
    assert loaded.path == path
    assert loaded.phases[0].channels["RPM"]["avg"] == 1.5
    assert list_scans() == [path]
    assert latest_scan() == path
    assert "path" not in report.to_dict()


def test_load_scan_errors(in_tmp: Path) -> None:
    with pytest.raises(ScanFileError, match="kann nicht gelesen"):
        load_scan(in_tmp / "missing.json")
    bad_json = in_tmp / "bad.json"
    bad_json.write_text("{", encoding="utf-8")
    with pytest.raises(ScanFileError, match="kann nicht gelesen"):
        load_scan(bad_json)
    other = in_tmp / "other.json"
    other.write_text(json.dumps({"foo": 1}), encoding="utf-8")
    with pytest.raises(ScanFileError, match="keine open-mechanic"):
        load_scan(other)


def test_load_scan_ignores_unknown_fields(in_tmp: Path) -> None:
    path = in_tmp / "scan.json"
    path.write_text(
        json.dumps(
            {
                "created_at": "x",
                "vehicle": None,
                "port": "p",
                "protocol": "q",
                "phases": [],
                "future_field": True,
            }
        ),
        encoding="utf-8",
    )
    assert load_scan(path).port == "p"


def test_export_csv(in_tmp: Path) -> None:
    report = ScanReport(created_at="x", vehicle=None, port="p", protocol="q")
    report.phases.extend([_phase("idle"), _phase("drive")])

    out = export_csv(report, in_tmp / "out.csv")

    lines = out.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "phase;t;RPM;FUEL_TYPE"
    assert lines[1] == "idle;0.0;1.0;"
    assert lines[2] == "idle;0.5;2.0;Diesel"
    assert len(lines) == 5
