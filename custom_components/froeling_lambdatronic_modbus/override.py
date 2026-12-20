"""Setpoint override ("Kesselfernsteuerung") logic, free of Home Assistant imports.

The Lambdatronic accepts setpoints for the heating circuits and hot water tanks
in the holding registers 48001-48046. Writing any of them activates the
override for *all* installed heating circuits and tanks at once, and the
controller falls back to its own regulation when none of them has been
written for more than two minutes.

To override a single circuit or tank, every other installed instance has to be
sent values that mimic its normal behaviour. This module computes those values
from the user's choices and the controller's own settings.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# Heating circuit override modes
CIRCUIT_AUTO = "automatik"
CIRCUIT_FIXED = "vorlauf_fest"
CIRCUIT_OFF = "aus"
CIRCUIT_MODES = [CIRCUIT_AUTO, CIRCUIT_FIXED, CIRCUIT_OFF]

# Hot water tank override modes
BOILER_AUTO = "automatik"
BOILER_CHARGE = "laden"
BOILER_OFF = "nicht_laden"
BOILER_MODES = [BOILER_AUTO, BOILER_CHARGE, BOILER_OFF]

MAX_CIRCUITS = 18
MAX_BOILERS = 8

# Hysteresis around the outside temperature heating limit, in °C
HEATING_LIMIT_HYSTERESIS = 0.5

# Highest hot water setpoint the override accepts, in °C
BOILER_SETPOINT_MAX = 65.0
# A tank in mode "Laden" is recharged once it fell this far below the target
BOILER_RECHARGE_HYSTERESIS = 1.0

# Raw values of the operating mode register 48047+. The controller also
# reports 6 (party), 11 (off) and 12 (permanent setback), see
# HK_BETRIEBSART_VALUE_ALIASES.
OPERATING_MODE_OFF = {0, 11}
OPERATING_MODE_SETBACK = {3, 4, 12}
# Extraheizen and Partybetrieb heat regardless of the time program
OPERATING_MODE_HEATING = {2, 5, 6}
# Reported instead of the operating mode while the override runs
OPERATING_MODE_REMOTE = 9

# What a heating circuit on automatic did right before the override started.
# The controller ignores the time program during an override, so this phase
# is kept until the override ends.
PHASE_HEATING = "heizen"
PHASE_SETBACK = "absenken"
PHASE_IDLE = "aus"

# Lowest flow setpoint written for a circuit in setback mode, in °C
MIN_SETBACK_FLOW_TEMPERATURE = 10.0

# Offsets of the heating circuit parameters from 41032 + 30 * (circuit - 1)
CURVE_AT_PLUS_10 = 0
CURVE_AT_MINUS_10 = 1
SETBACK_REDUCTION = 2
MAX_FLOW_TEMPERATURE = 3
HEATING_LIMIT = 5
SETBACK_HEATING_LIMIT = 6
CIRCUIT_PARAMETER_COUNT = 7


def circuit_flow_register(circuit: int) -> int:
    """Return the flow setpoint register of a heating circuit (48001-48018)."""
    return 48000 + circuit


def boiler_setpoint_register(boiler: int) -> int:
    """Return the setpoint register of a hot water tank (48019-48026)."""
    return 48018 + boiler


def circuit_release_register(circuit: int) -> int:
    """Return the release register of a heating circuit (48029-48046)."""
    return 48028 + circuit


def circuit_operating_mode_register(circuit: int) -> int:
    """Return the operating mode register of a heating circuit (48047-48064)."""
    return 48046 + circuit


def circuit_parameter_register(circuit: int, offset: int = 0) -> int:
    """Return a holding register of the heating curve block 41032+."""
    return 41032 + 30 * (circuit - 1) + offset


def circuit_heating_limit_register(circuit: int, setback: bool) -> int:
    """Return the outside temperature limit below which the circuit heats."""
    return circuit_parameter_register(
        circuit, SETBACK_HEATING_LIMIT if setback else HEATING_LIMIT
    )


def circuit_flow_actual_register(circuit: int) -> int:
    """Return the input register of the actual flow temperature."""
    return 31031 + 30 * (circuit - 1)


def circuit_flow_setpoint_register(circuit: int) -> int:
    """Return the input register of the flow setpoint the controller uses."""
    return 31032 + 30 * (circuit - 1)


def boiler_desired_register(boiler: int) -> int:
    """Return the holding register of the desired hot water temperature."""
    return 41632 + 30 * (boiler - 1)


def boiler_reload_register(boiler: int) -> int:
    """Return the holding register "Nachladen, wenn Boilertemperatur unter"."""
    return 41633 + 30 * (boiler - 1)


def boiler_top_register(boiler: int) -> int:
    """Return the input register of the hot water temperature at the top."""
    return 31631 + 30 * (boiler - 1)


def boiler_pump_register(boiler: int) -> int:
    """Return the input register of the hot water pump output in %."""
    return 31633 + 30 * (boiler - 1)


OUTSIDE_TEMPERATURE_REGISTER = 31001


class MissingReadingError(Exception):
    """A value needed for the override could not be read from the controller."""

    def __init__(self, register: int) -> None:
        """Initialize."""
        super().__init__(f"register {register} could not be read")
        self.register = register


@dataclass
class CircuitOverride:
    """User choice for one heating circuit."""

    mode: str = CIRCUIT_AUTO
    flow_temperature: float = 40.0


@dataclass
class BoilerOverride:
    """User choice for one hot water tank."""

    mode: str = BOILER_AUTO
    target_temperature: float = 60.0
    # Return to automatic once the tank reached the target ("einmal laden")
    until_reached: bool = False


@dataclass
class OverrideState:
    """All user choices of one controller."""

    circuits: dict[int, CircuitOverride] = field(default_factory=dict)
    boilers: dict[int, BoilerOverride] = field(default_factory=dict)

    @property
    def active(self) -> bool:
        """Return True if any circuit or tank deviates from automatic."""
        return any(c.mode != CIRCUIT_AUTO for c in self.circuits.values()) or any(
            b.mode != BOILER_AUTO for b in self.boilers.values()
        )

    def as_dict(self) -> dict:
        """Serialise for storage."""
        return {
            "circuits": {str(n): vars(c) for n, c in self.circuits.items()},
            "boilers": {str(n): vars(b) for n, b in self.boilers.items()},
        }

    @classmethod
    def from_dict(cls, data: dict) -> OverrideState:
        """Restore from storage, ignoring unknown modes."""
        state = cls()
        for key, value in data.get("circuits", {}).items():
            circuit = CircuitOverride(**value)
            if circuit.mode not in CIRCUIT_MODES:
                circuit.mode = CIRCUIT_AUTO
            state.circuits[int(key)] = circuit
        for key, value in data.get("boilers", {}).items():
            boiler = BoilerOverride(**value)
            if boiler.mode not in BOILER_MODES:
                boiler.mode = BOILER_AUTO
            state.boilers[int(key)] = boiler
        return state


def decode_temperature(raw: int | None) -> float | None:
    """Decode a signed temperature register with scaling 2."""
    if raw is None:
        return None
    if raw > 32767:
        raw -= 65536
    return raw / 2


def encode_temperature(value: float) -> int:
    """Encode a temperature for a register with scaling 2."""
    return int(round(value * 2))


def circuit_release(
    outside_temperature: float | None,
    limit: float | None,
    previous: int | None,
) -> int:
    """Mimic the controller's outside temperature heating limit.

    With an active override the controller ignores the outside temperature
    heating limit, so the release register has to take over that job.
    """
    if outside_temperature is None or limit is None:
        # Without readings keep the circuit available; frost protection and
        # the safety pump run stay active on the controller in any case.
        return 1 if previous is None else previous
    if previous == 1:
        return 1 if outside_temperature < limit + HEATING_LIMIT_HYSTERESIS else 0
    if previous == 0:
        return 1 if outside_temperature < limit - HEATING_LIMIT_HYSTERESIS else 0
    return 1 if outside_temperature < limit else 0


def _circuit_parameter(readings: dict[int, int | None], circuit: int, offset: int) -> float | None:
    return decode_temperature(readings.get(circuit_parameter_register(circuit, offset)))


def heating_curve(
    readings: dict[int, int | None], circuit: int, outside_temperature: float | None
) -> float | None:
    """Return the flow temperature of the heating curve.

    The curve is a straight line through the flow temperatures configured for
    +10 °C and -10 °C outside temperature.
    """
    at_plus_10 = _circuit_parameter(readings, circuit, CURVE_AT_PLUS_10)
    at_minus_10 = _circuit_parameter(readings, circuit, CURVE_AT_MINUS_10)
    if outside_temperature is None or at_plus_10 is None or at_minus_10 is None:
        return None
    return at_plus_10 + (10 - outside_temperature) * (at_minus_10 - at_plus_10) / 20


def setback_flow_temperature(
    readings: dict[int, int | None], circuit: int, outside_temperature: float | None
) -> float | None:
    """Return the flow temperature in setback mode: curve minus reduction."""
    curve = heating_curve(readings, circuit, outside_temperature)
    reduction = _circuit_parameter(readings, circuit, SETBACK_REDUCTION)
    if curve is None or reduction is None:
        return None
    value = max(MIN_SETBACK_FLOW_TEMPERATURE, curve - reduction)
    maximum = _circuit_parameter(readings, circuit, MAX_FLOW_TEMPERATURE)
    return min(value, maximum) if maximum else value


def classify_circuit(
    readings: dict[int, int | None], circuit: int, flow_setpoint_raw: int | None
) -> str | None:
    """Tell what a circuit does from the flow setpoint the controller uses.

    Called while the controller regulates on its own, as the time program
    cannot be read over Modbus and is ignored during the override. Returns
    None if the readings do not tell.
    """
    setpoint = decode_temperature(flow_setpoint_raw)
    outside = decode_temperature(readings.get(OUTSIDE_TEMPERATURE_REGISTER))
    if setpoint is None:
        return None
    if setpoint <= 0:
        limit = _circuit_parameter(readings, circuit, HEATING_LIMIT)
        if outside is not None and limit is not None and outside >= limit:
            # Idle because it is warm outside: keep following the heating limit
            return PHASE_HEATING
        # Idle because of the time program, the room temperature or similar
        return PHASE_IDLE
    curve = heating_curve(readings, circuit, outside)
    reduction = _circuit_parameter(readings, circuit, SETBACK_REDUCTION)
    maximum = _circuit_parameter(readings, circuit, MAX_FLOW_TEMPERATURE)
    if curve is None or reduction is None:
        return None
    if maximum:
        # In heating mode the controller caps the curve at the maximum flow
        curve = min(curve, maximum)
    if reduction and setpoint < curve - reduction / 2:
        return PHASE_SETBACK
    return PHASE_HEATING


def automatic_circuit(
    readings: dict[int, int | None],
    circuit: int,
    phase: str,
    previous_release: int | None,
    previous_flow: int | None = None,
) -> tuple[int, int]:
    """Return flow setpoint and release that mimic the circuit's own regulation.

    Raises MissingReadingError if the setback flow temperature cannot be
    calculated and was not written before: 0 would make the controller heat
    with its heating curve.
    """
    operating_mode = readings.get(circuit_operating_mode_register(circuit))
    if operating_mode in OPERATING_MODE_OFF:
        return 0, 0
    if operating_mode in OPERATING_MODE_SETBACK:
        phase = PHASE_SETBACK
    elif operating_mode in OPERATING_MODE_HEATING:
        phase = PHASE_HEATING
    if phase == PHASE_IDLE:
        return 0, 0
    outside = decode_temperature(readings.get(OUTSIDE_TEMPERATURE_REGISTER))
    setback = phase == PHASE_SETBACK
    # 0 = the controller calculates the flow setpoint from its heating curve
    flow = 0
    if setback:
        value = setback_flow_temperature(readings, circuit, outside)
        if value is not None:
            flow = encode_temperature(value)
        elif previous_flow is not None:
            flow = previous_flow
        else:
            raise MissingReadingError(circuit_parameter_register(circuit))
    limit = _circuit_parameter(
        readings, circuit, SETBACK_HEATING_LIMIT if setback else HEATING_LIMIT
    )
    return flow, circuit_release(outside, limit, previous_release)


def boiler_charge_setpoint(
    target: float,
    top: float | None,
    pump_running: bool,
    desired: float | None,
    reload_below: float | None,
    recharge_hysteresis: float = 0.0,
) -> float:
    """Return the override setpoint that charges a tank up to ``target``.

    The override setpoint is the stop temperature. The controller only starts
    charging below setpoint - (desired - reload below), e.g. 53 - (56 - 48) =
    45 °C, so a tank at 50 °C would not start charging to 53 °C. Until the
    pump runs, the setpoint is therefore raised just enough to start the
    charge; once it runs the target becomes the stop temperature.
    """
    target = min(target, BOILER_SETPOINT_MAX)
    if pump_running or top is None or top >= target - recharge_hysteresis:
        return target
    return min(
        BOILER_SETPOINT_MAX,
        max(target, top + charge_hysteresis(desired, reload_below) + 1.0),
    )


def charge_hysteresis(desired: float | None, reload_below: float | None) -> float:
    """Return how far below the setpoint a tank must be to start charging."""
    if desired is None or reload_below is None:
        return 0.0
    return max(0.0, desired - reload_below)


def charge_start_limit(readings: dict[int, int | None], boiler: int) -> float:
    """Return the tank temperature below which a charge can still be started.

    The highest setpoint the override accepts is 65 °C, and the controller
    starts charging only below setpoint - (desired - reload below).
    """
    return BOILER_SETPOINT_MAX - charge_hysteresis(
        decode_temperature(readings.get(boiler_desired_register(boiler))),
        decode_temperature(readings.get(boiler_reload_register(boiler))),
    )


def charge_blocked(readings: dict[int, int | None], boiler: int) -> bool:
    """Return True if a tank is not charging and too warm to start a charge."""
    top = decode_temperature(readings.get(boiler_top_register(boiler)))
    return (
        readings.get(boiler_pump_register(boiler)) == 0
        and top is not None
        and top >= charge_start_limit(readings, boiler)
    )


def compute_writes(
    state: OverrideState,
    circuits: list[int],
    boilers: list[int],
    readings: dict[int, int | None],
    previous: dict[int, int] | None = None,
    phases: dict[int, str] | None = None,
) -> dict[int, int]:
    """Return the raw value for every override register to write.

    ``readings`` maps register numbers to raw values read from the controller,
    ``previous`` the values written in the last cycle (for the hysteresis) and
    ``phases`` what each circuit did when the override started.
    """
    previous = previous or {}
    phases = phases or {}
    writes: dict[int, int] = {}

    for n in circuits:
        choice = state.circuits.get(n, CircuitOverride())
        flow = circuit_flow_register(n)
        release = circuit_release_register(n)
        if choice.mode == CIRCUIT_FIXED:
            writes[flow] = encode_temperature(choice.flow_temperature)
            writes[release] = 1
        elif choice.mode == CIRCUIT_OFF:
            writes[flow] = 0
            writes[release] = 0
        else:
            writes[flow], writes[release] = automatic_circuit(
                readings,
                n,
                phases.get(n, PHASE_HEATING),
                previous.get(release),
                previous.get(flow),
            )

    for n in boilers:
        choice = state.boilers.get(n, BoilerOverride())
        register = boiler_setpoint_register(n)
        if choice.mode == BOILER_CHARGE:
            pump = readings.get(boiler_pump_register(n))
            setpoint = boiler_charge_setpoint(
                choice.target_temperature,
                decode_temperature(readings.get(boiler_top_register(n))),
                bool(pump),
                decode_temperature(readings.get(boiler_desired_register(n))),
                decode_temperature(readings.get(boiler_reload_register(n))),
                0.0 if choice.until_reached else BOILER_RECHARGE_HYSTERESIS,
            )
            writes[register] = encode_temperature(setpoint)
        elif choice.mode == BOILER_OFF:
            writes[register] = 0
        else:
            # The override setpoint is the stop temperature; the controller
            # starts charging at setpoint - (desired - reload below), so the
            # desired temperature reproduces the normal hysteresis. Only the
            # charging time windows are not applied while the override runs.
            desired = readings.get(boiler_desired_register(n))
            if desired:
                writes[register] = min(desired, encode_temperature(BOILER_SETPOINT_MAX))
            elif register in previous:
                writes[register] = previous[register]
            else:
                # 0 would mean "do not charge": rather not start the override
                raise MissingReadingError(boiler_desired_register(n))

    return writes


def charge_finished(choice: BoilerOverride, top_raw: int | None) -> bool:
    """Return True if a one-time charge reached its target temperature."""
    top = decode_temperature(top_raw)
    return (
        choice.mode == BOILER_CHARGE
        and choice.until_reached
        and top is not None
        and top >= choice.target_temperature
    )


def is_installed(raw: int | None) -> bool:
    """Return True if a temperature input belongs to an installed instance.

    Instances that are not installed read 0, unconnected sensors about 127 °C.
    """
    return raw is not None and 0 < raw < 254
