from __future__ import annotations

import argparse
from io import StringIO
from pathlib import Path

import pytest
from rich.console import Console

from open_mechanic import scan_cli, tools
from open_mechanic.fullscan import PhaseResult, ScanReport, save_scan
from open_mechanic.report_html import render_report
from tests.test_scan_cli import DIAGNOSIS


def _report(**overrides: object) -> ScanReport:
    report = ScanReport(
        created_at="2026-11-08T10:00:00",
        vehicle={"year": 2016, "make": "VW", "model": "Passat <TDI>", "mileage": 187000},
        port="sim://dpf",
        protocol="Simulator (dpf)",
        vin="WVWZZZ1KZSIMULATE",
        sensor_count=19,
        dtcs=[{"code": "P2002", "status": "confirmed", "description": "DPF Effizienz"}],
        notes="Ruckeln & Rauch",
        phases=[
            PhaseResult(
                "idle",
                "Leerlauf",
                "2026-11-08T10:00:00",
                45.0,
                12,
                {
                    "DPF_BANK1_DELTA": {"unit": "kPa", "min": 6.2, "avg": 6.5, "max": 6.9},
                    "FUEL_TYPE": {"unit": None, "avg": None, "values": ["Diesel"]},
                    "VIN_TEXT": {"unit": None, "avg": None, "last": "x"},
                    "COUNTER": {"unit": None, "avg": 3, "max": 3},
                },
                ["Motor noch kalt"],
                [],
            )
        ],
        diagnosis=DIAGNOSIS | {"disclaimer": "Nur Info"},
    )
    for key, value in overrides.items():
        setattr(report, key, value)
    return report


def test_render_report_contains_all_sections_and_escapes() -> None:
    html = render_report(_report())
    assert html.startswith("<!doctype html>")
    assert "Passat &lt;TDI&gt;" in html
    assert "Ruckeln &amp; Rauch" in html
    assert "187.000 km" in html
    assert "KI-Diagnose" in html and "Kritisch" in html and "in den nächsten Tagen" in html
    assert "DPF Differenzdruck" in html and "6.5" in html
    assert "Diesel" in html and "Motor noch kalt" in html
    assert "–" in html
    assert "P2002" in html
    assert "Erhöhte Drehzahl im Stand" in html and "mittel" in html
    assert "prefers-color-scheme: dark" in html


def test_render_report_minimal() -> None:
    diagnosis = DIAGNOSIS | {
        "notable_readings": [],
        "phase_comparison": "",
        "likely_causes": [],
        "repair_steps": [],
        "recommended_follow_up": [],
        "data_quality_notes": [],
        "severity": "unknown",
    }
    html = render_report(_report(vehicle=None, vin=None, notes=None, dtcs=[], diagnosis=diagnosis))
    assert "<h1>Fahrzeug</h1>" in html
    assert "Keine Fehlercodes" in html
    assert "Mögliche Ursachen" not in html
    html = render_report(_report(diagnosis=None, phases=[]))
    assert "<h2>KI-Diagnose</h2>" not in html
    assert "Noch keine KI-Diagnose" in html and "open-mechanic diagnose" in html


def test_run_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    buffer = StringIO()
    console = Console(file=buffer, width=200)
    args = argparse.Namespace(file=None, out=None, open=False)
    assert scan_cli.run_report(args, console) == 1

    path = save_scan(_report())
    opened: list[str] = []
    monkeypatch.setattr("webbrowser.open", opened.append)
    assert scan_cli.run_report(argparse.Namespace(file=None, out=None, open=True), console) == 0
    assert path.with_suffix(".html").exists()
    assert opened and opened[0].startswith("file://")

    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    assert scan_cli.run_report(argparse.Namespace(file=broken, out=None, open=False), console) == 1


def test_tools_main_dispatches_report(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tools, "ensure_local_dirs", lambda: None)
    monkeypatch.setattr(tools, "run_report", lambda args, console: 8)
    assert tools.main(["report"]) == 8


def test_hero_section_tiles_and_tones() -> None:
    near = {
        "monitor": "M",
        "test": "T",
        "value": 9.5,
        "min": 0.0,
        "max": 10.0,
        "passed": True,
        "margin_percent": 5.0,
    }
    failed = near | {"value": 11.0, "passed": False, "margin_percent": -10.0}

    html = render_report(_report(monitor_tests=[near]))
    assert '<header class="hero sev-critical">' in html
    assert "Diagnosebericht · Scan vom 2026-11-08 10:00:00" in html
    assert '<span class="chip">187.000 km</span>' in html and "VIN WVWZZZ1KZSIMULATE" in html
    assert 'class="hero-summary">DPF verstopft' in html
    assert (
        '<div class="tile crit"><div class="tile-value">1</div><div class="tile-label">Fehlercodes'
        in html
    )
    assert (
        '<div class="tile warn"><div class="tile-value">1</div><div class="tile-label">Mode 06'
        in html
    )
    assert "150–1.800 EUR" in html
    assert 'class="hero-notes"' in html and "@media print" in html

    html = render_report(_report(monitor_tests=[failed], dtcs=[], notes=None))
    assert (
        '<div class="tile crit"><div class="tile-value">1</div><div class="tile-label">Mode 06'
        in html
    )
    assert (
        '<div class="tile ok"><div class="tile-value">0</div><div class="tile-label">Fehlercodes'
        in html
    )
    assert 'class="hero-notes"' not in html

    html = render_report(_report(diagnosis=None, monitor_tests=[]))
    assert '<header class="hero sev-none">' in html
    assert '<div class="tile-value">–</div><div class="tile-label">Mode 06' in html
    html = render_report(_report(diagnosis=DIAGNOSIS | {"estimated_cost": {}}))
    assert '<div class="tile-value">–</div><div class="tile-label">Kosten' in html


def test_money_format() -> None:
    from open_mechanic.report_html import _money

    assert _money(1800) == "1.800"
    assert _money(149.6) == "150"
    assert _money("ca. 100 <€>") == "ca. 100 &lt;€&gt;"
    assert _money(None) == ""
