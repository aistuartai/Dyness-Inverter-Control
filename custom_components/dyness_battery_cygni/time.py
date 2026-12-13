"""Time platform for Dyness Battery - Cygni Control."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .settings_entities import settings_times
from .tou_entities import tou_times


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(tou_times(coordinator, entry) + settings_times(coordinator, entry))
