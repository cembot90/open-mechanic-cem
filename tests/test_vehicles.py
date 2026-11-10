from __future__ import annotations

import argparse
import io
import zipfile
from io import StringIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from rich.console import Console

from open_mechanic import backup, scan_cli, tools, vehicles
from open_mechanic.api import create_app
from open_mechanic.api.control import ControlSession
from open_mechanic.local_store import VehicleProfile, load_vehicle_profile, save_vehicle_profile
from open_mechanic.logbook import add_entry, load_logbook

H = {"X-Open-Mechanic": "1"}


def test_single_vehicle_defaults() -> None:
    assert vehicles.list_vehicles() == [
        {"id": "fahrzeug-1", "label": "Mein Fahrzeug", "active": True}
    ]
    save_vehicle_profile(VehicleProfile(2016, "VW", "Passat", 1))
    assert vehicles.list_vehicles()[0]["label"] == "2016 VW Passat"
    assert vehicles.shared_file("usage.json").parent == vehicles.SHARED_DIR
    # a switch to the already active vehicle is a no-op
    assert vehicles.switch_vehicle("fahrzeug-1")["id"] == "fahrzeug-1"


def test_add_switch_and_isolation() -> None:
    save_vehicle_profile(VehicleProfile(2016, "VW", "Passat", 187000))
    add_entry("Ölwechsel Passat", when="2026-01-01")

    new = vehicles.add_vehicle("Familien-Auto")
    assert new == {"id": "familien-auto", "label": "Familien-Auto", "active": True}
    assert load_vehicle_profile() is None and load_logbook() == []  # fresh, empty data
    add_entry("Reifen Familie", when="2026-02-01")
    save_vehicle_profile(VehicleProfile(2020, "Skoda", "Octavia", 50000))

    labels = {v["id"]: (v["label"], v["active"]) for v in vehicles.list_vehicles()}
    assert labels == {
        "familien-auto": ("2020 Skoda Octavia", True),
        "fahrzeug-1": ("2016 VW Passat", False),
    }

    vehicles.switch_vehicle("fahrzeug-1")
    assert [e.text for e in load_logbook()] == ["Ölwechsel Passat"]
    assert vehicles.active_vehicle_id() == "fahrzeug-1"
    vehicles.switch_vehicle("familien-auto")
    assert [e.text for e in load_logbook()] == ["Reifen Familie"]

    assert vehicles.add_vehicle("Familien-Auto")["id"] == "familien-auto-2"
    assert vehicles.add_vehicle("  Zweitwagen ")["label"] == "Zweitwagen"


def test_errors_delete_and_broken_index() -> None:
    for call, message in (
        (lambda: vehicles.add_vehicle("  "), "Namen"),
        (lambda: vehicles.switch_vehicle("gibtsnicht"), "Unbekanntes"),
        (lambda: vehicles.switch_vehicle("_shared"), "Unbekanntes"),
        (lambda: vehicles.delete_vehicle("fahrzeug-1"), "aktive"),
        (lambda: vehicles.delete_vehicle("_shared"), "Unbekanntes"),
    ):
        with pytest.raises(vehicles.VehicleError, match=message):
            call()
    vehicles.shared_file("x.json")
    vehicles.add_vehicle("Zweit")
    vehicles.delete_vehicle("fahrzeug-1")
    assert [v["id"] for v in vehicles.list_vehicles()] == ["zweit"]

    vehicles.INDEX_PATH.write_text("[1]", encoding="utf-8")
    assert vehicles.active_vehicle_id() == "fahrzeug-1"
    vehicles.INDEX_PATH.write_text('{"active": 5, "names": 3}', encoding="utf-8")
    assert vehicles.active_vehicle_id() == "fahrzeug-1"
    vehicles.INDEX_PATH.write_text("{kaputt", encoding="utf-8")
    assert vehicles.active_vehicle_id() == "fahrzeug-1"


def test_stash_conflict_and_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    (vehicles.VEHICLES_DIR / "fahrzeug-1").mkdir(parents=True)
    with pytest.raises(vehicles.VehicleError, match="existiert bereits"):
        vehicles.add_vehicle("X")
    (vehicles.VEHICLES_DIR / "fahrzeug-1").rmdir()

    add_entry("Daten", when="2026-01-01")
    vehicles.add_vehicle("Zweit")
    vehicles.switch_vehicle("fahrzeug-1")  # now fahrzeug-1 active, zweit stashed
    real_rename = Path.rename
    calls = {"n": 0}

    def flaky(self: Path, target: Path) -> Path:
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("gesperrt")
        return real_rename(self, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", flaky)
        with pytest.raises(vehicles.VehicleError, match="gesperrt"):
            vehicles.switch_vehicle("zweit")
    assert [e.text for e in load_logbook()] == ["Daten"]  # first rename rolled back
    assert vehicles.active_vehicle_id() == "fahrzeug-1"


def test_label_fallbacks(tmp_path: Path) -> None:
    (vehicles.VEHICLES_DIR / "x").mkdir(parents=True)
    assert vehicles._label_from_dir(vehicles.VEHICLES_DIR / "x", "Fallback") == "Fallback"
    (vehicles.VEHICLES_DIR / "x" / "vehicle_profile.json").write_text("[1]", encoding="utf-8")
    assert vehicles._label_from_dir(vehicles.VEHICLES_DIR / "x", "Fallback") == "Fallback"
    (vehicles.VEHICLES_DIR / "x" / "vehicle_profile.json").write_text("{}", encoding="utf-8")
    assert vehicles._label_from_dir(vehicles.VEHICLES_DIR / "x", "Fallback") == "Fallback"
    assert vehicles._slug("§$%") == "fahrzeug"


def test_backup_covers_all_vehicles(tmp_path: Path) -> None:
    add_entry("Passat-Eintrag", when="2026-01-01")
    vehicles.add_vehicle("Zweit")
    vehicles.shared_file("usage.json").write_text("[]", encoding="utf-8")
    names = zipfile.ZipFile(io.BytesIO(backup.backup_bytes())).namelist()
    assert (
        "local_vehicles/fahrzeug-1/logbook.json" in names
        and "local_vehicles/_shared/usage.json" in names
    )
    path = backup.create_backup(tmp_path / "b.zip")
    (vehicles.VEHICLES_DIR / "fahrzeug-1" / "logbook.json").unlink()
    assert backup.restore_backup(path) >= 2
    assert (vehicles.VEHICLES_DIR / "fahrzeug-1" / "logbook.json").exists()


def test_cockpit_vehicle_api() -> None:
    client = TestClient(create_app(control=ControlSession(runner=lambda job: job())))
    post = lambda p, b: client.post(f"/api/control/vehicles/{p}", json=b, headers=H)  # noqa: E731
    assert client.get("/api/control/vehicles").json()[0]["id"] == "fahrzeug-1"
    assert client.get("/api/control/status").json()["vehicle_id"] == "fahrzeug-1"
    added = post("add", {"name": "Familien-Auto"}).json()
    assert [v["id"] for v in added if v["active"]] == ["familien-auto"]
    assert client.get("/api/control/status").json()["vehicle_id"] == "familien-auto"
    assert [v["id"] for v in post("switch", {"id": "fahrzeug-1"}).json() if v["active"]] == [
        "fahrzeug-1"
    ]
    assert post("switch", {"id": "nix"}).status_code == 422
    assert post("add", {"name": ""}).status_code == 422
    assert [v["id"] for v in post("delete", {"id": "familien-auto"}).json()] == ["fahrzeug-1"]


def test_vehicle_change_blocked_while_busy() -> None:
    session = ControlSession(runner=lambda job: job())
    client = TestClient(create_app(control=session))
    client.post("/api/control/connect", json={"port": "sim://healthy"}, headers=H)
    client.post("/api/control/scan/start", json={}, headers=H)
    response = client.post("/api/control/vehicles/add", json={"name": "X"}, headers=H)
    assert response.status_code == 409 and "Scan" in response.json()["detail"]
    client.post("/api/control/scan/phase", json={"phase": "idle", "duration": 1}, headers=H)
    client.post("/api/control/scan/finish", headers=H)
    client.post("/api/control/drive/start", json={}, headers=H)
    assert (
        client.post("/api/control/vehicles/add", json={"name": "X"}, headers=H).status_code == 409
    )


def test_vehicles_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(action: str, name: str | None = None) -> tuple[int, str]:
        buffer = StringIO()
        code = scan_cli.run_vehicles(
            argparse.Namespace(action=action, name=name), Console(file=buffer, width=200)
        )
        return code, buffer.getvalue()

    assert run("list")[0] == 0
    code, out = run("add", "Zweitwagen")
    assert code == 0 and "zweitwagen" in out and "aktiv" in out
    assert run("add")[0] == 1 and run("use")[0] == 1 and run("delete")[0] == 1
    code, out = run("use", "fahrzeug-1")
    assert code == 0 and "Aktives Fahrzeug" in out
    assert run("use", "nix")[0] == 1
    assert run("delete", "zweitwagen")[0] == 0

    monkeypatch.setattr(tools, "ensure_local_dirs", lambda: None)
    monkeypatch.setattr(tools, "run_vehicles", lambda args, console: 61)
    assert tools.main(["vehicles"]) == 61
