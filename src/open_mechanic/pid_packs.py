"""User-defined sensor packs for manufacturer-specific PIDs (e.g. Mode 22).

Values like DPF soot mass, regeneration counters or AdBlue level are usually
not part of the OBD-II standard. Every manufacturer exposes them under its own
Mode 22 identifiers. A *pack* is a small JSON file describing such PIDs, so
they can be added without touching code::

    {
      "name": "Mein Auto - Diesel",
      "sensors": [
        {
          "name": "DPF_SOOT_MASS",
          "label": "DPF Russmasse",
          "header": "7E0",
          "mode": "22",
          "pid": "XXXX",
          "formula": "(A*256+B)/100",
          "unit": "g"
        }
      ]
    }

``A``, ``B``, ``C``... are the data bytes after the response header. Formulas are
evaluated by a tiny whitelisted arithmetic evaluator - never with ``eval``.
Packs are read from ``local_data/pid_packs/*.json``.
"""

from __future__ import annotations

# pyright: reportMissingTypeStubs=false
import ast
import contextlib
import json
import logging
import operator
import re
import string
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from obd import OBDCommand
from obd.protocols import ECU

from open_mechanic.local_store import LOCAL_DATA_DIR

logger = logging.getLogger(__name__)

PID_PACKS_DIR = LOCAL_DATA_DIR / "pid_packs"
_HEX_RE = re.compile(r"^[0-9A-Fa-f]+$")
_NAME_RE = re.compile(r"^[A-Z0-9_]+$")
_BYTE_NAMES = list(string.ascii_uppercase)

_BIN_OPS: dict[type[ast.operator], Callable[[float, float], float]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.BitAnd: lambda a, b: float(int(a) & int(b)),
    ast.BitOr: lambda a, b: float(int(a) | int(b)),
    ast.RShift: lambda a, b: float(int(a) >> int(b)),
    ast.LShift: lambda a, b: float(int(a) << int(b)),
}
_FUNCS: dict[str, Callable[..., float]] = {
    "min": min,
    "max": max,
    "abs": abs,
    "signed16": lambda value: float(int(value) - 0x10000 if int(value) & 0x8000 else int(value)),
    "signed8": lambda value: float(int(value) - 0x100 if int(value) & 0x80 else int(value)),
}


class PackError(ValueError):
    """Raised for invalid pack definitions or formulas."""


def compile_formula(formula: str) -> Callable[[dict[str, float]], float]:
    """Validate *formula* and return a function evaluating it for a byte mapping."""
    try:
        tree = ast.parse(formula, mode="eval")
    except SyntaxError as exc:
        raise PackError(f"Invalid formula {formula!r}: {exc.msg}") from exc

    def evaluate(node: ast.AST, variables: dict[str, float]) -> float:
        if isinstance(node, ast.Expression):
            return evaluate(node.body, variables)
        if isinstance(node, ast.Constant) and isinstance(node.value, int | float):
            return float(node.value)
        if isinstance(node, ast.Name):
            if node.id not in variables:
                raise PackError(f"Unknown byte {node.id!r} in formula {formula!r}")
            return variables[node.id]
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -evaluate(node.operand, variables)
        if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
            return _BIN_OPS[type(node.op)](
                evaluate(node.left, variables), evaluate(node.right, variables)
            )
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in _FUNCS
            and not node.keywords
        ):
            return float(_FUNCS[node.func.id](*(evaluate(arg, variables) for arg in node.args)))
        raise PackError(f"Unsupported expression in formula {formula!r}")

    # Validate structure once with probe bytes so broken formulas fail at load time.
    probe = dict.fromkeys(_BYTE_NAMES, 1.0)
    with contextlib.suppress(ZeroDivisionError):  # only the probe values divide by zero
        evaluate(tree, probe)
    return lambda variables: evaluate(tree, variables)


@dataclass(frozen=True)
class PackSensor:
    name: str
    label: str
    header: str
    mode: str
    pid: str
    formula: str
    unit: str | None
    pack: str

    def to_command(self) -> OBDCommand:
        evaluate = compile_formula(self.formula)
        prefix_len = 1 + len(self.pid) // 2  # response mode byte + echoed PID bytes

        def decoder(messages: list[Any]) -> float:
            data = bytes(messages[0].data[prefix_len:])
            variables = {_BYTE_NAMES[i]: float(b) for i, b in enumerate(data[:26])}
            return evaluate(variables)

        return OBDCommand(
            self.name,
            self.label,
            f"{self.mode}{self.pid}".upper().encode(),
            0,
            decoder,
            ECU.ALL,
            False,
            self.header.upper().encode(),
        )


def _require_hex(value: object, field: str, sensor: str) -> str:
    if not isinstance(value, str) or not _HEX_RE.match(value) or len(value) % 2:
        raise PackError(f"Sensor {sensor!r}: {field} must be an even-length hex string")
    return value.upper()


def _require_header(value: object, sensor: str) -> str:
    # CAN headers are 3 hex digits (11-bit, e.g. 7E0) or 6/8 digits (29-bit).
    if not isinstance(value, str) or not _HEX_RE.match(value) or len(value) not in {3, 6, 8}:
        raise PackError(f"Sensor {sensor!r}: header must be 3, 6 or 8 hex digits")
    return value.upper()


def parse_pack(payload: object, source: str) -> list[PackSensor]:
    if not isinstance(payload, dict):
        raise PackError(f"{source}: pack must be a JSON object")
    pack_name = str(payload.get("name") or source)
    raw_sensors = payload.get("sensors")
    if not isinstance(raw_sensors, list):
        raise PackError(f"{source}: 'sensors' must be a list")

    sensors: list[PackSensor] = []
    for raw in raw_sensors:
        if not isinstance(raw, dict):
            raise PackError(f"{source}: every sensor must be an object")
        name = raw.get("name")
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise PackError(f"{source}: sensor name must be UPPER_SNAKE_CASE, got {name!r}")
        formula = raw.get("formula")
        if not isinstance(formula, str):
            raise PackError(f"Sensor {name!r}: formula is required")
        compile_formula(formula)
        unit = raw.get("unit")
        sensors.append(
            PackSensor(
                name=name,
                label=str(raw.get("label") or name),
                header=_require_header(raw.get("header", "7E0"), name),
                mode=_require_hex(raw.get("mode", "22"), "mode", name),
                pid=_require_hex(raw.get("pid"), "pid", name),
                formula=formula,
                unit=unit if isinstance(unit, str) and unit else None,
                pack=pack_name,
            )
        )
    return sensors


def load_packs(directory: Path | None = None) -> list[PackSensor]:
    """Load every ``*.json`` pack; broken packs are skipped with a warning."""
    folder = directory if directory is not None else PID_PACKS_DIR
    sensors: list[PackSensor] = []
    for path in sorted(folder.glob("*.json")):
        try:
            sensors.extend(parse_pack(json.loads(path.read_text(encoding="utf-8")), path.name))
        except (OSError, json.JSONDecodeError, PackError) as exc:
            logger.warning("Skipping sensor pack %s: %s", path, exc)
    return sensors


def raw_command(header: str, mode: str, pid: str) -> OBDCommand:
    """A command returning the raw data bytes after the response header - for pid-test."""
    prefix_len = 1 + len(pid) // 2

    def decoder(messages: list[Any]) -> bytes:
        return bytes(messages[0].data[prefix_len:])

    return OBDCommand(
        f"RAW_{mode}{pid}".upper(),
        "Raw PID probe",
        f"{mode}{pid}".upper().encode(),
        0,
        decoder,
        ECU.ALL,
        False,
        header.upper().encode(),
    )


def byte_variables(data: bytes) -> dict[str, float]:
    return {_BYTE_NAMES[i]: float(b) for i, b in enumerate(data[:26])}
