"""Reusable MerchantAdapter protocol contract tests (§6.1, INV-1, INV-2, INV-5, INV-8)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from custom_components.grocery_hub.core import (
    AdapterCapabilities,
    Address,
    CartPolicyChoice,
    CartSnapshot,
    MerchantAdapter,
    MockMerchantAdapter,
    PlanApproval,
    PurchasePlan,
    QtySku,
    assert_adapter_has_no_place_order,
    ensure_money,
    execute_guarded_add_to_cart,
    is_live_cart_tests_enabled,
)
from custom_components.grocery_hub.core.errors import (
    AuthError,
    CartPolicyRequiredError,
    LoginLockoutError,
    PlanApprovalRequiredError,
)

if TYPE_CHECKING:
    from datetime import datetime

pytestmark = pytest.mark.contract


class MerchantAdapterContractTests:
    """Reusable contract suite for MockMerchantAdapter and WP2.x real adapters."""

    async def test_protocol_and_no_place_order(self, adapter: MerchantAdapter) -> None:
        assert isinstance(adapter, MerchantAdapter)
        assert_adapter_has_no_place_order(adapter)
        caps = adapter.capabilities()
        assert isinstance(caps, AdapterCapabilities)
        assert isinstance(await adapter.health_canary(), bool)

    async def test_search_returns_integer_money_offers(
        self,
        adapter: MerchantAdapter,
    ) -> None:
        offers = await adapter.search("leche", limit=5)
        assert len(offers) >= 1
        for offer in offers:
            assert offer.merchant_id == adapter.id
            ensure_money(offer.price, field_name="offer.price")
            if offer.list_price is not None:
                ensure_money(offer.list_price, field_name="offer.list_price")

    async def test_availability_and_shipping_do_not_mutate_cart(
        self,
        adapter: MerchantAdapter,
        sample_address: Address,
    ) -> None:
        cart_before = await adapter.read_cart()
        offers = await adapter.search("leche", limit=1)
        items = [QtySku(sku=offers[0].sku, qty=1, seller=offers[0].seller)]

        availability = await adapter.check_availability(items, sample_address)
        assert len(availability) == 1
        assert availability[0].sku == offers[0].sku

        quote = await adapter.estimate_shipping(items, sample_address)
        ensure_money(quote.subtotal, field_name="quote.subtotal")
        ensure_money(quote.fee, field_name="quote.fee")

        cart_after = await adapter.read_cart()
        assert cart_after.items == cart_before.items
        assert cart_after.subtotal == cart_before.subtotal

    async def test_orders_have_integer_money(self, adapter: MerchantAdapter) -> None:
        orders = await adapter.get_orders()
        for order in orders:
            assert order.merchant_id == adapter.id
            ensure_money(order.total, field_name="order.total")
            for line in order.lines:
                ensure_money(line.unit_price, field_name="line.unit_price")
                ensure_money(line.line_total, field_name="line.line_total")

    async def test_snapshot_and_restore_roundtrip(self, adapter: MerchantAdapter) -> None:
        snap = await adapter.snapshot_cart()
        assert isinstance(snap, CartSnapshot)
        await adapter.restore_cart(snap)
        after = await adapter.read_cart()
        assert after.items == snap.items
        assert after.subtotal == snap.subtotal

    async def test_guarded_add_to_cart_rejects_unapproved(
        self,
        adapter: MerchantAdapter,
        sample_purchase_plan: PurchasePlan,
        sample_approval: PlanApproval,
        include_policy: CartPolicyChoice,
    ) -> None:
        items = [QtySku(sku="1001", qty=1, seller="1")]
        with pytest.raises(CartPolicyRequiredError):
            await execute_guarded_add_to_cart(
                adapter,
                items=items,
                plan=sample_purchase_plan,
                policy_choice=None,
                plan_approval=sample_approval,
            )
        with pytest.raises(PlanApprovalRequiredError):
            await execute_guarded_add_to_cart(
                adapter,
                items=items,
                plan=sample_purchase_plan,
                policy_choice=include_policy,
                plan_approval=None,
            )


class TestMockMerchantAdapterContract(MerchantAdapterContractTests):
    """Contract compliance run against MockMerchantAdapter plus mock-specific checks."""

    @pytest.fixture
    def adapter(self, mock_adapter: MockMerchantAdapter) -> MerchantAdapter:
        return mock_adapter

    async def test_undeliverable_item_flagged_without_touching_cart(
        self,
        mock_adapter: MockMerchantAdapter,
        sample_address: Address,
    ) -> None:
        results = await mock_adapter.check_availability(
            [QtySku(sku="9999", qty=1, seller="1")],
            sample_address,
        )
        assert len(results) == 1
        assert results[0].deliverable is False
        assert results[0].reason == "cannotBeDelivered"
        assert (await mock_adapter.read_cart()).is_empty

    async def test_free_shipping_threshold_reflected(
        self,
        mock_adapter: MockMerchantAdapter,
        sample_address: Address,
    ) -> None:
        small = await mock_adapter.estimate_shipping(
            [QtySku(sku="1001", qty=1, seller="1")],
            sample_address,
        )
        assert small.fee == 600_000

        large = await mock_adapter.estimate_shipping(
            [QtySku(sku="1001", qty=20, seller="1")],
            sample_address,
        )
        assert large.fee == 0

    async def test_login_guard_enforced(self, mock_adapter: MockMerchantAdapter) -> None:
        mock_adapter.login_failures_to_simulate = 2
        with pytest.raises(AuthError):
            await mock_adapter.login()
        with pytest.raises(LoginLockoutError):
            await mock_adapter.login()

    async def test_mock_dual_approved_add_and_restore(
        self,
        mock_adapter: MockMerchantAdapter,
        sample_purchase_plan: PurchasePlan,
        sample_approval: PlanApproval,
        include_policy: CartPolicyChoice,
    ) -> None:
        snap_before = await mock_adapter.snapshot_cart()
        items = [QtySku(sku="1001", qty=2, seller="1")]
        updated = await mock_adapter.add_to_cart_with_approval(
            items,
            plan=sample_purchase_plan,
            policy_choice=include_policy,
            plan_approval=sample_approval,
        )
        assert len(updated.items) == 1
        assert updated.items[0].sku == "1001"
        assert updated.items[0].qty == 2

        await mock_adapter.restore_cart(snap_before)
        restored = await mock_adapter.read_cart()
        assert restored.items == snap_before.items


@pytest.mark.live_cart
@pytest.mark.skipif(
    not is_live_cart_tests_enabled(),
    reason="Live cart mutation tests require GROCERY_LIVE_CART=1",
)
async def test_live_cart_gate_marker_example(
    mock_adapter: MockMerchantAdapter,
    sample_purchase_plan: PurchasePlan,
    sample_approval: PlanApproval,
    include_policy: CartPolicyChoice,
    now_utc: datetime,
) -> None:
    """Reference gated cart-mutating test pattern (snapshot -> mutate -> restore)."""
    _ = now_utc
    before = await mock_adapter.snapshot_cart()
    try:
        after = await execute_guarded_add_to_cart(
            mock_adapter,
            items=[QtySku(sku="1001", qty=2, seller="1")],
            plan=sample_purchase_plan,
            policy_choice=include_policy,
            plan_approval=sample_approval,
        )
        assert not after.is_empty
    finally:
        await mock_adapter.restore_cart(before)
