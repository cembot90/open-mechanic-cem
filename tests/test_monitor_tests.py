from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from open_mechanic import monitor_tests as mt
from open_mechanic.ai.scan_diagnose import format_scan_for_prompt
from open_mechanic.fullscan import ScanReport
from open_mechanic.report_html import render_report
from open_mechanic.settings import Settings
from open_mechanic.simulator import SimulatedOBD


def _cmd(name: str, mode: int = 6, pid: int = 1) -> SimpleNamespace:
    return SimpleNamespace(name=name, desc=f"{name} desc", mode=mode, pid=pid)


def _test(
    value: Any, low: Any = 0.0, high: Any = 10.0, name: str = "X", tid: int = 1
) -> SimpleNamespace:
    return SimpleNamespace(
        tid=tid,
        name=name,
        desc="Desc",
        value=value,
        min=low,
        max=high,
        passed=low <= value <= high if isinstance(value, float) else False,
    )


class _Conn:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.supported_commands = [
            _cmd("MIDS_A", pid=0),
            _cmd("NOT_MODE6", mode=1),
            *(_cmd(name, pid=i + 1) for i, name in enumerate(responses)),
        ]

    def query(self, cmd: Any) -> Any:
        response = self.responses[cmd.name]
        if isinstance(response, Exception):
            raise response
        return response


def test_margin_percent() -> None:
    assert mt.margin_percent(5.0, 0.0, 10.0) == 50.0
    assert mt.margin_percent(9.5, 0.0, 10.0) == 5.0
    assert mt.margin_percent(1.0, 2.0, 2.0) is None


def test_read_monitor_tests_handles_all_response_kinds() -> None:
    conn = _Conn(
        {
            "BOOM": RuntimeError("bus error"),
            "NONE": None,
            "NULL": SimpleNamespace(is_null=lambda: True, value=None),
            "TEXT": SimpleNamespace(
                is_null=lambda: False, value=SimpleNamespace(tests=[_test("x")])
            ),
            "GOOD": SimpleNamespace(
                is_null=lambda: False,
                value=SimpleNamespace(tests=[_test(9.5), _test(11.0, name="Unknown", tid=0x85)]),
            ),
        }
    )
    rows = mt.read_monitor_tests(conn)
    assert [(r["test"], r["passed"], r["margin_percent"]) for r in rows] == [
        ("X", True, 5.0),
        ("TID_85", False, -10.0),
    ]
    assert rows[0]["test_desc"] == "Desc"
    assert mt.is_near_limit(rows[0]) is True
    assert mt.is_near_limit(rows[1]) is False


def test_format_for_prompt() -> None:
    assert "keine" in mt.format_monitor_tests_for_prompt([])
    rows = [
        {
            "monitor": "M1",
            "test": "T",
            "value": 9.5,
            "min": 0.0,
            "max": 10.0,
            "unit": "mV",
            "passed": True,
            "margin_percent": 5.0,
        },
        {
            "monitor": "M2",
            "test": "T",
            "value": 11.0,
            "min": 0.0,
            "max": 10.0,
            "unit": None,
            "passed": False,
            "margin_percent": -10.0,
        },
        {
            "monitor": "M3",
            "test": "T",
            "value": 5.0,
            "min": 0.0,
            "max": 10.0,
            "unit": None,
            "passed": True,
            "margin_percent": 50.0,
        },
    ]
    text = mt.format_monitor_tests_for_prompt(rows)
    assert "3 Tests, 1 nicht bestanden, 1 knapp" in text
    assert "[NICHT BESTANDEN] M2 / T: 11" in text
    assert "[knapp] M1 / T: 9.5 mV" in text
    assert "M3" not in text

    report = ScanReport(
        created_at="2026-11-08T10:00:00", vehicle=None, port="p", protocol="x", monitor_tests=rows
    )
    assert "Mode-06-Prüfergebnisse" in format_scan_for_prompt(report, Settings())
    html = render_report(report)
    assert "Mode-06-Prüfergebnisse" in html and "NICHT bestanden" in html and "bestanden" in html


def test_simulator_monitor_tests() -> None:
    dpf = mt.read_monitor_tests(SimulatedOBD("dpf"))
    assert {r["monitor"] for r in dpf} == {"MONITOR_CATALYST_B1", "MONITOR_PM_FILTER_B1"}
    assert any(mt.is_near_limit(r) for r in dpf)
    lean = mt.read_monitor_tests(SimulatedOBD("lean"))
    assert {r["monitor"] for r in lean} == {"MONITOR_CATALYST_B1"}
