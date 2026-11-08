from __future__ import annotations

from types import SimpleNamespace

import obd
import pytest

from open_mechanic.extended_pids import PID_BITMASK_COMMANDS
from open_mechanic.simulator import (
    SimResponse,
    SimulatedOBD,
    is_sim_port,
    open_simulator,
    scenario_from_port,
)


def test_port_helpers() -> None:
    assert is_sim_port("SIM://dpf") is True
    assert is_sim_port("/dev/ttyUSB0") is False
    assert scenario_from_port("sim://") == "healthy"
    assert scenario_from_port("sim://DPF/") == "dpf"
    with pytest.raises(ValueError, match="Unknown simulator scenario"):
        scenario_from_port("sim://broken")
    with pytest.raises(ValueError):
        SimulatedOBD("broken")
    assert open_simulator("sim://lean").scenario == "lean"


def test_sim_response() -> None:
    assert SimResponse(None).is_null() is True
    assert SimResponse(0).is_null() is False


def test_connection_surface_and_close() -> None:
    sim = SimulatedOBD("healthy")
    assert sim.is_connected() is True
    assert sim.protocol_name() == "Simulator (healthy)"
    assert obd.commands.RPM in sim.supported_commands
    sim.close()
    assert sim.is_connected() is False
    assert sim.query(SimpleNamespace(name="UNKNOWN")).is_null()


@pytest.mark.parametrize("phase", ["idle", "revved", "drive"])
def test_phases_change_operating_point(phase: str) -> None:
    sim = SimulatedOBD("dpf")
    sim.simulate_phase(phase)
    rpm = sim.query(obd.commands.RPM).value.magnitude
    speed = sim.query(obd.commands.SPEED).value.magnitude
    expected_rpm = {"idle": 800, "revved": 2500, "drive": 2100}[phase]
    assert abs(rpm - expected_rpm) <= 40
    assert (speed > 0) == (phase == "drive")


def test_all_handlers_return_values() -> None:
    for scenario in ("healthy", "dpf", "lean"):
        sim = SimulatedOBD(scenario)
        for name, handler in sim._handlers.items():
            assert handler() is not None or name in {"GET_DTC", "GET_CURRENT_DTC"}, name


def test_scenarios_differ() -> None:
    dpf = SimulatedOBD("dpf")
    lean = SimulatedOBD("lean")
    healthy = SimulatedOBD("healthy")
    assert dpf.query(obd.commands.GET_DTC).value == [("P2002", "")]
    assert healthy.query(obd.commands.GET_DTC).value == []
    assert lean.query(obd.commands.GET_CURRENT_DTC).value == [("P0171", "")]
    assert lean.query(obd.commands.FUEL_TYPE).value == "Gasoline"
    status = dpf.query(obd.commands.STATUS).value
    assert status.MIL is True
    assert status.PM_FILTER_MONITORING.complete is False
    delta_dpf = dpf.query(SimpleNamespace(name="DPF_BANK1")).value["DELTA"].magnitude
    delta_ok = healthy.query(SimpleNamespace(name="DPF_BANK1")).value["DELTA"].magnitude
    assert delta_dpf > delta_ok
    assert lean.query(SimpleNamespace(name="DPF_BANK1")).is_null()


def test_bitmasks() -> None:
    diesel = SimulatedOBD("healthy")
    bits = [diesel.query(cmd).value for cmd in PID_BITMASK_COMMANDS]
    assert bits[0] is not None and bits[0][31] is True  # 0x70-0x7C supported, more above
    assert bits[1] is not None and bits[1][0x8B - 0x80 - 1] is True
    assert bits[2] is not None and bits[2][0xA6 - 0xA0 - 1] is True
    assert bits[2][31] is False

    lean = SimulatedOBD("lean")
    lean_bits = [lean.query(cmd).value for cmd in PID_BITMASK_COMMANDS]
    assert lean_bits[0] is not None and not any(lean_bits[0][:31])
    assert lean_bits[1] is not None and lean_bits[1][31] is True
    assert lean_bits[2] is not None and lean_bits[2][0xA6 - 0xA0 - 1] is True

    empty = SimulatedOBD("healthy")
    empty._extended = set()
    assert empty.query(PID_BITMASK_COMMANDS[0]).is_null()
