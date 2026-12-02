# Grocy Add-on & API Discovery (WP-G0)

> **Audit mode**: Strictly read-only via the Home Assistant OpenCode add-on (`home-assistant-read-only` agent).  
> **Scope boundary**: The read-only OpenCode profile has no shell/HTTP client and deliberately refuses `/config/.storage/core.config_entries` and `/addon_configs`. Therefore, live HTTP calls to Grocy could not be executed directly, and `api_url` / `api_key` values were never read or printed. Facts from Supervisor metadata, `shopping_list_with_grocy` integration source, and live HA entity attributes are marked **Verified**; items inferred or requiring a live HTTP call from HA Core are marked **`UNVERIFIED`**.

---

## 1. Installed Components

| Component | Kind | Slug / Domain | Version | State | Notes |
|---|---|---|---|---|---|
| Grocy | Supervisor Add-on | `a0d7b954_grocy` (Community Apps) | `0.26.5` | `started` | `ssl: false`, `grocy_ingress_user` set |
| Grocy MCP Server | Supervisor Add-on | `056f8915_grocy-mcp` | `0.2.0` | `started` | Separate client on port `9193` (for Assist/LLM) |
| Shopping List with Grocy | HACS custom integration | `shopping_list_with_grocy` | `0.29.2` | loaded | Polls Grocy every 30s (`api/system/db-changed-time`) |
| Official HA `grocy` integration | Core integration | `grocy` | — | **Not installed** | `grocy.*` services are absent |

---

## 2. Reachability from HA Core & API Key Configuration

### 2.1 Internal Hostname vs. Ingress

- **Ingress (browser UI only)**: `grocy_ingress_user` is configured on `a0d7b954_grocy`, enabling the HA sidebar panel via `/api/hassio_ingress/...`. Ingress uses HA session cookies and is **not** usable for programmatic REST API clients.
- **Direct HTTP API (used by integrations)**:
  - Verified from `/config/custom_components/shopping_list_with_grocy/apis/shopping_list_with_grocy.py`: the integration calls `{api_url.rstrip("/")}/{endpoint}` directly over HTTP/HTTPS (no ingress cookie/token logic).
  - Add-on `ssl` option is `false` (plain HTTP internally).
  - **Expected internal URL from HA Core**: `http://a0d7b954-grocy` (or `http://a0d7b954-grocy.local.hass.io`, port `80` inferred from Community Apps Grocy add-on with `ssl: false`) — **`UNVERIFIED`** (actual configured `api_url` in `core.config_entries` and add-on published LAN ports were not readable in the read-only OpenCode profile).
  - **Guidance for `core/grocy_client.py` & `config_flow.py`**: Make `grocy_url` and `grocy_api_key` (plus `verify_ssl`) explicit config options (`specs.md` §11), defaulting/suggesting `http://a0d7b954-grocy` or user-supplied LAN URL.

### 2.2 API Key Configuration (Zero Secrets)

- **HTTP authentication header**: `GROCY-API-KEY: <api_key>` (verified in `shopping_list_with_grocy.py`, alongside `accept: application/json` and `cache-control: no-cache`). Never passed in the URL query string.
- **Where keys are managed**:
  - In Grocy UI: **Manage API keys** (stored inside Grocy's SQLite DB `/data/data/grocy.db`).
  - In existing HA integration (`shopping_list_with_grocy`): stored in HA config entry (`core.config_entries`) under keys `api_url`, `api_key`, `verify_ssl`.
  - In `grocery_hub`: store `grocy_api_key` in the HA config entry / secrets loader (`RedactedSecret`), never log or expose in diagnostics.

---

## 3. Observed Grocy Database State & Endpoint Schemas

> **Sample provenance**: Because direct HTTP `curl` was unavailable to the read-only OpenCode agent, samples in `research/grocy/samples/` were reconstructed and scrubbed from live `shopping_list_with_grocy` entity attributes and the integration's parser source. Any fields not mapped by `shopping_list_with_grocy` (and endpoints it does not call) are explicitly tagged **`UNVERIFIED`**.

Current Grocy instance state (verified via HA entities):
- **3 products** exist (`id: 4`, `id: 7`, and one more), all with `qty_in_stock: 0`.
- **1 shopping list** (`id: 1`) with 1 open item.
- **Quantity units** include Spanish names (`8: "Caja"`, `10: "Unidad"`, `11: "Gramo"`), with unit conversions via `/api/objects/quantity_unit_conversions`.
- **Userfields**: All 3 products currently have `"userfields": {}` (empty). None of Grocery Hub's §11 userfields (`brand`, `variant`, `size_text`, `preferred_merchants`, `allow_substitutes`, `watch_price`) exist/are populated yet.

### Endpoint Summary

| Endpoint | Sample File | Status | Notes |
|---|---|---|---|
| `GET /api/objects/products` | [products.json](samples/products.json) | **Verified (mapped subset)**; full Grocy columns `UNVERIFIED` | Includes `id`, `name`, `parent_product_id`, `location_id`, `product_group_id`, `qu_id_purchase`, `qu_id_stock`, `qu_id_consume`, `qu_id_price`, `min_stock_amount`, `quick_consume_amount`, `default_best_before_days*`, `userfields` (`{}`). |
| `GET /api/objects/quantity_units` | [quantity_units.json](samples/quantity_units.json) | **Verified (mapped subset)**; `name_plural`/etc. `UNVERIFIED` | Observed `id`, `name` (`Caja`, `Unidad`, `Gramo`). Also note `/api/objects/quantity_unit_conversions` is used for purchase→stock factors. |
| `GET /api/stock` / `GET /api/objects/stock` | [stock.json](samples/stock.json) | **Partially Verified** (`/api/objects/stock` mapped fields) | Integration reads `api/objects/stock` (`product_id`, `amount`, `open`). Note `/api/stock` (aggregated volatile stock endpoint with `amount_aggregated`, `best_before_date`, `product` object) vs `/api/objects/stock` (raw stock rows) — exact `/api/stock` response shape is `UNVERIFIED`. |
| `GET /api/objects/shopping_list` | [shopping_list.json](samples/shopping_list.json) | **Verified (mapped subset)** | Observed `id`, `product_id`, `shopping_list_id`, `amount`, `note`, `done`, `row_created_timestamp`. |
| `GET /api/objects/product_barcodes` | [product_barcodes.json](samples/product_barcodes.json) | **`UNVERIFIED`** | Not called by `shopping_list_with_grocy`; sample file marks status `UNVERIFIED` and records standard Grocy fields to verify live (`id`, `product_id`, `barcode`, `qu_id`, `amount`, `shopping_location_id`, `last_price`, `note`). |
| `GET /api/userfields/products/<id>` | [userfields_product.json](samples/userfields_product.json) | **`UNVERIFIED`** | Not called by `shopping_list_with_grocy` (which reads `product.userfields` inline from `/api/objects/products`). Live products all have `userfields: {}`. Note `/api/objects/userfields` manages userfield definitions (`entity`, `name`, `caption`, `type`, `config`) while `/api/userfields/products/<id>` returns `{field_name: value}` — exact live response `UNVERIFIED`. |

---

## 4. Open / Unverified Items (`UNVERIFIED`)

1. **`UNVERIFIED`**: Exact `api_url` configured in `shopping_list_with_grocy` and whether `a0d7b954-grocy:80` is reachable directly from HA Core without LAN port mapping.
2. **`UNVERIFIED`**: Live raw JSON payloads from `GET /api/stock`, `GET /api/objects/product_barcodes`, `GET /api/objects/userfields`, and `GET /api/userfields/products/<id>` (requires running `curl -H "GROCY-API-KEY: ..." http://a0d7b954-grocy/api/...` from HA Core or an SSH/full-profile session).
3. **`UNVERIFIED`**: Whether any Grocy userfield *definitions* exist in Grocy UI (**Manage → Userfields**) even though all product `userfields` dicts are `{}`.
