"""Minimal raw CDP BrowserBackend over aiohttp WebSockets (§6.4, INV-1, INV-3, INV-4)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Protocol, runtime_checkable
from urllib.parse import parse_qsl, urlparse, urlunparse

import aiohttp

from ..errors import ParseError, Unavailable
from ..invariants import assert_url_not_denylisted
from ..secrets import REDACTED_PLACEHOLDER, RedactedSecret, redact_text

_LOGGER = logging.getLogger(__name__)

DEFAULT_CDP_HOST: Final[str] = "538d0837-playwright-browser.local.hass.io"
DEFAULT_CDP_PORT: Final[int] = 9222

_SENSITIVE_HAR_HEADERS: Final[frozenset[str]] = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
        "x-auth-token",
        "x-vtex-api-appkey",
        "x-vtex-api-apptoken",
    }
)
_SENSITIVE_QUERY_PARAMS: Final[frozenset[str]] = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "auth",
        "auth_token",
        "api_key",
        "apikey",
        "key",
        "secret",
        "password",
        "passwd",
        "session",
        "session_id",
        "sessionid",
        "sig",
        "signature",
        "code",
    }
)


@runtime_checkable
class BrowserRateLimiter(Protocol):
    """Rate limiter interface for browser actions (INV-4)."""

    async def acquire(self, merchant_id: str) -> None:
        """Wait until a browser action slot is permitted for merchant_id."""
        ...


@dataclass(slots=True)
class _CapturedRequest:
    request_id: str
    url: str
    method: str
    headers: dict[str, str]
    started_at: str
    post_data: str | None = None


@dataclass(slots=True)
class _CapturedResponse:
    request_id: str
    url: str
    status: int
    headers: dict[str, str]
    mime_type: str
    loading_finished: bool = False
    body: str | None = None
    base64_encoded: bool = False


@dataclass(slots=True)
class _ContextState:
    context_id: str
    merchant_id: str
    target_id: str
    session_id: str
    load_event: asyncio.Event = field(default_factory=asyncio.Event)
    dom_content_event: asyncio.Event = field(default_factory=asyncio.Event)
    response_condition: asyncio.Condition = field(default_factory=asyncio.Condition)
    requests: dict[str, _CapturedRequest] = field(default_factory=dict)
    responses: list[_CapturedResponse] = field(default_factory=list)
    responses_by_id: dict[str, _CapturedResponse] = field(default_factory=dict)


def rewrite_cdp_ws_url(raw_ws_url: str, *, http_scheme: str, host: str, port: int) -> str:
    """Rewrite ws://localhost/... authority from /json/version to {host}:{port}."""
    parsed = urlparse(raw_ws_url)
    ws_scheme = "wss" if http_scheme.lower() == "https" else "ws"
    path = parsed.path or "/devtools/browser"
    return urlunparse((ws_scheme, f"{host}:{port}", path, parsed.params, parsed.query, ""))


def _fallback_scrub_har(
    data: Any,  # noqa: ANN401
    extra_secrets: tuple[RedactedSecret, ...],
) -> Any:  # noqa: ANN401
    """Pure-core HAR scrubber fallback if tools.scrub is unavailable in HA packaging."""
    if isinstance(data, str):
        return redact_text(data, extra_secrets)
    if isinstance(data, list):
        return [_fallback_scrub_har(item, extra_secrets) for item in data]
    if isinstance(data, Mapping):
        scrubbed: dict[str, Any] = {}
        for k, v in data.items():
            key_str = str(k)
            key_lower = key_str.lower()
            if key_lower in {"headers", "cookies"} and isinstance(v, list):
                nv_list: list[Any] = []
                for pair in v:
                    if isinstance(pair, Mapping):
                        name_lower = str(pair.get("name", "")).strip().lower()
                        if key_lower == "cookies" or name_lower in _SENSITIVE_HAR_HEADERS:
                            nv_list.append(
                                {
                                    **{str(pk): pv for pk, pv in pair.items()},
                                    "value": REDACTED_PLACEHOLDER,
                                }
                            )
                        else:
                            nv_list.append(_fallback_scrub_har(pair, extra_secrets))
                    else:
                        nv_list.append(_fallback_scrub_har(pair, extra_secrets))
                scrubbed[key_str] = nv_list
            elif key_lower == "querystring" and isinstance(v, list):
                qs_list: list[Any] = []
                for pair in v:
                    if isinstance(pair, Mapping):
                        name_lower = str(pair.get("name", "")).strip().lower()
                        if name_lower in _SENSITIVE_QUERY_PARAMS:
                            qs_list.append(
                                {
                                    **{str(pk): pv for pk, pv in pair.items()},
                                    "value": "[TOKEN_REDACTED]",
                                }
                            )
                        else:
                            qs_list.append(_fallback_scrub_har(pair, extra_secrets))
                    else:
                        qs_list.append(_fallback_scrub_har(pair, extra_secrets))
                scrubbed[key_str] = qs_list
            else:
                scrubbed[key_str] = _fallback_scrub_har(v, extra_secrets)
        return scrubbed
    return data


def _scrub_har_payload(
    har: dict[str, Any],
    extra_secrets: tuple[RedactedSecret, ...],
) -> dict[str, Any]:
    """Scrub a HAR dictionary via tools.scrub.scrub_json_data when present."""
    try:
        from tools.scrub import scrub_json_data

        scrubbed = scrub_json_data(har, extra_secrets)
        if isinstance(scrubbed, dict):
            return scrubbed
    except ImportError:
        pass
    result = _fallback_scrub_har(har, extra_secrets)
    assert isinstance(result, dict)
    return result


class RawCdpBackend:
    """Raw Chrome DevTools Protocol BrowserBackend over aiohttp WebSockets (§6.4).

    Connects to the shared `playwright-browser` add-on without installing Playwright
    (incompatible with HA Core's Alpine/musl runtime). Enforces context isolation via
    Target.createBrowserContext / Target.disposeBrowserContext and NEVER calls Browser.close.
    """

    def __init__(
        self,
        *,
        host: str = DEFAULT_CDP_HOST,
        port: int = DEFAULT_CDP_PORT,
        scheme: str = "http",
        session: aiohttp.ClientSession | None = None,
        rate_limiter: BrowserRateLimiter | None = None,
        extra_secrets: Iterable[str | RedactedSecret] = (),
        connect_max_retries: int = 4,
        connect_retry_delay_s: float = 0.5,
        command_timeout_s: float = 15.0,
        navigation_timeout_s: float = 30.0,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._host = host
        self._port = port
        self._scheme = scheme
        self._external_session = session
        self._owned_session: aiohttp.ClientSession | None = None
        self._rate_limiter = rate_limiter
        self._extra_secrets: tuple[RedactedSecret, ...] = tuple(
            s if isinstance(s, RedactedSecret) else RedactedSecret(s) for s in extra_secrets
        )
        self._connect_max_retries = connect_max_retries
        self._connect_retry_delay_s = connect_retry_delay_s
        self._command_timeout_s = command_timeout_s
        self._navigation_timeout_s = navigation_timeout_s
        self._sleep_fn = sleep_fn

        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._recv_task: asyncio.Task[None] | None = None
        self._connect_lock = asyncio.Lock()
        self._next_cmd_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._contexts: dict[str, _ContextState] = {}
        self._session_to_context: dict[str, _ContextState] = {}

    @property
    def version_url(self) -> str:
        """Return the HTTP /json/version discovery URL."""
        return f"{self._scheme}://{self._host}:{self._port}/json/version"

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._external_session is not None:
            return self._external_session
        if self._owned_session is None or self._owned_session.closed:
            self._owned_session = aiohttp.ClientSession()
        return self._owned_session

    async def _acquire_limit(self, merchant_id: str) -> None:
        if self._rate_limiter is not None:
            await self._rate_limiter.acquire(merchant_id)

    async def _discover_ws_url(self, session: aiohttp.ClientSession) -> str:
        timeout = aiohttp.ClientTimeout(total=self._command_timeout_s)
        async with session.get(self.version_url, timeout=timeout) as resp:
            if resp.status >= 400:
                raise Unavailable(
                    f"CDP /json/version returned HTTP {resp.status} from {self.version_url}"
                )
            data = await resp.json()
        if not isinstance(data, Mapping) or "webSocketDebuggerUrl" not in data:
            raise ParseError("CDP /json/version missing webSocketDebuggerUrl")
        raw_ws = str(data["webSocketDebuggerUrl"])
        return rewrite_cdp_ws_url(
            raw_ws,
            http_scheme=self._scheme,
            host=self._host,
            port=self._port,
        )

    async def _ensure_connected(self) -> aiohttp.ClientWebSocketResponse:
        if self._ws is not None and not self._ws.closed:
            return self._ws

        async with self._connect_lock:
            if self._ws is not None and not self._ws.closed:
                return self._ws

            session = await self._get_session()
            attempts = self._connect_max_retries + 1
            last_exc: Exception | None = None

            for attempt in range(attempts):
                try:
                    ws_url = await self._discover_ws_url(session)
                    ws = await session.ws_connect(
                        ws_url,
                        timeout=aiohttp.ClientWSTimeout(ws_close=self._command_timeout_s),
                    )
                except (aiohttp.ClientError, TimeoutError, OSError, Unavailable, ParseError) as exc:
                    last_exc = exc
                    _LOGGER.debug(
                        "CDP connect attempt %d/%d failed (%s)",
                        attempt + 1,
                        attempts,
                        redact_text(str(exc), self._extra_secrets),
                    )
                    if attempt + 1 < attempts:
                        await self._sleep_fn(self._connect_retry_delay_s * (2**attempt))
                        continue
                    raise Unavailable(
                        f"Failed to connect to CDP at {self._host}:{self._port} "
                        f"after {attempts} attempts"
                    ) from exc

                self._ws = ws
                self._recv_task = asyncio.create_task(self._recv_loop(ws))
                return ws

            raise Unavailable(
                f"Failed to connect to CDP at {self._host}:{self._port}"
            ) from last_exc

    async def _recv_loop(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        try:
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        payload = json.loads(msg.data)
                    except ValueError:
                        continue
                    if isinstance(payload, Mapping):
                        await self._handle_cdp_message(payload)
                elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _LOGGER.debug("CDP receiver loop ended: %s", redact_text(str(exc), self._extra_secrets))
        finally:
            self._fail_pending(Unavailable("CDP WebSocket disconnected"))

    def _fail_pending(self, exc: Exception) -> None:
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(exc)
        self._pending.clear()

    async def _handle_cdp_message(self, payload: Mapping[str, Any]) -> None:
        cmd_id = payload.get("id")
        if isinstance(cmd_id, int):
            fut = self._pending.pop(cmd_id, None)
            if fut is not None and not fut.done():
                if "error" in payload and isinstance(payload["error"], Mapping):
                    err = payload["error"]
                    msg = str(err.get("message", "Unknown CDP error"))
                    fut.set_exception(Unavailable(f"CDP command failed: {msg}"))
                else:
                    result = payload.get("result")
                    fut.set_result(dict(result) if isinstance(result, Mapping) else {})
            return

        method = payload.get("method")
        session_id = payload.get("sessionId")
        params = payload.get("params")
        if not isinstance(method, str) or not isinstance(session_id, str):
            return
        ctx = self._session_to_context.get(session_id)
        if ctx is None:
            return
        params_map: Mapping[str, Any] = params if isinstance(params, Mapping) else {}

        if method == "Page.loadEventFired":
            ctx.load_event.set()
        elif method == "Page.domContentEventFired":
            ctx.dom_content_event.set()
        elif method == "Network.requestWillBeSent":
            req_id = str(params_map.get("requestId", ""))
            req_obj = params_map.get("request")
            if req_id and isinstance(req_obj, Mapping):
                raw_headers = req_obj.get("headers")
                headers_dict = (
                    {str(k): str(v) for k, v in raw_headers.items()}
                    if isinstance(raw_headers, Mapping)
                    else {}
                )
                ctx.requests[req_id] = _CapturedRequest(
                    request_id=req_id,
                    url=str(req_obj.get("url", "")),
                    method=str(req_obj.get("method", "GET")),
                    headers=headers_dict,
                    started_at=datetime.now(tz=UTC).isoformat(),
                    post_data=(
                        str(req_obj["postData"]) if req_obj.get("postData") is not None else None
                    ),
                )
        elif method == "Network.responseReceived":
            req_id = str(params_map.get("requestId", ""))
            resp_obj = params_map.get("response")
            if req_id and isinstance(resp_obj, Mapping):
                raw_headers = resp_obj.get("headers")
                headers_dict = (
                    {str(k): str(v) for k, v in raw_headers.items()}
                    if isinstance(raw_headers, Mapping)
                    else {}
                )
                captured = _CapturedResponse(
                    request_id=req_id,
                    url=str(resp_obj.get("url", "")),
                    status=int(resp_obj.get("status", 0)),
                    headers=headers_dict,
                    mime_type=str(resp_obj.get("mimeType", "")),
                )
                ctx.responses.append(captured)
                ctx.responses_by_id[req_id] = captured
                async with ctx.response_condition:
                    ctx.response_condition.notify_all()
        elif method == "Network.loadingFinished":
            req_id = str(params_map.get("requestId", ""))
            existing_resp = ctx.responses_by_id.get(req_id)
            if existing_resp is not None:
                existing_resp.loading_finished = True
                async with ctx.response_condition:
                    ctx.response_condition.notify_all()

    async def _send_cdp(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        ws = await self._ensure_connected()
        self._next_cmd_id += 1
        cmd_id = self._next_cmd_id
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[cmd_id] = fut

        message: dict[str, Any] = {"id": cmd_id, "method": method}
        if params is not None:
            message["params"] = dict(params)
        if session_id is not None:
            message["sessionId"] = session_id

        try:
            await ws.send_str(json.dumps(message))
            return await asyncio.wait_for(fut, timeout=self._command_timeout_s)
        except TimeoutError as exc:
            self._pending.pop(cmd_id, None)
            raise Unavailable(f"CDP command {method} timed out") from exc
        except Exception:
            self._pending.pop(cmd_id, None)
            raise

    def _require_context(self, context_id: str) -> _ContextState:
        ctx = self._contexts.get(context_id)
        if ctx is None:
            raise Unavailable(f"Unknown or closed browser context: {context_id!r}")
        return ctx

    async def new_context(self, merchant_id: str) -> str:
        """Create an isolated incognito browser context and attach to a fresh page target."""
        await self._acquire_limit(merchant_id)
        ctx_res = await self._send_cdp("Target.createBrowserContext", {"disposeOnDetach": True})
        browser_context_id = str(ctx_res.get("browserContextId", ""))
        if not browser_context_id:
            raise ParseError("CDP Target.createBrowserContext did not return browserContextId")

        target_res = await self._send_cdp(
            "Target.createTarget",
            {"url": "about:blank", "browserContextId": browser_context_id},
        )
        target_id = str(target_res.get("targetId", ""))
        if not target_id:
            raise ParseError("CDP Target.createTarget did not return targetId")

        attach_res = await self._send_cdp(
            "Target.attachToTarget",
            {"targetId": target_id, "flatten": True},
        )
        session_id = str(attach_res.get("sessionId", ""))
        if not session_id:
            raise ParseError("CDP Target.attachToTarget did not return sessionId")

        ctx = _ContextState(
            context_id=browser_context_id,
            merchant_id=merchant_id,
            target_id=target_id,
            session_id=session_id,
        )
        self._contexts[browser_context_id] = ctx
        self._session_to_context[session_id] = ctx

        await self._send_cdp("Page.enable", session_id=session_id)
        await self._send_cdp("Network.enable", session_id=session_id)
        await self._send_cdp("Runtime.enable", session_id=session_id)
        return browser_context_id

    async def goto(self, context_id: str, url: str, *, wait_until: str = "load") -> None:
        """Navigate the context's active page to url (enforcing INV-1 denylist & INV-4 limiter)."""
        ctx = self._require_context(context_id)
        assert_url_not_denylisted(url, merchant_id=ctx.merchant_id)
        await self._acquire_limit(ctx.merchant_id)

        ctx.load_event.clear()
        ctx.dom_content_event.clear()
        nav_res = await self._send_cdp("Page.navigate", {"url": url}, session_id=ctx.session_id)
        if nav_res.get("errorText"):
            raise Unavailable(
                f"Navigation failed: {nav_res['errorText']}",
                merchant_id=ctx.merchant_id,
            )

        if wait_until == "domcontentloaded":
            await asyncio.wait_for(ctx.dom_content_event.wait(), timeout=self._navigation_timeout_s)
        elif wait_until == "load":
            await asyncio.wait_for(ctx.load_event.wait(), timeout=self._navigation_timeout_s)

    async def _eval_js(self, ctx: _ContextState, expression: str) -> Any:  # noqa: ANN401
        res = await self._send_cdp(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": True,
            },
            session_id=ctx.session_id,
        )
        if "exceptionDetails" in res:
            safe_exc = redact_text(str(res["exceptionDetails"]), self._extra_secrets)
            raise ParseError(f"CDP Runtime.evaluate exception: {safe_exc}")
        result_obj = res.get("result")
        if isinstance(result_obj, Mapping):
            return result_obj.get("value")
        return None

    async def fill(self, context_id: str, selector: str, value: str) -> None:
        """Fill an input element matching selector via Runtime.evaluate."""
        ctx = self._require_context(context_id)
        await self._acquire_limit(ctx.merchant_id)
        expr = (
            "(function(sel, val) {"
            "const el = document.querySelector(sel);"
            "if (!el) return false;"
            "el.focus();"
            "el.value = val;"
            "el.dispatchEvent(new Event('input', {bubbles: true}));"
            "el.dispatchEvent(new Event('change', {bubbles: true}));"
            "return true;"
            f"}})({json.dumps(selector)}, {json.dumps(value)})"
        )
        found = await self._eval_js(ctx, expr)
        if not found:
            raise ParseError(
                f"Element not found for selector {selector!r}",
                merchant_id=ctx.merchant_id,
            )

    async def click(self, context_id: str, selector: str) -> None:
        """Click an element matching selector via Runtime.evaluate."""
        ctx = self._require_context(context_id)
        await self._acquire_limit(ctx.merchant_id)
        expr = (
            "(function(sel) {"
            "const el = document.querySelector(sel);"
            "if (!el) return false;"
            "el.scrollIntoView({block: 'center'});"
            "el.click();"
            "return true;"
            f"}})({json.dumps(selector)})"
        )
        found = await self._eval_js(ctx, expr)
        if not found:
            raise ParseError(
                f"Element not found for selector {selector!r}",
                merchant_id=ctx.merchant_id,
            )

    async def _ensure_response_body(self, ctx: _ContextState, captured: _CapturedResponse) -> str:
        if captured.body is not None:
            return captured.body
        try:
            body_res = await self._send_cdp(
                "Network.getResponseBody",
                {"requestId": captured.request_id},
                session_id=ctx.session_id,
            )
            raw_body = str(body_res.get("body", ""))
            is_b64 = bool(body_res.get("base64Encoded", False))
            captured.base64_encoded = is_b64
            if is_b64 and raw_body:
                captured.body = base64.b64decode(raw_body).decode("utf-8", errors="replace")
            else:
                captured.body = raw_body
        except Unavailable:
            captured.body = ""
        return captured.body

    async def wait_for_response(
        self,
        context_id: str,
        url_pattern: str,
        *,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """Wait for a network response matching url_pattern and return captured metadata/body."""
        ctx = self._require_context(context_id)
        compiled = re.compile(url_pattern)

        def _find_match() -> _CapturedResponse | None:
            for item in ctx.responses:
                if compiled.search(item.url):
                    return item
            return None

        async def _wait() -> _CapturedResponse:
            async with ctx.response_condition:
                while True:
                    matched = _find_match()
                    if matched is not None and matched.loading_finished:
                        return matched
                    if matched is not None and not ctx.responses_by_id:
                        return matched
                    await ctx.response_condition.wait()

        try:
            matched = await asyncio.wait_for(_wait(), timeout=timeout_s)
        except TimeoutError as exc:
            # If responseReceived arrived without loadingFinished, return best-effort if matched.
            matched_partial = _find_match()
            if matched_partial is None:
                raise Unavailable(
                    f"Timed out waiting for response matching {url_pattern!r}",
                    merchant_id=ctx.merchant_id,
                ) from exc
            matched = matched_partial

        body = await self._ensure_response_body(ctx, matched)
        return {
            "requestId": matched.request_id,
            "url": matched.url,
            "status": matched.status,
            "headers": dict(matched.headers),
            "mimeType": matched.mime_type,
            "body": body,
        }

    async def get_cookies(self, context_id: str) -> list[dict[str, Any]]:
        """Extract cookies from the isolated context via Network.getCookies."""
        ctx = self._require_context(context_id)
        res = await self._send_cdp("Network.getCookies", session_id=ctx.session_id)
        raw_cookies = res.get("cookies", [])
        if not isinstance(raw_cookies, list):
            return []
        return [dict(c) for c in raw_cookies if isinstance(c, Mapping)]

    async def set_cookies(self, context_id: str, cookies: list[dict[str, Any]]) -> None:
        """Inject cookies into the isolated context via Network.setCookies."""
        ctx = self._require_context(context_id)
        await self._send_cdp("Network.setCookies", {"cookies": cookies}, session_id=ctx.session_id)

    async def capture_har(self, context_id: str) -> dict[str, Any]:
        """Build HAR 1.2 entries for the context and scrub secrets/PII via tools.scrub."""
        ctx = self._require_context(context_id)
        entries: list[dict[str, Any]] = []
        for resp in ctx.responses:
            req = ctx.requests.get(resp.request_id)
            req_url = req.url if req is not None else resp.url
            parsed_url = urlparse(req_url)
            query_string = [
                {"name": k, "value": v}
                for k, v in parse_qsl(parsed_url.query, keep_blank_values=True)
            ]
            req_headers = (
                [{"name": k, "value": v} for k, v in req.headers.items()]
                if req is not None
                else []
            )
            resp_headers = [{"name": k, "value": v} for k, v in resp.headers.items()]
            body_text = await self._ensure_response_body(ctx, resp)

            started_at = (
                req.started_at if req is not None else datetime.now(tz=UTC).isoformat()
            )
            entry: dict[str, Any] = {
                "startedDateTime": started_at,
                "request": {
                    "method": req.method if req is not None else "GET",
                    "url": req_url,
                    "headers": req_headers,
                    "queryString": query_string,
                },
                "response": {
                    "status": resp.status,
                    "headers": resp_headers,
                    "content": {
                        "mimeType": resp.mime_type,
                        "text": body_text,
                    },
                },
            }
            if req is not None and req.post_data is not None:
                entry["request"]["postData"] = {"text": req.post_data}
            entries.append(entry)

        raw_har: dict[str, Any] = {
            "log": {
                "version": "1.2",
                "creator": {"name": "grocery_hub.RawCdpBackend", "version": "0.1.0"},
                "entries": entries,
            }
        }
        return _scrub_har_payload(raw_har, self._extra_secrets)

    async def close_context(self, context_id: str) -> None:
        """Close target and dispose the isolated BrowserContext (never calls Browser.close)."""
        ctx = self._contexts.pop(context_id, None)
        if ctx is None:
            return
        self._session_to_context.pop(ctx.session_id, None)
        with contextlib.suppress(Unavailable, aiohttp.ClientError, TimeoutError):
            await self._send_cdp("Target.closeTarget", {"targetId": ctx.target_id})
        with contextlib.suppress(Unavailable, aiohttp.ClientError, TimeoutError):
            await self._send_cdp("Target.disposeBrowserContext", {"browserContextId": context_id})

    async def close(self) -> None:
        """Dispose all owned contexts and disconnect cleanly (NEVER calls Browser.close)."""
        for ctx_id in list(self._contexts):
            await self.close_context(ctx_id)

        if self._recv_task is not None:
            self._recv_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._recv_task
            self._recv_task = None

        if self._ws is not None and not self._ws.closed:
            await self._ws.close()
        self._ws = None

        if self._owned_session is not None and not self._owned_session.closed:
            await self._owned_session.close()
        self._owned_session = None

    async def __aenter__(self) -> RawCdpBackend:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()
