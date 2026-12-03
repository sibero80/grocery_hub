"""Grupo Éxito (exito.com) VTEX IO adapter — PRIORITY 1 (WP2.1, INV-1..INV-5, INV-8).

WP0 findings (research/exito/README.md, 2026-12-02):
- `www.exito.com` is fronted by Cloudflare and answers `403 Cf-Mitigated: challenge`
  to non-browser clients (kept as an escalation fixture).
- The same VTEX account is reachable directly at its account host,
  `https://exitocol.vtexcommercestable.com.br`, which serves the unauthenticated
  catalog, Intelligent Search, regions, stateless simulation and orderForm APIs [V].
  All requests still go through the central rate limiter and the INV-1 denylist.
- Search prices are COP pesos (x100 for INV-8); simulation prices are integer
  centavos [V]. Deliverability and delivery SLAs require BOTH `postalCode` and
  `geoCoordinates` AND the resolved `regionId` as a simulation query parameter;
  without geo/region the store returns `withoutPriceFulfillment` [V].
- The single flat delivery fee ($2.500 COP observed in Bogotá) is split across the
  per-item SLA entries, so the adapter uses `simulation_fee_mode="sum"` [V].
- `VtexIdclientAutCookie_exitocol` authenticates order history (OMS) and cart
  mutations; those remain gated by INV-2/INV-5 and owner-supplied credentials.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..email_code import DEFAULT_EMAIL_WAIT_S
from ..invariants import builtin_denylist_path
from .vtex import VtexAdapter, VtexConfig

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from ..email_code import AccessKeyCodeProvider
    from ..invariants import LoginAttemptGuard
    from ..models import Address
    from ..secrets import RedactedSecret
    from .base import HttpSessionFactory

EXITO_ACCOUNT_HOST = "https://exitocol.vtexcommercestable.com.br"
EXITO_PUBLIC_SITE = "https://www.exito.com"

EXITO_DEFAULT_CONFIG = VtexConfig(
    merchant_id="exito",
    # VTEX account host: identical catalog/checkout APIs as www.exito.com but without
    # the Cloudflare Managed Challenge that blocks non-browser clients [V].
    base_url=EXITO_ACCOUNT_HOST,
    # Customer-facing links in plans must point at the shopping site, not the API host.
    public_base_url=EXITO_PUBLIC_SITE,
    sales_channel="1",
    country="COL",
    default_seller="1",
    # Éxito needs postal_code + geoCoordinates; postal alone returns withoutPriceFulfillment [V].
    region_mode="geo_coordinates",
    # Simulation ignores the price/stock context unless regionId is passed [V].
    region_in_simulation=True,
    # Search (Intelligent Search / legacy catalog) returns COP pesos; simulation centavos [V].
    search_price_unit="pesos",
    simulation_price_unit="centavos",
    # Éxito splits one flat delivery fee across item SLA entries (sum, don't dedupe) [V].
    simulation_fee_mode="sum",
    denylist_path=builtin_denylist_path("exito"),
    canary_query="leche deslactosada 1l",
    # Simulation returns minimumOrderValue: 0 and no free-shipping threshold [V].
    min_order_centavos=None,
    free_over_centavos=None,
    # Observed VTEX account cookie in browser export: VtexIdclientAutCookie_exitocol
    # (matches prefix VtexIdclientAutCookie_exito).
    auth_cookie_prefix="VtexIdclientAutCookie_exito",
    # VTEX ID scope must name the storefront account. With scope=exitocol the account
    # reports showClassicAuthentication=false (password provider off) and an unscoped
    # call answers WrongCredentials for valid credentials [V 2026-12-02].
    auth_scope="exitocol",
    first_party_seller_pattern=r"[eé]xito",
    allow_third_party_sellers=False,
)


class ExitoAdapter(VtexAdapter):
    """MerchantAdapter for Grupo Éxito (https://www.exito.com) built on VtexAdapter.

    Traffic goes to the VTEX account host, so no Cloudflare challenge is expected;
    any ``403 Cf-Mitigated: challenge`` still halts immediately without retrying
    or attempting automated challenge solving (INV-5 / §19). Owner-authenticated
    ``session_broker_cookies`` (``VtexIdclientAutCookie_exitocol``) can be injected
    for OMS/cart APIs over the central rate-limited ``HttpSessionFactory`` (INV-4).
    """

    def __init__(
        self,
        session_factory: HttpSessionFactory,
        *,
        config: VtexConfig = EXITO_DEFAULT_CONFIG,
        login_guard: LoginAttemptGuard | None = None,
        session_key: str = "default",
        denylist_patterns: Sequence[str] = (),
        session_broker_cookies: Mapping[str, str | RedactedSecret] | None = None,
        credentials: tuple[RedactedSecret, RedactedSecret] | None = None,
        access_key_provider: AccessKeyCodeProvider | None = None,
        access_key_login: RedactedSecret | None = None,
        access_key_wait_s: float = DEFAULT_EMAIL_WAIT_S,
        default_address: Address | None = None,
    ) -> None:
        if config.merchant_id != "exito":
            raise ValueError(
                f"ExitoAdapter requires merchant_id='exito', got {config.merchant_id!r}"
            )
        super().__init__(
            config=config,
            session_factory=session_factory,
            login_guard=login_guard,
            session_key=session_key,
            denylist_patterns=denylist_patterns,
            session_broker_cookies=session_broker_cookies,
            credentials=credentials,
            access_key_provider=access_key_provider,
            access_key_login=access_key_login,
            access_key_wait_s=access_key_wait_s,
            default_address=default_address,
        )
