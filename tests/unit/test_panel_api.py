"""Unit tests for WP8 price-history GUI API, frontend bundle, and invariants (§15, AC-7)."""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from custom_components.grocery_hub.core.invariants import verify_no_homeassistant_imports
from custom_components.grocery_hub.core.models import (
    Merchant,
    MerchantPlan,
    PlanAlternative,
    PlanItem,
    PurchasePlan,
    ShippingQuote,
    compute_basket_hash,
)
from custom_components.grocery_hub.core.ratelimit import MerchantRateConfig, RateLimiter
from custom_components.grocery_hub.core.store import GroceryStore
from custom_components.grocery_hub.panel import (
    PANEL_ELEMENT_NAME,
    PANEL_FRONTEND_URL,
    PANEL_JS_PATH,
    PANEL_STATIC_URL,
    PanelRuntimeState,
    async_register_panel,
    async_unregister_panel,
    build_health_payload,
    build_mappings_payload,
    build_product_comparison_payload,
    build_product_history_payload,
    build_products_payload,
    build_quotes_payload,
)
from custom_components.grocery_hub.panel.api import build_panel_views

pytestmark = pytest.mark.unit

_NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _seed_store(store: GroceryStore) -> dict[str, Any]:
    """Populate GroceryStore with >=2 merchants, multi-day promos/gaps, quotes, and mappings."""
    store.upsert_merchant(
        Merchant(
            id="exito",
            name="Éxito",
            kind="vtex",
            base_url="https://www.exito.com",
            enabled=True,
        )
    )
    store.upsert_merchant(
        Merchant(
            id="d1",
            name="Tiendas D1",
            kind="vtex",
            base_url="https://www.d1.com.co",
            enabled=True,
        )
    )
    store.upsert_merchant(
        Merchant(
            id="euro",
            name="Euro Supermercados",
            kind="vtex",
            base_url="https://www.eurosupermercados.com.co",
            enabled=True,
        )
    )

    # Product 42: Leche Deslactosada 1L mapped across exito + d1 (active) and euro (pending)
    sku_exito_milk = store.upsert_sku(
        "exito",
        "EX-1001",
        "Leche Alquería Deslactosada 1L",
        ean="7702001053216",
        brand="Alquería",
        pack_qty=1.0,
        pack_unit="L",
        seen_at=_NOW - timedelta(days=120),
    )
    sku_d1_milk = store.upsert_sku(
        "d1",
        "D1-2001",
        "Leche Latti Deslactosada 900ml",
        ean="7703032107572",
        brand="Latti",
        pack_qty=900.0,
        pack_unit="ml",
        seen_at=_NOW - timedelta(days=30),
    )
    sku_euro_milk_old = store.upsert_sku(
        "euro",
        "EU-3000",
        "Leche Deslactosada Genérica 1L",
        brand="Euro",
        pack_qty=1.0,
        pack_unit="L",
        seen_at=_NOW - timedelta(days=15),
    )

    # Multi-day observations for exito milk (incl. >90d point, promo, availability gap, latest)
    store.record_price_obs(
        sku_exito_milk,
        price=400_000,
        unit_price_norm=400_000,
        norm_unit="L",
        promo=False,
        available=True,
        deliverable=True,
        source="order",
        ts=_NOW - timedelta(days=120),
    )
    store.record_price_obs(
        sku_exito_milk,
        price=500_000,
        list_price=580_000,
        unit_price_norm=500_000,
        norm_unit="L",
        promo=True,
        available=True,
        deliverable=True,
        source="search",
        ts=_NOW - timedelta(days=30),
    )
    store.record_price_obs(
        sku_exito_milk,
        price=580_000,
        list_price=580_000,
        unit_price_norm=580_000,
        norm_unit="L",
        promo=False,
        available=False,
        deliverable=False,
        source="simulation",
        ts=_NOW - timedelta(days=10),
    )
    store.record_price_obs(
        sku_exito_milk,
        price=540_000,
        list_price=580_000,
        unit_price_norm=540_000,
        norm_unit="L",
        promo=True,
        available=True,
        deliverable=True,
        source="simulation",
        ts=_NOW - timedelta(days=1),
    )

    # Multi-day observations for d1 milk (cheaper unit price per L)
    store.record_price_obs(
        sku_d1_milk,
        price=360_000,
        unit_price_norm=400_000,
        norm_unit="L",
        promo=False,
        available=True,
        deliverable=True,
        source="search",
        ts=_NOW - timedelta(days=20),
    )
    store.record_price_obs(
        sku_d1_milk,
        price=351_000,
        unit_price_norm=390_000,
        norm_unit="L",
        promo=False,
        available=True,
        deliverable=True,
        source="simulation",
        ts=_NOW - timedelta(days=1),
    )

    store.upsert_sku_map(
        42,
        "exito",
        sku_exito_milk,
        level="exact_sku",
        confirmed_by="owner",
        confirmed_at=_NOW - timedelta(days=100),
        active=True,
    )
    store.upsert_sku_map(
        42,
        "d1",
        sku_d1_milk,
        level="same_brand_other_size",
        confirmed_by="order_history",
        confirmed_at=_NOW - timedelta(days=15),
        active=True,
    )
    # Pending review mapping (active=False and no active euro mapping for product 42)
    store.upsert_sku_map(
        42,
        "euro",
        sku_euro_milk_old,
        level="substitute",
        confirmed_by="auto",
        confirmed_at=_NOW - timedelta(days=2),
        active=False,
    )

    # Product 77: Arroz Diana 1kg (cheaper at exito) + superseded inactive row
    sku_exito_rice = store.upsert_sku(
        "exito",
        "EX-7701",
        "Arroz Diana 1kg",
        ean="7702001099999",
        brand="Diana",
        pack_qty=1000.0,
        pack_unit="g",
        seen_at=_NOW - timedelta(days=10),
    )
    sku_exito_rice_old = store.upsert_sku(
        "exito",
        "EX-7700",
        "Arroz Diana 500g",
        brand="Diana",
        pack_qty=500.0,
        pack_unit="g",
        seen_at=_NOW - timedelta(days=40),
    )
    sku_d1_rice = store.upsert_sku(
        "d1",
        "D1-7701",
        "Arroz Caribe 1kg",
        brand="Caribe",
        pack_qty=1000.0,
        pack_unit="g",
        seen_at=_NOW - timedelta(days=10),
    )
    store.record_price_obs(
        sku_exito_rice,
        price=400_000,
        unit_price_norm=40_000,
        norm_unit="100g",
        available=True,
        deliverable=True,
        ts=_NOW - timedelta(days=1),
    )
    store.record_price_obs(
        sku_d1_rice,
        price=550_000,
        unit_price_norm=55_000,
        norm_unit="100g",
        available=True,
        deliverable=True,
        ts=_NOW - timedelta(days=1),
    )
    # Superseded then active on exito for product 77
    store.upsert_sku_map(
        77,
        "exito",
        sku_exito_rice_old,
        level="same_brand_other_size",
        confirmed_by="auto",
        confirmed_at=_NOW - timedelta(days=40),
        active=True,
    )
    store.upsert_sku_map(
        77,
        "exito",
        sku_exito_rice,
        level="exact_sku",
        confirmed_by="owner",
        confirmed_at=_NOW - timedelta(days=5),
        active=True,
    )
    store.upsert_sku_map(
        77,
        "d1",
        sku_d1_rice,
        level="substitute",
        confirmed_by="owner",
        confirmed_at=_NOW - timedelta(days=5),
        active=True,
    )

    # Shipping observations so single-merchant baseline is exact:
    # Multi-merchant plan: milk at d1 (2*351_000=702_000) + rice at exito (2*400_000=800_000)
    # with shipping 100_000 each -> total 1_702_000.
    # Single-merchant exito = (2 * 540_000) + (2 * 400_000) + 100_000 = 1_980_000 -> savings 278_000
    # Single-merchant d1    = (2 * 351_000) + (2 * 550_000) + 100_000 = 1_902_000 -> savings 200_000
    store.record_shipping_obs(
        ShippingQuote(
            merchant_id="exito",
            subtotal=1_000_000,
            fee=100_000,
            eta_text="Mañana 09:00",
            min_order=200_000,
            free_over=10_000_000,
            observed_at=_NOW - timedelta(hours=2),
        )
    )
    store.record_shipping_obs(
        ShippingQuote(
            merchant_id="d1",
            subtotal=1_000_000,
            fee=100_000,
            eta_text="Hoy 18:00",
            min_order=200_000,
            free_over=10_000_000,
            observed_at=_NOW - timedelta(hours=2),
        )
    )

    per_merchant = (
        MerchantPlan(
            merchant="d1",
            subtotal=702_000,
            shipping_fee=100_000,
            eta="Hoy 18:00",
            free_shipping_gap=9_298_000,
            items=(
                PlanItem(
                    demand_id="d-milk",
                    grocy_product_id=42,
                    sku="D1-2001",
                    name="Leche Latti Deslactosada 900ml",
                    qty=2,
                    unit_price=351_000,
                    unit_price_norm=390_000,
                    norm_unit="L",
                    line_total=702_000,
                    match_level="same_brand_other_size",
                    substitution=False,
                    observed_at=_NOW - timedelta(days=1),
                ),
            ),
        ),
        MerchantPlan(
            merchant="exito",
            subtotal=800_000,
            shipping_fee=100_000,
            eta="Mañana 09:00",
            free_shipping_gap=9_200_000,
            items=(
                PlanItem(
                    demand_id="d-rice",
                    grocy_product_id=77,
                    sku="EX-7701",
                    name="Arroz Diana 1kg",
                    qty=2,
                    unit_price=400_000,
                    unit_price_norm=40_000,
                    norm_unit="100g",
                    line_total=800_000,
                    match_level="exact_sku",
                    substitution=False,
                    observed_at=_NOW - timedelta(days=1),
                ),
            ),
        ),
    )
    plan = PurchasePlan(
        quote_id="q-2026-001",
        generated_at=_NOW,
        total=1_702_000,
        basket_hash=compute_basket_hash(per_merchant),
        max_total=1_736_040,
        per_merchant=per_merchant,
        alternatives=(PlanAlternative(total=1_902_000, summary="Solo d1"),),
    )
    store.save_quote(
        "q-2026-001",
        {"items": ["2 leche deslactosada", "2 arroz 1kg"]},
        plan,
        status="proposed",
        created_at=_NOW,
    )
    store.record_audit("planner", "quote_created", "Generated quote q-2026-001", ts=_NOW)

    return {
        "sku_exito_milk": sku_exito_milk,
        "sku_d1_milk": sku_d1_milk,
        "product_names": {42: "Leche Deslactosada 1L", 77: "Arroz Diana 1kg"},
    }


async def test_all_six_panel_endpoints_accuracy_and_ac7() -> None:
    with GroceryStore(":memory:") as store:
        seeded = _seed_store(store)
        product_names = seeded["product_names"]

        # Configure RateLimiter budget state
        limiter = RateLimiter(
            default_config=MerchantRateConfig(min_interval_s=0.0, daily_cap=1000),
            store=store,
            now_wall=lambda: _NOW,
        )
        async with limiter.acquire("exito"):
            await limiter.record_success("exito")
        async with limiter.acquire("d1"):
            await limiter.trip_circuit_breaker("d1", reason="cf_challenge")

        canaries = {
            "exito": {"ok": True, "status": "ok", "checked_at": _NOW, "error": None},
            "d1": {
                "ok": False,
                "status": "drift",
                "checked_at": _NOW,
                "error": "missing price field",
            },
        }

        # 1. GET /api/grocery_hub/products
        products_payload = build_products_payload(store, product_names=product_names)
        assert products_payload["total_products"] == 2
        milk = next(p for p in products_payload["products"] if p["grocy_product_id"] == 42)
        assert milk["name"] == "Leche Deslactosada 1L"
        assert milk["merchants"] == ["d1", "exito"]
        assert milk["active_sku_count"] == 2
        assert milk["pending_sku_count"] == 1
        assert milk["latest_min_price"] == 351_000
        assert milk["latest_min_price_formatted"] == "$3.510"
        assert milk["best_unit_price_norm"] == 390_000

        # 2. GET /api/grocery_hub/products/{id}/history (AC-7)
        history_payload = build_product_history_payload(
            store,
            42,
            now=_NOW,
            product_names=product_names,
        )
        assert history_payload["grocy_product_id"] == 42
        assert history_payload["summary"]["sku_count"] == 2
        assert history_payload["summary"]["promo_observations"] == 2
        assert history_payload["summary"]["availability_gap_count"] == 1

        exito_series = next(
            s for s in history_payload["series"] if s["merchant_id"] == "exito"
        )
        assert len(exito_series["series"]) == 4
        assert exito_series["series"][1]["promo"] is True
        assert exito_series["series"][2]["availability_gap"] is True
        assert exito_series["series"][2]["available"] is False
        assert exito_series["series"][2]["deliverable"] is False

        ex_stats = exito_series["stats"]
        assert ex_stats["count"] == 4
        assert ex_stats["min_price"] == 400_000
        assert ex_stats["max_price"] == 580_000
        assert ex_stats["avg_price"] == 505_000
        # 90d window excludes 120d-ago 400_000 -> [500_000, 540_000, 580_000] -> median 540_000
        assert ex_stats["median_90d"] == 540_000
        assert ex_stats["latest_price"] == 540_000
        assert ex_stats["previous_price"] == 580_000
        assert ex_stats["last_change_delta"] == -40_000
        assert ex_stats["pct_vs_median_90d"] == 0.0
        assert ex_stats["unit_price_latest"] == 540_000
        assert ex_stats["norm_unit"] == "L"
        assert isinstance(ex_stats["min_price"], int)

        # 3. GET /api/grocery_hub/products/{id}/comparison
        comp_payload = build_product_comparison_payload(
            store,
            42,
            now=_NOW,
            product_names=product_names,
        )
        assert comp_payload["best_unit_price_norm"] == 390_000
        assert comp_payload["entries"][0]["merchant_id"] == "d1"
        assert comp_payload["entries"][0]["is_best_unit_price"] is True
        assert comp_payload["entries"][1]["merchant_id"] == "exito"
        assert comp_payload["entries"][1]["pct_above_best_unit_price"] == pytest.approx(38.46)

        # 4. GET /api/grocery_hub/quotes
        quotes_payload = build_quotes_payload(store)
        assert quotes_payload["total_quotes"] == 1
        quote = quotes_payload["quotes"][0]
        assert quote["id"] == "q-2026-001"
        assert quote["total"] == 1_702_000
        assert quote["best_single_merchant"]["merchant_id"] == "d1"
        assert quote["best_single_merchant"]["total"] == 1_902_000
        assert quote["savings"] == 200_000
        assert quote["savings_formatted"] == "$2.000"
        assert quote["savings_pct"] == pytest.approx(10.52)

        # 5. GET /api/grocery_hub/mappings
        all_maps = build_mappings_payload(store, product_names=product_names)
        assert all_maps["active_count"] == 4
        assert all_maps["pending_count"] == 1
        assert all_maps["inactive_count"] == 1
        assert all_maps["resolve_service"] == "grocery_hub.resolve_mapping"

        pending_maps = build_mappings_payload(
            store, status_filter="pending", product_names=product_names
        )
        assert len(pending_maps["mappings"]) == 1
        assert pending_maps["mappings"][0]["merchant_id"] == "euro"
        assert pending_maps["mappings"][0]["pending"] is True

        # 6. GET /api/grocery_hub/health
        health_payload = build_health_payload(
            store,
            rate_limiter=limiter,
            canary_statuses=canaries,
            now=_NOW,
        )
        assert health_payload["summary"]["open_circuits"] == 1
        assert health_payload["summary"]["healthy_canaries"] == 1
        assert health_payload["summary"]["drifted_canaries"] == 1
        by_m = {m["merchant_id"]: m for m in health_payload["merchants"]}
        assert by_m["exito"]["daily_count"] == 1
        assert by_m["exito"]["circuit_state"] == "closed"
        assert by_m["exito"]["canary"]["status"] == "ok"
        assert by_m["d1"]["circuit_state"] == "open"
        assert by_m["d1"]["canary"]["status"] == "drift"
        assert len(health_payload["audit_log"]) >= 1


async def test_http_views_are_authenticated_and_serve_all_endpoints() -> None:
    with GroceryStore(":memory:") as store:
        seeded = _seed_store(store)
        state = PanelRuntimeState(
            store,
            product_names_provider=lambda: seeded["product_names"],
        )
        views = build_panel_views(lambda: state)
        assert len(views) == 6
        assert all(v.requires_auth is True for v in views)

        @dataclass
        class _FakeReq:
            query: dict[str, str]
            app: dict[str, Any]

        req = _FakeReq(query={}, app={"hass": None})
        by_name: dict[str, Any] = {v.name: v for v in views}

        prod_resp = await by_name["api:grocery_hub:products"].get(req)
        assert prod_resp["status_code"] == 200
        assert prod_resp["body"]["total_products"] == 2

        hist_resp = await by_name["api:grocery_hub:product_history"].get(req, "42")
        assert hist_resp["status_code"] == 200
        assert hist_resp["body"]["grocy_product_id"] == 42

        bad_hist = await by_name["api:grocery_hub:product_history"].get(req, "not-an-int")
        assert bad_hist["status_code"] == 400

        comp_resp = await by_name["api:grocery_hub:product_comparison"].get(req, "42")
        assert comp_resp["status_code"] == 200
        assert len(comp_resp["body"]["entries"]) == 2

        quotes_resp = await by_name["api:grocery_hub:quotes"].get(req)
        assert quotes_resp["status_code"] == 200
        assert quotes_resp["body"]["total_quotes"] == 1

        maps_resp = await by_name["api:grocery_hub:mappings"].get(
            _FakeReq(query={"status": "pending"}, app={"hass": None})
        )
        assert maps_resp["status_code"] == 200
        assert len(maps_resp["body"]["mappings"]) == 1

        health_resp = await by_name["api:grocery_hub:health"].get(req)
        assert health_resp["status_code"] == 200
        assert health_resp["body"]["summary"]["total_merchants"] == 3


def test_inv3_zero_secret_and_pii_leakage_across_all_api_responses() -> None:
    secret_tok = "super_secret_vtex_token_987654"
    secret_email = "owner.personal@example.com"
    secret_phone = "+57 310 555 1234"
    secret_street = "Calle 10 # 43A - 22 Apto 501"
    cookie_val = "VtexIdclientAutCookie_exito=eyJhbGciOiJIUzI1NiJ9.secretpayload"

    with GroceryStore(":memory:") as store:
        store.upsert_merchant(
            Merchant(
                id="exito",
                name=f"Éxito {secret_email}",
                kind="vtex",
                base_url=f"https://www.exito.com?token={secret_tok}",
                enabled=True,
            )
        )
        sku_id = store.upsert_sku(
            "exito",
            "EX-SEC",
            f"Leche {secret_street}",
            brand=f"Brand {secret_phone}",
            url=f"https://www.exito.com/p?api_key={secret_tok}",
            seen_at=_NOW,
        )
        store.record_price_obs(sku_id, price=500_000, ts=_NOW)
        store.upsert_sku_map(
            99,
            "exito",
            sku_id,
            level="exact_sku",
            confirmed_by="owner",
            confirmed_at=_NOW,
        )
        store.record_audit("auth", "login", f"Cookie: {cookie_val} user {secret_email}", ts=_NOW)

        extra = (secret_tok,)
        canaries = {
            "exito": {
                "ok": False,
                "status": "error",
                "checked_at": _NOW,
                "error": f"Authorization: Bearer {secret_tok} for {secret_phone}",
            }
        }
        names = {99: f"Leche {secret_email} {secret_street}"}

        all_payloads = [
            build_products_payload(store, product_names=names, extra_secrets=extra),
            build_product_history_payload(store, 99, product_names=names, extra_secrets=extra),
            build_product_comparison_payload(store, 99, product_names=names, extra_secrets=extra),
            build_quotes_payload(store, extra_secrets=extra),
            build_mappings_payload(store, product_names=names, extra_secrets=extra),
            build_health_payload(store, canary_statuses=canaries, extra_secrets=extra),
        ]

        serialized = json.dumps(all_payloads, ensure_ascii=False)
        for sensitive in (
            secret_tok,
            secret_email,
            "310 555 1234",
            "Calle 10 # 43A - 22",
            "eyJhbGciOiJIUzI1NiJ9.secretpayload",
        ):
            assert sensitive not in serialized


def test_frontend_bundle_has_zero_cdn_urls_and_implements_all_views() -> None:
    assert PANEL_JS_PATH.exists(), f"Missing frontend bundle at {PANEL_JS_PATH}"
    js = PANEL_JS_PATH.read_text(encoding="utf-8")

    # Zero external CDN URLs or external imports anywhere in the frontend bundle
    assert "http://" not in js
    assert "https://" not in js
    assert not re.search(r"<script\b|<link\b|@import\b", js, re.IGNORECASE)

    # Custom element definition & all 5 §15 views + SVG chart features + EN/es-CO i18n
    assert f'"{PANEL_ELEMENT_NAME}"' in js
    for required_token in (
        "explorer",
        "comparison",
        "quotes",
        "mappings",
        "health",
        "es-CO",
        "unit_price_norm",
        "promo",
        "availability_gap",
        "grocery_hub.resolve_mapping",
        "<svg",
        "<polygon",
    ):
        assert required_token in js


async def test_async_register_panel_idempotent_across_reloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    static_calls: list[Any] = []
    panel_calls: list[dict[str, Any]] = []
    removed_panels: list[str] = []
    views_registered: list[Any] = []

    @dataclass
    class _FakeStaticPathConfig:
        url_path: str
        path: str
        cache_headers: bool = True

    class _FakeHomeAssistantView:
        url: str = ""
        name: str = ""
        requires_auth: bool = True

    ha_mod = ModuleType("homeassistant")
    ha_comp_mod = ModuleType("homeassistant.components")
    ha_http_mod = ModuleType("homeassistant.components.http")
    ha_http_mod.StaticPathConfig = _FakeStaticPathConfig  # type: ignore[attr-defined]
    ha_http_mod.HomeAssistantView = _FakeHomeAssistantView  # type: ignore[attr-defined]

    ha_panel_mod = ModuleType("homeassistant.components.panel_custom")

    async def _fake_register_panel(hass: Any, **kwargs: Any) -> None:
        panel_calls.append(kwargs)

    def _fake_remove_panel(hass: Any, frontend_url_path: str) -> None:
        removed_panels.append(frontend_url_path)

    ha_panel_mod.async_register_panel = _fake_register_panel  # type: ignore[attr-defined]
    ha_panel_mod.async_remove_panel = _fake_remove_panel  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "homeassistant", ha_mod)
    monkeypatch.setitem(sys.modules, "homeassistant.components", ha_comp_mod)
    monkeypatch.setitem(sys.modules, "homeassistant.components.http", ha_http_mod)
    monkeypatch.setitem(sys.modules, "homeassistant.components.panel_custom", ha_panel_mod)

    class _FakeHttp:
        async def async_register_static_paths(self, configs: list[Any]) -> None:
            static_calls.extend(configs)

        def register_view(self, view: Any) -> None:
            views_registered.append(view)

    class _FakeHass:
        def __init__(self) -> None:
            self.data: dict[str, Any] = {}
            self.http = _FakeHttp()

    hass = _FakeHass()
    with GroceryStore(":memory:") as store1, GroceryStore(":memory:") as store2:
        state1 = await async_register_panel(hass, store1)
        # Second call (config entry reload) updates runtime state without duplicating registration
        state2 = await async_register_panel(
            hass,
            store2,
            canary_status_provider=lambda: {"exito": {"ok": True}},
        )
        assert state1 is state2
        assert state2.store is store2
        assert len(static_calls) == 1
        assert static_calls[0].url_path == PANEL_STATIC_URL
        assert Path(static_calls[0].path) == PANEL_JS_PATH
        assert len(views_registered) == 6
        assert len(panel_calls) == 1
        assert panel_calls[0]["webcomponent_name"] == PANEL_ELEMENT_NAME
        assert panel_calls[0]["frontend_url_path"] == PANEL_FRONTEND_URL
        assert panel_calls[0]["module_url"] == PANEL_STATIC_URL

        await async_unregister_panel(hass)
        assert removed_panels == [PANEL_FRONTEND_URL]

        # Re-registering after unload (options reload) must re-register the sidebar panel
        # WITHOUT re-registering static paths or HTTP views.
        await async_register_panel(hass, store2)
        assert len(static_calls) == 1
        assert len(views_registered) == 6
        assert len(panel_calls) == 2


def test_nfr3_core_still_has_zero_homeassistant_imports() -> None:
    assert verify_no_homeassistant_imports() == []
