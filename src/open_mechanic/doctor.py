"""`open-mechanic check`: one command to verify the whole setup on the Mac.

Checks Python and packages, the API key (with a real but free token-count call
that also validates the model and the diagnosis JSON schema), and every adapter
path (USB, Wi-Fi, optional Bluetooth LE, optional live read).
"""

from __future__ import annotations

import importlib
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import anthropic
import obd

from open_mechanic.ai.scan_diagnose import DIAGNOSIS_SCHEMA
from open_mechanic.connection import OBDConnection, probe_wifi_adapters, scan_ports
from open_mechanic.settings import load_settings

OK, WARN, FAIL = "ok", "warn", "fail"


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: str
    detail: str


def check_python(version: tuple[int, int] | None = None) -> CheckResult:
    major, minor = version or (sys.version_info.major, sys.version_info.minor)
    if (major, minor) >= (3, 11):
        return CheckResult("Python", OK, f"{major}.{minor}")
    return CheckResult("Python", FAIL, f"{major}.{minor} - mindestens 3.11 nötig")


def check_packages(importer: Callable[[str], Any] = importlib.import_module) -> list[CheckResult]:
    results: list[CheckResult] = []
    for module, extra, required in (
        ("obd", "", True),
        ("anthropic", "", True),
        ("bleak", "ble", False),
        ("mcp", "mcp", False),
    ):
        try:
            loaded = importer(module)
        except ImportError:
            hint = f'pip install -e ".[{extra}]"' if extra else 'pip install -e "."'
            results.append(
                CheckResult(f"Paket {module}", FAIL if required else WARN, f"fehlt - {hint}")
            )
            continue
        version = getattr(loaded, "__version__", "installiert")
        results.append(CheckResult(f"Paket {module}", OK, str(version)))
    return results


def check_api(client: Any | None = None) -> CheckResult:
    """Free count_tokens call: validates key, model and the diagnosis schema server-side."""
    settings = load_settings()
    if client is None and not os.getenv("ANTHROPIC_API_KEY"):
        return CheckResult("Claude API", FAIL, "ANTHROPIC_API_KEY fehlt in der .env")
    try:
        active = client or anthropic.Anthropic()
        result = active.messages.count_tokens(
            model=settings.model,
            messages=[{"role": "user", "content": "Verbindungstest"}],
            output_config={"format": {"type": "json_schema", "schema": DIAGNOSIS_SCHEMA}},
        )
    except anthropic.AuthenticationError:
        return CheckResult("Claude API", FAIL, "API-Schlüssel ungültig")
    except anthropic.APIConnectionError:
        return CheckResult(
            "Claude API", FAIL, "keine Internetverbindung (noch im WLAN des OBD-Dongles?)"
        )
    except anthropic.APIStatusError as exc:
        return CheckResult("Claude API", FAIL, f"Fehler {exc.status_code}: {exc.message}")
    except anthropic.AnthropicError as exc:
        return CheckResult("Claude API", FAIL, str(exc))
    return CheckResult(
        "Claude API",
        OK,
        f"Modell {settings.model} erreichbar, Schema gültig ({result.input_tokens} Tokens)",
    )


def check_adapters(probe_ble: bool = False) -> list[CheckResult]:
    results: list[CheckResult] = []
    usb = scan_ports()
    results.append(
        CheckResult("USB-Adapter", OK, ", ".join(usb))
        if usb
        else CheckResult("USB-Adapter", WARN, "keiner gefunden")
    )
    wifi = probe_wifi_adapters()
    results.append(
        CheckResult("WLAN-Dongle", OK, ", ".join(wifi))
        if wifi
        else CheckResult("WLAN-Dongle", WARN, "keiner erreichbar (Mac im Dongle-WLAN?)")
    )
    if probe_ble:
        from open_mechanic.ble import BLEError, discover_devices

        try:
            devices = [d for d in discover_devices(6.0) if d[2]]
        except BLEError as exc:
            results.append(CheckResult("Bluetooth LE", WARN, str(exc)))
        else:
            results.append(
                CheckResult("Bluetooth LE", OK, ", ".join(f"{n} ({a})" for n, a, _ in devices))
                if devices
                else CheckResult("Bluetooth LE", WARN, "kein OBD-Gerät in der Nähe")
            )
    return results


def check_live_read(port: str | None) -> CheckResult:
    connection = OBDConnection(port=port, max_retries=1)
    if not connection.connect():
        return CheckResult("Auto auslesen", FAIL, f"keine Verbindung über {connection.get_port()}")
    try:
        raw: Any = connection.get_connection()
        values = []
        for name, unit in (("RPM", "U/min"), ("CONTROL_MODULE_VOLTAGE", "V")):
            response = raw.query(getattr(obd.commands, name), force=True)
            if response is not None and not response.is_null():
                magnitude = getattr(response.value, "magnitude", response.value)
                values.append(f"{name}={magnitude:g} {unit}")
        protocol = raw.protocol_name()
    finally:
        connection.disconnect()
    if not values:
        return CheckResult(
            "Auto auslesen", WARN, f"verbunden ({protocol}), aber keine Werte - Zündung an?"
        )
    return CheckResult("Auto auslesen", OK, f"{protocol}: " + ", ".join(values))


def run_checks(
    *, api: bool = True, ble: bool = False, live: bool = False, port: str | None = None
) -> list[CheckResult]:
    results = [check_python(), *check_packages()]
    if api:
        results.append(check_api())
    results.extend(check_adapters(probe_ble=ble))
    if live:
        results.append(check_live_read(port))
    return results
