"""MCP server: let Claude Desktop / Claude Code read your car and your scans.

Read-only tools only - nothing here can clear codes or write to the vehicle.

Install with ``pip install -e ".[mcp]"`` and register in Claude Desktop
(``~/Library/Application Support/Claude/claude_desktop_config.json``)::

    {
      "mcpServers": {
        "open-mechanic": {
          "command": "/PFAD/zu/open-mechanic/.venv/bin/open-mechanic-mcp",
          "env": {"OM_DATA_DIR": "/PFAD/zu/open-mechanic"}
        }
      }
    }
"""

from __future__ import annotations

import logging
import os
from collections import Counter
from pathlib import Path
from typing import Any

from open_mechanic.ai.scan_diagnose import format_scan_for_prompt
from open_mechanic.compare import compare_scans, format_trend_for_prompt, significant
from open_mechanic.connection import OBDConnection
from open_mechanic.dtc import DTCReader
from open_mechanic.fullscan import (
    SCANS_DIR,
    ScanFileError,
    latest_scan,
    list_scans,
    load_scan,
)
from open_mechanic.pid_packs import load_packs
from open_mechanic.sensors import discover_sensors, label_for, read_all
from open_mechanic.settings import load_settings

logger = logging.getLogger(__name__)

SERVER_INSTRUCTIONS = (
    "open-mechanic liest OBD-II-Daten eines Autos (nur lesend). Gespeicherte Komplett-Scans "
    "enthalten alle Sensoren in den Phasen Leerlauf, erhöhte Drehzahl und Fahrt. "
    "Nutze list_scans/get_scan/compare_scans für gespeicherte Daten und read_live_* nur, "
    "wenn der Nutzer gerade am Auto ist (Zündung an, Adapter verbunden)."
)


def _scan_path(file: str) -> Path | None:
    """Resolve a scan by file name inside the scans folder only (no path traversal)."""
    if not file:
        return latest_scan()
    candidate = SCANS_DIR / Path(file).name
    return candidate if candidate.exists() else None


def tool_list_scans() -> str:
    scans = list_scans()
    if not scans:
        return "Noch keine Scans gespeichert. Mit 'open-mechanic scan' einen Komplett-Scan machen."
    lines = ["Gespeicherte Scans (älteste zuerst):"]
    for path in scans:
        try:
            report = load_scan(path)
        except ScanFileError:
            lines.append(f"- {path.name}: unlesbar")
            continue
        severity = (report.diagnosis or {}).get("severity", "keine Diagnose")
        phases = ", ".join(phase.phase for phase in report.phases) or "-"
        lines.append(
            f"- {path.name}: {report.created_at}, Phasen {phases}, "
            f"{len(report.dtcs)} Fehlercodes, Diagnose: {severity}"
        )
    return "\n".join(lines)


def tool_get_scan(file: str = "") -> str:
    path = _scan_path(file)
    if path is None:
        return "Scan nicht gefunden. list_scans zeigt die verfügbaren Dateien."
    try:
        report = load_scan(path)
    except ScanFileError as exc:
        return str(exc)
    text = f"Datei: {path.name}\n" + format_scan_for_prompt(report, load_settings())
    if report.diagnosis:
        diagnosis = report.diagnosis
        text += (
            "\n\nGespeicherte KI-Diagnose: "
            f"{diagnosis.get('severity')} - {diagnosis.get('summary')}\n"
            f"Ursachen: {'; '.join(diagnosis.get('likely_causes') or [])}"
        )
    return text


def tool_compare_scans(old: str = "", new: str = "") -> str:
    scans = list_scans()
    new_path = _scan_path(new) if new else (scans[-1] if scans else None)
    old_path = _scan_path(old) if old else (scans[-2] if len(scans) >= 2 else None)
    if new_path is None or old_path is None:
        return "Zum Vergleichen braucht es zwei gespeicherte Scans."
    try:
        previous, current = load_scan(old_path), load_scan(new_path)
    except ScanFileError as exc:
        return str(exc)
    return f"{old_path.name} → {new_path.name}\n" + format_trend_for_prompt(
        previous, significant(compare_scans(previous, current), limit=40)
    )


def _connect(port: str) -> OBDConnection | None:
    connection = OBDConnection(port=port or None, max_retries=1)
    return connection if connection.connect() else None


def tool_read_live_snapshot(port: str = "") -> str:
    connection = _connect(port)
    if connection is None:
        return "Keine Verbindung zum OBD-Adapter (Zündung an? Adapter/WLAN verbunden?)."
    try:
        raw: Any = connection.get_connection()
        sensors = discover_sensors(raw, load_packs())
        readings = read_all(raw, sensors)
        dtcs = DTCReader(connection).get_dtcs()
    finally:
        connection.disconnect()
    sources = Counter(sensor.source for sensor in sensors)
    lines = [
        f"Live-Momentaufnahme über {connection.get_port()}: {len(readings)} Messwerte "
        f"({', '.join(f'{k}: {v}' for k, v in sources.items())})",
        "Fehlercodes: " + (", ".join(f"{d.code} ({d.status})" for d in dtcs) or "keine"),
    ]
    for name, reading in sorted(readings.items()):
        unit = f" {reading.unit}" if reading.unit else ""
        lines.append(f"- {name} ({label_for(name)}): {reading.value}{unit}")
    return "\n".join(lines)


def tool_read_live_fault_codes(port: str = "") -> str:
    connection = _connect(port)
    if connection is None:
        return "Keine Verbindung zum OBD-Adapter (Zündung an? Adapter/WLAN verbunden?)."
    try:
        dtcs = DTCReader(connection).get_dtcs()
    finally:
        connection.disconnect()
    if not dtcs:
        return "Keine Fehlercodes gespeichert oder anstehend."
    return "\n".join(f"- {d.code} [{d.status}]: {d.description}" for d in dtcs)


def build_server() -> Any:
    from mcp.server.mcpserver import MCPServer
    from mcp_types import ToolAnnotations

    server = MCPServer("open-mechanic", instructions=SERVER_INSTRUCTIONS)
    read_only = ToolAnnotations(read_only_hint=True, destructive_hint=False)

    @server.tool(name="list_scans", annotations=read_only)
    def list_scans_tool() -> str:
        """Liste aller gespeicherten Komplett-Scans mit Datum, Phasen, Fehlercodes und Diagnose."""
        return tool_list_scans()

    @server.tool(annotations=read_only)
    def get_scan(file: str = "") -> str:
        """Alle Messwerte (min/Ø/max pro Phase), Fehlercodes und gespeicherte Diagnose eines Scans.

        file: Dateiname aus list_scans; leer = neuester Scan.
        """
        return tool_get_scan(file)

    @server.tool(name="compare_scans", annotations=read_only)
    def compare_scan_files(old: str = "", new: str = "") -> str:
        """Veränderungen zwischen zwei Scans (Trend/Verschleiß). Leer = die zwei neuesten."""
        return tool_compare_scans(old, new)

    @server.tool(annotations=read_only)
    def read_live_snapshot(port: str = "") -> str:
        """Liest JETZT einmal alle unterstützten Sensoren und Fehlercodes vom Auto (nur lesend).

        port: optional, z. B. 'wifi', '192.168.0.10:35000' oder 'sim://dpf'.
        """
        return tool_read_live_snapshot(port)

    @server.tool(annotations=read_only)
    def read_live_fault_codes(port: str = "") -> str:
        """Liest JETZT die gespeicherten und anstehenden Fehlercodes vom Auto (nur lesend)."""
        return tool_read_live_fault_codes(port)

    return server


def main() -> None:  # pragma: no cover - starts the stdio event loop
    data_dir = os.getenv("OM_DATA_DIR")
    if data_dir:
        os.chdir(data_dir)
    logging.basicConfig(level=logging.WARNING)
    build_server().run("stdio")
