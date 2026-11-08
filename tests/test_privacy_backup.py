from __future__ import annotations

import argparse
import io
import zipfile
from io import StringIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from rich.console import Console

from open_mechanic import backup, scan_cli, tools
from open_mechanic.ai.prompts import format_diagnostic_prompt
from open_mechanic.ai.scan_diagnose import format_scan_for_prompt
from open_mechanic.api import create_app
from open_mechanic.db.models import VehicleProfile as DBProfile
from open_mechanic.fullscan import ScanReport
from open_mechanic.logbook import add_entry
from open_mechanic.settings import Settings, load_settings, mask_vin

VIN = "WVWZZZ3CZGE123456"


def test_mask_vin() -> None:
    assert mask_vin(VIN) == "WVWZZZ3CZGE******"
    assert mask_vin("ABC123") == "ABC***"
    assert mask_vin(None) is None and mask_vin("") == ""


def test_setting_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OM_SEND_FULL_VIN", raising=False)
    assert load_settings().send_full_vin is False
    monkeypatch.setenv("OM_SEND_FULL_VIN", "true")
    assert load_settings().send_full_vin is True


def test_prompts_mask_vin_unless_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    report = ScanReport(
        created_at="2026-11-08T10:00:00", vehicle=None, port="p", protocol="x", vin=VIN
    )
    assert "VIN: WVWZZZ3CZGE******" in format_scan_for_prompt(report, Settings())
    assert f"VIN: {VIN}" in format_scan_for_prompt(report, Settings(send_full_vin=True))

    vehicle = DBProfile(year=2016, make="VW", model="Passat", mileage=1, vin=VIN)
    monkeypatch.delenv("OM_SEND_FULL_VIN", raising=False)
    assert "VIN: WVWZZZ3CZGE******" in format_diagnostic_prompt(vehicle, [], {})
    monkeypatch.setenv("OM_SEND_FULL_VIN", "1")
    assert f"VIN: {VIN}" in format_diagnostic_prompt(vehicle, [], {})


def test_backup_roundtrip(tmp_path: Path) -> None:
    add_entry("Ölwechsel", km=1000, when="2026-01-01")
    Path(".env").write_text("ANTHROPIC_API_KEY=geheim", encoding="utf-8")
    path = backup.create_backup(tmp_path / "b.zip")
    names = zipfile.ZipFile(path).namelist()
    assert "local_data/logbook.json" in names and backup.MANIFEST in names
    assert not any(".env" in name for name in names)

    backup.LOCAL_DATA_DIR.joinpath("logbook.json").unlink()
    assert backup.restore_backup(path) == 1
    assert "Ölwechsel" in backup.LOCAL_DATA_DIR.joinpath("logbook.json").read_text(encoding="utf-8")
    assert backup.create_backup().name.startswith("open-mechanic-backup-")


def _zip(tmp_path: Path, files: dict[str, str], manifest: bool = True) -> Path:
    _zip.counter = getattr(_zip, "counter", 0) + 1  # type: ignore[attr-defined]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        if manifest:
            archive.writestr(backup.MANIFEST, "{}")
        for name, content in files.items():
            archive.writestr(name, content)
        archive.writestr("local_data/sub/", "")  # directory entry is skipped
    path = tmp_path / f"x{_zip.counter}.zip"  # type: ignore[attr-defined]
    path.write_bytes(buffer.getvalue())
    return path


def test_restore_rejects_bad_archives(tmp_path: Path) -> None:
    bad = tmp_path / "bad.zip"
    bad.write_text("kein zip", encoding="utf-8")
    for path, message in (
        (bad, "keine gültige"),
        (_zip(tmp_path, {"local_data/a.json": "{}"}, manifest=False), "kein open-mechanic"),
        (_zip(tmp_path, {"local_data/../../evil.txt": "x"}), "Unsicherer"),
        (_zip(tmp_path, {"/etc/passwd": "x"}), "Unsicherer"),
        (_zip(tmp_path, {"other/a.json": "x"}), "Unsicherer"),
        (_zip(tmp_path, {"local_data\\..\\evil": "x"}), "Unsicherer"),
    ):
        with pytest.raises(backup.BackupError, match=message):
            backup.restore_backup(path)
    assert not (tmp_path.parent / "evil.txt").exists()


def test_backup_cli_and_cockpit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    add_entry("Luftfilter", when="2026-02-01")
    buffer = StringIO()
    console = Console(file=buffer, width=200)
    assert scan_cli.run_backup(argparse.Namespace(out=tmp_path / "c.zip"), console) == 0
    assert scan_cli.run_restore(argparse.Namespace(file=tmp_path / "c.zip"), console) == 0
    bad = tmp_path / "bad.zip"
    bad.write_text("x", encoding="utf-8")
    assert scan_cli.run_restore(argparse.Namespace(file=bad), console) == 1
    out = buffer.getvalue()
    assert "Backup gespeichert" in out and "1 Dateien wiederhergestellt" in out

    response = TestClient(create_app()).get("/api/control/backup")
    assert response.headers["content-type"] == "application/zip"
    assert "local_data/logbook.json" in zipfile.ZipFile(io.BytesIO(response.content)).namelist()
    assert TestClient(create_app()).get("/api/control/status").json()["send_full_vin"] is False

    monkeypatch.setattr(tools, "ensure_local_dirs", lambda: None)
    monkeypatch.setattr(tools, "run_backup", lambda args, console: 21)
    monkeypatch.setattr(tools, "run_restore", lambda args, console: 22)
    assert tools.main(["backup"]) == 21
    assert tools.main(["restore", "x.zip"]) == 22
