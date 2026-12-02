"""Unit tests for RawCdpBackend against an in-process aiohttp HTTP+WS mock CDP server."""

from __future__ import annotations

import base64
import json
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from custom_components.grocery_hub.core.adapters.base import BrowserBackend
from custom_components.grocery_hub.core.adapters.cdp_raw import (
    RawCdpBackend,
    rewrite_cdp_ws_url,
)
from custom_components.grocery_hub.core.errors import (
    OrderPlacementDisabledError,
    ParseError,
    Unavailable,
)


class RecordingRateLimiter:
    """In-memory BrowserRateLimiter recording acquire() calls."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def acquire(self, merchant_id: str) -> None:
        self.calls.append(merchant_id)


class MockCdpServer:
    """In-process aiohttp HTTP + WebSocket CDP server for deterministic tests."""

    def __init__(self, *, fail_version_count: int = 0) -> None:
        self.fail_version_count = fail_version_count
        self.version_calls = 0
        self.commands: list[dict[str, Any]] = []
        self.cookies_store: list[dict[str, Any]] = [
            {
                "name": "VtexIdclientAutCookie_exito",
                "value": "secret-cookie-123",
                "domain": ".exito.com",
            }
        ]
        self.runner: web.AppRunner | None = None
        self.port: int = 0

    async def start(self) -> int:
        app = web.Application()
        app.router.add_get("/json/version", self._handle_version)
        app.router.add_get("/devtools/browser/test-123", self._handle_ws)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        assert self.runner.addresses
        self.port = int(self.runner.addresses[0][1])
        return self.port

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None

    async def _handle_version(self, _request: web.Request) -> web.Response:
        self.version_calls += 1
        if self.version_calls <= self.fail_version_count:
            return web.Response(status=503, text="Chromium cold starting")
        return web.json_response(
            {
                "Browser": "Chrome/131.0.0.0",
                "Protocol-Version": "1.3",
                # Intentionally stripped localhost authority matching playwright-browser quirk
                "webSocketDebuggerUrl": "ws://localhost/devtools/browser/test-123",
            }
        )

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)

        async for msg in ws:
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            data = json.loads(msg.data)
            self.commands.append(data)
            cmd_id = data["id"]
            method = data["method"]
            params = data.get("params", {})
            session_id = data.get("sessionId")

            if method == "Target.createBrowserContext":
                await ws.send_json({"id": cmd_id, "result": {"browserContextId": "ctx-iso-1"}})
            elif method == "Target.createTarget":
                await ws.send_json({"id": cmd_id, "result": {"targetId": "target-1"}})
            elif method == "Target.attachToTarget":
                await ws.send_json({"id": cmd_id, "result": {"sessionId": "sess-1"}})
            elif method in {"Page.enable", "Network.enable", "Runtime.enable"}:
                await ws.send_json({"id": cmd_id, "result": {}})
            elif method == "Page.navigate":
                url = params["url"]
                await ws.send_json({"id": cmd_id, "result": {"frameId": "frame-1"}})
                req_id = "req-1"
                await ws.send_json(
                    {
                        "method": "Network.requestWillBeSent",
                        "sessionId": session_id,
                        "params": {
                            "requestId": req_id,
                            "request": {
                                "url": f"{url}?token=secret_url_tok_999",
                                "method": "GET",
                                "headers": {
                                    "Authorization": "Bearer super-secret-jwt",
                                    "Cookie": "VtexIdclientAutCookie_exito=rawcookieval",
                                    "User-Agent": "GroceryHubTest/1.0",
                                },
                            },
                        },
                    }
                )
                await ws.send_json(
                    {
                        "method": "Network.responseReceived",
                        "sessionId": session_id,
                        "params": {
                            "requestId": req_id,
                            "response": {
                                "url": f"{url}/api/vtexid/pub/authentication/start?token=leak1234",
                                "status": 200,
                                "mimeType": "application/json",
                                "headers": {"Set-Cookie": "sid=abc123456; HttpOnly"},
                            },
                        },
                    }
                )
                await ws.send_json(
                    {
                        "method": "Network.loadingFinished",
                        "sessionId": session_id,
                        "params": {"requestId": req_id},
                    }
                )
                await ws.send_json(
                    {
                        "method": "Page.loadEventFired",
                        "sessionId": session_id,
                        "params": {"timestamp": 123.45},
                    }
                )
            elif method == "Runtime.evaluate":
                expr = params["expression"]
                found = "#missing" not in expr
                await ws.send_json(
                    {
                        "id": cmd_id,
                        "result": {"result": {"type": "boolean", "value": found}},
                    }
                )
            elif method == "Network.getResponseBody":
                raw_json = json.dumps(
                    {
                        "email": "owner@example.com",
                        "validators": ["email", "password"],
                        "secret_note": "my-login-secret-token",
                    }
                )
                encoded = base64.b64encode(raw_json.encode("utf-8")).decode("ascii")
                await ws.send_json(
                    {
                        "id": cmd_id,
                        "result": {"body": encoded, "base64Encoded": True},
                    }
                )
            elif method == "Network.getCookies":
                await ws.send_json({"id": cmd_id, "result": {"cookies": self.cookies_store}})
            elif method == "Network.setCookies":
                self.cookies_store = list(params.get("cookies", []))
                await ws.send_json({"id": cmd_id, "result": {"success": True}})
            elif method in {
                "Target.closeTarget",
                "Target.disposeBrowserContext",
                "Browser.close",
            }:
                await ws.send_json({"id": cmd_id, "result": {}})
            else:
                await ws.send_json({"id": cmd_id, "result": {}})

        return ws


@pytest.mark.unit
def test_rewrite_cdp_ws_url_handles_stripped_localhost() -> None:
    """rewrite_cdp_ws_url replaces ws://localhost/... with configured host:port."""
    rewritten = rewrite_cdp_ws_url(
        "ws://localhost/devtools/browser/abc-123",
        http_scheme="http",
        host="538d0837-playwright-browser.local.hass.io",
        port=9222,
    )
    assert rewritten == "ws://538d0837-playwright-browser.local.hass.io:9222/devtools/browser/abc-123"

    rewritten_wss = rewrite_cdp_ws_url(
        "ws://127.0.0.1:9222/devtools/browser/xyz?flag=1",
        http_scheme="https",
        host="cdp.internal",
        port=9443,
    )
    assert rewritten_wss == "wss://cdp.internal:9443/devtools/browser/xyz?flag=1"


@pytest.mark.unit
async def test_raw_cdp_backend_full_lifecycle_cold_start_isolation_and_scrub() -> None:
    """Test mock aiohttp CDP server covering cold start, isolation, and HAR scrub."""
    server = MockCdpServer(fail_version_count=2)
    port = await server.start()
    sleeps: list[float] = []
    limiter = RecordingRateLimiter()

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    backend = RawCdpBackend(
        host="127.0.0.1",
        port=port,
        rate_limiter=limiter,
        extra_secrets=("my-login-secret-token",),
        connect_max_retries=3,
        connect_retry_delay_s=0.25,
        sleep_fn=fake_sleep,
    )
    assert isinstance(backend, BrowserBackend)

    try:
        ctx_id = await backend.new_context("exito")
        assert ctx_id == "ctx-iso-1"
        # Failed twice on /json/version cold start, succeeded on 3rd try
        assert server.version_calls == 3
        assert sleeps == [0.25, 0.5]

        # INV-1 denylist enforced on browser goto
        with pytest.raises(OrderPlacementDisabledError):
            await backend.goto(ctx_id, "https://www.exito.com/checkout/#/payment")

        await backend.goto(ctx_id, "https://www.exito.com/login")
        await backend.fill(ctx_id, "#email", "owner@example.com")
        await backend.click(ctx_id, "button[type=submit]")

        with pytest.raises(ParseError):
            await backend.fill(ctx_id, "#missing", "x")

        resp = await backend.wait_for_response(ctx_id, r"/api/vtexid/pub/authentication/start")
        assert resp["status"] == 200
        assert "validators" in resp["body"]

        cookies = await backend.get_cookies(ctx_id)
        assert cookies[0]["name"] == "VtexIdclientAutCookie_exito"
        await backend.set_cookies(
            ctx_id, [{"name": "session", "value": "abc", "domain": ".exito.com"}]
        )
        assert server.cookies_store == [
            {"name": "session", "value": "abc", "domain": ".exito.com"}
        ]

        har = await backend.capture_har(ctx_id)
        har_json = json.dumps(har)
        assert "super-secret-jwt" not in har_json
        assert "rawcookieval" not in har_json
        assert "secret_url_tok_999" not in har_json
        assert "leak1234" not in har_json
        assert "owner@example.com" not in har_json
        assert "my-login-secret-token" not in har_json
        assert "abc123456" not in har_json

        await backend.close_context(ctx_id)
    finally:
        await backend.close()
        await server.stop()

    sent_methods = [cmd["method"] for cmd in server.commands]
    assert "Target.createBrowserContext" in sent_methods
    assert "Target.createTarget" in sent_methods
    assert "Target.attachToTarget" in sent_methods
    assert "Target.disposeBrowserContext" in sent_methods
    # CRITICAL: Browser.close must NEVER be sent to the shared add-on Chromium
    assert "Browser.close" not in sent_methods
    assert limiter.calls.count("exito") >= 4


@pytest.mark.unit
async def test_raw_cdp_backend_raises_unavailable_when_cold_start_exhausted() -> None:
    """Raises Unavailable when CDP /json/version keeps failing past connect_max_retries."""
    server = MockCdpServer(fail_version_count=10)
    port = await server.start()
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    backend = RawCdpBackend(
        host="127.0.0.1",
        port=port,
        connect_max_retries=2,
        connect_retry_delay_s=0.1,
        sleep_fn=fake_sleep,
    )
    try:
        with pytest.raises(Unavailable):
            await backend.new_context("exito")
        assert server.version_calls == 3
        assert sleeps == [0.1, 0.2]
    finally:
        await backend.close()
        await server.stop()
