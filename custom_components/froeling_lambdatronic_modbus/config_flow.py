"""Fröling Lambdatronic Modbus Config Flow."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.components.modbus import async_get_temporary_unit
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import selector
from homeassistant.helpers.translation import async_get_translations
from modbus_connection import (
    ModbusError,
    ModbusExceptionError,
    ModbusTcpParams,
    ModbusTimeoutError,
    ModbusUnit,
)

from .const import DOMAIN
from .entity_definitions import ENTITY_DEFINITIONS

_LOGGER = logging.getLogger(__name__)

BOILER_TYPES = ["pellet", "scheitholz", "kombi"]

# "Automatisch Zünden" (40136) has no effect on pure pellet boilers: on a PE1
# the value stays 0 while the boiler still ignites by itself several times a
# day, and writing 1 changed nothing. It is presumably meant for log wood and
# combined boilers, so it is only offered for those boiler types.
WOOD_ONLY_ENTITIES = {"automatisch_zuenden"}

# Offered, but not preselected: rarely needed and easy to misread. The
# boiler set temperature is the water temperature in the boiler itself, not
# in the hot water tank.
NOT_PRESELECTED_ENTITIES = {"kessel_solltemperatur", "automatisch_zuenden"}

# Input register of a temperature sensor every installed instance has. An
# instance that is not installed reports 0. An unconnected sensor reports
# about 127 °C (raw >= 254); the instance may still be installed, e.g. a
# pump circuit without flow sensor, so it is preselected.
DETECTION_REGISTERS = {
    **{f"hk{n}": 31031 + 30 * (n - 1) for n in range(1, 19)},
    **{f"boiler{n:02d}": 31631 + 30 * (n - 1) for n in range(1, 3)},
    **{f"puffer{n:02d}": 32001 + 40 * (n - 1) for n in range(1, 5)},
}


async def _async_detect_categories(unit: ModbusUnit) -> list[str]:
    """Return the default categories: detected instances plus all others.

    If the controller stops answering, the remaining categories are
    preselected as without detection: rather too many than missing ones.
    """
    categories = []
    answering = True
    for category in ENTITY_DEFINITIONS:
        register = DETECTION_REGISTERS.get(category)
        if register is None or not answering:
            categories.append(category)
            continue
        try:
            result = await unit.read_input_registers(register - 30001, 1)
        except ModbusExceptionError as exc:
            # The controller rejected the register: the instance is not there
            _LOGGER.debug("Could not detect %s: %s", category, exc)
            continue
        except ModbusError as exc:
            _LOGGER.warning("Detection stopped, no answer from the controller: %s", exc)
            answering = False
            categories.append(category)
            continue
        if not result or result[0] != 0:
            categories.append(category)
    return categories


def _offered_entities(config: dict[str, Any], category: str) -> dict[str, Any]:
    """Return the entity definitions of a category offered for selection."""
    definitions = ENTITY_DEFINITIONS[category]
    if config.get("boiler_type") == "pellet":
        return {
            entity_id: definition
            for entity_id, definition in definitions.items()
            if entity_id not in WOOD_ONLY_ENTITIES
        }
    return definitions


@asynccontextmanager
async def _async_temporary_unit(
    hass: HomeAssistant, config: dict[str, Any]
) -> AsyncIterator[ModbusUnit]:
    """Hold a temporary shared Modbus unit while a config flow uses it."""
    async with async_get_temporary_unit(
        hass,
        ModbusTcpParams(host=config["host"], port=config["port"]),
        config.get("device_id", 2),
    ) as unit:
        unit.require_timeout(config.get("timeout", 10))
        yield unit


async def _async_probe_device(
    hass: HomeAssistant, config: dict[str, Any]
) -> str | None:
    """Check that the configured endpoint responds to the selected device ID."""
    try:
        async with _async_temporary_unit(hass, config) as unit:
            try:
                await unit.read_input_registers(0, 1)
            except ModbusExceptionError:
                # A Modbus exception is still a response from the device.
                pass
    except ModbusTimeoutError:
        return "invalid_device_id"
    except (ModbusError, HomeAssistantError) as exc:
        _LOGGER.debug("Could not probe Modbus device: %s", exc)
        return "cannot_connect"
    return None


async def _read_value_helper(
    unit: ModbusUnit,
    definition: dict[str, Any],
    entity_id: str,
    platform: str,
    translations: dict,
) -> Any:
    """Read a value from the Modbus unit for preview purposes."""
    try:
        if "derived_from" in definition:
            total = 0
            for source_id, multiplier in definition["derived_from"].items():
                source_definition = next(
                    (
                        entities[source_id]
                        for entities in ENTITY_DEFINITIONS.values()
                        if source_id in entities
                    ),
                    None,
                )
                if source_definition is None:
                    return "N/A"

                source_value = await _read_value_helper(
                    unit,
                    source_definition,
                    source_id,
                    "sensor",
                    translations,
                )
                if not isinstance(source_value, (int, float)):
                    return source_value
                total += source_value * multiplier
            return total

        if "coil" in definition:
            result = await unit.read_coils(definition["coil"], 1)
            if result:
                return result[0]
        elif "discrete_input" in definition:
            result = await unit.read_discrete_inputs(
                definition["discrete_input"] - 10001, 1
            )
            if result:
                return int(result[0])
        elif "register" in definition:
            offset = (
                40001
                if definition.get("register_type") == "holding"
                or definition.get("type") in ["number", "select"]
                else 30001
            )
            read_method = (
                unit.read_holding_registers
                if offset == 40001
                else unit.read_input_registers
            )

            result = await read_method(definition["register"] - offset, 1)

            if result:
                raw_value = result[0]

                if definition.get("type") == "text":
                    if entity_id.startswith("kessel_fehlerpuffer_"):
                        state_translation_key = f"component.froeling_lambdatronic_modbus.entity.sensor.kessel_fehler.state.{raw_value}"
                    else:
                        state_translation_key = f"component.froeling_lambdatronic_modbus.entity.{platform}.{entity_id}.state.{raw_value}"
                    return translations.get(
                        state_translation_key, f"Unknown ({raw_value})"
                    )

                reg_type = definition.get("register_type", "input")
                is_signed = definition.get(
                    "signed",
                    reg_type in ("input", "holding")
                    and definition.get("type") != "select",
                )
                if is_signed and raw_value > 32767:
                    raw_value -= 65536

                scaling = definition.get("scaling", 1)
                decimals = definition.get("decimals", 0)
                scaled_value = raw_value / scaling

                if decimals == 0:
                    return int(scaled_value)
                return round(scaled_value, decimals)
    except ModbusError as e:
        _LOGGER.error("Error reading value for preview: %s", e)
        return "Error reading value"
    return "N/A"


class FroelingModbusConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Fröling Lambdatronic Modbus."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self.config: dict[str, Any] = {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        """Handle the initial step."""
        errors = {}

        if user_input is not None:
            error = await _async_probe_device(self.hass, user_input)
            if error is None:
                self.config.update(user_input)
                return await self.async_step_categories()
            errors["base"] = error

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required("name", default="Froeling"): str,
                    vol.Required("host"): str,
                    vol.Required("port", default=502): int,
                    vol.Required("device_id", default=2): int,
                    vol.Required("update_interval", default=60): int,
                }
            ),
            errors=errors,
        )

    async def async_step_categories(self, user_input: dict[str, Any] | None = None):
        """Select the boiler type and the categories, preselecting detected ones."""
        if user_input is not None:
            self.config.update(user_input)
            return await self.async_step_entities()

        try:
            async with _async_temporary_unit(self.hass, self.config) as unit:
                detected = await _async_detect_categories(unit)
        except HomeAssistantError as exc:
            _LOGGER.debug("Could not acquire temporary Modbus unit: %s", exc)
            return self.async_abort(reason="cannot_connect")

        return self.async_show_form(
            step_id="categories",
            data_schema=vol.Schema(
                {
                    vol.Required("boiler_type", default="pellet"): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=BOILER_TYPES,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                            translation_key="boiler_type",
                        ),
                    ),
                    vol.Required("categories", default=detected): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=list(ENTITY_DEFINITIONS.keys()),
                            multiple=True,
                            mode=selector.SelectSelectorMode.LIST,
                            translation_key="categories",
                        ),
                    ),
                }
            ),
        )

    async def async_step_entities(self, user_input: dict[str, Any] | None = None):
        """Handle the entities step."""
        if user_input is not None:
            self.config["entities"] = user_input
            entry_data = {k: v for k, v in self.config.items() if k != "entities"}
            entry_options = {"entities": user_input}
            return self.async_create_entry(
                title=self.config["name"],
                data=entry_data,
                options=entry_options,
            )

        schema = {}
        try:
            async with _async_temporary_unit(self.hass, self.config) as unit:
                translations = await async_get_translations(
                    self.hass,
                    self.hass.config.language,
                    "entity",
                    integrations=[DOMAIN],
                )

                for category in self.config.get("categories", []):
                    if category in ENTITY_DEFINITIONS:
                        options = []
                        for entity_id, definition in _offered_entities(
                            self.config, category
                        ).items():
                            platform = definition.get("type", "sensor")
                            if platform == "binary_sensor_from_register":
                                platform = "binary_sensor"
                            if platform == "text":
                                platform = "sensor"
                            translation_key = f"component.froeling_lambdatronic_modbus.entity.{platform}.{entity_id}.name"
                            translated_name = translations.get(
                                translation_key, entity_id
                            )

                            value = await _read_value_helper(
                                unit,
                                definition,
                                entity_id,
                                platform,
                                translations,
                            )

                            options.append(
                                {
                                    "label": f"{translated_name}: {value}",
                                    "value": entity_id,
                                }
                            )

                        default_values = [
                            opt["value"]
                            for opt in options
                            if opt["value"] not in NOT_PRESELECTED_ENTITIES
                        ]
                        schema[vol.Required(category, default=default_values)] = (
                            selector.SelectSelector(
                                selector.SelectSelectorConfig(
                                    options=options,
                                    multiple=True,
                                    mode=selector.SelectSelectorMode.LIST,
                                ),
                            )
                        )
        except HomeAssistantError as exc:
            _LOGGER.debug("Could not acquire temporary Modbus unit: %s", exc)
            return self.async_abort(reason="cannot_connect")

        return self.async_show_form(
            step_id="entities",
            data_schema=vol.Schema(schema),
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry):
        """Get the options flow for this handler."""
        return FroelingOptionsFlowHandler()


class FroelingOptionsFlowHandler(config_entries.OptionsFlow):
    """Handle options flow for Fröling Lambdatronic Modbus."""

    def __init__(self) -> None:
        """Initialize the options flow."""
        self.config: dict[str, Any] = {}

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        """Handle the initial options step."""
        config = {**self.config_entry.data, **self.config_entry.options}

        if user_input is not None:
            self.config = config
            self.config.update(user_input)

            error = await _async_probe_device(self.hass, self.config)
            if error is not None:
                return self.async_show_form(
                    step_id="init",
                    data_schema=self._build_init_schema(config),
                    errors={"base": "cannot_connect"},
                )

            return await self.async_step_entities()

        return self.async_show_form(
            step_id="init",
            data_schema=self._build_init_schema(config),
        )

    async def async_step_entities(self, user_input: dict[str, Any] | None = None):
        """Handle the entity selection options step."""
        if not self.config:
            self.config = {**self.config_entry.data, **self.config_entry.options}

        if user_input is not None:
            new_options = dict(self.config_entry.options)
            new_options["entities"] = user_input

            new_data = {k: v for k, v in self.config.items() if k != "entities"}
            self.hass.config_entries.async_update_entry(
                self.config_entry, data=new_data
            )
            return self.async_create_entry(title="", data=new_options)

        schema = {}
        current_entities = self.config.get("entities", {})

        try:
            async with _async_temporary_unit(self.hass, self.config) as unit:
                translations = await async_get_translations(
                    self.hass,
                    self.hass.config.language,
                    "entity",
                    integrations=[DOMAIN],
                )
                for category in self.config.get("categories", []):
                    if category in ENTITY_DEFINITIONS:
                        options = []
                        default_values = []

                        for entity_id, definition in _offered_entities(
                            self.config, category
                        ).items():
                            platform = definition.get("type", "sensor")
                            if platform == "binary_sensor_from_register":
                                platform = "binary_sensor"
                            if platform == "text":
                                platform = "sensor"
                            translation_key = f"component.froeling_lambdatronic_modbus.entity.{platform}.{entity_id}.name"
                            translated_name = translations.get(
                                translation_key, entity_id
                            )

                            value = await _read_value_helper(
                                unit,
                                definition,
                                entity_id,
                                platform,
                                translations,
                            )

                            options.append(
                                {
                                    "label": f"{translated_name}: {value}",
                                    "value": entity_id,
                                }
                            )

                            if category in current_entities:
                                if entity_id in current_entities[category]:
                                    default_values.append(entity_id)
                            elif entity_id not in NOT_PRESELECTED_ENTITIES:
                                # Category added now: preselect as in the setup
                                default_values.append(entity_id)

                        schema[vol.Required(category, default=default_values)] = (
                            selector.SelectSelector(
                                selector.SelectSelectorConfig(
                                    options=options,
                                    multiple=True,
                                    mode=selector.SelectSelectorMode.LIST,
                                )
                            )
                        )
        except HomeAssistantError as exc:
            _LOGGER.debug("Could not acquire temporary Modbus unit: %s", exc)
            return self.async_abort(reason="cannot_connect")

        return self.async_show_form(step_id="entities", data_schema=vol.Schema(schema))

    def _build_init_schema(self, config: dict[str, Any]) -> vol.Schema:
        """Build the initial options schema."""
        return vol.Schema(
            {
                vol.Required("name", default=config.get("name", "Froeling")): str,
                vol.Required("host", default=config.get("host", "")): str,
                vol.Required("port", default=config.get("port", 502)): int,
                vol.Required("device_id", default=config.get("device_id", 2)): int,
                vol.Required(
                    "update_interval", default=config.get("update_interval", 60)
                ): int,
                # Entries created before the boiler type existed keep offering
                # every entity, which is what "kombi" does.
                vol.Required(
                    "boiler_type", default=config.get("boiler_type", "kombi")
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=BOILER_TYPES,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                        translation_key="boiler_type",
                    ),
                ),
                vol.Required(
                    "categories",
                    default=config.get("categories", list(ENTITY_DEFINITIONS.keys())),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=list(ENTITY_DEFINITIONS.keys()),
                        multiple=True,
                        mode=selector.SelectSelectorMode.LIST,
                        translation_key="categories",
                    ),
                ),
            }
        )
