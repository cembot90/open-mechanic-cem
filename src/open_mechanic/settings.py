"""User preferences for language, units and currency (via environment / .env)."""

from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

_ = load_dotenv()

DEFAULT_MODEL = "claude-opus-5-5"


@dataclass(frozen=True)
class Settings:
    language: str = "de"
    distance_unit: str = "km"
    currency: str = "EUR"
    country: str = "Deutschland"
    model: str = DEFAULT_MODEL
    effort: str = "high"
    send_full_vin: bool = False


def load_settings() -> Settings:
    return Settings(
        language=os.getenv("OM_LANGUAGE", "de").strip() or "de",
        distance_unit=os.getenv("OM_DISTANCE_UNIT", "km").strip() or "km",
        currency=os.getenv("OM_CURRENCY", "EUR").strip() or "EUR",
        country=os.getenv("OM_COUNTRY", "Deutschland").strip() or "Deutschland",
        model=os.getenv("OM_SCAN_MODEL") or os.getenv("ANTHROPIC_MODEL") or DEFAULT_MODEL,
        effort=os.getenv("OM_EFFORT", "high").strip() or "high",
        send_full_vin=os.getenv("OM_SEND_FULL_VIN", "").strip().lower()
        in {"1", "true", "ja", "yes"},
    )


def mask_vin(vin: str | None) -> str | None:
    """Keep manufacturer, model and plant (positions 1-11), hide the serial number.

    Enough for Claude to identify the vehicle type, not the individual car.
    """
    if not vin:
        return vin
    cleaned = vin.strip()
    if len(cleaned) == 17:
        return cleaned[:11] + "******"
    return cleaned[:3] + "*" * max(len(cleaned) - 3, 0)
