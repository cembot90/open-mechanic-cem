from __future__ import annotations

from datetime import datetime
from io import StringIO

import pytest
from fastapi.testclient import TestClient
from rich.console import Console

from open_mechanic import dtc_history as h
from open_mechanic import scan_cli, tools
from open_mechanic.ai.scan_diagnose import format_scan_for_prompt
from open_mechanic.api import create_app
from open_mechanic.api.control import ControlSession
from open_mechanic.dtc_texts import remember_dtc_texts
from open_mechanic.fullscan import ScanReport
from open_mechanic.settings import Settings

H = {"X-Open-Mechanic": "1"}


def d(day: int) -> datetime:
    return datetime(2026, 10, day, 12, 0)


def test_episodes_open_close_and_return() -> None:
    assert (
        h.load_history() == {} and h.summarize() == [] and h.format_history_for_prompt([]) is None
    )
    h.record_codes(
        [{"code": "p2002", "status": "pending"}, {"code": "", "status": "x"}], km=1000, when=d(1)
    )
    h.record_codes([{"code": "P2002", "status": "confirmed"}], km=1100, when=d(2))
    rows = h.summarize()
    assert rows[0]["code"] == "P2002" and rows[0]["active"] and rows[0]["sightings"] == 2
    assert (
        rows[0]["status"] == "confirmed"
        and rows[0]["returned"] == 0
        and rows[0]["last_end"] is None
    )

    h.record_codes([], km=1200, when=d(3))  # fault memory clear -> episode closed
    row = h.summarize()[0]
    assert not row["active"] and row["last_end"].startswith("2026-10-03") and row["episodes"] == 1
    h.record_codes([], km=1210, when=d(4))  # nothing changes for an already closed episode
    assert h.load_history()["P2002"]["episodes"][0]["end_km"] == 1200

    h.record_codes(
        [{"code": "P2002", "status": "pending"}, {"code": "P0401", "status": "pending"}], when=d(5)
    )
    rows = h.summarize()
    assert [r["code"] for r in rows] == ["P2002", "P0401"] or [r["code"] for r in rows] == [
        "P0401",
        "P2002",
    ]
    p2002 = next(r for r in rows if r["code"] == "P2002")
    assert p2002["returned"] == 1 and p2002["active"] and p2002["last_end"].startswith("2026-10-03")


def test_summary_order_and_prompt() -> None:
    h.record_codes([{"code": "P0001", "status": "pending"}], when=d(1))
    h.record_codes([{"code": "P0002", "status": "pending"}], when=d(2))  # P0001 closes
    h.record_codes(
        [{"code": "P0002", "status": "pending"}, {"code": "P0001", "status": "pending"}], when=d(3)
    )
    h.record_codes([{"code": "P0002", "status": "pending"}], when=d(4))  # P0001 closes again
    rows = h.summarize()
    assert [r["code"] for r in rows] == ["P0002", "P0001"]  # active first
    text = h.format_history_for_prompt(rows)
    assert (
        text is not None
        and "P0001: erstmals 2026-10-01, zuletzt weg seit 2026-10-04, 1x wiedergekommen" in text
    )
    assert "P0002: erstmals 2026-10-02, aktuell aktiv" in text
    report = ScanReport(created_at="2026-11-08T10:00:00", vehicle=None, port="p", protocol="x")
    assert "Fehlercode-Verlauf" in format_scan_for_prompt(report, Settings())
    h.HISTORY_PATH.write_text("[1]", encoding="utf-8")
    assert h.load_history() == {}
    h.HISTORY_PATH.write_text("{kaputt", encoding="utf-8")
    assert h.load_history() == {}
    h.HISTORY_PATH.write_text('{"X": 5, "P1": {}}', encoding="utf-8")
    assert [r["code"] for r in h.summarize()] == ["P1"]


def test_scan_and_cockpit_record_codes() -> None:
    session = ControlSession(runner=lambda job: job())
    client = TestClient(create_app(control=session))
    assert client.get("/api/control/dtc-history").json() == []
    client.post("/api/control/connect", json={"port": "sim://dpf"}, headers=H)
    client.post("/api/control/scan/start", json={}, headers=H)  # records P2002 (+ odometer)
    first = h.load_history()["P2002"]
    assert first["episodes"][0]["start_km"] == 187432
    remember_dtc_texts([{"code": "P2002", "meaning": "DPF Wirkungsgrad"}])
    client.get("/api/control/codes")
    rows = client.get("/api/control/dtc-history").json()
    assert (
        rows[0]["code"] == "P2002"
        and rows[0]["sightings"] == 2
        and rows[0]["meaning"] == "DPF Wirkungsgrad"
    )
    client.post("/api/control/scan/phase", json={"phase": "idle", "duration": 1}, headers=H)
    client.post("/api/control/scan/finish", headers=H)
    client.post("/api/control/disconnect", json={}, headers=H)

    client.post("/api/control/connect", json={"port": "sim://healthy"}, headers=H)
    assert client.get("/api/control/codes").json() == []
    assert client.get("/api/control/dtc-history").json()[0]["active"] is False


def test_odometer_helper_and_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    boom = SimpleNamespace(query=lambda c, force=False: (_ for _ in ()).throw(RuntimeError("x")))
    assert scan_cli._odometer_km(boom) is None
    assert scan_cli._odometer_km(SimpleNamespace(query=lambda c, force=False: None)) is None
    text = SimpleNamespace(
        query=lambda c, force=False: SimpleNamespace(value="x", is_null=lambda: False)
    )
    assert scan_cli._odometer_km(text) is None

    buffer = StringIO()
    assert scan_cli.run_dtc_history(Console(file=buffer, width=200)) == 0
    assert "Noch keine Auslesungen" in buffer.getvalue()
    remember_dtc_texts([{"code": "P0001", "meaning": "Kraftstoffmengenregelung"}])
    h.record_codes([{"code": "P0001", "status": "pending"}], when=d(1))
    h.record_codes([], when=d(2))
    h.record_codes(
        [{"code": "P0001", "status": "pending"}, {"code": "P0002", "status": "pending"}], when=d(3)
    )
    buffer = StringIO()
    scan_cli.run_dtc_history(Console(file=buffer, width=200))
    out = buffer.getvalue()
    assert "Kraftstoffmengenregelung" in out and "1x" in out and "aktiv" in out

    monkeypatch.setattr(tools, "ensure_local_dirs", lambda: None)
    monkeypatch.setattr(tools, "run_dtc_history", lambda console: 71)
    assert tools.main(["dtc-history"]) == 71
