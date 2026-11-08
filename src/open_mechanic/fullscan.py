"""Full vehicle scan: every supported sensor, recorded across driving phases.

A scan runs up to three phases and stores min/avg/max per sensor channel:

* ``idle``   - Leerlauf: warm engine, no throttle, standing still
* ``revved`` - erhöhte Drehzahl im Stand: hold ~2500 rpm without moving
* ``drive``  - Fahrt: normal driving; recording runs in the background

Comparing the phases is what makes the AI diagnosis useful: a DPF differential
pressure that is fine at idle but explodes at 2500 rpm, or fuel trims that
only drift under load, are invisible in a single snapshot.

Scans are saved as JSON under ``local_data/scans/`` so they can be diagnosed
later - e.g. once the Mac is back on a network with internet.
"""

from __future__ import annotations

import csv
import io
import json
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from open_mechanic.local_store import LOCAL_DATA_DIR
from open_mechanic.sensors import Reading, SensorDef, read_all

SCANS_DIR = LOCAL_DATA_DIR / "scans"
SCAN_FORMAT_VERSION = 1


@dataclass(frozen=True)
class Phase:
    key: str
    title: str
    instructions: str
    default_duration: float


PHASES: dict[str, Phase] = {
    "idle": Phase(
        "idle",
        "Leerlauf",
        "Motor warmlaufen lassen (Kühlmittel ≥ 80 °C), Gang raus, kein Gas geben. "
        "Klima/Licht wie im Alltag.",
        45.0,
    ),
    "revved": Phase(
        "revved",
        "Erhöhte Drehzahl im Stand",
        "Im Stand, Gang raus: Drehzahl gleichmäßig bei ca. 2500 U/min halten "
        "(Diesel: 2000-2500). Nicht in den Begrenzer drehen.",
        45.0,
    ),
    "drive": Phase(
        "drive",
        "Fahrt",
        "Ganz normal losfahren - die Aufzeichnung läuft im Hintergrund. "
        "Nicht auf den Bildschirm schauen! Ideal: etwas Landstraße mit Beschleunigung.",
        180.0,
    ),
}
DEFAULT_PHASES: list[str] = ["idle", "revved", "drive"]


@dataclass
class ChannelStats:
    unit: str | None
    count: int = 0
    min: float | None = None
    max: float | None = None
    avg: float | None = None
    first: float | str | None = None
    last: float | str | None = None
    values: list[str] = field(default_factory=list)  # distinct text values (max 5)
    _sum: float = 0.0
    _numeric: int = 0

    def add(self, reading: Reading) -> None:
        self.count += 1
        if self.first is None:
            self.first = reading.value
        self.last = reading.value
        if isinstance(reading.value, float):
            value = reading.value
            self.min = value if self.min is None else min(self.min, value)
            self.max = value if self.max is None else max(self.max, value)
            self._sum += value
            self._numeric += 1
            self.avg = round(self._sum / self._numeric, 4)
        elif reading.value not in self.values and len(self.values) < 5:
            self.values.append(reading.value)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("_sum")
        data.pop("_numeric")
        if not data["values"]:
            data.pop("values")
        return data


@dataclass
class PhaseResult:
    phase: str
    title: str
    started_at: str
    duration_s: float
    sweeps: int
    channels: dict[str, dict[str, Any]]
    warnings: list[str]
    samples: list[dict[str, Any]]


def _avg(channels: dict[str, ChannelStats], name: str) -> float | None:
    stats = channels.get(name)
    return stats.avg if stats is not None else None


def _max(channels: dict[str, ChannelStats], name: str) -> float | None:
    stats = channels.get(name)
    return stats.max if stats is not None else None


def check_phase(phase: str, channels: dict[str, ChannelStats]) -> list[str]:
    """Plausibility checks so the AI knows whether the phase was done as intended."""
    warnings: list[str] = []
    rpm = _avg(channels, "RPM")
    speed_max = _max(channels, "SPEED")
    coolant = _avg(channels, "COOLANT_TEMP")
    if rpm is None:
        warnings.append("Keine Drehzahl gemessen - Phase nicht auswertbar.")
        return warnings
    if phase in {"idle", "revved"} and speed_max is not None and speed_max > 3:
        warnings.append(f"Fahrzeug hat sich bewegt (max. {speed_max:.0f} km/h).")
    if phase == "idle":
        if rpm > 1200:
            warnings.append(f"Drehzahl im Leerlauf ungewöhnlich hoch (Ø {rpm:.0f} U/min).")
        if coolant is not None and coolant < 70:
            warnings.append(f"Motor noch kalt (Kühlmittel Ø {coolant:.0f} °C).")
    elif phase == "revved":
        if rpm < 1700 or rpm > 3600:
            warnings.append(f"Drehzahl nicht im Zielbereich ~2500 U/min (Ø {rpm:.0f} U/min).")
    elif phase == "drive" and (speed_max is None or speed_max < 20):
        warnings.append("Kaum gefahren (unter 20 km/h) - Lastwerte wenig aussagekräftig.")
    return warnings


def run_phase(
    conn: Any,
    sensors: list[SensorDef],
    phase_key: str,
    duration: float | None = None,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    on_sweep: Callable[[int, dict[str, Reading]], None] | None = None,
    min_interval: float = 0.0,
) -> PhaseResult:
    phase = PHASES[phase_key]
    simulate = getattr(conn, "simulate_phase", None)
    if callable(simulate):
        simulate(phase_key)

    target = phase.default_duration if duration is None else duration
    channels: dict[str, ChannelStats] = {}
    samples: list[dict[str, Any]] = []
    started_at = datetime.now().isoformat(timespec="seconds")
    start = clock()
    sweeps = 0
    interrupted = False
    try:
        while sweeps == 0 or clock() - start < target:
            sweep_start = clock()
            readings = read_all(conn, sensors)
            sweeps += 1
            for name, reading in readings.items():
                channels.setdefault(name, ChannelStats(reading.unit)).add(reading)
            samples.append(
                {"t": round(sweep_start - start, 2), **{k: r.value for k, r in readings.items()}}
            )
            if on_sweep is not None:
                on_sweep(sweeps, readings)
            remaining = min_interval - (clock() - sweep_start)
            if remaining > 0:
                sleep(remaining)
    except KeyboardInterrupt:
        if sweeps == 0:
            raise
        interrupted = True  # Ctrl-C ends the phase early but keeps what was recorded

    warnings = check_phase(phase.key, channels)
    if interrupted:
        warnings.append("Phase vorzeitig beendet (Ctrl-C).")

    return PhaseResult(
        phase=phase.key,
        title=phase.title,
        started_at=started_at,
        duration_s=round(clock() - start, 1),
        sweeps=sweeps,
        channels={name: stats.to_dict() for name, stats in sorted(channels.items())},
        warnings=warnings,
        samples=samples,
    )


@dataclass
class ScanReport:
    created_at: str
    vehicle: dict[str, Any] | None
    port: str
    protocol: str
    vin: str | None = None
    sensor_count: int = 0
    sensor_sources: dict[str, int] = field(default_factory=dict)
    dtcs: list[dict[str, Any]] = field(default_factory=list)
    readiness: list[dict[str, Any]] = field(default_factory=list)
    freeze_frame: list[dict[str, Any]] = field(default_factory=list)
    monitor_tests: list[dict[str, Any]] = field(default_factory=list)
    phases: list[PhaseResult] = field(default_factory=list)
    diagnosis: dict[str, Any] | None = None
    notes: str | None = None
    version: int = SCAN_FORMAT_VERSION
    path: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("path")
        return data


def ensure_scans_dir() -> None:
    SCANS_DIR.mkdir(parents=True, exist_ok=True)


def save_scan(report: ScanReport) -> Path:
    ensure_scans_dir()
    if report.path is None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        report.path = SCANS_DIR / f"scan-{stamp}.json"
    report.path.write_text(
        json.dumps(report.to_dict(), indent=2, ensure_ascii=False, default=str) + "\n",
        encoding="utf-8",
    )
    return report.path


class ScanFileError(ValueError):
    pass


def load_scan(path: Path) -> ScanReport:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ScanFileError(f"Scan-Datei {path} kann nicht gelesen werden: {exc}") from exc
    if not isinstance(payload, dict) or "phases" not in payload:
        raise ScanFileError(f"{path} ist keine open-mechanic Scan-Datei")

    phases = [PhaseResult(**phase) for phase in payload.get("phases", [])]
    known = {name for name in ScanReport.__dataclass_fields__ if name not in {"phases", "path"}}
    fields = {key: value for key, value in payload.items() if key in known}
    return ScanReport(**fields, phases=phases, path=path)


def list_scans() -> list[Path]:
    if not SCANS_DIR.exists():
        return []
    return sorted(SCANS_DIR.glob("scan-*.json"))


def latest_scan() -> Path | None:
    scans = list_scans()
    return scans[-1] if scans else None


def csv_text(report: ScanReport) -> str:
    """Every raw sample of every phase as one wide, semicolon-separated table."""
    columns: list[str] = []
    for phase in report.phases:
        for sample in phase.samples:
            for key in sample:
                if key != "t" and key not in columns:
                    columns.append(key)
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";", lineterminator="\n")
    writer.writerow(["phase", "t", *columns])
    for phase in report.phases:
        for sample in phase.samples:
            writer.writerow([phase.phase, sample["t"], *(sample.get(c, "") for c in columns)])
    return buffer.getvalue()


def export_csv(report: ScanReport, path: Path) -> Path:
    path.write_text(csv_text(report), encoding="utf-8")
    return path
