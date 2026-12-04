"""End-to-end unit tests for core/planner.py (§8, AC-3, AC-8, AC-9, AC-10, INV-1..8, NFR-3)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from custom_components.grocery_hub.core.adapters.base import MockMerchantAdapter
from custom_components.grocery_hub.core.cache import ResponseCache
from custom_components.grocery_hub.core.dialog import MockDialogChannel
from custom_components.grocery_hub.core.errors import (
    CartPolicyRequiredError,
    PlanApprovalRequiredError,
    Unavailable,
)
from custom_components.grocery_hub.core.invariants import verify_no_homeassistant_imports
from custom_components.grocery_hub.core.matcher import GrocyProduct, MatcherConfig
from custom_components.grocery_hub.core.models import (
    Address,
    Answer,
    Availability,
    CartItem,
    CartSnapshot,
    Offer,
    Option,
    PlanApproval,
    QtySku,
    ShippingQuote,
)
from custom_components.grocery_hub.core.optimizer import OptimizerConfig
from custom_components.grocery_hub.core.planner import (
    PlannerConfig,
    QuotePlanner,
    StaleQuoteError,
    find_ambiguous_grocy_candidates,
    find_stale_items,
    parse_shopping_list,
    populate_carts,
    refresh_plan_if_stale,
    request_plan_approval,
    resolve_cart_policies,
    restore_cart_from_snapshot,
)
from custom_components.grocery_hub.core.store import GroceryStore

if TYPE_CHECKING:
    from custom_components.grocery_hub.core.money import Money

pytestmark = pytest.mark.unit

_NOW = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
_ADDR = Address(
    postal_code="050021",
    country="COL",
    state="Antioquia",
    city="Medellín",
    neighborhood="El Poblado",
    lat=6.2088,
    lon=-75.5651,
)


@dataclass
class SpyMockAdapter(MockMerchantAdapter):
    """MockMerchantAdapter that counts primitive calls and can override live shipping."""

    avail_calls: list[list[QtySku]] = field(default_factory=list)
    search_calls: list[str] = field(default_factory=list)
    shipping_calls: list[list[QtySku]] = field(default_factory=list)
    add_calls: int = 0
    restore_calls: int = 0
    live_fee_override: Money | None = None

    async def search(
        self,
        query: str,
        *,
        ean: str | None = None,
        limit: int = 10,
    ) -> list[Offer]:
        self.search_calls.append(query)
        return await super().search(query, ean=ean, limit=limit)

    async def check_availability(
        self,
        items: list[QtySku],
        address: Address,
    ) -> list[Availability]:
        self.avail_calls.append(list(items))
        return await super().check_availability(items, address)

    async def estimate_shipping(
        self,
        items: list[QtySku],
        address: Address,
    ) -> ShippingQuote:
        self.shipping_calls.append(list(items))
        quote = await super().estimate_shipping(items, address)
        if self.live_fee_override is not None:
            return ShippingQuote(
                merchant_id=quote.merchant_id,
                subtotal=quote.subtotal,
                fee=self.live_fee_override,
                eta_text=quote.eta_text,
                eta_min_hours=quote.eta_min_hours,
                eta_max_hours=quote.eta_max_hours,
                min_order=quote.min_order,
                free_over=quote.free_over,
                observed_at=quote.observed_at,
            )
        return quote

    async def add_to_cart(self, items: list[QtySku]) -> CartSnapshot:
        self.add_calls += 1
        return await super().add_to_cart(items)

    async def restore_cart(self, snapshot: CartSnapshot) -> None:
        self.restore_calls += 1
        await super().restore_cart(snapshot)


def test_parse_shopping_list_spanish_patterns_and_unparsed() -> None:
    """Parse Spanish quantities, units, decimal commas, and conversational leftovers."""
    text = (
        "2 leche deslactosada 1L, arroz 1kg x3\n"
        "huevos x 12; - aceite 500ml * 2\n"
        "2 paquetes arepas\n"
        "leche entera 1,5L\n"
        "2 kg papa pastusa\n"
        "¿cuánto cuesta el domicilio?\n"
        "lo de siempre\n"
        "42"
    )
    demands, unparsed = parse_shopping_list(text)

    assert [(d.raw_text, d.qty, d.unit) for d in demands] == [
        ("leche deslactosada 1L", 2.0, None),
        ("arroz 1kg", 3.0, None),
        ("huevos", 12.0, None),
        ("aceite 500ml", 2.0, None),
        ("arepas", 2.0, "paquetes"),
        ("leche entera 1,5L", 1.0, None),
        ("2 kg papa pastusa", 1.0, None),
    ]
    assert unparsed == [
        "¿cuánto cuesta el domicilio?",
        "lo de siempre",
        "42",
    ]


async def test_ac3_quote_does_not_touch_cart_and_batches_availability() -> None:
    """AC-3: Quote calls check_availability once per merchant and never mutates carts."""
    store = GroceryStore(":memory:")
    store.initialize()
    cache = ResponseCache(now_wall=lambda: _NOW)
    dialog = MockDialogChannel()

    exito = SpyMockAdapter(
        id="exito",
        offers=[
            Offer(
                merchant_id="exito",
                sku="ex-leche",
                name="Leche Deslactosada Alpina 1L",
                brand="Alpina",
                price=500_000,
                observed_at=_NOW,
            ),
            Offer(
                merchant_id="exito",
                sku="ex-helado",
                name="Helado Vainilla 1L",
                brand="CremHelado",
                price=1_200_000,
                observed_at=_NOW,
            ),
        ],
        undeliverable_skus={"ex-helado": "cannotBeDelivered"},
        shipping_fee=500_000,
        free_over=None,
        min_order=None,
        require_dual_approval=True,
    )
    d1 = SpyMockAdapter(
        id="d1",
        offers=[
            Offer(
                merchant_id="d1",
                sku="d1-leche",
                name="Leche Deslactosada Latti 1L",
                brand="Latti",
                price=420_000,
                observed_at=_NOW,
            ),
        ],
        shipping_fee=400_000,
        free_over=None,
        min_order=None,
        require_dual_approval=True,
    )

    planner = QuotePlanner(
        adapters={"exito": exito, "d1": d1},
        store=store,
        cache=cache,
        dialog=dialog,
        clock=lambda: _NOW,
    )
    result = await planner.quote_list(
        "2 leche deslactosada 1L\nhelado vainilla 1L",
        address=_ADDR,
        quote_id="q-ac3",
    )

    # Exactly ONE batched check_availability call per merchant
    assert len(exito.avail_calls) == 1
    assert len(d1.avail_calls) == 1
    assert {q.sku for q in exito.avail_calls[0]} == {"ex-leche", "ex-helado"}

    # Zero cart mutations during quoting
    assert exito.add_calls == 0
    assert d1.add_calls == 0
    assert exito.restore_calls == 0
    assert d1.restore_calls == 0
    assert (await exito.read_cart()).is_empty
    assert (await d1.read_cart()).is_empty

    # Undeliverable item dropped with exact reason
    assert [(u.demand_id, u.reason) for u in result.plan.unfulfilled] == [
        ("item-002", "undeliverable")
    ]
    assert result.plan.per_merchant[0].merchant == "d1"
    assert store.get_quote("q-ac3") is not None
    assert len(store.get_shipping_history("d1")) >= 1
    assert len(store.list_audit_log(action="quote_generated")) == 1
    store.close()


async def test_ac8_owner_confirmation_persisted_and_never_asked_twice() -> None:
    """AC-8: Ambiguous match triggers one owner question, persists to sku_map, and reuses it."""
    store = GroceryStore(":memory:")
    store.initialize()
    cache = ResponseCache(now_wall=lambda: _NOW)
    grocy_leche = GrocyProduct(
        id=42,
        name="Leche Deslactosada",
        brand="Alpina",
        size_text="1L",
    )

    exito = SpyMockAdapter(
        id="exito",
        offers=[
            Offer(
                merchant_id="exito",
                sku="sku-alpina-caja",
                name="Leche Deslactosada Alpina 200ml",
                brand="Alpina",
                price=550_000,
                observed_at=_NOW,
            ),
            Offer(
                merchant_id="exito",
                sku="sku-alpina-bolsa",
                name="Leche Deslactosada Alpina Bolsa 250ml",
                brand="Alpina",
                price=490_000,
                observed_at=_NOW,
            ),
        ],
        shipping_fee=0,
        min_order=None,
    )

    # Size difference (200ml vs 1L) places score in default ask_owner band [0.60, 0.85)
    cfg = PlannerConfig(matcher_config=MatcherConfig())
    dialog = MockDialogChannel(
        scripted_answers={"sku_map:42:exito": "sku-alpina-caja"},
    )
    planner = QuotePlanner(
        adapters={"exito": exito},
        store=store,
        cache=cache,
        dialog=dialog,
        config=cfg,
        clock=lambda: _NOW,
    )

    res1 = await planner.quote_list(
        "1 leche deslactosada alpina",
        address=_ADDR,
        grocy_products=[grocy_leche],
        quote_id="q-ac8-1",
    )
    assert len(dialog.asked_questions) == 1
    assert dialog.asked_questions[0]["question_id"] == "sku_map:42:exito"
    assert res1.plan.per_merchant[0].items[0].sku == "sku-alpina-caja"

    saved_map = store.get_sku_map(42, "exito")
    assert saved_map is not None
    assert saved_map.confirmed_by == "owner"

    # Second quote with fresh dialog channel must reuse persisted sku_map and ask ZERO times
    dialog2 = MockDialogChannel()
    planner2 = QuotePlanner(
        adapters={"exito": exito},
        store=store,
        cache=cache,
        dialog=dialog2,
        config=cfg,
        clock=lambda: _NOW,
    )
    res2 = await planner2.quote_list(
        "1 leche deslactosada alpina",
        address=_ADDR,
        grocy_products=[grocy_leche],
        quote_id="q-ac8-2",
    )
    assert len(dialog2.asked_questions) == 0
    assert res2.plan.per_merchant[0].items[0].sku == "sku-alpina-caja"
    store.close()


async def test_ac9_existing_cart_leave_and_replace_snapshot_restore() -> None:
    """AC-9: Existing cart triggers policy; leave is byte-identical; replace snapshots/restores."""
    store = GroceryStore(":memory:")
    store.initialize()
    cache = ResponseCache(now_wall=lambda: _NOW)

    preexisting = [
        CartItem(
            sku="old-coffee",
            name="Café Juan Valdez 500g",
            qty=1,
            unit_price=1_800_000,
            line_total=1_800_000,
        )
    ]
    new_offer = Offer(
        merchant_id="exito",
        sku="new-milk",
        name="Leche Alpina 1L",
        brand="Alpina",
        price=500_000,
        observed_at=_NOW,
    )

    # Scenario A: timeout/leave leaves existing cart byte-identical
    exito_leave = SpyMockAdapter(
        id="exito",
        offers=[new_offer],
        cart_items=list(preexisting),
        shipping_fee=0,
        min_order=None,
        require_dual_approval=True,
    )
    dialog_leave = MockDialogChannel(
        timed_out_questions={"cart_policy:q-leave:exito"},
        scripted_answers={},  # we'll answer plan approval dynamically after getting plan
    )
    planner_leave = QuotePlanner(
        adapters={"exito": exito_leave},
        store=store,
        cache=cache,
        dialog=dialog_leave,
        clock=lambda: _NOW,
    )
    res_leave = await planner_leave.quote_list(
        "1 leche alpina 1L", address=_ADDR, quote_id="q-leave"
    )
    assert res_leave.cart_policies["exito"].policy == "leave"
    assert res_leave.cart_policies["exito"].timed_out is True

    approval_qid = f"plan_approval:{res_leave.plan.quote_id}:{res_leave.plan.basket_hash[:12]}"
    dialog_leave.scripted_answers[approval_qid] = "approve"
    approval_leave = await planner_leave.request_plan_approval(res_leave.plan)
    assert approval_leave.approved is True

    carts_after_leave = await planner_leave.populate_carts(
        res_leave.plan,
        res_leave.cart_policies,
        approval_leave,
    )
    assert exito_leave.add_calls == 0
    assert carts_after_leave["exito"].items == tuple(preexisting)
    assert (await exito_leave.read_cart()).items == tuple(preexisting)

    # Scenario B: replace -> snapshot -> explicit confirmation -> populate -> restore
    exito_replace = SpyMockAdapter(
        id="exito",
        offers=[new_offer],
        cart_items=list(preexisting),
        shipping_fee=0,
        min_order=None,
        require_dual_approval=True,
    )
    dialog_replace = MockDialogChannel(
        scripted_answers={"cart_policy:q-rep:exito": "replace"},
    )
    # Declining the second confirmation step must fall back to leave.
    policies_declined, _ = await resolve_cart_policies(
        {"exito": exito_replace},
        dialog_replace,
        store=store,
        quote_id="q-rep",
        now=_NOW,
    )
    assert policies_declined["exito"].policy == "leave"
    assert policies_declined["exito"].confirmed_by_owner is False

    # Now confirm both replace and the second confirmation step
    class _ConfirmReplaceDialog(MockDialogChannel):
        async def ask_choice(
            self,
            question_id: str,
            text: str,
            options: list[Option],
            timeout_s: int,
            default: str | None,
        ) -> Answer:
            if question_id.startswith("cart_replace_confirm:"):
                self.scripted_answers[question_id] = "confirm_replace"
                assert "Café Juan Valdez 500g" in text
                assert "old-coffee" in text
            return await super().ask_choice(question_id, text, options, timeout_s, default)

    dialog_confirm = _ConfirmReplaceDialog(
        scripted_answers={"cart_policy:q-rep2:exito": "replace"},
    )
    planner_replace = QuotePlanner(
        adapters={"exito": exito_replace},
        store=store,
        cache=cache,
        dialog=dialog_confirm,
        clock=lambda: _NOW,
    )
    res_rep = await planner_replace.quote_list(
        "1 leche alpina 1L", address=_ADDR, quote_id="q-rep2"
    )
    pol_rep = res_rep.cart_policies["exito"]
    assert pol_rep.policy == "replace"
    assert pol_rep.confirmed_by_owner is True
    assert pol_rep.snapshot is not None
    assert pol_rep.removed_items_confirmed == tuple(preexisting)

    rep_qid = f"plan_approval:{res_rep.plan.quote_id}:{res_rep.plan.basket_hash[:12]}"
    dialog_confirm.scripted_answers[rep_qid] = "approve"
    approval_rep = await planner_replace.request_plan_approval(res_rep.plan)
    populated = await planner_replace.populate_carts(
        res_rep.plan,
        res_rep.cart_policies,
        approval_rep,
    )
    assert exito_replace.add_calls == 1
    assert [(i.sku, i.qty) for i in populated["exito"].items] == [("new-milk", 1)]

    # One-tap restore from persisted snapshot restores original cart byte-identical
    restored = await restore_cart_from_snapshot(
        "exito",
        pol_rep.snapshot.snapshot_id,
        exito_replace,
        store,
        now=_NOW,
    )
    assert restored.items == tuple(preexisting)
    store.close()


async def test_ac10_separate_plan_approval_and_dual_gate_enforcement() -> None:
    """AC-10: Plan approval is separate from cart policy; add_to_cart blocked without both."""
    store = GroceryStore(":memory:")
    store.initialize()
    cache = ResponseCache(now_wall=lambda: _NOW)

    exito = SpyMockAdapter(
        id="exito",
        offers=[
            Offer(
                merchant_id="exito",
                sku="sku-arroz",
                name="Arroz Diana 1kg",
                brand="Diana",
                price=450_000,
                observed_at=_NOW,
            )
        ],
        shipping_fee=0,
        min_order=None,
        require_dual_approval=True,
    )
    dialog = MockDialogChannel()
    planner = QuotePlanner(
        adapters={"exito": exito},
        store=store,
        cache=cache,
        dialog=dialog,
        clock=lambda: _NOW,
    )
    res = await planner.quote_list("2 arroz diana 1kg", address=_ADDR, quote_id="q-ac10")
    plan = res.plan

    # Missing PlanApproval -> blocked
    with pytest.raises(PlanApprovalRequiredError):
        await populate_carts(plan, res.cart_policies, None, {"exito": exito}, store=store, now=_NOW)

    # Unapproved / rejected PlanApproval -> blocked
    rejected = await request_plan_approval(plan, dialog, now=_NOW)
    assert rejected.approved is False
    with pytest.raises(PlanApprovalRequiredError):
        await populate_carts(
            plan, res.cart_policies, rejected, {"exito": exito}, store=store, now=_NOW
        )

    # Missing CartPolicyChoice -> blocked
    dialog_ok = MockDialogChannel(
        scripted_answers={f"plan_approval:{plan.quote_id}:{plan.basket_hash[:12]}": "approve"}
    )
    approved = await request_plan_approval(plan, dialog_ok, now=_NOW)
    assert approved.approved is True
    with pytest.raises(CartPolicyRequiredError):
        await populate_carts(plan, {}, approved, {"exito": exito}, store=store, now=_NOW)

    # Tampered max_total -> blocked (INV-7)
    too_low = PlanApproval(
        quote_id=plan.quote_id,
        basket_hash=plan.basket_hash,
        max_total=plan.total - 1,
        approved_at=_NOW,
        approved=True,
    )
    with pytest.raises(PlanApprovalRequiredError):
        await populate_carts(
            plan, res.cart_policies, too_low, {"exito": exito}, store=store, now=_NOW
        )
    assert exito.add_calls == 0

    # Valid dual approval succeeds
    carts = await populate_carts(
        plan,
        res.cart_policies,
        approved,
        {"exito": exito},
        store=store,
        now=_NOW,
    )
    assert exito.add_calls == 1
    assert [(i.sku, i.qty) for i in carts["exito"].items] == [("sku-arroz", 2)]
    assert store.get_quote(plan.quote_id).status == "populated"  # type: ignore[union-attr]
    store.close()


async def test_top3_live_resimulation_changes_winner() -> None:
    """§8.5: Live basket shipping re-simulation flips winner from #1 estimate to #2 real best."""
    store = GroceryStore(":memory:")
    store.initialize()
    cache = ResponseCache(now_wall=lambda: _NOW)

    # Seed historical shipping_obs suggesting exito is free ($0) and d1 costs $15.000
    store.record_shipping_obs(
        ShippingQuote(
            merchant_id="exito",
            subtotal=500_000,
            fee=0,
            observed_at=_NOW - timedelta(hours=1),
        )
    )
    store.record_shipping_obs(
        ShippingQuote(
            merchant_id="d1",
            subtotal=520_000,
            fee=1_500_000,
            observed_at=_NOW - timedelta(hours=1),
        )
    )

    # In live simulation, exito actually charges $20.000 while d1 is $0!
    exito = SpyMockAdapter(
        id="exito",
        offers=[
            Offer(
                merchant_id="exito",
                sku="ex-1",
                name="Aceite Girasol 1L",
                price=1_000_000,
                observed_at=_NOW,
            )
        ],
        shipping_fee=0,
        live_fee_override=2_000_000,
        min_order=None,
    )
    d1 = SpyMockAdapter(
        id="d1",
        offers=[
            Offer(
                merchant_id="d1",
                sku="d1-1",
                name="Aceite Girasol 1L",
                price=1_050_000,
                observed_at=_NOW,
            )
        ],
        shipping_fee=1_500_000,
        live_fee_override=0,
        min_order=None,
    )

    planner = QuotePlanner(
        adapters={"exito": exito, "d1": d1},
        store=store,
        cache=cache,
        dialog=MockDialogChannel(),
        config=PlannerConfig(optimizer_config=OptimizerConfig(top_k_plans=3)),
        clock=lambda: _NOW,
    )
    res = await planner.quote_list("1 aceite girasol 1L", address=_ADDR, quote_id="q-resim")

    # Even though historical estimate picked exito (#1), live re-simulation picks d1!
    assert len(res.candidate_plans) >= 2
    assert res.plan.per_merchant[0].merchant == "d1"
    assert res.plan.total == 1_050_000
    store.close()


async def test_staleness_ttl_guard_and_refresh() -> None:
    """§8: Stale availability (>2h) or search (>12h) blocks approval/populate until refreshed."""
    assert verify_no_homeassistant_imports() == []

    store = GroceryStore(":memory:")
    store.initialize()
    cache = ResponseCache(now_wall=lambda: _NOW)
    exito = SpyMockAdapter(
        id="exito",
        offers=[
            Offer(
                merchant_id="exito",
                sku="sku-pan",
                name="Pan Tajado Bimbo 500g",
                price=600_000,
                observed_at=_NOW,
            )
        ],
        shipping_fee=200_000,
        min_order=None,
    )
    planner = QuotePlanner(
        adapters={"exito": exito},
        store=store,
        cache=cache,
        dialog=MockDialogChannel(),
        clock=lambda: _NOW,
    )
    res = await planner.quote_list("1 pan tajado bimbo 500g", address=_ADDR, quote_id="q-stale")
    plan = res.plan

    # 3 hours later -> availability TTL (2h) exceeded
    later_3h = _NOW + timedelta(hours=3)
    assert len(find_stale_items(plan, now=later_3h)) >= 1

    with pytest.raises(StaleQuoteError):
        await request_plan_approval(plan, MockDialogChannel(), now=later_3h)

    with pytest.raises(StaleQuoteError):
        await populate_carts(
            plan,
            res.cart_policies,
            PlanApproval(
                quote_id=plan.quote_id,
                basket_hash=plan.basket_hash,
                max_total=plan.max_total,
                approved_at=later_3h,
                approved=True,
            ),
            {"exito": exito},
            now=later_3h,
        )

    # Refreshing updates timestamps and succeeds
    refreshed, did_refresh = await refresh_plan_if_stale(
        plan,
        {"exito": exito},
        _ADDR,
        store=store,
        now=later_3h,
    )
    assert did_refresh is True
    assert find_stale_items(refreshed, now=later_3h) == []

    # 13 hours later -> search TTL (12h) also triggers refresh; price jump updates total & hash
    later_13h = _NOW + timedelta(hours=13)
    assert any("search age" in msg for msg in find_stale_items(plan, now=later_13h))
    old_approval = PlanApproval(
        quote_id=plan.quote_id,
        basket_hash=plan.basket_hash,
        max_total=plan.max_total,
        approved_at=_NOW,
        approved=True,
    )
    exito.offers[0] = Offer(
        merchant_id="exito",
        sku="sku-pan",
        name="Pan Tajado Bimbo 500g",
        price=900_000,
        observed_at=later_13h,
    )
    repriced_jump, did_jump_refresh = await refresh_plan_if_stale(
        plan,
        {"exito": exito},
        _ADDR,
        store=store,
        now=later_13h,
    )
    assert did_jump_refresh is True
    assert repriced_jump.per_merchant[0].items[0].unit_price == 900_000
    assert repriced_jump.per_merchant[0].items[0].line_total == 900_000
    assert repriced_jump.per_merchant[0].subtotal == 900_000
    assert repriced_jump.total == 1_100_000
    assert repriced_jump.basket_hash != plan.basket_hash
    with pytest.raises(PlanApprovalRequiredError):
        await populate_carts(
            repriced_jump,
            res.cart_policies,
            old_approval,
            {"exito": exito},
            store=store,
            now=later_13h,
        )

    exito.undeliverable_skus["sku-pan"] = "withoutStock"
    with pytest.raises(StaleQuoteError, match="undeliverable"):
        await refresh_plan_if_stale(plan, {"exito": exito}, _ADDR, store=store, now=later_13h)
    store.close()


async def test_include_policy_applies_existing_cart_to_thresholds() -> None:
    """INV-2 'include' keeps existing cart and credits its subtotal toward min_order/free_over."""
    store = GroceryStore(":memory:")
    store.initialize()
    cache = ResponseCache(now_wall=lambda: _NOW)

    existing = [
        CartItem(
            sku="existing-item",
            name="Café 500g",
            qty=1,
            unit_price=9_600_000,
            line_total=9_600_000,
        )
    ]
    exito = SpyMockAdapter(
        id="exito",
        offers=[
            Offer(
                merchant_id="exito",
                sku="existing-item",
                name="Café 500g",
                price=9_600_000,
                observed_at=_NOW,
            ),
            Offer(
                merchant_id="exito",
                sku="sku-sugar",
                name="Azúcar Manuelita 1kg",
                price=500_000,
                observed_at=_NOW,
            ),
        ],
        cart_items=list(existing),
        shipping_fee=1_000_000,
        free_over=10_000_000,
        min_order=5_000_000,  # would block $5.000 new item unless existing $96.000 cart counts!
        require_dual_approval=True,
    )
    dialog = MockDialogChannel(
        scripted_answers={"cart_policy:q-inc:exito": "include"}
    )
    planner = QuotePlanner(
        adapters={"exito": exito},
        store=store,
        cache=cache,
        dialog=dialog,
        clock=lambda: _NOW,
    )
    res = await planner.quote_list("1 Azúcar Manuelita 1kg", address=_ADDR, quote_id="q-inc")
    assert res.cart_policies["exito"].policy == "include"
    assert len(res.plan.per_merchant) == 1
    assert res.plan.per_merchant[0].items[0].sku == "sku-sugar"
    assert res.plan.per_merchant[0].shipping_fee == 0
    assert res.plan.total == 500_000
    assert not any("min_order" in w for w in res.plan.warnings)
    assert any("Included existing cart" in w for w in res.plan.warnings)

    approval = PlanApproval(
        quote_id=res.plan.quote_id,
        basket_hash=res.plan.basket_hash,
        max_total=res.plan.max_total,
        approved_at=_NOW,
        approved=True,
    )
    carts = await planner.populate_carts(res.plan, res.cart_policies, approval)
    assert [(i.sku, i.qty) for i in carts["exito"].items] == [
        ("existing-item", 1),
        ("sku-sugar", 1),
    ]
    store.close()


async def test_search_cache_hit_and_missing_grocy_proposal() -> None:
    """ResponseCache prevents redundant adapter.search; missing Grocy product emits proposal."""
    store = GroceryStore(":memory:")
    store.initialize()
    cache = ResponseCache(now_wall=lambda: _NOW)
    exito = SpyMockAdapter(
        id="exito",
        offers=[
            Offer(
                merchant_id="exito",
                sku="sku-cafe",
                name="Café Colcafé 200g",
                brand="Colcafé",
                price=1_200_000,
                observed_at=_NOW,
            )
        ],
        shipping_fee=0,
        min_order=None,
    )
    planner = QuotePlanner(
        adapters={"exito": exito},
        store=store,
        cache=cache,
        dialog=MockDialogChannel(),
        clock=lambda: _NOW,
    )

    res1 = await planner.quote_list("1 Café Colcafé 200g", address=_ADDR, quote_id="q-cache-1")
    assert len(exito.search_calls) == 1
    assert len(res1.proposed_grocy_products) == 1
    assert res1.proposed_grocy_products[0].demand_id == "item-001"

    # Second quote within search TTL hits ResponseCache -> zero additional adapter.search calls
    res2 = await planner.quote_list("1 Café Colcafé 200g", address=_ADDR, quote_id="q-cache-2")
    assert len(exito.search_calls) == 1
    assert res2.plan.per_merchant[0].items[0].sku == "sku-cafe"
    store.close()


async def test_quote_list_tolerates_auth_error_on_read_cart() -> None:
    """Merchants requiring auth for read_cart() still participate in stateless quotes."""
    from custom_components.grocery_hub.core.errors import AuthError

    class _AuthCartMockAdapter(SpyMockAdapter):
        async def read_cart(self) -> CartSnapshot:
            raise AuthError("credentials required for cart read", merchant_id=self.id)

    store = GroceryStore(":memory:")
    store.initialize()
    vaquita = _AuthCartMockAdapter(
        id="vaquita",
        offers=[
            Offer(
                merchant_id="vaquita",
                sku="VAQ-1",
                name="Leche Deslactosada 1L",
                price=450_000,
                observed_at=_NOW,
            )
        ],
        shipping_fee=0,
        min_order=0,
    )
    planner = QuotePlanner(
        adapters={"vaquita": vaquita},
        store=store,
        cache=ResponseCache(now_wall=lambda: _NOW),
        dialog=MockDialogChannel(),
        clock=lambda: _NOW,
    )
    res = await planner.quote_list("1 leche deslactosada 1L", address=_ADDR, quote_id="q-auth-cart")
    assert res.cart_policies["vaquita"].policy == "leave"
    assert res.plan.total == 450_000
    assert res.plan.per_merchant[0].items[0].sku == "VAQ-1"
    store.close()


def test_parse_shopping_list_leading_qty_preserves_pack_multiplier() -> None:
    """Leading quantities must not be overwritten by trailing pack-count names like 'Huevos x15'."""
    text = "1 Huevos x15\n2 Leche x6\narroz 1kg x3"
    demands, unparsed = parse_shopping_list(text)

    assert unparsed == []
    assert [(d.raw_text, d.qty, d.unit) for d in demands] == [
        ("Huevos x15", 1.0, None),
        ("Leche x6", 2.0, None),
        ("arroz 1kg", 3.0, None),
    ]


@pytest.mark.asyncio
async def test_quote_list_progress_callbacks_and_merchant_error_isolation() -> None:
    store = GroceryStore(":memory:")

    class _FailingSearchAdapter(MockMerchantAdapter):
        async def search(
            self,
            query: str,
            *,
            ean: str | None = None,
            limit: int = 5,
        ) -> list[Offer]:
            raise Unavailable("HTTP 503 upstream timeout", merchant_id=self.id)

    exito = _FailingSearchAdapter(
        id="exito",
        offers=[],
        shipping_fee=250_000,
    )
    d1 = MockMerchantAdapter(
        id="d1",
        offers=[
            Offer(
                merchant_id="d1",
                sku="D1-EGGS",
                name="Huevos x15",
                price=1_150_000,
                observed_at=_NOW,
            )
        ],
        shipping_fee=200_000,
        min_order=0,
    )
    planner = QuotePlanner(
        adapters={"exito": exito, "d1": d1},
        store=store,
        cache=ResponseCache(now_wall=lambda: _NOW),
        dialog=MockDialogChannel(),
        clock=lambda: _NOW,
    )
    stages: list[tuple[str, dict[str, Any]]] = []

    def _on_progress(stage: str, payload: Any) -> None:
        stages.append((stage, dict(payload)))

    res = await planner.quote_list(
        "1 huevos",
        address=_ADDR,
        quote_id="q-progress-err",
        on_progress=_on_progress,
        continue_on_merchant_error=True,
    )

    assert len(res.plan.per_merchant) == 1
    assert res.plan.per_merchant[0].merchant == "d1"
    assert res.plan.total == 1_350_000
    assert "exito" in res.merchant_errors
    assert res.merchant_error_types["exito"] == "Unavailable"
    assert [s[0] for s in stages] == [
        "searching_merchant",
        "merchant_searched",
        "searching_merchant",
        "merchant_error",
        "checking_availability",
        "optimizing",
    ]
    err_payload = next(p for s, p in stages if s == "merchant_error")
    assert err_payload["merchant_id"] == "exito"
    assert err_payload["step"] == "search"
    store.close()


@pytest.mark.asyncio
async def test_planner_links_brand_agnostic_eggs_and_formats_runner_up() -> None:
    store = GroceryStore(":memory:")
    huevos_gp = GrocyProduct(
        id=4,
        name="Huevos x15",
        brand="Kikes",
        variant="AAA Rojo",
        size_text="15 und",
        barcodes=("7700001",),
        brand_policy="brand_agnostic",
        required_attributes=("AAA",),
        watch_price=True,
    )
    exito = MockMerchantAdapter(
        id="exito",
        offers=[
            Offer(
                merchant_id="exito",
                sku="EX-AVINAL-15",
                name="Huevos Avinal AAA x15",
                brand="Avinal",
                price=1_050_000,
                observed_at=_NOW,
            ),
            Offer(
                merchant_id="exito",
                sku="EX-KIKES-15",
                ean="7700001",
                name="Huevos Kikes AAA x15",
                brand="Kikes",
                price=1_200_000,
                observed_at=_NOW,
            ),
            Offer(
                merchant_id="exito",
                sku="EX-AA-15",
                name="Huevos AA x15",
                brand="Avinal",
                price=800_000,
                observed_at=_NOW,
            ),
        ],
        shipping_fee=0,
        min_order=0,
    )
    dialog = MockDialogChannel()
    planner = QuotePlanner(
        adapters={"exito": exito},
        store=store,
        cache=ResponseCache(now_wall=lambda: _NOW),
        dialog=dialog,
        clock=lambda: _NOW,
    )
    res = await planner.quote_list(
        "huevos",
        address=_ADDR,
        grocy_products=[huevos_gp],
        quote_id="q-eggs-aaa",
    )
    assert res.demands[0].grocy_product_id == 4
    assert res.demands[0].brand_policy == "brand_agnostic"
    assert [a.lower() for a in res.demands[0].required_attributes] == ["aaa"]
    assert res.plan.per_merchant[0].items[0].sku == "EX-AVINAL-15"
    assert "item-001" in res.runner_up_by_demand
    assert res.runner_up_by_demand["item-001"].sku == "EX-KIKES-15"

    await planner.request_plan_approval(
        res.plan,
        availabilities=res.availabilities,
        shipping_quotes=res.live_shipping_quotes,
        runner_ups=res.runner_up_by_demand,
    )
    prompt = str(dialog.asked_questions[-1]["text"])
    assert "/u)" in prompt
    assert "↳ alt: Huevos Kikes AAA x15" in prompt
    store.close()


@pytest.mark.asyncio
async def test_planner_disambiguates_grocy_multi_size_bags_before_searching() -> None:
    store = GroceryStore(":memory:")
    catalog = [
        GrocyProduct(id=14, name="Filete de Pechuga en Bolsa"),
        GrocyProduct(
            id=18,
            name="Bolsa de Basura 65x80 cm",
            size_text="65x80 cm",
            category="Aseo Casa",
        ),
        GrocyProduct(
            id=41,
            name="Bolsa Papelera Blanco Aroma 46x46 cm x30 und",
            size_text="30 und",
            category="Aseo Casa",
        ),
        GrocyProduct(
            id=114,
            name="Bolsas Mascota x50 und",
            size_text="50 und",
            category="Aseo Casa",
        ),
        GrocyProduct(
            id=112,
            name="Bolsa de Hielo Iglú 3 kg",
            brand="Iglú",
            size_text="3000 g",
        ),
        GrocyProduct(
            id=37,
            name="Mantequilla con Sal Colanta 250 g",
            brand="Colanta",
            variant="Con Sal",
            size_text="250 g",
        ),
        GrocyProduct(
            id=142,
            name="Mantequilla Sin Sal Alpina 250 g",
            brand="Alpina",
            variant="Sin Sal",
            size_text="250 g",
        ),
    ]
    d_bag, _ = parse_shopping_list("bolsas basuras", grocy_products=catalog)
    bag_cands = find_ambiguous_grocy_candidates(d_bag[0], catalog)
    assert [c.id for c in bag_cands] == [18, 41, 114]

    d_butter, _ = parse_shopping_list("mantequilla", grocy_products=catalog)
    butter_cands = find_ambiguous_grocy_candidates(d_butter[0], catalog)
    assert [c.id for c in butter_cands] == [37, 142]

    euro = MockMerchantAdapter(
        id="euro",
        offers=[
            Offer(
                merchant_id="euro",
                sku="EU-PAPELERA",
                name="Bolsa Papelera Lavanda 46x46 cm x30 und",
                price=580_000,
                observed_at=_NOW,
            ),
            Offer(
                merchant_id="euro",
                sku="EU-65X80",
                name="Bolsa de Basura Rollo 65x80 cm x10 und",
                price=356_000,
                observed_at=_NOW,
            ),
        ],
        shipping_fee=0,
        min_order=0,
    )
    exito = MockMerchantAdapter(
        id="exito",
        offers=[
            Offer(
                merchant_id="exito",
                sku="EX-51X76",
                name="Bolsa para basura apartamento 51x76 cm x10 und",
                price=205_000,
                observed_at=_NOW,
            ),
            Offer(
                merchant_id="exito",
                sku="EX-65X80",
                name="Bolsa Basura Grande 65x80 cm x10 und",
                price=320_000,
                observed_at=_NOW,
            ),
        ],
        shipping_fee=0,
        min_order=0,
    )
    dialog = MockDialogChannel(
        scripted_answers={"grocy_disambig:q-bag-disambig:item-001": "18"}
    )
    planner = QuotePlanner(
        adapters={"euro": euro, "exito": exito},
        store=store,
        cache=ResponseCache(now_wall=lambda: _NOW),
        dialog=dialog,
        clock=lambda: _NOW,
    )
    res = await planner.quote_list(
        "bolsas basuras",
        address=_ADDR,
        grocy_products=catalog,
        quote_id="q-bag-disambig",
    )
    assert res.demands[0].grocy_product_id == 18
    assert "65x80" in res.demands[0].required_attributes
    assert res.proposed_grocy_products == ()
    assert res.plan.per_merchant[0].merchant == "exito"
    assert res.plan.per_merchant[0].items[0].sku == "EX-65X80"
    assert res.runner_up_by_demand["item-001"].sku == "EU-65X80"
    assert res.runner_up_by_demand["item-001"].unit_price_norm == 35_600
    store.close()


@pytest.mark.asyncio
async def test_cleaned_three_bag_taxonomy_search_query_routes_to_organic_pet_bags() -> None:
    store = GroceryStore(":memory:")
    catalog = [
        GrocyProduct(
            id=18,
            name="Bolsa de Basura Grande Negra (65x80 cm)",
            size_text="65x80 cm",
            category="Aseo Casa",
            brand_policy="brand_agnostic",
            required_attributes=("65x80",),
            search_query="bolsa basura 65x80",
        ),
        GrocyProduct(
            id=41,
            name="Bolsa de Basura Mediana Baño (46x46 cm)",
            size_text="46x46 cm",
            category="Aseo Casa",
            brand_policy="brand_agnostic",
            required_attributes=("46x46",),
            search_query="bolsa papelera 46x46",
        ),
        GrocyProduct(
            id=114,
            name="Bolsa de Basura Pequeña Orgánicos",
            variant="Mascota",
            size_text="50 und",
            category="Aseo Casa",
            brand_policy="brand_agnostic",
            required_attributes=("mascota",),
            search_query="bolsas mascota",
        ),
        GrocyProduct(id=112, name="Bolsa de Hielo 3 kg", size_text="3000 g", category="Bebidas"),
    ]
    d_bag, _ = parse_shopping_list("bolsas basuras", grocy_products=catalog)
    cands = find_ambiguous_grocy_candidates(d_bag[0], catalog)
    assert [c.id for c in cands] == [18, 41, 114]

    euro = MockMerchantAdapter(
        id="euro",
        offers=[
            Offer(
                merchant_id="euro",
                sku="EU-PET-50",
                name="Bolsas Mascota x50 und",
                price=550_000,
                observed_at=_NOW,
            ),
            Offer(
                merchant_id="euro",
                sku="EU-65X80",
                name="Bolsa Basura 65x80 cm x10 und",
                price=356_000,
                observed_at=_NOW,
            ),
        ],
        shipping_fee=0,
        min_order=0,
    )
    dialog = MockDialogChannel(scripted_answers={"grocy_disambig:q-3bags:item-001": "114"})
    planner = QuotePlanner(
        adapters={"euro": euro},
        store=store,
        cache=ResponseCache(now_wall=lambda: _NOW),
        dialog=dialog,
        clock=lambda: _NOW,
    )
    res = await planner.quote_list(
        "bolsas basuras",
        address=_ADDR,
        grocy_products=catalog,
        quote_id="q-3bags",
    )
    assert res.demands[0].grocy_product_id == 114
    assert res.demands[0].raw_text == "bolsas mascota"
    assert res.plan.per_merchant[0].items[0].sku == "EU-PET-50"
    store.close()


def test_unique_head_noun_containment_links_cleanly_without_false_positives() -> None:
    catalog = [
        GrocyProduct(
            id=37,
            name="Mantequilla con Sal Colanta 250 g",
            brand="Colanta",
            variant="Con Sal",
            size_text="250 g",
            brand_policy="brand_locked",
        ),
        GrocyProduct(
            id=92,
            name="Quesito Fresco El Zarzal 400 g",
            brand="El Zarzal",
            size_text="400 g",
            brand_policy="brand_locked",
        ),
        GrocyProduct(
            id=81,
            name="Detergente Líquido Ropa 1800 ml",
            size_text="1800 ml",
            category="Aseo Casa",
            brand_policy="brand_agnostic",
            search_query="detergente liquido 1800 ml",
        ),
        GrocyProduct(
            id=169,
            name="Shampoo Pantene Bambú 400 ml",
            brand="Pantene",
            variant="Bambú",
            size_text="400 ml",
            brand_policy="brand_locked",
        ),
        GrocyProduct(
            id=117,
            name="Churu Gato Salmón 4x14 g",
            brand="Churu",
            variant="Salmón",
            size_text="56 g",
        ),
        GrocyProduct(
            id=64,
            name="Lavaloza Líquido Limón 2x1500 ml",
            variant="Limón",
            size_text="2x1500 ml",
            brand_policy="brand_agnostic",
        ),
        GrocyProduct(
            id=125,
            name="Desodorante Hombre Nivea Black & White 50 ml",
            brand="Nivea",
            brand_policy="brand_locked",
        ),
        GrocyProduct(
            id=126,
            name="Desodorante Mujer Rexona Clinical Classic 50 ml",
            brand="Rexona",
            brand_policy="brand_locked",
        ),
    ]
    demands, _ = parse_shopping_list(
        "mantequilla, quesito, detergente, shampoo, salmón, limón, mantequilla sin sal, "
        "desodorante",
        grocy_products=catalog,
    )
    by_raw = {d.raw_text: d for d in demands}
    assert by_raw["mantequilla"].grocy_product_id == 37
    assert by_raw["mantequilla"].brand_lock is True
    assert by_raw["quesito"].grocy_product_id == 92
    assert by_raw["detergente"].grocy_product_id == 81
    assert by_raw["detergente"].brand_policy == "brand_agnostic"
    assert by_raw["shampoo"].grocy_product_id == 169

    # Head-noun & incompatible-attribute guards prevent false linking
    assert by_raw["salmón"].grocy_product_id is None
    assert by_raw["limón"].grocy_product_id is None
    assert by_raw["mantequilla sin sal"].grocy_product_id is None

    # Multi-match stays unlinked so find_ambiguous_grocy_candidates presents all options
    assert by_raw["desodorante"].grocy_product_id is None
    assert [c.id for c in find_ambiguous_grocy_candidates(by_raw["desodorante"], catalog)] == [
        125,
        126,
    ]


def test_parse_shopping_list_ignores_cart_commands_and_short_replies() -> None:
    demands, unparsed = parse_shopping_list("Agrega al carrito\nLlenar el carrito\nOk\n2 huevos")
    assert len(demands) == 1
    assert demands[0].raw_text == "huevos"
    assert demands[0].qty == 2.0
    assert unparsed == ["Agrega al carrito", "Llenar el carrito", "Ok"]

