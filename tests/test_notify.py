from __future__ import annotations

import argparse
import smtplib
import subprocess
from datetime import datetime
from io import StringIO
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from rich.console import Console

from open_mechanic import autolog, notify, regen, scan_cli, tools
from open_mechanic.api import create_app
from open_mechanic.api.control import ControlSession
from open_mechanic.local_store import VehicleProfile, save_vehicle_profile
from open_mechanic.logbook import add_entry

H = {"X-Open-Mechanic": "1"}
NOW = datetime(2026, 11, 8, 12, 0)
EMAIL = {
    "enabled": True,
    "host": "smtp.test",
    "port": 587,
    "user": "me@test",
    "to": "me@test",
    "from": "",
    "starttls": True,
}


class Runner:
    def __init__(self, code: int = 0, error: Exception | None = None) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.code, self.error = code, error

    def __call__(self, command: list[str], **kwargs: Any) -> Any:
        self.calls.append((command, kwargs))
        if self.error:
            raise self.error
        return SimpleNamespace(returncode=self.code)


class FakeSMTP:
    sent: list[Any] = []
    log: list[str] = []
    fail = False

    def __init__(self, host: str, port: int, timeout: int = 0) -> None:
        if FakeSMTP.fail:
            raise OSError("kein Netz")
        FakeSMTP.log.append(f"connect {host}:{port}")

    def __enter__(self) -> FakeSMTP:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def starttls(self) -> None:
        FakeSMTP.log.append("starttls")

    def login(self, user: str, password: str) -> None:
        FakeSMTP.log.append(f"login {user}")

    def send_message(self, message: Any) -> None:
        FakeSMTP.sent.append(message)


@pytest.fixture(autouse=True)
def _reset_smtp() -> None:
    FakeSMTP.sent, FakeSMTP.log, FakeSMTP.fail = [], [], False


def test_settings_roundtrip_and_public_view(monkeypatch: pytest.MonkeyPatch) -> None:
    assert notify.load_settings() == {"desktop": False, "email": notify.DEFAULTS["email"]}
    notify.save_settings(True, EMAIL | {"unbekannt": 1})
    settings = notify.load_settings()
    assert (
        settings["desktop"] is True
        and settings["email"]["host"] == "smtp.test"
        and "unbekannt" not in settings["email"]
    )
    monkeypatch.delenv("OM_SMTP_PASSWORD", raising=False)
    assert notify.public_settings()["email"]["password_set"] is False
    monkeypatch.setenv("OM_SMTP_PASSWORD", "geheim")
    public = notify.public_settings()
    assert public["email"]["password_set"] is True and "geheim" not in str(public)
    notify.shared_file("notify.json").write_text('{"desktop": "ja", "email": 5}', encoding="utf-8")
    assert notify.load_settings()["desktop"] is False
    notify.shared_file("notify.json").write_text("{kaputt", encoding="utf-8")
    assert notify.load_settings()["email"]["enabled"] is False


def test_desktop_per_platform_and_safe_arguments() -> None:
    evil = 'x"; rm -rf ~ #'
    mac = Runner()
    assert notify.send_desktop(evil, "Text $(whoami)", platform="darwin", runner=mac) is True
    command = mac.calls[0][0]
    assert command[0] == "osascript" and command[-2:] == [
        "Text $(whoami)",
        evil,
    ]  # passed as arguments
    assert evil not in " ".join(command[:-2])

    win = Runner()
    assert notify.send_desktop("Titel", "Text", platform="win32", runner=win) is True
    assert win.calls[0][0][0] == "powershell" and win.calls[0][1]["env"]["OM_N_TITLE"] == "Titel"
    assert "Titel" not in win.calls[0][0][-1]  # never interpolated into the script

    linux = Runner()
    assert notify.send_desktop("T", "B", platform="linux", runner=linux) is True
    assert linux.calls[0][0] == ["notify-send", "T", "B"]
    assert notify.send_desktop("T", "B", platform="linux", runner=Runner(code=1)) is False
    assert (
        notify.send_desktop("T", "B", platform="linux", runner=Runner(error=FileNotFoundError()))
        is False
    )
    assert (
        notify.send_desktop(
            "T", "B", platform="linux", runner=Runner(error=subprocess.TimeoutExpired("x", 1))
        )
        is False
    )
    assert (
        notify.send_desktop("T", "B", platform="linux", runner=lambda *a, **k: object()) is False
    )  # no returncode


def test_email(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OM_SMTP_PASSWORD", "geheim")
    assert (
        notify.send_email("S", "B", notify.load_settings(), FakeSMTP) is False
    )  # disabled by default
    notify.save_settings(False, EMAIL | {"to": ""})
    assert notify.send_email("S", "B", smtp_factory=FakeSMTP) is False  # no recipient
    notify.save_settings(False, EMAIL)
    assert notify.send_email("Betreff", "Text", smtp_factory=FakeSMTP) is True
    assert FakeSMTP.log == ["connect smtp.test:587", "starttls", "login me@test"]
    message = FakeSMTP.sent[0]
    assert (
        message["Subject"] == "Betreff"
        and message["To"] == "me@test"
        and message["From"] == "me@test"
    )
    assert "Text" in message.get_content()

    FakeSMTP.log.clear()
    notify.save_settings(False, EMAIL | {"starttls": False, "user": "", "from": "absender@test"})
    monkeypatch.delenv("OM_SMTP_PASSWORD")
    assert notify.send_email("S", "B", smtp_factory=FakeSMTP) is True
    assert (
        FakeSMTP.log == ["connect smtp.test:587"] and FakeSMTP.sent[-1]["From"] == "absender@test"
    )
    FakeSMTP.fail = True
    assert notify.send_email("S", "B", smtp_factory=FakeSMTP) is False

    class Refusing(FakeSMTP):
        def send_message(self, message: Any) -> None:
            raise smtplib.SMTPException("abgelehnt")

    FakeSMTP.fail = False
    assert notify.send_email("S", "B", smtp_factory=Refusing) is False


def test_notify_dedupes_for_a_week() -> None:
    runner = Runner()
    notify.save_settings(True, {})
    assert notify.notify("k", "T", "B", NOW, runner=runner, platform="linux") == ["desktop"]
    assert (
        notify.notify("k", "T", "B", datetime(2026, 11, 10), runner=runner, platform="linux") == []
    )  # cooldown
    assert notify.notify(
        "k", "T", "B", datetime(2026, 11, 15), runner=runner, platform="linux"
    ) == ["desktop"]
    assert notify.notify("k", "T", "B", NOW, force=True, runner=runner, platform="linux") == [
        "desktop"
    ]
    assert len(runner.calls) == 3
    notify.shared_file("notify_state.json").write_text('{"k": "kaputt"}', encoding="utf-8")
    assert notify.notify("k", "T", "B", NOW, runner=runner, platform="linux") == ["desktop"]
    notify.shared_file("notify_state.json").write_text("[1]", encoding="utf-8")
    assert notify.notify("neu", "T", "B", NOW, runner=runner, platform="linux") == ["desktop"]
    notify.shared_file("notify_state.json").write_text("{kaputt", encoding="utf-8")
    assert notify.notify("neu2", "T", "B", NOW, runner=runner, platform="linux") == ["desktop"]

    notify.save_settings(True, EMAIL)
    both = notify.notify(
        "beide", "T", "B", NOW, runner=runner, platform="linux", smtp_factory=FakeSMTP
    )
    assert both == ["desktop", "email"]
    notify.save_settings(False, {})
    assert notify.notify("keiner", "T", "B", NOW) == []  # nothing enabled -> nothing recorded
    assert "keiner" not in notify._state()


def test_due_maintenance_and_aborted_regen() -> None:
    assert notify.due_events() == []
    save_vehicle_profile(VehicleProfile(2016, "VW", "Passat", 191000))
    add_entry("Ölwechsel", km=175000, when="2026-01-10")
    add_entry("Luftfilter", km=162000, when="2025-11-20")
    events = {title: (key, body) for key, title, body in notify.due_events()}
    assert (
        set(events) == {"Wartung überfällig: Ölwechsel", "Wartung bald fällig: Luftfilter"}
        or "Wartung überfällig: Ölwechsel" in events
    )
    key, body = events["Wartung überfällig: Ölwechsel"]
    assert key == "maint:fahrzeug-1:Ölwechsel:overdue" and "-1.000 km" in body

    runner = Runner()
    notify.save_settings(True, {})
    assert notify.check_reminders(NOW, runner=runner, platform="linux") == len(events)
    assert (
        notify.check_reminders(NOW, runner=runner, platform="linux") == 0
    )  # already reported this week

    assert notify.notify_regen_aborted({"regens_aborted": 0}) == []
    trip = {"regens_aborted": 1, "started_at": "2026-11-08T10:00:00"}
    assert notify.notify_regen_aborted(trip, runner=runner, platform="linux") == ["desktop"]
    assert (
        runner.calls[-1][0][1] == "DPF-Regeneration abgebrochen"
        and "2026-11-08 10:00" in runner.calls[-1][0][2]
    )


def test_cockpit_notify_api(monkeypatch: pytest.MonkeyPatch) -> None:
    session = ControlSession(runner=lambda job: job())
    client = TestClient(create_app(control=session))
    assert client.get("/api/control/notify").json()["desktop"] is False
    body = {
        "desktop": True,
        "email": {
            "enabled": True,
            "host": "smtp.test",
            "port": 25,
            "user": "u",
            "to": "a@b.de",
            "from": "",
            "starttls": False,
        },
    }
    saved = client.post("/api/control/notify", json=body, headers=H).json()
    assert (
        saved["email"]["host"] == "smtp.test"
        and saved["email"]["port"] == 25
        and "password" not in str(saved).replace("password_set", "")
    )
    bad = dict(body, email=dict(body["email"], to="kein-mail"))
    assert client.post("/api/control/notify", json=bad, headers=H).status_code == 422
    assert (
        client.post(
            "/api/control/notify", json=dict(body, email=dict(body["email"], port=0)), headers=H
        ).status_code
        == 422
    )

    monkeypatch.setattr(notify, "send_desktop", lambda title, body, **kw: True)
    monkeypatch.setattr(notify, "send_email", lambda *a, **kw: False)
    assert client.post("/api/control/notify/test", headers=H).json() == {"sent": ["desktop"]}
    notify.save_settings(False, {})
    response = client.post("/api/control/notify/test", headers=H)
    assert response.status_code == 422 and "OM_SMTP_PASSWORD" in response.json()["detail"]


def test_trip_stop_notifies_and_background_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    monkeypatch.setattr(
        notify, "send_desktop", lambda title, body, **kw: seen.append(title) or True
    )
    notify.save_settings(True, {})
    session = ControlSession(runner=lambda job: job(), loop_runner=lambda job: None)
    client = TestClient(create_app(control=session))
    client.post("/api/control/connect", json={"port": "sim://regen"}, headers=H)
    client.post("/api/control/drive/start", json={}, headers=H)
    session.drive["detector"].feed(
        0, {"DIESEL_AFTERTREATMENT_DPF_REGEN_ACTIVE": SimpleNamespace(value=1.0)}, None
    )
    client.post("/api/control/drive/stop", headers=H)  # regeneration still running -> aborted
    assert seen == ["DPF-Regeneration abgebrochen"] and regen.load_trips()[0]["regens_aborted"] == 1

    # the hourly reminder check runs inside the background loop
    save_vehicle_profile(VehicleProfile(2016, "VW", "Passat", 191000))
    add_entry("Ölwechsel", km=175000, when="2026-01-10")
    seen.clear()
    background = ControlSession(loop_runner=lambda job: job())

    def stop_after_tick(s: Any, now: float) -> str:
        s.bg_running = False
        return "idle"

    monkeypatch.setattr(autolog, "tick", stop_after_tick)
    background.start_background(interval=0)
    assert any(t.startswith("Wartung") for t in seen)


def test_remind_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(**kw: Any) -> tuple[int, str]:
        buffer = StringIO()
        return scan_cli.run_remind(
            argparse.Namespace(**kw), Console(file=buffer, width=200)
        ), buffer.getvalue()

    code, out = run(test=False)
    assert code == 1 and "Keine Benachrichtigung aktiviert" in out
    notify.save_settings(True, {})
    monkeypatch.setattr(notify, "send_desktop", lambda title, body, **kw: True)
    assert run(test=True) == (0, "Gesendet über: desktop\n")
    assert "Nichts fällig" in run(test=False)[1]
    save_vehicle_profile(VehicleProfile(2016, "VW", "Passat", 191000))
    add_entry("Ölwechsel", km=175000, when="2026-01-10")
    assert "Erinnerung(en) gesendet" in run(test=False)[1]
    monkeypatch.setattr(notify, "send_desktop", lambda title, body, **kw: False)
    code, out = run(test=True)
    assert code == 1 and "fehlgeschlagen" in out

    monkeypatch.setattr(tools, "ensure_local_dirs", lambda: None)
    monkeypatch.setattr(tools, "run_remind", lambda args, console: 91)
    assert tools.main(["remind"]) == 91
