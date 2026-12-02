# Merchant Recon: exito.com (Grupo Éxito)

> **Status:** `BLOCKED` — Live HTTP reconnaissance halted immediately after encountering a Cloudflare Managed Challenge (`HTTP 403`, `Cf-Mitigated: challenge`) on both the storefront root and the VTEX Intelligent Search API endpoint.

## 1. Merchant Profile & Platform Fingerprint

| Field | Value | Verification |
|-------|-------|--------------|
| Merchant ID | `exito` | `specs.md` §9.3 |
| Base URL | `https://www.exito.com` | `[V]` |
| Edge / WAF | Cloudflare (`Server: cloudflare`, `Cf-Mitigated: challenge`, `CF-RAY: *-MIA`) | `[V]` |
| Commerce Platform | VTEX IO (migrated from Oracle ATG in 2019 per `specs.md` §3.1) | `[V]` in spec; live `x-vtex-*` headers `UNVERIFIED` (blocked by Cloudflare) |
| Payment Gateway (Phase 3) | Placetopay (hosted payment delegation per `specs.md` §3.1) | `[V]` in spec; live checkout URLs `UNVERIFIED` |
| Currency / Locale | `COP` / `es-CO` / `America/Bogota` | `specs.md` NFR-5 |

### Observed Stop Condition Evidence

1. `GET https://www.exito.com/` (single request, desktop `User-Agent`, `Accept-Language: es-CO,es;q=0.9,en;q=0.8`)
   - Result: `HTTP 403`, `Server: cloudflare`, `Cf-Mitigated: challenge`, `CF-RAY: a6359ecaeaf77088-MIA`, HTML title `Just a moment...` loading `https://challenges.cloudflare.com`.
   - Sample: [01_homepage_403_cloudflare_challenge.json](samples/01_homepage_403_cloudflare_challenge.json)
2. `GET https://www.exito.com/api/io/_v/api/intelligent-search/product_search/?query=leche&count=5` (after >5s wait)
   - Result: `HTTP 403`, `Server: cloudflare`, `Cf-Mitigated: challenge`, `CF-RAY: a6359f3a3d78748b-MIA`, HTML title `Just a moment...` loading `https://challenges.cloudflare.com`.
   - Sample: [02_intelligent_search_403_cloudflare_challenge.json](samples/02_intelligent_search_403_cloudflare_challenge.json)

---

## 2. Primitives Summary (P-1 … P-5)

Because Cloudflare Managed Challenge gated `www.exito.com` on both HTML and `/api/io/...`, **direct unauthenticated Python HTTP (`api`/`script`) from this host is currently blocked**. All live endpoint schemas, headers, and payload shapes remain `UNVERIFIED` until tested from a non-challenged network or an owner-approved session-broker flow.

| Primitive | Expected VTEX Pattern (`specs.md` §3.1 / §6.2) | Cheapest Reliable Method | Live Status |
|-----------|-----------------------------------------------|--------------------------|-------------|
| **P-1** `get_orders()` | `GET /api/oms/user/orders` and `/api/oms/user/orders/{id}` with `VtexIdclientAutCookie_*` | `UNVERIFIED` (likely `browser` login -> session-broker `api` if `cf_clearance` + auth cookie transfer, else `browser`) | `UNVERIFIED` |
| **P-2** `search()` | `GET /api/io/_v/api/intelligent-search/product_search/{facets}?query=...` (fallback `/api/catalog_system/pub/products/search`) | `api` blocked from this host (`403 Cf-Mitigated: challenge`); `UNVERIFIED` from HA residential IP or session-broker | `UNVERIFIED` (blocked) |
| **P-3** `check_availability()` | Stateless `POST /api/checkout/pub/orderForms/simulation` (`items[{id, quantity, seller}]`, `postalCode`, `country=COL`) reading `items[].availability` | `UNVERIFIED` (stateless VTEX simulation expected, blocked by Cloudflare) | `UNVERIFIED` |
| **P-4** `add_to_cart()` | `GET /api/checkout/pub/orderForm` + `POST /api/checkout/pub/orderForm/{id}/items` (Phase 1 only after dual INV-2 approval) | `UNVERIFIED` | `UNVERIFIED` |
| **P-5** `estimate_shipping()` | `GET /api/checkout/pub/regions?country=COL&postalCode=...` + `POST /api/checkout/pub/orderForms/simulation` reading `logisticsInfo[].slas[]` | `UNVERIFIED` | `UNVERIFIED` |

---

## 3. Detailed Findings & Unverified Areas

### 3.1 Authentication (`P-1` & session state)
- **Expected endpoint**: `GET /api/vtexid/pub/authentication/start` (`UNVERIFIED` live due to Cloudflare block).
- **Observed auth & session cookie names (`[V]` Verified 2026-12-02 from owner Netscape cookie export metadata; zero values inspected)**:
  - VTEX account auth cookie: `VtexIdclientAutCookie_exitocol` (`.www.exito.com`, `secure=True`, session expiry) — matches `ExitoAdapter`'s `auth_cookie_prefix="VtexIdclientAutCookie_exito"`.
  - Accompanying session/WAF cookies: `cf_clearance` (`.exito.com`, `secure=True`), `vtex_segment`, `vtex_session`, `checkout.vtex.com`, `CheckoutOrderFormOwnership`, `CheckoutLocale`, `vtex-search-anonymous`, `vtex-search-session`, `repurchase_oid`, `return-login`, `userEmail` (18 entries total, all `http_only=False` in export, none expired at test time).
- **Supported login methods** (classic password vs. OTP/email code vs. OAuth): `UNVERIFIED`.

### 3.2 Address & Region Handling
- **Expected endpoints**:
  - `GET /api/checkout/pub/regions?country=COL&postalCode=<postalCode>` (`UNVERIFIED`)
  - `POST /api/checkout/pub/orderForms/simulation` with `postalCode` and `country: "COL"` (`UNVERIFIED`)
- Whether Éxito requires `regionId` or `vtex_segment` cookie on Intelligent Search for regional stock/pricing is `UNVERIFIED`.

### 3.3 Deliverability Signal (`P-3`) & Price Units (INV-8)
- **Deliverability signal**: Expected `items[].availability` (`available`, `withoutStock`, `cannotBeDelivered`, etc.) and `logisticsInfo[].slas[]` from `orderForms/simulation`. Exact values used by `exito.com` are `UNVERIFIED`.
- **Price scaling (INV-8)**: Generic VTEX search endpoints typically return decimal COP while checkout/simulation returns integer minor units (centavos, COP ×100). Exact `exito.com` scaling per field is `UNVERIFIED`.
- **Product titles (`titles.json`)**: [samples/titles.json](samples/titles.json) contains `0` titles because catalog search was blocked before any products could be retrieved.

### 3.4 Rate-Limit & WAF Behavior
- **Observed**: Immediate `HTTP 403` with `Cf-Mitigated: challenge`, `Connection: close`, `Accept-Ch` / `Critical-Ch` client-hint headers, and `Server-Timing: chlray;desc="..."`. No `429` or `Retry-After` headers were observed because requests were stopped at the first challenge.

---

## 4. Denylist (INV-1)

Checkout, payment, and Placetopay patterns are documented in [denylist.txt](denylist.txt). These patterns are `UNVERIFIED` against live Éxito checkout traffic due to the §19 halt and are marked conservatively based on VTEX and Placetopay conventions (`specs.md` §3.1, §6.2).
