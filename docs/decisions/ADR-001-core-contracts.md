# ADR-001: Core Domain Contracts, Money Representation, and Safety Gates

**Status:** Accepted (WP1)  
**Date:** 2026-12-01  
**Scope:** `custom_components/grocery_hub/core/`, `tools/scrub.py`

## Context

Grocery Hub runs inside Home Assistant (async event loop) while keeping all domain logic extractable and testable with plain `pytest` (NFR-3). Downstream work packages (merchant adapters, matcher/units, optimizer, SQLite store/rate limiter, planner, HA glue) depend on stable, strongly typed interfaces and strict enforcement of §2 safety invariants from the very first commit.

## Decisions

1. **Pure-Python Core (`core/`) with Zero `homeassistant` Imports (NFR-3)**  
   - `custom_components/grocery_hub/core/` uses only the Python 3.13 standard library.  
   - `verify_no_homeassistant_imports()` inspects the AST of all modules under `core/` and fails CI if any `homeassistant` import is introduced.
   - `custom_components/grocery_hub/` remains an implicit namespace package in WP1 so WP7 can supply the HA-dependent `__init__.py` without modifying `core/`.

2. **Integer-Centavos Monetary Arithmetic (`Money = int`, INV-8)**  
   - `Money` is a `type Money = int` representing COP × 100 (centavos).  
   - `ensure_money()` explicitly rejects `float` and `bool` (remembering `isinstance(True, int)` is `True` in Python).  
   - `pesos_to_centavos()` accepts `int`, `Decimal`, or numeric `str` only; external JSON floats must be normalized at the adapter boundary via `from_external_pesos()` or VTEX minor-unit validation via `from_vtex_minor_units()`.  
   - `parse_cop()` handles Colombian formatting (`$12.500`, `12.500,50`, `COP 8.900`) and US decimal fallback (`12,500.50`).

3. **Immutable Frozen Dataclasses and Canonical Basket Hashing (§5.1, §9.3, INV-2)**  
   - Core value types (`Merchant`, `Offer`, `Availability`, `ShippingQuote`, `Demand`, `Match`, `QtySku`, `Address`, `Order`, `OrderLine`, `CartItem`, `CartSnapshot`, `CartPolicyChoice`, `PlanApproval`, `PlanItem`, `MerchantPlan`, `UnfulfilledItem`, `PlanAlternative`, `PurchasePlan`, `AdapterCapabilities`, `Option`, `Answer`) are `@dataclass(frozen=True, slots=True)` with JSON `to_dict()` / `from_dict()` support.  
   - `compute_basket_hash()` sorts merchants and items canonically before computing SHA-256 so plan approvals (`PlanApproval`) are immune to dict/list ordering jitter while detecting any change in merchant, SKU, seller, quantity, price, or shipping fee.  
   - `Address.__repr__()` redacts `street`, and `Address.address_hash()` produces a SHA-256 key so personal addresses are never stored in cache keys or logs (§16).

4. **Hard Safety Gates in `core/invariants.py` (INV-1, INV-2, INV-4, INV-5, INV-6)**  
   - **INV-1**: `ORDER_PLACEMENT_ENABLED = False`, `MerchantAdapter` omits `place_order`, `assert_adapter_has_no_place_order()` checks adapter surfaces, and `matches_denylist()` / `assert_url_not_denylisted()` block checkout/payment endpoints while permitting stateless `/api/checkout/pub/regions` and `/api/checkout/pub/orderForms/simulation`.  
   - **INV-2**: `validate_cart_mutation_gate()` and `execute_guarded_add_to_cart()` require BOTH a resolved `CartPolicyChoice` (`leave` default on timeout, `include`, or `replace` with prior `CartSnapshot` + exact removed-item confirmation) AND an explicit `PlanApproval` matching `quote_id`, recomputed `basket_hash`, and `total <= max_total`.  
   - **INV-4**: Adapters accept an `HttpSessionFactory` protocol instead of constructing raw `aiohttp.ClientSession` instances.  
   - **INV-5**: `LoginAttemptGuard` locks out a merchant after 2 consecutive failures and escalates immediately on `captcha` / `otp` / `waf`.  
   - **INV-6**: `validate_llm_output()` strips/rejects credential and payment keys before running schema validation.

5. **Secret Protection & Fixture Scrubber (`core/secrets.py`, `tools/scrub.py`, INV-3)**  
   - `RedactedSecret` hides raw values in `__str__`, `__repr__`, and `__format__` and compares via `hmac.compare_digest`.  
   - `SecretsLoader` reads `$GROCERY_SECRETS_DIR` files programmatically without logging contents.  
   - `RedactingLogFilter` and `tools/scrub.py` strip headers (`Authorization`, `Cookie`, `Set-Cookie`), URL token query params, emails, Colombian/international phones, Colombian street addresses, Luhn-valid card numbers, and loaded secret tokens while preserving postal codes (`postalCode`) and EAN-13 barcodes.

## Consequences

- Downstream WPs (WP2.x, WP3–WP6) can build and test immediately against `MockMerchantAdapter` and `MockDialogChannel`.
- Any future Phase 3 `place_order` extension will require an explicit ADR updating `ORDER_PLACEMENT_ENABLED` and `MerchantAdapter` alongside INV-7 token verification.
