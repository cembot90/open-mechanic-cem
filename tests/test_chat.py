from __future__ import annotations

import json
from typing import Any

import anthropic
import httpx2
import pytest
from fastapi.testclient import TestClient

from open_mechanic.ai import chat
from open_mechanic.api import create_app
from open_mechanic.api.control import ControlSession
from open_mechanic.fullscan import PhaseResult, ScanReport, save_scan
from open_mechanic.logbook import add_entry
from open_mechanic.settings import Settings

H = {"X-Open-Mechanic": "1"}
Q = [{"role": "user", "content": "Kann ich noch fahren?"}]


def _report(diagnosis: dict[str, Any] | None = None) -> ScanReport:
    return ScanReport(
        created_at="2026-11-08T10:00:00",
        vehicle={"year": 2016, "make": "VW", "model": "Passat", "mileage": 187000},
        port="p",
        protocol="x",
        phases=[
            PhaseResult(
                "idle",
                "Leerlauf",
                "",
                1,
                1,
                {"DPF_BANK1_DELTA": {"unit": "kPa", "min": 6, "avg": 6.5, "max": 7, "count": 1}},
                [],
                [],
            )
        ],
        diagnosis=diagnosis,
    )


def test_validate_messages() -> None:
    assert chat.validate_messages([{"role": "user", "content": "  hi  "}]) == [
        {"role": "user", "content": "hi"}
    ]
    for bad, text in (
        ([], "Nachrichten"),
        ([{"role": "assistant", "content": "x"}], "Gesprächsverlauf"),
        ([{"role": "user", "content": "  "}], "Gesprächsverlauf"),
        ([{"role": "user", "content": "x" * 4001}], "zu lang"),
        ([{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}], "Frage"),
        ([{"role": "user", "content": "a"}] * 31, "Nachrichten"),
    ):
        with pytest.raises(chat.ChatError, match=text):
            chat.validate_messages(bad)


def test_build_context() -> None:
    add_entry("DPF gereinigt", km=180000, when="2026-01-01")
    diagnosis = {
        "severity": "critical",
        "urgency": "soon",
        "summary": "DPF voll",
        "likely_causes": ["Kurzstrecke"],
        "repair_steps": [],
        "estimated_cost": {"low": 100, "high": 900, "currency": "EUR"},
    }
    text = chat.build_context(_report(diagnosis), Settings(), "TREND")
    assert "DPF_BANK1_DELTA" in text and "TREND" in text and "Schweregrad critical" in text
    assert (
        "Ursachen: Kurzstrecke" in text
        and "Reparaturschritte" not in text
        and "100-900 EUR" in text
    )
    assert "Kostenschätzung" not in chat.build_context(
        _report(diagnosis | {"estimated_cost": {}}), Settings()
    )
    assert "Bereits erstellte" not in chat.build_context(_report(), Settings())
    empty = chat.build_context(None, Settings())
    assert empty.startswith("Noch kein Komplett-Scan") and "DPF gereinigt" in empty


def _client(handler: Any) -> anthropic.Anthropic:
    return anthropic.Anthropic(
        api_key="test", http_client=httpx2.Client(transport=httpx2.MockTransport(handler))
    )


def _response(text: str, stop: str = "end_turn") -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "id": "m",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": text}] if text else [],
            "stop_reason": stop,
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        },
    )


def test_chat_engine_request_shape() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["body"] = json.loads(request.content)
        seen["beta"] = request.headers["anthropic-beta"]
        return _response("  Ja, aber zügig zur Werkstatt.  ")

    engine = chat.ChatEngine(Settings(), _client(handler))
    assert engine.ask("KONTEXT", Q) == "Ja, aber zügig zur Werkstatt."
    body = seen["body"]
    assert body["model"] == "claude-opus-5-5" and body["output_config"] == {"effort": "medium"}
    assert body["fallbacks"] == "default" and "server-side-fallback-2026-07-01" in seen["beta"]
    assert (
        body["system"][1]["cache_control"] == {"type": "ephemeral"}
        and "KONTEXT" in body["system"][1]["text"]
    )
    assert "Kfz-Meister" in body["system"][0]["text"] and body["messages"] == Q
    assert "thinking" not in body and "temperature" not in body


def _status(cls: type[anthropic.APIStatusError], code: int) -> anthropic.APIStatusError:
    return cls(
        "x", response=httpx2.Response(code, request=httpx2.Request("POST", "https://x")), body=None
    )


def test_chat_engine_errors() -> None:
    class Fake:
        def __init__(
            self, error: Exception | None = None, text: str = "ok", stop: str = "end_turn"
        ) -> None:
            self.error, self.text, self.stop = error, text, stop
            self.beta = self
            self.messages = self

        def create(self, **kwargs: Any) -> Any:
            if self.error:
                raise self.error
            from types import SimpleNamespace

            return SimpleNamespace(
                stop_reason=self.stop, content=[SimpleNamespace(type="text", text=self.text)]
            )

    request = httpx2.Request("POST", "https://x")
    for fake, status, text in (
        (Fake(anthropic.APIConnectionError(request=request)), 503, "Internet"),
        (Fake(_status(anthropic.AuthenticationError, 401)), 401, "ungültig"),
        (Fake(_status(anthropic.InternalServerError, 500)), 502, "500"),
        (Fake(stop="refusal"), 502, "abgelehnt"),
        (Fake(text="  "), 502, "Leere"),
    ):
        with pytest.raises(chat.ChatError, match=text) as info:
            chat.ChatEngine(Settings(), fake).ask("k", Q)
        assert info.value.status == status


def test_chat_endpoint() -> None:
    calls: list[tuple[str, Any]] = []

    class Engine:
        settings = Settings()

        def ask(self, context: str, messages: Any) -> str:
            calls.append((context, messages))
            if messages[-1]["content"] == "boom":
                raise chat.ChatError("kaputt", 503)
            return "Antwort"

    session = ControlSession(chat_factory=Engine)
    client = TestClient(create_app(control=session))
    data = client.post("/api/control/chat", json={"messages": Q}, headers=H).json()
    assert data == {"answer": "Antwort", "file": None} and calls[0][0].startswith(
        "Noch kein Komplett-Scan"
    )

    report = _report()
    save_scan(report)
    assert report.path is not None
    data = client.post(
        "/api/control/chat", json={"file": report.path.name, "messages": Q}, headers=H
    ).json()
    assert data["file"] == report.path.name and "DPF_BANK1_DELTA" in calls[1][0]
    assert (
        client.post("/api/control/chat", json={"messages": Q}, headers=H).json()["file"]
        == report.path.name
    )

    response = client.post(
        "/api/control/chat", json={"messages": [{"role": "user", "content": "boom"}]}, headers=H
    )
    assert response.status_code == 503 and response.json()["detail"] == "kaputt"
    assert client.post("/api/control/chat", json={"messages": []}, headers=H).status_code == 422
    assert (
        client.post(
            "/api/control/chat", json={"file": "nix.json", "messages": Q}, headers=H
        ).status_code
        == 404
    )

    def no_key() -> Any:
        raise anthropic.AnthropicError("no key")

    session.chat_factory = no_key
    response = client.post("/api/control/chat", json={"messages": Q}, headers=H)
    assert response.status_code == 401 and "ANTHROPIC_API_KEY" in response.json()["detail"]


def test_chat_endpoint_default_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[bool] = []

    class Engine:
        settings = Settings()

        def __init__(self) -> None:
            created.append(True)

        def ask(self, context: str, messages: Any) -> str:
            return "ok"

    monkeypatch.setattr(chat, "ChatEngine", Engine)
    client = TestClient(create_app(control=ControlSession()))
    assert (
        client.post("/api/control/chat", json={"messages": Q}, headers=H).json()["answer"] == "ok"
    )
    assert created == [True]
