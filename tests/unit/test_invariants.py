"""Unit tests for core/invariants.py (INV-1..INV-8 and NFR-3)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from custom_components.grocery_hub.core import invariants
from custom_components.grocery_hub.core.adapters.base import (
    MerchantAdapter,
    MockMerchantAdapter,
    execute_guarded_add_to_cart,
)
from custom_components.grocery_hub.core.errors import (
    CartPolicyRequiredError,
    InvariantViolationError,
    LoginLockoutError,
    OrderPlacementDisabledError,
    ParseError,
    PlanApprovalRequiredError,
)
from custom_components.grocery_hub.core.models import (
    CartPolicyChoice,
    CartSnapshot,
    PlanApproval,
    PurchasePlan,
    QtySku,
)

if TYPE_CHECKING:
    from datetime import datetime
    from pathlib import Path

pytestmark = pytest.mark.unit


def test_inv1_order_placement_disabled_and_no_place_order_on_protocol(
    mock_adapter: MockMerchantAdapter,
) -> None:
    assert invariants.ORDER_PLACEMENT_ENABLED is False
    invariants.assert_order_placement_disabled()
    assert not hasattr(MerchantAdapter, "place_order")
    invariants.assert_adapter_has_no_place_order(mock_adapter)

    with pytest.raises(OrderPlacementDisabledError):
        invariants.guard_no_order_placement("place_order")

    class BadAdapter:
        id = "bad"

        async def place_order(self) -> None:
            return None

    with pytest.raises(OrderPlacementDisabledError):
        invariants.assert_adapter_has_no_place_order(BadAdapter())


@pytest.mark.parametrize(
    "forbidden_url",
    [
        "https://www.exito.com/checkout",
        "https://www.exito.com/checkout/#/payment",
        "https://www.exito.com/api/checkout/pub/orderForm/abc123/transaction",
        "https://www.exito.com/api/checkout/pub/orders",
        "https://www.exito.com/api/checkout/pvt/orders",
        "https://checkout.placetopay.com/session/xyz",
        "https://api.payu.com/payments/process",
        "https://www.example.com/api/placeOrder",
    ],
)
def test_inv1_denylist_blocks_checkout_and_payment_urls(forbidden_url: str) -> None:
    assert invariants.matches_denylist(forbidden_url) is not None
    with pytest.raises(OrderPlacementDisabledError):
        invariants.assert_url_not_denylisted(forbidden_url, merchant_id="exito")


@pytest.mark.parametrize(
    "allowed_url",
    [
        "https://www.exito.com/api/io/_v/api/intelligent-search/product_search/?query=leche",
        "https://www.exito.com/api/checkout/pub/regions?country=COL&postalCode=050021",
        "https://www.exito.com/api/checkout/pub/orderForms/simulation",
        "https://www.exito.com/api/checkout/pub/orderForm",
        "https://www.exito.com/api/oms/user/orders",
    ],
)
def test_inv1_denylist_allows_read_and_simulation_urls(allowed_url: str) -> None:
    assert invariants.matches_denylist(allowed_url) is None
    invariants.assert_url_not_denylisted(allowed_url, merchant_id="exito")


def test_load_denylist_file(tmp_path: Path) -> None:
    deny_file = tmp_path / "denylist.txt"
    deny_file.write_text("# comment\n\n/custom-pay\nplacetopay\n", encoding="utf-8")
    patterns = invariants.load_denylist_file(deny_file)
    assert patterns == ("/custom-pay", "placetopay")
    assert invariants.matches_denylist("https://shop.test/custom-pay", patterns) == "/custom-pay"


async def test_inv2_dual_approval_gates_cart_mutation(
    mock_adapter: MockMerchantAdapter,
    sample_purchase_plan: PurchasePlan,
    sample_approval: PlanApproval,
    existing_cart_snapshot: CartSnapshot,
    include_policy: CartPolicyChoice,
    now_utc: datetime,
) -> None:
    mock_adapter.require_dual_approval = True
    items = [QtySku(sku="1001", qty=2, seller="1")]

    # Direct add_to_cart blocked when require_dual_approval=True
    with pytest.raises(PlanApprovalRequiredError):
        await mock_adapter.add_to_cart(items)

    # Missing policy choice blocked
    with pytest.raises(CartPolicyRequiredError):
        await execute_guarded_add_to_cart(
            mock_adapter,
            items=items,
            plan=sample_purchase_plan,
            policy_choice=None,
            plan_approval=sample_approval,
        )

    # Missing plan approval blocked
    with pytest.raises(PlanApprovalRequiredError):
        await execute_guarded_add_to_cart(
            mock_adapter,
            items=items,
            plan=sample_purchase_plan,
            policy_choice=include_policy,
            plan_approval=None,
        )

    # Hash mismatch blocked
    bad_hash_approval = PlanApproval(
        quote_id=sample_approval.quote_id,
        basket_hash="deadbeef",
        max_total=sample_approval.max_total,
        approved_at=now_utc,
    )
    with pytest.raises(PlanApprovalRequiredError):
        await execute_guarded_add_to_cart(
            mock_adapter,
            items=items,
            plan=sample_purchase_plan,
            policy_choice=include_policy,
            plan_approval=bad_hash_approval,
        )

    # Max total exceeded blocked
    low_max_approval = PlanApproval(
        quote_id=sample_approval.quote_id,
        basket_hash=sample_approval.basket_hash,
        max_total=sample_purchase_plan.total - 1,
        approved_at=now_utc,
    )
    with pytest.raises(PlanApprovalRequiredError):
        await execute_guarded_add_to_cart(
            mock_adapter,
            items=items,
            plan=sample_purchase_plan,
            policy_choice=include_policy,
            plan_approval=low_max_approval,
        )

    # Non-empty cart with policy="leave" blocked
    await mock_adapter.restore_cart(existing_cart_snapshot)
    leave_policy = CartPolicyChoice(
        merchant_id="mock_exito",
        policy="leave",
        decided_at=now_utc,
        timed_out=True,
    )
    with pytest.raises(CartPolicyRequiredError):
        await execute_guarded_add_to_cart(
            mock_adapter,
            items=items,
            plan=sample_purchase_plan,
            policy_choice=leave_policy,
            plan_approval=sample_approval,
        )

    # Replace without snapshot or confirmed removed items blocked
    replace_no_confirm = CartPolicyChoice(
        merchant_id="mock_exito",
        policy="replace",
        decided_at=now_utc,
        snapshot=existing_cart_snapshot,
        removed_items_confirmed=(),
        confirmed_by_owner=False,
    )
    with pytest.raises(CartPolicyRequiredError):
        await execute_guarded_add_to_cart(
            mock_adapter,
            items=items,
            plan=sample_purchase_plan,
            policy_choice=replace_no_confirm,
            plan_approval=sample_approval,
        )

    # Replace with snapshot + exact confirmed items succeeds, and restore brings back old cart
    replace_valid = CartPolicyChoice(
        merchant_id="mock_exito",
        policy="replace",
        decided_at=now_utc,
        snapshot=existing_cart_snapshot,
        removed_items_confirmed=existing_cart_snapshot.items,
        confirmed_by_owner=True,
    )
    new_cart = await mock_adapter.add_to_cart_with_approval(
        items,
        plan=sample_purchase_plan,
        policy_choice=replace_valid,
        plan_approval=sample_approval,
    )
    assert [(i.sku, i.qty) for i in new_cart.items] == [("1001", 2)]

    await mock_adapter.restore_cart(existing_cart_snapshot)
    restored = await mock_adapter.read_cart()
    assert [(i.sku, i.qty) for i in restored.items] == [("1002", 1)]


async def test_inv2_rejects_duplicate_qty_bypass_and_allows_split_demands(
    mock_adapter: MockMerchantAdapter,
    sample_purchase_plan: PurchasePlan,
    sample_approval: PlanApproval,
    include_policy: CartPolicyChoice,
    now_utc: datetime,
) -> None:
    from custom_components.grocery_hub.core.models import (
        MerchantPlan,
        PlanItem,
        compute_basket_hash,
    )

    # Duplicate QtySku entries summing to 4 > approved qty 2 must fail
    with pytest.raises(PlanApprovalRequiredError, match="exceeds approved qty"):
        await execute_guarded_add_to_cart(
            mock_adapter,
            items=[QtySku(sku="1001", qty=2, seller="1"), QtySku(sku="1001", qty=2, seller="1")],
            plan=sample_purchase_plan,
            policy_choice=include_policy,
            plan_approval=sample_approval,
        )

    # Wrong seller must fail
    with pytest.raises(PlanApprovalRequiredError, match="seller"):
        await execute_guarded_add_to_cart(
            mock_adapter,
            items=[QtySku(sku="1001", qty=1, seller="999")],
            plan=sample_purchase_plan,
            policy_choice=include_policy,
            plan_approval=sample_approval,
        )

    # Split-demand PlanItems (1 + 2 = 3) must accept aggregated QtySku(qty=3)
    split_items = (
        PlanItem(
            demand_id="d1",
            sku="1001",
            name="Leche Alquería Deslactosada 1L",
            qty=1,
            unit_price=520_000,
            line_total=520_000,
            match_level="exact_sku",
            substitution=False,
            observed_at=now_utc,
            seller="1",
        ),
        PlanItem(
            demand_id="d2",
            sku="1001",
            name="Leche Alquería Deslactosada 1L",
            qty=2,
            unit_price=520_000,
            line_total=1_040_000,
            match_level="exact_sku",
            substitution=False,
            observed_at=now_utc,
            seller="1",
        ),
    )
    mp = MerchantPlan(
        merchant="mock_exito",
        subtotal=1_560_000,
        shipping_fee=600_000,
        items=split_items,
    )
    b_hash = compute_basket_hash((mp,))
    split_plan = PurchasePlan(
        quote_id="quote-split",
        generated_at=now_utc,
        total=2_160_000,
        basket_hash=b_hash,
        max_total=2_160_000,
        per_merchant=(mp,),
    )
    split_approval = PlanApproval(
        quote_id="quote-split",
        basket_hash=b_hash,
        max_total=2_160_000,
        approved_at=now_utc,
    )

    cart = await execute_guarded_add_to_cart(
        mock_adapter,
        items=[QtySku(sku="1001", qty=3, seller="1")],
        plan=split_plan,
        policy_choice=include_policy,
        plan_approval=split_approval,
    )
    assert [(i.sku, i.qty) for i in cart.items] == [("1001", 3)]


def test_inv5_login_attempt_guard() -> None:
    guard = invariants.LoginAttemptGuard()
    guard.check_allowed("exito")

    assert guard.record_failure("exito") == 1
    guard.check_allowed("exito")

    with pytest.raises(LoginLockoutError):
        guard.record_failure("exito")
    assert guard.is_locked("exito")

    with pytest.raises(LoginLockoutError):
        guard.check_allowed("exito")

    guard.reset("exito")
    assert not guard.is_locked("exito")

    # Captcha / OTP escalates immediately on first occurrence
    with pytest.raises(LoginLockoutError) as exc_info:
        guard.record_failure("euro", challenge="captcha")
    assert exc_info.value.challenge_type == "captcha"
    assert guard.is_locked("euro")


def test_login_guard_exports_and_restores_lock_state() -> None:
    guard = invariants.LoginAttemptGuard()
    changes: list[int] = []
    guard.on_change = lambda: changes.append(1)

    assert guard.record_failure("exito") == 1
    assert guard.lock_reason("exito") is None
    with pytest.raises(LoginLockoutError):
        guard.record_failure("exito")

    assert guard.lock_reason("exito") == "max_consecutive_failures"
    assert guard.locked_merchants() == {"exito": "max_consecutive_failures"}
    assert changes, "every state change must notify the persistence hook"

    state = guard.export_state()
    assert state["exito"]["failures"] == 2

    restarted = invariants.LoginAttemptGuard()
    restarted.restore_state(state)
    assert restarted.is_locked("exito")
    with pytest.raises(LoginLockoutError):
        restarted.check_allowed("exito")

    # Malformed payloads must never unlock or crash the guard.
    restarted.restore_state("not-a-mapping")
    restarted.restore_state({"exito": {"failures": "two"}, 7: {"failures": 1}})
    assert restarted.lock_reason("exito") == "max_consecutive_failures"

    restarted.reset("exito")
    assert not restarted.is_locked("exito")
    assert restarted.export_state() == {}


def test_login_guard_on_change_sees_lock_reason_synchronously() -> None:
    guard = invariants.LoginAttemptGuard()
    seen_snapshots: list[dict[str, dict[str, object]]] = []
    guard.on_change = lambda: seen_snapshots.append(guard.export_state())

    assert guard.record_failure("exito") == 1
    assert seen_snapshots[-1] == {"exito": {"failures": 1}}

    with pytest.raises(LoginLockoutError):
        guard.record_failure("exito")
    assert seen_snapshots[-1] == {
        "exito": {"failures": 2, "reason": "max_consecutive_failures"}
    }

    with pytest.raises(LoginLockoutError):
        guard.record_failure("d1", challenge="otp")
    assert seen_snapshots[-1]["d1"] == {"failures": 1, "reason": "otp"}


def test_inv6_llm_output_boundary() -> None:
    def _schema(data: dict[str, object]) -> dict[str, object]:
        if "available" not in data:
            raise ValueError("missing available")
        return data

    assert invariants.validate_llm_output({"available": True, "price": 5000}, _schema) == {
        "available": True,
        "price": 5000,
    }

    with pytest.raises(InvariantViolationError):
        invariants.validate_llm_output(
            {"available": True, "nested": {"password": "secret"}},
            _schema,
        )

    with pytest.raises(ParseError):
        invariants.validate_llm_output({"price": 5000}, _schema)


def test_nfr3_zero_homeassistant_imports_in_core(tmp_path: Path) -> None:
    assert invariants.verify_no_homeassistant_imports() == []
    invariants.assert_no_homeassistant_imports()

    bad_file = tmp_path / "bad_core.py"
    bad_file.write_text("import homeassistant.core\n", encoding="utf-8")
    violations = invariants.verify_no_homeassistant_imports(tmp_path)
    assert len(violations) == 1
    with pytest.raises(InvariantViolationError):
        invariants.assert_no_homeassistant_imports(tmp_path)
