"""AI diagnosis of a full multi-phase scan.

Claude receives *all* sensor channels of every phase and does the filtering
itself: it picks out the readings that matter, compares idle / revved / drive,
and returns a structured diagnosis (German, km and EUR by default).

Uses structured outputs (``output_config.format``) so the response is always
schema-valid JSON, and opts into server-side refusal fallbacks.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import anthropic

from open_mechanic import usage
from open_mechanic.battery import format_battery_for_prompt
from open_mechanic.battery import load_history as load_battery_history
from open_mechanic.dtc_history import format_history_for_prompt, summarize
from open_mechanic.fullscan import ScanReport
from open_mechanic.logbook import format_logbook_for_prompt, load_logbook
from open_mechanic.maintenance import format_maintenance_for_prompt, maintenance_overview
from open_mechanic.monitor_tests import format_monitor_tests_for_prompt
from open_mechanic.regen import format_regen_for_prompt, regen_stats
from open_mechanic.sensors import LABELS_DE
from open_mechanic.settings import Settings, load_settings, mask_vin

logger = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"

SEVERITIES = ["info", "warning", "critical", "do_not_drive"]
URGENCIES = ["immediate", "soon", "next_service", "monitor"]
ASSESSMENTS = ["normal", "auffaellig", "kritisch"]
DIFFICULTIES = ["easy", "moderate", "hard", "professional_only"]

DIAGNOSIS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "severity": {"type": "string", "enum": SEVERITIES},
        "summary": {"type": "string"},
        "notable_readings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "sensor": {"type": "string"},
                    "phase": {"type": "string"},
                    "observation": {"type": "string"},
                    "assessment": {"type": "string", "enum": ASSESSMENTS},
                },
                "required": ["sensor", "phase", "observation", "assessment"],
                "additionalProperties": False,
            },
        },
        "phase_comparison": {"type": "string"},
        "likely_causes": {"type": "array", "items": {"type": "string"}},
        "repair_steps": {"type": "array", "items": {"type": "string"}},
        "estimated_cost": {
            "type": "object",
            "properties": {
                "low": {"type": "integer"},
                "high": {"type": "integer"},
                "currency": {"type": "string"},
            },
            "required": ["low", "high", "currency"],
            "additionalProperties": False,
        },
        "diy_feasible": {"type": "boolean"},
        "diy_difficulty": {"type": "string", "enum": DIFFICULTIES},
        "urgency": {"type": "string", "enum": URGENCIES},
        "recommended_follow_up": {"type": "array", "items": {"type": "string"}},
        "workshop_questions": {"type": "array", "items": {"type": "string"}},
        "workshop_checks": {"type": "array", "items": {"type": "string"}},
        "verify_before_replacing": {"type": "array", "items": {"type": "string"}},
        "data_quality_notes": {"type": "array", "items": {"type": "string"}},
        "dtc_explanations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"code": {"type": "string"}, "meaning": {"type": "string"}},
                "required": ["code", "meaning"],
                "additionalProperties": False,
            },
        },
    },
    "required": [
        "severity",
        "summary",
        "notable_readings",
        "phase_comparison",
        "likely_causes",
        "repair_steps",
        "estimated_cost",
        "diy_feasible",
        "diy_difficulty",
        "urgency",
        "recommended_follow_up",
        "data_quality_notes",
        "dtc_explanations",
        "workshop_questions",
        "workshop_checks",
        "verify_before_replacing",
    ],
    "additionalProperties": False,
}

DISCLAIMER_DE = (
    "Diese Diagnose dient nur zur Information und ersetzt keine Fachwerkstatt. "
    "Sicherheitsrelevante Reparaturen immer von Fachleuten prüfen lassen."
)


class ScanDiagnosticError(Exception):
    def __init__(self, message: str, *, offline: bool = False) -> None:
        super().__init__(message)
        self.offline = offline


@dataclass
class ScanDiagnosis:
    severity: str
    summary: str
    notable_readings: list[dict[str, str]]
    phase_comparison: str
    likely_causes: list[str]
    repair_steps: list[str]
    estimated_cost: dict[str, Any]
    diy_feasible: bool
    diy_difficulty: str
    urgency: str
    recommended_follow_up: list[str]
    data_quality_notes: list[str]
    model: str
    created_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    disclaimer: str = DISCLAIMER_DE
    dtc_explanations: list[dict[str, str]] = field(default_factory=list)
    workshop_questions: list[str] = field(default_factory=list)
    workshop_checks: list[str] = field(default_factory=list)
    verify_before_replacing: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ScanDiagnosis:
        known = set(cls.__dataclass_fields__)
        return cls(**{key: value for key, value in data.items() if key in known})


def build_system_prompt(settings: Settings) -> str:
    return f"""\
Du bist ein erfahrener Kfz-Diagnosetechniker (OBD-II, Diesel und Benziner, alle Marken).

Du bekommst eine VOLLSTÄNDIGE Auslesung aller Sensoren, die das Fahrzeug unterstützt, \
aufgezeichnet in bis zu drei Phasen: Leerlauf, erhöhte Drehzahl im Stand (~2500 U/min) \
und Fahrt. Pro Sensor siehst du Minimum / Durchschnitt / Maximum und die Anzahl Messungen.

Deine Aufgabe:
1. FILTERN: Wähle selbst die Werte aus, die für die Diagnose relevant oder auffällig sind. \
Ignoriere unauffällige Werte, liste sie nicht einzeln auf.
2. VERGLEICHEN: Vergleiche die Phasen. Viele Fehler zeigen sich erst unter Last oder \
Drehzahl (z. B. DPF-Differenzdruck, Ladedruck Soll/Ist, Gemischanpassung, Raildruck).
3. BEWERTEN: Berücksichtige Kraftstoffart, Kilometerstand, Fehlercodes, Readiness-Monitore \
und die Plausibilitäts-Warnungen zu jeder Phase.
4. Fehlende Sensoren bedeuten nur, dass das Fahrzeug sie nicht meldet - kein Fehler.
5. Sei vorsichtig: im Zweifel Schweregrad eher höher als niedriger einstufen. \
Erfinde keine Messwerte.
6. Wenn ein Vergleich mit einem früheren Scan dabei ist: werte Trends aus \
(z. B. steigender DPF-Differenzdruck = zunehmende Beladung, driftende Gemischanpassung). \
Unterschiedliche Außentemperatur oder Motortemperatur können Abweichungen erklären.
7. Mode-06-Prüfergebnisse: nicht bestandene Tests sind ein klarer Befund; bestandene Tests \
knapp an der Grenze sind ein Frühwarnzeichen (z. B. Katalysator, DPF, Lambdasonde).
8. Berücksichtige das Wartungs-Logbuch (z. B. kürzlich getauschte Teile, letzte DPF-Reinigung).
9. Wenn wichtige herstellerspezifische Werte fehlen (z. B. DPF-Rußmasse, Aschebeladung), \
nenne sie unter recommended_follow_up.

Ausgabe:
- Sprache: {settings.language} (alle Texte).
- Entfernungen in {settings.distance_unit}.
- Kosten als realistische Werkstatt-Spanne (Teile + Arbeit) in {settings.currency} \
für {settings.country}; currency = "{settings.currency}".
- severity: info | warning | critical | do_not_drive. urgency: immediate | soon | \
next_service | monitor.
- notable_readings[].assessment: normal | auffaellig | kritisch. \
Nutze die Sensor-Namen aus den Daten.
- Mindestens zwei likely_causes und zwei repair_steps, sofern es einen Befund gibt.
- Für den Werkstattbesuch (kurz, konkret, für Laien formuliert):
  workshop_questions: 3-6 Fragen, die der Besitzer der Werkstatt stellen sollte;
  workshop_checks: Prüfungen/Messungen, um die er die Werkstatt bitten sollte (z. B. Differenzdruck \
mit Werkstatt-Tester gegenprüfen, Rauchtest Ansaugtrakt);
  verify_before_replacing: teure Teile, die erst nach einer Prüfung getauscht werden sollten \
(z. B. "DPF erst nach Differenzdruckmessung und versuchter Regeneration tauschen").
- dtc_explanations: für JEDEN gemeldeten Fehlercode eine kurze Bedeutung in der Ausgabesprache \
(SAE-Standardbedeutung; bei herstellerspezifischen Codes die Bedeutung für diese Marke, \
falls bekannt, sonst "herstellerspezifisch"). Leere Liste, wenn keine Codes.
"""


def _fmt(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


def format_scan_for_prompt(report: ScanReport, settings: Settings, trend: str | None = None) -> str:
    lines: list[str] = []
    vehicle = report.vehicle or {}
    if vehicle:
        mileage = vehicle.get("mileage")
        mileage_text = (
            f", {f'{mileage:,}'.replace(',', '.')} {settings.distance_unit}" if mileage else ""
        )
        lines.append(
            f"Fahrzeug: {vehicle.get('year', '?')} {vehicle.get('make', '?')} "
            f"{vehicle.get('model', '?')}{mileage_text}"
        )
    else:
        lines.append("Fahrzeug: unbekannt")
    if report.vin:
        vin = report.vin if settings.send_full_vin else mask_vin(report.vin)
        lines.append(f"VIN: {vin}")
    lines.append(f"Protokoll: {report.protocol}")
    lines.append(
        f"Gefundene Sensoren: {report.sensor_count} "
        + ", ".join(f"{source}: {count}" for source, count in report.sensor_sources.items())
    )
    if report.notes:
        lines.append(f"Notiz des Fahrers: {report.notes}")

    lines.append("")
    if report.dtcs:
        lines.append(f"Fehlercodes ({len(report.dtcs)}):")
        for dtc in report.dtcs:
            lines.append(f"  - {dtc.get('code')} [{dtc.get('status')}]: {dtc.get('description')}")
    else:
        lines.append("Fehlercodes: keine")

    if report.readiness:
        mil_on = any(
            row.get("monitor") == "MIL" and not row.get("complete") for row in report.readiness
        )
        incomplete = [
            str(row.get("monitor"))
            for row in report.readiness
            if row.get("monitor") not in {"MIL", "DTC count", "command"}
            and row.get("available")
            and not row.get("complete")
        ]
        lines.append(f"Motorkontrollleuchte (MIL): {'AN' if mil_on else 'aus'}")
        lines.append("Readiness nicht abgeschlossen: " + (", ".join(incomplete) or "keine"))

    if report.monitor_tests:
        lines.append(format_monitor_tests_for_prompt(report.monitor_tests))

    if report.freeze_frame:
        lines.append("Freeze Frame:")
        for row in report.freeze_frame:
            if row.get("status") == "ok":
                lines.append(f"  {row.get('name')}: {row.get('value')} {row.get('unit') or ''}")

    for phase in report.phases:
        lines.append("")
        lines.append(
            f"=== Phase: {phase.title} ({phase.phase}) - {phase.duration_s:g} s, "
            f"{phase.sweeps} Durchläufe ==="
        )
        for warning in phase.warnings:
            lines.append(f"! Hinweis: {warning}")
        lines.append("Sensor [Einheit]: min / Ø / max (n)")
        for name, stats in phase.channels.items():
            unit = f" [{stats['unit']}]" if stats.get("unit") else ""
            label = LABELS_DE.get(name)
            prefix = f"{name} ({label}){unit}" if label else f"{name}{unit}"
            if stats.get("avg") is not None:
                lines.append(
                    f"  {prefix}: {_fmt(stats.get('min', '?'))} / {_fmt(stats['avg'])} / "
                    f"{_fmt(stats.get('max', '?'))} ({stats.get('count', '?')})"
                )
            else:
                values = stats.get("values") or [stats.get("last")]
                lines.append(f"  {prefix}: {', '.join(map(str, values))}")

    lines.append("")
    logbook = format_logbook_for_prompt(load_logbook())
    if logbook:
        lines.append(logbook)
        lines.append("")
    history = format_history_for_prompt(summarize())
    if history:
        lines.append(history)
        lines.append("")
    regen = format_regen_for_prompt(regen_stats())
    if regen:
        lines.append(regen)
        lines.append("")
    battery = format_battery_for_prompt(load_battery_history())
    if battery:
        lines.append(battery)
        lines.append("")
    maintenance = format_maintenance_for_prompt(maintenance_overview())
    if maintenance:
        lines.append(maintenance)
        lines.append("")
    if trend:
        lines.append(trend)
        lines.append("")
    lines.append("Bitte analysiere diese Daten und gib deine Diagnose als JSON zurück.")
    return "\n".join(lines)


class ScanDiagnosticEngine:
    def __init__(
        self,
        api_key: str | None = None,
        settings: Settings | None = None,
        client: Any | None = None,
    ) -> None:
        self.settings = settings or load_settings()
        if client is not None:
            self._client = client
        else:
            self._client = (
                anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()
            )

    def diagnose(self, report: ScanReport, trend: str | None = None) -> ScanDiagnosis:
        user_message = format_scan_for_prompt(report, self.settings, trend)
        system_prompt = build_system_prompt(self.settings)
        try:
            usage.guard("diagnose", self.settings.model, len(user_message) + len(system_prompt))
        except usage.UsageLimitError as exc:
            raise ScanDiagnosticError(str(exc)) from exc
        try:
            response = self._client.beta.messages.create(
                model=self.settings.model,
                max_tokens=16000,
                system=system_prompt,
                messages=[{"role": "user", "content": user_message}],
                output_config={
                    "effort": self.settings.effort,
                    "format": {"type": "json_schema", "schema": DIAGNOSIS_SCHEMA},
                },
                betas=[FALLBACK_BETA],
                fallbacks="default",
            )
        except anthropic.APIConnectionError as exc:
            raise ScanDiagnosticError(
                "Keine Verbindung zur Claude API. Ist der Mac noch im WLAN des OBD-Dongles? "
                "Der Scan ist gespeichert - später mit 'open-mechanic diagnose' auswerten.",
                offline=True,
            ) from exc
        except anthropic.AuthenticationError as exc:
            raise ScanDiagnosticError(
                "API-Schlüssel ungültig - ANTHROPIC_API_KEY in der .env prüfen."
            ) from exc
        except anthropic.APIStatusError as exc:
            raise ScanDiagnosticError(f"Claude API Fehler ({exc.status_code}): {exc}") from exc

        usage.record_usage("diagnose", self.settings.model, getattr(response, "usage", None))
        if response.stop_reason == "refusal":
            raise ScanDiagnosticError("Claude hat die Anfrage abgelehnt.")
        if response.stop_reason == "max_tokens":
            raise ScanDiagnosticError("Antwort wurde abgeschnitten (max_tokens erreicht).")

        text = next(
            (block.text for block in response.content if getattr(block, "type", "") == "text"),
            None,
        )
        if text is None:
            raise ScanDiagnosticError("Leere Antwort von Claude.")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ScanDiagnosticError(f"Antwort war kein gültiges JSON: {exc}") from exc

        data["model"] = getattr(response, "model", self.settings.model)
        return ScanDiagnosis.from_dict(data)
