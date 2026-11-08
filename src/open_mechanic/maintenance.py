"""Maintenance reminders: service intervals checked against the logbook and the odometer.

The last time a job was done is taken from the logbook (entries whose text
contains one of the interval's keywords). The current mileage comes from the
highest of: vehicle profile, odometer PID in saved scans, logbook entries.
Default intervals are typical values - adjust them to your manufacturer's plan.
"""

from __future__ import annotations

import calendar
import json
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any

from open_mechanic.local_store import LOCAL_DATA_DIR, load_vehicle_profile
from open_mechanic.logbook import LogEntry, load_logbook

MAINTENANCE_PATH = LOCAL_DATA_DIR / "maintenance.json"
SOON_KM = 1500
SOON_DAYS = 30


@dataclass
class Interval:
    name: str
    keywords: list[str] = field(default_factory=list)
    km: int | None = None
    months: int | None = None


DEFAULT_INTERVALS: list[Interval] = [
    Interval(
        "Ölwechsel",
        ["ölwechsel", "oelwechsel", "motoröl", "öl gewechselt", "öl und filter"],
        15000,
        12,
    ),
    Interval("Innenraumfilter", ["innenraumfilter", "pollenfilter"], 15000, 12),
    Interval("Luftfilter", ["luftfilter"], 30000, 24),
    Interval("Kraftstofffilter", ["kraftstofffilter", "dieselfilter"], 60000, 48),
    Interval("Bremsflüssigkeit", ["bremsflüssigkeit", "bremsfluessigkeit"], None, 24),
    Interval("Zahnriemen", ["zahnriemen"], 150000, 120),
]


def load_intervals() -> list[Interval]:
    try:
        payload = json.loads(MAINTENANCE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return [Interval(i.name, list(i.keywords), i.km, i.months) for i in DEFAULT_INTERVALS]
    intervals: list[Interval] = []
    for item in payload if isinstance(payload, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            continue
        keywords = [str(k).lower() for k in item.get("keywords") or [] if str(k).strip()]
        km, months = item.get("km"), item.get("months")
        intervals.append(
            Interval(
                item["name"],
                keywords or [item["name"].lower()],
                km if isinstance(km, int) and km > 0 else None,
                months if isinstance(months, int) and months > 0 else None,
            )
        )
    return intervals


def save_intervals(intervals: list[Interval]) -> None:
    LOCAL_DATA_DIR.mkdir(parents=True, exist_ok=True)
    MAINTENANCE_PATH.write_text(
        json.dumps([asdict(i) for i in intervals], indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def current_mileage() -> tuple[int | None, str | None]:
    """Best known odometer reading and where it came from."""
    from open_mechanic.trends import load_all_scans

    candidates: list[tuple[int, str]] = []
    profile = load_vehicle_profile()
    if profile is not None and profile.mileage:
        candidates.append((profile.mileage, "Fahrzeugprofil"))
    for report in load_all_scans():
        for phase in report.phases:
            odo = phase.channels.get("ODOMETER", {}).get("max")
            if isinstance(odo, int | float):
                candidates.append((int(odo), f"Scan {report.created_at[:10]}"))
    for entry in load_logbook():
        if entry.km is not None:
            candidates.append((entry.km, f"Logbuch {entry.date}"))
    from open_mechanic.regen import load_trips

    for trip in load_trips():
        end_km = trip.get("end_km")
        if isinstance(end_km, int | float):
            candidates.append((int(end_km), f"Fahrt {str(trip.get('started_at', ''))[:10]}"))
    if not candidates:
        return None, None
    km, source = max(candidates, key=lambda item: item[0])
    return km, source


def _add_months(start: date, months: int) -> date:
    month_index = start.month - 1 + months
    year, month = start.year + month_index // 12, month_index % 12 + 1
    return date(year, month, min(start.day, calendar.monthrange(year, month)[1]))


def last_done(interval: Interval, entries: list[LogEntry]) -> LogEntry | None:
    matches = [e for e in entries if any(k in e.text.lower() for k in interval.keywords)]
    return matches[-1] if matches else None


def interval_status(
    interval: Interval, entries: list[LogEntry], km_now: int | None, today: date | None = None
) -> dict[str, Any]:
    today = today or date.today()
    entry = last_done(interval, entries)
    result: dict[str, Any] = {
        "name": interval.name,
        "km_interval": interval.km,
        "months_interval": interval.months,
        "last_date": entry.date if entry else None,
        "last_km": entry.km if entry else None,
        "due_km": None,
        "km_left": None,
        "due_date": None,
        "days_left": None,
        "state": "unknown",
    }
    if entry is None:
        return result
    states: list[str] = []
    if interval.km and entry.km is not None:
        result["due_km"] = entry.km + interval.km
        if km_now is not None:
            result["km_left"] = result["due_km"] - km_now
            states.append(
                "overdue"
                if result["km_left"] < 0
                else "soon"
                if result["km_left"] <= SOON_KM
                else "ok"
            )
    if interval.months:
        due = _add_months(date.fromisoformat(entry.date), interval.months)
        result["due_date"] = due.isoformat()
        result["days_left"] = (due - today).days
        states.append(
            "overdue"
            if result["days_left"] < 0
            else "soon"
            if result["days_left"] <= SOON_DAYS
            else "ok"
        )
    for state in ("overdue", "soon", "ok"):
        if state in states:
            result["state"] = state
            break
    return result


def maintenance_overview(today: date | None = None) -> dict[str, Any]:
    km_now, source = current_mileage()
    entries = load_logbook()
    return {
        "current_km": km_now,
        "km_source": source,
        "items": [interval_status(i, entries, km_now, today) for i in load_intervals()],
    }


def format_maintenance_for_prompt(overview: dict[str, Any]) -> str | None:
    relevant = [i for i in overview["items"] if i["state"] in {"overdue", "soon"}]
    if not relevant:
        return None
    labels = {"overdue": "ÜBERFÄLLIG", "soon": "bald fällig"}
    lines = ["Wartungsstatus (laut Logbuch und Intervallen):"]
    for item in relevant:
        parts = []
        if item["km_left"] is not None:
            parts.append(f"{item['km_left']:+,} km".replace(",", "."))
        if item["days_left"] is not None:
            parts.append(f"{item['days_left']:+} Tage")
        lines.append(f"  - {item['name']}: {labels[item['state']]} ({', '.join(parts)})")
    return "\n".join(lines)
