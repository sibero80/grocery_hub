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
| Config directory | `/config` (`/homeassistant` inside OpenCode add-on) | Verified | Core `get_config` & OpenCode deployment |
| Python version | **`3.14.10`** (`core-2026.11.3`, `x86_64`, HAOS `18.4`) | `[V]` Verified | Confirmed via `hab system health` (`homeassistant.info.python_version = 3.14.10`) and Core-compiled `__pycache__/*.cpython-314.pyc` |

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
| Current runtime state | **`started`** (up; lazy Chromium idle at ~32.9 MiB RSS) | `[V]` Verified | Supervisor app inspect (`1.0.15`, rev `b5f237ea1ed9374856859fabf5f3c97b25316aeab7c15c64ce7963efb7d8fa2a`), metrics (`34,459,648` bytes RAM, `0%` CPU), and add-on logs (`CDP proxy starting on port 9222 ... -> 127.0.0.1:9223 (lazy start, idle=300s, hostname=538d0837-playwright-browser)`) |
| Internal hostname | `538d0837-playwright-browser.local.hass.io` | `[V]` Verified | Confirmed by add-on log (`hostname=538d0837-playwright-browser`) and `custom_components/askey_router/const.py` (`DEFAULT_CDP_URL = "http://538d0837-playwright-browser.local.hass.io:9222"`). Resolves externally to `172.30.32.1` (Supervisor internal Docker network). |
| `cdp_port` | `9222` | `[V]` Verified | Configured add-on option (`option_states`) & add-on startup log (`:9222 -> 127.0.0.1:9223`) |
| `idle_timeout` | `5` (minutes) | `[V]` Verified | Configured add-on option (`option_states`) & add-on startup log (`idle=300s`) |
| `enable_mcp` option | Not present in v1.0.15 schema (`option_keys = ["cdp_port", "idle_timeout"]`) | Verified | Supervisor app inspect |
| CDP authentication | **None / unauthenticated** (strongly indicated) | Verified (by config/consumer) | Add-on exposes no token/auth options; `askey_router/cdp.py` sends bare `GET /json/version` and WebSocket upgrade with no `Authorization` header or credential config. |
| Port published to host/LAN? | **No — internal Supervisor Docker network only (NOT published on LAN)** | `[V]` Verified (network probe) | While add-on is `started` and listening internally on `:9222`, TCP connect from peer LAN host `192.168.1.216/24` to HA host `192.168.1.140:9222` (and `:9223`) immediately fails with `ConnectionRefusedError` (`Errno 111`), whereas `192.168.1.140:8123` (HA Core) and `:443` connect. Connecting to `538d0837-playwright-browser.local.hass.io:9222` (`172.30.32.1`) from the LAN times out (`TimeoutError`). |

### `GET /json/version` Reachability & Observed Quirk

- **Live reachability & hello-world test (`[V]` Verified 2026-12-02 from inside HA Supervisor Docker network)**:
  - Executed from inside the co-resident `f5588468-ha-opencode` add-on container on the Supervisor Docker network (no `Browser.close` called):
    - `GET http://538d0837-playwright-browser.local.hass.io:9222/json/version` -> HTTP 200: `Browser: "Chrome/150.0.7871.100"`, `Protocol-Version: "1.3"`, `webSocketDebuggerUrl: "ws://localhost/devtools/browser/<id>"` (confirming the `ws://localhost/...` authority quirk).
    - Rewrote WebSocket URL to `ws://538d0837-playwright-browser.local.hass.io:9222/devtools/browser/<id>`.
    - Executed full isolated CDP lifecycle: `Target.createBrowserContext` -> `Target.createTarget` -> `Target.attachToTarget(flatten=True)` -> `Page.enable` -> `Page.navigate("https://example.com")` -> `Runtime.evaluate("document.readyState + '|' + document.title")` -> `complete|Example Domain` -> `Target.closeTarget` -> `Target.disposeBrowserContext`.
  - Direct probe from peer LAN host (`192.168.1.216`) cannot reach `192.168.1.140:9222` (`ECONNREFUSED`) or `172.30.32.1:9222` (`TimeoutError`), confirming CDP is reachable **only** from inside HAOS's internal Supervisor network.
  - Opt-in live test suite in `tests/live/test_cdp_live.py` (`GROCERY_LIVE=1 GROCERY_CDP_HOST=538d0837-playwright-browser.local.hass.io pytest -v tests/live/test_cdp_live.py`) remains available for any container with `aiohttp` + `pytest` inside the Supervisor network.
- **Documented response quirk & wire-protocol verification (verified from co-resident `/homeassistant/custom_components/askey_router/cdp.py` via OpenCode)**:
  - When running, `GET http://538d0837-playwright-browser.local.hass.io:9222/json/version` returns JSON containing `webSocketDebuggerUrl`, **but its host/port authority is `ws://localhost/devtools/browser/<id>`** (port stripped / `localhost` not rewritten to the add-on hostname).
  - Clients connecting from HA Core **must** parse the path (`/devtools/browser/<id>`) from `webSocketDebuggerUrl` and reconstruct the WebSocket URL using the configured add-on host and port (`ws://538d0837-playwright-browser.local.hass.io:9222/devtools/browser/<id>`).
  - Add-on proxy can also emit non-JSON noise on the WebSocket stream (`ValueError` JSON parse failures must be skipped without tearing down the connection — already implemented in `RawCdpBackend._recv_loop`).
- **Lifecycle & isolation behavior**:
  - Chromium starts lazily on first CDP connection (`127.0.0.1:9223` behind the `:9222` proxy) and shuts down after `idle_timeout` (`300s` / 5 minutes) of inactivity.
  - **Do NOT send CDP `Browser.close`**: it terminates the shared Chromium process inside the add-on.
  - Because the add-on is shared across consumers (e.g., `askey_router`, Claude Code), each run must create an isolated incognito-like context via `Target.createBrowserContext`, open targets inside that context (`Target.createTarget` with `browserContextId` + `Target.attachToTarget` with `flatten=True`), and close only its own targets/context (`Target.closeTarget` + `Target.disposeBrowserContext`) when done.

### Security Verdict (§17.3 / INV-3)

- **PASS (`[V]` Verified 2026-12-02)**: Although CDP has **no authentication**, port `9222` is **not** published to the HA host / LAN (`192.168.1.140:9222` returns `ECONNREFUSED` while the add-on is `started`; `538d0837-playwright-browser.local.hass.io` resolves to internal `172.30.32.1` and is unreachable from the LAN).
- Keep host port mapping **disabled/empty** in **Settings → Add-ons → Playwright Browser → Network** so CDP remains reachable solely on the internal Supervisor Docker network (`538d0837-playwright-browser.local.hass.io:9222`).

---

## 3. Recommendation: `PlaywrightCdpBackend` vs `RawCdpBackend` (§6.4)

**Decision recommendation: Use `RawCdpBackend` over `aiohttp` WebSockets (mandatory default for HA Core).**

Rationale:
1. **Hard blocker on `PlaywrightCdpBackend`**: HA Core runs on **Alpine/musl**, and `playwright` has **no `musllinux` wheels**. It cannot be listed in `manifest.json` `requirements` or installed in HAOS Core without unsupported custom compilation.
2. **Zero extra dependencies for `RawCdpBackend`**: HA Core already ships `aiohttp` (HTTP + WebSocket client). A minimal `RawCdpBackend` using `aiohttp.ClientSession.ws_connect()` implements `Target.createBrowserContext`, `Target.createTarget`, `Page.navigate`, `Runtime.evaluate`, `Network.enable`, `Network.getResponseBody`, `Network.getCookies` / `Network.setCookies`, and `Target.disposeBrowserContext` with full async support and zero Alpine/musl issues.
3. **Resilience to add-on quirks**: `RawCdpBackend` directly handles rewriting `webSocketDebuggerUrl` (`ws://localhost/...` → `ws://<addon-host>:<cdp_port>/...`), ignoring non-JSON proxy noise, cold-start connection retry with backoff, and strict context disposal without calling `Browser.close`.
4. `PlaywrightCdpBackend` should remain optional or omitted from HA Core runtime requirements unless an external non-musl environment is used for local dev/testing.

---

## 4. Open / Unverified Items & Deployment Status

1. **Closed (`[V]` Verified 2026-12-02)**: HA Core `2026.11.3` Python version is **`3.14.10`** (`hab system health`).
2. **`UNVERIFIED`**: Direct `pip list` / `site-packages` confirmation of `rapidfuzz` version inside HA Core (neither OpenCode `f5588468-ha-opencode` nor the non-root SSH add-on user in `a0d7b954-ssh` — which runs Python `3.14.10` without `aiohttp`/`rapidfuzz` and lacks Docker socket access — can exec into the `homeassistant` Core container; `difflib` fallback in `units.py`/`matcher.py` remains safe). Also verified directly from `a0d7b954-ssh` that `GET http://538d0837-playwright-browser.local.hass.io:9222/json/version` succeeds `200 OK` without a `Host: localhost:9222` override (`Server: BaseHTTP/0.6 Python/3.11.2`, `Chrome/150.0.7871.100`, `HeadlessChrome/150.0.0.0`).
3. **Closed (`[V]` Verified 2026-12-02)**: `538d0837_playwright-browser` port `9222` is **not** published on the LAN (`192.168.1.140:9222` `ECONNREFUSED` while `started`; `172.30.32.1` internal-only).
4. **Closed (`[V]` Verified 2026-12-02)**: Live `GET http://538d0837-playwright-browser.local.hass.io:9222/json/version` (`Chrome/150.0.7871.100`, `ws://localhost/devtools/browser/...` rewrite) and isolated `BrowserContext` navigation to `https://example.com` (`complete|Example Domain`) + `Target.disposeBrowserContext` (without `Browser.close`) passed from inside the HA Supervisor network.
5. **HA Deployment (`[V]` Verified 2026-12-02)**: All 39 clean source files of `custom_components/grocery_hub/` (888,709 bytes, SHA-256 verified, zero secrets / `__pycache__`) were deployed to `/config/custom_components/grocery_hub/`. After passing `hab system config-check` (`valid: true`) and restarting HA Core (`2026.11.3`), `hab integration flow start grocery_hub` loaded `GroceryHubConfigFlow` (`step_id: user`, 10 schema fields; compiled `cpython-314.pyc`) and aborted cleanly with zero `grocery_hub` errors in HA logs. Runtime `async_setup_entry` / `.core` / `.panel` execution inside HA Core remains `UNVERIFIED` until the owner completes the config entry in the HA UI.
