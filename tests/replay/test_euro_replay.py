"""Deterministic replay & contract tests for EuroAdapter (WP2.3)."""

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
    assert_adapter_has_no_place_order,
    assert_no_homeassistant_imports,
    compute_basket_hash,
    ensure_money,
    execute_guarded_add_to_cart,
    is_live_cart_tests_enabled,
    is_live_tests_enabled,
)
from custom_components.grocery_hub.core.adapters.euro import (
    EURO_DEFAULT_MAX_QTY_PER_SKU,
    EURO_DEFAULT_MIN_ORDER_CENTAVOS,
    EuroAdapter,
    normalize_euro_postal_code,
)
from custom_components.grocery_hub.core.invariants import assert_url_not_denylisted
from tests.contract.test_adapter_protocol import MerchantAdapterContractTests

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

pytestmark = pytest.mark.replay

_REPO_ROOT = Path(__file__).resolve().parents[2]
_EURO_SAMPLES = _REPO_ROOT / "research" / "euro" / "samples"


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


@dataclass
class RecordedRequest:
    """Single HTTP call captured by FakeEuroHttpClient."""

    method: str
    url: str
    headers: dict[str, str]
    json_body: Any = None
    data_body: Any = None


@dataclass
class FakeHttpResponse:
    """Deterministic HttpResponse implementation for Euro replay."""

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


class FakeEuroHttpClient:
    """Deterministic RateLimitedHttpClient with cookie jar and INV-1 denylist check."""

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


class FakeEuroHttpSessionFactory:
    """Deterministic HttpSessionFactory routing Euro replay calls."""

    def __init__(
        self,
        router: Callable[[RecordedRequest, dict[str, str]], FakeHttpResponse],
    ) -> None:
        self._router = router
        self._clients: dict[tuple[str, str], FakeEuroHttpClient] = {}

    def for_merchant(
        self,
        merchant_id: str,
        *,
        session_key: str = "default",
    ) -> FakeEuroHttpClient:
        key = (merchant_id, session_key)
        if key not in self._clients:
            self._clients[key] = FakeEuroHttpClient(merchant_id, self._router)
        return self._clients[key]

    async def close_merchant(self, merchant_id: str) -> None:
        for key in [k for k in self._clients if k[0] == merchant_id]:
            del self._clients[key]

    async def close_all(self) -> None:
        self._clients.clear()


def _synthetic_euro_oms_orders() -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Synthetic scrubbed VTEX OMS list & detail payloads in centavos (UNVERIFIED live on Euro)."""
    list_page_1 = {
        "list": [
            {
                "orderId": "EUR-2026-2002",
                "creationDate": "2026-11-29T14:20:00-05:00",
                "totalValue": 1_650_000,
                "status": "invoiced",
                "statusDescription": "Facturado",
            },
            {
                "orderId": "EUR-2026-2001",
                "creationDate": "2026-11-12T09:10:00-05:00",
                "totalValue": 359_000,
                "status": "delivered",
                "statusDescription": "Entregado",
            },
        ],
        "paging": {"total": 2, "pages": 1, "currentPage": 1, "perPage": 15},
    }
    details = {
        "EUR-2026-2002": {
            "orderId": "EUR-2026-2002",
            "creationDate": "2026-11-29T14:20:00-05:00",
            "value": 1_650_000,
            "status": "invoiced",
            "statusDescription": "Facturado",
            "clientProfileData": {"email": "customer@example.com"},
            "items": [
                {
                    "id": "21891",
                    "name": "LECHE UHT DESLACTOSADA EUROMAX x 900ML",
                    "quantity": 2,
                    "sellingPrice": 359_000,
                    "ean": "7708322173442",
                    "seller": "1",
                    "priceDefinition": {"total": 718_000},
                },
                {
                    "id": "9678",
                    "name": "ARROZ ROA x 5LB",
                    "quantity": 1,
                    "sellingPrice": 932_000,
                    "ean": "7702552000158",
                    "seller": "1",
                    "priceDefinition": {"total": 932_000},
                },
            ],
        },
        "EUR-2026-2001": {
            "orderId": "EUR-2026-2001",
            "creationDate": "2026-11-12T09:10:00-05:00",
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


class StatefulEuroReplayServer:
    """In-memory VTEX server replaying scrubbed WP0 Euro fixtures."""

    def __init__(self) -> None:
        self.leche_is = _load_json(_EURO_SAMPLES / "01_p2_intelligent_search_leche.json")
        self.arroz_is = _load_json(
            _EURO_SAMPLES / "02_p2_intelligent_search_regional_arroz_promo.json"
        )
        self.ean_legacy = _load_json(_EURO_SAMPLES / "03_p2_legacy_search_ean.json")["products"]
        self.addr_regions = _load_json(_EURO_SAMPLES / "04_address_regions_and_geocoder.json")
        self.sim_mixed = _load_json(
            _EURO_SAMPLES / "05_p3_p5_simulation_medellin_mixed.json"
        )["response"]
        self.sim_bogota = _load_json(
            _EURO_SAMPLES / "06_p3_simulation_bogota_out_of_coverage.json"
        )["response"]
        self.sim_tiers = _load_json(
            _EURO_SAMPLES / "07_p5_simulation_shipping_tiers.json"
        )["tiers"]
        self.auth_orders_401 = _load_json(
            _EURO_SAMPLES / "08_p1_auth_start_and_orders_401.json"
        )
        self.cart_items: list[dict[str, Any]] = []
        self.oms_list, self.oms_details = _synthetic_euro_oms_orders()
        self.catalog_centavos: dict[str, tuple[str, int]] = {
            "21891": ("LECHE UHT DESLACTOSADA EUROMAX x 900ML", 359_000),
            "9648": ("LECHE  ALPINA UHT DESLACTOSADA  x 1000ML", 879_000),
            "9678": ("ARROZ ROA  x 5LB", 932_000),
        }

    def _build_order_form(self) -> dict[str, Any]:
        subtotal = sum(it["priceDefinition"]["total"] for it in self.cart_items)
        return {
            "orderFormId": "euro-of-0001",
            "salesChannel": "1",
            "loggedIn": False,
            "value": subtotal,
            "items": copy.deepcopy(self.cart_items),
            "totalizers": [{"id": "Items", "name": "Total de los items", "value": subtotal}],
        }

    def handle(self, req: RecordedRequest, cookies: dict[str, str]) -> FakeHttpResponse:
        parsed = urlparse(req.url)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/_v/address":
            return FakeHttpResponse(200, self.addr_regions["geocoder"]["response"])

        if path == "/api/checkout/pub/regions":
            geo = qs.get("geoCoordinates", [""])[0]
            if geo:
                return FakeHttpResponse(
                    200,
                    self.addr_regions["regions_dane_05001_with_geo"]["response"],
                )
            return FakeHttpResponse(
                200,
                self.addr_regions["regions_postal_only_050021"]["response"],
            )

        if path == "/api/io/_v/api/intelligent-search/product_search/":
            q = qs.get("query", [""])[0].lower()
            if "arroz" in q:
                return FakeHttpResponse(200, self.arroz_is)
            if "7702001045310" in q:
                # Exercise legacy catalog EAN fallback (`fq=alternateIds_Ean:...`).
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
            if len(req_items) == 1:
                req0 = req_items[0]
                if req0["id"] == "21891" and req0["quantity"] == 8:
                    tier = copy.deepcopy(self.sim_tiers["sim_med_28k"])
                    return FakeHttpResponse(
                        200,
                        {
                            "items": [
                                {
                                    **self.sim_mixed["items"][0],
                                    "quantity": 8,
                                    "priceDefinition": {
                                        "calculatedSellingPrice": 359_000,
                                        "total": 2_872_000,
                                        "pricePerUnit": 359_000,
                                    },
                                }
                            ],
                            "logisticsInfo": [{"itemIndex": 0, "slas": tier["slas"]}],
                            "totals": tier["totals"],
                            "minimumOrderValue": tier["minimumOrderValue"],
                            "ratesAndBenefitsData": tier["ratesAndBenefitsData"],
                        },
                    )
                if req0["id"] == "9648" and req0["quantity"] == 30:
                    tier = copy.deepcopy(self.sim_tiers["sim_med_263k"])
                    return FakeHttpResponse(
                        200,
                        {
                            "items": [
                                {
                                    "id": "9648",
                                    "requestIndex": 0,
                                    "quantity": 30,
                                    "seller": "1",
                                    "availability": "available",
                                    "sellingPrice": 879_000,
                                    "listPrice": 879_000,
                                }
                            ],
                            "logisticsInfo": [{"itemIndex": 0, "slas": tier["slas"]}],
                            "totals": tier["totals"],
                            "minimumOrderValue": tier["minimumOrderValue"],
                            "ratesAndBenefitsData": tier["ratesAndBenefitsData"],
                        },
                    )
                single = copy.deepcopy(self.sim_mixed)
                single["items"] = [single["items"][0]]
                single["logisticsInfo"] = [single["logisticsInfo"][0]]
                return FakeHttpResponse(200, single)
            return FakeHttpResponse(200, self.sim_mixed)

        if path == "/api/vtexid/pub/authentication/start":
            resp = copy.deepcopy(self.auth_orders_401["auth_start"]["response"])
            resp["authenticationToken"] = "euro-auth-tok"
            if cookies.get("VtexIdclientAutCookie_eurosuper"):
                resp["isAuthenticated"] = True
            return FakeHttpResponse(200, resp)

        if path == "/api/vtexid/pub/authentication/classic/validate":
            cookies["VtexIdclientAutCookie_eurosuper"] = "euro-session-cookie"
            return FakeHttpResponse(
                200,
                {
                    "authStatus": "Success",
                    "authCookie": {
                        "Name": "VtexIdclientAutCookie_eurosuper",
                        "Value": "euro-session-cookie",
                    },
                },
            )

        if path == "/api/oms/user/orders":
            if not cookies.get("VtexIdclientAutCookie_eurosuper"):
                return FakeHttpResponse(
                    401,
                    self.auth_orders_401["oms_orders_unauthenticated"]["response"],
                )
            return FakeHttpResponse(200, self.oms_list)

        if path.startswith("/api/oms/user/orders/"):
            if not cookies.get("VtexIdclientAutCookie_eurosuper"):
                return FakeHttpResponse(
                    401,
                    self.auth_orders_401["oms_orders_unauthenticated"]["response"],
                )
            order_id = path.rsplit("/", 1)[-1]
            return FakeHttpResponse(200, self.oms_details[order_id])

        if path == "/api/checkout/pub/orderForm":
            return FakeHttpResponse(200, self._build_order_form())

        if path == "/api/checkout/pub/orderForm/euro-of-0001/items":
            for entry in (req.json_body or {}).get("orderItems", []):
                sku = str(entry["id"])
                qty = int(entry["quantity"])
                name, unit_price = self.catalog_centavos.get(sku, (f"SKU {sku}", 100_000))
                self.cart_items.append(
                    {
                        "id": sku,
                        "name": name,
                        "quantity": qty,
                        "sellingPrice": unit_price,
                        "price": unit_price,
                        "seller": str(entry.get("seller", "1")),
                        "availability": "available",
                        "priceDefinition": {"total": unit_price * qty},
                    }
                )
            return FakeHttpResponse(200, self._build_order_form())

        if path == "/api/checkout/pub/orderForm/euro-of-0001/items/update":
            new_items: list[dict[str, Any]] = []
            updates = (req.json_body or {}).get("orderItems", [])
            by_idx = {int(u["index"]): int(u["quantity"]) for u in updates}
            for idx, item in enumerate(self.cart_items):
                qty = by_idx.get(idx, item["quantity"])
                if qty > 0:
                    updated = copy.deepcopy(item)
                    updated["quantity"] = qty
                    updated["priceDefinition"] = {"total": item["sellingPrice"] * qty}
                    new_items.append(updated)
            self.cart_items = new_items
            return FakeHttpResponse(200, self._build_order_form())

        return FakeHttpResponse(404, {"error": f"Unhandled {req.method} {path}"})


@pytest.fixture
def euro_server() -> StatefulEuroReplayServer:
    return StatefulEuroReplayServer()


@pytest.fixture
def euro_factory(euro_server: StatefulEuroReplayServer) -> FakeEuroHttpSessionFactory:
    return FakeEuroHttpSessionFactory(euro_server.handle)


@pytest.fixture
def sample_address() -> Address:
    """Medellín DANE + store coordinates for contract tests."""
    return Address(
        postal_code="05001",
        country="COL",
        state="Antioquia",
        city="Medellín",
        neighborhood="El Poblado",
        lat=6.199684,
        lon=-75.56513,
    )


@pytest.fixture
def euro_adapter(euro_factory: FakeEuroHttpSessionFactory) -> EuroAdapter:
    return EuroAdapter(
        euro_factory,
        session_broker_cookies={"VtexIdclientAutCookie_eurosuper": RedactedSecret("euro-tok")},
    )


@pytest.fixture
def include_policy() -> CartPolicyChoice:
    """CartPolicyChoice bound to merchant_id='euro' for contract tests."""
    return CartPolicyChoice(
        merchant_id="euro",
        policy="include",
        decided_at=datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
        confirmed_by_owner=True,
    )


class TestEuroAdapterContract(MerchantAdapterContractTests):
    """Run full MerchantAdapterContractTests suite against EuroAdapter."""

    @pytest.fixture
    def adapter(self, euro_adapter: EuroAdapter) -> MerchantAdapter:
        return euro_adapter


def test_euro_nfr3_and_no_place_order(euro_adapter: EuroAdapter) -> None:
    assert_no_homeassistant_imports(
        Path(_REPO_ROOT / "custom_components" / "grocery_hub" / "core" / "adapters" / "euro.py")
    )
    assert_adapter_has_no_place_order(euro_adapter)
    caps = euro_adapter.capabilities()
    assert isinstance(caps, AdapterCapabilities)
    assert caps.search is CapabilityMode.API
    assert caps.check_availability is CapabilityMode.API
    assert caps.estimate_shipping is CapabilityMode.API


def test_normalize_euro_postal_code_dane_mapping() -> None:
    assert normalize_euro_postal_code("050021", city="Medellín") == "05001"
    assert normalize_euro_postal_code("050021") == "05001"
    assert normalize_euro_postal_code("055422", city="Envigado") == "05266"
    assert normalize_euro_postal_code("055413", city="Sabaneta") == "05631"
    assert normalize_euro_postal_code("110111") == "11001"
    assert normalize_euro_postal_code("05001") == "05001"


async def test_euro_search_and_ean_pesos_to_centavos(euro_adapter: EuroAdapter) -> None:
    offers = await euro_adapter.search("leche deslactosada 1l", limit=5)
    assert len(offers) == 5
    first = offers[0]
    assert first.merchant_id == "euro"
    assert first.sku == "21891"
    assert first.ean == "7708322173442"
    assert first.brand == "Euromax"
    # Search API returns 3590 COP pesos -> INV-8 centavos = 359_000.
    assert ensure_money(first.price) == 359_000
    assert first.promo is False

    # Regional arroz fixture: skips 0-stock items and converts promo Price < ListPrice.
    arroz_offers = await euro_adapter.search("arroz", limit=5)
    assert all(o.price > 0 for o in arroz_offers)
    promo_offer = next(o for o in arroz_offers if o.sku == "9678")
    assert promo_offer.price == 932_000
    assert promo_offer.list_price == 1_165_000
    assert promo_offer.promo is True

    # EAN fallback to legacy catalog (`fq=alternateIds_Ean:...`).
    ean_offers = await euro_adapter.search("", ean="7702001045310", limit=5)
    assert len(ean_offers) == 1
    assert ean_offers[0].sku == "9648"
    assert ean_offers[0].ean == "7702001045310"
    assert ean_offers[0].price == 879_000


async def test_euro_geocoder_swaps_lat_lon_and_normalizes_dane(
    euro_adapter: EuroAdapter,
    euro_factory: FakeEuroHttpSessionFactory,
) -> None:
    raw_addr = Address(
        postal_code="050021",
        country="COL",
        state="Antioquia",
        city="Medellín",
        street="Calle 10 # 43A-30",
    )
    region_id = await euro_adapter.resolve_region(raw_addr)
    assert region_id == "v2.AC75261921DBBDC45F9FD59C4C814D8C"

    client = euro_factory.for_merchant("euro")
    addr_reqs = [r for r in client.requests if "/_v/address" in r.url]
    reg_reqs = [r for r in client.requests if "/api/checkout/pub/regions" in r.url]
    assert len(addr_reqs) == 1
    assert addr_reqs[0].json_body == {
        "address": "Calle 10 # 43A-30",
        "country": "COL",
        "state": "Antioquia",
        "city": "Medellin",
    }
    assert len(reg_reqs) == 1
    qs = parse_qs(urlparse(reg_reqs[0].url).query)
    # 050021 normalized to DANE 05001, and [lat, lon] swapped to [lon, lat] for VTEX!
    assert qs["postalCode"] == ["05001"]
    assert qs["geoCoordinates"] == ["-75.570967;6.210935000000001"]


async def test_euro_mixed_availability_and_bogota_out_of_coverage(
    euro_adapter: EuroAdapter,
    euro_factory: FakeEuroHttpSessionFactory,
    sample_address: Address,
) -> None:
    items = [
        QtySku(sku="21891", qty=1, seller="1"),
        QtySku(sku="19826", qty=1, seller="1"),
    ]
    avails = await euro_adapter.check_availability(items, sample_address)
    assert len(avails) == 2

    milk, arroz = avails
    assert milk.sku == "21891"
    assert milk.deliverable is True
    assert milk.reason is None
    assert milk.max_qty == EURO_DEFAULT_MAX_QTY_PER_SKU

    assert arroz.sku == "19826"
    assert arroz.deliverable is False
    assert arroz.reason == "cannotBeDelivered"
    assert arroz.max_qty == 0

    bogota = Address(postal_code="11001", country="COL", city="Bogotá", lat=4.7110, lon=-74.0721)
    bog_avails = await euro_adapter.check_availability([QtySku(sku="21891", qty=1)], bogota)
    assert bog_avails[0].deliverable is False
    assert bog_avails[0].reason == "withoutPriceFulfillment"

    # Cart was never mutated during availability checks (INV-2).
    cart = await euro_adapter.read_cart()
    assert cart.is_empty
    client = euro_factory.for_merchant("euro")
    assert all("/items" not in r.url for r in client.requests)


async def test_euro_shipping_estimate_excludes_pickup_and_tracks_min_order(
    euro_adapter: EuroAdapter,
    sample_address: Address,
) -> None:
    quote_small = await euro_adapter.estimate_shipping(
        [QtySku(sku="21891", qty=8, seller="1")],
        sample_address,
    )
    assert quote_small.merchant_id == "euro"
    assert quote_small.subtotal == 2_872_000
    # Must choose Entrega Normal (1_090_000) rather than $0 Recogida en tienda.
    assert quote_small.fee == 1_090_000
    assert quote_small.eta_text == "19h"
    assert quote_small.eta_min_hours == 19
    assert quote_small.min_order == EURO_DEFAULT_MIN_ORDER_CENTAVOS
    assert quote_small.free_over is None

    quote_large = await euro_adapter.estimate_shipping(
        [QtySku(sku="9648", qty=30, seller="1")],
        sample_address,
    )
    assert quote_large.subtotal == 26_370_000
    assert quote_large.fee == 1_090_000
    assert quote_large.free_over is None


async def test_euro_orders_401_and_authenticated_parse(
    euro_factory: FakeEuroHttpSessionFactory,
) -> None:
    unauth = EuroAdapter(euro_factory)
    with pytest.raises(AuthError):
        await unauth.get_orders()

    authed = EuroAdapter(
        euro_factory,
        credentials=(RedactedSecret("user@example.com"), RedactedSecret("pw-secret")),
    )
    await authed.login()
    orders = await authed.get_orders(since=date(2026, 11, 20))
    assert len(orders) == 1
    assert orders[0].external_id == "EUR-2026-2002"
    assert ensure_money(orders[0].total) == 1_650_000
    assert orders[0].lines[0].sku == "21891"
    assert "customer@example.com" not in (orders[0].raw_json_scrubbed or "")


async def test_euro_login_guard_enforces_inv5_lockout(
    euro_factory: FakeEuroHttpSessionFactory,
) -> None:
    guard = LoginAttemptGuard()
    adapter = EuroAdapter(euro_factory, login_guard=guard)
    with pytest.raises(AuthError):
        await adapter.login()
    with pytest.raises(LoginLockoutError):
        await adapter.login()


async def test_euro_canary_and_schema_drift(
    euro_adapter: EuroAdapter,
    euro_server: StatefulEuroReplayServer,
) -> None:
    assert await euro_adapter.run_canary() is True
    euro_server.leche_is = {"unexpected": []}
    with pytest.raises(SchemaDrift):
        await euro_adapter.run_canary()


async def test_euro_denylist_blocks_checkout_and_payment_urls(euro_adapter: EuroAdapter) -> None:
    for bad_path in (
        "/checkout/",
        "/checkout/#/payment",
        "/checkout/cart/add?sku=21891&qty=1&seller=1",
        "/api/checkout/pub/orderForm/euro-of-0001/transaction",
        "/api/checkout/pub/orderForm/euro-of-0001/attachments/paymentData",
        "/api/checkout/pub/orders",
        "https://www.mercadopago.com.co/checkout/v1/redirect",
    ):
        with pytest.raises(OrderPlacementDisabledError):
            euro_adapter._build_url(bad_path)


async def test_euro_guarded_cart_add_snapshot_and_restore(
    euro_adapter: EuroAdapter,
) -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    item = PlanItem(
        demand_id="d-milk",
        grocy_product_id=1,
        sku="21891",
        name="LECHE UHT DESLACTOSADA EUROMAX x 900ML",
        qty=2,
        unit_price=359_000,
        unit_price_norm=398_889,
        norm_unit="L",
        line_total=718_000,
        match_level="exact_sku",
        substitution=False,
        observed_at=now,
        seller="1",
    )
    m_plan = MerchantPlan(
        merchant="euro",
        subtotal=718_000,
        shipping_fee=1_090_000,
        eta="19h",
        free_shipping_gap=0,
        items=(item,),
    )
    basket_hash = compute_basket_hash((m_plan,))
    plan = PurchasePlan(
        quote_id="q-euro-1",
        generated_at=now,
        total=1_808_000,
        basket_hash=basket_hash,
        max_total=1_808_000,
        per_merchant=(m_plan,),
    )
    approval = PlanApproval(
        quote_id="q-euro-1",
        basket_hash=basket_hash,
        max_total=1_808_000,
        approved_at=now,
        approved=True,
    )
    policy = CartPolicyChoice(
        merchant_id="euro",
        policy="include",
        decided_at=now,
        confirmed_by_owner=True,
    )

    snap_before = await euro_adapter.snapshot_cart()
    assert snap_before.is_empty

    snap_after = await execute_guarded_add_to_cart(
        euro_adapter,
        items=[QtySku(sku="21891", qty=2, seller="1")],
        plan=plan,
        policy_choice=policy,
        plan_approval=approval,
    )
    assert len(snap_after.items) == 1
    assert snap_after.subtotal == 718_000

    await euro_adapter.restore_cart(snap_before)
    assert (await euro_adapter.read_cart()).is_empty


@pytest.mark.live
@pytest.mark.skipif(not is_live_tests_enabled(), reason="Requires GROCERY_LIVE=1")
async def test_euro_live_readonly_smoke() -> None:
    """Opt-in live read-only smoke test placeholder (requires GROCERY_LIVE=1)."""
    pytest.skip("Wire ManagedHttpSessionFactory in WP5/WP9 live integration runner")


@pytest.mark.live_cart
@pytest.mark.skipif(not is_live_cart_tests_enabled(), reason="Requires GROCERY_LIVE_CART=1")
async def test_euro_live_cart_smoke() -> None:
    """Opt-in live cart snapshot/restore test placeholder (requires GROCERY_LIVE_CART=1)."""
    pytest.skip("Wire ManagedHttpSessionFactory + snapshot/restore in WP5/WP9 live runner")
