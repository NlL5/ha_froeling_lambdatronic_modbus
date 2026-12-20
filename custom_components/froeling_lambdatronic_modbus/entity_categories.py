"""Entity categories, so the device page separates controls, settings and diagnostics."""

from __future__ import annotations

from typing import Any

from homeassistant.const import EntityCategory

# Operating counters and internal values
DIAGNOSTIC_WORDS = ("stunden", "brennerstarts", "zuendungsstarts", "zaehler", "resetierbar")
DIAGNOSTIC_ENTITIES = {
    "boardtemperatur",
    "tuerkontakt",
    "stb",
    "notaus",
    "kesselfreigabe",
}
# Shown as regular sensors although the words above match: users act on them
PRIMARY_ENTITIES = {
    "verbleibende_heizstunden_bis_zur_asche_entleeren_warnung",
    # The most recent error stays visible, older ones are diagnostics
    "kessel_fehlerpuffer_1",
}

# Writable platforms. Holding registers 40001-47999 are persistent
# parameters (settings). The registers 48001+ (setpoint override and
# operating mode of the heating circuits) are controls.
WRITABLE_TYPES = {"number", "select", "time"}
OVERRIDE_REGISTERS_START = 48001


def entity_category(entity_id: str, definition: dict[str, Any]) -> EntityCategory | None:
    """Return the entity category of an entity definition."""
    if entity_id in PRIMARY_ENTITIES:
        return None
    if definition.get("type") in WRITABLE_TYPES:
        register = definition.get("register")
        if register is not None and 40001 <= register < OVERRIDE_REGISTERS_START:
            return EntityCategory.CONFIG
        return None
    if entity_id in DIAGNOSTIC_ENTITIES or entity_id.startswith("kessel_fehlerpuffer_"):
        return EntityCategory.DIAGNOSTIC
    if any(word in entity_id for word in DIAGNOSTIC_WORDS):
        return EntityCategory.DIAGNOSTIC
    return None
