# Tiendas D1 (`d1.com.co`) — WP0 Reconnaissance

**Status**: Complete for unauthenticated/public primitives (`P-2`, `P-3`, `P-5`, address/region discovery, auth discovery); authenticated flows (`P-1`, `P-4`, live login) marked `UNVERIFIED` per WP0 safety rules (no live logins, no cart mutation, no checkout calls).
**Last checked**: 2026-12-01 (polite single-threaded requests, `>=5s` interval, desktop Chrome User-Agent).

---

## 1. Platform Fingerprint `[V]`

- **Canonical storefront**: `https://www.d1.com.co/` (`https://d1.com.co/` redirects to `https://www.d1.com.co/`, `HTTP 200`).
- **Subdomains tested**:
  - `https://domi.tiendasd1.com/`: DNS `Name or service not known` (`[V]`).
  - `https://domicilios.tiendasd1.com/`: redirects to `https://www.d1.com.co/` (`HTTP 200`) (`[V]`).
- **Platform**: **VTEX IO** (`[V]`)
  - Headers: `X-Vtex-Router-Version: 9.24.0`, `X-VTEX-Janus-Router-Backend-App: io-production-vstore-non-critical-1d-s9b`, `X-Vtex-Io-Cluster-Id: prod-dj-iostore-eks-use1d-s9b`, `x-vtex-product: store`, `x-vtex-renderer: render@8`.
  - HTML meta: `<meta name="generator" content="vtex.render-server@8.182.0">`.
  - VTEX account name: **`d1tiendas`** (CDN hosts `d1tiendas.vtexassets.com`, `d1tiendas.vteximg.com.br`; `catalogProvider: vrn:vtex.catalog-api-proxy:-:d1tiendas:master:...`).
  - Custom VTEX IO storefront apps observed: `d1tiendas.shipping-coverage@0.0.123`, `d1tiendas.commons-components@1.0.168`, `d1tiendas.shopping-list@0.0.86`, `d1tiendas.pixel@0.0.27`.
- **CDN / WAF**: Amazon CloudFront (`Via: 1.1 ...cloudfront.net`, `X-Amz-Cf-Pop: BOG51-P3`). No Cloudflare or bot-challenge block observed on any public endpoint (`[V]`).
- **`robots.txt`** (`[V]`, saved in `samples/robots.txt`): Disallows `/account/*`, `/login/*`, `/checkout/*`, `/busca/*`, `/quick-view/*`, `/espiar/*`, `/buscapagina/*`, and query params such as `*initialMap=`, `*map=`, `*sc=`, `*workspace=`. Per `specs.md` §16, the integration operates strictly as a personal-use client with minimal footprint (§10).

---

## 2. Primitive Summary (P-1 … P-5)

| # | Primitive | Cheapest Reliable Method | Auth Required? | Status |
|---|-----------|--------------------------|----------------|--------|
| P-1 | `get_orders()` | `api` (`GET /api/oms/user/orders`, `/api/oms/user/orders/{id}`) | Yes (`401` unauthenticated `[V]`; cookie `UNVERIFIED`) | `UNVERIFIED` live payload |
| P-2 | `search(query, ean?)` | `api` (`GET /api/io/_v/api/intelligent-search/product_search/`, fallback `/api/catalog_system/pub/products/search`) | No (`[V]`) | `[V]` |
| P-3 | `check_availability(items, address)` | `api` (stateless `POST /api/checkout/pub/orderForms/simulation?sc=1` with `geoCoordinates`) | No (`[V]`) | `[V]` (incl. live `cannotBeDelivered` proof) |
| P-4 | `add_to_cart(items)` | `api` (`POST /api/checkout/pub/orderForm/{id}/items`, gated by INV-2 dual approval) | Session cookie (`orderForm` / user session) | `UNVERIFIED` live mutation |
| P-5 | `estimate_shipping(items, address)` | `api` (stateless `POST /api/checkout/pub/orderForms/simulation?sc=1` with `geoCoordinates`) | No (`[V]`) | `[V]` |

---

## 3. Address, Regionalization & Store/Polygon Handling `[V]`

Tiendas D1 operates **hyper-local dark-store / polygon fulfillment** via VTEX white-label sellers (e.g., `d1ats12109cc` for `Medellin-Sur`, `d1bon11808cc` for `Bogota 7agosto`, plus `d1nacional`).

### Key findings & quirks
1. **Postal code alone is NOT sufficient (`[V]`)**:
   - `GET /api/checkout/pub/regions?country=COL&postalCode=050021` returned `[{"id": "v2.1BB18CE648B5111D0933734ED83EC783", "sellers": []}]` (empty `sellers`).
2. **Coordinates (`[lng, lat]`) resolve the active polygon seller (`[V]`)**:
   - `GET /api/checkout/pub/regions?country=COL&geoCoordinates=-75.5705%3B6.2107` (El Poblado, Medellín `050021`; note VTEX order is **`[longitude, latitude]`**) returned:
     ```json
     [
       {
         "id": "v2.FF65D8CA140747F31A8FAC1FFA98C091",
         "sellers": [
           {"id": "d1ats12109cc", "name": "d1ats12109cc", "logo": ""},
           {"id": "d1nacional", "name": "d1nacional", "logo": ""}
         ]
       }
     ]
     ```
3. **Storefront coverage flow (`d1tiendas.shipping-coverage@0.0.123`) (`[V]`)**:
   - UI geocodes via `/_services/location/autocomplete`, `/_services/location/place/{placeId}`, and `/_services/location/geocode/{lat},{lng}`.
   - Calls `POST /_v/private/segment/simulation/{orderFormId}` with `{"address": {..., "geoCoordinates": [lng, lat]}, "sc": "1"}` to check coverage (`shippingMethods`, `availabilityExpress`, `availabilityProgramado`, `sellers[].storeId`, `bagSku`), and `POST /_v/private/segment/{orderFormId}` to persist address to the session.
   - Note: `POST /api/delivery-promises-bff/availability/delivery?an=d1tiendas&sc=1` returned `{"unavailableItemIds": ["717", "677"]}` when called directly without full storefront session/segment state, so **do not use it**; use `orderForms/simulation` instead.

**Recommendation for WP2 adapter**: Require `(postal_code, lat, lng)` in the owner's D1 `Address` config (at least `geoCoordinates: [lng, lat]`), resolve `regionId` once per address via `GET /api/checkout/pub/regions?country=COL&geoCoordinates={lng};{lat}`, and pass `geoCoordinates` directly to stateless `orderForms/simulation`.

---

## 4. P-2: `search(query, ean?)` `[V]`

### Endpoints
1. **Primary — VTEX Intelligent Search (`[V]`)**:
   - `GET https://www.d1.com.co/api/io/_v/api/intelligent-search/product_search/?query={term}&count={limit}&locale=es-CO[&regionId={regionId}]`
   - Passing `&regionId={regionId}` from `/api/checkout/pub/regions` actively filters regional catalog availability (`"leche deslactosada 1l"` dropped from `recordsFiltered: 45` unregionalized to `recordsFiltered: 35` regionalized for Medellín `050021`, removing undeliverable SKU `717`).
   - Note: `/api/io/_v/api/intelligent-search/product_search/region-id/{regionId}?query=...` also returns `200`, while `?regionId=...` was directly verified to filter out `717`.
2. **Fallback — VTEX Legacy Catalog Search (`[V]`)**:
   - `GET https://www.d1.com.co/api/catalog_system/pub/products/search?ft={term}&_from=0&_to=19`
3. **EAN / Barcode Lookup (`[V]`)**:
   - Intelligent Search: `GET /api/io/_v/api/intelligent-search/product_search/?query={ean}&locale=es-CO` (verified with EAN `7703032107572` -> 1 exact hit: SKU `677`).
   - Legacy Catalog: `GET /api/catalog_system/pub/products/search?fq=alternateIds_Ean:{ean}` (verified with EAN `7703032107572` -> 1 exact hit: SKU `677`).

### Response Fields & Normalization (INV-8 Critical!)
- **Price scaling (`[V]`)**:
  - **Search APIs return COP pesos** (`int` or `float`, e.g., `3750`, `3950`, `3950.0`) in `priceRange.sellingPrice.{lowPrice,highPrice}`, `priceRange.listPrice.{lowPrice,highPrice}`, `items[].sellers[].commertialOffer.{Price,ListPrice,spotPrice,PriceWithoutDiscount}`.
  - **Multiply by `100` at the adapter boundary** to produce `Money` (centavos COP, `int`).
  - By contrast, `/api/checkout/pub/orderForms/simulation` and `addToCartLink` (`price=395000`) use **COP centavos (×100)**. Never confuse the two scales!
- **SKU & IDs (`[V]`)**:
  - `items[].itemId` (VTEX SKU ID, e.g. `"677"` — pass this to `orderForms/simulation`).
  - `productId`, `productReference` / `items[].referenceId[].Value` (D1 internal material code, e.g. `"12001742"`).
  - `items[].ean` (EAN-13 string, e.g. `"7703032107572"`).
  - `link` (product path e.g. `/leche-deslac-tetrapak-uht-latti-900ml-12000245/p`).
- **Brand & Pack Size (`[V]`)**:
  - `brand` (e.g. `"LATTI"`).
  - Pack size is in `productName` (e.g. `"Leche Deslactosada Descremada Tetrapak 900 Ml"`) AND in `specificationGroups` where `name == "PUM"` (`"Unidad De Medida": ["Ml"]`, `"Valor de Medida": ["900"]`).
  - **Gotcha**: `items[].measurementUnit` is `"un"` and `unitMultiplier` is `1` across D1 grocery items — parse pack size from `productName` and/or PUM specs, not `measurementUnit`.
  - Quantity cap metadata: `specificationGroups` `name == "Pedido"` -> `"Máximo por Orden"` (e.g. `"2"`), though simulation at `qty=30` succeeded without error.
- **Promo / List Price (`[V]`)**:
  - `commertialOffer.Price`, `commertialOffer.ListPrice`, `commertialOffer.discountHighlights[]`, `commertialOffer.teasers[]`.
  - Promo flag: `Price < ListPrice or bool(discountHighlights) or bool(teasers)`. (In 77 sampled D1 items, `Price == ListPrice` and highlight/teaser arrays were empty, matching D1's everyday-low-price model.)
- **Search Availability Caveat (`[V]`)**:
  - Unregionalized (and even `?regionId=` search) reports `"sellerId": "1"` (`"Tiendas D1"`) with placeholder `"AvailableQuantity": 10000`. Always run P-3 simulation before treating an item as deliverable.

---

## 5. P-3: `check_availability(items, address)` `[V]`

- **Endpoint (stateless, zero cart mutation)**:
  `POST https://www.d1.com.co/api/checkout/pub/orderForms/simulation?sc=1`
- **Request body**:
  ```json
  {
    "items": [
      {"id": "717", "quantity": 1, "seller": "1"},
      {"id": "677", "quantity": 1, "seller": "1"}
    ],
    "country": "COL",
    "postalCode": "050021",
    "geoCoordinates": [-75.5705, 6.2107]
  }
  ```
  VTEX automatically resolves `sellerChain: ["1", "<polygon_seller>"]` (e.g. `["1", "d1ats12109cc"]` in Medellín-Sur, `["1", "d1bon11808cc"]` in Bogotá 7 de Agosto). Multiple candidate SKUs can be batched in one `POST`.
- **Deliverability signal (`[V]`)**:
  - **Deliverable**: `items[i].availability == "available"` AND `logisticsInfo[i].slas` is non-empty.
  - **Undeliverable**: `items[i].availability != "available"` (specifically `"cannotBeDelivered"`, or `"withoutStock"`/`"unavailable"`) AND `logisticsInfo[i].slas == []`; `messages[]` also contains `{"code": "cannotBeDelivered", "text": "El ítem ... no pudo ser enviado para las coordenadas seleccionadas", "status": "error", "fields": {"itemIndex": "0", ...}}`.
- **Verified live contrast (`[V]`)**:
  - Medellín `050021` (`[-75.5705, 6.2107]`, `Medellin-Sur`): SKU `717` (`Leche Deslactosada Tetrapak UHT Latti 900 Ml`) -> `availability: "cannotBeDelivered"` (even though unregionalized search showed `AvailableQuantity: 10000`); SKU `677` -> `availability: "available"`.
  - Bogotá `110111` (`[-74.0556, 4.6767]`, `Bogota 7agosto`): Both `717` and `677` -> `availability: "available"`.

---

## 6. P-5: `estimate_shipping(items, address)` `[V]`

- **Endpoint**: Same stateless `POST https://www.d1.com.co/api/checkout/pub/orderForms/simulation?sc=1`.
- **Fields (`[V]`)**:
  - `logisticsInfo[].slas[]`: `id` (`"Entrega Programada"`), `deliveryChannel` (`"delivery"`), `price` (**centavos COP**), `shippingEstimate` (`"1bd"` / `"1d"`), `shippingEstimateDate` (ISO-8601 `-05:00`), `polygonName`, `availableDeliveryWindows[]`.
  - `minimumOrderValue`: observed `0` in simulation responses (`[V]`).
  - `totals`: `[{"id": "Items", "value": <centavos>}]`.
- **Observed shipping fees & thresholds (`[V]`)**:
  - **Medellín (`050021`, `Medellin-Sur`)**: `Entrega Programada` = `1580000` centavos (**$15.800 COP**), `shippingEstimate: "1bd"`. Tested across 3 basket sizes (`qty=2` = $7.900 COP, `qty=15` = $59.250 COP, `qty=30` = $118.500 COP): fee stayed flat at **$15.800 COP** with `ratesAndBenefitsData: null` (no free-shipping threshold observed).
  - **Bogotá (`110111`, `Bogota 7agosto`)**: `Entrega Programada` = `675000` centavos (**$6.750 COP**), `shippingEstimate: "1d"`.
  - Note from `/_v/private/segment/simulation/{orderFormId}` (`[V]`): Medellín pin returned `"shippingMethods": ["programado"], "availabilityExpress": false, "availabilityProgramado": true, "bagSku": "1243"`. Express delivery availability/fees and any logged-in free-shipping promotions are `UNVERIFIED`.

---

## 7. P-1 (`get_orders`), P-4 (`add_to_cart`) & Authentication

- **Auth discovery (`[V]` public endpoint)**:
  - `GET https://www.d1.com.co/api/vtexid/pub/authentication/start` returned `200 OK`:
    - `showClassicAuthentication: true` (email + password)
    - `showAccessKeyAuthentication: true` (email OTP / access key)
    - `showPasskeyAuthentication: false`
    - `oauthProviders: [{"providerName": "Google", "className": "google-plus", "expectedContext": []}]`
    - `samlProviders: []`
  - **Status `UNVERIFIED`**: Which auth method the owner's account uses (classic vs access-key OTP vs Google OAuth) and exact cookie name (`VtexIdclientAutCookie_d1tiendas` `[H]`). If OTP or Google OAuth is required, use the `RawCdpBackend` session-broker pattern (§6.4) so the owner authenticates interactively once and session cookies are persisted under `<config>/grocery_hub/sessions/d1.json` (`0600`).
- **P-1 (`get_orders`) — `UNVERIFIED` live**:
  - `GET https://www.d1.com.co/api/oms/user/orders` returned `HTTP 401 Unauthorized` unauthenticated (`[V]`), confirming standard VTEX OMS exists.
  - Expected endpoints (`UNVERIFIED` live): `GET /api/oms/user/orders?page=1&per_page=15` and `GET /api/oms/user/orders/{orderId}`. Pagination, SKU/EAN presence in line items, and price scaling (`×100` centavos in VTEX OMS `[H]`) must be verified in WP2 with a live authenticated session.
- **P-4 (`add_to_cart`) — `UNVERIFIED` live**:
  - `GET https://www.d1.com.co/api/checkout/pub/orderForm` returned `200 OK` (`[V]`) with an anonymous empty `orderForm` (`salesChannel: "1"`, 32-char `orderFormId`).
  - Storefront bundles use `POST /api/checkout/pub/orderForm/{orderFormId}/items`, `POST /api/checkout/pub/orderForm/{orderFormId}/items/update`, and `POST /api/checkout/pub/orderForm/{orderFormId}/attachments/shippingData`.
  - Per INV-2, `read_cart()` / `snapshot_cart()` may read `orderForm`, while `add_to_cart` / `restore_cart` require explicit dual approval (Phase 1) and live test gating (`GROCERY_LIVE_CART=1`).

---

## 8. Rate Limits & Safety (`[V]` conservative observation)

- ~20 sequential public requests at `>=5s` spacing with desktop Chrome UA returned `200 OK` (and expected `401` on `/api/oms/user/orders`), zero `429`/`403`/captchas/WAF challenges, and no `X-RateLimit-*` headers.
- Burst thresholds remain `UNVERIFIED` (not probed per §10/§19). Use §10 defaults (`concurrency=1`, `min_interval=4s ±50%`, `daily_cap=1000`).
- Checkout, payment, and order-placement URLs are blocked in `research/d1/denylist.txt` (INV-1).

---

## 9. Scrubbed Samples Inventory (`research/d1/samples/`)

- `titles.json` — **77** real Spanish grocery product titles (`sku`, `product_id`, `ean`, `name`, `brand`, `price_cop`, `list_price_cop`, `pum_unit`, `pum_value`, `categories`) for WP3 `units.py`.
- `is_leche.json` — Unregionalized VTEX Intelligent Search (`"leche deslactosada 1l"`, 20 products).
- `is_leche_regionid.json` — Regionalized VTEX Intelligent Search (`regionId` for Medellín `050021`, filtering out `717`).
- `is_ean_lookup.json` & `cat_ean_lookup.json` — EAN `7703032107572` exact lookups via Intelligent Search & Legacy Catalog.
- `cat_leche.json`, `is_arroz_regionalized.json`, `is_aceite.json`, `is_detergente.json`, `category_tree.json` — Catalog schemas & diverse categories.
- `regions_medellin.json` vs `regions_medellin_geo.json` — Proof that `postalCode` alone yields `sellers: []` while `geoCoordinates` yields `d1ats12109cc` + `d1nacional`.
- `segment_simulation_medellin.json` — Storefront `/_v/private/segment/simulation/{orderFormId}` coverage response (`Medellin-Sur`, `storeId: 12109`, `bagSku: 1243`).
- `checkout_simulation_seller1.json` — Stateless `orderForms/simulation` for Medellín `050021` showing `717` = `cannotBeDelivered` and `677` = `available` ($3.950 COP, shipping $15.800 COP).
- `checkout_simulation_large.json` — Basket size `qty=30` ($118.500 COP) confirming flat $15.800 COP fee in Medellín-Sur.
- `checkout_simulation_bogota.json` — Bogotá `110111` (`Bogota 7agosto`, `d1bon11808cc`) showing both `717` & `677` available and shipping $6.750 COP.
- `delivery_promises_bff.json` — Proof that `delivery-promises-bff` rejects stateless requests without full segment context.
- `order_form_empty.json`, `auth_start.json`, `robots.txt` — OrderForm shape, VTEX ID auth capabilities, and `robots.txt`.

---

## 10. Open Questions

1. **Owner login method (`UNVERIFIED`)**: Does the owner's D1 account use classic email+password, email access-key OTP, or Google OAuth? (Determines whether HTTP VTEX ID login suffices or `RawCdpBackend` session-broker is needed.)
2. **Express delivery & free-shipping thresholds (`UNVERIFIED`)**: Does D1 offer `express` delivery or free/reduced shipping thresholds in other polygons or for logged-in accounts?
3. **OMS order history schema (`UNVERIFIED`)**: Confirm whether `/api/oms/user/orders/{id}` includes `ean` on D1 order items and exact pagination behavior when authenticated.
4. **Owner delivery coordinates (`§20 #2`)**: Confirm exact `(postalCode, lng, lat)` for the owner's delivery address (stored in HA config/secrets, never committed).
