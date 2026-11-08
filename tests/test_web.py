from __future__ import annotations

import argparse
from io import StringIO
from typing import Any

import pytest
from fastapi.testclient import TestClient
from rich.console import Console

from open_mechanic import scan_cli, tools
from open_mechanic.api import create_app
from open_mechanic.fullscan import SCANS_DIR, PhaseResult, ScanReport, csv_text, save_scan


def _report(
    created_at: str, delta: float, name: str, diagnosis: dict[str, Any] | None = None
) -> ScanReport:
    channels = {
        "DPF_BANK1_DELTA": {"unit": "kPa", "min": delta, "avg": delta, "max": delta, "count": 1},
        "ZERO": {
            "unit": None,
            "min": 0.0,
            "avg": 0.0 if delta < 5 else 2.0,
            "max": 2.0,
            "count": 1,
        },
    }
    report = ScanReport(
        created_at=created_at,
        vehicle={"year": 2016, "make": "VW", "model": "Passat"},
        port="sim://dpf",
        protocol="sim",
        dtcs=[{"code": "P2002", "status": "confirmed", "description": "x"}],
        phases=[
            PhaseResult(
                "revved",
                "Erhöhte Drehzahl im Stand",
                created_at,
                1.0,
                1,
                channels,
                [],
                [{"t": 0.0, "DPF_BANK1_DELTA": delta}],
            )
        ],
        diagnosis=diagnosis,
    )
    report.path = SCANS_DIR / name
    return report


def test_index_empty() -> None:
    client = TestClient(create_app())
    response = client.get("/scans")
    assert response.status_code == 200
    assert "Noch keine Scans" in response.text
    assert client.get("/api/scans").json() == []


def test_index_reports_csv_and_json() -> None:
    save_scan(_report("2026-10-15T10:00:00", 4.0, "scan-20261015-100000.json"))
    save_scan(
        _report("2026-11-08T10:00:00", 6.0, "scan-20261108-100000.json", {"severity": "critical"})
    )
    (SCANS_DIR / "scan-broken.json").write_text("{", encoding="utf-8")
    client = TestClient(create_app())

    index = client.get("/scans").text
    assert "2026-11-08 10:00:00" in index and "Kritisch" in index and "unlesbar" in index
    assert "Veränderungen seit 2026-10-15" in index
    assert "Erhöhte Drehzahl im Stand – DPF Differenzdruck: 4 → 6 kPa (+50.0 %)" in index
    assert "(neu)" in index
    assert '<span class="muted">keine</span>' in index

    report = client.get("/scans/scan-20261108-100000.json")
    assert report.status_code == 200 and "<h1>2016 VW Passat</h1>" in report.text

    csv = client.get("/scans/scan-20261108-100000.json/csv")
    assert csv.headers["content-type"].startswith("text/csv")
    assert "scan-20261108-100000.csv" in csv.headers["content-disposition"]
    assert csv.text.splitlines() == ["phase;t;DPF_BANK1_DELTA", "revved;0.0;6.0"]

    scans = client.get("/api/scans").json()
    assert [s["file"] for s in scans] == ["scan-20261015-100000.json", "scan-20261108-100000.json"]
    assert scans[1]["severity"] == "critical" and scans[1]["dtcs"] == ["P2002"]

    assert client.get("/scans/scan-broken.json").status_code == 422
    assert client.get("/scans/scan-broken.json/csv").status_code == 422
    assert client.get("/scans/gibtsnicht.json").status_code == 404
    assert client.get("/scans/..%2F..%2Fetc%2Fpasswd").status_code == 404
    assert client.get("/scans/scan-20261108-100000.csv").status_code == 404


def test_index_without_changes() -> None:
    save_scan(_report("2026-10-15T10:00:00", 4.0, "scan-1.json"))
    save_scan(_report("2026-11-08T10:00:00", 4.0, "scan-2.json"))
    assert "Keine nennenswerten" in TestClient(create_app()).get("/scans").text


def test_csv_text_matches_export(tmp_path: Any) -> None:
    from open_mechanic.fullscan import export_csv

    report = _report("2026-11-08T10:00:00", 6.0, "scan-x.json")
    out = export_csv(report, tmp_path / "x.csv")
    assert out.read_text(encoding="utf-8") == csv_text(report)


def test_run_serve(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    opened: list[str] = []
    monkeypatch.setattr("webbrowser.open", opened.append)
    buffer = StringIO()
    console = Console(file=buffer, width=200)
    args = argparse.Namespace(port=9999, open=True)
    assert scan_cli.run_serve(args, console, runner=lambda app, **kw: calls.append(kw)) == 0
    assert calls == [{"host": "127.0.0.1", "port": 9999, "log_level": "warning"}]
    assert opened == ["http://127.0.0.1:9999/"]
    assert "http://127.0.0.1:9999/" in buffer.getvalue()


def test_run_serve_without_api_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    monkeypatch.setitem(sys.modules, "uvicorn", None)
    buffer = StringIO()
    assert scan_cli.run_serve(argparse.Namespace(port=1, open=False), Console(file=buffer)) == 1
    assert ".[api]" in buffer.getvalue()


def test_tools_dispatch_serve(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tools, "ensure_local_dirs", lambda: None)
    monkeypatch.setattr(tools, "run_serve", lambda args, console: 14)
    assert tools.main(["serve"]) == 14


def test_markup_in_hints_is_shown_literally(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    from open_mechanic import doctor

    monkeypatch.setitem(sys.modules, "bleak", None)
    buffer = StringIO()
    assert (
        scan_cli.run_ble_scan(argparse.Namespace(timeout=0.1), Console(file=buffer, width=200)) == 1
    )
    assert ".[ble]" in buffer.getvalue()

    monkeypatch.setattr(
        doctor,
        "run_checks",
        lambda **kw: [
            doctor.CheckResult("Paket bleak", doctor.WARN, 'fehlt - pip install -e ".[ble]"')
        ],
    )
    buffer = StringIO()
    scan_cli.run_check(
        argparse.Namespace(no_api=True, ble=False, live=False, port=None),
        Console(file=buffer, width=200),
    )
    assert ".[ble]" in buffer.getvalue()
