"""Keep the setpoint override ("Kesselfernsteuerung") of the Lambdatronic alive."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from modbus_connection import ModbusError, ModbusUnit

from .const import DOMAIN
from .override import (
    BOILER_AUTO,
    BOILER_CHARGE,
    BOILER_OFF,
    CIRCUIT_AUTO,
    CIRCUIT_FIXED,
    CIRCUIT_OFF,
    CIRCUIT_PARAMETER_COUNT,
    MAX_BOILERS,
    MAX_CIRCUITS,
    OPERATING_MODE_REMOTE,
    OUTSIDE_TEMPERATURE_REGISTER,
    BoilerOverride,
    CircuitOverride,
    MissingReadingError,
    OverrideState,
    boiler_desired_register,
    boiler_top_register,
    charge_blocked,
    charge_finished,
    charge_start_limit,
    circuit_flow_actual_register,
    circuit_flow_setpoint_register,
    circuit_operating_mode_register,
    circuit_parameter_register,
    classify_circuit,
    compute_writes,
    decode_temperature,
    is_installed,
)

_LOGGER = logging.getLogger(__name__)

# The controller drops the override after two minutes without a write.
REFRESH_INTERVAL = timedelta(seconds=60)
OVERRIDE_TIMEOUT = timedelta(minutes=2)
# After this time without a write the controller surely runs its own regulation
FALLBACK_DELAY = OVERRIDE_TIMEOUT + REFRESH_INTERVAL
# The controller ignores the time programs during the override. To follow
# them anyway, the override pauses this often, so the circuits on automatic
# can be read while the controller regulates them itself.
PHASE_REFRESH_INTERVAL = timedelta(hours=1)
# No pause within this time after a change by the user or a failed reading
PHASE_REFRESH_RETRY = timedelta(minutes=10)
# After the fallback the controller ramps its flow setpoints to the current
# phase, e.g. within about two minutes from the heating curve down to setback.
# The phases are read once a setpoint changed by at most this much in a minute,
# in °C ...
PHASE_STABLE_TOLERANCE = 1.0
# ... or at the latest this long after the last write.
MAX_PAUSE = timedelta(minutes=8)
# A one-time charge that never reaches its target ends after this time.
MAX_CHARGE_DURATION = timedelta(hours=4)
# Read attempts per instance when detecting the installed ones
DETECT_ATTEMPTS = 2

STORAGE_VERSION = 1


class RemoteControl:
    """Hold the override choices and write them to the controller."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, unit: ModbusUnit, config: dict
    ) -> None:
        """Initialize."""
        self.hass = hass
        self.unit = unit
        entities = config.get("entities", {})
        self._configured_circuits = {
            n for n in range(1, MAX_CIRCUITS + 1) if entities.get(f"hk{n}")
        }
        self._configured_boilers = {
            n for n in range(1, MAX_BOILERS + 1) if entities.get(f"boiler{n:02d}")
        }
        self.state = OverrideState()
        self.circuits: list[int] = []
        self.boilers: list[int] = []
        self.last_write: datetime | None = None
        self.last_error: str | None = None
        self.charge_started: dict[int, datetime] = {}
        # What each heating circuit did while the controller last regulated
        # it itself, and when that was read
        self.phases: dict[int, str] = {}
        self.phases_captured: datetime | None = None
        # Operating mode (48047+) of each circuit: while the override runs,
        # the controller reports 9 instead
        self.operating_modes: dict[int, int] = {}
        # While set, nothing is written so the controller returns to its own
        # regulation and the phases can be read again
        self.pause_until: datetime | None = None
        self._pause_samples: dict[int, float | None] | None = None
        self._refresh_after: datetime | None = None
        self._store: Store[dict] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.remote_control"
        )
        self._previous: dict[int, int] = {}
        self._lock = asyncio.Lock()
        self._listeners: list[Callable[[], None]] = []
        self._unsub_timer: CALLBACK_TYPE | None = None
        self._closed = False

    @property
    def active(self) -> bool:
        """Return True while any installed circuit or tank is overridden."""
        return any(
            self.state.circuits[n].mode != CIRCUIT_AUTO for n in self.circuits
        ) or any(self.state.boilers[n].mode != BOILER_AUTO for n in self.boilers)

    @property
    def expires(self) -> datetime | None:
        """Return when the controller drops the override after the last write."""
        if self.last_write is None:
            return None
        return self.last_write + OVERRIDE_TIMEOUT

    async def async_setup(self, detect: bool = True) -> None:
        """Detect installed instances, restore choices and resume writing.

        Writing the override registers affects every installed instance, so
        all of them need values, not only those set up in Home Assistant.
        ``detect`` is False if the controller did not answer at all; then the
        instances set up in the config flow are used.
        """
        if not detect:
            # The first poll may have failed by chance: one more try
            probe: dict[int, int | None] = {}
            await self._async_read_block(probe, OUTSIDE_TEMPERATURE_REGISTER, 1)
            detect = probe[OUTSIDE_TEMPERATURE_REGISTER] is not None
        if detect:
            self.circuits = await self._async_detect(
                circuit_flow_actual_register, MAX_CIRCUITS, self._configured_circuits
            )
            self.boilers = await self._async_detect(
                boiler_top_register, MAX_BOILERS, self._configured_boilers
            )
        else:
            self.circuits = sorted(self._configured_circuits)
            self.boilers = sorted(self._configured_boilers)
        _LOGGER.debug(
            "Override covers heating circuits %s and hot water tanks %s",
            self.circuits,
            self.boilers,
        )
        if data := await self._store.async_load():
            restored = OverrideState.from_dict(data)
            # Choices for instances that are not there any more cannot be
            # changed in the UI, so they must not keep the override running.
            self.state.circuits = {
                n: c for n, c in restored.circuits.items() if n in self.circuits
            }
            self.state.boilers = {
                n: b for n, b in restored.boilers.items() if n in self.boilers
            }
            self.phases = {int(n): v for n, v in data.get("phases", {}).items()}
            self.operating_modes = {
                int(n): v for n, v in data.get("operating_modes", {}).items()
            }
            self.phases_captured = _parse_time(data.get("phases_captured"))
            self.last_write = _parse_time(data.get("last_write"))
            if self.phases_captured:
                self._refresh_after = self.phases_captured + PHASE_REFRESH_INTERVAL
        for n in self.circuits:
            self.state.circuits.setdefault(n, CircuitOverride())
        for n in self.boilers:
            self.state.boilers.setdefault(n, BoilerOverride())
            if self.state.boilers[n].until_reached:
                # The maximum charge duration restarts with Home Assistant
                self.charge_started[n] = dt_util.utcnow()
        if self.active:
            try:
                await self._async_update()
            except Exception:
                _LOGGER.exception("Could not resume the override")
                self._start_timer()

    async def _async_detect(
        self, register_of: Callable[[int], int], count: int, configured: set[int]
    ) -> list[int]:
        """Return the instances whose temperature input shows they are installed.

        Not installed instances read 0. Instances set up in the config flow
        are also covered if their input cannot be read or has no sensor.
        """
        covered = []
        for n in range(1, count + 1):
            register = register_of(n)
            raw = None
            for _attempt in range(DETECT_ATTEMPTS):
                try:
                    result = await self.unit.read_input_registers(register - 30001, 1)
                except ModbusError as exc:
                    _LOGGER.debug("Could not read %s: %s", register, exc)
                    continue
                raw = result[0] if result else None
                if raw is not None:
                    break
            if is_installed(raw) or (n in configured and raw != 0):
                covered.append(n)
            elif raw is None:
                _LOGGER.warning(
                    "Could not tell whether instance %s of register %s is installed",
                    n,
                    register,
                )
        return covered

    async def async_shutdown(self) -> None:
        """Stop writing; the controller returns to normal within two minutes."""
        async with self._lock:
            self._closed = True
            self._stop_timer()
            await self._async_save()

    @callback
    def async_add_listener(self, update: Callable[[], None]) -> Callable[[], None]:
        """Register an entity update callback."""
        self._listeners.append(update)

        def remove() -> None:
            self._listeners.remove(update)

        return remove

    @callback
    def _notify(self) -> None:
        for update in list(self._listeners):
            update()

    def _check_installed(self, instances: list[int], number: int, kind: str) -> None:
        if number not in instances:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="not_installed",
                translation_placeholders={"instance": f"{kind} {number}"},
            )

    async def async_set_circuit(
        self, circuit: int, mode: str | None = None, flow_temperature: float | None = None
    ) -> None:
        """Change the choice for a heating circuit and apply it."""
        self._check_installed(self.circuits, circuit, "HK")
        choice = self.state.circuits[circuit]
        if mode is not None:
            choice.mode = mode
        if flow_temperature is not None:
            choice.flow_temperature = flow_temperature
        await self._async_update(user=True)

    async def async_set_boiler(
        self,
        boiler: int,
        mode: str | None = None,
        target_temperature: float | None = None,
        until_reached: bool | None = None,
    ) -> None:
        """Change the choice for a hot water tank and apply it."""
        self._check_installed(self.boilers, boiler, "Boiler")
        choice = self.state.boilers[boiler]
        if until_reached:
            await self._async_check_charge(
                boiler,
                target_temperature
                if target_temperature is not None
                else choice.target_temperature,
            )
        if mode is not None:
            choice.mode = mode
            choice.until_reached = False
        if target_temperature is not None:
            choice.target_temperature = target_temperature
        if until_reached is not None:
            choice.until_reached = until_reached
        if choice.mode == BOILER_CHARGE and choice.until_reached:
            # Only a new one-time charge restarts the maximum duration
            if until_reached or boiler not in self.charge_started:
                self.charge_started[boiler] = dt_util.utcnow()
        else:
            self.charge_started.pop(boiler, None)
        await self._async_update(user=True)

    async def _async_check_charge(self, boiler: int, target: float) -> None:
        """Refuse a one-time charge that is not needed or cannot start."""
        readings: dict[int, int | None] = {}
        async with self._lock:
            await self._async_read_block(readings, boiler_top_register(boiler), 3)
            await self._async_read_block(readings, boiler_desired_register(boiler), 2)
        top = decode_temperature(readings.get(boiler_top_register(boiler)))
        if top is None:
            return
        placeholders = {"boiler": str(boiler), "temperature": f"{top:g}"}
        if top >= target:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="charge_not_needed",
                translation_placeholders={**placeholders, "target": f"{target:g}"},
            )
        if charge_blocked(readings, boiler):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="charge_cannot_start",
                translation_placeholders={
                    **placeholders,
                    "limit": f"{charge_start_limit(readings, boiler):g}",
                },
            )

    async def async_set_raw(self, register: int, value: int) -> None:
        """Map a write to a raw override register onto the override choices.

        Keeps the existing number and select entities of the registers 48001+
        working: they now take part in the periodic refresh instead of
        silently expiring after two minutes. They stay in effect until the
        circuit or tank is set back to automatic.
        """
        if 48001 <= register <= 48018:
            circuit = register - 48000
            if value == 0:
                await self.async_set_circuit(circuit, CIRCUIT_AUTO)
            else:
                await self.async_set_circuit(circuit, CIRCUIT_FIXED, value / 2)
        elif 48019 <= register <= 48026:
            boiler = register - 48018
            if value == 0:
                await self.async_set_boiler(boiler, BOILER_OFF)
            else:
                await self.async_set_boiler(boiler, BOILER_CHARGE, value / 2)
        elif 48029 <= register <= 48046:
            circuit = register - 48028
            self._check_installed(self.circuits, circuit, "HK")
            if value == 0:
                await self.async_set_circuit(circuit, CIRCUIT_OFF)
            elif self.state.circuits[circuit].mode == CIRCUIT_OFF:
                await self.async_set_circuit(circuit, CIRCUIT_AUTO)
        elif 48047 <= register <= 48064:
            # The operating mode is a persistent setting, not part of the
            # override. Circuits on automatic follow it right away.
            await self.unit.write_register(register - 40001, value)
            self.operating_modes[register - 48046] = value
            if self.active:
                await self._async_update(user=True)
        else:
            await self.unit.write_register(register - 40001, value)

    def _controller_overridden(self, now: datetime) -> bool:
        """Return True if the controller may still run our last override."""
        return self.last_write is not None and now - self.last_write < FALLBACK_DELAY

    def _phase_refresh_due(self, now: datetime) -> bool:
        """Return True if circuits on automatic need their phases read again."""
        if not any(self.state.circuits[n].mode == CIRCUIT_AUTO for n in self.circuits):
            return False
        return self._refresh_after is None or now >= self._refresh_after

    async def _async_tick(self, _now: datetime) -> None:
        if self._lock.locked():
            # The previous cycle is still running, e.g. on a slow connection
            return
        try:
            await self._async_update()
        except Exception:
            _LOGGER.exception("Could not refresh the override")

    async def _async_update(self, user: bool = False) -> None:
        """Bring the controller in line with the choices.

        Called every minute while anything is overridden and after every
        change by the user.
        """
        errors: list[str] = []
        async with self._lock:
            if self._closed:
                return
            now = dt_util.utcnow()
            if user:
                self._refresh_after = max(
                    self._refresh_after or now, now + PHASE_REFRESH_RETRY
                )
            readings: dict[int, int | None] = {}
            if self.active:
                readings = await self._async_read_settings()
                if not user:
                    await self._async_end_finished_charges(readings, now)
            if not self.active:
                # Not writing any more is all it takes to end the override.
                self._stop_timer()
                self._previous.clear()
                self._end_pause()
            elif self.pause_until is not None and not user:
                if now >= self.pause_until and await self._async_pause_done(readings, now):
                    errors = await self._async_write(readings, now)
            else:
                # A change by the user ends a pause; the phases read before
                # are kept, as the controller may be ramping its setpoints.
                self._end_pause()
                if not self._controller_overridden(now):
                    # The controller runs its own regulation right now
                    await self._async_read_flow_setpoints(readings)
                    self._classify_phases(readings, now)
                elif not user and self._phase_refresh_due(now):
                    _LOGGER.debug("Pausing the override to read the time programs")
                    self.pause_until = self.last_write + FALLBACK_DELAY
                if self.pause_until is None:
                    errors = await self._async_write(readings, now)
            if self.active:
                self._start_timer()
            if user or not self.active:
                await self._async_save()
            else:
                # Keeps the last write for a restart without a disk write per minute
                self._store.async_delay_save(self._data, 600)
        self._notify()
        if user and errors:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="override_write_failed",
                translation_placeholders={"error": "; ".join(errors)},
            )

    def _end_pause(self) -> None:
        self.pause_until = None
        self._pause_samples = None

    async def _async_pause_done(
        self, readings: dict[int, int | None], now: datetime
    ) -> bool:
        """Read the phases once the controller's flow setpoints are steady."""
        samples = await self._async_read_flow_setpoints(readings)
        previous = self._pause_samples
        self._pause_samples = samples
        steady = previous is not None and all(
            samples[n] is not None
            and previous.get(n) is not None
            and abs(samples[n] - previous[n]) <= PHASE_STABLE_TOLERANCE
            for n in self.circuits
        )
        if not steady and now - self.last_write < MAX_PAUSE:
            return False
        self._classify_phases(readings, now)
        self._end_pause()
        return True

    async def _async_read_flow_setpoints(
        self, readings: dict[int, int | None]
    ) -> dict[int, float | None]:
        """Read the flow setpoint the controller uses for every circuit."""
        samples = {}
        for n in self.circuits:
            register = circuit_flow_setpoint_register(n)
            await self._async_read_block(readings, register, 1)
            samples[n] = decode_temperature(readings[register])
        return samples

    def _classify_phases(self, readings: dict[int, int | None], now: datetime) -> None:
        """Remember what each heating circuit does under its own regulation.

        While the override runs, the controller ignores the time programs of
        the circuits. Circuits left on automatic therefore keep heating, in
        setback mode or idle, as they were when the phases were read.
        """
        complete = True
        for n in self.circuits:
            register = circuit_flow_setpoint_register(n)
            phase = classify_circuit(readings, n, readings.get(register))
            if phase is None:
                # Keep what was read before
                complete = False
                continue
            self.phases[n] = phase
        if complete:
            self.phases_captured = now
            self._refresh_after = now + PHASE_REFRESH_INTERVAL
        else:
            self._refresh_after = now + PHASE_REFRESH_RETRY
        _LOGGER.debug("Heating circuits under their own regulation: %s", self.phases)

    async def _async_end_finished_charges(
        self, readings: dict[int, int | None], now: datetime
    ) -> None:
        """Return tanks to automatic once a one-time charge is done."""
        for n in self.boilers:
            choice = self.state.boilers[n]
            if choice.mode != BOILER_CHARGE or not choice.until_reached:
                continue
            started = self.charge_started.get(n)
            if charge_finished(choice, readings.get(boiler_top_register(n))):
                _LOGGER.info("Hot water tank %s: one-time charge finished", n)
            elif charge_blocked(readings, n):
                _LOGGER.warning("Hot water tank %s: too warm to start charging", n)
            elif started is not None and now - started > MAX_CHARGE_DURATION:
                _LOGGER.warning("Hot water tank %s: one-time charge timed out", n)
            else:
                continue
            choice.mode = BOILER_AUTO
            choice.until_reached = False
            self.charge_started.pop(n, None)
            await self._async_save()

    async def _async_write(
        self, readings: dict[int, int | None], now: datetime
    ) -> list[str]:
        """Write all override registers, return the errors."""
        try:
            for n in self.circuits:
                if self.state.circuits[n].mode == CIRCUIT_AUTO and n not in self.phases:
                    # Without knowing what the circuit does, rather not start
                    raise MissingReadingError(circuit_flow_setpoint_register(n))
            writes = compute_writes(
                self.state, self.circuits, self.boilers, readings, self._previous, self.phases
            )
        except MissingReadingError as exc:
            # Nothing written: the controller keeps or returns to its own
            # regulation until the value can be read.
            self.last_error = str(exc)
            _LOGGER.warning("Override not written: %s", exc)
            return [str(exc)]
        errors = []
        for register, value in sorted(writes.items()):
            try:
                await self.unit.write_register(register - 40001, value)
            except ModbusError as exc:
                errors.append(f"{register}: {exc}")
                continue
            self._previous[register] = value
        if len(errors) < len(writes):
            # Any write keeps the override of all registers alive
            self.last_write = now
        self.last_error = "; ".join(errors) or None
        if errors:
            _LOGGER.warning("Could not write override registers: %s", self.last_error)
        return errors

    async def _async_read_settings(self) -> dict[int, int | None]:
        """Read what the automatic mode of every instance depends on."""
        readings: dict[int, int | None] = {}
        await self._async_read_block(readings, OUTSIDE_TEMPERATURE_REGISTER, 1)
        for n in self.boilers:
            # Temperature top, solar reference, pump; desired, reload below
            await self._async_read_block(readings, boiler_top_register(n), 3)
            await self._async_read_block(readings, boiler_desired_register(n), 2)
        for n in self.circuits:
            await self._async_read_block(
                readings, circuit_parameter_register(n), CIRCUIT_PARAMETER_COUNT
            )
            register = circuit_operating_mode_register(n)
            await self._async_read_block(readings, register, 1)
            if readings[register] == OPERATING_MODE_REMOTE:
                readings[register] = self.operating_modes.get(n)
            elif readings[register] is not None:
                self.operating_modes[n] = readings[register]
        return readings

    async def _async_read_block(
        self, readings: dict[int, int | None], first: int, count: int
    ) -> None:
        """Read consecutive input (3xxxx) or holding (4xxxx) registers."""
        try:
            if first < 40001:
                result = await self.unit.read_input_registers(first - 30001, count)
            else:
                result = await self.unit.read_holding_registers(first - 40001, count)
        except ModbusError as exc:
            _LOGGER.debug("Could not read %s registers from %s: %s", count, first, exc)
            result = None
        for i in range(count):
            readings[first + i] = result[i] if result and i < len(result) else None

    def _data(self) -> dict:
        return {
            **self.state.as_dict(),
            "phases": self.phases,
            "operating_modes": self.operating_modes,
            "phases_captured": _format_time(self.phases_captured),
            "last_write": _format_time(self.last_write),
        }

    async def _async_save(self) -> None:
        await self._store.async_save(self._data())

    @callback
    def _start_timer(self) -> None:
        if self._unsub_timer is None and not self._closed:
            self._unsub_timer = async_track_time_interval(
                self.hass, self._async_tick, REFRESH_INTERVAL
            )

    @callback
    def _stop_timer(self) -> None:
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None


def _format_time(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _parse_time(value: str | None) -> datetime | None:
    return dt_util.parse_datetime(value) if value else None
