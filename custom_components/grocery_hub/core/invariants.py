"""Hard safety invariants (INV-1..INV-8) and NFR-3 boundary checks."""

from __future__ import annotations

import ast
import functools
import logging
import os
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from .errors import (
    CartPolicyRequiredError,
    InvariantViolationError,
    LoginLockoutError,
    OrderPlacementDisabledError,
    ParseError,
    PlanApprovalRequiredError,
)
from .models import (
    CartPolicyChoice,
    CartSnapshot,
    PlanApproval,
    PurchasePlan,
    QtySku,
    compute_basket_hash,
)
from .money import ensure_money

_LOGGER = logging.getLogger(__name__)

# INV-1: No money movement before Phase 3.
ORDER_PLACEMENT_ENABLED: Final[bool] = False

# INV-5: Maximum consecutive failed login attempts per merchant before lockout.
MAX_CONSECUTIVE_LOGIN_FAILURES: Final[int] = 2

# INV-1: Baseline checkout/payment/order-placement URL denylist patterns.
DEFAULT_DENYLIST_PATTERNS: Final[tuple[str, ...]] = (
    r"^https?://[^/]+/checkout(?:/?#|$|\?)",
    r"/checkout/(?:#/)?(?:payment|shipping|profile|email|orderPlaced|placeOrder)",
    r"/api/checkout/pub/orderForm/[^/]+/transaction",
    r"/api/checkout/pub/orders\b",
    r"/api/checkout/pvt/",
    r"(?:^|[/?#&._-])place[-_]?order\b",
    r"placetopay",
    r"(?:payu|wompi|mercadopago|epayco|pse\.com\.co)",
    r"/(?:payments?|pagar|finalizar[-_]?compra|confirm[-_]?order|checkout/pay)(?:/|\?|$)",
)

_FORBIDDEN_LLM_KEYS: Final[frozenset[str]] = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "cookie",
        "cookies",
        "set-cookie",
        "authorization",
        "access_token",
        "refresh_token",
        "token",
        "api_key",
        "apikey",
        "card_number",
        "pan",
        "cvv",
        "cvc",
        "expiry",
        "pin",
    }
)

_INTERACTIVE_CHALLENGES: Final[frozenset[str]] = frozenset({"captcha", "otp", "2fa", "mfa", "waf"})


def assert_order_placement_disabled() -> None:
    """INV-1: Verify that order placement remains globally disabled."""
    if ORDER_PLACEMENT_ENABLED is not False:
        raise OrderPlacementDisabledError(
            "INV-1 violation: ORDER_PLACEMENT_ENABLED must be False in Phases 0-2"
        )


def guard_no_order_placement(action: str = "place_order") -> None:
    """INV-1: Block any attempt to execute an order-placement or checkout path."""
    if not ORDER_PLACEMENT_ENABLED:
        raise OrderPlacementDisabledError(
            f"INV-1 violation: '{action}' is disabled (ORDER_PLACEMENT_ENABLED=False)"
        )


def assert_adapter_has_no_place_order(adapter: object) -> None:
    """INV-1: Ensure MerchantAdapter implementations do not expose place_order."""
    if hasattr(adapter, "place_order"):
        merchant_id = getattr(adapter, "id", None)
        raise OrderPlacementDisabledError(
            "INV-1 violation: MerchantAdapter must not define place_order before Phase 3",
            merchant_id=merchant_id if isinstance(merchant_id, str) else None,
        )


def builtin_denylist_path(merchant_id: str) -> Path:
    """Return the packaged denylist path inside core/denylists/ for merchant_id."""
    cleaned = merchant_id.strip().lower()
    if not cleaned or any(ch in cleaned for ch in ("/", "\\", "..")):
        raise ValueError(f"Invalid merchant_id for denylist lookup: {merchant_id!r}")
    return Path(__file__).resolve().parent / "denylists" / f"{cleaned}.txt"


def load_builtin_denylist(merchant_id: str) -> tuple[str, ...]:
    """Load packaged merchant denylist patterns bundled with the integration."""
    path = builtin_denylist_path(merchant_id)
    if not path.is_file():
        raise FileNotFoundError(f"Packaged denylist not found for merchant {merchant_id!r}: {path}")
    return load_denylist_file(path)


@functools.lru_cache(maxsize=64)
def _load_denylist_cached(resolved_path: str) -> tuple[str, ...]:
    lines = Path(resolved_path).read_text(encoding="utf-8").splitlines()
    return tuple(
        line.strip()
        for line in lines
        if line.strip() and not line.lstrip().startswith("#")
    )


def prewarm_builtin_denylists(
    merchants: Sequence[str] = ("exito", "d1", "euro", "vaquita"),
) -> None:
    """Preload packaged denylist files in an executor thread before adapter init."""
    for merchant_id in merchants:
        load_builtin_denylist(merchant_id)


def load_denylist_file(path: Path) -> tuple[str, ...]:
    """Load URL regex patterns from a merchant denylist.txt, ignoring blanks and # comments."""
    return _load_denylist_cached(str(path.resolve()))


def matches_denylist(
    url: str,
    patterns: Iterable[str | re.Pattern[str]] | None = None,
) -> str | None:
    """Return the matching denylist pattern string if url is forbidden, else None."""
    active_patterns = DEFAULT_DENYLIST_PATTERNS if patterns is None else patterns
    for pattern in active_patterns:
        if isinstance(pattern, re.Pattern):
            if pattern.search(url):
                return pattern.pattern
        elif re.search(pattern, url, re.IGNORECASE):
            return pattern
    return None


def assert_url_not_denylisted(
    url: str,
    patterns: Iterable[str | re.Pattern[str]] | None = None,
    *,
    merchant_id: str | None = None,
) -> None:
    """INV-1: Raise OrderPlacementDisabledError if url matches any checkout/payment pattern."""
    matched = matches_denylist(url, patterns)
    if matched is not None:
        raise OrderPlacementDisabledError(
            f"INV-1 violation: outbound URL matched denylist pattern {matched!r}",
            merchant_id=merchant_id,
        )


def validate_cart_mutation_gate(
    *,
    merchant_id: str,
    items_to_add: Sequence[QtySku],
    plan: PurchasePlan,
    policy_choice: CartPolicyChoice | None,
    plan_approval: PlanApproval | None,
    current_cart: CartSnapshot | None = None,
) -> None:
    """INV-2: Enforce dual approval (CartPolicyChoice + PlanApproval) before add_to_cart."""
    if not items_to_add:
        raise CartPolicyRequiredError(
            "Cannot call add_to_cart with an empty item list",
            merchant_id=merchant_id,
        )

    if policy_choice is None:
        raise CartPolicyRequiredError(
            "INV-2 violation: CartPolicyChoice is required before mutating cart",
            merchant_id=merchant_id,
        )
    if policy_choice.merchant_id != merchant_id:
        raise CartPolicyRequiredError(
            f"INV-2 violation: CartPolicyChoice is for {policy_choice.merchant_id!r}, "
            f"not {merchant_id!r}",
            merchant_id=merchant_id,
        )

    if policy_choice.policy == "leave":
        if current_cart is not None and not current_cart.is_empty:
            raise CartPolicyRequiredError(
                "INV-2 violation: cannot mutate non-empty cart when cart policy is 'leave'",
                merchant_id=merchant_id,
            )
    elif policy_choice.policy == "replace":
        snapshot = policy_choice.snapshot
        if snapshot is None:
            raise CartPolicyRequiredError(
                "INV-2 violation: 'replace' policy requires a prior CartSnapshot",
                merchant_id=merchant_id,
            )
        if snapshot.merchant_id != merchant_id:
            raise CartPolicyRequiredError(
                "INV-2 violation: CartSnapshot merchant_id mismatch",
                merchant_id=merchant_id,
            )
        if not snapshot.is_empty:
            if not policy_choice.confirmed_by_owner:
                raise CartPolicyRequiredError(
                    "INV-2 violation: 'replace' policy requires owner confirmation "
                    "of items to be removed",
                    merchant_id=merchant_id,
                )
            expected_removed = sorted((i.sku, i.qty) for i in snapshot.items)
            confirmed_removed = sorted(
                (i.sku, i.qty) for i in policy_choice.removed_items_confirmed
            )
            if expected_removed != confirmed_removed:
                raise CartPolicyRequiredError(
                    "INV-2 violation: confirmed removed items do not match CartSnapshot items",
                    merchant_id=merchant_id,
                )
    elif policy_choice.policy != "include":
        raise CartPolicyRequiredError(
            f"INV-2 violation: unsupported cart policy {policy_choice.policy!r}",
            merchant_id=merchant_id,
        )

    if plan_approval is None or not plan_approval.approved:
        raise PlanApprovalRequiredError(
            "INV-2 violation: explicit PlanApproval is required before add_to_cart",
            merchant_id=merchant_id,
        )
    if plan_approval.quote_id != plan.quote_id:
        raise PlanApprovalRequiredError(
            "INV-2 violation: PlanApproval quote_id does not match PurchasePlan",
            merchant_id=merchant_id,
        )

    canonical_hash = compute_basket_hash(plan.per_merchant, currency=plan.currency)
    if plan.basket_hash != canonical_hash:
        raise PlanApprovalRequiredError(
            "INV-2 violation: PurchasePlan.basket_hash does not match basket contents",
            merchant_id=merchant_id,
        )
    if plan_approval.basket_hash != plan.basket_hash:
        raise PlanApprovalRequiredError(
            "INV-2 / INV-7 violation: PlanApproval basket_hash mismatch",
            merchant_id=merchant_id,
        )

    plan_total = ensure_money(plan.total, field_name="plan.total")
    max_total = ensure_money(plan_approval.max_total, field_name="plan_approval.max_total")
    if plan_total > max_total:
        raise PlanApprovalRequiredError(
            f"INV-2 / INV-7 violation: plan total {plan_total} exceeds max_total {max_total}",
            merchant_id=merchant_id,
        )

    merchant_plan = next(
        (mp for mp in plan.per_merchant if mp.merchant == merchant_id),
        None,
    )
    if merchant_plan is None:
        raise PlanApprovalRequiredError(
            f"INV-2 violation: merchant {merchant_id!r} is not part of the approved plan",
            merchant_id=merchant_id,
        )

    planned_by_key: dict[tuple[str, str | None], int] = {}
    planned_by_sku: dict[str, int] = {}
    planned_sellers_by_sku: dict[str, set[str | None]] = {}
    for item in merchant_plan.items:
        key = (item.sku, item.seller)
        planned_by_key[key] = planned_by_key.get(key, 0) + item.qty
        planned_by_sku[item.sku] = planned_by_sku.get(item.sku, 0) + item.qty
        planned_sellers_by_sku.setdefault(item.sku, set()).add(item.seller)

    requested_by_key: dict[tuple[str, str | None], int] = {}
    requested_by_sku: dict[str, int] = {}
    for req in items_to_add:
        if req.sku not in planned_by_sku:
            raise PlanApprovalRequiredError(
                f"INV-2 violation: SKU {req.sku!r} is not authorized by approved plan",
                merchant_id=merchant_id,
            )
        allowed_sellers = planned_sellers_by_sku[req.sku]
        if (
            req.seller is not None
            and allowed_sellers != {None}
            and req.seller not in allowed_sellers
        ):
            raise PlanApprovalRequiredError(
                f"INV-2 violation: seller {req.seller!r} for SKU {req.sku!r} "
                "is not authorized by approved plan",
                merchant_id=merchant_id,
            )
        requested_by_sku[req.sku] = requested_by_sku.get(req.sku, 0) + req.qty
        if req.seller is not None and (req.sku, req.seller) in planned_by_key:
            key = (req.sku, req.seller)
            requested_by_key[key] = requested_by_key.get(key, 0) + req.qty

    for sku, req_qty in requested_by_sku.items():
        if req_qty > planned_by_sku[sku]:
            raise PlanApprovalRequiredError(
                f"INV-2 violation: requested qty {req_qty} for SKU {sku!r} exceeds "
                f"approved qty {planned_by_sku[sku]}",
                merchant_id=merchant_id,
            )

    for (sku, seller), req_qty in requested_by_key.items():
        if req_qty > planned_by_key[(sku, seller)]:
            raise PlanApprovalRequiredError(
                f"INV-2 violation: requested qty {req_qty} for SKU {sku!r} "
                f"(seller {seller!r}) exceeds approved qty {planned_by_key[(sku, seller)]}",
                merchant_id=merchant_id,
            )


def is_live_tests_enabled() -> bool:
    """Return True only when GROCERY_LIVE=1 is explicitly set."""
    return os.environ.get("GROCERY_LIVE") == "1"


def is_live_cart_tests_enabled() -> bool:
    """INV-2: Return True only when GROCERY_LIVE_CART=1 is explicitly set."""
    return os.environ.get("GROCERY_LIVE_CART") == "1"


@dataclass(slots=True)
class LoginAttemptGuard:
    """INV-5: Guard limiting consecutive failed logins and halting on captcha/OTP."""

    max_failures: int = MAX_CONSECUTIVE_LOGIN_FAILURES
    on_change: Callable[[], None] | None = field(default=None, repr=False, compare=False)
    _failures: dict[str, int] = field(default_factory=dict)
    _locked_reasons: dict[str, str] = field(default_factory=dict)

    def _notify_change(self) -> None:
        """Tell the owner of this guard that its state changed (used to persist it)."""
        callback = self.on_change
        if callback is None:
            return
        try:
            callback()
        except Exception as exc:  # pragma: no cover - persistence must never break login
            _LOGGER.debug("Login guard change hook failed: %s", type(exc).__name__)

    def check_allowed(self, merchant_id: str) -> None:
        """Raise LoginLockoutError if the merchant is locked out or requires escalation."""
        if merchant_id in self._locked_reasons:
            raise LoginLockoutError(
                f"INV-5 lockout active for {merchant_id!r}: {self._locked_reasons[merchant_id]}",
                merchant_id=merchant_id,
                failures=self._failures.get(merchant_id, 0),
                challenge_type=self._locked_reasons[merchant_id],
            )
        failures = self._failures.get(merchant_id, 0)
        if failures >= self.max_failures:
            raise LoginLockoutError(
                f"INV-5 lockout active for {merchant_id!r}: {failures} consecutive login failures",
                merchant_id=merchant_id,
                failures=failures,
            )

    def record_failure(
        self,
        merchant_id: str,
        *,
        challenge: str | None = None,
    ) -> int:
        """Record a login failure and raise LoginLockoutError on lockout or challenge."""
        failures = self._failures.get(merchant_id, 0) + 1
        self._failures[merchant_id] = failures

        try:
            normalized_challenge = challenge.strip().lower() if challenge else None
            if normalized_challenge in _INTERACTIVE_CHALLENGES or normalized_challenge:
                reason = normalized_challenge or "challenge"
                self._locked_reasons[merchant_id] = reason
                raise LoginLockoutError(
                    f"INV-5 escalation required for {merchant_id!r}: detected {reason}",
                    merchant_id=merchant_id,
                    failures=failures,
                    challenge_type=reason,
                )

            if failures >= self.max_failures:
                self._locked_reasons[merchant_id] = "max_consecutive_failures"
                raise LoginLockoutError(
                    f"INV-5 lockout triggered for {merchant_id!r} after {failures} failures",
                    merchant_id=merchant_id,
                    failures=failures,
                )
            return failures
        finally:
            self._notify_change()

    def record_success(self, merchant_id: str) -> None:
        """Clear consecutive login failure state after a successful login."""
        if merchant_id not in self._failures and merchant_id not in self._locked_reasons:
            return
        self._failures.pop(merchant_id, None)
        self._locked_reasons.pop(merchant_id, None)
        self._notify_change()

    def reset(self, merchant_id: str) -> None:
        """Reset lockout state after manual owner intervention."""
        self.record_success(merchant_id)


    def failure_count(self, merchant_id: str) -> int:
        """Return current consecutive failure count for merchant_id."""
        return self._failures.get(merchant_id, 0)

    def is_locked(self, merchant_id: str) -> bool:
        """Return True if merchant_id is currently locked out."""
        return self.lock_reason(merchant_id) is not None

    def lock_reason(self, merchant_id: str) -> str | None:
        """Return why merchant_id is locked out, or None when it may try again."""
        reason = self._locked_reasons.get(merchant_id)
        if reason is not None:
            return reason
        if self._failures.get(merchant_id, 0) >= self.max_failures:
            return "max_consecutive_failures"
        return None

    def locked_merchants(self) -> dict[str, str]:
        """Return merchant_id -> lock reason for every currently locked merchant."""
        locked: dict[str, str] = {}
        for merchant_id in set(self._failures) | set(self._locked_reasons):
            reason = self.lock_reason(merchant_id)
            if reason is not None:
                locked[merchant_id] = reason
        return locked

    def export_state(self) -> dict[str, dict[str, Any]]:
        """Serialize failure and lock state so an INV-5 lockout survives a restart."""
        state: dict[str, dict[str, Any]] = {}
        for merchant_id in set(self._failures) | set(self._locked_reasons):
            entry: dict[str, Any] = {
                "failures": int(self._failures.get(merchant_id, 0)),
            }
            reason = self._locked_reasons.get(merchant_id)
            if reason is not None:
                entry["reason"] = reason
            state[merchant_id] = entry
        return state

    def restore_state(self, state: object) -> None:
        """Rehydrate state from :meth:`export_state`, ignoring anything malformed."""
        if not isinstance(state, Mapping):
            return
        changed = False
        for merchant_id, raw in state.items():
            if not isinstance(merchant_id, str) or not isinstance(raw, Mapping):
                continue
            raw_failures = raw.get("failures", 0)
            if not isinstance(raw_failures, int) or isinstance(raw_failures, bool):
                continue
            failures = max(0, raw_failures)
            reason = raw.get("reason")
            if failures:
                self._failures[merchant_id] = failures
                changed = True
            if isinstance(reason, str) and reason.strip():
                self._locked_reasons[merchant_id] = reason.strip().lower()
                changed = True
        if changed:
            self._notify_change()


def _scan_forbidden_llm_keys(obj: object) -> str | None:
    """Recursively check dicts/lists for credential or payment field names."""
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            key_lower = str(key).strip().lower()
            if key_lower in _FORBIDDEN_LLM_KEYS:
                return str(key)
            nested = _scan_forbidden_llm_keys(value)
            if nested is not None:
                return nested
    elif isinstance(obj, list | tuple):
        for item in obj:
            nested = _scan_forbidden_llm_keys(item)
            if nested is not None:
                return nested
    return None


def validate_llm_output[T](
    payload: object,
    schema_validator: Callable[[Any], T],
) -> T:
    """INV-6: Validate LLM output against strict schema and reject sensitive fields."""
    forbidden_key = _scan_forbidden_llm_keys(payload)
    if forbidden_key is not None:
        raise InvariantViolationError(
            f"INV-6 violation: forbidden credential/payment key {forbidden_key!r} in LLM boundary"
        )
    try:
        return schema_validator(payload)
    except InvariantViolationError:
        raise
    except Exception as exc:
        raise ParseError(f"INV-6 schema validation failed: {exc}") from exc


def verify_no_homeassistant_imports(core_dir: Path | None = None) -> list[str]:
    """NFR-3: Return any files/lines inside core/ importing homeassistant."""
    target_dir = core_dir if core_dir is not None else Path(__file__).resolve().parent
    violations: list[str] = []

    for py_file in sorted(target_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "homeassistant" or alias.name.startswith("homeassistant."):
                        violations.append(f"{py_file}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module is not None and (
                node.module == "homeassistant" or node.module.startswith("homeassistant.")
            ):
                violations.append(f"{py_file}:{node.lineno}: from {node.module} import ...")

    return violations


def assert_no_homeassistant_imports(core_dir: Path | None = None) -> None:
    """NFR-3: Raise InvariantViolationError if any core module imports homeassistant."""
    violations = verify_no_homeassistant_imports(core_dir)
    if violations:
        joined = "; ".join(violations)
        raise InvariantViolationError(
            f"NFR-3 violation: homeassistant import(s) found in core/: {joined}"
        )
