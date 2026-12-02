"""Managed per-(merchant, session) HTTP client enforcing INV-1, INV-3, INV-4 (§10, §16)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from http.cookies import SimpleCookie
from typing import TYPE_CHECKING, Any, Final

import aiohttp
from multidict import CIMultiDict
from yarl import URL

from .adapters.base import HttpResponse, HttpSessionFactory, RateLimitedHttpClient
from .errors import AuthError, RateLimited, Unavailable
from .invariants import (
    DEFAULT_DENYLIST_PATTERNS,
    assert_url_not_denylisted,
    load_denylist_file,
)
from .secrets import REDACTED_PLACEHOLDER, RedactedSecret, RedactingLogFilter, redact_text

if TYPE_CHECKING:
    from pathlib import Path

    from .ratelimit import RateLimiter
    from .store import GroceryStore

DEFAULT_DESKTOP_USER_AGENT: Final[str] = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_SENSITIVE_HEADER_NAMES: Final[frozenset[str]] = frozenset(
    {
        "authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
        "x-vtex-api-appkey",
        "x-vtex-api-apptoken",
        "proxy-authorization",
    }
)

_SAFE_FILENAME_RE: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9._-]+")

_LOGGER = logging.getLogger(__name__)
if not any(isinstance(f, RedactingLogFilter) for f in _LOGGER.filters):
    _LOGGER.addFilter(RedactingLogFilter())


@dataclass(frozen=True, slots=True)
class MerchantHttpConfig:
    """Per-merchant static HTTP defaults and INV-1 denylist additions."""

    user_agent: str = DEFAULT_DESKTOP_USER_AGENT
    base_url: str | None = None
    denylist_patterns: tuple[str, ...] = ()
    denylist_path: Path | None = None
    default_headers: Mapping[str, str] = field(default_factory=dict)
    timeout_s: float = 30.0
    persist_cookies: bool = True

    def __post_init__(self) -> None:
        if not self.user_agent.strip():
            raise ValueError("MerchantHttpConfig.user_agent must be non-empty")
        if self.timeout_s <= 0:
            raise ValueError("MerchantHttpConfig.timeout_s must be > 0")


@dataclass(frozen=True, slots=True)
class TransportRequest:
    """Normalized outbound HTTP request passed to an injectable test transport."""

    method: str
    url: str
    headers: dict[str, str]
    cookies: dict[str, str]
    params: Mapping[str, Any] | None = None
    json: Any = None
    data: Any = None
    timeout: float | None = None


type HttpTransport = Callable[[TransportRequest], Awaitable[HttpResponse]]


@dataclass(slots=True)
class SimpleHttpResponse:
    """Lightweight HttpResponse implementation for injectable transports and tests."""

    status: int
    headers: Mapping[str, str] = field(default_factory=dict)
    url: str = ""
    body: bytes = b""
    text_body: str | None = None
    json_body: Any = None

    async def text(self) -> str:
        """Return response body decoded as UTF-8 text."""
        if self.text_body is not None:
            return self.text_body
        return self.body.decode("utf-8", errors="replace")

    async def json(self) -> Any:  # noqa: ANN401
        """Decode response body as JSON."""
        if self.json_body is not None:
            return self.json_body
        return json.loads(await self.text())

    async def read(self) -> bytes:
        """Return raw response bytes."""
        if self.body:
            return self.body
        if self.text_body is not None:
            return self.text_body.encode("utf-8")
        if self.json_body is not None:
            return json.dumps(self.json_body).encode("utf-8")
        return b""


class _AiohttpHttpResponse:
    """Eagerly-buffered wrapper around aiohttp.ClientResponse matching HttpResponse."""

    def __init__(
        self,
        *,
        status: int,
        headers: Mapping[str, str],
        url: str,
        body: bytes,
    ) -> None:
        self._status = status
        self._headers = headers
        self._url = url
        self._body = body

    @property
    def status(self) -> int:
        return self._status

    @property
    def headers(self) -> Mapping[str, str]:
        return self._headers

    @property
    def url(self) -> str:
        return self._url

    async def text(self) -> str:
        return self._body.decode("utf-8", errors="replace")

    async def json(self) -> Any:  # noqa: ANN401
        return json.loads(self._body.decode("utf-8"))

    async def read(self) -> bytes:
        return self._body


def _redact_headers(
    headers: Mapping[str, str],
    extra_secrets: Iterable[str | RedactedSecret] = (),
) -> dict[str, str]:
    """Return a log-safe copy of HTTP headers with all secret values scrubbed."""
    safe: dict[str, str] = {}
    for key, val in headers.items():
        if key.lower() in _SENSITIVE_HEADER_NAMES:
            safe[key] = REDACTED_PLACEHOLDER
        else:
            safe[key] = redact_text(str(val), extra_secrets=extra_secrets)
    return safe


def _get_header_ci(headers: Mapping[str, str], name: str) -> str | None:
    """Case-insensitive header lookup across dict or CIMultiDict."""
    target = name.lower()
    for key, val in headers.items():
        if key.lower() == target:
            return val
    return None


def _is_cloudflare_challenge(status: int, headers: Mapping[str, str]) -> bool:
    """Return True when response is a Cloudflare 403 challenge (cf-mitigated: challenge)."""
    if status != 403:
        return False
    cf_mitigated = _get_header_ci(headers, "cf-mitigated")
    return cf_mitigated is not None and "challenge" in cf_mitigated.lower()


def _build_effective_url(url: str, params: Mapping[str, Any] | None) -> str:
    """Resolve query parameters into URL so INV-1 denylist sees full effective URL."""
    if not params:
        return url
    parsed = URL(url)
    string_params = {str(k): str(v) for k, v in params.items() if v is not None}
    return str(parsed.update_query(string_params))


def _sanitize_filename(value: str) -> str:
    cleaned = _SAFE_FILENAME_RE.sub("_", value).strip("._")
    return cleaned or "session"


def _write_json_0600(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write JSON payload to path with strict 0600 permissions (INV-3, §16)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".tmp")
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw.encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, path)
    os.chmod(path, 0o600)


class ManagedHttpSession(RateLimitedHttpClient):
    """Per-(merchant, session) HTTP client enforcing INV-1, INV-3, INV-4, and static UA."""

    def __init__(
        self,
        *,
        merchant_id: str,
        session_key: str,
        rate_limiter: RateLimiter,
        config: MerchantHttpConfig,
        denylist_patterns: tuple[str, ...],
        cookie_file: Path | None = None,
        transport: HttpTransport | None = None,
        connector: aiohttp.BaseConnector | None = None,
        store: GroceryStore | None = None,
        logger: logging.Logger | None = None,
        extra_secrets: Iterable[str | RedactedSecret] = (),
    ) -> None:
        self.merchant_id = merchant_id
        self.session_key = session_key
        self._rate_limiter = rate_limiter
        self._config = config
        self._denylist_patterns = denylist_patterns
        self._cookie_file = cookie_file if config.persist_cookies else None
        self._transport = transport
        self._connector = connector
        self._store = store
        self._logger = logger or _LOGGER
        self._extra_secrets = tuple(extra_secrets)

        self._cookie_jar: aiohttp.CookieJar | None = None
        self._client_session: aiohttp.ClientSession | None = None
        self._pending_cookies: dict[str, str] = {}
        self._closed = False
        self._cookies_loaded: bool = self._cookie_file is None

        # Files are only rewritten when the snapshot actually changes; this avoids
        # a blocking write on every single HTTP response.
        self._last_saved_cookies: dict[str, str] = {}

    def _load_persisted_cookies(self) -> None:
        if self._cookies_loaded:
            return
        self._cookies_loaded = True
        if self._cookie_file is None or not self._cookie_file.exists():
            return
        try:
            raw = self._cookie_file.read_text(encoding="utf-8")
            parsed = json.loads(raw)
        except (OSError, json.JSONDecodeError):
            return
        cookies = parsed.get("cookies") if isinstance(parsed, Mapping) else None
        loaded: dict[str, str] = {}
        if isinstance(cookies, Mapping):
            for k, v in cookies.items():
                if isinstance(k, str) and isinstance(v, str):
                    loaded[k] = v
        if loaded:
            merged = dict(loaded)
            merged.update(self._pending_cookies)
            self._pending_cookies = merged
            self._last_saved_cookies = dict(loaded)
            if self._cookie_jar is not None:
                target_url = URL(self._config.base_url) if self._config.base_url else URL()
                self._cookie_jar.update_cookies(merged, target_url)

    async def _ensure_cookies_loaded(self) -> None:
        """Load persisted cookies off the event loop once before first async use."""
        if self._cookies_loaded:
            return
        await asyncio.to_thread(self._load_persisted_cookies)

    def _save_persisted_cookies(self) -> None:
        if self._cookie_file is None:
            return
        snapshot = self.get_cookies()
        if snapshot == self._last_saved_cookies:
            return
        _write_json_0600(
            self._cookie_file,
            {
                "merchant_id": self.merchant_id,
                "session_key": self.session_key,
                "cookies": snapshot,
            },
        )
        self._last_saved_cookies = snapshot

    def _ensure_session(self) -> aiohttp.CookieJar:
        if self._closed:
            raise Unavailable(
                f"HTTP session for {self.merchant_id!r} ({self.session_key!r}) is closed",
                merchant_id=self.merchant_id,
            )
        if self._cookie_jar is None:
            self._cookie_jar = aiohttp.CookieJar(unsafe=True)
            if self._pending_cookies:
                target_url = (
                    URL(self._config.base_url) if self._config.base_url else URL()
                )
                self._cookie_jar.update_cookies(self._pending_cookies, target_url)
        if self._transport is None and self._client_session is None:
            timeout = aiohttp.ClientTimeout(total=self._config.timeout_s)
            self._client_session = aiohttp.ClientSession(
                cookie_jar=self._cookie_jar,
                connector=self._connector,
                connector_owner=self._connector is None,
                timeout=timeout,
                headers={"User-Agent": self._config.user_agent},
            )
        return self._cookie_jar

    def get_cookies(self) -> dict[str, str]:
        """Return a copy of session cookies without logging or sharing jar state."""
        if not self._cookies_loaded:
            self._load_persisted_cookies()
        if self._cookie_jar is None:
            return dict(self._pending_cookies)
        merged = dict(self._pending_cookies)
        for cookie in self._cookie_jar:
            merged[cookie.key] = cookie.value
        return merged

    def set_cookies(self, cookies: Mapping[str, str]) -> None:
        """Load session cookies into this client's isolated cookie jar."""
        if not self._cookies_loaded:
            self._load_persisted_cookies()
        clean = {str(k): str(v) for k, v in cookies.items()}
        self._pending_cookies.update(clean)
        if self._cookie_jar is not None:
            target_url = URL(self._config.base_url) if self._config.base_url else URL()
            self._cookie_jar.update_cookies(clean, target_url)
        self._save_persisted_cookies()

    def _build_headers(self, caller_headers: Mapping[str, Any] | None) -> dict[str, str]:
        headers: dict[str, str] = {
            str(k): str(v) for k, v in self._config.default_headers.items()
        }
        if caller_headers is not None:
            for k, v in caller_headers.items():
                key_str = str(k)
                # §10: Enforce static realistic desktop UA per merchant; reject rotation.
                if key_str.lower() == "user-agent":
                    continue
                headers[key_str] = str(v)
        headers["User-Agent"] = self._config.user_agent
        return headers

    def _update_jar_from_response_headers(
        self,
        headers: Mapping[str, str],
        response_url: str,
    ) -> bool:
        jar = self._cookie_jar
        if jar is None:
            return False

        raw_set_cookies: list[str] = []
        if isinstance(headers, CIMultiDict):
            raw_set_cookies.extend(str(v) for v in headers.getall("Set-Cookie", []))
        else:
            getall_fn = getattr(headers, "getall", None)
            if callable(getall_fn):
                raw_set_cookies.extend(str(v) for v in getall_fn("Set-Cookie", []))
            else:
                for k, v in headers.items():
                    if k.lower() == "set-cookie":
                        raw_set_cookies.append(str(v))

        if not raw_set_cookies:
            return False

        parsed = SimpleCookie()
        for raw_sc in raw_set_cookies:
            parsed.load(raw_sc)
        if not parsed:
            return False

        jar.update_cookies(parsed, URL(response_url))
        for cookie in jar:
            self._pending_cookies[cookie.key] = cookie.value
        return True

    def _log_http_event(
        self,
        level: int,
        message: str,
        *,
        method: str,
        url: str,
        headers: Mapping[str, str],
        status: int | None = None,
    ) -> None:
        safe_url = redact_text(url, extra_secrets=self._extra_secrets)
        safe_headers = _redact_headers(headers, extra_secrets=self._extra_secrets)
        safe_msg = redact_text(message, extra_secrets=self._extra_secrets)
        self._logger.log(
            level,
            "%s merchant=%s session=%s method=%s url=%s status=%s headers=%s",
            safe_msg,
            self.merchant_id,
            self.session_key,
            method,
            safe_url,
            status,
            safe_headers,
        )

    async def request(self, method: str, url: str, **kwargs: object) -> HttpResponse:
        """Execute a rate-limited, denylist-checked, redacted-logged HTTP request."""
        method_upper = method.upper().strip()
        raw_params = kwargs.get("params")
        params: Mapping[str, Any] | None = (
            raw_params if isinstance(raw_params, Mapping) else None
        )
        effective_url = _build_effective_url(url, params)

        # (a) INV-1: Denylist check BEFORE acquiring limiter or sending any request.
        assert_url_not_denylisted(
            url,
            self._denylist_patterns,
            merchant_id=self.merchant_id,
        )
        if effective_url != url:
            assert_url_not_denylisted(
                effective_url,
                self._denylist_patterns,
                merchant_id=self.merchant_id,
            )

        raw_headers = kwargs.get("headers")
        caller_headers = raw_headers if isinstance(raw_headers, Mapping) else None
        headers = self._build_headers(caller_headers)

        await self._ensure_cookies_loaded()
        jar = self._ensure_session()
        json_body = kwargs.get("json")
        data_body = kwargs.get("data")
        raw_timeout = kwargs.get("timeout")
        timeout_val = (
            float(raw_timeout)
            if isinstance(raw_timeout, int | float) and not isinstance(raw_timeout, bool)
            else None
        )

        # (b) INV-4: Central RateLimiter acquisition (non-bypassable).
        async with self._rate_limiter.acquire(self.merchant_id):
            self._log_http_event(
                logging.DEBUG,
                "Outbound HTTP request",
                method=method_upper,
                url=effective_url,
                headers=headers,
            )

            try:
                if self._transport is not None:
                    filtered_cookies = jar.filter_cookies(URL(effective_url))
                    cookie_dict = {k: v.value for k, v in filtered_cookies.items()}
                    transport_req = TransportRequest(
                        method=method_upper,
                        url=effective_url,
                        headers=headers,
                        cookies=cookie_dict,
                        params=params,
                        json=json_body,
                        data=data_body,
                        timeout=timeout_val,
                    )
                    response = await self._transport(transport_req)
                    if self._update_jar_from_response_headers(
                        response.headers,
                        response.url or effective_url,
                    ):
                        await asyncio.to_thread(self._save_persisted_cookies)
                else:
                    session = self._client_session
                    assert session is not None
                    req_kwargs: dict[str, Any] = {
                        "headers": headers,
                    }
                    if params is not None:
                        req_kwargs["params"] = {
                            str(k): str(v) for k, v in params.items() if v is not None
                        }
                    if json_body is not None:
                        req_kwargs["json"] = json_body
                    if data_body is not None:
                        req_kwargs["data"] = data_body
                    if timeout_val is not None:
                        req_kwargs["timeout"] = aiohttp.ClientTimeout(total=timeout_val)

                    async with session.request(method_upper, url, **req_kwargs) as resp:
                        resp_headers = CIMultiDict(
                            (k, v) for k, v in resp.headers.items()
                        )
                        try:
                            body = await resp.read()
                        except aiohttp.ClientPayloadError as exc:
                            if _is_cloudflare_challenge(resp.status, resp_headers):
                                body = b""
                            else:
                                self._log_http_event(
                                    logging.WARNING,
                                    f"HTTP payload failure: {type(exc).__name__}: {exc}",
                                    method=method_upper,
                                    url=str(resp.url) or effective_url,
                                    headers=resp_headers,
                                    status=resp.status,
                                )
                                raise
                        response = _AiohttpHttpResponse(
                            status=resp.status,
                            headers=resp_headers,
                            url=str(resp.url),
                            body=body,
                        )
                    for cookie in jar:
                        self._pending_cookies[cookie.key] = cookie.value
                    await asyncio.to_thread(self._save_persisted_cookies)
            except (AuthError, RateLimited):
                raise
            except (aiohttp.ClientError, TimeoutError, OSError) as exc:
                await self._rate_limiter.record_failure(
                    self.merchant_id,
                    reason=type(exc).__name__,
                )
                self._log_http_event(
                    logging.WARNING,
                    f"HTTP transport failure: {type(exc).__name__}: {exc}",
                    method=method_upper,
                    url=effective_url,
                    headers=headers,
                )
                raise Unavailable(
                    f"HTTP transport error for {self.merchant_id!r}: {type(exc).__name__}",
                    merchant_id=self.merchant_id,
                ) from exc

            if self._store is not None:
                await self._store.async_record_audit(
                    "http_client",
                    "http_request",
                    f"merchant={self.merchant_id} method={method_upper} "
                    f"url={effective_url} status={response.status}",
                )

            self._log_http_event(
                logging.DEBUG,
                "HTTP response received",
                method=method_upper,
                url=response.url or effective_url,
                headers=response.headers,
                status=response.status,
            )

            # Cloudflare 403 challenge -> immediate circuit breaker trip (§10, §19)
            if _is_cloudflare_challenge(response.status, response.headers):
                await self._rate_limiter.trip_circuit_breaker(
                    self.merchant_id,
                    reason="cloudflare_challenge",
                )
                raise AuthError(
                    f"Cloudflare challenge (403) detected for {self.merchant_id!r}",
                    merchant_id=self.merchant_id,
                    needs_owner_action=True,
                    challenge_type="waf",
                )

            # 429 / 503 -> exponential backoff honoring Retry-After (§10)
            if response.status in (429, 503):
                retry_after = _get_header_ci(response.headers, "Retry-After")
                delay = await self._rate_limiter.record_throttle(
                    self.merchant_id,
                    retry_after=retry_after,
                    reason=f"http_{response.status}",
                )
                raise RateLimited(
                    f"HTTP {response.status} from {self.merchant_id!r}",
                    merchant_id=self.merchant_id,
                    retry_after_seconds=delay,
                )

            if response.status >= 500:
                await self._rate_limiter.record_failure(
                    self.merchant_id,
                    reason=f"http_{response.status}",
                )
                return response

            await self._rate_limiter.record_success(self.merchant_id)
            return response

    async def get(self, url: str, **kwargs: object) -> HttpResponse:
        """Perform a rate-limited GET request."""
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str, **kwargs: object) -> HttpResponse:
        """Perform a rate-limited POST request."""
        return await self.request("POST", url, **kwargs)

    async def close(self) -> None:
        """Persist cookies and close underlying aiohttp.ClientSession."""
        self._save_persisted_cookies()
        if self._client_session is not None and not self._client_session.closed:
            await self._client_session.close()
        self._client_session = None
        self._closed = True


class ManagedHttpSessionFactory(HttpSessionFactory):
    """Central HttpSessionFactory enforcing INV-1, INV-3, INV-4 across all merchants."""

    def __init__(
        self,
        rate_limiter: RateLimiter,
        *,
        default_config: MerchantHttpConfig | None = None,
        merchant_configs: Mapping[str, MerchantHttpConfig] | None = None,
        research_dir: Path | None = None,
        sessions_dir: Path | None = None,
        transport: HttpTransport | None = None,
        connector: aiohttp.BaseConnector | None = None,
        store: GroceryStore | None = None,
        logger: logging.Logger | None = None,
        extra_secrets: Iterable[str | RedactedSecret] = (),
    ) -> None:
        self._rate_limiter = rate_limiter
        self._default_config = default_config or MerchantHttpConfig()
        self._merchant_configs: dict[str, MerchantHttpConfig] = (
            dict(merchant_configs) if merchant_configs else {}
        )
        self._research_dir = research_dir
        self._sessions_dir = sessions_dir
        self._transport = transport
        self._connector = connector
        self._store = store
        self._logger = logger
        self._extra_secrets = tuple(extra_secrets)
        self._sessions: dict[tuple[str, str], ManagedHttpSession] = {}

    def register_merchant(self, merchant_id: str, config: MerchantHttpConfig) -> None:
        """Configure static User-Agent, denylist, and defaults for merchant_id."""
        self._merchant_configs[merchant_id] = config

    def _resolve_denylist_patterns(
        self,
        merchant_id: str,
        cfg: MerchantHttpConfig,
    ) -> tuple[str, ...]:
        patterns: list[str] = list(DEFAULT_DENYLIST_PATTERNS)
        patterns.extend(cfg.denylist_patterns)
        if cfg.denylist_path is not None and cfg.denylist_path.exists():
            patterns.extend(load_denylist_file(cfg.denylist_path))
        if self._research_dir is not None:
            candidate = self._research_dir / merchant_id / "denylist.txt"
            if candidate.exists() and candidate != cfg.denylist_path:
                patterns.extend(load_denylist_file(candidate))
        # Deduplicate while preserving order
        return tuple(dict.fromkeys(patterns))

    def _cookie_file_for(self, merchant_id: str, session_key: str) -> Path | None:
        if self._sessions_dir is None:
            return None
        safe_merchant = _sanitize_filename(merchant_id)
        if session_key == "default":
            return self._sessions_dir / f"{safe_merchant}.json"
        safe_session = _sanitize_filename(session_key)
        return self._sessions_dir / f"{safe_merchant}__{safe_session}.json"

    def for_merchant(
        self,
        merchant_id: str,
        *,
        session_key: str = "default",
    ) -> ManagedHttpSession:
        """Return the isolated ManagedHttpSession for (merchant_id, session_key)."""
        if not merchant_id:
            raise ValueError("merchant_id must be non-empty")
        if not session_key:
            raise ValueError("session_key must be non-empty")

        key = (merchant_id, session_key)
        existing = self._sessions.get(key)
        if existing is not None:
            return existing

        cfg = self._merchant_configs.get(merchant_id, self._default_config)
        denylist_patterns = self._resolve_denylist_patterns(merchant_id, cfg)
        cookie_file = self._cookie_file_for(merchant_id, session_key)

        session = ManagedHttpSession(
            merchant_id=merchant_id,
            session_key=session_key,
            rate_limiter=self._rate_limiter,
            config=cfg,
            denylist_patterns=denylist_patterns,
            cookie_file=cookie_file,
            transport=self._transport,
            connector=self._connector,
            store=self._store,
            logger=self._logger,
            extra_secrets=self._extra_secrets,
        )
        self._sessions[key] = session
        return session

    async def close_merchant(self, merchant_id: str) -> None:
        """Close all managed HTTP sessions for merchant_id."""
        keys = [k for k in self._sessions if k[0] == merchant_id]
        for key in keys:
            session = self._sessions.pop(key)
            await session.close()

    async def close_all(self) -> None:
        """Close all managed HTTP sessions."""
        keys = list(self._sessions)
        for key in keys:
            session = self._sessions.pop(key)
            await session.close()


async def post_json_oneshot(
    url: str,
    *,
    headers: Mapping[str, str],
    json_body: Mapping[str, Any],
    timeout_s: float,
) -> tuple[int, Mapping[str, Any]]:
    """POST JSON to an owner-run service and return (status, decoded body).

    Used only for the LAN n8n access-key handoff (ADR-005), which is not merchant
    traffic and therefore stays outside the merchant limiter. Every merchant request
    still goes through ``ManagedHttpSessionFactory`` (INV-4).
    """
    if not url.startswith(("http://", "https://")):
        raise ValueError("post_json_oneshot requires an http(s) URL")
    timeout = aiohttp.ClientTimeout(total=timeout_s)
    async with (
        aiohttp.ClientSession(timeout=timeout) as session,
        session.post(url, json=dict(json_body), headers=dict(headers)) as response,
    ):
        raw = await response.text()
        try:
            decoded: Any = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            decoded = {}
        return response.status, decoded if isinstance(decoded, Mapping) else {}
