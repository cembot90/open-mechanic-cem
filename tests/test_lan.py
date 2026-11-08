from __future__ import annotations

import argparse
from io import StringIO
from typing import Any

import pytest
from fastapi.testclient import TestClient
from rich.console import Console

from open_mechanic import scan_cli
from open_mechanic.api import create_app

TOKEN = "geheimCode123"
PHONE = ("192.168.0.20", 51000)


def _phone(app: Any) -> TestClient:
    return TestClient(app, base_url="http://192.168.0.5:8765", client=PHONE, follow_redirects=False)


def test_default_mode_rejects_lan_hosts() -> None:
    assert _phone(create_app()).get("/api/control/status").status_code == 403


def test_lan_mode_requires_access_code() -> None:
    app = create_app(lan_token=TOKEN, lan_url=f"http://192.168.0.5:8765/?t={TOKEN}")
    phone = _phone(app)
    locked = phone.get("/")
    assert locked.status_code == 401 and "Zugangscode fehlt" in locked.text
    assert phone.get("/?t=falsch").status_code == 401
    assert phone.get("/api/control/status", cookies={"om_token": "falsch"}).status_code == 401

    redirect = phone.get(f"/scans?t={TOKEN}")
    assert redirect.status_code == 303 and redirect.headers["location"] == "/scans"
    cookie = redirect.headers["set-cookie"]
    assert "om_token=" in cookie and "HttpOnly" in cookie and "samesite=strict" in cookie.lower()

    phone.cookies.set("om_token", TOKEN)
    assert phone.get("/api/control/status").status_code == 200
    assert phone.get("/").status_code == 200
    # state changes still need the client header, and the access link is not shown to the phone
    assert phone.post("/api/control/scan/new", json={}).status_code == 403
    assert (
        phone.post("/api/control/scan/new", json={}, headers={"X-Open-Mechanic": "1"}).status_code
        == 200
    )
    assert phone.get("/api/control/lan").status_code == 403

    laptop = TestClient(app, client=("127.0.0.1", 50000))
    assert (
        laptop.get("/api/control/status").status_code == 200
    )  # no code needed on the computer itself
    assert laptop.get("/api/control/lan").json()["url"].endswith(f"?t={TOKEN}")
    # a laptop request with a foreign Host header (DNS rebinding) is treated like a LAN device
    rebind = TestClient(app, base_url="http://evil.example:8765", client=("127.0.0.1", 50000))
    assert rebind.get("/api/control/status").status_code == 401


def test_lan_info_without_lan_mode() -> None:
    assert TestClient(create_app()).get("/api/control/lan").json() == {"url": None}


def test_serve_lan_prints_link(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scan_cli, "lan_ip", lambda: "192.168.0.5")
    calls: list[dict[str, Any]] = []
    buffer = StringIO()
    args = argparse.Namespace(port=8765, open=False, lan=True)
    assert (
        scan_cli.run_serve(
            args, Console(file=buffer, width=200), runner=lambda app, **kw: calls.append(kw)
        )
        == 0
    )
    out = buffer.getvalue()
    assert "http://192.168.0.5:8765/?t=" in out and "vertrauenswürdigen" in out
    assert calls[0]["host"] == "0.0.0.0"


def test_lan_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket

    class Probe:
        def __init__(self, *args: Any) -> None:
            self.closed = False

        def connect(self, address: Any) -> None:
            return None

        def getsockname(self) -> tuple[str, int]:
            return ("10.0.0.7", 1234)

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(socket, "socket", Probe)
    assert scan_cli.lan_ip() == "10.0.0.7"

    class Offline(Probe):
        def connect(self, address: Any) -> None:
            raise OSError("no network")

    monkeypatch.setattr(socket, "socket", Offline)
    assert scan_cli.lan_ip() == "127.0.0.1"
