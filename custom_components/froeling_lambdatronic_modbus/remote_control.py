"""Keep the setpoint override ("Kesselfernsteuerung") of the Lambdatronic alive."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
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
    OUTSIDE_TEMPERATURE_REGISTER,
    BoilerOverride,
    CircuitOverride,
    OverrideState,
    boiler_desired_register,
    boiler_top_register,
    charge_finished,
    circuit_flow_actual_register,
    circuit_flow_setpoint_register,
    circuit_operating_mode_register,
    circuit_parameter_register,
    classify_circuit,
    compute_writes,
    is_installed,
)

_LOGGER = logging.getLogger(__name__)

# The controller drops the override after two minutes without a write.
REFRESH_INTERVAL = timedelta(seconds=60)
OVERRIDE_TIMEOUT = timedelta(minutes=2)
# A one-time charge that never reaches its target ends after this time.
MAX_CHARGE_DURATION = timedelta(hours=4)

STORAGE_VERSION = 1


class RemoteControl:
    """Hold the override choices and write them to the controller."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, unit: ModbusUnit, config: dict
    ) -> None:
        """Initialize."""
        self.hass = hass
        self.unit = unit
        # Instances set up in the config flow are covered even if their
        # temperature input cannot be read when Home Assistant starts.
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
        self._store: Store[dict] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.remote_control"
        )
        self._previous: dict[int, int] = {}
        # What each heating circuit did when the override started
        self.phases: dict[int, str] = {}
        self._lock = asyncio.Lock()
        self._listeners: list[Callable[[], None]] = []
        self._unsub_timer: CALLBACK_TYPE | None = None

    @property
    def active(self) -> bool:
        """Return True while any circuit or tank is overridden."""
        return self.state.active

    @property
    def expires(self) -> datetime | None:
        """Return when the controller drops the override after the last write."""
        if self.last_write is None:
            return None
        return self.last_write + OVERRIDE_TIMEOUT

    async def async_setup(self) -> None:
        """Detect installed instances, restore choices and resume writing."""
        # Writing the override registers affects every installed instance, so
        # all of them need values, not only those set up in Home Assistant.
        detected_circuits = await self._async_detect(
            [circuit_flow_actual_register(n) for n in range(1, MAX_CIRCUITS + 1)]
        )
        detected_boilers = await self._async_detect(
            [boiler_top_register(n) for n in range(1, MAX_BOILERS + 1)]
        )
        self.circuits = sorted(set(detected_circuits) | self._configured_circuits)
        self.boilers = sorted(set(detected_boilers) | self._configured_boilers)
        _LOGGER.debug(
            "Override covers heating circuits %s and hot water tanks %s",
            self.circuits,
            self.boilers,
        )
        if data := await self._store.async_load():
            self.state = OverrideState.from_dict(data)
            # The override may still be running on the controller, so the
            # flow setpoints cannot tell the circuits' phases any more.
            self.phases = {int(n): v for n, v in data.get("phases", {}).items()}
        for n in self.circuits:
            self.state.circuits.setdefault(n, CircuitOverride())
        for n in self.boilers:
            self.state.boilers.setdefault(n, BoilerOverride())
            if self.state.boilers[n].until_reached:
                # The maximum charge duration restarts with Home Assistant
                self.charge_started[n] = dt_util.utcnow()
        if self.active:
            await self.async_apply()

    async def _async_detect(self, registers: list[int]) -> list[int]:
        """Return the 1-based instance numbers whose temperature input is valid."""
        installed = []
        for n, register in enumerate(registers, start=1):
            try:
                result = await self.unit.read_input_registers(register - 30001, 1)
            except ModbusError as exc:
                _LOGGER.debug("Could not read %s: %s", register, exc)
                continue
            if result and is_installed(result[0]):
                installed.append(n)
        return installed

    async def async_shutdown(self) -> None:
        """Stop writing; the controller returns to normal within two minutes."""
        self._stop_timer()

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

    async def async_set_circuit(
        self, circuit: int, mode: str | None = None, flow_temperature: float | None = None
    ) -> None:
        """Change the choice for a heating circuit and apply it."""
        choice = self.state.circuits.setdefault(circuit, CircuitOverride())
        if mode is not None:
            choice.mode = mode
        if flow_temperature is not None:
            choice.flow_temperature = flow_temperature
        await self._async_changed()

    async def async_set_boiler(
        self,
        boiler: int,
        mode: str | None = None,
        target_temperature: float | None = None,
        until_reached: bool | None = None,
    ) -> None:
        """Change the choice for a hot water tank and apply it."""
        choice = self.state.boilers.setdefault(boiler, BoilerOverride())
        if mode is not None:
            choice.mode = mode
            choice.until_reached = False
        if target_temperature is not None:
            choice.target_temperature = target_temperature
        if until_reached is not None:
            choice.until_reached = until_reached
        if choice.mode == BOILER_CHARGE and choice.until_reached:
            self.charge_started[boiler] = dt_util.utcnow()
        else:
            self.charge_started.pop(boiler, None)
        await self._async_changed()

    async def async_set_raw(self, register: int, value: int) -> None:
        """Map a write to a raw override register onto the override choices.

        Keeps the existing number and select entities of the registers 48001+
        working: they now take part in the periodic refresh instead of
        silently expiring after two minutes.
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
            choice = self.state.circuits.get(circuit, CircuitOverride())
            if value == 0:
                await self.async_set_circuit(circuit, CIRCUIT_OFF)
            elif choice.mode == CIRCUIT_OFF:
                await self.async_set_circuit(circuit, CIRCUIT_AUTO)
        else:
            await self.unit.write_register(register - 40001, value)

    async def _async_changed(self) -> None:
        if self.active and self._unsub_timer is None and not self._controller_overridden():
            await self._async_capture_phases()
        await self._async_save()
        await self.async_apply()

    def _controller_overridden(self) -> bool:
        """Return True if the controller may still run our last override."""
        return (
            self.last_write is not None
            and dt_util.utcnow() - self.last_write < OVERRIDE_TIMEOUT + REFRESH_INTERVAL
        )

    async def _async_save(self) -> None:
        await self._store.async_save({**self.state.as_dict(), "phases": self.phases})

    async def _async_capture_phases(self) -> None:
        """Remember what each heating circuit does right before the override.

        While the override runs, the controller ignores the time programs of
        the circuits. Circuits left on automatic therefore keep heating, in
        setback mode or idle, as they were when the override started.
        """
        readings = await self._async_read_settings()
        for n in self.circuits:
            register = circuit_flow_setpoint_register(n)
            await self._async_read_block(readings, register, 1)
            self.phases[n] = classify_circuit(readings, n, readings.get(register))
        _LOGGER.debug("Heating circuits at override start: %s", self.phases)

    async def async_apply(self) -> None:
        """Write the override now and keep refreshing it while it is active."""
        async with self._lock:
            if self.active:
                await self._async_write()
                if self._unsub_timer is None:
                    self._unsub_timer = async_track_time_interval(
                        self.hass, self._async_tick, REFRESH_INTERVAL
                    )
            else:
                # Not writing any more is all it takes to end the override.
                self._stop_timer()
                self._previous.clear()
        self._notify()

    async def _async_tick(self, _now: datetime) -> None:
        await self._async_end_finished_charges()
        await self.async_apply()

    async def _async_end_finished_charges(self) -> None:
        """Return tanks to automatic once a one-time charge is done."""
        for n, choice in self.state.boilers.items():
            if choice.mode != BOILER_CHARGE or not choice.until_reached:
                continue
            started = self.charge_started.get(n)
            timed_out = started is not None and dt_util.utcnow() - started > MAX_CHARGE_DURATION
            try:
                top = (await self.unit.read_input_registers(boiler_top_register(n) - 30001, 1))[0]
            except (ModbusError, IndexError):
                top = None
            if charge_finished(choice, top) or timed_out:
                _LOGGER.info("Hot water tank %s: one-time charge finished", n)
                choice.mode = BOILER_AUTO
                choice.until_reached = False
                self.charge_started.pop(n, None)
                await self._async_save()

    async def _async_write(self) -> None:
        """Read the controller's settings and write all override registers."""
        readings = await self._async_read_settings()
        writes = compute_writes(
            self.state, self.circuits, self.boilers, readings, self._previous, self.phases
        )
        errors = []
        for register, value in sorted(writes.items()):
            try:
                await self.unit.write_register(register - 40001, value)
            except ModbusError as exc:
                errors.append(f"{register}: {exc}")
                continue
            self._previous[register] = value
        if errors:
            self.last_error = "; ".join(errors)
            _LOGGER.warning("Could not write override registers: %s", self.last_error)
        else:
            self.last_error = None
            self.last_write = dt_util.utcnow()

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
            await self._async_read_block(readings, circuit_operating_mode_register(n), 1)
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

    @callback
    def _stop_timer(self) -> None:
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None
