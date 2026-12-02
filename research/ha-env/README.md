# Home Assistant Environment & Browser Backend Discovery (WP0-B)

> **Audit mode**: Strictly read-only via the Home Assistant OpenCode add-on (`f5588468_ha_opencode`, v3.5.4, `home-assistant-read-only` agent).  
> **Scope boundary**: OpenCode runs in its own add-on container and queries Supervisor/Core APIs plus `/homeassistant` (`/config`). It has no shell inside the HA Core container and no access to `/homeassistant/deps`, `/addons`, or `/addon_configs`. Items not directly observable under those constraints are marked `UNVERIFIED`.

---

## 1. Home Assistant Core Runtime

| Item | Value | Status | Source / Notes |
|---|---|---|---|
| HA Core version | `2026.11.3` | Verified | Core config API (`get_config`) & `get_agent_capabilities` |
| Supervisor version | `2026.11.0` (stable) | Verified | Supervisor health |
| OS | Home Assistant OS `18.4` (kernel `6.18.58-haos`, KVM/VM) | Verified | Supervisor health |
| CPU architecture | `amd64` (x86-64) | Verified | Supervisor health |
| C library / distro | **Alpine / musl** | Verified (indirect) | Confirmed by local integration `custom_components/askey_router/cdp.py` docstring (HAOS runs Core on musl/Alpine) |
| Config directory | `/config` (storage-backed / UI-managed) | Verified | Core `get_config` |
| Python version | **Unknown (`>= 3.13` expected for HA 2026.11, exact minor version unverified)** | `UNVERIFIED` | `get_config` does not expose Python version; no shell in HA Core container |

### Python Package Availability (`playwright`, `rapidfuzz`)

- **`playwright`**: **Not installed and NOT installable in HA Core.**
  - Verified via existing integration documentation in `/config/custom_components/askey_router/cdp.py`: Home Assistant OS runs Core on **Alpine/musl**, and `playwright` publishes **no `musllinux` wheels** for any released version, so adding `playwright` to `manifest.json` `requirements` fails to install.
  - Confirmed by globbing `/homeassistant`: no `*playwright*` files exist in config/custom components.
- **`rapidfuzz`**: **`UNVERIFIED` (likely present via Core's `hassil` dependency).**
  - Core has `conversation`, `intent`, and `assist_pipeline` loaded (which bundle `hassil`, and `rapidfuzz` provides `musllinux` wheels). However, `/homeassistant/deps` and Core `site-packages` are inaccessible to the read-only OpenCode profile, so exact presence and version cannot be confirmed.
  - **Guidance for WP1/WP3**: Do not assume `rapidfuzz` without either verifying in Core or keeping the `difflib` / token-set fallback (`specs.md` §4).

---

## 2. `playwright-browser` Add-on Discovery

| Item | Value | Status | Source / Notes |
|---|---|---|---|
| Repository | `538d0837` ("LuckyTriple7's HA AddOns") | Verified | Supervisor store audit (links to `DIAZGZA/home-assistant-desktop-AddOns` / `LuckyTriple7/HA-AddOns`) |
| Add-on slug | `538d0837_playwright-browser` | Verified | Supervisor store & app inspect |
| Add-on name / version | Playwright Browser `1.0.15` (latest) | Verified | Supervisor app inspect |
| Current runtime state | **`stopped`** | Verified | Supervisor app inspect & metrics (`400 App 538d0837_playwright-browser is not running`) |
| Internal hostname | `538d0837-playwright-browser.local.hass.io` | Verified | Confirmed in `custom_components/askey_router/const.py` (`DEFAULT_CDP_URL = "http://538d0837-playwright-browser.local.hass.io:9222"`) |
| `cdp_port` | `9222` | Verified | Configured add-on option (`option_states`) |
| `idle_timeout` | `5` (minutes) | Verified | Configured add-on option (`option_states`) |
| `enable_mcp` option | Not present in v1.0.15 schema (`option_keys = ["cdp_port", "idle_timeout"]`) | Verified | Supervisor app inspect |
| CDP authentication | **None / unauthenticated** (strongly indicated) | Verified (by config/consumer) | Add-on exposes no token/auth options; `askey_router/cdp.py` sends bare `GET /json/version` and WebSocket upgrade with no `Authorization` header or credential config. |
| Port published to host/LAN? | **Unknown (host/network port mapping not exposed by `supervisor_app_inspect`)** | `UNVERIFIED` | Requires `GET /addons/538d0837_playwright-browser/info` via Supervisor API or checking **Settings → Add-ons → Playwright Browser → Network** in HA UI. |

### `GET /json/version` Reachability & Observed Quirk

- **Live reachability test**: **`UNVERIFIED`** (could not be performed for two reasons: (1) the add-on is currently `stopped`, and (2) the `home-assistant-read-only` OpenCode profile has no shell/HTTP client tool).
- **Documented response quirk (verified from `custom_components/askey_router/cdp.py`)**:
  - When running, `GET http://538d0837-playwright-browser.local.hass.io:9222/json/version` returns JSON containing `webSocketDebuggerUrl`, **but its host/port authority is `ws://localhost/devtools/browser/<id>`** (port stripped / `localhost` not rewritten to the add-on hostname).
  - Clients connecting from HA Core **must** parse the path (`/devtools/browser/<id>`) from `webSocketDebuggerUrl` and reconstruct the WebSocket URL using the configured add-on host and port (`ws://538d0837-playwright-browser.local.hass.io:9222/devtools/browser/<id>`).
- **Lifecycle & isolation behavior**:
  - Chromium starts on first CDP connection and shuts down after `idle_timeout` (5 minutes) of inactivity.
  - **Do NOT send CDP `Browser.close`**: it terminates the shared Chromium process inside the add-on.
  - Because the add-on is shared across consumers (e.g., `askey_router`, Claude Code), each run must create an isolated incognito-like context via `Target.createBrowserContext`, open targets inside that context (`Target.createTarget` with `browserContextId`), and close only its own targets/context (`Target.disposeBrowserContext`) when done.

### Security Note (§17.3 / INV-3)

- Because the CDP endpoint has **no authentication**, **if `cdp_port` (`9222`) is mapped/published to the host network or LAN**, any device on the LAN can connect to Chromium over CDP, inspect network traffic, read cookies, and drive browser sessions holding authenticated merchant logins.
- **Action required before Phase 1 browser usage**: Verify in **Settings → Add-ons → Playwright Browser → Network** that host port `9222` is **disabled/empty** (reachable only on the internal Supervisor Docker network via `538d0837-playwright-browser.local.hass.io:9222`).

---

## 3. Recommendation: `PlaywrightCdpBackend` vs `RawCdpBackend` (§6.4)

**Decision recommendation: Use `RawCdpBackend` over `aiohttp` WebSockets (mandatory default for HA Core).**

Rationale:
1. **Hard blocker on `PlaywrightCdpBackend`**: HA Core runs on **Alpine/musl**, and `playwright` has **no `musllinux` wheels**. It cannot be listed in `manifest.json` `requirements` or installed in HAOS Core without unsupported custom compilation.
2. **Zero extra dependencies for `RawCdpBackend`**: HA Core already ships `aiohttp` (HTTP + WebSocket client). A minimal `RawCdpBackend` using `aiohttp.ClientSession.ws_connect()` implements `Target.createBrowserContext`, `Target.createTarget`, `Page.navigate`, `Runtime.evaluate`, `Network.enable`, `Network.getResponseBody`, `Network.getCookies` / `Network.setCookies`, and `Target.disposeBrowserContext` with full async support and zero Alpine/musl issues.
3. **Resilience to add-on quirks**: `RawCdpBackend` directly handles rewriting `webSocketDebuggerUrl` (`ws://localhost/...` → `ws://<addon-host>:<cdp_port>/...`), cold-start connection retry with backoff, and strict context disposal without calling `Browser.close`.
4. `PlaywrightCdpBackend` should remain optional or omitted from HA Core runtime requirements unless an external non-musl environment is used for local dev/testing.

---

## 4. Open / Unverified Items to Close Later

1. **`UNVERIFIED`**: Exact HA Core Python minor version (`python3 -V` in Core container).
2. **`UNVERIFIED`**: Direct `pip list` / `site-packages` confirmation of `rapidfuzz` version inside HA Core.
3. **`UNVERIFIED`**: Whether `538d0837_playwright-browser` port `9222` is published on the LAN (verify in Add-on Network UI / `GET /addons/538d0837_playwright-browser/info`).
4. **`UNVERIFIED`**: Live `GET http://538d0837-playwright-browser.local.hass.io:9222/json/version` and end-to-end "hello world" page title fetch from HA Core network (blocked because add-on is currently `stopped`).
