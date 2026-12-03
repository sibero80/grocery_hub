"""Vaquita Express (vaquitaexpress.com.co) Magento 2 + Doofinder adapter (WP2.4).

Reconnaissance notes (`research/vaquita/README.md`):
- Platform [V]: Magento 2 behind nginx/1.27.0 with Doofinder v5 search and open /graphql.
- P-2 search [V]: Primary Doofinder v5 GET API; fallback/enrichment Magento GraphQL `products`.
  Both return COP pesos (converted at this boundary to integer centavos via INV-8).
- P-3 check_availability [V]: Stateless coverage check via custom `Vaquita_ListNeighborhoods`
  endpoints (`/rest/V1/domiciles/mine/get-cities` + `get-neighborhoods`) combined with
  storewide GraphQL `stock_status`. No postal-code regionalization.
- P-5 estimate_shipping: Stateless policy/config-driven flat fee without cart mutation (INV-2);
  live Magento `estimate-shipping-methods` requires a non-empty cart (UNVERIFIED live).
- P-1 get_orders / login / cart mutations: Magento GraphQL `generateCustomerToken`,
  `customer.orders`, `customerCart`, `addProductsToCart`, `removeItemFromCart` (UNVERIFIED live).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from ..errors import AuthError, ParseError, RateLimited, SchemaDrift, Unavailable
from ..invariants import (
    DEFAULT_DENYLIST_PATTERNS,
    LoginAttemptGuard,
    assert_url_not_denylisted,
    builtin_denylist_path,
    load_denylist_file,
)
from ..models import (
    AdapterCapabilities,
    Address,
    Availability,
    CapabilityMode,
    CartItem,
    CartPolicyChoice,
    CartSnapshot,
    Offer,
    Order,
    OrderLine,
    PlanApproval,
    PurchasePlan,
    QtySku,
    ShippingQuote,
)
from ..money import Money, ensure_money, from_external_pesos, multiply_money, sum_money
from ..secrets import RedactedSecret
from .base import (
    HttpResponse,
    HttpSessionFactory,
    RateLimitedHttpClient,
    execute_guarded_add_to_cart,
)

if TYPE_CHECKING:
    from pathlib import Path

_SKU_EAN_RE = re.compile(r"^(\d{8}|\d{12,14})(?:[A-Z]{1,4})?$")
_WS_RE = re.compile(r"\s+")
_CITY_PREFIX_RE = re.compile(r"^(?:municipio\s+de\s+|sector\s+)", re.IGNORECASE)

# Baseline Magento 2 / Vaquita denylist patterns in addition to research/vaquita/denylist.txt.
_BUILTIN_VAQUITA_DENYLIST: tuple[str, ...] = (
    r"^https?://[^/]+/checkout(?:/(?:#|$|\?)|#|$|\?)",
    r"/checkout/onepage/",
    r"/checkout/index/",
    r"/multishipping/checkout/",
    r"/rest/(?:[^/]+/)?[vV]1/(?:guest-)?carts/[^/]+/payment-information",
    r"/rest/(?:[^/]+/)?[vV]1/(?:guest-)?carts/[^/]+/selected-payment-method",
    r"/rest/(?:[^/]+/)?[vV]1/(?:guest-)?carts/[^/]+/shipping-information",
    r"/rest/(?:[^/]+/)?[vV]1/(?:guest-)?carts/[^/]+/order",
    r"/rest/(?:[^/]+/)?[vV]1/orders/create",
    r"/paypal/(?:express|payflowexpress)/",
    r"/braintree/(?:paypal|googlepay)/",
    r"/amazon_payment/",
    r"/klarna/",
    r"(?:^|[/?#&=._\s{-])place[-_]?order\b",
    r"(?:^|[/?#&=._\s{-])setPaymentMethodOnCart\b",
    r"(?:^|[/?#&=._\s{-])create(?:Braintree|Klarna|Payflow|Paypal)[^/?#&\s({]*",
)

_GQL_SEARCH_QUERY = """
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
      url_key
      price_range {
        minimum_price {
          regular_price { value currency }
          final_price { value currency }
        }
      }
    }
  }
}
"""

_GQL_PRODUCTS_BY_SKUS_QUERY = """
query ProductsBySkus($skus: [String!]!, $pageSize: Int = 50) {
  products(filter: { sku: { in: $skus } }, pageSize: $pageSize) {
    items {
      id
      sku
      name
      stock_status
      only_x_left_in_stock
      price_range {
        minimum_price {
          regular_price { value currency }
          final_price { value currency }
        }
      }
    }
  }
}
"""

_GQL_LOGIN_MUTATION = """
mutation GenerateCustomerToken($email: String!, $password: String!) {
  generateCustomerToken(email: $email, password: $password) {
    token
  }
}
"""

_GQL_ORDERS_QUERY = """
query CustomerOrders($pageSize: Int = 20, $currentPage: Int = 1) {
  customer {
    orders(pageSize: $pageSize, currentPage: $currentPage) {
      total_count
      page_info { current_page total_pages }
      items {
        id
        number
        order_date
        status
        total {
          grand_total { value currency }
        }
        items {
          product_name
          product_sku
          quantity_ordered
          product_sale_price { value currency }
        }
      }
    }
  }
}
"""

_GQL_CUSTOMER_CART_QUERY = """
query CustomerCart {
  customerCart {
    id
    items {
      uid
      quantity
      product {
        sku
        name
      }
      prices {
        price { value currency }
        row_total { value currency }
      }
    }
    prices {
      subtotal_excluding_tax { value currency }
    }
  }
}
"""

_GQL_ADD_TO_CART_MUTATION = """
mutation AddProductsToCart($cartId: String!, $cartItems: [CartItemInput!]!) {
  addProductsToCart(cartId: $cartId, cartItems: $cartItems) {
    cart {
      id
      items {
        uid
        quantity
        product {
          sku
          name
        }
        prices {
          price { value currency }
          row_total { value currency }
        }
      }
      prices {
        subtotal_excluding_tax { value currency }
      }
    }
    user_errors {
      code
      message
    }
  }
}
"""

_GQL_REMOVE_FROM_CART_MUTATION = """
mutation RemoveItemFromCart($cartId: String!, $cartItemUid: ID!) {
  removeItemFromCart(input: { cart_id: $cartId, cart_item_uid: $cartItemUid }) {
    cart {
      id
      items {
        uid
        quantity
        product {
          sku
          name
        }
        prices {
          price { value currency }
          row_total { value currency }
        }
      }
      prices {
        subtotal_excluding_tax { value currency }
      }
    }
  }
}
"""


def _normalize_text(value: str) -> str:
    """Fold accents, collapse whitespace, and lowercase for Colombian zone matching."""
    decomposed = unicodedata.normalize("NFKD", value)
    ascii_only = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return _WS_RE.sub(" ", ascii_only.strip().lower())


def _strip_zone_prefix(value: str) -> str:
    """Strip 'Municipio de ' / 'Sector ' prefixes from Vaquita city labels."""
    return _CITY_PREFIX_RE.sub("", _normalize_text(value)).strip()


def extract_ean_from_sku(sku: str) -> str | None:
    """Extract numeric EAN/GTIN from Vaquita SKUs like '7702177024041UN' or '7702177024034SIX'."""
    match = _SKU_EAN_RE.match(sku.strip())
    return match.group(1) if match else None


def _parse_order_datetime(raw: str) -> datetime:
    """Parse Magento order_date ('YYYY-MM-DD HH:MM:SS' or ISO-8601) into UTC-aware datetime."""
    cleaned = raw.strip()
    if " " in cleaned and "T" not in cleaned:
        cleaned = cleaned.replace(" ", "T", 1)
    parsed = datetime.fromisoformat(cleaned)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


@dataclass(frozen=True, slots=True)
class VaquitaConfig:
    """Configuration for VaquitaAdapter."""

    merchant_id: str = "vaquita"
    base_url: str = "https://vaquitaexpress.com.co"
    doofinder_url: str = "https://us1-search.doofinder.com/5/search"
    doofinder_hashid: str = "26f4af9018e45d861d07f8a2c49c653d"
    session_key: str = "default"
    denylist_path: Path | None = field(
        default_factory=lambda: builtin_denylist_path("vaquita")
    )
    canary_query: str = "leche deslactosada 1l"
    # /domicilios/ reports flat $8.000 COP fee & $30.000 min order (FAQ=$9k, T&C=$10k).
    default_shipping_fee: Money = 800_000
    min_order: Money = 3_000_000
    free_over: Money | None = None
    eta_text: str = "Mismo día (<12h) antes de 1:00 PM / Día siguiente después"
    eta_min_hours: int = 2
    eta_max_hours: int = 24
    medellin_aliases: tuple[str, ...] = ("medellin",)

    def __post_init__(self) -> None:
        ensure_money(self.default_shipping_fee, field_name="VaquitaConfig.default_shipping_fee")
        ensure_money(self.min_order, field_name="VaquitaConfig.min_order")
        if self.free_over is not None:
            ensure_money(self.free_over, field_name="VaquitaConfig.free_over")


class VaquitaAdapter:
    """MerchantAdapter implementation for Supermercados La Vaquita (Magento 2 + Doofinder)."""

    def __init__(
        self,
        session_factory: HttpSessionFactory,
        *,
        config: VaquitaConfig | None = None,
        email: RedactedSecret | None = None,
        password: RedactedSecret | None = None,
        bearer_token: RedactedSecret | None = None,
        login_guard: LoginAttemptGuard | None = None,
    ) -> None:
        self._config = config or VaquitaConfig()
        self.id = self._config.merchant_id
        self._session_factory = session_factory
        self._email = email
        self._password = password
        self._bearer_token = bearer_token
        self._login_guard = login_guard or LoginAttemptGuard()

        self._denylist_patterns = self._load_denylist_patterns()
        self._cities_cache: list[dict[str, str]] | None = None
        self._neighborhoods_cache: dict[str, list[dict[str, str]]] = {}
        self._offer_price_cache: dict[str, Money] = {}
        self._cart_item_uids: dict[str, list[str]] = {}
        self._cached_cart_id: str | None = None

    def _load_denylist_patterns(self) -> tuple[str, ...]:
        patterns: list[str] = list(DEFAULT_DENYLIST_PATTERNS) + list(_BUILTIN_VAQUITA_DENYLIST)
        path = self._config.denylist_path
        if path is not None and path.is_file():
            patterns.extend(load_denylist_file(path))
        return tuple(dict.fromkeys(patterns))

    def configure_auth(
        self,
        *,
        email: RedactedSecret | None = None,
        password: RedactedSecret | None = None,
        bearer_token: RedactedSecret | None = None,
    ) -> None:
        """Configure customer credentials or bearer token after initialization."""
        if email is not None:
            self._email = email
        if password is not None:
            self._password = password
        if bearer_token is not None:
            self._bearer_token = bearer_token

    @property
    def _client(self) -> RateLimitedHttpClient:
        return self._session_factory.for_merchant(
            self.id,
            session_key=self._config.session_key,
        )

    def capabilities(self) -> AdapterCapabilities:
        """Report capabilities per primitive P-1..P-5."""
        return AdapterCapabilities(
            get_orders=CapabilityMode.API,
            search=CapabilityMode.API,
            check_availability=CapabilityMode.API,
            add_to_cart=CapabilityMode.API,
            estimate_shipping=CapabilityMode.SCRIPT,
        )

    async def _request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, str | int] | None = None,
        json_body: Any | None = None,  # noqa: ANN401
        mutation_name: str | None = None,
    ) -> HttpResponse:
        """Execute a denylist-checked, rate-limited HTTP request via HttpSessionFactory."""
        check_target = f"{url}?mutation={mutation_name}" if mutation_name else url
        assert_url_not_denylisted(
            check_target,
            self._denylist_patterns,
            merchant_id=self.id,
        )
        kwargs: dict[str, object] = {}
        if headers is not None:
            kwargs["headers"] = dict(headers)
        if params is not None:
            kwargs["params"] = dict(params)
        if json_body is not None:
            kwargs["json"] = json_body
        return await self._client.request(method, url, **kwargs)

    def _parse_retry_after(self, headers: Mapping[str, str]) -> float | None:
        for key, value in headers.items():
            if key.lower() == "retry-after":
                try:
                    parsed = float(value.strip())
                except ValueError:
                    return None
                return parsed if parsed >= 0 else None
        return None

    def _raise_for_http_error(
        self,
        resp: HttpResponse,
        *,
        context: str,
        allow_auth_401: bool = False,
    ) -> None:
        if allow_auth_401 and resp.status == 401:
            raise AuthError(
                f"{context} returned HTTP 401",
                merchant_id=self.id,
                needs_owner_action=True,
            )
        if resp.status == 429:
            raise RateLimited(
                f"{context} returned HTTP 429",
                merchant_id=self.id,
                retry_after_seconds=self._parse_retry_after(resp.headers),
            )
        if resp.status >= 400:
            raise Unavailable(
                f"{context} returned HTTP {resp.status}",
                merchant_id=self.id,
            )

    async def _graphql(
        self,
        query: str,
        variables: Mapping[str, Any] | None = None,
        *,
        authenticated: bool = False,
        mutation_name: str | None = None,
    ) -> dict[str, Any]:
        """POST a GraphQL query/mutation to /graphql and return the decoded `data` payload."""
        # INV-1: Guard GraphQL query/mutation body directly even when mutation_name is omitted.
        assert_url_not_denylisted(
            query,
            self._denylist_patterns,
            merchant_id=self.id,
        )
        url = f"{self._config.base_url.rstrip('/')}/graphql"
        headers: dict[str, str] = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if authenticated:
            if self._bearer_token is None:
                raise AuthError(
                    "Vaquita authentication token is not available",
                    merchant_id=self.id,
                    needs_owner_action=True,
                )
            headers["Authorization"] = f"Bearer {self._bearer_token.reveal()}"

        payload: dict[str, Any] = {"query": query}
        if variables is not None:
            payload["variables"] = dict(variables)

        resp = await self._request(
            "POST",
            url,
            headers=headers,
            json_body=payload,
            mutation_name=mutation_name,
        )
        self._raise_for_http_error(resp, context="Vaquita GraphQL", allow_auth_401=True)

        try:
            decoded = await resp.json()
        except Exception as exc:
            raise ParseError(
                "Invalid JSON returned from Vaquita GraphQL",
                merchant_id=self.id,
            ) from exc

        if not isinstance(decoded, Mapping):
            raise SchemaDrift("Expected JSON object from Vaquita GraphQL", merchant_id=self.id)

        errors = decoded.get("errors")
        if isinstance(errors, list) and errors:
            first = errors[0] if isinstance(errors[0], Mapping) else {}
            msg = str(first.get("message", "GraphQL error"))
            ext = first.get("extensions")
            category = ext.get("category") if isinstance(ext, Mapping) else None
            if category == "graphql-authorization" or "authorized" in msg.lower():
                raise AuthError(
                    f"Vaquita GraphQL authorization failed: {msg}",
                    merchant_id=self.id,
                    needs_owner_action=True,
                )
            if "captcha" in msg.lower():
                raise AuthError(
                    f"Vaquita GraphQL captcha challenge: {msg}",
                    merchant_id=self.id,
                    needs_owner_action=True,
                    challenge_type="captcha",
                )
            raise ParseError(f"Vaquita GraphQL error: {msg}", merchant_id=self.id)

        data = decoded.get("data")
        if not isinstance(data, dict):
            raise SchemaDrift(
                "Missing 'data' object in Vaquita GraphQL response",
                merchant_id=self.id,
            )
        return data

    async def health_canary(self) -> bool:
        """Run a cheap P-2 search canary and raise SchemaDrift on missing/invalid fields."""
        try:
            offers = await self.search(self._config.canary_query, limit=3)
        except SchemaDrift:
            raise
        except Exception as exc:
            raise SchemaDrift(
                f"Vaquita canary query failed: {exc}",
                merchant_id=self.id,
            ) from exc

        if not offers:
            raise SchemaDrift(
                f"Vaquita canary query {self._config.canary_query!r} returned 0 offers",
                merchant_id=self.id,
            )
        first = offers[0]
        if not first.sku or not first.name or first.price <= 0:
            raise SchemaDrift(
                "Vaquita canary offer missing sku/name/positive price",
                merchant_id=self.id,
            )
        return True

    async def login(self) -> None:
        """Establish or reuse customer Bearer token via GraphQL (UNVERIFIED live, INV-5)."""
        if self._bearer_token is not None:
            return

        self._login_guard.check_allowed(self.id)

        if self._email is None or self._password is None:
            raise AuthError(
                "Vaquita credentials are required to authenticate",
                merchant_id=self.id,
                needs_owner_action=True,
            )

        try:
            data = await self._graphql(
                _GQL_LOGIN_MUTATION,
                variables={
                    "email": self._email.reveal(),
                    "password": self._password.reveal(),
                },
                mutation_name="generateCustomerToken",
            )
        except AuthError as exc:
            self._login_guard.record_failure(self.id, challenge=exc.challenge_type)
            raise
        except ParseError as exc:
            self._login_guard.record_failure(self.id)
            raise AuthError(
                f"Vaquita login failed: {exc}",
                merchant_id=self.id,
            ) from exc

        token_obj = data.get("generateCustomerToken")
        if not isinstance(token_obj, Mapping) or not isinstance(token_obj.get("token"), str):
            self._login_guard.record_failure(self.id)
            raise SchemaDrift(
                "Unexpected generateCustomerToken payload",
                merchant_id=self.id,
            )

        token = token_obj["token"].strip()
        if not token:
            self._login_guard.record_failure(self.id)
            raise AuthError("Empty token returned by generateCustomerToken", merchant_id=self.id)

        self._bearer_token = RedactedSecret(token)
        self._login_guard.record_success(self.id)

    async def get_orders(self, since: date | None = None) -> list[Order]:
        """P-1: Fetch historical orders via Magento GraphQL customer.orders (UNVERIFIED live)."""
        await self.login()
        orders: list[Order] = []
        current_page = 1

        while True:
            data = await self._graphql(
                _GQL_ORDERS_QUERY,
                variables={"pageSize": 20, "currentPage": current_page},
                authenticated=True,
            )
            customer = data.get("customer")
            if not isinstance(customer, Mapping):
                raise SchemaDrift("Missing 'customer' in orders response", merchant_id=self.id)
            orders_conn = customer.get("orders")
            if not isinstance(orders_conn, Mapping):
                raise SchemaDrift(
                    "Missing 'customer.orders' in orders response",
                    merchant_id=self.id,
                )

            raw_items = orders_conn.get("items")
            if not isinstance(raw_items, list):
                raise SchemaDrift("Missing 'orders.items' list", merchant_id=self.id)

            for raw_order in raw_items:
                if not isinstance(raw_order, Mapping):
                    raise SchemaDrift("Invalid order entry in 'orders.items'", merchant_id=self.id)
                order = self._parse_graphql_order(raw_order)
                if since is None or order.placed_at.date() >= since:
                    orders.append(order)

            page_info = orders_conn.get("page_info")
            total_pages = (
                int(page_info.get("total_pages", 1))
                if isinstance(page_info, Mapping) and page_info.get("total_pages") is not None
                else 1
            )
            if current_page >= total_pages or not raw_items:
                break
            current_page += 1

        return orders

    def _parse_graphql_order(self, raw_order: Mapping[str, Any]) -> Order:
        external_id = str(raw_order.get("number") or raw_order.get("id") or "").strip()
        raw_date = raw_order.get("order_date")
        if not external_id or not isinstance(raw_date, str):
            raise SchemaDrift("Order missing number/id or order_date", merchant_id=self.id)

        total_block = raw_order.get("total")
        grand_total = (
            total_block.get("grand_total") if isinstance(total_block, Mapping) else None
        )
        if not isinstance(grand_total, Mapping) or grand_total.get("value") is None:
            raise SchemaDrift("Order missing total.grand_total.value", merchant_id=self.id)

        total_money = from_external_pesos(grand_total["value"])

        raw_lines = raw_order.get("items")
        if not isinstance(raw_lines, list):
            raise SchemaDrift("Order missing items list", merchant_id=self.id)

        parsed_lines: list[OrderLine] = []
        for raw_line in raw_lines:
            if not isinstance(raw_line, Mapping):
                raise SchemaDrift("Invalid order line item", merchant_id=self.id)
            sku = str(raw_line.get("product_sku") or "").strip()
            name = str(raw_line.get("product_name") or "").strip()
            qty_raw = raw_line.get("quantity_ordered", 1)
            sale_price = raw_line.get("product_sale_price")
            if (
                not sku
                or not name
                or not isinstance(sale_price, Mapping)
                or sale_price.get("value") is None
            ):
                raise SchemaDrift(
                    "Order line missing sku/name/product_sale_price",
                    merchant_id=self.id,
                )

            unit_price = from_external_pesos(sale_price["value"])
            if isinstance(qty_raw, bool) or not isinstance(qty_raw, int | float):
                raise SchemaDrift("Order line quantity_ordered invalid", merchant_id=self.id)
            qty_f = float(qty_raw)
            if qty_f.is_integer():
                line_total = multiply_money(unit_price, int(qty_f))
            else:
                line_total = multiply_money(unit_price, Decimal(str(qty_f)))

            parsed_lines.append(
                OrderLine(
                    sku=sku,
                    ean=extract_ean_from_sku(sku),
                    name=name,
                    qty=qty_f,
                    unit_price=unit_price,
                    line_total=line_total,
                )
            )

        status_raw = raw_order.get("status")
        return Order(
            merchant_id=self.id,
            external_id=external_id,
            placed_at=_parse_order_datetime(raw_date),
            total=total_money,
            status=str(status_raw) if status_raw is not None else None,
            lines=tuple(parsed_lines),
        )

    async def search(
        self,
        query: str,
        *,
        ean: str | None = None,
        limit: int = 10,
    ) -> list[Offer]:
        """P-2: Search catalog via Doofinder v5 with Magento GraphQL fallback [V]."""
        search_term = (ean if ean is not None else query).strip()
        if not search_term or limit <= 0:
            return []

        try:
            offers = await self._search_doofinder(search_term, limit=limit)
            if offers:
                return offers[:limit]
        except (Unavailable, RateLimited, ParseError, SchemaDrift):
            # Fall back to Magento GraphQL on Doofinder outage/rate-limit/drift.
            pass

        return await self._search_graphql(search_term, limit=limit)

    async def _search_doofinder(self, term: str, *, limit: int) -> list[Offer]:
        headers = {
            "Accept": "application/json",
            "Origin": self._config.base_url,
            "Referer": f"{self._config.base_url.rstrip('/')}/",
        }
        params: dict[str, str | int] = {
            "hashid": self._config.doofinder_hashid,
            "query": term,
            "rpp": limit,
        }
        resp = await self._request(
            "GET",
            self._config.doofinder_url,
            headers=headers,
            params=params,
        )
        self._raise_for_http_error(resp, context="Doofinder search")

        try:
            payload = await resp.json()
        except Exception as exc:
            raise ParseError("Invalid JSON from Doofinder search", merchant_id=self.id) from exc

        if not isinstance(payload, Mapping) or not isinstance(payload.get("results"), list):
            raise SchemaDrift("Missing 'results' list in Doofinder payload", merchant_id=self.id)

        observed_at = datetime.now(tz=UTC)
        offers: list[Offer] = []
        for entry in payload["results"]:
            if not isinstance(entry, Mapping):
                raise SchemaDrift("Invalid Doofinder result entry", merchant_id=self.id)
            sku = str(entry.get("gtin") or entry.get("id") or "").strip()
            name = str(entry.get("title") or "").strip()
            if not sku or not name:
                raise SchemaDrift("Doofinder result missing gtin/id or title", merchant_id=self.id)

            price_raw = entry.get("best_price")
            if price_raw is None:
                price_raw = entry.get("sale_price")
            if price_raw is None:
                price_raw = entry.get("price")
            if price_raw is None:
                raise SchemaDrift("Doofinder result missing price fields", merchant_id=self.id)

            price = from_external_pesos(price_raw)
            list_raw = entry.get("price")
            list_price = from_external_pesos(list_raw) if list_raw is not None else None
            sale_raw = entry.get("sale_price")
            promo = (
                sale_raw is not None
                and list_price is not None
                and price < list_price
            )

            brand_raw = entry.get("brand")
            link_raw = entry.get("link")
            offer = Offer(
                merchant_id=self.id,
                sku=sku,
                ean=extract_ean_from_sku(sku),
                name=name,
                brand=str(brand_raw) if brand_raw else None,
                price=price,
                list_price=list_price,
                promo=promo,
                url=str(link_raw) if link_raw else None,
                observed_at=observed_at,
            )
            self._offer_price_cache[sku] = price
            offers.append(offer)

        return offers[:limit]

    async def _search_graphql(self, term: str, *, limit: int) -> list[Offer]:
        data = await self._graphql(
            _GQL_SEARCH_QUERY,
            variables={"search": term, "pageSize": limit},
        )
        products = data.get("products")
        if not isinstance(products, Mapping) or not isinstance(products.get("items"), list):
            raise SchemaDrift(
                "Missing 'products.items' in GraphQL search response",
                merchant_id=self.id,
            )

        brand_map: dict[str, str] = {}
        aggregations = products.get("aggregations")
        if isinstance(aggregations, list):
            for agg in aggregations:
                if isinstance(agg, Mapping) and agg.get("attribute_code") == "manufacturer":
                    options = agg.get("options")
                    if isinstance(options, list):
                        for opt in options:
                            if isinstance(opt, Mapping) and opt.get("value") is not None:
                                brand_map[str(opt["value"])] = str(opt.get("label") or "")

        observed_at = datetime.now(tz=UTC)
        offers: list[Offer] = []
        for item in products["items"]:
            if not isinstance(item, Mapping):
                raise SchemaDrift("Invalid item in GraphQL products.items", merchant_id=self.id)
            sku = str(item.get("sku") or "").strip()
            name = str(item.get("name") or "").strip()
            price_range = item.get("price_range")
            min_price = (
                price_range.get("minimum_price") if isinstance(price_range, Mapping) else None
            )
            if not sku or not name or not isinstance(min_price, Mapping):
                raise SchemaDrift(
                    "GraphQL product missing sku/name/price_range",
                    merchant_id=self.id,
                )

            final_obj = min_price.get("final_price")
            reg_obj = min_price.get("regular_price")
            if not isinstance(final_obj, Mapping) or final_obj.get("value") is None:
                raise SchemaDrift("GraphQL product missing final_price.value", merchant_id=self.id)

            price = from_external_pesos(final_obj["value"])
            list_price = (
                from_external_pesos(reg_obj["value"])
                if isinstance(reg_obj, Mapping) and reg_obj.get("value") is not None
                else None
            )
            promo = list_price is not None and price < list_price

            mfg_raw = item.get("manufacturer")
            brand = brand_map.get(str(mfg_raw)) if mfg_raw is not None else None
            url_key = item.get("url_key")
            url = (
                f"{self._config.base_url.rstrip('/')}/{str(url_key).lstrip('/')}.html"
                if url_key
                else None
            )

            offer = Offer(
                merchant_id=self.id,
                sku=sku,
                ean=extract_ean_from_sku(sku),
                name=name,
                brand=brand or None,
                price=price,
                list_price=list_price,
                promo=promo,
                url=url,
                observed_at=observed_at,
            )
            self._offer_price_cache[sku] = price
            offers.append(offer)

        return offers[:limit]

    async def _fetch_cities(self) -> list[dict[str, str]]:
        if self._cities_cache is not None:
            return self._cities_cache
        url = f"{self._config.base_url.rstrip('/')}/rest/V1/domiciles/mine/get-cities"
        resp = await self._request(
            "POST",
            url,
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        )
        self._raise_for_http_error(resp, context="domiciles/get-cities")
        try:
            raw = await resp.json()
        except Exception as exc:
            raise ParseError("Invalid JSON from domiciles/get-cities", merchant_id=self.id) from exc
        if not isinstance(raw, list):
            raise SchemaDrift("Expected list from domiciles/get-cities", merchant_id=self.id)

        cities: list[dict[str, str]] = []
        for entry in raw:
            if (
                not isinstance(entry, Mapping)
                or "city_id" not in entry
                or "default_name" not in entry
            ):
                raise SchemaDrift(
                    "Malformed city entry in domiciles/get-cities",
                    merchant_id=self.id,
                )
            cities.append(
                {
                    "city_id": str(entry["city_id"]),
                    "default_name": str(entry["default_name"]),
                }
            )
        self._cities_cache = cities
        return cities

    async def _fetch_neighborhoods(self, city_id: str) -> list[dict[str, str]]:
        if city_id in self._neighborhoods_cache:
            return self._neighborhoods_cache[city_id]
        url = f"{self._config.base_url.rstrip('/')}/rest/V1/domiciles/mine/get-neighborhoods"
        resp = await self._request(
            "POST",
            url,
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
            json_body={"cityId": city_id},
        )
        self._raise_for_http_error(resp, context="domiciles/get-neighborhoods")
        try:
            raw = await resp.json()
        except Exception as exc:
            raise ParseError(
                "Invalid JSON from domiciles/get-neighborhoods",
                merchant_id=self.id,
            ) from exc
        if not isinstance(raw, list):
            raise SchemaDrift("Expected list from domiciles/get-neighborhoods", merchant_id=self.id)

        neighborhoods: list[dict[str, str]] = []
        for entry in raw:
            if not isinstance(entry, Mapping) or "neighborhood_id" not in entry:
                raise SchemaDrift(
                    "Malformed neighborhood entry in domiciles/get-neighborhoods",
                    merchant_id=self.id,
                )
            neighborhoods.append(
                {
                    "neighborhood_id": str(entry["neighborhood_id"]),
                    "default_name": str(entry.get("default_name") or ""),
                }
            )
        self._neighborhoods_cache[city_id] = neighborhoods
        return neighborhoods

    async def _is_address_covered(self, address: Address) -> tuple[bool, str | None]:
        """Check statelessly whether address is in Vaquita's Valle de Aburrá coverage zones."""
        cities = await self._fetch_cities()
        city_norm = _normalize_text(address.city or "")
        neigh_norm = _normalize_text(address.neighborhood or "")
        neigh_bare = _strip_zone_prefix(address.neighborhood or "")

        if not city_norm and not neigh_norm:
            return False, "outside_coverage_zone"

        candidate_city_ids: list[str] = []
        for c in cities:
            full_norm = _normalize_text(c["default_name"])
            bare_norm = _strip_zone_prefix(c["default_name"])
            if city_norm and city_norm in (full_norm, bare_norm):
                candidate_city_ids.append(c["city_id"])

        # Medellín is split into Sector entries (e.g. "Sector Poblado", "Sector Belén").
        if not candidate_city_ids and city_norm in self._config.medellin_aliases:
            sector_cities = [
                c for c in cities if _normalize_text(c["default_name"]).startswith("sector ")
            ]
            if neigh_bare:
                matched_sectors = [
                    c["city_id"]
                    for c in sector_cities
                    if _strip_zone_prefix(c["default_name"]) in neigh_bare
                    or neigh_bare in _strip_zone_prefix(c["default_name"])
                ]
                candidate_city_ids = matched_sectors or [c["city_id"] for c in sector_cities]
            else:
                candidate_city_ids = [c["city_id"] for c in sector_cities]

        if not candidate_city_ids:
            return False, "outside_coverage_zone"

        if not neigh_norm:
            # City/sector matched and no neighborhood provided: verify city has neighborhoods.
            for cid in candidate_city_ids:
                if await self._fetch_neighborhoods(cid):
                    return True, None
            return False, "outside_coverage_zone"

        for cid in candidate_city_ids:
            neighborhoods = await self._fetch_neighborhoods(cid)
            for nb in neighborhoods:
                nb_name = _normalize_text(nb["default_name"])
                if not nb_name:
                    continue
                if nb_name in (neigh_norm, neigh_bare):
                    return True, None

        return False, "outside_coverage_zone"

    async def _fetch_products_by_skus(self, skus: Sequence[str]) -> dict[str, Mapping[str, Any]]:
        if not skus:
            return {}
        data = await self._graphql(
            _GQL_PRODUCTS_BY_SKUS_QUERY,
            variables={"skus": list(skus), "pageSize": max(len(skus), 10)},
        )
        products = data.get("products")
        if not isinstance(products, Mapping) or not isinstance(products.get("items"), list):
            raise SchemaDrift("Missing 'products.items' in SKU lookup", merchant_id=self.id)

        by_sku: dict[str, Mapping[str, Any]] = {}
        for item in products["items"]:
            if not isinstance(item, Mapping):
                continue
            sku = str(item.get("sku") or "").strip()
            if sku:
                by_sku[sku] = item
                price_range = item.get("price_range")
                if isinstance(price_range, Mapping):
                    min_p = price_range.get("minimum_price")
                    if isinstance(min_p, Mapping):
                        fin = min_p.get("final_price")
                        if isinstance(fin, Mapping) and fin.get("value") is not None:
                            self._offer_price_cache[sku] = from_external_pesos(fin["value"])
        return by_sku

    async def check_availability(
        self,
        items: list[QtySku],
        address: Address,
    ) -> list[Availability]:
        """P-3: Stateless zone coverage + storewide GraphQL stock check (no cart mutation)."""
        now = datetime.now(tz=UTC)
        addr_hash = address.address_hash()
        if not items:
            return []

        covered, zone_reason = await self._is_address_covered(address)
        if not covered:
            return [
                Availability(
                    merchant_id=self.id,
                    sku=req.sku,
                    deliverable=False,
                    reason=zone_reason or "outside_coverage_zone",
                    max_qty=0,
                    checked_at=now,
                    address_hash=addr_hash,
                )
                for req in items
            ]

        unique_skus = list(dict.fromkeys(req.sku for req in items))
        products_by_sku = await self._fetch_products_by_skus(unique_skus)

        results: list[Availability] = []
        for req in items:
            product = products_by_sku.get(req.sku)
            if product is None:
                results.append(
                    Availability(
                        merchant_id=self.id,
                        sku=req.sku,
                        deliverable=False,
                        reason="sku_not_found",
                        max_qty=0,
                        checked_at=now,
                        address_hash=addr_hash,
                    )
                )
                continue

            stock_status = str(product.get("stock_status") or "").upper()
            only_x = product.get("only_x_left_in_stock")
            max_qty = (
                int(only_x) if isinstance(only_x, int) and not isinstance(only_x, bool) else None
            )

            if stock_status != "IN_STOCK":
                results.append(
                    Availability(
                        merchant_id=self.id,
                        sku=req.sku,
                        deliverable=False,
                        reason="out_of_stock",
                        max_qty=0,
                        checked_at=now,
                        address_hash=addr_hash,
                    )
                )
            elif max_qty is not None and req.qty > max_qty:
                results.append(
                    Availability(
                        merchant_id=self.id,
                        sku=req.sku,
                        deliverable=False,
                        reason="exceeds_max_qty",
                        max_qty=max_qty,
                        checked_at=now,
                        address_hash=addr_hash,
                    )
                )
            else:
                results.append(
                    Availability(
                        merchant_id=self.id,
                        sku=req.sku,
                        deliverable=True,
                        reason=None,
                        max_qty=max_qty,
                        checked_at=now,
                        address_hash=addr_hash,
                    )
                )
        return results

    async def estimate_shipping(
        self,
        items: list[QtySku],
        address: Address,
    ) -> ShippingQuote:
        """P-5: Stateless policy/config-driven shipping quote without mutating cart (INV-2)."""
        covered, reason = await self._is_address_covered(address)
        if not covered:
            raise Unavailable(
                f"Address outside Vaquita delivery coverage ({reason})",
                merchant_id=self.id,
            )

        missing_skus = [req.sku for req in items if req.sku not in self._offer_price_cache]
        if missing_skus:
            await self._fetch_products_by_skus(list(dict.fromkeys(missing_skus)))

        line_totals: list[Money] = []
        for req in items:
            unit_price = self._offer_price_cache.get(req.sku)
            if unit_price is None:
                raise Unavailable(f"Unknown SKU {req.sku!r}", merchant_id=self.id)
            line_totals.append(multiply_money(unit_price, req.qty))

        subtotal = sum_money(line_totals)
        fee: Money = (
            0
            if self._config.free_over is not None and subtotal >= self._config.free_over
            else self._config.default_shipping_fee
        )
        return ShippingQuote(
            merchant_id=self.id,
            subtotal=subtotal,
            fee=fee,
            eta_text=self._config.eta_text,
            eta_min_hours=self._config.eta_min_hours,
            eta_max_hours=self._config.eta_max_hours,
            min_order=self._config.min_order,
            free_over=self._config.free_over,
            observed_at=datetime.now(tz=UTC),
        )

    def _parse_cart_snapshot(
        self,
        cart_obj: Mapping[str, Any],
        *,
        snapshot_id: str = "",
    ) -> CartSnapshot:
        cart_id = str(cart_obj.get("id") or "")
        if cart_id:
            self._cached_cart_id = cart_id

        raw_items = cart_obj.get("items")
        if not isinstance(raw_items, list):
            raise SchemaDrift("Missing 'cart.items' list", merchant_id=self.id)

        cart_items: list[CartItem] = []
        uid_map: dict[str, list[str]] = {}
        for entry in raw_items:
            if not isinstance(entry, Mapping):
                raise SchemaDrift("Invalid cart item entry", merchant_id=self.id)
            product = entry.get("product")
            prices = entry.get("prices")
            if not isinstance(product, Mapping) or not isinstance(prices, Mapping):
                raise SchemaDrift("Cart item missing product/prices", merchant_id=self.id)
            sku = str(product.get("sku") or "").strip()
            name = str(product.get("name") or "").strip()
            qty_raw = entry.get("quantity")
            if isinstance(qty_raw, bool) or not isinstance(qty_raw, int) or qty_raw <= 0:
                raise SchemaDrift("Cart item quantity must be positive int", merchant_id=self.id)
            price_obj = prices.get("price")
            row_obj = prices.get("row_total")
            if (
                not sku
                or not name
                or not isinstance(price_obj, Mapping)
                or price_obj.get("value") is None
            ):
                raise SchemaDrift("Cart item missing sku/name/price", merchant_id=self.id)

            unit_price = from_external_pesos(price_obj["value"])
            line_total = (
                from_external_pesos(row_obj["value"])
                if isinstance(row_obj, Mapping) and row_obj.get("value") is not None
                else multiply_money(unit_price, qty_raw)
            )
            uid = entry.get("uid")
            if isinstance(uid, str) and uid:
                uid_map.setdefault(sku, []).append(uid)
            cart_items.append(
                CartItem(
                    sku=sku,
                    name=name,
                    qty=qty_raw,
                    unit_price=unit_price,
                    line_total=line_total,
                    deliverable=True,
                )
            )

        self._cart_item_uids = uid_map
        subtotal = sum_money(item.line_total for item in cart_items)
        return CartSnapshot(
            merchant_id=self.id,
            captured_at=datetime.now(tz=UTC),
            items=tuple(cart_items),
            subtotal=subtotal,
            snapshot_id=snapshot_id,
        )

    async def read_cart(self) -> CartSnapshot:
        """Read current cart without mutating state (INV-2; UNVERIFIED live)."""
        await self.login()
        data = await self._graphql(_GQL_CUSTOMER_CART_QUERY, authenticated=True)
        cart_obj = data.get("customerCart")
        if not isinstance(cart_obj, Mapping):
            raise SchemaDrift("Missing 'customerCart' in response", merchant_id=self.id)
        return self._parse_cart_snapshot(cart_obj)

    async def snapshot_cart(self) -> CartSnapshot:
        """Capture a restorable CartSnapshot (INV-2)."""
        snap = await self.read_cart()
        return CartSnapshot(
            merchant_id=snap.merchant_id,
            captured_at=snap.captured_at,
            items=snap.items,
            subtotal=snap.subtotal,
            snapshot_id=snap.snapshot_id or f"vaquita-snap-{int(snap.captured_at.timestamp())}",
        )

    async def restore_cart(self, snapshot: CartSnapshot) -> None:
        """Restore cart contents to match snapshot (INV-2; UNVERIFIED live)."""
        if snapshot.merchant_id != self.id:
            raise ValueError(
                f"Snapshot belongs to {snapshot.merchant_id!r}, cannot restore to {self.id!r}"
            )
        current = await self.read_cart()
        if current.items == snapshot.items:
            return

        cart_id = self._cached_cart_id
        if not cart_id:
            raise Unavailable("Cannot restore Vaquita cart without cart_id", merchant_id=self.id)

        uids_to_remove = dict.fromkeys(
            uid
            for item in current.items
            for uid in self._cart_item_uids.get(item.sku, ())
        )
        for uid in uids_to_remove:
            await self._graphql(
                _GQL_REMOVE_FROM_CART_MUTATION,
                variables={"cartId": cart_id, "cartItemUid": uid},
                authenticated=True,
                mutation_name="removeItemFromCart",
            )

        if snapshot.items:
            cart_items = [{"sku": item.sku, "quantity": item.qty} for item in snapshot.items]
            await self._graphql(
                _GQL_ADD_TO_CART_MUTATION,
                variables={"cartId": cart_id, "cartItems": cart_items},
                authenticated=True,
                mutation_name="addProductsToCart",
            )

    async def add_to_cart_with_approval(
        self,
        items: list[QtySku],
        *,
        plan: PurchasePlan,
        policy_choice: CartPolicyChoice | None,
        plan_approval: PlanApproval | None,
    ) -> CartSnapshot:
        """Execute dual-approved add_to_cart enforcing all INV-2 rules."""
        return await execute_guarded_add_to_cart(
            self,
            items=items,
            plan=plan,
            policy_choice=policy_choice,
            plan_approval=plan_approval,
        )

    async def add_to_cart(self, items: list[QtySku]) -> CartSnapshot:
        """P-4: Add items to Magento customerCart (UNVERIFIED live; gate via INV-2)."""
        await self.login()
        if not self._cached_cart_id:
            await self.read_cart()
        cart_id = self._cached_cart_id
        if not cart_id:
            raise Unavailable("Missing Vaquita customerCart id", merchant_id=self.id)

        payload_items = [{"sku": req.sku, "quantity": req.qty} for req in items]
        data = await self._graphql(
            _GQL_ADD_TO_CART_MUTATION,
            variables={"cartId": cart_id, "cartItems": payload_items},
            authenticated=True,
            mutation_name="addProductsToCart",
        )
        res = data.get("addProductsToCart")
        if not isinstance(res, Mapping):
            raise SchemaDrift("Missing 'addProductsToCart' payload", merchant_id=self.id)
        user_errors = res.get("user_errors")
        if isinstance(user_errors, list) and user_errors:
            msg = str(user_errors[0].get("message", "addProductsToCart error"))
            raise Unavailable(f"Vaquita add_to_cart rejected: {msg}", merchant_id=self.id)
        cart_obj = res.get("cart")
        if not isinstance(cart_obj, Mapping):
            raise SchemaDrift("Missing 'addProductsToCart.cart' payload", merchant_id=self.id)
        return self._parse_cart_snapshot(cart_obj)

