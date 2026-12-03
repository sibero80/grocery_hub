"""Unit tests for core/store.py (§5.2, AC-7, INV-2, INV-3, INV-8)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from custom_components.grocery_hub.core.models import (
    CartItem,
    CartSnapshot,
    Merchant,
    MerchantPlan,
    Offer,
    Order,
    OrderLine,
    PlanItem,
    PurchasePlan,
    ShippingQuote,
    compute_basket_hash,
)
from custom_components.grocery_hub.core.store import SCHEMA_VERSION, GroceryStore

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


def test_migrations_idempotent_and_indexes_exist(tmp_path: Path) -> None:
    db_path = tmp_path / "grocery.db"
    with GroceryStore(db_path) as store:
        assert store.get_schema_version() == SCHEMA_VERSION
        # Second initialize() must be a safe no-op
        assert store.initialize() == SCHEMA_VERSION

    conn = sqlite3.connect(db_path)
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        expected_tables = {
            "merchants",
            "skus",
            "price_obs",
            "shipping_obs",
            "sku_map",
            "orders",
            "order_lines",
            "quotes",
            "cart_snapshots",
            "audit_log",
            "rate_limit_state",
            "cache_entries",
        }
        assert expected_tables.issubset(tables)

        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert "idx_price_obs_sku_ts" in indexes
        assert "idx_skus_merchant_sku" in indexes
        assert "idx_sku_map_grocy_product" in indexes
    finally:
        conn.close()


def test_merchant_and_sku_crud() -> None:
    with GroceryStore(":memory:") as store:
        m = Merchant(
            id="exito",
            name="Éxito",
            kind="vtex",
            base_url="https://www.exito.com",
            enabled=True,
        )
        store.upsert_merchant(m)
        assert store.get_merchant("exito") == m
        assert store.list_merchants(enabled_only=True) == [m]

        store.upsert_merchant(
            Merchant(
                id="vaquita",
                name="La Vaquita",
                kind="web",
                base_url="https://vaquitaexpress.com.co",
                enabled=False,
            )
        )
        assert [x.id for x in store.list_merchants(enabled_only=True)] == ["exito"]
        assert [x.id for x in store.list_merchants()] == ["exito", "vaquita"]

        t0 = datetime(2026, 12, 1, 6, 0, tzinfo=UTC)
        sku_id = store.upsert_sku(
            "exito",
            "1001",
            "Leche Deslactosada 1L",
            ean="7702001053216",
            brand="Alquería",
            pack_qty=1.0,
            pack_unit="L",
            seen_at=t0,
        )
        rec = store.get_sku_by_merchant_sku("exito", "1001")
        assert rec is not None
        assert rec.id == sku_id
        assert rec.brand == "Alquería"


def test_record_price_obs_change_only_and_24h_heartbeat() -> None:
    t0 = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    with GroceryStore(":memory:") as store:
        sku_id = store.upsert_sku("exito", "1001", "Leche 1L", seen_at=t0)

        # Initial observation always recorded
        obs1 = store.record_price_obs(
            sku_id,
            price=520_000,
            list_price=580_000,
            promo=True,
            unit_price_norm=520_000,
            norm_unit="L",
            available=True,
            deliverable=True,
            ts=t0,
        )
        assert obs1 is not None

        # Identical values 2 hours later -> skipped
        obs_dup = store.record_price_obs(
            sku_id,
            price=520_000,
            list_price=580_000,
            promo=True,
            unit_price_norm=520_000,
            norm_unit="L",
            available=True,
            deliverable=True,
            ts=t0 + timedelta(hours=2),
        )
        assert obs_dup is None

        # Identical values 23h59m59s later -> still skipped
        obs_before_heartbeat = store.record_price_obs(
            sku_id,
            price=520_000,
            list_price=580_000,
            promo=True,
            available=True,
            deliverable=True,
            ts=t0 + timedelta(hours=23, minutes=59, seconds=59),
        )
        assert obs_before_heartbeat is None

        # Identical values >= 24h later -> heartbeat written!
        obs_heartbeat = store.record_price_obs(
            sku_id,
            price=520_000,
            list_price=580_000,
            promo=True,
            unit_price_norm=520_000,
            norm_unit="L",
            available=True,
            deliverable=True,
            ts=t0 + timedelta(hours=24),
        )
        assert obs_heartbeat is not None

        # Price change 1 hour after heartbeat -> written immediately
        obs_price_change = store.record_price_obs(
            sku_id,
            price=550_000,
            list_price=580_000,
            promo=True,
            available=True,
            deliverable=True,
            ts=t0 + timedelta(hours=25),
        )
        assert obs_price_change is not None

        # Deliverability change 1 hour later -> written immediately
        obs_deliv_change = store.record_price_obs(
            sku_id,
            price=550_000,
            list_price=580_000,
            promo=True,
            available=True,
            deliverable=False,
            ts=t0 + timedelta(hours=26),
        )
        assert obs_deliv_change is not None

        history = store.get_price_history(sku_id)
        assert len(history) == 4
        assert [h.price for h in history] == [520_000, 520_000, 550_000, 550_000]
        assert history[-1].deliverable is False


def test_price_history_stats_median_90d_and_comparison() -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    with GroceryStore(":memory:") as store:
        sku_id = store.upsert_sku("exito", "1001", "Leche 1L", brand="Alquería")
        # Out-of-window observation (120 days ago) should affect min/max/avg, NOT 90d median
        store.record_price_obs(sku_id, price=300_000, ts=now - timedelta(days=120))
        store.record_price_obs(sku_id, price=500_000, ts=now - timedelta(days=30))
        store.record_price_obs(sku_id, price=600_000, ts=now - timedelta(days=10))
        store.record_price_obs(sku_id, price=550_000, ts=now - timedelta(days=1))

        stats = store.get_price_stats(sku_id, now=now)
        assert stats is not None
        assert stats.count == 4
        assert stats.min_price == 300_000
        assert stats.max_price == 600_000
        assert stats.avg_price == 487_500
        assert stats.median_90d == 550_000  # median of [500_000, 550_000, 600_000]
        assert stats.latest_price == 550_000
        assert stats.previous_price == 600_000
        assert stats.pct_vs_median_90d == 0.0
        assert isinstance(stats.min_price, int)
        assert isinstance(stats.median_90d, int)

        series = store.get_price_series(sku_id)
        assert len(series) == 4
        assert series[-1]["price"] == 550_000

        store.upsert_sku_map(
            grocy_product_id=42,
            merchant_id="exito",
            sku_id=sku_id,
            level="exact_sku",
            confirmed_by="owner",
            confirmed_at=now,
        )
        comparison = store.get_product_price_comparison(42)
        assert len(comparison) == 1
        assert comparison[0].merchant_id == "exito"
        assert comparison[0].latest_obs is not None
        assert comparison[0].latest_obs.price == 550_000


def test_sku_map_shipping_orders_quotes_cart_snapshots_and_audit(
    now_utc: datetime,
    sample_purchase_plan: PurchasePlan,
) -> None:
    with GroceryStore(":memory:") as store:
        sku1 = store.upsert_sku("exito", "1001", "Leche 1L")
        sku2 = store.upsert_sku("exito", "1002", "Leche 900ml")
        map1 = store.upsert_sku_map(
            10,
            "exito",
            sku1,
            level="exact_sku",
            confirmed_by="auto",
            confirmed_at=now_utc,
        )
        # Re-mapping same product+merchant to sku2 deactivates map1
        map2 = store.upsert_sku_map(
            10,
            "exito",
            sku2,
            level="same_brand_other_size",
            confirmed_by="owner",
            confirmed_at=now_utc + timedelta(minutes=5),
        )
        assert map1 != map2
        active = store.get_sku_map(10, "exito")
        assert active is not None
        assert active.sku_id == sku2
        assert active.confirmed_by == "owner"

        # Shipping obs
        store.record_shipping_obs(
            ShippingQuote(
                merchant_id="exito",
                subtotal=5_000_000,
                fee=800_000,
                eta_text="Hoy 16:00",
                min_order=2_000_000,
                free_over=10_000_000,
                observed_at=now_utc,
            )
        )
        shipping_hist = store.get_shipping_history("exito")
        assert len(shipping_hist) == 1
        assert shipping_hist[0].fee == 800_000

        # Orders (idempotent + scrubbed)
        order = Order(
            merchant_id="exito",
            external_id="ORD-99",
            placed_at=now_utc,
            total=1_040_000,
            lines=(
                OrderLine(
                    sku="1001",
                    ean="7702001053216",
                    name="Leche 1L",
                    qty=2,
                    unit_price=520_000,
                    line_total=1_040_000,
                ),
            ),
            raw_json_scrubbed='{"email":"owner@example.com","orderId":"ORD-99"}',
        )
        id_a = store.record_order(order)
        id_b = store.record_order(order)
        assert id_a == id_b
        orders = store.get_orders("exito")
        assert len(orders) == 1
        assert orders[0].raw_json_scrubbed is not None
        assert "owner@example.com" not in orders[0].raw_json_scrubbed

        # Quotes
        store.save_quote(
            sample_purchase_plan.quote_id,
            {"demands": ["leche"]},
            sample_purchase_plan,
        )
        store.update_quote_status(sample_purchase_plan.quote_id, "approved")
        q = store.get_quote(sample_purchase_plan.quote_id)
        assert q is not None
        assert q.status == "approved"
        assert q.plan.basket_hash == sample_purchase_plan.basket_hash

        # Cart snapshots (latest returned for INV-2 restore)
        snap1 = CartSnapshot(
            merchant_id="exito",
            captured_at=now_utc,
            items=(
                CartItem(
                    sku="1001",
                    name="Leche 1L",
                    qty=1,
                    unit_price=520_000,
                    line_total=520_000,
                ),
            ),
            subtotal=520_000,
            snapshot_id="s1",
        )
        snap2 = CartSnapshot(
            merchant_id="exito",
            captured_at=now_utc + timedelta(minutes=10),
            items=(
                CartItem(
                    sku="1002",
                    name="Arroz 1kg",
                    qty=2,
                    unit_price=450_000,
                    line_total=900_000,
                ),
            ),
            subtotal=900_000,
            snapshot_id="s2",
        )
        store.save_cart_snapshot(snap1)
        store.save_cart_snapshot(snap2)
        latest_snap = store.get_latest_cart_snapshot("exito")
        assert latest_snap is not None
        assert latest_snap.snapshot_id == "s2"
        assert latest_snap.subtotal == 900_000

        # Audit log redacts secrets/PII
        store.record_audit(
            "http_client",
            "http_request",
            "Authorization: Bearer super_secret_token email=user@test.co",
            ts=now_utc,
        )
        logs = store.list_audit_log(actor="http_client")
        assert len(logs) == 1
        assert "super_secret_token" not in logs[0].detail_scrubbed
        assert "user@test.co" not in logs[0].detail_scrubbed


async def test_async_wrappers_non_blocking(tmp_path: Path, now_utc: datetime) -> None:
    store = GroceryStore(tmp_path / "async.db")
    try:
        version = await store.async_initialize()
        assert version == SCHEMA_VERSION

        offer = Offer(
            merchant_id="exito",
            sku="555",
            name="Café 500g",
            price=1_850_000,
            observed_at=now_utc,
        )
        sku_id, obs_id = await store.async_record_offer(offer)
        assert obs_id is not None

        stats = await store.async_get_price_stats(sku_id, now=now_utc)
        assert stats is not None
        assert stats.latest_price == 1_850_000

        mp = MerchantPlan(
            merchant="exito",
            subtotal=1_850_000,
            shipping_fee=0,
            items=(
                PlanItem(
                    demand_id="d1",
                    sku="555",
                    name="Café 500g",
                    qty=1,
                    unit_price=1_850_000,
                    line_total=1_850_000,
                    match_level="exact_sku",
                    substitution=False,
                    observed_at=now_utc,
                ),
            ),
        )
        plan = PurchasePlan(
            quote_id="q-async",
            generated_at=now_utc,
            total=1_850_000,
            basket_hash=compute_basket_hash((mp,)),
            max_total=1_887_000,
            per_merchant=(mp,),
        )
        await store.async_save_quote("q-async", {"items": ["cafe"]}, plan)
        loaded = await store.async_get_quote("q-async")
        assert loaded is not None
        assert loaded.plan.total == 1_850_000

        await store.async_save_quote_metadata("q-async", updated_at=now_utc)
        meta = await store.async_get_quote_metadata("q-async")
        assert meta is not None
        assert meta.approval is None
    finally:
        await store.async_close()
