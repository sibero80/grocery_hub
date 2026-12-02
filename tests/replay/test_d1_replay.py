"""Deterministic replay & contract tests for D1Adapter (WP2.2)."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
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
from custom_components.grocery_hub.core.adapters.d1 import D1_DEFAULT_CONFIG, D1Adapter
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


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


@dataclass
class RecordedRequest:
    """Single HTTP call captured by FakeD1HttpClient."""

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
    """Deterministic HttpSessionFactory routing per-merchant D1 replay requests."""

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


def _synthetic_d1_oms_orders() -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Build scrubbed synthetic VTEX OMS payloads for D1 in centavos (INV-8)."""
    list_page = {
        "list": [
            {
                "orderId": "D1-2026-2001",
                "creationDate": "2026-11-29T14:00:00+00:00",
                "totalValue": 790_000,
                "status": "delivered",
                "statusDescription": "Entregado",
            }
        ],
        "paging": {"total": 1, "pages": 1, "currentPage": 1, "perPage": 15},
    }
    details = {
        "D1-2026-2001": {
            "orderId": "D1-2026-2001",
            "creationDate": "2026-11-29T14:00:00+00:00",
            "value": 790_000,
            "status": "delivered",
            "statusDescription": "Entregado",
            "clientProfileData": {"email": "owner@example.com"},
            "shippingData": {"address": {"street": "Carrera 43A # 1-50", "postalCode": "050021"}},
            "items": [
                {
                    "id": "677",
                    "name": "Leche Deslactosada Descremada Tetrapak 900 Ml",
                    "quantity": 2,
                    "sellingPrice": 395_000,
                    "price": 395_000,
                    "ean": "7703032107572",
                    "seller": "1",
                    "priceDefinition": {"total": 790_000},
                }
            ],
        }
    }
    return list_page, details


class StatefulD1ReplayServer:
    """In-memory D1 VTEX server replaying scrubbed research/d1/samples/ fixtures."""

    def __init__(self, *, force_legacy_ean_fallback: bool = False) -> None:
        self.force_legacy_ean_fallback = force_legacy_ean_fallback
        self.is_leche = _load_json(_D1_SAMPLES / "is_leche.json")
        self.is_leche_regionid = _load_json(_D1_SAMPLES / "is_leche_regionid.json")
        self.is_arroz_reg = _load_json(_D1_SAMPLES / "is_arroz_regionalized.json")
        self.is_ean = _load_json(_D1_SAMPLES / "is_ean_lookup.json")
        self.cat_leche = _load_json(_D1_SAMPLES / "cat_leche.json")
        self.cat_ean = _load_json(_D1_SAMPLES / "cat_ean_lookup.json")
        self.regions_postal = _load_json(_D1_SAMPLES / "regions_medellin.json")
        self.regions_geo = _load_json(_D1_SAMPLES / "regions_medellin_geo.json")
        self.sim_medellin = _load_json(_D1_SAMPLES / "checkout_simulation_seller1.json")
        self.sim_large = _load_json(_D1_SAMPLES / "checkout_simulation_large.json")
        self.sim_bogota = _load_json(_D1_SAMPLES / "checkout_simulation_bogota.json")
        self.auth_start = _load_json(_D1_SAMPLES / "auth_start.json")
        self.order_form_template: dict[str, Any] = dict(
            _load_json(_D1_SAMPLES / "order_form_empty.json")
        )
        self.order_form_template["orderFormId"] = "of-d1-replay-0001"
        self.cart_items: list[dict[str, Any]] = []
        self.oms_list, self.oms_details = _synthetic_d1_oms_orders()
        self.catalog_prices_centavos: dict[str, tuple[str, int]] = {
            "677": ("Leche Deslactosada Descremada Tetrapak 900 Ml", 395_000),
            "717": ("Leche Deslactosada Tetrapak UHT Latti 900 Ml", 375_000),
            "1092": ("Arroz Diana 500 G", 225_000),
        }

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
                body["authCookie"] = {"Name": "VtexIdclientAutCookie_d1tiendas", "Value": "***"}
            return FakeHttpResponse(200, body)

        if path == "/api/checkout/pub/regions":
            if "geoCoordinates" in qs:
                return FakeHttpResponse(200, self.regions_geo)
            return FakeHttpResponse(200, self.regions_postal)

        if path == "/api/io/_v/api/intelligent-search/product_search/":
            q = qs.get("query", [""])[0].strip().lower()
            region_id = qs.get("regionId", [""])[0]
            if q == "7703032107572":
                if self.force_legacy_ean_fallback:
                    return FakeHttpResponse(200, {"products": [], "recordsFiltered": 0})
                return FakeHttpResponse(200, self.is_ean)
            if "arroz" in q:
                return FakeHttpResponse(200, self.is_arroz_reg)
            if region_id:
                return FakeHttpResponse(200, self.is_leche_regionid)
            return FakeHttpResponse(200, self.is_leche)

        if path == "/api/catalog_system/pub/products/search":
            fq = qs.get("fq", [""])[0]
            if "7703032107572" in fq:
                return FakeHttpResponse(200, self.cat_ean)
            return FakeHttpResponse(200, self.cat_leche)

        if path == "/api/checkout/pub/orderForms/simulation":
            body = req.json_body or {}
            postal = str(body.get("postalCode", ""))
            req_items = body.get("items", [])
            if postal == "110111":
                return FakeHttpResponse(200, self.sim_bogota)
            if len(req_items) == 1 and int(req_items[0].get("quantity", 1)) >= 30:
                return FakeHttpResponse(200, self.sim_large)
            if len(req_items) == 1 and str(req_items[0].get("id")) == "677":
                single = copy.deepcopy(self.sim_medellin)
                single["items"] = [copy.deepcopy(single["items"][1])]
                single["items"][0]["requestIndex"] = 0
                single["logisticsInfo"] = [copy.deepcopy(single["logisticsInfo"][1])]
                single["logisticsInfo"][0]["itemIndex"] = 0
                single["messages"] = []
                return FakeHttpResponse(200, single)
            return FakeHttpResponse(200, self.sim_medellin)

        if path == "/api/oms/user/orders":
            return FakeHttpResponse(200, self.oms_list)

        if path.startswith("/api/oms/user/orders/"):
            order_id = path.rsplit("/", 1)[-1]
            if order_id in self.oms_details:
                return FakeHttpResponse(200, self.oms_details[order_id])
            return FakeHttpResponse(404, {"error": "not found"})

        if path == "/api/checkout/pub/orderForm":
            return FakeHttpResponse(200, self._build_order_form())

        if path == "/api/checkout/pub/orderForm/of-d1-replay-0001/items/update":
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

        if path == "/api/checkout/pub/orderForm/of-d1-replay-0001/items":
            order_items = (req.json_body or {}).get("orderItems", [])
            by_sku = {it["id"]: it for it in self.cart_items}
            for req_it in order_items:
                sku = str(req_it["id"])
                qty = int(req_it["quantity"])
                seller = str(req_it.get("seller") or "1")
                name, unit_price = self.catalog_prices_centavos.get(sku, (f"SKU {sku}", 395_000))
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


class TestD1AdapterContract(MerchantAdapterContractTests):
    """Run WP1 MerchantAdapterContractTests against D1Adapter."""

    @pytest.fixture
    def sample_address(self) -> Address:
        return Address(
            postal_code="050021",
            country="COL",
            state="Antioquia",
            city="Medellín",
            neighborhood="El Poblado",
            lat=6.2107,
            lon=-75.5705,
        )

    @pytest.fixture
    def adapter(self, sample_address: Address) -> MerchantAdapter:
        server = StatefulD1ReplayServer()
        factory = FakeHttpSessionFactory(server.handle)
        return D1Adapter(
            factory,
            session_broker_cookies={
                "VtexIdclientAutCookie_d1tiendas": RedactedSecret("test-d1-auth-cookie"),
            },
            default_address=sample_address,
        )

    @pytest.fixture
    def include_policy(self, now_utc: datetime) -> CartPolicyChoice:
        return CartPolicyChoice(
            merchant_id="d1",
            policy="include",
            decided_at=now_utc,
            confirmed_by_owner=True,
        )


async def test_d1_p2_search_pesos_to_centavos_region_filter_and_ean() -> None:
    # 1. Unregionalized Intelligent Search returns SKU 717 first (3750 COP -> 375_000 centavos).
    server = StatefulD1ReplayServer()
    factory = FakeHttpSessionFactory(server.handle)
    unreg_adapter = D1Adapter(factory)
    offers = await unreg_adapter.search("leche deslactosada 1l", limit=5)
    assert len(offers) == 5
    assert offers[0].merchant_id == "d1"
    assert offers[0].sku == "717"
    assert offers[0].ean == "7709760447546"
    assert offers[0].brand == "LATTI"
    assert offers[0].price == 375_000
    assert offers[0].list_price == 375_000
    assert offers[0].promo is False
    ensure_money(offers[0].price)

    # 2. Regionalized search resolves regionId via geoCoordinates and filters out SKU 717.
    medellin = Address(postal_code="050021", country="COL", lat=6.2107, lon=-75.5705)
    reg_factory = FakeHttpSessionFactory(server.handle)
    reg_adapter = D1Adapter(reg_factory, default_address=medellin)
    reg_offers = await reg_adapter.search("leche deslactosada 1l", limit=5)
    assert reg_offers[0].sku == "677"
    assert reg_offers[0].ean == "7703032107572"
    assert reg_offers[0].price == 395_000
    reqs = reg_factory.for_merchant("d1").requests
    assert "/api/checkout/pub/regions" in reqs[0].url
    assert "geoCoordinates=-75.5705%3B6.2107" in reqs[0].url
    assert "regionId=v2.FF65D8CA140747F31A8FAC1FFA98C091" in reqs[1].url

    # 3. Direct EAN lookup via Intelligent Search (7703032107572 -> SKU 677).
    ean_offers = await reg_adapter.search("leche", ean="7703032107572", limit=5)
    assert len(ean_offers) == 1
    assert ean_offers[0].sku == "677"
    assert ean_offers[0].ean == "7703032107572"
    assert ean_offers[0].price == 395_000

    # 4. Legacy Catalog EAN fallback when Intelligent Search returns empty.
    fallback_server = StatefulD1ReplayServer(force_legacy_ean_fallback=True)
    fallback_adapter = D1Adapter(FakeHttpSessionFactory(fallback_server.handle))
    legacy_offers = await fallback_adapter.search("leche", ean="7703032107572", limit=5)
    assert len(legacy_offers) == 1
    assert legacy_offers[0].sku == "677"
    assert legacy_offers[0].price == 395_000


async def test_d1_p3_medellin_vs_bogota_deliverability_and_geo_order() -> None:
    server = StatefulD1ReplayServer()
    factory = FakeHttpSessionFactory(server.handle)
    adapter = D1Adapter(factory)

    medellin = Address(
        postal_code="050021",
        country="COL",
        state="Antioquia",
        city="Medellín",
        lat=6.2107,
        lon=-75.5705,
    )
    items = [QtySku(sku="717", qty=1, seller="1"), QtySku(sku="677", qty=1, seller="1")]
    med_avail = await adapter.check_availability(items, medellin)
    assert len(med_avail) == 2
    assert med_avail[0].sku == "717"
    assert med_avail[0].deliverable is False
    assert med_avail[0].reason == "cannotBeDelivered"
    assert med_avail[1].sku == "677"
    assert med_avail[1].deliverable is True
    assert med_avail[1].reason is None

    # Verify single batched stateless simulation call with [lon, lat] order and zero cart calls.
    reqs = factory.for_merchant("d1").requests
    assert len(reqs) == 1
    assert "/api/checkout/pub/orderForms/simulation" in reqs[0].url
    assert reqs[0].json_body["geoCoordinates"] == [-75.5705, 6.2107]

    # Bogota 110111 delivers BOTH 717 and 677.
    bogota = Address(postal_code="110111", country="COL", lat=4.6767, lon=-74.0556)
    bog_avail = await adapter.check_availability(items, bogota)
    assert [a.deliverable for a in bog_avail] == [True, True]


async def test_d1_p5_shipping_medellin_vs_bogota_and_large_basket() -> None:
    server = StatefulD1ReplayServer()
    factory = FakeHttpSessionFactory(server.handle)
    adapter = D1Adapter(factory)

    medellin = Address(postal_code="050021", country="COL", lat=6.2107, lon=-75.5705)
    med_small = await adapter.estimate_shipping([QtySku(sku="677", qty=1, seller="1")], medellin)
    assert med_small.subtotal == 395_000
    assert med_small.fee == 1_580_000  # $15.800 COP
    assert med_small.eta_text == "1bd"
    assert med_small.eta_min_hours == 24
    assert med_small.eta_max_hours == 48
    assert med_small.min_order == 0
    assert med_small.free_over is None
    ensure_money(med_small.fee)

    # Large basket (qty=30, $118.500 COP) keeps flat $15.800 COP fee in Medellin-Sur.
    med_large = await adapter.estimate_shipping([QtySku(sku="677", qty=30, seller="1")], medellin)
    assert med_large.subtotal == 11_850_000
    assert med_large.fee == 1_580_000

    # Bogota 110111 has lower polygon fee ($6.750 COP, 1d).
    bogota = Address(postal_code="110111", country="COL", lat=4.6767, lon=-74.0556)
    bog_quote = await adapter.estimate_shipping(
        [QtySku(sku="717", qty=1, seller="1"), QtySku(sku="677", qty=1, seller="1")],
        bogota,
    )
    assert bog_quote.fee == 675_000
    assert bog_quote.eta_text == "1d"
    assert bog_quote.eta_min_hours == 24
    assert bog_quote.eta_max_hours == 24


async def test_d1_missing_geo_coordinates_handled_gracefully() -> None:
    server = StatefulD1ReplayServer()
    factory = FakeHttpSessionFactory(server.handle)
    no_geo = Address(postal_code="050021", country="COL", city="Medellín")
    adapter = D1Adapter(factory, default_address=no_geo)

    # resolve_region returns None without making a pointless postal-only call.
    assert await adapter.resolve_region(no_geo) is None
    assert factory.for_merchant("d1").requests == []

    # search still succeeds unregionalized.
    offers = await adapter.search("leche deslactosada 1l", limit=3)
    assert len(offers) == 3

    # check_availability flags missing_geo_coordinates cleanly without simulation call.
    prev_reqs = len(factory.for_merchant("d1").requests)
    avail = await adapter.check_availability([QtySku(sku="677", qty=1)], no_geo)
    assert len(avail) == 1
    assert avail[0].deliverable is False
    assert avail[0].reason == "missing_geo_coordinates"
    assert len(factory.for_merchant("d1").requests) == prev_reqs

    # estimate_shipping raises Unavailable with clear detail without simulation call.
    with pytest.raises(Unavailable, match="geoCoordinates"):
        await adapter.estimate_shipping([QtySku(sku="677", qty=1)], no_geo)
    assert len(factory.for_merchant("d1").requests) == prev_reqs


async def test_d1_p1_oms_orders_and_auth_and_inv2_cart_gate() -> None:
    server = StatefulD1ReplayServer()
    server.cart_items = [
        {
            "id": "1092",
            "name": "Arroz Diana 500 G",
            "quantity": 1,
            "sellingPrice": 225_000,
            "price": 225_000,
            "seller": "1",
            "availability": "available",
            "priceDefinition": {"total": 225_000},
        }
    ]
    factory = FakeHttpSessionFactory(server.handle)
    adapter = D1Adapter(
        factory,
        session_broker_cookies={"VtexIdclientAutCookie_d1tiendas": RedactedSecret("d1-cookie-val")},
    )

    # P-1: OMS order parsing & INV-3 scrubbing.
    orders = await adapter.get_orders()
    assert len(orders) == 1
    assert orders[0].external_id == "D1-2026-2001"
    assert orders[0].total == 790_000
    assert orders[0].lines[0].sku == "677"
    assert orders[0].lines[0].ean == "7703032107572"
    assert orders[0].raw_json_scrubbed is not None
    assert "owner@example.com" not in orders[0].raw_json_scrubbed
    assert "Carrera 43A" not in orders[0].raw_json_scrubbed
    assert await adapter.get_orders(since=date(2026, 12, 1)) == []

    # INV-2: snapshot -> guarded add -> restore roundtrip.
    snap = await adapter.snapshot_cart()
    assert snap.subtotal == 225_000

    now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    plan_item = PlanItem(
        demand_id="d1",
        sku="677",
        name="Leche Deslactosada Descremada Tetrapak 900 Ml",
        qty=2,
        unit_price=395_000,
        line_total=790_000,
        match_level="exact_sku",
        substitution=False,
        observed_at=now,
        seller="1",
    )
    mplan = MerchantPlan(
        merchant="d1",
        subtotal=790_000,
        shipping_fee=1_580_000,
        items=(plan_item,),
    )
    bhash = compute_basket_hash((mplan,))
    plan = PurchasePlan(
        quote_id="q-d1-1",
        generated_at=now,
        total=2_370_000,
        basket_hash=bhash,
        max_total=2_370_000,
        per_merchant=(mplan,),
    )
    approval = PlanApproval(
        quote_id="q-d1-1",
        basket_hash=bhash,
        max_total=2_370_000,
        approved_at=now,
        approved=True,
    )

    with pytest.raises(CartPolicyRequiredError):
        await execute_guarded_add_to_cart(
            adapter,
            items=[QtySku(sku="677", qty=2, seller="1")],
            plan=plan,
            policy_choice=CartPolicyChoice(merchant_id="d1", policy="leave", decided_at=now),
            plan_approval=approval,
        )

    with pytest.raises(PlanApprovalRequiredError):
        await execute_guarded_add_to_cart(
            adapter,
            items=[QtySku(sku="677", qty=2, seller="1")],
            plan=plan,
            policy_choice=CartPolicyChoice(
                merchant_id="d1", policy="include", decided_at=now, confirmed_by_owner=True
            ),
            plan_approval=None,
        )

    replace_policy = CartPolicyChoice(
        merchant_id="d1",
        policy="replace",
        decided_at=now,
        snapshot=snap,
        removed_items_confirmed=snap.items,
        confirmed_by_owner=True,
    )
    updated = await adapter.add_to_cart_with_approval(
        [QtySku(sku="677", qty=2, seller="1")],
        plan=plan,
        policy_choice=replace_policy,
        plan_approval=approval,
    )
    assert len(updated.items) == 1
    assert updated.items[0].sku == "677"
    assert updated.subtotal == 790_000

    await adapter.restore_cart(snap)
    restored = await adapter.read_cart()
    assert restored.items == snap.items
    assert restored.subtotal == 225_000


async def test_d1_canary_inv1_denylist_inv5_and_nfr3() -> None:
    server = StatefulD1ReplayServer()
    factory = FakeHttpSessionFactory(server.handle)
    adapter = D1Adapter(factory)

    assert adapter.config == D1_DEFAULT_CONFIG
    assert_adapter_has_no_place_order(adapter)
    assert not hasattr(adapter, "place_order")
    caps = adapter.capabilities()
    assert isinstance(caps, AdapterCapabilities)
    assert caps.search == CapabilityMode.API

    assert await adapter.health_canary() is True
    assert await adapter.run_canary() is True

    # SchemaDrift canary catches broken response shape.
    def drifted_router(req: RecordedRequest, cookies: dict[str, str]) -> FakeHttpResponse:
        _ = (req, cookies)
        return FakeHttpResponse(200, {"products": [{"productName": "Leche", "items": [{}]}]})

    drifted = D1Adapter(FakeHttpSessionFactory(drifted_router))
    with pytest.raises(SchemaDrift):
        await drifted.health_canary()

    # INV-1 denylist blocks checkout/payment/PSE URLs before transport.
    forbidden = [
        "/checkout",
        "/checkout/#/payment",
        "/api/checkout/pub/orderForm/abc/transaction",
        "/api/checkout/pub/orderForm/abc/attachments/paymentData",
        "/api/checkout/pub/orders",
        "/api/payments/transactions",
        "https://registro.pse.com.co/PSEUserRegister/",
    ]
    for bad in forbidden:
        with pytest.raises(OrderPlacementDisabledError):
            await adapter._request_json("POST", bad)

    # INV-5: 2 failed logins lock out via LoginAttemptGuard.
    def fail_auth_router(req: RecordedRequest, cookies: dict[str, str]) -> FakeHttpResponse:
        _ = cookies
        if "/api/vtexid/pub/authentication/start" in req.url:
            return FakeHttpResponse(200, server.auth_start)
        return FakeHttpResponse(200, {"authStatus": "WrongCredentials"})

    guard = LoginAttemptGuard()
    bad_auth = D1Adapter(
        FakeHttpSessionFactory(fail_auth_router),
        login_guard=guard,
        credentials=(RedactedSecret("u@example.com"), RedactedSecret("wrong-pw")),
    )
    with pytest.raises(AuthError):
        await bad_auth.login()
    with pytest.raises(LoginLockoutError):
        await bad_auth.login()
    assert guard.is_locked("d1") is True

    # NFR-3: zero homeassistant imports inside core/.
    assert verify_no_homeassistant_imports() == []
    assert_no_homeassistant_imports()


@pytest.mark.live
@pytest.mark.skipif(
    not is_live_tests_enabled(),
    reason="Live D1 tests require GROCERY_LIVE=1",
)
async def test_live_d1_canary_opt_in() -> None:
    """Opt-in live canary smoke hook (wired with ManagedHttpSessionFactory in WP5)."""
    pytest.skip("Live aiohttp session factory is wired in WP5 runtime layer.")


@pytest.mark.live_cart
@pytest.mark.skipif(
    not (is_live_tests_enabled() and is_live_cart_tests_enabled()),
    reason="Live cart mutation tests require GROCERY_LIVE=1 and GROCERY_LIVE_CART=1",
)
async def test_live_d1_cart_snapshot_restore_opt_in() -> None:
    """Opt-in INV-2 gated live cart test hook (snapshot -> guarded add -> restore)."""
    pytest.skip("Live aiohttp session factory is wired in WP5 runtime layer.")
