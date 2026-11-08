from __future__ import annotations

import argparse
import logging
from collections.abc import Iterator
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import pytest
from rich.console import Console

from open_mechanic import doctor, scan_cli, tools
from tests.elm327_tcp_fake import FakeELM327Server


@pytest.fixture(autouse=True)
def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OBD_PORT", raising=False)
    logging.getLogger("obd").setLevel(logging.CRITICAL)
    yield


def _console() -> tuple[Console, StringIO]:
    buffer = StringIO()
    return Console(file=buffer, width=200), buffer


def test_check_python_and_packages() -> None:
    assert doctor.check_python((3, 12)).status == doctor.OK
    assert doctor.check_python((3, 10)).status == doctor.FAIL

    def importer(name: str) -> Any:
        if name in {"bleak", "anthropic"}:
            raise ImportError(name)
        return SimpleNamespace(__version__="1.0")

    results = {r.name: r for r in doctor.check_packages(importer)}
    assert results["Paket obd"].status == doctor.OK
    assert results["Paket anthropic"].status == doctor.FAIL
    assert (
        results["Paket bleak"].status == doctor.WARN and ".[ble]" in results["Paket bleak"].detail
    )


class _Client:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.kwargs: dict[str, Any] = {}
        self.messages = self

    def count_tokens(self, **kwargs: Any) -> Any:
        self.kwargs = kwargs
        if self.error is not None:
            raise self.error
        return SimpleNamespace(input_tokens=1234)


def _status_error(cls: type[anthropic.APIStatusError], code: int) -> anthropic.APIStatusError:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages/count_tokens")
    return cls("boom", response=httpx2.Response(code, request=request), body=None)


def test_check_api(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert "fehlt" in doctor.check_api().detail

    client = _Client()
    result = doctor.check_api(client)
    assert result.status == doctor.OK and "1234 Tokens" in result.detail
    assert client.kwargs["output_config"]["format"]["schema"] is doctor.DIAGNOSIS_SCHEMA

    request = httpx2.Request("POST", "https://api.anthropic.com")
    cases = [
        (_status_error(anthropic.AuthenticationError, 401), "ungültig"),
        (anthropic.APIConnectionError(request=request), "Internet"),
        (_status_error(anthropic.BadRequestError, 400), "Fehler 400"),
        (anthropic.AnthropicError("kaputt"), "kaputt"),
    ]
    for error, text in cases:
        result = doctor.check_api(_Client(error))
        assert result.status == doctor.FAIL and text in result.detail

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setattr(doctor.anthropic, "Anthropic", lambda: _Client())
    assert doctor.check_api().status == doctor.OK


def test_check_adapters(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "scan_ports", lambda: ["/dev/cu.usbserial-A"])
    monkeypatch.setattr(doctor, "probe_wifi_adapters", lambda: [])
    results = doctor.check_adapters()
    assert [r.status for r in results] == [doctor.OK, doctor.WARN]

    monkeypatch.setattr(doctor, "scan_ports", lambda: [])
    monkeypatch.setattr(doctor, "probe_wifi_adapters", lambda: ["socket://192.168.0.10:35000"])
    from open_mechanic import ble

    monkeypatch.setattr(
        ble, "discover_devices", lambda timeout: [("OBDLink CX", "AA", True), ("Uhr", "BB", False)]
    )
    results = doctor.check_adapters(probe_ble=True)
    assert [r.status for r in results] == [doctor.WARN, doctor.OK, doctor.OK]
    assert "OBDLink CX (AA)" in results[2].detail and "Uhr" not in results[2].detail

    monkeypatch.setattr(ble, "discover_devices", lambda timeout: [])
    assert doctor.check_adapters(probe_ble=True)[2].status == doctor.WARN

    def fail(timeout: float) -> Any:
        raise ble.BLEError("kein bleak")

    monkeypatch.setattr(ble, "discover_devices", fail)
    assert "kein bleak" in doctor.check_adapters(probe_ble=True)[2].detail


def test_check_live_read() -> None:
    with FakeELM327Server() as server:
        result = doctor.check_live_read(f"127.0.0.1:{server.port}")
    assert result.status == doctor.OK and "RPM=2500" in result.detail and "15765-4" in result.detail
    assert doctor.check_live_read("127.0.0.1:1").status == doctor.FAIL


def test_check_live_read_without_values(monkeypatch: pytest.MonkeyPatch) -> None:
    from open_mechanic.simulator import SimResponse, SimulatedOBD

    monkeypatch.setattr(SimulatedOBD, "query", lambda self, cmd, force=False: SimResponse(None))
    result = doctor.check_live_read("sim://healthy")
    assert result.status == doctor.WARN and "Zündung" in result.detail


def test_run_check_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        doctor, "check_api", lambda: doctor.CheckResult("Claude API", doctor.OK, "fein")
    )
    monkeypatch.setattr(
        doctor,
        "check_adapters",
        lambda probe_ble=False: [doctor.CheckResult("WLAN", doctor.WARN, "nix")],
    )
    console, buffer = _console()
    args = argparse.Namespace(no_api=False, ble=False, live=True, port="sim://healthy")
    assert scan_cli.run_check(args, console) == 0
    out = buffer.getvalue()
    assert "Selbsttest" in out and "✓ ok" in out and "! Hinweis" in out and "Simulator" in out

    console, buffer = _console()
    args = argparse.Namespace(no_api=True, ble=False, live=True, port="127.0.0.1:1")
    assert scan_cli.run_check(args, console) == 1
    assert "Claude API" not in buffer.getvalue()


def _pid_args(**overrides: Any) -> argparse.Namespace:
    values: dict[str, Any] = {
        "port": "sim://dpf",
        "protocol": None,
        "baudrate": 115200,
        "timeout": 5.0,
        "pid": "F40C",
        "mode": "22",
        "header": "7E0",
        "formula": "(A*256+B)/100",
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def test_pid_test_over_real_protocol() -> None:
    console, buffer = _console()
    with FakeELM327Server() as server:
        assert scan_cli.run_pid_test(_pid_args(port=f"127.0.0.1:{server.port}"), console) == 0
        assert (
            scan_cli.run_pid_test(
                _pid_args(port=f"127.0.0.1:{server.port}", formula="A/(B-52)"), console
            )
            == 1
        )
    out = buffer.getvalue()
    assert "12 34" in out and "A=18" in out and "B=52" in out
    assert "(A*256+B)/100 = 46.6" in out
    assert "nicht auswertbar" in out


def test_pid_test_errors() -> None:
    console, buffer = _console()
    assert scan_cli.run_pid_test(_pid_args(pid="XYZ"), console) == 2
    assert scan_cli.run_pid_test(_pid_args(pid="F40"), console) == 2
    assert scan_cli.run_pid_test(_pid_args(formula="import os"), console) == 2
    assert scan_cli.run_pid_test(_pid_args(formula=None), console) == 1  # simulator has no Mode 22
    assert scan_cli.run_pid_test(_pid_args(port="127.0.0.1:1", formula=None), console) == 1
    out = buffer.getvalue()
    assert "Hex" in out and "Keine Antwort" in out and "Keine Verbindung" in out


def test_tools_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tools, "ensure_local_dirs", lambda: None)
    monkeypatch.setattr(tools, "run_check", lambda args, console: 11)
    monkeypatch.setattr(tools, "run_pid_test", lambda args, console: 12)
    assert tools.main(["check"]) == 11
    assert tools.main(["pid-test", "--pid", "F40C"]) == 12


class _CoolantConn:
    def __init__(self, temps: list[float | None | Exception]) -> None:
        self.temps = temps

    def query(self, cmd: Any, force: bool = False) -> Any:
        value = self.temps.pop(0) if len(self.temps) > 1 else self.temps[0]
        if isinstance(value, Exception):
            raise value
        if value is None:
            return None
        return SimpleNamespace(value=SimpleNamespace(magnitude=value), is_null=lambda: False)


def test_wait_for_warmup() -> None:
    console, _ = _console()
    ticks = iter(range(1000))
    result = scan_cli.wait_for_warmup(
        _CoolantConn([40.0, 60.0, 80.0]), console, clock=lambda: next(ticks), sleep=lambda s: None
    )
    assert result == 80.0
    # gives up after max_wait
    ticks = iter(range(0, 10000, 100))
    assert (
        scan_cli.wait_for_warmup(
            _CoolantConn([40.0]),
            console,
            max_wait=250,
            clock=lambda: next(ticks),
            sleep=lambda s: None,
        )
        == 40.0
    )
    assert scan_cli.wait_for_warmup(_CoolantConn([RuntimeError("x")]), console) is None
    assert scan_cli._coolant(_CoolantConn([None])) is None
    text_conn = SimpleNamespace(
        query=lambda cmd, force=False: SimpleNamespace(value="kalt", is_null=lambda: False)
    )
    assert scan_cli._coolant(text_conn) is None

    def interrupt(seconds: float) -> None:
        raise KeyboardInterrupt

    console, buffer = _console()
    assert scan_cli.wait_for_warmup(_CoolantConn([40.0]), console, sleep=interrupt) == 40.0
    assert "abgebrochen" in buffer.getvalue()


def test_scan_offers_warmup_for_cold_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    from open_mechanic.simulator import SimulatedOBD

    original = SimulatedOBD._build_handlers

    def cold(self: SimulatedOBD) -> Any:
        handlers = original(self)
        from obd.UnitsAndScaling import Unit

        handlers["COOLANT_TEMP"] = lambda: Unit.Quantity(35.0, Unit.celsius)
        return handlers

    monkeypatch.setattr(SimulatedOBD, "_build_handlers", cold)
    waited: list[bool] = []
    monkeypatch.setattr(scan_cli, "wait_for_warmup", lambda raw, console: waited.append(True))
    answers = iter(["w", "s"])
    monkeypatch.setattr(scan_cli.Prompt, "ask", lambda *a, **k: next(answers))
    console, buffer = _console()
    args = argparse.Namespace(
        port="sim://healthy",
        protocol=None,
        baudrate=115200,
        timeout=1.0,
        phases="idle",
        duration=0.0,
        drive_duration=0.0,
        notes=None,
        no_ai=True,
        yes=False,
        warmup=False,
    )
    assert scan_cli.run_scan(args, console, None) == 0
    assert waited == [True]
    assert "noch kalt (35 °C)" in buffer.getvalue()

    # --warmup waits without asking; --yes alone never waits
    waited.clear()
    monkeypatch.setattr(scan_cli.Prompt, "ask", lambda *a, **k: "")
    args.warmup = True
    assert scan_cli.run_scan(args, console, None) == 0
    assert waited == [True]
    waited.clear()
    args.warmup, args.yes = False, True
    assert scan_cli.run_scan(args, console, None) == 0
    assert waited == []
