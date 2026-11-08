"""DPF regeneration watch and drive logger.

While driving, open-mechanic samples a few channels every couple of seconds and
detects particulate-filter regenerations:

* **status** - the ECU reports "regeneration active" (standard PID 0x8B), or
* **temperature** - fallback: DPF inlet / exhaust temperature above 450 °C for
  more than a minute (marked as *suspected*).

A regeneration that ends after less than 8 minutes without a clear drop of the
regeneration trigger, or is cut short because the engine is switched off, is
counted as **aborted** - the most common cause of clogged filters (short trips).
Every drive is stored as a trip; together they give the regeneration interval,
the share of short trips and km since the last regeneration.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from open_mechanic.local_store import LOCAL_DATA_DIR

REGENS_PATH = LOCAL_DATA_DIR / "regens.json"
TRIPS_PATH = LOCAL_DATA_DIR / "trips.json"

STATUS_CHANNEL = "DIESEL_AFTERTREATMENT_DPF_REGEN_ACTIVE"
TRIGGER_CHANNEL = "DIESEL_AFTERTREATMENT_DPF_REGEN_TRIGGER"
TEMP_CHANNELS = ("DPF_TEMP_B1_INLET", "EGT_BANK1_S1", "EGT_BANK1_S2", "DPF_TEMP_B1_OUTLET")
HOT_START = 450.0
HOT_END = 380.0
HOLD_SECONDS = 60.0
MIN_COMPLETE_SECONDS = 8 * 60
TRIGGER_DROP = 30.0
SHORT_TRIP_KM = 10.0
WARM_COOLANT = 70.0

# Channels the drive logger samples (sensor names before flattening)
DRIVE_SENSORS = (
    "RPM",
    "SPEED",
    "COOLANT_TEMP",
    "CONTROL_MODULE_VOLTAGE",
    "ENGINE_LOAD",
    "BOOST_PRESSURE",
    "DPF_BANK1",
    "DPF_TEMP",
    "EGT_BANK1",
    "DIESEL_AFTERTREATMENT",
    "ODOMETER",
    "FUEL_RATE",
)


def _now_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts).isoformat(timespec="seconds")


def _value(readings: dict[str, Any], name: str) -> float | None:
    reading = readings.get(name)
    value = getattr(reading, "value", reading)
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


@dataclass
class RegenEvent:
    started_at: str
    ended_at: str
    duration_s: float
    method: str  # "status" | "temperatur"
    completed: bool
    reason: str
    start_km: float | None = None
    end_km: float | None = None
    trigger_start: float | None = None
    trigger_end: float | None = None
    max_temp: float | None = None


@dataclass
class RegenDetector:
    active: bool = False
    method: str | None = None
    since: float | None = None
    start_km: float | None = None
    trigger_start: float | None = None
    max_temp: float | None = None
    _hot_since: float | None = None
    _cool_since: float | None = None
    last_trigger: float | None = None
    last_temp: float | None = None
    events: list[RegenEvent] = field(default_factory=list)

    def _temperature(self, readings: dict[str, Any]) -> float | None:
        temps = [t for t in (_value(readings, c) for c in TEMP_CHANNELS) if t is not None]
        return max(temps) if temps else None

    def feed(self, ts: float, readings: dict[str, Any], km: float | None) -> RegenEvent | None:
        """Process one sample; returns an event when a regeneration ends."""
        status = _value(readings, STATUS_CHANNEL)
        temp = self._temperature(readings)
        trigger = _value(readings, TRIGGER_CHANNEL)
        if trigger is not None:
            self.last_trigger = trigger
        self.last_temp = temp
        if self.active and temp is not None:
            self.max_temp = max(self.max_temp or temp, temp)

        if status is not None:
            if status >= 1 and not self.active:
                self._start(ts, km, "status", temp)
            elif status < 1 and self.active and self.method == "status":
                return self._end(ts, km, None)
            return None

        if temp is None:
            return None
        if not self.active:
            if temp >= HOT_START:
                self._hot_since = self._hot_since if self._hot_since is not None else ts
                if ts - self._hot_since >= HOLD_SECONDS:
                    self._start(self._hot_since, km, "temperatur", temp)
            else:
                self._hot_since = None
            return None
        if temp < HOT_END:
            self._cool_since = self._cool_since if self._cool_since is not None else ts
            if ts - self._cool_since >= HOLD_SECONDS:
                return self._end(self._cool_since, km, None)
        else:
            self._cool_since = None
        return None

    def finish(self, ts: float, km: float | None) -> RegenEvent | None:
        """Trip ends (engine off / logger stopped) - a running regeneration is aborted."""
        if not self.active:
            return None
        return self._end(
            ts, km, "Motor abgestellt bzw. Aufzeichnung beendet während der Regeneration"
        )

    def _start(self, ts: float, km: float | None, method: str, temp: float | None) -> None:
        self.active, self.method, self.since = True, method, ts
        self.start_km, self.trigger_start, self.max_temp = km, self.last_trigger, temp
        self._hot_since = self._cool_since = None

    def _end(self, ts: float, km: float | None, forced_reason: str | None) -> RegenEvent:
        assert self.since is not None and self.method is not None
        duration = round(ts - self.since, 1)
        dropped = (
            self.trigger_start is not None
            and self.last_trigger is not None
            and self.trigger_start - self.last_trigger >= TRIGGER_DROP
        )
        if forced_reason is not None:
            completed, reason = False, forced_reason
        elif dropped or duration >= MIN_COMPLETE_SECONDS:
            completed, reason = True, "abgeschlossen"
        else:
            completed, reason = (
                False,
                f"nach {duration / 60:.1f} min beendet, Beladung kaum gesunken",
            )
        event = RegenEvent(
            started_at=_now_iso(self.since),
            ended_at=_now_iso(ts),
            duration_s=duration,
            method=self.method,
            completed=completed,
            reason=reason,
            start_km=self.start_km,
            end_km=km,
            trigger_start=self.trigger_start,
            trigger_end=self.last_trigger,
            max_temp=self.max_temp,
        )
        self.events.append(event)
        self.active, self.method, self.since = False, None, None
        self._cool_since = None
        return event

    def state(self, now: float) -> dict[str, Any]:
        return {
            "active": self.active,
            "method": self.method,
            "seconds": round(now - self.since) if self.active and self.since is not None else None,
            "temp": self.last_temp,
            "trigger": self.last_trigger,
        }


@dataclass
class Trip:
    started_at: float
    start_km: float | None = None
    last_km: float | None = None
    distance_km: float = 0.0
    duration_s: float = 0.0
    max_coolant: float | None = None
    max_speed: float | None = None
    samples: int = 0
    _last_ts: float | None = None

    def feed(self, ts: float, readings: dict[str, Any], km: float | None) -> None:
        speed = _value(readings, "SPEED")
        coolant = _value(readings, "COOLANT_TEMP")
        if km is not None:
            self.start_km = self.start_km if self.start_km is not None else km
            self.last_km = km
            self.distance_km = round(km - self.start_km, 1)
        elif speed is not None and self._last_ts is not None:
            self.distance_km = round(self.distance_km + speed * (ts - self._last_ts) / 3600.0, 2)
        if coolant is not None:
            self.max_coolant = max(self.max_coolant or coolant, coolant)
        if speed is not None:
            self.max_speed = max(self.max_speed or speed, speed)
        self._last_ts = ts
        self.duration_s = round(ts - self.started_at, 1)
        self.samples += 1

    def summary(self, regens: list[RegenEvent]) -> dict[str, Any]:
        return {
            "started_at": _now_iso(self.started_at),
            "duration_min": round(self.duration_s / 60, 1),
            "distance_km": self.distance_km,
            "start_km": self.start_km,
            "end_km": self.last_km,
            "max_coolant": self.max_coolant,
            "max_speed": self.max_speed,
            "short_trip": self.distance_km < SHORT_TRIP_KM
            or (self.max_coolant is not None and self.max_coolant < WARM_COOLANT),
            "regens": len(regens),
            "regens_aborted": sum(1 for r in regens if not r.completed),
        }


# --- storage & statistics -------------------------------------------------------------------
def _load(path: Any) -> list[dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return [item for item in payload if isinstance(item, dict)] if isinstance(payload, list) else []


def _append(path: Any, items: list[dict[str, Any]]) -> None:
    LOCAL_DATA_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps([*_load(path), *items], indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def load_regens() -> list[dict[str, Any]]:
    return _load(REGENS_PATH)


def load_trips() -> list[dict[str, Any]]:
    return _load(TRIPS_PATH)


def save_trip(trip: dict[str, Any], regens: list[RegenEvent]) -> None:
    _append(TRIPS_PATH, [trip])
    if regens:
        _append(REGENS_PATH, [asdict(r) for r in regens])


def regen_stats(current_km: float | None = None) -> dict[str, Any]:
    regens = load_regens()
    trips = load_trips()
    starts = [r["start_km"] for r in regens if isinstance(r.get("start_km"), int | float)]
    intervals = [b - a for a, b in zip(starts, starts[1:], strict=False) if b > a]
    last = regens[-1] if regens else None
    last_km = last.get("end_km") if last else None
    km_values = [float(t["end_km"]) for t in trips if isinstance(t.get("end_km"), int | float)]
    known = [*km_values, *([float(current_km)] if current_km is not None else [])]
    now_km = max(known) if known else None
    return {
        "count": len(regens),
        "completed": sum(1 for r in regens if r.get("completed")),
        "aborted": sum(1 for r in regens if not r.get("completed")),
        "avg_km_between": round(sum(intervals) / len(intervals)) if intervals else None,
        "last_regen": last,
        "km_since_last": round(now_km - last_km, 1)
        if isinstance(now_km, int | float) and isinstance(last_km, int | float)
        else None,
        "trips": len(trips),
        "short_trip_share": round(100 * sum(1 for t in trips if t.get("short_trip")) / len(trips))
        if trips
        else None,
        "total_km": round(sum(float(t.get("distance_km") or 0) for t in trips), 1),
    }


def format_regen_for_prompt(stats: dict[str, Any]) -> str | None:
    if not stats["trips"] and not stats["count"]:
        return None
    lines = [
        f"DPF-Regenerationen (Fahrt-Logger, {stats['trips']} Fahrten, {stats['total_km']} km): "
        f"{stats['count']} erkannt, davon {stats['aborted']} abgebrochen."
    ]
    if stats["avg_km_between"] is not None:
        lines.append(f"  Ø Abstand zwischen Regenerationen: {stats['avg_km_between']} km")
    if stats["km_since_last"] is not None:
        lines.append(f"  Seit der letzten Regeneration: {stats['km_since_last']} km")
    if stats["short_trip_share"] is not None:
        lines.append(
            f"  Anteil Kurzstrecken (< 10 km oder Motor nicht warm): {stats['short_trip_share']} %"
        )
    return "\n".join(lines)
