# Euro Supermercados (`eurosupermercados.com.co`) — WP0 Reconnaissance

**Status**: Complete for unauthenticated/stateless endpoints; authenticated flows (`login`, `get_orders`, live `orderForm` cart mutation) remain `UNVERIFIED` per WP0 safety rules (no live login, no cart mutation, no checkout/payment calls).

**Legend**: `[V]` = verified empirically against live HTTP responses or first-party JS bundles on `2026-12-01`; `UNVERIFIED` = inferred from VTEX IO conventions or requires authentication/Phase 1+.

---

## 1. Platform Fingerprint `[V]`

- **Canonical domain**: `https://www.eurosupermercados.com.co/` (`https://eurosupermercados.com.co/` redirects `301`/`200` to `www.`).
- **Platform**: **VTEX IO** (`vtex.render-server@8.182.0`, `X-Vtex-Router-Version: 9.24.0`, `x-vtex-product: store`, `x-vtex-renderer: render@8`).
- **VTEX Account & Workspace**: `account: "eurosuper"`, `workspace: "master"` (confirmed via `__RUNTIME__` and `eurosuper.vtexassets.com`).
- **Locale / Currency**: `es-CO`, `country: "COL"`, `currency: "COP"` (`$`, `customCurrencyDecimalDigits: 0`).
- **CDN / Edge**: Amazon CloudFront (`Via: ...cloudfront.net`, `X-Amz-Cf-Pop: BOG51-P3`). No Cloudflare WAF challenge observed.
- **Custom Storefront Apps Observed**:
  - `eurosuper.store-theme-eurosupermercado@2.0.22`
  - `eurosuper.delivery-modal@0.0.11` (address geocoding, DANE municipality selector, store pickup selector, and session/region patching)

---

## 2. Capabilities Summary (P-1 … P-5)

| Primitive | Method | Auth | Address / Region Requirement | Key Signal / Scaling | Status |
|---|---|---|---|---|---|
| **P-1** `get_orders` | `api` (`GET /api/oms/user/orders`) | Required (`VtexIdclientAutCookie_eurosuper`; `401` unauth `[V]`) | None | `UNVERIFIED` schema; VTEX OMS order list/detail | `UNVERIFIED` (auth endpoint `[V]`, `401` unauth `[V]`) |
| **P-2** `search` | `api` (Intelligent Search + Legacy Catalog fallback) | None | Optional `regionId` changes stock & regional price `[V]` | Search `Price`/`ListPrice` in **COP pesos** (×100 for INV-8 centavos) `[V]` | `[V]` |
| **P-3** `check_availability` | `api` (`POST /api/checkout/pub/orderForms/simulation`, batched, stateless) | None | Requires `postalCode` (**5-digit DANE**) + `geoCoordinates: [lon, lat]` `[V]` | `items[i].availability == "available"` AND `delivery` SLA present `[V]` | `[V]` |
| **P-4** `add_to_cart` | `api` (`orderForm` endpoints) | Optional/Session cookie | Address set via `attachments/shippingData` | Phase 1 only after INV-2 dual approval; never called in WP0 | `UNVERIFIED` |
| **P-5** `estimate_shipping` | `api` (`POST /api/checkout/pub/orderForms/simulation`, batched, stateless) | None | Same `postalCode` + `geoCoordinates` `[V]` | `slas[]` prices & `minimumOrderValue` in **centavos** (`1090000` = `$10.900`, min `2000000` = `$20.000`) `[V]` | `[V]` |

---

## 3. Address, Store, and Regionalization Handling `[V]`

### 3.1 Critical Quirk: 5-Digit DANE Codes + `[lon, lat]` Coordinates

Unlike generic 6-digit Colombian postal codes (e.g. `050021`), `eurosuper.delivery-modal@0.0.11` maps Colombian municipalities to **5-digit DANE municipality codes** (`dane_code`) `[V]`:

| Department (`state`) | Municipality (`city`) | `postalCode` (`dane_code`) | Pickup Stores in Bundle |
|---|---|---|---|
| `Antioquia` | `Medellín` | `05001` | La Florida, Laureles, Las Palmas, La Inferior (El Poblado), Arkadia, Bernal |
| `Antioquia` | `Bello` | `05088` | Niquía |
| `Antioquia` | `Envigado` | `05266` | Frontera |
| `Antioquia` | `Rionegro` | `05615` | Llano Grande |
| `Antioquia` | `Sabaneta` | `05631` | Sabaneta |
| `Atlántico` | `Barranquilla` (pickup: `Puerto Colombia`) | `08001` | Rosales |
| `Córdoba` | `Montería` | `23001` | Montería |

**Why coordinates matter `[V]`**:
- Calling `GET /api/checkout/pub/regions?country=COL&postalCode=050021` (without `geoCoordinates`) returned `regionId: v2.FDA5A0177BE480803E4D0ADDAEE6A5B7` with only seller `eurosuperciudaddelrio`, where test milk SKU `21891` reported `withoutStock` in simulation and `Price: 0` in regional search.
- Calling `GET /api/checkout/pub/regions?country=COL&postalCode=05001&geoCoordinates=-75.56513;6.199684` (El Poblado / La Inferior coordinates) returned `regionId: v2.AC75261921DBBDC45F9FD59C4C814D8C` with sellers `eurosuperciudaddelrio` and `eurosuperlainferior` `[V]`.
- In `orderForms/simulation`, passing `seller: "1"` with `postalCode: "05001"` and `geoCoordinates: [-75.56513, 6.199684]` automatically resolves `sellerChain: ["1", "eurosuperlainferior"]` via VTEX polygon matching `[V]`.

### 3.2 Geocoding Endpoint (`POST /_v/address`) `[V]`

Euro exposes a custom VTEX IO geocoder used by `DeliveryModal.min.js`:
- **Request**: `POST https://www.eurosupermercados.com.co/_v/address`
  ```json
  {"address": "Calle ...", "country": "COL", "state": "Antioquia", "city": "Medellin"}
  ```
  (Note: `DeliveryModal` strips diacritics from `state` and `city` via NFD normalization.)
- **Response** (`200 OK`):
  ```json
  {"geoCoordinates": [6.210935000000001, -75.570967]}
  ```
- **Coordinate order trap `[V]`**: `/_v/address` returns **`[lat, lon]`**, whereas VTEX Checkout (`orderForms/simulation`, `shippingData`) and `/api/sessions` expect **`[lon, lat]`**! `DeliveryModal.min.js` explicitly swaps `[l.geoCoordinates[1], l.geoCoordinates[0]]`.

### 3.3 Session / Region Resolution Endpoints `[V]`

- **Region ID lookup**: `GET /api/checkout/pub/regions?country=COL&postalCode=05001&geoCoordinates=-75.56513;6.199684` (note semicolon `;` separator in `regions` query param).
- **VTEX Session patch**: `POST /api/sessions`
  ```json
  {
    "public": {
      "country": {"value": "COL"},
      "geoCoordinates": {"value": "-75.56513,6.199684"},
      "postalCode": {"value": "05001"}
    }
  }
  ```
  Returns `201` with `sessionToken` and `segmentToken` (base64 JSON containing `regionId` and `facets` with `deliveryZonesHash` and `pickupPointsHash`). See [04_address_regions_and_geocoder.json](file:///mnt/2tbsmall/mercado/research/euro/samples/04_address_regions_and_geocoder.json).

---

## 4. P-2: Catalog Search & EAN Lookup `[V]`

### 4.1 Primary Endpoint — VTEX Intelligent Search `[V]`

- **URL**: `GET /api/io/_v/api/intelligent-search/product_search/?query={term}&count={n}&locale=es-CO&regionId={regionId}`
- **Auth**: None.
- **Regionalization impact `[V]`**: Passing `regionId` (from `/api/sessions` or `/api/checkout/pub/regions`) filters stock and adjusts promotional/store pricing to the target polygon (e.g., `ARROZ ROA x 5LB` SKU `9678` was `9320` / `11650` COP with Medellín `regionId` vs `9192` / `11490` COP without `regionId`; `ARROZ DONA PEPA x 3000GR` SKU `19826` was `Price: 0, AvailableQuantity: 0` with Medellín `regionId` despite appearing in stock without `regionId`).
- **EAN lookup `[V]`**: Passing the EAN directly as `query=7702001045310` to Intelligent Search returned the exact single product (`recordsFiltered` / 1 product: `LECHE ALPINA UHT DESLACTOSADA x 1000ML`, SKU `9648`).
- **Pagination**: `page=1&count=30` (VTEX IS standard); `recordsFiltered` gives total match count (e.g. `311` for `"leche deslactosada 1l"`).

### 4.2 Fallback Endpoint — Legacy Catalog Search `[V]`

- **Keyword search**: `GET /api/catalog_system/pub/products/search?ft={term}&_from=0&_to=9` (returns `206 Partial Content` with `resources: 0-9/24` header).
- **Exact EAN lookup**: `GET /api/catalog_system/pub/products/search?fq=alternateIds_Ean:{ean}` (returns `200 OK` with 1-element list).

### 4.3 Field Mapping & INV-8 Price Scaling `[V]`

| Concept | Intelligent Search Field | Legacy Catalog Field | Simulation Field | Unit / Scaling |
|---|---|---|---|---|
| **SKU** | `items[0].itemId` (`"21891"`) | `items[0].itemId` | `items[i].id` | String |
| **Product ID / RefId** | `productId` / `items[0].referenceId[0].Value` | `productId` / `productReference` | — | String |
| **EAN** | `items[0].ean` (`"7708322173442"`) | `items[0].ean` | — | String (13-digit EAN) |
| **Name** | `productName` / `items[0].nameComplete` | `productName` / `items[0].name` | — | Spanish title with pack text |
| **Brand** | `brand` (`"Euromax"`, `"Alpina"`) | `brand` | — | String |
| **Seller ID** | `items[0].sellers[0].sellerId` (`"1"`) | `items[0].sellers[0].sellerId` (`"1"`) | `seller: "1"` -> `sellerChain` | Use `"1"` for simulation |
| **Pack Size** | Embedded in title (`x 900ML`, `*1000ML`, `x 1 LT`, `P4LL5*1000ML`, `x 5LB`) | Same | — | `measurementUnit` is `"und"`, `unitMultiplier` is `1` — **must parse title in `units.py`** `[V]` |
| **Selling Price** | `commertialOffer.Price` (`3590`, `9320`) | `commertialOffer.Price` (`5350.0`) | `items[i].sellingPrice` (`359000`) | **Search = COP pesos** (`× 100` for INV-8); **Simulation = centavos** `[V]` |
| **List Price** | `commertialOffer.ListPrice` (`3590`, `11650`) | `commertialOffer.ListPrice` (`5350.0`) | `items[i].listPrice` (`359000`) | Same (`× 100` from search) `[V]` |
| **Promo Flag** | `Price < ListPrice` (plus `discountHighlights` / `teasers`) | `Price < ListPrice` | `price < listPrice` or `priceTags` | Boolean `[V]` |
| **Product URL** | `link` (e.g. `"/leche-.../p"`) | `link` (full URL) | — | Prepend base URL if relative |

**Warning on fresh produce / meats `[V]`**: `/terminos-y-condiciones` states *"El precio de las frutas y verduras, además de las carnes corresponde al de la unidad, no al gramaje y peso del producto."* Unit-price normalizers should be aware of per-unit pricing on produce/meat.

**Saved samples**:
- [01_p2_intelligent_search_leche.json](file:///mnt/2tbsmall/mercado/research/euro/samples/01_p2_intelligent_search_leche.json)
- [02_p2_intelligent_search_regional_arroz_promo.json](file:///mnt/2tbsmall/mercado/research/euro/samples/02_p2_intelligent_search_regional_arroz_promo.json)
- [03_p2_legacy_search_ean.json](file:///mnt/2tbsmall/mercado/research/euro/samples/03_p2_legacy_search_ean.json)
- [titles.json](file:///mnt/2tbsmall/mercado/research/euro/samples/titles.json) — **60 real Spanish grocery titles** across dairy, rice, and cooking oils.

---

## 5. P-3 & P-5: Stateless Availability & Shipping Simulation `[V]`

### 5.1 Endpoint & Request Shape

- **Method / URL**: `POST https://www.eurosupermercados.com.co/api/checkout/pub/orderForms/simulation`
- **Auth**: None (completely stateless, does **not** touch or create a cart).
- **Batched multi-SKU request**:
  ```json
  {
    "items": [
      {"id": "21891", "quantity": 1, "seller": "1"},
      {"id": "19826", "quantity": 1, "seller": "1"}
    ],
    "postalCode": "05001",
    "geoCoordinates": [-75.56513, 6.199684],
    "country": "COL"
  }
  ```

### 5.2 Deliverability Signal (P-3) `[V]`

In a batched Medellín simulation ([05_p3_p5_simulation_medellin_mixed.json](file:///mnt/2tbsmall/mercado/research/euro/samples/05_p3_p5_simulation_medellin_mixed.json)):
- **Deliverable item** (`21891`, `LECHE UHT DESLACTOSADA EUROMAX x 900ML`):
  - `items[0].availability == "available"`
  - `items[0].sellerChain == ["1", "eurosuperlainferior"]`
  - `items[0].price == 359000`, `sellingPrice == 359000` (centavos)
  - `logisticsInfo[0].shipsTo == ["COL"]`
  - `logisticsInfo[0].slas` contains `deliveryChannel == "delivery"` (`"Entrega Normal"`) and `deliveryChannel == "pickup-in-point"` (`"Recogida en tienda (...)"`).
- **Undeliverable item in Medellín** (`19826`, `ARROZ DONA PEPA x 3000GR` — which **had a price** in unregionalized search!):
  - `items[1].availability == "cannotBeDelivered"`
  - `items[1].price == 1725000` (non-null price, yet undeliverable!)
  - `logisticsInfo[1].slas == []`
  - `messages` contains `{"code": "cannotBeDelivered", "status": "error", "text": "El ítem ARROZ DONA PEPA  x 3000GR no pudo ser enviado para las coordenadas seleccionadas", "fields": {"ean": "7702231300036", "itemIndex": "1", ...}}`.
- **Out-of-coverage address** (Bogotá `11001`, `[-74.0721, 4.7110]` — [06_p3_simulation_bogota_out_of_coverage.json](file:///mnt/2tbsmall/mercado/research/euro/samples/06_p3_simulation_bogota_out_of_coverage.json)):
  - `items[0].availability == "withoutPriceFulfillment"`
  - `logisticsInfo[0].shipsTo == []`, `slas == []`
  - `messages[].code == "withoutPriceFulfillment"`.
- **Direct seller out-of-stock** (querying `seller: "eurosuperciudaddelrio"` directly):
  - `items[0].availability == "withoutStock"`, `messages[].code == "withoutStock"`.

**Adapter P-3 rule**: `deliverable = (item["availability"] == "available") and any(sla["deliveryChannel"] == "delivery" for sla in logistics_info["slas"])` (unless pickup mode is explicitly requested).

### 5.3 Shipping Fee, ETA, Minimum Order & Thresholds (P-5) `[V]`

- **Minimum order**: `minimumOrderValue: 2000000` (**20,000 COP**). Note: `orderForms/simulation` still returns `slas` when subtotal < 20,000 COP (e.g. 3,590 COP), so `estimate_shipping` / `optimizer` must enforce `min_order = 2_000_000` centavos `[V]`.
- **Standard delivery (`Entrega Normal`, `deliveryChannel: "delivery"`)**:
  - Tested across 3 basket totals above minimum (`28,720`, `131,850`, `263,700` COP) at La Inferior / Medellín (`05001`): fee remained **flat `1090000` centavos (`$10.900 COP`)** `[V]`.
  - Observed ETA fields: `shippingEstimate: "19h"`, `transitTime: "4h"`, `shippingEstimateDate: "2026-12-02T12:00:00-05:00"`, `polygonName: "Medellin"`, `courierName: "ED La Inferior"`.
- **Store pickup (`Recogida en tienda`, `deliveryChannel: "pickup-in-point"`)**:
  - `price: 0`, `shippingEstimate: "1bd"`, `pickupStoreInfo.friendlyName: "La Inferior"`.
- **Domicilios express (from `/terminos-y-condiciones` `[V]`)**:
  - Fee `$11.000 COP` (`1100000` centavos), 30-minute ETA, only within 1.2 km of **Frontera, Sabaneta, and Terracina** stores, max 10 products, excludes prepared foods, meat, and produce.
- **Free-shipping threshold (`free_over`)**: **None** (`None`) `[V]`. `/terminos-y-condiciones` explicitly states *"Todos nuestros domicilios tienen costo de envío"*, and `ratesAndBenefitsData` remained empty up to `263,700 COP` ([07_p5_simulation_shipping_tiers.json](file:///mnt/2tbsmall/mercado/research/euro/samples/07_p5_simulation_shipping_tiers.json)).
- **Max quantity policy (from `/terminos-y-condiciones` `[V]`)**: Max **5 units** per SKU per purchase (*"La compra permitida de nuestros productos es máxima de 5 unidades de la misma referencia en la misma compra"*), though the simulation endpoint itself accepts `quantity > 5`.

---

## 6. P-1 (`get_orders`), P-4 (`add_to_cart`), and Auth

### 6.1 Auth Discovery `[V]`

- `GET /api/vtexid/pub/authentication/start?scope=eurosuper&locale=es-CO` returned `200 OK` ([08_p1_auth_start_and_orders_401.json](file:///mnt/2tbsmall/mercado/research/euro/samples/08_p1_auth_start_and_orders_401.json)):
  - `"showClassicAuthentication": true` (email + password)
  - `"showAccessKeyAuthentication": true` (email verification code / OTP)
  - `"showPasskeyAuthentication": false`
  - `"oauthProviders": ["Google", "Facebook"]`
- **Important**: Because classic password auth is enabled, pure-HTTP login via VTEX ID (`/api/vtexid/pub/authentication/classic/validate`) is potentially viable without a browser, `UNVERIFIED` until Phase 1 live login testing (and subject to INV-5 max 2 consecutive failures + escalation if captcha/OTP triggers).

### 6.2 P-1 (`get_orders`) — `UNVERIFIED`

- Unauthenticated `GET /api/oms/user/orders` returned `HTTP 401 Unauthorized` (`[V]`).
- Exact authenticated endpoints (`GET /api/oms/user/orders`, `GET /api/oms/user/orders/{orderId}`), pagination params, and whether line items include `ean` / `sku` remain `UNVERIFIED` (no live login performed in WP0).

### 6.3 P-4 (`add_to_cart`) — `UNVERIFIED`

- `DeliveryModal.min.js` uses VTEX OrderForm GraphQL/REST (`/api/checkout/pub/orderForm` for read; `updateOrderFormShipping` / `attachments/shippingData` for address; standard VTEX `/api/checkout/pub/orderForm/{id}/items` for cart mutation).
- Live cart mutation was not executed (INV-2); read-only cart check (`GET /api/checkout/pub/orderForm`) is safe in Phase 1.

---

## 7. Rate-Limit Behavior, `robots.txt`, and Terms `[V]`

- **Observed behavior**: 24 sequential single-threaded requests spaced `≥4.5s` apart with a realistic desktop Chrome `User-Agent` all succeeded (`200` / `206`, plus expected `401` on unauth `/api/oms/user/orders`). **0 `429`s, 0 `503`s, 0 captchas, 0 WAF challenges** `[V]`.
- **Rate-limit headers**: No explicit `X-RateLimit-*` or `Retry-After` headers appeared on normal `200` responses `[V]`.
- **Recommended limiter config (§10)**: Use §10 defaults (`concurrency=1`, `min_interval=4.0s ± 50% jitter`, `daily_cap=1000`, `circuit_breaker=5 failures / 30 min`).
- **`robots.txt` (`[V]`)**: Disallows `/account/`, `/login`, `/checkout/`, `/busca/`, `/quick-view/`, `/espiar/`, `/buscapagina/`, `/coleccion/`, `/*?`, `/*&`, `/*%` for `User-agent: *` (per §16, note for personal-use client footprint minimization).
- **Payment gateways noted for Phase 3 (from `paymentSystems` + `/terminos-y-condiciones` `[V]`)**: PSE (`701`), Credit Cards (Amex/Visa/Diners/Mastercard `1..4`), Tarjeta Euro (`501`), SisteCredito (`118`), PidekyEscala (`871`), Nequi (`705`), Contra entrega (`201`), Vale (`16`), and Mercado Pago.

---

## 8. Denylist (`research/euro/denylist.txt`) `[V]`

`research/euro/denylist.txt` contains 17 regex patterns matching VTEX checkout UI (`/checkout/...`), cart-add redirect links (`/checkout/cart/add`), checkout transactions/payments (`/api/checkout/pub/orderForm/.../transaction`, `.../attachments/paymentData`, `.../payments`, `/api/checkout/pub/orders`, `/api/checkout/pvt/`, `/api/payments/`, `*.vtexpayments.com.br`), and Colombian payment gateways (`mercadopago`, `pse.com.co`, `nequi.com.co`, `sistecredito.com`, `placetopay`), while allowing `/api/checkout/pub/orderForms/simulation`, `/api/checkout/pub/regions`, `GET /api/checkout/pub/orderForm`, and `GET /api/oms/user/orders`. Validated against `core/invariants.py:load_denylist_file()` and `matches_denylist()`.

---

## 9. Recommended Schema-Drift Canary

1. `GET /api/io/_v/api/intelligent-search/product_search/?query=7702001045310&locale=es-CO` -> assert `len(products) >= 1`, `items[0].itemId`, `commertialOffer.Price` is numeric COP pesos (`< 100000` for 1L milk).
2. `POST /api/checkout/pub/orderForms/simulation` with `items: [{"id": "21891", "quantity": 1, "seller": "1"}]`, `postalCode: "05001"`, `geoCoordinates: [-75.56513, 6.199684]`, `country: "COL"` -> assert `items[0].availability` present, `minimumOrderValue` integer centavos, and `logisticsInfo[0].slas` schema unchanged.

---

## 10. Open Questions (`UNVERIFIED` / Follow-ups)

1. **Authenticated login & P-1 (`get_orders`)**: Confirm in Phase 1 (using `secrets` programmatically + INV-5 guard) whether `/api/vtexid/pub/authentication/classic/validate` completes cleanly over `aiohttp` without captcha/OTP, and verify exact `GET /api/oms/user/orders/{id}` line-item fields (`ean`, `id`, `sellingPrice` centavos).
2. **Owner's polygon / DANE code**: Confirm whether the owner's configured address geocodes via `/_v/address` to an active polygon seller and whether `Entrega Normal` fee (`$10.900`) varies by store/distance polygon (e.g. Envigado/Sabaneta/Bello vs El Poblado).
3. **Max 5 units T&C enforcement**: Verify whether checkout/cart mutation enforces the T&C limit of 5 units per SKU even though `orderForms/simulation` permits higher quantities.
