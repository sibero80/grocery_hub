# Merchant Recon: exito.com (Grupo Éxito)

> **Status:** `READY` for all five primitives — verified live on 2026-12-02 against the owner's real account. P-2/P-3/P-5/P-4-read need no auth; P-1 (33 orders) and P-4 mutation (guarded add → restore) were verified with an owner session obtained through the account's passwordless email flow.

## 1. Platform fingerprint

| Field | Value | Verification |
|---|---|---|
| Merchant ID | `exito` | `specs.md` §1 |
| Public storefront | `https://www.exito.com` | `[V]` |
| Edge / WAF on public site | Cloudflare Managed Challenge (`HTTP 403`, `Cf-Mitigated: challenge`, `Server: cloudflare`, `CF-RAY: *-MIA`) on `/` and `/api/io/...` | `[V]` — [01_homepage_403_cloudflare_challenge.json](samples/01_homepage_403_cloudflare_challenge.json), [02_intelligent_search_403_cloudflare_challenge.json](samples/02_intelligent_search_403_cloudflare_challenge.json) |
| Commerce platform | VTEX IO, account **`exitocol`** | `[V]` — seller ids `exitocol*`, VTEX region ids, `VtexIdclientAutCookie_exitocol`, VTEX search/checkout shapes |
| Working API host | **`https://exitocol.vtexcommercestable.com.br`** | `[V]` — serves the same catalog and checkout APIs without the Cloudflare challenge |
| CDN | Amazon CloudFront (`via: ...cloudfront.net`) | `[V]` |
| Locale / currency | `es-CO` / `COP`, zero-decimal display | `[V]` |
| Payment gateway (Phase 3) | Placetopay (hosted payment delegation) | `[V]` in `specs.md` §3.1; live checkout URLs `UNVERIFIED` |

### 1.1 Why the account host is used

`www.exito.com` is behind a Cloudflare Managed Challenge; a plain HTTP client gets `403 Cf-Mitigated: challenge` on every path, including the APIs. The VTEX account behind the storefront exposes the **same** catalog and checkout APIs at its account hostname, and that host answers normally (`200`/`206`) to a standard desktop UA. The adapter therefore:

- calls `https://exitocol.vtexcommercestable.com.br` for all APIs;
- keeps product links pointing at `https://www.exito.com` (`public_base_url`);
- sends every request through the central `RateLimiter` and the INV-1 denylist (INV-4);
- **never** attempts to solve a challenge: if the account host ever returns `403 Cf-Mitigated: challenge`, the adapter halts and escalates (INV-5 / §19).

This is an undocumented but public, unauthenticated merchant API (NFR-2 option 1), not a bypass of the WAF: no cookies, headers or fingerprint tricks are used. Decision recorded in [ADR-004](../../docs/decisions/ADR-004-exito-vtex-account-host.md).

---

## 2. Primitives

| # | Primitive | Method | Endpoint | Live status |
|---|---|---|---|---|
| P-1 | `get_orders()` | `api` (authenticated) | `GET /api/oms/user/orders`, `GET /api/oms/user/orders/{id}` | `401` without auth `[V]`; 33 orders parsed live `[V]` (see §6.1) |
| P-2 | `search(query, ean?)` | `api` | `GET /api/io/_v/api/intelligent-search/product_search/?query=…&count=…&locale=es-CO&regionId=…`; fallback `GET /api/catalog_system/pub/products/search?ft=…` / `?fq=alternateIds_Ean:…` | `[V]` |
| P-3 | `check_availability()` | `api` (stateless) | `POST /api/checkout/pub/orderForms/simulation?sc=1&regionId=…` | `[V]` |
| P-4 | `read_cart()` | `api` | `GET /api/checkout/pub/orderForm` | `[V]` (empty cart, `salesChannel: "1"`, `loggedIn: false`) |
| P-4 | `add_to_cart()` / `remove_from_cart()` / `restore_cart()` | `api` | `POST /api/checkout/pub/orderForm/{id}/items`, `…/items/update` | Guarded add → restore verified live `[V]` (INV-2 dual approval) |
| P-5 | `estimate_shipping()` | `api` (stateless) | same simulation endpoint | `[V]` |

---

## 3. Address, region and deliverability

### 3.1 Required address context `[V]`

The simulation endpoint needs **all** of:

1. `postalCode` — 6-digit Colombian postal code (e.g. `110111` Bogotá, `050021` Medellín);
2. `geoCoordinates` — `[lon, lat]` floats in the body;
3. **`regionId`** — a **query parameter** obtained from `GET /api/checkout/pub/regions?country=COL&postalCode=…&geoCoordinates=lon;lat`.

Without `geoCoordinates` (even with a valid `regionId`) the response is `items[].availability = "withoutPriceFulfillment"` and no SLAs: [p3_simulation_without_geo.json](samples/p3_simulation_without_geo.json). The adapter therefore uses `region_mode="geo_coordinates"` and `region_in_simulation=True`.

Bogotá `110111` / `[-74.0721, 4.7110]` resolves to region id `U1cjZXhpdG9jb2wwMzU1O2V4aXRvY29sMDQ2O2V4aXRvY29sMDUzO2V4aXRvY29sMDg4O2V4aXRvY29sMDg5O2V4aXRvY29sNDk3O2V4aXRvY29sNTc4O2V4aXRvY29sNTgwO2V4aXRvY29sNjIw` with delivery/pickup sellers `exitocol0355`, `exitocol046`, `exitocol053`, `exitocol088`, … ([regions_bogota.json](samples/regions_bogota.json)).

### 3.2 Deliverability signal (P-3) `[V]`

`deliverable` is true only when `items[i].availability == "available"` **and** `logisticsInfo[i].slas` contains a `delivery` channel
(`Domicilio_Programado`). Observed values:

| `availability` | Meaning | Example |
|---|---|---|
| `available` | Deliverable to the address | SKU `81933` (leche Alquería 1 L) — Bogotá |
| `cannotBeDelivered` | Item exists and has a price but no delivery SLA to the address | SKU `1825095` (carne molida fresca) — Bogotá `[V]` |
| `withoutStock` | No stock at the resolved seller | SKU `3847628` (televisor 85") — Bogotá `[V]` |
| `withoutPriceFulfillment` | No geo/region context (or out of coverage) | any SKU without `geoCoordinates` `[V]` |

The cart-level `messages[]` array repeats the same codes with a Spanish explanation; the adapter keeps the availability code as the typed `reason`.

---

## 4. Search (P-2) `[V]`

- **Intelligent Search** is the primary: `GET /api/io/_v/api/intelligent-search/product_search/` with `query`, `count`, `locale=es-CO`, optional `regionId`.
- **EAN lookup** works by passing the EAN as `query` (exact single product returned; e.g. `7702177004234` → SKU `81933`). The legacy fallback `GET /api/catalog_system/pub/products/search?fq=alternateIds_Ean:{ean}` also returns the product.
- **Prices are COP pesos** (`Price: 8090`, `ListPrice: 8090`); the adapter multiplies by 100 for INV-8 centavos.
- **Pack sizes** live in the title (`caja x4und 1l`, `(4000 ml)`); `measurementUnit` is `und`, `unitMultiplier` is `1`, so `units.py` must parse the title.
- **Seller**: search returns sellerId `1`, sellerName `exito`; the simulation resolves the regional seller (`exitocol088` in Bogotá, `exitocol033` in Medellín) inside `sellerChain`. The adapter filters to the first-party `exito` seller and simulates with seller `1`.
- Product `link` is already absolute to `https://www.exito.com/...`; relative links would be joined to `public_base_url`.

Samples: [p2_intelligent_search_leche.json](samples/p2_intelligent_search_leche.json), [p2_legacy_ean_alqueria.json](samples/p2_legacy_ean_alqueria.json), [titles.json](samples/titles.json) (36 real Spanish titles).

---

## 5. Shipping and minimum order (P-5) `[V]`

- **One flat delivery fee of $2.500 COP** (`250_000` centavos) for the Bogotá polygon, independent of basket size (tested from $5.900 to $141.600 COP).
- VTEX **splits the fee across the per-item SLA entries** in the same package: e.g. `87_000` + `163_000` = `250_000`. The adapter uses `simulation_fee_mode="sum"` — deduplicating by package would under-report the fee.
- **ETA**: `shippingEstimate: "2h"`, `shippingEstimateDate` same day; `shippingEstimate` parsed to 2 h min/max.
- **Minimum order**: `minimumOrderValue: 0` (none observed).
- **Free shipping**: none (`ratesAndBenefitsData.rateAndBenefitsIdentifiers` empty); only item-level promos appear (e.g. `cmp_20_prov_mercado_plus`).
- **Pickup** is offered in parallel (`CompraRecoge_Programado`, price 0); the adapter ignores pickup when a delivery SLA exists.

Sample: [p3_p5_simulation_bogota_mixed.json](samples/p3_p5_simulation_bogota_mixed.json).

---

## 6. Cart (P-4) and order history (P-1)

- `GET /api/checkout/pub/orderForm` returns a cookie-bound empty orderForm (id, `salesChannel: "1"`, no items) — read-only and always allowed (INV-2g). Sample: [p4_orderform_empty.json](samples/p4_orderform_empty.json).
- Mutations use the standard VTEX `POST …/orderForm/{id}/items` and `…/items/update` routes, reachable only through `execute_guarded_add_to_cart` (INV-2 dual approval). Live proof: snapshot of the empty cart → guarded add of SKU `224181` (`3_280_000` centavos, seller `1`) → cart read shows 1 item → `restore_cart` → cart identical to the pre-test snapshot.
- `GET /api/oms/user/orders` returns `401` unauthenticated ([p1_oms_orders_401.json](samples/p1_oms_orders_401.json)). Auth cookie is `VtexIdclientAutCookie_exitocol`.
- Owner cookies can be injected as `session_broker_cookies`; that is the supported path when no login is possible.

### 6.1 Authentication: passwordless `[V]`

- **Scope matters.** VTEX ID must be called with `?scope=exitocol`. Omitting it makes VTEX validate against a default scope and answer `WrongCredentials` for otherwise-valid credentials, which (wrongly) spends the INV-5 failure budget.
- **The password provider is disabled on this account.** `GET /api/vtexid/pub/authentication/start?scope=exitocol` returns `showClassicAuthentication: false` and `showAccessKeyAuthentication: true`; `POST …/classic/validate` with that token answers `400 "Inactive provider"`. The unscoped call reports classic enabled, which is why an unscoped attempt reports bad credentials instead. The storefront theme still ships the `store/loginOptions.oAuth` label ("Entrar con e-mail y contraseña"), so the button text is not evidence that password auth works.
- **The email access key works.** `POST …/accesskey/send` (with `authenticationToken` + `login`) returns `200 {}` and mails a code; `POST …/accesskey/validate` returns `authStatus: "Success"` plus `authCookie: {Name: VtexIdclientAutCookie_exitocol, …}` whose JWT carries `account: exitocol`, `audience: webstore`.
- **The code is single-use.** Re-validating a used code returns `WrongCredentials`; a second `send` is required. Persist the cookie immediately after login (§250 session-broker rule).
- `www.exito.com` is still Cloudflare-gated; a browser `cf_clearance` cookie from another IP/UA is not reusable and is not used here. All traffic stays on the account host.

### 6.2 OMS payload shape `[V]`

- List: `{paging: {total, pages, currentPage, perPage}, list: [...]}`. Summary carries `orderId`, `creationDate`, `status`, `statusDescription`, `totalValue`, `totalItems`, `sequence`, `currencyCode`.
- Detail: `value` (integer centavos), `totals[]` (`Items`, `Discounts`, `Shipping`, `Tax`), `items[]` with `id` (SKU), `name`, `quantity`, `sellingPrice`, `price`, `priceDefinition.total`, `ean` and `seller`.
- `additionalInfo` does **not** carry `ean`; the EAN is the item's top-level field, so the adapter must read `item["ean"]` first.
- `status` values arrive in Portuguese (`Pagamento Aprovado`), not Spanish.
- Sellers in order lines look like `exitocol033` (per-storefront seller id), unlike the catalog `sellerId: "1"`.

### 6.3 Owner-delegated access key through n8n `[V]`

- The six-digit key is retrieved by an owner-run n8n workflow (`Grocery Hub - Éxito email access key`, id `<WORKFLOW_ID>`, definition in [`n8n/exito-access-key.workflow.json`](../../n8n/exito-access-key.workflow.json)) that reads the Gmail label `EXITO` via `GET /webhook/grocery-hub-exito-access-key` and returns `{status, code}`; see [ADR-005](../../docs/decisions/ADR-005-owner-delegated-email-access-key.md) for the INV-5 boundary.
- `core/email_code.py` (`N8nCodeProvider`) is the client. In HA it is configured through `exito.json` in the secrets dir (`code_webhook_url`, `code_webhook_token` for header `X-Grocery-Hub-Token`, `access_key_login`); env vars `GROCERY_EXITO_CODE_WEBHOOK`, `GROCERY_EXITO_CODE_WEBHOOK_TOKEN`, `GROCERY_EXITO_ACCESS_KEY_LOGIN` cover CLI and tests. Without the webhook URL, login escalates the OTP exactly as before.
- `VtexAdapter.login()` then runs `accesskey/send` → handoff → `accesskey/validate` (`accesskey` form field) and stores the auth cookie. A timeout, a malformed reply or an unreachable n8n escalates through `LoginAttemptGuard` instead of guessing.
- Live proof 2026-12-02: a fresh key was fetched by the workflow, `authStatus: Success`, `VtexIdclientAutCookie_exitocol` stored, authenticated `read_cart()` returned 0 items, INV-5 counter stayed at 0.
- Operational dependency: n8n must be reachable from HA, the Gmail credential must stay valid and Éxito mail must keep the `EXITO` label.

---

## 7. Rate-limit behavior and terms

- ~20 sequential requests spaced ≥5 s: **0** `429`, **0** `503`, **0** challenges; CloudFront only. No `Retry-After` or `X-RateLimit-*` headers observed.
- `www.exito.com/robots.txt` is Cloudflare-gated; the account host is an API host, not a crawl target. The adapter keeps the §10 profile: concurrency 1, ~4 s ±50 % jitter, 1000 requests/day, circuit breaker, nightly refresh window.
- No checkout/payment request is ever made in Phase 1 (INV-1); the denylist covers both hostnames.

## 8. Denylist

[denylist.txt](denylist.txt) blocks, for **both** `*.exito.com` and `exitocol.vtexcommercestable.com.br`: `/checkout`, orderForm `transaction` and `attachments/paymentData`, `/api/checkout/pub/orders`, `gatewayCallback`, `/api/checkout/pvt/`, `/api/oms/pvt/`, `/api/payments/`, `placeOrder` / `startTransaction` / `sendPayments`, and Placetopay hosts. Read-only `GET …/orderForm`, `POST …/orderForms/simulation` and `GET …/regions` are intentionally allowed.

## 9. Schema-drift canary

1. `GET /api/io/_v/api/intelligent-search/product_search/?query=leche deslactosada 1l&count=5&locale=es-CO` → ≥3 offers, `items[0].itemId`, numeric `commertialOffer.Price` in pesos.
2. `POST /api/checkout/pub/orderForms/simulation?sc=1&regionId=…` with `postalCode` + `geoCoordinates` → `items[].availability`, `logisticsInfo[].slas[]`, integer centavos `minimumOrderValue`.

## 10. Samples

| File | Content |
|---|---|
| `01_homepage_403_cloudflare_challenge.json` | Original Cloudflare block on `www.exito.com` |
| `02_intelligent_search_403_cloudflare_challenge.json` | Original Cloudflare block on the public API |
| `regions_bogota.json` | `GET /regions` for `110111` |
| `p2_intelligent_search_leche.json` | 5 products for "leche deslactosada 1l" |
| `p2_legacy_ean_alqueria.json` | Legacy catalog EAN lookup |
| `p3_p5_simulation_bogota_mixed.json` | Available + `cannotBeDelivered` + `withoutStock` + split fee |
| `p3_simulation_without_geo.json` | `withoutPriceFulfillment` without geo coordinates |
| `p4_orderform_empty.json` | Empty cart read |
| `p1_auth_start.json` | Auth methods (token stripped) |
| `p1_oms_orders_401.json` | Unauthenticated OMS response |
| `p1_oms_orders_authenticated.json` | OMS list with an owner session (order ids replaced, personal fields dropped) |
| `p1_oms_order_detail_authenticated.json` | OMS order detail: centavos, EAN, seller, totals (whitelist-scrubbed) |
| `titles.json` | 36 real Spanish product titles |

## 11. Open items

1. **Owner delivery address + `geoCoordinates`** are required (config flow); postal code alone returns `withoutPriceFulfillment`.
2. **Authenticated P-1/P-4**: `CLOSED 2026-12-02` — verified with an owner session (33 orders; guarded add + restore). CI still has no Éxito account, so these stay outside the default test run.
3. **Fee variation by polygon** (Bogotá $2.500 observed; Medellín El Poblado also $2.500 in tests) — confirm for the owner's address.
4. **Account-host stability**: it is an undocumented VTEX hostname. If it disappears, fall back to the session-broker flow (`cf_clearance` + auth cookie against `www.exito.com`) described in `specs.md` §6.4.
