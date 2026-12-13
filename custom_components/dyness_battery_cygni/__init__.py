"""Dyness Inverter Control integration for Home Assistant."""
import asyncio
import logging
from datetime import timedelta

import aiohttp

from homeassistant.components.persistent_notification import (
    async_create as pn_async_create,
)
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from . import payloads
from .api import REQUEST_TIMEOUT, DynessApiClient
from .const import (  # noqa: F401 — re-exported for the platform modules
    _BMS_SUFFIXES,
    CONF_SCAN_INTERVAL_MINUTES,
    DOMAIN,
    MISPLATFORMED_ENTITY_KEYS,
    PLATFORMS,
    SCHEMA_CYGNI,
    SCHEMA_DL5,
    SCHEMA_JUNIOR,
    SCHEMA_POWERBOX_G2,
    SCHEMA_POWERBOX_PRO,
    SCHEMA_POWERDEPOT,
    SCHEMA_STACK100,
    SCHEMA_TOWER,
    SCHEMA_UNKNOWN,
    STALE_ENTITY_KEYS,
    _detect_schema,
    _is_success,
    _scan_interval_for_modules,
    _to_float,
)
from .parsers import (
    TIME_FORMAT_AMBIGUOUS,
    ParseInput,
    build_data,
    flatten_v2,
    parse_module_points,
    realtime_points,
)

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration's actions once, independent of config entries."""

    async def _handle_set_tou_schedule(call: ServiceCall) -> None:
        coordinators = {
            e.entry_id: e.runtime_data
            for e in hass.config_entries.async_entries(DOMAIN)
            if e.state is ConfigEntryState.LOADED
        }
        entry_id = call.data.get("config_entry_id")
        if entry_id:
            coordinator = coordinators.get(entry_id)
            if coordinator is None:
                raise ServiceValidationError(f"No loaded Dyness device for config entry {entry_id}")
        elif len(coordinators) == 1:
            coordinator = next(iter(coordinators.values()))
        elif not coordinators:
            raise ServiceValidationError("No Dyness device is loaded")
        else:
            raise ServiceValidationError(
                "Several Dyness devices are set up — pass config_entry_id to choose one"
            )
        await coordinator.async_set_tou_schedule(call.data.get("groups", []))

    hass.services.async_register(DOMAIN, "set_tou_schedule", _handle_set_tou_schedule)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    # ── Veraltete Entitäten aus der Entity-Registry entfernen ────────────────
    await _async_cleanup_stale_entities(hass, entry)

    # Read scan interval from options (set via Configure), fallback to data (set at setup)
    scan_interval_minutes = int(
        entry.options.get(CONF_SCAN_INTERVAL_MINUTES)
        or entry.data.get(CONF_SCAN_INTERVAL_MINUTES)
        or 5
    )

    coordinator = DynessDataCoordinator(
        hass,
        entry,
        entry.data["api_id"],
        entry.data["api_secret"],
        entry.data["api_base"],
        device_sn=entry.data.get("device_sn"),
        dongle_sn=entry.data.get("dongle_sn"),
        scan_interval_minutes=scan_interval_minutes,
    )
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def _async_cleanup_stale_entities(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Löscht veraltete Entitäten aus der Entity-Registry.

    Prüft alle registrierten Entitäten dieser Integration und entfernt jene,
    deren unique_id auf einen veralteten Sensor-Key hinweist (STALE_ENTITY_KEYS).
    Funktioniert sowohl für Pack-Level als auch für Modul-Sensoren.
    """
    from homeassistant.helpers import entity_registry as er

    entity_registry = er.async_get(hass)
    stale_entities = [
        entity
        for entity in er.async_entries_for_config_entry(entity_registry, entry.entry_id)
        if any(
            entity.unique_id == f"{entry.entry_id}_{key}"          # Pack-Level
            or entity.unique_id.endswith(f"_{key}")                 # Modul-Level (entry_id_mid_key)
            for key in STALE_ENTITY_KEYS
        )
        or entity.unique_id.removeprefix(f"{entry.entry_id}_")
        in MISPLATFORMED_ENTITY_KEYS.get(entity.domain, set())
    ]
    if stale_entities:
        _LOGGER.info(
            "Dyness: Bereinige %d veraltete Entität(en): %s",
            len(stale_entities),
            [e.unique_id for e in stale_entities],
        )
        for entity in stale_entities:
            entity_registry.async_remove(entity.entity_id)
    else:
        _LOGGER.debug("Dyness: Keine veralteten Entitäten gefunden.")


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload integration when options change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

class DynessDataCoordinator(DataUpdateCoordinator):

    def __init__(self, hass, config_entry, api_id, api_secret, api_base,
                 device_sn=None, dongle_sn=None, scan_interval_minutes=5):
        self._user_scan_interval = scan_interval_minutes
        super().__init__(hass, _LOGGER, config_entry=config_entry, name=DOMAIN,
                         update_interval=timedelta(minutes=scan_interval_minutes))
        self.api_base   = api_base
        self.device_sn  = device_sn
        self.dongle_sn  = dongle_sn
        self._client = DynessApiClient(async_get_clientsession(hass), api_id, api_secret, api_base)

        self.station_info  = {}
        self.device_info   = {}
        self.storage_info  = {}
        self.realtime_data = {}
        self.module_data: dict[str, dict] = {}  # mid → Sensordaten
        self.running_data: dict = {}             # getLastRunningDataBySn
        self.v2_realtime_data: dict = {}         # GetRealTimeDataBySN (v2)
        self.v2_status_data: dict = {}           # GetStatusInfBySN (v2)
        self.v2_work_mode_setting: dict = {}     # GetWorkModeSetting (v2)
        self.v2_battery_setting: dict = {}       # GetBatterySetting (v2)
        self.v2_peak_control_setting: dict = {}  # GetPeakControlSetting (v2)
        self.v2_load_control_setting: dict = {}  # GetLoadControlSetting (v2)
        self._v2_unavailable: bool = False       # True after first 404 — skip until reset
        self._settings_unavailable: bool = False # True after 3 consecutive startup GetWorkModeSetting failures
        self._settings_ever_ok: bool = False     # Once True, transient outages won't permanently disable read-back
        self._settings_failures: int = 0
        # Successful fetch count per settings attr (e.g. "v2_battery_setting")
        self.settings_fetch_seqs: dict[str, int] = {}
        self._poll_deadline: float | None = None  # loop time; set while a poll runs
        self._settings_lock = asyncio.Lock()
        self._force_settings_fetch: bool = False
        self._last_confirmed_time_format: str | None = None
        self._time_format_notified: bool = False
        self._last_alarm_texts: list = []        # track alarm state to avoid repeated notifications

        self._bound: bool = False
        self._bound_sns: set[str] = set()   # sub-module SNs already bound
        self._module_sns: list[str] = []
        self._storage_list_cycle: int = 0  # detail/storage-list refresh every 3rd poll
        self._v2_cycle: int = 0            # v2 realtime/status/settings every 3rd poll

        # Config entities register here (ref_key → entity) so stage buttons can read them.
        self._tou_entity_refs: dict = {}
        self._settings_entity_refs: dict = {}
        # Snapshots taken by the Stage buttons, sent by the matching Confirm button.
        self._staged_tou: list[dict] | None = None
        self._staged_battery: dict | None = None
        self._staged_peak: dict | None = None
        self._staged_load: dict | None = None

    @property
    def ha_device_info(self) -> dict:
        """Shared HA DeviceInfo dict for all entities on the main device."""
        di = self.device_info
        return {
            "identifiers": {(DOMAIN, self.device_sn)},
            "name": di.get("stationName", "Dyness Battery"),
            "manufacturer": "Dyness",
            "model": di.get("deviceModelName", "Dyness Battery"),
            "sw_version": di.get("firmwareVersion"),
        }

    def _is_feature_supported(self, ref_key: str) -> bool:
        ref = self._settings_entity_refs.get(ref_key)
        return bool(ref and ref.is_on)

    def _has_budget(self, deadline: float | None) -> bool:
        if deadline is None:
            return True
        return (deadline - asyncio.get_running_loop().time()) >= (REQUEST_TIMEOUT + 5)

    async def _fetch_settings(self, deadline: float | None = None) -> None:
        """Fetch V1.1/V1.2 settings read-back endpoints within the remaining poll budget."""
        if self._v2_unavailable or self._settings_unavailable or not self.device_sn:
            return
        async with self._settings_lock:
            if self._v2_unavailable or self._settings_unavailable:
                return
            v2_body = {"deviceSn": self.device_sn}
            targets: list[tuple[str, str]] = [
                ("/v2/GetWorkModeSetting", "v2_work_mode_setting"),
                ("/v2/GetBatterySetting", "v2_battery_setting"),
            ]
            if self._is_feature_supported("peak_supported"):
                targets.append(("/v2/GetPeakControlSetting", "v2_peak_control_setting"))
            if self._is_feature_supported("load_supported"):
                targets.append(("/v2/GetLoadControlSetting", "v2_load_control_setting"))

            wm_attempted = False
            wm_ok = False
            for path, attr in targets:
                if not self._has_budget(deadline):
                    _LOGGER.debug("Dyness: skipping %s — poll time budget low", path)
                    break
                if path == "/v2/GetWorkModeSetting":
                    wm_attempted = True
                try:
                    res = await self._client.call(path, v2_body, deadline=deadline)
                    if _is_success(res):
                        setattr(self, attr, res.get("data", {}) or {})
                        # Per endpoint: a pending hold must only treat a fetch of *its own*
                        # endpoint as fresh, not a sibling endpoint's success.
                        self.settings_fetch_seqs[attr] = self.settings_fetch_seqs.get(attr, 0) + 1
                        if path == "/v2/GetWorkModeSetting":
                            wm_ok = True
                    elif res.get("status") == 404 or res.get("code") == "404":
                        _LOGGER.debug("Dyness %s not available (404)", path)
                except Exception as e:
                    _LOGGER.debug("Dyness %s: %s", path, e)

            if wm_attempted:
                if wm_ok:
                    self._settings_ever_ok = True
                    self._settings_failures = 0
                else:
                    self._settings_failures += 1
                    if not self._settings_ever_ok and self._settings_failures >= 3:
                        self._settings_unavailable = True
                        _LOGGER.info(
                            "Dyness settings read-back unavailable after 3 failed attempts — skipping until restart"
                        )

    async def async_refresh_settings(self) -> None:
        """Immediately pull settings read-back from the inverter and push to entities."""
        await self._fetch_settings()
        self._force_settings_fetch = False
        if self.data is not None:
            data, _ = build_data(self._build_parse_input(), dict(self.data))
            self._handle_time_format_change(data.get("settings_time_format_detected"))
            self.async_set_updated_data(data)

    def _build_parse_input(self) -> ParseInput:
        return ParseInput(
            device_sn=self.device_sn,
            station_info=self.station_info,
            device_info=self.device_info,
            storage_info=self.storage_info,
            realtime_data=self.realtime_data,
            running_data=self.running_data,
            v2_realtime_data=self.v2_realtime_data,
            v2_status_data=self.v2_status_data,
            v2_work_mode_setting=self.v2_work_mode_setting,
            v2_battery_setting=self.v2_battery_setting,
            v2_peak_control_setting=self.v2_peak_control_setting,
            v2_load_control_setting=self.v2_load_control_setting,
            last_time_format=self._last_confirmed_time_format,
            default_tz=dt_util.get_default_time_zone(),
            module_sns=self._module_sns,
            module_data=self.module_data,
        )

    def _handle_time_format_change(self, detected_fmt: str | None) -> None:
        """Track confirmed time encoding and notify loudly if Dyness changes it."""
        if not detected_fmt or detected_fmt == TIME_FORMAT_AMBIGUOUS:
            if detected_fmt == TIME_FORMAT_AMBIGUOUS:
                _LOGGER.debug(
                    "Dyness settings time format ambiguous; using %s",
                    self._last_confirmed_time_format or "packed_byte",
                )
            return
        if (
            self._last_confirmed_time_format is not None
            and detected_fmt != self._last_confirmed_time_format
        ):
            _LOGGER.warning(
                "Dyness settings time format changed from %s to %s — parser switched automatically",
                self._last_confirmed_time_format,
                detected_fmt,
            )
            if not self._time_format_notified:
                self._time_format_notified = True
                pn_async_create(
                    self.hass,
                    message=(
                        f"Dyness changed the settings read-back time format from "
                        f"`{self._last_confirmed_time_format}` to `{detected_fmt}` on "
                        f"{self.device_sn}. The integration switched parsers automatically — "
                        "please verify your TOU/Peak times in Home Assistant."
                    ),
                    title="Dyness API Time Format Changed",
                    notification_id=f"dyness_time_format_changed_{self.device_sn}",
                )
        self._last_confirmed_time_format = detected_fmt

    # ── Control methods ───────────────────────────────────────────────────────

    async def _api(self, path: str, body: dict) -> dict:
        """Poll-path read: retries never back off past the current poll's deadline."""
        return await self._client.call(path, body, deadline=self._poll_deadline)

    async def _write(self, path: str, body: dict, label: str) -> None:
        result = await self._client.call(path, body)
        if not _is_success(result):
            info = result.get("info", result)
            hint = (
                " — Dyness rejected one of the values (e.g. TOU power above 10000 W or not a multiple of 100)."
                if info == "Request parameter exception" else ""
            )
            raise HomeAssistantError(f"Dyness {label} failed: {info}{hint}")
        _LOGGER.info("Dyness %s: success (device %s)", label, self.device_sn)
        self._force_settings_fetch = True
        await self.async_request_refresh()

    async def async_set_work_mode(self, mode: str) -> None:
        """Set inverter work mode. mode: '0'=Self-use, '2'=Backup, '3'=TOU."""
        body = payloads.work_mode(self.device_sn, mode)
        old_mode = (self.data or {}).get("runModel", "unknown")
        _LOGGER.info(
            "Dyness SetWorkMode: %s → mode %s (device %s)", old_mode, mode, self.device_sn
        )
        await self._write("/v2/SetWorkModeSetting", body, "SetWorkModeSetting")

    async def async_set_tou_schedule(self, groups: list) -> None:
        """Send full TOU schedule. Always switches to TOU mode (workMode=3)."""
        body = payloads.tou_schedule(self.device_sn, groups)
        _LOGGER.info(
            "Dyness SetTOUSchedule: sending %d group(s) to device %s",
            len(body["workGroups"]), self.device_sn,
        )
        await self._write("/v2/SetWorkModeSetting", body, "SetTOUSchedule")

    async def async_set_battery_setting(self, data: dict) -> None:
        """Set battery discharge depth and charge limits."""
        _LOGGER.info("Dyness SetBatterySetting: %s (device %s)", data, self.device_sn)
        await self._write("/v2/SetBatterySetting", payloads.battery_setting(self.device_sn, data), "SetBatterySetting")

    async def async_set_peak_control(self, data: dict) -> None:
        """Set peak control / peak shaving settings."""
        _LOGGER.info("Dyness SetPeakControlSetting: %s (device %s)", data, self.device_sn)
        await self._write(
            "/v2/SetPeakControlSetting", payloads.peak_control(self.device_sn, data), "SetPeakControlSetting"
        )

    async def async_set_load_control(self, data: dict) -> None:
        """Set load relay control settings."""
        _LOGGER.info("Dyness SetLoadControlSetting: %s (device %s)", data, self.device_sn)
        await self._write(
            "/v2/SetLoadControlSetting", payloads.load_control(self.device_sn, data), "SetLoadControlSetting"
        )

    def _update_scan_interval(self):
        """Adapt the scan interval to the number of sub-modules (each costs extra calls)."""
        n = len(self._module_sns)
        new_interval = _scan_interval_for_modules(n, self._user_scan_interval)
        if self.update_interval != new_interval:
            self.update_interval = new_interval
            _LOGGER.info(
                "Dyness: %d module(s) detected, scan interval set to %d min",
                n, int(new_interval.total_seconds() / 60)
            )

    # ── Poll ──────────────────────────────────────────────────────────────────

    def _device_body(self, **extra) -> dict:
        """Request body for the main device, with the dongle SN when configured."""
        body = {**extra, "deviceSn": self.device_sn}
        if self.dongle_sn:
            body["collectorSn"] = self.dongle_sn
        return body

    async def _async_update_data(self):
        deadline = asyncio.get_running_loop().time() + 90.0
        self._poll_deadline = deadline
        try:
            async with asyncio.timeout(90):
                return await self._poll(deadline)
        except UpdateFailed:
            raise
        except asyncio.TimeoutError as err:
            _LOGGER.warning("Dyness API timeout, retrying next update")
            raise UpdateFailed("Dyness API Timeout") from err
        except aiohttp.ClientError as err:
            _LOGGER.error("Dyness connection error: %s", err)
            raise UpdateFailed(f"Dyness API connection error: {err}") from err
        except Exception as err:
            _LOGGER.error("Dyness unexpected error: %s", err, exc_info=True)
            raise UpdateFailed(f"Unexpected error: {err}") from err
        finally:
            self._poll_deadline = None

    async def _poll(self, deadline: float) -> dict:
        if not self.device_sn:
            await self._discover_bms()
        if not self._bound:
            await self._bind_main()
        if not self.station_info:
            await self._fetch_station_info()

        # Startup only; the periodic refresh runs after the core telemetry.
        self._storage_list_cycle = (self._storage_list_cycle + 1) % 3
        need_initial_info = not self.device_info or not self.storage_info
        if need_initial_info:
            if not self.device_info and self._has_budget(deadline):
                await self._refresh_device_info()
            if not self.storage_info and self._has_budget(deadline):
                await self._refresh_storage_info()

        rt_ok = await self._fetch_realtime()
        run_ok = await self._fetch_running()
        data, power_ok, power_code, power_info = await self._fetch_power(rt_ok or run_ok)
        if not (rt_ok or run_ok or power_ok):
            raise UpdateFailed(
                f"Dyness API error (code {power_code}): {power_info} – deviceSn={self.device_sn}"
            )

        # ── Optional calls (after core telemetry, all budget-guarded) ──
        if self._storage_list_cycle == 0 and not need_initial_info:
            if self._has_budget(deadline):
                await self._refresh_device_info()
            if self._has_budget(deadline):
                await self._refresh_storage_info()
        await self._fetch_modules(deadline)
        run_v2 = await self._fetch_v2(deadline)
        if (
            not self._v2_unavailable
            and not self._settings_unavailable
            and (run_v2 or self._force_settings_fetch or not self.v2_work_mode_setting)
        ):
            self._force_settings_fetch = False
            await self._fetch_settings(deadline=deadline)

        data, alarm_texts = build_data(self._build_parse_input(), data)
        self._handle_time_format_change(data.get("settings_time_format_detected"))
        self._notify_alarms(alarm_texts)
        return data

    async def _discover_bms(self) -> None:
        """Pick the BMS SN from the account's storage list (once)."""
        try:
            result = await self._api("/v1/device/storage/list", {})
        except Exception as e:
            raise UpdateFailed(f"Dyness: BMS discovery failed: {e}") from e
        if not _is_success(result):
            return
        device_list = (result.get("data", {}) or {}).get("list", [])
        bms = (
            next((d for d in device_list
                  if str(d.get("deviceSn", "")).endswith(_BMS_SUFFIXES)), None)
            or (device_list[0] if device_list else None)
        )
        if not bms:
            raise UpdateFailed(
                "Dyness: no devices on this API account. Check the API credentials."
            )
        self.device_sn = bms.get("deviceSn", "")
        _LOGGER.info("Dyness: BMS SN discovered: %s", self.device_sn)

    async def _bind(self, body: dict) -> bool:
        """bindSn; code 500 means already bound, which is fine."""
        result = await self._api("/v1/device/bindSn", body)
        code = str(result.get("code", ""))
        return code in ("0", "200", "500")

    async def _bind_main(self) -> None:
        # The poll continues whatever bindSn answers; it only has to be tried once.
        try:
            if await self._bind(self._device_body()):
                _LOGGER.debug("Dyness bindSn: OK")
            else:
                _LOGGER.warning("Dyness bindSn: unexpected answer, continuing anyway")
        except Exception as e:
            _LOGGER.warning("Dyness bindSn unreachable: %s", e)
        self._bound = True

    async def _fetch_station_info(self) -> None:
        try:
            result = await self._api("/v1/station/info", {"deviceSn": self.device_sn})
            if _is_success(result):
                self.station_info = result.get("data", {}) or {}
        except Exception as e:
            _LOGGER.warning("Dyness station/info unreachable: %s", e)

    async def _refresh_device_info(self) -> None:
        try:
            result = await self._api("/v1/device/household/storage/detail", self._device_body())
            if _is_success(result):
                self.device_info = result.get("data", {}) or {}
        except Exception as e:
            _LOGGER.warning("Dyness household/storage/detail unreachable: %s", e)

    async def _refresh_storage_info(self) -> None:
        try:
            result = await self._api("/v1/device/storage/list", {})
            if _is_success(result):
                device_list = (result.get("data", {}) or {}).get("list", [])
                self.storage_info = next(
                    (d for d in device_list if d.get("deviceSn") == self.device_sn),
                    device_list[0] if device_list else {}
                )
        except Exception as e:
            _LOGGER.warning("Dyness storage/list unreachable: %s", e)

    async def _fetch_realtime(self) -> bool:
        """BMS realTime/data (every poll); also discovers sub-modules from the SUB point."""
        try:
            result = await self._api("/v1/device/realTime/data", self._device_body())
        except aiohttp.ClientConnectionError as e:
            # Host unreachable after all retries (DNS, refused, reset): every other
            # endpoint is on the same host, so abort instead of retrying each one.
            raise UpdateFailed(f"Dyness API unreachable: {e}") from e
        except Exception as e:
            _LOGGER.warning("Dyness realTime/data unreachable: %s", e)
            return False
        if not _is_success(result):
            _LOGGER.debug("Dyness realTime/data: code %s – %s", result.get("code"), result.get("info"))
            return False
        self.realtime_data = realtime_points(result.get("data", []) or [])
        _LOGGER.debug("Dyness realTime/data: %d points", len(self.realtime_data))
        self._discover_modules(self.realtime_data.get("SUB", ""))
        return True

    def _discover_modules(self, sub_raw) -> None:
        if not sub_raw:
            return
        candidates = [
            s for s in (part.strip() for part in str(sub_raw).split(","))
            if s and not s.endswith(_BMS_SUFFIXES)
        ]
        if len(candidates) > 1:
            if set(candidates) != set(self._module_sns):
                _LOGGER.info("Dyness: sub-modules updated: %s → %s", self._module_sns, candidates)
                self._module_sns = candidates
                self._update_scan_interval()
        elif not self._module_sns:
            _LOGGER.debug("Dyness: single sub-module, no separate fetch (%s)", candidates)

    async def _fetch_running(self) -> bool:
        try:
            result = await self._api("/v1/device/getLastRunningDataBySn", self._device_body())
        except Exception as e:
            _LOGGER.warning("Dyness getLastRunningDataBySn unreachable: %s", e)
            return False
        if not _is_success(result):
            _LOGGER.debug(
                "Dyness getLastRunningDataBySn: code %s – %s", result.get("code"), result.get("info")
            )
            return False
        self.running_data = result.get("data", {}) or {}
        if all(v is None or v == "" for v in self.running_data.values()):
            _LOGGER.debug(
                "Dyness getLastRunningDataBySn: all %d fields null — no inverter attached "
                "(normal for battery-only systems such as Junior Box or Powerbox G2)",
                len(self.running_data),
            )
        else:
            _LOGGER.debug(
                "Dyness getLastRunningDataBySn: %d fields, firmwareVersion=%s",
                len(self.running_data), self.running_data.get("firmwareVersion"),
            )
        return True

    async def _fetch_power(self, core_ok: bool) -> tuple[dict, bool, str, str]:
        """getLastPowerDataBySn → ``(data, ok, code, info)``.

        On Cygni, realTime/data + getLastRunningDataBySn supply every sensor (and
        overwrite this call's SOC/power/current); the >16 KB day-history call is
        skipped unless both of those failed this poll.
        """
        model_name = (
            self.device_info.get("deviceModelName")
            or self.storage_info.get("deviceModelName")
            or ""
        )
        if core_ok and _detect_schema(model_name, self.realtime_data) == SCHEMA_CYGNI:
            return {}, False, "", "Unknown"
        try:
            result = await self._api(
                "/v1/device/getLastPowerDataBySn", self._device_body(pageNo=1, pageSize=1)
            )
        except Exception as e:
            _LOGGER.warning("Dyness getLastPowerDataBySn unreachable: %s", e)
            return {}, False, "", str(e)
        code = str(result.get("code", ""))
        info = result.get("info", "Unknown")
        if code in ("0", "200"):
            return result.get("data", {}), True, code, info
        _LOGGER.warning(
            "Dyness getLastPowerDataBySn failed – code %s: %s (deviceSn=%s), keeping last values",
            code, info, self.device_sn,
        )
        return {}, False, code, info

    async def _fetch_modules(self, deadline: float) -> None:
        """Per-module realTime/data (budget-guarded); binds each module once."""
        new_module_data: dict[str, dict] = {}
        for sn in self._module_sns:
            if not self._has_budget(deadline):
                _LOGGER.debug("Dyness: skipping remaining sub-modules, poll time budget low")
                break
            try:
                if sn not in self._bound_sns:
                    if not await self._bind({"deviceSn": sn}):
                        _LOGGER.warning("Dyness sub-module bind failed: %s", sn)
                        continue
                    self._bound_sns.add(sn)
                    _LOGGER.info("Dyness sub-module bound: %s", sn)
                    if not self._has_budget(deadline):
                        break
                result = await self._api("/v1/device/realTime/data", {"deviceSn": sn})
                if _is_success(result):
                    points = realtime_points(result.get("data", []) or [])
                    new_module_data[sn] = parse_module_points(sn, sn, points)
                    _LOGGER.debug("Dyness module %s: %d points", sn, len(points))
                else:
                    _LOGGER.warning("Dyness module %s: code %s", sn, result.get("code"))
            except Exception as e:
                _LOGGER.warning("Dyness module %s unreachable: %s", sn, e)
        if new_module_data:
            self.module_data = new_module_data

    async def _fetch_v2(self, deadline: float) -> bool:
        """v2 realtime + status every 3rd poll (or until first success). Returns whether it ran."""
        self._v2_cycle = (self._v2_cycle + 1) % 3
        run_v2 = (not self._v2_unavailable) and (self._v2_cycle == 0 or not self.v2_realtime_data)
        if not run_v2:
            return False
        body = {"deviceSn": self.device_sn}
        if self._has_budget(deadline):
            try:
                result = await self._api("/v2/GetRealTimeDataBySN", body)
                if _is_success(result):
                    # Response is nested (gridInfo, batteryInfo, ...): flatten into one dict
                    self.v2_realtime_data = flatten_v2(result.get("data", {}) or {})
                elif result.get("status") == 404 or result.get("code") == "404":
                    _LOGGER.info("Dyness v2 API not available on this server/account — skipping v2 sensors")
                    self._v2_unavailable = True
            except Exception as e:
                _LOGGER.debug("Dyness v2 GetRealTimeDataBySN: %s", e)
        if not self._v2_unavailable and self._has_budget(deadline):
            try:
                result = await self._api("/v2/GetStatusInfBySN", body)
                if _is_success(result):
                    self.v2_status_data = result.get("data", {}) or {}
            except Exception as e:
                _LOGGER.debug("Dyness v2 GetStatusInfBySN: %s", e)
        return run_v2

    def _notify_alarms(self, alarm_texts: list[str]) -> None:
        """Raise a persistent notification when the set of active alarms changes; clear it when none remain."""
        if alarm_texts:
            if alarm_texts != self._last_alarm_texts:
                self._last_alarm_texts = alarm_texts
                self.hass.async_create_task(
                    self.hass.services.async_call(
                        "persistent_notification", "create", {
                            "title": "⚠️ Dyness Battery Alarm",
                            "message": (
                                f"Active alarms detected on {self.device_sn}:\n"
                                + "\n".join(f"• {t}" for t in alarm_texts)
                                + "\n\nPlease contact Dyness support if the issue persists."
                            ),
                            "notification_id": f"dyness_alarm_{self.device_sn}",
                        }
                    )
                )
        else:
            if self._last_alarm_texts:
                self._last_alarm_texts = []
                self.hass.async_create_task(
                    self.hass.services.async_call(
                        "persistent_notification", "dismiss", {
                            "notification_id": f"dyness_alarm_{self.device_sn}",
                        }
                    )
                )
