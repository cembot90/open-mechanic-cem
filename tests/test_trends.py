from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from open_mechanic import trends
from open_mechanic.api import create_app
from open_mechanic.fullscan import SCANS_DIR, PhaseResult, ScanReport, save_scan
from open_mechanic.report_html import render_report

PASSAT = {"year": 2016, "make": "VW", "model": "Passat"}


def _report(
    created_at: str, delta: float, trim: float = 1.0, vehicle: dict[str, Any] = PASSAT
) -> ScanReport:
    return ScanReport(
        created_at=created_at,
        vehicle=vehicle,
        port="sim://dpf",
        protocol="sim",
        phases=[
            PhaseResult(
                "revved",
                "Erhöhte Drehzahl im Stand",
                created_at,
                1.0,
                1,
                {"DPF_BANK1_DELTA": {"unit": "kPa", "avg": delta}},
                [],
                [],
            ),
            PhaseResult(
                "idle",
                "Leerlauf",
                created_at,
                1.0,
                1,
                {"LONG_FUEL_TRIM_1": {"unit": "%", "avg": trim}, "FUEL_TYPE": {"avg": None}},
                [],
                [],
            ),
        ],
    )


def test_collect_series_and_history() -> None:
    old = _report("2026-09-01T10:00:00", 4.0, trim=2.0)
    mid = _report("2026-10-01T10:00:00", 6.0, trim=1.5)
    new = _report("2026-11-01T10:00:00", 9.0, trim=1.0)
    other = _report(
        "2026-10-15T10:00:00", 50.0, vehicle={"year": 2010, "make": "BMW", "model": "3"}
    )
    future = _report("2027-01-01T10:00:00", 99.0)

    history = trends.vehicle_history(new, [old, mid, other, future])
    assert [r.created_at[:10] for r in history] == ["2026-09-01", "2026-10-01", "2026-11-01"]
    assert trends.vehicle_history(new, [old, new]) == [old, new]  # current not duplicated

    series = trends.collect_series(history, "DPF_BANK1_DELTA", "revved")
    assert series is not None and series.unit == "kPa"
    assert series.points == [("2026-09-01", 4.0), ("2026-10-01", 6.0), ("2026-11-01", 9.0)]
    assert trends.collect_series([new], "DPF_BANK1_DELTA", "revved") is None
    assert trends.collect_series(history, "FUEL_TYPE", "idle") is None

    found = {s.channel for s in trends.trend_series(history)}
    assert found == {"DPF_BANK1_DELTA", "LONG_FUEL_TRIM_1"}


def test_render_svg_and_html() -> None:
    flat = trends.Series(
        "CONTROL_MODULE_VOLTAGE", "idle", "V", [("2026-09-01", 14.0), ("2026-10-01", 14.0)]
    )
    svg = trends.render_svg(flat)
    assert (
        svg.startswith("<svg")
        and "<title>2026-10-01: 14 V</title>" in svg
        and 'class="line"' in svg
    )

    trim = trends.Series("LONG_FUEL_TRIM_1", "idle", "%", [("a", 1.2), ("b", 1.4)])
    assert ">6.3</text>" in trends.render_svg(trim) and ">-3.7</text>" in trends.render_svg(trim)

    big = trends.Series("ODOMETER", "idle", None, [("a", 180000.0), ("b", 187432.0)])
    assert "187.432" in trends.render_svg(big)

    falling = trends.Series(
        "LONG_FUEL_TRIM_1", "idle", "%", [("2026-09-01", 2.0), ("2026-11-01", 1.0)]
    )
    html = trends.render_trends_html(
        [falling, trends.Series("X", "custom", None, [("a", 1.0), ("b", 2.0)])]
    )
    assert "Verlauf über alle Scans" in html
    assert "(−1 seit 2026-09-01)" in html and "(+1 seit a)" in html
    assert "Leerlauf · 2 Scans" in html and "custom · 2 Scans" in html
    assert trends.render_trends_html([]) == ""


def test_report_and_web_show_trends() -> None:
    reports = [_report("2026-09-01T10:00:00", 4.0), _report("2026-11-01T10:00:00", 9.0)]
    for index, report in enumerate(reports):
        report.path = SCANS_DIR / f"scan-{index}.json"
        save_scan(report)
    (SCANS_DIR / "scan-broken.json").write_text("{", encoding="utf-8")
    assert len(trends.load_all_scans()) == 2

    html = render_report(reports[1], trends.load_all_scans())
    assert "Verlauf über alle Scans" in html and ".trend-svg" in html
    assert "Verlauf über alle Scans" not in render_report(reports[1])

    client = TestClient(create_app())
    assert "Verlauf über alle Scans" in client.get("/scans").text
    assert "Verlauf über alle Scans" in client.get("/scans/scan-1.json").text


def test_long_term_history_reaches_the_prompt() -> None:
    from open_mechanic import scan_cli

    assert trends.format_series_for_prompt([]) is None
    series = trends.Series(
        "DPF_BANK1_DELTA",
        "revved",
        "kPa",
        [("2026-08-10", 9.8), ("2026-09-21", 14.6), ("2026-11-08", 21.3)],
    )
    text = trends.format_series_for_prompt([series], max_points=2)
    assert text is not None
    assert "DPF_BANK1_DELTA [revved]: 14.6 → 21.3 kPa (2026-09-21 … 2026-11-08, 3 Scans)" in text

    for index, (day, delta) in enumerate((("2026-08-10", 9.8), ("2026-09-21", 14.6))):
        report = _report(f"{day}T10:00:00", delta)
        report.path = SCANS_DIR / f"scan-{index}.json"
        save_scan(report)
    trend = scan_cli.trend_for(_report("2026-11-08T10:00:00", 21.3))
    assert trend is not None
    assert "Veränderung gegenüber vorherigem Scan" in trend
    assert "Langzeit-Verlauf" in trend and "9.8 → 14.6 → 21.3 kPa" in trend


def test_trend_without_long_term_series() -> None:
    from open_mechanic import scan_cli

    plain = ScanReport(created_at="2026-09-01T10:00:00", vehicle=PASSAT, port="p", protocol="x")
    save_scan(plain)
    trend = scan_cli.trend_for(
        ScanReport(created_at="2026-11-01T10:00:00", vehicle=PASSAT, port="p", protocol="x")
    )
    assert trend is not None and "Langzeit-Verlauf" not in trend
