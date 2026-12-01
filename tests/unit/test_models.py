"""Unit tests for core/models.py serialization, immutability, and basket hashing."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime

import pytest
from custom_components.grocery_hub.core.models import (
    AdapterCapabilities,
    Address,
    Answer,
    Availability,
    CapabilityMode,
    CartItem,
    CartPolicyChoice,
    CartSnapshot,
    Demand,
    Match,
    Merchant,
    MerchantPlan,
    Offer,
    Option,
    Order,
    OrderLine,
    PlanAlternative,
    PlanApproval,
    PlanItem,
    PurchasePlan,
    QtySku,
    ShippingQuote,
    UnfulfilledItem,
    compute_basket_hash,
)

pytestmark = pytest.mark.unit


def test_offer_rejects_float_price_and_is_frozen(now_utc: datetime) -> None:
    with pytest.raises(TypeError):
        Offer(
            merchant_id="exito",
            sku="1",
            name="Leche",
            price=5000.0,  # type: ignore[arg-type]
            observed_at=now_utc,
        )

    offer = Offer(
        merchant_id="exito",
        sku="1",
        name="Leche",
        price=500_000,
        observed_at=now_utc,
    )
    with pytest.raises(FrozenInstanceError):
        offer.price = 100_000  # type: ignore[misc]

    roundtrip = Offer.from_dict(offer.to_dict())
    assert roundtrip == offer


def test_address_redacts_street_in_repr_and_hashes_deterministically() -> None:
    addr1 = Address(
        postal_code="050021",
        country="col",
        state="Antioquia",
        city="Medellín",
        neighborhood="El Poblado",
        street="Calle 10 # 43E-25 Apto 401",
        lat=6.2088,
        lon=-75.5651,
    )
    addr2 = Address(
        postal_code=" 050021 ",
        country="COL",
        state="antioquia",
        city="medellín",
        neighborhood="el poblado",
        street="calle 10 # 43e-25 apto 401",
        lat=6.2088,
        lon=-75.5651,
    )
    addr3 = Address(
        postal_code="050021",
        country="COL",
        state="Antioquia",
        city="Medellín",
        neighborhood="El Poblado",
        street="Calle 10 # 43E-25 Apto 401",
        lat=6.25,
        lon=-75.5651,
    )
    assert "Calle 10" not in repr(addr1)
    assert "6.2088" not in repr(addr1)
    assert "-75.5651" not in repr(addr1)
    assert "***REDACTED***" in repr(addr1)
    assert addr1.address_hash() == addr2.address_hash()
    assert addr1.address_hash() != addr3.address_hash()
    assert addr1.geo_coordinates_vtex() == [-75.5651, 6.2088]
    public = addr1.to_public_dict()
    assert "street" not in public
    assert "lat" not in public
    assert "lon" not in public
    assert public["postal_code"] == "050021"
    assert public["state"] == "Antioquia"
    assert Address.from_dict(
        {
            "postal_code": "050021",
            "country": "COL",
            "state": "Antioquia",
            "city": "Medellín",
            "lat": 6.2088,
            "lon": -75.5651,
        }
    ).geo_coordinates_vtex() == [-75.5651, 6.2088]


def test_compute_basket_hash_is_order_independent(now_utc: datetime) -> None:
    item_a = PlanItem(
        demand_id="d1",
        sku="A",
        name="Item A",
        qty=1,
        unit_price=100_000,
        line_total=100_000,
        match_level="exact_sku",
        substitution=False,
        observed_at=now_utc,
        seller="1",
    )
    item_b = PlanItem(
        demand_id="d2",
        sku="B",
        name="Item B",
        qty=2,
        unit_price=200_000,
        line_total=400_000,
        match_level="ean",
        substitution=False,
        observed_at=now_utc,
        seller="1",
    )
    mp1_ab = MerchantPlan(
        merchant="exito",
        subtotal=500_000,
        shipping_fee=500_000,
        items=(item_a, item_b),
    )
    mp1_ba = MerchantPlan(
        merchant="exito",
        subtotal=500_000,
        shipping_fee=500_000,
        items=(item_b, item_a),
    )
    mp2 = MerchantPlan(merchant="euro", subtotal=0, shipping_fee=0, items=())

    assert compute_basket_hash([mp1_ab, mp2]) == compute_basket_hash([mp2, mp1_ba])

    item_a_qty2 = PlanItem(
        demand_id="d1",
        sku="A",
        name="Item A",
        qty=2,
        unit_price=100_000,
        line_total=200_000,
        match_level="exact_sku",
        substitution=False,
        observed_at=now_utc,
        seller="1",
    )
    mp1_changed = MerchantPlan(
        merchant="exito",
        subtotal=600_000,
        shipping_fee=500_000,
        items=(item_a_qty2, item_b),
    )
    assert compute_basket_hash([mp1_ab]) != compute_basket_hash([mp1_changed])


def test_purchase_plan_json_roundtrip(
    sample_purchase_plan: PurchasePlan,
    now_utc: datetime,
) -> None:
    enriched = PurchasePlan(
        quote_id=sample_purchase_plan.quote_id,
        generated_at=now_utc,
        total=sample_purchase_plan.total,
        basket_hash=sample_purchase_plan.basket_hash,
        max_total=sample_purchase_plan.max_total,
        per_merchant=sample_purchase_plan.per_merchant,
        unfulfilled=(UnfulfilledItem(demand_id="d9", reason="undeliverable"),),
        alternatives=(PlanAlternative(total=1_900_000, summary="Single merchant euro"),),
        warnings=("Near free shipping threshold",),
    )
    raw = enriched.to_json()
    restored = PurchasePlan.from_json(raw)
    assert restored == enriched


def test_remaining_model_roundtrips(now_utc: datetime, sample_offers: list[Offer]) -> None:
    caps = AdapterCapabilities(
        get_orders=CapabilityMode.API,
        search=CapabilityMode.API,
        check_availability=CapabilityMode.API,
        add_to_cart=CapabilityMode.BROWSER,
        estimate_shipping=CapabilityMode.API,
    )
    assert AdapterCapabilities.from_dict(caps.to_dict()) == caps

    merchant = Merchant(id="exito", name="Éxito", kind="vtex", base_url="https://www.exito.com")
    assert Merchant.from_dict(merchant.to_dict()) == merchant

    avail = Availability(
        merchant_id="exito",
        sku="1001",
        deliverable=True,
        checked_at=now_utc,
        address_hash="abc",
        max_qty=5,
    )
    assert Availability.from_dict(avail.to_dict()) == avail

    quote = ShippingQuote(
        merchant_id="exito",
        subtotal=1_000_000,
        fee=600_000,
        observed_at=now_utc,
        eta_text="24h",
        min_order=500_000,
        free_over=10_000_000,
    )
    assert ShippingQuote.from_dict(quote.to_dict()) == quote

    demand = Demand(request_item_id="d1", raw_text="leche 1L", qty=2)
    assert Demand.from_dict(demand.to_dict()) == demand

    match = Match(
        demand_id="d1",
        offer=sample_offers[0],
        level="exact_sku",
        score=0.98,
        auto=True,
    )
    assert Match.from_dict(match.to_dict()) == match

    qty_sku = QtySku(sku="1001", qty=2, seller="1")
    assert QtySku.from_dict(qty_sku.to_dict()) == qty_sku

    order = Order(
        merchant_id="exito",
        external_id="ORD-1",
        placed_at=now_utc,
        total=520_000,
        lines=(
            OrderLine(
                sku="1001",
                name="Leche",
                qty=1,
                unit_price=520_000,
                line_total=520_000,
            ),
        ),
    )
    assert Order.from_dict(order.to_dict()) == order

    snap = CartSnapshot(
        merchant_id="exito",
        captured_at=now_utc,
        items=(
            CartItem(
                sku="1001",
                name="Leche",
                qty=1,
                unit_price=520_000,
                line_total=520_000,
            ),
        ),
        subtotal=520_000,
        snapshot_id="s1",
    )
    assert CartSnapshot.from_dict(snap.to_dict()) == snap

    policy = CartPolicyChoice(
        merchant_id="exito",
        policy="replace",
        decided_at=now_utc,
        snapshot=snap,
        removed_items_confirmed=snap.items,
        confirmed_by_owner=True,
    )
    assert CartPolicyChoice.from_dict(policy.to_dict()) == policy

    approval = PlanApproval(
        quote_id="q1",
        basket_hash="h1",
        max_total=1_000_000,
        approved_at=now_utc,
    )
    assert PlanApproval.from_dict(approval.to_dict()) == approval

    opt = Option(id="leave", label="Leave cart")
    assert Option.from_dict(opt.to_dict()) == opt

    ans = Answer(question_id="q1", value="leave", answered_at=datetime.now(tz=UTC))
    assert Answer.from_dict(ans.to_dict()) == ans


def test_cart_policy_timeout_must_be_leave(now_utc: datetime) -> None:
    with pytest.raises(ValueError, match="leave"):
        CartPolicyChoice(
            merchant_id="exito",
            policy="replace",
            decided_at=now_utc,
            timed_out=True,
        )
