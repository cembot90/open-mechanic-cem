"""Standalone HTML report of a scan - to read on the Mac or show the workshop."""

from __future__ import annotations

from html import escape
from typing import Any

from open_mechanic.dtc_texts import german_text, load_dtc_texts
from open_mechanic.fullscan import PHASES, ScanReport
from open_mechanic.logbook import load_logbook
from open_mechanic.monitor_tests import is_near_limit
from open_mechanic.sensors import label_for
from open_mechanic.trends import TREND_CSS, render_trends_html, trend_series, vehicle_history

SEVERITY_LABEL: dict[str, str] = {
    "info": "OK / Info",
    "warning": "Warnung",
    "critical": "Kritisch",
    "do_not_drive": "Nicht weiterfahren",
}
DIFFICULTY_LABEL: dict[str, str] = {
    "easy": "leicht",
    "moderate": "mittel",
    "hard": "schwer",
    "professional_only": "nur Werkstatt",
}
URGENCY_LABEL: dict[str, str] = {
    "immediate": "sofort",
    "soon": "in den nächsten Tagen",
    "next_service": "bei der nächsten Inspektion",
    "monitor": "beobachten",
}

CSS = """
:root { --bg:#ffffff; --fg:#1d1d1f; --muted:#5e5e66; --line:#e5e5ea; --card:#f5f5f7;
  --ok:#1a7f37; --warn:#9a6700; --crit:#cf222e; --link:#c20500; --red:#e10600; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#0e0e10; --fg:#f5f5f7; --muted:#a8a8b0; --line:#303036; --card:#18181c;
    --ok:#3fb950; --warn:#d29922; --crit:#f85149; --link:#ff5a50; }
}
* { box-sizing: border-box; }
a { color: var(--link); text-underline-offset: 3px; }
:focus-visible { outline: 2px solid var(--red); outline-offset: 2px; border-radius: 4px; }
body { margin:0; padding:24px 16px 64px; background:var(--bg); color:var(--fg); -webkit-font-smoothing: antialiased;
  font:15px/1.55 -apple-system, BlinkMacSystemFont, "Segoe UI Variable", "Segoe UI", Roboto, sans-serif; }
main { max-width: 960px; margin: 0 auto; }
h1 { font-size: 26px; margin: 0 0 4px; }
h2 { font-size: 19px; margin: 34px 0 10px; letter-spacing: -.01em; border-left: 4px solid var(--red); padding-left: 10px; }
h3 { font-size: 16px; margin: 20px 0 6px; }
.muted { color: var(--muted); }
.card { background: var(--card); border: 1px solid var(--line); border-radius: 14px; padding: 16px; margin: 12px 0; }
.badge { display:inline-block; padding:2px 10px; border-radius:999px; font-weight:600;
  border:1px solid currentColor; }
.info, .normal { color: var(--ok); } .warning, .auffaellig { color: var(--warn); }
.critical, .do_not_drive, .kritisch { color: var(--crit); }
.scroll { overflow-x: auto; }
table { border-collapse: collapse; width: 100%; font-size: 14px; }
th, td { text-align: left; padding: 7px 10px; border-bottom: 1px solid var(--line);
  vertical-align: top; }
th { font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: .06em; font-weight: 700; white-space: nowrap; }
tr:last-child td { border-bottom: 0; }
td.num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
ul, ol { padding-left: 22px; }
footer { margin-top: 40px; font-size: 13px; }
.hero { --accent: var(--muted); --bg:#0e0e11; --fg:#f5f5f7; --muted:#b6b6be; --line:#34343b; --card:#17171b;
  --ok:#3fb950; --warn:#e5a823; --crit:#ff5a50; --link:#ff7a70;
  position: relative; overflow: hidden; border-radius: 20px; color: var(--fg);
  padding: 30px 28px 24px; margin: 0 0 8px; border: 1px solid #2a2a30;
  background:
    linear-gradient(115deg, transparent 0 82%, #e10600 82% 84%, transparent 84% 85.5%, rgba(225,6,0,.7) 85.5% 86.2%, transparent 86.2%),
    radial-gradient(90% 160% at 100% 0%, rgba(225,6,0,.22) 0%, transparent 60%),
    linear-gradient(180deg, #17171b, #0b0b0e); }
.hero.sev-info { --accent: var(--ok); } .hero.sev-warning { --accent: var(--warn); }
.hero.sev-critical, .hero.sev-do_not_drive { --accent: var(--crit); }
.hero::before { content: ""; position: absolute; inset: 0 auto 0 0; width: 6px;
  background: var(--accent); }
.eyebrow { margin: 0 0 6px; font-size: 12px; letter-spacing: .14em; text-transform: uppercase; font-weight: 700;
  color: var(--muted); }
.hero h1 { font-size: clamp(28px, 5vw, 42px); line-height: 1.1; margin: 0 0 12px;
  letter-spacing: -.01em; }
.chips { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 18px; }
.chip { font-size: 13px; padding: 3px 10px; border-radius: 999px; background: rgba(255,255,255,.06);
  border: 1px solid var(--line); color: var(--muted); }
.hero-status { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; }
.hero-status .badge { font-size: 16px; padding: 4px 14px; }
.hero-urgency { color: var(--muted); }
.hero-summary { font-size: 18px; line-height: 1.45; margin: 12px 0 0; max-width: 60ch; }
.hero-notes { margin: 10px 0 0; color: var(--muted); }
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 10px;
  margin-top: 22px; }
.tile { background: rgba(255,255,255,.05); border: 1px solid var(--line); border-radius: 14px;
  padding: 12px 14px; }
.tile-value { font-size: 22px; font-weight: 700; font-variant-numeric: tabular-nums; }
.tile-label { font-size: 13px; color: var(--muted); }
.tile.ok .tile-value { color: var(--ok); } .tile.warn .tile-value { color: var(--warn); }
.tile.crit .tile-value { color: var(--crit); }
code { font: 13px ui-monospace, SFMono-Regular, Menlo, monospace; }
@media (max-width: 520px) { .hero { padding: 24px 18px 18px; } }
@media print {
  body { padding: 0; background: #fff; color: #000; }
  .hero { --fg:#000; --muted:#444; --line:#999; --bg:#fff; --card:#fff; background: none; color: #000; border: 1px solid #999; break-inside: avoid; }
  .tile, .chip { background: none; }
  .scroll { overflow: visible; }
  table { font-size: 12px; }
  h2 { break-after: avoid; }
}

"""


def _e(value: Any) -> str:
    return escape("" if value is None else str(value))


def _num(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:g}"
    return _e(value if value is not None else "–")


def _phase_title(key: Any) -> str:
    phase = PHASES.get(str(key))
    return phase.title if phase is not None else str(key)


def _money(value: Any) -> str:
    if isinstance(value, int | float):
        return f"{value:,.0f}".replace(",", ".")
    return _e(value)


def _list(items: list[str], ordered: bool = True) -> str:
    tag = "ol" if ordered else "ul"
    return f"<{tag}>" + "".join(f"<li>{_e(item)}</li>" for item in items) + f"</{tag}>"


def _diagnosis_html(diagnosis: dict[str, Any]) -> str:
    cost = diagnosis.get("estimated_cost") or {}
    parts = [
        "<h2>KI-Diagnose</h2>",
    ]
    readings = diagnosis.get("notable_readings") or []
    if readings:
        rows = "".join(
            f"<tr><td>{_e(label_for(str(r.get('sensor', ''))))}</td><td>{_e(_phase_title(r.get('phase')))}</td>"
            f"<td>{_e(r.get('observation'))}</td>"
            f'<td class="{_e(r.get("assessment"))}">{_e(r.get("assessment"))}</td></tr>'
            for r in readings
        )
        parts.append(
            '<h3>Auffällige / relevante Werte</h3><div class="scroll"><table>'
            "<tr><th>Sensor</th><th>Phase</th><th>Beobachtung</th><th>Bewertung</th></tr>"
            f"{rows}</table></div>"
        )
    if diagnosis.get("phase_comparison"):
        parts.append(f"<h3>Phasen-Vergleich</h3><p>{_e(diagnosis['phase_comparison'])}</p>")
    for heading, key in (
        ("Mögliche Ursachen", "likely_causes"),
        ("Reparatur-Schritte", "repair_steps"),
        ("Empfohlene nächste Schritte", "recommended_follow_up"),
        ("Hinweise zur Datenqualität", "data_quality_notes"),
    ):
        items = diagnosis.get(key) or []
        if items:
            parts.append(f"<h3>{heading}</h3>{_list([str(i) for i in items])}")
    parts.append(
        f"<p><strong>Kosten (Schätzung):</strong> {_money(cost.get('low'))} – {_money(cost.get('high'))} "
        f"{_e(cost.get('currency'))} &nbsp;·&nbsp; <strong>Selbst machbar:</strong> "
        f"{'ja' if diagnosis.get('diy_feasible') else 'nein'} ({_e(DIFFICULTY_LABEL.get(str(diagnosis.get('diy_difficulty')), diagnosis.get('diy_difficulty')))})</p>"
    )
    parts.append(
        f'<p class="muted">{_e(diagnosis.get("disclaimer"))} Modell: {_e(diagnosis.get("model"))}</p>'
    )
    return "\n".join(parts)


def _hero_html(report: ScanReport, title: str, chips: list[str]) -> str:
    diagnosis = report.diagnosis or {}
    severity = str(diagnosis.get("severity", "none")) if diagnosis else "none"
    failed = sum(1 for t in report.monitor_tests if not t.get("passed"))
    near = sum(1 for t in report.monitor_tests if is_near_limit(t))
    channels = max((len(phase.channels) for phase in report.phases), default=0)

    if diagnosis:
        cost = diagnosis.get("estimated_cost") or {}
        status = (
            f'<div class="hero-status"><span class="badge {_e(severity)}">'
            f"{_e(SEVERITY_LABEL.get(severity, severity))}</span>"
            f'<span class="hero-urgency">Dringlichkeit: '
            f"{_e(URGENCY_LABEL.get(str(diagnosis.get('urgency')), diagnosis.get('urgency')))}</span></div>"
            f'<p class="hero-summary">{_e(diagnosis.get("summary"))}</p>'
        )
        cost_tile = (
            f"{_money(cost.get('low'))}–{_money(cost.get('high'))} {_e(cost.get('currency'))}"
            if cost
            else "–"
        )
    else:
        status = (
            '<p class="hero-summary muted">Noch keine KI-Diagnose für diesen Scan – '
            "im Terminal: <code>open-mechanic diagnose</code></p>"
        )
        cost_tile = "–"

    tiles = [
        ("Fehlercodes", str(len(report.dtcs)), "crit" if report.dtcs else "ok"),
        ("Messkanäle", str(channels), ""),
        ("Phasen", str(len(report.phases)), ""),
        (
            "Mode 06 auffällig",
            str(failed + near) if report.monitor_tests else "–",
            "crit" if failed else ("warn" if near else ""),
        ),
        ("Kosten (Schätzung)", cost_tile, ""),
    ]
    tile_html = "".join(
        f'<div class="tile {tone}"><div class="tile-value">{value}</div>'
        f'<div class="tile-label">{_e(label)}</div></div>'
        for label, value, tone in tiles
    )
    notes = (
        f'<p class="hero-notes"><strong>Symptome:</strong> {_e(report.notes)}</p>'
        if report.notes
        else ""
    )
    chip_html = "".join(f'<span class="chip">{chip}</span>' for chip in chips)
    return (
        f'<header class="hero sev-{_e(severity)}">'
        f'<p class="eyebrow">Diagnosebericht · Scan vom {_e(report.created_at.replace("T", " "))}</p>'
        f"<h1>{_e(title)}</h1>"
        f'<div class="chips">{chip_html}</div>'
        f"{status}{notes}"
        f'<div class="tiles">{tile_html}</div>'
        "</header>"
    )


def render_report(report: ScanReport, history: list[ScanReport] | None = None) -> str:
    vehicle = report.vehicle or {}
    title = (
        " ".join(str(vehicle.get(k, "")) for k in ("year", "make", "model")).strip() or "Fahrzeug"
    )
    mileage = vehicle.get("mileage")
    meta = [
        f"{mileage:,} km".replace(",", ".") if isinstance(mileage, int) else None,
        f"VIN {_e(report.vin)}" if report.vin else None,
        f"{report.sensor_count} Sensoren",
        _e(report.protocol),
    ]
    body: list[str] = [_hero_html(report, title, [m for m in meta if m])]
    if history:
        body.append(render_trends_html(trend_series(vehicle_history(report, history))))
    if report.diagnosis:
        body.append(_diagnosis_html(report.diagnosis))

    entries = load_logbook()
    if entries:
        log_rows = "".join(
            f'<tr><td>{_e(e.date)}</td><td class="num">{_e(f"{e.km:,}".replace(",", ".") if e.km is not None else "")}</td>'
            f"<td>{_e(e.text)}</td></tr>"
            for e in entries[-15:]
        )
        body.append(
            '<h2>Wartungs-Logbuch</h2><div class="scroll"><table><tr><th>Datum</th><th>km</th>'
            f"<th>Eintrag</th></tr>{log_rows}</table></div>"
        )

    body.append("<h2>Fehlercodes</h2>")
    explained = {
        str(item.get("code", "")).upper(): str(item.get("meaning", ""))
        for item in (report.diagnosis or {}).get("dtc_explanations") or []
    }
    known = load_dtc_texts()
    if report.dtcs:
        rows = "".join(
            f"<tr><td><strong>{_e(d.get('code'))}</strong></td><td>{_e(d.get('status'))}</td>"
            f"<td>{_e(explained.get(str(d.get('code')).upper()) or german_text(str(d.get('code')), str(d.get('description')), known))}</td></tr>"
            for d in report.dtcs
        )
        body.append(
            '<div class="scroll"><table><tr><th>Code</th><th>Status</th><th>Beschreibung</th></tr>'
            f"{rows}</table></div>"
        )
    else:
        body.append('<p class="info">Keine Fehlercodes gespeichert.</p>')

    if report.monitor_tests:
        body.append("<h2>Mode-06-Prüfergebnisse</h2>")
        test_rows = "".join(
            f"<tr><td>{_e(t.get('monitor_desc') or t.get('monitor'))}</td><td>{_e(t.get('test'))}</td>"
            f'<td class="num">{_num(t.get("value"))}</td>'
            f'<td class="num">{_num(t.get("min"))} … {_num(t.get("max"))}</td>'
            f"<td>{_e(t.get('unit') or '')}</td>"
            f'<td class="{"normal" if t.get("passed") else "kritisch"}">'
            f"{'bestanden' if t.get('passed') else 'NICHT bestanden'}</td></tr>"
            for t in report.monitor_tests
        )
        body.append(
            '<div class="scroll"><table><tr><th>Monitor</th><th>Test</th><th>Wert</th>'
            f"<th>Grenzen</th><th>Einheit</th><th>Ergebnis</th></tr>{test_rows}</table></div>"
        )

    for phase in report.phases:
        body.append(
            f'<h2>{_e(phase.title)}</h2><p class="muted">{phase.duration_s:g} s · '
            f"{phase.sweeps} Durchläufe · {len(phase.channels)} Messkanäle</p>"
        )
        if phase.warnings:
            body.append(f'<div class="warning">{_list(phase.warnings, ordered=False)}</div>')
        phase_rows: list[str] = []
        for name, stats in phase.channels.items():
            if stats.get("avg") is None:
                values = ", ".join(map(str, stats.get("values") or [stats.get("last")]))
                phase_rows.append(
                    f'<tr><td>{_e(label_for(name))}</td><td colspan="3">{_e(values)}</td><td></td></tr>'
                )
                continue
            phase_rows.append(
                f'<tr><td>{_e(label_for(name))}</td><td class="num">{_num(stats.get("min"))}</td>'
                f'<td class="num">{_num(stats.get("avg"))}</td>'
                f'<td class="num">{_num(stats.get("max"))}</td><td>{_e(stats.get("unit") or "")}</td></tr>'
            )
        body.append(
            '<div class="scroll"><table><tr><th>Sensor</th><th>Min</th><th>Ø</th><th>Max</th>'
            f"<th>Einheit</th></tr>{''.join(phase_rows)}</table></div>"
        )

    body.append(
        '<footer class="muted">Erstellt mit open-mechanic (MIT, basiert auf speed785/open-mechanic). '
        "Nur lesende OBD-II-Auslesung.</footer>"
    )
    return (
        '<!doctype html><html lang="de"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>Diagnosebericht {_e(title)}</title><style>{CSS}{TREND_CSS}</style></head>"
        f"<body><main>{''.join(body)}</main></body></html>\n"
    )
