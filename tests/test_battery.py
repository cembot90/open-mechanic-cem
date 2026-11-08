from __future__ import annotations

import argparse
from io import StringIO
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from rich.console import Console

from open_mechanic import battery, scan_cli, tools
from open_mechanic.ai.scan_diagnose import format_scan_for_prompt
from open_mechanic.api import create_app
from open_mechanic.api.control import ControlSession
from open_mechanic.fullscan import ScanReport
from open_mechanic.settings import Settings
from open_mechanic.simulator import SimulatedOBD
from tests.elm327_tcp_fake import FakeELM327Server

H = {"X-Open-Mechanic": "1"}


def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(battery, "STEP_SECONDS", {"rest": 0.05, "crank": 0.4, "charge": 0.05})


def test_evaluate_thresholds() -> None:
    e = battery.evaluate
    assert e("rest", [])["state"] == "fail"
    assert e("rest", [12.7])["state"] == "good"
    assert "Oberflächenladung" in e("rest", [13.0])["text"]
    assert e("rest", [12.5])["state"] == "ok"
    assert e("rest", [12.3])["state"] == "warn"
    assert e("rest", [11.9])["state"] == "bad"
    assert e("crank", [12.4, 12.4])["state"] == "warn"  # no dip -> engine not started?
    assert (
        e("crank", [12.4, 10.2, 14.0])["state"] == "good"
        and e("crank", [12.4, 10.2])["value"] == 10.2
    )
    assert e("crank", [12.4, 9.8])["state"] == "warn"
    assert e("crank", [12.4, 9.0])["state"] == "bad"
    assert e("charge", [15.3])["state"] == "bad"
    assert e("charge", [14.1])["state"] == "good"
    assert "BlueMotion" in e("charge", [13.4])["text"]
    assert e("charge", [12.6])["state"] == "bad"


def test_read_and_sample_voltage() -> None:
    sim = SimulatedOBD("healthy")
    sim.simulate_battery("rest")
    assert 12.4 < battery.read_voltage(sim) < 12.6  # type: ignore[operator]
    boom = SimpleNamespace(
        query=lambda cmd, force=False: (_ for _ in ()).throw(RuntimeError("bus"))
    )
    assert battery.read_voltage(boom) is None
    assert battery.read_voltage(SimpleNamespace(query=lambda cmd, force=False: None)) is None
    text = SimpleNamespace(
        query=lambda cmd, force=False: SimpleNamespace(value="x", is_null=lambda: False)
    )
    assert battery.read_voltage(text) is None

    ticks = iter([0.0, 0.1, 0.2, 0.3])
    values = battery.sample_voltage(sim, 0.25, clock=lambda: next(ticks), sleep=lambda s: None)
    assert len(values) == 3


def test_run_step_with_simulator(monkeypatch: pytest.MonkeyPatch) -> None:
    _fast(monkeypatch)
    healthy, weak = SimulatedOBD("healthy"), SimulatedOBD("dpf")
    assert battery.run_step(healthy, "rest")["state"] == "ok"
    assert battery.run_step(healthy, "crank", interval=0.0)["state"] == "good"
    assert battery.run_step(weak, "crank", interval=0.0)["state"] == "bad"
    assert battery.run_step(healthy, "charge")["state"] == "good"


def test_voltage_over_real_elm_protocol() -> None:
    from open_mechanic.connection import OBDConnection

    with FakeELM327Server() as server:
        connection = OBDConnection(port=f"127.0.0.1:{server.port}", max_retries=1, timeout=5)
        assert connection.connect()
        assert battery.read_voltage(connection.get_connection()) == 14.2
        connection.disconnect()


def test_history_and_prompt() -> None:
    assert battery.load_history() == [] and battery.format_battery_for_prompt([]) is None
    battery.save_result(
        {"rest": battery.evaluate("rest", [12.5]), "charge": battery.evaluate("charge", [14.1])}
    )
    history = battery.load_history()
    assert history[0]["rest"]["value"] == 12.5 and "crank" not in history[0]
    text = battery.format_battery_for_prompt(history)
    assert (
        text is not None
        and "Ruhespannung 12.5 V (ok)" in text
        and "Ladespannung 14.1 V (good)" in text
    )
    assert (
        battery.format_battery_for_prompt([{"created_at": "2026", "rest": {"value": None}}]) is None
    )
    report = ScanReport(created_at="2026-11-08T10:00:00", vehicle=None, port="p", protocol="x")
    assert "Letzter Batterie-Test" in format_scan_for_prompt(report, Settings())
    battery.BATTERY_PATH.write_text('{"x": 1}', encoding="utf-8")
    assert battery.load_history() == []
    battery.BATTERY_PATH.write_text("{kaputt", encoding="utf-8")
    assert battery.load_history() == []


def test_cockpit_battery_api(monkeypatch: pytest.MonkeyPatch) -> None:
    _fast(monkeypatch)
    session = ControlSession(runner=lambda job: job())
    client = TestClient(create_app(control=session))
    data = client.get("/api/control/battery").json()
    assert [s["key"] for s in data["steps"]] == ["rest", "crank", "charge"] and data[
        "current"
    ] == {}
    assert client.post("/api/control/battery/rest", headers=H).status_code == 409  # not connected
    assert client.post("/api/control/battery/save", headers=H).status_code == 409
    client.post("/api/control/connect", json={"port": "sim://healthy"}, headers=H)
    assert client.post("/api/control/battery/warp", headers=H).status_code == 422
    for step in ("rest", "charge"):
        assert client.post(f"/api/control/battery/{step}", headers=H).status_code == 200
    current = client.get("/api/control/battery").json()["current"]
    assert current["rest"]["state"] == "ok" and current["charge"]["state"] == "good"
    saved = client.post("/api/control/battery/save", headers=H).json()
    assert saved["rest"]["value"] is not None
    assert (
        client.get("/api/control/battery").json()["history"][0]["created_at"] == saved["created_at"]
    )


def test_battery_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    _fast(monkeypatch)
    answers = iter(["", "s", ""])
    monkeypatch.setattr(scan_cli.Prompt, "ask", lambda *a, **k: next(answers))
    buffer = StringIO()
    args = argparse.Namespace(port="sim://healthy", protocol=None, baudrate=115200, timeout=1.0)
    assert scan_cli.run_battery(args, Console(file=buffer, width=200)) == 0
    out = buffer.getvalue()
    assert "Ruhespannung" in out and "Gut geladen" in out and "Lichtmaschine lädt" in out
    assert "gespeichert" in out and "crank" not in battery.load_history()[0]

    answers = iter(["s", "s", "s"])
    buffer = StringIO()
    assert scan_cli.run_battery(args, Console(file=buffer, width=200)) == 0
    assert "gespeichert" not in buffer.getvalue()

    monkeypatch.setattr(
        battery,
        "run_step",
        lambda raw, step: {"step": step, "state": "fail", "text": "Keine Spannung"},
    )
    answers = iter(["", "s", "s"])
    buffer = StringIO()
    scan_cli.run_battery(args, Console(file=buffer, width=200))
    assert "Keine Spannung" in buffer.getvalue()

    args = argparse.Namespace(port="127.0.0.1:1", protocol=None, baudrate=115200, timeout=1.0)
    assert scan_cli.run_battery(args, Console(file=StringIO())) == 1

    monkeypatch.setattr(tools, "ensure_local_dirs", lambda: None)
    monkeypatch.setattr(tools, "run_battery", lambda args, console: 41)
    assert tools.main(["battery"]) == 41
