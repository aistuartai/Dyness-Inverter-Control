"""Setup, unload and coordinator behaviour."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMockResponse

from custom_components.dyness_battery_cygni import DOMAIN

from .conftest import READ_ENDPOINTS, URL_PREFIX, calls_to, load_fixture


def _fail_all(aioclient_mock) -> None:
    aioclient_mock.clear_requests()
    for path in READ_ENDPOINTS:
        aioclient_mock.post(f"{URL_PREFIX}{path}", json={"code": "401", "data": None, "info": "Unauthorized"})


async def test_setup_and_unload(hass: HomeAssistant, init_integration) -> None:
    entry = init_integration
    assert entry.state is ConfigEntryState.LOADED
    assert hass.services.has_service(DOMAIN, "set_tou_schedule")

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_first_refresh_calls_every_read_endpoint(hass: HomeAssistant, init_integration, mock_api) -> None:
    for path in (
        "/v1/device/bindSn",
        "/v1/station/info",
        "/v1/device/household/storage/detail",
        "/v1/device/storage/list",
        "/v1/device/realTime/data",
        "/v1/device/getLastRunningDataBySn",
        "/v2/GetRealTimeDataBySN",
        "/v2/GetStatusInfBySN",
        "/v2/GetWorkModeSetting",
        "/v2/GetBatterySetting",
    ):
        assert calls_to(mock_api, path), f"{path} was never called"
    # Cygni skips the redundant >16 KB getLastPowerDataBySn day-history list when realTime/running data succeed.
    assert not calls_to(mock_api, "/v1/device/getLastPowerDataBySn")
    # No write endpoint may be touched just by loading the integration.
    assert not calls_to(mock_api, "/v2/SetWorkModeSetting")


async def test_requests_are_signed_with_path_excluding_prefix(hass: HomeAssistant, init_integration, mock_api) -> None:
    # Spec p4: the signed path omits the /openapi/ems-device prefix of the URL.
    for _method, url, _data, headers in mock_api.mock_calls:
        assert str(url).startswith(URL_PREFIX)
        assert headers["Authorization"].startswith("API test_api_id:")
        assert set(headers) >= {"Content-MD5", "Date", "Content-Type"}


async def test_unreachable_host_aborts_poll_after_first_endpoint(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    """DNS/connect failure on realTime/data must not be retried endpoint by endpoint."""
    import aiohttp

    coordinator = init_integration.runtime_data
    coordinator._client._sleep = AsyncMock()
    mock_api.clear_requests()
    for path in READ_ENDPOINTS:
        mock_api.post(f"{URL_PREFIX}{path}", exc=aiohttp.ClientConnectionError("dns"))

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success is False
    assert len(calls_to(mock_api, "/v1/device/realTime/data")) == 4   # its own retries only
    assert not calls_to(mock_api, "/v1/device/getLastRunningDataBySn")
    assert not calls_to(mock_api, "/v2/GetRealTimeDataBySN")


async def test_total_api_failure_retries_setup(hass: HomeAssistant, mock_config_entry, aioclient_mock) -> None:
    _fail_all(aioclient_mock)
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_power_endpoint_failure_keeps_other_data(hass: HomeAssistant, mock_config_entry, mock_api) -> None:
    """A failing getLastPowerDataBySn must not take every sensor unavailable."""
    mock_api.clear_requests()
    for path, name in READ_ENDPOINTS.items():
        if path == "/v1/device/getLastPowerDataBySn":
            mock_api.post(f"{URL_PREFIX}{path}", json={"code": "500", "data": None, "info": "boom"})
        else:
            mock_api.post(f"{URL_PREFIX}{path}", json=load_fixture(name))
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.test_station_inverter_total_power").state == "429.0"


async def test_slow_endpoint_keeps_integration_available(hass: HomeAssistant, mock_config_entry, mock_api) -> None:
    """Field log 2026-10-22: every third poll hit the 90 s update timeout while the cloud reported
    "Network Anomaly", taking every sensor unavailable. A timed-out request must only cost its own data."""
    mock_api.clear_requests()
    for path, name in READ_ENDPOINTS.items():
        if path in ("/v2/GetStatusInfBySN", "/v1/device/getLastPowerDataBySn"):
            mock_api.post(f"{URL_PREFIX}{path}", exc=TimeoutError())
        else:
            mock_api.post(f"{URL_PREFIX}{path}", json=load_fixture(name))
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.test_station_inverter_total_power").state == "429.0"


async def test_rate_limit_backs_off_then_succeeds(hass: HomeAssistant, mock_config_entry, mock_api) -> None:
    attempts = {"n": 0}

    async def first_two_rate_limited(method, url, data):
        attempts["n"] += 1
        if attempts["n"] <= 2:
            return AiohttpClientMockResponse(method, url, status=429, text="")
        return AiohttpClientMockResponse(method, url, json=load_fixture("v1_station_info"))

    mock_api.clear_requests()
    for path, name in READ_ENDPOINTS.items():
        if path == "/v1/station/info":
            mock_api.post(f"{URL_PREFIX}{path}", side_effect=first_two_rate_limited)
        else:
            mock_api.post(f"{URL_PREFIX}{path}", json=load_fixture(name))

    sleep = AsyncMock()
    with patch("custom_components.dyness_battery_cygni.asyncio.sleep", sleep):
        mock_config_entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()

    assert attempts["n"] == 3
    # The patch is global (asyncio is shared), so ignore HA's own sleep(0) yields.
    assert [c.args[0] for c in sleep.await_args_list if c.args[0]] == [10, 20]   # exponential backoff
    assert mock_config_entry.runtime_data.station_info["batteryCapacity"] == "30.72"


async def test_v2_not_found_disables_v2_polling(hass: HomeAssistant, mock_config_entry, mock_api) -> None:
    mock_api.clear_requests()
    for path, name in READ_ENDPOINTS.items():
        if path.startswith("/v2/"):
            mock_api.post(f"{URL_PREFIX}{path}", json={"code": "404", "data": None, "info": "Not Found"})
        else:
            mock_api.post(f"{URL_PREFIX}{path}", json=load_fixture(name))
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = mock_config_entry.runtime_data
    assert coordinator._v2_unavailable is True
    assert not calls_to(mock_api, "/v2/GetStatusInfBySN")

    before = len(calls_to(mock_api, "/v2/GetRealTimeDataBySN"))
    await coordinator.async_refresh()
    assert len(calls_to(mock_api, "/v2/GetRealTimeDataBySN")) == before


async def test_v2_endpoints_polled_every_third_cycle(hass: HomeAssistant, init_integration, mock_api) -> None:
    coordinator = init_integration.runtime_data
    first = len(calls_to(mock_api, "/v2/GetRealTimeDataBySN"))
    for _ in range(3):
        await coordinator.async_refresh()
    assert len(calls_to(mock_api, "/v2/GetRealTimeDataBySN")) == first + 1


async def test_total_outage_after_successful_poll_marks_unavailable(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    """After a good poll, a subsequent poll where every core endpoint fails must raise UpdateFailed."""
    from .conftest import entity_id, override_endpoint

    coordinator = init_integration.runtime_data
    soc_eid = entity_id(hass, init_integration, "sensor", "soc")
    assert coordinator.last_update_success is True
    assert hass.states.get(soc_eid).state != "unavailable"

    fail = {"code": "500", "data": None, "info": "Network Anomaly"}
    for path in (
        "/v1/device/realTime/data",
        "/v1/device/getLastRunningDataBySn",
        "/v1/device/getLastPowerDataBySn",
    ):
        override_endpoint(mock_api, path, fail)

    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.last_update_success is False
    assert hass.states.get(soc_eid).state == "unavailable"


async def test_partial_core_failure_still_publishes_data(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    """If realTime/data fails on a poll but getLastRunningDataBySn succeeds, sensors stay available."""
    from .conftest import entity_id, override_endpoint

    coordinator = init_integration.runtime_data
    soc_eid = entity_id(hass, init_integration, "sensor", "soc")
    override_endpoint(mock_api, "/v1/device/realTime/data", {"code": "500", "data": None, "info": "Timeout"})

    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.last_update_success is True
    assert hass.states.get(soc_eid).state != "unavailable"


async def test_slow_optional_calls_skipped_by_poll_budget_core_still_publishes(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    """When poll budget is low, optional calls (storage/modules/v2/settings) are skipped and core still publishes."""
    coordinator = init_integration.runtime_data
    coordinator._module_sns = ["MOD001", "MOD002"]
    coordinator._storage_list_cycle = 2  # next refresh hits 0 (optional storage refresh)
    coordinator._v2_cycle = 2            # next refresh hits 0 (optional v2 + settings)

    before_detail = len(calls_to(mock_api, "/v1/device/household/storage/detail"))
    before_v2 = len(calls_to(mock_api, "/v2/GetRealTimeDataBySN"))
    before_wm = len(calls_to(mock_api, "/v2/GetWorkModeSetting"))

    with patch.object(coordinator, "_has_budget", return_value=False):
        await coordinator.async_refresh()
        await hass.async_block_till_done()

    assert coordinator.last_update_success is True
    assert len(calls_to(mock_api, "/v1/device/household/storage/detail")) == before_detail
    assert len(calls_to(mock_api, "/v2/GetRealTimeDataBySN")) == before_v2
    assert len(calls_to(mock_api, "/v2/GetWorkModeSetting")) == before_wm


async def test_settings_readback_disabled_after_three_failures(
    hass: HomeAssistant, mock_config_entry, mock_api, caplog
) -> None:
    """3 consecutive non-404 GetWorkModeSetting failures disable settings read-back until restart."""
    import logging

    from .conftest import override_endpoint

    override_endpoint(
        mock_api, "/v2/GetWorkModeSetting", {"code": "500", "data": None, "info": "Internal Error"}
    )
    mock_config_entry.add_to_hass(hass)
    with caplog.at_level(logging.INFO, logger="custom_components.dyness_battery_cygni"):
        assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()
        coordinator = mock_config_entry.runtime_data
        # Startup was failure #1; two more polls hit #2 and #3
        await coordinator.async_refresh()
        await coordinator.async_refresh()
        assert coordinator._settings_unavailable is True
        count_at_disable = len(calls_to(mock_api, "/v2/GetWorkModeSetting"))
        assert count_at_disable == 3

        # Subsequent polls must not retry GetWorkModeSetting
        await coordinator.async_refresh()
        await coordinator.async_refresh()
        assert len(calls_to(mock_api, "/v2/GetWorkModeSetting")) == count_at_disable

    assert "unavailable after 3 failed attempts" in caplog.text


async def test_settings_readback_keeps_retrying_after_prior_success(
    hass: HomeAssistant, init_integration, mock_api
) -> None:
    """If settings read-back worked once, 3 transient failures must NOT disable it permanently."""
    from .conftest import override_endpoint

    coordinator = init_integration.runtime_data
    assert coordinator._settings_ever_ok is True

    override_endpoint(
        mock_api, "/v2/GetWorkModeSetting", {"code": "500", "data": None, "info": "Transient"}
    )
    for _ in range(3):
        await coordinator.async_refresh_settings()
    assert coordinator._settings_unavailable is False

    before = len(calls_to(mock_api, "/v2/GetWorkModeSetting"))
    await coordinator.async_refresh_settings()
    assert len(calls_to(mock_api, "/v2/GetWorkModeSetting")) == before + 1
