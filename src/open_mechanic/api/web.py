"""Local web UI: the cockpit page plus saved scans, reports and CSV downloads.

Served by ``open-mechanic serve`` on 127.0.0.1 only. The cockpit drives the car
through the control API (``api/control.py``); the pages here only show what is
already saved.
"""

from __future__ import annotations

from html import escape
from importlib import resources
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, PlainTextResponse

from open_mechanic.compare import compare_scans, significant
from open_mechanic.fullscan import PHASES, SCANS_DIR, ScanFileError, csv_text, list_scans, load_scan
from open_mechanic.report_html import CSS, SEVERITY_LABEL, render_report
from open_mechanic.sensors import label_for
from open_mechanic.trends import (
    TREND_CSS,
    load_all_scans,
    render_trends_html,
    trend_series,
    vehicle_history,
)

router = APIRouter()


def _scan_path(name: str) -> Path:
    path = SCANS_DIR / Path(name).name
    if path.suffix != ".json" or not path.exists():
        raise HTTPException(status_code=404, detail="Scan nicht gefunden")
    return path


def _page(title: str, body: str) -> str:
    return (
        '<!doctype html><html lang="de"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{escape(title)}</title><style>{CSS}{TREND_CSS}</style></head>"
        f"<body><main>{body}</main></body></html>"
    )


@router.get("/", response_class=HTMLResponse)
def cockpit() -> str:
    """The interactive web cockpit (single self-contained page, no external assets)."""
    return (
        resources.files("open_mechanic.api")
        .joinpath("static/cockpit.html")
        .read_text(encoding="utf-8")
    )


@router.get("/scans", response_class=HTMLResponse)
def index() -> str:
    rows: list[str] = []
    reports = []
    for path in reversed(list_scans()):
        try:
            report = load_scan(path)
        except ScanFileError:
            rows.append(f'<tr><td>{escape(path.name)}</td><td colspan="4">unlesbar</td></tr>')
            continue
        reports.append(report)
        vehicle = report.vehicle or {}
        title = " ".join(str(vehicle.get(k, "")) for k in ("year", "make", "model")).strip() or "-"
        severity = str((report.diagnosis or {}).get("severity", ""))
        badge = (
            f'<span class="badge {escape(severity)}">{escape(SEVERITY_LABEL.get(severity, severity))}</span>'
            if severity
            else '<span class="muted">keine</span>'
        )
        name = escape(path.name)
        rows.append(
            f"<tr><td>{escape(report.created_at.replace('T', ' '))}</td><td>{escape(title)}</td>"
            f"<td>{', '.join(escape(p.title) for p in report.phases) or '-'}</td>"
            f"<td>{len(report.dtcs)}</td><td>{badge}</td>"
            f'<td><a href="/scans/{name}">Bericht</a> · <a href="/scans/{name}/csv">CSV</a></td></tr>'
        )

    body = [
        "<h1>open-mechanic</h1>",
        '<p class="muted">Gespeicherte Komplett-Scans (nur lesend)</p>',
    ]
    if not rows:
        body.append(
            '<div class="card">Noch keine Scans. Im Terminal: <code>open-mechanic scan</code></div>'
        )
    else:
        body.append(
            '<div class="scroll"><table><tr><th>Datum</th><th>Fahrzeug</th><th>Phasen</th>'
            f"<th>Fehler</th><th>Diagnose</th><th></th></tr>{''.join(rows)}</table></div>"
        )
    if reports:
        body.append(render_trends_html(trend_series(vehicle_history(reports[0], reports))))
    if len(reports) >= 2:
        newest, previous = reports[0], reports[1]
        changes = significant(compare_scans(previous, newest), limit=10)
        body.append(f"<h2>Veränderungen seit {escape(previous.created_at[:10])}</h2>")
        if changes:
            items = "".join(
                f"<li>{escape(PHASES[c.phase].title if c.phase in PHASES else c.phase)} – "
                f"{escape(label_for(c.channel))}: "
                f"{c.old_avg:g} → {c.new_avg:g} {escape(c.unit or '')} "
                f"({f'{c.percent:+.1f} %' if c.percent is not None else 'neu'})</li>"
                for c in changes
            )
            body.append(f"<ul>{items}</ul>")
        else:
            body.append('<p class="info">Keine nennenswerten Veränderungen.</p>')
    return _page("open-mechanic", "".join(body))


@router.get("/scans/{name}", response_class=HTMLResponse)
def scan_report(name: str) -> str:
    try:
        return render_report(load_scan(_scan_path(name)), load_all_scans())
    except ScanFileError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/scans/{name}/werkstatt", response_class=HTMLResponse)
def scan_workshop(name: str) -> str:
    from open_mechanic.workshop import render_workshop

    try:
        return render_workshop(load_scan(_scan_path(name)))
    except ScanFileError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/scans/{name}/csv", response_class=PlainTextResponse)
def scan_csv(name: str) -> PlainTextResponse:
    path = _scan_path(name)
    try:
        report = load_scan(path)
    except ScanFileError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return PlainTextResponse(
        csv_text(report),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{path.stem}.csv"'},
    )


@router.get("/api/scans")
def scans_json() -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    for path in list_scans():
        try:
            report = load_scan(path)
        except ScanFileError:
            continue
        result.append(
            {
                "file": path.name,
                "created_at": report.created_at,
                "vehicle": report.vehicle,
                "phases": [phase.phase for phase in report.phases],
                "dtcs": [dtc.get("code") for dtc in report.dtcs],
                "severity": (report.diagnosis or {}).get("severity"),
            }
        )
    return result
