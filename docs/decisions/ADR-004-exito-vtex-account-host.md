# ADR-004: Integrate Éxito through its VTEX account host instead of the Cloudflare-fronted storefront

**Status:** Accepted (WP0 / WP2.1)  
**Date:** 2026-12-02  
**Scope:** `custom_components/grocery_hub/core/adapters/exito.py`, `core/adapters/vtex.py`, `research/exito/`, `tests/replay/test_exito_account_host.py`

## Context

`www.exito.com` is the customer-facing storefront for Grupo Éxito and runs on VTEX IO (account `exitocol`). Every request from a non-browser client — the homepage and the `api/io/...` search endpoint alike — returns `HTTP 403` with `Cf-Mitigated: challenge` from Cloudflare. The previous WP0 stopped at §19 and marked the adapter `BLOCKED`.

The owner asked for a full Éxito integration, and §2 INV-4 explicitly allows dealing with bot detection as long as the published rate limits are respected. The constraint is that we may not solve captchas or automate a browser at runtime if a plain API path exists.

## Decision

Use the merchant's own VTEX **account host**, `https://exitocol.vtexcommercestable.com.br`, for all Éxito API traffic.

- It serves the same VTEX account: identical product ids/SKUs/prices/EANs, `exitocol*` regional sellers, the same `orderForms/simulation` and `orderForm` APIs.
- It does not sit behind the storefront's Cloudflare challenge; unauthenticated catalog, regions, search, simulation and orderForm reads return normal `200`/`206` responses.
- Product links shown to the owner still point at `https://www.exito.com` through a new `VtexConfig.public_base_url`.
- All traffic still goes through `ManagedHttpSessionFactory` + `RateLimiter` (concurrency 1, ~4 s jitter, daily cap, circuit breaker). No header rotation, UA spoofing beyond a single realistic desktop UA, or challenge solving is used.
- If the account host ever returns `403 Cf-Mitigated: challenge`, the adapter halts immediately and raises `Unavailable("cloudflare_challenge")`; it does not retry or fall back to a browser.

### Additional Éxito-specific configuration proven by live capture

1. `region_mode="geo_coordinates"` — the simulation needs `postalCode` **and** `geoCoordinates` (`[lon, lat]`).
2. `region_in_simulation=True` — the resolved `regionId` must be passed as a query parameter; without it the response is `withoutPriceFulfillment` even with valid coordinates.
3. `simulation_fee_mode="sum"` — VTEX splits the single flat delivery fee across per-item SLA entries (`87.000 + 163.000 = 250.000` centavos for the $2.500 Bogotá fee). The previous package dedupe would return only the first slice.
4. `search_price_unit="pesos"`, `simulation_price_unit="centavos"`, seller preference `exito`/`1`, `VtexIdclientAutCookie_exito` prefix.

## Alternatives considered

| Option | Why rejected |
|---|---|
| Session broker over CDP: log in through `playwright-browser`, export `cf_clearance` + auth cookie, replay over HTTP | Adds a runtime dependency on the shared Chromium, a cold start and 5-minute idle timeout, and requires login for public catalog reads; kept as a documented fallback for authenticated flows if the account host disappears |
| Full browser automation for every primitive | Slow, fragile, violates NFR-2's API-first preference, and needs the HA add-on for a task that plain HTTP handles |
| Stop at the Cloudflare challenge (§19) | Leaves the highest-priority merchant permanently unintegrated even though its own API host is public and works |
| Cloudflare challenge solving / fingerprint evasion | Prohibited by §19 and INV-5; unnecessary here |

## Consequences

- P-2, P-3, P-5 and P-4 read are live-verified and covered by replay fixtures from the real host.
- P-1 and cart mutation still require owner credentials (`VtexIdclientAutCookie_exitocol`); they remain gated by INV-2/INV-5.
- The account host is undocumented. `research/exito/README.md` records the fallback (session-broker cookies) and the schema-drift canary will surface breakage.
- No new runtime dependency: only `aiohttp` through the existing session factory.
