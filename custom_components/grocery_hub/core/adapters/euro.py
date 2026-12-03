"""Euro Supermercados (eurosupermercados.com.co) VTEX IO adapter (WP2.3).

Verified WP0 facts (research/euro/README.md):
- Platform [V]: VTEX IO (account ``eurosuper``, ``vtex.render-server@8.182.0``,
  CloudFront CDN, custom ``eurosuper.delivery-modal@0.0.11``).
- Address / regionalization [V]: uses 5-digit Colombian DANE municipality codes
  (``05001`` Medellín, ``05088`` Bello, ``05266`` Envigado, ``05615`` Rionegro,
  ``05631`` Sabaneta, ``08001`` Barranquilla, ``23001`` Montería) + ``geoCoordinates``
  in ``[lon, lat]`` order. Custom geocoder ``POST /_v/address`` returns ``[lat, lon]``,
  which must be swapped to ``[lon, lat]`` for VTEX regions/simulation.
- Search [V]: Intelligent Search & Legacy Catalog return COP **pesos** (x100 for INV-8);
  pack sizes are embedded in titles (``measurementUnit`` is ``"und"``).
- Simulation [V]: stateless ``POST /api/checkout/pub/orderForms/simulation`` returns
  integer **centavos**, auto-chains ``seller: "1"`` to polygon sellers (e.g.
  ``["1", "eurosuperlainferior"]``), flags undeliverable items with
  ``cannotBeDelivered`` / ``withoutPriceFulfillment`` / ``withoutStock``, enforces
  ``minimumOrderValue: 2_000_000`` ($20.000 COP), flat ``Entrega Normal`` fee
  ($10.900 COP observed), and ``free_over=None`` ("Todos nuestros domicilios
  tienen costo de envío" per ``/terminos-y-condiciones``).
- T&C quantity cap [V]: ``/terminos-y-condiciones`` limits purchases to 5 units of the
  same SKU per order (modeled via ``max_qty_per_sku=5`` on deliverable results).
- UNVERIFIED live: authenticated ``login`` (``/api/vtexid/pub/authentication/classic/validate``),
  ``get_orders`` (``/api/oms/user/orders`` returned 401 unauthenticated [V]), and
  live ``orderForm`` cart mutations (``read_cart``/``add_to_cart``/``restore_cart``).
"""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from ..errors import SchemaDrift, Unavailable
from ..invariants import builtin_denylist_path
from .vtex import VtexAdapter, VtexConfig

if TYPE_CHECKING:
    from ..invariants import LoginAttemptGuard
    from ..models import Address, Availability, QtySku
    from ..secrets import RedactedSecret
    from .base import HttpSessionFactory

EURO_DANE_CODES: dict[str, str] = {
    "medellin": "05001",
    "bello": "05088",
    "envigado": "05266",
    "rionegro": "05615",
    "sabaneta": "05631",
    "barranquilla": "08001",
    "puerto colombia": "08001",
    "monteria": "23001",
    "bogota": "11001",
    "bogota d.c.": "11001",
}

EURO_DEFAULT_MIN_ORDER_CENTAVOS = 2_000_000  # $20.000 COP verified [V]
EURO_DEFAULT_MAX_QTY_PER_SKU = 5  # /terminos-y-condiciones [V]

EURO_DEFAULT_CONFIG = VtexConfig(
    merchant_id="euro",
    base_url="https://www.eurosupermercados.com.co",
    sales_channel="1",
    country="COL",
    default_seller="1",
    region_mode="dane_and_geo",
    search_price_unit="pesos",
    simulation_price_unit="centavos",
    denylist_path=builtin_denylist_path("euro"),
    canary_query="leche deslactosada 1l",
    min_order_centavos=EURO_DEFAULT_MIN_ORDER_CENTAVOS,
    free_over_centavos=None,
    auth_cookie_prefix="VtexIdclientAutCookie_eurosuper",
)


def _strip_accents(value: str) -> str:
    """Normalize Spanish text by stripping combining diacritics (matching DeliveryModal)."""
    decomposed = unicodedata.normalize("NFD", value)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def normalize_euro_postal_code(postal_code: str, *, city: str | None = None) -> str:
    """Normalize Colombian postal codes to 5-digit DANE municipality codes used by Euro [V].

    Euro's ``delivery-modal`` expects 5-digit DANE codes (e.g. ``05001`` for Medellín)
    rather than 6-digit 4-72 postal codes (e.g. ``050021``).
    """
    cleaned = postal_code.strip()
    if city:
        city_key = _strip_accents(city).strip().lower()
        if city_key in EURO_DANE_CODES:
            return EURO_DANE_CODES[city_key]
    if len(cleaned) == 6 and cleaned.isdigit():
        if cleaned.startswith("0500"):
            return "05001"
        if cleaned.startswith("110"):
            return "11001"
    return cleaned


class EuroAdapter(VtexAdapter):
    """MerchantAdapter for Euro Supermercados (https://www.eurosupermercados.com.co).

    Enforces INV-1..INV-5 and INV-8 via :class:`VtexAdapter`, plus Euro-specific
    5-digit DANE postal-code normalization and ``POST /_v/address`` geocoding.
    """

    def __init__(
        self,
        session_factory: HttpSessionFactory,
        *,
        config: VtexConfig = EURO_DEFAULT_CONFIG,
        login_guard: LoginAttemptGuard | None = None,
        session_key: str = "default",
        denylist_patterns: Sequence[str] = (),
        session_broker_cookies: Mapping[str, str | RedactedSecret] | None = None,
        credentials: tuple[RedactedSecret, RedactedSecret] | None = None,
        default_address: Address | None = None,
        max_qty_per_sku: int | None = EURO_DEFAULT_MAX_QTY_PER_SKU,
    ) -> None:
        if config.merchant_id != "euro":
            raise ValueError(
                f"EuroAdapter requires merchant_id='euro', got {config.merchant_id!r}"
            )
        if max_qty_per_sku is not None and max_qty_per_sku <= 0:
            raise ValueError("max_qty_per_sku must be positive when set")
        self._max_qty_per_sku = max_qty_per_sku
        self._geocode_cache: dict[str, tuple[float, float]] = {}
        super().__init__(
            config=config,
            session_factory=session_factory,
            login_guard=login_guard,
            session_key=session_key,
            denylist_patterns=denylist_patterns,
            session_broker_cookies=session_broker_cookies,
            credentials=credentials,
            default_address=default_address,
        )

    @property
    def max_qty_per_sku(self) -> int | None:
        """Return per-SKU order cap from Euro T&C (5 units) or None if disabled."""
        return self._max_qty_per_sku

    async def geocode_address(self, address: Address) -> Address:
        """Resolve street address to ``(lat, lon)`` via Euro's ``POST /_v/address`` [V].

        Euro's endpoint returns ``{"geoCoordinates": [lat, lon]}``, matching
        :attr:`Address.lat` and :attr:`Address.lon`; :meth:`Address.geo_coordinates_vtex`
        subsequently emits ``[lon, lat]`` for VTEX Checkout/Regions.
        """
        normalized_postal = normalize_euro_postal_code(address.postal_code, city=address.city)
        if address.lat is not None and address.lon is not None:
            if normalized_postal != address.postal_code:
                return replace(address, postal_code=normalized_postal)
            return address

        cache_key = address.address_hash()
        if cache_key in self._geocode_cache:
            lat, lon = self._geocode_cache[cache_key]
            return replace(address, postal_code=normalized_postal, lat=lat, lon=lon)

        if not address.street or not address.city or not address.state:
            raise ValueError(
                "euro requires lat/lon coordinates or street+city+state for /_v/address geocoding"
            )

        payload = await self._request_json(
            "POST",
            "/_v/address",
            json_body={
                "address": address.street.strip(),
                "country": address.country or self._config.country,
                "state": _strip_accents(address.state).strip(),
                "city": _strip_accents(address.city).strip(),
            },
        )
        if not isinstance(payload, Mapping):
            raise SchemaDrift(
                "Euro /_v/address returned non-object payload",
                merchant_id=self.id,
            )
        coords = payload.get("geoCoordinates")
        if (
            not isinstance(coords, list)
            or len(coords) != 2
            or isinstance(coords[0], bool)
            or isinstance(coords[1], bool)
            or not isinstance(coords[0], int | float)
            or not isinstance(coords[1], int | float)
        ):
            raise Unavailable(
                "Euro /_v/address could not geocode address",
                merchant_id=self.id,
            )
        lat = float(coords[0])
        lon = float(coords[1])
        self._geocode_cache[cache_key] = (lat, lon)
        return replace(address, postal_code=normalized_postal, lat=lat, lon=lon)

    async def _prepare_address(self, address: Address) -> Address:
        """Normalize DANE postal code and ensure geoCoordinates are populated."""
        normalized_postal = normalize_euro_postal_code(address.postal_code, city=address.city)
        prepared = (
            replace(address, postal_code=normalized_postal)
            if normalized_postal != address.postal_code
            else address
        )
        if prepared.geo_coordinates_vtex() is None:
            prepared = await self.geocode_address(prepared)
        return prepared

    async def resolve_region(self, address: Address) -> str | None:
        """Resolve VTEX regionId after normalizing DANE code and geoCoordinates."""
        prepared = await self._prepare_address(address)
        return await super().resolve_region(prepared)

    async def _simulate_order_form(
        self,
        items: Sequence[QtySku],
        address: Address,
    ) -> Mapping[str, Any]:
        """Run stateless simulation using Euro's 5-digit DANE code and [lon, lat] coords."""
        prepared = await self._prepare_address(address)
        return await super()._simulate_order_form(items, prepared)

    async def check_availability(
        self,
        items: list[QtySku],
        address: Address,
    ) -> list[Availability]:
        """P-3: Check deliverability via stateless simulation and apply T&C max_qty cap."""
        results = await super().check_availability(items, address)
        if self._max_qty_per_sku is None:
            return results
        return [
            replace(avail, max_qty=self._max_qty_per_sku)
            if avail.deliverable and avail.max_qty is None
            else avail
            for avail in results
        ]
