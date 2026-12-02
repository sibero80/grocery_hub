"""Deterministic replay and contract tests for VaquitaAdapter (WP2.4)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from custom_components.grocery_hub.core import (
    AdapterCapabilities,
    Address,
    CapabilityMode,
    CartPolicyChoice,
    CartSnapshot,
    MerchantAdapter,
    MerchantPlan,
    PlanApproval,
    PlanItem,
    PurchasePlan,
    QtySku,
    RedactedSecret,
    assert_adapter_has_no_place_order,
    compute_basket_hash,
    ensure_money,
    execute_guarded_add_to_cart,
    is_live_cart_tests_enabled,
    is_live_tests_enabled,
    matches_denylist,
)
from custom_components.grocery_hub.core.adapters.vaquita import (
    VaquitaAdapter,
    extract_ean_from_sku,
)
from custom_components.grocery_hub.core.errors import (
    AuthError,
    LoginLockoutError,
    OrderPlacementDisabledError,
    PlanApprovalRequiredError,
    RateLimited,
    SchemaDrift,
    Unavailable,
)
from tests.contract.test_adapter_protocol import MerchantAdapterContractTests

pytestmark = pytest.mark.replay

SAMPLES_DIR = Path("research/vaquita/samples")
DENYLIST_PATH = Path("research/vaquita/denylist.txt")


def _load_sample(name: str) -> dict[str, Any]:
    data = json.loads((SAMPLES_DIR / name).read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


@dataclass(slots=True)
class FakeResponse:
    """Minimal HttpResponse implementation for replay tests."""

    status: int
    payload: Any
    url: str = "https://vaquitaexpress.com.co/"
    headers: Mapping[str, str] = field(default_factory=dict)

    async def text(self) -> str:
        return json.dumps(self.payload)

    async def json(self) -> Any:
        return self.payload

    async def read(self) -> bytes:
        return self.text_sync().encode("utf-8")

    def text_sync(self) -> str:
        return json.dumps(self.payload)


class FakeVaquitaHttpClient:
    """Routes outbound requests from VaquitaAdapter to real scrubbed fixtures."""

    def __init__(self, factory: FakeVaquitaSessionFactory) -> None:
        self._factory = factory
        self._cookies: dict[str, str] = {}

    async def request(self, method: str, url: str, **kwargs: object) -> FakeResponse:
        matched = matches_denylist(url, self._factory.denylist_patterns)
        if matched is not None:
            raise OrderPlacementDisabledError(f"Denylisted URL: {url}")

        self._factory.recorded_requests.append((method, url, dict(kwargs)))
        return self._factory.dispatch(method, url, kwargs)

    async def get(self, url: str, **kwargs: object) -> FakeResponse:
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str, **kwargs: object) -> FakeResponse:
        return await self.request("POST", url, **kwargs)

    def get_cookies(self) -> dict[str, str]:
        return dict(self._cookies)

    def set_cookies(self, cookies: Mapping[str, str]) -> None:
        self._cookies.update(cookies)


class FakeVaquitaSessionFactory:
    """Replay-backed HttpSessionFactory enforcing INV-1/INV-4 in tests."""

    def __init__(self) -> None:
        from custom_components.grocery_hub.core.invariants import load_denylist_file

        self.denylist_patterns = load_denylist_file(DENYLIST_PATH)
        self.recorded_requests: list[tuple[str, str, dict[str, object]]] = []
        self.clients: dict[tuple[str, str], FakeVaquitaHttpClient] = {}

        self.doofinder_status = 200
        self.graphql_status = 200
        self.graphql_retry_after: str | None = None
        self.corrupt_search = False
        self.login_failures_remaining = 0
        self.login_captcha = False

        # In-memory cart state for GraphQL customerCart / addProductsToCart / removeItemFromCart
        self.cart_id = "vq-cart-001"
        self.cart_items: list[dict[str, Any]] = []

        # Load real scrubbed fixtures
        self._df_leche = _load_sample("06_doofinder_search_leche_deslactosada_1l.json")
        self._df_ean_promo = _load_sample("07_doofinder_ean_and_promo.json")
        self._gql_leche = _load_sample("02_graphql_search_leche_deslactosada_1l.json")
        self._gql_ean_promo = _load_sample("03_graphql_ean_and_promo_sku.json")
        self._gql_agg = _load_sample("04_graphql_aggregations_brands.json")
        self._domiciles = _load_sample("08_domiciles_cities_and_neighborhoods.json")

        self.catalog_prices: dict[str, tuple[str, int, str]] = {
            "7702129004985SIX": (
                "Leche Colanta Deslactosada Semidescremada Bolsa x 1000ml x 6 Unidades",
                31950,
                "IN_STOCK",
            ),
            "7702177024041UN": ("Leche Alqueria 1000Ml Deslactosada Facil", 5850, "IN_STOCK"),
            "7702001045556UN": ("Leche Alpina Deslactosada Bolsa x 1100ml", 7200, "IN_STOCK"),
            "9002490100490FOU": (
                "Bebida Energizante Red Bull Energy Lata x 250ml x 4 Unidades",
                26160,
                "IN_STOCK",
            ),
            "7709999000001UN": ("Producto Agotado Test", 9500, "OUT_OF_STOCK"),
            "7709999000002UN": ("Producto Stock Limitado Test", 4200, "IN_STOCK"),
            "1001": ("Leche Alquería Deslactosada 1L", 5200, "IN_STOCK"),
        }

    def for_merchant(
        self,
        merchant_id: str,
        *,
        session_key: str = "default",
    ) -> FakeVaquitaHttpClient:
        key = (merchant_id, session_key)
        if key not in self.clients:
            self.clients[key] = FakeVaquitaHttpClient(self)
        return self.clients[key]

    async def close_merchant(self, merchant_id: str) -> None:
        for k in [key for key in self.clients if key[0] == merchant_id]:
            self.clients.pop(k, None)

    async def close_all(self) -> None:
        self.clients.clear()

    def dispatch(self, method: str, url: str, kwargs: dict[str, object]) -> FakeResponse:
        if "doofinder.com" in url:
            if self.doofinder_status >= 400:
                return FakeResponse(self.doofinder_status, {"error": "unavailable"}, url=url)
            if self.corrupt_search:
                return FakeResponse(200, {"unexpected": "shape"}, url=url)
            params = kwargs.get("params")
            query = str(params.get("query", "")) if isinstance(params, Mapping) else ""
            if query == "7702177024041":
                return FakeResponse(
                    200,
                    {"results": self._df_ean_promo["ean_7702177024041"]["results"]},
                    url=url,
                )
            if query == "9002490100490FOU":
                return FakeResponse(
                    200,
                    {"results": self._df_ean_promo["promo_9002490100490FOU"]["results"]},
                    url=url,
                )
            return FakeResponse(
                200,
                {"results": self._df_leche["results_sample_5"]},
                url=url,
            )

        if url.endswith("/rest/V1/domiciles/mine/get-cities"):
            return FakeResponse(200, self._domiciles["get_cities"]["response"], url=url)

        if url.endswith("/rest/V1/domiciles/mine/get-neighborhoods"):
            body = kwargs.get("json")
            city_id = str(body.get("cityId", "")) if isinstance(body, Mapping) else ""
            if city_id == "5":
                return FakeResponse(
                    200,
                    self._domiciles["get_neighborhoods_city_5_belen"]["response"],
                    url=url,
                )
            if city_id == "11":
                return FakeResponse(
                    200,
                    self._domiciles["get_neighborhoods_city_11_poblado"]["response"],
                    url=url,
                )
            return FakeResponse(200, [], url=url)

        if url.endswith("/graphql"):
            return self._handle_graphql(kwargs, url)

        return FakeResponse(404, {"message": "Not found"}, url=url)

    def _cart_payload(self) -> dict[str, Any]:
        subtotal = sum(it["prices"]["row_total"]["value"] for it in self.cart_items)
        return {
            "id": self.cart_id,
            "items": list(self.cart_items),
            "prices": {"subtotal_excluding_tax": {"value": subtotal, "currency": "COP"}},
        }

    def _handle_graphql(self, kwargs: dict[str, object], url: str) -> FakeResponse:
        if self.graphql_status >= 400:
            hdrs: dict[str, str] = {}
            if self.graphql_retry_after is not None:
                hdrs["Retry-After"] = self.graphql_retry_after
            return FakeResponse(
                self.graphql_status,
                {"errors": [{"message": f"HTTP {self.graphql_status}"}]},
                url=url,
                headers=hdrs,
            )
        body = kwargs.get("json")
        if not isinstance(body, Mapping):
            return FakeResponse(400, {"errors": [{"message": "Missing body"}]}, url=url)
        query = str(body.get("query") or "")
        variables = body.get("variables")
        vars_map = variables if isinstance(variables, Mapping) else {}

        if "generateCustomerToken" in query:
            if self.login_captcha:
                return FakeResponse(
                    200,
                    {
                        "errors": [
                            {
                                "message": "Incorrect CAPTCHA",
                                "extensions": {"category": "graphql-authentication"},
                            }
                        ]
                    },
                    url=url,
                )
            if self.login_failures_remaining > 0:
                self.login_failures_remaining -= 1
                return FakeResponse(
                    200,
                    {
                        "errors": [
                            {
                                "message": "The account sign-in was incorrect.",
                                "extensions": {"category": "graphql-authentication"},
                            }
                        ]
                    },
                    url=url,
                )
            return FakeResponse(
                200,
                {"data": {"generateCustomerToken": {"token": "fake-jwt-token"}}},
                url=url,
            )

        if "customer {" in query and "orders(" in query:
            orders_payload = [
                {
                    "id": "1001",
                    "number": "VQ-2026-001",
                    "order_date": "2026-11-15 10:30:00",
                    "status": "complete",
                    "total": {"grand_total": {"value": 19700, "currency": "COP"}},
                    "items": [
                        {
                            "product_name": "Leche Alqueria 1000Ml Deslactosada Facil",
                            "product_sku": "7702177024041UN",
                            "quantity_ordered": 2,
                            "product_sale_price": {"value": 5850, "currency": "COP"},
                        }
                    ],
                },
                {
                    "id": "998",
                    "number": "VQ-2026-000",
                    "order_date": "2026-10-01 09:00:00",
                    "status": "complete",
                    "total": {"grand_total": {"value": 15000, "currency": "COP"}},
                    "items": [
                        {
                            "product_name": "Menudencia Fina Paulandia Bandeja Kilo",
                            "product_sku": "2955650KG",
                            "quantity_ordered": 1,
                            "product_sale_price": {"value": 10200, "currency": "COP"},
                        }
                    ],
                },
            ]
            return FakeResponse(
                200,
                {
                    "data": {
                        "customer": {
                            "orders": {
                                "total_count": 2,
                                "page_info": {"current_page": 1, "total_pages": 1},
                                "items": orders_payload,
                            }
                        }
                    }
                },
                url=url,
            )

        if "customerCart" in query:
            return FakeResponse(200, {"data": {"customerCart": self._cart_payload()}}, url=url)

        if "addProductsToCart" in query:
            to_add = vars_map.get("cartItems")
            if isinstance(to_add, list):
                for entry in to_add:
                    sku = str(entry["sku"])
                    qty = int(entry["quantity"])
                    name, price, _ = self.catalog_prices.get(sku, (f"SKU {sku}", 5000, "IN_STOCK"))
                    existing = next(
                        (it for it in self.cart_items if it["product"]["sku"] == sku),
                        None,
                    )
                    if existing is not None:
                        existing["quantity"] += qty
                        existing["prices"]["row_total"]["value"] = existing["quantity"] * price
                    else:
                        self.cart_items.append(
                            {
                                "uid": f"uid-{sku}",
                                "quantity": qty,
                                "product": {"sku": sku, "name": name},
                                "prices": {
                                    "price": {"value": price, "currency": "COP"},
                                    "row_total": {"value": qty * price, "currency": "COP"},
                                },
                            }
                        )
            return FakeResponse(
                200,
                {"data": {"addProductsToCart": {"cart": self._cart_payload(), "user_errors": []}}},
                url=url,
            )

        if "removeItemFromCart" in query:
            uid = str(vars_map.get("cartItemUid") or "")
            self.cart_items = [it for it in self.cart_items if it["uid"] != uid]
            return FakeResponse(
                200,
                {"data": {"removeItemFromCart": {"cart": self._cart_payload()}}},
                url=url,
            )

        if "ProductsBySkus" in query:
            skus = vars_map.get("skus")
            items_out: list[dict[str, Any]] = []
            if isinstance(skus, list):
                for raw_sku in skus:
                    sku = str(raw_sku)
                    if sku not in self.catalog_prices:
                        continue
                    name, price, stock = self.catalog_prices[sku]
                    only_x = 2 if sku == "7709999000002UN" else None
                    items_out.append(
                        {
                            "id": 1,
                            "sku": sku,
                            "name": name,
                            "stock_status": stock,
                            "only_x_left_in_stock": only_x,
                            "price_range": {
                                "minimum_price": {
                                    "regular_price": {"value": price, "currency": "COP"},
                                    "final_price": {"value": price, "currency": "COP"},
                                }
                            },
                        }
                    )
            return FakeResponse(200, {"data": {"products": {"items": items_out}}}, url=url)

        if "SearchProducts" in query:
            if self.corrupt_search:
                return FakeResponse(
                    200,
                    {"data": {"products": {"items": [{"bad": True}]}}},
                    url=url,
                )
            term = str(vars_map.get("search") or "")
            if term == "7702177024041":
                items = self._gql_ean_promo["ean_search_7702177024041"]["items"]
                aggs = self._gql_agg["products"]["aggregations"]
                return FakeResponse(
                    200,
                    {
                        "data": {
                            "products": {
                                "total_count": 1,
                                "aggregations": aggs,
                                "items": items,
                            }
                        }
                    },
                    url=url,
                )
            return FakeResponse(
                200,
                {
                    "data": {
                        "products": {
                            "total_count": self._gql_leche["products"]["total_count"],
                            "aggregations": self._gql_agg["products"]["aggregations"],
                            "items": self._gql_leche["products"]["items"],
                        }
                    }
                },
                url=url,
            )

        return FakeResponse(
            400,
            {"errors": [{"message": f"Unhandled GraphQL: {query[:60]}"}]},
            url=url,
        )


@pytest.fixture
def fake_factory() -> FakeVaquitaSessionFactory:
    return FakeVaquitaSessionFactory()


@pytest.fixture
def vaquita_adapter(fake_factory: FakeVaquitaSessionFactory) -> VaquitaAdapter:
    return VaquitaAdapter(
        fake_factory,
        email=RedactedSecret("owner@example.com"),
        password=RedactedSecret("super-secret-pass"),
        bearer_token=RedactedSecret("preauthenticated-token"),
    )


class TestVaquitaAdapterContract(MerchantAdapterContractTests):
    """Run WP1 MerchantAdapterContractTests directly against VaquitaAdapter."""

    @pytest.fixture
    def adapter(self, vaquita_adapter: VaquitaAdapter) -> MerchantAdapter:
        return vaquita_adapter

    @pytest.fixture
    def include_policy(self, now_utc: datetime) -> CartPolicyChoice:
        return CartPolicyChoice(
            merchant_id="vaquita",
            policy="include",
            decided_at=now_utc,
            confirmed_by_owner=True,
        )


def test_extract_ean_from_sku() -> None:
    assert extract_ean_from_sku("7702177024041UN") == "7702177024041"
    assert extract_ean_from_sku("7702177024034SIX") == "7702177024034"
    assert extract_ean_from_sku("9002490100490FOU") == "9002490100490"
    assert extract_ean_from_sku("2955650KG") is None


async def test_search_doofinder_and_promo_scaling(vaquita_adapter: VaquitaAdapter) -> None:
    offers = await vaquita_adapter.search("leche deslactosada 1l", limit=5)
    assert len(offers) == 5
    first = offers[0]
    assert first.sku == "7702129004985SIX"
    assert first.ean == "7702129004985"
    assert first.brand == "COLANTA"
    assert first.price == 3_195_000
    assert first.promo is False

    ean_offers = await vaquita_adapter.search("", ean="7702177024041", limit=5)
    assert len(ean_offers) == 1
    assert ean_offers[0].sku == "7702177024041UN"
    assert ean_offers[0].price == 585_000

    promo_offers = await vaquita_adapter.search("9002490100490FOU", limit=5)
    assert len(promo_offers) == 1
    assert promo_offers[0].price == 2_616_000
    assert promo_offers[0].list_price == 3_270_000
    assert promo_offers[0].promo is True


async def test_search_falls_back_to_graphql_when_doofinder_down(
    fake_factory: FakeVaquitaSessionFactory,
    vaquita_adapter: VaquitaAdapter,
) -> None:
    fake_factory.doofinder_status = 503
    offers = await vaquita_adapter.search("leche deslactosada 1l", limit=5)
    assert len(offers) == 5
    first = offers[0]
    assert first.sku == "7702177024041UN"
    assert first.ean == "7702177024041"
    assert first.brand == "ALQUERIA"
    assert first.price == 585_000

    ean_offers = await vaquita_adapter.search("", ean="7702177024041", limit=5)
    assert len(ean_offers) == 1
    assert ean_offers[0].sku == "7702177024041UN"
    assert ean_offers[0].price == 585_000
    assert (
        ean_offers[0].url
        == "https://vaquitaexpress.com.co/leche-alqueria-1000ml-deslactosada-facil.html"
    )


async def test_availability_zone_coverage_and_stock_contrast(
    fake_factory: FakeVaquitaSessionFactory,
    vaquita_adapter: VaquitaAdapter,
) -> None:
    poblado = Address(
        postal_code="050021",
        country="COL",
        city="Medellín",
        neighborhood="El Poblado",
    )
    belen = Address(postal_code="050030", country="COL", city="Sector Belén", neighborhood="Fátima")
    bogota = Address(postal_code="110111", country="COL", city="Bogotá", neighborhood="Chapinero")
    bello = Address(postal_code="051050", country="COL", city="Bello", neighborhood="Andalucía")
    unknown_neigh = Address(
        postal_code="050021",
        country="COL",
        city="Medellín",
        neighborhood="Barrio Inexistente",
    )

    items = [
        QtySku(sku="7702177024041UN", qty=1),
        QtySku(sku="7709999000001UN", qty=1),
        QtySku(sku="7709999000002UN", qty=5),
        QtySku(sku="MISSING-SKU", qty=1),
    ]
    res_poblado = await vaquita_adapter.check_availability(items, poblado)
    assert [r.deliverable for r in res_poblado] == [True, False, False, False]
    assert [r.reason for r in res_poblado] == [
        None,
        "out_of_stock",
        "exceeds_max_qty",
        "sku_not_found",
    ]
    assert res_poblado[2].max_qty == 2

    res_belen = await vaquita_adapter.check_availability(
        [QtySku(sku="7702177024041UN", qty=1)],
        belen,
    )
    assert res_belen[0].deliverable is True

    for uncovered in (bogota, bello, unknown_neigh):
        res_out = await vaquita_adapter.check_availability(
            [QtySku(sku="7702177024041UN", qty=1)],
            uncovered,
        )
        assert res_out[0].deliverable is False
        assert res_out[0].reason == "outside_coverage_zone"

    # INV-2: no cart mutation calls were made during check_availability
    gql_queries: list[str] = []
    for _, _, kw in fake_factory.recorded_requests:
        body = kw.get("json")
        if isinstance(body, Mapping):
            gql_queries.append(str(body.get("query", "")))
    assert not any("addProductsToCart" in q or "removeItemFromCart" in q for q in gql_queries)


async def test_estimate_shipping_flat_fee_and_min_order(
    vaquita_adapter: VaquitaAdapter,
    sample_address: Address,
) -> None:
    quote = await vaquita_adapter.estimate_shipping(
        [QtySku(sku="7702177024041UN", qty=2)],
        sample_address,
    )
    ensure_money(quote.subtotal)
    ensure_money(quote.fee)
    assert quote.subtotal == 1_170_000
    assert quote.fee == 800_000
    assert quote.min_order == 3_000_000
    assert quote.free_over is None

    bogota = Address(postal_code="110111", country="COL", city="Bogotá", neighborhood="Chapinero")
    with pytest.raises(Unavailable):
        await vaquita_adapter.estimate_shipping([QtySku(sku="7702177024041UN", qty=1)], bogota)


async def test_orders_and_login_guard_inv5(fake_factory: FakeVaquitaSessionFactory) -> None:
    # Two failed logins trigger LoginLockoutError (INV-5)
    fake_factory.login_failures_remaining = 3
    guarded = VaquitaAdapter(
        fake_factory,
        email=RedactedSecret("owner@example.com"),
        password=RedactedSecret("wrong"),
    )
    with pytest.raises(AuthError):
        await guarded.login()
    with pytest.raises(LoginLockoutError):
        await guarded.login()

    # Captcha immediately locks out
    fake_factory.login_captcha = True
    captcha_adapter = VaquitaAdapter(
        fake_factory,
        email=RedactedSecret("owner@example.com"),
        password=RedactedSecret("pass"),
    )
    with pytest.raises(LoginLockoutError):
        await captcha_adapter.login()

    # Successful login + get_orders
    fake_factory.login_captcha = False
    fake_factory.login_failures_remaining = 0
    authed = VaquitaAdapter(
        fake_factory,
        email=RedactedSecret("owner@example.com"),
        password=RedactedSecret("correct"),
    )
    all_orders = await authed.get_orders()
    assert len(all_orders) == 2
    assert all_orders[0].external_id == "VQ-2026-001"
    assert all_orders[0].total == 1_970_000
    assert all_orders[0].lines[0].ean == "7702177024041"
    assert all_orders[0].lines[0].unit_price == 585_000

    recent = await authed.get_orders(since=date(2026, 11, 1))
    assert [o.external_id for o in recent] == ["VQ-2026-001"]


async def test_rate_limited_429_handling(
    fake_factory: FakeVaquitaSessionFactory,
    vaquita_adapter: VaquitaAdapter,
) -> None:
    # Doofinder 429 falls back cleanly to Magento GraphQL
    fake_factory.doofinder_status = 429
    offers = await vaquita_adapter.search("leche deslactosada 1l", limit=5)
    assert len(offers) == 5

    # GraphQL 429 raises typed RateLimited with parsed Retry-After header
    fake_factory.graphql_status = 429
    fake_factory.graphql_retry_after = "45"
    with pytest.raises(RateLimited) as exc_info:
        await vaquita_adapter.search("leche deslactosada 1l", limit=5)
    assert exc_info.value.retry_after_seconds == 45.0


async def test_dual_approved_add_snapshot_and_restore(
    fake_factory: FakeVaquitaSessionFactory,
) -> None:
    adapter = VaquitaAdapter(
        fake_factory,
        bearer_token=RedactedSecret("tok"),
    )
    # Seed pre-existing cart with two rows for the same SKU (multi-UID restore)
    fake_factory.cart_items = [
        {
            "uid": "uid-seed-1",
            "quantity": 1,
            "product": {
                "sku": "7702001045556UN",
                "name": "Leche Alpina Deslactosada Bolsa x 1100ml",
            },
            "prices": {
                "price": {"value": 7200, "currency": "COP"},
                "row_total": {"value": 7200, "currency": "COP"},
            },
        },
        {
            "uid": "uid-seed-2",
            "quantity": 1,
            "product": {
                "sku": "7702001045556UN",
                "name": "Leche Alpina Deslactosada Bolsa x 1100ml",
            },
            "prices": {
                "price": {"value": 7200, "currency": "COP"},
                "row_total": {"value": 7200, "currency": "COP"},
            },
        },
    ]
    before = await adapter.snapshot_cart()
    assert len(before.items) == 2

    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    plan_item = PlanItem(
        demand_id="d1",
        grocy_product_id=1,
        sku="7702177024041UN",
        name="Leche Alqueria 1000Ml Deslactosada Facil",
        qty=2,
        unit_price=585_000,
        unit_price_norm=585_000,
        norm_unit="L",
        line_total=1_170_000,
        match_level="ean",
        substitution=False,
        observed_at=now,
    )
    mp = MerchantPlan(
        merchant="vaquita",
        subtotal=1_170_000,
        shipping_fee=800_000,
        items=(plan_item,),
    )
    bhash = compute_basket_hash((mp,))
    plan = PurchasePlan(
        quote_id="q-vq-1",
        generated_at=now,
        total=1_970_000,
        basket_hash=bhash,
        max_total=1_970_000,
        per_merchant=(mp,),
    )
    approval = PlanApproval(
        quote_id="q-vq-1",
        basket_hash=bhash,
        max_total=1_970_000,
        approved_at=now,
        approved=True,
    )
    replace_policy = CartPolicyChoice(
        merchant_id="vaquita",
        policy="replace",
        decided_at=now,
        snapshot=before,
        removed_items_confirmed=before.items,
        confirmed_by_owner=True,
    )

    # WP1 execute_guarded_add_to_cart rejects missing approval and works when approved
    with pytest.raises(PlanApprovalRequiredError):
        await execute_guarded_add_to_cart(
            adapter,
            items=[QtySku(sku="7702177024041UN", qty=2)],
            plan=plan,
            policy_choice=replace_policy,
            plan_approval=None,
        )

    updated = await execute_guarded_add_to_cart(
        adapter,
        items=[QtySku(sku="7702177024041UN", qty=2)],
        plan=plan,
        policy_choice=replace_policy,
        plan_approval=approval,
    )
    assert len(updated.items) == 1
    assert updated.items[0].sku == "7702177024041UN"
    assert updated.items[0].qty == 2

    # restore_cart removes new item and restores prior snapshot items
    await adapter.restore_cart(before)
    restored = await adapter.read_cart()
    assert len(restored.items) == 1
    assert restored.items[0].sku == "7702001045556UN"
    assert restored.items[0].qty == 2

    # Multi-UID removal check: clearing to empty removes all rows even with duplicate SKU UIDs
    fake_factory.cart_items = [
        {
            "uid": "uid-dup-1",
            "quantity": 1,
            "product": {"sku": "7702001045556UN", "name": "Leche Alpina"},
            "prices": {
                "price": {"value": 7200, "currency": "COP"},
                "row_total": {"value": 7200, "currency": "COP"},
            },
        },
        {
            "uid": "uid-dup-2",
            "quantity": 1,
            "product": {"sku": "7702001045556UN", "name": "Leche Alpina"},
            "prices": {
                "price": {"value": 7200, "currency": "COP"},
                "row_total": {"value": 7200, "currency": "COP"},
            },
        },
    ]
    empty_snap = CartSnapshot(
        merchant_id="vaquita",
        captured_at=now,
        items=(),
        subtotal=0,
        snapshot_id="empty",
    )
    await adapter.restore_cart(empty_snap)
    assert (await adapter.read_cart()).is_empty


async def test_canary_drift_and_denylist_enforcement(
    fake_factory: FakeVaquitaSessionFactory,
    vaquita_adapter: VaquitaAdapter,
) -> None:
    assert_adapter_has_no_place_order(vaquita_adapter)
    assert vaquita_adapter.capabilities() == AdapterCapabilities(
        get_orders=CapabilityMode.API,
        search=CapabilityMode.API,
        check_availability=CapabilityMode.API,
        add_to_cart=CapabilityMode.API,
        estimate_shipping=CapabilityMode.SCRIPT,
    )
    assert await vaquita_adapter.health_canary() is True

    fake_factory.corrupt_search = True
    with pytest.raises(SchemaDrift):
        await vaquita_adapter.health_canary()

    # INV-1: checkout/payment URLs and raw GraphQL mutation payloads blocked before transport
    recorded_before = len(fake_factory.recorded_requests)
    for forbidden in (
        "https://vaquitaexpress.com.co/checkout/",
        "https://vaquitaexpress.com.co/checkout/onepage/saveOrder",
        "https://vaquitaexpress.com.co/rest/V1/carts/mine/payment-information",
        "https://vaquitaexpress.com.co/graphql?mutation=placeOrder",
    ):
        with pytest.raises(OrderPlacementDisabledError):
            await vaquita_adapter._request("POST", forbidden)
    for forbidden_gql in (
        'mutation { placeOrder(input: {cart_id: "1"}) { order { order_number } } }',
        'mutation {\n  setPaymentMethodOnCart(input: {cart_id: "1"}) { cart { id } }\n}',
        'mutation { createBraintreeClientToken }',
    ):
        with pytest.raises(OrderPlacementDisabledError):
            await vaquita_adapter._graphql(forbidden_gql)
    assert len(fake_factory.recorded_requests) == recorded_before


@pytest.mark.live
@pytest.mark.skipif(not is_live_tests_enabled(), reason="Live tests require GROCERY_LIVE=1")
async def test_vaquita_live_readonly_smoke() -> None:
    """Placeholder gated live read-only test hook (search + domiciles coverage)."""
    pytest.skip("Wire central ManagedHttpSessionFactory in WP6/integration live harness")


@pytest.mark.live_cart
@pytest.mark.skipif(
    not is_live_cart_tests_enabled(),
    reason="Live cart tests require GROCERY_LIVE_CART=1",
)
async def test_vaquita_live_cart_smoke() -> None:
    """Placeholder gated live cart snapshot/add/restore hook (INV-2)."""
    pytest.skip("Wire central ManagedHttpSessionFactory + owner approval in live harness")
