# Grupo Éxito (`exito.com`) — HA Archaeology, Empirical Probes & Cloudflare-Free Alternatives

> **Fallback Runbook:** This document records the Cloudflare-free fallbacks (DIAN UBL 2.1 XML + user-assisted browser ingest) in case Éxito ever locks down the VTEX account host.
>
> **Last updated:** 2026-12-02  
> **Policy:** Strictly read-only & non-evasive (`specs.md` §10, §19, INV-1..INV-5). Zero Cloudflare/Turnstile/CAPTCHA bypasses, stealth evasion, or challenge solving.

---

## 1. Prior Éxito & Grocery Work Discovered in Home Assistant

Read-only inspection of `/homeassistant` (via OpenCode `home-assistant-read-only`) revealed two prior Éxito/grocery implementations already on the owner's HA host, plus supporting Grocy assets:

### 1.1 `/homeassistant/custom_components/exito_history/` (Prior Working CDP Integration)

- **Files:** `__init__.py`, `coordinator.py`, `manifest.json`, `sensor.py`, `services.yaml` (wired via `exito_history:` in `/homeassistant/configuration.yaml` L82–84; registers `exito_history.fetch` and `sensor.exito_history_last_visit`).
- **Mechanism:** Raw CDP over `aiohttp` WebSockets against the `538d0837-playwright-browser:9222` add-on (`GET /json/version` with `Host: localhost:9222`, rewriting `webSocketDebuggerUrl`, then `Target.createTarget` → `Target.attachToTarget(flatten=true)` → `Page.enable` / `Runtime.enable` / `Network.enable`). Direct inspection of `/config/custom_components/exito_history/coordinator.py` confirmed it used **no** Cloudflare evasion, custom TLS/header spoofing, or alternate API domain — it relied solely on plain Chromium navigation + persisted cookies and immediately raised `RuntimeError("blocked by Cloudflare CAPTCHA")` on any challenge. *(Note: unlike Grocery Hub's `RawCdpBackend`, it did not call `Target.createBrowserContext` or `Target.closeTarget`, leaving tabs behind.)*
- **Session & Auth:** Loaded `/homeassistant/config/exito/session.json` via `Network.setCookies` and navigated to `https://www.exito.com/account/my-orders`. If `[data-order-title]` was missing, it fell back to filling `https://www.exito.com/login` with credentials from `secrets.yaml` and saved refreshed `*.exito.com` cookies back to `session.json`.
- **Cloudflare Handling:** Explicitly checked for `iframe[src*="challenges.cloudflare.com"]`, `#challenge-stage`, and `div.cf-turnstile`, raising `RuntimeError("blocked by Cloudflare CAPTCHA")` immediately without bypassing.
- **Data Endpoints Used:**
  - **Order IDs (`P-1`):** `https://www.exito.com/account/my-orders` (scraped `[data-order-title]` matching `/\d{10,}/`, paginating `[data-next-button]` up to 8 loops).
  - **Order Line Items (`P-1`):** `https://www.exito.com/account/my-orders/{order_id}` → parsed Next.js `#__NEXT_DATA__` JSON (`props.pageProps.orderData.items.package[]`: `itemId`, `itemDescription`, `quantity`, `precioUnitarioVTEX`, `originalLineTotal`, `categoryName`, `cancelRequestedBy`, `originalQuantityRelease`).
  - **Catalog Product URL Lookup (`P-2`):** In-page `fetch("https://www.exito.com/api/catalog_system/pub/products/search?fq=skuId:${sku}&sc=1", {headers: {accept: "application/json"}})` with `0.15s` delay per SKU to extract `data[0].linkText` (`https://www.exito.com/{linkText}/p`).
- **Artifacts Produced:**
  - `/homeassistant/config/exito/purchases.csv` (`order_id,order_date,package,sku,name,qty,unit_price,line_total,category,canceled`) with real orders through **`2026-08-31`**.
  - `/homeassistant/config/exito/exito_items.csv` (`82` lines; `sku` and `url` columns empty, IDs stored in `global_sku`; an older `/homeassistant/exito_items.csv` had `sku` and `url` populated).
- **Current Status in HA `2026.11.3`:** **`unavailable` / stale.** `exito_history.last_exito_visit` is `unavailable` (`restored: true`, `last_changed: 2026-12-02 12:30:33Z`), and `sensor.last_exito_visit` holds stale cached attributes (`count: 20`, `last_order_date: 2025-03-17`, `last_fetch_at: null`). Fragile due to fixed `2–5s` sleeps, DOM/`__NEXT_DATA__` coupling, stale cookies, and Cloudflare Turnstile blocks.

### 1.2 `/homeassistant/Mercado/` (Offline DIAN UBL 2.1 Electronic Invoice Pipeline)

- **`mercado_parse.py` (`627` lines):** Offline parser ingesting `/homeassistant/Mercado/Mercado.zip` (**`163` DIAN UBL 2.1 XML electronic invoices**, latest **`2026-09-12`**) and producing `mercado_catalog.json`, `mercado_category_rules.json`, and `mercado_merge_report.json`.
- **Verified UBL 2.1 XML Schema (`[V]` directly from `mercado_parse.py:67-125`):** Colombian DIAN `AttachedDocument` XML embeds the `<Invoice>` XML string inside a `<cbc:Description>` element (`inner_invoice()`). Per invoice it extracts supplier `RegistrationName`, `CompanyID` (NIT), and `cbc:IssueDate`; per `./cac:InvoiceLine` it extracts `cac:Item/cbc:Description` (product title), `cac:StandardItemIdentification/cbc:ID` (EAN/GTIN) with fallback to `cac:SellersItemIdentification/cbc:ID` (SKU), `cac:Price/cbc:PriceAmount` (unit price — normalize to integer COP centavos via `from_external_pesos` for INV-8), and `cac:Price/cbc:BaseQuantity@unitCode`, filtering out delivery/service fee lines (`DOMICILIO`, `FLETE`, `ENVIO`, `PREPARACION`, etc.).
- **Known Bug:** Its cross-reference against `../config/exito/exito_items.csv` reads `row["sku"]`, which is blank in the newer file because SKUs were written to `global_sku`.
- **Wiring:** Standalone offline script; not wired into HA YAML, automations, or `grocery_hub`.

### 1.3 Other Co-Resident Grocery & CDP Assets

- `/homeassistant/custom_components/shopping_list_with_grocy/` (`v0.29.2`): Live & healthy alongside Grocy Supervisor add-ons (`grocy`, `grocy_mcp_server`).
- `/homeassistant/www/Shopping List/`: `129` Spanish grocery PNG icons matching Éxito item names.
- `/homeassistant/custom_components/askey_router/cdp.py`: Stdlib CDP client targeting `538d0837-playwright-browser.local.hass.io:9222` (non-grocery).
- No Éxito/grocery logic found in `node-red/` (empty), `appdaemon/apps/apps.yaml`, `automations.yaml`, `scripts.yaml`, or `command_line*.yaml`.

---

## 2. Empirical Results Across All Tested Paths

| Path | Origin / Network | Result | Evidence / Technical Cause |
|---|---|---|---|
| **1a. Plain `aiohttp`** (unauthenticated) | Dev/datacenter host | **`HTTP 403` Cloudflare Managed Challenge** | `GET https://www.exito.com/` (`CF-RAY: a6359ecaeaf77088-MIA`) and `GET /api/io/_v/api/intelligent-search/product_search/?query=leche&count=5` (`CF-RAY: a6359f3a3d78748b-MIA`) both returned `Cf-Mitigated: challenge`, `<title>Just a moment...</title>`. |
| **1b. Plain `urllib` HTTP** (unauthenticated) | HAOS residential network (`f5588468-ha-opencode`) | **`HTTP 403` Cloudflare Managed Challenge** | Single `GET https://www.exito.com/` returned `cf-mitigated: challenge`, `server: cloudflare`, `cf-ray: a63a4dcb09973352-MIA`, `<title>Just a moment...</title>`. Residential IP alone does not avoid Cloudflare on non-browser clients. |
| **2. `aiohttp` + `exito_cookies.txt`** (`18` Netscape cookies incl. `cf_clearance` & `VtexIdclientAutCookie_exitocol`, all `http_only=False`) | Residential LAN `<LAN_SUBNET>` (same outbound IP as HA `homeassistant.local`) | **`HTTP 403` Cloudflare Managed Challenge** | Single `ExitoAdapter.search("leche deslactosada 1l", limit=5)` returned `Cf-Mitigated: challenge`, `CF-RAY: a63a9053cfc27b6f-MIA`, `Content-Encoding: br`, `Accept-CH` / `Critical-Ch: Sec-CH-UA-*`, tripping circuit breaker (`AuthError`). Cloudflare binds `cf_clearance` to the originating browser's TLS (JA3/JA4) + HTTP/2 fingerprint, `User-Agent`, and `Sec-CH-UA-*` Client Hints, so `aiohttp` cannot replay external `cf_clearance` cookies. |
| **3. Plain isolated CDP on `538d0837_playwright-browser`** (`Chrome/150.0.7871.100`, UA `HeadlessChrome/150.0.0.0`, `538d0837-playwright-browser.local.hass.io:9222`) | HAOS Supervisor internal network (`a0d7b954-ssh` add-on, residential ISP IP) | **`[V]` `HTTP 403` Cloudflare Managed Challenge** | Executed single plain isolated CDP navigation (`Target.createBrowserContext` → `Page.navigate("https://www.exito.com/")` → `Target.closeTarget` + `Target.disposeBrowserContext`, zero `Browser.close`, zero bypass/wait-out). Response: `HTTP 403`, `server: cloudflare`, `cf-mitigated: challenge`, `cf-ray: a63af34a7befce07-MIA`, `content-encoding: br`, loading `/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1` with `document.title == "Just a moment..."` and `hasNextData: false`. Proves headless `538d0837_playwright-browser` is also gated by Cloudflare Managed Challenge on `exito.com` (explaining why `exito_history` stopped after `2026-08-31`). |

### Safe One-Shot CDP Verification Command (For Owner / Post-Cooldown Run)

Once OpenCode quota resets (or from any container on the HA Supervisor Docker network with `custom_components/grocery_hub` deployed at `/homeassistant`), a single non-evasive isolated navigation can be checked without modifying any files or calling `Browser.close`:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 - <<'PY'
import asyncio, json, sys
sys.path.insert(0, "/homeassistant")
from custom_components.grocery_hub.core.adapters.cdp_raw import RawCdpBackend

SAFE_HEADERS = {"server", "cf-mitigated", "cf-ray", "content-type", "location"}

async def main():
    async with RawCdpBackend(
        host="538d0837-playwright-browser.local.hass.io", port=9222, scheme="http"
    ) as backend:
        ctx_id = await backend.new_context("exito_cdp_probe")
        try:
            await backend.goto(ctx_id, "https://www.exito.com/", wait_until="load")
            ctx = backend._require_context(ctx_id)
            resps = [
                {
                    "url": r.url,
                    "status": r.status,
                    "headers": {k: v for k, v in r.headers.items() if k.lower() in SAFE_HEADERS},
                }
                for r in ctx.responses if "exito.com" in r.url
            ][:3]
            js = await backend._eval_js(
                ctx,
                "JSON.stringify({readyState: document.readyState, title: document.title, "
                "hasChallenge: Boolean(document.querySelector('iframe[src*=\"challenges.cloudflare.com\"], #challenge-stage, div.cf-turnstile'))})"
            )
            print("RESPONSES:", json.dumps(resps))
            print("PAGE:", js)
        finally:
            await backend.close_context(ctx_id)

asyncio.run(main())
PY
```

---

## 3. Legitimate, Non-Evasive Alternatives (Ranked)

All options below avoid Cloudflare errors completely without anti-bot circumvention, stealth plugins, or automated challenge solving.

### Rank 1 — DIAN UBL 2.1 Electronic Invoice & Existing CSV Importer (`P-1` + `sku_map` Bootstrap)

- **Reliability:** **Very High (100% immune to Cloudflare)**  
- **Effort:** **Low** (foundation already exists on HA disk in `/homeassistant/Mercado/` and `/homeassistant/config/exito/`)
- **Primitives Covered:** **P-1** (`get_orders()`, historical unit prices, real discounts/IVA, `sku_map` & purchase-frequency bootstrap).
- **How It Works:**
  1. **Immediate seed:** Import `/homeassistant/config/exito/purchases.csv`, `/homeassistant/config/exito/exito_items.csv` (normalizing `global_sku` when `sku` is blank), and `/homeassistant/Mercado/mercado_catalog.json` into Grocery Hub's SQLite `GroceryStore` (`orders`, `order_lines`, `price_observations`, `sku_map`).
  2. **Ongoing automated P-1:** In Colombia, Grupo Éxito (and D1, Euro, Vaquita) sends DIAN *Factura Electrónica* **UBL 2.1 XML** attachments (inside `.zip` files) to the buyer's email after every purchase. Refactor `/homeassistant/Mercado/mercado_parse.py` into a read-only IMAP/Gmail receipt watcher (or HA `/config/grocery_hub/inbox/` drop folder) that extracts new UBL 2.1 XML invoices (`cac:InvoiceLine`, `cbc:InvoicedQuantity`, `cbc:LineExtensionAmount`, `cac:Item/cbc:Description`, merchant `NIT`) and writes verified `Order` + `PriceObservation` records with zero web requests to `exito.com`.
- **Gap:** Post-purchase historical prices only; does not supply today's shelf prices (`P-2`), live stock (`P-3`), or delivery fee quotes (`P-5`).

### Rank 2 — User-Assisted Browser Capture (Extension / Bookmarklet → Authenticated HA Webhook) (`P-1`..`P-5`)

- **Reliability:** **High (zero Cloudflare errors)**  
- **Effort:** **Medium** (~150 lines across an HA HTTP view + small Manifest V3 Chrome extension or bookmarklet)
- **Primitives Covered:** **P-1**, **P-2**, **P-3**, **P-5** (and user-initiated **P-4** link/pre-fill inside the owner's own tab).
- **How It Works:**
  1. Add a new authenticated `HomeAssistantView` in `custom_components/grocery_hub/panel/api.py` (alongside `/api/grocery_hub/products`, `/quotes`, etc.):
     - `POST /api/grocery_hub/ingest` (`requires_auth = True`, authenticated via HA Long-Lived Access Token, scrubbed via `core/secrets.py` so zero cookies/tokens/PII are persisted).
     - Accepts structured, read-only payloads: `{ "merchant_id": "exito", "kind": "offers" | "orders" | "simulation", "items": [...] }`, validating schemas and upserting into `GroceryStore` (`skus`, `price_observations`, `orders`, `shipping_quotes`).
  2. In the owner's normal desktop Chrome browser (logged into `www.exito.com` organically):
     - A lightweight **Manifest V3 extension** (or single-click bookmarklet) runs **only when the user browses or clicks "Sync to Grocery Hub"** on `exito.com`.
     - Inside the active `www.exito.com` page context (same origin, genuine human TLS/HTTP2/Cloudflare session), it either reads rendered DOM / `#__NEXT_DATA__` (`account/my-orders/{id}`) or runs user-triggered same-origin `fetch()` calls to VTEX Intelligent Search (`/api/io/_v/api/intelligent-search/product_search/...`) or `/api/checkout/pub/orderForms/simulation` for the owner's current Grocy shopping list, strips personal/cookie fields, and `POST`s the JSON to `https://<ha-host>/api/grocery_hub/ingest`.
- **Why It Works:** Cloudflare sees genuine human browsing in the user's real browser. No headless browser, no cookie export/replay, no `cf_clearance` mismatch, and no Turnstile blocks.

### Rank 3 — Automated D1 + Euro + Vaquita, Manual/Ingest-Only Mode for Éxito (Immediate Pragmatic Split)

- **Reliability:** **High for D1/Euro/Vaquita; Graceful degradation for Éxito**  
- **Effort:** **Very Low**
- **How It Works:**
  1. Wire a capability/mode flag in `ExitoAdapter` / `coordinator.py` (using `CapabilityMode.MANUAL` or disabling automated `exito` background polling in `CONF_ENABLED_MERCHANTS`) so the `01:00–05:00 America/Bogota` scheduled refresh runs autonomously against **D1, Euro, and Vaquita** without tripping `AuthError` repair issues on Éxito every night.
  2. Keep Éxito price history warm via **Rank 1 (DIAN UBL 2.1 XML + `purchases.csv`)** and trigger **Rank 2 (browser capture)** only on-demand before placing an order when comparing Éxito against the other 3 stores.

### Rank 4 — Human-in-the-Loop Interactive Browser Add-on (noVNC / Headful Session)

- **Reliability:** **Medium–Low** (Cloudflare may still re-challenge headless/Dockerized Chrome or expire sessions after `idle_timeout`)  
- **Effort:** **Medium**
- **How It Works:** Replace or supplement headless `538d0837_playwright-browser` with a headful browser container exposing noVNC inside the LAN so the owner can open the UI once, log in, and solve any Cloudflare check manually. Grocery Hub only queries in-page `fetch()` while the session remains unchallenged and halts immediately (`AuthError` notification) on any challenge.
- **Caveat:** `538d0837_playwright-browser` v1.0.15 currently shuts down Chromium after `idle_timeout: 5` minutes (`300s`) and is not exposed to the LAN (`homeassistant.local:9222` refused), making interactive human sign-in awkward compared to Rank 2 (the owner's everyday desktop browser).

### Rank 5 — Official VTEX / Grupo Éxito Partner API or Public Feeds

- **Reliability:** **High if granted, Unlikely for personal use**  
- **Effort:** **External / Non-technical (partner onboarding)**
- **How It Works:** VTEX IO supports authenticated server-to-server catalog/OMS APIs via `X-VTEX-API-AppKey` and `X-VTEX-API-AppToken` (explicitly reserved for merchants/approved B2B integrators) or official affiliate/Google Shopping product feeds if offered publicly without Cloudflare Managed Challenge. Not available to retail shoppers out-of-the-box.

---

## 4. Recommended Path Forward for the Owner

1. **Immediate (Zero Cloudflare Risk):** Seed Grocery Hub's Éxito history from `/homeassistant/config/exito/purchases.csv` + `/homeassistant/Mercado/Mercado.zip` (DIAN UBL 2.1 XMLs) and run automated nightly polling on D1 + Euro + Vaquita (after verifying those 3 merchants live).
2. **Live Éxito Prices & Basket Comparison:** Implement **Rank 2** (`POST /api/grocery_hub/ingest` in `panel/api.py` + a tiny Manifest V3 Chrome extension / bookmarklet) so one click in the owner's real `exito.com` browser tab refreshes live prices, availability, and delivery quotes into HA with zero Cloudflare errors.
3. **All Automated Headless Paths Concluded (`[V]`):** Plain HTTP, `aiohttp` + `exito_cookies.txt`, and headless Chromium CDP (`538d0837_playwright-browser`, `HeadlessChrome/150.0.0.0`) all receive `HTTP 403 Cf-Mitigated: challenge` on `exito.com`. Do not invest further in headless scraping for Éxito; implement **Rank 1 + Rank 2** instead.
