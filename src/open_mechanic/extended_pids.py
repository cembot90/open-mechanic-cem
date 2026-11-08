"""Standard SAE J1979 Mode 01 PIDs above 0x5F that python-obd does not ship.

python-obd stops at PID 0x5F. Many diesel-relevant values (DPF pressure and
temperature, exhaust gas temperature, boost, NOx, odometer, aftertreatment
status) live in the 0x60-0xA6 range. These are *standardised* PIDs, so they
work across makes - but only if the ECU actually supports them, which we
discover through the PIDs-supported bitmasks 0x60/0x80/0xA0.

Decoders return either a single ``pint`` quantity or a ``dict`` of named
sub-values (for PIDs that pack several sensors, e.g. 4 exhaust temperatures).
Scaling follows SAE J1979 / ISO 15031-5 as publicly documented; values for
rarely supported PIDs should be sanity-checked against a known-good scanner.
"""

from __future__ import annotations

# pyright: reportMissingTypeStubs=false
from collections.abc import Callable
from typing import Any

from obd import OBDCommand
from obd.protocols import ECU
from obd.UnitsAndScaling import Unit

Decoded = Any


def _payload(messages: list[Any]) -> bytes:
    """Data bytes after the Mode 01 response header (0x41 + PID)."""
    return bytes(messages[0].data[2:])


def _u16(data: bytes, offset: int) -> int:
    return (data[offset] << 8) | data[offset + 1]


def _s16(data: bytes, offset: int) -> int:
    value = _u16(data, offset)
    return value - 0x10000 if value & 0x8000 else value


def _bit(mask: int, index: int) -> bool:
    return bool(mask & (1 << index))


def decode_supported_bitmask(messages: list[Any]) -> list[bool]:
    """Decode a 4-byte 'PIDs supported' bitmask into 32 booleans (MSB first)."""
    data = _payload(messages)[:4]
    bits: list[bool] = []
    for byte in data:
        bits.extend(bool(byte & (0x80 >> i)) for i in range(8))
    return bits


def decode_torque_percent(messages: list[Any]) -> Decoded:
    return (_payload(messages)[0] - 125) * Unit.percent


def decode_reference_torque(messages: list[Any]) -> Decoded:
    return _u16(_payload(messages), 0) * Unit.N * Unit.m


def decode_second_temp_sensor(messages: list[Any]) -> Decoded:
    """PIDs 0x67/0x68: A = support bits, B = sensor 1, C = sensor 2 (each -40 offset)."""
    data = _payload(messages)
    values: dict[str, Decoded] = {}
    if _bit(data[0], 0):
        values["S1"] = Unit.Quantity(data[1] - 40, Unit.celsius)
    if _bit(data[0], 1):
        values["S2"] = Unit.Quantity(data[2] - 40, Unit.celsius)
    return values


def decode_boost_pressure(messages: list[Any]) -> Decoded:
    """PID 0x70: commanded/actual boost for sensor A and B, 1/32 kPa per bit."""
    data = _payload(messages)
    values: dict[str, Decoded] = {}
    if _bit(data[0], 0):
        values["COMMANDED_A"] = _u16(data, 1) / 32.0 * Unit.kilopascal
    if _bit(data[0], 1):
        values["ACTUAL_A"] = _u16(data, 3) / 32.0 * Unit.kilopascal
    if _bit(data[0], 2):
        values["COMMANDED_B"] = _u16(data, 5) / 32.0 * Unit.kilopascal
    if _bit(data[0], 3):
        values["ACTUAL_B"] = _u16(data, 7) / 32.0 * Unit.kilopascal
    return values


def decode_exhaust_pressure(messages: list[Any]) -> Decoded:
    """PID 0x73: exhaust pressure bank 1/2, 0.01 kPa per bit."""
    data = _payload(messages)
    values: dict[str, Decoded] = {}
    if _bit(data[0], 0):
        values["B1"] = _u16(data, 1) * 0.01 * Unit.kilopascal
    if _bit(data[0], 1):
        values["B2"] = _u16(data, 3) * 0.01 * Unit.kilopascal
    return values


def decode_exhaust_temps(messages: list[Any]) -> Decoded:
    """PIDs 0x78/0x79: up to 4 exhaust gas temperatures, 0.1 degC per bit, -40 offset."""
    data = _payload(messages)
    values: dict[str, Decoded] = {}
    for index in range(4):
        if _bit(data[0], index):
            raw = _u16(data, 1 + index * 2)
            values[f"S{index + 1}"] = Unit.Quantity(raw / 10.0 - 40.0, Unit.celsius)
    return values


def decode_dpf_pressure(messages: list[Any]) -> Decoded:
    """PIDs 0x7A/0x7B: DPF delta (signed), inlet and outlet pressure, 0.01 kPa per bit."""
    data = _payload(messages)
    values: dict[str, Decoded] = {}
    if _bit(data[0], 0):
        values["DELTA"] = _s16(data, 1) * 0.01 * Unit.kilopascal
    if _bit(data[0], 1):
        values["INLET"] = _u16(data, 3) * 0.01 * Unit.kilopascal
    if _bit(data[0], 2):
        values["OUTLET"] = _u16(data, 5) * 0.01 * Unit.kilopascal
    return values


def decode_dpf_temperature(messages: list[Any]) -> Decoded:
    """PID 0x7C: DPF inlet/outlet temperature bank 1/2, 0.1 degC per bit, -40 offset."""
    data = _payload(messages)
    names = ["B1_INLET", "B1_OUTLET", "B2_INLET", "B2_OUTLET"]
    values: dict[str, Decoded] = {}
    for index, name in enumerate(names):
        if _bit(data[0], index):
            raw = _u16(data, 1 + index * 2)
            values[name] = Unit.Quantity(raw / 10.0 - 40.0, Unit.celsius)
    return values


def decode_nox(messages: list[Any]) -> Decoded:
    """PID 0x83: NOx concentration bank 1/2 sensor 1, ppm."""
    data = _payload(messages)
    values: dict[str, Decoded] = {}
    if _bit(data[0], 0):
        values["B1S1"] = _u16(data, 1) * Unit.ppm
    if _bit(data[0], 1):
        values["B2S1"] = _u16(data, 3) * Unit.ppm
    return values


def decode_manifold_surface_temp(messages: list[Any]) -> Decoded:
    return Unit.Quantity(_payload(messages)[0] - 40, Unit.celsius)


def decode_intake_manifold_pressure(messages: list[Any]) -> Decoded:
    """PID 0x87: intake manifold absolute pressure A/B, 1/32 kPa per bit."""
    data = _payload(messages)
    values: dict[str, Decoded] = {}
    if _bit(data[0], 0):
        values["A"] = _u16(data, 1) / 32.0 * Unit.kilopascal
    if _bit(data[0], 1):
        values["B"] = _u16(data, 3) / 32.0 * Unit.kilopascal
    return values


def decode_aftertreatment_status(messages: list[Any]) -> Decoded:
    """PID 0x8B: diesel aftertreatment status.

    B bit0 = DPF regeneration active, bit1 = active (1) / passive (0) regeneration,
    C = normalised trigger for DPF regeneration (0-100 %, a proxy for soot load),
    D,E = average time between regenerations (min), F,G = average distance (km).
    """
    data = _payload(messages)
    support = data[0]
    values: dict[str, Decoded] = {}
    if _bit(support, 0):
        values["DPF_REGEN_ACTIVE"] = 1 if _bit(data[1], 0) else 0
        values["DPF_REGEN_ACTIVE_TYPE"] = 1 if _bit(data[1], 1) else 0
    if _bit(support, 1):
        values["DPF_REGEN_TRIGGER"] = data[2] * 100.0 / 255.0 * Unit.percent
    if _bit(support, 2):
        values["AVG_TIME_BETWEEN_REGEN"] = _u16(data, 3) * Unit.minute
    if _bit(support, 3):
        values["AVG_DISTANCE_BETWEEN_REGEN"] = _u16(data, 5) * Unit.km
    return values


def decode_odometer(messages: list[Any]) -> Decoded:
    """PID 0xA6: odometer, 0.1 km per bit."""
    data = _payload(messages)
    raw = (data[0] << 24) | (data[1] << 16) | (data[2] << 8) | data[3]
    return raw / 10.0 * Unit.km


def _cmd(name: str, desc: str, pid: int, size: int, decoder: Callable[..., Any]) -> OBDCommand:
    command = f"01{pid:02X}".encode()
    # size counts the 2 header bytes (0x41 + PID) like python-obd's own commands
    return OBDCommand(name, desc, command, size + 2, decoder, ECU.ENGINE, True)


PID_BITMASK_COMMANDS: list[OBDCommand] = [
    _cmd("PIDS_D", "Supported PIDs [61-80]", 0x60, 4, decode_supported_bitmask),
    _cmd("PIDS_E", "Supported PIDs [81-A0]", 0x80, 4, decode_supported_bitmask),
    _cmd("PIDS_F", "Supported PIDs [A1-C0]", 0xA0, 4, decode_supported_bitmask),
]

EXTENDED_COMMANDS: list[OBDCommand] = [
    _cmd("DEMAND_TORQUE", "Driver's demand engine torque", 0x61, 1, decode_torque_percent),
    _cmd("ACTUAL_TORQUE", "Actual engine torque", 0x62, 1, decode_torque_percent),
    _cmd("REFERENCE_TORQUE", "Engine reference torque", 0x63, 2, decode_reference_torque),
    _cmd(
        "COOLANT_TEMP_2",
        "Engine coolant temperature (2 sensors)",
        0x67,
        3,
        decode_second_temp_sensor,
    ),
    _cmd("INTAKE_TEMP_2", "Intake air temperature (2 sensors)", 0x68, 3, decode_second_temp_sensor),
    _cmd("BOOST_PRESSURE", "Turbo boost pressure control", 0x70, 10, decode_boost_pressure),
    _cmd("EXHAUST_PRESSURE", "Exhaust pressure", 0x73, 5, decode_exhaust_pressure),
    _cmd("EGT_BANK1", "Exhaust gas temperature bank 1", 0x78, 9, decode_exhaust_temps),
    _cmd("EGT_BANK2", "Exhaust gas temperature bank 2", 0x79, 9, decode_exhaust_temps),
    _cmd("DPF_BANK1", "Diesel particulate filter bank 1", 0x7A, 7, decode_dpf_pressure),
    _cmd("DPF_BANK2", "Diesel particulate filter bank 2", 0x7B, 7, decode_dpf_pressure),
    _cmd("DPF_TEMP", "Diesel particulate filter temperature", 0x7C, 9, decode_dpf_temperature),
    _cmd("NOX_SENSOR", "NOx sensor concentration", 0x83, 5, decode_nox),
    _cmd(
        "MANIFOLD_SURFACE_TEMP",
        "Manifold surface temperature",
        0x84,
        1,
        decode_manifold_surface_temp,
    ),
    _cmd(
        "INTAKE_MANIFOLD_PRESSURE",
        "Intake manifold absolute pressure",
        0x87,
        5,
        decode_intake_manifold_pressure,
    ),
    _cmd(
        "DIESEL_AFTERTREATMENT",
        "Diesel aftertreatment status",
        0x8B,
        7,
        decode_aftertreatment_status,
    ),
    _cmd("ODOMETER", "Odometer", 0xA6, 4, decode_odometer),
]

EXTENDED_BY_PID: dict[int, OBDCommand] = {
    int(cmd.command[2:], 16): cmd for cmd in EXTENDED_COMMANDS
}


def bitmask_base_pid(command: OBDCommand) -> int:
    return int(command.command[2:], 16)
