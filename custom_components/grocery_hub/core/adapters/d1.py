"""Tiendas D1 (d1.com.co) VTEX IO adapter (WP2.2, INV-1..INV-5, INV-8).

WP0 Status (research/d1/README.md):
- Platform verified as VTEX IO (account ``d1tiendas``, ``https://www.d1.com.co``,
  CloudFront CDN, zero WAF/429 challenges on polite requests).
- Regionalization verified as polygon/dark-store based (e.g. ``d1ats12109cc``
  Medellin-Sur, ``d1bon11808cc`` Bogota 7agosto, ``d1nacional``).
  ``/api/checkout/pub/regions`` with ``postalCode`` alone returns ``sellers: []``;
  ``geoCoordinates`` (``[lon, lat]``) is required to resolve regional sellers and
  polygon deliverability/shipping fees.
- P-2 (search), P-3 (check_availability via stateless ``orderForms/simulation``),
  and P-5 (estimate_shipping via stateless ``orderForms/simulation``) are verified
  against live unauthenticated endpoints. Search APIs return COP pesos (scaled
  ``* 100`` to integer centavos); simulation/orderForm endpoints return integer
  centavos.
- P-1 (``/api/oms/user/orders`` returned HTTP 401 unauthenticated), P-4
  (``add_to_cart`` / ``restore_cart``), and live login flows (classic, email
  access-key OTP, Google OAuth) remain ``UNVERIFIED`` live until Phase-1
  authenticated testing.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from ..errors import Unavailable
from ..invariants import builtin_denylist_path
from ..models import (
    AdapterCapabilities,
    Address,
    Availability,
    CapabilityMode,
    QtySku,
    ShippingQuote,
)
from .vtex import VtexAdapter, VtexConfig

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from ..invariants import LoginAttemptGuard
    from ..secrets import RedactedSecret
    from .base import HttpSessionFactory

D1_DEFAULT_CONFIG = VtexConfig(
    merchant_id="d1",
    base_url="https://www.d1.com.co",
    sales_channel="1",
    country="COL",
    default_seller="1",
    region_mode="geo_coordinates",
    search_price_unit="pesos",
    simulation_price_unit="centavos",
    denylist_path=builtin_denylist_path("d1"),
    canary_query="leche deslactosada 1l",
    # Simulation returns minimumOrderValue=0 and no free-shipping tier observed in WP0.
    min_order_centavos=None,
    free_over_centavos=None,
    # UNVERIFIED live auth cookie suffix; standard VTEX account cookie for d1tiendas.
    auth_cookie_prefix="VtexIdclientAutCookie_d1tiendas",
    capabilities=AdapterCapabilities(
        get_orders=CapabilityMode.API,
        search=CapabilityMode.API,
        check_availability=CapabilityMode.API,
        add_to_cart=CapabilityMode.API,
        estimate_shipping=CapabilityMode.API,
    ),
)


class D1Adapter(VtexAdapter):
    """MerchantAdapter for Tiendas D1 (https://www.d1.com.co) built on VtexAdapter.

    D1 relies on VTEX white-label polygon sellers resolved via ``[lon, lat]``
    ``geoCoordinates``. When an ``Address`` omits coordinates, D1 cannot assign
    a polygon store, so this adapter degrades gracefully instead of making
    un-geolocated region/simulation calls that yield empty seller lists.
    """

    def __init__(
        self,
        session_factory: HttpSessionFactory,
        *,
        config: VtexConfig = D1_DEFAULT_CONFIG,
        login_guard: LoginAttemptGuard | None = None,
        session_key: str = "default",
        denylist_patterns: Sequence[str] = (),
        session_broker_cookies: Mapping[str, str | RedactedSecret] | None = None,
        credentials: tuple[RedactedSecret, RedactedSecret] | None = None,
        default_address: Address | None = None,
    ) -> None:
        if config.merchant_id != "d1":
            raise ValueError(f"D1Adapter requires merchant_id='d1', got {config.merchant_id!r}")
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

    async def resolve_region(self, address: Address) -> str | None:
        """Resolve polygon regionId when geoCoordinates exist; return None otherwise."""
        if address.geo_coordinates_vtex() is None:
            return None
        return await super().resolve_region(address)

    async def check_availability(
        self,
        items: list[QtySku],
        address: Address,
    ) -> list[Availability]:
        """P-3: Run stateless simulation when coordinates exist; flag missing coords cleanly."""
        if not items:
            return []
        if address.geo_coordinates_vtex() is None:
            checked_at = datetime.now(tz=UTC)
            addr_hash = address.address_hash()
            return [
                Availability(
                    merchant_id=self.id,
                    sku=item.sku,
                    deliverable=False,
                    reason="missing_geo_coordinates",
                    max_qty=0,
                    checked_at=checked_at,
                    address_hash=addr_hash,
                )
                for item in items
            ]
        return await super().check_availability(items, address)

    async def estimate_shipping(
        self,
        items: list[QtySku],
        address: Address,
    ) -> ShippingQuote:
        """P-5: Estimate polygon shipping via stateless simulation; require geoCoordinates."""
        if items and address.geo_coordinates_vtex() is None:
            raise Unavailable(
                "D1 requires lat/lon geoCoordinates to estimate polygon shipping",
                merchant_id=self.id,
                detail="missing_geo_coordinates",
            )
        return await super().estimate_shipping(items, address)
