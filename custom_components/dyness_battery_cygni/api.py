"""Dyness Open API client: request signing, call spacing and retries.

Signing follows the Open API spec v1.0 (p.3-8): base64(HMAC-SHA1(secret,
"POST\\n{Content-MD5}\\napplication/json\\n{Date}\\n{path}")) where the signed
path omits the /openapi/ems-device prefix.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
from collections.abc import Awaitable, Callable
from email.utils import formatdate

import aiohttp

_LOGGER = logging.getLogger(__package__)

MIN_CALL_INTERVAL = 1.5
RATE_LIMIT_BACKOFF = 10
MAX_RETRIES = 3
# Per request. Without it one hung endpoint could use up the coordinator's 90 s update
# budget and take every sensor unavailable (seen every third poll during Dyness
# "Network Anomaly" periods); a timed-out request now only costs its own data.
REQUEST_TIMEOUT = 20
# getLastPowerDataBySn ignores pageSize and returns a whole day of 5-minute rows
# (multi-MB lines in the debug log); bodies are cut to this many characters.
DEBUG_BODY_CHARS = 1000


def get_gmt_time() -> str:
    return formatdate(timeval=None, localtime=False, usegmt=True)


def get_md5(body: str) -> str:
    md5 = hashlib.md5(body.encode("utf-8")).digest()
    return base64.b64encode(md5).decode("utf-8")


def get_signature(api_secret: str, content_md5: str, date: str, path: str) -> str:
    string_to_sign = (
        "POST" + "\n" + content_md5 + "\n" +
        "application/json" + "\n" + date + "\n" + path
    )
    sig = hmac.new(
        api_secret.encode("utf-8"),
        string_to_sign.encode("utf-8"),
        "sha1"
    ).digest()
    return base64.b64encode(sig).decode("utf-8")


def build_headers(api_id: str, api_secret: str, body: str, sign_path: str) -> dict:
    date = get_gmt_time()
    content_md5 = get_md5(body)
    signature = get_signature(api_secret, content_md5, date, sign_path)
    return {
        "Content-Type": "application/json;charset=UTF-8",
        "Content-MD5": content_md5,
        "Date": date,
        "Authorization": f"API {api_id}:{signature}",
    }


class DynessApiClient:
    """Signed, spaced, retrying POSTs to one Dyness API host.

    ``clock`` and ``sleep`` default to the running loop's clock and
    ``asyncio.sleep``; tests can inject their own.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        api_id: str,
        api_secret: str,
        api_base: str,
        *,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._session = session
        self._api_id = api_id
        self._api_secret = api_secret
        self._api_base = api_base
        self._clock = clock
        self._sleep = sleep
        self._last_call_time = 0.0
        self._lock = asyncio.Lock()

    def _now(self) -> float:
        return self._clock() if self._clock else asyncio.get_running_loop().time()

    async def _wait(self, seconds: float) -> None:
        await (self._sleep or asyncio.sleep)(seconds)

    def _fits_deadline(self, wait: float, deadline: float | None) -> bool:
        """True if waiting ``wait`` s still leaves room for one more request before ``deadline``."""
        return deadline is None or self._now() + wait + REQUEST_TIMEOUT <= deadline

    async def call(self, path: str, body_dict: dict, *, deadline: float | None = None) -> dict:
        """POST ``body_dict`` to ``path``; returns the decoded JSON, or {} on rate limit / non-JSON.

        HTTP 429 backs off 10/20/40 s; connection errors retry after 1/2/4 s and
        re-raise once retries are exhausted. With ``deadline`` (loop time), a retry
        whose backoff would overrun it is skipped instead: 429 returns {}, a
        connection error re-raises. Calls are serialized so the spacing holds even
        when entities call outside the coordinator's poll.
        """
        async with self._lock:
            return await self._call(path, body_dict, deadline)

    async def _call(self, path: str, body_dict: dict, deadline: float | None) -> dict:
        label = "Dyness v2" if path.startswith("/v2/") else "Dyness"
        elapsed = self._now() - self._last_call_time
        if elapsed < MIN_CALL_INTERVAL:
            await self._wait(MIN_CALL_INTERVAL - elapsed)
        url = f"{self._api_base}/openapi/ems-device{path}"
        body = json.dumps(body_dict, separators=(',', ':'))
        attempts = MAX_RETRIES + 1
        for attempt in range(attempts):
            self._last_call_time = self._now()
            headers = build_headers(self._api_id, self._api_secret, body, path)
            try:
                async with self._session.post(
                    url, headers=headers, data=body, timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
                ) as response:
                    if response.status == 429:
                        wait = RATE_LIMIT_BACKOFF * (2 ** attempt)
                        retry = attempt < MAX_RETRIES and self._fits_deadline(wait, deadline)
                        _LOGGER.warning(
                            "%s %s: rate limited (429), attempt %d/%d — %s",
                            label, path, attempt + 1, attempts,
                            f"retrying in {wait}s" if retry else "giving up this cycle",
                        )
                        if retry:
                            await self._wait(wait)
                            continue
                        return {}
                    raw_text = await response.text()
                    if _LOGGER.isEnabledFor(logging.DEBUG):
                        _LOGGER.debug(
                            "%s %s (%d chars): %s%s", label, path, len(raw_text),
                            raw_text[:DEBUG_BODY_CHARS],
                            "…" if len(raw_text) > DEBUG_BODY_CHARS else "",
                        )
                    try:
                        return json.loads(raw_text)
                    except json.JSONDecodeError:
                        _LOGGER.warning("%s %s: non-JSON response (HTTP %s): %s",
                                        label, path, response.status, raw_text[:200])
                        return {}
            except TimeoutError:
                _LOGGER.warning("%s %s: no response within %ss — skipping this cycle",
                                label, path, REQUEST_TIMEOUT)
                return {}
            except aiohttp.ClientError as e:
                wait = 2 ** attempt
                retry = attempt < MAX_RETRIES and self._fits_deadline(wait, deadline)
                _LOGGER.warning("%s %s connection error, attempt %d/%d: %s",
                                label, path, attempt + 1, attempts, e)
                if retry:
                    await self._wait(wait)
                    continue
                raise
        return {}  # pragma: no cover - every loop path returns, continues or raises
