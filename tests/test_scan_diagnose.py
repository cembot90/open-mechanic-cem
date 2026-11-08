from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx
import pytest

from open_mechanic.ai import scan_diagnose
from open_mechanic.ai.scan_diagnose import (
    DIAGNOSIS_SCHEMA,
    FALLBACK_BETA,
    ScanDiagnosis,
    ScanDiagnosticEngine,
    ScanDiagnosticError,
    build_system_prompt,
    format_scan_for_prompt,
)
from open_mechanic.fullscan import PhaseResult, ScanReport
from open_mechanic.settings import Settings

DIAGNOSIS: dict[str, Any] = {
    "severity": "warning",
    "summary": "DPF stark beladen",
    "notable_readings": [
        {
            "sensor": "DPF_BANK1_DELTA",
            "phase": "revved",
            "observation": "hoch",
            "assessment": "auffaellig",
        }
    ],
    "phase_comparison": "Differenzdruck steigt mit Drehzahl stark an",
    "likely_causes": ["Kurzstrecke", "Drucksensor"],
    "repair_steps": ["Regeneration fahren", "Sensor prüfen"],
    "estimated_cost": {"low": 100, "high": 1500, "currency": "EUR"},
    "diy_feasible": False,
    "diy_difficulty": "hard",
    "urgency": "soon",
    "recommended_follow_up": ["Rußmasse auslesen"],
    "data_quality_notes": [],
    "unexpected": "ignored",
}

_REQUEST = httpx.Request("POST", "https://api.anthropic.com/v1/messages")


def _report() -> ScanReport:
    return ScanReport(
        created_at="2026-11-08T10:00:00",
        vehicle={"year": 2016, "make": "VW", "model": "Passat", "mileage": 187000},
        port="sim://dpf",
        protocol="Simulator (dpf)",
        vin="WVWZZZ1KZSIMULATE",
        sensor_count=19,
        sensor_sources={"standard": 13, "extended": 6},
        dtcs=[{"code": "P2002", "status": "confirmed", "description": "DPF efficiency"}],
        readiness=[
            {"monitor": "MIL", "available": True, "complete": False},
            {"monitor": "DTC count", "available": True, "complete": False},
            {"monitor": "PM filter", "available": True, "complete": False},
            {"monitor": "Catalyst", "available": True, "complete": True},
            {"monitor": "EVAP", "available": False, "complete": False},
        ],
        freeze_frame=[
            {"name": "DTC_RPM", "value": "2500", "unit": "rpm", "status": "ok"},
            {"name": "DTC_SPEED", "value": "N/A", "unit": "", "status": "no data"},
        ],
        phases=[
            PhaseResult(
                phase="idle",
                title="Leerlauf",
                started_at="x",
                duration_s=45.0,
                sweeps=10,
                channels={
                    "RPM": {"unit": "rpm", "count": 10, "min": 780.0, "max": 820.0, "avg": 800.5},
                    "CUSTOM_PID": {"unit": None, "count": 1, "min": 1.0, "max": 1.0, "avg": 1.0},
                    "FUEL_TYPE": {"unit": None, "count": 10, "avg": None, "values": ["Diesel"]},
                    "STATE": {"unit": None, "count": 1, "avg": None, "last": "on"},
                },
                warnings=["Motor noch kalt"],
                samples=[],
            )
        ],
        notes="Ruckelt beim Beschleunigen",
    )


def test_system_prompt_uses_settings() -> None:
    prompt = build_system_prompt(Settings(language="en", currency="USD", country="USA"))
    assert "Sprache: en" in prompt
    assert '"USD"' in prompt
    assert "USA" in prompt


def test_format_scan_for_prompt_full() -> None:
    text = format_scan_for_prompt(_report(), Settings())

    assert "Fahrzeug: 2016 VW Passat, 187.000 km" in text
    assert "VIN: WVWZZZ1KZSI******" in text
    assert "standard: 13, extended: 6" in text
    assert "Notiz des Fahrers: Ruckelt beim Beschleunigen" in text
    assert "P2002 [confirmed]: DPF efficiency" in text
    assert "Motorkontrollleuchte (MIL): AN" in text
    assert "Readiness nicht abgeschlossen: PM filter" in text
    assert "DTC_RPM: 2500 rpm" in text
    assert "DTC_SPEED" not in text
    assert "! Hinweis: Motor noch kalt" in text
    assert "RPM (Drehzahl) [rpm]: 780 / 800.5 / 820 (10)" in text
    assert "CUSTOM_PID: 1 / 1 / 1 (1)" in text
    assert "FUEL_TYPE: Diesel" in text
    assert "STATE: on" in text


def test_format_scan_for_prompt_minimal() -> None:
    report = ScanReport(created_at="x", vehicle=None, port="p", protocol="q")
    text = format_scan_for_prompt(report, Settings())
    assert "Fahrzeug: unbekannt" in text
    assert "Fehlercodes: keine" in text
    assert "VIN" not in text
    assert "Readiness" not in text

    report.vehicle = {"year": 2010, "make": "Ford", "model": "Focus"}
    report.readiness = [{"monitor": "MIL", "available": True, "complete": True}]
    text = format_scan_for_prompt(report, Settings())
    assert "Fahrzeug: 2010 Ford Focus\n" in text
    assert "Motorkontrollleuchte (MIL): aus" in text
    assert "Readiness nicht abgeschlossen: keine" in text


class _Messages:
    def __init__(self, response: Any = None, error: Exception | None = None) -> None:
        self.response = response
        self.error = error
        self.kwargs: dict[str, Any] = {}

    def create(self, **kwargs: Any) -> Any:
        self.kwargs = kwargs
        if self.error is not None:
            raise self.error
        return self.response


def _client(response: Any = None, error: Exception | None = None) -> Any:
    messages = _Messages(response, error)
    return SimpleNamespace(beta=SimpleNamespace(messages=messages)), messages


def _response(text: str | None, stop_reason: str = "end_turn", model: str = "claude-x") -> Any:
    content = [SimpleNamespace(type="thinking", thinking="")]
    if text is not None:
        content.append(SimpleNamespace(type="text", text=text))
    return SimpleNamespace(stop_reason=stop_reason, content=content, model=model)


def test_engine_success_sends_structured_request() -> None:
    client, messages = _client(_response(json.dumps(DIAGNOSIS)))
    settings = Settings(model="claude-opus-5-5", effort="medium")
    engine = ScanDiagnosticEngine(settings=settings, client=client)

    diagnosis = engine.diagnose(_report())

    assert diagnosis.severity == "warning"
    assert diagnosis.model == "claude-x"
    assert diagnosis.estimated_cost["currency"] == "EUR"
    assert diagnosis.disclaimer
    assert messages.kwargs["model"] == "claude-opus-5-5"
    assert messages.kwargs["betas"] == [FALLBACK_BETA]
    assert messages.kwargs["fallbacks"] == "default"
    assert messages.kwargs["output_config"]["effort"] == "medium"
    assert messages.kwargs["output_config"]["format"]["schema"] is DIAGNOSIS_SCHEMA
    assert "Notiz des Fahrers" in messages.kwargs["messages"][0]["content"]


def test_engine_uses_settings_model_when_response_has_none() -> None:
    response = _response(json.dumps(DIAGNOSIS))
    del response.model
    client, _ = _client(response)
    engine = ScanDiagnosticEngine(settings=Settings(model="m"), client=client)
    assert engine.diagnose(_report()).model == "m"


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (_response(None, stop_reason="refusal"), "abgelehnt"),
        (_response(None, stop_reason="max_tokens"), "abgeschnitten"),
        (_response(None), "Leere Antwort"),
        (_response("not json"), "kein gültiges JSON"),
    ],
)
def test_engine_bad_responses(response: Any, message: str) -> None:
    client, _ = _client(response)
    with pytest.raises(ScanDiagnosticError, match=message) as info:
        ScanDiagnosticEngine(settings=Settings(), client=client).diagnose(_report())
    assert info.value.offline is False


def test_engine_connection_error_is_offline() -> None:
    client, _ = _client(error=anthropic.APIConnectionError(request=_REQUEST))
    with pytest.raises(ScanDiagnosticError, match="Dongle") as info:
        ScanDiagnosticEngine(settings=Settings(), client=client).diagnose(_report())
    assert info.value.offline is True


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (
            anthropic.AuthenticationError(
                "bad key", response=httpx.Response(401, request=_REQUEST), body=None
            ),
            "API-Schlüssel",
        ),
        (
            anthropic.InternalServerError(
                "boom", response=httpx.Response(500, request=_REQUEST), body=None
            ),
            "500",
        ),
    ],
)
def test_engine_status_errors(error: Exception, message: str) -> None:
    client, _ = _client(error=error)
    with pytest.raises(ScanDiagnosticError, match=message):
        ScanDiagnosticEngine(settings=Settings(), client=client).diagnose(_report())


def test_engine_builds_real_client(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[dict[str, Any]] = []

    class FakeAnthropic:
        def __init__(self, **kwargs: Any) -> None:
            created.append(kwargs)

    monkeypatch.setattr(scan_diagnose.anthropic, "Anthropic", FakeAnthropic)
    monkeypatch.setenv("OM_SCAN_MODEL", "env-model")

    with_key = ScanDiagnosticEngine(api_key="sk-test")
    without_key = ScanDiagnosticEngine()

    assert created == [{"api_key": "sk-test"}, {}]
    assert with_key.settings.model == "env-model"
    assert isinstance(without_key._client, FakeAnthropic)


def test_scan_diagnosis_from_dict_ignores_unknown_keys() -> None:
    diagnosis = ScanDiagnosis.from_dict({**DIAGNOSIS, "model": "m"})
    assert diagnosis.summary == "DPF stark beladen"
    assert not hasattr(diagnosis, "unexpected")


def test_fmt_helper() -> None:
    assert scan_diagnose._fmt(2.50) == "2.5"
    assert scan_diagnose._fmt(7) == "7"


def test_real_sdk_request_shape_via_mock_transport() -> None:
    """Drive the real anthropic SDK; only the HTTP transport is replaced."""
    import json as _json

    import httpx2 as httpx  # the anthropic SDK 2.x is built on httpx2

    from open_mechanic.ai import scan_diagnose as sd
    from open_mechanic.fullscan import PhaseResult, ScanReport
    from open_mechanic.settings import Settings

    captured: dict[str, object] = {}
    answer = {
        "severity": "warning",
        "summary": "DPF stark beladen",
        "notable_readings": [
            {
                "sensor": "DPF_BANK1_DELTA",
                "phase": "revved",
                "observation": "21 kPa",
                "assessment": "auffaellig",
            }
        ],
        "phase_comparison": "Druck steigt mit Drehzahl",
        "likely_causes": ["Kurzstrecke", "Regeneration abgebrochen"],
        "repair_steps": ["Autobahnfahrt", "Werkstatt-Regeneration"],
        "estimated_cost": {"low": 0, "high": 400, "currency": "EUR"},
        "diy_feasible": True,
        "diy_difficulty": "easy",
        "urgency": "soon",
        "recommended_follow_up": ["Rußmasse auslesen"],
        "data_quality_notes": [],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = _json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "model": "claude-opus-5-5",
                "content": [{"type": "text", "text": _json.dumps(answer)}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 10},
            },
        )

    client = sd.anthropic.Anthropic(
        api_key="test-key", http_client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    report = ScanReport(
        created_at="2026-11-08T10:00:00",
        vehicle={"year": 2016, "make": "VW", "model": "Passat", "mileage": 187000},
        port="sim://dpf",
        protocol="sim",
        phases=[
            PhaseResult(
                "revved",
                "Erhöhte Drehzahl im Stand",
                "2026-11-08T10:00:00",
                45.0,
                10,
                {
                    "DPF_BANK1_DELTA": {
                        "unit": "kPa",
                        "min": 20.0,
                        "avg": 20.5,
                        "max": 21.0,
                        "count": 10,
                    }
                },
                [],
                [],
            )
        ],
    )
    engine = sd.ScanDiagnosticEngine(settings=Settings(), client=client)

    diagnosis = engine.diagnose(report, trend="Trend: DPF +40 %")

    assert diagnosis.summary == "DPF stark beladen"
    assert diagnosis.model == "claude-opus-5-5"
    body = captured["body"]
    assert isinstance(body, dict)
    assert str(captured["url"]).endswith("/v1/messages")
    headers = captured["headers"]
    assert isinstance(headers, dict)
    assert sd.FALLBACK_BETA in headers["anthropic-beta"]
    assert body["model"] == "claude-opus-5-5"
    assert body["fallbacks"] == "default"
    assert body["max_tokens"] == 16000
    assert body["output_config"]["effort"] == "high"
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert body["output_config"]["format"]["schema"] == sd.DIAGNOSIS_SCHEMA
    assert "thinking" not in body and "temperature" not in body
    user_text = body["messages"][0]["content"]
    assert "DPF_BANK1_DELTA" in user_text and "Trend: DPF +40 %" in user_text
