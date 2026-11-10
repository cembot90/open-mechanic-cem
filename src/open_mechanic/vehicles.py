"""Several vehicles, each with its own scans, logbook, DPF statistics and sensor packs.

Layout (relative to the working directory)::

    local_data/                  data of the ACTIVE vehicle (every module reads/writes here)
    local_vehicles/<id>/         data of the inactive vehicles
    local_vehicles/_shared/      data that belongs to the user, not to a car
                                 (API usage ledger, notification and auto-logger settings)
    local_vehicles/index.json    which vehicle is active and the names

Switching a vehicle swaps the folders with two renames, so all other modules keep
using the plain ``local_data/`` path. If the second rename fails, the first one
is rolled back.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

from open_mechanic.local_store import LOCAL_DATA_DIR, load_vehicle_profile

VEHICLES_DIR = Path("local_vehicles")
SHARED_DIR = VEHICLES_DIR / "_shared"
INDEX_PATH = VEHICLES_DIR / "index.json"
DEFAULT_ID = "fahrzeug-1"
_SLUG_RE = re.compile(r"[^a-z0-9]+")


class VehicleError(ValueError):
    pass


def shared_file(name: str) -> Path:
    SHARED_DIR.mkdir(parents=True, exist_ok=True)
    return SHARED_DIR / name


def _load_index() -> dict[str, Any]:
    try:
        payload = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    names = payload.get("names")
    return {
        "active": payload.get("active") if isinstance(payload.get("active"), str) else DEFAULT_ID,
        "names": {str(k): str(v) for k, v in names.items()} if isinstance(names, dict) else {},
    }


def _save_index(index: dict[str, Any]) -> None:
    VEHICLES_DIR.mkdir(parents=True, exist_ok=True)
    INDEX_PATH.write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _slug(text: str) -> str:
    return _SLUG_RE.sub("-", text.lower()).strip("-") or "fahrzeug"


def _label_from_dir(directory: Path, fallback: str) -> str:
    try:
        payload = json.loads((directory / "vehicle_profile.json").read_text(encoding="utf-8"))
        parts = [str(payload.get(k, "")).strip() for k in ("year", "make", "model")]
        label = " ".join(p for p in parts if p)
        return label or fallback
    except (OSError, json.JSONDecodeError, AttributeError):
        return fallback


def active_vehicle_id() -> str:
    return str(_load_index()["active"])


def list_vehicles() -> list[dict[str, Any]]:
    index = _load_index()
    active = index["active"]
    profile = load_vehicle_profile()
    result = [
        {
            "id": active,
            "label": profile.label if profile else index["names"].get(active, "Mein Fahrzeug"),
            "active": True,
        }
    ]
    if VEHICLES_DIR.exists():
        for directory in sorted(
            p for p in VEHICLES_DIR.iterdir() if p.is_dir() and p.name != "_shared"
        ):
            if directory.name == active:
                continue
            result.append(
                {
                    "id": directory.name,
                    "label": _label_from_dir(
                        directory, index["names"].get(directory.name, directory.name)
                    ),
                    "active": False,
                }
            )
    return result


def _stash_active(index: dict[str, Any]) -> None:
    target = VEHICLES_DIR / str(index["active"])
    if target.exists():
        raise VehicleError(f"Ordner {target} existiert bereits")
    VEHICLES_DIR.mkdir(parents=True, exist_ok=True)
    if LOCAL_DATA_DIR.exists():
        LOCAL_DATA_DIR.rename(target)
    else:
        target.mkdir()


def add_vehicle(name: str) -> dict[str, Any]:
    """Create a new, empty vehicle and make it the active one."""
    cleaned = name.strip()
    if not cleaned:
        raise VehicleError("Bitte einen Namen angeben (z. B. „Familien-Auto“)")
    index = _load_index()
    taken = {v["id"] for v in list_vehicles()}
    base = _slug(cleaned)
    new_id, counter = base, 1
    while new_id in taken:
        counter += 1
        new_id = f"{base}-{counter}"
    _stash_active(index)
    LOCAL_DATA_DIR.mkdir(parents=True, exist_ok=True)
    index["names"][new_id] = cleaned
    index["active"] = new_id
    _save_index(index)
    return {"id": new_id, "label": cleaned, "active": True}


def switch_vehicle(vehicle_id: str) -> dict[str, Any]:
    index = _load_index()
    if vehicle_id == index["active"]:
        return next(v for v in list_vehicles() if v["active"])
    source = VEHICLES_DIR / vehicle_id
    if vehicle_id == "_shared" or not source.is_dir():
        raise VehicleError(f"Unbekanntes Fahrzeug {vehicle_id!r}")
    _stash_active(index)
    try:
        source.rename(LOCAL_DATA_DIR)
    except OSError as exc:
        # roll back the first rename so nothing is lost
        stash = VEHICLES_DIR / str(index["active"])
        if stash.exists() and not LOCAL_DATA_DIR.exists():
            stash.rename(LOCAL_DATA_DIR)
        raise VehicleError(f"Wechsel fehlgeschlagen: {exc}") from exc
    index["active"] = vehicle_id
    _save_index(index)
    return next(v for v in list_vehicles() if v["active"])


def delete_vehicle(vehicle_id: str) -> None:
    """Remove an INACTIVE vehicle and all its data (irreversible)."""
    if vehicle_id == active_vehicle_id():
        raise VehicleError("Das aktive Fahrzeug kann nicht gelöscht werden")
    target = VEHICLES_DIR / vehicle_id
    if vehicle_id == "_shared" or not target.is_dir():
        raise VehicleError(f"Unbekanntes Fahrzeug {vehicle_id!r}")
    shutil.rmtree(target)
    index = _load_index()
    index["names"].pop(vehicle_id, None)
    _save_index(index)
