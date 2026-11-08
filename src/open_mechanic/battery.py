"""Battery test via the adapter's voltage measurement (ELM327 ``ATRV``).

``ATRV`` measures the voltage at the OBD socket itself, so it works with the
engine off. Three guided steps:

1. **Ruhespannung** - engine off (ideally > 1 h after the last drive)
2. **Anlassen** - sample quickly while the engine is cranked; the lowest value counts
3. **Ladespannung** - engine running at idle; checks the alternator

Thresholds are common rules of thumb for 12 V lead-acid/AGM batteries. Sampling
over Wi-Fi/Bluetooth is only a few readings per second, so a very short crank
dip may be missed - treat the crank value as a guide.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

import obd

from open_mechanic.local_store import LOCAL_DATA_DIR

BATTERY_PATH = LOCAL_DATA_DIR / "battery.json"
STEPS = ("rest", "crank", "charge")
STEP_SECONDS = {"rest": 3.0, "crank": 10.0, "charge": 5.0}
STEP_TITLES = {"rest": "Ruhespannung", "crank": "Anlassen", "charge": "Ladespannung"}
STEP_INSTRUCTIONS = {
    "rest": "Motor aus, Zündung an (nicht starten). Am besten 1 Stunde nach der letzten Fahrt.",
    "crank": "Messung starten, dann innerhalb von 10 Sekunden den Motor starten.",
    "charge": "Motor läuft im Leerlauf, Verbraucher (Licht, Gebläse) aus.",
}


def read_voltage(raw: Any) -> float | None:
    try:
        response = raw.query(obd.commands.ELM_VOLTAGE, force=True)
    except Exception:
        return None
    if response is None or response.is_null():
        return None
    value = getattr(response.value, "magnitude", response.value)
    return round(float(value), 2) if isinstance(value, int | float) else None


def sample_voltage(
    raw: Any,
    seconds: float,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    interval: float = 0.05,
) -> list[float]:
    values: list[float] = []
    start = clock()
    while True:
        value = read_voltage(raw)
        if value is not None:
            values.append(value)
        if clock() - start >= seconds:
            return values
        sleep(interval)


def evaluate(step: str, values: list[float]) -> dict[str, Any]:
    if not values:
        return {
            "step": step,
            "state": "fail",
            "text": "Keine Spannung gemessen - Adapter/Zündung prüfen.",
        }
    average = round(sum(values) / len(values), 2)
    low = min(values)
    result: dict[str, Any] = {
        "step": step,
        "samples": len(values),
        "avg": average,
        "min": low,
        "max": max(values),
    }
    if step == "rest":
        result["value"] = average
        if average >= 12.6:
            result |= {"state": "good", "text": "Batterie voll geladen."}
        elif average >= 12.4:
            result |= {"state": "ok", "text": "Gut geladen (ca. 75 %)."}
        elif average >= 12.2:
            result |= {
                "state": "warn",
                "text": "Nur ca. 50 % - Batterie nachladen, längere Fahrt hilft.",
            }
        else:
            result |= {
                "state": "bad",
                "text": "Batterie leer oder defekt - laden und erneut prüfen.",
            }
        if average > 12.9:
            result["text"] += (
                " Hinweis: kurz nach der Fahrt ist der Wert durch Oberflächenladung zu hoch."
            )
    elif step == "crank":
        result["value"] = low
        if max(values) - low < 0.5:
            result |= {
                "state": "warn",
                "text": "Kein Anlass-Einbruch erkannt - wurde der Motor während der Messung gestartet?",
            }
        elif low >= 10.0:
            result |= {"state": "good", "text": "Startleistung gut."}
        elif low >= 9.6:
            result |= {
                "state": "warn",
                "text": "Grenzwertig - Batterie bei Kälte im Auge behalten.",
            }
        else:
            result |= {
                "state": "bad",
                "text": "Spannung bricht stark ein - Batterie schwach oder Anlasser prüfen.",
            }
    else:
        result["value"] = average
        if average > 15.0:
            result |= {
                "state": "bad",
                "text": "Überladung - Laderegler/Lichtmaschine prüfen lassen.",
            }
        elif average >= 13.6:
            result |= {"state": "good", "text": "Lichtmaschine lädt."}
        elif average >= 13.2:
            result |= {
                "state": "warn",
                "text": "Eher niedrige Ladespannung. Bei Fahrzeugen mit intelligentem Energiemanagement "
                "(z. B. BlueMotion/EfficientDynamics) kann das normal sein.",
            }
        else:
            result |= {
                "state": "bad",
                "text": "Lichtmaschine lädt nicht oder kaum - prüfen lassen.",
            }
    return result


def run_step(raw: Any, step: str, **sampling: Any) -> dict[str, Any]:
    simulate = getattr(raw, "simulate_battery", None)
    if callable(simulate):
        simulate(step)
    return evaluate(step, sample_voltage(raw, STEP_SECONDS[step], **sampling))


def load_history() -> list[dict[str, Any]]:
    try:
        payload = json.loads(BATTERY_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return [item for item in payload if isinstance(item, dict)] if isinstance(payload, list) else []


def save_result(results: dict[str, dict[str, Any]]) -> dict[str, Any]:
    entry = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        **{
            step: {k: results[step].get(k) for k in ("value", "state", "text")}
            for step in STEPS
            if step in results
        },
    }
    history = [*load_history(), entry]
    LOCAL_DATA_DIR.mkdir(parents=True, exist_ok=True)
    BATTERY_PATH.write_text(
        json.dumps(history, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return entry


def format_battery_for_prompt(history: list[dict[str, Any]]) -> str | None:
    if not history:
        return None
    last = history[-1]
    parts = [
        f"{STEP_TITLES[step]} {last[step]['value']} V ({last[step]['state']})"
        for step in STEPS
        if isinstance(last.get(step), dict) and last[step].get("value") is not None
    ]
    if not parts:
        return None
    return f"Letzter Batterie-Test {last['created_at'][:10]}: " + ", ".join(parts)
