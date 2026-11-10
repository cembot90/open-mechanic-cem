"""Find manufacturer-specific sensors (Mode 22) with Claude's help - and verify them on the car.

Workflow (read-only, nothing is written to the vehicle):

1. **Suggest:** Claude proposes candidate values for your car (ECU header, 2-byte DID,
   formula, unit, plausible range) from what it knows about commonly documented PID lists.
   These are *unverified suggestions* - Claude can be wrong or may not know your car.
2. **Probe:** every candidate is requested once from the car. Answers are checked: the ECU must
   echo the DID, the formula must evaluate, and the value must lie in the plausible range.
3. **Review & save:** you select the plausible ones, they are saved as a sensor pack and from
   then on included in every scan and the drive logger.

Only UDS "Read Data By Identifier" (service 0x22) requests are ever sent.
"""

from __future__ import annotations

# pyright: reportMissingTypeStubs=false
import json
import re
from pathlib import Path
from typing import Any

import anthropic
from obd import OBDCommand
from obd.protocols import ECU

from open_mechanic import usage
from open_mechanic.ai.scan_diagnose import FALLBACK_BETA
from open_mechanic.pid_packs import (
    PID_PACKS_DIR,
    PackError,
    byte_variables,
    compile_formula,
    parse_pack,
)
from open_mechanic.settings import Settings, load_settings

MAX_CANDIDATES = 15
CONFIDENCE = ["hoch", "mittel", "niedrig"]
_NAME_CLEAN = re.compile(r"[^A-Z0-9]+")
_HEX = re.compile(r"^[0-9A-F]+$")

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "candidates": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "label": {"type": "string"},
                    "header": {"type": "string"},
                    "pid": {"type": "string"},
                    "formula": {"type": "string"},
                    "unit": {"type": "string"},
                    "plausible_min": {"type": "number"},
                    "plausible_max": {"type": "number"},
                    "confidence": {"type": "string", "enum": CONFIDENCE},
                    "note": {"type": "string"},
                },
                "required": [
                    "name",
                    "label",
                    "header",
                    "pid",
                    "formula",
                    "unit",
                    "plausible_min",
                    "plausible_max",
                    "confidence",
                    "note",
                ],  # fmt: skip
                "additionalProperties": False,
            },
        },
        "caveats": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["candidates", "caveats"],
    "additionalProperties": False,
}


class SensorSearchError(Exception):
    pass


def system_prompt(settings: Settings) -> str:
    return f"""\
Du bist ein Kfz-Diagnose-Experte und kennst herstellerspezifische OBD-Datenlisten, wie sie in \
Diagnose-Apps und Fachforen dokumentiert sind (UDS-Dienst 0x22 "Read Data By Identifier").

Aufgabe: Schlage für das genannte Fahrzeug herstellerspezifische Messwerte vor, die man mit einem \
einfachen ELM327-Adapter lesen kann (nur Dienst 0x22, nur lesend).

Regeln:
- Nenne NUR Werte, die du aus bekannten, dokumentierten Datenlisten für diese Marke/Motorfamilie kennst. \
Erfinde keine Identifier. Bist du unsicher, setze confidence "niedrig" oder lass den Wert weg. \
Lieber wenige gute als viele geratene Vorschläge (höchstens {MAX_CANDIDATES}).
- header: CAN-Request-ID des Steuergeräts als Hex (Motorsteuergerät meist 7E0, Getriebe 7E1; \
bei VAG-Fahrzeugen oft 7E0 für den Motor).
- pid: genau 4 Hex-Zeichen (2-Byte-Identifier), ohne 0x.
- formula: Formel über die Antwortbytes A, B, C ... (A = erstes Datenbyte nach dem Identifier). \
Erlaubt: + - * / // % & | << >> Klammern, min max abs signed8 signed16 und Zahlen. Beispiel: (A*256+B)/100.
- unit kurz (g, km, %, °C, kPa ...), plausible_min/plausible_max = realistischer Wertebereich im Normalbetrieb \
(damit unsinnige Antworten erkannt werden).
- name in GROSSBUCHSTABEN_MIT_UNTERSTRICH (z. B. DPF_SOOT_MASS), label auf {settings.language}.
- note: Quelle/Annahme in einem Satz; weise auf Unsicherheiten hin.
- caveats: allgemeine Einschränkungen (z. B. Motorcode-abhängig, Software-Stand).
Antworte ausschließlich im vorgegebenen JSON-Format."""


def normalize_name(name: str) -> str:
    return _NAME_CLEAN.sub("_", name.upper()).strip("_")[:40]


def validate_candidates(raw: list[Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """Keep only well-formed candidates; returns (valid, reasons for rejected ones)."""
    valid: list[dict[str, Any]] = []
    rejected: list[str] = []
    seen: set[tuple[str, str]] = set()
    names: set[str] = set()
    for item in raw[:MAX_CANDIDATES]:
        if not isinstance(item, dict):
            rejected.append("Eintrag ohne Struktur")
            continue
        name = normalize_name(str(item.get("name", "")))
        pid = str(item.get("pid", "")).upper().replace("0X", "").replace(" ", "")
        header = str(item.get("header", "")).upper().replace("0X", "").replace(" ", "")
        label = str(name or item.get("label", "?"))
        if not name:
            rejected.append("Name fehlt")
        elif len(pid) != 4 or not _HEX.match(pid):
            rejected.append(f"{label}: Identifier muss 4 Hex-Zeichen haben (war {pid!r})")
        elif len(header) not in {3, 6, 8} or not _HEX.match(header):
            rejected.append(f"{label}: ungültiger Header {header!r}")
        else:
            try:
                compile_formula(str(item.get("formula", "")))
            except PackError as exc:
                rejected.append(f"{label}: {exc}")
                continue
            if (header, pid) in seen or name in names:
                rejected.append(f"{label}: doppelt")
                continue
            seen.add((header, pid))
            names.add(name)
            low, high = item.get("plausible_min"), item.get("plausible_max")
            confidence = item.get("confidence")
            valid.append(
                {
                    "name": name,
                    "label": str(item.get("label") or name)[:60],
                    "header": header,
                    "mode": "22",
                    "pid": pid,
                    "formula": str(item["formula"]),
                    "unit": (str(item.get("unit") or "")[:10] or None),
                    "plausible_min": float(low) if isinstance(low, int | float) else None,
                    "plausible_max": float(high) if isinstance(high, int | float) else None,
                    "confidence": confidence if confidence in CONFIDENCE else "niedrig",
                    "note": str(item.get("note") or "")[:300],
                }
            )
    return valid, rejected


class SensorSearchEngine:
    def __init__(self, settings: Settings | None = None, client: Any | None = None) -> None:
        self.settings = settings or load_settings()
        self._client: Any = client if client is not None else anthropic.Anthropic()

    def suggest(self, vehicle: str, goals: str) -> dict[str, Any]:
        system = system_prompt(self.settings)
        user = f"Fahrzeug: {vehicle.strip()}\nGewünschte Werte: {goals.strip()}"
        try:
            usage.guard("sensorsuche", self.settings.model, len(system) + len(user))
        except usage.UsageLimitError as exc:
            raise SensorSearchError(str(exc)) from exc
        try:
            response = self._client.beta.messages.create(
                model=self.settings.model,
                max_tokens=8000,
                system=system,
                messages=[{"role": "user", "content": user}],
                output_config={
                    "effort": "medium",
                    "format": {"type": "json_schema", "schema": SCHEMA},
                },
                betas=[FALLBACK_BETA],
                fallbacks="default",
            )
        except anthropic.APIConnectionError as exc:
            raise SensorSearchError("Keine Internetverbindung zu Claude.") from exc
        except anthropic.AuthenticationError as exc:
            raise SensorSearchError(
                "API-Schlüssel ungültig - ANTHROPIC_API_KEY in der .env prüfen."
            ) from exc
        except anthropic.APIStatusError as exc:
            raise SensorSearchError(f"Claude API Fehler ({exc.status_code})") from exc
        usage.record_usage("sensorsuche", self.settings.model, getattr(response, "usage", None))
        if response.stop_reason == "refusal":
            raise SensorSearchError("Claude hat die Anfrage abgelehnt.")
        text = next((b.text for b in response.content if getattr(b, "type", "") == "text"), "")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise SensorSearchError("Antwort war kein gültiges JSON.") from exc
        candidates, rejected = validate_candidates(data.get("candidates") or [])
        caveats = [str(c) for c in data.get("caveats") or []]
        return {"candidates": candidates, "caveats": caveats, "rejected": rejected}


# --- probing --------------------------------------------------------------------------------
def probe_command(header: str, pid: str) -> OBDCommand:
    """Raw 0x22 request; the decoder keeps the whole answer so the echoed DID can be verified."""

    def decoder(messages: list[Any]) -> bytes:
        return bytes(messages[0].data)

    return OBDCommand(
        f"PROBE_22{pid}",
        "Sensor probe",
        f"22{pid}".encode(),
        0,
        decoder,
        ECU.ALL,
        False,
        header.encode(),
    )


def probe_candidate(raw: Any, candidate: dict[str, Any]) -> dict[str, Any]:
    pid_bytes = bytes.fromhex(candidate["pid"])
    try:
        response = raw.query(probe_command(candidate["header"], candidate["pid"]), force=True)
    except Exception:
        return {"status": "keine Antwort", "raw": None, "value": None}
    answer = None if response is None or response.is_null() else response.value
    if not answer:
        return {"status": "keine Antwort", "raw": None, "value": None}
    answer = bytes(answer)
    if answer[:1] != b"\x62" or answer[1:3] != pid_bytes:
        return {"status": "keine Antwort", "raw": answer.hex(" ").upper(), "value": None}
    payload = answer[3:]
    shown = payload.hex(" ").upper()
    try:
        value = compile_formula(candidate["formula"])(byte_variables(payload))
    except (PackError, ZeroDivisionError, ValueError, IndexError):
        return {"status": "Formelfehler", "raw": shown, "value": None}
    low, high = candidate.get("plausible_min"), candidate.get("plausible_max")
    plausible = (low is None or value >= low) and (high is None or value <= high)
    return {
        "status": "plausibel" if plausible else "unplausibel",
        "raw": shown,
        "value": round(value, 4),
    }


def probe_all(raw: Any, candidates: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {c["name"]: probe_candidate(raw, c) for c in candidates}


# --- saving ---------------------------------------------------------------------------------
def save_pack(
    pack_name: str, candidates: list[dict[str, Any]], directory: Path | None = None
) -> Path:
    cleaned = re.sub(r"[^a-z0-9]+", "-", pack_name.lower()).strip("-") or "sensor-suche"
    payload = {
        "name": pack_name.strip() or "Sensor-Suche",
        "sensors": [
            {
                "name": c["name"],
                "label": c["label"],
                "header": c["header"],
                "mode": "22",
                "pid": c["pid"],
                "formula": c["formula"],
                "unit": c.get("unit"),
            }  # fmt: skip
            for c in candidates
        ],
    }
    parse_pack(payload, cleaned)  # raises PackError if anything is invalid
    folder = directory if directory is not None else PID_PACKS_DIR
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{cleaned}.json"
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path
