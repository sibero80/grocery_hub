# ADR-002: Raw CDP Browser Backend (`RawCdpBackend`) over `PlaywrightCdpBackend`

**Status:** Accepted (WP0-B / WP1)  
**Date:** 2026-12-01  
**Scope:** `custom_components/grocery_hub/core/adapters/cdp_raw.py`, `research/ha-env/README.md`

## Context

`specs.md` §6.4 defines `BrowserBackend` with two candidate implementations for driving the owner's `playwright-browser` add-on (`538d0837_playwright-browser` v1.0.15, exposing Chrome DevTools Protocol on port `9222` at `538d0837-playwright-browser.local.hass.io`):

1. `PlaywrightCdpBackend` (`playwright.async_api` + `chromium.connect_over_cdp(...)`)
2. `RawCdpBackend` (minimal CDP client over `aiohttp` WebSockets)

WP0-B discovery on the owner's Home Assistant host established:

- Home Assistant Core (`2026.11.3` on HAOS `18.4`, `amd64`) runs inside an **Alpine / musl** container.
- The `playwright` PyPI package publishes **no `musllinux` wheels** for any released version; adding `playwright` to `manifest.json` `requirements` fails installation in HA Core (independently confirmed by an existing integration on the same host, `askey_router/cdp.py`).
- HA Core already ships `aiohttp` (`aiohttp>=3.9`), which provides both HTTP client and WebSocket client support.
- The `playwright-browser` add-on's `GET /json/version` returns `webSocketDebuggerUrl` with a `ws://localhost/devtools/browser/<id>` authority that must be rewritten to `ws://538d0837-playwright-browser.local.hass.io:9222/devtools/browser/<id>`, and its Chromium process starts on demand and shuts down after `idle_timeout` (5 minutes).

## Decision

1. **Use `RawCdpBackend` as the sole production `BrowserBackend` in HA Core.**
   - Built directly on `aiohttp` WebSockets and Python stdlib with zero extra `manifest.json` dependencies.
   - Rewrites `webSocketDebuggerUrl` host/port from `/json/version` to the configured `(host, port)`.
   - Retries discovery/WebSocket connection with exponential backoff to handle cold starts after `idle_timeout`.
   - Isolates every run using `Target.createBrowserContext` + `Target.createTarget` + `Target.disposeBrowserContext`, and **never calls `Browser.close`** so co-resident consumers (such as `askey_router` or Claude Code) are undisturbed.
   - Integrates with the central rate limiter (`BrowserRateLimiter`, INV-4), enforces the checkout/payment URL denylist on `goto()` (INV-1), and scrubs captured HARs via `tools.scrub` / `core.secrets` (INV-3).

2. **Defer `PlaywrightCdpBackend` unless an external non-musl worker is introduced later.**

3. **Security Check (§17.3, Open Item #1):**
   - `538d0837_playwright-browser` exposes an **unauthenticated** CDP endpoint (`cdp_port: 9222`, no token/auth option in v1.0.15).
   - Whether port `9222` is published to the host/LAN was not observable from the read-only OpenCode profile (`UNVERIFIED`).
   - **Operational requirement:** Before enabling any browser-backed merchant adapter or session broker in production, verify in **Settings → Add-ons → Playwright Browser → Network** that host port `9222` is **disabled/unpublished**, ensuring CDP is reachable only over the internal Supervisor network (`538d0837-playwright-browser.local.hass.io:9222`).

## Consequences

- `manifest.json` stays lean (`aiohttp` + `voluptuous` only; no `playwright` dependency).
- `BrowserBackend` contract remains unchanged, so a `PlaywrightCdpBackend` could still be added later for local desktop dev if desired without touching adapters.
