"""DynessApiClient: spacing, retries and error handling, with an injected clock."""
from __future__ import annotations

import asyncio
from unittest.mock import patch

import aiohttp
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.dyness_battery_cygni import api
from custom_components.dyness_battery_cygni.api import DynessApiClient

BASE = "https://example.test"
URL = f"{BASE}/openapi/ems-device/v1/x"


@pytest.fixture
def waits() -> list[float]:
    return []


@pytest.fixture
async def client(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, waits) -> DynessApiClient:
    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    now = iter(range(0, 10_000, 100))   # every clock read jumps 100 s: no spacing waits
    return DynessApiClient(async_get_clientsession(hass), "id", "secret", BASE,
                           clock=lambda: next(now), sleep=sleep)


async def test_call_returns_json(aioclient_mock, client) -> None:
    aioclient_mock.post(URL, json={"code": "200"})
    assert await client.call("/v1/x", {"a": 1}) == {"code": "200"}
    assert aioclient_mock.mock_calls[0][2] == '{"a":1}'      # compact JSON, as signed


async def test_spacing_waits_when_calls_are_close(hass: HomeAssistant, aioclient_mock, waits) -> None:
    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    aioclient_mock.post(URL, json={})
    client = DynessApiClient(async_get_clientsession(hass), "id", "secret", BASE,
                             clock=lambda: 100.0, sleep=sleep)
    with patch.object(api, "MIN_CALL_INTERVAL", 1.5):     # conftest zeroes it for speed
        await client.call("/v1/x", {})
        await client.call("/v1/x", {})
    assert waits == [1.5]


async def test_non_json_returns_empty(aioclient_mock, client) -> None:
    aioclient_mock.post(URL, text="<html>Bad Gateway</html>", status=502)
    assert await client.call("/v1/x", {}) == {}


async def test_rate_limit_gives_up_after_retries(aioclient_mock, client, waits) -> None:
    aioclient_mock.post(URL, status=429, text="")
    assert await client.call("/v1/x", {}) == {}
    assert waits == [10, 20, 40]


async def test_connection_error_retries_then_raises(aioclient_mock, client, waits) -> None:
    aioclient_mock.post(URL, exc=aiohttp.ClientConnectionError("down"))
    with pytest.raises(aiohttp.ClientError):
        await client.call("/v1/x", {})
    assert waits == [1, 2, 4]
    assert len(aioclient_mock.mock_calls) == 4


async def test_rate_limit_backoff_never_overruns_deadline(aioclient_mock, client, waits) -> None:
    """A 429 backoff that would outlast the poll budget is skipped instead of tripping its timeout."""
    aioclient_mock.post(URL, status=429, text="")
    # Clock reads 0, 100, ...: after the first attempt the 10 s backoff + 20 s request won't fit.
    assert await client.call("/v1/x", {}, deadline=120) == {}
    assert waits == []
    assert len(aioclient_mock.mock_calls) == 1


async def test_connection_retry_never_overruns_deadline(aioclient_mock, client, waits) -> None:
    aioclient_mock.post(URL, exc=aiohttp.ClientConnectionError("down"))
    with pytest.raises(aiohttp.ClientError):
        await client.call("/v1/x", {}, deadline=110)
    assert waits == []
    assert len(aioclient_mock.mock_calls) == 1


async def test_attempt_numbering_in_logs(aioclient_mock, client, caplog) -> None:
    aioclient_mock.post(URL, exc=aiohttp.ClientConnectionError("down"))
    with pytest.raises(aiohttp.ClientError):
        await client.call("/v1/x", {})
    assert "attempt 4/4" in caplog.text
    assert "attempt 5/" not in caplog.text and "4/3" not in caplog.text


async def test_debug_log_truncates_large_bodies(aioclient_mock, client, caplog) -> None:
    aioclient_mock.post(URL, json={"rows": "x" * 50_000})
    with caplog.at_level("DEBUG", logger="custom_components.dyness_battery_cygni"):
        await client.call("/v1/x", {})
    body_logs = [r.getMessage() for r in caplog.records if "/v1/x" in r.getMessage()]
    assert body_logs and all(len(m) < api.DEBUG_BODY_CHARS + 200 for m in body_logs)


async def test_concurrent_calls_keep_spacing(hass: HomeAssistant, aioclient_mock) -> None:
    """Calls from outside the coordinator (sync button, toggles) must not fire together."""
    t = [100.0]
    sent_at: list[float] = []

    async def sleep(seconds: float) -> None:
        # Concurrent sleepers overlap in wall time, like real asyncio.sleep.
        start = t[0]
        await asyncio.sleep(0)       # yield, so an unserialized second call could slip in
        t[0] = max(t[0], start + seconds)

    real_build = api.build_headers

    def recording_build(*args, **kwargs):
        sent_at.append(t[0])
        return real_build(*args, **kwargs)

    aioclient_mock.post(URL, json={})
    client = DynessApiClient(async_get_clientsession(hass), "id", "secret", BASE,
                             clock=lambda: t[0], sleep=sleep)
    client._last_call_time = 100.0
    with patch.object(api, "MIN_CALL_INTERVAL", 1.5), patch.object(api, "build_headers", recording_build):
        await asyncio.gather(client.call("/v1/x", {}), client.call("/v1/x", {}))
    assert len(sent_at) == 2
    assert sent_at[1] - sent_at[0] >= 1.5


async def test_request_timeout_counts_as_no_data(aioclient_mock, client) -> None:
    """A hung Dyness endpoint must not eat the whole update budget (90 s): give up on it."""
    aioclient_mock.post(URL, exc=TimeoutError())
    assert await client.call("/v1/x", {}) == {}
    assert len(aioclient_mock.mock_calls) == 1          # not retried


async def test_default_clock_and_sleep(hass: HomeAssistant, aioclient_mock) -> None:
    aioclient_mock.post(URL, json={"ok": 1})
    client = DynessApiClient(async_get_clientsession(hass), "id", "secret", BASE)
    assert await client.call("/v1/x", {}) == {"ok": 1}
