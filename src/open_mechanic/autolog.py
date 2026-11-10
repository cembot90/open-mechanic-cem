"""Hands-free drive logging: connect when the adapter is reachable, record when the engine runs.

Opt-in (cockpit → Einstellungen → Automatik). While ``open-mechanic serve`` runs,
a background check every few seconds does the following - read-only, nothing is
ever written to the car:

1. not connected -> try the last used adapter (or auto-detect), at most every 20 s
2. connected, engine speed above 400 rpm -> start the drive logger
3. adapter stops answering (unplugged, car off for good) -> disconnect, retry later

The running drive logger ends the trip by itself when the engine has been off for a minute.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import HTTPException

from open_mechanic.sensors import read_sensor
from open_mechanic.vehicles import shared_file

RETRY_S = 20.0
ENGINE_ON_RPM = 400.0
MAX_MISSES = 3


def load_settings() -> dict[str, Any]:
    try:
        payload = json.loads(shared_file("auto.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        payload = {}
    payload = payload if isinstance(payload, dict) else {}
    port = payload.get("port")
    return {
        "enabled": payload.get("enabled") is True,
        "port": port if isinstance(port, str) else None,
    }


def save_settings(enabled: bool | None = None, port: str | None = None) -> dict[str, Any]:
    settings = load_settings()
    if enabled is not None:
        settings["enabled"] = enabled
    if port:
        settings["port"] = port
    shared_file("auto.json").write_text(json.dumps(settings) + "\n", encoding="utf-8")
    return settings


def tick(session: Any, now: float) -> str:
    """One check; returns what happened (useful for tests and the status line)."""
    if not load_settings()["enabled"]:
        return "off"
    if session.drive is not None or session.scan is not None or session.job.get("running"):
        return "busy"
    if session.state != "connected":
        if now - session.auto_last_try < RETRY_S:
            return "waiting"
        session.auto_last_try = now
        try:
            session.connect(load_settings()["port"])
        except HTTPException:
            return "busy"
        return "connecting"
    sensor = next((s for s in session.sensors if s.name == "RPM"), None)
    if sensor is None:
        return "no-rpm"
    raw = session.connection.get_connection()
    with session.lock:
        reading = read_sensor(raw, sensor).get("RPM")
    if reading is None:
        session.auto_misses += 1
        if session.auto_misses >= MAX_MISSES:
            session.auto_misses = 0
            session.drop_connection("Adapter antwortet nicht mehr - warte auf erneute Verbindung")
            return "lost"
        return "miss"
    session.auto_misses = 0
    if isinstance(reading.value, int | float) and reading.value > ENGINE_ON_RPM:
        try:
            session.start_drive()
        except HTTPException:
            return "busy"
        return "started"
    return "idle"
