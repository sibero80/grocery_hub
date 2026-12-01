"""Typed error hierarchy for Grocery Hub pure-Python core."""

from __future__ import annotations


class GroceryHubError(Exception):
    """Base exception for all Grocery Hub domain and adapter errors."""

    def __init__(
        self,
        message: str,
        *,
        merchant_id: str | None = None,
        detail: str | None = None,
    ) -> None:
        super().__init__(message)
        self.merchant_id = merchant_id
        self.detail = detail


class AuthError(GroceryHubError):
    """Authentication or session failure for a merchant."""

    def __init__(
        self,
        message: str,
        *,
        merchant_id: str | None = None,
        detail: str | None = None,
        needs_owner_action: bool = False,
        challenge_type: str | None = None,
    ) -> None:
        super().__init__(message, merchant_id=merchant_id, detail=detail)
        self.needs_owner_action = needs_owner_action
        self.challenge_type = challenge_type


class RateLimited(GroceryHubError):  # noqa: N818
    """Merchant or central limiter rejected or throttled a request."""

    def __init__(
        self,
        message: str,
        *,
        merchant_id: str | None = None,
        detail: str | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message, merchant_id=merchant_id, detail=detail)
        self.retry_after_seconds = retry_after_seconds


class Unavailable(GroceryHubError):  # noqa: N818
    """Merchant service, endpoint, or item is temporarily unavailable."""


class ParseError(GroceryHubError):
    """Failed to parse merchant payload, dialog reply, or structured output."""


class SchemaDrift(GroceryHubError):  # noqa: N818
    """Detected unexpected shape change in a merchant API or page canary."""


class InvariantViolationError(GroceryHubError):
    """Raised when a hard safety invariant (§2) or NFR-3 boundary is violated."""


class OrderPlacementDisabledError(InvariantViolationError):
    """INV-1: Order placement or checkout/payment access is disabled."""


class CartPolicyRequiredError(InvariantViolationError):
    """INV-2: Cart mutation requires a resolved CartPolicyChoice and snapshot for replace."""


class PlanApprovalRequiredError(InvariantViolationError):
    """INV-2 / INV-7: Cart mutation requires explicit PlanApproval matching hash and max_total."""


class LoginLockoutError(InvariantViolationError):
    """INV-5: Login halted after max consecutive failures or interactive challenge."""

    def __init__(
        self,
        message: str,
        *,
        merchant_id: str | None = None,
        detail: str | None = None,
        failures: int = 0,
        challenge_type: str | None = None,
    ) -> None:
        super().__init__(message, merchant_id=merchant_id, detail=detail)
        self.failures = failures
        self.challenge_type = challenge_type
