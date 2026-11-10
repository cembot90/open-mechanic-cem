from __future__ import annotations

import threading
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from open_mechanic.ai.scan_diagnose import ScanDiagnosis
from open_mechanic.api import create_app
from open_mechanic.api.control import ControlSession, _thread_runner
from open_mechanic.dtc_texts import german_text
from tests.test_scan_cli import DIAGNOSIS

H = {"X-Open-Mechanic": "1"}


class _Engine:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.trends: list[str | None] = []

    def diagnose(self, report: Any, trend: str | None = None) -> ScanDiagnosis:
        self.trends.append(trend)
        if self.error:
            raise self.error
        return ScanDiagnosis.from_dict(
            DIAGNOSIS | {"dtc_explanations": [{"code": "P2002", "meaning": "DPF-Wirkungsgrad"}]}
        )


def _client(engine: _Engine | None = None) -> tuple[TestClient, ControlSession]:
    session = ControlSession(
        runner=lambda job: job(), engine_factory=(lambda: engine) if engine else None
    )
    return TestClient(create_app(control=session)), session


def post(client: TestClient, path: str, body: dict[str, Any] | None = None) -> Any:
    return client.post(f"/api/control{path}", json=body or {}, headers=H)


def test_cockpit_page_is_served() -> None:
    client, _ = _client()
    page = client.get("/")
    assert page.status_code == 200
    assert "open-mechanic Cockpit" in page.text and "/api/control/status" in page.text
    assert "X-Open-Mechanic" in page.text  # the page sends the required client header


def test_full_guided_scan_flow() -> None:
    engine = _Engine()
    client, session = _client(engine)

    status = client.get("/api/control/status").json()
    assert status["state"] == "disconnected" and status["profile"] is None
    assert [p["key"] for p in status["phases"]] == ["idle", "revved", "drive"]
    assert client.get("/api/control/live").status_code == 409

    assert (
        post(
            client, "/profile", {"year": 2016, "make": "VW", "model": "Passat", "mileage": 187000}
        ).status_code
        == 200
    )
    assert client.get("/api/control/profile").json()["make"] == "VW"

    status = post(client, "/connect", {"port": "sim://dpf"}).json()
    assert status["state"] == "connected" and status["sensor_count"] == 20
    assert status["protocol"] == "Simulator (dpf)" and status["sensor_sources"]["extended"] == 6

    live = client.get("/api/control/live").json()
    assert live["source"] == "live"
    assert set(live["readings"]) >= {
        "RPM",
        "COOLANT_TEMP",
        "DPF_BANK1_DELTA",
        "BOOST_PRESSURE_ACTUAL_A",
    }
    assert "DPF_BANK1_INLET" not in live["readings"]
    assert live["readings"]["RPM"]["label"] == "Drehzahl"

    codes = client.get("/api/control/codes").json()
    assert [c["code"] for c in codes] == ["P2002"] and codes[0]["meaning"] is None

    assert (
        post(client, "/scan/phase", {"phase": "idle", "duration": 1}).status_code == 409
    )  # no scan yet
    status = post(client, "/scan/start", {"notes": "ruckelt"}).json()
    assert status["scan"]["phases_done"] == [] and status["scan"]["dtcs"][0]["code"] == "P2002"
    assert status["scan"]["monitor_tests"] == 2 and status["scan"]["vin"]

    status = post(client, "/scan/phase", {"phase": "idle", "duration": 1}).json()
    assert status["scan"]["phases_done"] == ["idle"]
    assert (
        status["job"]["kind"] == "phase"
        and status["job"]["running"] is False
        and status["job"]["sweeps"] >= 1
    )
    # repeating a phase replaces the earlier recording
    status = post(client, "/scan/phase", {"phase": "idle", "duration": 1}).json()
    assert status["scan"]["phases_done"] == ["idle"]
    status = post(client, "/scan/skip", {"phase": "revved"}).json()
    status = post(client, "/scan/skip", {"phase": "revved"}).json()
    assert status["scan"]["skipped"] == ["revved"]
    post(client, "/scan/phase", {"phase": "drive", "duration": 1})

    file = post(client, "/scan/finish").json()["file"]
    assert file.startswith("scan-")
    status = client.get("/api/control/status").json()
    assert status["scan"] is None and status["last_scan_file"] == file

    status = post(client, "/diagnose", {"file": file}).json()
    assert status["job"]["severity"] == "critical" and status["job"]["error"] is None
    assert german_text("P2002") == "DPF-Wirkungsgrad"
    report = client.get(f"/scans/{file}").text
    assert "DPF verstopft" in report and "ruckelt" in report

    assert post(client, "/scan/new").json()["last_scan_file"] is None
    assert post(client, "/disconnect").json()["state"] == "disconnected"


def test_errors_and_validation() -> None:
    client, session = _client(_Engine(error=RuntimeError("API kaputt")))
    assert post(client, "/diagnose").status_code == 404  # no scans yet
    assert post(client, "/scan/finish").status_code == 409
    assert post(client, "/scan/skip", {"phase": "idle"}).status_code == 409
    assert post(client, "/profile", {"year": 1900, "make": "X", "model": "Y"}).status_code == 422

    status = post(client, "/connect", {"port": "127.0.0.1:1"}).json()
    assert status["state"] == "error" and "Keine Verbindung" in status["message"]

    post(client, "/connect", {"port": "sim://healthy"})
    post(client, "/scan/start")
    assert post(client, "/scan/phase", {"phase": "warp", "duration": 1}).status_code == 422
    assert post(client, "/scan/skip", {"phase": "warp"}).status_code == 422
    assert post(client, "/scan/phase", {"phase": "idle", "duration": 0}).status_code == 422
    post(client, "/scan/phase", {"phase": "idle", "duration": 1})
    file = post(client, "/scan/finish").json()["file"]
    status = post(client, "/diagnose", {"file": file}).json()
    assert status["job"]["error"] == "API kaputt"

    session.job = {"kind": "phase", "running": True, "live": {"RPM": {"value": 2500}}}
    assert client.get("/api/control/live").json() == {
        "readings": {"RPM": {"value": 2500}},
        "source": "scan",
    }
    assert post(client, "/disconnect").status_code == 409
    assert client.get("/api/control/codes").status_code == 409
    assert post(client, "/scan/start").status_code == 409


def test_logbook_and_adapters(monkeypatch: pytest.MonkeyPatch) -> None:
    from open_mechanic.api import control

    client, _ = _client()
    assert client.get("/api/control/logbook").json() == []
    assert (
        post(
            client, "/logbook", {"text": "DPF gereinigt", "km": 182000, "date": "2026-09-01"}
        ).status_code
        == 200
    )
    assert post(client, "/logbook", {"text": "x", "date": "gestern"}).status_code == 422
    assert post(client, "/logbook", {"text": ""}).status_code == 422
    assert client.get("/api/control/logbook").json()[0]["text"] == "DPF gereinigt"

    monkeypatch.setattr(control, "scan_ports", lambda: ["/dev/cu.usbserial-A"])
    monkeypatch.setattr(control, "probe_wifi_adapters", lambda: [])
    assert client.get("/api/control/adapters").json() == {
        "usb": ["/dev/cu.usbserial-A"],
        "wifi": [],
    }


def test_stop_phase_ends_early_with_real_thread() -> None:
    session = ControlSession()  # default background-thread runner
    client = TestClient(create_app(control=session))
    post(client, "/connect", {"port": "sim://dpf"})
    for _ in range(100):
        if session.state == "connected":
            break
        time.sleep(0.02)
    post(client, "/scan/start")
    post(client, "/scan/phase", {"phase": "revved", "duration": 60})
    for _ in range(100):
        if session.job.get("sweeps"):
            break
        time.sleep(0.02)
    assert session.job["running"] is True and session.job["live"]["RPM"]["value"] > 2000
    post(client, "/scan/stop")
    for _ in range(200):
        if not session.job["running"]:
            break
        time.sleep(0.02)
    assert session.job["running"] is False
    assert "Phase vorzeitig beendet." in session.job["warnings"]
    assert session.scan is not None and session.scan.phases[0].phase == "revved"


def test_thread_runner_runs_job() -> None:
    done = threading.Event()
    _thread_runner(done.set)
    assert done.wait(2)
