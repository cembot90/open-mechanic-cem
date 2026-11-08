"""Discover and read *every* sensor the vehicle supports.

Instead of a fixed list of 13 PIDs, the full scan asks the ECU which PIDs it
supports and reads all of them:

* standard Mode 01 PIDs known to python-obd (0x01-0x5F),
* extended standard PIDs 0x60-0xA6 (DPF, EGT, boost, NOx, odometer...),
* manufacturer-specific PIDs from user sensor packs (Mode 22).

There is no "25 sensors at once" limit: the adapter answers one request at a
time anyway, so more sensors only make one sweep take a little longer.
"""

from __future__ import annotations

# pyright: reportMissingTypeStubs=false
import logging
from dataclasses import dataclass
from typing import Any

from obd import OBDCommand

from open_mechanic.extended_pids import (
    EXTENDED_BY_PID,
    PID_BITMASK_COMMANDS,
    bitmask_base_pid,
)
from open_mechanic.pid_packs import PackSensor

logger = logging.getLogger(__name__)

# Mode 01 commands that are bitfields / metadata rather than sensor values.
SKIPPED_STANDARD: frozenset[str] = frozenset(
    {
        "PIDS_A",
        "PIDS_B",
        "PIDS_C",
        "STATUS",
        "STATUS_DRIVE_CYCLE",
        "FREEZE_DTC",
        "O2_SENSORS",
        "O2_SENSORS_ALT",
    }
)

# Short German labels for the most common sensors; everything else falls back
# to the command description from python-obd.
LABELS_DE: dict[str, str] = {
    "RPM": "Drehzahl",
    "SPEED": "Geschwindigkeit",
    "COOLANT_TEMP": "Kühlmitteltemperatur",
    "INTAKE_TEMP": "Ansauglufttemperatur",
    "MAF": "Luftmassenmesser",
    "THROTTLE_POS": "Drosselklappe",
    "ENGINE_LOAD": "Motorlast",
    "SHORT_FUEL_TRIM_1": "Kurzzeit-Gemischanpassung B1",
    "LONG_FUEL_TRIM_1": "Langzeit-Gemischanpassung B1",
    "CONTROL_MODULE_VOLTAGE": "Bordspannung (Steuergerät)",
    "INTAKE_PRESSURE": "Saugrohrdruck",
    "FUEL_RAIL_PRESSURE_DIRECT": "Raildruck",
    "FUEL_RAIL_PRESSURE_ABS": "Raildruck (absolut)",
    "COMMANDED_EGR": "AGR Soll",
    "EGR_ERROR": "AGR Abweichung",
    "BAROMETRIC_PRESSURE": "Luftdruck",
    "AMBIANT_AIR_TEMP": "Außentemperatur",
    "OIL_TEMP": "Öltemperatur",
    "FUEL_RATE": "Kraftstoffverbrauch",
    "FUEL_LEVEL": "Tankfüllstand",
    "RUN_TIME": "Laufzeit seit Start",
    "DISTANCE_SINCE_DTC_CLEAR": "Strecke seit Fehlerlöschung",
    "DISTANCE_W_MIL": "Strecke mit MIL an",
    "WARMUPS_SINCE_DTC_CLEAR": "Warmläufe seit Fehlerlöschung",
    "BOOST_PRESSURE_ACTUAL_A": "Ladedruck Ist",
    "BOOST_PRESSURE_COMMANDED_A": "Ladedruck Soll",
    "DPF_BANK1_DELTA": "DPF Differenzdruck",
    "DPF_BANK1_INLET": "DPF Eingangsdruck",
    "DPF_BANK1_OUTLET": "DPF Ausgangsdruck",
    "DPF_TEMP_B1_INLET": "DPF Temperatur vor Filter",
    "DPF_TEMP_B1_OUTLET": "DPF Temperatur nach Filter",
    "DIESEL_AFTERTREATMENT_DPF_REGEN_ACTIVE": "DPF Regeneration aktiv",
    "DIESEL_AFTERTREATMENT_DPF_REGEN_TRIGGER": "DPF Regenerations-Trigger (≈ Beladung)",
    "DIESEL_AFTERTREATMENT_AVG_DISTANCE_BETWEEN_REGEN": "Ø Strecke zwischen Regenerationen",
    "EGT_BANK1_S1": "Abgastemperatur B1 S1",
    "EGT_BANK1_S2": "Abgastemperatur B1 S2",
    "NOX_SENSOR_B1S1": "NOx Sensor B1S1",
    "ODOMETER": "Kilometerstand",
}


@dataclass(frozen=True)
class SensorDef:
    name: str
    description: str
    command: OBDCommand
    source: str
    unit: str | None = None


@dataclass(frozen=True)
class Reading:
    value: float | str
    unit: str | None


def label_for(channel: str, fallback: str | None = None) -> str:
    return LABELS_DE.get(channel, fallback or channel.replace("_", " ").title())


def _is_null(response: Any) -> bool:
    return response is None or response.is_null() or response.value is None


def _query(conn: Any, command: OBDCommand) -> Any:
    try:
        return conn.query(command, force=True)
    except Exception as exc:
        logger.debug("Query %s failed: %s", command.name, exc)
        return None


def discover_extended(conn: Any) -> list[SensorDef]:
    """Walk the 0x60/0x80/0xA0 support bitmasks and return supported extended PIDs."""
    found: list[SensorDef] = []
    for bitmask_cmd in PID_BITMASK_COMMANDS:
        response = _query(conn, bitmask_cmd)
        if _is_null(response):
            break
        bits: list[bool] = list(response.value)
        base = bitmask_base_pid(bitmask_cmd)
        for index, supported in enumerate(bits):
            command = EXTENDED_BY_PID.get(base + index + 1)
            if supported and command is not None:
                found.append(SensorDef(command.name, command.desc, command, "extended"))
        if len(bits) < 32 or not bits[31]:
            break  # the next bitmask PID is not supported
    return found


def discover_packs(conn: Any, packs: list[PackSensor]) -> list[SensorDef]:
    """Probe each pack sensor once; keep the ones the vehicle answers."""
    found: list[SensorDef] = []
    for sensor in packs:
        command = sensor.to_command()
        if _is_null(_query(conn, command)):
            logger.info("Pack sensor %s (%s) not answered - skipped", sensor.name, sensor.pack)
            continue
        found.append(SensorDef(sensor.name, sensor.label, command, sensor.pack, sensor.unit))
    return found


def discover_sensors(conn: Any, packs: list[PackSensor] | None = None) -> list[SensorDef]:
    standard = sorted(
        (
            cmd
            for cmd in conn.supported_commands
            if getattr(cmd, "mode", None) == 1 and cmd.name not in SKIPPED_STANDARD
        ),
        key=lambda cmd: (cmd.pid or 0, cmd.name),
    )
    sensors = [SensorDef(cmd.name, cmd.desc, cmd, "standard") for cmd in standard]
    sensors.extend(discover_extended(conn))
    if packs:
        sensors.extend(discover_packs(conn, packs))
    return sensors


def normalize_value(raw: Any, unit_override: str | None = None) -> Reading:
    magnitude = getattr(raw, "magnitude", None)
    if magnitude is not None and isinstance(magnitude, int | float):
        units = getattr(raw, "units", None)
        unit = unit_override or (str(units) if units is not None else None)
        return Reading(round(float(magnitude), 4), _short_unit(unit))
    if isinstance(raw, bool):
        return Reading(1.0 if raw else 0.0, unit_override)
    if isinstance(raw, int | float):
        return Reading(round(float(raw), 4), unit_override)
    text = str(raw)
    return Reading(text if len(text) <= 80 else text[:77] + "...", unit_override)


_UNIT_SHORT: dict[str, str] = {
    "revolutions_per_minute": "rpm",
    "kilometer_per_hour": "km/h",
    "degree_Celsius": "°C",
    "percent": "%",
    "kilopascal": "kPa",
    "volt": "V",
    "gram / second": "g/s",
    "gps": "g/s",
    "kilometer": "km",
    "second": "s",
    "minute": "min",
    "liter / hour": "l/h",
    "meter * newton": "Nm",
    "degree": "°",
    "pascal": "Pa",
    "milliampere": "mA",
    "count": "",
}


def _short_unit(unit: str | None) -> str | None:
    if unit is None:
        return None
    short = _UNIT_SHORT.get(unit, unit)
    return short or None


def read_sensor(conn: Any, sensor: SensorDef) -> dict[str, Reading]:
    response = _query(conn, sensor.command)
    if _is_null(response):
        return {}
    value = response.value
    if isinstance(value, dict):
        return {
            f"{sensor.name}_{key}": normalize_value(item, sensor.unit)
            for key, item in value.items()
        }
    return {sensor.name: normalize_value(value, sensor.unit)}


def read_all(conn: Any, sensors: list[SensorDef]) -> dict[str, Reading]:
    readings: dict[str, Reading] = {}
    for sensor in sensors:
        readings.update(read_sensor(conn, sensor))
    return readings
