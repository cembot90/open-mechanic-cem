"""Printable "Werkstatt-Paket": one A4 page to hand over at the workshop.

Contains vehicle data, symptoms, fault codes with explanations, the AI findings,
what to ask, what to have checked and which expensive parts should only be
replaced after a proper check. Print it or save it as PDF from the browser.
"""

from __future__ import annotations

from html import escape
from typing import Any

from open_mechanic.dtc_texts import german_text, load_dtc_texts
from open_mechanic.fullscan import PHASES, ScanReport
from open_mechanic.logbook import load_logbook
from open_mechanic.report_html import SEVERITY_LABEL, URGENCY_LABEL
from open_mechanic.sensors import label_for

CSS = """
:root { --red:#d70a00; --fg:#111; --muted:#555; --line:#ddd; }
* { box-sizing: border-box; }
body { margin: 0; background: #e9e9ec; color: var(--fg); font: 13px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }
.page { max-width: 210mm; margin: 24px auto; background: #fff; padding: 16mm 15mm; box-shadow: 0 6px 30px rgba(0,0,0,.15); }
header { display: flex; justify-content: space-between; align-items: flex-end; border-bottom: 4px solid var(--red); padding-bottom: 10px; }
header h1 { margin: 0; font-size: 24px; letter-spacing: -.01em; }
header .meta { color: var(--muted); text-align: right; font-size: 12px; }
.eyebrow { text-transform: uppercase; letter-spacing: .14em; font-size: 10px; color: var(--red); font-weight: 800; margin: 0 0 4px; }
h2 { font-size: 14px; margin: 18px 0 6px; text-transform: uppercase; letter-spacing: .06em; border-left: 4px solid var(--red); padding-left: 8px; }
table { width: 100%; border-collapse: collapse; }
th, td { text-align: left; padding: 5px 6px; border-bottom: 1px solid var(--line); vertical-align: top; }
th { font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: .05em; }
.grid { display: grid; grid-template-columns: 1fr 1fr; gap: 0 18px; }
.box { border: 1px solid var(--line); border-radius: 8px; padding: 10px 12px; }
.sev { display: inline-block; padding: 2px 10px; border-radius: 99px; border: 1.5px solid currentColor; font-weight: 700; }
.sev.critical, .sev.do_not_drive { color: var(--red); } .sev.warning { color: #a36a00; } .sev.info { color: #1a7f37; }
ol, ul { margin: 4px 0; padding-left: 18px; }
.check li::marker { content: "☐  "; }
.muted { color: var(--muted); }
.toolbar { max-width: 210mm; margin: 16px auto 0; display: flex; gap: 8px; justify-content: flex-end; }
.toolbar button { background: var(--red); color: #fff; border: 0; border-radius: 8px; padding: 9px 16px; font-weight: 700; cursor: pointer; }
footer { margin-top: 18px; font-size: 10.5px; color: var(--muted); border-top: 1px solid var(--line); padding-top: 8px; }
@media (max-width: 640px) {
  body { font-size: 14px; }
  .page { margin: 0; padding: 20px 16px; box-shadow: none; }
  header { flex-direction: column; align-items: flex-start; gap: 8px; }
  header .meta { text-align: left; }
  header h1 { font-size: 21px; }
  .grid { grid-template-columns: 1fr; }
  .toolbar { margin: 12px 16px 0; }
  table { display: block; overflow-x: auto; }
}
@media print { body { background: #fff; } .page { box-shadow: none; margin: 0; max-width: none; padding: 0; } .toolbar { display: none; } h2, table, .box { break-inside: avoid; } }
@page { size: A4; margin: 14mm; }
"""


DTC_STATUS = {"confirmed": "gespeichert", "pending": "anstehend"}


def _e(value: Any) -> str:
    return escape("" if value is None else str(value))


def _items(items: list[Any], cls: str = "", ordered: bool = False) -> str:
    tag = "ol" if ordered else "ul"
    return f'<{tag} class="{cls}">' + "".join(f"<li>{_e(i)}</li>" for i in items) + f"</{tag}>"


def render_workshop(report: ScanReport) -> str:
    vehicle = report.vehicle or {}
    title = (
        " ".join(str(vehicle.get(k, "")) for k in ("year", "make", "model")).strip() or "Fahrzeug"
    )
    mileage = vehicle.get("mileage")
    diagnosis = report.diagnosis or {}
    explained = {
        str(d.get("code", "")).upper(): d.get("meaning")
        for d in diagnosis.get("dtc_explanations") or []
    }
    texts = load_dtc_texts()

    body: list[str] = [
        '<div class="toolbar"><button onclick="window.print()">Drucken / als PDF speichern</button></div>',
        '<div class="page"><header><div><p class="eyebrow">Werkstatt-Unterlagen · open-mechanic</p>',
        f"<h1>{_e(title)}</h1></div>",
        '<div class="meta">',
        f"Auslesung vom {_e(report.created_at.replace('T', ' ')[:16])}<br>",
        f"{_e(f'{mileage:,} km'.replace(',', '.')) if isinstance(mileage, int) else ''}"
        f"{'<br>VIN ' + _e(report.vin) if report.vin else ''}",
        "</div></header>",
    ]
    if report.notes:
        body.append(f'<h2>Anlass / Symptome</h2><div class="box">{_e(report.notes)}</div>')

    body.append("<h2>Fehlerspeicher</h2>")
    if report.dtcs:
        rows = "".join(
            f"<tr><td><strong>{_e(d.get('code'))}</strong></td><td>{_e(DTC_STATUS.get(str(d.get('status')), d.get('status')))}</td>"
            f"<td>{_e(explained.get(str(d.get('code')).upper()) or german_text(str(d.get('code')), str(d.get('description')), texts))}</td></tr>"
            for d in report.dtcs
        )
        body.append(f"<table><tr><th>Code</th><th>Status</th><th>Bedeutung</th></tr>{rows}</table>")
    else:
        body.append('<p class="muted">Keine Fehlercodes gespeichert.</p>')

    if diagnosis:
        severity = str(diagnosis.get("severity", ""))
        body.append(
            '<h2>Befund (KI-gestützte Auswertung)</h2><div class="box">'
            f'<span class="sev {_e(severity)}">{_e(SEVERITY_LABEL.get(severity, severity))}</span> '
            f"Dringlichkeit: <strong>{_e(URGENCY_LABEL.get(str(diagnosis.get('urgency')), diagnosis.get('urgency')))}</strong>"
            f"<p>{_e(diagnosis.get('summary'))}</p>"
            + (
                f"<strong>Mögliche Ursachen</strong>{_items(diagnosis['likely_causes'], ordered=True)}"
                if diagnosis.get("likely_causes")
                else ""
            )
            + "</div>"
        )
        columns = []
        if diagnosis.get("workshop_checks"):
            columns.append(
                f"<div><h2>Bitte prüfen</h2>{_items(diagnosis['workshop_checks'], 'check')}</div>"
            )
        if diagnosis.get("workshop_questions"):
            columns.append(
                f"<div><h2>Meine Fragen</h2>{_items(diagnosis['workshop_questions'], ordered=True)}</div>"
            )
        if columns:
            body.append(f'<div class="grid">{"".join(columns)}</div>')
        if diagnosis.get("verify_before_replacing"):
            body.append(
                "<h2>Vor einem Teiletausch bitte klären</h2>"
                f"{_items(diagnosis['verify_before_replacing'])}"
            )
        readings = diagnosis.get("notable_readings") or []
        if readings:
            rows = "".join(
                f"<tr><td>{_e(label_for(str(r.get('sensor', ''))))}</td>"
                f"<td>{_e(PHASES[r['phase']].title if r.get('phase') in PHASES else r.get('phase'))}</td>"
                f"<td>{_e(r.get('observation'))}</td><td>{_e(r.get('assessment'))}</td></tr>"
                for r in readings
            )
            body.append(
                "<h2>Auffällige Messwerte</h2><table><tr><th>Messwert</th><th>Betriebszustand</th>"
                f"<th>Beobachtung</th><th>Bewertung</th></tr>{rows}</table>"
            )
    else:
        body.append(
            '<h2>Befund</h2><p class="muted">Für diese Auslesung liegt noch keine KI-Auswertung vor '
            "(im Cockpit „KI-Diagnose starten“).</p>"
        )

    entries = load_logbook()[-8:]
    if entries:
        rows = "".join(
            f"<tr><td>{_e(e.date)}</td><td>{_e(f'{e.km:,}'.replace(',', '.') if e.km is not None else '')}</td><td>{_e(e.text)}</td></tr>"
            for e in reversed(entries)
        )
        body.append(
            f"<h2>Wartungshistorie</h2><table><tr><th>Datum</th><th>km</th><th>Arbeit</th></tr>{rows}</table>"
        )

    phases = ", ".join(p.title for p in report.phases) or "–"
    body.append(
        f"<footer>Auslesung über OBD-II ({_e(report.protocol)}), {report.sensor_count} Sensoren, Phasen: {_e(phases)}. "
        "Die Auswertung ist eine KI-gestützte Einschätzung des Fahrzeughalters und ersetzt keine Prüfung "
        "durch die Werkstatt. Es wurden keine Fehler gelöscht.</footer></div>"
    )
    return (
        '<!doctype html><html lang="de"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>Werkstatt-Unterlagen {_e(title)}</title><style>{CSS}</style></head>"
        f"<body>{''.join(body)}</body></html>\n"
    )
