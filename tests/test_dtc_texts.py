from __future__ import annotations

from collections.abc import Iterator
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

from open_mechanic import dtc_texts, scan_cli
from open_mechanic.ai.scan_diagnose import DIAGNOSIS_SCHEMA, ScanDiagnosis
from open_mechanic.fullscan import ScanReport
from open_mechanic.report_html import render_report
from tests.test_scan_cli import DIAGNOSIS, _FakeEngine


@pytest.fixture
def in_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OBD_PORT", raising=False)
    yield tmp_path


def test_cache_roundtrip_and_bad_files(in_tmp: Path) -> None:
    assert dtc_texts.load_dtc_texts() == {}
    texts = dtc_texts.remember_dtc_texts(
        [{"code": "p2002", "meaning": "DPF-Wirkungsgrad zu niedrig"}, {"code": "", "meaning": "x"}]
    )
    assert texts == {"P2002": "DPF-Wirkungsgrad zu niedrig"}
    assert dtc_texts.german_text("P2002") == "DPF-Wirkungsgrad zu niedrig"
    assert dtc_texts.german_text("P0001", "Unknown code") == "Unknown code"

    dtc_texts.DTC_TEXTS_PATH.write_text("[1, 2]", encoding="utf-8")
    assert dtc_texts.load_dtc_texts() == {}
    dtc_texts.DTC_TEXTS_PATH.write_text("{kaputt", encoding="utf-8")
    assert dtc_texts.load_dtc_texts() == {}


def test_schema_requires_explanations() -> None:
    assert "dtc_explanations" in DIAGNOSIS_SCHEMA["required"]


def _diag(**extra: Any) -> ScanDiagnosis:
    return ScanDiagnosis.from_dict(DIAGNOSIS | extra)


def test_diagnosis_remembers_and_shows_explanations(in_tmp: Path) -> None:
    report = ScanReport(
        created_at="2026-11-08T10:00:00",
        vehicle=None,
        port="sim://dpf",
        protocol="sim",
        dtcs=[{"code": "P2002", "status": "confirmed", "description": "Unknown code"}],
    )
    engine = _FakeEngine(
        result=_diag(
            dtc_explanations=[
                {"code": "P2002", "meaning": "Partikelfilter-Wirkungsgrad unter Schwellwert"}
            ]
        )
    )
    buffer = StringIO()
    assert scan_cli.diagnose_report(report, Console(file=buffer, width=200), engine) == 0  # type: ignore[arg-type]
    assert "Fehlercodes erklärt" in buffer.getvalue()
    assert dtc_texts.german_text("P2002") == "Partikelfilter-Wirkungsgrad unter Schwellwert"

    html = render_report(report)
    assert "Partikelfilter-Wirkungsgrad unter Schwellwert" in html
    report.diagnosis = None
    assert "Partikelfilter-Wirkungsgrad" in render_report(report)  # from the cache


def test_scan_shows_cached_meaning(in_tmp: Path) -> None:
    import argparse

    dtc_texts.remember_dtc_texts([{"code": "P2002", "meaning": "DPF zu"}])
    buffer = StringIO()
    args = argparse.Namespace(
        port="sim://dpf",
        protocol=None,
        baudrate=115200,
        timeout=1.0,
        phases="idle",
        duration=0.0,
        drive_duration=0.0,
        notes=None,
        no_ai=True,
        yes=True,
    )
    assert scan_cli.run_scan(args, Console(file=buffer, width=200), None) == 0
    assert "P2002: DPF zu" in buffer.getvalue()


def test_diagnosis_without_explanations_keeps_cache_untouched(in_tmp: Path) -> None:
    report = ScanReport(created_at="2026-11-08T10:00:00", vehicle=None, port="p", protocol="x")
    buffer = StringIO()
    assert scan_cli.diagnose_report(report, Console(file=buffer), _FakeEngine(result=_diag())) == 0  # type: ignore[arg-type]
    assert not dtc_texts.DTC_TEXTS_PATH.exists()
