from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from open_mechanic import pid_packs
from open_mechanic.pid_packs import PackError, compile_formula, load_packs, parse_pack


def _vars(*values: int) -> dict[str, float]:
    return {chr(ord("A") + i): float(v) for i, v in enumerate(values)}


@pytest.mark.parametrize(
    ("formula", "values", "expected"),
    [
        ("(A*256+B)/100", (1, 44), 3.0),
        ("A-B", (5, 7), -2.0),
        ("-A", (3,), -3.0),
        ("A//2 + A%2", (5,), 3.0),
        ("A & 0x0F", (0xAB,), 11.0),
        ("A | 1", (2,), 3.0),
        ("A >> 4", (0xF0,), 15.0),
        ("A << 1", (3,), 6.0),
        ("max(A, B) + min(A, B) + abs(-1)", (2, 9), 12.0),
        ("signed16(A*256+B)", (0xFF, 0xFE), -2.0),
        ("signed16(A*256+B)", (0x00, 0x05), 5.0),
        ("signed8(A)", (0xFF,), -1.0),
        ("signed8(A)", (0x05,), 5.0),
        ("1.5 * A", (2,), 3.0),
    ],
)
def test_compile_formula_evaluates(formula: str, values: tuple[int, ...], expected: float) -> None:
    assert compile_formula(formula)(_vars(*values)) == expected


def test_compile_formula_allows_probe_division_by_zero() -> None:
    evaluate = compile_formula("10 / (A - 1)")
    assert evaluate(_vars(3)) == 5.0


@pytest.mark.parametrize(
    "formula",
    ["A +", "__import__('os')", "A ** 2", "open(A)", "max(A, key=B)", "'x'", "A.real", "AB"],
)
def test_compile_formula_rejects_unsafe_or_invalid(formula: str) -> None:
    with pytest.raises(PackError):
        compile_formula(formula)


def test_unknown_byte_at_runtime() -> None:
    evaluate = compile_formula("A + C")
    with pytest.raises(PackError, match="Unknown byte"):
        evaluate(_vars(1))


def _pack(**overrides: object) -> dict[str, object]:
    sensor: dict[str, object] = {
        "name": "DPF_SOOT_MASS",
        "label": "DPF Russmasse",
        "pid": "1a2b",
        "formula": "(A*256+B)/100",
        "unit": "g",
    }
    sensor.update(overrides)
    return {"name": "Test pack", "sensors": [sensor]}


def test_parse_pack_defaults_and_command_decoding() -> None:
    (sensor,) = parse_pack(_pack(), "test.json")
    assert sensor.header == "7E0"
    assert sensor.mode == "22"
    assert sensor.pid == "1A2B"
    assert sensor.unit == "g"
    assert sensor.pack == "Test pack"

    command = sensor.to_command()
    assert command.command == b"221A2B"
    assert command.header == b"7E0"
    value = command.decode([SimpleNamespace(data=bytearray([0x62, 0x1A, 0x2B, 0x01, 0x2C]))])
    assert value == 3.0


def test_parse_pack_optional_fields() -> None:
    payload = _pack(unit="", label="", header="7e1", mode="21")
    payload.pop("name")
    (sensor,) = parse_pack(payload, "file.json")
    assert sensor.unit is None
    assert sensor.label == "DPF_SOOT_MASS"
    assert sensor.header == "7E1"
    assert sensor.pack == "file.json"


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ([], "JSON object"),
        ({"sensors": "x"}, "must be a list"),
        ({"sensors": ["x"]}, "must be an object"),
        (_pack(name="lower"), "UPPER_SNAKE_CASE"),
        (_pack(formula=None), "formula is required"),
        (_pack(pid="ABC"), "pid must be"),
        (_pack(pid="ZZ"), "pid must be"),
        (_pack(pid=12), "pid must be"),
        (_pack(header=""), "header must be"),
        (_pack(header="7E"), "header must be"),
    ],
)
def test_parse_pack_validation(payload: object, message: str) -> None:
    with pytest.raises(PackError, match=message):
        parse_pack(payload, "bad.json")


def test_load_packs_skips_broken_files(tmp_path: Path) -> None:
    (tmp_path / "a_good.json").write_text(json.dumps(_pack()), encoding="utf-8")
    (tmp_path / "b_bad.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "c_invalid.json").write_text(json.dumps(_pack(pid="X")), encoding="utf-8")
    (tmp_path / "ignored.txt").write_text("x", encoding="utf-8")

    sensors = load_packs(tmp_path)

    assert [s.name for s in sensors] == ["DPF_SOOT_MASS"]


def test_load_packs_default_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert load_packs() == []
    pid_packs.PID_PACKS_DIR.mkdir(parents=True)
    (pid_packs.PID_PACKS_DIR / "p.json").write_text(json.dumps(_pack()), encoding="utf-8")
    assert len(load_packs()) == 1
