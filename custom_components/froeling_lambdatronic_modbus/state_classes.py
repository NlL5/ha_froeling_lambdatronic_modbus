"""Default state classes, so Home Assistant keeps long-term statistics."""

from __future__ import annotations

from typing import Any

MEASUREMENT = "measurement"
TOTAL_INCREASING = "total_increasing"

# Counters that only grow (a reset, e.g. after maintenance, starts a new cycle)
COUNTER_WORDS = ("zaehler", "verbrauch", "starts")


def default_state_class(entity_id: str, definition: dict[str, Any]) -> str | None:
    """Return the state class of a numeric sensor without an explicit one."""
    if definition.get("type", "sensor") != "sensor":
        # Text sensors (states, error buffer) have no statistics
        return None
    unit = definition.get("unit")
    if any(word in entity_id for word in COUNTER_WORDS):
        return TOTAL_INCREASING
    if unit == "h":
        # Operating hours grow, the remaining hours until the ash warning fall
        return MEASUREMENT if entity_id.startswith("verbleibende") else TOTAL_INCREASING
    if unit:
        return MEASUREMENT
    return None
