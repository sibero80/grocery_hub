# Merchant Reconnaissance: `vaquitaexpress.com.co` (Supermercados La Vaquita)

- **Merchant ID**: `vaquita`
- **Base URL**: `https://vaquitaexpress.com.co`
- **Coverage**: Valle de Aburrá (Medellín sectors + Envigado, Itagüí, Sabaneta, La Estrella)
- **Recon date**: 2026-12-01
- **Verification key**: `[V]` = verified live or from public static/schema output in this session; `UNVERIFIED` = inferred from Magento 2 schema/UI or requires authentication/cart mutation (not performed in WP0 per INV-2/INV-3).

---

## 1. Platform Fingerprint `[V]`

`vaquitaexpress.com.co` runs **Magento 2** (NOT VTEX), served directly behind **`nginx/1.27.0`** (no Cloudflare/WAF interstitial observed):

- **Theme / Frontend**: Custom child theme `Vaquita/athlete2` (Olegnax `Athlete2` + `Olegnax_MegaMenu` + `Magefan_Blog` + `WeltPixel_GA4`).
- **Search layer**: **Doofinder v5** (`us1-config.doofinder.com/2.x/f3be46a5-0731-4df6-ba82-fe4a3e0950d2.js`, `platform_integration_type: "magento2"`, `zone: "us1"`, `hashid: "26f4af9018e45d861d07f8a2c49c653d"`) + Magento `/graphql` + `/catalogsearch/result/`.
- **Custom delivery/address module**: `Vaquita_ListNeighborhoods` exposing `/rest/V1/domiciles/mine/get-cities` and `/rest/V1/domiciles/mine/get-neighborhoods`.
- **Store config (`/graphql` `storeConfig`/`availableStores`)**: single store view `store_code: "default"`, `store_name: "Español"`, `locale: "es_ES"`, `base_currency_code: "COP"`, `pickupLocations.total_count: 0`.
- **Unauthenticated REST catalog/orders**: locked down (`401` on `GET /rest/V1/products` and `GET /rest/V1/orders`). Public `GET /rest/default/V1/products-render-info` and `GET /rest/V1/directory/countries/CO` return `200`.

---

## 2. Capabilities Summary (P-1 … P-5)

| # | Primitive | Cheapest Reliable Method | Auth Required | Status | Notes |
|---|-----------|--------------------------|---------------|--------|-------|
| P-1 | `get_orders()` | `api` (Magento GraphQL `customer.orders` via Bearer token) | Yes (`generateCustomerToken`) | `UNVERIFIED` live | Schema `[V]`; unauthenticated `customer` query returns `graphql-authorization` error `[V]`. HTML fallback `/sales/order/history/`. |
| P-2 | `search(query, ean?)` | `api` (**Doofinder v5 GET** primary, **Magento GraphQL `products`** fallback/enrichment) | No | `[V]` | Both support free-text & EAN lookup. Both return COP **pesos** (multiply `× 100` for centavos, INV-8). |
| P-3 | `check_availability(items, address)` | `api` (Stateless two-step: `domiciles/mine/get-cities` + `get-neighborhoods` for zone coverage + GraphQL `products.stock_status` / Doofinder `availability`) | No | `[V]` (zone + stock); checkout-level edge cases `UNVERIFIED` | Storewide stock (no regional warehouse split). Address coverage is by **city/sector + neighborhood**, not postal code alone. |
| P-4 | `add_to_cart(items)` | `api` (Magento GraphQL `addProductsToCart` / `addSimpleProductsToCart`) | Yes (customer cart) or guest cart token | `UNVERIFIED` live | Not called per INV-2. Dual-approval + snapshot/restore required in Phase 1. |
| P-5 | `estimate_shipping(items, address)` | `script` / CMS-configured flat model + `UNVERIFIED` Magento `estimate-shipping-methods` | Guest cart (`cartId`) or customer auth for live API | `UNVERIFIED` live API; CMS rules `[V]` | No stateless basket simulation in Magento 2. Live CMS pages conflict on flat fee (`$8.000` vs `$9.000` vs `$10.000` COP); min order `$30.000 COP` on `/domicilios/`. |

---

## 3. P-2 `search(query, ean?)` — Endpoints, Fields & Price Scaling

### 3.1 Primary Method: Doofinder v5 Search API `[V]`

- **Endpoint**: `GET https://us1-search.doofinder.com/5/search`
- **Query params**:
  - `hashid=26f4af9018e45d861d07f8a2c49c653d`
  - `query=<search term or EAN>`
  - `rpp=<results per page>` (tested `rpp=10`, `rpp=5`)
  - `page=<1..N>` (optional)
- **Headers**: realistic desktop `User-Agent`, `Accept: application/json`, `Origin: https://vaquitaexpress.com.co`, `Referer: https://vaquitaexpress.com.co/`.
- **Why primary**: Zero HTTP load on `vaquitaexpress.com.co`, fast JSON, already resolves `brand` as a human-readable string (`"ALQUERIA"`, `"COLANTA"`, `"VAQUITA"`, `"REDBULL"`), and handles EAN searches cleanly.
- **Test results `[V]`**:
  - `query=leche deslactosada 1l` -> `total: 151`, returned 10 items (e.g. `Leche Colanta Deslactosada Semidescremada Bolsa x 1000ml x 6 Unidades`, `gtin: "7702129004985SIX"`, `price: 31950.0`).
  - EAN lookup `query=7702177024041` -> `total: 1`, `gtin: "7702177024041UN"`, `title: "Leche Alqueria 1000Ml Deslactosada Facil"`, `price: 5850.0`, `availability: "in stock"`.
  - Promo SKU lookup `query=9002490100490FOU` -> `price: 32700.0` (`3.27e4`, list price), `sale_price: 26160.0` (promo price), `best_price: 26160.0`, `calculated_discount: 20.0`.
- **Field mapping (`Offer`)**:
  - `sku`: `result["gtin"]` (note: Vaquita appends unit suffixes to the 13-digit EAN, e.g. `UN`, `SIX`, `FOU`, `KG`, `CAJ`, `DUO`, `TRI`, `PAC`)
  - `ean`: strip trailing alpha unit suffix from `gtin` when prefix is 13 digits (e.g. `7702177024041UN` -> `7702177024041`; meat/produce SKUs like `2955650KG` are internal PLUs)
  - `name`: `result["title"]`
  - `brand`: `result["brand"]`
  - `pack_qty` / `pack_unit`: parsed from `title` via `core/units.py`
  - `price`: `result["best_price"]` (or `sale_price` if present, else `price`)
  - `list_price`: `result["price"]` when `sale_price` is present and `< price`
  - `promo`: `bool("sale_price" in result and result["sale_price"] < result["price"])`
  - `url`: `result["link"]`
- **INV-8 Price Scaling `[V]`**: Doofinder returns **COP pesos as JSON floats** (`5850.0`, `26160.0`, `3.27e4`). Convert at the adapter boundary using `int(round(Decimal(str(val)) * 100))` -> centavos (`585000`, `2616000`, `3270000`). Never pass floats downstream.

### 3.2 Secondary / Enrichment Method: Magento 2 GraphQL `[V]`

- **Endpoint**: `POST https://vaquitaexpress.com.co/graphql` (`Content-Type: application/json`)
- **Query**:
  ```graphql
  query SearchProducts($search: String!, $pageSize: Int = 10) {
    products(search: $search, pageSize: $pageSize) {
      total_count
      aggregations {
        attribute_code
        options { value label }
      }
      items {
        id
        sku
        name
        stock_status
        only_x_left_in_stock
        manufacturer
        peso
        measurement
        unidadpum
        pumblobal
        special_price
        url_key
        price_range {
          minimum_price {
            regular_price { value currency }
            final_price { value currency }
            discount { amount_off percent_off }
          }
        }
      }
    }
  }
  ```
- **Exact SKU / EAN lookup `[V]`**:
  - `products(search: "7702177024041")` -> `total_count: 1`, `sku: "7702177024041UN"`.
  - `products(filter: { sku: { eq: "9002490100490FOU" } })` -> `special_price: 26160`, `regular_price.value: 32700`, `final_price.value: 26160`, `discount: { amount_off: 6540, percent_off: 20 }`, `currency: "COP"`.
- **Metadata attributes `[V]`**:
  - `manufacturer`: integer option ID (e.g. `113` -> `"ALQUERIA"`). Resolve in the same call via `aggregations` (`attribute_code == "manufacturer"`) or cache `customAttributeMetadata(attributes: [{attribute_code: "manufacturer", entity_type: "catalog_product"}])` (1,534 brands).
  - `unidadpum`: `5` = Gramo, `12` = Mililitro, `10` = Unidad, `2328` = Metro.
  - `pumblobal`: numeric net quantity string (e.g. `"1000"`, `"1100"`, `"6000"` for a 6×1000ml sixpack!).
  - `measurement`: `2327`=`UN`, `772`=`SIX`, `771`=`FOU`, `3`=`KG`, `4`=`UND`, `2335`=`G`, etc.
- **INV-8 Price Scaling `[V]`**: GraphQL `value` is **COP pesos** (`5850`, `26160`, `32700`). Multiply by `100` for centavos.

### 3.3 HTML / REST Fallbacks `[V]`

- `GET /catalogsearch/result/?q=...`: embeds `WeltPixel_GA4` `var dl4Objects = [...]` JSON with `item_name`, `item_id` (SKU), `price` (COP pesos), `item_brand`, `item_category`, plus HTML `data-price-amount` / `data-price-type="finalPrice"|"oldPrice"`.
- `GET /rest/default/V1/products-render-info?searchCriteria[pageSize]=3&storeId=1&currencyCode=COP`: public Magento catalog render endpoint returning `price_info`, `is_salable`, `id`, `name`, `url` (no `sku` or `brand` field at top level).

---

## 4. Address Handling, P-3 `check_availability`, and P-5 `estimate_shipping`

### 4.1 How Address & Coverage Work (`Vaquita_ListNeighborhoods`) `[V]`

Unlike VTEX stores, `vaquitaexpress.com.co` does **not** use postal codes (such as `050021`) to select a store or regionalize catalog prices. Instead:

1. **Zones / Cities (`POST /rest/V1/domiciles/mine/get-cities`) `[V]`**: Returns 12 supported Valle de Aburrá zones:
   - `1`: Municipio de Envigado
   - `2`: Municipio de Itagüí
   - `3`: Municipio de la Estrella
   - `4`: Municipio de Sabaneta
   - `5`–`12`: Medellín sectors (`Sector Belén`, `Sector Estadio`, `Sector Guayabal`, `Sector La América`, `Sector Las Palmas`, `Sector Laureles`, `Sector Poblado`, `Sector Robledo`).
   - Note: `/tiendas/` lists 8 physical branches including Bello and Caldas, which are **not** present in `get-cities` (no home-delivery zone listed for them).
2. **Neighborhoods (`POST /rest/V1/domiciles/mine/get-neighborhoods`) `[V]`**:
   - Payload: `{"cityId": "5"}` -> JSON array of `{neighborhood_id, default_name}` (e.g. Belén has 21 neighborhoods; Poblado `cityId: "11"` has 24 entries including two blank names `""` for IDs `150`, `151`).
   - Unknown/uncovered `cityId` (`{"cityId": "999"}`) returns `[]` (`200 OK`).
3. **Checkout Address Binding `[V]`**: Static mixin `Vaquita_ListNeighborhoods/js/action/set-shipping-information-mixin.min.js` copies `customAttributes[attribute_code === "neighborhoods"]` into `shippingAddress.extension_attributes.neighborhoods` before calling Magento's checkout shipping-information API.
4. **Colombian Regions (`GET /rest/V1/directory/countries/CO` & GraphQL `country(id: "CO")`) `[V]`**: `Antioquia` has `region_id: 486`, `code: "Antioquia"`.

### 4.2 P-3 `check_availability(items, address)` — Deliverability Signal

1. **Zone coverage check (`[V]`, stateless)**: Match the owner's configured city/sector and neighborhood against `get-cities` + `get-neighborhoods` (cached aggressively, e.g., 24h+). If the owner's address is outside the 12 supported zones / neighborhoods (e.g. Bogotá, Bello, Caldas, or unmatched neighborhood), return `Availability(deliverable=False, reason="outside_coverage_zone")` for all items without touching any cart.
2. **SKU stock check (`[V]`, stateless)**: Query GraphQL `products(filter: { sku: { in: [...] } })` for `stock_status` (`"IN_STOCK"` vs `"OUT_OF_STOCK"`) and `only_x_left_in_stock` (or Doofinder `availability == "in stock"`).
3. **Caveat (`UNVERIFIED`)**: Because we did not mutate a cart (INV-2), we could not verify live whether specific SKUs (e.g. cold-chain / oversized items) have per-neighborhood delivery restrictions at `setShippingAddressesOnCart` / `estimate-shipping-methods`. No per-neighborhood SKU restriction logic was found in `Vaquita_ListNeighborhoods` frontend JS or PDP HTML.

### 4.3 P-5 `estimate_shipping(items, address)` — Fees, ETAs & Thresholds

- **Stateless simulation API**: **None exists in standard Magento 2** (unlike VTEX `orderForms/simulation`). Magento 2's `POST /rest/V1/guest-carts/{cartId}/estimate-shipping-methods` and GraphQL `shipping_addresses.available_shipping_methods` require a cart with ≥1 item. Not called in WP0 per INV-2 (`UNVERIFIED` live).
- **Published CMS rules `[V]` (note conflicting figures across Vaquita's own pages)**:
  - `https://vaquitaexpress.com.co/domicilios/` (dedicated coverage page):
    - **Delivery fee**: **`$8.000 COP`** (`800000` centavos) flat ("Todas las entregas a domicilio tienen un costo de $8.000").
    - **Minimum order**: **`$30.000 COP`** (`3000000` centavos).
    - **ETA**: `< 12 hours`; orders before `1:00 PM` delivered same day, after `1:00 PM` next day.
  - `https://vaquitaexpress.com.co/preguntas-frecuentes/`:
    - **Delivery fee**: **`$9.000 COP`** IVA included; `24 horas` (cutoff `11:00 a.m.`).
  - `https://vaquitaexpress.com.co/terminos-condiciones/`:
    - **Delivery fee**: **`$10.000 COP`** IVA included; up to `24 horas`; "compra mínima según la zona de cobertura"; notes an expired newsletter coupon (`$80.000` min, Mar–Apr 2024) and occasional Thursday free-shipping promos (`"si el jueves hay domicilio gratis"`), plus bag charges (`bolsas`).
- **Recommendation for WP2**: Configure fee/min-order conservatively in adapter config or verify the exact live rate once in WP2 using a gated `GROCERY_LIVE_CART=1` test (`estimate-shipping-methods` on an isolated guest cart or snapshot/restored cart). Store `free_over = None` (no standing free-shipping threshold).

---

## 5. P-1 `get_orders()` & Authentication

### 5.1 Auth Endpoints Discovered Publicly `[V]`

| Method | Endpoint | Details |
|--------|----------|---------|
| **GraphQL (preferred `api`)** | `POST /graphql` | `mutation { generateCustomerToken(email: "<email>", password: "<password>") { token } }`; pass Bearer token on `customer` / `customerCart` queries. |
| **REST** | `POST /rest/V1/integration/customer/token` | JSON body with `username` and `password` fields -> returns Bearer token string. |
| **Web form / AJAX** | `POST /customer/account/loginPost/` or `/customer/ajax/login` | Form fields: `form_key`, `login[username]`, `login[password]`, `persistent_remember_me` (`PHPSESSID` cookie). |

- **CAPTCHA / MFA `[V]`**: Public `/customer/account/login/` shows **no reCAPTCHA, no OAuth/social login, and no SMS/OTP**. `window.checkout.captcha.user_login` configures Magento's built-in image CAPTCHA with `isRequired: false` initially (`refreshUrl: /captcha/refresh/`), which Magento enables after repeated failed logins — **enforce INV-5 strictly (max 2 failed logins, escalate immediately if `captcha` appears)**.

### 5.2 Order History (`P-1`)

- **Primary (`api`, `UNVERIFIED` live)**: Authenticated GraphQL query:
  ```graphql
  query GetOrders($pageSize: Int = 20, $currentPage: Int = 1) {
    customer {
      orders(pageSize: $pageSize, currentPage: $currentPage) {
        total_count
        page_info { current_page total_pages }
        items {
          id number order_date status carrier shipping_method
          total { grand_total { value currency } total_shipping { value currency } }
          items {
            product_name product_sku product_type product_url_key
            quantity_ordered quantity_invoiced quantity_shipped quantity_canceled
            product_sale_price { value currency }
            discounts { amount { value currency } label }
          }
        }
      }
    }
  }
  ```
  *(All fields verified in GraphQL introspection `[V]`; unauthenticated query returns `"The current customer isn't authorized."` `[V]`.)*
- **Note on SKUs vs EANs**: `product_sku` in Vaquita's catalog is `<13-digit EAN><UNIT_SUFFIX>` (e.g. `7702177024041UN`), so stripping the trailing suffix recovers EANs for Grocy matching directly from order history.
- **Fallbacks**: `GET /rest/V1/orders` (returned `401` unauthenticated `[V]`; may require admin/integration ACL rather than customer token — `UNVERIFIED`) and HTML `GET /sales/order/history/` (`UNVERIFIED`).

---

## 6. Rate Limiting, WAF, `robots.txt` & Terms `[V]`

- **Observed behavior**: Across ~22 sequential single-threaded requests spaced `>=5s` apart with a desktop `User-Agent`, **0 rate-limit headers (`X-RateLimit-*`/`Retry-After`), 0 HTTP 429s, 0 captchas, and 0 WAF blocks** occurred.
- **Latency note**: Cached static/GraphQL/Doofinder endpoints respond in `<1–2s`; uncached Magento PHP routes (`/checkout/cart/`, `/rest/V1/domiciles/mine/get-neighborhoods` on first hit) can occasionally take `10–25s`. Use `>=25s` HTTP timeout in the adapter.
- **`robots.txt`**: Standard Magento 2 disallow rules (`/checkout/`, `/customer/`, `/catalogsearch/`, `/terminos-condiciones`, etc.) for crawlers; `Sitemap: https://vaquitaexpress.com.co/sitemap/sitemap.xml`.
- **Policy (§10)**: Keep default `RateLimiter` settings (`concurrency=1`, `4s ± 50%` jitter, persistent desktop `User-Agent`, daily cap `1000`, circuit breaker on 5 failures / any captcha or 429). Prefer **Doofinder** for P-2 search to minimize load on `vaquitaexpress.com.co`.

---

## 7. Checkout / Payment Denylist (`research/vaquita/denylist.txt`) `[V]`

Covers Magento 2 checkout UI, REST payment/order endpoints, payment gateways (`paypal`, `braintree`, `amazon_payment`, `klarna`, plus Colombian gateways `placetopay`, `payu`, `wompi`, `mercadopago`, `epayco`, `pse.com.co`), and GraphQL order/payment mutations (`placeOrder`, `setPaymentMethodOnCart`, `create*Token`), while **sparing** read-only `/checkout/cart/`, `/rest/V1/domiciles/*`, `/rest/V1/orders`, `/graphql`, and search. Verified against `core/invariants.py::load_denylist_file()` and `matches_denylist()`.

---

## 8. Scrubbed Samples (`research/vaquita/samples/`)

| File | Contents |
|------|----------|
| `01_graphql_store_and_regions.json` | Store config, CO region IDs (`Antioquia=486`), `pickupLocations` (`0`) |
| `02_graphql_search_leche_deslactosada_1l.json` | GraphQL search for `"leche deslactosada 1l"` (top 5 items, PUM & price fields) |
| `03_graphql_ean_and_promo_sku.json` | GraphQL EAN search (`7702177024041`) + discounted SKU (`9002490100490FOU`) |
| `04_graphql_aggregations_brands.json` | GraphQL `manufacturer` & `category_id` aggregations + `out_of_stock` canary |
| `05_graphql_cart_schema_and_pum_metadata.json` | Introspected `Cart`, `ShippingCartAddress`, `AvailableShippingMethod`, `CustomerOrders`, `unidadpum`/`measurement` |
| `06_doofinder_search_leche_deslactosada_1l.json` | Doofinder v5 search results & schema for `"leche deslactosada 1l"` |
| `07_doofinder_ean_and_promo.json` | Doofinder EAN (`7702177024041`) + promo (`sale_price`, `calculated_discount`) |
| `08_domiciles_cities_and_neighborhoods.json` | `get-cities` (12 zones) + `get-neighborhoods` (`cityId=5` Belén, `cityId=11` Poblado, `cityId=999` empty) |
| `09_catalogsearch_dl4objects_sample.json` | `/catalogsearch/result/` GA4 `dl4Objects` items (10-item sample) |
| `10_unauth_errors_rest_and_graphql.json` | Unauthenticated `401` / `graphql-authorization` responses (headers/cookies scrubbed) |
| `titles.json` | **123** unique real Spanish grocery product titles from homepage & search results (for WP3 `units.py`) |

---

## 9. Open Questions (for WP2 / Owner)

1. **Owner's zone & neighborhood**: Confirm which `city_id` (1..12) and `neighborhood_id` from `domiciles/mine/get-cities` / `get-neighborhoods` corresponds to the owner's delivery address (config only, never committed).
2. **Live shipping fee reconciliation**: CMS pages disagree (`$8.000` vs `$9.000` vs `$10.000` COP); verify exact fee + minimum order via `estimate-shipping-methods` once in WP2 under `GROCERY_LIVE_CART=1`.
3. **`generateCustomerToken` vs customer `customer.orders` ACL**: Verify in WP2 live test (`GROCERY_LIVE=1`) that a standard customer Bearer token from `generateCustomerToken` can read `customer { orders }` cleanly without triggering Magento CAPTCHA.
