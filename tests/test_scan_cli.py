from __future__ import annotations

import argparse
import json
from collections.abc import Iterator
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import pytest
from rich.console import Console

from open_mechanic import scan_cli
from open_mechanic.ai.scan_diagnose import ScanDiagnosis, ScanDiagnosticError
from open_mechanic.fullscan import PhaseResult, ScanReport, list_scans, load_scan, save_scan
from open_mechanic.local_store import VehicleProfile
from open_mechanic.sensors import Reading

DIAGNOSIS: dict[str, Any] = {
    "severity": "critical",
    "summary": "DPF verstopft",
    "notable_readings": [
        {
            "sensor": "DPF_BANK1_DELTA",
            "phase": "revved",
            "observation": "21 kPa",
            "assessment": "kritisch",
        },
        {"sensor": "RPM", "phase": "idle", "observation": "ok", "assessment": "other"},
    ],
    "phase_comparison": "steigt stark mit Drehzahl",
    "likely_causes": ["Kurzstrecke", "Sensor"],
    "repair_steps": ["Regeneration", "Reinigung"],
    "estimated_cost": {"low": 150, "high": 1800, "currency": "EUR"},
    "diy_feasible": True,
    "diy_difficulty": "moderate",
    "urgency": "soon",
    "recommended_follow_up": [],
    "data_quality_notes": ["kurze Phasen"],
    "model": "claude-test",
}


def _console() -> tuple[Console, StringIO]:
    buffer = StringIO()
    return Console(file=buffer, width=200), buffer


def _args(**overrides: Any) -> argparse.Namespace:
    values: dict[str, Any] = {
        "port": "sim://dpf",
        "protocol": None,
        "baudrate": 115200,
        "timeout": 1.0,
        "phases": "idle,revved,drive",
        "duration": 0.0,
        "drive_duration": 0.0,
        "notes": "Ruckeln",
        "no_ai": True,
        "yes": True,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


@pytest.fixture
def in_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OBD_PORT", raising=False)
    yield tmp_path


class _FakeEngine:
    def __init__(self, result: ScanDiagnosis | None = None, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.reports: list[ScanReport] = []
        self.trends: list[str | None] = []

    def diagnose(self, report: ScanReport, trend: str | None = None) -> ScanDiagnosis:
        self.reports.append(report)
        self.trends.append(trend)
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.result


def _diagnosis() -> ScanDiagnosis:
    return ScanDiagnosis.from_dict(DIAGNOSIS)


def _saved_report(severity: str | None = None) -> Path:
    report = ScanReport(
        created_at="2026-11-08T10:00:00",
        vehicle={"year": 2016, "make": "VW", "model": "Passat"},
        port="sim://dpf",
        protocol="Sim",
        dtcs=[{"code": "P2002"}],
    )
    report.phases.append(
        PhaseResult("idle", "Leerlauf", "x", 1.0, 1, {}, [], [{"t": 0.0, "RPM": 800.0}])
    )
    if severity is not None:
        report.diagnosis = {**DIAGNOSIS, "severity": severity}
    return save_scan(report)


def test_parse_phases() -> None:
    assert scan_cli.parse_phases(" Idle , drive ") == ["idle", "drive"]
    with pytest.raises(ValueError, match="Unbekannte Phase"):
        scan_cli.parse_phases("idle,fly")
    with pytest.raises(ValueError):
        scan_cli.parse_phases(" , ")


class _VinConn:
    def __init__(self, value: Any = None, error: bool = False) -> None:
        self.value = value
        self.error = error

    def query(self, cmd: Any, force: bool = False) -> Any:
        if self.error:
            raise RuntimeError("no")
        return SimpleNamespace(value=self.value, is_null=lambda: self.value is None)


def test_read_vin_variants() -> None:
    assert scan_cli._read_vin(_VinConn(bytearray(b"WVW123\x00"))) == "WVW123"
    assert scan_cli._read_vin(_VinConn("ABC ")) == "ABC"
    assert scan_cli._read_vin(_VinConn(" \x00")) is None
    assert scan_cli._read_vin(_VinConn(None)) is None
    assert scan_cli._read_vin(_VinConn(error=True)) is None


def test_live_text_lists_key_channels() -> None:
    text = scan_cli._live_text(
        "Leerlauf", 3, {"RPM": Reading(800.0, "rpm"), "FOO": Reading(1.0, None)}
    ).plain
    assert "Durchlauf 3" in text
    assert "Drehzahl: 800.0 U/min" in text
    assert "Geschwindigkeit" not in text


def test_run_scan_rejects_bad_phases(in_tmp: Path) -> None:
    console, buffer = _console()
    assert scan_cli.run_scan(_args(phases="moon"), console, None) == 2
    assert "Unbekannte Phase" in buffer.getvalue()


def test_run_scan_connection_failure(in_tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class _NoConn:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def connect(self) -> bool:
            return False

    monkeypatch.setattr(scan_cli, "OBDConnection", _NoConn)
    console, buffer = _console()
    assert scan_cli.run_scan(_args(), console, None) == 1
    assert "sim://healthy" in buffer.getvalue()


def test_run_scan_full_simulated_no_ai(in_tmp: Path) -> None:
    console, buffer = _console()
    profile = VehicleProfile(2016, "VW", "Passat", 187000)

    assert scan_cli.run_scan(_args(), console, profile) == 0

    (path,) = list_scans()
    report = load_scan(path)
    assert [phase.phase for phase in report.phases] == ["idle", "revved", "drive"]
    assert report.vehicle == {"year": 2016, "make": "VW", "model": "Passat", "mileage": 187000}
    assert report.vin == "WVWZZZ1KZSIMULATE"
    assert report.dtcs[0]["code"] == "P2002"
    assert report.sensor_sources == {"standard": 13, "extended": 6}
    assert report.notes == "Ruckeln"
    assert report.diagnosis is None
    output = buffer.getvalue()
    assert "19 Sensoren gefunden" in output
    assert "Fehlercodes:" in output
    assert "open-mechanic diagnose" in output


def test_run_scan_prompts_and_ai(in_tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    answers = iter(["s", "", "q"])
    monkeypatch.setattr(scan_cli.Prompt, "ask", lambda *a, **k: next(answers))
    engine = _FakeEngine(_diagnosis())
    monkeypatch.setattr(scan_cli, "ScanDiagnosticEngine", lambda: engine)
    console, buffer = _console()

    status = scan_cli.run_scan(_args(port="sim://healthy", yes=False, no_ai=False), console, None)

    assert status == 0
    report = load_scan(list_scans()[0])
    assert [phase.phase for phase in report.phases] == ["revved"]
    assert report.diagnosis is not None and report.diagnosis["severity"] == "critical"
    assert "DPF verstopft" in buffer.getvalue()


def test_run_scan_without_recorded_phase(in_tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scan_cli.Prompt, "ask", lambda *a, **k: "q")
    console, buffer = _console()
    assert scan_cli.run_scan(_args(yes=False, no_ai=False), console, None) == 0
    assert "Keine Phase aufgezeichnet" in buffer.getvalue()


def test_run_scan_ctrl_c(in_tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupt(*args: Any, **kwargs: Any) -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr(scan_cli.Prompt, "ask", interrupt)
    console, buffer = _console()
    assert scan_cli.run_scan(_args(yes=False), console, None) == 130
    assert "abgebrochen" in buffer.getvalue()


def test_run_scan_phase_warning_printed(in_tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run_phase(raw: Any, sensors: Any, phase_key: str, seconds: float, **kw: Any) -> Any:
        kw["on_sweep"](1, {"RPM": Reading(800.0, "rpm")})
        return PhaseResult(phase_key, "Leerlauf", "x", 0.0, 1, {}, ["Motor kalt"], [])

    monkeypatch.setattr(scan_cli, "run_phase", fake_run_phase)
    console, buffer = _console()
    assert scan_cli.run_scan(_args(phases="idle", port="sim://lean"), console, None) == 0
    assert "! Motor kalt" in buffer.getvalue()


@pytest.mark.parametrize(
    ("error", "expected_status", "expected_text"),
    [
        (ScanDiagnosticError("offline", offline=True), 0, "WLAN wechseln"),
        (ScanDiagnosticError("kaputt"), 1, "kaputt"),
        (anthropic.AnthropicError("no key"), 1, "ANTHROPIC_API_KEY"),
    ],
)
def test_diagnose_report_errors(
    in_tmp: Path, error: Exception, expected_status: int, expected_text: str
) -> None:
    console, buffer = _console()
    report = ScanReport(created_at="x", vehicle=None, port="p", protocol="q")
    status = scan_cli.diagnose_report(report, console, _FakeEngine(error=error))
    assert status == expected_status
    assert expected_text in buffer.getvalue()
    assert report.diagnosis is None


def test_show_diagnosis_variants() -> None:
    console, buffer = _console()
    report = ScanReport(created_at="x", vehicle=None, port="p", protocol="q")
    diagnosis = _diagnosis()
    scan_cli.show_diagnosis(console, diagnosis, report)
    output = buffer.getvalue()
    assert "Kritisch" in output
    assert "in den nächsten Tagen" in output
    assert "150 - 1.800 EUR" in output
    assert "Selbst machbar: ja" in output
    assert "Hinweise zur Datenqualität" in output
    assert "Empfohlene nächste Schritte" not in output

    console, buffer = _console()
    diagnosis.severity = "weird"
    diagnosis.urgency = "later"
    diagnosis.diy_feasible = False
    diagnosis.notable_readings = []
    diagnosis.phase_comparison = ""
    scan_cli.show_diagnosis(console, diagnosis, report)
    output = buffer.getvalue()
    assert "weird" in output and "later" in output
    assert "Selbst machbar: nein" in output
    assert "Phasen-Vergleich" not in output


def test_run_diagnose_paths(in_tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    console, buffer = _console()
    assert scan_cli.run_diagnose(argparse.Namespace(file=None), console) == 1
    assert "Noch kein Scan" in buffer.getvalue()

    bad = in_tmp / "bad.json"
    bad.write_text("{}", encoding="utf-8")
    assert scan_cli.run_diagnose(argparse.Namespace(file=bad), _console()[0]) == 1

    path = _saved_report()
    console, buffer = _console()
    assert scan_cli.run_diagnose(argparse.Namespace(file=None, cached=True), console) == 1
    assert "noch keine Diagnose" in buffer.getvalue()

    engine = _FakeEngine(_diagnosis())
    monkeypatch.setattr(scan_cli, "ScanDiagnosticEngine", lambda: engine)
    args = argparse.Namespace(file=path, notes="Pfeifen", cached=False)
    assert scan_cli.run_diagnose(args, _console()[0]) == 0
    assert engine.reports[0].notes == "Pfeifen"

    console, buffer = _console()
    assert scan_cli.run_diagnose(argparse.Namespace(file=path, cached=True), console) == 0
    assert "DPF verstopft" in buffer.getvalue()


def test_run_list_scans(in_tmp: Path) -> None:
    console, buffer = _console()
    assert scan_cli.run_list_scans(console) == 0
    assert "Noch keine Scans" in buffer.getvalue()

    _saved_report("warning")
    from open_mechanic.fullscan import SCANS_DIR

    (SCANS_DIR / "scan-00000000-000000.json").write_text("{", encoding="utf-8")
    empty = ScanReport(created_at="2026-11-08T11:00:00", vehicle=None, port="p", protocol="q")
    empty.path = SCANS_DIR / "scan-99999999-000000.json"
    save_scan(empty)

    console, buffer = _console()
    assert scan_cli.run_list_scans(console) == 0
    output = buffer.getvalue()
    assert "unlesbar" in output
    assert "Warnung" in output
    assert "2016 VW Passat" in output


def test_run_export(in_tmp: Path) -> None:
    console, _ = _console()
    assert scan_cli.run_export(argparse.Namespace(file=None, out=None), console) == 1

    bad = in_tmp / "bad.json"
    bad.write_text("[]", encoding="utf-8")
    assert scan_cli.run_export(argparse.Namespace(file=bad, out=None), console) == 1

    path = _saved_report()
    assert scan_cli.run_export(argparse.Namespace(file=None, out=None), console) == 0
    assert path.with_suffix(".csv").read_text(encoding="utf-8").startswith("phase;t;RPM")

    target = in_tmp / "custom.csv"
    assert scan_cli.run_export(argparse.Namespace(file=path, out=target), console) == 0
    assert target.exists()


def test_add_scan_parsers_defaults() -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    scan_cli.add_scan_parsers(subparsers, lambda p: p.add_argument("--port"))

    scan = parser.parse_args(["scan", "--port", "sim://dpf", "--no-ai"])
    assert scan.phases == "idle,revved,drive"
    assert scan.no_ai is True and scan.yes is False
    diagnose = parser.parse_args(["diagnose", "--cached", "--file", "x.json"])
    assert diagnose.cached is True and diagnose.file == Path("x.json")
    assert parser.parse_args(["scans"]).command == "scans"
    export = parser.parse_args(["export", "--out", "o.csv"])
    assert export.out == Path("o.csv")


def test_saved_report_json_is_utf8(in_tmp: Path) -> None:
    path = _saved_report("info")
    assert json.loads(path.read_text(encoding="utf-8"))["diagnosis"]["severity"] == "info"
