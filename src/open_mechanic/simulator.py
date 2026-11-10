"""A fake car for trying open-mechanic without a vehicle or adapter.

Use ``--port sim://healthy`` (or ``OBD_PORT=sim://dpf``) and every tool works
against simulated data. Scenarios:

* ``healthy`` - warm diesel, all values in range
* ``dpf``     - clogged particulate filter: high differential pressure under load,
                high regeneration trigger, P2002 stored
* ``lean``    - petrol-style lean mixture: positive fuel trims, P0171 pending

The simulator speaks python-obd's API (``query``, ``supported_commands``...),
not the ELM327 wire protocol, so it is meant for demos and tests.
"""

from __future__ import annotations

# pyright: reportMissingTypeStubs=false
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import obd
from obd.UnitsAndScaling import Unit

from open_mechanic.extended_pids import EXTENDED_COMMANDS, PID_BITMASK_COMMANDS, bitmask_base_pid

SIM_SCHEME = "sim://"
SCENARIOS: tuple[str, ...] = ("healthy", "dpf", "lean", "regen")
# sim://regen: driving, a DPF regeneration starts after 20 s and runs for 70 s
REGEN_START_S = 20.0
REGEN_LENGTH_S = 70.0

# (idle, revved, drive) operating points
_RPM = {"idle": 800.0, "revved": 2500.0, "drive": 2100.0}
_SPEED = {"idle": 0.0, "revved": 0.0, "drive": 75.0}
_LOAD = {"idle": 22.0, "revved": 35.0, "drive": 55.0}


@dataclass
class SimResponse:
    value: Any

    def is_null(self) -> bool:
        return self.value is None


def _monitor(tid: int, value: float, low: float, high: float) -> SimpleNamespace:
    test = SimpleNamespace(
        tid=tid,
        name="Unknown",
        desc="Unknown",
        value=value,
        min=low,
        max=high,
        passed=low <= value <= high,
    )
    return SimpleNamespace(tests=[test])


def is_sim_port(port: str) -> bool:
    return port.lower().startswith(SIM_SCHEME)


def scenario_from_port(port: str) -> str:
    scenario = port[len(SIM_SCHEME) :].strip("/").lower() or "healthy"
    if scenario not in SCENARIOS:
        raise ValueError(f"Unknown simulator scenario {scenario!r}; choose from {SCENARIOS}")
    return scenario


class SimulatedOBD:
    def __init__(
        self, scenario: str = "healthy", seed: int = 7, clock: Callable[[], float] = time.monotonic
    ) -> None:
        if scenario not in SCENARIOS:
            raise ValueError(f"Unknown simulator scenario {scenario!r}")
        self.scenario = scenario
        self._clock = clock
        self._t0 = clock()
        self.phase = "drive" if scenario == "regen" else "idle"
        self.battery_mode = "charge"
        self._battery_reads = 0
        self._rng = random.Random(seed)
        self._closed = False
        self._handlers = self._build_handlers()
        self.supported_commands: set[Any] = {
            getattr(obd.commands, name) for name in self._handlers if hasattr(obd.commands, name)
        }
        self._extended = {cmd.name for cmd in EXTENDED_COMMANDS if cmd.name in self._handlers}

    # --- python-obd compatible surface -------------------------------------------------
    def is_connected(self) -> bool:
        return not self._closed

    def protocol_name(self) -> str:
        return f"Simulator ({self.scenario})"

    def close(self) -> None:
        self._closed = True

    def simulate_phase(self, phase: str) -> None:
        self.phase = phase

    def regen_progress(self) -> float | None:
        """0..1 while the simulated regeneration runs (sim://regen only), else None."""
        if self.scenario != "regen":
            return None
        elapsed = self._clock() - self._t0 - REGEN_START_S
        return elapsed / REGEN_LENGTH_S if 0 <= elapsed < REGEN_LENGTH_S else None

    def _regen_trigger(self) -> float:
        if self.scenario != "regen":
            return 86.0 if self.scenario == "dpf" else 23.0
        progress = self.regen_progress()
        if progress is not None:
            return round(86.0 - 70.0 * progress, 1)
        return 86.0 if self._clock() - self._t0 < REGEN_START_S else 16.0

    def _driven_km(self) -> float:
        """sim://regen drives at ~75 km/h, so the odometer advances; other scenarios stand still."""
        return (self._clock() - self._t0) * 75 / 3600 if self.scenario == "regen" else 0.0

    def simulate_battery(self, mode: str) -> None:
        self.battery_mode = mode
        self._battery_reads = 0

    def _adapter_voltage(self) -> Any:
        self._battery_reads += 1
        if self.battery_mode == "rest":
            return self._noise(12.48, 0.02) * Unit.volt
        if self.battery_mode == "crank":
            if self._battery_reads <= 3:
                return 12.4 * Unit.volt
            if self._battery_reads <= 6:
                return (9.4 if self.scenario == "dpf" else 10.3) * Unit.volt
            return self._noise(14.0, 0.05) * Unit.volt
        return self._noise(14.1, 0.05) * Unit.volt

    def query(self, cmd: Any, force: bool = False) -> SimResponse:
        name = getattr(cmd, "name", "")
        for bitmask in PID_BITMASK_COMMANDS:
            if name == bitmask.name:
                return SimResponse(self._bitmask(bitmask_base_pid(bitmask)))
        handler = self._handlers.get(name)
        return SimResponse(handler() if handler is not None else None)

    # --- simulation -------------------------------------------------------------------
    def _noise(self, base: float, spread: float) -> float:
        return round(base + self._rng.uniform(-spread, spread), 2)

    def _bitmask(self, base: int) -> list[bool] | None:
        bits = [False] * 32
        any_supported = False
        for cmd in EXTENDED_COMMANDS:
            pid = int(cmd.command[2:], 16)
            if cmd.name in self._extended and base < pid <= base + 32:
                bits[pid - base - 1] = True
                any_supported = True
        has_higher = any(
            int(cmd.command[2:], 16) > base + 32
            for cmd in EXTENDED_COMMANDS
            if cmd.name in self._extended
        )
        bits[31] = has_higher
        return bits if any_supported or has_higher else None

    def _build_handlers(self) -> dict[str, Callable[[], Any]]:
        lean = self.scenario == "lean"
        dpf = self.scenario in {"dpf", "regen"}

        def rpm() -> Any:
            return self._noise(_RPM[self.phase], 40) * Unit.rpm

        def dpf_delta() -> float:
            load_factor = {"idle": 1.0, "revved": 3.2, "drive": 4.5}[self.phase]
            return (6.5 if dpf else 1.1) * load_factor

        handlers: dict[str, Callable[[], Any]] = {
            "RPM": rpm,
            "SPEED": lambda: (
                max(0.0, self._noise(_SPEED[self.phase], 0 if self.phase != "drive" else 25))
                * Unit.kph
            ),
            "COOLANT_TEMP": lambda: Unit.Quantity(self._noise(88, 2), Unit.celsius),
            "INTAKE_TEMP": lambda: Unit.Quantity(self._noise(24, 2), Unit.celsius),
            "ENGINE_LOAD": lambda: self._noise(_LOAD[self.phase], 4) * Unit.percent,
            "MAF": lambda: self._noise(_RPM[self.phase] / 100, 1) * Unit.gps,
            "THROTTLE_POS": lambda: (
                self._noise(15 if self.phase == "idle" else 30, 3) * Unit.percent
            ),
            "SHORT_FUEL_TRIM_1": lambda: self._noise(9 if lean else 0.5, 2) * Unit.percent,
            "LONG_FUEL_TRIM_1": lambda: self._noise(14 if lean else 1.5, 1) * Unit.percent,
            "CONTROL_MODULE_VOLTAGE": lambda: self._noise(14.1, 0.1) * Unit.volt,
            "ELM_VOLTAGE": self._adapter_voltage,
            "INTAKE_PRESSURE": lambda: (
                self._noise(105 if self.phase == "idle" else 160, 5) * Unit.kilopascal
            ),
            "BAROMETRIC_PRESSURE": lambda: 99 * Unit.kilopascal,
            "FUEL_RATE": lambda: (
                {"idle": 1.1, "revved": 4.6, "drive": 5.6}[self.phase]
                * Unit.Quantity(1, "liter / hour")
            ),
            "FUEL_TYPE": lambda: "Gasoline" if lean else "Diesel",
            "ODOMETER": lambda: round(187_432.4 + self._driven_km(), 1) * Unit.km,
            "BOOST_PRESSURE": lambda: {
                "COMMANDED_A": self._noise(105 if self.phase == "idle" else 180, 3)
                * Unit.kilopascal,
                "ACTUAL_A": self._noise(104 if self.phase == "idle" else 176, 4) * Unit.kilopascal,
            },
            "EGT_BANK1": lambda: {
                "S1": Unit.Quantity(
                    self._noise(180 if self.phase == "idle" else 380, 15), Unit.celsius
                ),
            },
            "DPF_BANK1": lambda: {
                "DELTA": self._noise(dpf_delta(), 0.4) * Unit.kilopascal,
                "INLET": self._noise(101 + dpf_delta(), 0.5) * Unit.kilopascal,
            },
            "DPF_TEMP": lambda: {
                "B1_INLET": Unit.Quantity(
                    self._noise(
                        610
                        if self.regen_progress() is not None
                        else 170
                        if self.phase == "idle"
                        else 360,
                        10,
                    ),
                    Unit.celsius,
                ),
                "B1_OUTLET": Unit.Quantity(
                    self._noise(160 if self.phase == "idle" else 340, 10), Unit.celsius
                ),
            },
            "DIESEL_AFTERTREATMENT": lambda: {
                "DPF_REGEN_ACTIVE": 1 if self.regen_progress() is not None else 0,
                "DPF_REGEN_TRIGGER": self._regen_trigger() * Unit.percent,
                "AVG_DISTANCE_BETWEEN_REGEN": (95 if dpf else 420) * Unit.km,
            },
            "GET_DTC": lambda: [("P2002", "")] if dpf else [],
            "GET_CURRENT_DTC": lambda: [("P0171", "")] if lean else [],
            "VIN": lambda: "WVWZZZ1KZSIMULATE",
            "MONITOR_CATALYST_B1": lambda: _monitor(0x80, 0.31, 0.0, 0.6),
            "MONITOR_PM_FILTER_B1": lambda: _monitor(0x80, 9.2 if dpf else 3.1, 0.0, 10.0),
            "STATUS": lambda: SimpleNamespace(
                MIL=dpf,
                DTC_count=1 if dpf else 0,
                CATALYST=SimpleNamespace(name="Catalyst", available=True, complete=True),
                EGR_VVT_SYSTEM=SimpleNamespace(name="EGR/VVT", available=True, complete=not dpf),
                PM_FILTER_MONITORING=SimpleNamespace(
                    name="PM filter", available=True, complete=not dpf
                ),
            ),
        }
        if lean:
            for name in (
                "BOOST_PRESSURE",
                "EGT_BANK1",
                "DPF_BANK1",
                "DPF_TEMP",
                "DIESEL_AFTERTREATMENT",
                "MONITOR_PM_FILTER_B1",
            ):
                handlers.pop(name)
        return handlers


def open_simulator(port: str) -> SimulatedOBD:
    return SimulatedOBD(scenario_from_port(port))
