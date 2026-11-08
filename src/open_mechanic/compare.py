"""Compare two scans of the same vehicle to spot trends.

Wear shows up as drift: a DPF differential pressure that is 40 % higher than
three weeks ago, long-term fuel trims creeping up, boost falling short of the
commanded value more and more. One scan cannot show that - two can.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from open_mechanic.fullscan import ScanFileError, ScanReport, list_scans, load_scan


@dataclass(frozen=True)
class ChannelDelta:
    phase: str
    channel: str
    unit: str | None
    old_avg: float
    new_avg: float

    @property
    def delta(self) -> float:
        return round(self.new_avg - self.old_avg, 4)

    @property
    def percent(self) -> float | None:
        # Values that hover around zero (fuel trims in %, timing in degrees) would turn
        # harmless wiggles into "+1000 %"; measure them against a minimum base instead.
        base = max(abs(self.old_avg), MIN_PERCENT_BASE.get(self.unit or "", 0.0))
        if base == 0:
            return None
        return round((self.new_avg - self.old_avg) / base * 100.0, 1)


MIN_PERCENT_BASE: dict[str, float] = {"%": 10.0, "°": 10.0}

# Channels that change by design between drives and say nothing about wear.
IGNORED_CHANNELS: frozenset[str] = frozenset(
    {"ODOMETER", "RUN_TIME", "FUEL_LEVEL", "AMBIANT_AIR_TEMP", "BAROMETRIC_PRESSURE"}
)


def _vehicle_key(report: ScanReport) -> tuple[object, object, object] | None:
    vehicle = report.vehicle
    if not vehicle:
        return None
    return (vehicle.get("year"), vehicle.get("make"), vehicle.get("model"))


def same_vehicle(a: ScanReport, b: ScanReport) -> bool:
    if a.vin and b.vin:
        return a.vin == b.vin
    key_a, key_b = _vehicle_key(a), _vehicle_key(b)
    return key_a is not None and key_a == key_b


def compare_scans(old: ScanReport, new: ScanReport) -> list[ChannelDelta]:
    """Average-to-average changes for every numeric channel present in both scans."""
    old_phases = {phase.phase: phase for phase in old.phases}
    deltas: list[ChannelDelta] = []
    for phase in new.phases:
        previous = old_phases.get(phase.phase)
        if previous is None:
            continue
        for channel, stats in phase.channels.items():
            before = previous.channels.get(channel)
            if channel in IGNORED_CHANNELS or before is None:
                continue
            new_avg, old_avg = stats.get("avg"), before.get("avg")
            if isinstance(new_avg, int | float) and isinstance(old_avg, int | float):
                deltas.append(
                    ChannelDelta(
                        phase.phase, channel, stats.get("unit"), float(old_avg), float(new_avg)
                    )
                )
    return deltas


def significant(
    deltas: list[ChannelDelta], min_percent: float = 10.0, limit: int = 20
) -> list[ChannelDelta]:
    """Largest relative changes first; channels with old value 0 are ranked by absolute delta."""
    picked = [
        delta
        for delta in deltas
        if (delta.percent is None and delta.delta != 0)
        or (delta.percent is not None and abs(delta.percent) >= min_percent)
    ]
    picked.sort(
        key=lambda d: abs(d.percent) if d.percent is not None else abs(d.delta), reverse=True
    )
    return picked[:limit]


def find_previous_scan(report: ScanReport, scans: list[Path] | None = None) -> ScanReport | None:
    """Most recent saved scan of the same vehicle that is older than *report*."""
    candidates = scans if scans is not None else list_scans()
    for path in sorted(candidates, reverse=True):
        if report.path is not None and path.resolve() == report.path.resolve():
            continue
        try:
            other = load_scan(path)
        except ScanFileError:
            continue
        if other.created_at < report.created_at and same_vehicle(report, other):
            return other
    return None


def format_trend_for_prompt(previous: ScanReport, deltas: list[ChannelDelta]) -> str:
    lines = [f"Veränderung gegenüber vorherigem Scan vom {previous.created_at[:10]}:"]
    old_odo = _odometer(previous)
    if old_odo is not None:
        lines.append(f"  (Kilometerstand damals: {old_odo:,.0f} km)".replace(",", "."))
    if not deltas:
        lines.append("  keine nennenswerten Veränderungen (alle unter 10 %)")
    for delta in deltas:
        unit = f" {delta.unit}" if delta.unit else ""
        pct = f"{delta.percent:+.1f} %" if delta.percent is not None else "neu ≠ 0"
        lines.append(
            f"  [{delta.phase}] {delta.channel}: Ø {delta.old_avg:g} → {delta.new_avg:g}{unit} ({pct})"
        )
    return "\n".join(lines)


def _odometer(report: ScanReport) -> float | None:
    for phase in report.phases:
        stats = phase.channels.get("ODOMETER")
        if stats and isinstance(stats.get("max"), int | float):
            return float(stats["max"])
    return None
