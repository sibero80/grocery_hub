# Grocery Hub

Home Assistant custom integration (with a pure-Python domain core) that compares grocery prices, deliverability, and shipping across Colombian merchants, using Grocy as the product catalog.

## Architecture

- `custom_components/grocery_hub/core/` — **Pure Python** domain logic with zero `homeassistant` imports (NFR-3).
  - `models.py` — Frozen dataclasses, canonical `compute_basket_hash`, JSON serialization.
  - `money.py` — Integer centavos (`Money = int`, COP ×100) conversions, strict type checks, Spanish COP parsing/formatting.
  - `errors.py` — Typed domain and invariant exception hierarchy.
  - `invariants.py` — Runtime enforcement helpers for INV-1 through INV-8 and NFR-3.
  - `secrets.py` — `RedactedSecret`, `SecretsLoader`, log redaction filter, text scrubbing.
  - `dialog.py` — `UserDialogChannel` protocol and `MockDialogChannel`.
  - `adapters/base.py` — `MerchantAdapter`, `BrowserBackend`, `HttpSessionFactory`, and `MockMerchantAdapter`.
- `tools/scrub.py` — HAR / JSON / text scrubber stripping credentials, cookies, tokens, emails, phones, personal addresses (preserving postal codes), and card-like numbers.
- `docs/decisions/` — Architecture Decision Records (ADRs).
- `tests/` — `unit/` and `contract/` suites runnable with `pytest`.

## Development

```bash
pytest
ruff check .
```

## Safety Invariants

- **INV-1**: `ORDER_PLACEMENT_ENABLED = False` in Phases 0–2; `MerchantAdapter` does not define `place_order`.
- **INV-2**: Existing carts are never modified without a resolved `CartPolicyChoice` (`leave` default, `include`, or `replace` with prior `CartSnapshot` + removed-item confirmation) AND an explicit `PlanApproval` bound to `basket_hash` + `max_total`. Live cart tests require `GROCERY_LIVE_CART=1`.
- **INV-3**: Secrets live outside git (`login`, `sites`, `$GROCERY_SECRETS_DIR`) and are redacted by default.
