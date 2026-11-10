from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from open_mechanic import regen
from open_mechanic.ai.scan_diagnose import format_scan_for_prompt
from open_mechanic.api import create_app
from open_mechanic.api.control import ControlSession
from open_mechanic.fullscan import ScanReport
from open_mechanic.settings import Settings

H = {"X-Open-Mechanic": "1"}
predict = regen.predict_next_regen


def trip(start: float, end: float, km: float, regens: int = 0) -> dict[str, Any]:
    return {
        "trigger_start": start,
        "trigger_end": end,
        "distance_km": km,
        "regens": regens,
        "end_km": 1000,
    }


def test_no_data() -> None:
    result = predict([], [], None)
    assert (
        result["km_left"] is None
        and result["level"] == "unknown"
        and "zu wenig Daten" in result["text"]
    )
    # trigger data but too little distance to learn a rate
    assert predict([], [trip(10, 12, 5)], 1000)["km_left"] is None


def test_loading_rate_prediction_levels_and_confidence() -> None:
    loading = [
        trip(20, 30, 40),
        trip(30, 40, 40),
        trip(40, 50, 40),
        trip(50, 60, 40),
        trip(60, 70, 40),
    ]
    regens = [{"trigger_start": 90.0}, {"trigger_start": 100.0}]
    result = predict(regens, loading, None)  # rate 0.25 %/km, now 70, threshold median 95 -> 100 km
    assert (result["method"], result["km_left"], result["confidence"], result["threshold"]) == (
        "beladung",
        100,
        "hoch",
        95,
    )
    assert (
        result["level"] == "soon"
        and "100 km" in result["text"]
        and "längere Fahrt" in result["text"]
    )
    assert predict(regens, loading[:3], None)["confidence"] == "mittel"
    assert predict(regens, [trip(20, 30, 25), trip(30, 40, 25)], None)["confidence"] == "niedrig"
    assert "grobe Schätzung" in predict(regens, [trip(20, 30, 25), trip(30, 40, 25)], None)["text"]

    far = predict(
        [], loading, None, current_trigger=30.0
    )  # default threshold 100, live trigger wins
    assert far["km_left"] == 280 and far["level"] == "ok" and "Längere Fahrt" not in far["text"]
    due = predict([], loading, None, current_trigger=120.0)
    assert due["km_left"] < 0 and due["level"] == "soon" and "jederzeit" in due["text"]
    # trips with regenerations or falling trigger do not count as loading
    noisy = loading + [
        trip(80, 20, 50),
        trip(10, 90, 50, regens=1),
        {"trigger_start": None},
        trip(10, 10, 0.5),
    ]
    # only the clean trips set the rate (0.25 %/km); the current value is given explicitly
    assert predict(regens, noisy, None, current_trigger=70.0)["km_left"] == 100


def test_distance_fallback() -> None:
    regens = [
        {"start_km": 1000.0, "end_km": 1010.0},
        {"start_km": 1400.0, "end_km": 1410.0},
        {"start_km": 1800.0, "end_km": 1810.0},
    ]
    result = predict(regens, [], 2100.0)
    assert (result["method"], result["km_left"], result["confidence"]) == (
        "abstand",
        110,
        "niedrig",
    )
    assert predict(regens, [], None)["km_left"] is None
    assert predict(regens[:1], [], 2000.0)["km_left"] is None
    assert predict([{"start_km": 1000.0}, {"start_km": 1400.0}], [], 2000.0)["km_left"] is None


def test_stats_prompt_and_status_use_forecast() -> None:
    for start, end in ((20, 30), (30, 40), (40, 50)):
        regen.save_trip({**trip(start, end, 40), "short_trip": False}, [])
    stats = regen.regen_stats()
    assert stats["forecast"]["method"] == "beladung"
    text = regen.format_regen_for_prompt(stats)
    assert text is not None and "Vorhersage nächste Regeneration: ca." in text
    report = ScanReport(created_at="2026-11-08T10:00:00", vehicle=None, port="p", protocol="x")
    assert "Vorhersage nächste Regeneration" in format_scan_for_prompt(report, Settings())

    session = ControlSession(runner=lambda job: job())
    client = TestClient(create_app(control=session))
    status = client.get("/api/control/status").json()
    assert status["regen_forecast"]["km_left"] == stats["forecast"]["km_left"]
    first = session._forecast_cache
    client.get("/api/control/status")
    assert session._forecast_cache is first  # unchanged files -> cached
    data = client.get("/api/control/regen").json()
    assert data["stats"]["forecast"]["method"] == "beladung"
    regen.save_trip({**trip(50, 60, 40), "short_trip": False}, [])
    client.get("/api/control/status")
    assert session._forecast_cache is not first  # new trip -> recomputed


def test_live_trigger_overrides_during_drive() -> None:
    session = ControlSession(runner=lambda job: job(), loop_runner=lambda job: None)
    client = TestClient(create_app(control=session))
    for start, end in ((20, 30), (30, 40), (40, 50)):
        regen.save_trip({**trip(start, end, 40), "short_trip": False}, [])
    client.post("/api/control/connect", json={"port": "sim://dpf"}, headers=H)
    client.post("/api/control/drive/start", json={}, headers=H)
    session.drive_tick(1000.0)  # simulator reports trigger 86 %
    forecast = client.get("/api/control/status").json()["regen_forecast"]
    assert forecast["current"] == 86.0 and forecast["level"] == "soon"
