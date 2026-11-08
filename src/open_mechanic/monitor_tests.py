"""Mode 06: on-board monitor test results with their limits.

The engine ECU continuously tests catalyst, O2 sensors, EGR, particulate
filter, misfire... and stores each result together with a min/max limit.
A test that passes but sits close to its limit often reveals a problem long
before the check-engine light comes on. Only available on CAN vehicles
(most cars from ~2008 on).
"""

from __future__ import annotations

from typing import Any

from open_mechanic.sensors import normalize_value

NEAR_LIMIT_PERCENT = 10.0


def _quantity(raw: Any) -> tuple[float | None, str | None]:
    reading = normalize_value(raw)
    value = reading.value if isinstance(reading.value, float) else None
    return value, reading.unit


def margin_percent(value: float, low: float, high: float) -> float | None:
    """Distance to the nearest limit as a share of the allowed range (0 = on the limit)."""
    span = high - low
    if span <= 0:
        return None
    return round(min(value - low, high - value) / span * 100.0, 1)


def read_monitor_tests(conn: Any) -> list[dict[str, Any]]:
    commands = sorted(
        (
            cmd
            for cmd in conn.supported_commands
            if getattr(cmd, "mode", None) == 6 and not cmd.name.startswith("MIDS_")
        ),
        key=lambda cmd: (cmd.pid or 0, cmd.name),
    )
    rows: list[dict[str, Any]] = []
    for cmd in commands:
        try:
            response = conn.query(cmd)
        except Exception:
            continue
        if response is None or response.is_null() or response.value is None:
            continue
        for test in getattr(response.value, "tests", []):
            value, unit = _quantity(test.value)
            low, _ = _quantity(test.min)
            high, _ = _quantity(test.max)
            if value is None or low is None or high is None:
                continue
            name = test.name if test.name and test.name != "Unknown" else f"TID_{test.tid:02X}"
            rows.append(
                {
                    "monitor": cmd.name,
                    "monitor_desc": cmd.desc,
                    "test": name,
                    "test_desc": test.desc if test.desc and test.desc != "Unknown" else None,
                    "value": value,
                    "min": low,
                    "max": high,
                    "unit": unit,
                    "passed": bool(test.passed),
                    "margin_percent": margin_percent(value, low, high),
                }
            )
    return rows


def is_near_limit(row: dict[str, Any]) -> bool:
    margin = row.get("margin_percent")
    return bool(row.get("passed")) and margin is not None and margin < NEAR_LIMIT_PERCENT


def format_monitor_tests_for_prompt(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "Mode-06-Prüfergebnisse: keine (Fahrzeug liefert keine oder kein CAN)"
    failed = [row for row in rows if not row.get("passed")]
    near = [row for row in rows if is_near_limit(row)]
    lines = [
        f"Mode-06-Prüfergebnisse: {len(rows)} Tests, {len(failed)} nicht bestanden, "
        f"{len(near)} knapp an der Grenze (< {NEAR_LIMIT_PERCENT:g} % Abstand)"
    ]
    for label, group in (("NICHT BESTANDEN", failed), ("knapp", near)):
        for row in group:
            unit = f" {row['unit']}" if row.get("unit") else ""
            lines.append(
                f"  [{label}] {row['monitor']} / {row['test']}: {row['value']:g}{unit} "
                f"(Grenzen {row['min']:g} … {row['max']:g})"
            )
    return "\n".join(lines)
