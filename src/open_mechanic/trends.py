"""Long-term trends of key values across all scans of one vehicle, as inline SVG.

One line chart per channel (x = scan date, y = phase average). Colours come
from CSS variables, so the charts follow the light/dark theme of the report.
"""

from __future__ import annotations

from dataclasses import dataclass
from html import escape

from open_mechanic.compare import MIN_PERCENT_BASE, same_vehicle
from open_mechanic.fullscan import PHASES, ScanFileError, ScanReport, list_scans, load_scan
from open_mechanic.sensors import label_for

# (channel, preferred phase) - load-dependent values are most telling at raised rpm
TREND_CHANNELS: list[tuple[str, str]] = [
    ("DPF_BANK1_DELTA", "revved"),
    ("DIESEL_AFTERTREATMENT_DPF_REGEN_TRIGGER", "idle"),
    ("DIESEL_AFTERTREATMENT_AVG_DISTANCE_BETWEEN_REGEN", "idle"),
    ("BOOST_PRESSURE_ACTUAL_A", "revved"),
    ("LONG_FUEL_TRIM_1", "idle"),
    ("SHORT_FUEL_TRIM_1", "idle"),
    ("CONTROL_MODULE_VOLTAGE", "idle"),
]


@dataclass(frozen=True)
class Series:
    channel: str
    phase: str
    unit: str | None
    points: list[tuple[str, float]]  # (ISO date, value)


def collect_series(reports: list[ScanReport], channel: str, phase: str) -> Series | None:
    points: list[tuple[str, float]] = []
    unit: str | None = None
    for report in sorted(reports, key=lambda r: r.created_at):
        for result in report.phases:
            stats = result.channels.get(channel)
            if result.phase == phase and stats and isinstance(stats.get("avg"), int | float):
                points.append((report.created_at[:10], float(stats["avg"])))
                unit = unit or stats.get("unit")
    return Series(channel, phase, unit, points) if len(points) >= 2 else None


def vehicle_history(current: ScanReport, others: list[ScanReport]) -> list[ScanReport]:
    """All scans of the same vehicle up to and including *current*."""
    history = [r for r in others if r.created_at <= current.created_at and same_vehicle(r, current)]
    if all(r.created_at != current.created_at for r in history):
        history.append(current)
    return sorted(history, key=lambda r: r.created_at)


def trend_series(reports: list[ScanReport]) -> list[Series]:
    found = []
    for channel, phase in TREND_CHANNELS:
        series = collect_series(reports, channel, phase)
        if series is not None:
            found.append(series)
    return found


def _fmt(value: float) -> str:
    return f"{value:.3g}" if abs(value) < 1000 else f"{value:,.0f}".replace(",", ".")


def render_svg(series: Series, width: int = 320, height: int = 140) -> str:
    left, right, top, bottom = 44, 10, 14, 26
    values = [v for _, v in series.points]
    low, high = min(values), max(values)
    # small wiggles in percent values (fuel trims) must not look dramatic
    min_span = max(MIN_PERCENT_BASE.get(series.unit or "", 0.0), 2.0 if high == low else 0.0)
    if high - low < min_span:
        middle = (high + low) / 2
        low, high = middle - min_span / 2, middle + min_span / 2
    span_x = max(len(values) - 1, 1)

    def x(index: int) -> float:
        return left + index * (width - left - right) / span_x

    def y(value: float) -> float:
        return top + (high - value) * (height - top - bottom) / (high - low)

    path = " ".join(f"{'M' if i == 0 else 'L'}{x(i):.1f},{y(v):.1f}" for i, v in enumerate(values))
    dots = "".join(
        f'<circle cx="{x(i):.1f}" cy="{y(v):.1f}" r="3" class="dot"><title>'
        f"{escape(date)}: {_fmt(v)} {escape(series.unit or '')}</title></circle>"
        for i, (date, v) in enumerate(series.points)
    )
    first, last = series.points[0][0], series.points[-1][0]
    return (
        f'<svg viewBox="0 0 {width} {height}" role="img" class="trend-svg" '
        f'aria-label="{escape(label_for(series.channel))} Verlauf">'
        f'<line x1="{left}" y1="{top}" x2="{left}" y2="{height - bottom}" class="axis"/>'
        f'<line x1="{left}" y1="{height - bottom}" x2="{width - right}" y2="{height - bottom}" class="axis"/>'
        f'<text x="{left - 6}" y="{top + 4}" text-anchor="end" class="tick">{_fmt(high)}</text>'
        f'<text x="{left - 6}" y="{height - bottom}" text-anchor="end" class="tick">{_fmt(low)}</text>'
        f'<text x="{left}" y="{height - 8}" class="tick">{escape(first)}</text>'
        f'<text x="{width - right}" y="{height - 8}" text-anchor="end" class="tick">{escape(last)}</text>'
        f'<path d="{path}" class="line"/>{dots}</svg>'
    )


TREND_CSS = """
.trends { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 12px; }
.trend { background: var(--card); border-radius: 14px; padding: 12px 14px; }
.trend h3 { margin: 0 0 4px; font-size: 14px; }
.trend .now { font-size: 20px; font-weight: 700; font-variant-numeric: tabular-nums; }
.trend-svg { width: 100%; height: auto; display: block; margin-top: 6px; }
.trend-svg .axis { stroke: var(--line); stroke-width: 1; }
.trend-svg .tick { fill: var(--muted); font-size: 10px; }
.trend-svg .line { fill: none; stroke: var(--fg); stroke-width: 2; stroke-linejoin: round; }
.trend-svg .dot { fill: var(--fg); }
"""


def render_trends_html(series_list: list[Series]) -> str:
    if not series_list:
        return ""
    cards = []
    for series in series_list:
        first, last = series.points[0][1], series.points[-1][1]
        delta = last - first
        phase = PHASES[series.phase].title if series.phase in PHASES else series.phase
        cards.append(
            f'<div class="trend"><h3>{escape(label_for(series.channel))}</h3>'
            f'<div class="muted">{escape(phase)} · {len(series.points)} Scans</div>'
            f'<div class="now">{_fmt(last)} {escape(series.unit or "")} '
            f'<span class="muted" style="font-size:13px;font-weight:400">'
            f"({'+' if delta >= 0 else '−'}{_fmt(abs(delta))} seit {escape(series.points[0][0])})</span></div>"
            f"{render_svg(series)}</div>"
        )
    return f'<h2>Verlauf über alle Scans</h2><div class="trends">{"".join(cards)}</div>'


def load_all_scans() -> list[ScanReport]:
    reports = []
    for path in list_scans():
        try:
            reports.append(load_scan(path))
        except ScanFileError:
            continue
    return reports


def format_series_for_prompt(series_list: list[Series], max_points: int = 8) -> str | None:
    """Compact long-term history for the AI: one line per key value, oldest to newest."""
    if not series_list:
        return None
    lines = ["Langzeit-Verlauf (alle Scans dieses Fahrzeugs, Ø der Phase, alt → neu):"]
    for series in series_list:
        points = series.points[-max_points:]
        values = " → ".join(_fmt(value) for _, value in points)
        unit = f" {series.unit}" if series.unit else ""
        lines.append(
            f"  {series.channel} [{series.phase}]: {values}{unit} "
            f"({points[0][0]} … {points[-1][0]}, {len(series.points)} Scans)"
        )
    return "\n".join(lines)
