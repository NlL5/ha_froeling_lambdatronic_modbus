"""Tests for the override refresh cycle, with Home Assistant stubbed out."""

import asyncio
import importlib
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_COMPONENT = Path(__file__).parents[1] / "custom_components/froeling_lambdatronic_modbus"


class Clock:
    now = datetime(2026, 1, 1, 22, 0, tzinfo=timezone.utc)


def _stub_modules() -> None:
    """Provide the few Home Assistant and modbus_connection names used."""

    def module(name, **attrs):
        mod = types.ModuleType(name)
        mod.__dict__.update(attrs)
        sys.modules[name] = mod
        return mod

    class HomeAssistantError(Exception):
        def __init__(self, *args, translation_key=None, translation_placeholders=None, **kw):
            super().__init__(*args)
            self.translation_key = translation_key
            self.translation_placeholders = translation_placeholders

    class Store:
        saved = {}

        def __init__(self, hass, version, key):
            self.key = key

        async def async_load(self):
            return Store.saved.get(self.key)

        async def async_save(self, data):
            Store.saved[self.key] = data

        def async_delay_save(self, data_func, delay):
            Store.saved[self.key] = data_func()

    def async_track_time_interval(hass, action, interval):
        hass.timers.append(action)
        return lambda: hass.timers.remove(action)

    module("homeassistant")
    module("homeassistant.config_entries", ConfigEntry=object)
    module("homeassistant.core", CALLBACK_TYPE=object, HomeAssistant=object, callback=lambda f: f)
    module("homeassistant.exceptions", HomeAssistantError=HomeAssistantError)
    module("homeassistant.helpers")
    module("homeassistant.helpers.event", async_track_time_interval=async_track_time_interval)
    module("homeassistant.helpers.storage", Store=Store)
    module("homeassistant.util")
    module(
        "homeassistant.util.dt",
        utcnow=lambda: Clock.now,
        parse_datetime=datetime.fromisoformat,
    )
    sys.modules["homeassistant.util"].dt = sys.modules["homeassistant.util.dt"]

    class ModbusError(Exception):
        pass

    module("modbus_connection", ModbusError=ModbusError, ModbusUnit=object)
    package = module("froeling_under_test")
    package.__path__ = [str(_COMPONENT)]


_stub_modules()
rc = importlib.import_module("froeling_under_test.remote_control")
ModbusError = sys.modules["modbus_connection"].ModbusError
HomeAssistantError = sys.modules["homeassistant.exceptions"].HomeAssistantError
Store = sys.modules["homeassistant.helpers.storage"].Store


class Controller:
    """Registers of a PE1 with heating circuit 1 and hot water tank 1."""

    def __init__(self):
        self.input = {
            31001: 9,  # 4.5 °C outside
            31031: 70,  # HK1 flow 35 °C: installed
            31032: 40,  # HK1 flow setpoint 20 °C: setback
            31631: 99,  # tank top 49.5 °C: installed
            31633: 0,  # tank pump off
        }
        self.holding = {
            41032: 60, 41033: 80, 41034: 24, 41035: 90, 41036: 40, 41037: 36, 41038: 24,
            41632: 112, 41633: 96,  # desired 56, reload below 48
            48047: 1,  # HK1 automatic
        }
        self.writes = []
        self.offline = False
        self.failing = set()

    async def read_input_registers(self, address, count):
        return self._read(self.input, address + 30001, count)

    async def read_holding_registers(self, address, count):
        return self._read(self.holding, address + 40001, count)

    def overridden(self):
        return any(
            48001 <= register <= 48046 and Clock.now - time < timedelta(minutes=2)
            for time, register, _ in self.writes
        )

    def _read(self, table, first, count):
        if self.offline or first in self.failing:
            raise ModbusError("timeout")
        values = [table.get(first + i, 0) for i in range(count)]
        if first == 48047 and self.overridden():
            # The controller reports 9 instead of the operating mode
            values[0] = 9
        return values

    async def write_register(self, address, value):
        if self.offline:
            raise ModbusError("timeout")
        self.writes.append((Clock.now, address + 40001, value))
        if address + 40001 >= 48047:
            self.holding[address + 40001] = value


class Hass:
    def __init__(self):
        self.timers = []


class Entry:
    entry_id = "test"


def make(config=None, controller=None):
    hass = Hass()
    controller = controller or Controller()
    remote = rc.RemoteControl(
        hass, Entry(), controller, config or {"entities": {"hk1": ["x"], "boiler01": ["x"]}}
    )
    return remote, controller, hass


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def fresh():
    Clock.now = datetime(2026, 1, 1, 22, 0, tzinfo=timezone.utc)
    Store.saved.clear()


def advance(**kwargs):
    Clock.now += timedelta(**kwargs)


def test_detection_covers_installed_and_configured():
    controller = Controller()
    controller.input[31061] = 510  # HK2: sensor not connected, not configured
    controller.input[31091] = 510  # HK3: sensor not connected, but configured
    remote, _, _ = make({"entities": {"hk1": ["x"], "hk3": ["x"], "hk5": ["x"]}}, controller)
    run(remote.async_setup())
    # HK5 is configured but reads 0: not installed
    assert remote.circuits == [1, 3]
    assert remote.boilers == [1]


def test_boiler_charge_keeps_circuit_in_setback():
    remote, controller, hass = make()
    run(remote.async_setup())
    run(remote.async_set_boiler(1, rc.BOILER_CHARGE, 53, until_reached=True))
    assert remote.phases == {1: "absenken"}
    written = {register: value for _, register, value in controller.writes}
    assert written[48001] == 42  # setback flow: curve 32.75 - 12 K = 20.75 °C
    assert written[48019] == 117  # raised until the pump runs
    assert len(hass.timers) == 1


def run_until_pause(remote):
    for _ in range(60):
        advance(minutes=1)
        run(remote._async_tick(Clock.now))
    assert remote.pause_until == remote.last_write + rc.FALLBACK_DELAY


def tick_with_setpoint(remote, controller, raw):
    controller.input[31032] = raw
    advance(minutes=1)
    run(remote._async_tick(Clock.now))


def test_hourly_pause_reads_the_time_program_again():
    remote, controller, hass = make()
    run(remote.async_setup())
    run(remote.async_set_boiler(1, rc.BOILER_OFF))
    first_write = remote.last_write
    run_until_pause(remote)
    paused_at = len(controller.writes)
    # The time program switched HK1 to heating meanwhile (curve 32.75 °C)
    tick_with_setpoint(remote, controller, 66)  # controller may still be overridden
    tick_with_setpoint(remote, controller, 66)  # first reading after the fallback
    assert len(controller.writes) == paused_at
    tick_with_setpoint(remote, controller, 66)  # steady: read and resume
    assert remote.pause_until is None
    assert remote.phases == {1: "heizen"}
    assert len(controller.writes) > paused_at
    assert remote.last_write > first_write


def test_phase_read_after_the_setpoint_ramp():
    remote, controller, _ = make()
    run(remote.async_setup())
    run(remote.async_set_boiler(1, rc.BOILER_OFF))
    run_until_pause(remote)
    tick_with_setpoint(remote, controller, 42)
    # After the fallback the controller ramps down from the heating curve.
    # 29 °C alone would read as heating.
    for raw in (58, 46, 42):
        tick_with_setpoint(remote, controller, raw)
        assert remote.pause_until is not None
    tick_with_setpoint(remote, controller, 41)
    assert remote.pause_until is None
    assert remote.phases == {1: "absenken"}


def test_pause_ends_after_at_most_eight_minutes():
    remote, controller, _ = make()
    run(remote.async_setup())
    run(remote.async_set_boiler(1, rc.BOILER_OFF))
    run_until_pause(remote)
    last_write = remote.last_write
    raw = 66
    while remote.pause_until is not None:
        raw = 40 if raw == 66 else 66
        tick_with_setpoint(remote, controller, raw)
    assert Clock.now - last_write == rc.MAX_PAUSE


def test_missing_curve_keeps_the_setback_flow():
    remote, controller, _ = make()
    run(remote.async_setup())
    run(remote.async_set_boiler(1, rc.BOILER_OFF))
    controller.failing.add(41032)
    advance(minutes=1)
    run(remote._async_tick(Clock.now))
    last = {register: value for _, register, value in controller.writes}
    # Not 0, which would make the controller heat with its heating curve
    assert last[48001] == 42


def test_missing_curve_does_not_start_the_override():
    remote, controller, _ = make()
    run(remote.async_setup())
    controller.failing.add(41032)
    with pytest.raises(HomeAssistantError):
        run(remote.async_set_boiler(1, rc.BOILER_OFF))
    assert controller.writes == []


def test_no_pause_when_no_circuit_is_on_automatic():
    remote, controller, _ = make()
    run(remote.async_setup())
    run(remote.async_set_circuit(1, rc.CIRCUIT_FIXED, 40))
    for _ in range(120):
        advance(minutes=1)
        run(remote._async_tick(Clock.now))
        assert remote.pause_until is None


def test_user_change_ends_the_pause():
    remote, controller, _ = make()
    run(remote.async_setup())
    run(remote.async_set_boiler(1, rc.BOILER_OFF))
    for _ in range(60):
        advance(minutes=1)
        run(remote._async_tick(Clock.now))
    assert remote.pause_until is not None
    writes = len(controller.writes)
    run(remote.async_set_boiler(1, target_temperature=60))
    assert remote.pause_until is None
    assert len(controller.writes) > writes
    # The next pause waits a while
    advance(minutes=1)
    run(remote._async_tick(Clock.now))
    assert remote.pause_until is None


def test_back_to_automatic_stops_writing():
    remote, controller, hass = make()
    run(remote.async_setup())
    run(remote.async_set_boiler(1, rc.BOILER_OFF))
    run(remote.async_set_boiler(1, rc.BOILER_AUTO))
    assert not remote.active
    assert hass.timers == []
    writes = len(controller.writes)
    run(remote._async_tick(Clock.now))
    assert len(controller.writes) == writes


def test_shutdown_during_write_does_not_restart_timer():
    remote, controller, hass = make()
    run(remote.async_setup())

    async def scenario():
        await remote.async_set_boiler(1, rc.BOILER_OFF)
        hass.timers.clear()
        remote._unsub_timer = None
        original = controller.write_register
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_write(address, value):
            started.set()
            await release.wait()
            await original(address, value)

        controller.write_register = slow_write
        tick = asyncio.create_task(remote._async_tick(Clock.now))
        await started.wait()
        shutdown = asyncio.create_task(remote.async_shutdown())
        await asyncio.sleep(0)
        release.set()
        await tick
        await shutdown

    run(scenario())
    assert hass.timers == []


def test_restored_choice_of_removed_circuit_is_dropped():
    Store.saved["froeling_lambdatronic_modbus.test.remote_control"] = {
        "circuits": {"1": {"mode": "automatik", "flow_temperature": 40.0},
                     "2": {"mode": "aus", "flow_temperature": 40.0}},
        "boilers": {},
    }
    remote, controller, hass = make()
    run(remote.async_setup())
    assert not remote.active
    assert controller.writes == []
    with pytest.raises(HomeAssistantError):
        run(remote.async_set_circuit(2, rc.CIRCUIT_OFF))


def test_restart_within_two_minutes_keeps_phases():
    remote, controller, _ = make()
    run(remote.async_setup())
    run(remote.async_set_boiler(1, rc.BOILER_OFF))
    run(remote.async_shutdown())
    # The override still runs on the controller, its flow setpoint shows it
    controller.input[31032] = 0
    advance(seconds=90)
    remote, controller, _ = make(controller=controller)
    run(remote.async_setup())
    assert remote.phases == {1: "absenken"}
    assert remote.active


def test_restart_after_the_controller_fell_back_reads_phases():
    remote, controller, _ = make()
    run(remote.async_setup())
    run(remote.async_set_boiler(1, rc.BOILER_OFF))
    run(remote.async_shutdown())
    controller.input[31032] = 66
    advance(minutes=10)
    remote, controller, _ = make(controller=controller)
    run(remote.async_setup())
    assert remote.phases == {1: "heizen"}


def test_charge_once_refused_when_tank_too_warm():
    remote, controller, _ = make()
    run(remote.async_setup())
    controller.input[31631] = 116  # 58 °C, starts only below 57
    with pytest.raises(HomeAssistantError) as err:
        run(remote.async_set_boiler(1, rc.BOILER_CHARGE, 60, until_reached=True))
    assert err.value.translation_key == "charge_cannot_start"
    assert not remote.active
    with pytest.raises(HomeAssistantError) as err:
        run(remote.async_set_boiler(1, rc.BOILER_CHARGE, 55, until_reached=True))
    assert err.value.translation_key == "charge_not_needed"


def test_charge_once_returns_to_automatic():
    remote, controller, hass = make()
    run(remote.async_setup())
    run(remote.async_set_boiler(1, rc.BOILER_CHARGE, 53, until_reached=True))
    controller.input[31633] = 100
    controller.input[31631] = 106  # 53 °C
    advance(minutes=1)
    run(remote._async_tick(Clock.now))
    assert remote.state.boilers[1].mode == rc.BOILER_AUTO
    assert not remote.active
    assert hass.timers == []


def test_target_change_does_not_restart_charge_timeout():
    remote, controller, _ = make()
    run(remote.async_setup())
    run(remote.async_set_boiler(1, rc.BOILER_CHARGE, 53, until_reached=True))
    started = remote.charge_started[1]
    advance(minutes=30)
    run(remote.async_set_boiler(1, target_temperature=54))
    assert remote.charge_started[1] == started


def test_offline_controller_does_not_crash_tick():
    remote, controller, _ = make()
    run(remote.async_setup())
    run(remote.async_set_boiler(1, rc.BOILER_OFF))
    controller.offline = True
    advance(minutes=1)
    run(remote._async_tick(Clock.now))
    assert remote.last_error
    controller.offline = False
    advance(minutes=1)
    run(remote._async_tick(Clock.now))
    assert remote.last_error is None


def test_user_sees_write_errors():
    remote, controller, _ = make()
    run(remote.async_setup())
    controller.offline = True
    with pytest.raises(HomeAssistantError):
        run(remote.async_set_boiler(1, rc.BOILER_OFF))


def test_detection_after_failed_first_poll():
    controller = Controller()
    controller.input[31061] = 70  # HK2 installed, not configured
    remote, _, _ = make(controller=controller)
    run(remote.async_setup(detect=False))
    assert remote.circuits == [1, 2]
    controller.offline = True
    remote, _, _ = make(controller=controller)
    run(remote.async_setup(detect=False))
    # No answer at all: the instances of the config flow
    assert remote.circuits == [1]


def test_operating_mode_during_the_override():
    remote, controller, _ = make()
    run(remote.async_setup())
    run(remote.async_set_boiler(1, rc.BOILER_OFF))
    advance(minutes=1)
    run(remote._async_tick(Clock.now))
    # The controller reports 9, the mode read before is used
    assert remote.operating_modes == {1: 1}
    last = {register: value for _, register, value in controller.writes}
    assert last[48001] == 42
    # Switching the circuit off with its operating mode applies right away
    run(remote.async_set_raw(48047, 0))
    last = {register: value for _, register, value in controller.writes}
    assert (last[48001], last[48029]) == (0, 0)
    advance(minutes=1)
    run(remote._async_tick(Clock.now))
    last = {register: value for _, register, value in controller.writes}
    assert (last[48001], last[48029]) == (0, 0)
