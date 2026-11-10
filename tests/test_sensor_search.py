from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import pytest
from fastapi.testclient import TestClient

from open_mechanic import sensor_search as ss
from open_mechanic import usage
from open_mechanic.api import create_app
from open_mechanic.api.control import ControlSession
from open_mechanic.connection import OBDConnection
from open_mechanic.pid_packs import load_packs
from open_mechanic.settings import Settings
from tests.elm327_tcp_fake import FakeELM327Server

H = {"X-Open-Mechanic": "1"}

GOOD = {
    "name": "DPF soot mass", "label": "DPF Rußmasse", "header": "7e0", "pid": "0xF40C", "formula": "(A*256+B)/100",
    "unit": "g", "plausible_min": 0, "plausible_max": 80, "confidence": "mittel", "note": "Forum-Liste",
}  # fmt: skip


def cand(**kw: Any) -> dict[str, Any]:
    return GOOD | kw


def test_validation_normalises_and_rejects() -> None:
    valid, rejected = ss.validate_candidates(
        [
            cand(),
            cand(),  # duplicate
            cand(name="Anderer", pid="F40D", confidence="sicher", unit="", plausible_min="x"),
            cand(name="", pid="1234"),
            cand(name="ZUKURZ", pid="12"),
            cand(name="KEINHEX", pid="ZZZZ"),
            cand(name="BADHEADER", pid="1111", header="7E"),
            cand(name="BADFORMULA", pid="2222", formula="__import__('os')"),
            "kein dict",
        ]
    )
    assert [v["name"] for v in valid] == ["DPF_SOOT_MASS", "ANDERER"]
    first = valid[0]
    assert (first["header"], first["pid"], first["mode"], first["unit"]) == (
        "7E0",
        "F40C",
        "22",
        "g",
    )
    assert first["plausible_min"] == 0.0 and first["confidence"] == "mittel"
    second = valid[1]
    assert (
        second["confidence"] == "niedrig"
        and second["unit"] is None
        and second["plausible_min"] is None
    )
    assert (
        len(rejected) == 7
        and any("doppelt" in r for r in rejected)
        and any("Name fehlt" in r for r in rejected)
    )
    assert any("Identifier" in r for r in rejected) and any("Header" in r for r in rejected)
    assert (
        len(ss.validate_candidates([cand(name=f"N{i}", pid=f"{i:04X}") for i in range(40)])[0])
        == ss.MAX_CANDIDATES
    )
    assert ss.normalize_name("  dpf-Ruß masse!! ") == "DPF_RUSS_MASSE"


def _client(handler: Any) -> anthropic.Anthropic:
    return anthropic.Anthropic(
        api_key="x", http_client=httpx2.Client(transport=httpx2.MockTransport(handler))
    )


def _reply(payload: Any, stop: str = "end_turn") -> httpx2.Response:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return httpx2.Response(200, json={
        "id": "m", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
        "content": [{"type": "text", "text": text}], "stop_reason": stop, "stop_sequence": None,
        "usage": {"input_tokens": 400, "output_tokens": 900},
    })  # fmt: skip


def test_engine_request_and_result() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["body"] = json.loads(request.content)
        return _reply({"candidates": [GOOD, cand(pid="12")], "caveats": ["motorcodeabhängig"]})

    engine = ss.SensorSearchEngine(Settings(), _client(handler))
    result = engine.suggest("2016 VW Passat 2.0 TDI", "DPF-Rußmasse")
    assert [c["name"] for c in result["candidates"]] == ["DPF_SOOT_MASS"] and result["caveats"] == [
        "motorcodeabhängig"
    ]
    assert len(result["rejected"]) == 1
    body = seen["body"]
    assert (
        body["output_config"]["format"]["schema"] == ss.SCHEMA
        and body["output_config"]["effort"] == "medium"
    )
    assert (
        "Fahrzeug: 2016 VW Passat" in body["messages"][0]["content"]
        and "Erfinde keine Identifier" in body["system"]
    )
    assert usage.overview()["by_kind"]["sensorsuche"] > 0  # the call is on the cost ledger


def _status(cls: type[anthropic.APIStatusError], code: int) -> anthropic.APIStatusError:
    return cls(
        "x", response=httpx2.Response(code, request=httpx2.Request("POST", "https://x")), body=None
    )


def test_engine_errors() -> None:
    def failing(error: Exception) -> ss.SensorSearchEngine:
        def handler(request: httpx2.Request) -> httpx2.Response:
            raise error

        return ss.SensorSearchEngine(Settings(), _client(handler))

    request = httpx2.Request("POST", "https://x")
    for error, text in ((anthropic.APIConnectionError(request=request), "Internet"),):
        with pytest.raises(ss.SensorSearchError, match=text):
            failing(error).suggest("Auto", "x")

    class Fake:
        def __init__(
            self, exc: Exception | None = None, text: str = "{}", stop: str = "end_turn"
        ) -> None:
            self.beta = self
            self.messages = self
            self.exc, self.text, self.stop = exc, text, stop

        def create(self, **kwargs: Any) -> Any:
            if self.exc:
                raise self.exc
            return SimpleNamespace(
                stop_reason=self.stop,
                content=[SimpleNamespace(type="text", text=self.text)],
                usage=None,
            )

    for fake, text in (
        (Fake(_status(anthropic.AuthenticationError, 401)), "ungültig"),
        (Fake(_status(anthropic.InternalServerError, 500)), "500"),
        (Fake(stop="refusal"), "abgelehnt"),
        (Fake(text="kein json"), "JSON"),
    ):
        with pytest.raises(ss.SensorSearchError, match=text):
            ss.SensorSearchEngine(Settings(), fake).suggest("Auto", "x")
    assert ss.SensorSearchEngine(Settings(), Fake(text='{"candidates": null}')).suggest(
        "A", "b"
    ) == {"candidates": [], "caveats": [], "rejected": []}

    usage.set_limit(0.01)
    usage.record_usage(
        "diagnose", "claude-opus-5-5", SimpleNamespace(input_tokens=0, output_tokens=1_000_000)
    )
    with pytest.raises(ss.SensorSearchError, match="Monatslimit"):
        ss.SensorSearchEngine(Settings(), Fake()).suggest("Auto", "x")


class _Raw:
    def __init__(self, answer: Any) -> None:
        self.answer = answer

    def query(self, command: Any, force: bool = False) -> Any:
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _resp(value: Any) -> Any:
    return SimpleNamespace(value=value, is_null=lambda: value is None)


def test_probe_candidate_statuses() -> None:
    c = ss.validate_candidates([GOOD])[0][0]
    ok = ss.probe_candidate(_Raw(_resp(b"\x62\xf4\x0c\x12\x34")), c)
    assert ok == {"status": "plausibel", "raw": "12 34", "value": 46.6}
    assert ss.probe_candidate(_Raw(_resp(b"\x62\xf4\x0c\xff\xff")), c)["status"] == "unplausibel"
    assert (
        ss.probe_candidate(_Raw(_resp(b"\x7f\x22\x31")), c)["status"] == "keine Antwort"
    )  # negative response
    assert (
        ss.probe_candidate(_Raw(_resp(b"\x62\xf4\x0d\x12")), c)["status"] == "keine Antwort"
    )  # wrong DID echoed
    assert ss.probe_candidate(_Raw(_resp(None)), c)["status"] == "keine Antwort"
    assert ss.probe_candidate(_Raw(None), c)["status"] == "keine Antwort"
    assert ss.probe_candidate(_Raw(RuntimeError("bus")), c)["status"] == "keine Antwort"
    bad_formula = c | {"formula": "A/(B-B)"}
    assert (
        ss.probe_candidate(_Raw(_resp(b"\x62\xf4\x0c\x12\x34")), bad_formula)["status"]
        == "Formelfehler"
    )
    unknown_byte = c | {"formula": "Z+1"}
    assert (
        ss.probe_candidate(_Raw(_resp(b"\x62\xf4\x0c\x01")), unknown_byte)["status"]
        == "Formelfehler"
    )
    no_range = c | {"plausible_min": None, "plausible_max": None}
    assert (
        ss.probe_candidate(_Raw(_resp(b"\x62\xf4\x0c\xff\xff")), no_range)["status"] == "plausibel"
    )
    assert list(ss.probe_all(_Raw(_resp(b"\x62\xf4\x0c\x12\x34")), [c])) == ["DPF_SOOT_MASS"]


def test_probe_over_real_elm_protocol() -> None:
    wrong_did = ss.validate_candidates([cand(name="FALSCH", pid="F40D")])[0][0]
    good = ss.validate_candidates([GOOD])[0][0]
    with FakeELM327Server() as server:
        connection = OBDConnection(port=f"127.0.0.1:{server.port}", max_retries=1, timeout=5)
        assert connection.connect()
        results = ss.probe_all(connection.get_connection(), [good, wrong_did])
        connection.disconnect()
    assert results["DPF_SOOT_MASS"] == {"status": "plausibel", "raw": "12 34", "value": 46.6}
    assert results["FALSCH"]["status"] == "keine Antwort"
    assert any(cmd.startswith("22F40C") for cmd in server.commands)
    assert not any(
        cmd.startswith(("04", "14")) for cmd in server.commands
    )  # nothing that could clear or write


def test_save_pack_roundtrip(tmp_path: Any) -> None:
    c = ss.validate_candidates([GOOD, cand(name="OHNE_EINHEIT", pid="F40E", unit="")])[0]
    path = ss.save_pack("Mein Passat!", c)
    assert path.name == "mein-passat.json"
    sensors = load_packs()
    assert (
        [s.name for s in sensors] == ["DPF_SOOT_MASS", "OHNE_EINHEIT"]
        and sensors[0].header == "7E0"
        and sensors[0].unit == "g"
    )
    assert ss.save_pack("", c[:1], tmp_path).name == "sensor-suche.json"
    with pytest.raises(ss.PackError):
        ss.save_pack("x", [c[0] | {"formula": "import os"}])


def test_cockpit_flow() -> None:
    class Engine:
        def suggest(self, vehicle: str, goals: str) -> dict[str, Any]:
            if "FEHLER" in vehicle:
                raise ss.SensorSearchError("kein Netz")
            return {
                "candidates": ss.validate_candidates([GOOD, cand(name="UNBEKANNT", pid="F4FF")])[0],
                "caveats": ["c"],
                "rejected": [],
            }

    session = ControlSession(runner=lambda job: job(), search_factory=Engine)
    client = TestClient(create_app(control=session))

    def post(path: str, body: dict[str, Any] | None = None) -> Any:
        return client.post(f"/api/control/sensorsearch/{path}", json=body or {}, headers=H)

    assert client.get("/api/control/sensorsearch").json()["candidates"] == []
    assert post("probe").status_code == 409  # no suggestions yet
    assert post("suggest", {"vehicle": "ab"}).status_code == 422

    assert post("suggest", {"vehicle": "FEHLER Auto"}).json()["job"]["error"] == "kein Netz"
    assert post("suggest", {"vehicle": "2016 VW Passat 2.0 TDI"}).json()["job"]["error"] is None
    state = client.get("/api/control/sensorsearch").json()
    assert [c["name"] for c in state["candidates"]] == ["DPF_SOOT_MASS", "UNBEKANNT"] and state[
        "results"
    ] == {}
    assert post("probe").status_code == 409  # not connected

    with FakeELM327Server() as server:
        client.post("/api/control/connect", json={"port": f"127.0.0.1:{server.port}"}, headers=H)
        assert post("probe").json()["job"]["error"] is None
        results = client.get("/api/control/sensorsearch").json()["results"]
        assert (
            results["DPF_SOOT_MASS"]["status"] == "plausibel"
            and results["UNBEKANNT"]["status"] == "keine Antwort"
        )
        assert post("save", {"names": []}).status_code == 422
        saved = post(
            "save", {"names": ["DPF_SOOT_MASS", "nicht-vorhanden"], "pack": "Passat"}
        ).json()
        assert saved == {"file": "passat.json", "saved": ["DPF_SOOT_MASS"]}
        assert "DPF_SOOT_MASS" in [
            s.name for s in session.sensors
        ]  # active immediately, no reconnect needed
        client.post("/api/control/disconnect", json={}, headers=H)

    session.search["candidates"][0]["formula"] = (
        "import os"  # corrupted state is refused, not written
    )
    assert post("save", {"names": ["DPF_SOOT_MASS"]}).status_code == 422


def test_save_while_not_connected_does_not_rediscover() -> None:
    session = ControlSession(runner=lambda job: job())
    session.search = {"candidates": ss.validate_candidates([GOOD])[0]}
    assert session.search_save(["DPF_SOOT_MASS"], "Offline")["saved"] == ["DPF_SOOT_MASS"]
    assert session.sensors == []
