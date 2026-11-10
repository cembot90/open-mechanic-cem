from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from open_mechanic import autolog, regen
from open_mechanic.api import create_app
from open_mechanic.api.control import ControlSession
from open_mechanic.sensors import SensorDef

H = {"X-Open-Mechanic": "1"}


def _session() -> tuple[TestClient, ControlSession]:
    session = ControlSession(runner=lambda job: job(), loop_runner=lambda job: None)
    return TestClient(create_app(control=session)), session


def test_settings_roundtrip() -> None:
    assert autolog.load_settings() == {"enabled": False, "port": None}
    autolog.save_settings(enabled=True, port="127.0.0.1:35000")
    assert autolog.load_settings() == {"enabled": True, "port": "127.0.0.1:35000"}
    autolog.save_settings(enabled=False)
    assert autolog.load_settings() == {"enabled": False, "port": "127.0.0.1:35000"}  # port kept
    autolog.save_settings()
    autolog.save_settings(port="")
    autolog.shared_file("auto.json").write_text('{"enabled": "ja", "port": 5}', encoding="utf-8")
    assert autolog.load_settings() == {"enabled": False, "port": None}
    autolog.shared_file("auto.json").write_text("[1]", encoding="utf-8")
    assert autolog.load_settings()["enabled"] is False
    autolog.shared_file("auto.json").write_text("{kaputt", encoding="utf-8")
    assert autolog.load_settings()["enabled"] is False


def test_cockpit_toggle_and_remembered_port() -> None:
    client, session = _session()
    assert client.get("/api/control/auto").json()["enabled"] is False
    assert (
        client.post("/api/control/auto", json={"enabled": True}, headers=H).json()["enabled"]
        is True
    )
    assert client.get("/api/control/status").json()["auto"]["enabled"] is True
    client.post("/api/control/connect", json={"port": "sim://dpf"}, headers=H)
    assert autolog.load_settings()["port"] == "sim://dpf"  # the working adapter is remembered


def test_tick_full_cycle() -> None:
    client, session = _session()
    assert autolog.tick(session, 0.0) == "off"
    autolog.save_settings(enabled=True, port="sim://regen")

    assert autolog.tick(session, 100.0) == "connecting"
    assert session.state == "connected"  # inline runner finished the connect
    assert autolog.tick(session, 101.0) == "idle" or session.drive is not None

    session.disconnect()
    assert autolog.tick(session, 105.0) == "waiting"  # retry back-off (last try 100 s)
    assert autolog.tick(session, 130.0) == "connecting"
    assert session.state == "connected"

    raw: Any = session.connection.get_connection()  # type: ignore[union-attr]
    original = raw._handlers["RPM"]
    raw._handlers["RPM"] = lambda: 0.0 * original().units
    assert autolog.tick(session, 131.0) == "idle"  # engine off -> nothing happens
    assert session.drive is None
    raw._handlers["RPM"] = original
    assert autolog.tick(session, 132.0) == "started" and session.drive is not None
    assert autolog.tick(session, 133.0) == "busy"  # already recording
    session.stop_drive()


def test_tick_busy_failures_and_lost_adapter(monkeypatch: Any) -> None:
    client, session = _session()
    autolog.save_settings(enabled=True, port="sim://healthy")
    session.job = {"running": True}
    assert autolog.tick(session, 0.0) == "busy"
    session.job = {"running": False}

    from fastapi import HTTPException

    def refuse(port: Any) -> None:
        raise HTTPException(status_code=409, detail="x")

    with monkeypatch.context() as patch:
        patch.setattr(session, "connect", refuse)
        assert autolog.tick(session, 1000.0) == "busy"

    assert autolog.tick(session, 2000.0) == "connecting"
    session.sensors = [s for s in session.sensors if s.name != "RPM"]
    assert autolog.tick(session, 2001.0) == "no-rpm"
    session.sensors = [
        SensorDef(
            "RPM", "Drehzahl", session.connection and __import__("obd").commands.RPM, "standard"
        )
    ]  # type: ignore[arg-type]

    raw: Any = session.connection.get_connection()  # type: ignore[union-attr]
    raw._handlers.pop("RPM")
    results = [autolog.tick(session, 3000.0 + i) for i in range(3)]
    assert results == ["miss", "miss", "lost"]
    assert session.state == "disconnected" and "antwortet nicht mehr" in session.message
    assert session.connection is None

    session.drop_connection("nochmal")  # dropping twice is harmless


def test_start_background_runs_ticks_and_survives_errors(monkeypatch: Any) -> None:
    session = ControlSession(loop_runner=lambda job: job())
    calls: list[int] = []

    def fake_tick(s: Any, now: float) -> str:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("kaputt")
        s.bg_running = False
        return "idle"

    monkeypatch.setattr(autolog, "tick", fake_tick)
    session.start_background(interval=0)
    assert len(calls) == 2 and "Automatik: kaputt" in session.message
    session.start_background(interval=0)  # restart works after stopping
    session.bg_running = True
    session.start_background()  # already running -> no second loop
    session.stop_background()
    assert session.bg_running is False


def test_trip_ends_and_next_one_starts_automatically() -> None:
    client, session = _session()
    autolog.save_settings(enabled=True, port="sim://regen")
    autolog.tick(session, 0.0)
    assert autolog.tick(session, 1.0) == "started"
    session.drive_tick(1000.0)
    raw: Any = session.connection.get_connection()  # type: ignore[union-attr]
    original = raw._handlers["RPM"]
    raw._handlers["RPM"] = lambda: 0.0 * original().units
    session.drive_tick(1030.0)
    session.drive_tick(1100.0)  # engine off for over a minute -> trip stored
    assert session.drive is None and len(regen.load_trips()) == 1
    raw._handlers["RPM"] = original
    assert autolog.tick(session, 1200.0) == "started"  # next drive begins without a click


def test_tick_start_refused_counts_as_busy(monkeypatch: Any) -> None:
    from fastapi import HTTPException

    client, session = _session()
    autolog.save_settings(enabled=True, port="sim://regen")
    autolog.tick(session, 0.0)

    def refuse() -> None:
        raise HTTPException(status_code=409, detail="x")

    with monkeypatch.context() as patch:
        patch.setattr(session, "start_drive", refuse)
        assert autolog.tick(session, 1.0) == "busy"
