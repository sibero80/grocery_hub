# Grocery Hub

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)
[![CI](https://github.com/sibero80/grocery_hub/actions/workflows/ci.yml/badge.svg)](https://github.com/sibero80/grocery_hub/actions/workflows/ci.yml)
[![GitHub Release](https://img.shields.io/github/v/release/sibero80/grocery_hub)](https://github.com/sibero80/grocery_hub/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Home Assistant custom integration (with a pure-Python domain core) that compares Colombian grocery prices, unit prices, deliverability, and shipping across multiple merchants, using **Grocy** as the product catalog.

## Features

- **Multi-merchant Colombian price & shipping optimizer**:
  - **Tiendas D1** (`d1`)
  - **Euro Supermercados** (`euro`)
  - **La Vaquita** (`vaquita`)
  - **Grupo Éxito** (`exito`)
- **Grocy integration**: Reads your Grocy product catalog and open shopping list, and persists SKU mappings and historical prices in SQLite.
- **Price-History & Diagnostics Sidebar Panel**: Registers a self-contained **Grocery Hub** panel (`/grocery_hub`, `<grocery-hub-panel>`) with price history, merchant comparisons, SKU mapping management, quote inspection, and rate-limiter/canary health.
- **Owner Dialog & Notifications**: Supports **WhatsApp** (`WhatsAppOwnerChannel`) and **Home Assistant actionable notifications** (`ha_notify` / `mobile_app` fallback) for interactive SKU matching and plan approvals.
- **Per-merchant health & diagnostic sensors**: Status, last success timestamp, circuit-breaker state, daily request budget used, last quote total, and pending owner questions.
- **Pure-Python core (`NFR-3`)**: `custom_components/grocery_hub/core/` has zero `homeassistant` imports and models all COP currency amounts as integer centavos (`Money = int`, COP ×100).

---

## Installation

### Option 1: HACS (Recommended)

1. Open **HACS** in Home Assistant.
2. Open the three-dot menu (**⋮**) in the top-right corner and select **Custom repositories**.
3. Add repository URL:
   ```text
   https://github.com/sibero80/grocery_hub
   ```
4. Select Category: **Integration**, then click **Add**.
5. Find **Grocery Hub** in HACS and click **Download**.
6. **Restart Home Assistant**.
7. Go to **Settings → Devices & Services → Add Integration** and search for **Grocery Hub**.

### Option 2: Manual Installation

1. Download or clone this repository.
2. Copy `custom_components/grocery_hub` into your Home Assistant `<config>/custom_components/grocery_hub` directory.
3. **Restart Home Assistant**.
4. Go to **Settings → Devices & Services → Add Integration** and select **Grocery Hub**.

---

## Configuration

The **Grocery Hub** config flow walks through three steps (all settings remain editable later via **Configure** / Options Flow):

1. **Merchants, Grocy, and Notifications**
   - Enabled merchants (`exito`, `d1`, `euro`, `vaquita`)
   - Secrets directory path (defaults to `<config>/grocery_hub/secrets`)
   - Grocy base URL (e.g. `http://a0d7b954-grocy`), Grocy API key, and TLS verification toggle
   - WhatsApp target phone/JID, optional account, poll-emulation toggle, and fallback notification channel (`ha_notify` or `mobile_app`)
2. **Delivery Address**
   - Colombian postal code, 5-digit DANE municipality code (e.g. `05001` for Medellín), city, state/department, country (`COL`), neighborhood, optional street (redacted in diagnostics), and latitude/longitude (required together for polygon stores such as D1).
3. **Optimizer, Matcher, and Rate Limits**
   - Max merchants per purchase plan
   - Matcher auto-accept, ask-owner, and order-history bootstrap thresholds
   - Per-merchant minimum request intervals (seconds) and daily request caps

---

## Merchant notes

- **Éxito** is integrated through its VTEX account host (`https://exitocol.vtexcommercestable.com.br`) because `www.exito.com` answers non-browser clients with a Cloudflare Managed Challenge. Product links still open on `www.exito.com`; all traffic stays on the central rate limiter, and any Cloudflare challenge halts the adapter. See [ADR-004](docs/decisions/ADR-004-exito-vtex-account-host.md) and [research/exito](research/exito/README.md).
- **Éxito login is passwordless.** The account has no password provider, so the adapter uses the VTEX email access key. By default it escalates the OTP to the owner; when the owner-delegated handoff is configured, it fetches the key from the owner's n8n Gmail workflow instead. In Home Assistant, create `<config>/grocery_hub/secrets/exito.json` (mode `0600`) and restart Core (or reload the entry):

  ```json
  {
    "code_webhook_url": "http://<n8n-host>:5678/webhook/grocery-hub-exito-access-key",
    "code_webhook_token": "<n8n header-auth token>",
    "access_key_login": "<account email that receives the key>"
  }
  ```

  For CLI and tests the equivalent env vars are `GROCERY_EXITO_CODE_WEBHOOK`, `GROCERY_EXITO_CODE_WEBHOOK_TOKEN`, and `GROCERY_EXITO_ACCESS_KEY_LOGIN`. Without either configuration the adapter escalates the OTP as before. See [ADR-005](docs/decisions/ADR-005-owner-delegated-email-access-key.md).

---

## Services

All services are exposed under the `grocery_hub` domain:

| Service | Description |
|---|---|
| `grocery_hub.quote_list` | Parse a Spanish shopping list (or load open items from Grocy), compare enabled merchants, and return an optimal COP purchase plan without mutating carts. |
| `grocery_hub.approve_plan` | Record explicit owner approval (or rejection) bound to a quote's `basket_hash` and `max_total` (`INV-2`, `INV-7`). |
| `grocery_hub.populate_carts` | Populate selected merchant carts for an approved plan after explicit `CartPolicyChoice` and `PlanApproval` checks (**never places an order**). |
| `grocery_hub.restore_cart` | Restore a merchant cart to a previously captured `CartSnapshot` (`INV-2`). |
| `grocery_hub.refresh_prices` | Run a polite, rate-limited price refresh for watched Grocy products and merchant schema-drift health canaries. |
| `grocery_hub.import_orders` | Import historical merchant orders into SQLite and optionally bootstrap high-confidence SKU mappings. |
| `grocery_hub.resolve_mapping` | Confirm, deactivate, or reject a Grocy-product to merchant-SKU mapping in SQLite. |
| `grocery_hub.set_cart_policy` | Record the owner's pre-existing cart policy decision (`leave`, `include`, or `replace` with snapshot confirmation) for a merchant. |
| `grocery_hub.reset_login_lockout` | Clear the INV-5 login lockout for one merchant (or all merchants) after fixing the cause; the lockout survives restarts and is never cleared by a canary. |

---

## Price-History Sidebar Panel

Once configured, Grocery Hub registers a **Grocery Hub** entry in the Home Assistant sidebar (`mdi:cart-outline`, `require_admin: false`) backed by read-only authenticated HTTP API views (`/api/grocery_hub/...`):

- **Products & Price History**: Inspect tracked Grocy products, normalized unit prices (`100g`, `L`, `m`, `unit`), and historical price trends.
- **Merchant Comparison & Quotes**: Compare itemized quotes, delivery fees, and basket hashes.
- **Mapping Manager**: Review and confirm or reject candidate Grocy ↔ merchant SKU mappings.
- **Health & Rate Limits**: View canary health status, circuit-breaker state, and remaining daily request budgets.

---

## Safety Guarantees (`INV-1` – `INV-8`)

Grocery Hub enforces strict runtime invariants in `custom_components/grocery_hub/core/invariants.py`:

- **INV-1 (No Checkout / No Payment in Phase 1–2)**: `ORDER_PLACEMENT_ENABLED = False`, `MerchantAdapter` never defines `place_order`, and an outbound URL denylist blocks any checkout/payment endpoints (`/checkout`, PayU, Wompi, MercadoPago, ePayco, PSE, PlacetoPay, etc.).
- **INV-2 (Dual Approval & Pre-Existing Cart Protection)**: Carts are never modified without both a resolved `CartPolicyChoice` (`leave` default, `include`, or `replace` backed by a prior `CartSnapshot` and owner confirmation of removed items) **and** an explicit `PlanApproval` bound to the quote's `basket_hash` and `max_total`. Live cart tests require `GROCERY_LIVE_CART=1`.
- **INV-3 (Secrets Outside Git & Default Redaction)**: Credential/cookie files (`login`, `sites`, `exito_cookies.txt`, `$GROCERY_SECRETS_DIR`) remain outside version control and are scrubbed from logs, diagnostics, and panel payloads via `RedactedSecret` and `tools.scrub`.
- **INV-4 (Polite Non-Bypassable Rate Limiting)**: Every outbound HTTP and CDP action passes through the central per-merchant `RateLimiter` with minimum intervals, daily request caps, backoff, and circuit breakers.
- **INV-5 (Login Lockout & Challenge Halt)**: `LoginAttemptGuard` locks out after 2 consecutive failed logins and halts immediately on CAPTCHA, OTP, 2FA/MFA, or WAF challenges (creating an HA Repair issue).
- **INV-6 (LLM Boundary Validation)**: Strict schema validation rejects any credential or payment keys at the LLM boundary.
- **INV-7 (Quote/Approval Integrity)**: `PlanApproval` must match the canonical SHA-256 `basket_hash` and stay within `max_total`.
- **INV-8 (Integer Centavos Money)**: All currency math uses integer COP centavos (`Money = int`, COP ×100), rejecting `float` and `bool` inputs.

---

## Architecture & Development

- `custom_components/grocery_hub/core/` — Pure-Python domain core (models, integer-centavo money, invariants, rate limiter, Grocy client, unit parser, matcher, optimizer, planner, SQLite store, merchant adapters).
- `custom_components/grocery_hub/` — Home Assistant integration glue (`config_flow.py`, `coordinator.py`, `sensor.py`, `services.py`, `diagnostics.py`, `panel/`).
- `tools/scrub.py` — HAR / JSON / text secret & PII scrubber.
- `tools/ha_deploy.py` — SSH deployment helper for the integration and `exito.json` (e.g. `python3 -m tools.ha_deploy --host homeassistant.local --user hassio --secrets-file ~/exito.json --restart`); it backs up the previous deployment and supports `--rollback`.
- `docs/user-testing.md` — acceptance runbook: deploy/rollback, smoke tests, Éxito handoff and token rotation, INV-5 lockout drill, failure triage.
- `tests/` — `unit/`, `contract/`, `replay/`, and opt-in `live/` suites.

```bash
pytest -q
ruff check .
mypy
python3 -m tools.scrub --check research/
```

## License

This project is licensed under the [MIT License](LICENSE).
