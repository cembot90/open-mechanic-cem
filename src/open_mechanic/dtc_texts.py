"""German explanations for fault codes, learned from Claude diagnoses.

Every AI diagnosis returns a short German meaning for each reported code.
They are cached in ``local_data/dtc_de.json`` so later scans, the CLI and the
HTML report can show them without another API call.
"""

from __future__ import annotations

import json
from typing import Any

from open_mechanic.local_store import LOCAL_DATA_DIR

DTC_TEXTS_PATH = LOCAL_DATA_DIR / "dtc_de.json"


def load_dtc_texts() -> dict[str, str]:
    try:
        payload = json.loads(DTC_TEXTS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {str(k).upper(): str(v) for k, v in payload.items() if isinstance(v, str) and v}


def remember_dtc_texts(explanations: list[dict[str, Any]]) -> dict[str, str]:
    texts = load_dtc_texts()
    for item in explanations:
        code, meaning = (
            str(item.get("code", "")).strip().upper(),
            str(item.get("meaning", "")).strip(),
        )
        if code and meaning:
            texts[code] = meaning
    LOCAL_DATA_DIR.mkdir(parents=True, exist_ok=True)
    DTC_TEXTS_PATH.write_text(
        json.dumps(dict(sorted(texts.items())), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return texts


def german_text(
    code: str, fallback: str | None = None, texts: dict[str, str] | None = None
) -> str | None:
    known = texts if texts is not None else load_dtc_texts()
    return known.get(code.upper(), fallback)
