"""Maintenance logbook: services and repairs as context for the diagnosis.

"DPF cleaned 8,000 km ago" or "new O2 sensor last month" changes how readings
should be judged, so the most recent entries are sent to Claude with every
diagnosis and shown in the HTML report.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import date

from open_mechanic.local_store import LOCAL_DATA_DIR

LOGBOOK_PATH = LOCAL_DATA_DIR / "logbook.json"


@dataclass(frozen=True)
class LogEntry:
    date: str
    text: str
    km: int | None = None
    cost: float | None = None


def load_logbook() -> list[LogEntry]:
    try:
        payload = json.loads(LOGBOOK_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    entries: list[LogEntry] = []
    for item in payload if isinstance(payload, list) else []:
        if (
            isinstance(item, dict)
            and isinstance(item.get("text"), str)
            and isinstance(item.get("date"), str)
        ):
            km = item.get("km")
            cost = item.get("cost")
            entries.append(
                LogEntry(
                    date=item["date"],
                    text=item["text"],
                    km=km if isinstance(km, int) else None,
                    cost=float(cost) if isinstance(cost, int | float) else None,
                )
            )
    return sorted(entries, key=lambda entry: (entry.date, entry.km or 0))


def add_entry(
    text: str, km: int | None = None, when: str | None = None, cost: float | None = None
) -> LogEntry:
    entry_date = when or date.today().isoformat()
    date.fromisoformat(entry_date)  # validates YYYY-MM-DD, raises ValueError otherwise
    entry = LogEntry(date=entry_date, text=text.strip(), km=km, cost=cost)
    entries = [*load_logbook(), entry]
    LOCAL_DATA_DIR.mkdir(parents=True, exist_ok=True)
    LOGBOOK_PATH.write_text(
        json.dumps([asdict(e) for e in entries], indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return entry


def format_logbook_for_prompt(entries: list[LogEntry], limit: int = 15) -> str | None:
    if not entries:
        return None
    lines = ["Wartungs-Logbuch (neueste zuletzt):"]
    for entry in entries[-limit:]:
        km = ", " + f"{entry.km:,} km".replace(",", ".") if entry.km is not None else ""
        lines.append(f"  - {entry.date}{km}: {entry.text}")
    return "\n".join(lines)
