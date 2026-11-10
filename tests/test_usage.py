from __future__ import annotations

import argparse
from datetime import datetime
from io import StringIO
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from rich.console import Console

from open_mechanic import scan_cli, tools, usage
from open_mechanic.ai import chat
from open_mechanic.ai.scan_diagnose import ScanDiagnosticEngine, ScanDiagnosticError
from open_mechanic.api import create_app
from open_mechanic.fullscan import PhaseResult, ScanReport, save_scan
from open_mechanic.settings import Settings
from tests.test_scan_cli import DIAGNOSIS

H = {"X-Open-Mechanic": "1"}
NOW = datetime(2026, 11, 8, 12, 0)


def _usage(**kw: int) -> SimpleNamespace:
    return (
        SimpleNamespace(
            input_tokens=1000,
            output_tokens=2000,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        )
        if not kw
        else SimpleNamespace(**kw)
    )


def test_cost_formula_and_prices() -> None:
    assert usage.cost_usd("claude-opus-5-5", 1_000_000, 1_000_000) == 24.0
    assert usage.cost_usd("claude-opus-5-5", 0, 0, cache_read=1_000_000) == 0.2
    assert usage.cost_usd("claude-opus-5-5", 0, 0, cache_write=1_000_000) == 5.0
    assert usage.cost_usd("claude-haiku-5-5", 1_000_000, 0) == 0.1
    assert usage.price_for("unbekannt") == usage.FALLBACK_PRICE
    assert usage.format_range(0.1, 0.256) == "ca. $0,10–$0,26"


def test_ledger_month_and_overview() -> None:
    assert usage.load_ledger() == [] and usage.month_total(NOW) == 0
    entry = usage.record_usage("diagnose", "claude-opus-5-5", _usage(), NOW)
    assert entry["usd"] == pytest.approx(0.044) and entry["input"] == 1000
    usage.record_usage(
        "frage", "claude-opus-5-5", None, NOW
    )  # no usage info -> zeros, still recorded
    usage.record_usage(
        "diagnose",
        "claude-opus-5-5",
        _usage(input_tokens="x", output_tokens=1_000_000),
        datetime(2026, 10, 1),
    )
    data = usage.overview(NOW)
    assert (
        data["calls"] == 2
        and data["total_usd"] == pytest.approx(0.044)
        and data["by_kind"]["diagnose"] == pytest.approx(0.044)
    )
    assert (
        data["limit_usd"] is None
        and data["remaining_usd"] is None
        and data["recent"][0]["kind"] == "frage"
    )
    assert usage.month_total(NOW) == pytest.approx(0.044)
    usage._ledger_path().write_text("{kaputt", encoding="utf-8")
    assert usage.load_ledger() == []
    usage._ledger_path().write_text('{"a": 1}', encoding="utf-8")
    assert usage.load_ledger() == []


def test_limit_sources_and_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OM_MONTHLY_LIMIT_USD", raising=False)
    assert usage.get_limit() is None
    monkeypatch.setenv("OM_MONTHLY_LIMIT_USD", "abc")
    assert usage.get_limit() is None
    monkeypatch.setenv("OM_MONTHLY_LIMIT_USD", "3")
    assert usage.get_limit() == 3.0
    monkeypatch.setenv("OM_MONTHLY_LIMIT_USD", "-1")
    assert usage.get_limit() is None
    monkeypatch.setenv("OM_MONTHLY_LIMIT_USD", "3")
    usage.set_limit(0.5)
    assert usage.get_limit() == 0.5  # cockpit setting wins over the environment
    usage.set_limit(None)
    assert usage.get_limit() is None  # explicit "no limit" wins too
    usage._limit_path().write_text('{"monthly_usd": 0}', encoding="utf-8")
    assert usage.get_limit() is None
    usage._limit_path().write_text("[1]", encoding="utf-8")
    assert usage.get_limit() == 3.0  # falls back to the environment
    usage._limit_path().write_text("{kaputt", encoding="utf-8")
    assert usage.get_limit() == 3.0

    usage.set_limit(0.1)
    low, high = usage.guard("diagnose", "claude-opus-5-5", 1000, NOW)
    assert low < 0.1 and high > low
    usage.record_usage(
        "diagnose", "claude-opus-5-5", _usage(input_tokens=0, output_tokens=2_000_000), NOW
    )
    with pytest.raises(usage.UsageLimitError, match="Monatslimit"):
        usage.guard("frage", "claude-opus-5-5", 10, NOW)
    assert usage.estimate_range("claude-opus-5-5", 3200, "unbekannt")[0] > 0


class _Fake:
    def __init__(self, text: str) -> None:
        self.beta = self
        self.messages = self
        self.text = text
        self.calls = 0

    def create(self, **kwargs: Any) -> Any:
        self.calls += 1
        return SimpleNamespace(
            stop_reason="end_turn",
            model="claude-opus-5-5",
            content=[SimpleNamespace(type="text", text=self.text)],
            usage=SimpleNamespace(
                input_tokens=5000,
                output_tokens=3000,
                cache_read_input_tokens=0,
                cache_creation_input_tokens=0,
            ),
        )


def test_engines_record_usage_and_respect_limit() -> None:
    import json

    report = ScanReport(created_at="2026-11-08T10:00:00", vehicle=None, port="p", protocol="x")
    fake = _Fake(
        json.dumps(
            DIAGNOSIS
            | {
                "dtc_explanations": [],
                "workshop_questions": [],
                "workshop_checks": [],
                "verify_before_replacing": [],
            }
        )
    )
    engine = ScanDiagnosticEngine(settings=Settings(), client=fake)
    engine.diagnose(report)
    assert usage.overview()["by_kind"]["diagnose"] == pytest.approx(0.08)

    chat_engine = chat.ChatEngine(Settings(), _Fake("Antwort"))
    assert chat_engine.ask("K", [{"role": "user", "content": "Hi"}]) == "Antwort"
    assert "frage" in usage.overview()["by_kind"]

    usage.set_limit(0.01)  # already exceeded
    with pytest.raises(ScanDiagnosticError, match="Monatslimit"):
        engine.diagnose(report)
    with pytest.raises(chat.ChatError, match="Monatslimit") as info:
        chat_engine.ask("K", [{"role": "user", "content": "Hi"}])
    assert info.value.status == 429 and fake.calls == 1


def test_cockpit_usage_and_estimate_api() -> None:
    client = TestClient(create_app())
    assert client.get("/api/control/estimate").status_code == 404
    report = ScanReport(
        created_at="2026-11-08T10:00:00",
        vehicle=None,
        port="p",
        protocol="x",
        phases=[
            PhaseResult(
                "idle",
                "Leerlauf",
                "",
                1,
                1,
                {"RPM": {"unit": "rpm", "min": 1, "avg": 2, "max": 3, "count": 1}},
                [],
                [],
            )
        ],
    )
    save_scan(report)
    assert report.path is not None
    for query in ("", f"?file={report.path.name}&kind=frage"):
        data = client.get(f"/api/control/estimate{query}").json()
        assert data["low"] < data["high"] and data["text"].startswith("ca. $") and data["model"]
    assert client.get("/api/control/estimate?file=nix.json").status_code == 404

    assert client.get("/api/control/usage").json()["limit_usd"] is None
    data = client.post("/api/control/usage/limit", json={"monthly_usd": 5}, headers=H).json()
    assert data["limit_usd"] == 5 and data["remaining_usd"] == 5
    assert (
        client.post("/api/control/usage/limit", json={"monthly_usd": None}, headers=H).json()[
            "limit_usd"
        ]
        is None
    )
    assert (
        client.post("/api/control/usage/limit", json={"monthly_usd": 0}, headers=H).json()[
            "limit_usd"
        ]
        is None
    )
    assert (
        client.post("/api/control/usage/limit", json={"monthly_usd": -1}, headers=H).status_code
        == 422
    )
    usage.record_usage("diagnose", "claude-opus-5-5", _usage())
    assert client.get("/api/control/status").json()["month_usd"] == pytest.approx(0.044)


def test_usage_cli_and_diagnose_estimate(monkeypatch: pytest.MonkeyPatch) -> None:
    buffer = StringIO()
    console = Console(file=buffer, width=200)
    assert scan_cli.run_usage(argparse.Namespace(limit=None), console) == 0
    assert "Kein Monatslimit" in buffer.getvalue()
    usage.record_usage("diagnose", "claude-opus-5-5", _usage())
    assert scan_cli.run_usage(argparse.Namespace(limit=5.0), console) == 0
    assert scan_cli.run_usage(argparse.Namespace(limit=0.0), console) == 0
    scan_cli.run_usage(argparse.Namespace(limit=5.0), console)
    out = buffer.getvalue()
    assert (
        "Limit gespeichert" in out
        and "Limit entfernt" in out
        and "übrig" in out
        and "diagnose: $0.04" in out
    )

    from tests.test_scan_cli import ScanDiagnosis, _FakeEngine

    report = ScanReport(created_at="2026-11-08T10:00:00", vehicle=None, port="p", protocol="x")
    buffer = StringIO()
    scan_cli.diagnose_report(
        report,
        Console(file=buffer, width=200),
        _FakeEngine(result=ScanDiagnosis.from_dict(DIAGNOSIS)),
    )  # type: ignore[arg-type]
    assert "Geschätzte Kosten dieser Diagnose: ca. $" in buffer.getvalue()

    monkeypatch.setattr(tools, "ensure_local_dirs", lambda: None)
    monkeypatch.setattr(tools, "run_usage", lambda args, console: 81)
    assert tools.main(["usage"]) == 81
