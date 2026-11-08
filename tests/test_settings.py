from __future__ import annotations

import pytest

from open_mechanic.settings import DEFAULT_MODEL, load_settings

_ENV = (
    "OM_LANGUAGE",
    "OM_DISTANCE_UNIT",
    "OM_CURRENCY",
    "OM_COUNTRY",
    "OM_SCAN_MODEL",
    "ANTHROPIC_MODEL",
    "OM_EFFORT",
)


def test_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OM_LANGUAGE", "  ")

    settings = load_settings()

    assert settings.language == "de"
    assert settings.distance_unit == "km"
    assert settings.currency == "EUR"
    assert settings.country == "Deutschland"
    assert settings.model == DEFAULT_MODEL
    assert settings.effort == "high"


def test_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OM_LANGUAGE", "en")
    monkeypatch.setenv("OM_DISTANCE_UNIT", "mi")
    monkeypatch.setenv("OM_CURRENCY", "USD")
    monkeypatch.setenv("OM_COUNTRY", "USA")
    monkeypatch.setenv("ANTHROPIC_MODEL", "fallback-model")
    monkeypatch.setenv("OM_SCAN_MODEL", "scan-model")
    monkeypatch.setenv("OM_EFFORT", "max")

    settings = load_settings()

    assert (settings.language, settings.distance_unit, settings.currency) == ("en", "mi", "USD")
    assert settings.country == "USA"
    assert settings.model == "scan-model"
    assert settings.effort == "max"

    monkeypatch.delenv("OM_SCAN_MODEL")
    assert load_settings().model == "fallback-model"
