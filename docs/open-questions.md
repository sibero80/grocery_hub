# Open Questions

Non-blocking items from `specs.md` §20 and Phase 0/1 discoveries. Update this file whenever a work package hits a §19 stop condition or needs owner input.

## Phase 0 / Phase 1 Escalations & Decisions Needed

1. **Éxito (`exito.com`) Cloudflare Managed Challenge (§19 escalation, WP0 / WP2.1)**:
   - Unauthenticated probes from the datacenter IP hit HTTP `403` (`cf-mitigated: challenge`, Cloudflare Managed Challenge) on `exito.com` homepage and Intelligent Search (`research/exito/README.md`).
   - **Action needed**: Test `ExitoAdapter` from the owner's residential Home Assistant IP, or have the owner complete the Cloudflare/login challenge interactively via the browser session-broker (`RawCdpBackend`) so session cookies can be persisted locally in `<config>/grocery_hub/sessions/exito.json` (`0600`).
2. **Playwright CDP LAN port exposure (`538d0837_playwright-browser`, §20.1 / ADR-002)**:
   - `WP0-B` confirmed `playwright` wheels are unavailable on Alpine/musl HA Core, so `RawCdpBackend` (`core/adapters/cdp_raw.py`) is the chosen backend.
   - Because `538d0837_playwright-browser` exposes unauthenticated CDP on port `9222`, verify whether port `9222` is published to the host LAN in the add-on network settings and restrict it to the internal Supervisor/add-on network before storing active login sessions in Chromium.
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

- **HA Core Python & wheel verification** (§4, §17.4): `WP0-B` confirmed HA Core `2026.11.3` runs on Alpine/musl (`amd64`); `RawCdpBackend` (`aiohttp` WebSockets) replaces `playwright`. `units.py` / `matcher.py` work with `rapidfuzz` when available and include a pure-Python fallback.
- **Per-merchant denylists** (INV-1): All four merchant adapters (`exito`, `d1`, `euro`, `vaquita`) load their respective `research/<merchant>/denylist.txt` plus `core/invariants.DEFAULT_DENYLIST_PATTERNS` through `ManagedHttpSessionFactory`.
