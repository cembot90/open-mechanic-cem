"""What the AI features cost: ledger, estimates before a call, monthly overview and limit.

Every call to Claude stores its token counts. Prices are the public API list prices
per million tokens (USD); the cache-write price is assumed to be 1.25x the input
price. All numbers are *estimates* - the invoice in the Anthropic console is
authoritative. The ledger is shared by all vehicles.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Any

from open_mechanic.vehicles import shared_file

# model -> (input $/MTok, output $/MTok, cache read $/MTok)
PRICES: dict[str, tuple[float, float, float]] = {
    "claude-opus-5-5": (4.0, 20.0, 0.20),
    "claude-opus-5": (5.0, 25.0, 0.50),
    "claude-opus-4-8": (5.0, 25.0, 0.50),
    "claude-opus-4-7": (5.0, 25.0, 0.50),
    "claude-opus-4-6": (5.0, 25.0, 0.50),
    "claude-sonnet-5-5": (2.0, 10.0, 0.20),
    "claude-sonnet-5": (2.0, 10.0, 0.20),
    "claude-sonnet-4-6": (3.0, 15.0, 0.30),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-haiku-4-5": (1.0, 5.0, 0.10),
    "claude-fable-5-1": (10.0, 50.0, 0.25),
    "claude-fable-5": (10.0, 50.0, 0.25),
}
FALLBACK_PRICE = PRICES["claude-opus-5-5"]
CHARS_PER_TOKEN = 3.2  # German text with numbers
# expected output tokens (low, high) per kind, thinking included
EXPECTED_OUTPUT: dict[str, tuple[int, int]] = {
    "diagnose": (2500, 9000),
    "frage": (300, 2500),
    "sensorsuche": (1500, 6000),
}


class UsageLimitError(Exception):
    pass


def _ledger_path() -> Any:
    return shared_file("usage.json")


def _limit_path() -> Any:
    return shared_file("usage_limit.json")


def price_for(model: str) -> tuple[float, float, float]:
    return PRICES.get(model, FALLBACK_PRICE)


def cost_usd(
    model: str, input_tokens: int, output_tokens: int, cache_read: int = 0, cache_write: int = 0
) -> float:
    price_in, price_out, price_cache = price_for(model)
    total = (
        input_tokens * price_in
        + output_tokens * price_out
        + cache_read * price_cache
        + cache_write * price_in * 1.25
    )
    return round(total / 1_000_000, 6)


def load_ledger() -> list[dict[str, Any]]:
    try:
        payload = json.loads(_ledger_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return [e for e in payload if isinstance(e, dict)] if isinstance(payload, list) else []


def record_usage(kind: str, model: str, usage: Any, when: datetime | None = None) -> dict[str, Any]:
    """Store the token counts of one response (``usage`` as returned by the SDK)."""

    def count(name: str) -> int:
        value = getattr(usage, name, 0)
        return int(value) if isinstance(value, int | float) else 0

    tokens = (
        count("input_tokens"),
        count("output_tokens"),
        count("cache_read_input_tokens"),
        count("cache_creation_input_tokens"),
    )
    entry: dict[str, Any] = {
        "ts": (when or datetime.now()).isoformat(timespec="seconds"),
        "kind": kind,
        "model": model,
        "input": tokens[0],
        "output": tokens[1],
        "cache_read": tokens[2],
        "cache_write": tokens[3],
        "usd": cost_usd(model, *tokens),
    }
    _ledger_path().write_text(
        json.dumps([*load_ledger(), entry], indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return entry


def estimate_range(model: str, input_chars: int, kind: str) -> tuple[float, float]:
    """(low, high) estimated cost in USD for a call with the given prompt size."""
    input_tokens = int(input_chars / CHARS_PER_TOKEN)
    low_out, high_out = EXPECTED_OUTPUT.get(kind, EXPECTED_OUTPUT["diagnose"])
    return cost_usd(model, input_tokens, low_out), cost_usd(model, input_tokens, high_out)


def get_limit() -> float | None:
    try:
        payload = json.loads(_limit_path().read_text(encoding="utf-8"))
        value = payload.get("monthly_usd") if isinstance(payload, dict) else None
        if isinstance(value, int | float) and not isinstance(value, bool):
            return float(value) if value > 0 else None
        if value is None and "monthly_usd" in payload:
            return None  # explicitly "no limit"
    except (OSError, json.JSONDecodeError):
        pass
    try:
        env = float(os.getenv("OM_MONTHLY_LIMIT_USD", ""))
    except ValueError:
        return None
    return env if env > 0 else None


def set_limit(value: float | None) -> None:
    _limit_path().write_text(json.dumps({"monthly_usd": value}) + "\n", encoding="utf-8")


def month_total(now: datetime | None = None) -> float:
    prefix = (now or datetime.now()).strftime("%Y-%m")
    return round(
        sum(
            float(e.get("usd", 0)) for e in load_ledger() if str(e.get("ts", "")).startswith(prefix)
        ),
        4,
    )


def overview(now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now()
    prefix = now.strftime("%Y-%m")
    month = [e for e in load_ledger() if str(e.get("ts", "")).startswith(prefix)]
    by_kind: dict[str, float] = {}
    for entry in month:
        by_kind[str(entry.get("kind"))] = round(
            by_kind.get(str(entry.get("kind")), 0) + float(entry.get("usd", 0)), 4
        )
    limit = get_limit()
    total = round(sum(float(e.get("usd", 0)) for e in month), 4)
    return {
        "month": prefix,
        "total_usd": total,
        "calls": len(month),
        "by_kind": by_kind,
        "limit_usd": limit,
        "remaining_usd": round(limit - total, 4) if limit is not None else None,
        "recent": month[-8:][::-1],
    }


def guard(
    kind: str, model: str, input_chars: int, now: datetime | None = None
) -> tuple[float, float]:
    """Raise :class:`UsageLimitError` if the call would exceed the monthly limit; return the estimate."""
    low, high = estimate_range(model, input_chars, kind)
    limit = get_limit()
    if limit is not None and month_total(now) + low > limit:
        raise UsageLimitError(
            f"Monatslimit von ${limit:.2f} erreicht (bisher ${month_total(now):.2f}). "
            "Limit im Cockpit unter Einstellungen → KI-Kosten erhöhen."
        )
    return low, high


def format_range(low: float, high: float) -> str:
    return "ca. $" + f"{low:.2f}".replace(".", ",") + "–$" + f"{high:.2f}".replace(".", ",")
