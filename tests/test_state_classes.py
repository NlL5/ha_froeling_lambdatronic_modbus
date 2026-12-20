"""Tests for the default state classes."""

import importlib.util
import re
from pathlib import Path

_DIR = Path(__file__).parents[1] / "custom_components/froeling_lambdatronic_modbus"
_SPEC = importlib.util.spec_from_file_location("state_classes", _DIR / "state_classes.py")
state_classes = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(state_classes)
default = state_classes.default_state_class


def test_measurements():
    assert default("aussentemperatur", {"type": "sensor", "unit": "°C"}) == "measurement"
    assert default("puffer_1_ladezustand", {"type": "sensor", "unit": "%"}) == "measurement"
    assert default("verbleibende_heizstunden_bis_zur_asche_entleeren_warnung", {"type": "sensor", "unit": "h"}) == "measurement"


def test_counters():
    assert default("betriebsstunden", {"type": "sensor", "unit": "h"}) == "total_increasing"
    assert default("stunden_seit_letzter_wartung", {"type": "sensor", "unit": "h"}) == "total_increasing"
    assert default("resetierbarer_kg_zaehler", {"type": "sensor", "unit": "kg"}) == "total_increasing"
    assert default("anzahl_brennerstarts", {"type": "sensor"}) == "total_increasing"


def test_no_statistics_for_text():
    assert default("kesselzustand", {"type": "text"}) is None
    assert default("tuerkontakt", {"type": "binary_sensor_from_register"}) is None


def test_every_numeric_sensor_definition_gets_a_state_class():
    # Parse the definitions without importing Home Assistant
    source = (_DIR / "entity_definitions.py").read_text()
    for entity_id, body in re.findall(r'\n        "([a-z0-9_]+)": \{(.*?)\n        \}', source, re.S):
        if '"type": "sensor"' in body and '"unit"' in body and '"state_class"' not in body:
            assert default(entity_id, {"type": "sensor", "unit": "x"}) is not None, entity_id
