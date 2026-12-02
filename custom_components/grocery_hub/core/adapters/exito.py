"""Grupo Éxito (exito.com) VTEX IO adapter — PRIORITY 1 (WP2.1, INV-1..INV-5, INV-8).

WP0 Status (research/exito/README.md):
- Platform confirmed as VTEX IO (specs.md §3.1).
- Live HTTP reconnaissance was halted at HTTP 403 (`Cf-Mitigated: challenge`,
  `Server: cloudflare`) per specs.md §19. Therefore all live endpoint schemas,
  regionalization quirks (`regionId` / `vtex_segment`), order history line-item
  fields, shipping fees, and free-shipping thresholds on exito.com remain
  `UNVERIFIED` until exercised via owner-injected `session_broker_cookies`
  (including `cf_clearance` + `VtexIdclientAutCookie_exito`) or a residential IP.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .vtex import VtexAdapter, VtexConfig

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from ..invariants import LoginAttemptGuard
    from ..models import Address
    from ..secrets import RedactedSecret
    from .base import HttpSessionFactory

EXITO_DEFAULT_CONFIG = VtexConfig(
    merchant_id="exito",
    base_url="https://www.exito.com",
    sales_channel="1",
    country="COL",
    default_seller="1",
    # UNVERIFIED live on exito.com (blocked by Cloudflare in WP0); VTEX default postal_code.
    region_mode="postal_code",
    # UNVERIFIED live on exito.com; standard VTEX Intelligent Search returns COP pesos.
    search_price_unit="pesos",
    # UNVERIFIED live on exito.com; standard VTEX Checkout/OMS returns integer centavos.
    simulation_price_unit="centavos",
    denylist_path="research/exito/denylist.txt",
    canary_query="leche deslactosada 1l",
    min_order_centavos=None,
    free_over_centavos=None,
    # Observed VTEX account cookie in browser export: VtexIdclientAutCookie_exitocol
    # (matches prefix VtexIdclientAutCookie_exito).
    auth_cookie_prefix="VtexIdclientAutCookie_exito",
    first_party_seller_pattern=r"[eé]xito",
    allow_third_party_sellers=False,
)


class ExitoAdapter(VtexAdapter):
    """MerchantAdapter for Grupo Éxito (https://www.exito.com) built on VtexAdapter.

    Supports owner-authenticated ``session_broker_cookies`` injection (§4 / §6.4)
    so ``cf_clearance`` and ``VtexIdclientAutCookie_exito*`` cookies can be
    reused over the central rate-limited ``HttpSessionFactory`` (INV-4).
    Any Cloudflare ``403 Cf-Mitigated: challenge`` halts immediately without
    retrying or attempting automated challenge solving (INV-5 / §19).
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
            default_address=default_address,
        )
