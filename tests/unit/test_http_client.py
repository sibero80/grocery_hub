"""Unit tests for core/http_client.py (WP5 DoD: INV-1, INV-3, INV-4, cookie isolation)."""

from __future__ import annotations

import logging
import stat
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from custom_components.grocery_hub.core.adapters.base import HttpSessionFactory
from custom_components.grocery_hub.core.errors import (
    AuthError,
    OrderPlacementDisabledError,
    RateLimited,
    Unavailable,
)
from custom_components.grocery_hub.core.http_client import (
    DEFAULT_DESKTOP_USER_AGENT,
    ManagedHttpSessionFactory,
    MerchantHttpConfig,
    SimpleHttpResponse,
    TransportRequest,
)
from custom_components.grocery_hub.core.ratelimit import MerchantRateConfig, RateLimiter
from custom_components.grocery_hub.core.store import GroceryStore
from multidict import CIMultiDict

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


class _FakeClock:
    def __init__(self) -> None:
        self.mono = 0.0
        self.wall = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    def now_mono(self) -> float:
        return self.mono

    def now_wall(self) -> datetime:
        return self.wall

    async def sleep(self, seconds: float) -> None:
        self.mono += seconds
        from datetime import timedelta

        self.wall += timedelta(seconds=seconds)


async def test_denylist_blocks_before_limiter_and_transport(tmp_path: Path) -> None:
    clock = _FakeClock()
    limiter = RateLimiter(
        default_config=MerchantRateConfig(min_interval_s=4.0, jitter_ratio=0.0),
        now_monotonic=clock.now_mono,
        now_wall=clock.now_wall,
        sleep=clock.sleep,
    )

    research_dir = tmp_path / "research"
    exito_dir = research_dir / "exito"
    exito_dir.mkdir(parents=True)
    (exito_dir / "denylist.txt").write_text(
        "# merchant-specific payment pattern\n/custom-pay-step\n",
        encoding="utf-8",
    )

    seen_urls: list[str] = []

    async def transport(req: TransportRequest) -> SimpleHttpResponse:
        seen_urls.append(req.url)
        return SimpleHttpResponse(status=200, url=req.url, json_body={"ok": True})

    factory = ManagedHttpSessionFactory(
        limiter,
        research_dir=research_dir,
        transport=transport,
    )
    assert isinstance(factory, HttpSessionFactory)

    client = factory.for_merchant("exito")

    # Baseline INV-1 denylist pattern blocked
    with pytest.raises(OrderPlacementDisabledError):
        await client.post("https://www.exito.com/api/checkout/pub/orderForm/123/transaction")

    # Merchant denylist.txt pattern blocked
    with pytest.raises(OrderPlacementDisabledError):
        await client.get("https://www.exito.com/custom-pay-step?step=1")

    # Query-parameter smuggling of denylisted pattern blocked
    with pytest.raises(OrderPlacementDisabledError):
        await client.get("https://www.exito.com/api/action", params={"placeOrder": "1"})
    with pytest.raises(OrderPlacementDisabledError):
        await client.get(
            "https://www.exito.com/api/action",
            params={"redirect": "https://checkout.placetopay.com/pay"},
        )

    # Transport and RateLimiter were NEVER touched
    assert seen_urls == []
    assert limiter.get_merchant_budget_status("exito").daily_count == 0

    # Allowed simulation endpoint proceeds through limiter and transport
    resp = await client.post("https://www.exito.com/api/checkout/pub/orderForms/simulation")
    assert resp.status == 200
    assert len(seen_urls) == 1
    assert limiter.get_merchant_budget_status("exito").daily_count == 1
    await factory.close_all()


async def test_all_requests_pass_through_central_rate_limiter() -> None:
    clock = _FakeClock()
    limiter = RateLimiter(
        default_config=MerchantRateConfig(min_interval_s=4.0, jitter_ratio=0.0, daily_cap=3),
        now_monotonic=clock.now_mono,
        now_wall=clock.now_wall,
        sleep=clock.sleep,
    )

    call_times: list[float] = []

    async def transport(req: TransportRequest) -> SimpleHttpResponse:
        call_times.append(clock.now_mono())
        return SimpleHttpResponse(status=200, url=req.url)

    factory = ManagedHttpSessionFactory(limiter, transport=transport)
    client = factory.for_merchant("euro")

    for i in range(3):
        await client.get(f"https://www.eurosupermercados.com.co/api/search?q={i}")

    assert call_times == [0.0, 4.0, 8.0]

    # 4th request exceeds daily cap -> blocked by central RateLimiter
    with pytest.raises(RateLimited):
        await client.get("https://www.eurosupermercados.com.co/api/search?q=3")
    assert len(call_times) == 3
    await factory.close_all()


async def test_isolated_cookie_jars_and_0600_persistence(tmp_path: Path) -> None:
    clock = _FakeClock()
    limiter = RateLimiter(
        default_config=MerchantRateConfig(min_interval_s=0.0),
        now_monotonic=clock.now_mono,
        now_wall=clock.now_wall,
        sleep=clock.sleep,
    )
    sessions_dir = tmp_path / "sessions"

    observed_cookies: list[tuple[str, dict[str, str]]] = []

    async def transport(req: TransportRequest) -> SimpleHttpResponse:
        observed_cookies.append((req.url, dict(req.cookies)))
        headers: CIMultiDict[str] = CIMultiDict()
        if "set=exito_a" in req.url:
            headers.add("Set-Cookie", "checkout_sid=exito_a_secret; Path=/")
        elif "set=exito_b" in req.url:
            headers.add("Set-Cookie", "checkout_sid=exito_b_secret; Path=/")
        return SimpleHttpResponse(status=200, headers=headers, url=req.url)

    factory = ManagedHttpSessionFactory(
        limiter,
        sessions_dir=sessions_dir,
        transport=transport,
        merchant_configs={
            "exito": MerchantHttpConfig(base_url="https://www.exito.com"),
            "d1": MerchantHttpConfig(base_url="https://domicilios.tiendasd1.com"),
        },
    )

    exito_default = factory.for_merchant("exito", session_key="default")
    exito_alt = factory.for_merchant("exito", session_key="alt")
    d1_default = factory.for_merchant("d1", session_key="default")

    await exito_default.get("https://www.exito.com/api/init?set=exito_a")
    await exito_alt.get("https://www.exito.com/api/init?set=exito_b")
    await d1_default.get("https://domicilios.tiendasd1.com/api/init")

    assert exito_default.get_cookies() == {"checkout_sid": "exito_a_secret"}
    assert exito_alt.get_cookies() == {"checkout_sid": "exito_b_secret"}
    assert d1_default.get_cookies() == {}

    await exito_default.get("https://www.exito.com/api/cart")
    await exito_alt.get("https://www.exito.com/api/cart")
    assert observed_cookies[-2][1] == {"checkout_sid": "exito_a_secret"}
    assert observed_cookies[-1][1] == {"checkout_sid": "exito_b_secret"}

    # Check 0600 file permissions and persistence across restart
    cookie_file = sessions_dir / "exito.json"
    assert cookie_file.exists()
    mode = stat.S_IMODE(cookie_file.stat().st_mode)
    assert mode == 0o600
    await factory.close_all()

    factory2 = ManagedHttpSessionFactory(
        limiter,
        sessions_dir=sessions_dir,
        transport=transport,
        merchant_configs={"exito": MerchantHttpConfig(base_url="https://www.exito.com")},
    )
    reloaded = factory2.for_merchant("exito", session_key="default")
    assert reloaded.get_cookies() == {"checkout_sid": "exito_a_secret"}
    await factory2.close_all()


async def test_cloudflare_403_trips_circuit_breaker_immediately() -> None:
    clock = _FakeClock()
    alerts: list[tuple[str, str]] = []

    limiter = RateLimiter(
        default_config=MerchantRateConfig(min_interval_s=0.0, circuit_failure_threshold=5),
        on_circuit_open=lambda mid, reason: alerts.append((mid, reason)),
        now_monotonic=clock.now_mono,
        now_wall=clock.now_wall,
        sleep=clock.sleep,
    )

    transport_calls = 0

    async def transport(req: TransportRequest) -> SimpleHttpResponse:
        nonlocal transport_calls
        transport_calls += 1
        return SimpleHttpResponse(
            status=403,
            headers={"Cf-Mitigated": "challenge", "Server": "cloudflare"},
            url=req.url,
            text_body="Just a moment...",
        )

    factory = ManagedHttpSessionFactory(limiter, transport=transport)
    client = factory.for_merchant("exito")

    with pytest.raises(AuthError) as exc_info:
        await client.get("https://www.exito.com/api/io/_v/api/intelligent-search/product_search/")
    assert exc_info.value.needs_owner_action is True
    assert exc_info.value.challenge_type == "waf"
    assert alerts == [("exito", "cloudflare_challenge")]
    assert limiter.get_merchant_budget_status("exito").circuit_state == "open"

    # Next request is blocked by open circuit breaker without hitting transport
    with pytest.raises(RateLimited):
        await client.get("https://www.exito.com/")
    assert transport_calls == 1
    await factory.close_all()


async def test_429_retry_after_and_static_ua_and_redacted_logging(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = _FakeClock()
    limiter = RateLimiter(
        default_config=MerchantRateConfig(min_interval_s=1.0, jitter_ratio=0.0),
        now_monotonic=clock.now_mono,
        now_wall=clock.now_wall,
        sleep=clock.sleep,
    )

    seen_uas: list[str] = []

    async def transport(req: TransportRequest) -> SimpleHttpResponse:
        seen_uas.append(req.headers["User-Agent"])
        if "throttle" in req.url:
            return SimpleHttpResponse(
                status=429,
                headers={
                    "Retry-After": "120",
                    "Set-Cookie": "VtexIdclientAutCookie_exito=TOPSECRET999",
                },
                url=req.url,
            )
        return SimpleHttpResponse(status=200, url=req.url, json_body={"items": []})

    test_logger = logging.getLogger("test.http_client.redaction")
    test_logger.setLevel(logging.DEBUG)

    with GroceryStore(":memory:") as store:
        factory = ManagedHttpSessionFactory(
            limiter,
            transport=transport,
            store=store,
            logger=test_logger,
            extra_secrets=["TOPSECRET999", "my_bearer_xyz"],
        )
        client = factory.for_merchant("exito")

        with caplog.at_level(logging.DEBUG, logger="test.http_client.redaction"):
            resp = await client.get(
                "https://www.exito.com/api/search?token=url_secret_abc",
                headers={
                    "Authorization": "Bearer my_bearer_xyz",
                    "Cookie": "VtexIdclientAutCookie_exito=cookie_secret_123",
                    "X-VTEX-API-AppKey": "vtex_key_secret",
                    "User-Agent": "EvilRotatingBot/1.0",
                },
            )
            assert resp.status == 200

            with pytest.raises(RateLimited) as exc_info:
                await client.get("https://www.exito.com/api/throttle")
            assert exc_info.value.retry_after_seconds == 120.0

        # Static realistic desktop UA enforced (caller override ignored)
        assert seen_uas == [DEFAULT_DESKTOP_USER_AGENT, DEFAULT_DESKTOP_USER_AGENT]

        # INV-3: None of the secrets or PII appear in logs or audit_log
        log_output = caplog.text
        for secret in (
            "my_bearer_xyz",
            "cookie_secret_123",
            "vtex_key_secret",
            "url_secret_abc",
            "TOPSECRET999",
        ):
            assert secret not in log_output

        audits = store.list_audit_log()
        assert len(audits) == 2
        assert "url_secret_abc" not in audits[0].detail_scrubbed
        await factory.close_all()


async def test_transport_error_records_failure_and_raises_unavailable() -> None:
    clock = _FakeClock()
    limiter = RateLimiter(
        default_config=MerchantRateConfig(min_interval_s=0.0),
        now_monotonic=clock.now_mono,
        now_wall=clock.now_wall,
        sleep=clock.sleep,
    )

    async def failing_transport(req: TransportRequest) -> SimpleHttpResponse:
        raise TimeoutError("timed out")

    factory = ManagedHttpSessionFactory(limiter, transport=failing_transport)
    client = factory.for_merchant("vaquita")

    with pytest.raises(Unavailable):
        await client.get("https://vaquitaexpress.com.co/graphql")

    assert limiter.get_merchant_budget_status("vaquita").consecutive_failures == 1
    await factory.close_all()


async def test_real_aiohttp_client_session_against_local_test_server() -> None:
    """Exercise the real aiohttp.ClientSession + CookieJar path against loopback TestServer."""

    async def handle_search(request: web.Request) -> web.Response:
        resp = web.json_response(
            {
                "ua": request.headers.get("User-Agent"),
                "cookie": request.cookies.get("session_id"),
            }
        )
        resp.set_cookie("session_id", "local_jar_value")
        return resp

    app = web.Application()
    app.router.add_get("/api/search", handle_search)

    clock = _FakeClock()
    limiter = RateLimiter(
        default_config=MerchantRateConfig(min_interval_s=0.0),
        now_monotonic=clock.now_mono,
        now_wall=clock.now_wall,
        sleep=clock.sleep,
    )

    async with TestServer(app) as server:
        base_url = str(server.make_url("/"))
        factory = ManagedHttpSessionFactory(
            limiter,
            merchant_configs={"mock_local": MerchantHttpConfig(base_url=base_url)},
        )
        client = factory.for_merchant("mock_local")
        r1 = await client.get(str(server.make_url("/api/search")))
        assert r1.status == 200
        d1 = await r1.json()
        assert d1["ua"] == DEFAULT_DESKTOP_USER_AGENT
        assert d1["cookie"] is None

        # Second request sends cookie captured in isolated aiohttp.CookieJar
        r2 = await client.get(str(server.make_url("/api/search")))
        d2 = await r2.json()
        assert d2["cookie"] == "local_jar_value"
        assert client.get_cookies()["session_id"] == "local_jar_value"
        await factory.close_all()


async def test_cloudflare_403_challenge_detected_even_on_payload_error() -> None:
    """403 + Cf-Mitigated: challenge must raise AuthError even if resp.read() fails."""
    calls = 0

    async def handle_challenge(request: web.Request) -> web.Response:
        nonlocal calls
        calls += 1
        return web.Response(
            status=403,
            headers={
                "Cf-Mitigated": "challenge",
                "Server": "cloudflare",
                "Content-Encoding": "br",
            },
            body=b"corrupt-brotli-stream",
        )

    app = web.Application()
    app.router.add_get("/api/search", handle_challenge)

    clock = _FakeClock()
    limiter = RateLimiter(
        default_config=MerchantRateConfig(min_interval_s=0.0),
        now_monotonic=clock.now_mono,
        now_wall=clock.now_wall,
        sleep=clock.sleep,
    )

    async with TestServer(app) as server:
        base_url = str(server.make_url("/"))
        factory = ManagedHttpSessionFactory(
            limiter,
            merchant_configs={"exito": MerchantHttpConfig(base_url=base_url)},
        )
        client = factory.for_merchant("exito")
        with pytest.raises(AuthError) as exc_info:
            await client.get(str(server.make_url("/api/search")))

        assert exc_info.value.challenge_type == "waf"
        assert calls == 1
        assert limiter.get_merchant_budget_status("exito").circuit_state == "open"
        await factory.close_all()



async def test_cookie_file_written_only_when_snapshot_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import custom_components.grocery_hub.core.http_client as http_mod

    writes: list[dict[str, str]] = []
    original = http_mod._write_json_0600

    def counting(path: Path, payload: dict[str, Any]) -> None:
        writes.append(dict(payload["cookies"]))
        original(path, payload)

    monkeypatch.setattr(http_mod, "_write_json_0600", counting)

    clock = _FakeClock()
    limiter = RateLimiter(
        default_config=MerchantRateConfig(min_interval_s=0.0),
        now_monotonic=clock.now_mono,
        now_wall=clock.now_wall,
        sleep=clock.sleep,
    )
    set_cookie = False

    async def transport(req: TransportRequest) -> SimpleHttpResponse:
        headers: CIMultiDict[str] = CIMultiDict()
        if set_cookie:
            headers.add("Set-Cookie", "sid=abc; Path=/")
        return SimpleHttpResponse(status=200, headers=headers, url=req.url)

    factory = ManagedHttpSessionFactory(
        limiter,
        sessions_dir=tmp_path / "sessions",
        transport=transport,
        merchant_configs={"exito": MerchantHttpConfig(base_url="https://www.exito.com")},
    )
    client = factory.for_merchant("exito")

    await client.get("https://www.exito.com/api/one")
    await client.get("https://www.exito.com/api/two")
    assert writes == []  # no empty cookie file is created

    set_cookie = True
    await client.get("https://www.exito.com/api/three")
    assert writes == [{"sid": "abc"}]

    await client.get("https://www.exito.com/api/four")
    assert writes == [{"sid": "abc"}]  # unchanged snapshot, no rewrite

    await factory.close_all()
    assert writes == [{"sid": "abc"}]


async def test_session_defers_cookie_file_read_until_first_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import custom_components.grocery_hub.core.http_client as http_mod

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True)
    cookie_path = sessions_dir / "exito.json"
    cookie_path.write_text('{"cookies": {"sid": "persisted"}}', encoding="utf-8")

    clock = _FakeClock()
    limiter = RateLimiter(
        default_config=MerchantRateConfig(min_interval_s=0.0),
        now_monotonic=clock.now_mono,
        now_wall=clock.now_wall,
        sleep=clock.sleep,
    )
    seen_cookies: list[dict[str, str]] = []

    async def transport(req: TransportRequest) -> SimpleHttpResponse:
        seen_cookies.append(dict(req.cookies))
        return SimpleHttpResponse(status=200, headers={}, url=req.url)

    load_calls = 0
    original_load = http_mod.ManagedHttpSession._load_persisted_cookies

    def spy_load(self: http_mod.ManagedHttpSession) -> None:
        nonlocal load_calls
        load_calls += 1
        original_load(self)

    monkeypatch.setattr(http_mod.ManagedHttpSession, "_load_persisted_cookies", spy_load)

    factory = ManagedHttpSessionFactory(
        limiter,
        sessions_dir=sessions_dir,
        transport=transport,
        merchant_configs={"exito": MerchantHttpConfig(base_url="https://www.exito.com")},
    )
    client = factory.for_merchant("exito")
    assert load_calls == 0

    await client.get("https://www.exito.com/api/one")
    assert load_calls == 1
    assert seen_cookies == [{"sid": "persisted"}]
    await factory.close_all()
