# Open Questions

Non-blocking items from `specs.md` §20 and Phase 0/1 discoveries. Update this file whenever a work package hits a §19 stop condition or needs owner input.

## Phase 0 / Phase 1 Escalations & Decisions Needed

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

- **Éxito passwordless login handoff (`[V]` Closed 2026-12-02)**: the account has no password provider, so the integration now asks the owner's n8n workflow (`Grocery Hub - Éxito email access key`, Gmail label `EXITO`, webhook `/webhook/grocery-hub-exito-access-key`, header token) for the emailed key and finishes `accesskey/validate` itself. Opt-in via `GROCERY_EXITO_CODE_WEBHOOK`/`_TOKEN` plus `GROCERY_EXITO_ACCESS_KEY_LOGIN` or `exito.json`; without those it escalates the OTP as before. Live-verified end to end (fresh key → `Success` → authenticated `read_cart`). INV-5 reading and operational dependencies are recorded in [ADR-005](decisions/ADR-005-owner-delegated-email-access-key.md).
- **Éxito integration path (`[V]` Closed 2026-12-02)**: `www.exito.com` remains Cloudflare-challenged, but the VTEX account host `exitocol.vtexcommercestable.com.br` serves the same catalog/search/regions/simulation/orderForm APIs over plain HTTP. `ExitoAdapter` now uses that host (`public_base_url` keeps `www.exito.com` links) and is live-verified for P-2/P-3/P-5 plus P-4 reads; see [ADR-004](decisions/ADR-004-exito-vtex-account-host.md) and `research/exito/README.md`. P-1 order history (`33` orders) and P-4 cart mutation (guarded add + restore) are now live-verified with an owner session, obtained through Éxito's passwordless email access key (`auth_scope="exitocol"`; the password provider is disabled on the account). CI has no Éxito account, so those checks remain owner-run.
- **HA Core Python & deployment verification** (§4, §17.4): `[V]` Verified HA Core `2026.11.3` runs **Python `3.14.10`** on Alpine/musl (`amd64` HAOS `18.4`); `RawCdpBackend` (`aiohttp` WebSockets) replaces `playwright`. All 39 clean files of `custom_components/grocery_hub/` are deployed to `/config/custom_components/grocery_hub/`, HA config check passed (`valid: true`), and `GroceryHubConfigFlow` (`step_id: user`, 10 schema fields; `cpython-314.pyc` compiled) loaded and aborted cleanly after Core restart with zero `grocery_hub` errors in logs. Direct `rapidfuzz` wheel presence inside HA Core remains `UNVERIFIED` (no Core shell), and `units.py` / `matcher.py` include a pure-Python fallback. Runtime `async_setup_entry` / `.core` / `.panel` execution inside Core remains `UNVERIFIED` until the owner adds the config entry in HA.
- **Per-merchant denylists** (INV-1): All four merchant adapters (`exito`, `d1`, `euro`, `vaquita`) load their respective `research/<merchant>/denylist.txt` plus `core/invariants.DEFAULT_DENYLIST_PATTERNS` through `ManagedHttpSessionFactory`.
