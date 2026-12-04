"""Unit tests for core/matcher.py (4-stage pipeline, AC-8, Grocy proposal, WP3b bootstrap)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from custom_components.grocery_hub.core.dialog import MockDialogChannel
from custom_components.grocery_hub.core.invariants import verify_no_homeassistant_imports
from custom_components.grocery_hub.core.matcher import (
    GrocyProduct,
    InMemorySkuMapStore,
    MatcherConfig,
    ProposedGrocyProduct,
    SkuMapping,
    bootstrap_from_orders,
    match_demand,
    propose_grocy_product,
    resolve_brand_policy,
    score_offer_match,
    token_set_similarity,
)
from custom_components.grocery_hub.core.models import Demand, Offer, Order, OrderLine

pytestmark = pytest.mark.unit


def _make_offer(
    *,
    merchant_id: str = "euro",
    sku: str = "SKU1",
    name: str = "Leche Deslactosada Alpina 1000 ml",
    brand: str | None = "Alpina",
    price: int = 599_000,
    ean: str | None = None,
    now: datetime | None = None,
) -> Offer:
    return Offer(
        merchant_id=merchant_id,
        sku=sku,
        name=name,
        brand=brand,
        price=price,
        ean=ean,
        observed_at=now or datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
    )


def _milk_product() -> GrocyProduct:
    return GrocyProduct(
        id=10,
        name="Leche Deslactosada",
        brand="Alpina",
        variant="Deslactosada UHT",
        size_text="1000 ml",
        barcodes=("7702001045310",),
        category="Lacteos",
    )


def test_nfr3_no_homeassistant_imports_and_grocy_dict_loader() -> None:
    assert verify_no_homeassistant_imports() == []

    prod = GrocyProduct.from_grocy_dict(
        {
            "id": 4,
            "name": "Leche Deslactosada",
            "userfields": {
                "brand": "Alpina",
                "variant": "UHT",
                "size_text": "1000ml",
                "preferred_merchants": "euro, exito",
                "allow_substitutes": "1",
                "watch_price": "true",
            },
        },
        barcodes=["7702001045310"],
        category="Lacteos",
    )
    assert prod.id == 4
    assert prod.brand == "Alpina"
    assert prod.preferred_merchants == ("euro", "exito")
    assert prod.allow_substitutes is True
    assert prod.watch_price is True
    assert prod.barcodes == ("7702001045310",)


def test_pure_python_token_set_similarity_fallback() -> None:
    sim_exact = token_set_similarity(
        "Leche Deslactosada Alpina 1000ml",
        "LECHE ALPINA UHT DESLACTOSADA x 1000ML",
        use_rapidfuzz=False,
    )
    sim_unrelated = token_set_similarity(
        "Leche Deslactosada Alpina 1000ml",
        "Alimento Para Perro Dogourmet Cachorro Con Leche Deslactosada x 1000gr",
        use_rapidfuzz=False,
    )
    assert sim_exact >= 0.85
    assert sim_unrelated < 0.60


async def test_stage1_confirmed_sku_map_stops_early() -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    prod = _milk_product()
    demand = Demand(request_item_id="d1", grocy_product_id=10, raw_text="Leche Alpina 1L")

    store = InMemorySkuMapStore()
    store.save_mapping(
        SkuMapping(
            grocy_product_id=10,
            merchant_id="euro",
            sku="9648",
            level="same_brand_variant",
            confirmed_by="owner",
            confirmed_at=now,
            active=True,
        )
    )
    # Inactive mapping must be ignored
    store.save_mapping(
        SkuMapping(
            grocy_product_id=10,
            merchant_id="d1",
            sku="717",
            level="exact_sku",
            confirmed_by="owner",
            confirmed_at=now,
            active=False,
        )
    )

    offers = [
        _make_offer(
            merchant_id="euro",
            sku="9648",
            name="Producto Promocional Leche",  # even noisy title hits Stage 1 directly
            brand="Alpina",
            price=879_000,
        ),
        _make_offer(
            merchant_id="euro",
            sku="OTHER",
            name="Leche Deslactosada Alpina UHT 1000ml",
            brand="Alpina",
            price=900_000,
        ),
    ]
    res = await match_demand(demand, offers, grocy_product=prod, sku_map_store=store, now=now)
    assert len(res.matches) == 1
    assert res.matches[0].offer.sku == "9648"
    assert res.matches[0].level == "exact_sku"
    assert res.matches[0].score == 1.0
    assert res.matches[0].auto is True


async def test_stage2_ean_exact_match() -> None:
    prod = _milk_product()
    demand = Demand(request_item_id="d2", grocy_product_id=10, raw_text="Leche Alpina")
    offers = [
        _make_offer(
            merchant_id="vaquita",
            sku="7702001045310UN",
            ean="7702001045310",
            name="Leche Alpina Deslactosada Tetra x 1000ml",
            brand=None,
            price=650_000,
        ),
        _make_offer(
            merchant_id="vaquita",
            sku="999",
            ean="1111111111111",
            name="Leche Alpina Deslactosada Bolsa x 1100ml",
            brand=None,
            price=690_000,
        ),
    ]
    res = await match_demand(demand, offers, grocy_product=prod)
    assert len(res.matches) == 1
    assert res.matches[0].offer.sku == "7702001045310UN"
    assert res.matches[0].level == "ean"
    assert res.matches[0].score == 1.0
    assert res.matches[0].auto is True


async def test_stage3_attribute_levels_and_dietary_mismatch_rejection() -> None:
    prod = _milk_product()
    demand = Demand(request_item_id="d3", grocy_product_id=10, raw_text="Leche Alpina 1L")

    same_variant = _make_offer(
        sku="1",
        name="LECHE ALPINA UHT DESLACTOSADA x 1000ML",
        brand="Alpina",
        price=879_000,
    )
    other_size = _make_offer(
        sku="2",
        name="Leche Alpina Deslactosada UHT Bolsa x 1100ml",
        brand="Alpina",
        price=890_000,
    )
    wrong_milk = _make_offer(
        sku="3",
        name="Leche Alpina Entera UHT x 1000ml",
        brand="Alpina",
        price=520_000,
    )
    dog_food = _make_offer(
        sku="4",
        name="Alimento Para Perro Dogourmet Cachorro Con Leche Deslactosada x 1000gr",
        brand="Dogourmet",
        price=1_200_000,
    )

    bd_same = score_offer_match(demand, same_variant, grocy_product=prod)
    bd_size = score_offer_match(demand, other_size, grocy_product=prod)
    bd_wrong = score_offer_match(demand, wrong_milk, grocy_product=prod)
    bd_dog = score_offer_match(demand, dog_food, grocy_product=prod)

    assert bd_same.level == "same_brand_variant"
    assert bd_same.total >= 0.85

    assert bd_size.level == "same_brand_other_size"
    assert bd_size.total >= 0.85

    # Incompatible dietary attributes ('deslactosada' vs 'entera') and dog food must reject
    assert bd_wrong.total < 0.60
    assert bd_dog.total < 0.60

    # When only same_brand_other_size is available at merchant, Stage 3 accepts it accurately
    res = await match_demand(demand, [other_size, wrong_milk, dog_food], grocy_product=prod)
    assert [m.offer.sku for m in res.matches] == ["2"]
    assert res.matches[0].level == "same_brand_other_size"
    assert res.matches[0].auto is True


async def test_stage3_owner_confirmation_idempotent_never_asks_twice_ac8() -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    prod = _milk_product()
    demand = Demand(request_item_id="d_ask", grocy_product_id=10, raw_text="Leche Deslactosada 1L")

    # Same-brand candidates in [0.60, 0.85) ask_owner band: 4 candidates -> only top 3 presented
    candidates = [
        _make_offer(
            merchant_id="d1",
            sku="717",
            name="Leche Deslactosada Alpina 500 Ml",
            brand="Alpina",
            price=375_000,
        ),
        _make_offer(
            merchant_id="d1",
            sku="818",
            name="Leche Deslactosada Bolsa Alpina 250 Ml",
            brand="Alpina",
            price=220_000,
        ),
        _make_offer(
            merchant_id="d1",
            sku="990",
            name="Leche Deslactosada Alpina 600 Ml",
            brand="Alpina",
            price=420_000,
        ),
        _make_offer(
            merchant_id="d1",
            sku="991",
            name="Leche Deslactosada Alpina 200 Ml",
            brand="Alpina",
            price=180_000,
        ),
    ]
    # Verify all candidates are same-brand and sit in ask_owner band [0.60, 0.85)
    bds = [score_offer_match(demand, c, grocy_product=prod) for c in candidates]
    assert all(bd.brand_matched for bd in bds)
    assert all(0.60 <= bd.total < 0.85 for bd in bds)

    dialog = MockDialogChannel(scripted_answers={"sku_map:10:d1": "990"})
    store = InMemorySkuMapStore()

    res1 = await match_demand(
        demand,
        candidates,
        grocy_product=prod,
        sku_map_store=store,
        dialog=dialog,
        now=now,
    )
    assert len(dialog.asked_questions) == 1
    asked = dialog.asked_questions[0]
    # Top 3 candidates + "__none__" option = 4 options
    assert len(asked["options"]) == 4
    assert asked["options"][-1]["id"] == "__none__"

    assert len(res1.matches) == 1
    assert res1.matches[0].offer.sku == "990"
    assert res1.matches[0].auto is True
    assert len(res1.decisions) == 1
    assert res1.decisions[0].confirmed_by == "owner"
    assert res1.decisions[0].sku == "990"

    # Second quote for same Grocy product + merchant MUST reuse persisted sku_map & NEVER ask again
    demand2 = Demand(request_item_id="d_ask_2", grocy_product_id=10, raw_text="Leche Deslactosada")
    res2 = await match_demand(
        demand2,
        candidates,
        grocy_product=prod,
        sku_map_store=store,
        dialog=dialog,
        now=now,
    )
    assert len(dialog.asked_questions) == 1  # still 1!
    assert len(res2.matches) == 1
    assert res2.matches[0].level == "exact_sku"
    assert res2.matches[0].offer.sku == "990"
    assert res2.matches[0].auto is True

    # Even without store, UserDialogChannel idempotency on question_id never re-prompts
    res3 = await match_demand(
        demand2,
        candidates,
        grocy_product=prod,
        sku_map_store=None,
        dialog=dialog,
        now=now,
    )
    assert len(dialog.asked_questions) == 1
    assert res3.matches[0].offer.sku == "990"
    assert res3.matches[0].auto is True


async def test_stage3_timeout_marks_needs_confirmation_and_emits_unconfirmed_match() -> None:
    prod = _milk_product()
    demand = Demand(
        request_item_id="d_to",
        grocy_product_id=10,
        raw_text="Leche Deslactosada 1L",
        allow_substitutes=False,
    )
    offer = _make_offer(
        merchant_id="d1",
        sku="717",
        name="Leche Deslactosada Alpina 500 Ml",
        brand="Alpina",
        price=375_000,
    )
    dialog = MockDialogChannel(timed_out_questions={"sku_map:10:d1"})
    res = await match_demand(demand, [offer], grocy_product=prod, dialog=dialog)
    assert res.needs_confirmation is True
    assert res.pending_question_ids == ("sku_map:10:d1",)
    assert len(res.matches) == 1
    assert res.matches[0].offer.sku == "717"
    assert res.matches[0].auto is False

    # Same behavior when dialog=None and no Stage 4 fallback exists
    res_no_dialog = await match_demand(demand, [offer], grocy_product=prod, dialog=None)
    assert res_no_dialog.needs_confirmation is True
    assert res_no_dialog.pending_question_ids == ("sku_map:10:d1",)
    assert len(res_no_dialog.matches) == 1
    assert res_no_dialog.matches[0].auto is False


async def test_stage4_substitution_ranked_by_unit_price_and_brand_lock() -> None:
    prod = _milk_product()
    offers = [
        _make_offer(
            merchant_id="euro",
            sku="COLANTA_1L",
            name="Leche Colanta Deslactosada UHT x 1000ml",
            brand="Colanta",
            price=580_000,  # 580_000 / L
        ),
        _make_offer(
            merchant_id="euro",
            sku="EUROMAX_900",
            name="LECHE UHT DESLACTOSADA EUROMAX x 900ML",
            brand="Euromax",
            price=359_000,  # 398_889 / L (cheapest per L!)
        ),
        _make_offer(
            merchant_id="euro",
            sku="DOG_FOOD",
            name="Alimento Para Perro Dogourmet Con Leche Deslactosada x 1000gr",
            brand="Dogourmet",
            price=100_000,
        ),
    ]

    # Different-brand offers flow directly to Stage 4
    # (not intercepted by ask_band even if dialog=None)
    demand_sub = Demand(
        request_item_id="d_sub",
        grocy_product_id=10,
        raw_text="Leche Alpina Deslactosada 1L",
        allow_substitutes=True,
        brand_lock=False,
    )
    res_sub = await match_demand(demand_sub, offers, grocy_product=prod, dialog=None)
    assert [m.offer.sku for m in res_sub.matches] == ["EUROMAX_900", "COLANTA_1L"]
    assert all(m.level == "substitute" and m.auto is True for m in res_sub.matches)
    assert (
        res_sub.matches[0].offer.unit_price_norm < res_sub.matches[1].offer.unit_price_norm  # type: ignore[operator]
    )

    # brand_lock=True blocks all different-brand substitutes
    demand_locked = Demand(
        request_item_id="d_lock",
        grocy_product_id=10,
        raw_text="Leche Alpina Deslactosada 1L",
        allow_substitutes=True,
        brand_lock=True,
    )
    res_locked = await match_demand(demand_locked, offers, grocy_product=prod)
    assert res_locked.matches == ()

    # allow_substitutes=False blocks Stage 4
    demand_nosub = Demand(
        request_item_id="d_nosub",
        grocy_product_id=10,
        raw_text="Leche Alpina Deslactosada 1L",
        allow_substitutes=False,
        brand_lock=False,
    )
    res_nosub = await match_demand(demand_nosub, offers, grocy_product=prod)
    assert res_nosub.matches == ()


async def test_missing_grocy_product_proposal_never_creates_silently() -> None:
    demand = Demand(request_item_id="d_new", grocy_product_id=None, raw_text="arroz integral 1kg")
    offer = _make_offer(
        merchant_id="d1",
        sku="1286",
        ean="7702511003695",
        name="Arroz Integral Diana 1.000 G",
        brand="DIANA",
        price=450_000,
    )

    # Proposal helper extracts structured fields
    proposal = propose_grocy_product(demand, best_offer=offer)
    assert isinstance(proposal, ProposedGrocyProduct)
    assert proposal.brand == "DIANA"
    assert proposal.variant == "integral"
    assert proposal.size_text == "1.000 G"
    assert proposal.barcode == "7702511003695"

    # Without dialog -> never approved silently
    res_no_dialog = await match_demand(demand, [offer])
    assert res_no_dialog.proposed_grocy_product is not None
    assert res_no_dialog.grocy_creation_approved is False

    # With dialog timeout -> never approved silently
    dialog_timeout = MockDialogChannel(timed_out_questions={"propose_grocy:d_new"})
    res_timeout = await match_demand(demand, [offer], dialog=dialog_timeout)
    assert res_timeout.grocy_creation_approved is False

    # With explicit owner approval -> approved=True
    dialog_yes = MockDialogChannel(scripted_answers={"propose_grocy:d_new": "create"})
    res_yes = await match_demand(demand, [offer], dialog=dialog_yes)
    assert res_yes.grocy_creation_approved is True
    assert res_yes.proposed_grocy_product is not None
    assert res_yes.proposed_grocy_product.to_dict()["barcode"] == "7702511003695"

    # Rejected unrelated offer (< ask_owner) must NOT leak into ProposedGrocyProduct
    unrelated_demand = Demand(
        request_item_id="d_reject_leak",
        grocy_product_id=None,
        raw_text="leche deslactosada 1L",
    )
    dog_food = _make_offer(
        merchant_id="vaquita",
        sku="DOG1",
        ean="7709999999999",
        name="Alimento Para Perro Dogourmet Con Leche Deslactosada x 1000gr",
        brand="Dogourmet",
        price=1_200_000,
    )
    res_rejected = await match_demand(unrelated_demand, [dog_food])
    assert res_rejected.matches == ()
    assert res_rejected.proposed_grocy_product is not None
    assert res_rejected.proposed_grocy_product.brand is None
    assert res_rejected.proposed_grocy_product.barcode is None
    assert "dogourmet" not in res_rejected.proposed_grocy_product.name.lower()
    assert "leche" in res_rejected.proposed_grocy_product.name.lower()


async def test_wp3b_bootstrap_from_orders_auto_vs_batched_confirmation() -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    catalog = [
        GrocyProduct(
            id=1,
            name="Leche Deslactosada",
            brand="Alpina",
            variant="UHT",
            size_text="1000 ml",
            barcodes=("7702001045310",),
        ),
        GrocyProduct(
            id=2,
            name="Arroz Blanco",
            brand="Diana",
            size_text="1000 g",
        ),
        GrocyProduct(
            id=3,
            name="Aceite Oliva Extra Virgen",
            brand="Gourmet",
            variant="Extra Virgen",
            size_text="500 ml",
        ),
        GrocyProduct(
            id=4,
            name="Detergente Liquido",
            brand="Bonaropa",
            size_text="1000 ml",
        ),
        GrocyProduct(
            id=5,
            name="Leche Entera",
            brand="Colanta",
            size_text="1000 ml",
        ),
    ]

    orders = [
        Order(
            merchant_id="exito",
            external_id="ORD-1",
            placed_at=now,
            total=5_000_000,
            lines=(
                # 1. Exact EAN -> score 1.0 >= 0.92 -> auto order_history
                OrderLine(
                    sku="EX1",
                    ean="7702001045310",
                    name="Leche Alpina Deslactosada 1000ml",
                    qty=1,
                    unit_price=600_000,
                    line_total=600_000,
                ),
                # 2. Exact name+brand+size -> score >= 0.92 -> auto order_history
                OrderLine(
                    sku="EX2",
                    name="Arroz Blanco Diana x 1000gr",
                    qty=2,
                    unit_price=465_000,
                    line_total=930_000,
                ),
                # 3. Different brand -> ~0.75 in [0.60, 0.92) -> batched confirmation
                OrderLine(
                    sku="EX3",
                    name="Aceite Oliva Extra Virgen Euromax 500ml",
                    qty=1,
                    unit_price=1_700_000,
                    line_total=1_700_000,
                ),
                # 4. Different brand -> ~0.75 -> batched confirmation
                OrderLine(
                    sku="EX4",
                    name="Detergente Liquido Ariel 1000ml",
                    qty=1,
                    unit_price=1_200_000,
                    line_total=1_200_000,
                ),
                # 5. Different brand -> ~0.75 -> batched confirmation (second batch if batch_size=2)
                OrderLine(
                    sku="EX5",
                    name="Leche Entera Alqueria 1000ml",
                    qty=1,
                    unit_price=500_000,
                    line_total=500_000,
                ),
                # 6. Completely unrelated -> unmatched (< 0.60)
                OrderLine(
                    sku="EX6",
                    name="Cepillo Dental Colinos Suave",
                    qty=1,
                    unit_price=700_000,
                    line_total=700_000,
                ),
            ),
        )
    ]

    store = InMemorySkuMapStore()
    dialog = MockDialogChannel(
        scripted_answers={
            "bootstrap_batch:1": "confirm_all",
            "bootstrap_batch:2": "skip",
        }
    )
    cfg = MatcherConfig(bootstrap_auto_threshold=0.92, bootstrap_batch_size=2)

    res = await bootstrap_from_orders(
        orders,
        catalog,
        dialog=dialog,
        sku_map_store=store,
        config=cfg,
        now=now,
    )

    assert {m.sku for m in res.auto_mapped} == {"EX1", "EX2"}
    assert all(m.confirmed_by == "order_history" for m in res.auto_mapped)
    assert all(m.score >= 0.92 for m in res.auto_mapped)

    # 3 lower-confidence items with batch_size=2 -> 2 batched messages
    assert res.batch_question_ids == ("bootstrap_batch:1", "bootstrap_batch:2")
    assert len(dialog.asked_questions) == 2

    # Batch 1 confirmed -> persisted as confirmed_by="owner"
    assert len(res.owner_confirmed) == 2
    assert all(m.confirmed_by == "owner" for m in res.owner_confirmed)

    # Batch 2 skipped -> remains in pending_confirmations
    assert len(res.pending_confirmations) == 1
    assert [u.sku for _, u in res.unmatched_lines] == ["EX6"]

    # Re-running bootstrap skips already mapped SKUs (EX1, EX2, plus Batch 1)
    res_rerun = await bootstrap_from_orders(orders, catalog, sku_map_store=store, config=cfg)
    assert res_rerun.auto_mapped == ()
    assert len(res_rerun.pending_confirmations) == 1


async def test_matcher_to_optimizer_auto_and_needs_confirmation_contract() -> None:
    from custom_components.grocery_hub.core.models import Availability
    from custom_components.grocery_hub.core.optimizer import (
        MerchantShippingModel,
        optimize_purchase_plan,
    )

    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    prod = _milk_product()

    # 1. Owner-confirmed match -> auto=True -> optimizer fulfills it
    # 2. Stage 4 substitute -> auto=True -> optimizer fulfills it
    # 3. Timed-out ask_band without Stage 4 -> auto=False -> optimizer marks needs_confirmation
    d_confirmed = Demand(request_item_id="d_conf", grocy_product_id=10, raw_text="Leche")
    d_sub = Demand(request_item_id="d_sub", grocy_product_id=10, raw_text="Leche")
    d_wait = Demand(
        request_item_id="d_wait",
        grocy_product_id=10,
        raw_text="Leche",
        allow_substitutes=False,
    )

    o_ask = _make_offer(
        merchant_id="d1",
        sku="717",
        name="Leche Deslactosada Alpina 500 Ml",
        brand="Alpina",
        price=375_000,
        now=now,
    )
    o_wait = _make_offer(
        merchant_id="d1",
        sku="718",
        name="Leche Deslactosada Ligera Alpina 1000 Ml",
        brand="Alpina",
        price=480_000,
        now=now,
    )
    o_sub = _make_offer(
        merchant_id="euro",
        sku="EU1",
        name="LECHE UHT DESLACTOSADA EUROMAX x 900ML",
        brand="Euromax",
        price=359_000,
        now=now,
    )

    dialog_ok = MockDialogChannel(scripted_answers={"sku_map:10:d1": "717"})
    res_conf = await match_demand(d_confirmed, [o_ask], grocy_product=prod, dialog=dialog_ok)
    res_sub = await match_demand(d_sub, [o_sub], grocy_product=prod, dialog=None)
    dialog_to = MockDialogChannel(timed_out_questions={"sku_map:10:d1"})
    res_wait = await match_demand(d_wait, [o_wait], grocy_product=prod, dialog=dialog_to)

    availabilities = [
        Availability(
            merchant_id="d1",
            sku="717",
            deliverable=True,
            checked_at=now,
            address_hash="h",
        ),
        Availability(
            merchant_id="d1",
            sku="718",
            deliverable=True,
            checked_at=now,
            address_hash="h",
        ),
        Availability(
            merchant_id="euro",
            sku="EU1",
            deliverable=True,
            checked_at=now,
            address_hash="h",
        ),
    ]
    shipping = {
        "d1": MerchantShippingModel(merchant_id="d1", default_fee=0),
        "euro": MerchantShippingModel(merchant_id="euro", default_fee=0),
    }

    best = optimize_purchase_plan(
        demands=[d_confirmed, d_sub, d_wait],
        matches=[*res_conf.matches, *res_sub.matches, *res_wait.matches],
        availabilities=availabilities,
        shipping_models=shipping,
        quote_id="q-contract",
        generated_at=now,
    )
    fulfilled_ids = {item.demand_id for mp in best.per_merchant for item in mp.items}
    assert fulfilled_ids == {"d_conf", "d_sub"}
    assert [(u.demand_id, u.reason) for u in best.unfulfilled] == [("d_wait", "needs_confirmation")]


def test_resolve_brand_policy_three_tiers() -> None:
    # Aseo Casa defaults to brand_agnostic even when a brand is set
    detergente = GrocyProduct(
        id=1, name="Detergente Coco 900 ml", brand="Varela", category="Aseo Casa"
    )
    assert resolve_brand_policy(detergente) == "brand_agnostic"

    # Explicit product brand_policy overrides Aseo Casa group default
    clorox_locked = GrocyProduct(
        id=2,
        name="Clorox Power Gel",
        brand="Clorox",
        category="Aseo Casa",
        brand_policy="brand_locked",
    )
    assert resolve_brand_policy(clorox_locked) == "brand_locked"

    # Branded food defaults to brand_preferred (or brand_locked if allow_substitutes=False)
    mantequilla = GrocyProduct(id=3, name="Mantequilla", brand="Alpina", category="Lacteos")
    assert resolve_brand_policy(mantequilla) == "brand_preferred"

    mantequilla_locked = GrocyProduct(
        id=4, name="Mantequilla", brand="Alpina", category="Lacteos", allow_substitutes=False
    )
    assert resolve_brand_policy(mantequilla_locked) == "brand_locked"

    # Generic parent or empty-brand product -> brand_agnostic
    parent_huevos = GrocyProduct(id=5, name="Huevos AAA", is_generic_parent=True)
    assert resolve_brand_policy(parent_huevos) == "brand_agnostic"


@pytest.mark.asyncio
async def test_brand_agnostic_eggs_required_aaa_pack_band_and_override() -> None:
    huevos_gp = GrocyProduct(
        id=4,
        name="Huevos x15",
        brand="Kikes",
        variant="AAA Rojo",
        size_text="15 und",
        barcodes=("7700001",),
        brand_policy="brand_agnostic",
        required_attributes=("AAA",),
    )
    # Even if Kikes is already in sku_map, brand_agnostic lets cheaper peer brands compete
    store = InMemorySkuMapStore()
    store.save_mapping(
        SkuMapping(
            grocy_product_id=4,
            merchant_id="exito",
            sku="EX-KIKES-15",
            level="exact_sku",
            confirmed_by="owner",
            confirmed_at=datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
        )
    )

    offers = [
        # AA x15 is cheaper per egg but MUST be excluded because required_attributes=("AAA",)
        _make_offer(
            merchant_id="exito",
            sku="EX-AA-15",
            name="Huevos Avinal AA x15",
            brand="Avinal",
            price=850_000,
        ),
        # AAA x30 has lowest unit price ($650/u) but out of band vs typical 15 und (30 > 1.5*15)
        _make_offer(
            merchant_id="exito",
            sku="EX-AAA-30",
            name="Huevos Kikes AAA x30",
            brand="Kikes",
            price=1_950_000,
        ),
        # Kikes AAA x15: $800/u, in-band
        _make_offer(
            merchant_id="exito",
            sku="EX-KIKES-15",
            name="Huevos Kikes AAA x15",
            brand="Kikes",
            price=1_200_000,
            ean="7700001",
        ),
        # Avinal AAA x12: $750/u ($9.000 / 12), in-band (12/15 = 0.80 >= 0.50) -> cheapest valid!
        _make_offer(
            merchant_id="exito",
            sku="EX-AVINAL-12",
            name="Huevos Avinal AAA x12",
            brand="Avinal",
            price=900_000,
        ),
    ]

    d_default = Demand(
        request_item_id="d1",
        raw_text="huevos",
        grocy_product_id=4,
        brand_policy="brand_agnostic",
        required_attributes=("AAA",),
        preferred_pack_size="15 und",
    )
    res_default = await match_demand(
        d_default,
        offers,
        grocy_product=huevos_gp,
        sku_map_store=store,
    )
    matched_skus = [m.offer.sku for m in res_default.matches]
    assert "EX-AA-15" not in matched_skus
    assert "EX-AAA-30" not in matched_skus
    assert matched_skus == ["EX-AVINAL-12", "EX-KIKES-15"]
    assert all(m.auto for m in res_default.matches)

    # Explicit user size request "1 huevos x30" overrides typical 15 and selects x30!
    d_x30 = Demand(
        request_item_id="d2",
        raw_text="huevos x30",
        grocy_product_id=4,
        brand_policy="brand_agnostic",
        required_attributes=("AAA",),
    )
    res_x30 = await match_demand(d_x30, offers, grocy_product=huevos_gp, sku_map_store=store)
    assert res_x30.matches[0].offer.sku == "EX-AAA-30"
    assert "EX-AA-15" not in [m.offer.sku for m in res_x30.matches]


@pytest.mark.asyncio
async def test_brand_locked_product_strictly_rejects_competitor_brands() -> None:
    locked_butter = GrocyProduct(
        id=37,
        name="Mantequilla con Sal Colanta 250 g",
        brand="Colanta",
        size_text="250 g",
        brand_policy="brand_locked",
    )
    d_locked = Demand(
        request_item_id="d-butter",
        raw_text="mantequilla",
        grocy_product_id=37,
        brand_policy="brand_locked",
        brand_lock=True,
    )
    offers = [
        _make_offer(
            merchant_id="euro",
            sku="ALP-250",
            name="Mantequilla con Sal Alpina 250 g",
            brand="Alpina",
            price=850_000,
        ),
        _make_offer(
            merchant_id="euro",
            sku="COL-250",
            name="Mantequilla con Sal Colanta 250 g",
            brand="Colanta",
            price=950_000,
        ),
    ]
    res = await match_demand(d_locked, offers, grocy_product=locked_butter)
    assert [m.offer.sku for m in res.matches] == ["COL-250"]


@pytest.mark.asyncio
async def test_ask_band_options_display_unit_price_without_debug_score() -> None:
    prod = GrocyProduct(
        id=142,
        name="Mantequilla Sin Sal Alpina 250 g",
        brand="Alpina",
        variant="Sin Sal",
        size_text="250 g",
    )
    demand = Demand(request_item_id="d-ask-unit", raw_text="mantequilla", grocy_product_id=142)
    offer = _make_offer(
        merchant_id="exito",
        sku="EX-MANT-250",
        name="Mantequilla ALPINA (250 gr)",
        brand="Alpina",
        price=1_955_000,
    )
    wrong_salt = _make_offer(
        merchant_id="exito",
        sku="EX-MANT-SAL",
        name="Mantequilla ALPINA con sal (250 gr)",
        brand="Alpina",
        price=1_850_000,
    )
    dialog = MockDialogChannel(scripted_answers={"sku_map:142:exito": "EX-MANT-250"})
    res = await match_demand(demand, [offer, wrong_salt], grocy_product=prod, dialog=dialog)
    assert [m.offer.sku for m in res.matches] == ["EX-MANT-250"]
    opts = dialog.asked_questions[0]["options"]
    assert "$19.550 · $7.820/100g" in opts[0]["label"]
    assert "score=" not in str(opts[0])
    assert all(o["id"] != "EX-MANT-SAL" for o in opts)


@pytest.mark.asyncio
async def test_size_variance_disambiguates_and_propagates_across_merchants() -> None:
    demand = Demand(
        request_item_id="d-bags",
        raw_text="bolsas basuras",
        brand_policy="brand_agnostic",
    )
    offers = [
        _make_offer(
            merchant_id="d1",
            sku="D1-PAPELERA",
            name="BOLSA BASURA PAPELERA LAVANDA *30UND",
            brand=None,
            price=580_000,
        ),
        _make_offer(
            merchant_id="d1",
            sku="D1-65X80",
            name="BOLSA BASURA ROLLO 65X80 x 10U",
            brand=None,
            price=356_000,
        ),
        _make_offer(
            merchant_id="exito",
            sku="EX-51X76",
            name="Bolsa para basura apartamento 51x76 cm x10 und",
            brand=None,
            price=205_000,
        ),
        _make_offer(
            merchant_id="exito",
            sku="EX-65X80",
            name="Bolsa Basura Cocina 65x80 cm x10 und",
            brand=None,
            price=340_000,
        ),
    ]
    dialog = MockDialogChannel(
        scripted_answers={
            "size_disambig:d-bags:d1": "D1-65X80",
            "propose_grocy:d-bags": "skip",
        }
    )
    res = await match_demand(demand, offers, dialog=dialog)
    assert [m.offer.sku for m in res.matches] == ["D1-65X80", "EX-65X80"]
    size_q = next(
        q for q in dialog.asked_questions if q["question_id"] == "size_disambig:d-bags:d1"
    )
    labels = [o["label"] for o in size_q["options"]]
    assert any("PAPELERA" in lbl and "/u)" in lbl for lbl in labels)
    assert any("65X80" in lbl and "$356/u)" in lbl for lbl in labels)
    # Must only ask once on d1, then filter EX-51X76 out automatically on exito
    size_qs = [
        q for q in dialog.asked_questions if q["question_id"].startswith("size_disambig:")
    ]
    assert len(size_qs) == 1


@pytest.mark.asyncio
async def test_grocy_search_query_scores_canonical_pet_organic_bags() -> None:
    organic_bags = GrocyProduct(
        id=114,
        name="Bolsa de Basura Pequeña Orgánicos",
        variant="Mascota",
        size_text="50 und",
        category="Aseo Casa",
        brand_policy="brand_agnostic",
        required_attributes=("mascota",),
        search_query="bolsas mascota",
    )
    demand = Demand(
        request_item_id="d-org",
        raw_text="bolsas mascota",
        grocy_product_id=114,
        brand_policy="brand_agnostic",
        required_attributes=("mascota",),
        preferred_pack_size="50 und",
    )
    offer = _make_offer(
        merchant_id="euro",
        sku="EU-PET-50",
        name="Bolsas Mascota x50 und",
        brand=None,
        price=600_000,
    )
    bd = score_offer_match(demand, offer, grocy_product=organic_bags)
    assert bd.req_attrs_matched is True
    assert bd.total >= 0.85
    res = await match_demand(demand, [offer], grocy_product=organic_bags)
    assert [m.offer.sku for m in res.matches] == ["EU-PET-50"]
    assert res.matches[0].auto is True


@pytest.mark.asyncio
async def test_ask_band_sorts_lowest_unit_price_first() -> None:
    prod = GrocyProduct(
        id=501,
        name="Detergente Líquido MarcaX Concentrado 1000 ml",
        brand="MarcaX",
        variant="Concentrado",
        size_text="1000 ml",
        brand_policy="brand_preferred",
    )
    demand = Demand(request_item_id="d-unit", raw_text="detergente marcax", grocy_product_id=501)
    # Candidate A: 900ml at $9.000 ($10.000/L)
    # Candidate B: 1200ml at $9.600 ($8.000/L) -> cheapest per unit!
    # Candidate C: 800ml at $8.800 ($11.000/L)
    offers = [
        _make_offer(
            merchant_id="exito",
            sku="EX-900",
            name="Detergente MarcaX Liquido 900ml",
            brand="MarcaX",
            price=900_000,
        ),
        _make_offer(
            merchant_id="exito",
            sku="EX-1200",
            name="Detergente MarcaX Liquido 1200ml",
            brand="MarcaX",
            price=960_000,
        ),
        _make_offer(
            merchant_id="exito",
            sku="EX-800",
            name="Detergente MarcaX Liquido 800ml",
            brand="MarcaX",
            price=880_000,
        ),
    ]
    dialog = MockDialogChannel(scripted_answers={"sku_map:501:exito": "EX-1200"})
    await match_demand(
        demand,
        offers,
        grocy_product=prod,
        dialog=dialog,
        config=MatcherConfig(auto_accept=0.95, ask_owner=0.50),
    )
    sku_qs = [q for q in dialog.asked_questions if q["question_id"] == "sku_map:501:exito"]
    assert len(sku_qs) == 1
    option_ids = [opt["id"] for opt in sku_qs[0]["options"] if opt["id"] != "__none__"]
    assert option_ids == ["EX-1200", "EX-900", "EX-800"]


@pytest.mark.asyncio
async def test_female_rollon_deodorant_rejects_male_and_cream_and_product_locks() -> None:
    deo_female = GrocyProduct(
        id=126,
        name="Desodorante Mujer Rexona Clinical Classic Roll-On 50 ml",
        brand="Rexona",
        size_text="50 ml",
        brand_policy="brand_locked",
        product_lock="type_locked",
        required_attributes=("roll-on",),
        search_query="desodorante rexona clinical",
    )
    demand = Demand(
        request_item_id="d-deo",
        raw_text="desodorante mujer",
        grocy_product_id=126,
        brand_lock=True,
        brand_policy="brand_locked",
        product_lock="type_locked",
        required_attributes=("roll-on",),
        preferred_pack_size="50 ml",
    )
    offers = [
        _make_offer(
            merchant_id="euro",
            sku="3140",
            name="DEO ROLL REXONA CLINICAL CLASSIC *50ML",
            brand="REXONA",
            price=1_890_000,
        ),
        _make_offer(
            merchant_id="euro",
            sku="287",
            name="DEO CLINICAL AERO REXONA CLASSIC *91G",
            brand="REXONA",
            price=1_750_000,
        ),
        _make_offer(
            merchant_id="exito",
            sku="3498743",
            name="Desodorante REXONA clinical hombre (60 gr)",
            brand="REXONA",
            price=2_390_000,
        ),
        _make_offer(
            merchant_id="exito",
            sku="3498744",
            name="Desodorante REXONA clinical mujer (60 gr)",
            brand="REXONA",
            price=2_390_000,
        ),
        _make_offer(
            merchant_id="exito",
            sku="3038191",
            name="Desodorante REXONA clinical barra (46 gr)",
            brand="REXONA",
            price=2_250_000,
        ),
        _make_offer(
            merchant_id="vaquita",
            sku="VQ-CREAM",
            name="En Crema Rexona Clinical Women Classic x 48gr",
            brand="Rexona",
            price=2_100_000,
        ),
    ]
    res = await match_demand(demand, offers, grocy_product=deo_female)
    assert [m.offer.sku for m in res.matches] == ["3140"]
    assert res.matches[0].offer.merchant_id == "euro"

    # sku_locked never auto-accepts unmapped SKU; asks owner once and respects format/gender
    sku_locked_prod = GrocyProduct(
        id=900,
        name="Desodorante Mujer Rexona Clinical Classic Roll-On 50 ml",
        brand="Rexona",
        size_text="50 ml",
        brand_policy="brand_locked",
        product_lock="sku_locked",
        required_attributes=("roll-on",),
    )
    sku_locked_demand = Demand(
        request_item_id="d-sku-lock",
        raw_text="desodorante mujer",
        grocy_product_id=900,
        brand_lock=True,
        brand_policy="brand_locked",
        product_lock="sku_locked",
        required_attributes=("roll-on",),
        preferred_pack_size="50 ml",
    )
    store = InMemorySkuMapStore()
    dialog = MockDialogChannel(scripted_answers={"sku_map:900:euro": "3140"})
    res_lock = await match_demand(
        sku_locked_demand,
        offers,
        grocy_product=sku_locked_prod,
        sku_map_store=store,
        dialog=dialog,
    )
    assert [q["question_id"] for q in dialog.asked_questions] == ["sku_map:900:euro"]
    assert [m.offer.sku for m in res_lock.matches] == ["3140"]
    assert store.get_active_mapping(900, "euro") is not None


