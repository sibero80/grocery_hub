# ADR-002: Raw CDP Browser Backend (`RawCdpBackend`) over `PlaywrightCdpBackend`

**Status:** Accepted (WP0-B / WP1)  
**Date:** 2026-12-01  
**Scope:** `custom_components/grocery_hub/core/adapters/cdp_raw.py`, `research/ha-env/README.md`

## Context

`specs.md` §6.4 defines `BrowserBackend` with two candidate implementations for driving the owner's `playwright-browser` add-on (`538d0837_playwright-browser` v1.0.15, exposing Chrome DevTools Protocol on port `9222` at `538d0837-playwright-browser.local.hass.io`):

1. `PlaywrightCdpBackend` (`playwright.async_api` + `chromium.connect_over_cdp(...)`)
2. `RawCdpBackend` (minimal CDP client over `aiohttp` WebSockets)

WP0-B discovery on the owner's Home Assistant host established:

- Home Assistant Core (`2026.11.3`, Python `3.14.10`, on HAOS `18.4`, `amd64`) runs inside an **Alpine / musl** container.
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

3. **Security Check (§17.3, Open Item #1 — `[V]` Verified 2026-12-02):**
   - `538d0837_playwright-browser` (`v1.0.15`, `state=started`, lazy CDP proxy `:9222 -> 127.0.0.1:9223`) exposes an **unauthenticated** CDP endpoint (`cdp_port: 9222`, no token/auth option in v1.0.15).
   - **LAN exposure verdict (`[V]` PASS — internal Supervisor network only):** While `538d0837_playwright-browser` was `started` on the HA host (`192.168.1.140`), TCP connections from peer LAN host `192.168.1.216/24` to `192.168.1.140:9222` and `192.168.1.140:9223` failed immediately with `ConnectionRefusedError` (`Errno 111`), while `192.168.1.140:8123` and `:443` connected. `538d0837-playwright-browser.local.hass.io` resolves to `172.30.32.1` (Supervisor's internal Docker network) and timed out from the LAN (`TimeoutError`).
   - **Live hello-world status (`[V]` Verified 2026-12-02 inside HA Supervisor network):** Executed from inside the co-resident `f5588468-ha-opencode` add-on container on the Supervisor Docker network (zero `Browser.close` calls): `GET http://538d0837-playwright-browser.local.hass.io:9222/json/version` returned `Chrome/150.0.7871.100`, `Protocol-Version: 1.3`, and `webSocketDebuggerUrl: "ws://localhost/devtools/browser/<id>"`. After rewriting the authority to `ws://538d0837-playwright-browser.local.hass.io:9222/devtools/browser/<id>`, the full isolated lifecycle (`Target.createBrowserContext` -> `Target.createTarget` -> `Target.attachToTarget(flatten=True)` -> `Page.enable` -> `Page.navigate("https://example.com")` -> `Runtime.evaluate("document.readyState + '|' + document.title")` -> `"complete|Example Domain"` -> `Target.closeTarget` -> `Target.disposeBrowserContext`) succeeded end-to-end. `tests/live/test_cdp_live.py` remains available for opt-in `GROCERY_LIVE=1` + `GROCERY_CDP_HOST` pytest runs inside any Supervisor container with `aiohttp` + `pytest`.
   - **Operational requirement:** Keep host port `9222` **disabled/unpublished** in **Settings → Add-ons → Playwright Browser → Network**, ensuring CDP remains reachable only over the internal Supervisor network (`538d0837-playwright-browser.local.hass.io:9222`).

## Consequences

- `manifest.json` stays lean (`aiohttp` + `voluptuous` only; no `playwright` dependency).
- `BrowserBackend` contract remains unchanged, so a `PlaywrightCdpBackend` could still be added later for local desktop dev if desired without touching adapters.
