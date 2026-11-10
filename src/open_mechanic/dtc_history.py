"""Fault code history: when did a code first appear, when did it vanish, how often did it return.

Sporadic faults are hard to catch. Every successful read of the fault memory
(scan, cockpit "Fehlercodes lesen") is recorded as a *sighting*. A code that is
present opens an *episode*; when a later read no longer reports it, the episode
is closed. More than one episode means the fault came back.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from open_mechanic.local_store import LOCAL_DATA_DIR

HISTORY_PATH = LOCAL_DATA_DIR / "dtc_history.json"


def load_history() -> dict[str, dict[str, Any]]:
    try:
        payload = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return (
        {k: v for k, v in payload.items() if isinstance(v, dict)}
        if isinstance(payload, dict)
        else {}
    )


def record_codes(
    codes: list[dict[str, Any]], km: int | None = None, when: datetime | None = None
) -> None:
    """Record one complete read of the fault memory (an empty list = memory is clear)."""
    stamp = (when or datetime.now()).isoformat(timespec="seconds")
    history = load_history()
    present = {str(c.get("code", "")).upper(): str(c.get("status", "")) for c in codes}
    present.pop("", None)
    for code, status in present.items():
        entry = history.setdefault(
            code, {"first_seen": stamp, "last_seen": stamp, "sightings": 0, "episodes": []}
        )
        entry["last_seen"], entry["status"] = stamp, status
        entry["sightings"] = int(entry.get("sightings", 0)) + 1
        episodes = entry["episodes"]
        if not episodes or episodes[-1].get("end") is not None:
            episodes.append({"start": stamp, "start_km": km, "end": None, "end_km": None})
    for code, entry in history.items():
        if code in present:
            continue
        episodes = entry.get("episodes") or []
        if episodes and episodes[-1].get("end") is None:
            episodes[-1]["end"], episodes[-1]["end_km"] = stamp, km
    LOCAL_DATA_DIR.mkdir(parents=True, exist_ok=True)
    HISTORY_PATH.write_text(
        json.dumps(history, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8"
    )


def summarize() -> list[dict[str, Any]]:
    """One row per code, active ones first, then by most recent sighting."""
    rows: list[dict[str, Any]] = []
    for code, entry in load_history().items():
        episodes = entry.get("episodes") or []
        rows.append(
            {
                "code": code,
                "first_seen": entry.get("first_seen"),
                "last_seen": entry.get("last_seen"),
                "sightings": entry.get("sightings", 0),
                "episodes": len(episodes),
                "returned": max(len(episodes) - 1, 0),
                "active": bool(episodes) and episodes[-1].get("end") is None,
                "status": entry.get("status"),
                "last_end": next((e["end"] for e in reversed(episodes) if e.get("end")), None),
            }
        )
    rows.sort(key=lambda r: str(r["last_seen"]), reverse=True)
    rows.sort(key=lambda r: not r["active"])
    return rows


def format_history_for_prompt(rows: list[dict[str, Any]]) -> str | None:
    if not rows:
        return None
    lines = ["Fehlercode-Verlauf (alle bisherigen Auslesungen):"]
    for row in rows[:12]:
        state = (
            "aktuell aktiv" if row["active"] else f"zuletzt weg seit {str(row['last_end'])[:10]}"
        )
        again = f", {row['returned']}x wiedergekommen" if row["returned"] else ""
        lines.append(f"  - {row['code']}: erstmals {str(row['first_seen'])[:10]}, {state}{again}")
    return "\n".join(lines)
