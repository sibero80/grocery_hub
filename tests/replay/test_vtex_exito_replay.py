"""Deterministic replay & contract tests for VtexAdapter and ExitoAdapter (WP2.0, WP2.1)."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

import pytest
from custom_components.grocery_hub.core import (
    AdapterCapabilities,
    Address,
    AuthError,
    CapabilityMode,
    CartPolicyChoice,
    LoginAttemptGuard,
    LoginLockoutError,
    MerchantAdapter,
    MerchantPlan,
    OrderPlacementDisabledError,
    PlanApproval,
    PlanItem,
    PurchasePlan,
    QtySku,
    RedactedSecret,
    SchemaDrift,
    Unavailable,
    assert_adapter_has_no_place_order,
    assert_no_homeassistant_imports,
    compute_basket_hash,
    ensure_money,
    execute_guarded_add_to_cart,
    is_live_cart_tests_enabled,
    is_live_tests_enabled,
    verify_no_homeassistant_imports,
)
from custom_components.grocery_hub.core.adapters.exito import (
    EXITO_DEFAULT_CONFIG,
    ExitoAdapter,
)
from custom_components.grocery_hub.core.adapters.vtex import (
    VTEX_MAX_CATALOG_RESULTS,
    VtexAdapter,
    VtexConfig,
    parse_vtex_resources_header,
)
from custom_components.grocery_hub.core.errors import (
    CartPolicyRequiredError,
    PlanApprovalRequiredError,
)
from custom_components.grocery_hub.core.invariants import assert_url_not_denylisted
from tests.contract.test_adapter_protocol import MerchantAdapterContractTests

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

pytestmark = pytest.mark.replay

_REPO_ROOT = Path(__file__).resolve().parents[2]
_D1_SAMPLES = _REPO_ROOT / "research" / "d1" / "samples"
_EURO_SAMPLES = _REPO_ROOT / "research" / "euro" / "samples"
_EXITO_SAMPLES = _REPO_ROOT / "research" / "exito" / "samples"


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


@dataclass
class RecordedRequest:
    """Single HTTP call captured by FakeHttpClient."""

    method: str
    url: str
    headers: dict[str, str]
    json_body: Any = None
    data_body: Any = None


@dataclass
class FakeHttpResponse:
    """Deterministic HttpResponse implementation."""

    status: int
    body: Any
    headers: dict[str, str] = field(default_factory=dict)
    url: str = ""

    async def text(self) -> str:
        if isinstance(self.body, str):
            return self.body
        return json.dumps(self.body)

    async def json(self) -> Any:
        if isinstance(self.body, str):
            return json.loads(self.body)
        return copy.deepcopy(self.body)

    async def read(self) -> bytes:
        return (await self.text()).encode("utf-8")


class FakeRateLimitedHttpClient:
    """Deterministic RateLimitedHttpClient with cookie jar and route handlers."""

    def __init__(
        self,
        merchant_id: str,
        router: Callable[[RecordedRequest, dict[str, str]], FakeHttpResponse],
    ) -> None:
        self.merchant_id = merchant_id
        self._router = router
        self._cookies: dict[str, str] = {}
        self.requests: list[RecordedRequest] = []

    async def request(self, method: str, url: str, **kwargs: object) -> FakeHttpResponse:
        # Defense-in-depth INV-1 check in the fake transport layer too.
        assert_url_not_denylisted(url, merchant_id=self.merchant_id)
        raw_headers = kwargs.get("headers")
        headers = (
            {str(k): str(v) for k, v in raw_headers.items()}
            if isinstance(raw_headers, dict)
            else {}
        )
        req = RecordedRequest(
            method=method.upper(),
            url=url,
            headers=headers,
            json_body=copy.deepcopy(kwargs.get("json")),
            data_body=copy.deepcopy(kwargs.get("data")),
        )
        self.requests.append(req)
        resp = self._router(req, self._cookies)
        if not resp.url:
            resp.url = url
        return resp

    async def get(self, url: str, **kwargs: object) -> FakeHttpResponse:
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str, **kwargs: object) -> FakeHttpResponse:
        return await self.request("POST", url, **kwargs)

    def get_cookies(self) -> dict[str, str]:
        return dict(self._cookies)

    def set_cookies(self, cookies: Mapping[str, str]) -> None:
        self._cookies.update(cookies)


class FakeHttpSessionFactory:
    """Deterministic HttpSessionFactory routing per-merchant VTEX replay requests."""

    def __init__(
        self,
        router: Callable[[RecordedRequest, dict[str, str]], FakeHttpResponse],
    ) -> None:
        self._router = router
        self._clients: dict[tuple[str, str], FakeRateLimitedHttpClient] = {}

    def for_merchant(
        self,
        merchant_id: str,
        *,
        session_key: str = "default",
    ) -> FakeRateLimitedHttpClient:
        key = (merchant_id, session_key)
        if key not in self._clients:
            self._clients[key] = FakeRateLimitedHttpClient(merchant_id, self._router)
        return self._clients[key]

    async def close_merchant(self, merchant_id: str) -> None:
        for key in [k for k in self._clients if k[0] == merchant_id]:
            del self._clients[key]

    async def close_all(self) -> None:
        self._clients.clear()


def _synthetic_oms_orders() -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Build scrubbed synthetic VTEX OMS list & detail payloads in centavos (INV-8)."""
    list_page_1 = {
        "list": [
            {
                "orderId": "EXO-2026-1002",
                "creationDate": "2026-11-28T15:30:00+00:00",
                "totalValue": 1_948_000,
                "status": "invoiced",
                "statusDescription": "Facturado",
            },
            {
                "orderId": "EXO-2026-1001",
                "creationDate": "2026-11-10T10:15:00+00:00",
                "totalValue": 359_000,
                "status": "delivered",
                "statusDescription": "Entregado",
            },
        ],
        "paging": {"total": 2, "pages": 1, "currentPage": 1, "perPage": 15},
    }
    details = {
        "EXO-2026-1002": {
            "orderId": "EXO-2026-1002",
            "creationDate": "2026-11-28T15:30:00+00:00",
            "value": 1_948_000,
            "status": "invoiced",
            "statusDescription": "Facturado",
            "clientProfileData": {"email": "owner@example.com"},
            "shippingData": {"address": {"street": "Calle 10 # 20-30", "postalCode": "050021"}},
            "items": [
                {
                    "id": "21891",
                    "name": "LECHE UHT DESLACTOSADA EUROMAX x 900ML",
                    "quantity": 2,
                    "sellingPrice": 359_000,
                    "price": 359_000,
                    "ean": "7708322173442",
                    "seller": "1",
                    "priceDefinition": {"total": 718_000},
                },
                {
                    "id": "9678",
                    "name": "ARROZ ROA x 5LB",
                    "quantity": 1,
                    "sellingPrice": 1_230_000,
                    "price": 1_230_000,
                    "ean": "7702001099999",
                    "seller": "1",
                    "priceDefinition": {"total": 1_230_000},
                },
            ],
        },
        "EXO-2026-1001": {
            "orderId": "EXO-2026-1001",
            "creationDate": "2026-11-10T10:15:00+00:00",
            "value": 359_000,
            "status": "delivered",
            "statusDescription": "Entregado",
            "items": [
                {
                    "id": "21891",
                    "name": "LECHE UHT DESLACTOSADA EUROMAX x 900ML",
                    "quantity": 1,
                    "sellingPrice": 359_000,
                    "ean": "7708322173442",
                    "seller": "1",
                }
            ],
        },
    }
    return list_page_1, details


class StatefulVtexReplayServer:
    """In-memory VTEX server replaying scrubbed WP0 samples + stateful orderForm."""

    def __init__(self) -> None:
        self.leche_is = self._rebrand_sellers_for_exito(
            _load_json(_EURO_SAMPLES / "01_p2_intelligent_search_leche.json")
        )
        self.arroz_is = self._rebrand_sellers_for_exito(
            _load_json(_EURO_SAMPLES / "02_p2_intelligent_search_regional_arroz_promo.json")
        )
        self.ean_legacy = self._rebrand_sellers_for_exito(
            _load_json(_EURO_SAMPLES / "03_p2_legacy_search_ean.json")["products"]
        )
        self.sim_mixed = _load_json(
            _EURO_SAMPLES / "05_p3_p5_simulation_medellin_mixed.json"
        )["response"]
        self.sim_bogota = _load_json(
            _EURO_SAMPLES / "06_p3_simulation_bogota_out_of_coverage.json"
        )["response"]
        self.regions_geo = _load_json(_D1_SAMPLES / "regions_medellin_geo.json")
        self.auth_start = _load_json(_D1_SAMPLES / "auth_start.json")
        self.order_form_template = _load_json(_D1_SAMPLES / "order_form_empty.json")
        self.order_form_template["orderFormId"] = "of-replay-0001"
        self.cart_items: list[dict[str, Any]] = []
        self.oms_list, self.oms_details = _synthetic_oms_orders()
        self.catalog_prices_centavos: dict[str, tuple[str, int]] = {
            "21891": ("LECHE UHT DESLACTOSADA EUROMAX x 900ML", 359_000),
            "9648": ("LECHE ALPINA UHT DESLACTOSADA x 1000ML", 879_000),
            "9678": ("ARROZ ROA x 5LB", 932_000),
        }

    @staticmethod
    def _rebrand_sellers_for_exito(payload: Any) -> Any:
        products = payload.get("products") if isinstance(payload, dict) else payload
        if isinstance(products, list):
            for product in products:
                if not isinstance(product, dict):
                    continue
                for item in product.get("items", []):
                    if not isinstance(item, dict):
                        continue
                    for seller in item.get("sellers", []):
                        if isinstance(seller, dict) and "sellerName" in seller:
                            seller["sellerName"] = "Éxito"
        return payload

    def _build_order_form(self) -> dict[str, Any]:
        form = copy.deepcopy(self.order_form_template)
        form["items"] = copy.deepcopy(self.cart_items)
        subtotal = sum(it["priceDefinition"]["total"] for it in self.cart_items)
        form["value"] = subtotal
        form["totalizers"] = [{"id": "Items", "name": "Total de los items", "value": subtotal}]
        return form

    def handle(self, req: RecordedRequest, cookies: dict[str, str]) -> FakeHttpResponse:
        parsed = urlparse(req.url)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/api/vtexid/pub/authentication/start":
            body = copy.deepcopy(self.auth_start)
            if any(k.startswith("VtexIdclientAutCookie_") and v for k, v in cookies.items()):
                body["isAuthenticated"] = True
                body["authCookie"] = {"Name": "VtexIdclientAutCookie_exito", "Value": "***"}
            return FakeHttpResponse(200, body)

        if path == "/api/checkout/pub/regions":
            return FakeHttpResponse(200, self.regions_geo)

        if path == "/api/io/_v/api/intelligent-search/product_search/":
            q = qs.get("query", [""])[0].lower()
            if "arroz" in q:
                return FakeHttpResponse(200, self.arroz_is)
            if "7702001045310" in q:
                # Force fallback to legacy catalog when testing EAN lookup fallback.
                return FakeHttpResponse(200, {"products": [], "recordsFiltered": 0})
            return FakeHttpResponse(200, self.leche_is)

        if path == "/api/catalog_system/pub/products/search":
            fq = qs.get("fq", [""])[0]
            if "7702001045310" in fq:
                return FakeHttpResponse(200, self.ean_legacy)
            return FakeHttpResponse(200, self.leche_is["products"])

        if path == "/api/checkout/pub/orderForms/simulation":
            body = req.json_body or {}
            postal = body.get("postalCode", "")
            req_items = body.get("items", [])
            if postal == "11001":
                return FakeHttpResponse(200, self.sim_bogota)
            if len(req_items) == 1 and req_items[0]["id"] == "21891":
                single = copy.deepcopy(self.sim_mixed)
                single["items"] = [single["items"][0]]
                single["logisticsInfo"] = [single["logisticsInfo"][0]]
                return FakeHttpResponse(200, single)
            return FakeHttpResponse(200, self.sim_mixed)

        if path == "/api/oms/user/orders":
            return FakeHttpResponse(200, self.oms_list)

        if path.startswith("/api/oms/user/orders/"):
            order_id = path.rsplit("/", 1)[-1]
            if order_id in self.oms_details:
                return FakeHttpResponse(200, self.oms_details[order_id])
            return FakeHttpResponse(404, {"error": "not found"})

        if path == "/api/checkout/pub/orderForm":
            return FakeHttpResponse(200, self._build_order_form())

        if path == "/api/checkout/pub/orderForm/of-replay-0001/items/update":
            order_items = (req.json_body or {}).get("orderItems", [])
            to_remove = {
                int(entry["index"])
                for entry in order_items
                if int(entry.get("quantity", 1)) == 0
            }
            self.cart_items = [
                it for idx, it in enumerate(self.cart_items) if idx not in to_remove
            ]
            return FakeHttpResponse(200, self._build_order_form())

        if path == "/api/checkout/pub/orderForm/of-replay-0001/items":
            order_items = (req.json_body or {}).get("orderItems", [])
            by_sku = {it["id"]: it for it in self.cart_items}
            for req_it in order_items:
                sku = str(req_it["id"])
                qty = int(req_it["quantity"])
                seller = str(req_it.get("seller") or "1")
                name, unit_price = self.catalog_prices_centavos.get(sku, (f"SKU {sku}", 500_000))
                if sku in by_sku:
                    new_qty = by_sku[sku]["quantity"] + qty
                    by_sku[sku]["quantity"] = new_qty
                    by_sku[sku]["priceDefinition"]["total"] = unit_price * new_qty
                else:
                    by_sku[sku] = {
                        "id": sku,
                        "name": name,
                        "quantity": qty,
                        "sellingPrice": unit_price,
                        "price": unit_price,
                        "seller": seller,
                        "availability": "available",
                        "priceDefinition": {"total": unit_price * qty},
                    }
            self.cart_items = list(by_sku.values())
            return FakeHttpResponse(200, self._build_order_form())

        return FakeHttpResponse(404, {"error": f"Unhandled route {path}"})


class TestExitoAdapterContract(MerchantAdapterContractTests):
    """Run WP1 MerchantAdapterContractTests against ExitoAdapter."""

    @pytest.fixture
    def adapter(self) -> MerchantAdapter:
        server = StatefulVtexReplayServer()
        factory = FakeHttpSessionFactory(server.handle)
        return ExitoAdapter(
            factory,
            session_broker_cookies={
                "VtexIdclientAutCookie_exito": RedactedSecret("test-exito-auth-cookie"),
                "cf_clearance": RedactedSecret("test-cf-clearance"),
            },
        )

    @pytest.fixture
    def sample_address(self) -> Address:
        """Éxito needs geoCoordinates for region-scoped simulation and pricing."""
        return Address(
            postal_code="110111",
            country="COL",
            city="Bogotá",
            lat=4.711,
            lon=-74.0721,
        )

    @pytest.fixture
    def include_policy(self, now_utc: datetime) -> CartPolicyChoice:
        return CartPolicyChoice(
            merchant_id="exito",
            policy="include",
            decided_at=now_utc,
            confirmed_by_owner=True,
        )


async def test_p1_oms_orders_parsing_pagination_since_and_redaction() -> None:
    server = StatefulVtexReplayServer()
    factory = FakeHttpSessionFactory(server.handle)
    adapter = ExitoAdapter(factory)

    all_orders = await adapter.get_orders()
    assert len(all_orders) == 2
    assert all_orders[0].external_id == "EXO-2026-1002"
    assert all_orders[0].total == 1_948_000
    assert all_orders[0].lines[0].unit_price == 359_000
    assert all_orders[0].lines[0].line_total == 718_000
    assert all_orders[0].lines[0].ean == "7708322173442"
    ensure_money(all_orders[0].total)
    # INV-3: PII in raw_json_scrubbed must be scrubbed.
    assert all_orders[0].raw_json_scrubbed is not None
    assert "owner@example.com" not in all_orders[0].raw_json_scrubbed
    assert "Calle 10 # 20-30" not in all_orders[0].raw_json_scrubbed

    filtered = await adapter.get_orders(since=date(2026, 11, 20))
    assert [o.external_id for o in filtered] == ["EXO-2026-1002"]


async def test_p1_oms_401_raises_auth_error() -> None:
    def unauth_router(req: RecordedRequest, cookies: dict[str, str]) -> FakeHttpResponse:
        _ = (req, cookies)
        return FakeHttpResponse(401, {"title": "Unauthorized", "status": 401})

    adapter = ExitoAdapter(FakeHttpSessionFactory(unauth_router))
    with pytest.raises(AuthError):
        await adapter.get_orders()


async def test_p2_search_pesos_to_centavos_promo_and_ean_fallback() -> None:
    server = StatefulVtexReplayServer()
    factory = FakeHttpSessionFactory(server.handle)
    adapter = ExitoAdapter(factory)

    leche_offers = await adapter.search("leche deslactosada 1l", limit=5)
    assert len(leche_offers) >= 2
    euromax = leche_offers[0]
    assert euromax.merchant_id == "exito"
    assert euromax.sku == "21891"
    assert euromax.ean == "7708322173442"
    assert euromax.price == 359_000  # 3590 COP * 100 centavos (INV-8)
    assert euromax.list_price == 359_000
    assert euromax.promo is False
    assert euromax.url == "https://www.exito.com/leche-uht-deslactosada-euromax-x-900ml-66b/p"

    # Regionalized arroz sample skips SKU 19826 (Price: 0) and detects promo on SKU 9678.
    arroz_offers = await adapter.search("arroz", limit=10)
    arroz_skus = {o.sku for o in arroz_offers}
    assert "19826" not in arroz_skus
    roa = next(o for o in arroz_offers if o.sku == "9678")
    assert roa.price == 932_000
    assert roa.list_price == 1_165_000
    assert roa.promo is True

    # EAN search falls back to /api/catalog_system/pub/products/search?fq=alternateIds_Ean:...
    ean_offers = await adapter.search("leche alpina", ean="7702001045310", limit=3)
    assert len(ean_offers) == 1
    assert ean_offers[0].sku == "9648"
    assert ean_offers[0].ean == "7702001045310"
    assert ean_offers[0].price == 879_000


async def test_p2_region_modes_resolve_and_attach_region_id() -> None:
    server = StatefulVtexReplayServer()
    factory = FakeHttpSessionFactory(server.handle)
    medellin_addr = Address(
        postal_code="050021",
        country="COL",
        city="Medellín",
        lat=6.2107,
        lon=-75.5705,
    )
    d1_like = VtexAdapter(
        VtexConfig(
            merchant_id="d1_test",
            base_url="https://www.d1.com.co",
            region_mode="geo_coordinates",
        ),
        factory,
        default_address=medellin_addr,
    )
    offers = await d1_like.search("leche", limit=2)
    assert len(offers) == 2

    reqs = factory.for_merchant("d1_test").requests
    assert "/api/checkout/pub/regions" in reqs[0].url
    assert "geoCoordinates=-75.5705%3B6.2107" in reqs[0].url
    assert "regionId=v2.FF65D8CA140747F31A8FAC1FFA98C091" in reqs[1].url


async def test_p3_batched_stateless_availability_and_geo_order() -> None:
    server = StatefulVtexReplayServer()
    factory = FakeHttpSessionFactory(server.handle)
    adapter = ExitoAdapter(factory)

    medellin = Address(
        postal_code="05001",
        country="COL",
        city="Medellín",
        lat=6.199684,
        lon=-75.56513,
    )
    items = [
        QtySku(sku="21891", qty=1, seller="1"),
        QtySku(sku="19826", qty=1, seller="1"),
    ]
    results = await adapter.check_availability(items, medellin)
    assert len(results) == 2
    assert results[0].sku == "21891"
    assert results[0].deliverable is True
    assert results[0].reason is None
    assert results[1].sku == "19826"
    assert results[1].deliverable is False
    assert results[1].reason == "cannotBeDelivered"

    # One region lookup + one batched stateless simulation, [lon, lat] order, zero cart calls.
    reqs = factory.for_merchant("exito").requests
    assert len(reqs) == 2
    assert "/api/checkout/pub/regions" in reqs[0].url
    assert "/api/checkout/pub/orderForms/simulation" in reqs[1].url
    assert "regionId=" in reqs[1].url
    assert reqs[1].json_body["geoCoordinates"] == [-75.56513, 6.199684]

    # Out-of-coverage address maps withoutPriceFulfillment accurately (new region lookup + sim).
    bogota = Address(postal_code="11001", country="COL", lat=4.711, lon=-74.0721)
    bog_res = await adapter.check_availability([QtySku(sku="21891", qty=1, seller="1")], bogota)
    assert bog_res[0].deliverable is False
    assert bog_res[0].reason == "withoutPriceFulfillment"
    assert len([r for r in factory.for_merchant("exito").requests if "simulation" in r.url]) == 2


async def test_p3_pickup_only_and_without_stock_flagged_undeliverable() -> None:
    def router(req: RecordedRequest, cookies: dict[str, str]) -> FakeHttpResponse:
        _ = (req, cookies)
        return FakeHttpResponse(
            200,
            {
                "items": [
                    {"id": "10", "requestIndex": 0, "availability": "available"},
                    {"id": "11", "requestIndex": 1, "availability": "withoutStock"},
                ],
                "logisticsInfo": [
                    {
                        "itemIndex": 0,
                        "slas": [
                            {
                                "id": "Recogida",
                                "deliveryChannel": "pickup-in-point",
                                "price": 0,
                            }
                        ],
                    },
                    {"itemIndex": 1, "slas": []},
                ],
            },
        )

    adapter = ExitoAdapter(
        FakeHttpSessionFactory(router),
        config=replace(
            EXITO_DEFAULT_CONFIG,
            region_mode="postal_code",
            region_in_simulation=False,
        ),
    )
    addr = Address(postal_code="050021")
    res = await adapter.check_availability(
        [QtySku(sku="10", qty=1), QtySku(sku="11", qty=1)],
        addr,
    )
    assert res[0].deliverable is False
    assert res[0].reason == "pickup_only_no_delivery_sla"
    assert res[1].deliverable is False
    assert res[1].reason == "withoutStock"


async def test_p5_shipping_excludes_pickup_and_extracts_eta_min_order() -> None:
    server = StatefulVtexReplayServer()
    factory = FakeHttpSessionFactory(server.handle)
    adapter = ExitoAdapter(
        factory,
        config=VtexConfig(
            merchant_id="exito",
            base_url="https://www.exito.com",
            denylist_path="research/exito/denylist.txt",
            free_over_centavos=10_000_000,
        ),
    )

    medellin = Address(postal_code="05001", country="COL", lat=6.199684, lon=-75.56513)
    quote = await adapter.estimate_shipping([QtySku(sku="21891", qty=1, seller="1")], medellin)

    # Pickup SLA ($0) must be ignored in favor of Entrega Normal ($10.900 = 1_090_000 centavos).
    assert quote.subtotal == 359_000
    assert quote.fee == 1_090_000
    assert quote.eta_text == "19h"
    assert quote.eta_min_hours == 19
    assert quote.eta_max_hours == 19
    assert quote.window == "2026-12-02T12:00:00-05:00"
    assert quote.min_order == 2_000_000
    assert quote.free_over == 10_000_000

    # Empty SLAs raises Unavailable.
    bogota = Address(postal_code="11001", country="COL", lat=4.711, lon=-74.0721)
    with pytest.raises(Unavailable):
        await adapter.estimate_shipping([QtySku(sku="21891", qty=1, seller="1")], bogota)


async def test_inv2_cart_snapshot_restore_and_dual_approval_gate() -> None:
    server = StatefulVtexReplayServer()
    # Seed an existing item in the VTEX orderForm cart before planning.
    server.cart_items = [
        {
            "id": "9648",
            "name": "LECHE ALPINA UHT DESLACTOSADA x 1000ML",
            "quantity": 1,
            "sellingPrice": 879_000,
            "price": 879_000,
            "seller": "1",
            "availability": "available",
            "priceDefinition": {"total": 879_000},
        }
    ]
    factory = FakeHttpSessionFactory(server.handle)
    adapter = ExitoAdapter(factory)

    snap_before = await adapter.snapshot_cart()
    assert len(snap_before.items) == 1
    assert snap_before.items[0].sku == "9648"
    assert snap_before.subtotal == 879_000

    now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    plan_items = (
        PlanItem(
            demand_id="d1",
            sku="21891",
            name="LECHE UHT DESLACTOSADA EUROMAX x 900ML",
            qty=2,
            unit_price=359_000,
            line_total=718_000,
            match_level="exact_sku",
            substitution=False,
            observed_at=now,
            seller="1",
        ),
    )
    merchant_plan = MerchantPlan(
        merchant="exito",
        subtotal=718_000,
        shipping_fee=1_090_000,
        items=plan_items,
    )
    basket_hash = compute_basket_hash((merchant_plan,))
    plan = PurchasePlan(
        quote_id="q-exito-1",
        generated_at=now,
        total=1_808_000,
        basket_hash=basket_hash,
        max_total=1_808_000,
        per_merchant=(merchant_plan,),
    )
    approval = PlanApproval(
        quote_id="q-exito-1",
        basket_hash=basket_hash,
        max_total=1_808_000,
        approved_at=now,
        approved=True,
    )

    # 'leave' on non-empty cart is blocked by INV-2.
    leave_policy = CartPolicyChoice(
        merchant_id="exito",
        policy="leave",
        decided_at=now,
    )
    with pytest.raises(CartPolicyRequiredError):
        await execute_guarded_add_to_cart(
            adapter,
            items=[QtySku(sku="21891", qty=2, seller="1")],
            plan=plan,
            policy_choice=leave_policy,
            plan_approval=approval,
        )

    # 'replace' requires confirmed removed items and snapshot; clears then adds.
    replace_policy = CartPolicyChoice(
        merchant_id="exito",
        policy="replace",
        decided_at=now,
        snapshot=snap_before,
        removed_items_confirmed=snap_before.items,
        confirmed_by_owner=True,
    )
    updated_cart = await adapter.add_to_cart_with_approval(
        [QtySku(sku="21891", qty=2, seller="1")],
        plan=plan,
        policy_choice=replace_policy,
        plan_approval=approval,
    )
    assert len(updated_cart.items) == 1
    assert updated_cart.items[0].sku == "21891"
    assert updated_cart.items[0].qty == 2
    assert updated_cart.subtotal == 718_000

    # Restore original snapshot cleanly.
    await adapter.restore_cart(snap_before)
    restored = await adapter.read_cart()
    assert restored.items == snap_before.items
    assert restored.subtotal == 879_000

    # 'include' keeps existing items and adds approved SKU.
    include_policy = CartPolicyChoice(
        merchant_id="exito",
        policy="include",
        decided_at=now,
        confirmed_by_owner=True,
    )
    included_cart = await execute_guarded_add_to_cart(
        adapter,
        items=[QtySku(sku="21891", qty=2, seller="1")],
        plan=plan,
        policy_choice=include_policy,
        plan_approval=approval,
    )
    assert {it.sku for it in included_cart.items} == {"9648", "21891"}

    # Mismatched approval hash must reject before mutating.
    bad_approval = PlanApproval(
        quote_id="q-exito-1",
        basket_hash="deadbeef",
        max_total=1_808_000,
        approved_at=now,
        approved=True,
    )
    with pytest.raises(PlanApprovalRequiredError):
        await execute_guarded_add_to_cart(
            adapter,
            items=[QtySku(sku="21891", qty=1, seller="1")],
            plan=plan,
            policy_choice=include_policy,
            plan_approval=bad_approval,
        )


async def test_cloudflare_403_immediate_escalation_no_retry() -> None:
    cf_sample = _load_json(_EXITO_SAMPLES / "02_intelligent_search_403_cloudflare_challenge.json")
    cf_resp_data = cf_sample["response"]

    def cf_router(req: RecordedRequest, cookies: dict[str, str]) -> FakeHttpResponse:
        _ = (req, cookies)
        return FakeHttpResponse(
            status=int(cf_resp_data["status"]),
            headers=dict(cf_resp_data["headers"]),
            body=str(cf_resp_data["body_excerpt"]),
        )

    factory = FakeHttpSessionFactory(cf_router)
    guard = LoginAttemptGuard()
    adapter = ExitoAdapter(factory, login_guard=guard)

    # Search stops immediately on first 403 Cf-Mitigated: challenge with 0 retries / 0 fallback.
    with pytest.raises(Unavailable, match="Cloudflare challenge"):
        await adapter.search("leche", limit=5)
    assert len(factory.for_merchant("exito").requests) == 1

    # Login immediately escalates via LoginAttemptGuard (INV-5 / §19) on single challenge.
    with pytest.raises(LoginLockoutError):
        await adapter.login()
    assert guard.is_locked("exito") is True
    assert len(factory.for_merchant("exito").requests) == 2


async def test_inv5_classic_login_lockout_and_session_broker_reuse() -> None:
    # 1. Two classic auth failures trigger LoginLockoutError (INV-5).
    def failing_auth_router(req: RecordedRequest, cookies: dict[str, str]) -> FakeHttpResponse:
        _ = cookies
        if "/api/vtexid/pub/authentication/start" in req.url:
            return FakeHttpResponse(
                200,
                {
                    "authenticationToken": "tok-1",
                    "showClassicAuthentication": True,
                    "showAccessKeyAuthentication": False,
                    "isAuthenticated": False,
                },
            )
        return FakeHttpResponse(200, {"authStatus": "WrongCredentials"})

    guard = LoginAttemptGuard()
    bad_adapter = ExitoAdapter(
        FakeHttpSessionFactory(failing_auth_router),
        login_guard=guard,
        credentials=(RedactedSecret("u@example.com"), RedactedSecret("wrong-pw")),
    )
    with pytest.raises(AuthError):
        await bad_adapter.login()
    assert guard.failure_count("exito") == 1
    with pytest.raises(LoginLockoutError):
        await bad_adapter.login()
    assert guard.is_locked("exito") is True

    # 2. Session-broker cookie injection makes login() idempotent and never leaks secret.
    server = StatefulVtexReplayServer()
    broker_factory = FakeHttpSessionFactory(server.handle)
    secret_cookie = RedactedSecret("super-secret-vtex-cookie-value")
    broker_adapter = ExitoAdapter(
        broker_factory,
        session_broker_cookies={"VtexIdclientAutCookie_exito": secret_cookie},
    )
    await broker_adapter.login()
    await broker_adapter.login()
    # Second login() call reuses session without another HTTP call.
    assert len(broker_factory.for_merchant("exito").requests) == 1
    assert "super-secret-vtex-cookie-value" not in repr(secret_cookie)


async def test_schema_drift_canary_passes_and_detects_breakage() -> None:
    server = StatefulVtexReplayServer()
    adapter = ExitoAdapter(FakeHttpSessionFactory(server.handle))
    assert await adapter.health_canary() is True
    assert await adapter.run_canary() is True

    # Mutate response shape -> SchemaDrift raised.
    def drifted_router(req: RecordedRequest, cookies: dict[str, str]) -> FakeHttpResponse:
        _ = (req, cookies)
        return FakeHttpResponse(200, {"products": [{"productName": "Leche", "items": [{}]}]})

    drifted = ExitoAdapter(FakeHttpSessionFactory(drifted_router))
    with pytest.raises(SchemaDrift):
        await drifted.health_canary()


async def test_inv1_denylist_and_no_place_order_and_nfr3() -> None:
    server = StatefulVtexReplayServer()
    factory = FakeHttpSessionFactory(server.handle)
    adapter = ExitoAdapter(factory)

    assert_adapter_has_no_place_order(adapter)
    assert not hasattr(adapter, "place_order")
    caps = adapter.capabilities()
    assert isinstance(caps, AdapterCapabilities)
    assert caps.search == CapabilityMode.API

    # Denylist blocks checkout/payment/transaction URLs BEFORE any transport call.
    forbidden_paths = [
        "/checkout",
        "/api/checkout/pub/orderForm/abc/transaction",
        "/api/checkout/pub/orderForm/abc/attachments/paymentData",
        "/api/checkout/pub/orders",
        "https://checkout.placetopay.com/session/123",
    ]
    for bad in forbidden_paths:
        with pytest.raises(OrderPlacementDisabledError):
            await adapter._request_json("POST", bad)
    assert factory.for_merchant("exito").requests == []

    # NFR-3: zero homeassistant imports inside core/.
    assert verify_no_homeassistant_imports() == []
    assert_no_homeassistant_imports()


def test_exito_default_config_targets_vtex_account_host() -> None:
    # www.exito.com stays the public storefront; API traffic uses the VTEX account host.
    assert EXITO_DEFAULT_CONFIG.base_url == "https://exitocol.vtexcommercestable.com.br"
    assert EXITO_DEFAULT_CONFIG.public_base_url == "https://www.exito.com"
    assert EXITO_DEFAULT_CONFIG.region_mode == "geo_coordinates"
    assert EXITO_DEFAULT_CONFIG.region_in_simulation is True
    assert EXITO_DEFAULT_CONFIG.simulation_fee_mode == "sum"
    assert EXITO_DEFAULT_CONFIG.first_party_seller_pattern == r"[eé]xito"
    assert EXITO_DEFAULT_CONFIG.allow_third_party_sellers is False


def test_parse_vtex_resources_header_and_cap() -> None:
    assert VTEX_MAX_CATALOG_RESULTS == 2500
    assert parse_vtex_resources_header("0-49/1234") == (0, 49, 1234)
    assert parse_vtex_resources_header("50-99/5000") == (50, 99, 2500)
    assert parse_vtex_resources_header("0--1/0") == (0, -1, 0)
    assert parse_vtex_resources_header(None) is None
    assert parse_vtex_resources_header("") is None
    assert parse_vtex_resources_header("invalid") is None
    assert parse_vtex_resources_header("50-10/100") is None


async def test_p2_legacy_catalog_http_206_partial_content() -> None:
    server = StatefulVtexReplayServer()

    def router_206(req: RecordedRequest, cookies: dict[str, str]) -> FakeHttpResponse:
        _ = cookies
        parsed = urlparse(req.url)
        qs = parse_qs(parsed.query)
        if parsed.path == "/api/io/_v/api/intelligent-search/product_search/":
            return FakeHttpResponse(503, {"error": "temporarily unavailable"})
        if parsed.path == "/api/catalog_system/pub/products/search":
            start = int(qs.get("_from", ["0"])[0])
            end = int(qs.get("_to", ["9"])[0])
            if end >= 50:
                products = [
                    {
                        "productName": f"Producto {idx}",
                        "linkText": f"producto-{idx}",
                        "items": [
                            {
                                "itemId": f"sku-{idx}",
                                "name": f"Producto {idx}",
                                "sellers": [
                                    {
                                        "sellerId": "1",
                                        "sellerName": "Éxito",
                                        "commertialOffer": {"Price": 2000 + idx, "ListPrice": 2500},
                                    }
                                ],
                            }
                        ],
                    }
                    for idx in range(start, end + 1)
                ]
                return FakeHttpResponse(
                    206,
                    products,
                    headers={"resources": f"{start}-{end}/75"},
                )
            return FakeHttpResponse(
                206,
                server.leche_is["products"],
                headers={"resources": "0-49/1234"},
            )
        return FakeHttpResponse(404, {})

    factory = FakeHttpSessionFactory(router_206)
    adapter = ExitoAdapter(factory)

    offers = await adapter.search("leche", limit=5)
    assert len(offers) == 5
    assert offers[0].sku == "21891"
    ensure_money(offers[0].price)

    # Multi-page HTTP 206 pagination when limit > 50 uses resources header.
    def paginated_206(req: RecordedRequest, cookies: dict[str, str]) -> FakeHttpResponse:
        _ = cookies
        parsed = urlparse(req.url)
        qs = parse_qs(parsed.query)
        if parsed.path == "/api/io/_v/api/intelligent-search/product_search/":
            return FakeHttpResponse(503, {"error": "fallback"})
        start = int(qs.get("_from", ["0"])[0])
        end = int(qs.get("_to", ["49"])[0])
        products = [
            {
                "productName": f"Item {idx}",
                "linkText": f"item-{idx}",
                "items": [
                    {
                        "itemId": f"p-{idx}",
                        "name": f"Item {idx}",
                        "sellers": [
                            {
                                "sellerId": "1",
                                "sellerName": "Éxito",
                                "commertialOffer": {"Price": 1500 + idx},
                            }
                        ],
                    }
                ],
            }
            for idx in range(start, end + 1)
        ]
        return FakeHttpResponse(206, products, headers={"resources": f"{start}-{end}/75"})

    paged_factory = FakeHttpSessionFactory(paginated_206)
    paged_adapter = ExitoAdapter(paged_factory)
    many_offers = await paged_adapter.search("item", limit=60)
    assert len(many_offers) == 60
    assert many_offers[0].sku == "p-0"
    assert many_offers[59].sku == "p-59"
    legacy_reqs = [
        r
        for r in paged_factory.for_merchant("exito").requests
        if "/api/catalog_system/pub/products/search" in r.url
    ]
    assert len(legacy_reqs) == 2
    assert parse_qs(urlparse(legacy_reqs[0].url).query)["_from"] == ["0"]
    assert parse_qs(urlparse(legacy_reqs[0].url).query)["_to"] == ["49"]
    assert parse_qs(urlparse(legacy_reqs[1].url).query)["_from"] == ["50"]
    assert parse_qs(urlparse(legacy_reqs[1].url).query)["_to"] == ["59"]


async def test_p2_legacy_catalog_pagination_with_filtered_third_party_items() -> None:
    def filtered_paged_router(req: RecordedRequest, cookies: dict[str, str]) -> FakeHttpResponse:
        _ = cookies
        parsed = urlparse(req.url)
        qs = parse_qs(parsed.query)
        if parsed.path == "/api/io/_v/api/intelligent-search/product_search/":
            return FakeHttpResponse(503, {"error": "fallback"})
        start = int(qs["_from"][0])
        end = int(qs["_to"][0])
        assert start <= end
        total_raw = 90
        capped_end = min(end, total_raw - 1)
        products = []
        for idx in range(start, capped_end + 1):
            is_third_party = idx % 5 == 4
            seller_name = "Tienda Externa SAS" if is_third_party else "Éxito"
            seller_id = "ext-1" if is_third_party else "1"
            products.append(
                {
                    "productName": f"Item {idx}",
                    "linkText": f"item-{idx}",
                    "items": [
                        {
                            "itemId": f"fp-{idx}",
                            "name": f"Item {idx}",
                            "sellers": [
                                {
                                    "sellerId": seller_id,
                                    "sellerName": seller_name,
                                    "commertialOffer": {"Price": 2000 + idx},
                                }
                            ],
                        }
                    ],
                }
            )
        return FakeHttpResponse(
            206,
            products,
            headers={"resources": f"{start}-{capped_end}/{total_raw}"},
        )

    factory = FakeHttpSessionFactory(filtered_paged_router)
    adapter = ExitoAdapter(factory)
    offers = await adapter.search("item", limit=60)

    assert len(offers) == 60
    assert all(not o.sku.endswith(("4", "9")) for o in offers)
    legacy_reqs = [
        r
        for r in factory.for_merchant("exito").requests
        if "/api/catalog_system/pub/products/search" in r.url
    ]
    assert len(legacy_reqs) >= 3
    for req in legacy_reqs:
        qs = parse_qs(urlparse(req.url).query)
        assert int(qs["_from"][0]) <= int(qs["_to"][0])
    assert int(parse_qs(urlparse(legacy_reqs[2].url).query)["_from"][0]) >= 60


async def test_fetch_offers_by_sku_ids_batches_of_25_and_deduplicates() -> None:
    def sku_router(req: RecordedRequest, cookies: dict[str, str]) -> FakeHttpResponse:
        _ = cookies
        parsed = urlparse(req.url)
        assert parsed.path == "/api/catalog_system/pub/products/search"
        qs = parse_qs(parsed.query)
        fqs = qs.get("fq", [])
        chunk_skus = [entry.removeprefix("skuId:") for entry in fqs]
        products = [
            {
                "productName": f"Producto {sku}",
                "linkText": f"prod-{sku}",
                "items": [
                    {
                        "itemId": sku,
                        "name": f"SKU {sku}",
                        "sellers": [
                            {
                                "sellerId": "1",
                                "sellerName": "Éxito",
                                "commertialOffer": {"Price": 4200, "ListPrice": 5000},
                            }
                        ],
                    },
                    {
                        # Unrequested sibling SKU should be ignored by fetch_offers_by_sku_ids.
                        "itemId": f"unrequested-{sku}",
                        "name": f"Sibling {sku}",
                        "sellers": [
                            {
                                "sellerId": "1",
                                "sellerName": "Éxito",
                                "commertialOffer": {"Price": 9900},
                            }
                        ],
                    },
                ],
            }
            for sku in chunk_skus
        ]
        # Return HTTP 206 on batch 1 and HTTP 200 on batch 2.
        status = 206 if len(chunk_skus) == 25 else 200
        return FakeHttpResponse(status, products)

    factory = FakeHttpSessionFactory(sku_router)
    adapter = ExitoAdapter(factory)

    sku_ids = [f"sku-{i}" for i in range(1, 31)] + ["sku-1"]  # 30 unique + 1 duplicate
    offers = await adapter.fetch_offers_by_sku_ids(sku_ids)

    assert len(offers) == 30
    assert [o.sku for o in offers] == [f"sku-{i}" for i in range(1, 31)]
    for offer in offers:
        ensure_money(offer.price)
        assert offer.price == 420_000
        assert offer.list_price == 500_000
        assert offer.promo is True

    reqs = factory.for_merchant("exito").requests
    assert len(reqs) == 2
    qs1 = parse_qs(urlparse(reqs[0].url).query)
    qs2 = parse_qs(urlparse(reqs[1].url).query)
    assert len(qs1["fq"]) == 25
    assert qs1["_from"] == ["0"]
    assert qs1["_to"] == ["24"]
    assert len(qs2["fq"]) == 5
    assert qs2["_from"] == ["0"]
    assert qs2["_to"] == ["4"]


async def test_first_party_seller_filtering_exito_and_third_party_opt_in() -> None:
    payload = {
        "products": [
            {
                "productName": "Café Molido 500g",
                "linkText": "cafe-molido-500g",
                "items": [
                    {
                        "itemId": "1001",
                        "name": "Café Molido 500g",
                        "sellers": [
                            {
                                "sellerId": "ext-1",
                                "sellerName": "Tienda Externa SAS",
                                "sellerDefault": True,
                                "commertialOffer": {"Price": 15000, "ListPrice": 15000},
                            },
                            {
                                "sellerId": "1",
                                "sellerName": "Éxito",
                                "sellerDefault": False,
                                "commertialOffer": {"Price": 18900, "ListPrice": 21000},
                            },
                        ],
                    }
                ],
            },
            {
                "productName": "Cafetera Marketplace",
                "linkText": "cafetera-marketplace",
                "items": [
                    {
                        "itemId": "1002",
                        "name": "Cafetera Marketplace",
                        "sellers": [
                            {
                                "sellerId": "ext-2",
                                "sellerName": "Tienda Externa SAS",
                                "sellerDefault": True,
                                "commertialOffer": {"Price": 89000, "ListPrice": 89000},
                            }
                        ],
                    }
                ],
            },
            {
                "productName": "Azúcar Sin SellerName",
                "linkText": "azucar-sin-sellername",
                "items": [
                    {
                        "itemId": "1003",
                        "name": "Azúcar Sin SellerName",
                        "sellers": [
                            {
                                "sellerId": "1",
                                "commertialOffer": {"Price": 4500, "ListPrice": 4500},
                            }
                        ],
                    }
                ],
            },
        ]
    }

    def seller_router(req: RecordedRequest, cookies: dict[str, str]) -> FakeHttpResponse:
        _ = (req, cookies)
        return FakeHttpResponse(200, payload)

    # Default EXITO_DEFAULT_CONFIG: prefers "Éxito" over cheaper "Tienda Externa SAS",
    # drops marketplace-only item 1002, and falls back cleanly when sellerName is absent.
    strict_adapter = ExitoAdapter(FakeHttpSessionFactory(seller_router))
    strict_offers = await strict_adapter.search("cafe", limit=10)
    assert [o.sku for o in strict_offers] == ["1001", "1003"]
    assert strict_offers[0].seller == "1"
    assert strict_offers[0].price == 1_890_000
    assert strict_offers[1].price == 450_000

    # When allow_third_party_sellers=True, item 1001 still picks "Éxito", and item 1002 is kept.
    permissive_cfg = replace(EXITO_DEFAULT_CONFIG, allow_third_party_sellers=True)
    permissive_adapter = ExitoAdapter(
        FakeHttpSessionFactory(seller_router),
        config=permissive_cfg,
    )
    permissive_offers = await permissive_adapter.search("cafe", limit=10)
    assert [o.sku for o in permissive_offers] == ["1001", "1002", "1003"]
    assert permissive_offers[0].seller == "1"
    assert permissive_offers[0].price == 1_890_000
    assert permissive_offers[1].seller == "ext-2"
    assert permissive_offers[1].price == 8_900_000


@pytest.mark.live
@pytest.mark.skipif(
    not is_live_tests_enabled(),
    reason="Live Exito tests require GROCERY_LIVE=1",
)
async def test_live_exito_canary_opt_in() -> None:
    """Opt-in live canary smoke hook (expects Unavailable if Cloudflare gates IP)."""
    pytest.skip("Live aiohttp session factory is wired in HA/runtime layer (WP4/WP5).")


@pytest.mark.live_cart
@pytest.mark.skipif(
    not (is_live_tests_enabled() and is_live_cart_tests_enabled()),
    reason="Live cart mutation tests require GROCERY_LIVE=1 and GROCERY_LIVE_CART=1",
)
async def test_live_exito_cart_snapshot_restore_opt_in() -> None:
    """Opt-in INV-2 gated live cart test hook (snapshot -> guarded add -> restore)."""
    pytest.skip("Live aiohttp session factory is wired in HA/runtime layer (WP4/WP5).")
