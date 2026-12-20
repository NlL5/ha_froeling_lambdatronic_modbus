"""Entities that control the setpoint override ("Kesselfernsteuerung")."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.button import ButtonEntity
from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.components.select import SelectEntity
from homeassistant.const import UnitOfTemperature
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity

from .const import DOMAIN
from .entity_definitions import ENTITY_DEFINITIONS
from .override import BOILER_CHARGE, BOILER_MODES, CIRCUIT_MODES
from .remote_control import RemoteControl


def circuit_enabled(config: dict[str, Any], circuit: int) -> bool:
    """Return True if the heating circuit's category is set up."""
    return bool(config.get("entities", {}).get(f"hk{circuit}"))


def boiler_enabled(config: dict[str, Any], boiler: int) -> bool:
    """Return True if the tank's category is set up or has no category at all."""
    category = f"boiler{boiler:02d}"
    if category not in ENTITY_DEFINITIONS:
        return True
    return bool(config.get("entities", {}).get(category))


class RemoteControlEntity(Entity):
    """Base class for entities backed by the remote control state."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self, remote: RemoteControl, config: dict[str, Any], key: str, number: int | None
    ) -> None:
        """Initialize."""
        self.remote = remote
        self.number = number
        self._device_name = config["name"]
        suffix = f"{key}_{number}" if number is not None else key
        self._attr_unique_id = f"{self._device_name}_{suffix}"
        self._attr_translation_key = key
        if number is not None:
            self._attr_translation_placeholders = {"n": str(number)}

    async def async_added_to_hass(self) -> None:
        """Follow changes of the remote control state."""
        self.async_on_remove(self.remote.async_add_listener(self.async_write_ha_state))

    @property
    def device_info(self) -> DeviceInfo:
        """Return the device info."""
        return DeviceInfo(
            identifiers={(DOMAIN, self._device_name)},
            name=self._device_name,
            manufacturer="Froeling",
            model="Lambdatronic Modbus",
        )


class CircuitOverrideSelect(RemoteControlEntity, SelectEntity):
    """Automatic, fixed flow temperature or off for one heating circuit."""

    _attr_options = CIRCUIT_MODES

    def __init__(self, remote: RemoteControl, config: dict[str, Any], circuit: int) -> None:
        """Initialize."""
        super().__init__(remote, config, "hk_fernsteuerung", circuit)

    @property
    def current_option(self) -> str:
        """Return the chosen mode."""
        return self.remote.state.circuits[self.number].mode

    async def async_select_option(self, option: str) -> None:
        """Change the mode."""
        await self.remote.async_set_circuit(self.number, mode=option)


class CircuitFlowNumber(RemoteControlEntity, NumberEntity):
    """Flow temperature used in the mode "Vorlauf fest"."""

    _attr_device_class = NumberDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_native_min_value = 10
    _attr_native_max_value = 75
    _attr_native_step = 0.5
    _attr_mode = NumberMode.BOX

    def __init__(self, remote: RemoteControl, config: dict[str, Any], circuit: int) -> None:
        """Initialize."""
        super().__init__(remote, config, "hk_fernsteuerung_vorlauf", circuit)

    @property
    def native_value(self) -> float:
        """Return the flow temperature."""
        return self.remote.state.circuits[self.number].flow_temperature

    async def async_set_native_value(self, value: float) -> None:
        """Store the flow temperature; it applies in the mode "Vorlauf fest"."""
        await self.remote.async_set_circuit(self.number, flow_temperature=value)


class BoilerOverrideSelect(RemoteControlEntity, SelectEntity):
    """Automatic, charge or do not charge for one hot water tank."""

    _attr_options = BOILER_MODES

    def __init__(self, remote: RemoteControl, config: dict[str, Any], boiler: int) -> None:
        """Initialize."""
        super().__init__(remote, config, "boiler_fernsteuerung", boiler)

    @property
    def current_option(self) -> str:
        """Return the chosen mode."""
        return self.remote.state.boilers[self.number].mode

    async def async_select_option(self, option: str) -> None:
        """Change the mode."""
        await self.remote.async_set_boiler(self.number, mode=option)


class BoilerTargetNumber(RemoteControlEntity, NumberEntity):
    """Target temperature used by "Laden" and "einmal laden"."""

    _attr_device_class = NumberDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_native_min_value = 10
    _attr_native_max_value = 65
    _attr_native_step = 0.5
    _attr_mode = NumberMode.BOX

    def __init__(self, remote: RemoteControl, config: dict[str, Any], boiler: int) -> None:
        """Initialize."""
        super().__init__(remote, config, "boiler_fernsteuerung_zieltemperatur", boiler)

    @property
    def native_value(self) -> float:
        """Return the target temperature."""
        return self.remote.state.boilers[self.number].target_temperature

    async def async_set_native_value(self, value: float) -> None:
        """Store the target temperature; it applies while charging."""
        await self.remote.async_set_boiler(self.number, target_temperature=value)


class BoilerChargeOnceButton(RemoteControlEntity, ButtonEntity):
    """Charge the tank once to the target temperature, then return to automatic."""

    def __init__(self, remote: RemoteControl, config: dict[str, Any], boiler: int) -> None:
        """Initialize."""
        super().__init__(remote, config, "boiler_einmal_laden", boiler)

    async def async_press(self) -> None:
        """Start the one-time charge."""
        await self.async_charge_once()

    async def async_charge_once(self, target_temperature: float | None = None) -> None:
        """Charge once, optionally to a new target temperature."""
        await self.remote.async_set_boiler(
            self.number,
            mode=BOILER_CHARGE,
            target_temperature=target_temperature,
            until_reached=True,
        )


class OverrideActiveBinarySensor(RemoteControlEntity, BinarySensorEntity):
    """On while the integration keeps the override alive."""

    def __init__(self, remote: RemoteControl, config: dict[str, Any]) -> None:
        """Initialize."""
        super().__init__(remote, config, "fernsteuerung_aktiv", None)

    @property
    def is_on(self) -> bool:
        """Return True while any circuit or tank is overridden."""
        return self.remote.active

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return when the override was written and when it expires."""
        return {
            "last_write": self.remote.last_write,
            "expires": self.remote.expires,
            "last_error": self.remote.last_error,
            # Hourly pause to follow the time programs of circuits on automatic
            "paused_until": self.remote.pause_until,
            "heating_circuits": self.remote.circuits,
            "hot_water_tanks": self.remote.boilers,
            # What circuits on automatic keep doing while the override runs
            "heating_circuit_phases": self.remote.phases if self.remote.active else {},
        }


def circuit_entities(remote: RemoteControl, config: dict[str, Any], cls) -> list:
    """Create one entity per installed and set up heating circuit."""
    return [cls(remote, config, n) for n in remote.circuits if circuit_enabled(config, n)]


def boiler_entities(remote: RemoteControl, config: dict[str, Any], cls) -> list:
    """Create one entity per installed and set up hot water tank."""
    return [cls(remote, config, n) for n in remote.boilers if boiler_enabled(config, n)]

