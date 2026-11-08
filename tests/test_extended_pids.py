from __future__ import annotations

from types import SimpleNamespace

import pytest

from open_mechanic import extended_pids as ep


def _msg(pid: int, *payload: int) -> list[SimpleNamespace]:
    return [SimpleNamespace(data=bytearray([0x41, pid, *payload]))]


def _mag(value: object) -> float:
    return round(float(value.magnitude), 4)  # type: ignore[attr-defined]


def test_supported_bitmask_msb_first() -> None:
    bits = ep.decode_supported_bitmask(_msg(0x60, 0x80, 0x00, 0x00, 0x01))
    assert len(bits) == 32
    assert bits[0] is True
    assert bits[31] is True
    assert sum(bits) == 2


def test_torque_and_reference_torque() -> None:
    assert _mag(ep.decode_torque_percent(_msg(0x61, 150))) == 25.0
    assert _mag(ep.decode_reference_torque(_msg(0x63, 0x01, 0x90))) == 400.0


def test_second_temp_sensor_support_bits() -> None:
    both = ep.decode_second_temp_sensor(_msg(0x67, 0b11, 130, 100))
    assert _mag(both["S1"]) == 90.0
    assert _mag(both["S2"]) == 60.0
    assert ep.decode_second_temp_sensor(_msg(0x67, 0, 130, 100)) == {}


def test_boost_pressure_all_and_none() -> None:
    data = [0x0F, 0x0C, 0x80, 0x0C, 0x00, 0x10, 0x00, 0x08, 0x00]
    values = ep.decode_boost_pressure(_msg(0x70, *data))
    assert _mag(values["COMMANDED_A"]) == 100.0
    assert _mag(values["ACTUAL_A"]) == 96.0
    assert _mag(values["COMMANDED_B"]) == 128.0
    assert _mag(values["ACTUAL_B"]) == 64.0
    assert ep.decode_boost_pressure(_msg(0x70, 0, *data[1:])) == {}


def test_exhaust_pressure() -> None:
    values = ep.decode_exhaust_pressure(_msg(0x73, 0b11, 0x27, 0x10, 0x00, 0x64))
    assert _mag(values["B1"]) == 100.0
    assert _mag(values["B2"]) == 1.0
    assert ep.decode_exhaust_pressure(_msg(0x73, 0, 0, 0, 0, 0)) == {}


def test_exhaust_temps_partial() -> None:
    # sensor 1 and 3 supported: raw 0x0FA0 = 4000 -> 400.0 - 40 = 360 degC
    values = ep.decode_exhaust_temps(_msg(0x78, 0b0101, 0x0F, 0xA0, 0, 0, 0x01, 0x90, 0, 0))
    assert set(values) == {"S1", "S3"}
    assert _mag(values["S1"]) == 360.0
    assert _mag(values["S3"]) == 0.0


def test_dpf_pressure_signed_delta() -> None:
    values = ep.decode_dpf_pressure(_msg(0x7A, 0b111, 0xFF, 0x9C, 0x27, 0x10, 0x27, 0x74))
    assert _mag(values["DELTA"]) == -1.0
    assert _mag(values["INLET"]) == 100.0
    assert _mag(values["OUTLET"]) == 101.0
    positive = ep.decode_dpf_pressure(_msg(0x7A, 0b001, 0x01, 0xF4, 0, 0, 0, 0))
    assert _mag(positive["DELTA"]) == 5.0
    assert ep.decode_dpf_pressure(_msg(0x7A, 0, 0, 0, 0, 0, 0, 0)) == {}


def test_dpf_temperature() -> None:
    values = ep.decode_dpf_temperature(_msg(0x7C, 0b1001, 0x0F, 0xA0, 0, 0, 0, 0, 0x01, 0x90))
    assert set(values) == {"B1_INLET", "B2_OUTLET"}
    assert _mag(values["B1_INLET"]) == 360.0


def test_nox_manifold_and_intake_pressure() -> None:
    nox = ep.decode_nox(_msg(0x83, 0b11, 0x00, 0x64, 0x00, 0x32))
    assert _mag(nox["B1S1"]) == 100.0
    assert _mag(nox["B2S1"]) == 50.0
    assert ep.decode_nox(_msg(0x83, 0, 0, 0, 0, 0)) == {}
    assert _mag(ep.decode_manifold_surface_temp(_msg(0x84, 140))) == 100.0
    imap = ep.decode_intake_manifold_pressure(_msg(0x87, 0b11, 0x0C, 0x80, 0x10, 0x00))
    assert _mag(imap["A"]) == 100.0
    assert _mag(imap["B"]) == 128.0
    assert ep.decode_intake_manifold_pressure(_msg(0x87, 0, 0, 0, 0, 0)) == {}


def test_aftertreatment_status() -> None:
    values = ep.decode_aftertreatment_status(_msg(0x8B, 0b1111, 0b11, 255, 0x00, 0x3C, 0x01, 0xF4))
    assert values["DPF_REGEN_ACTIVE"] == 1
    assert values["DPF_REGEN_ACTIVE_TYPE"] == 1
    assert _mag(values["DPF_REGEN_TRIGGER"]) == 100.0
    assert _mag(values["AVG_TIME_BETWEEN_REGEN"]) == 60.0
    assert _mag(values["AVG_DISTANCE_BETWEEN_REGEN"]) == 500.0
    inactive = ep.decode_aftertreatment_status(_msg(0x8B, 0b0001, 0, 0, 0, 0, 0, 0))
    assert inactive == {"DPF_REGEN_ACTIVE": 0, "DPF_REGEN_ACTIVE_TYPE": 0}


def test_odometer() -> None:
    assert _mag(ep.decode_odometer(_msg(0xA6, 0x00, 0x1C, 0x99, 0x94))) == 187_432.4


def test_command_tables() -> None:
    assert [ep.bitmask_base_pid(cmd) for cmd in ep.PID_BITMASK_COMMANDS] == [0x60, 0x80, 0xA0]
    assert ep.EXTENDED_BY_PID[0x7A].name == "DPF_BANK1"
    assert ep.EXTENDED_BY_PID[0xA6].bytes == 6


@pytest.mark.parametrize("cmd", ep.EXTENDED_COMMANDS)
def test_commands_decode_through_python_obd(cmd: object) -> None:
    pid = ep.bitmask_base_pid(cmd)  # type: ignore[arg-type]
    message = SimpleNamespace(data=bytearray([0x41, pid] + [0xFF] * 12), ecu=0b10)
    response = cmd([message])  # type: ignore[operator]
    assert response.value is not None
