"""Tests for the entity categories (Home Assistant's EntityCategory is stubbed)."""

import enum
import importlib.util
import sys
import types
from pathlib import Path


class EntityCategory(enum.StrEnum):
    CONFIG = "config"
    DIAGNOSTIC = "diagnostic"


_const = types.ModuleType("homeassistant.const")
_const.EntityCategory = EntityCategory
sys.modules.setdefault("homeassistant", types.ModuleType("homeassistant"))
sys.modules["homeassistant.const"] = _const

_PATH = Path(__file__).parents[1] / "custom_components/froeling_lambdatronic_modbus/entity_categories.py"
_SPEC = importlib.util.spec_from_file_location("entity_categories", _PATH)
categories = importlib.util.module_from_spec(_SPEC)
sys.modules["entity_categories"] = categories
_SPEC.loader.exec_module(categories)
category = categories.entity_category


def test_parameters_are_settings():
    assert category("hk1_frostschutztemperatur", {"type": "number", "register": 41039}) == "config"
    assert category("automatisch_zuenden", {"type": "select", "register": 40136}) == "config"
    assert category("start_der_1_pelletsbefuellung", {"type": "time", "register": 40321}) == "config"


def test_override_and_operating_mode_are_controls():
    assert category("hk1_betriebsart", {"type": "select", "register": 48047}) is None
    assert category("boiler_1_solltemperatur_externe_vorgabe", {"type": "number", "register": 48019}) is None


def test_counters_and_safety_inputs_are_diagnostics():
    assert category("betriebsstunden", {"type": "sensor", "register": 30063}) == "diagnostic"
    assert category("anzahl_brennerstarts", {"type": "sensor"}) == "diagnostic"
    assert category("resetierbarer_kg_zaehler", {"type": "sensor"}) == "diagnostic"
    assert category("stb", {"type": "binary_sensor_from_register"}) == "diagnostic"
    assert category("kessel_fehlerpuffer_2", {"type": "text"}) == "diagnostic"


def test_primary_sensors_stay_visible():
    assert category("kesseltemperatur", {"type": "sensor"}) is None
    assert category("pelletverbrauch_gesamt", {"type": "sensor"}) is None
    assert category("verbleibende_heizstunden_bis_zur_asche_entleeren_warnung", {"type": "sensor"}) is None
    assert category("kessel_fehlerpuffer_1", {"type": "text"}) is None
