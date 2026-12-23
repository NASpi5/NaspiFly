"""Shared HTTP client and error types for all data providers."""
from __future__ import annotations

import asyncio
import logging

import httpx

from .. import config

log = logging.getLogger("naspifly.http")
_client: httpx.AsyncClient | None = None


class ProviderError(Exception):
    def __init__(self, provider: str, message: str, status: int | None = None):
        super().__init__(f"{provider}: {message}")
        self.provider = provider
        self.message = message
        self.status = status


class NotConfigured(ProviderError):
    pass


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(25.0, connect=10.0),
            headers={"User-Agent": config.user_agent(), "Accept": "application/json"},
            follow_redirects=True,
        )
    return _client


async def aclose():
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


async def request(provider: str, method: str, url: str, *, retries: int = 0, **kwargs) -> httpx.Response:
    """HTTP call with small retry/backoff. Raises ProviderError on failure (never leaks API keys)."""
    delay = 2.0
    for attempt in range(retries + 1):
        try:
            resp = await client().request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            if attempt < retries:
                await asyncio.sleep(delay)
                delay *= 2.5
                continue
            raise ProviderError(provider, f"network error: {exc.__class__.__name__}") from None
        _quota(provider, resp)
        if resp.status_code in (429, 502, 503, 504) and attempt < retries:
            await asyncio.sleep(delay)
            delay *= 2.5
            continue
        if resp.status_code >= 400:
            text = resp.text[:200].replace("\n", " ")
            raise ProviderError(provider, f"HTTP {resp.status_code}: {text}", resp.status_code)
        return resp


def _quota(provider: str, resp: httpx.Response) -> None:
    """A provider's own quota headers, when it sends them, are kept for the usage page. Never fails the call."""
    try:
        from .. import usage
        usage.headers_seen(provider, resp.headers)
    except Exception:  # noqa: BLE001 - bookkeeping only
        log.debug("quota headers from %s not kept", provider, exc_info=True)


def json_body(provider: str, resp: httpx.Response):
    """The answer's JSON. A body that isn't JSON (an HTML error page sent with 200) is the provider's failure."""
    try:
        return resp.json()
    except ValueError:
        raise ProviderError(provider, "the answer was not JSON") from None
