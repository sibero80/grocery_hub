"""Adapter, HTTP session factory, and browser backend contracts (§6.1, §6.4, INV-1..INV-5)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable
from uuid import uuid4

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

from ..errors import AuthError, Unavailable
from ..invariants import (
    LoginAttemptGuard,
    assert_adapter_has_no_place_order,
    validate_cart_mutation_gate,
)
from ..models import (
    AdapterCapabilities,
    Address,
    Availability,
    CapabilityMode,
    CartItem,
    CartPolicyChoice,
    CartSnapshot,
    Offer,
    Order,
    PlanApproval,
    PurchasePlan,
    QtySku,
    ShippingQuote,
)
from ..money import Money, ensure_money, multiply_money, sum_money


@runtime_checkable
class HttpResponse(Protocol):
    """Minimal async HTTP response surface returned by RateLimitedHttpClient."""

    @property
    def status(self) -> int:
        """HTTP status code."""
        ...

    @property
    def headers(self) -> Mapping[str, str]:
        """Response headers."""
        ...

    @property
    def url(self) -> str:
        """Final response URL."""
        ...

    async def text(self) -> str:
        """Read response body as UTF-8 text."""
        ...

    async def json(self) -> Any:  # noqa: ANN401
        """Decode response body as JSON."""
        ...

    async def read(self) -> bytes:
        """Read raw response bytes."""
        ...


@runtime_checkable
class RateLimitedHttpClient(Protocol):
    """Per-(merchant, logical session) HTTP client backed by the central limiter (INV-4)."""

    async def request(self, method: str, url: str, **kwargs: object) -> HttpResponse:
        """Perform a rate-limited, denylist-checked HTTP request."""
        ...

    async def get(self, url: str, **kwargs: object) -> HttpResponse:
        """Perform a rate-limited GET request."""
        ...

    async def post(self, url: str, **kwargs: object) -> HttpResponse:
        """Perform a rate-limited POST request."""
        ...

    def get_cookies(self) -> dict[str, str]:
        """Return a copy of session cookies."""
        ...

    def set_cookies(self, cookies: Mapping[str, str]) -> None:
        """Load persisted session cookies into this client's cookie jar."""
        ...


@runtime_checkable
class HttpSessionFactory(Protocol):
    """Central factory enforcing INV-4 rate limiting and per-merchant cookie jars."""

    def for_merchant(
        self,
        merchant_id: str,
        *,
        session_key: str = "default",
    ) -> RateLimitedHttpClient:
        """Return the shared rate-limited HTTP client for (merchant_id, session_key)."""
        ...

    async def close_merchant(self, merchant_id: str) -> None:
        """Close all HTTP sessions for a merchant."""
        ...

    async def close_all(self) -> None:
        """Close all managed HTTP sessions."""
        ...


@runtime_checkable
class BrowserBackend(Protocol):
    """CDP-based browser backend protocol for login brokering and fallback (§6.4)."""

    async def new_context(self, merchant_id: str) -> str:
        """Create an isolated incognito browser context and return its context_id."""
        ...

    async def goto(self, context_id: str, url: str, *, wait_until: str = "load") -> None:
        """Navigate the context's active page to url."""
        ...

    async def fill(self, context_id: str, selector: str, value: str) -> None:
        """Fill an input element matching selector."""
        ...

    async def click(self, context_id: str, selector: str) -> None:
        """Click an element matching selector."""
        ...

    async def wait_for_response(
        self,
        context_id: str,
        url_pattern: str,
        *,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """Wait for a network response matching url_pattern and return captured metadata/body."""
        ...

    async def get_cookies(self, context_id: str) -> list[dict[str, Any]]:
        """Extract cookies from the isolated context."""
        ...

    async def set_cookies(self, context_id: str, cookies: list[dict[str, Any]]) -> None:
        """Inject cookies into the isolated context."""
        ...

    async def capture_har(self, context_id: str) -> dict[str, Any]:
        """Return captured network entries for the context (caller must scrub per INV-3)."""
        ...

    async def close_context(self, context_id: str) -> None:
        """Close the isolated browser context without disturbing other consumers."""
        ...

    async def close(self) -> None:
        """Disconnect cleanly from the CDP endpoint."""
        ...


@runtime_checkable
class MerchantAdapter(Protocol):
    """Unified merchant adapter contract (§6.1).

    INV-1: MUST NOT define place_order before Phase 3.
    """

    id: str

    def capabilities(self) -> AdapterCapabilities:
        """Report which mechanism (api/script/browser/none) backs each primitive."""
        ...

    async def health_canary(self) -> bool:
        """Run a cheap schema-drift canary query; raise SchemaDrift on shape breakage."""
        ...

    async def login(self) -> None:
        """Establish or reuse an authenticated session (idempotent, INV-5 enforced)."""
        ...

    async def get_orders(self, since: date | None = None) -> list[Order]:
        """P-1: Fetch historical orders with line items."""
        ...

    async def search(
        self,
        query: str,
        *,
        ean: str | None = None,
        limit: int = 10,
    ) -> list[Offer]:
        """P-2: Search catalog by free text or EAN."""
        ...

    async def check_availability(
        self,
        items: list[QtySku],
        address: Address,
    ) -> list[Availability]:
        """P-3: Check deliverability to address using stateless methods where available."""
        ...

    async def estimate_shipping(
        self,
        items: list[QtySku],
        address: Address,
    ) -> ShippingQuote:
        """P-5: Estimate shipping fee, ETA, and free-shipping threshold without cart mutation."""
        ...

    async def read_cart(self) -> CartSnapshot:
        """Read current cart contents without modifying state (INV-2)."""
        ...

    async def snapshot_cart(self) -> CartSnapshot:
        """Capture an immutable CartSnapshot prior to any replace operation (INV-2)."""
        ...

    async def restore_cart(self, snapshot: CartSnapshot) -> None:
        """Restore cart contents from a previously captured CartSnapshot (INV-2)."""
        ...

    async def add_to_cart(self, items: list[QtySku]) -> CartSnapshot:
        """P-4: Mutate cart only after INV-2 dual approval has been validated."""
        ...


async def execute_guarded_add_to_cart(
    adapter: MerchantAdapter,
    *,
    items: Sequence[QtySku],
    plan: PurchasePlan,
    policy_choice: CartPolicyChoice | None,
    plan_approval: PlanApproval | None,
) -> CartSnapshot:
    """INV-2 wrapper that validates dual approval, handles replace/snapshot, and adds items."""
    assert_adapter_has_no_place_order(adapter)
    current_cart = await adapter.read_cart()
    validate_cart_mutation_gate(
        merchant_id=adapter.id,
        items_to_add=items,
        plan=plan,
        policy_choice=policy_choice,
        plan_approval=plan_approval,
        current_cart=current_cart,
    )

    if (
        policy_choice is not None
        and policy_choice.policy == "replace"
        and not current_cart.is_empty
    ):
        empty_snapshot = CartSnapshot(
            merchant_id=adapter.id,
            captured_at=datetime.now(tz=UTC),
            items=(),
            subtotal=0,
            snapshot_id=f"clear-{uuid4().hex[:8]}",
        )
        await adapter.restore_cart(empty_snapshot)

    return await adapter.add_to_cart(list(items))


@dataclass(slots=True)
class MockMerchantAdapter:
    """Deterministic in-memory MerchantAdapter with snapshot, restore, and INV-2/5 support."""

    id: str = "mock_merchant"
    offers: list[Offer] = field(default_factory=list)
    orders: list[Order] = field(default_factory=list)
    undeliverable_skus: dict[str, str] = field(default_factory=dict)
    max_qty_by_sku: dict[str, int] = field(default_factory=dict)
    shipping_fee: Money = 800_000
    free_over: Money | None = 10_000_000
    min_order: Money | None = 2_000_000
    eta_text: str = "Mañana 08:00-12:00"
    logged_in: bool = False
    login_failures_to_simulate: int = 0
    login_challenge_to_simulate: str | None = None
    login_guard: LoginAttemptGuard = field(default_factory=LoginAttemptGuard)
    canary_ok: bool = True
    cart_items: list[CartItem] = field(default_factory=list)
    snapshots: list[CartSnapshot] = field(default_factory=list)
    require_dual_approval: bool = False
    _authorized_next_add: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        ensure_money(self.shipping_fee, field_name="MockMerchantAdapter.shipping_fee")
        if self.free_over is not None:
            ensure_money(self.free_over, field_name="MockMerchantAdapter.free_over")
        if self.min_order is not None:
            ensure_money(self.min_order, field_name="MockMerchantAdapter.min_order")

    def capabilities(self) -> AdapterCapabilities:
        """Return full API capabilities for test simulations."""
        return AdapterCapabilities(
            get_orders=CapabilityMode.API,
            search=CapabilityMode.API,
            check_availability=CapabilityMode.API,
            add_to_cart=CapabilityMode.API,
            estimate_shipping=CapabilityMode.API,
        )

    async def health_canary(self) -> bool:
        """Return configured canary status."""
        return self.canary_ok

    async def login(self) -> None:
        """Simulate idempotent login with INV-5 failure/challenge guarding."""
        if self.logged_in:
            return
        self.login_guard.check_allowed(self.id)

        if self.login_challenge_to_simulate is not None:
            self.login_guard.record_failure(
                self.id,
                challenge=self.login_challenge_to_simulate,
            )

        if self.login_failures_to_simulate > 0:
            self.login_failures_to_simulate -= 1
            self.login_guard.record_failure(self.id)
            raise AuthError("Simulated credential failure", merchant_id=self.id)

        self.login_guard.record_success(self.id)
        self.logged_in = True

    async def get_orders(self, since: date | None = None) -> list[Order]:
        """Return seeded historical orders optionally filtered by placed_at date."""
        if since is None:
            return list(self.orders)
        return [o for o in self.orders if o.placed_at.date() >= since]

    async def search(
        self,
        query: str,
        *,
        ean: str | None = None,
        limit: int = 10,
    ) -> list[Offer]:
        """Search seeded offers by EAN or case-insensitive substring."""
        if ean is not None:
            matched = [o for o in self.offers if o.ean == ean]
            return matched[:limit]

        q_tokens = [tok for tok in query.lower().split() if tok]
        if not q_tokens:
            return list(self.offers[:limit])

        results = []
        for offer in self.offers:
            haystack = f"{offer.name} {offer.brand or ''} {offer.sku}".lower()
            if all(tok in haystack for tok in q_tokens):
                results.append(offer)
        return results[:limit]

    async def check_availability(
        self,
        items: list[QtySku],
        address: Address,
    ) -> list[Availability]:
        """Check deliverability without mutating the cart."""
        now = datetime.now(tz=UTC)
        addr_hash = address.address_hash()
        offer_by_sku = {o.sku: o for o in self.offers}
        results: list[Availability] = []

        for req in items:
            if req.sku in self.undeliverable_skus:
                results.append(
                    Availability(
                        merchant_id=self.id,
                        sku=req.sku,
                        deliverable=False,
                        reason=self.undeliverable_skus[req.sku],
                        max_qty=0,
                        checked_at=now,
                        address_hash=addr_hash,
                    )
                )
            elif req.sku not in offer_by_sku:
                results.append(
                    Availability(
                        merchant_id=self.id,
                        sku=req.sku,
                        deliverable=False,
                        reason="sku_not_found",
                        max_qty=0,
                        checked_at=now,
                        address_hash=addr_hash,
                    )
                )
            else:
                max_qty = self.max_qty_by_sku.get(req.sku)
                deliverable = max_qty is None or req.qty <= max_qty
                reason = None if deliverable else "exceeds_max_qty"
                results.append(
                    Availability(
                        merchant_id=self.id,
                        sku=req.sku,
                        deliverable=deliverable,
                        reason=reason,
                        max_qty=max_qty,
                        checked_at=now,
                        address_hash=addr_hash,
                    )
                )
        return results

    async def estimate_shipping(
        self,
        items: list[QtySku],
        address: Address,  # noqa: ARG002
    ) -> ShippingQuote:
        """Compute shipping fee and free-over gap from seeded offers without mutating cart."""
        offer_by_sku = {o.sku: o for o in self.offers}
        line_totals: list[Money] = []
        for req in items:
            offer = offer_by_sku.get(req.sku)
            if offer is None:
                raise Unavailable(f"Unknown SKU {req.sku!r}", merchant_id=self.id)
            line_totals.append(multiply_money(offer.price, req.qty))

        subtotal = sum_money(line_totals)
        fee: Money = (
            0
            if self.free_over is not None and subtotal >= self.free_over
            else self.shipping_fee
        )
        return ShippingQuote(
            merchant_id=self.id,
            subtotal=subtotal,
            fee=fee,
            eta_text=self.eta_text,
            eta_min_hours=12,
            eta_max_hours=24,
            min_order=self.min_order,
            free_over=self.free_over,
            observed_at=datetime.now(tz=UTC),
        )

    def _build_snapshot(self, snapshot_id: str = "") -> CartSnapshot:
        subtotal = sum_money(item.line_total for item in self.cart_items)
        return CartSnapshot(
            merchant_id=self.id,
            captured_at=datetime.now(tz=UTC),
            items=tuple(self.cart_items),
            subtotal=subtotal,
            snapshot_id=snapshot_id,
        )

    async def read_cart(self) -> CartSnapshot:
        """Return current cart snapshot without altering cart contents."""
        return self._build_snapshot()

    async def snapshot_cart(self) -> CartSnapshot:
        """Capture and record a restorable CartSnapshot."""
        snap = self._build_snapshot(snapshot_id=f"snap-{uuid4().hex[:8]}")
        self.snapshots.append(snap)
        return snap

    async def restore_cart(self, snapshot: CartSnapshot) -> None:
        """Restore cart contents exactly to snapshot."""
        if snapshot.merchant_id != self.id:
            raise ValueError(
                f"Snapshot belongs to {snapshot.merchant_id!r}, cannot restore to {self.id!r}"
            )
        self.cart_items = list(snapshot.items)

    async def add_to_cart_with_approval(
        self,
        items: list[QtySku],
        *,
        plan: PurchasePlan,
        policy_choice: CartPolicyChoice | None,
        plan_approval: PlanApproval | None,
    ) -> CartSnapshot:
        """Execute dual-approved add_to_cart enforcing all INV-2 rules."""
        self._authorized_next_add = True
        try:
            return await execute_guarded_add_to_cart(
                self,
                items=items,
                plan=plan,
                policy_choice=policy_choice,
                plan_approval=plan_approval,
            )
        finally:
            self._authorized_next_add = False

    async def add_to_cart(self, items: list[QtySku]) -> CartSnapshot:
        """Add items to the mock cart (optionally enforcing dual-approval flag)."""
        if self.require_dual_approval and not self._authorized_next_add:
            from ..errors import PlanApprovalRequiredError

            raise PlanApprovalRequiredError(
                "INV-2 violation: MockMerchantAdapter requires dual approval via "
                "add_to_cart_with_approval / execute_guarded_add_to_cart",
                merchant_id=self.id,
            )

        offer_by_sku = {o.sku: o for o in self.offers}
        existing_by_sku: dict[str, CartItem] = {item.sku: item for item in self.cart_items}

        for req in items:
            offer = offer_by_sku.get(req.sku)
            if offer is None:
                raise Unavailable(f"Unknown SKU {req.sku!r}", merchant_id=self.id)
            prev = existing_by_sku.get(req.sku)
            new_qty = (prev.qty if prev is not None else 0) + req.qty
            new_line_total = multiply_money(offer.price, new_qty)
            existing_by_sku[req.sku] = CartItem(
                sku=req.sku,
                name=offer.name,
                qty=new_qty,
                unit_price=offer.price,
                line_total=new_line_total,
                seller=req.seller or offer.seller,
                deliverable=req.sku not in self.undeliverable_skus,
            )

        self.cart_items = list(existing_by_sku.values())
        return self._build_snapshot()
