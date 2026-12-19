"""Button entity for Fröling Lambdatronic Modbus."""

import voluptuous as vol

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_platform

from .const import DOMAIN
from .remote_entities import BoilerChargeOnceButton, boiler_entities

SERVICE_CHARGE_ONCE = "charge_once"


async def async_setup_entry(hass: HomeAssistant, config_entry, async_add_entities):
    """Set up the button platform."""
    entry = hass.data[DOMAIN][config_entry.entry_id]
    async_add_entities(
        boiler_entities(entry["remote_control"], entry["config"], BoilerChargeOnceButton)
    )

    # One action for automations: charge once to a given target temperature
    platform = entity_platform.async_get_current_platform()
    platform.async_register_entity_service(
        SERVICE_CHARGE_ONCE,
        {
            vol.Optional("target_temperature"): vol.All(
                vol.Coerce(float), vol.Range(min=10, max=65)
            )
        },
        "async_charge_once",
    )
