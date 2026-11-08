from __future__ import annotations

import argparse
from io import StringIO

import pytest
from rich.console import Console

from open_mechanic import logbook, scan_cli, tools
from open_mechanic.ai.scan_diagnose import format_scan_for_prompt
from open_mechanic.fullscan import ScanReport
from open_mechanic.report_html import render_report
from open_mechanic.settings import Settings


def _console() -> tuple[Console, StringIO]:
    buffer = StringIO()
    return Console(file=buffer, width=200), buffer


def test_add_load_and_format() -> None:
    assert logbook.load_logbook() == []
    assert logbook.format_logbook_for_prompt([]) is None
    logbook.add_entry("DPF gereinigt", km=182000, when="2026-09-01", cost=350)
    logbook.add_entry("Ölwechsel 5W-30", km=185500, when="2026-10-15")
    entry = logbook.add_entry("Luftfilter")
    assert entry.km is None

    entries = logbook.load_logbook()
    assert [e.text for e in entries][:2] == ["DPF gereinigt", "Ölwechsel 5W-30"]
    assert entries[0].cost == 350.0
    text = logbook.format_logbook_for_prompt(entries)
    assert text is not None and "2026-09-01, 182.000 km: DPF gereinigt" in text

    with pytest.raises(ValueError):
        logbook.add_entry("x", when="gestern")


def test_load_skips_invalid_entries() -> None:
    logbook.LOCAL_DATA_DIR.mkdir(parents=True, exist_ok=True)
    logbook.LOGBOOK_PATH.write_text(
        '[{"date": "2026-01-01", "text": "ok", "km": "viel", "cost": "teuer"}, {"text": 1}, 5]',
        encoding="utf-8",
    )
    entries = logbook.load_logbook()
    assert len(entries) == 1 and entries[0].km is None and entries[0].cost is None
    logbook.LOGBOOK_PATH.write_text('{"kein": "array"}', encoding="utf-8")
    assert logbook.load_logbook() == []
    logbook.LOGBOOK_PATH.write_text("{kaputt", encoding="utf-8")
    assert logbook.load_logbook() == []


def test_logbook_in_prompt_and_report() -> None:
    logbook.add_entry("DPF gereinigt", km=182000, when="2026-09-01")
    report = ScanReport(created_at="2026-11-08T10:00:00", vehicle=None, port="p", protocol="x")
    assert "Wartungs-Logbuch" in format_scan_for_prompt(report, Settings())
    html = render_report(report)
    assert "Wartungs-Logbuch" in html and "182.000" in html


def test_run_logbook_cli() -> None:
    console, buffer = _console()
    args = argparse.Namespace(text=None, km=None, date=None, cost=None)
    assert scan_cli.run_logbook(args, console) == 0
    assert "Logbuch ist leer" in buffer.getvalue()

    console, buffer = _console()
    args = argparse.Namespace(text="Zahnriemen", km=190000, date="2026-11-01", cost=899.0)
    assert scan_cli.run_logbook(args, console) == 0
    out = buffer.getvalue()
    assert "Eingetragen" in out and "190.000" in out and "899.00" in out

    console, buffer = _console()
    args = argparse.Namespace(text="x", km=None, date="morgen", cost=None)
    assert scan_cli.run_logbook(args, console) == 2


def test_tools_dispatch_logbook(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tools, "ensure_local_dirs", lambda: None)
    monkeypatch.setattr(tools, "run_logbook", lambda args, console: 13)
    assert tools.main(["logbook", "Ölwechsel", "--km", "185000"]) == 13
