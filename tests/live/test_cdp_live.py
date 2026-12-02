"""Opt-in live CDP verification tests (GROCERY_LIVE=1 + GROCERY_CDP_HOST).

Safety invariants enforced by this module:
- Context isolation (§6.4 / ADR-002): creates an isolated BrowserContext via
  Target.createBrowserContext and disposes ONLY that context via
  Target.disposeBrowserContext. NEVER calls Browser.close on the shared
  Chromium instance.
- INV-1 / INV-3: navigates only to https://example.com and never reads, logs,
  or persists cookies, tokens, credentials, or personal data.
"""

from __future__ import annotations

import os
from urllib.parse import urlparse

import aiohttp
import pytest
from custom_components.grocery_hub.core import is_live_tests_enabled
from custom_components.grocery_hub.core.adapters.cdp_raw import (
    DEFAULT_CDP_PORT,
    RawCdpBackend,
    rewrite_cdp_ws_url,
)


def _cdp_host() -> str:
    return os.getenv("GROCERY_CDP_HOST", "").strip()


def _cdp_port() -> int:
    raw = os.getenv("GROCERY_CDP_PORT", str(DEFAULT_CDP_PORT)).strip()
    return int(raw or DEFAULT_CDP_PORT)


def _cdp_scheme() -> str:
    return os.getenv("GROCERY_CDP_SCHEME", "http").strip().lower() or "http"


def _is_cdp_live_enabled() -> bool:
    return is_live_tests_enabled() and bool(_cdp_host())


pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not _is_cdp_live_enabled(),
        reason="Live CDP tests require GROCERY_LIVE=1 and GROCERY_CDP_HOST",
    ),
]


async def test_live_cdp_json_version_and_ws_rewrite() -> None:
    """Verify /json/version response shape and rewrite_cdp_ws_url authority rewrite."""
    host = _cdp_host()
    port = _cdp_port()
    scheme = _cdp_scheme()
    version_url = f"{scheme}://{host}:{port}/json/version"

    timeout = aiohttp.ClientTimeout(total=15.0)
    async with aiohttp.ClientSession(timeout=timeout) as session, session.get(
        version_url
    ) as resp:
        assert resp.status == 200
        payload = await resp.json()

    assert isinstance(payload, dict)
    assert "webSocketDebuggerUrl" in payload
    assert "Browser" in payload
    assert "Protocol-Version" in payload

    raw_ws = str(payload["webSocketDebuggerUrl"])
    rewritten = rewrite_cdp_ws_url(raw_ws, http_scheme=scheme, host=host, port=port)
    parsed = urlparse(rewritten)
    expected_ws_scheme = "wss" if scheme == "https" else "ws"
    assert parsed.scheme == expected_ws_scheme
    assert parsed.netloc == f"{host}:{port}"
    assert parsed.path.startswith("/devtools/browser/")


async def test_live_cdp_hello_world_context_isolation() -> None:
    """Verify isolated BrowserContext creation, example.com title eval, and clean disposal."""
    host = _cdp_host()
    port = _cdp_port()
    scheme = _cdp_scheme()

    async with RawCdpBackend(host=host, port=port, scheme=scheme) as backend:
        ctx_id = await backend.new_context("cdp_live_smoke")
        try:
            await backend.goto(ctx_id, "https://example.com", wait_until="load")
            ctx_state = backend._require_context(ctx_id)
            title = await backend._eval_js(ctx_state, "document.title")
            assert isinstance(title, str)
            assert "Example Domain" in title
        finally:
            await backend.close_context(ctx_id)
