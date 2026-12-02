"""Replay tests for the live-verified exito.com VTEX account-host integration (WP2.1).

Fixtures under ``research/exito/samples`` were captured on 2026-12-02 from
``https://exitocol.vtexcommercestable.com.br`` (the VTEX account behind
www.exito.com) through the central rate-limited client. They contain public
postal codes / municipal coordinates only — no credentials or personal data.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

import pytest
from custom_components.grocery_hub.core import Address, QtySku
from custom_components.grocery_hub.core.adapters.exito import (
    EXITO_ACCOUNT_HOST,
    EXITO_DEFAULT_CONFIG,
    EXITO_PUBLIC_SITE,
    ExitoAdapter,
)
from custom_components.grocery_hub.core.errors import (
    OrderPlacementDisabledError,
    Unavailable,
)
from tests.replay.test_vtex_exito_replay import (
    FakeHttpResponse,
    FakeHttpSessionFactory,
    RecordedRequest,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

pytestmark = pytest.mark.replay

_SAMPLES = Path(__file__).resolve().parents[2] / "research" / "exito" / "samples"

# Public Bogotá address (INV-3: no personal data).
_BOGOTA = Address(
    postal_code="110111",
    country="COL",
    city="Bogotá",
    state="Cundinamarca",
    lat=4.7110,
    lon=-74.0721,
)


def _sample(name: str) -> Any:
    return json.loads((_SAMPLES / f"{name}.json").read_text(encoding="utf-8"))


class ExitoAccountHostReplay:
    """Routes adapter calls to the scrubbed live account-host fixtures."""

    def __init__(self) -> None:
        self.regions = _sample("regions_bogota")["response"]
        self.search_leche = _sample("p2_intelligent_search_leche")["response"]
        self.legacy_ean = _sample("p2_legacy_ean_alqueria")["response"]
        self.simulation = _sample("p3_p5_simulation_bogota_mixed")["response"]
        self.simulation_without_geo = _sample("p3_simulation_without_geo")["response"]
        self.order_form = _sample("p4_orderform_empty")["response"]
        self.auth_start = _sample("p1_auth_start")["response"]
        self.oms_401 = _sample("p1_oms_orders_401")["response"]

    def handle(
        self, req: RecordedRequest, cookies: Mapping[str, str]
    ) -> FakeHttpResponse:
        del cookies
        parsed = urlparse(req.url)
        if parsed.path == "/api/checkout/pub/regions":
            return FakeHttpResponse(200, self.regions)
        if parsed.path == "/api/io/_v/api/intelligent-search/product_search/":
            return FakeHttpResponse(200, self.search_leche)
        if parsed.path == "/api/catalog_system/pub/products/search":
            return FakeHttpResponse(200, self.legacy_ean)
        if parsed.path == "/api/checkout/pub/orderForms/simulation":
            body = req.json_body or {}
            if "geoCoordinates" not in body:
                return FakeHttpResponse(200, self.simulation_without_geo)
            return FakeHttpResponse(200, self.simulation)
        if parsed.path == "/api/checkout/pub/orderForm":
            return FakeHttpResponse(200, self.order_form)
        if parsed.path == "/api/vtexid/pub/authentication/start":
            return FakeHttpResponse(200, self.auth_start)
        if parsed.path == "/api/oms/user/orders":
            return FakeHttpResponse(401, self.oms_401)
        return FakeHttpResponse(404, {"error": f"unhandled {parsed.path}"})


def _adapter() -> tuple[ExitoAdapter, FakeHttpSessionFactory]:
    factory = FakeHttpSessionFactory(ExitoAccountHostReplay().handle)
    return ExitoAdapter(factory, default_address=_BOGOTA), factory


def test_default_config_targets_account_host_and_public_site() -> None:
    cfg = EXITO_DEFAULT_CONFIG
    assert cfg.base_url == EXITO_ACCOUNT_HOST == "https://exitocol.vtexcommercestable.com.br"
    assert cfg.public_base_url == EXITO_PUBLIC_SITE == "https://www.exito.com"
    assert cfg.region_mode == "geo_coordinates"
    assert cfg.region_in_simulation is True
    assert cfg.simulation_fee_mode == "sum"
    assert cfg.search_price_unit == "pesos"
    assert cfg.simulation_price_unit == "centavos"
    assert cfg.auth_cookie_prefix == "VtexIdclientAutCookie_exito"
    assert cfg.auth_scope == "exitocol"
    assert cfg.first_party_seller_pattern == r"[eé]xito"
    assert cfg.allow_third_party_sellers is False


async def test_search_routes_through_account_host_and_links_public_site() -> None:
    adapter, factory = _adapter()

    offers = await adapter.search("leche deslactosada 1l", limit=5)

    assert len(offers) == 5
    first = offers[0]
    assert first.sku == "224181"
    assert first.ean == "7702001027576"
    assert first.brand == "ALPINA"
    assert first.seller == "1"
    # Intelligent Search returns COP pesos; INV-8 normalizes to centavos.
    assert first.price == 3_280_000
    assert first.url is not None
    assert first.url.startswith(f"{EXITO_PUBLIC_SITE}/")

    reqs = factory.for_merchant("exito").requests
    assert reqs[0].url.startswith(f"{EXITO_ACCOUNT_HOST}/api/checkout/pub/regions")
    search_req = reqs[1]
    assert search_req.url.startswith(f"{EXITO_ACCOUNT_HOST}/api/io/")
    query = parse_qs(urlparse(search_req.url).query)
    assert query["regionId"] == [adapter._active_region_id]
    assert adapter._active_region_id == ExitoAccountHostReplay().regions[0]["id"]


async def test_ean_lookup_hits_intelligent_search_exactly() -> None:
    adapter, factory = _adapter()

    offers = await adapter.search("alqueria", ean="7702177004234", limit=3)

    assert len(offers) == 1
    assert offers[0].sku == "81933"
    assert offers[0].ean == "7702177004234"
    assert offers[0].price == 809_000
    is_reqs = [
        req
        for req in factory.for_merchant("exito").requests
        if req.url.startswith(f"{EXITO_ACCOUNT_HOST}/api/io/")
    ]
    assert len(is_reqs) == 1
    # EAN is sent as the Intelligent Search query; no legacy fallback needed.
    assert parse_qs(urlparse(is_reqs[0].url).query)["query"] == ["7702177004234"]


async def test_availability_uses_region_scoped_stateless_simulation() -> None:
    adapter, factory = _adapter()
    # Exactly the basket captured live at Bogotá 110111 (requestIndexes 0-3).
    items = [
        QtySku(sku="81933", qty=1, seller="1"),
        QtySku(sku="490441", qty=2, seller="1"),
        QtySku(sku="1825095", qty=1, seller="1"),
        QtySku(sku="3847628", qty=1, seller="1"),
    ]

    results = await adapter.check_availability(items, _BOGOTA)

    assert [(r.sku, r.deliverable, r.reason) for r in results] == [
        ("81933", True, None),
        ("490441", True, None),
        # Real Bogotá-verified "adds to cart but cannot be delivered" fresh beef SKU.
        ("1825095", False, "cannotBeDelivered"),
        ("3847628", False, "withoutStock"),
    ]
    reqs = factory.for_merchant("exito").requests
    sim_reqs = [r for r in reqs if "/orderForms/simulation" in r.url]
    assert len(sim_reqs) == 1
    sim_query = parse_qs(urlparse(sim_reqs[0].url).query)
    assert sim_query["regionId"] == [ExitoAccountHostReplay().regions[0]["id"]]
    assert sim_reqs[0].json_body["geoCoordinates"] == [-74.0721, 4.711]
    # INV-2: availability is stateless; the cart orderForm is never touched.
    assert all(urlparse(r.url).path != "/api/checkout/pub/orderForm" for r in reqs)


async def test_missing_geo_maps_to_without_price_fulfillment() -> None:
    factory = FakeHttpSessionFactory(ExitoAccountHostReplay().handle)
    adapter = ExitoAdapter(
        factory,
        config=replace(
            EXITO_DEFAULT_CONFIG,
            region_mode="postal_code",
            region_in_simulation=False,
        ),
    )

    results = await adapter.check_availability(
        [QtySku(sku="490441", qty=1, seller="1")],
        Address(postal_code="110111", country="COL"),
    )

    assert results[0].deliverable is False
    assert results[0].reason == "withoutPriceFulfillment"


async def test_shipping_sums_the_split_per_item_fee() -> None:
    adapter, _ = _adapter()

    quote = await adapter.estimate_shipping(
        [
            QtySku(sku="81933", qty=1, seller="1"),
            QtySku(sku="490441", qty=2, seller="1"),
            QtySku(sku="1825095", qty=1, seller="1"),
            QtySku(sku="3847628", qty=1, seller="1"),
        ],
        _BOGOTA,
    )

    # Live fixture: 87.000 + 163.000 centavos = the single $2.500 COP delivery fee.
    assert quote.fee == 250_000
    assert quote.subtotal == 1_989_000
    assert quote.eta_text == "2h"
    assert quote.eta_min_hours == 2
    assert quote.eta_max_hours == 2
    assert quote.min_order == 0
    assert quote.free_over is None


async def test_read_cart_is_read_only_and_returns_empty_snapshot() -> None:
    adapter, factory = _adapter()

    snapshot = await adapter.read_cart()

    assert snapshot.items == ()
    assert snapshot.subtotal == 0
    reqs = factory.for_merchant("exito").requests
    assert len(reqs) == 1
    assert reqs[0].method == "GET"
    assert reqs[0].url == f"{EXITO_ACCOUNT_HOST}/api/checkout/pub/orderForm"


async def test_denylist_blocks_account_host_placement_routes() -> None:
    adapter, factory = _adapter()

    forbidden = [
        "https://exitocol.vtexcommercestable.com.br/api/checkout/pub/orders",
        "https://exitocol.vtexcommercestable.com.br/api/checkout/pub/orderForm/of-x/transaction",
        "/api/checkout/pub/orderForm/of-x/attachments/paymentData",
    ]
    for url in forbidden:
        with pytest.raises(OrderPlacementDisabledError):
            await adapter._request_json("POST", url)
    assert factory.for_merchant("exito").requests == []


async def test_oms_401_is_typed_auth_error() -> None:
    from custom_components.grocery_hub.core.errors import AuthError

    adapter, _ = _adapter()

    with pytest.raises(AuthError):
        await adapter.get_orders()


async def test_authenticated_oms_orders_parse_to_centavos() -> None:
    """P-1 replay: live-captured (scrubbed) OMS list + detail normalize to Order."""
    from datetime import UTC, datetime

    list_fixture = _sample("p1_oms_orders_authenticated")["response"]
    detail_fixture = _sample("p1_oms_order_detail_authenticated")["response"]

    def oms_router(req: RecordedRequest, cookies: Mapping[str, str]) -> FakeHttpResponse:
        del cookies
        parsed = urlparse(req.url)
        if parsed.path == "/api/oms/user/orders":
            return FakeHttpResponse(200, list_fixture)
        if parsed.path.startswith("/api/oms/user/orders/"):
            order_id = parsed.path.rsplit("/", 1)[-1]
            detail = dict(detail_fixture, orderId=order_id)
            return FakeHttpResponse(200, detail)
        return FakeHttpResponse(404, {"error": f"unhandled {parsed.path}"})

    adapter = ExitoAdapter(
        FakeHttpSessionFactory(oms_router),
        config=replace(EXITO_DEFAULT_CONFIG, max_oms_pages=1),
    )

    orders = await adapter.get_orders()

    assert [o.external_id for o in orders] == ["exitocol-replay-01", "exitocol-replay-02"]
    order = orders[0]
    assert order.merchant_id == "exito"
    assert order.placed_at == datetime(2026, 11, 10, 1, 59, 14, 921862, tzinfo=UTC)
    assert order.total == 12_021_000
    assert order.status == "Pagamento Aprovado"
    assert len(order.lines) == 11

    first_line = order.lines[0]
    assert first_line.sku == "1256"
    assert first_line.ean == "7701001011455"
    assert first_line.seller == "exitocol033"
    assert first_line.unit_price == 230_000
    assert first_line.line_total == 230_000

    # INV-8: every monetary value is an integer in centavos.
    for parsed in orders:
        assert isinstance(parsed.total, int)
        for line in parsed.lines:
            assert isinstance(line.unit_price, int)
            assert isinstance(line.line_total, int)

    # INV-3: the scrubbed payload carries no session cookie or client identity.
    assert "VtexIdclientAutCookie" not in order.raw_json_scrubbed
    assert "clientProfileData" not in order.raw_json_scrubbed


async def test_login_sends_scope_and_escalates_when_classic_disabled() -> None:
    """Éxito disables the password provider, so login must escalate instead of "failing"."""
    from custom_components.grocery_hub.core.errors import LoginLockoutError
    from custom_components.grocery_hub.core.invariants import LoginAttemptGuard
    from custom_components.grocery_hub.core.secrets import RedactedSecret

    seen: list[RecordedRequest] = []

    def router(req: RecordedRequest, cookies: Mapping[str, str]) -> FakeHttpResponse:
        del cookies
        seen.append(req)
        if req.url.split("?")[0].endswith("/api/vtexid/pub/authentication/start"):
            return FakeHttpResponse(
                200,
                {
                    "authenticationToken": "tok",
                    "showClassicAuthentication": False,
                    "showAccessKeyAuthentication": True,
                    "isAuthenticated": False,
                },
            )
        return FakeHttpResponse(400, {"authStatus": "Inactive provider"})

    guard = LoginAttemptGuard()
    adapter = ExitoAdapter(
        FakeHttpSessionFactory(router),
        login_guard=guard,
        credentials=(RedactedSecret("owner@example.com"), RedactedSecret("pw")),
    )

    with pytest.raises(LoginLockoutError):
        await adapter.login()

    # Scope must be sent so VTEX validates against the exitocol account.
    assert len(seen) == 1
    assert parse_qs(urlparse(seen[0].url).query)["scope"] == ["exitocol"]
    assert guard.failure_count("exito") == 1


async def test_access_key_handoff_finishes_passwordless_login() -> None:
    """ADR-005: the email key fetched by the n8n handoff completes the VTEX login."""
    from datetime import UTC, datetime

    from custom_components.grocery_hub.core.invariants import LoginAttemptGuard
    from custom_components.grocery_hub.core.secrets import RedactedSecret

    seen: list[RecordedRequest] = []

    def router(req: RecordedRequest, cookies: Mapping[str, str]) -> FakeHttpResponse:
        del cookies
        seen.append(req)
        path = urlparse(req.url).path
        if path == "/api/vtexid/pub/authentication/start":
            return FakeHttpResponse(
                200,
                {
                    "authenticationToken": "tok",
                    "showClassicAuthentication": False,
                    "showAccessKeyAuthentication": True,
                    "isAuthenticated": False,
                },
            )
        if path == "/api/vtexid/pub/authentication/accesskey/send":
            return FakeHttpResponse(200, {})
        if path == "/api/vtexid/pub/authentication/accesskey/validate":
            return FakeHttpResponse(
                200,
                {
                    "authStatus": "Success",
                    "authCookie": {
                        "Name": "VtexIdclientAutCookie_exitocol",
                        "Value": "jwt-value",
                    },
                },
            )
        return FakeHttpResponse(404, {"error": f"unhandled {path}"})

    class StubProvider:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def fetch_code(
            self,
            *,
            merchant_id: str,
            login: str,
            since: datetime,
            timeout_s: float,
        ) -> str | None:
            self.calls.append(
                {
                    "merchant_id": merchant_id,
                    "login": login,
                    "since": since,
                    "timeout_s": timeout_s,
                }
            )
            return "284671"

    provider = StubProvider()
    guard = LoginAttemptGuard()
    factory = FakeHttpSessionFactory(router)
    adapter = ExitoAdapter(
        factory,
        login_guard=guard,
        credentials=(RedactedSecret("owner@example.com"), RedactedSecret("unused")),
        access_key_provider=provider,
    )

    await adapter.login()

    # Scope goes out on every VTEX ID call, and the key is handed to /accesskey/validate.
    assert [urlparse(req.url).path.rsplit("/", 1)[-1] for req in seen] == [
        "start",
        "send",
        "validate",
    ]
    assert all(parse_qs(urlparse(req.url).query)["scope"] == ["exitocol"] for req in seen)
    assert seen[1].data_body["login"] == "owner@example.com"
    assert seen[1].data_body["authenticationToken"] == "tok"
    assert seen[2].data_body["accesskey"] == "284671"
    assert seen[2].data_body["login"] == "owner@example.com"

    assert provider.calls[0]["merchant_id"] == "exito"
    assert provider.calls[0]["login"] == "owner@example.com"
    assert provider.calls[0]["since"].tzinfo is UTC
    assert factory.for_merchant("exito").get_cookies() == {
        "VtexIdclientAutCookie_exitocol": "jwt-value"
    }
    assert guard.failure_count("exito") == 0

    # Idempotent: a second login reuses the stored auth cookie without new requests.
    await adapter.login()
    assert len(seen) == 3
    assert len(provider.calls) == 1


async def test_access_key_handoff_escalates_when_code_never_arrives() -> None:
    """A missing email must escalate through INV-5 instead of retrying blindly."""
    from custom_components.grocery_hub.core.errors import LoginLockoutError
    from custom_components.grocery_hub.core.invariants import LoginAttemptGuard
    from custom_components.grocery_hub.core.secrets import RedactedSecret

    seen: list[RecordedRequest] = []

    def router(req: RecordedRequest, cookies: Mapping[str, str]) -> FakeHttpResponse:
        del cookies
        seen.append(req)
        path = urlparse(req.url).path
        if path == "/api/vtexid/pub/authentication/start":
            return FakeHttpResponse(
                200,
                {
                    "authenticationToken": "tok",
                    "showClassicAuthentication": False,
                    "showAccessKeyAuthentication": True,
                    "isAuthenticated": False,
                },
            )
        return FakeHttpResponse(200, {})

    class EmptyProvider:
        async def fetch_code(self, **kwargs: object) -> str | None:
            del kwargs
            return None

    guard = LoginAttemptGuard()
    adapter = ExitoAdapter(
        FakeHttpSessionFactory(router),
        login_guard=guard,
        access_key_login=RedactedSecret("owner@example.com"),
        access_key_provider=EmptyProvider(),
    )

    with pytest.raises(LoginLockoutError) as exc_info:
        await adapter.login()

    assert exc_info.value.challenge_type == "otp"
    assert [urlparse(req.url).path.rsplit("/", 1)[-1] for req in seen] == ["start", "send"]
    assert guard.is_locked("exito")


async def test_access_key_handoff_outage_does_not_consume_login_attempt() -> None:
    """An n8n outage is infrastructure, not a rejected login (INV-5)."""
    from custom_components.grocery_hub.core.invariants import LoginAttemptGuard
    from custom_components.grocery_hub.core.secrets import RedactedSecret

    seen: list[RecordedRequest] = []

    def router(req: RecordedRequest, cookies: Mapping[str, str]) -> FakeHttpResponse:
        del cookies
        seen.append(req)
        path = urlparse(req.url).path
        if path == "/api/vtexid/pub/authentication/start":
            return FakeHttpResponse(
                200,
                {
                    "authenticationToken": "tok",
                    "showClassicAuthentication": False,
                    "showAccessKeyAuthentication": True,
                    "isAuthenticated": False,
                },
            )
        return FakeHttpResponse(200, {})

    class BrokenProvider:
        async def fetch_code(self, **kwargs: object) -> str | None:
            del kwargs
            raise Unavailable("n8n unreachable", merchant_id="exito")

    guard = LoginAttemptGuard()
    adapter = ExitoAdapter(
        FakeHttpSessionFactory(router),
        login_guard=guard,
        access_key_login=RedactedSecret("owner@example.com"),
        access_key_provider=BrokenProvider(),
    )

    with pytest.raises(Unavailable):
        await adapter.login()

    assert [urlparse(req.url).path.rsplit("/", 1)[-1] for req in seen] == ["start", "send"]
    assert guard.failure_count("exito") == 0
    assert not guard.is_locked("exito")


async def test_concurrent_logins_send_only_one_access_key() -> None:
    """Serializing login() keeps a second caller from spending a stale code."""
    from custom_components.grocery_hub.core.invariants import LoginAttemptGuard
    from custom_components.grocery_hub.core.secrets import RedactedSecret

    seen: list[RecordedRequest] = []

    def router(req: RecordedRequest, cookies: Mapping[str, str]) -> FakeHttpResponse:
        del cookies
        seen.append(req)
        path = urlparse(req.url).path
        if path == "/api/vtexid/pub/authentication/start":
            return FakeHttpResponse(
                200,
                {
                    "authenticationToken": "tok",
                    "showClassicAuthentication": False,
                    "showAccessKeyAuthentication": True,
                    "isAuthenticated": False,
                },
            )
        if path == "/api/vtexid/pub/authentication/accesskey/validate":
            return FakeHttpResponse(
                200,
                {
                    "authStatus": "Success",
                    "authCookie": {
                        "Name": "VtexIdclientAutCookie_exitocol",
                        "Value": "jwt-value",
                    },
                },
            )
        return FakeHttpResponse(200, {})

    class StubProvider:
        def __init__(self) -> None:
            self.calls = 0

        async def fetch_code(self, **kwargs: object) -> str | None:
            del kwargs
            self.calls += 1
            await asyncio.sleep(0)
            return "284671"

    provider = StubProvider()
    adapter = ExitoAdapter(
        FakeHttpSessionFactory(router),
        login_guard=LoginAttemptGuard(),
        access_key_login=RedactedSecret("owner@example.com"),
        access_key_provider=provider,
    )

    await asyncio.gather(adapter.login(), adapter.login())

    assert [urlparse(req.url).path.rsplit("/", 1)[-1] for req in seen] == [
        "start",
        "send",
        "validate",
    ]
    assert provider.calls == 1
