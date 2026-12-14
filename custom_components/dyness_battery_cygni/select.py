"""Select entities for Dyness Battery - Cygni Control."""
from __future__ import annotations

import asyncio
import logging

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .config_entity import PENDING_CONFIRM_TTL
from .tou_entities import tou_selects

_LOGGER = logging.getLogger(__name__)

# Maps display label → API value sent to SetWorkModeSetting
# Off-grid (mode 1) deliberately excluded — must be set on the inverter directly
WORK_MODE_OPTIONS: dict[str, str] = {
    "Self-use":          "0",
    "Backup":            "2",
    "TOU (Time of Use)": "3",
}

# Reverse map: API value → display label (for reading current state)
WORK_MODE_LABELS: dict[str, str] = {v: k for k, v in WORK_MODE_OPTIONS.items()}


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities
) -> None:
    coordinator = entry.runtime_data
    async_add_entities([DynessWorkModeSelect(coordinator, entry), *tou_selects(coordinator, entry)])


class DynessWorkModeSelect(CoordinatorEntity, SelectEntity):
    """Work mode selector for the Dyness Cygni inverter."""

    _attr_has_entity_name = True
    _attr_translation_key = "work_mode_select"
    _attr_icon = "mdi:battery-sync"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = list(WORK_MODE_OPTIONS.keys())

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_work_mode_select"
        # Selected mode held until read-back agrees (cloud read-back lags the write).
        self._pending_option: str | None = None
        self._pending_since_seq: int = 0
        self._pending_until: float = 0.0

    @property
    def device_info(self):
        return self.coordinator.ha_device_info

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success

    def _option_from_coordinator(self) -> str | None:
        data = self.coordinator.data or {}
        rb = data.get("settings_readback") or {}
        raw = rb.get("work_mode") if rb.get("work_mode") is not None else data.get("runModel")
        if raw is None:
            return None
        if raw in WORK_MODE_LABELS:
            return WORK_MODE_LABELS[raw]
        if raw in WORK_MODE_OPTIONS:
            return raw
        return None

    @property
    def current_option(self) -> str | None:
        if self._pending_option is not None:
            return self._pending_option
        return self._option_from_coordinator()

    def _readback_seq(self) -> int:
        return self.coordinator.settings_fetch_seqs.get("v2_work_mode_setting", 0)

    def _release_pending_if_confirmed(self) -> None:
        if self._pending_option is None:
            return
        if self._option_from_coordinator() == self._pending_option:
            self._pending_option = None
            return
        readback_used = ((self.coordinator.data or {}).get("settings_readback") or {}).get("work_mode") is not None
        seq = self._readback_seq()
        fresh = seq > self._pending_since_seq or not readback_used
        if not fresh:
            return  # nothing newer than the (possibly stale) data at write time
        if asyncio.get_running_loop().time() >= self._pending_until:
            self._pending_option = None  # read-back still disagrees after the TTL: show the inverter's value
        else:
            self._pending_since_seq = seq  # consumed a stale fetch; wait for a newer one

    @callback
    def _handle_coordinator_update(self) -> None:
        self._release_pending_if_confirmed()
        super()._handle_coordinator_update()

    async def async_select_option(self, option: str) -> None:
        """Called when the user picks a new option in the UI."""
        if option not in WORK_MODE_OPTIONS:
            raise HomeAssistantError(f"Invalid work mode option: {option}")

        api_value = WORK_MODE_OPTIONS[option]
        _LOGGER.debug("DynessWorkModeSelect: selecting '%s' (api value '%s')", option, api_value)

        self._pending_option = option
        self._pending_since_seq = self._readback_seq()
        self._pending_until = asyncio.get_running_loop().time() + PENDING_CONFIRM_TTL
        self.async_write_ha_state()

        try:
            await self.coordinator.async_set_work_mode(api_value)
        except HomeAssistantError:
            self._pending_option = None
            self.async_write_ha_state()
            raise
        except Exception as err:
            self._pending_option = None
            self.async_write_ha_state()
            _LOGGER.error("DynessWorkModeSelect: unexpected error: %s", err, exc_info=True)
            raise HomeAssistantError(f"Failed to set work mode: {err}") from err
