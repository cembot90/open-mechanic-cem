from __future__ import annotations

import argparse
from io import StringIO
from typing import Any

import pytest
from fastapi.testclient import TestClient
from rich.console import Console

from open_mechanic import regen, scan_cli, tools
from open_mechanic.ai.scan_diagnose import format_scan_for_prompt
from open_mechanic.api import create_app
from open_mechanic.api.control import ControlSession
from open_mechanic.fullscan import ScanReport
from open_mechanic.sensors import Reading
from open_mechanic.settings import Settings
from open_mechanic.simulator import SimulatedOBD

H = {"X-Open-Mechanic": "1"}


def r(**values: Any) -> dict[str, Reading]:
    return {k: Reading(v, None) for k, v in values.items()}


def test_status_based_regeneration_completed_by_trigger_drop() -> None:
    d = regen.RegenDetector()
    assert (
        d.feed(
            0,
            r(
                DIESEL_AFTERTREATMENT_DPF_REGEN_ACTIVE=0.0,
                DIESEL_AFTERTREATMENT_DPF_REGEN_TRIGGER=86.0,
            ),
            1000.0,
        )
        is None
    )
    d.feed(10, r(DIESEL_AFTERTREATMENT_DPF_REGEN_ACTIVE=1.0, DPF_TEMP_B1_INLET=600.0), 1000.2)
    assert d.state(70)["active"] is True and d.state(70)["seconds"] == 60
    d.feed(
        100,
        r(
            DIESEL_AFTERTREATMENT_DPF_REGEN_ACTIVE=1.0,
            DPF_TEMP_B1_INLET=640.0,
            DIESEL_AFTERTREATMENT_DPF_REGEN_TRIGGER=40.0,
        ),
        1001.0,
    )
    event = d.feed(
        200,
        r(DIESEL_AFTERTREATMENT_DPF_REGEN_ACTIVE=0.0, DIESEL_AFTERTREATMENT_DPF_REGEN_TRIGGER=20.0),
        1003.0,
    )
    assert event is not None and event.completed and event.method == "status"
    assert (
        event.trigger_start,
        event.trigger_end,
        event.max_temp,
        event.start_km,
        event.end_km,
    ) == (86.0, 20.0, 640.0, 1000.2, 1003.0)
    assert d.state(300)["active"] is False and d.finish(300, None) is None


def test_short_status_regeneration_is_aborted() -> None:
    d = regen.RegenDetector()
    d.feed(
        0,
        r(DIESEL_AFTERTREATMENT_DPF_REGEN_ACTIVE=1.0, DIESEL_AFTERTREATMENT_DPF_REGEN_TRIGGER=80.0),
        None,
    )
    event = d.feed(
        120,
        r(DIESEL_AFTERTREATMENT_DPF_REGEN_ACTIVE=0.0, DIESEL_AFTERTREATMENT_DPF_REGEN_TRIGGER=75.0),
        None,
    )
    assert event is not None and not event.completed and "2.0 min" in event.reason
    # long enough without trigger info counts as completed
    d.feed(1000, r(DIESEL_AFTERTREATMENT_DPF_REGEN_ACTIVE=1.0), None)
    assert d.feed(1000 + 9 * 60, r(DIESEL_AFTERTREATMENT_DPF_REGEN_ACTIVE=0.0), None).completed  # type: ignore[union-attr]


def test_temperature_fallback_and_engine_off_abort() -> None:
    d = regen.RegenDetector()
    d.feed(0, r(EGT_BANK1_S1=500.0), None)
    d.feed(30, r(EGT_BANK1_S1=300.0), None)  # dips -> resets
    d.feed(40, r(EGT_BANK1_S1=500.0), None)
    assert d.state(50)["active"] is False
    d.feed(101, r(EGT_BANK1_S1=520.0, DPF_TEMP_B1_INLET="kaputt"), None)
    assert d.active and d.method == "temperatur" and d.since == 40
    d.feed(110, {}, None)  # no temperature -> nothing happens
    d.feed(200, r(EGT_BANK1_S1=350.0), None)
    d.feed(230, r(EGT_BANK1_S1=500.0), None)  # back up -> cool timer resets
    d.feed(240, r(EGT_BANK1_S1=350.0), None)
    event = d.feed(300, r(EGT_BANK1_S1=340.0), None)
    assert event is not None and event.duration_s == 200 and not event.completed

    d.feed(400, r(DPF_TEMP_B1_INLET=600.0), None)
    d.feed(470, r(DPF_TEMP_B1_INLET=610.0), None)
    aborted = d.finish(500, 1234.0)
    assert aborted is not None and not aborted.completed and "Motor abgestellt" in aborted.reason
    assert len(d.events) == 2


def test_trip_distance_from_odometer_and_speed() -> None:
    t = regen.Trip(started_at=0)
    t.feed(0, r(SPEED=50.0, COOLANT_TEMP=40.0), 1000.0)
    t.feed(600, r(SPEED=100.0, COOLANT_TEMP=85.0), 1012.5)
    summary = t.summary([])
    assert (
        summary["distance_km"] == 12.5
        and summary["duration_min"] == 10
        and summary["max_coolant"] == 85
    )
    assert summary["short_trip"] is False and summary["max_speed"] == 100

    s = regen.Trip(started_at=0)
    s.feed(0, r(SPEED=60.0), None)
    s.feed(360, r(SPEED=60.0, COOLANT_TEMP=50.0), None)
    assert s.distance_km == 6.0 and s.summary([])["short_trip"] is True


def test_storage_stats_and_prompt() -> None:
    assert (
        regen.regen_stats()["count"] == 0
        and regen.format_regen_for_prompt(regen.regen_stats()) is None
    )
    events = [
        regen.RegenEvent(
            "2026-10-01T10:00:00",
            "2026-10-01T10:12:00",
            720,
            "status",
            True,
            "abgeschlossen",
            1000.0,
            1015.0,
        ),
        regen.RegenEvent(
            "2026-10-20T10:00:00",
            "2026-10-20T10:03:00",
            180,
            "status",
            False,
            "kurz",
            1300.0,
            1303.0,
        ),
    ]
    regen.save_trip({"distance_km": 40, "short_trip": False, "end_km": 1040}, events[:1])
    regen.save_trip({"distance_km": 5, "short_trip": True, "end_km": 1350.0}, events[1:])
    stats = regen.regen_stats()
    assert (stats["count"], stats["completed"], stats["aborted"]) == (2, 1, 1)
    assert stats["avg_km_between"] == 300 and stats["km_since_last"] == 47.0
    assert stats["short_trip_share"] == 50 and stats["total_km"] == 45
    assert regen.regen_stats(1400)["km_since_last"] == 97.0
    assert regen.regen_stats(1000)["km_since_last"] == 47.0  # a stale profile value never wins
    text = regen.format_regen_for_prompt(stats)
    assert (
        text is not None
        and "2 erkannt, davon 1 abgebrochen" in text
        and "Ø Abstand" in text
        and "50 %" in text
    )
    report = ScanReport(created_at="2026-11-08T10:00:00", vehicle=None, port="p", protocol="x")
    assert "DPF-Regenerationen (Fahrt-Logger" in format_scan_for_prompt(report, Settings())

    regen.TRIPS_PATH.write_text('{"x": 1}', encoding="utf-8")
    regen.REGENS_PATH.write_text("{kaputt", encoding="utf-8")
    assert regen.load_trips() == [] and regen.load_regens() == []
    minimal = {
        "count": 1,
        "aborted": 0,
        "trips": 0,
        "total_km": 0,
        "avg_km_between": None,
        "km_since_last": None,
        "short_trip_share": None,
        "avg_l_per_100": None,
        "style_score": None,
    }
    assert (
        regen.format_regen_for_prompt(minimal)
        == "DPF-Regenerationen (Fahrt-Logger, 0 Fahrten, 0 km): 1 erkannt, davon 0 abgebrochen."
    )


def test_simulator_regen_scenario() -> None:
    t = [0.0]
    sim = SimulatedOBD("regen", clock=lambda: t[0])
    assert sim.phase == "drive" and sim.regen_progress() is None and sim._regen_trigger() == 86.0
    t[0] = 55.0
    assert sim.regen_progress() == 0.5 and sim._regen_trigger() == 51.0
    t[0] = 100.0
    assert sim.regen_progress() is None and sim._regen_trigger() == 16.0 and sim._driven_km() > 2
    assert (
        SimulatedOBD("healthy").regen_progress() is None
        and SimulatedOBD("healthy")._driven_km() == 0
    )
    assert SimulatedOBD("lean")._regen_trigger() == 23.0


def _session() -> tuple[TestClient, ControlSession, list[float]]:
    session = ControlSession(runner=lambda job: job(), loop_runner=lambda job: None)
    client = TestClient(create_app(control=session))
    client.post("/api/control/connect", json={"port": "sim://regen"}, headers=H)
    t = [0.0]
    raw: Any = session.connection.get_connection()  # type: ignore[union-attr]
    raw._clock, raw._t0 = (lambda: t[0]), 0.0
    return client, session, t


def test_cockpit_drive_logger_detects_regeneration() -> None:
    client, session, t = _session()
    assert client.post("/api/control/drive/stop", headers=H).status_code == 409
    status = client.post("/api/control/drive/start", json={}, headers=H).json()
    assert status["drive"]["samples"] == 0
    assert client.post("/api/control/drive/start", json={}, headers=H).status_code == 409
    assert client.post("/api/control/scan/start", json={}, headers=H).status_code == 409  # busy

    for second in range(0, 120, 5):
        t[0] = float(second)
        session.drive_tick(1000.0 + second)
        if second == 40:
            state = client.get("/api/control/status").json()["drive"]
            assert state["regen"]["active"] is True and state["regen"]["method"] == "status"
            live = client.get("/api/control/live").json()
            assert live["source"] == "fahrt" and "RPM" in live["readings"]
    summary = client.post("/api/control/drive/stop", headers=H).json()
    assert summary["regens"] == 1 and summary["regens_aborted"] == 0 and summary["distance_km"] > 2

    data = client.get("/api/control/regen").json()
    assert data["stats"]["count"] == 1 and data["regens"][0]["trigger_start"] == 86.0
    assert data["trips"][0]["regens"] == 1
    assert client.get("/api/control/status").json()["last_trip"]["regens"] == 1


def test_engine_off_ends_trip_and_aborts_regen(monkeypatch: pytest.MonkeyPatch) -> None:
    client, session, t = _session()
    client.post("/api/control/drive/start", json={}, headers=H)
    t[0] = 30.0
    session.drive_tick(1000.0)  # regeneration running
    raw: Any = session.connection.get_connection()  # type: ignore[union-attr]
    original = raw._handlers["RPM"]
    raw._handlers["RPM"] = lambda: 0.0 * original().units
    session.drive_tick(1030.0)
    assert session.drive is not None
    session.drive_tick(1100.0)  # engine off > 60 s -> trip saved
    assert session.drive is None and session.last_trip["regens_aborted"] == 1  # type: ignore[index]
    session.drive_tick()  # no drive -> no-op


def test_disconnect_stops_logger_and_loop_survives_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    client, session, t = _session()
    client.post("/api/control/drive/start", json={}, headers=H)
    assert (
        client.post("/api/control/disconnect", json={}, headers=H).json()["state"] == "disconnected"
    )
    assert session.drive is None and len(regen.load_trips()) == 1

    calls: list[int] = []

    def tick() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("Bus weg")
        session.drive = None

    session.drive = {"x": 1}
    monkeypatch.setattr(session, "drive_tick", tick)
    session.drive_interval = 0
    session._drive_loop()
    assert len(calls) == 2 and "Bus weg" in session.message


def test_drive_and_regen_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    buffer = StringIO()
    assert scan_cli.run_regen(Console(file=buffer)) == 0
    assert "Noch keine Fahrten" in buffer.getvalue()

    t = [0.0]
    from open_mechanic import connection as connection_module
    from open_mechanic.simulator import scenario_from_port

    monkeypatch.setattr(
        connection_module,
        "open_simulator",
        lambda port: SimulatedOBD(scenario_from_port(port), clock=lambda: t[0]),
    )
    ticks = iter(range(0, 10_000, 5))

    def fake_sleep(_: float) -> None:
        t[0] += 5
        if t[0] > 130:
            raise KeyboardInterrupt

    args = argparse.Namespace(
        port="sim://regen", protocol=None, baudrate=115200, timeout=1.0, interval=5.0
    )
    buffer = StringIO()
    assert (
        scan_cli.run_drive(
            args,
            Console(file=buffer, width=200),
            sleep=fake_sleep,
            clock=lambda: float(next(ticks)),
        )
        == 0
    )
    out = buffer.getvalue()
    assert (
        "Fahrt gespeichert" in out
        and "1 Regeneration(en), davon 0 abgebrochen" in out
        and "abgeschlossen" in out
    )

    buffer = StringIO()
    assert scan_cli.run_regen(Console(file=buffer, width=200)) == 0
    assert "Regenerationen" in buffer.getvalue() and "abgebrochen: 0" in buffer.getvalue()

    args.port = "127.0.0.1:1"
    assert scan_cli.run_drive(args, Console(file=StringIO())) == 1

    monkeypatch.setattr(tools, "ensure_local_dirs", lambda: None)
    monkeypatch.setattr(tools, "run_drive", lambda args, console: 51)
    monkeypatch.setattr(tools, "run_regen", lambda console: 52)
    assert tools.main(["drive"]) == 51 and tools.main(["regen"]) == 52


def test_drive_text_shows_states() -> None:
    d = regen.RegenDetector()
    trip = regen.Trip(started_at=0)
    assert "Keine Regeneration" in scan_cli._drive_text(trip, d, 0).plain
    d.feed(
        0,
        r(
            DIESEL_AFTERTREATMENT_DPF_REGEN_ACTIVE=1.0,
            DPF_TEMP_B1_INLET=600.0,
            DIESEL_AFTERTREATMENT_DPF_REGEN_TRIGGER=70.0,
        ),
        None,
    )
    text = scan_cli._drive_text(trip, d, 90).plain
    assert "seit 1.5 min" in text and "600 °C" in text and "Beladung ~70 %" in text


def test_trip_fuel_and_style() -> None:
    t = regen.Trip(started_at=0)
    # 30 s at 60 km/h and 6 l/h, then hard braking, then a harsh start with high rpm
    for second, (speed, rpm) in enumerate([(60, 2000), (60, 2000), (60, 2000)]):
        t.feed(
            second * 10.0,
            r(
                SPEED=float(speed),
                RPM=float(rpm),
                FUEL_RATE=6.0,
                DIESEL_AFTERTREATMENT_DPF_REGEN_TRIGGER=40.0 + second,
            ),
            1000.0 + second * 0.17,
        )
    t.feed(
        35.0, r(SPEED=20.0, RPM=1500.0, FUEL_RATE=2.0), 1000.6
    )  # -40 km/h in 5 s = -2.2 m/s2 (not harsh)
    t.feed(36.0, r(SPEED=5.0, RPM=1200.0, FUEL_RATE=1.0), 1000.65)  # -15 km/h in 1 s = harsh brake
    t.feed(37.0, r(SPEED=0.0, RPM=800.0, FUEL_RATE=0.8), 1000.66)  # standing, idling
    t.feed(
        38.0, r(SPEED=30.0, RPM=3500.0, FUEL_RATE=9.0), 1000.67
    )  # +30 km/h in 1 s = harsh accel, high rpm
    t.feed(500.0, r(SPEED=30.0, RPM=3500.0), 1000.7)  # 462 s gap: not integrated
    style = t.style()
    assert style["harsh_brake"] == 1 and style["harsh_accel"] == 1
    assert style["fuel_l"] == pytest.approx(
        6 * 20 / 3600 + 2 * 5 / 3600 + 1 / 3600 + 0.8 / 3600 + 9 / 3600, abs=0.01
    )
    assert style["l_per_100km"] is None  # under 1 km driven
    assert style["trigger_start"] == 40.0 and style["trigger_end"] == 42.0
    assert style["high_rpm_pct"] == pytest.approx(100 * 1 / 500, abs=0.1) and style[
        "idle_pct"
    ] == pytest.approx(100 * 1 / 500, abs=0.1)
    assert style["style_score"] is not None and style["style_score"] < 100


def test_style_score_and_consumption_per_100km() -> None:
    calm = regen.Trip(started_at=0)
    for i in range(0, 700, 10):
        calm.feed(float(i), r(SPEED=80.0, RPM=2000.0, FUEL_RATE=5.0), 1000.0 + i * 80 / 3600)
    style = calm.style()
    assert style["style_score"] == 100 and style["l_per_100km"] == pytest.approx(6.3, abs=0.2)

    wild = regen.Trip(started_at=0)
    for i in range(0, 700, 2):
        wild.feed(
            float(i),
            r(SPEED=100.0 if i % 4 == 0 else 20.0, RPM=3800.0, FUEL_RATE=12.0),
            1000.0 + i * 0.01,
        )
    assert wild.style()["style_score"] < 40

    short = regen.Trip(started_at=0)
    short.feed(0.0, r(SPEED=1.0), None)
    assert (
        short.style()["style_score"] is None
        and short.style()["fuel_l"] is None
        and short.style()["high_rpm_pct"] == 0.0
    )
    empty = regen.Trip(started_at=0)
    assert empty.style()["idle_pct"] == 0.0


def test_stats_consumption_scores_and_advice() -> None:
    assert regen.driving_advice(regen.regen_stats()) == [
        "Noch zu wenige Fahrten für Hinweise - der Fahrt-Logger lernt mit jeder Fahrt dazu."
    ]
    for _ in range(4):
        regen.save_trip(
            {
                "distance_km": 5,
                "short_trip": True,
                "end_km": 1,
                "fuel_l": 0.5,
                "l_per_100km": 10.0,
                "style_score": 50,
            },
            [],
        )
    regen.save_trip(
        {
            "distance_km": 100,
            "short_trip": False,
            "end_km": 2,
            "fuel_l": 6.0,
            "l_per_100km": 6.0,
            "style_score": 90,
        },
        [],
    )
    stats = regen.regen_stats()
    assert stats["avg_l_per_100"] == pytest.approx(6.7, abs=0.1) and stats["style_score"] == 58
    assert stats["dpf_score"] == round(100 - 0.7 * 80)
    text = regen.format_regen_for_prompt(stats)
    assert (
        text is not None
        and "Verbrauch laut Fahrt-Logger" in text
        and "Fahrstil-Wertung Ø 58/100, DPF-Schonung 44/100" in text
    )
    advice = regen.driving_advice(stats | {"aborted": 1})
    assert (
        len(advice) == 3
        and "Kurzstrecken" in advice[0]
        and "abgebrochene" in advice[1]
        and "Fahrstil" not in advice[0]
    )
    assert regen.driving_advice(
        {"trips": 5, "short_trip_share": 10, "aborted": 0, "style_score": 80}
    ) == ["Fahrprofil unauffällig - weiter so."]
    # aborted regens lower the DPF score further
    regen.save_trip(
        {"distance_km": 20, "short_trip": False},
        [regen.RegenEvent("a", "b", 100, "status", False, "kurz")],
    )
    assert regen.regen_stats()["dpf_score"] < stats["dpf_score"]
