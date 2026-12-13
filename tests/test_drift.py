"""Settings read-back, auto-sync, dirty-edit protection, and format-change detection.

In v2.9.0, the integration reversed its earlier "attributes-only, never auto-sync"
policy now that Dyness V1.1/V1.2 exposes GetWorkModeSetting, GetBatterySetting,
GetPeakControlSetting, and GetLoadControlSetting. Entities auto-sync from the inverter
when clean, hold local edits via ``_dirty`` so background polls never clobber in-progress
changes or automations, and hold confirmed values until cloud read-back catches up.
"""
from __future__ import annotations

from unittest.mock import patch

from homeassistant.core import HomeAssistant

from .conftest import calls_to, entity_id, load_fixture, override_endpoint


async def _set_num(hass, eid, value) -> None:
    await hass.services.async_call("number", "set_value", {"entity_id": eid, "value": value}, blocking=True)


async def test_settings_auto_sync_from_inverter_on_startup(hass: HomeAssistant, init_integration) -> None:
    entry = init_integration
    # Battery settings synced from GetBatterySetting fixture (85 / 100)
    on_grid = entity_id(hass, entry, "number", "battery_on_grid_dod")
    state = hass.states.get(on_grid)
    assert state.state == "85.0"
    assert state.attributes["inverter_value"] == 85.0
    assert state.attributes["in_sync"] is True
    assert state.attributes["pending_edit"] is False

    # TOU Group 1 synced from GetWorkModeSetting fixture (12:02-14:58, 10000 W, Every Day)
    assert hass.states.get(entity_id(hass, entry, "switch", "tou_g1_enabled")).state == "on"
    assert hass.states.get(entity_id(hass, entry, "number", "tou_g1_power")).state == "10000.0"
    assert hass.states.get(entity_id(hass, entry, "select", "tou_g1_days")).state == "Every Day"
    start_state = hass.states.get(entity_id(hass, entry, "time", "tou_g1_start"))
    assert start_state.state == "12:02:00"
    assert start_state.attributes["time_format"] == "packed_byte"


async def test_dirty_edit_protected_from_background_poll_and_cleared_by_sync(
    hass: HomeAssistant, init_integration
) -> None:
    entry = init_integration
    on_grid = entity_id(hass, entry, "number", "battery_on_grid_dod")

    # User edits locally -> marked dirty, shows drift vs inverter 85
    await _set_num(hass, on_grid, 50)
    state = hass.states.get(on_grid)
    assert state.state == "50.0"
    assert state.attributes["inverter_value"] == 85.0
    assert state.attributes["in_sync"] is False
    assert state.attributes["pending_edit"] is True

    # Background refresh must NOT overwrite the dirty edit
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(on_grid).state == "50.0"

    # Stage preview flags the drift
    with patch("custom_components.dyness_battery_cygni.settings_entities.pn_async_create") as notify:
        await hass.services.async_call(
            "button", "press", {"entity_id": entity_id(hass, entry, "button", "battery_stage_button")},
            blocking=True,
        )
    message = notify.call_args.kwargs["message"]
    assert "On-Grid Discharge Depth: 50% (inverter currently 85%)" in message
    assert "differ from what the inverter reports" in message

    # Sync Settings from Inverter discards local edit and snaps back to 85
    await hass.services.async_call(
        "button", "press", {"entity_id": entity_id(hass, entry, "button", "sync_settings_button")},
        blocking=True,
    )
    state = hass.states.get(on_grid)
    assert state.state == "85.0"
    assert state.attributes["in_sync"] is True
    assert state.attributes["pending_edit"] is False


async def test_confirm_holds_pending_value_when_cloud_readback_lags(
    hass: HomeAssistant, init_integration
) -> None:
    """If cloud still returns old 85% right after Confirm of 70%, UI must not snap back to 85%."""
    entry = init_integration
    on_grid = entity_id(hass, entry, "number", "battery_on_grid_dod")
    await _set_num(hass, on_grid, 70)

    with patch("custom_components.dyness_battery_cygni.settings_entities.pn_async_create"), \
         patch("custom_components.dyness_battery_cygni.settings_entities.pn_async_dismiss"):
        await hass.services.async_call(
            "button", "press", {"entity_id": entity_id(hass, entry, "button", "battery_stage_button")},
            blocking=True,
        )
        await hass.services.async_call(
            "button", "press", {"entity_id": entity_id(hass, entry, "button", "battery_confirm_button")},
            blocking=True,
        )
    # Mock GetBatterySetting still returns 85, but UI holds 70 while pending
    assert hass.states.get(on_grid).state == "70.0"


async def test_pending_hold_ignores_stale_cached_readback_after_ttl(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    """Real flow: post-write stale fetch advances seq; after TTL an ordinary poll must still hold."""
    entry = init_integration
    coordinator = entry.runtime_data
    on_grid = entity_id(hass, entry, "number", "battery_on_grid_dod")
    await _set_num(hass, on_grid, 70)

    # Confirm 70 while GetBatterySetting returns stale 85 (consumes seq S+1)
    with patch("custom_components.dyness_battery_cygni.settings_entities.pn_async_create"), \
         patch("custom_components.dyness_battery_cygni.settings_entities.pn_async_dismiss"):
        await hass.services.async_call(
            "button", "press", {"entity_id": entity_id(hass, entry, "button", "battery_stage_button")},
            blocking=True,
        )
        await hass.services.async_call(
            "button", "press", {"entity_id": entity_id(hass, entry, "button", "battery_confirm_button")},
            blocking=True,
        )

    assert hass.states.get(on_grid).state == "70.0"
    entity = coordinator._settings_entity_refs["battery_on_grid_dod"]

    # Expire TTL only (do NOT touch _pending_since_seq), then run an ordinary poll
    entity._pending_until = 0.0
    coordinator._v2_cycle = 1  # ordinary poll (next cycle = 2, no settings fetch)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(on_grid).state == "70.0"

    # A later fresh settings fetch returning 85 after TTL now releases the hold
    await coordinator.async_refresh_settings()
    await hass.async_block_till_done()
    assert hass.states.get(on_grid).state == "85.0"

    # Now confirm 70 again, and have a fresh fetch return 70 -> releases immediately (before TTL)
    await _set_num(hass, on_grid, 70)
    with patch("custom_components.dyness_battery_cygni.settings_entities.pn_async_create"), \
         patch("custom_components.dyness_battery_cygni.settings_entities.pn_async_dismiss"):
        await hass.services.async_call(
            "button", "press", {"entity_id": entity_id(hass, entry, "button", "battery_stage_button")},
            blocking=True,
        )
        await hass.services.async_call(
            "button", "press", {"entity_id": entity_id(hass, entry, "button", "battery_confirm_button")},
            blocking=True,
        )
    assert entity._pending_expected == 70.0
    updated_batt = load_fixture("v2_GetBatterySetting")
    updated_batt["data"]["onGridDischargeDod"] = "70"
    override_endpoint(mock_api, "/v2/GetBatterySetting", updated_batt)
    await coordinator.async_refresh_settings()
    await hass.async_block_till_done()
    assert entity._pending_expected is None
    assert hass.states.get(on_grid).state == "70.0"


async def test_pending_hold_ignores_sibling_endpoint_success(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    """GetBatterySetting failing while GetWorkModeSetting succeeds must not release a battery hold."""
    entry = init_integration
    coordinator = entry.runtime_data
    on_grid = entity_id(hass, entry, "number", "battery_on_grid_dod")
    await _set_num(hass, on_grid, 70)
    with patch("custom_components.dyness_battery_cygni.settings_entities.pn_async_create"), \
         patch("custom_components.dyness_battery_cygni.settings_entities.pn_async_dismiss"):
        await hass.services.async_call(
            "button", "press", {"entity_id": entity_id(hass, entry, "button", "battery_stage_button")},
            blocking=True,
        )
        await hass.services.async_call(
            "button", "press", {"entity_id": entity_id(hass, entry, "button", "battery_confirm_button")},
            blocking=True,
        )
    entity = coordinator._settings_entity_refs["battery_on_grid_dod"]
    assert entity._pending_expected == 70.0

    override_endpoint(mock_api, "/v2/GetBatterySetting", {"code": "500", "data": None, "info": "busy"})
    entity._pending_until = 0.0  # TTL expired
    await coordinator.async_refresh_settings()
    await hass.async_block_till_done()
    # Only the work-mode endpoint was fresh; the cached battery payload (85) is not new data.
    assert entity._pending_expected == 70.0
    assert hass.states.get(on_grid).state == "70.0"


async def test_peak_and_load_readback_gated_by_supported_switches(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    entry = init_integration
    # Neither Peak nor Load is polled until its Supported switch is turned on
    assert not calls_to(mock_api, "/v2/GetPeakControlSetting")
    assert not calls_to(mock_api, "/v2/GetLoadControlSetting")

    # Enabling Peak Control Supported triggers immediate settings refresh
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": entity_id(hass, entry, "switch", "peak_supported")},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert calls_to(mock_api, "/v2/GetPeakControlSetting")
    assert hass.states.get(entity_id(hass, entry, "switch", "peak_enabled")).state == "on"
    assert hass.states.get(entity_id(hass, entry, "time", "peak_start")).state == "18:00:00"
    assert hass.states.get(entity_id(hass, entry, "time", "peak_end")).state == "21:00:00"


async def test_custom_days_passthrough_preserved_on_stage(
    hass: HomeAssistant, mock_config_entry, mock_api
) -> None:
    wm = load_fixture("v2_GetWorkModeSetting")
    wm["data"]["workGroups"][0]["week"] = "0,2,4"
    override_endpoint(mock_api, "/v2/GetWorkModeSetting", wm)
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    days_eid = entity_id(hass, mock_config_entry, "select", "tou_g1_days")
    state = hass.states.get(days_eid)
    assert state.state == "Custom"
    assert state.attributes["inverter_value"] == "0,2,4"

    with patch("custom_components.dyness_battery_cygni.tou_entities.pn_async_create"), \
         patch("custom_components.dyness_battery_cygni.tou_entities.pn_async_dismiss"):
        await hass.services.async_call(
            "button", "press", {"entity_id": entity_id(hass, mock_config_entry, "button", "tou_stage_button")},
            blocking=True,
        )
        await hass.services.async_call(
            "button", "press", {"entity_id": entity_id(hass, mock_config_entry, "button", "tou_confirm_button")},
            blocking=True,
        )
    sent = calls_to(mock_api, "/v2/SetWorkModeSetting")[-1]["workGroups"][0]
    assert sent["week"] == "0,2,4"


async def test_time_format_change_fires_notification_once(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    entry = init_integration
    # Initial format confirmed as packed_byte (no notification at startup)
    assert entry.runtime_data._last_confirmed_time_format == "packed_byte"
    assert entry.runtime_data._time_format_notified is False

    # Simulate Dyness deploying a fix: GetWorkModeSetting now returns standard HH:MM
    fixed_wm = load_fixture("v2_GetWorkModeSetting")
    fixed_wm["data"]["workGroups"][0]["startTime"] = "12:02"
    fixed_wm["data"]["workGroups"][0]["endTime"] = "14:58"
    fixed_wm["data"]["workGroups"][1]["startTime"] = "18:00"
    fixed_wm["data"]["workGroups"][1]["endTime"] = "21:00"
    fixed_wm["data"]["workGroups"][2]["startTime"] = "03:00"
    fixed_wm["data"]["workGroups"][2]["endTime"] = "09:00"
    fixed_wm["data"]["workGroups"][3]["startTime"] = "17:11"
    fixed_wm["data"]["workGroups"][3]["endTime"] = "17:51"
    override_endpoint(mock_api, "/v2/GetWorkModeSetting", fixed_wm)

    with patch("custom_components.dyness_battery_cygni.pn_async_create") as notify:
        await entry.runtime_data.async_refresh_settings()
        await hass.async_block_till_done()
    notify.assert_called_once()
    assert "`packed_byte` to `hhmm`" in notify.call_args.kwargs["message"]
    assert entry.runtime_data._last_confirmed_time_format == "hhmm"
    assert entry.runtime_data._time_format_notified is True
    assert hass.states.get(entity_id(hass, entry, "time", "tou_g1_start")).state == "12:02:00"
    assert hass.states.get(entity_id(hass, entry, "time", "tou_g1_start")).attributes["time_format"] == "hhmm"
