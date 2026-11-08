from __future__ import annotations

from datetime import date
from io import StringIO

import pytest
from fastapi.testclient import TestClient
from rich.console import Console

from open_mechanic import maintenance as m
from open_mechanic import scan_cli, tools
from open_mechanic.ai.scan_diagnose import format_scan_for_prompt
from open_mechanic.api import create_app
from open_mechanic.fullscan import PhaseResult, ScanReport, save_scan
from open_mechanic.local_store import VehicleProfile, save_vehicle_profile
from open_mechanic.logbook import LogEntry, add_entry
from open_mechanic.settings import Settings

TODAY = date(2026, 11, 8)
H = {"X-Open-Mechanic": "1"}


def test_defaults_and_persistence() -> None:
    names = [i.name for i in m.load_intervals()]
    assert names[0] == "Ölwechsel" and "Bremsflüssigkeit" in names
    m.save_intervals([m.Interval("Öl", ["öl"], 10000, 12)])
    assert m.load_intervals() == [m.Interval("Öl", ["öl"], 10000, 12)]

    m.MAINTENANCE_PATH.write_text(
        '[{"name": "X", "km": -5, "months": "zwei"}, {"keywords": []}, 7, {"name": "Y", "keywords": ["  ", "AB"]}]',
        encoding="utf-8",
    )
    assert m.load_intervals() == [
        m.Interval("X", ["x"], None, None),
        m.Interval("Y", ["ab"], None, None),
    ]
    m.MAINTENANCE_PATH.write_text('{"kein": "array"}', encoding="utf-8")
    assert m.load_intervals() == []


def test_add_months_clamps_day() -> None:
    assert m._add_months(date(2026, 1, 31), 1) == date(2026, 2, 28)
    assert m._add_months(date(2026, 11, 15), 14) == date(2028, 1, 15)


def test_interval_status_states() -> None:
    oil = m.Interval("Ölwechsel", ["ölwechsel"], 15000, 12)
    entries = [
        LogEntry("2026-01-10", "Ölwechsel 5W-30", 175000),
        LogEntry("2026-03-01", "Reifen", 176000),
    ]
    assert m.interval_status(oil, entries, 180000, TODAY)["state"] == "ok"
    assert m.interval_status(oil, entries, 189000, TODAY)["state"] == "soon"
    status = m.interval_status(oil, entries, 191000, TODAY)
    assert (
        status["state"] == "overdue" and status["km_left"] == -1000 and status["due_km"] == 190000
    )
    # date can make it due even if km are fine
    late = m.interval_status(oil, entries, 176000, date(2027, 1, 20))
    assert late["state"] == "overdue" and late["due_date"] == "2027-01-10"
    assert m.interval_status(oil, entries, 176000, date(2026, 12, 20))["state"] == "soon"
    assert m.interval_status(oil, [], 1, TODAY)["state"] == "unknown"
    # no km on the entry / unknown current km -> only the date counts
    no_km = [LogEntry("2026-10-01", "ölwechsel", None)]
    assert m.interval_status(oil, no_km, None, TODAY)["km_left"] is None
    km_only = m.Interval("Zahnriemen", ["zahnriemen"], 150000, None)
    assert (
        m.interval_status(km_only, [LogEntry("2020-01-01", "Zahnriemen", 100000)], None, TODAY)[
            "state"
        ]
        == "unknown"
    )


def test_current_mileage_sources() -> None:
    assert m.current_mileage() == (None, None)
    save_vehicle_profile(VehicleProfile(2016, "VW", "Passat", 185000))
    assert m.current_mileage() == (185000, "Fahrzeugprofil")
    add_entry("Reifen", km=186000, when="2026-10-01")
    assert m.current_mileage() == (186000, "Logbuch 2026-10-01")
    save_scan(
        ScanReport(
            created_at="2026-11-08T10:00:00",
            vehicle=None,
            port="p",
            protocol="x",
            phases=[
                PhaseResult(
                    "idle", "Leerlauf", "", 1, 1, {"ODOMETER": {"max": 187432.4}, "RPM": {}}, [], []
                )
            ],
        )
    )
    assert m.current_mileage() == (187432, "Scan 2026-11-08")
    from open_mechanic.regen import save_trip

    save_trip({"started_at": "2026-11-09T08:00:00", "end_km": 187460.2, "distance_km": 27}, [])
    save_trip({"started_at": "2026-11-09T09:00:00", "distance_km": 1}, [])
    assert m.current_mileage() == (187460, "Fahrt 2026-11-09")


def test_overview_prompt_and_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    save_vehicle_profile(VehicleProfile(2016, "VW", "Passat", 191000))
    add_entry("Ölwechsel", km=175000, when="2026-01-10")
    add_entry("Luftfilter", km=162000, when="2025-11-20")
    overview = m.maintenance_overview(TODAY)
    states = {i["name"]: i["state"] for i in overview["items"]}
    assert states["Ölwechsel"] == "overdue" and states["Luftfilter"] == "soon"
    text = m.format_maintenance_for_prompt(overview)
    assert (
        text is not None
        and "Ölwechsel: ÜBERFÄLLIG (-1.000 km" in text
        and "Luftfilter: bald fällig" in text
    )
    assert m.format_maintenance_for_prompt({"items": [{"state": "ok"}]}) is None

    report = ScanReport(created_at="2026-11-08T10:00:00", vehicle=None, port="p", protocol="x")
    assert "Wartungsstatus" in format_scan_for_prompt(report, Settings())

    buffer = StringIO()
    assert scan_cli.run_service(Console(file=buffer, width=200)) == 0
    out = buffer.getvalue()
    assert (
        "191.000 km" in out
        and "überfällig" in out
        and "190.000 km" in out
        and "nicht im Logbuch" in out
    )

    monkeypatch.setattr(tools, "ensure_local_dirs", lambda: None)
    monkeypatch.setattr(tools, "run_service", lambda console: 31)
    assert tools.main(["service"]) == 31


def test_service_cli_without_mileage() -> None:
    buffer = StringIO()
    scan_cli.run_service(Console(file=buffer, width=200))
    assert "unbekannt" in buffer.getvalue()


def test_cockpit_maintenance_api() -> None:
    client = TestClient(create_app())
    data = client.get("/api/control/maintenance").json()
    assert data["intervals"][0]["name"] == "Ölwechsel" and data["current_km"] is None
    assert client.get("/api/control/status").json()["maintenance_due"] == 0

    body = {
        "intervals": [
            {"name": " Öl ", "km": 10000, "months": 12, "keywords": [" Ölwechsel ", ""]},
            {"name": "TÜV", "months": 24},
        ]
    }
    data = client.post("/api/control/maintenance", json=body, headers=H).json()
    assert data["intervals"] == [
        {"name": "Öl", "keywords": ["ölwechsel"], "km": 10000, "months": 12},
        {"name": "TÜV", "keywords": ["tüv"], "km": None, "months": 24},
    ]
    assert (
        client.post(
            "/api/control/maintenance", json={"intervals": [{"name": "", "km": 1}]}, headers=H
        ).status_code
        == 422
    )

    add_entry("Ölwechsel", km=1000, when="2020-01-01")
    assert client.get("/api/control/status").json()["maintenance_due"] == 1
