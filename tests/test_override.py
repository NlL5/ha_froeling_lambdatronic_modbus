"""Tests for the setpoint override logic (no Home Assistant needed)."""

import importlib.util
import sys
from pathlib import Path

_PATH = Path(__file__).parents[1] / "custom_components/froeling_lambdatronic_modbus/override.py"
_SPEC = importlib.util.spec_from_file_location("override", _PATH)
override = importlib.util.module_from_spec(_SPEC)
# Dataclasses look the module up in sys.modules
sys.modules["override"] = override
_SPEC.loader.exec_module(override)

OUTSIDE = override.OUTSIDE_TEMPERATURE_REGISTER


def readings(outside=4.5, mode=1, limit=18.0, setback_limit=12.0, desired=56.0):
    """Controller settings of one heating circuit and one tank (values of a PE1)."""
    return {
        OUTSIDE: int(outside * 2) & 0xFFFF,
        48047: mode,
        41032: 60,  # 30 °C flow at +10 °C outside
        41033: 80,  # 40 °C flow at -10 °C outside
        41034: 24,  # 12 K setback reduction
        41035: 90,  # 45 °C maximum flow temperature
        41037: int(limit * 2),
        41038: int(setback_limit * 2),
        41632: int(desired * 2),
    }


def state(circuit_mode="automatik", flow=45.0, boiler_mode="automatik", target=65.0):
    s = override.OverrideState()
    s.circuits[1] = override.CircuitOverride(circuit_mode, flow)
    s.boilers[1] = override.BoilerOverride(boiler_mode, target)
    return s


def test_inactive_when_everything_automatic():
    assert not state().active
    assert state(boiler_mode="laden").active


def test_charge_boiler_only_keeps_circuit_automatic():
    writes = override.compute_writes(state(boiler_mode="laden"), [1], [1], readings())
    assert writes == {48001: 0, 48029: 1, 48019: 130}


def test_automatic_tank_uses_desired_temperature():
    writes = override.compute_writes(state(circuit_mode="aus"), [1], [1], readings())
    assert writes == {48001: 0, 48029: 0, 48019: 112}


def test_fixed_flow_temperature():
    writes = override.compute_writes(state(circuit_mode="vorlauf_fest", flow=42.5), [1], [1], readings())
    assert writes[48001] == 85 and writes[48029] == 1


def test_heating_limit_switches_release_off():
    writes = override.compute_writes(state(boiler_mode="laden"), [1], [1], readings(outside=20))
    assert writes[48029] == 0


def test_heating_limit_hysteresis():
    s = state(boiler_mode="laden")
    # At 18.2 °C the release stays on if it was on and stays off if it was off
    on = override.compute_writes(s, [1], [1], readings(outside=18.2), {48029: 1})
    off = override.compute_writes(s, [1], [1], readings(outside=18.2), {48029: 0})
    assert on[48029] == 1 and off[48029] == 0


def test_setback_mode_uses_setback_limit():
    writes = override.compute_writes(state(boiler_mode="laden"), [1], [1], readings(outside=14, mode=4))
    assert writes[48029] == 0
    writes = override.compute_writes(state(boiler_mode="laden"), [1], [1], readings(outside=14, mode=1))
    assert writes[48029] == 1


def test_operating_mode_off_releases_nothing():
    for mode in (0, 11):
        writes = override.compute_writes(state(boiler_mode="laden"), [1], [1], readings(mode=mode))
        assert writes[48029] == 0


def test_negative_outside_temperature():
    writes = override.compute_writes(state(boiler_mode="laden"), [1], [1], readings(outside=-7.5))
    assert writes[48029] == 1


def test_missing_readings_keep_circuit_available():
    writes = override.compute_writes(state(boiler_mode="laden"), [1], [1], {})
    assert writes[48029] == 1


def test_second_circuit_and_tank_registers():
    s = override.OverrideState()
    s.circuits[2] = override.CircuitOverride("vorlauf_fest", 50)
    s.boilers[2] = override.BoilerOverride("nicht_laden")
    writes = override.compute_writes(s, [2], [2], {})
    assert writes == {48002: 100, 48030: 1, 48020: 0}


def test_charge_finished():
    once = override.BoilerOverride("laden", 60, until_reached=True)
    assert override.charge_finished(once, 120)
    assert not override.charge_finished(once, 118)
    assert not override.charge_finished(override.BoilerOverride("laden", 60), 130)


def test_installed_detection():
    assert override.is_installed(55)
    assert not override.is_installed(0)
    assert not override.is_installed(254)
    assert not override.is_installed(None)


def test_state_roundtrip():
    s = state(circuit_mode="vorlauf_fest", boiler_mode="laden")
    s.boilers[1].until_reached = True
    restored = override.OverrideState.from_dict(s.as_dict())
    assert restored == s
    broken = override.OverrideState.from_dict({"circuits": {"1": {"mode": "x", "flow_temperature": 40}}})
    assert broken.circuits[1].mode == "automatik"


def test_charge_raises_setpoint_until_the_pump_runs():
    # Tank at 49.5 °C, desired 56, reload below 48 -> hysteresis 8 K. A
    # setpoint of 53 would only start charging below 45 °C.
    assert override.boiler_charge_setpoint(53, 49.5, False, 56, 48) == 58.5
    # Once the pump runs, the target is the stop temperature
    assert override.boiler_charge_setpoint(53, 49.5, True, 56, 48) == 53
    # Never above the highest accepted setpoint (such a charge cannot start,
    # see test_charge_blocked_when_tank_too_warm)
    assert override.boiler_charge_setpoint(60, 58, False, 56, 48) == 65
    # Target already reached
    assert override.boiler_charge_setpoint(53, 53, False, 56, 48) == 53
    # Targets above the highest accepted setpoint are limited
    assert override.boiler_charge_setpoint(70, 50, True, 56, 48) == 65


def test_charge_mode_recharges_only_below_hysteresis():
    assert override.boiler_charge_setpoint(55, 54.5, False, 56, 48, 1.0) == 55
    assert override.boiler_charge_setpoint(55, 53.5, False, 56, 48, 1.0) == 62.5


def test_compute_writes_starts_charge():
    s = state(boiler_mode="laden", target=53)
    s.boilers[1].until_reached = True
    r = readings() | {31631: 99, 31633: 0, 41633: 96}
    assert override.compute_writes(s, [1], [1], r)[48019] == 117
    r[31633] = 100
    assert override.compute_writes(s, [1], [1], r)[48019] == 106


def test_classify_circuit():
    r = readings(outside=5.5)
    # Curve at 5.5 °C: 30 + 4.5 * 0.5 = 32.25 °C, setback 20.25 °C
    assert override.classify_circuit(r, 1, 64) == "heizen"
    assert override.classify_circuit(r, 1, 40) == "absenken"
    assert override.classify_circuit(r, 1, 0) == "aus"
    # Idle because it is warmer than the heating limit
    assert override.classify_circuit(readings(outside=19), 1, 0) == "heizen"
    # Unknown setpoint or settings: cannot tell
    assert override.classify_circuit(r, 1, None) is None
    assert override.classify_circuit({OUTSIDE: 9}, 1, 40) is None


def test_idle_circuit_stays_idle_during_override():
    s = state(boiler_mode="laden")
    writes = override.compute_writes(s, [1], [1], readings(), phases={1: "aus"})
    assert writes[48001] == 0 and writes[48029] == 0
    writes = override.compute_writes(s, [1], [1], readings(), phases={1: "heizen"})
    assert writes[48001] == 0 and writes[48029] == 1


def test_setback_circuit_gets_reduced_flow_temperature():
    s = state(boiler_mode="laden")
    writes = override.compute_writes(s, [1], [1], readings(outside=5.5), phases={1: "absenken"})
    # 32.25 - 12 = 20.25 °C, rounded to 0.5 K
    assert writes[48001] == 40 and writes[48029] == 1
    # Setback heating limit 12 °C
    writes = override.compute_writes(s, [1], [1], readings(outside=14), phases={1: "absenken"})
    assert writes[48029] == 0


def test_operating_mode_overrides_phase():
    s = state(boiler_mode="laden")
    # Dauerabsenken: setback even if the circuit was heating
    writes = override.compute_writes(s, [1], [1], readings(outside=5.5, mode=4), phases={1: "heizen"})
    assert writes[48001] == 40
    # Partybetrieb: heating even if the circuit was in setback mode
    writes = override.compute_writes(s, [1], [1], readings(outside=5.5, mode=5), phases={1: "absenken"})
    assert writes[48001] == 0 and writes[48029] == 1


def test_setback_flow_temperature_limits():
    cold = readings(outside=-30)
    # Curve 30 + 40 * 0.5 = 50 °C, minus 12 = 38 °C, below the maximum of 45 °C
    assert override.setback_flow_temperature(cold, 1, -30) == 38
    assert override.setback_flow_temperature(readings(), 1, 30) == 10
    assert override.setback_flow_temperature({}, 1, 5) is None


def tank(top, pump=0, desired=56.0, reload_below=48.0):
    """Readings of hot water tank 1."""
    return {
        31631: int(top * 2),
        31633: pump,
        41632: int(desired * 2),
        41633: int(reload_below * 2),
    }


def test_charge_blocked_when_tank_too_warm():
    # Highest setpoint 65, hysteresis 56 - 48 = 8 K: charging starts below 57 °C
    assert override.charge_start_limit(tank(58), 1) == 57
    assert override.charge_blocked(tank(58), 1)
    assert override.charge_blocked(tank(57), 1)
    assert not override.charge_blocked(tank(56.5), 1)
    # A running charge is not blocked
    assert not override.charge_blocked(tank(58, pump=100), 1)
    # Unknown pump state or temperature: do not claim it is blocked
    assert not override.charge_blocked({31631: 116}, 1)
    assert not override.charge_blocked({31633: 0}, 1)


def test_automatic_tank_limited_to_highest_setpoint():
    r = readings(desired=70.0)
    writes = override.compute_writes(state(), [1], [1], r)
    assert writes[48019] == 130


def test_automatic_tank_without_desired_temperature():
    r = readings()
    del r[41632]
    # The value written before is kept
    writes = override.compute_writes(state(circuit_mode="aus"), [1], [1], r, {48019: 112})
    assert writes[48019] == 112
    # Without it, the override is not started: 0 would mean "do not charge"
    try:
        override.compute_writes(state(circuit_mode="aus"), [1], [1], r)
    except override.MissingReadingError as exc:
        assert exc.register == 41632
    else:
        raise AssertionError("MissingReadingError expected")


def test_party_alias_heats():
    # 6 is how the controller reports Partybetrieb
    r = readings(mode=6)
    flow, release = override.automatic_circuit(r, 1, override.PHASE_SETBACK, None)
    assert (flow, release) == (0, 1)


def test_classify_respects_maximum_flow_temperature():
    # Floor heating: 28 °C at +10, 38 °C at -10, maximum 35, reduction 5 K
    r = {
        OUTSIDE: int(-15 * 2) & 0xFFFF,
        41032: 56,
        41033: 76,
        41034: 10,
        41035: 70,
        41037: 36,
    }
    # The curve gives 40.5 °C, the controller heats with the maximum of 35 °C
    assert override.classify_circuit(r, 1, 70) == override.PHASE_HEATING
    # Clearly below the capped curve: setback
    assert override.classify_circuit(r, 1, 60) == override.PHASE_SETBACK
