from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import obd

from open_mechanic import sensors
from open_mechanic.extended_pids import EXTENDED_BY_PID
from open_mechanic.pid_packs import PackSensor
from open_mechanic.sensors import (
    Reading,
    SensorDef,
    discover_extended,
    discover_packs,
    discover_sensors,
    label_for,
    normalize_value,
    read_all,
    read_sensor,
)
from open_mechanic.simulator import SimulatedOBD


class _Resp:
    def __init__(self, value: Any) -> None:
        self.value = value

    def is_null(self) -> bool:
        return self.value is None


class _Conn:
    def __init__(self, answers: dict[str, Any], supported: set[Any] | None = None) -> None:
        self.answers = answers
        self.supported_commands = supported or set()
        self.queries: list[str] = []

    def query(self, cmd: Any, force: bool = False) -> Any:
        self.queries.append(cmd.name)
        answer = self.answers.get(cmd.name)
        if isinstance(answer, Exception):
            raise answer
        return _Resp(answer)


def test_label_for() -> None:
    assert label_for("RPM") == "Drehzahl"
    assert label_for("FOO_BAR") == "Foo Bar"
    assert label_for("FOO_BAR", "Fallback") == "Fallback"


def test_normalize_value_variants() -> None:
    assert normalize_value(obd.Unit.Quantity(12.345678, obd.Unit.kph)) == Reading(12.3457, "km/h")
    assert normalize_value(5 * obd.Unit.count) == Reading(5.0, None)
    assert normalize_value(3 * obd.Unit.kilopascal, "bar") == Reading(3.0, "bar")
    assert normalize_value(1 * obd.Unit.parsec).unit == "parsec"
    assert normalize_value(True) == Reading(1.0, None)
    assert normalize_value(False, "x") == Reading(0.0, "x")
    assert normalize_value(7) == Reading(7.0, None)
    assert normalize_value("Diesel") == Reading("Diesel", None)
    long_text = normalize_value("x" * 100)
    assert isinstance(long_text.value, str) and long_text.value.endswith("...")
    assert len(long_text.value) == 80
    no_units = SimpleNamespace(magnitude=2.0)
    assert normalize_value(no_units) == Reading(2.0, None)


def test_discover_extended_walks_bitmasks() -> None:
    first = [False] * 32
    first[0x7A - 0x60 - 1] = True  # DPF_BANK1
    first[0x61 - 0x60 - 1] = True  # DEMAND_TORQUE
    first[0x7F - 0x60 - 1] = True  # unknown to us -> ignored
    first[31] = True  # next bitmask supported
    second = [False] * 32
    second[0x8B - 0x80 - 1] = True
    conn = _Conn({"PIDS_D": first, "PIDS_E": second})

    found = discover_extended(conn)

    assert [s.name for s in found] == ["DEMAND_TORQUE", "DPF_BANK1", "DIESEL_AFTERTREATMENT"]
    assert conn.queries == ["PIDS_D", "PIDS_E"]


def test_discover_extended_stops_on_null_and_error() -> None:
    assert discover_extended(_Conn({})) == []
    assert discover_extended(_Conn({"PIDS_D": RuntimeError("boom")})) == []
    short = _Conn({"PIDS_D": [True] * 4, "PIDS_E": [True] * 32})
    found = discover_extended(short)
    assert [s.name for s in found] == ["DEMAND_TORQUE", "ACTUAL_TORQUE", "REFERENCE_TORQUE"]
    assert short.queries == ["PIDS_D"]


def test_discover_packs_keeps_answered_sensors() -> None:
    good = PackSensor("GOOD", "Good", "7E0", "22", "1234", "A", "g", "pack")
    bad = PackSensor("BAD", "Bad", "7E0", "22", "5678", "A", None, "pack")
    conn = _Conn({"GOOD": 1.0})

    found = discover_packs(conn, [good, bad])

    assert [(s.name, s.source, s.unit) for s in found] == [("GOOD", "pack", "g")]


def test_discover_sensors_combines_sources() -> None:
    conn = SimulatedOBD("dpf")
    pack = PackSensor("NOPE", "Nope", "7E0", "22", "1234", "A", None, "pack")

    found = discover_sensors(conn, [pack])
    names = [s.name for s in found]

    assert "RPM" in names
    assert "DPF_BANK1" in names
    assert "STATUS" not in names
    assert "NOPE" not in names
    assert {s.source for s in found} == {"standard", "extended"}
    assert discover_sensors(conn) == found


def test_read_sensor_flattens_dicts_and_skips_null() -> None:
    cmd = EXTENDED_BY_PID[0x7A]
    dict_sensor = SensorDef("DPF_BANK1", "DPF", cmd, "extended")
    conn = _Conn({"DPF_BANK1": {"DELTA": 2 * obd.Unit.kilopascal}})
    assert read_sensor(conn, dict_sensor) == {"DPF_BANK1_DELTA": Reading(2.0, "kPa")}
    assert read_sensor(_Conn({}), dict_sensor) == {}

    rpm = SensorDef("RPM", "rpm", obd.commands.RPM, "standard")
    readings = read_all(_Conn({"RPM": 800 * obd.Unit.rpm}), [rpm, dict_sensor])
    assert readings == {"RPM": Reading(800.0, "rpm")}


def test_short_unit_mapping() -> None:
    assert sensors._short_unit(None) is None
    assert sensors._short_unit("count") is None
    assert sensors._short_unit("gps") == "g/s"
    assert sensors._short_unit("furlong") == "furlong"
