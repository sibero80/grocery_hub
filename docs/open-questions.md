# Open Questions

Non-blocking items from `specs.md` §20 and WP1 interface setup. Update this file whenever a work package hits a §19 stop condition or needs owner input.

## Owner Decisions Needed (§20, non-blocking unless noted)

1. **Playwright CDP port & network exposure** (§20.1, WP0-B): Confirm whether the CDP port of `playwright-browser` was changed from `9222` and whether it is published to the LAN.
2. **Delivery address & postal code for simulations** (§20.2): Provide the target Colombian delivery address details and postal code via local config / `$GROCERY_SECRETS_DIR` (never committed to git).
3. **Notification fallback when WhatsApp is down** (§20.3): Default is HA persistent notification + mobile app notification (`HaNotifyChannel`). Confirm if another fallback is desired.
4. **Dedicated WhatsApp number for Phase 2 merchant outreach** (§20.4): Recommended to use a dedicated number rather than the owner's personal WhatsApp account due to unofficial protocol ban risk (§12.3).
5. **WhatsApp-only merchant list** (§20.5, Phase 2): Provide merchant names and WhatsApp numbers in local config (not in repo).
6. **Throttling profile** (§20.6, §10): Confirm whether the default profile (1 concurrent request/merchant, 4s ±50% interval, 1000 req/day cap, 01:00–05:00 America/Bogota scheduled refresh) is acceptable or requires stricter limits.
7. **Throwaway Éxito account for live cart-mutating tests** (§20.7, optional): Confirm whether a throwaway account is available for `GROCERY_LIVE_CART=1` verification.

## Engineering Notes (WP1)

- **HA Core Python & wheel verification** (§4, §17.4): Current workspace runs Python 3.13.5 with `aiohttp` and `voluptuous` installed; `rapidfuzz` and `ruff`/`mypy` are not pre-installed in this container and should be verified against the target HA Core runtime in WP0-B / WP3 / WP7.
- **Per-merchant denylists** (INV-1): `core/invariants.py` ships `DEFAULT_DENYLIST_PATTERNS` and `load_denylist_file()`; WP5 / WP9 should wire each merchant's `research/<merchant>/denylist.txt` into `HttpSessionFactory` and CI replay checks.
