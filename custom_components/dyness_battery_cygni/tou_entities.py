"""TOU schedule configuration entities for Dyness Battery - Cygni Control.

Each of the four groups has the same ten entities; unique ids are
``tou_g{group}_{suffix}`` and read-back/ref keys ``g{group}_{suffix}``.
"""
from __future__ import annotations

import logging
from datetime import time as dt_time

from homeassistant.const import UnitOfPower
from homeassistant.exceptions import HomeAssistantError

from .config_entity import (
    TOU_REFS,
    ConfigButton,
    ConfigNumber,
    ConfigSelect,
    ConfigSwitch,
    ConfigTime,
    ConfirmButton,
    StageButton,
    parse_hhmm,
)
from .payloads import TOU_MAX_POWER, tou_schedule

_LOGGER = logging.getLogger(__name__)

GROUPS = range(1, 5)

# ── Days presets ──────────────────────────────────────────────────────────────
DAYS_OPTIONS: dict[str, str] = {
    "Every Day": "0,1,2,3,4,5,6",
    "Weekdays":  "0,1,2,3,4",
    "Weekends":  "5,6",
    "Monday":    "0",
    "Tuesday":   "1",
    "Wednesday": "2",
    "Thursday":  "3",
    "Friday":    "4",
    "Saturday":  "5",
    "Sunday":    "6",
}

MODE_OPTIONS: dict[str, str] = {
    "Charge":    "charge",
    "Discharge": "discharge",
}

_GROUP_SUFFIXES = (
    "enabled", "dod_enabled", "soc_max_enabled", "start", "end",
    "mode", "days", "power", "dod", "soc_max",
)

_NOTIFICATION_STAGE   = "dyness_tou_stage"
_NOTIFICATION_APPLIED = "dyness_tou_applied"


def _tou_kwargs(group: int, suffix: str) -> dict:
    key = f"g{group}_{suffix}"
    return {
        "uid_suffix": f"tou_g{group}_{suffix}",
        "ref_key": key,
        "readback_key": key,
        "tk": f"tou_g{group}_{suffix}",
        "refs_attr": TOU_REFS,
    }


class TouDaysSelect(ConfigSelect):
    """Days preset; a non-preset inverter schedule shows as ``Custom`` and is passed through."""

    def __init__(self, coordinator, entry, group: int) -> None:
        super().__init__(
            coordinator, entry, options=[*DAYS_OPTIONS, "Custom"], default="Every Day",
            icon="mdi:calendar-week", **_tou_kwargs(group, "days"),
        )
        self._group = group

    def _format_inverter_attr(self, inv):
        if inv == "Custom":
            raw = ((self.coordinator.data or {}).get("settings_readback") or {}).get(
                f"g{self._group}_days_raw"
            )
            return raw or inv
        return inv


# ── Per-platform factories ────────────────────────────────────────────────────

def tou_switches(coordinator, entry) -> list[ConfigSwitch]:
    return [
        ConfigSwitch(coordinator, entry, default_on=default_on, icon=icon, **_tou_kwargs(g, suffix))
        for g in GROUPS
        for suffix, default_on, icon in (
            ("enabled", False, "mdi:toggle-switch"),
            ("dod_enabled", True, "mdi:battery-arrow-down"),
            ("soc_max_enabled", True, "mdi:battery-arrow-up"),
        )
    ]


def tou_numbers(coordinator, entry) -> list[ConfigNumber]:
    return [
        ConfigNumber(coordinator, entry, min_v=min_v, max_v=max_v, step=step, unit=unit,
                     default=default, icon=icon, **_tou_kwargs(g, suffix))
        for g in GROUPS
        for suffix, min_v, max_v, step, unit, default, icon in (
            ("power", 0, TOU_MAX_POWER, 100, UnitOfPower.WATT, 500.0, "mdi:lightning-bolt"),
            ("dod", 0, 95, 1, "%", 20.0, "mdi:battery-low"),
            ("soc_max", 10, 100, 1, "%", 100.0, "mdi:battery-high"),
        )
    ]


def tou_times(coordinator, entry) -> list[ConfigTime]:
    return [
        ConfigTime(coordinator, entry, default=default, **_tou_kwargs(g, suffix))
        for g in GROUPS
        for suffix, default in (("start", dt_time(22, 0)), ("end", dt_time(7, 0)))
    ]


def tou_selects(coordinator, entry) -> list[ConfigSelect]:
    entities: list[ConfigSelect] = []
    for g in GROUPS:
        entities += [
            ConfigSelect(coordinator, entry, options=list(MODE_OPTIONS), default="Charge",
                         icon="mdi:battery-charging", **_tou_kwargs(g, "mode")),
            TouDaysSelect(coordinator, entry, g),
        ]
    return entities


def tou_buttons(coordinator, entry) -> list[ConfigButton]:
    return [TouStageButton(coordinator, entry), TouConfirmButton(coordinator, entry)]


# ── Notification helper ───────────────────────────────────────────────────────

def _format_tou_summary(groups: list[dict]) -> str:
    lines = ["**Proposed TOU Schedule**", ""]
    lines.append("⚠️ Applying will switch the inverter to **TOU mode**.")
    lines.append("")
    for g in groups:
        num = g["group"]
        enabled = g["enabled"]
        status = "✅ Enabled" if enabled else "⛔ Disabled"
        lines.append(f"**Group {num}** — {status}")
        if enabled:
            lines.append(
                f"  • Time: {g['start_time']} → {g['end_time']}  |  "
                f"Mode: {g['mode'].capitalize()}  |  Power: {g['power']} W"
            )
            lines.append(
                f"  • Days: {g['days_label']}  |  "
                f"DOD: {'on' if g['dod_enabled'] else 'off'} ({g['dod']}%)  |  "
                f"Max SOC: {'on' if g['soc_max_enabled'] else 'off'} ({g['soc_max']}%)"
            )
        else:
            lines.append("  • (skipped — group disabled)")
        lines.append("")
    lines.append("Press **Confirm & Apply TOU** to send to inverter, or")
    lines.append("press **Stage TOU Changes** again to update this preview.")
    return "\n".join(lines)


# ── Buttons ───────────────────────────────────────────────────────────────────

class TouStageButton(StageButton):
    """Read all TOU entity states, validate, store snapshot, show notification."""

    _attr_translation_key = "tou_stage_button"
    _refs_attr = TOU_REFS
    _staged_attr = "_staged_tou"
    _notification_id = _NOTIFICATION_STAGE
    _title = "Dyness TOU — Review & Confirm"

    def _build(self):
        refs = self._require(
            (f"g{g}_{s}" for g in GROUPS for s in _GROUP_SUFFIXES), "TOU"
        )
        readback = (self.coordinator.data or {}).get("settings_readback") or {}

        groups = []
        for g in GROUPS:
            r = {s: refs[f"g{g}_{s}"] for s in _GROUP_SUFFIXES}
            days_label = r["days"].current_option
            if days_label == "Custom":
                days_val = readback.get(f"g{g}_days_raw")
                if not days_val:
                    raise HomeAssistantError(
                        f"TOU Group {g}: 'Custom' days requires a custom schedule read back from the inverter"
                    )
            else:
                days_val = DAYS_OPTIONS[days_label]

            groups.append({
                "group":           g,
                "enabled":         r["enabled"].is_on,
                "start_time":      r["start"].native_value.strftime("%H:%M"),
                "end_time":        r["end"].native_value.strftime("%H:%M"),
                "mode":            MODE_OPTIONS[r["mode"].current_option],
                "days":            days_val,
                "days_label":      f"Custom ({days_val})" if days_label == "Custom" else days_label,
                "power":           int(r["power"].native_value),
                "dod_enabled":     r["dod_enabled"].is_on,
                "dod":             int(r["dod"].native_value),
                "soc_max_enabled": r["soc_max_enabled"].is_on,
                "soc_max":         int(r["soc_max"].native_value),
            })

        # Validate exactly as Confirm will, so problems show up while previewing.
        tou_schedule(self.coordinator.device_sn, groups)
        _LOGGER.info("Dyness TOU: staged %d groups for review", len(groups))
        return groups, _format_tou_summary(groups)


class TouConfirmButton(ConfirmButton):
    """Send staged TOU snapshot to the inverter."""

    _attr_translation_key = "tou_confirm_button"
    _refs_attr = TOU_REFS
    _staged_attr = "_staged_tou"
    _stage_notification_id = _NOTIFICATION_STAGE
    _applied_notification_id = _NOTIFICATION_APPLIED
    _not_staged_message = "No staged TOU changes. Press 'Stage TOU Changes' first to preview."
    _applied_title = "Dyness TOU — Applied ✓"
    _applied_message = "TOU schedule successfully applied to inverter."

    def _expected(self, staged):
        for g in staged:
            num = g["group"]
            days_label = g.get("days_label")
            yield from (
                (f"g{num}_enabled", bool(g["enabled"])),
                (f"g{num}_start", parse_hhmm(g["start_time"])),
                (f"g{num}_end", parse_hhmm(g["end_time"])),
                (f"g{num}_mode", "Charge" if g["mode"] == "charge" else "Discharge"),
                (f"g{num}_days", "Custom" if str(days_label or "").startswith("Custom") else days_label),
                (f"g{num}_power", float(g["power"])),
                (f"g{num}_dod_enabled", bool(g["dod_enabled"])),
                (f"g{num}_dod", float(g["dod"])),
                (f"g{num}_soc_max_enabled", bool(g["soc_max_enabled"])),
                (f"g{num}_soc_max", float(g["soc_max"])),
            )

    async def _send(self, staged) -> None:
        _LOGGER.info("Dyness TOU: confirmed — sending staged schedule to inverter")
        await self.coordinator.async_set_tou_schedule(staged)
        _LOGGER.info("Dyness TOU: schedule applied successfully")
