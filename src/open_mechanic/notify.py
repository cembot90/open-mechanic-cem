"""Reminders outside the cockpit: desktop notifications and optional e-mail.

Sent for overdue/soon-due maintenance (checked hourly while ``open-mechanic serve`` runs,
or on demand / by cron or launchd with ``open-mechanic remind``) and for aborted DPF
regenerations. Each reminder is sent at most once per week.

Both channels are off by default. The e-mail password is never stored in a file:
set ``OM_SMTP_PASSWORD`` in the ``.env``.
"""

from __future__ import annotations

import json
import os
import smtplib
import subprocess
import sys
from collections.abc import Callable
from datetime import date, datetime
from email.message import EmailMessage
from typing import Any

from open_mechanic.maintenance import maintenance_overview
from open_mechanic.vehicles import active_vehicle_id, shared_file

COOLDOWN_DAYS = 7
DEFAULTS: dict[str, Any] = {
    "desktop": False,
    "email": {
        "enabled": False,
        "host": "",
        "port": 587,
        "user": "",
        "to": "",
        "from": "",
        "starttls": True,
    },
}


def load_settings() -> dict[str, Any]:
    try:
        payload = json.loads(shared_file("notify.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        payload = {}
    payload = payload if isinstance(payload, dict) else {}
    raw_email = payload.get("email")
    email: dict[str, Any] = raw_email if isinstance(raw_email, dict) else {}
    merged = {**DEFAULTS["email"], **{k: v for k, v in email.items() if k in DEFAULTS["email"]}}
    return {"desktop": payload.get("desktop") is True, "email": merged}


def save_settings(desktop: bool, email: dict[str, Any]) -> dict[str, Any]:
    settings = {
        "desktop": desktop,
        "email": {
            **DEFAULTS["email"],
            **{k: v for k, v in email.items() if k in DEFAULTS["email"]},
        },
    }
    shared_file("notify.json").write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    return settings


def public_settings() -> dict[str, Any]:
    """Settings for the cockpit - includes whether a password is present, never the password."""
    settings = load_settings()
    settings["email"]["password_set"] = bool(os.getenv("OM_SMTP_PASSWORD"))
    return settings


# --- channels -------------------------------------------------------------------------------
_WINDOWS_SCRIPT = (
    "Add-Type -AssemblyName System.Windows.Forms;"
    "$n = New-Object System.Windows.Forms.NotifyIcon;"
    "$n.Icon = [System.Drawing.SystemIcons]::Information; $n.Visible = $true;"
    "$n.ShowBalloonTip(10000, $env:OM_N_TITLE, $env:OM_N_BODY, [System.Windows.Forms.ToolTipIcon]::Info);"
    "Start-Sleep -Seconds 11; $n.Dispose()"
)


def send_desktop(
    title: str,
    body: str,
    platform: str | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> bool:
    """Show a system notification. Text is passed as arguments/environment, never interpolated."""
    system = platform or sys.platform
    try:
        if system == "darwin":
            command = [
                "osascript", "-e", "on run argv", "-e",
                "display notification (item 1 of argv) with title (item 2 of argv)", "-e", "end run",
                body, title,
            ]  # fmt: skip
            result = runner(command, capture_output=True, timeout=15)
        elif system.startswith("win"):
            env = {**os.environ, "OM_N_TITLE": title, "OM_N_BODY": body}
            result = runner(
                ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", _WINDOWS_SCRIPT],
                capture_output=True, timeout=30, env=env,
            )  # fmt: skip
        else:
            result = runner(["notify-send", title, body], capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return False
    return getattr(result, "returncode", 1) == 0


def send_email(
    subject: str,
    body: str,
    settings: dict[str, Any] | None = None,
    smtp_factory: Callable[..., Any] = smtplib.SMTP,
) -> bool:
    email = (settings or load_settings())["email"]
    if not (email["enabled"] and email["host"] and email["to"]):
        return False
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = email["from"] or email["user"] or email["to"]
    message["To"] = email["to"]
    message.set_content(body)
    try:
        with smtp_factory(email["host"], int(email["port"]), timeout=20) as smtp:
            if email["starttls"]:
                smtp.starttls()
            password = os.getenv("OM_SMTP_PASSWORD", "")
            if email["user"] and password:
                smtp.login(email["user"], password)
            smtp.send_message(message)
    except (OSError, smtplib.SMTPException):
        return False
    return True


# --- reminders ------------------------------------------------------------------------------
def _state() -> dict[str, str]:
    try:
        payload = json.loads(shared_file("notify_state.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return {str(k): str(v) for k, v in payload.items()} if isinstance(payload, dict) else {}


def notify(
    key: str,
    title: str,
    body: str,
    now: datetime | None = None,
    force: bool = False,
    **channels: Any,
) -> list[str]:
    """Send to every enabled channel unless this key was sent within the cooldown."""
    current = now or datetime.now()
    state = _state()
    last = state.get(key)
    if not force and last:
        try:
            if (current.date() - date.fromisoformat(last)).days < COOLDOWN_DAYS:
                return []
        except ValueError:
            pass
    settings = load_settings()
    used: list[str] = []
    if settings["desktop"] and send_desktop(
        title, body, **{k: v for k, v in channels.items() if k in {"platform", "runner"}}
    ):
        used.append("desktop")
    if send_email(
        title, body, settings, **{k: v for k, v in channels.items() if k == "smtp_factory"}
    ):
        used.append("email")
    if used:
        state[key] = current.date().isoformat()
        shared_file("notify_state.json").write_text(
            json.dumps(state, indent=2) + "\n", encoding="utf-8"
        )
    return used


def due_events() -> list[tuple[str, str, str]]:
    labels = {"overdue": "überfällig", "soon": "bald fällig"}
    vehicle = active_vehicle_id()
    events = []
    for item in maintenance_overview()["items"]:
        if item["state"] not in labels:
            continue
        parts = []
        if item["km_left"] is not None:
            parts.append(f"{item['km_left']:+,} km".replace(",", "."))
        if item["days_left"] is not None:
            parts.append(f"{item['days_left']:+} Tage")
        events.append(
            (
                f"maint:{vehicle}:{item['name']}:{item['state']}",
                f"Wartung {labels[item['state']]}: {item['name']}",
                f"{item['name']} ist {labels[item['state']]} ({', '.join(parts)}). open-mechanic → Logbuch.",
            )
        )
    return events


def check_reminders(now: datetime | None = None, **channels: Any) -> int:
    """Send all due maintenance reminders; returns how many were sent."""
    return sum(1 for key, title, body in due_events() if notify(key, title, body, now, **channels))


def notify_regen_aborted(trip: dict[str, Any], **channels: Any) -> list[str]:
    if not trip.get("regens_aborted"):
        return []
    return notify(
        f"regen-abort:{trip.get('started_at')}",
        "DPF-Regeneration abgebrochen",
        f"Auf der Fahrt von {str(trip.get('started_at'))[:16].replace('T', ' ')} wurde eine Regeneration "
        "unterbrochen. Gelegentlich 20-30 Minuten gleichmäßig auf Landstraße/Autobahn fahren.",
        **channels,
    )
