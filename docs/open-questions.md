# Open Questions

Non-blocking items from `specs.md` §20 and Phase 0/1 discoveries. Update this file whenever a work package hits a §19 stop condition or needs owner input.

## Phase 0 / Phase 1 Escalations & Decisions Needed

1. **Éxito (`exito.com`) Cloudflare Managed Challenge (§19 escalation, WP0 / WP2.1)**:
   - `[V]` Unauthenticated plain-HTTP probes from **both** the datacenter/dev IP (`research/exito/README.md`) and the owner's residential HA Supervisor network (`2026-12-02` single polite GET to `https://www.exito.com/`, stopped immediately on `HTTP 403` `cf-mitigated: challenge`, `CF-RAY: a63a4dcb09973352-MIA`, `<title>Just a moment...</title>`) hit Cloudflare Managed Challenge.
   - `[V]` Cookie-replay test (`2026-12-02`): Replaying owner-exported Netscape cookies (`exito_cookies.txt`: 18 non-expired cookies including `cf_clearance` and `VtexIdclientAutCookie_exitocol`, all `http_only=False`) via `ExitoAdapter.search("leche deslactosada 1l", limit=5)` (`ManagedHttpSessionFactory` + `RateLimiter(min_interval_s=5.0)`) from the same residential LAN (`192.168.1.216/24`, shared outbound ISP IP with HA host `192.168.1.140`) also returned `HTTP 403` (`Cf-Mitigated: challenge`, `CF-RAY: a63a9053cfc27b6f-MIA`) and immediately tripped the circuit breaker. Cloudflare binds `cf_clearance` to the originating browser's TLS/HTTP2 fingerprint, `User-Agent`, and `Sec-CH-UA-*` Client Hints, so plain `aiohttp` cannot reuse external browser `cf_clearance` cookies.
   - **Action needed**: Execute live Éxito requests inside the HA Chromium browser engine via `RawCdpBackend` (`538d0837_playwright-browser`, where TLS/HTTP2/Client-Hints match the browser context), or wire a CDP-backed fetcher for `ExitoAdapter`.
2. **Playwright CDP LAN port exposure & live hello-world (`538d0837_playwright-browser`, §20.1 / ADR-002 — `[V]` Closed 2026-12-02)**:
   - `WP0-B` confirmed `playwright` wheels are unavailable on Alpine/musl HA Core, so `RawCdpBackend` (`core/adapters/cdp_raw.py`) is the chosen backend.
   - Live security verification (`[V]`): `538d0837_playwright-browser` (`v1.0.15`, `started`) does **not** publish port `9222` to the HA host LAN (`192.168.1.140:9222` returns `ECONNREFUSED` from `192.168.1.216/24`, and `538d0837-playwright-browser.local.hass.io:9222` resolves to internal `172.30.32.1` and times out externally), confirming CDP is restricted to the internal Supervisor/add-on network.
   - Live CDP hello-world (`[V]`): Executed from inside the HA Supervisor network (`f5588468-ha-opencode`): `GET /json/version` (`Chrome/150.0.7871.100`, `ws://localhost/devtools/browser/...` rewrite) + isolated `Target.createBrowserContext` -> `Page.navigate("https://example.com")` -> `Runtime.evaluate` (`"complete|Example Domain"`) -> `Target.disposeBrowserContext` (no `Browser.close`) passed end-to-end.
3. **Vaquita Express (`vaquitaexpress.com.co`) flat shipping fee discrepancy (WP0 / WP2.4)**:
   - Public CMS pages quote conflicting flat delivery fees: `$8.000` (`/domicilios/`), `$9.000` (FAQ), and `$10.000` (T&C), with `$30.000` minimum order and no standing `free_over` threshold (`research/vaquita/README.md`).
   - `VaquitaAdapter` defaults to a configurable flat fee (`$8.000` / `800_000` centavos); confirm or override via options flow after the first live cart/order check.
4. **Delivery address, coordinates, and municipality codes (§20.2, WP0-d1 / WP0-euro / WP0-vaquita)**:
   - Provide target Colombian delivery address, `postal_code` (or 5-digit DANE municipality code for Euro), `lat`/`lon` coordinates (required by D1 & Euro VTEX regionalization), and `city`/`neighborhood` (required by Vaquita) via HA config flow or `$GROCERY_SECRETS_DIR` (never committed to git).
5. **Grocy internal API URL verification (WP-G0)**:
   - Confirm the reachable Grocy API base URL from HA Core (`http://a0d7b954-grocy` vs custom hostname/port) and provide the Grocy API key in HA config flow (`research/grocy/README.md`).

## Remaining Owner Preferences (§20, non-blocking)

6. **Notification fallback when WhatsApp is down** (§20.3): Default is `HaNotifyChannel` (HA persistent notification + mobile app notification) via `FallbackDialogChannel`. Confirm if another fallback is desired.
7. **Dedicated WhatsApp number for Phase 2 merchant outreach** (§20.4): Recommended to use a dedicated number rather than the owner's personal WhatsApp account due to unofficial WhatsApp Web protocol ban risk (§12.3).
8. **WhatsApp-only merchant list** (§20.5, Phase 2): Provide merchant names and WhatsApp numbers in local config (not in repo).
9. **Throttling profile** (§20.6, §10): Confirm whether the default profile (1 concurrent request/merchant, 4s ±50% interval, 1000 req/day cap, 01:00–05:00 America/Bogota scheduled refresh) is acceptable or requires stricter limits.
10. **Throwaway Éxito account for live cart-mutating tests** (§20.7, optional): Confirm whether a throwaway account is available for `GROCERY_LIVE_CART=1` verification.

## Engineering Notes

- **HA Core Python & deployment verification** (§4, §17.4): `[V]` Verified HA Core `2026.11.3` runs **Python `3.14.10`** on Alpine/musl (`amd64` HAOS `18.4`); `RawCdpBackend` (`aiohttp` WebSockets) replaces `playwright`. All 39 clean files of `custom_components/grocery_hub/` are deployed to `/config/custom_components/grocery_hub/`, HA config check passed (`valid: true`), and `GroceryHubConfigFlow` (`step_id: user`, 10 schema fields; `cpython-314.pyc` compiled) loaded and aborted cleanly after Core restart with zero `grocery_hub` errors in logs. Direct `rapidfuzz` wheel presence inside HA Core remains `UNVERIFIED` (no Core shell), and `units.py` / `matcher.py` include a pure-Python fallback. Runtime `async_setup_entry` / `.core` / `.panel` execution inside Core remains `UNVERIFIED` until the owner adds the config entry in HA.
- **Per-merchant denylists** (INV-1): All four merchant adapters (`exito`, `d1`, `euro`, `vaquita`) load their respective `research/<merchant>/denylist.txt` plus `core/invariants.DEFAULT_DENYLIST_PATTERNS` through `ManagedHttpSessionFactory`.
