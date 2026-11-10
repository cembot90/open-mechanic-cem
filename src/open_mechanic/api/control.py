"""Control endpoints for the web cockpit: connect, live gauges, guided scan, diagnosis.

One :class:`ControlSession` owns the adapter connection. python-obd is not
thread-safe, so every bus access goes through ``session.lock``; long jobs
(connecting, a scan phase, the AI diagnosis) run in a background thread and
report progress through ``session.job``, which the browser polls.
"""

from __future__ import annotations

import contextlib
import os
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from open_mechanic import autolog
from open_mechanic.connection import OBDConnection, probe_wifi_adapters, scan_ports
from open_mechanic.dtc import DTCReader
from open_mechanic.dtc_history import record_codes, summarize
from open_mechanic.dtc_texts import german_text, load_dtc_texts
from open_mechanic.fullscan import PHASES, ScanReport, run_phase, save_scan
from open_mechanic.local_store import (
    VehicleProfile,
    load_vehicle_profile,
    save_vehicle_profile,
)
from open_mechanic.logbook import add_entry, load_logbook
from open_mechanic.notify import check_reminders, notify_regen_aborted
from open_mechanic.pid_packs import load_packs
from open_mechanic.sensors import SensorDef, discover_sensors, label_for, read_all
from open_mechanic.settings import load_settings
from open_mechanic.vehicles import active_vehicle_id

REMINDER_EVERY_S = 3600.0
GAUGE_SENSORS: tuple[str, ...] = (
    "RPM",
    "SPEED",
    "COOLANT_TEMP",
    "CONTROL_MODULE_VOLTAGE",
    "ENGINE_LOAD",
    "BOOST_PRESSURE",
    "DPF_BANK1",
)
# flattened channel names shown on the cockpit gauges
LIVE_CHANNELS: frozenset[str] = frozenset(
    {
        "RPM",
        "SPEED",
        "COOLANT_TEMP",
        "CONTROL_MODULE_VOLTAGE",
        "ENGINE_LOAD",
        "BOOST_PRESSURE_ACTUAL_A",
        "BOOST_PRESSURE_COMMANDED_A",
        "DPF_BANK1_DELTA",
    }
)
Runner = Callable[[Callable[[], None]], None]


def _gauge_payload(readings: dict[str, Any]) -> dict[str, Any]:
    return {
        name: {"value": r.value, "unit": r.unit, "label": label_for(name)}
        for name, r in readings.items()
        if name in LIVE_CHANNELS
    }


def _thread_runner(job: Callable[[], None]) -> None:
    threading.Thread(target=job, daemon=True).start()


class _StopPhase(KeyboardInterrupt):
    """Raised from the sweep callback to end a phase early (run_phase keeps the data)."""


def _month_usd() -> float:
    from open_mechanic.usage import month_total

    return month_total()


def _maintenance_due() -> int:
    from open_mechanic.maintenance import maintenance_overview

    return sum(
        1 for item in maintenance_overview()["items"] if item["state"] in {"overdue", "soon"}
    )


class ControlSession:
    def __init__(
        self,
        runner: Runner | None = None,
        engine_factory: Callable[[], Any] | None = None,
        loop_runner: Runner | None = None,
        drive_interval: float = 2.0,
        chat_factory: Callable[[], Any] | None = None,
        search_factory: Callable[[], Any] | None = None,
    ):
        self.lock = threading.RLock()
        self.runner = runner or _thread_runner
        self.engine_factory = engine_factory
        self.connection: OBDConnection | None = None
        self.sensors: list[SensorDef] = []
        self.state = "disconnected"
        self.message = ""
        self.scan: ScanReport | None = None
        self.last_scan_file: str | None = None
        self.stop_requested = False
        self.skipped: list[str] = []
        self.battery: dict[str, dict[str, Any]] = {}
        self.chat_factory = chat_factory
        self.search_factory = search_factory
        self.search: dict[str, Any] = {}
        self.lan_url: str | None = None
        self.loop_runner = loop_runner or _thread_runner
        self.drive_interval = drive_interval
        self.drive: dict[str, Any] | None = None
        self.last_trip: dict[str, Any] | None = None
        self._forecast_cache: tuple[Any, dict[str, Any]] | None = None
        self.auto_last_try = -1e9
        self.auto_misses = 0
        self.bg_running = False
        self.job: dict[str, Any] = {"kind": None, "running": False}

    # --- helpers ------------------------------------------------------------------------
    def _raw(self) -> Any:
        if self.connection is None or self.state != "connected":
            raise HTTPException(status_code=409, detail="Nicht verbunden")
        return self.connection.get_connection()

    def _ensure_idle(self) -> None:
        if self.drive is not None:
            raise HTTPException(status_code=409, detail="Fahrt-Logger läuft - erst stoppen")
        if self.job.get("running"):
            raise HTTPException(status_code=409, detail="Es läuft bereits ein Vorgang")

    def _start(self, kind: str, work: Callable[[], None], **extra: Any) -> None:
        self._ensure_idle()
        self.job = {"kind": kind, "running": True, "error": None, "started": time.time(), **extra}

        def wrapped() -> None:
            try:
                work()
            except Exception as exc:
                self.job["error"] = str(exc)
            finally:
                self.job["running"] = False

        self.runner(wrapped)

    # --- connection ---------------------------------------------------------------------
    def connect(self, port: str | None) -> None:
        def work() -> None:
            self.state, self.message = "connecting", "Verbinde mit dem Adapter..."
            connection = OBDConnection(port=port or None, max_retries=1)
            with self.lock:
                if not connection.connect():
                    self.state = "error"
                    self.message = (
                        f"Keine Verbindung über {connection.get_port()} - Zündung an? "
                        "Adapter bzw. WLAN verbunden?"
                    )
                    return
                self.connection = connection
                autolog.save_settings(port=connection.get_port())
                self.message = "Suche alle unterstützten Sensoren..."
                self.sensors = discover_sensors(connection.get_connection(), load_packs())
            self.state = "connected"
            self.message = f"{len(self.sensors)} Sensoren gefunden"

        self._start("connect", work)

    def drop_connection(self, message: str) -> None:
        """The adapter vanished: forget the connection without raising."""
        with self.lock:
            if self.connection is not None:
                with contextlib.suppress(Exception):  # the link is gone anyway
                    self.connection.disconnect()
            self.connection, self.sensors, self.scan = None, [], None
            self.state, self.message = "disconnected", message

    def start_background(self, interval: float = 3.0) -> None:
        """Background checks (auto logger). Started by ``open-mechanic serve`` only."""
        if self.bg_running:
            return
        self.bg_running = True

        def loop() -> None:
            last_reminders = -1e9
            while self.bg_running:
                now = time.time()
                try:
                    autolog.tick(self, now)
                    if now - last_reminders >= REMINDER_EVERY_S:
                        last_reminders = now
                        check_reminders()
                except Exception as exc:  # never let the watcher thread die
                    self.message = f"Automatik: {exc}"
                time.sleep(interval)

        self.loop_runner(loop)

    def stop_background(self) -> None:
        self.bg_running = False

    def disconnect(self) -> None:
        if self.drive is not None:
            self.stop_drive()
        self._ensure_idle()
        with self.lock:
            if self.connection is not None:
                self.connection.disconnect()
            self.connection = None
            self.sensors = []
            self.scan = None
            self.state, self.message = "disconnected", ""

    def status(self) -> dict[str, Any]:
        raw = (
            self.connection.get_connection()
            if self.connection and self.state == "connected"
            else None
        )
        profile = load_vehicle_profile()
        return {
            "state": self.state,
            "message": self.message,
            "port": self.connection.get_port() if self.connection else None,
            "protocol": raw.protocol_name() if raw is not None else None,
            "sensor_count": len(self.sensors),
            "sensor_sources": dict(Counter(s.source for s in self.sensors)),
            "job": dict(self.job),
            "scan": self._scan_summary(),
            "last_scan_file": self.last_scan_file,
            "profile": asdict(profile) if profile else None,
            "api_key": bool(os.getenv("ANTHROPIC_API_KEY")),
            "model": load_settings().model,
            "send_full_vin": load_settings().send_full_vin,
            "maintenance_due": _maintenance_due(),
            "vehicle_id": active_vehicle_id(),
            "month_usd": _month_usd(),
            "drive": self.drive_status(),
            "regen_forecast": self.forecast(),
            "auto": autolog.load_settings(),
            "last_trip": self.last_trip,
            "phases": [
                {
                    "key": p.key,
                    "title": p.title,
                    "instructions": p.instructions,
                    "duration": p.default_duration,
                }
                for p in PHASES.values()
            ],
        }

    def _scan_summary(self) -> dict[str, Any] | None:
        if self.scan is None:
            return None
        return {
            "phases_done": [p.phase for p in self.scan.phases],
            "skipped": list(self.skipped),
            "dtcs": self.scan.dtcs,
            "vin": self.scan.vin,
            "monitor_tests": len(self.scan.monitor_tests),
            "file": self.scan.path.name if self.scan.path else None,
        }

    # --- live data ----------------------------------------------------------------------
    def live(self) -> dict[str, Any]:
        if self.drive is not None:
            return {"readings": _gauge_payload(self.drive["readings"]), "source": "fahrt"}
        if self.job.get("running") and self.job.get("kind") == "phase":
            return {"readings": self.job.get("live", {}), "source": "scan"}
        raw = self._raw()
        gauges = [s for s in self.sensors if s.name in GAUGE_SENSORS]
        with self.lock:
            readings = read_all(raw, gauges)
        return {"readings": _gauge_payload(readings), "source": "live"}

    def read_codes(self) -> list[dict[str, Any]]:
        self._raw()
        self._ensure_idle()
        assert self.connection is not None
        with self.lock:
            dtcs = DTCReader(self.connection).get_dtcs()
        record_codes([asdict(d) for d in dtcs])
        texts = load_dtc_texts()
        return [asdict(dtc) | {"meaning": german_text(dtc.code, None, texts)} for dtc in dtcs]

    # --- scan ---------------------------------------------------------------------------
    def start_scan(self, notes: str | None) -> None:
        from open_mechanic.scan_cli import build_scan_report

        raw = self._raw()
        self._ensure_idle()
        assert self.connection is not None
        with self.lock:
            self.skipped = []
            self.scan = build_scan_report(
                self.connection, raw, self.sensors, load_vehicle_profile(), notes
            )
        save_scan(self.scan)

    def run_phase(self, phase_key: str, duration: float | None) -> None:
        if phase_key not in PHASES:
            raise HTTPException(status_code=422, detail=f"Unbekannte Phase {phase_key}")
        if self.scan is None:
            raise HTTPException(status_code=409, detail="Erst einen Scan starten")
        raw = self._raw()
        scan = self.scan
        target = duration if duration is not None else PHASES[phase_key].default_duration
        self.stop_requested = False

        def on_sweep(sweeps: int, readings: dict[str, Any]) -> None:
            self.job["sweeps"] = sweeps
            self.job["elapsed"] = round(time.time() - self.job["started"], 1)
            self.job["live"] = _gauge_payload(readings)
            self.job["channels"] = len(readings)
            if self.stop_requested:
                raise _StopPhase

        def work() -> None:
            with self.lock:
                result = run_phase(
                    raw, self.sensors, phase_key, target, on_sweep=on_sweep, min_interval=0.2
                )
            scan.phases = [p for p in scan.phases if p.phase != phase_key] + [result]
            save_scan(scan)
            self.job["warnings"] = result.warnings
            self.job["sweeps"] = result.sweeps

        self._start(
            "phase",
            work,
            phase=phase_key,
            title=PHASES[phase_key].title,
            target=target,
            sweeps=0,
            elapsed=0.0,
        )

    def skip_phase(self, phase_key: str) -> None:
        if self.scan is None:
            raise HTTPException(status_code=409, detail="Kein aktiver Scan")
        if phase_key not in PHASES:
            raise HTTPException(status_code=422, detail=f"Unbekannte Phase {phase_key}")
        if phase_key not in self.skipped:
            self.skipped.append(phase_key)

    def stop_phase(self) -> None:
        self.stop_requested = True

    def finish_scan(self) -> str | None:
        self._ensure_idle()
        if self.scan is None:
            raise HTTPException(status_code=409, detail="Kein aktiver Scan")
        path = save_scan(self.scan)
        self.last_scan_file = path.name
        self.scan = None
        return path.name

    # --- vehicles ---------------------------------------------------------------------------
    def change_vehicle(self, action: str, argument: str) -> list[dict[str, Any]]:
        from open_mechanic import vehicles

        self._ensure_idle()
        if self.scan is not None:
            raise HTTPException(status_code=409, detail="Erst den laufenden Scan abschließen")
        try:
            if action == "add":
                vehicles.add_vehicle(argument)
            elif action == "switch":
                vehicles.switch_vehicle(argument)
            else:
                vehicles.delete_vehicle(argument)
        except vehicles.VehicleError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if action != "delete":
            self.last_scan_file, self.last_trip, self.battery = None, None, {}
        return vehicles.list_vehicles()

    # --- drive logger / DPF regeneration watch --------------------------------------------
    def start_drive(self) -> None:
        from open_mechanic.regen import DRIVE_SENSORS, RegenDetector, Trip

        self._raw()
        self._ensure_idle()
        now = time.time()
        self.drive = {
            "trip": Trip(started_at=now),
            "detector": RegenDetector(),
            "sensors": [s for s in self.sensors if s.name in DRIVE_SENSORS],
            "readings": {},
            "last_engine": now,
        }
        self.loop_runner(self._drive_loop)

    def _drive_loop(self) -> None:
        while self.drive is not None:
            try:
                self.drive_tick()
            except Exception as exc:  # keep logging through single bad samples
                self.message = f"Fahrt-Logger: {exc}"
            time.sleep(self.drive_interval)

    def drive_tick(self, now: float | None = None) -> None:
        from open_mechanic.regen import _value

        drive = self.drive
        if drive is None:
            return
        now = now if now is not None else time.time()
        raw = self._raw()
        with self.lock:
            readings = read_all(raw, drive["sensors"])
        km = _value(readings, "ODOMETER")
        drive["readings"] = readings
        drive["trip"].feed(now, readings, km)
        drive["detector"].feed(now, readings, km)
        rpm = _value(readings, "RPM")
        if rpm is not None and rpm > 0:
            drive["last_engine"] = now
        elif now - drive["last_engine"] > 60:
            self.stop_drive(now)  # engine off for a minute -> trip over

    def stop_drive(self, now: float | None = None) -> dict[str, Any]:
        from open_mechanic.regen import save_trip

        drive = self.drive
        if drive is None:
            raise HTTPException(status_code=409, detail="Fahrt-Logger läuft nicht")
        self.drive = None
        now = now if now is not None else time.time()
        drive["detector"].finish(now, drive["trip"].last_km)
        summary: dict[str, Any] = drive["trip"].summary(drive["detector"].events)
        save_trip(summary, drive["detector"].events)
        self.last_trip = summary
        notify_regen_aborted(summary)
        return summary

    def forecast(self) -> dict[str, Any]:
        """Regeneration forecast, recomputed only when the stored trips/regens changed."""
        from open_mechanic.maintenance import current_mileage
        from open_mechanic.regen import (
            REGENS_PATH,
            TRIPS_PATH,
            load_regens,
            load_trips,
            predict_next_regen,
        )

        def stamp(path: Any) -> float:
            return path.stat().st_mtime if path.exists() else 0.0

        trigger = None
        if self.drive is not None:
            trigger = self.drive["detector"].last_trigger
        key = (stamp(TRIPS_PATH), stamp(REGENS_PATH), trigger)
        if self._forecast_cache is None or self._forecast_cache[0] != key:
            value = predict_next_regen(load_regens(), load_trips(), current_mileage()[0], trigger)
            self._forecast_cache = (key, value)
        return self._forecast_cache[1]

    def drive_status(self) -> dict[str, Any] | None:
        if self.drive is None:
            return None
        trip = self.drive["trip"]
        return {
            "duration_min": round(trip.duration_s / 60, 1),
            "distance_km": trip.distance_km,
            "samples": trip.samples,
            "regen": self.drive["detector"].state(time.time()),
            "regens": len(self.drive["detector"].events),
        }

    # --- sensor search ----------------------------------------------------------------------
    def search_suggest(self, vehicle: str, goals: str) -> None:
        from open_mechanic.sensor_search import SensorSearchEngine

        def work() -> None:
            engine = self.search_factory() if self.search_factory else SensorSearchEngine()
            result = engine.suggest(vehicle, goals)
            self.search = {"vehicle": vehicle, "goals": goals, **result, "results": {}}

        self._start("search", work)

    def search_probe(self) -> None:
        from open_mechanic.sensor_search import probe_all

        if not self.search.get("candidates"):
            raise HTTPException(status_code=409, detail="Erst Vorschläge holen")
        raw = self._raw()
        candidates = self.search["candidates"]

        def work() -> None:
            with self.lock:
                self.search["results"] = probe_all(raw, candidates)

        self._start("probe", work)

    def search_save(self, names: list[str], pack: str) -> dict[str, Any]:
        from open_mechanic.pid_packs import PackError
        from open_mechanic.sensor_search import save_pack

        chosen = [c for c in self.search.get("candidates", []) if c["name"] in names]
        if not chosen:
            raise HTTPException(status_code=422, detail="Keine Sensoren ausgewählt")
        try:
            path = save_pack(pack or "Sensor-Suche", chosen)
        except PackError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if self.state == "connected" and not self.job.get("running") and self.drive is None:
            with self.lock:  # use the new sensors right away
                self.sensors = discover_sensors(self.connection.get_connection(), load_packs())  # type: ignore[union-attr]
        return {"file": path.name, "saved": [c["name"] for c in chosen]}

    # --- battery test -------------------------------------------------------------------
    def battery_step(self, step: str) -> None:
        from open_mechanic.battery import STEP_SECONDS, STEPS, run_step

        if step not in STEPS:
            raise HTTPException(status_code=422, detail=f"Unbekannter Schritt {step}")
        raw = self._raw()

        def work() -> None:
            with self.lock:
                self.battery[step] = run_step(raw, step)

        self._start("battery", work, step=step, target=STEP_SECONDS[step])

    def battery_save(self) -> dict[str, Any]:
        from open_mechanic.battery import save_result

        if not self.battery:
            raise HTTPException(status_code=409, detail="Noch kein Messschritt durchgeführt")
        entry = save_result(self.battery)
        self.battery = {}
        return entry

    # --- diagnosis ----------------------------------------------------------------------
    def diagnose(self, file: str | None) -> None:
        from open_mechanic.ai.scan_diagnose import ScanDiagnosticEngine
        from open_mechanic.api.web import _scan_path
        from open_mechanic.dtc_texts import remember_dtc_texts
        from open_mechanic.fullscan import latest_scan, load_scan
        from open_mechanic.scan_cli import trend_for

        path = _scan_path(file) if file else latest_scan()
        if path is None:
            raise HTTPException(status_code=404, detail="Noch kein Scan vorhanden")

        def work() -> None:
            report = load_scan(path)
            engine = self.engine_factory() if self.engine_factory else ScanDiagnosticEngine()
            diagnosis = engine.diagnose(report, trend=trend_for(report))
            report.diagnosis = asdict(diagnosis)
            save_scan(report)
            if diagnosis.dtc_explanations:
                remember_dtc_texts(diagnosis.dtc_explanations)
            self.job["file"] = path.name
            self.job["severity"] = diagnosis.severity

        self._start("diagnose", work, file=path.name)


# --- HTTP layer ---------------------------------------------------------------------------
class ConnectRequest(BaseModel):
    port: str | None = None


class ScanStartRequest(BaseModel):
    notes: str | None = None


class PhaseRequest(BaseModel):
    phase: str
    duration: float | None = Field(default=None, ge=1, le=1800)


class DiagnoseRequest(BaseModel):
    file: str | None = None


class ChatMessage(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    file: str | None = None
    messages: list[ChatMessage] = Field(min_length=1, max_length=30)


class ProfileRequest(BaseModel):
    year: int = Field(ge=1980, le=2100)
    make: str = Field(min_length=1, max_length=60)
    model: str = Field(min_length=1, max_length=80)
    mileage: int | None = Field(default=None, ge=0, le=3_000_000)


class IntervalModel(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    keywords: list[str] = Field(default_factory=list, max_length=20)
    km: int | None = Field(default=None, ge=1, le=1_000_000)
    months: int | None = Field(default=None, ge=1, le=240)


class MaintenanceRequest(BaseModel):
    intervals: list[IntervalModel] = Field(max_length=50)


class EmailSettings(BaseModel):
    enabled: bool = False
    host: str = Field(default="", max_length=200)
    port: int = Field(default=587, ge=1, le=65535)
    user: str = Field(default="", max_length=200)
    to: str = Field(default="", max_length=200, pattern=r"^$|^[^@\s]+@[^@\s]+$")
    from_: str = Field(default="", alias="from", max_length=200, pattern=r"^$|^[^@\s]+@[^@\s]+$")
    starttls: bool = True


class NotifyRequest(BaseModel):
    desktop: bool = False
    email: EmailSettings = Field(default_factory=EmailSettings)


class SearchRequest(BaseModel):
    vehicle: str = Field(min_length=3, max_length=200)
    goals: str = Field(
        default="DPF-Rußmasse, Ascheladung, km seit letzter Regeneration, Regenerationsstatus",
        max_length=300,
    )


class SearchSaveRequest(BaseModel):
    names: list[str] = Field(max_length=30)
    pack: str = Field(default="Sensor-Suche", max_length=60)


class AutoRequest(BaseModel):
    enabled: bool


class LimitRequest(BaseModel):
    monthly_usd: float | None = Field(default=None, ge=0, le=100000)


class VehicleNameRequest(BaseModel):
    name: str = Field(min_length=1, max_length=60)


class VehicleIdRequest(BaseModel):
    id: str = Field(min_length=1, max_length=80)


class LogbookRequest(BaseModel):
    text: str = Field(min_length=1, max_length=300)
    km: int | None = Field(default=None, ge=0)
    date: str | None = None
    cost: float | None = Field(default=None, ge=0)


def build_router(session: ControlSession) -> APIRouter:
    router = APIRouter(prefix="/api/control")

    @router.get("/status")
    def status() -> dict[str, Any]:
        return session.status()

    @router.get("/lan")
    def lan(request: Request) -> dict[str, Any]:
        from open_mechanic.api.app import LOOPBACK_CLIENTS

        # the access link is only revealed to this computer itself
        if request.client is not None and request.client.host not in LOOPBACK_CLIENTS:
            raise HTTPException(status_code=403, detail="Nur am Rechner selbst sichtbar")
        return {"url": session.lan_url}

    @router.get("/sensorsearch")
    def search_state() -> dict[str, Any]:
        return session.search or {"candidates": [], "caveats": [], "rejected": [], "results": {}}

    @router.post("/sensorsearch/suggest")
    def search_suggest(request: SearchRequest) -> dict[str, Any]:
        session.search_suggest(request.vehicle, request.goals)
        return session.status()

    @router.post("/sensorsearch/probe")
    def search_probe() -> dict[str, Any]:
        session.search_probe()
        return session.status()

    @router.post("/sensorsearch/save")
    def search_save(request: SearchSaveRequest) -> dict[str, Any]:
        return session.search_save(request.names, request.pack)

    @router.get("/notify")
    def notify_get() -> dict[str, Any]:
        from open_mechanic import notify

        return notify.public_settings()

    @router.post("/notify")
    def notify_set(request: NotifyRequest) -> dict[str, Any]:
        from open_mechanic import notify

        notify.save_settings(request.desktop, request.email.model_dump(by_alias=True))
        return notify.public_settings()

    @router.post("/notify/test")
    def notify_test() -> dict[str, Any]:
        from open_mechanic import notify

        used = notify.notify(
            "test",
            "open-mechanic Testnachricht",
            "Wenn du das liest, funktionieren die Benachrichtigungen.",
            force=True,
        )
        if not used:
            raise HTTPException(
                status_code=422,
                detail="Nichts gesendet - Desktop-Hinweis bzw. E-Mail aktivieren und Angaben prüfen "
                "(E-Mail-Passwort: OM_SMTP_PASSWORD in der .env).",
            )
        return {"sent": used}

    @router.get("/auto")
    def auto_get() -> dict[str, Any]:
        return autolog.load_settings()

    @router.post("/auto")
    def auto_set(request: AutoRequest) -> dict[str, Any]:
        return autolog.save_settings(enabled=request.enabled)

    @router.get("/adapters")
    def adapters() -> dict[str, Any]:
        return {"usb": scan_ports(), "wifi": probe_wifi_adapters()}

    @router.post("/connect")
    def connect(request: ConnectRequest) -> dict[str, Any]:
        session.connect(request.port)
        return session.status()

    @router.post("/disconnect")
    def disconnect() -> dict[str, Any]:
        session.disconnect()
        return session.status()

    @router.get("/live")
    def live() -> dict[str, Any]:
        return session.live()

    @router.get("/codes")
    def codes() -> list[dict[str, Any]]:
        return session.read_codes()

    @router.post("/scan/start")
    def scan_start(request: ScanStartRequest) -> dict[str, Any]:
        session.start_scan(request.notes)
        return session.status()

    @router.post("/scan/phase")
    def scan_phase(request: PhaseRequest) -> dict[str, Any]:
        session.run_phase(request.phase, request.duration)
        return session.status()

    @router.post("/scan/skip")
    def scan_skip(request: PhaseRequest) -> dict[str, Any]:
        session.skip_phase(request.phase)
        return session.status()

    @router.post("/scan/stop")
    def scan_stop() -> dict[str, Any]:
        session.stop_phase()
        return session.status()

    @router.post("/scan/finish")
    def scan_finish() -> dict[str, Any]:
        return {"file": session.finish_scan()}

    @router.post("/scan/new")
    def scan_new() -> dict[str, Any]:
        session.last_scan_file = None
        return session.status()

    @router.post("/diagnose")
    def diagnose(request: DiagnoseRequest) -> dict[str, Any]:
        session.diagnose(request.file)
        return session.status()

    @router.post("/chat")
    def chat(request: ChatRequest) -> dict[str, Any]:
        import anthropic

        from open_mechanic.ai.chat import ChatEngine, ChatError, build_context
        from open_mechanic.api.web import _scan_path
        from open_mechanic.fullscan import latest_scan, load_scan
        from open_mechanic.scan_cli import trend_for

        path = _scan_path(request.file) if request.file else latest_scan()
        report = load_scan(path) if path is not None else None
        try:
            engine = session.chat_factory() if session.chat_factory else ChatEngine()
            context = build_context(report, engine.settings, trend_for(report) if report else None)
            answer = engine.ask(context, [m.model_dump() for m in request.messages])
        except ChatError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except anthropic.AnthropicError as exc:
            raise HTTPException(
                status_code=401,
                detail="Kein API-Schlüssel: ANTHROPIC_API_KEY in der .env eintragen",
            ) from exc
        return {"answer": answer, "file": path.name if path else None}

    @router.get("/usage")
    def usage_overview() -> dict[str, Any]:
        from open_mechanic import usage

        return usage.overview()

    @router.post("/usage/limit")
    def usage_limit(request: LimitRequest) -> dict[str, Any]:
        from open_mechanic import usage

        usage.set_limit(request.monthly_usd if request.monthly_usd else None)
        return usage.overview()

    @router.get("/estimate")
    def estimate(kind: str = "diagnose", file: str | None = None) -> dict[str, Any]:
        from open_mechanic import usage
        from open_mechanic.ai.scan_diagnose import build_system_prompt, format_scan_for_prompt
        from open_mechanic.api.web import _scan_path
        from open_mechanic.fullscan import latest_scan, load_scan

        settings = load_settings()
        path = _scan_path(file) if file else latest_scan()
        if path is None:
            raise HTTPException(status_code=404, detail="Noch kein Scan vorhanden")
        chars = len(format_scan_for_prompt(load_scan(path), settings)) + len(
            build_system_prompt(settings)
        )
        low, high = usage.estimate_range(settings.model, chars, kind)
        return {
            "low": low,
            "high": high,
            "text": usage.format_range(low, high),
            "model": settings.model,
        }

    @router.get("/dtc-history")
    def dtc_history() -> list[dict[str, Any]]:
        texts = load_dtc_texts()
        return [row | {"meaning": german_text(row["code"], None, texts)} for row in summarize()]

    @router.get("/vehicles")
    def vehicles_list() -> list[dict[str, Any]]:
        from open_mechanic.vehicles import list_vehicles

        return list_vehicles()

    @router.post("/vehicles/add")
    def vehicles_add(request: VehicleNameRequest) -> list[dict[str, Any]]:
        return session.change_vehicle("add", request.name)

    @router.post("/vehicles/switch")
    def vehicles_switch(request: VehicleIdRequest) -> list[dict[str, Any]]:
        return session.change_vehicle("switch", request.id)

    @router.post("/vehicles/delete")
    def vehicles_delete(request: VehicleIdRequest) -> list[dict[str, Any]]:
        return session.change_vehicle("delete", request.id)

    @router.get("/profile")
    def get_profile() -> dict[str, Any] | None:
        profile = load_vehicle_profile()
        return asdict(profile) if profile else None

    @router.post("/profile")
    def set_profile(request: ProfileRequest) -> dict[str, Any]:
        profile = VehicleProfile(
            request.year, request.make.strip(), request.model.strip(), request.mileage
        )
        save_vehicle_profile(profile)
        return asdict(profile)

    @router.post("/drive/start")
    def drive_start() -> dict[str, Any]:
        session.start_drive()
        return session.status()

    @router.post("/drive/stop")
    def drive_stop() -> dict[str, Any]:
        return session.stop_drive()

    @router.get("/regen")
    def regen() -> dict[str, Any]:
        from open_mechanic.maintenance import current_mileage
        from open_mechanic.regen import driving_advice, load_regens, load_trips, regen_stats

        stats = regen_stats(current_mileage()[0])
        return {
            "stats": stats,
            "advice": driving_advice(stats),
            "regens": load_regens()[-30:][::-1],
            "trips": load_trips()[-30:][::-1],
        }

    @router.get("/battery")
    def battery() -> dict[str, Any]:
        from open_mechanic.battery import STEP_INSTRUCTIONS, STEP_TITLES, STEPS, load_history

        return {
            "current": session.battery,
            "history": load_history()[-10:],
            "steps": [
                {"key": s, "title": STEP_TITLES[s], "instructions": STEP_INSTRUCTIONS[s]}
                for s in STEPS
            ],
        }

    @router.post("/battery/save")
    def battery_save() -> dict[str, Any]:
        return session.battery_save()

    @router.post("/battery/{step}")
    def battery_step(step: str) -> dict[str, Any]:
        session.battery_step(step)
        return session.status()

    @router.get("/maintenance")
    def maintenance() -> dict[str, Any]:
        from open_mechanic.maintenance import load_intervals, maintenance_overview

        return maintenance_overview() | {"intervals": [asdict(i) for i in load_intervals()]}

    @router.post("/maintenance")
    def set_maintenance(request: MaintenanceRequest) -> dict[str, Any]:
        from open_mechanic.maintenance import Interval, save_intervals

        save_intervals(
            [
                Interval(
                    i.name.strip(),
                    [k.strip().lower() for k in i.keywords if k.strip()]
                    or [i.name.strip().lower()],
                    i.km,
                    i.months,
                )
                for i in request.intervals
            ]
        )
        return maintenance()

    @router.get("/backup")
    def backup() -> Response:
        from datetime import datetime

        from open_mechanic.backup import backup_bytes

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        return Response(
            backup_bytes(),
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="open-mechanic-backup-{stamp}.zip"'
            },
        )

    @router.get("/logbook")
    def logbook() -> list[dict[str, Any]]:
        return [asdict(entry) for entry in load_logbook()]

    @router.post("/logbook")
    def add_logbook(request: LogbookRequest) -> dict[str, Any]:
        try:
            entry = add_entry(request.text, request.km, request.date, request.cost)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Datum bitte als JJJJ-MM-TT") from exc
        return asdict(entry)

    return router
