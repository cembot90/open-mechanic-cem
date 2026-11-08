from __future__ import annotations

import argparse
from io import StringIO
from typing import Any

from fastapi.testclient import TestClient
from rich.console import Console

from open_mechanic import scan_cli
from open_mechanic.ai.scan_diagnose import DIAGNOSIS_SCHEMA, ScanDiagnosis
from open_mechanic.api import create_app
from open_mechanic.dtc_texts import remember_dtc_texts
from open_mechanic.fullscan import SCANS_DIR, ScanReport, save_scan
from open_mechanic.logbook import add_entry
from open_mechanic.workshop import render_workshop
from tests.test_scan_cli import DIAGNOSIS

FULL: dict[str, Any] = DIAGNOSIS | {
    "urgency": "soon",
    "dtc_explanations": [{"code": "P2002", "meaning": "DPF-Wirkungsgrad unter Schwellwert"}],
    "workshop_questions": ["Wurde eine Regeneration versucht?"],
    "workshop_checks": ["Differenzdruck mit Tester gegenprüfen"],
    "verify_before_replacing": ["DPF erst nach Differenzdruckmessung tauschen"],
}


def _report(**overrides: Any) -> ScanReport:
    report = ScanReport(
        created_at="2026-11-08T10:15:00",
        vehicle={"year": 2016, "make": "VW", "model": "Passat <TDI>", "mileage": 187000},
        port="p",
        protocol="ISO 15765-4",
        vin="WVWZZZ3CZGE123456",
        sensor_count=31,
        notes="Leistungsverlust & Rauch",
        dtcs=[
            {"code": "P2002", "status": "confirmed", "description": "Unknown code"},
            {"code": "P0401", "status": "pending", "description": "Unknown code"},
        ],
        diagnosis=FULL,
    )
    for key, value in overrides.items():
        setattr(report, key, value)
    return report


def test_schema_and_dataclass_have_workshop_fields() -> None:
    for key in ("workshop_questions", "workshop_checks", "verify_before_replacing"):
        assert key in DIAGNOSIS_SCHEMA["required"]
    assert ScanDiagnosis.from_dict(DIAGNOSIS).workshop_questions == []  # older diagnoses still load


def test_render_full_workshop_page() -> None:
    remember_dtc_texts([{"code": "P0401", "meaning": "AGR-Durchfluss zu gering"}])
    add_entry("DPF gereinigt", km=180000, when="2026-01-01")
    add_entry("Ölwechsel", when="2026-02-01")
    html = render_workshop(_report())
    assert "Passat &lt;TDI&gt;" in html and "187.000 km" in html and "VIN WVWZZZ3CZGE123456" in html
    assert "Leistungsverlust &amp; Rauch" in html
    assert "<td>gespeichert</td>" in html and "<td>anstehend</td>" in html
    assert "DPF-Wirkungsgrad unter Schwellwert" in html and "AGR-Durchfluss zu gering" in html
    assert "Bitte prüfen" in html and "Meine Fragen" in html and "Vor einem Teiletausch" in html
    assert "Erhöhte Drehzahl im Stand" in html and "Auffällige Messwerte" in html
    assert "Wartungshistorie" in html and "180.000" in html
    assert "window.print()" in html and "@page { size: A4" in html


def test_render_minimal_workshop_page() -> None:
    html = render_workshop(
        _report(vehicle=None, vin=None, notes=None, dtcs=[], diagnosis=None, phases=[])
    )
    assert (
        "<h1>Fahrzeug</h1>" in html
        and "Keine Fehlercodes" in html
        and "noch keine KI-Auswertung" in html
    )
    assert "Wartungshistorie" not in html and "Anlass" not in html
    sparse = FULL | {
        "workshop_checks": [],
        "workshop_questions": [],
        "verify_before_replacing": [],
        "notable_readings": [],
        "likely_causes": [],
    }
    html = render_workshop(_report(diagnosis=sparse))
    assert (
        "Bitte prüfen" not in html
        and "Vor einem Teiletausch" not in html
        and "Mögliche Ursachen" not in html
    )
    custom = FULL | {
        "notable_readings": [
            {"sensor": "X", "phase": "custom", "observation": "o", "assessment": "a"}
        ]
    }
    assert "<td>custom</td>" in render_workshop(_report(diagnosis=custom))


def test_workshop_route_and_cli() -> None:
    report = _report()
    report.path = SCANS_DIR / "scan-1.json"
    save_scan(report)
    (SCANS_DIR / "scan-broken.json").write_text("{", encoding="utf-8")
    client = TestClient(create_app())
    assert "Werkstatt-Unterlagen" in client.get("/scans/scan-1.json/werkstatt").text
    assert client.get("/scans/scan-broken.json/werkstatt").status_code == 422
    assert client.get("/scans/nix.json/werkstatt").status_code == 404

    buffer = StringIO()
    args = argparse.Namespace(file=report.path, out=None, open=False, werkstatt=True)
    assert scan_cli.run_report(args, Console(file=buffer, width=200)) == 0
    assert (SCANS_DIR / "scan-1-werkstatt.html").exists()
