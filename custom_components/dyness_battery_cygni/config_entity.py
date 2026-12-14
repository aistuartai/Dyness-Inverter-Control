"""Shared base for the editable configuration entities (TOU, battery, peak, load).

Every entity registers itself in a coordinator ref dict (``_tou_entity_refs`` or
``_settings_entity_refs``) so stage buttons can read values at press time. Values
auto-sync from the Get*Setting read-back unless edited locally (``_dirty``), and a
confirmed value is held until a *newer* fetch of its own endpoint agrees or the
TTL expires.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Iterable
from datetime import time as dt_time
from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.components.persistent_notification import (
    async_create as pn_async_create,
    async_dismiss as pn_async_dismiss,
)
from homeassistant.components.select import SelectEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.components.time import TimeEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .parsers import readback_source

PENDING_CONFIRM_TTL = 120.0  # seconds to hold a confirmed value if cloud read-back lags

TOU_REFS = "_tou_entity_refs"
SETTINGS_REFS = "_settings_entity_refs"


def parse_hhmm(value: str) -> dt_time:
    return dt_time(*map(int, value.split(":")))


def _same_value(current, staged) -> bool:
    """Stage stores numbers as int, so compare numbers at that precision."""
    if isinstance(current, float) and isinstance(staged, (int, float)) and not isinstance(staged, bool):
        return int(current) == int(staged)
    return current == staged


# ── Read-back + dirty-edit mixin ──────────────────────────────────────────────

class _ReadbackMixin:
    """Auto-syncs an entity from coordinator ``settings_readback`` unless edited locally.

    Protects both manual UI edits and multi-step automations from being clobbered by
    background polls, and holds confirmed values until cloud read-back catches up (or TTL).
    """

    _readback_key: str | None = None
    _fallback_data_key: str | None = None
    _is_time_entity: bool = False

    def _init_readback(
        self, readback_key: str | None, fallback_data_key: str | None = None
    ) -> None:
        self._readback_key = readback_key
        self._fallback_data_key = fallback_data_key
        self._dirty: bool = False
        self._pending_expected = None
        self._pending_until: float = 0.0
        self._pending_since_seq: int = 0

    def mark_dirty(self) -> None:
        self._dirty = True
        self._pending_expected = None
        self._pending_until = 0.0
        self._pending_since_seq = 0

    def mark_confirmed(self, expected_value) -> None:
        self._dirty = False
        self._pending_expected = expected_value
        self._pending_since_seq = self._readback_seq()
        try:
            self._pending_until = asyncio.get_running_loop().time() + PENDING_CONFIRM_TTL
        except RuntimeError:
            self._pending_until = 0.0

    def clear_local_edits(self) -> None:
        self._dirty = False
        self._pending_expected = None
        self._pending_until = 0.0
        self._pending_since_seq = 0

    def _readback_seq(self) -> int:
        """Successful fetch count of the endpoint behind this entity's read-back key."""
        seqs = getattr(self.coordinator, "settings_fetch_seqs", None)
        if not isinstance(seqs, dict):
            return 0
        return seqs.get(readback_source(self._readback_key), 0)

    def _raw_inverter_value(self):
        data = self.coordinator.data or {}
        if self._readback_key is not None:
            rb = data.get("settings_readback")
            if isinstance(rb, dict) and self._readback_key in rb:
                return rb[self._readback_key]
        if self._fallback_data_key is not None:
            val = data.get(self._fallback_data_key)
            if val is not None:
                return val
        return None

    @property
    def inverter_value(self):
        return self._raw_inverter_value()

    def _current_local_value(self):  # pragma: no cover - implemented by subclasses
        raise NotImplementedError

    def _apply_inverter_value(self, value) -> None:  # pragma: no cover - implemented by subclasses
        raise NotImplementedError

    def _values_match(self, inv, local) -> bool:
        return inv == local

    def _format_inverter_attr(self, inv):
        if isinstance(inv, dt_time):
            return inv.strftime("%H:%M")
        return inv

    def _sync_from_readback(self) -> None:
        inv = self.inverter_value
        if inv is None or self._dirty:
            return
        if self._pending_expected is not None:
            current_seq = self._readback_seq()
            if current_seq <= self._pending_since_seq:
                # No newer fetch of this endpoint since Confirm (or since last consumed stale fetch).
                return
            try:
                now = asyncio.get_running_loop().time()
            except RuntimeError:
                now = self._pending_until
            if self._values_match(inv, self._pending_expected) or now >= self._pending_until:
                self._pending_expected = None
                self._pending_until = 0.0
                self._pending_since_seq = 0
            else:
                # Consumed this stale post-write fetch; wait for a newer fetch before TTL can expire.
                self._pending_since_seq = current_seq
                return
        self._apply_inverter_value(inv)

    @callback
    def _handle_coordinator_update(self) -> None:
        self._sync_from_readback()
        self.async_write_ha_state()

    @property
    def extra_state_attributes(self) -> dict | None:
        inv = self.inverter_value
        if inv is None:
            return None
        attrs: dict = {
            "inverter_value": self._format_inverter_attr(inv),
            "in_sync": self._values_match(inv, self._current_local_value()),
            "pending_edit": self._dirty,
        }
        if self._is_time_entity:
            fmt = (self.coordinator.data or {}).get("settings_time_format")
            if fmt:
                attrs["time_format"] = fmt
        return attrs


# ── Entity bases ──────────────────────────────────────────────────────────────

class ConfigEntity(_ReadbackMixin, CoordinatorEntity, RestoreEntity):
    """Editable, restorable, read-back-synced setting registered under ``refs_attr``."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator,
        entry: ConfigEntry,
        *,
        uid_suffix: str,
        ref_key: str,
        refs_attr: str,
        tk: str,
        icon: str | None = None,
        readback_key: str | None = None,
        fallback_data_key: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._ref_key = ref_key
        self._refs_attr = refs_attr
        self._attr_unique_id = f"{entry.entry_id}_{uid_suffix}"
        self._attr_translation_key = tk
        if icon is not None:
            self._attr_icon = icon
        self._init_readback(readback_key, fallback_data_key)

    @property
    def device_info(self):
        return self.coordinator.ha_device_info

    def _restore(self, state: str) -> None:  # pragma: no cover - implemented by subclasses
        raise NotImplementedError

    def _local_edit(self) -> None:
        """Record a user/automation edit: hold it against background read-back."""
        if self._readback_key is not None:
            self.mark_dirty()
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        getattr(self.coordinator, self._refs_attr)[self._ref_key] = self
        if (state := await self.async_get_last_state()) is not None:
            self._restore(state.state)
        self._sync_from_readback()


class ConfigSwitch(ConfigEntity, SwitchEntity):
    def __init__(self, coordinator, entry, *, default_on: bool,
                 refresh_on_enable: bool = False, **kwargs: Any) -> None:
        super().__init__(coordinator, entry, **kwargs)
        self._is_on: bool = default_on
        self._refresh_on_enable = refresh_on_enable

    @property
    def is_on(self) -> bool:
        return self._is_on

    def _current_local_value(self) -> bool:
        return self._is_on

    def _apply_inverter_value(self, value) -> None:
        self._is_on = bool(value)

    def _restore(self, state: str) -> None:
        self._is_on = state == "on"

    async def async_turn_on(self, **kwargs) -> None:
        self._is_on = True
        self._local_edit()
        if self._refresh_on_enable:
            self.hass.async_create_task(self.coordinator.async_refresh_settings())

    async def async_turn_off(self, **kwargs) -> None:
        self._is_on = False
        self._local_edit()


class ConfigNumber(ConfigEntity, NumberEntity):
    _attr_mode = NumberMode.SLIDER

    def __init__(self, coordinator, entry, *, min_v: float, max_v: float, step: float,
                 unit: str | None, default: float, **kwargs: Any) -> None:
        super().__init__(coordinator, entry, **kwargs)
        self._attr_native_min_value = min_v
        self._attr_native_max_value = max_v
        self._attr_native_step = step
        self._attr_native_unit_of_measurement = unit
        self._value: float = float(default)

    @property
    def native_value(self) -> float:
        return self._value

    @property
    def inverter_value(self) -> float | None:
        val = self._raw_inverter_value()
        return None if val is None else float(val)

    def _current_local_value(self) -> float:
        return self._value

    def _apply_inverter_value(self, value) -> None:
        val = float(value)
        if self._attr_native_min_value <= val <= self._attr_native_max_value:
            self._value = val

    def _restore(self, state: str) -> None:
        try:
            self._value = float(state)
        except ValueError:
            pass

    async def async_set_native_value(self, value: float) -> None:
        self._value = value
        self._local_edit()


class ConfigTime(ConfigEntity, TimeEntity):
    _attr_icon = "mdi:clock-outline"
    _is_time_entity = True

    def __init__(self, coordinator, entry, *, default: dt_time, **kwargs: Any) -> None:
        super().__init__(coordinator, entry, **kwargs)
        self._value: dt_time = default

    @property
    def native_value(self) -> dt_time:
        return self._value

    def _current_local_value(self) -> dt_time:
        return self._value

    def _apply_inverter_value(self, value) -> None:
        if isinstance(value, dt_time):
            self._value = value

    def _restore(self, state: str) -> None:
        try:
            parts = state.split(":")
            self._value = dt_time(int(parts[0]), int(parts[1]))
        except (ValueError, IndexError):
            pass

    async def async_set_value(self, value: dt_time) -> None:
        self._value = value
        self._local_edit()


class ConfigSelect(ConfigEntity, SelectEntity):
    def __init__(self, coordinator, entry, *, options: list[str], default: str,
                 **kwargs: Any) -> None:
        super().__init__(coordinator, entry, **kwargs)
        self._attr_options = options
        self._current: str = default

    @property
    def current_option(self) -> str:
        return self._current

    def _current_local_value(self) -> str:
        return self._current

    def _apply_inverter_value(self, value) -> None:
        if value in self._attr_options:
            self._current = value

    def _restore(self, state: str) -> None:
        if state in self._attr_options:
            self._current = state

    async def async_select_option(self, option: str) -> None:
        self._current = option
        self._local_edit()


# ── Buttons ───────────────────────────────────────────────────────────────────

class ConfigButton(CoordinatorEntity, ButtonEntity):
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _refs_attr: str = SETTINGS_REFS

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_{self._attr_translation_key}"

    @property
    def device_info(self):
        return self.coordinator.ha_device_info

    def _refs(self) -> dict:
        return getattr(self.coordinator, self._refs_attr)

    def _require(self, keys: Iterable[str], what: str) -> dict:
        refs = self._refs()
        missing = [k for k in keys if k not in refs]
        if missing:
            raise HomeAssistantError(f"{what} entities not ready: {missing}")
        return refs

    def _notify(self, notification_id: str, title: str, message: str) -> None:
        pn_async_create(self.hass, message=message, title=title, notification_id=notification_id)


class StageButton(ConfigButton):
    """Snapshot the current entity values, validate, and preview them in a notification."""

    _attr_icon = "mdi:clipboard-check-outline"
    _staged_attr: str
    _notification_id: str
    _title: str

    def _build(self) -> tuple[Any, str]:  # pragma: no cover - implemented by subclasses
        """Return ``(staged_payload, preview_message)``; raise HomeAssistantError if invalid."""
        raise NotImplementedError

    async def async_press(self) -> None:
        staged, message = self._build()
        setattr(self.coordinator, self._staged_attr, staged)
        self._notify(self._notification_id, self._title, message)


class ConfirmButton(ConfigButton):
    """Send the staged snapshot; hold the sent values on the entities until read-back agrees."""

    _attr_icon = "mdi:send-check"
    _staged_attr: str
    _stage_notification_id: str
    _applied_notification_id: str
    _not_staged_message: str
    _applied_title: str
    _applied_message: str

    def _expected(self, staged) -> Iterable[tuple[str, Any]]:  # pragma: no cover
        raise NotImplementedError

    def _send(self, staged) -> Awaitable[None]:  # pragma: no cover
        raise NotImplementedError

    async def async_press(self) -> None:
        staged = getattr(self.coordinator, self._staged_attr)
        if not staged:
            raise HomeAssistantError(self._not_staged_message)
        refs = self._refs()
        pairs = [
            (entity, expected)
            for ref_key, expected in self._expected(staged)
            if expected is not None and (entity := refs.get(ref_key)) is not None
        ]
        # Stage took a snapshot; anything edited (or auto-synced) since would be silently
        # overwritten by the snapshot, so make the user review it again instead.
        changed = [
            entity.name or entity.entity_id
            for entity, expected in pairs
            if not _same_value(entity._current_local_value(), expected)
        ]
        if changed:
            raise HomeAssistantError(
                f"Changed since Stage: {', '.join(map(str, changed))}. "
                "Press Stage again to review the current values before confirming."
            )
        touched = []
        for entity, expected in pairs:
            entity.mark_confirmed(expected)
            touched.append(entity)
        try:
            await self._send(staged)
        except Exception:
            for entity in touched:
                entity.mark_dirty()
            raise
        setattr(self.coordinator, self._staged_attr, None)
        pn_async_dismiss(self.hass, notification_id=self._stage_notification_id)
        self._notify(self._applied_notification_id, self._applied_title, self._applied_message)
