"""Follow-up questions to Claude about a scan ("Kann ich damit noch in den Urlaub fahren?").

The full context (all readings of the scan, the stored diagnosis, trends,
logbook, maintenance, DPF statistics, battery test) is sent as a cached system
block, so follow-up questions in the same conversation are cheaper. The
conversation itself lives in the browser; nothing is stored on disk.
"""

from __future__ import annotations

from typing import Any

import anthropic

from open_mechanic import usage
from open_mechanic.ai.scan_diagnose import FALLBACK_BETA, format_scan_for_prompt
from open_mechanic.fullscan import ScanReport
from open_mechanic.settings import Settings, load_settings

MAX_MESSAGES = 30
MAX_CHARS = 4000


class ChatError(Exception):
    def __init__(self, message: str, status: int = 502) -> None:
        super().__init__(message)
        self.status = status


def chat_system_prompt(settings: Settings) -> str:
    return f"""\
Du bist ein erfahrener, ehrlicher Kfz-Meister und beantwortest Rückfragen eines Autobesitzers \
zu seinem Fahrzeug. Unten stehen alle Daten, die open-mechanic ausgelesen hat (OBD-II-Messwerte \
in mehreren Phasen, Fehlercodes, ggf. eine KI-Diagnose, Verlauf, Logbuch, Wartung, DPF-Statistik).

Regeln:
- Antworte in {settings.language}, klar und praxisnah, ohne Fachchinesisch (Fachbegriffe kurz erklären).
- Stütze dich auf die Daten. Wenn etwas aus den Daten nicht hervorgeht, sag das offen und erfinde nichts.
- Sicherheit zuerst: bei Bremsen, Lenkung, Überhitzung, Öldruck oder blinkender Motorleuchte klar \
von Weiterfahrt abraten.
- Kosten als Spanne in {settings.currency} für {settings.country}, Entfernungen in {settings.distance_unit}.
- Sag, was der Besitzer selbst prüfen kann und wann eine Werkstatt nötig ist.
- Formatiere als Fließtext; für Aufzählungen Zeilen mit "- " beginnen. Keine Überschriften, keine Tabellen.
- Halte dich kurz (meist unter 200 Wörter), außer es wird ausdrücklich mehr verlangt."""


def build_context(report: ScanReport | None, settings: Settings, trend: str | None = None) -> str:
    if report is None:
        # no scan yet: still give logbook / maintenance / DPF / battery context
        empty = ScanReport(created_at="", vehicle=None, port="", protocol="-")
        return "Noch kein Komplett-Scan vorhanden.\n" + format_scan_for_prompt(empty, settings)
    text = format_scan_for_prompt(report, settings, trend)
    diagnosis = report.diagnosis or {}
    if diagnosis:
        lines = [
            "",
            f"Bereits erstellte KI-Diagnose: Schweregrad {diagnosis.get('severity')}, "
            f"Dringlichkeit {diagnosis.get('urgency')}.",
            f"Zusammenfassung: {diagnosis.get('summary')}",
        ]
        for label, key in (("Ursachen", "likely_causes"), ("Reparaturschritte", "repair_steps")):
            items = diagnosis.get(key) or []
            if items:
                lines.append(f"{label}: " + "; ".join(str(i) for i in items))
        cost = diagnosis.get("estimated_cost") or {}
        if cost:
            lines.append(
                f"Kostenschätzung: {cost.get('low')}-{cost.get('high')} {cost.get('currency')}"
            )
        text += "\n".join(lines)
    return text


def validate_messages(messages: list[dict[str, Any]]) -> list[dict[str, str]]:
    if not messages or len(messages) > MAX_MESSAGES:
        raise ChatError(f"1 bis {MAX_MESSAGES} Nachrichten erlaubt", 422)
    cleaned: list[dict[str, str]] = []
    for index, message in enumerate(messages):
        role, content = message.get("role"), message.get("content")
        expected = "user" if index % 2 == 0 else "assistant"
        if role != expected or not isinstance(content, str) or not content.strip():
            raise ChatError("Ungültiger Gesprächsverlauf", 422)
        if len(content) > MAX_CHARS:
            raise ChatError(f"Nachricht zu lang (max. {MAX_CHARS} Zeichen)", 422)
        cleaned.append({"role": role, "content": content.strip()})
    if cleaned[-1]["role"] != "user":
        raise ChatError("Die letzte Nachricht muss eine Frage sein", 422)
    return cleaned


class ChatEngine:
    def __init__(self, settings: Settings | None = None, client: Any | None = None) -> None:
        self.settings = settings or load_settings()
        self._client: Any = client if client is not None else anthropic.Anthropic()

    def ask(self, context: str, messages: list[dict[str, Any]]) -> str:
        history = validate_messages(messages)
        chars = len(context) + sum(len(m["content"]) for m in history) + 1500
        try:
            usage.guard("frage", self.settings.model, chars)
        except usage.UsageLimitError as exc:
            raise ChatError(str(exc), 429) from exc
        try:
            response = self._client.beta.messages.create(
                model=self.settings.model,
                max_tokens=8000,
                system=[
                    {"type": "text", "text": chat_system_prompt(self.settings)},
                    {
                        "type": "text",
                        "text": "FAHRZEUGDATEN:\n" + context,
                        "cache_control": {"type": "ephemeral"},
                    },
                ],
                messages=history,
                output_config={"effort": "medium"},
                betas=[FALLBACK_BETA],
                fallbacks="default",
            )
        except anthropic.APIConnectionError as exc:
            raise ChatError(
                "Keine Internetverbindung zu Claude (noch im WLAN des OBD-Dongles?)", 503
            ) from exc
        except anthropic.AuthenticationError as exc:
            raise ChatError(
                "API-Schlüssel ungültig - ANTHROPIC_API_KEY in der .env prüfen", 401
            ) from exc
        except anthropic.APIStatusError as exc:
            raise ChatError(f"Claude API Fehler ({exc.status_code})") from exc
        usage.record_usage("frage", self.settings.model, getattr(response, "usage", None))
        if response.stop_reason == "refusal":
            raise ChatError("Claude hat diese Frage abgelehnt.")
        text = "".join(
            getattr(b, "text", "") for b in response.content if getattr(b, "type", "") == "text"
        )
        if not text.strip():
            raise ChatError("Leere Antwort von Claude.")
        return text.strip()
