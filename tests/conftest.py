"""Shared deterministic pytest fixtures for unit and contract suites."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from custom_components.grocery_hub.core import (
    Address,
    CartItem,
    CartPolicyChoice,
    CartSnapshot,
    MerchantPlan,
    MockDialogChannel,
    MockMerchantAdapter,
    Offer,
    Order,
    OrderLine,
    PlanApproval,
    PlanItem,
    PurchasePlan,
    compute_basket_hash,
)


@pytest.fixture
def now_utc() -> datetime:
    """Fixed deterministic UTC timestamp."""
    return datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)


@pytest.fixture
def sample_address() -> Address:
    """Public Colombian postal code fixture without personal street data."""
    return Address(
        postal_code="050021",
        country="COL",
        city="Medellín",
        neighborhood="El Poblado",
    )


@pytest.fixture
def sample_offers(now_utc: datetime) -> list[Offer]:
    """Deterministic Colombian grocery offers in COP centavos."""
    return [
        Offer(
            merchant_id="mock_exito",
            sku="1001",
            ean="7702001053216",
            name="Leche Alquería Deslactosada 1L",
            brand="Alquería",
            pack_qty=1.0,
            pack_unit="L",
            price=520_000,
            list_price=580_000,
            promo=True,
            unit_price_norm=520_000,
            norm_unit="L",
            url="https://www.exito.com/leche-alqueria-1001/p",
            seller="1",
            observed_at=now_utc,
        ),
        Offer(
            merchant_id="mock_exito",
            sku="1002",
            ean="7702001099999",
            name="Arroz Diana 1kg",
            brand="Diana",
            pack_qty=1000.0,
            pack_unit="g",
            price=450_000,
            list_price=450_000,
            promo=False,
            unit_price_norm=45_000,
            norm_unit="100g",
            seller="1",
            observed_at=now_utc,
        ),
        Offer(
            merchant_id="mock_exito",
            sku="9999",
            ean="7709999999999",
            name="Helado Artesanal Fragil 500ml",
            brand="Artesanal",
            pack_qty=500.0,
            pack_unit="ml",
            price=1_800_000,
            promo=False,
            seller="1",
            observed_at=now_utc,
        ),
    ]


@pytest.fixture
def sample_orders(now_utc: datetime) -> list[Order]:
    """Deterministic historical order fixture."""
    return [
        Order(
            merchant_id="mock_exito",
            external_id="ORD-2026-001",
            placed_at=now_utc,
            total=1_040_000,
            status="delivered",
            lines=(
                OrderLine(
                    sku="1001",
                    ean="7702001053216",
                    name="Leche Alquería Deslactosada 1L",
                    qty=2,
                    unit_price=520_000,
                    line_total=1_040_000,
                    seller="1",
                ),
            ),
        )
    ]


@pytest.fixture
def mock_adapter(
    sample_offers: list[Offer],
    sample_orders: list[Order],
) -> MockMerchantAdapter:
    """Configured MockMerchantAdapter with an undeliverable SKU and seeded catalog."""
    return MockMerchantAdapter(
        id="mock_exito",
        offers=sample_offers,
        orders=sample_orders,
        undeliverable_skus={"9999": "cannotBeDelivered"},
        shipping_fee=600_000,
        free_over=10_000_000,
        min_order=1_000_000,
    )


@pytest.fixture
def mock_dialog() -> MockDialogChannel:
    """Deterministic MockDialogChannel fixture."""
    return MockDialogChannel()


@pytest.fixture
def sample_purchase_plan(now_utc: datetime) -> PurchasePlan:
    """Valid PurchasePlan with canonical basket_hash."""
    merchant_plan = MerchantPlan(
        merchant="mock_exito",
        subtotal=1_040_000,
        shipping_fee=600_000,
        eta="Mañana 08:00-12:00",
        free_shipping_gap=8_960_000,
        items=(
            PlanItem(
                demand_id="d1",
                grocy_product_id=10,
                sku="1001",
                name="Leche Alquería Deslactosada 1L",
                qty=2,
                unit_price=520_000,
                unit_price_norm=520_000,
                norm_unit="L",
                line_total=1_040_000,
                match_level="exact_sku",
                substitution=False,
                observed_at=now_utc,
                seller="1",
            ),
        ),
    )
    per_merchant = (merchant_plan,)
    basket_hash = compute_basket_hash(per_merchant)
    total = 1_640_000
    return PurchasePlan(
        quote_id="quote-001",
        generated_at=now_utc,
        total=total,
        basket_hash=basket_hash,
        max_total=total,
        per_merchant=per_merchant,
    )


@pytest.fixture
def sample_approval(
    sample_purchase_plan: PurchasePlan,
    now_utc: datetime,
) -> PlanApproval:
    """Valid PlanApproval matching sample_purchase_plan."""
    return PlanApproval(
        quote_id=sample_purchase_plan.quote_id,
        basket_hash=sample_purchase_plan.basket_hash,
        max_total=sample_purchase_plan.max_total,
        approved_at=now_utc,
        approved=True,
    )


@pytest.fixture
def existing_cart_snapshot(now_utc: datetime) -> CartSnapshot:
    """Non-empty pre-existing cart snapshot for INV-2 tests."""
    item = CartItem(
        sku="1002",
        name="Arroz Diana 1kg",
        qty=1,
        unit_price=450_000,
        line_total=450_000,
        seller="1",
        deliverable=True,
    )
    return CartSnapshot(
        merchant_id="mock_exito",
        captured_at=now_utc,
        items=(item,),
        subtotal=450_000,
        snapshot_id="snap-preexisting",
    )


@pytest.fixture
def include_policy(now_utc: datetime) -> CartPolicyChoice:
    """CartPolicyChoice allowing addition alongside existing cart."""
    return CartPolicyChoice(
        merchant_id="mock_exito",
        policy="include",
        decided_at=now_utc,
        confirmed_by_owner=True,
    )
