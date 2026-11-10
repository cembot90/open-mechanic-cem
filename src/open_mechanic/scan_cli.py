"""CLI commands for the full scan workflow (German UI).

open-mechanic scan        # alle Sensoren, Phasen Leerlauf / Drehzahl / Fahrt
open-mechanic diagnose    # letzten Scan (oder --file) mit Claude auswerten
open-mechanic scans       # gespeicherte Scans anzeigen
open-mechanic export      # Rohdaten eines Scans als CSV
"""

from __future__ import annotations

# pyright: reportMissingTypeStubs=false
import argparse
from collections import Counter
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

import anthropic
import obd
from rich.console import Console
from rich.live import Live
from rich.markup import escape as rich_escape
from rich.panel import Panel
from rich.prompt import Prompt
from rich.table import Table
from rich.text import Text

from open_mechanic import usage
from open_mechanic.ai.scan_diagnose import (
    ScanDiagnosis,
    ScanDiagnosticEngine,
    ScanDiagnosticError,
    format_scan_for_prompt,
)
from open_mechanic.compare import (
    compare_scans,
    find_previous_scan,
    format_trend_for_prompt,
    same_vehicle,
    significant,
)
from open_mechanic.connection import OBDConnection
from open_mechanic.dtc import DTCReader
from open_mechanic.dtc_history import record_codes, summarize
from open_mechanic.dtc_texts import german_text, load_dtc_texts, remember_dtc_texts
from open_mechanic.extended_pids import EXTENDED_BY_PID
from open_mechanic.fullscan import (
    DEFAULT_PHASES,
    PHASES,
    ScanFileError,
    ScanReport,
    export_csv,
    latest_scan,
    list_scans,
    load_scan,
    run_phase,
    save_scan,
)
from open_mechanic.local_store import VehicleProfile
from open_mechanic.monitor_tests import is_near_limit, read_monitor_tests
from open_mechanic.pid_packs import load_packs
from open_mechanic.report_html import render_report
from open_mechanic.sensors import Reading, discover_sensors, label_for, read_all
from open_mechanic.settings import load_settings
from open_mechanic.trends import (
    format_series_for_prompt,
    load_all_scans,
    trend_series,
    vehicle_history,
)

SEVERITY_DE: dict[str, tuple[str, str]] = {
    "info": ("green", "OK / Info"),
    "warning": ("yellow", "Warnung"),
    "critical": ("red", "Kritisch"),
    "do_not_drive": ("bold red", "NICHT WEITERFAHREN"),
}
URGENCY_DE: dict[str, str] = {
    "immediate": "sofort",
    "soon": "in den nächsten Tagen",
    "next_service": "bei der nächsten Inspektion",
    "monitor": "beobachten",
}
DIFFICULTY_DE: dict[str, str] = {
    "easy": "leicht",
    "moderate": "mittel",
    "hard": "schwer",
    "professional_only": "nur Werkstatt",
}
ASSESSMENT_STYLE: dict[str, str] = {"normal": "green", "auffaellig": "yellow", "kritisch": "red"}
LIVE_CHANNELS: list[tuple[str, str]] = [
    ("RPM", "U/min"),
    ("SPEED", "km/h"),
    ("COOLANT_TEMP", "°C"),
    ("DPF_BANK1_DELTA", "kPa"),
]


def add_scan_parsers(subparsers: Any, add_connection_args: Any) -> None:
    scan = subparsers.add_parser(
        "scan", help="Komplett-Scan: alle Sensoren in den Phasen Leerlauf/Drehzahl/Fahrt"
    )
    add_connection_args(scan)
    scan.add_argument(
        "--phases",
        default=",".join(DEFAULT_PHASES),
        help="Phasen, kommagetrennt: idle,revved,drive (Standard: alle)",
    )
    scan.add_argument("--duration", type=float, default=None, help="Sekunden für idle/revved")
    scan.add_argument("--drive-duration", type=float, default=None, help="Sekunden für die Fahrt")
    scan.add_argument("--notes", default=None, help="Symptome in eigenen Worten")
    scan.add_argument("--no-ai", action="store_true", help="Nur aufzeichnen, nicht auswerten")
    scan.add_argument("--yes", action="store_true", help="Phasen ohne Nachfrage starten")
    scan.add_argument(
        "--warmup", action="store_true", help="Vor dem Leerlauf automatisch auf warmen Motor warten"
    )

    diagnose = subparsers.add_parser("diagnose", help="Gespeicherten Scan mit Claude auswerten")
    diagnose.add_argument("--file", type=Path, default=None, help="Scan-Datei (Standard: letzter)")
    diagnose.add_argument("--notes", default=None, help="Symptome in eigenen Worten")
    diagnose.add_argument(
        "--cached", action="store_true", help="Gespeicherte Diagnose anzeigen statt neu anfragen"
    )

    subparsers.add_parser("scans", help="Gespeicherte Scans auflisten")

    check = subparsers.add_parser("check", help="Selbsttest: Python, Pakete, Claude API, Adapter")
    check.add_argument("--port", default=None, help="Adapter für --live (sonst automatisch)")
    check.add_argument("--live", action="store_true", help="Zusätzlich Drehzahl/Spannung auslesen")
    check.add_argument("--ble", action="store_true", help="Auch nach Bluetooth-LE-Adaptern suchen")
    check.add_argument("--no-api", action="store_true", help="Claude API nicht prüfen")

    pid_test = subparsers.add_parser(
        "pid-test", help="Herstellerspezifische PID roh abfragen (für Sensor-Pakete)"
    )
    add_connection_args(pid_test)
    pid_test.add_argument("--pid", required=True, help="PID in Hex, z. B. F40C")
    pid_test.add_argument("--mode", default="22", help="Modus in Hex (Standard 22)")
    pid_test.add_argument("--header", default="7E0", help="Steuergerät-Header (Standard 7E0)")
    pid_test.add_argument("--formula", default=None, help="Formel testen, z. B. (A*256+B)/100")

    subparsers.add_parser("service", help="Wartungs-Erinnerungen anzeigen")
    remind = subparsers.add_parser(
        "remind", help="Fällige Erinnerungen jetzt senden (für cron/launchd/Aufgabenplanung)"
    )
    remind.add_argument("--test", action="store_true", help="Testnachricht senden")
    usage_cmd = subparsers.add_parser("usage", help="KI-Kosten: Monatsübersicht und Limit")
    usage_cmd.add_argument(
        "--limit", type=float, default=None, help="Monatslimit in USD (0 = kein Limit)"
    )
    subparsers.add_parser(
        "dtc-history", help="Fehlercode-Verlauf: wann aufgetaucht, verschwunden, wiedergekommen"
    )

    vehicles = subparsers.add_parser("vehicles", help="Mehrere Fahrzeuge verwalten")
    vehicles.add_argument(
        "action", nargs="?", choices=["list", "add", "use", "delete"], default="list"
    )
    vehicles.add_argument("name", nargs="?", default=None, help="Name (add) bzw. ID (use/delete)")

    drive = subparsers.add_parser("drive", help="Fahrt-Logger mit DPF-Regenerations-Wächter")
    add_connection_args(drive)
    drive.add_argument("--interval", type=float, default=2.0, help="Sekunden zwischen Messungen")
    subparsers.add_parser("regen", help="DPF-Regenerationen und Fahrten auswerten")

    battery = subparsers.add_parser(
        "battery", help="Batterie-Test: Ruhe-, Anlass- und Ladespannung"
    )
    add_connection_args(battery)

    backup = subparsers.add_parser("backup", help="Alle eigenen Daten als ZIP sichern (ohne .env)")
    backup.add_argument("--out", type=Path, default=None, help="Ziel-ZIP")
    restore = subparsers.add_parser("restore", help="Backup-ZIP wiederherstellen")
    restore.add_argument("file", type=Path, help="Backup-ZIP")

    logbook = subparsers.add_parser("logbook", help="Wartungs-Logbuch anzeigen oder ergänzen")
    logbook.add_argument("text", nargs="?", default=None, help='Eintrag, z. B. "Ölwechsel 5W-30"')
    logbook.add_argument("--km", type=int, default=None, help="Kilometerstand")
    logbook.add_argument("--date", default=None, help="Datum JJJJ-MM-TT (Standard: heute)")
    logbook.add_argument("--cost", type=float, default=None, help="Kosten")

    serve = subparsers.add_parser(
        "serve", help="Bedienoberfläche im Browser: Cockpit, Scan-Assistent, Berichte"
    )
    serve.add_argument("--port", type=int, default=8765, help="Port (Standard 8765)")
    serve.add_argument("--open", action="store_true", help="Browser automatisch öffnen")
    serve.add_argument(
        "--lan", action="store_true", help="Auch im WLAN erreichbar (Handy) - mit Zugangscode"
    )

    ble_scan = subparsers.add_parser("ble-scan", help="Bluetooth-LE-OBD-Adapter in der Nähe suchen")
    ble_scan.add_argument("--timeout", type=float, default=8.0, help="Suchdauer in Sekunden")

    report = subparsers.add_parser("report", help="HTML-Bericht eines Scans (für die Werkstatt)")
    report.add_argument("--file", type=Path, default=None, help="Scan-Datei (Standard: letzter)")
    report.add_argument("--out", type=Path, default=None, help="Ziel-HTML")
    report.add_argument("--open", action="store_true", help="Bericht danach im Browser öffnen")
    report.add_argument(
        "--werkstatt", action="store_true", help="Druckbare Werkstatt-Unterlagen statt Bericht"
    )

    compare = subparsers.add_parser("compare", help="Zwei Scans vergleichen (Trend/Verschleiß)")
    compare.add_argument(
        "--old", type=Path, default=None, help="Älterer Scan (Standard: vorletzter)"
    )
    compare.add_argument("--new", type=Path, default=None, help="Neuerer Scan (Standard: letzter)")
    compare.add_argument("--all", action="store_true", help="Auch kleine Veränderungen zeigen")

    export = subparsers.add_parser("export", help="Rohdaten eines Scans als CSV exportieren")
    export.add_argument("--file", type=Path, default=None, help="Scan-Datei (Standard: letzter)")
    export.add_argument("--out", type=Path, default=None, help="Ziel-CSV")


def parse_phases(value: str) -> list[str]:
    phases = [part.strip().lower() for part in value.split(",") if part.strip()]
    unknown = [phase for phase in phases if phase not in PHASES]
    if unknown or not phases:
        raise ValueError(
            f"Unbekannte Phase(n): {', '.join(unknown) or '-'} - erlaubt: {', '.join(PHASES)}"
        )
    return phases


def _read_vin(raw: Any) -> str | None:
    try:
        response = raw.query(obd.commands.VIN, force=True)
    except Exception:
        return None
    if response is None or response.is_null() or not response.value:
        return None
    value = response.value
    text = value.decode(errors="ignore") if isinstance(value, bytes | bytearray) else str(value)
    text = text.strip().strip("\x00")
    return text or None


def _live_text(phase_title: str, sweep: int, readings: dict[str, Reading]) -> Text:
    text = Text()
    text.append(f"{phase_title}", style="bold cyan")
    text.append(f"  Durchlauf {sweep}  |  {len(readings)} Messwerte", style="dim")
    for channel, unit in LIVE_CHANNELS:
        reading = readings.get(channel)
        if reading is not None:
            text.append(f"\n{label_for(channel)}: ", style="bold")
            text.append(f"{reading.value} {unit}")
    text.append("\nCtrl-C beendet die Phase vorzeitig (Daten bleiben erhalten).", style="dim")
    return text


def _odometer_km(raw: Any) -> int | None:
    try:
        response = raw.query(EXTENDED_BY_PID[0xA6], force=True)
    except Exception:
        return None
    if response is None or response.is_null():
        return None
    value = getattr(response.value, "magnitude", response.value)
    return int(value) if isinstance(value, int | float) else None


def build_scan_report(
    connection: OBDConnection,
    raw: Any,
    sensors: list[Any],
    profile: VehicleProfile | None,
    notes: str | None,
) -> ScanReport:
    """Everything a scan records before its phases: VIN, codes, readiness, Mode 06..."""
    from open_mechanic.tools import (
        FREEZE_FRAME_COMMANDS,
        _query_named_commands,
        _readiness_rows,
    )

    dtcs = DTCReader(connection).get_dtcs()
    record_codes([asdict(d) for d in dtcs], _odometer_km(raw))
    status_cmd = getattr(obd.commands, "STATUS", None)
    readiness = _readiness_rows(raw, "STATUS", status_cmd) if status_cmd is not None else []
    freeze_frame = _query_named_commands(raw, FREEZE_FRAME_COMMANDS)
    return ScanReport(
        created_at=datetime.now().isoformat(timespec="seconds"),
        vehicle=asdict(profile) if profile is not None else None,
        port=connection.get_port(),
        protocol=raw.protocol_name() if raw is not None else "unknown",
        vin=_read_vin(raw),
        sensor_count=len(sensors),
        sensor_sources=dict(Counter(sensor.source for sensor in sensors)),
        dtcs=[asdict(dtc) for dtc in dtcs],
        readiness=readiness,
        freeze_frame=[row for row in freeze_frame if row.get("status") == "ok"],
        monitor_tests=read_monitor_tests(raw),
        notes=notes,
    )


def run_scan(args: argparse.Namespace, console: Console, profile: VehicleProfile | None) -> int:
    try:
        phases = parse_phases(str(getattr(args, "phases", ",".join(DEFAULT_PHASES))))
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        return 2

    connection = OBDConnection(
        port=getattr(args, "port", None),
        protocol=getattr(args, "protocol", None),
        baudrate=getattr(args, "baudrate", 115200),
        timeout=getattr(args, "timeout", 10.0),
        max_retries=1,
    )
    console.print(
        Panel(Text("open-mechanic Komplett-Scan", style="bold cyan"), border_style="cyan")
    )
    console.print("[dim]Nur lesend: es werden keine Fehler gelöscht oder Werte geschrieben.[/dim]")
    if not connection.connect():
        console.print(
            "[bold yellow]Keine Verbindung zum OBD-Adapter.[/bold yellow]\n"
            "[dim]WLAN-Dongle: Mac mit dem Dongle-WLAN verbinden. USB: Kabel prüfen. "
            "Ohne Auto testen: --port sim://healthy[/dim]"
        )
        return 1

    raw = connection.get_connection()
    protocol = raw.protocol_name() if raw is not None else "unknown"
    console.print(f"[green]Verbunden[/green] [dim]{protocol} über {connection.get_port()}[/dim]")

    try:
        with console.status("Suche alle unterstützten Sensoren..."):
            sensors = discover_sensors(raw, load_packs())
            report = build_scan_report(
                connection, raw, sensors, profile, getattr(args, "notes", None)
            )
        dtcs = report.dtcs
        monitor_tests = report.monitor_tests

        sources = Counter(sensor.source for sensor in sensors)
        console.print(
            f"[bold]{len(sensors)} Sensoren gefunden[/bold] "
            + "[dim]("
            + ", ".join(f"{source}: {count}" for source, count in sources.items())
            + ")[/dim]"
        )
        if monitor_tests:
            failed = sum(1 for row in monitor_tests if not row["passed"])
            near = sum(1 for row in monitor_tests if is_near_limit(row))
            console.print(
                f"[bold]Mode 06:[/bold] {len(monitor_tests)} Prüfergebnisse, "
                f"[red]{failed} nicht bestanden[/red], [yellow]{near} knapp[/yellow]"
            )
        if dtcs:
            console.print(
                "[red]Fehlercodes:[/red] " + ", ".join(f"{d['code']} ({d['status']})" for d in dtcs)
            )
            texts = load_dtc_texts()
            for dtc in dtcs:
                meaning = german_text(str(dtc["code"]), None, texts)
                if meaning:
                    console.print(f"  [dim]{dtc['code']}: {meaning}[/dim]")

        for phase_key in phases:
            phase = PHASES[phase_key]
            duration = (
                getattr(args, "drive_duration", None)
                if phase_key == "drive"
                else getattr(args, "duration", None)
            )
            seconds = duration if duration is not None else phase.default_duration
            if phase_key == "idle":
                coolant = _coolant(raw)
                if coolant is not None and coolant < WARM_COOLANT:
                    console.print(
                        f"[yellow]Motor ist noch kalt ({coolant:.0f} °C). Kalte Werte verfälschen "
                        "die Diagnose.[/yellow]"
                    )
                    wait = getattr(args, "warmup", False)
                    if not wait and not getattr(args, "yes", False):
                        wait = (
                            Prompt.ask("w = warten bis warm, Enter = trotzdem", default="")
                            .strip()
                            .lower()
                            == "w"
                        )
                    if wait:
                        wait_for_warmup(raw, console)
            console.print(
                Panel(
                    f"{phase.instructions}\n\n[dim]Dauer: ca. {seconds:.0f} s[/dim]",
                    title=f"[bold]Phase: {phase.title}[/bold]",
                    border_style="blue",
                )
            )
            if not getattr(args, "yes", False):
                answer = (
                    Prompt.ask("Enter = starten, s = überspringen, q = Scan beenden", default="")
                    .strip()
                    .lower()
                )
                if answer == "q":
                    break
                if answer == "s":
                    continue

            with Live(console=console, refresh_per_second=4) as live:

                def show_progress(
                    sweep: int, readings: dict[str, Reading], title: str = phase.title
                ) -> None:
                    live.update(_live_text(title, sweep, readings))

                result = run_phase(
                    raw, sensors, phase_key, seconds, on_sweep=show_progress, min_interval=0.2
                )
            report.phases.append(result)
            save_scan(report)
            console.print(
                f"[green]✓ {phase.title}[/green] [dim]{result.sweeps} Durchläufe, "
                f"{len(result.channels)} Kanäle[/dim]"
            )
            for warning in result.warnings:
                console.print(f"  [yellow]! {warning}[/yellow]")
    except KeyboardInterrupt:
        console.print("\n[yellow]Scan abgebrochen.[/yellow]")
        return 130
    finally:
        connection.disconnect()

    path = save_scan(report)
    console.print(f"[bold]Scan gespeichert:[/bold] {path}")
    if not report.phases:
        console.print("[yellow]Keine Phase aufgezeichnet.[/yellow]")
        return 0
    if getattr(args, "no_ai", False):
        console.print("[dim]Auswerten mit: open-mechanic diagnose[/dim]")
        return 0
    return diagnose_report(report, console)


def trend_for(report: ScanReport) -> str | None:
    previous = find_previous_scan(report)
    if previous is None:
        return None
    parts = [format_trend_for_prompt(previous, significant(compare_scans(previous, report)))]
    long_term = format_series_for_prompt(trend_series(vehicle_history(report, load_all_scans())))
    if long_term:
        parts.append(long_term)
    return "\n\n".join(parts)


def diagnose_report(
    report: ScanReport,
    console: Console,
    engine: ScanDiagnosticEngine | None = None,
) -> int:
    estimate_chars = len(format_scan_for_prompt(report, load_settings())) + 2500
    low, high = usage.estimate_range(load_settings().model, estimate_chars, "diagnose")
    console.print(f"[dim]Geschätzte Kosten dieser Diagnose: {usage.format_range(low, high)}[/dim]")
    trend = trend_for(report)
    if trend is not None:
        console.print("[dim]Vergleiche mit vorherigem Scan desselben Fahrzeugs.[/dim]")
    try:
        active_engine = engine or ScanDiagnosticEngine()
        with console.status("Claude wertet alle Sensoren aus..."):
            diagnosis = active_engine.diagnose(report, trend=trend)
    except ScanDiagnosticError as exc:
        console.print(f"[bold yellow]KI-Diagnose nicht möglich:[/bold yellow] {exc}")
        if exc.offline:
            console.print(
                "[dim]Tipp: WLAN wechseln und dann 'open-mechanic diagnose' ausführen.[/dim]"
            )
        return 0 if exc.offline else 1
    except anthropic.AnthropicError as exc:
        console.print(
            f"[bold yellow]KI-Diagnose nicht möglich:[/bold yellow] {exc}\n"
            "[dim]ANTHROPIC_API_KEY in der .env setzen.[/dim]"
        )
        return 1

    report.diagnosis = asdict(diagnosis)
    save_scan(report)
    if diagnosis.dtc_explanations:
        remember_dtc_texts(diagnosis.dtc_explanations)
    show_diagnosis(console, diagnosis, report)
    return 0


def show_diagnosis(console: Console, diagnosis: ScanDiagnosis, report: ScanReport) -> None:
    style, label = SEVERITY_DE.get(diagnosis.severity, ("yellow", diagnosis.severity))
    vehicle = report.vehicle or {}
    title = " ".join(str(vehicle.get(key, "")) for key in ("year", "make", "model")).strip()
    header = Text()
    header.append(f"Diagnose {title or ''}\n", style="bold white")
    header.append("Schweregrad: ", style="bold")
    header.append(label, style=style)
    header.append("   Dringlichkeit: ", style="bold")
    header.append(URGENCY_DE.get(diagnosis.urgency, diagnosis.urgency))
    console.print(Panel(header, border_style=style.split()[-1]))
    console.print(f"[bold]Zusammenfassung[/bold]\n  {diagnosis.summary}\n")

    if diagnosis.notable_readings:
        table = Table(title="Auffällige / relevante Werte", border_style="dim")
        table.add_column("Sensor", style="bold")
        table.add_column("Phase")
        table.add_column("Beobachtung")
        table.add_column("Bewertung")
        for row in diagnosis.notable_readings:
            assessment = row.get("assessment", "")
            table.add_row(
                label_for(row.get("sensor", "")),
                PHASES[row["phase"]].title if row.get("phase") in PHASES else row.get("phase", ""),
                row.get("observation", ""),
                f"[{ASSESSMENT_STYLE.get(assessment, 'white')}]{assessment}[/]",
            )
        console.print(table)

    if diagnosis.dtc_explanations:
        console.print("[bold]Fehlercodes erklärt[/bold]")
        for explanation in diagnosis.dtc_explanations:
            console.print(
                f"  [red]{explanation.get('code', '')}[/red]: {explanation.get('meaning', '')}"
            )
        console.print()

    if diagnosis.phase_comparison:
        console.print(f"[bold]Phasen-Vergleich[/bold]\n  {diagnosis.phase_comparison}\n")
    for heading, items in (
        ("Mögliche Ursachen", diagnosis.likely_causes),
        ("Reparatur-Schritte", diagnosis.repair_steps),
        ("Empfohlene nächste Schritte", diagnosis.recommended_follow_up),
        ("Hinweise zur Datenqualität", diagnosis.data_quality_notes),
    ):
        if items:
            console.print(f"[bold]{heading}[/bold]")
            for index, item in enumerate(items, 1):
                console.print(f"  {index}. {item}")
            console.print()

    cost = diagnosis.estimated_cost
    console.print(
        f"[bold]Kosten (Schätzung):[/bold] {cost.get('low', 0):,} - {cost.get('high', 0):,} "
        f"{cost.get('currency', '')}".replace(",", ".")
    )
    console.print(
        f"[bold]Selbst machbar:[/bold] {'ja' if diagnosis.diy_feasible else 'nein'} "
        f"[dim]({DIFFICULTY_DE.get(diagnosis.diy_difficulty, diagnosis.diy_difficulty)})[/dim]"
    )
    console.print(f"[dim]Modell: {diagnosis.model}[/dim]")
    console.print(f"[yellow dim]{diagnosis.disclaimer}[/yellow dim]")


def _resolve_scan_path(path: Path | None, console: Console) -> Path | None:
    resolved = path or latest_scan()
    if resolved is None:
        console.print("[yellow]Noch kein Scan vorhanden - zuerst 'open-mechanic scan'.[/yellow]")
    return resolved


def run_diagnose(args: argparse.Namespace, console: Console) -> int:
    path = _resolve_scan_path(getattr(args, "file", None), console)
    if path is None:
        return 1
    try:
        report = load_scan(path)
    except ScanFileError as exc:
        console.print(f"[red]{exc}[/red]")
        return 1
    console.print(f"[dim]Scan: {path}[/dim]")

    if getattr(args, "cached", False):
        if report.diagnosis is None:
            console.print("[yellow]Für diesen Scan gibt es noch keine Diagnose.[/yellow]")
            return 1
        show_diagnosis(console, ScanDiagnosis.from_dict(report.diagnosis), report)
        return 0

    notes = getattr(args, "notes", None)
    if notes:
        report.notes = notes
    return diagnose_report(report, console)


def run_list_scans(console: Console) -> int:
    scans = list_scans()
    if not scans:
        console.print("[yellow]Noch keine Scans gespeichert.[/yellow]")
        return 0
    table = Table(title="Gespeicherte Scans", border_style="dim")
    table.add_column("Datei", style="bold")
    table.add_column("Datum")
    table.add_column("Fahrzeug")
    table.add_column("Phasen")
    table.add_column("Fehler", justify="right")
    table.add_column("Diagnose")
    for path in scans:
        try:
            report = load_scan(path)
        except ScanFileError:
            table.add_row(path.name, "-", "[red]unlesbar[/red]", "-", "-", "-")
            continue
        vehicle = report.vehicle or {}
        diagnosis = report.diagnosis or {}
        severity = diagnosis.get("severity")
        table.add_row(
            path.name,
            report.created_at.replace("T", " "),
            " ".join(str(vehicle.get(k, "")) for k in ("year", "make", "model")).strip() or "-",
            ", ".join(phase.phase for phase in report.phases) or "-",
            str(len(report.dtcs)),
            SEVERITY_DE.get(severity, ("", severity or "-"))[1] if severity else "-",
        )
    console.print(table)
    return 0


def run_export(args: argparse.Namespace, console: Console) -> int:
    path = _resolve_scan_path(getattr(args, "file", None), console)
    if path is None:
        return 1
    try:
        report = load_scan(path)
    except ScanFileError as exc:
        console.print(f"[red]{exc}[/red]")
        return 1
    out = getattr(args, "out", None) or path.with_suffix(".csv")
    export_csv(report, out)
    console.print(f"[green]CSV geschrieben:[/green] {out}")
    return 0


def run_compare(args: argparse.Namespace, console: Console) -> int:
    scans = list_scans()
    new_path = getattr(args, "new", None) or (scans[-1] if scans else None)
    old_path = getattr(args, "old", None)
    if old_path is None and len(scans) >= 2:
        old_path = next((p for p in reversed(scans) if p != new_path), None)
    if new_path is None or old_path is None:
        console.print("[yellow]Zum Vergleichen braucht es mindestens zwei Scans.[/yellow]")
        return 1
    try:
        old, new = load_scan(old_path), load_scan(new_path)
    except ScanFileError as exc:
        console.print(f"[red]{exc}[/red]")
        return 1
    if not same_vehicle(old, new):
        console.print(
            "[yellow]Achtung: die Scans scheinen von verschiedenen Fahrzeugen zu sein.[/yellow]"
        )

    deltas = compare_scans(old, new)
    shown = (
        sorted(deltas, key=lambda d: (d.phase, d.channel))
        if getattr(args, "all", False)
        else significant(deltas)
    )
    table = Table(
        title=f"Vergleich {old.created_at[:10]} → {new.created_at[:10]}", border_style="dim"
    )
    table.add_column("Phase")
    table.add_column("Sensor", style="bold")
    table.add_column("vorher Ø", justify="right")
    table.add_column("jetzt Ø", justify="right")
    table.add_column("Änderung", justify="right")
    for delta in shown:
        pct = delta.percent
        style = "red" if pct is not None and abs(pct) >= 25 else "yellow"
        table.add_row(
            PHASES[delta.phase].title if delta.phase in PHASES else delta.phase,
            label_for(delta.channel),
            f"{delta.old_avg:g} {delta.unit or ''}",
            f"{delta.new_avg:g} {delta.unit or ''}",
            f"[{style}]{pct:+.1f} %[/]" if pct is not None else f"{delta.delta:+g}",
        )
    if not shown:
        console.print("[green]Keine nennenswerten Veränderungen (alle unter 10 %).[/green]")
    else:
        console.print(table)
    return 0


def run_report(args: argparse.Namespace, console: Console) -> int:
    path = _resolve_scan_path(getattr(args, "file", None), console)
    if path is None:
        return 1
    try:
        report = load_scan(path)
    except ScanFileError as exc:
        console.print(f"[red]{exc}[/red]")
        return 1
    if getattr(args, "werkstatt", False):
        from open_mechanic.workshop import render_workshop

        out = getattr(args, "out", None) or path.with_name(path.stem + "-werkstatt.html")
        out.write_text(render_workshop(report), encoding="utf-8")
    else:
        out = getattr(args, "out", None) or path.with_suffix(".html")
        out.write_text(render_report(report, load_all_scans()), encoding="utf-8")
    console.print(f"[green]Bericht geschrieben:[/green] {out}")
    if getattr(args, "open", False):
        import webbrowser

        webbrowser.open(out.resolve().as_uri())
    return 0


def run_ble_scan(args: argparse.Namespace, console: Console) -> int:
    from open_mechanic.ble import BLEError, discover_devices

    try:
        with console.status("Suche Bluetooth-LE-Geräte..."):
            devices = discover_devices(float(getattr(args, "timeout", 8.0)))
    except BLEError as exc:
        console.print(f"[red]{rich_escape(str(exc))}[/red]")
        return 1
    if not devices:
        console.print("[yellow]Keine BLE-Geräte gefunden. Zündung an? Bluetooth erlaubt?[/yellow]")
        return 0
    table = Table(title="Bluetooth-LE-Geräte", border_style="dim")
    table.add_column("Name", style="bold")
    table.add_column("Adresse")
    table.add_column("OBD?")
    for name, address, obd_like in devices:
        table.add_row(name, address, "[green]wahrscheinlich[/green]" if obd_like else "")
    console.print(table)
    console.print('[dim]Verbinden mit: --port "ble://NAME" oder OBD_PORT=ble in der .env[/dim]')
    return 0


WARM_COOLANT = 75.0


def _coolant(raw: Any) -> float | None:
    try:
        response = raw.query(obd.commands.COOLANT_TEMP, force=True)
    except Exception:
        return None
    if response is None or response.is_null():
        return None
    value = getattr(response.value, "magnitude", response.value)
    return float(value) if isinstance(value, int | float) else None


def wait_for_warmup(
    raw: Any,
    console: Console,
    target: float = WARM_COOLANT,
    *,
    poll: float = 5.0,
    max_wait: float = 1200.0,
    clock: Any = None,
    sleep: Any = None,
) -> float | None:
    """Poll coolant temperature until *target* is reached (Ctrl-C or max_wait stops early)."""
    import time

    now = clock or time.monotonic
    pause = sleep or time.sleep
    start = now()
    temperature = _coolant(raw)
    try:
        with console.status("Warte auf warmen Motor...") as status:
            while temperature is not None and temperature < target and now() - start < max_wait:
                status.update(
                    f"Kühlmittel {temperature:.0f} °C - warte bis {target:.0f} °C "
                    "(Ctrl-C = sofort starten)"
                )
                pause(poll)
                temperature = _coolant(raw)
    except KeyboardInterrupt:
        console.print("[yellow]Warten abgebrochen - starte trotzdem.[/yellow]")
    return temperature


def run_check(args: argparse.Namespace, console: Console) -> int:
    from open_mechanic.doctor import FAIL, OK, run_checks

    with console.status("Prüfe Einrichtung..."):
        results = run_checks(
            api=not getattr(args, "no_api", False),
            ble=getattr(args, "ble", False),
            live=getattr(args, "live", False),
            port=getattr(args, "port", None),
        )
    table = Table(title="open-mechanic Selbsttest", border_style="dim")
    table.add_column("Prüfung", style="bold")
    table.add_column("Status")
    table.add_column("Details")
    icons = {OK: "[green]✓ ok[/green]", FAIL: "[red]✗ Fehler[/red]"}
    for result in results:
        table.add_row(
            result.name,
            icons.get(result.status, "[yellow]! Hinweis[/yellow]"),
            rich_escape(result.detail),
        )
    console.print(table)
    return 1 if any(result.status == FAIL for result in results) else 0


def run_pid_test(args: argparse.Namespace, console: Console) -> int:
    from open_mechanic.pid_packs import PackError, byte_variables, compile_formula, raw_command

    try:
        mode = args.mode.upper()
        pid = args.pid.upper()
        header = args.header.upper()
        int(mode + pid + header, 16)
        if len(pid) % 2 or len(mode) % 2:
            raise ValueError
        evaluate = compile_formula(args.formula) if args.formula else None
    except ValueError as exc:
        message = (
            str(exc) if isinstance(exc, PackError) else "PID, Modus und Header müssen Hex sein."
        )
        console.print(f"[red]{message}[/red]")
        return 2

    connection = OBDConnection(
        port=getattr(args, "port", None),
        protocol=getattr(args, "protocol", None),
        baudrate=getattr(args, "baudrate", 115200),
        timeout=getattr(args, "timeout", 10.0),
        max_retries=1,
    )
    if not connection.connect():
        console.print("[yellow]Keine Verbindung zum OBD-Adapter.[/yellow]")
        return 1
    try:
        raw: Any = connection.get_connection()
        response = raw.query(raw_command(header, mode, pid), force=True)
    finally:
        connection.disconnect()

    if response is None or response.is_null() or not response.value:
        console.print(
            f"[yellow]Keine Antwort auf {header} {mode}{pid}.[/yellow] "
            "[dim]Falscher Header/PID oder vom Steuergerät nicht unterstützt.[/dim]"
        )
        return 1
    data = bytes(response.value)
    variables = byte_variables(data)
    console.print(f"[green]Antwort von {header} auf {mode}{pid}:[/green] {data.hex(' ').upper()}")
    console.print("  " + "  ".join(f"{name}={int(value)}" for name, value in variables.items()))
    if evaluate is not None:
        try:
            console.print(f"[bold]{args.formula} = {evaluate(variables):g}[/bold]")
        except (PackError, ZeroDivisionError) as exc:
            console.print(f"[red]Formel nicht auswertbar: {exc}[/red]")
            return 1
    return 0


def run_logbook(args: argparse.Namespace, console: Console) -> int:
    from open_mechanic.logbook import add_entry, load_logbook

    text = getattr(args, "text", None)
    if text:
        try:
            entry = add_entry(
                text,
                getattr(args, "km", None),
                getattr(args, "date", None),
                getattr(args, "cost", None),
            )
        except ValueError:
            console.print("[red]Datum bitte als JJJJ-MM-TT angeben.[/red]")
            return 2
        console.print(f"[green]Eingetragen:[/green] {entry.date} {entry.text}")
    entries = load_logbook()
    if not entries:
        console.print(
            '[yellow]Logbuch ist leer.[/yellow] [dim]Beispiel: open-mechanic logbook "DPF gereinigt" --km 182000[/dim]'
        )
        return 0
    table = Table(title="Wartungs-Logbuch", border_style="dim")
    table.add_column("Datum")
    table.add_column("km", justify="right")
    table.add_column("Eintrag", style="bold")
    table.add_column("Kosten", justify="right")
    for entry in entries:
        table.add_row(
            entry.date,
            f"{entry.km:,}".replace(",", ".") if entry.km is not None else "",
            entry.text,
            f"{entry.cost:.2f}" if entry.cost is not None else "",
        )
    console.print(table)
    return 0


def run_serve(args: argparse.Namespace, console: Console, runner: Any = None) -> int:
    try:
        import uvicorn

        from open_mechanic.api import create_app
    except ImportError:
        console.print('[red]Für die Weboberfläche: pip install -e ".\\[api]"[/red]')
        return 1
    port = int(getattr(args, "port", 8765))
    url = f"http://127.0.0.1:{port}/"
    host, token, lan_url = "127.0.0.1", None, None
    if getattr(args, "lan", False):
        import secrets

        host, token = "0.0.0.0", secrets.token_urlsafe(9)
        lan_url = f"http://{lan_ip()}:{port}/?t={token}"
    console.print(f"[green]open-mechanic läuft auf[/green] {url} [dim](Ctrl-C beendet)[/dim]")
    if lan_url:
        console.print(
            Panel(
                f"[bold]Auf dem Handy öffnen:[/bold]\n{lan_url}\n\n"
                "[dim]Handy und Laptop müssen im selben WLAN sein (z. B. beide im WLAN des OBD-Dongles). "
                "Wer diesen Link hat, kann das Cockpit bedienen - nur in vertrauenswürdigen WLANs nutzen, "
                "nie in öffentlichen.[/dim]",
                title="Handy-Modus",
                border_style="red",
            )
        )
    if getattr(args, "open", False):
        import webbrowser

        webbrowser.open(url)
    app = create_app(lan_token=token, lan_url=lan_url)
    app.state.session.start_background()
    try:
        (runner or uvicorn.run)(app, host=host, port=port, log_level="warning")
    finally:
        app.state.session.stop_background()
    return 0


def lan_ip() -> str:
    """This computer's address in the local network (no packets are sent)."""
    import socket

    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("10.255.255.255", 1))
        return str(probe.getsockname()[0])
    except OSError:
        return "127.0.0.1"
    finally:
        probe.close()


def run_backup(args: argparse.Namespace, console: Console) -> int:
    from open_mechanic.backup import create_backup

    path = create_backup(getattr(args, "out", None))
    console.print(
        f"[green]Backup gespeichert:[/green] {path} [dim](ohne .env / API-Schlüssel)[/dim]"
    )
    return 0


def run_restore(args: argparse.Namespace, console: Console) -> int:
    from open_mechanic.backup import BackupError, restore_backup

    try:
        count = restore_backup(args.file)
    except BackupError as exc:
        console.print(f"[red]{rich_escape(str(exc))}[/red]")
        return 1
    console.print(f"[green]{count} Dateien wiederhergestellt[/green] nach local_data/")
    return 0


def run_service(console: Console) -> int:
    from open_mechanic.maintenance import maintenance_overview

    overview = maintenance_overview()
    km = overview["current_km"]
    km_text = f"{km:,} km".replace(",", ".") if km is not None else "unbekannt"
    console.print(
        f"[bold]Aktueller km-Stand:[/bold] {km_text} [dim]({overview['km_source'] or '-'})[/dim]"
    )
    styles = {
        "overdue": "[red]überfällig[/red]",
        "soon": "[yellow]bald fällig[/yellow]",
        "ok": "[green]ok[/green]",
    }
    table = Table(title="Wartung", border_style="dim")
    for column in ("Arbeit", "Zuletzt", "Fällig bei", "Status"):
        table.add_column(column)
    for item in overview["items"]:
        last = item["last_date"] or "-"
        if item["last_km"] is not None:
            last += f" / {item['last_km']:,} km".replace(",", ".")
        due = []
        if item["due_km"] is not None:
            due.append(f"{item['due_km']:,} km".replace(",", "."))
        if item["due_date"]:
            due.append(item["due_date"])
        table.add_row(
            item["name"],
            last,
            " oder ".join(due) or "-",
            styles.get(item["state"], "[dim]nicht im Logbuch[/dim]"),
        )
    console.print(table)
    console.print(
        '[dim]Erledigt? Eintragen mit: open-mechanic logbook "Ölwechsel" --km 190000[/dim]'
    )
    return 0


def run_battery(args: argparse.Namespace, console: Console) -> int:
    from open_mechanic.battery import STEP_INSTRUCTIONS, STEP_TITLES, STEPS, run_step, save_result

    connection = OBDConnection(
        port=getattr(args, "port", None),
        protocol=getattr(args, "protocol", None),
        baudrate=getattr(args, "baudrate", 115200),
        timeout=getattr(args, "timeout", 10.0),
        max_retries=1,
    )
    if not connection.connect():
        console.print("[yellow]Keine Verbindung zum OBD-Adapter.[/yellow]")
        return 1
    styles = {"good": "green", "ok": "green", "warn": "yellow", "bad": "red", "fail": "red"}
    results: dict[str, dict[str, Any]] = {}
    try:
        raw = connection.get_connection()
        for step in STEPS:
            console.print(
                Panel(
                    STEP_INSTRUCTIONS[step],
                    title=f"[bold]{STEP_TITLES[step]}[/bold]",
                    border_style="blue",
                )
            )
            answer = Prompt.ask("Enter = messen, s = überspringen", default="").strip().lower()
            if answer == "s":
                continue
            with console.status("Messe..."):
                results[step] = run_step(raw, step)
            result = results[step]
            value = f"{result['value']:.2f} V " if result.get("value") is not None else ""
            console.print(f"[{styles[result['state']]}]{value}{result['text']}[/]")
    finally:
        connection.disconnect()
    if results:
        save_result(results)
        console.print("[dim]Ergebnis gespeichert - fließt in künftige Diagnosen ein.[/dim]")
    return 0


def _drive_text(trip: Any, detector: Any, now: float) -> Text:
    state = detector.state(now)
    text = Text()
    text.append("Fahrt-Logger", style="bold cyan")
    text.append(
        f"  {trip.duration_s / 60:.1f} min · {trip.distance_km} km · {trip.samples} Messungen",
        style="dim",
    )
    if state["active"]:
        minutes = (state["seconds"] or 0) / 60
        text.append(f"\n🔥 DPF-Regeneration läuft seit {minutes:.1f} min", style="bold red")
        text.append(
            " - Motor jetzt nicht abstellen, möglichst gleichmäßig weiterfahren.", style="red"
        )
    else:
        text.append("\nKeine Regeneration aktiv.", style="green")
    if state["temp"] is not None:
        text.append(f"  Abgas/DPF {state['temp']:.0f} °C", style="dim")
    if state["trigger"] is not None:
        text.append(f"  Beladung ~{state['trigger']:.0f} %", style="dim")
    text.append("\nCtrl-C beendet die Aufzeichnung.", style="dim")
    return text


def run_drive(
    args: argparse.Namespace, console: Console, sleep: Any = None, clock: Any = None
) -> int:
    import time

    from open_mechanic.regen import DRIVE_SENSORS, RegenDetector, Trip, _value, save_trip

    pause = sleep or time.sleep
    now = clock or time.time
    connection = OBDConnection(
        port=getattr(args, "port", None),
        protocol=getattr(args, "protocol", None),
        baudrate=getattr(args, "baudrate", 115200),
        timeout=getattr(args, "timeout", 10.0),
        max_retries=1,
    )
    if not connection.connect():
        console.print("[yellow]Keine Verbindung zum OBD-Adapter.[/yellow]")
        return 1
    raw = connection.get_connection()
    sensors = [s for s in discover_sensors(raw) if s.name in DRIVE_SENSORS]
    trip, detector = Trip(started_at=now()), RegenDetector()
    try:
        with Live(console=console, refresh_per_second=2) as live:
            while True:
                ts = now()
                readings = read_all(raw, sensors)
                km = _value(readings, "ODOMETER")
                trip.feed(ts, readings, km)
                detector.feed(ts, readings, km)
                live.update(_drive_text(trip, detector, ts))
                pause(float(getattr(args, "interval", 2.0)))
    except KeyboardInterrupt:
        pass
    finally:
        connection.disconnect()
    detector.finish(now(), trip.last_km)
    summary = trip.summary(detector.events)
    save_trip(summary, detector.events)
    console.print(
        f"[green]Fahrt gespeichert:[/green] {summary['distance_km']} km, {summary['duration_min']} min, "
        f"{summary['regens']} Regeneration(en), davon {summary['regens_aborted']} abgebrochen"
    )
    for event in detector.events:
        style = "green" if event.completed else "red"
        console.print(
            f"  [{style}]{event.started_at[11:16]} {event.duration_s / 60:.1f} min: {event.reason}[/]"
        )
    return 0


def run_regen(console: Console) -> int:
    from open_mechanic.maintenance import current_mileage
    from open_mechanic.regen import load_regens, regen_stats

    stats = regen_stats(current_mileage()[0])
    if not stats["trips"] and not stats["count"]:
        console.print(
            "[yellow]Noch keine Fahrten aufgezeichnet.[/yellow] [dim]Starten mit: open-mechanic drive[/dim]"
        )
        return 0
    table = Table(title="DPF-Regenerationen", show_header=False, border_style="dim")
    table.add_column("", style="bold")
    table.add_column("")
    table.add_row("Fahrten", f"{stats['trips']} ({stats['total_km']} km)")
    table.add_row("Regenerationen", f"{stats['count']} (abgebrochen: {stats['aborted']})")
    table.add_row("Ø Abstand", f"{stats['avg_km_between']} km" if stats["avg_km_between"] else "-")
    table.add_row(
        "Seit der letzten",
        f"{stats['km_since_last']} km" if stats["km_since_last"] is not None else "-",
    )
    table.add_row(
        "Kurzstrecken",
        f"{stats['short_trip_share']} %" if stats["short_trip_share"] is not None else "-",
    )
    console.print(table)
    for event in load_regens()[-10:]:
        style = "green" if event.get("completed") else "red"
        console.print(
            f"  [{style}]{event.get('started_at', '')[:16].replace('T', ' ')} · "
            f"{float(event.get('duration_s') or 0) / 60:.1f} min · {event.get('reason')}[/]"
        )
    return 0


def run_vehicles(args: argparse.Namespace, console: Console) -> int:
    from open_mechanic import vehicles

    action, name = getattr(args, "action", "list"), getattr(args, "name", None)
    try:
        if action == "add":
            if not name:
                raise vehicles.VehicleError(
                    'Name fehlt, z. B.: open-mechanic vehicles add "Familien-Auto"'
                )
            console.print(f"[green]Neues Fahrzeug angelegt und aktiviert:[/green] {name}")
            vehicles.add_vehicle(name)
        elif action in {"use", "delete"}:
            if not name:
                raise vehicles.VehicleError("ID fehlt - siehe: open-mechanic vehicles")
            if action == "use":
                vehicles.switch_vehicle(name)
                console.print(f"[green]Aktives Fahrzeug:[/green] {name}")
            else:
                vehicles.delete_vehicle(name)
                console.print(f"[green]Gelöscht:[/green] {name}")
    except vehicles.VehicleError as exc:
        console.print(f"[red]{rich_escape(str(exc))}[/red]")
        return 1
    table = Table(title="Fahrzeuge", border_style="dim")
    table.add_column("ID", style="bold")
    table.add_column("Fahrzeug")
    table.add_column("")
    for item in vehicles.list_vehicles():
        table.add_row(item["id"], item["label"], "[green]aktiv[/green]" if item["active"] else "")
    console.print(table)
    return 0


def run_dtc_history(console: Console) -> int:
    rows = summarize()
    if not rows:
        console.print(
            "[yellow]Noch keine Auslesungen gespeichert.[/yellow] [dim]Jeder Scan und jedes Fehlercodes-Lesen im Cockpit wird festgehalten.[/dim]"
        )
        return 0
    texts = load_dtc_texts()
    table = Table(title="Fehlercode-Verlauf", border_style="dim")
    for column in ("Code", "Bedeutung", "Erstmals", "Zuletzt", "Wiedergekommen", "Status"):
        table.add_column(column)
    for row in rows:
        table.add_row(
            row["code"],
            german_text(row["code"], "", texts) or "",
            str(row["first_seen"])[:10],
            str(row["last_seen"])[:10],
            f"{row['returned']}x" if row["returned"] else "-",
            "[red]aktiv[/red]"
            if row["active"]
            else f"[green]weg seit {str(row['last_end'])[:10]}[/green]",
        )
    console.print(table)
    return 0


def run_usage(args: argparse.Namespace, console: Console) -> int:
    limit = getattr(args, "limit", None)
    if limit is not None:
        usage.set_limit(limit if limit > 0 else None)
        console.print(
            "[green]Limit gespeichert.[/green]" if limit > 0 else "[green]Limit entfernt.[/green]"
        )
    data = usage.overview()
    console.print(
        f"[bold]KI-Kosten {data['month']}:[/bold] ${data['total_usd']:.2f} in {data['calls']} Aufrufen"
    )
    for kind, value in data["by_kind"].items():
        console.print(f"  {kind}: ${value:.2f}")
    if data["limit_usd"] is not None:
        console.print(f"  Limit ${data['limit_usd']:.2f}, übrig ${data['remaining_usd']:.2f}")
    else:
        console.print("[dim]  Kein Monatslimit gesetzt (open-mechanic usage --limit 5)[/dim]")
    console.print(
        "[dim]Schätzung nach Listenpreisen - maßgeblich ist die Abrechnung in der Anthropic-Konsole.[/dim]"
    )
    return 0


def run_remind(args: argparse.Namespace, console: Console) -> int:
    from open_mechanic import notify

    settings = notify.load_settings()
    if not settings["desktop"] and not settings["email"]["enabled"]:
        console.print(
            "[yellow]Keine Benachrichtigung aktiviert.[/yellow] [dim]Cockpit → Einstellungen → Benachrichtigungen.[/dim]"
        )
        return 1
    if getattr(args, "test", False):
        used = notify.notify(
            "test",
            "open-mechanic Testnachricht",
            "Die Benachrichtigungen funktionieren.",
            force=True,
        )
        console.print(
            f"[green]Gesendet über: {', '.join(used)}[/green]"
            if used
            else "[red]Senden fehlgeschlagen (Einstellungen / OM_SMTP_PASSWORD prüfen).[/red]"
        )
        return 0 if used else 1
    sent = notify.check_reminders()
    console.print(
        f"[green]{sent} Erinnerung(en) gesendet.[/green]"
        if sent
        else "[dim]Nichts fällig bzw. schon gemeldet.[/dim]"
    )
    return 0
