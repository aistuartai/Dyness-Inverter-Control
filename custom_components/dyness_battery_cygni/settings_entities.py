"""Battery, Peak Control, Load Control and Generator settings entities.

Boolean on/off encoding is handled in payloads.py (1=On for TOU; 0=On for Peak
and Load Control per V1.2 spec and hardware verification).
"""
from __future__ import annotations

import logging
from datetime import time as dt_time
from functools import partial

from homeassistant.const import UnitOfPower
from homeassistant.exceptions import HomeAssistantError

from .config_entity import (
    SETTINGS_REFS,
    TOU_REFS,
    ConfigButton,
    ConfigNumber,
    ConfigSwitch,
    ConfigTime,
    ConfirmButton,
    StageButton,
    parse_hhmm,
)

_LOGGER = logging.getLogger(__name__)

_NOTIFICATION_BATTERY  = "dyness_battery_settings_stage"
_NOTIFICATION_PEAK     = "dyness_peak_settings_stage"
_NOTIFICATION_LOAD     = "dyness_load_settings_stage"
_NOTIFICATION_APPLIED  = "dyness_settings_applied"

_BATTERY_KEYS = ("battery_on_grid_dod", "battery_off_grid_dod",
                 "battery_charge_limit", "battery_off_grid_charge_limit")
_PEAK_KEYS = ("peak_enabled", "peak_trigger_soc", "peak_start", "peak_end", "peak_power")
_LOAD_KEYS = (
    "load_switch", "load_force_close_start", "load_force_close_end",
    "load_force_off_grid_only", "load_always_close_on_grid",
    "load_relay_close_soc", "load_relay_open_soc", "load_pv_threshold",
)


def _settings(cls, coordinator, entry, key: str, *, readback: bool = True, **kwargs):
    """A settings entity whose unique-id suffix, ref key and translation key are all ``key``."""
    return cls(
        coordinator, entry,
        uid_suffix=key, ref_key=key, tk=key, refs_attr=SETTINGS_REFS,
        readback_key=key if readback else None, **kwargs,
    )


# ── Per-platform factories ────────────────────────────────────────────────────

def settings_switches(coordinator, entry) -> list[ConfigSwitch]:
    sw = partial(_settings, ConfigSwitch, coordinator, entry)
    return [
        sw("peak_supported", readback=False, default_on=False,
           icon="mdi:help-circle-outline", refresh_on_enable=True),
        sw("peak_enabled", default_on=False, icon="mdi:chart-bell-curve"),
        sw("load_supported", readback=False, default_on=False,
           icon="mdi:help-circle-outline", refresh_on_enable=True),
        sw("load_switch", default_on=False, icon="mdi:electric-switch"),
        sw("load_force_off_grid_only", default_on=False, icon="mdi:transmission-tower-off"),
        sw("load_always_close_on_grid", default_on=False, icon="mdi:transmission-tower"),
        # Placeholder for a future generator feature; not sent anywhere yet.
        sw("generator_connected", readback=False, default_on=False, icon="mdi:engine"),
    ]


def settings_numbers(coordinator, entry) -> list[ConfigNumber]:
    num = partial(_settings, ConfigNumber, coordinator, entry)
    return [
        num("battery_on_grid_dod", min_v=0, max_v=95, step=5, unit="%", default=20,
            icon="mdi:battery-arrow-down-outline", fallback_data_key="onGridDischargeDepth"),
        num("battery_off_grid_dod", min_v=0, max_v=95, step=5, unit="%", default=20,
            icon="mdi:battery-arrow-down-outline", fallback_data_key="offGridDischargeDepth"),
        num("battery_charge_limit", min_v=10, max_v=100, step=5, unit="%", default=100,
            icon="mdi:battery-arrow-up-outline"),
        num("battery_off_grid_charge_limit", min_v=10, max_v=100, step=5, unit="%", default=100,
            icon="mdi:battery-arrow-up-outline"),
        num("peak_trigger_soc", min_v=0, max_v=100, step=5, unit="%", default=50,
            icon="mdi:battery-50"),
        # Spec V1.2 p.61 allows 0-9999 W; step 10 gives max 9990 W and small values (e.g. 30 W) for near-zero import.
        num("peak_power", min_v=0, max_v=9990, step=10, unit=UnitOfPower.WATT, default=1000,
            icon="mdi:lightning-bolt"),
        num("load_relay_close_soc", min_v=0, max_v=100, step=5, unit="%", default=80,
            icon="mdi:electric-switch-closed"),
        num("load_relay_open_soc", min_v=0, max_v=100, step=5, unit="%", default=20,
            icon="mdi:electric-switch"),
        num("load_pv_threshold", min_v=0, max_v=10000, step=100, unit=UnitOfPower.WATT, default=500,
            icon="mdi:solar-power"),
    ]


def settings_times(coordinator, entry) -> list[ConfigTime]:
    tm = partial(_settings, ConfigTime, coordinator, entry)
    return [
        tm("peak_start", default=dt_time(16, 0)),
        tm("peak_end", default=dt_time(21, 0)),
        tm("load_force_close_start", default=dt_time(22, 0)),
        tm("load_force_close_end", default=dt_time(6, 0)),
    ]


def settings_buttons(coordinator, entry) -> list[ConfigButton]:
    return [
        cls(coordinator, entry)
        for cls in (
            BatteryStageButton, BatteryConfirmButton,
            PeakStageButton, PeakConfirmButton,
            LoadStageButton, LoadConfirmButton,
            SyncSettingsButton,
        )
    ]


# ── Notification formatters ───────────────────────────────────────────────────

def _with_inverter_value(entity) -> str:
    """``80%``, or ``80% (inverter currently 85%)`` when the inverter reports something else."""
    text = f"{int(entity.native_value)}%"
    inverter_value = entity.inverter_value
    if inverter_value is not None and inverter_value != entity.native_value:
        text += f" (inverter currently {inverter_value:g}%)"
    return text


def _fmt_battery(refs) -> str:
    dods = (refs["battery_on_grid_dod"], refs["battery_off_grid_dod"])
    drift = any(e.inverter_value is not None and e.inverter_value != e.native_value for e in dods)
    lines = [
        "**Proposed Battery Settings**", "",
        f"  • On-Grid Discharge Depth: {_with_inverter_value(dods[0])}",
        f"  • Off-Grid Discharge Depth: {_with_inverter_value(dods[1])}",
        f"  • On-Grid Charge Limit: {int(refs['battery_charge_limit'].native_value)}%",
        f"  • Off-Grid Charge Limit: {int(refs['battery_off_grid_charge_limit'].native_value)}%",
        "",
    ]
    if drift:
        lines += [
            "⚠️ Some values in Home Assistant differ from what the inverter reports — "
            "they were probably changed in the Dyness app. Confirming sends the values above.",
            "",
        ]
    lines.append("Press **Confirm & Apply Battery Settings** to send to inverter.")
    return "\n".join(lines)


def _fmt_peak(refs) -> str:
    enabled = refs["peak_enabled"].is_on
    lines = [
        "**Proposed Peak Control Settings**", "",
        f"  • Peak Control: {'Enabled' if enabled else 'Disabled'}",
    ]
    if enabled:
        lines += [
            f"  • Trigger SOC: {int(refs['peak_trigger_soc'].native_value)}%",
            f"  • Time Window: {refs['peak_start'].native_value.strftime('%H:%M')} → {refs['peak_end'].native_value.strftime('%H:%M')}",
            f"  • Power Limit: {int(refs['peak_power'].native_value)} W",
        ]
    lines += ["", "Press **Confirm & Apply Peak Control** to send to inverter."]
    return "\n".join(lines)


def _fmt_load(refs) -> str:
    sw = refs["load_switch"].is_on
    lines = [
        "**Proposed Load Control Settings**", "",
        f"  • Load Switch: {'On' if sw else 'Off'}",
        f"  • Force Close Window: {refs['load_force_close_start'].native_value.strftime('%H:%M')} → {refs['load_force_close_end'].native_value.strftime('%H:%M')}",
        f"  • Force Close Off-Grid Only: {'Yes' if refs['load_force_off_grid_only'].is_on else 'No'}",
        f"  • Always Close On Grid: {'Yes' if refs['load_always_close_on_grid'].is_on else 'No'}",
        f"  • Relay Close SOC: {int(refs['load_relay_close_soc'].native_value)}%",
        f"  • Relay Open SOC: {int(refs['load_relay_open_soc'].native_value)}%",
        f"  • PV Power Threshold: {int(refs['load_pv_threshold'].native_value)} W",
        "",
        "Press **Confirm & Apply Load Control** to send to inverter.",
    ]
    return "\n".join(lines)


# ── Battery buttons ───────────────────────────────────────────────────────────

class BatteryStageButton(StageButton):
    _attr_translation_key = "battery_stage_button"
    _staged_attr = "_staged_battery"
    _notification_id = _NOTIFICATION_BATTERY
    _title = "Dyness Battery Settings — Review & Confirm"

    def _build(self):
        refs = self._require(_BATTERY_KEYS, "Battery setting")
        staged = {
            "on_grid_dod":            int(refs["battery_on_grid_dod"].native_value),
            "off_grid_dod":           int(refs["battery_off_grid_dod"].native_value),
            "charge_limit":           int(refs["battery_charge_limit"].native_value),
            "off_grid_charge_limit":  int(refs["battery_off_grid_charge_limit"].native_value),
        }
        _LOGGER.info("Dyness: battery settings staged")
        return staged, _fmt_battery(refs)


class BatteryConfirmButton(ConfirmButton):
    _attr_translation_key = "battery_confirm_button"
    _staged_attr = "_staged_battery"
    _stage_notification_id = _NOTIFICATION_BATTERY
    _applied_notification_id = _NOTIFICATION_APPLIED
    _not_staged_message = "No staged battery settings. Press 'Stage Battery Settings' first."
    _applied_title = "Dyness Battery Settings — Applied ✓"
    _applied_message = "Battery settings successfully applied to inverter."

    def _expected(self, staged):
        return (
            ("battery_on_grid_dod", float(staged["on_grid_dod"])),
            ("battery_off_grid_dod", float(staged["off_grid_dod"])),
            ("battery_charge_limit", float(staged["charge_limit"])),
            ("battery_off_grid_charge_limit", float(staged["off_grid_charge_limit"])),
        )

    def _send(self, staged):
        return self.coordinator.async_set_battery_setting(staged)


# ── Peak control buttons ──────────────────────────────────────────────────────

class PeakStageButton(StageButton):
    _attr_translation_key = "peak_stage_button"
    _staged_attr = "_staged_peak"
    _notification_id = _NOTIFICATION_PEAK
    _title = "Dyness Peak Control — Review & Confirm"

    def _build(self):
        supported = self._refs().get("peak_supported")
        if supported is None or not supported.is_on:
            raise HomeAssistantError(
                "Peak Control is marked as not supported on this device. "
                "Turn on 'Peak Control Supported' if your inverter supports this feature."
            )
        refs = self._require(_PEAK_KEYS, "Peak control")
        start = refs["peak_start"].native_value
        end   = refs["peak_end"].native_value
        if start == end:
            raise HomeAssistantError("Peak control start and end time cannot be the same")
        staged = {
            "enabled":     refs["peak_enabled"].is_on,
            "trigger_soc": int(refs["peak_trigger_soc"].native_value),
            "start_time":  start.strftime("%H:%M"),
            "end_time":    end.strftime("%H:%M"),
            "power":       int(refs["peak_power"].native_value),
        }
        _LOGGER.info("Dyness: peak control settings staged")
        return staged, _fmt_peak(refs)


class PeakConfirmButton(ConfirmButton):
    _attr_translation_key = "peak_confirm_button"
    _staged_attr = "_staged_peak"
    _stage_notification_id = _NOTIFICATION_PEAK
    _applied_notification_id = _NOTIFICATION_APPLIED
    _not_staged_message = "No staged peak control settings. Press 'Stage Peak Control' first."
    _applied_title = "Dyness Peak Control — Applied ✓"
    _applied_message = "Peak control settings successfully applied to inverter."

    def _expected(self, staged):
        return (
            ("peak_enabled", bool(staged["enabled"])),
            ("peak_trigger_soc", float(staged["trigger_soc"])),
            ("peak_power", float(staged["power"])),
            ("peak_start", parse_hhmm(staged["start_time"])),
            ("peak_end", parse_hhmm(staged["end_time"])),
        )

    def _send(self, staged):
        return self.coordinator.async_set_peak_control(staged)


# ── Load control buttons ──────────────────────────────────────────────────────

class LoadStageButton(StageButton):
    _attr_translation_key = "load_stage_button"
    _staged_attr = "_staged_load"
    _notification_id = _NOTIFICATION_LOAD
    _title = "Dyness Load Control — Review & Confirm"

    def _build(self):
        supported = self._refs().get("load_supported")
        if supported is None or not supported.is_on:
            raise HomeAssistantError(
                "Load Control is marked as not supported. "
                "Turn on 'Load Control Supported' if your inverter has a relay output wired."
            )
        refs = self._require(_LOAD_KEYS, "Load control")
        close_soc = int(refs["load_relay_close_soc"].native_value)
        open_soc  = int(refs["load_relay_open_soc"].native_value)
        if open_soc >= close_soc:
            raise HomeAssistantError(
                f"Relay Open SOC ({open_soc}%) must be lower than Relay Close SOC ({close_soc}%)"
            )
        staged = {
            "load_switch":               refs["load_switch"].is_on,
            "force_close_start":         refs["load_force_close_start"].native_value.strftime("%H:%M"),
            "force_close_end":           refs["load_force_close_end"].native_value.strftime("%H:%M"),
            "force_close_off_grid_only": refs["load_force_off_grid_only"].is_on,
            "always_close_on_grid":      refs["load_always_close_on_grid"].is_on,
            "relay_close_soc":           close_soc,
            "relay_open_soc":            open_soc,
            "pv_power_threshold":        int(refs["load_pv_threshold"].native_value),
        }
        _LOGGER.info("Dyness: load control settings staged")
        return staged, _fmt_load(refs)


class LoadConfirmButton(ConfirmButton):
    _attr_translation_key = "load_confirm_button"
    _staged_attr = "_staged_load"
    _stage_notification_id = _NOTIFICATION_LOAD
    _applied_notification_id = _NOTIFICATION_APPLIED
    _not_staged_message = "No staged load control settings. Press 'Stage Load Control' first."
    _applied_title = "Dyness Load Control — Applied ✓"
    _applied_message = "Load control settings successfully applied to inverter."

    def _expected(self, staged):
        return (
            ("load_switch", bool(staged["load_switch"])),
            ("load_force_off_grid_only", bool(staged["force_close_off_grid_only"])),
            ("load_always_close_on_grid", bool(staged["always_close_on_grid"])),
            ("load_relay_close_soc", float(staged["relay_close_soc"])),
            ("load_relay_open_soc", float(staged["relay_open_soc"])),
            ("load_pv_threshold", float(staged["pv_power_threshold"])),
            ("load_force_close_start", parse_hhmm(staged["force_close_start"])),
            ("load_force_close_end", parse_hhmm(staged["force_close_end"])),
        )

    def _send(self, staged):
        return self.coordinator.async_set_load_control(staged)


# ── Sync ──────────────────────────────────────────────────────────────────────

class SyncSettingsButton(ConfigButton):
    """Discard uncommitted local edits and pull fresh settings from the inverter."""

    _attr_translation_key = "sync_settings_button"
    _attr_icon = "mdi:sync"

    async def async_press(self) -> None:
        for attr in (TOU_REFS, SETTINGS_REFS):
            for entity in getattr(self.coordinator, attr).values():
                entity.clear_local_edits()
        await self.coordinator.async_refresh_settings()
