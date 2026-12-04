"""Shared VTEX IO base adapter and configuration (§6.1, §6.2, INV-1..INV-5, INV-8)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import quote, urlencode
from uuid import uuid4

from ..email_code import DEFAULT_EMAIL_WAIT_S
from ..errors import (
    AuthError,
    ParseError,
    RateLimited,
    SchemaDrift,
    Unavailable,
)
from ..invariants import (
    DEFAULT_DENYLIST_PATTERNS,
    LoginAttemptGuard,
    assert_adapter_has_no_place_order,
    assert_url_not_denylisted,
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
from ..money import Money, ensure_money, from_external_pesos, from_vtex_minor_units, multiply_money
from ..secrets import RedactedSecret, redact_text
from .base import (
    HttpResponse,
    HttpSessionFactory,
    RateLimitedHttpClient,
    execute_guarded_add_to_cart,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ..email_code import AccessKeyCodeProvider

_LOGGER = logging.getLogger(__name__)

type RegionMode = Literal["postal_code", "geo_coordinates", "dane_and_geo"]
type PriceUnit = Literal["pesos", "centavos"]
type SimulationFeeMode = Literal["dedupe", "sum"]

_VALID_REGION_MODES: frozenset[str] = frozenset(
    {"postal_code", "geo_coordinates", "dane_and_geo"}
)
_VALID_PRICE_UNITS: frozenset[str] = frozenset({"pesos", "centavos"})
_VALID_FEE_MODES: frozenset[str] = frozenset({"dedupe", "sum"})

_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_ETA_RE = re.compile(r"^\s*(\d+)\s*(m|min|h|hr|hrs|d|bd)\s*$", re.IGNORECASE)
VTEX_MAX_CATALOG_RESULTS = 2500
VTEX_SKU_BATCH_SIZE = 25
_VTEX_RESOURCES_RE = re.compile(r"^\s*(\d+)\s*-\s*(-?\d+)\s*/\s*(\d+)\s*$")
_CF_CHALLENGE_MARKERS: tuple[str, ...] = (
    "challenges.cloudflare.com",
    "just a moment...",
    "cf-browser-verification",
    "cf_chl_opt",
)
_CORE_DIR = Path(__file__).resolve().parents[1]
_COMPONENT_DIR = Path(__file__).resolve().parents[2]
_REPO_ROOT = Path(__file__).resolve().parents[4]


def _parse_vtex_datetime(value: object) -> datetime:
    """Parse an ISO-8601 timestamp returned by VTEX APIs as timezone-aware UTC/offset."""
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if not isinstance(value, str) or not value.strip():
        raise SchemaDrift(f"Expected non-empty ISO timestamp, got {value!r}")
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise SchemaDrift(f"Invalid VTEX ISO timestamp {value!r}") from exc
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _parse_shipping_estimate_hours(estimate: str | None) -> tuple[int | None, int | None]:
    """Convert VTEX shippingEstimate strings (e.g. '19h', '1d', '1bd') to (min_h, max_h)."""
    if not estimate:
        return None, None
    match = _ETA_RE.match(estimate)
    if match is None:
        return None, None
    amount = int(match.group(1))
    unit = match.group(2).lower()
    if unit in ("m", "min"):
        hours = max(1, (amount + 59) // 60)
        return 0, hours
    if unit in ("h", "hr", "hrs"):
        return amount, amount
    if unit == "d":
        hours = amount * 24
        return hours, hours
    if unit == "bd":
        # Business days can span weekends; upper bound conservatively doubles single-day window.
        return amount * 24, max(amount * 24, amount * 48)
    return None, None


def _format_delivery_window(sla: Mapping[str, Any]) -> str | None:
    """Extract a readable delivery window string from a VTEX SLA payload."""
    window = sla.get("deliveryWindow")
    if isinstance(window, Mapping):
        start = window.get("startDateUtc")
        end = window.get("endDateUtc")
        if start and end:
            return f"{start}..{end}"
    available = sla.get("availableDeliveryWindows")
    if isinstance(available, list) and available:
        first = available[0]
        if isinstance(first, Mapping):
            start = first.get("startDateUtc")
            end = first.get("endDateUtc")
            if start and end:
                return f"{start}..{end}"
    est_date = sla.get("shippingEstimateDate")
    if isinstance(est_date, str) and est_date.strip():
        return est_date.strip()
    return None


def _is_cloudflare_challenge(
    status: int,
    headers: Mapping[str, str],
    body_text: str,
) -> bool:
    """Detect Cloudflare Managed Challenge / WAF block responses without probing."""
    if status != 403:
        return False
    lower_headers = {str(k).lower(): str(v).lower() for k, v in headers.items()}
    if lower_headers.get("cf-mitigated") == "challenge":
        return True
    lower_body = body_text.lower()
    if any(marker in lower_body for marker in _CF_CHALLENGE_MARKERS):
        return True
    return lower_headers.get("server") == "cloudflare" and "challenge" in lower_body


def parse_vtex_resources_header(header: str | None) -> tuple[int, int, int] | None:
    """Parse VTEX ``resources`` pagination header (``"0-49/1234"``) respecting the 2500 cap."""
    if not isinstance(header, str):
        return None
    match = _VTEX_RESOURCES_RE.match(header)
    if match is None:
        return None
    start = int(match.group(1))
    end = int(match.group(2))
    total = int(match.group(3))
    if end < -1:
        return None
    if end == -1:
        if start != 0 or total != 0:
            return None
    elif end < start:
        return None
    capped_total = min(total, VTEX_MAX_CATALOG_RESULTS)
    return start, end, capped_total


def _resolve_denylist_path(path: Path | str) -> Path:
    """Resolve denylist path directly or relative to core/, component/, or repo root."""
    candidate = Path(path)
    if candidate.is_absolute() or candidate.exists():
        return candidate
    for base in (_CORE_DIR, _COMPONENT_DIR, _REPO_ROOT):
        base_candidate = base / candidate
        if base_candidate.exists():
            return base_candidate
    return candidate


@dataclass(frozen=True, slots=True)
class VtexConfig:
    """Per-merchant configuration capturing VTEX IO store quirks (§6.2, WP0)."""

    merchant_id: str
    base_url: str
    # Optional customer-facing storefront used only to build product links when the
    # API host differs from the shopping site (e.g. exito.com vs its VTEX account host).
    public_base_url: str | None = None
    sales_channel: str = "1"
    country: str = "COL"
    default_seller: str = "1"
    region_mode: RegionMode = "postal_code"
    # Some VTEX storefronts only price/deliver correctly when the simulation call
    # carries the resolved regionId; the storefront pins it in vtex_segment.
    region_in_simulation: bool = False
    search_price_unit: PriceUnit = "pesos"
    simulation_price_unit: PriceUnit = "centavos"
    # VTEX may split one basket shipping fee across the per-item SLA entries
    # ("sum") or repeat the full fee per package ("dedupe").
    simulation_fee_mode: SimulationFeeMode = "dedupe"
    denylist_path: Path | str | None = None
    canary_query: str = "leche deslactosada 1l"
    min_order_centavos: Money | None = None
    free_over_centavos: Money | None = None
    auth_cookie_prefix: str = "VtexIdclientAutCookie_"
    # VTEX ID scope names the account the login is validated against. Omitting it
    # makes VTEX fall back to a default scope, which reports a disabled provider as
    # "WrongCredentials" and burns INV-5 attempts on a credentials bug [V: exitocol].
    auth_scope: str | None = None
    locale: str = "es-CO"
    use_region_in_search: bool = True
    oms_page_size: int = 15
    max_oms_pages: int = 20
    user_agent: str = _DEFAULT_USER_AGENT
    first_party_seller_pattern: str | None = None
    allow_third_party_sellers: bool = False
    capabilities: AdapterCapabilities = field(
        default_factory=lambda: AdapterCapabilities(
            get_orders=CapabilityMode.API,
            search=CapabilityMode.API,
            check_availability=CapabilityMode.API,
            add_to_cart=CapabilityMode.API,
            estimate_shipping=CapabilityMode.API,
        )
    )

    def __post_init__(self) -> None:
        if not self.merchant_id.strip():
            raise ValueError("VtexConfig.merchant_id must be non-empty")
        normalized_url = self.base_url.strip().rstrip("/")
        if not normalized_url.startswith(("http://", "https://")):
            raise ValueError(f"VtexConfig.base_url must be http(s) URL, got {self.base_url!r}")
        object.__setattr__(self, "base_url", normalized_url)
        if self.public_base_url is not None:
            normalized_public = self.public_base_url.strip().rstrip("/")
            if not normalized_public.startswith(("http://", "https://")):
                raise ValueError(
                    f"VtexConfig.public_base_url must be http(s) URL, got {self.public_base_url!r}"
                )
            object.__setattr__(self, "public_base_url", normalized_public)

        if self.simulation_fee_mode not in _VALID_FEE_MODES:
            raise ValueError(
                f"Invalid VtexConfig.simulation_fee_mode: {self.simulation_fee_mode!r}"
            )
        if self.region_mode not in _VALID_REGION_MODES:
            raise ValueError(f"Invalid VtexConfig.region_mode: {self.region_mode!r}")
        if self.search_price_unit not in _VALID_PRICE_UNITS:
            raise ValueError(f"Invalid VtexConfig.search_price_unit: {self.search_price_unit!r}")
        if self.simulation_price_unit not in _VALID_PRICE_UNITS:
            raise ValueError(
                f"Invalid VtexConfig.simulation_price_unit: {self.simulation_price_unit!r}"
            )
        if self.min_order_centavos is not None:
            ensure_money(self.min_order_centavos, field_name="VtexConfig.min_order_centavos")
        if self.free_over_centavos is not None:
            ensure_money(self.free_over_centavos, field_name="VtexConfig.free_over_centavos")
        if self.auth_scope is not None and not self.auth_scope.strip():
            raise ValueError("VtexConfig.auth_scope must be non-empty when set")
        if self.oms_page_size <= 0 or self.max_oms_pages <= 0:
            raise ValueError("oms_page_size and max_oms_pages must be positive")
        if self.first_party_seller_pattern is not None:
            if not self.first_party_seller_pattern.strip():
                raise ValueError(
                    "VtexConfig.first_party_seller_pattern must be non-empty when set"
                )
            try:
                re.compile(self.first_party_seller_pattern, re.IGNORECASE)
            except re.error as exc:
                raise ValueError(
                    f"Invalid VtexConfig.first_party_seller_pattern: {exc}"
                ) from exc


class VtexAdapter:
    """Shared VTEX IO MerchantAdapter base class enforcing INV-1..INV-5 and INV-8.

    NEVER defines ``place_order`` (INV-1).
    NEVER creates ad-hoc ``aiohttp.ClientSession`` instances (INV-4).
    """

    def __init__(
        self,
        config: VtexConfig,
        session_factory: HttpSessionFactory,
        *,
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
        self._config = config
        self.id: str = config.merchant_id
        self._session_factory = session_factory
        self._session_key = session_key
        self._login_guard = login_guard if login_guard is not None else LoginAttemptGuard()
        self._credentials = credentials
        self._access_key_provider = access_key_provider
        self._access_key_login = access_key_login
        self._access_key_wait_s = access_key_wait_s
        self._default_address = default_address

        patterns: list[str] = list(DEFAULT_DENYLIST_PATTERNS)
        if config.denylist_path is not None:
            resolved = _resolve_denylist_path(config.denylist_path)
            if not resolved.exists():
                raise FileNotFoundError(
                    f"Configured denylist_path does not exist: {config.denylist_path}"
                )
            patterns.extend(load_denylist_file(resolved))
        patterns.extend(denylist_patterns)
        self._denylist_patterns: tuple[str, ...] = tuple(dict.fromkeys(patterns))

        self._region_cache: dict[str, str] = {}
        self._active_region_id: str | None = None
        self._order_form_id: str | None = None
        self._logged_in: bool = False
        # Concurrent service calls must not each request an access key: the second
        # code would be spent on a stale token and burn an INV-5 login attempt.
        self._login_lock = asyncio.Lock()
        self._first_party_seller_re: re.Pattern[str] | None = (
            re.compile(config.first_party_seller_pattern, re.IGNORECASE)
            if config.first_party_seller_pattern is not None
            else None
        )

        if session_broker_cookies:
            self.inject_session_cookies(session_broker_cookies)

        assert_adapter_has_no_place_order(self)

    @property
    def config(self) -> VtexConfig:
        """Return immutable VTEX merchant configuration."""
        return self._config

    @property
    def login_guard(self) -> LoginAttemptGuard:
        """Return INV-5 LoginAttemptGuard tracking login failures/challenges."""
        return self._login_guard

    @property
    def denylist_patterns(self) -> tuple[str, ...]:
        """Return active INV-1 URL denylist patterns."""
        return self._denylist_patterns

    def _http(self) -> RateLimitedHttpClient:
        """Obtain the shared rate-limited HTTP client from HttpSessionFactory (INV-4)."""
        return self._session_factory.for_merchant(self.id, session_key=self._session_key)

    def configure_access_key(
        self,
        *,
        provider: AccessKeyCodeProvider | None,
        login: RedactedSecret | None,
        wait_s: float | None = None,
    ) -> None:
        """Configure or update the owner-delegated email access-key provider (ADR-005)."""
        self._access_key_provider = provider
        self._access_key_login = login
        if wait_s is not None:
            self._access_key_wait_s = wait_s

    def configure_auth(
        self,
        *,
        credentials: tuple[RedactedSecret, RedactedSecret] | None = None,
        session_broker_cookies: Mapping[str, str | RedactedSecret] | None = None,
    ) -> None:
        """Configure credentials and/or session-broker cookies after initialization."""
        if credentials is not None:
            self._credentials = credentials
        if session_broker_cookies:
            self.inject_session_cookies(session_broker_cookies)

    def inject_session_cookies(
        self,
        cookies: Mapping[str, str | RedactedSecret],
    ) -> None:
        """Load session-broker cookies into the merchant cookie jar without logging values."""
        plain_cookies: dict[str, str] = {}
        for name, val in cookies.items():
            clean_name = str(name).strip()
            if not clean_name:
                continue
            raw_val = val.reveal() if isinstance(val, RedactedSecret) else str(val)
            if raw_val:
                plain_cookies[clean_name] = raw_val
        if plain_cookies:
            self._http().set_cookies(plain_cookies)

    def _has_auth_cookie(self) -> bool:
        """Check whether the cookie jar holds a non-empty VTEX auth cookie."""
        prefix = self._config.auth_cookie_prefix
        cookies = self._http().get_cookies()
        return any(
            name.startswith(prefix) and bool(value.strip())
            for name, value in cookies.items()
        )

    def capabilities(self) -> AdapterCapabilities:
        """Declare how each primitive P-1..P-5 is backed."""
        return self._config.capabilities

    async def health_canary(self) -> bool:
        """Run a cheap schema-drift canary query; raise SchemaDrift on breakage."""
        offers = await self.search(self._config.canary_query, limit=3)
        if not offers:
            raise SchemaDrift(
                f"Canary query {self._config.canary_query!r} returned zero offers",
                merchant_id=self.id,
            )
        for offer in offers:
            if not offer.sku or not offer.name:
                raise SchemaDrift(
                    "Canary offer missing required sku or name",
                    merchant_id=self.id,
                )
            ensure_money(offer.price, field_name="canary.offer.price")
            if offer.price <= 0:
                raise SchemaDrift(
                    f"Canary offer {offer.sku!r} has non-positive price {offer.price}",
                    merchant_id=self.id,
                )
        return True

    async def run_canary(self) -> bool:
        """Alias for health_canary() for callers using §6.1 canary naming."""
        return await self.health_canary()

    def _build_url(
        self,
        path_or_url: str,
        params: Mapping[str, str] | Sequence[tuple[str, str]] | None = None,
    ) -> str:
        """Construct an absolute VTEX URL and enforce INV-1 denylist before any request."""
        if path_or_url.startswith(("http://", "https://")):
            url = path_or_url
        else:
            path = path_or_url if path_or_url.startswith("/") else f"/{path_or_url}"
            url = f"{self._config.base_url}{path}"
        if params:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}{urlencode(params)}"
        assert_url_not_denylisted(url, self._denylist_patterns, merchant_id=self.id)
        return url

    def _default_headers(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        """Build polite single-UA headers (§10; no UA rotation)."""
        headers = {
            "User-Agent": self._config.user_agent,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": f"{self._config.locale},es;q=0.9,en;q=0.8",
        }
        if extra:
            headers.update(extra)
        return headers

    @staticmethod
    def _header_ci(headers: Mapping[str, str], name: str) -> str | None:
        """Case-insensitive lookup in response headers."""
        target = name.lower()
        for key, value in headers.items():
            if str(key).lower() == target:
                return str(value)
        return None

    async def _request_json_with_headers(
        self,
        method: str,
        path_or_url: str,
        *,
        params: Mapping[str, str] | Sequence[tuple[str, str]] | None = None,
        json_body: object | None = None,
        form_data: Mapping[str, str] | None = None,
        extra_headers: Mapping[str, str] | None = None,
        allow_statuses: tuple[int, ...] = (200, 206),
    ) -> tuple[Any, Mapping[str, str]]:
        """Execute a single rate-limited, denylist-checked HTTP call returning (JSON, headers)."""
        url = self._build_url(path_or_url, params=params)
        kwargs: dict[str, object] = {"headers": self._default_headers(extra_headers)}
        if json_body is not None:
            kwargs["json"] = json_body
        elif form_data is not None:
            kwargs["data"] = dict(form_data)

        resp: HttpResponse = await self._http().request(method.upper(), url, **kwargs)

        if resp.status == 403:
            body_text = await resp.text()
            if _is_cloudflare_challenge(resp.status, resp.headers, body_text):
                # §19 / INV-4: Never retry or evade Cloudflare challenges; stop immediately.
                raise Unavailable(
                    f"Cloudflare challenge (HTTP 403) blocked {self.id}",
                    merchant_id=self.id,
                    detail="cloudflare_challenge",
                )
            raise AuthError(
                f"HTTP 403 Forbidden from {self.id}",
                merchant_id=self.id,
            )

        if resp.status == 401:
            raise AuthError(
                f"HTTP 401 Unauthorized from {self.id}; session expired or unauthenticated",
                merchant_id=self.id,
                needs_owner_action=True,
            )

        if resp.status == 429:
            retry_after_raw = resp.headers.get("Retry-After") or resp.headers.get("retry-after")
            retry_after: float | None = None
            if retry_after_raw is not None:
                try:
                    retry_after = float(retry_after_raw)
                except ValueError:
                    retry_after = None
            raise RateLimited(
                f"HTTP 429 rate limited by {self.id}",
                merchant_id=self.id,
                retry_after_seconds=retry_after,
            )

        if resp.status >= 500:
            raise Unavailable(
                f"HTTP {resp.status} server error from {self.id}",
                merchant_id=self.id,
            )

        if resp.status not in allow_statuses:
            raise Unavailable(
                f"Unexpected HTTP {resp.status} from {self.id}",
                merchant_id=self.id,
            )

        try:
            payload = await resp.json()
        except Exception as exc:
            raise ParseError(
                f"Failed to decode JSON response from {self.id}: {exc}",
                merchant_id=self.id,
            ) from exc
        return payload, resp.headers

    async def _request_json(
        self,
        method: str,
        path_or_url: str,
        *,
        params: Mapping[str, str] | Sequence[tuple[str, str]] | None = None,
        json_body: object | None = None,
        form_data: Mapping[str, str] | None = None,
        extra_headers: Mapping[str, str] | None = None,
        allow_statuses: tuple[int, ...] = (200, 206),
    ) -> Any:  # noqa: ANN401
        """Execute a single rate-limited, denylist-checked HTTP call and decode JSON."""
        payload, _ = await self._request_json_with_headers(
            method,
            path_or_url,
            params=params,
            json_body=json_body,
            form_data=form_data,
            extra_headers=extra_headers,
            allow_statuses=allow_statuses,
        )
        return payload

    async def login(self) -> None:
        """Establish or reuse an authenticated VTEX session (idempotent, INV-5 enforced)."""
        ensure_cookies = getattr(self._http(), "_ensure_cookies_loaded", None)
        if callable(ensure_cookies):
            await ensure_cookies()
        if self._logged_in and self._has_auth_cookie():
            return

        # Serialize the whole handshake: a concurrent caller waits here and then
        # reuses the cookie instead of sending a second access-key email.
        async with self._login_lock:
            if self._logged_in and self._has_auth_cookie():
                return
            await self._login_unlocked()

    async def _login_unlocked(self) -> None:
        """Run one login handshake while holding ``_login_lock``."""
        self._login_guard.check_allowed(self.id)

        auth_params: dict[str, str] = {"locale": self._config.locale}
        if self._config.auth_scope is not None:
            auth_params["scope"] = self._config.auth_scope

        try:
            auth_start = await self._request_json(
                "GET",
                "/api/vtexid/pub/authentication/start",
                params=auth_params,
            )
        except Unavailable as exc:
            if exc.detail == "cloudflare_challenge":
                self._login_guard.record_failure(self.id, challenge="waf")
            raise

        if not isinstance(auth_start, Mapping):
            raise SchemaDrift(
                "VTEX authentication/start returned non-object payload",
                merchant_id=self.id,
            )

        if auth_start.get("isAuthenticated") is True or self._has_auth_cookie():
            self._login_guard.record_success(self.id)
            self._logged_in = True
            return

        show_classic = bool(auth_start.get("showClassicAuthentication", False))
        show_access_key = bool(auth_start.get("showAccessKeyAuthentication", False))

        auth_token = auth_start.get("authenticationToken")
        if not isinstance(auth_token, str) or not auth_token:
            raise SchemaDrift(
                "VTEX authentication/start missing authenticationToken",
                merchant_id=self.id,
            )

        email_login = self._access_key_login
        if email_login is None and self._credentials is not None:
            email_login = self._credentials[0]

        if (
            not show_classic
            and show_access_key
            and self._access_key_provider is not None
            and email_login is not None
        ):
            # ADR-005: the account has no password provider, so ask the owner's n8n
            # workflow (Gmail label EXITO) for the emailed access key and finish here.
            await self._login_with_access_key(auth_token, auth_params, email_login)
            return

        if self._credentials is None:
            if not show_classic and show_access_key:
                # Store requires OTP/access-key or OAuth; escalate immediately per INV-5.
                self._login_guard.record_failure(self.id, challenge="otp")
            self._login_guard.record_failure(self.id)
            raise AuthError(
                f"No session_broker_cookies or credentials available for {self.id}",
                merchant_id=self.id,
                needs_owner_action=True,
            )

        if not show_classic:
            challenge = "otp" if show_access_key else "oauth"
            self._login_guard.record_failure(self.id, challenge=challenge)

        email_secret, password_secret = self._credentials
        try:
            validate_resp = await self._request_json(
                "POST",
                "/api/vtexid/pub/authentication/classic/validate",
                params=auth_params,
                form_data={
                    "authenticationToken": auth_token,
                    "login": email_secret.reveal(),
                    "password": password_secret.reveal(),
                },
            )
        except Unavailable as exc:
            if exc.detail == "cloudflare_challenge":
                self._login_guard.record_failure(self.id, challenge="waf")
            raise
        except AuthError:
            self._login_guard.record_failure(self.id)
            raise

        self._apply_auth_response(validate_resp, phase="classic")

    async def _login_with_access_key(
        self,
        auth_token: str,
        auth_params: Mapping[str, str],
        login_secret: RedactedSecret,
    ) -> None:
        """Complete passwordless login by fetching the emailed access key (ADR-005)."""
        provider = self._access_key_provider
        if provider is None:  # pragma: no cover - guarded by the caller
            raise AuthError(
                f"No access-key provider configured for {self.id}",
                merchant_id=self.id,
                needs_owner_action=True,
            )

        requested_at = datetime.now(tz=UTC)
        login_email = login_secret.reveal()

        try:
            await self._request_json(
                "POST",
                "/api/vtexid/pub/authentication/accesskey/send",
                params=auth_params,
                form_data={"authenticationToken": auth_token, "login": login_email},
            )
        except Unavailable as exc:
            if exc.detail == "cloudflare_challenge":
                self._login_guard.record_failure(self.id, challenge="waf")
            raise
        except AuthError:
            self._login_guard.record_failure(self.id)
            raise

        try:
            code = await provider.fetch_code(
                merchant_id=self.id,
                login=login_email,
                since=requested_at,
                timeout_s=self._access_key_wait_s,
            )
        except Unavailable:
            # The handoff service failed before any code was submitted. That is an
            # infrastructure outage, not a rejected login, so it must not consume
            # an INV-5 attempt (two n8n 502s would otherwise lock the merchant).
            _LOGGER.warning(
                "Access-key handoff unavailable for %s; not counting as a login failure",
                self.id,
            )
            raise

        if code is None:
            self._login_guard.record_failure(self.id, challenge="otp")
            raise AuthError(
                f"No access-key email reached the handoff for {self.id}",
                merchant_id=self.id,
                needs_owner_action=True,
                challenge_type="otp",
            )

        try:
            validate_resp = await self._request_json(
                "POST",
                "/api/vtexid/pub/authentication/accesskey/validate",
                params=auth_params,
                form_data={
                    "authenticationToken": auth_token,
                    "login": login_email,
                    "accesskey": code,
                },
            )
        except Unavailable as exc:
            if exc.detail == "cloudflare_challenge":
                self._login_guard.record_failure(self.id, challenge="waf")
            raise
        except AuthError:
            self._login_guard.record_failure(self.id)
            raise

        self._apply_auth_response(validate_resp, phase="accesskey")

    def _apply_auth_response(self, payload: object, *, phase: str) -> None:
        """Validate a VTEX authStatus payload, store the auth cookie, update INV-5 state."""
        if not isinstance(payload, Mapping):
            raise SchemaDrift(
                f"VTEX {phase}/validate returned non-object payload",
                merchant_id=self.id,
            )

        auth_status = str(payload.get("authStatus") or "")
        status_lower = auth_status.lower()
        if "captcha" in status_lower:
            self._login_guard.record_failure(self.id, challenge="captcha")
        if any(tok in status_lower for tok in ("otp", "accesskey", "2fa", "mfa", "code")):
            self._login_guard.record_failure(self.id, challenge="otp")

        if auth_status != "Success":
            self._login_guard.record_failure(self.id)
            raise AuthError(
                f"VTEX {phase} login failed with authStatus={auth_status!r}",
                merchant_id=self.id,
            )

        auth_cookie = payload.get("authCookie")
        if isinstance(auth_cookie, Mapping):
            cookie_name = auth_cookie.get("Name") or auth_cookie.get("name")
            cookie_value = auth_cookie.get("Value") or auth_cookie.get("value")
            if isinstance(cookie_name, str) and isinstance(cookie_value, str) and cookie_value:
                self._http().set_cookies({cookie_name: cookie_value})

        self._login_guard.record_success(self.id)
        self._logged_in = True

    async def resolve_region(self, address: Address) -> str | None:
        """Resolve and cache VTEX regionId for address according to config.region_mode."""
        addr_hash = address.address_hash()
        if addr_hash in self._region_cache:
            self._active_region_id = self._region_cache[addr_hash]
            return self._active_region_id

        params: dict[str, str] = {
            "country": address.country or self._config.country,
            "postalCode": address.postal_code,
        }
        geo = address.geo_coordinates_vtex()
        if self._config.region_mode in ("geo_coordinates", "dane_and_geo"):
            if geo is None:
                raise ValueError(
                    f"{self.id} requires lat/lon coordinates for region_mode="
                    f"{self._config.region_mode!r}"
                )
            params["geoCoordinates"] = f"{geo[0]};{geo[1]}"
        elif geo is not None:
            params["geoCoordinates"] = f"{geo[0]};{geo[1]}"

        payload = await self._request_json("GET", "/api/checkout/pub/regions", params=params)
        if not isinstance(payload, list):
            raise SchemaDrift(
                "VTEX /api/checkout/pub/regions returned non-list payload",
                merchant_id=self.id,
            )

        region_id: str | None = None
        for entry in payload:
            if not isinstance(entry, Mapping):
                continue
            cand_id = entry.get("id")
            sellers = entry.get("sellers")
            if isinstance(cand_id, str) and cand_id:
                if region_id is None:
                    region_id = cand_id
                if isinstance(sellers, list) and sellers:
                    region_id = cand_id
                    break

        if region_id is not None:
            self._region_cache[addr_hash] = region_id
            self._active_region_id = region_id
        return region_id

    async def get_orders(self, since: date | None = None) -> list[Order]:
        """P-1: Fetch VTEX OMS order summaries and details normalized to centavos."""
        orders: list[Order] = []
        for page in range(1, self._config.max_oms_pages + 1):
            payload = await self._request_json(
                "GET",
                "/api/oms/user/orders",
                params={
                    "page": str(page),
                    "per_page": str(self._config.oms_page_size),
                },
            )

            order_list: list[Any]
            total_pages = 1
            if isinstance(payload, list):
                order_list = payload
            elif isinstance(payload, Mapping):
                raw_list = payload.get("list")
                if not isinstance(raw_list, list):
                    raise SchemaDrift(
                        "VTEX OMS orders payload missing 'list' array",
                        merchant_id=self.id,
                    )
                order_list = raw_list
                paging = payload.get("paging")
                if isinstance(paging, Mapping) and isinstance(paging.get("pages"), int):
                    total_pages = max(1, paging["pages"])
            else:
                raise SchemaDrift(
                    "VTEX OMS orders payload has unexpected top-level type",
                    merchant_id=self.id,
                )

            if not order_list:
                break

            all_older_than_since = True
            for summary in order_list:
                if not isinstance(summary, Mapping):
                    raise SchemaDrift(
                        "VTEX OMS order summary is not an object",
                        merchant_id=self.id,
                    )
                order_id = summary.get("orderId")
                if not isinstance(order_id, str) or not order_id:
                    raise SchemaDrift("VTEX OMS order summary missing orderId", merchant_id=self.id)

                creation_raw = summary.get("creationDate")
                if creation_raw is not None:
                    summary_dt = _parse_vtex_datetime(creation_raw)
                    if since is not None and summary_dt.date() < since:
                        continue
                all_older_than_since = False

                detail = await self._request_json(
                    "GET",
                    f"/api/oms/user/orders/{quote(order_id, safe='')}",
                )
                if not isinstance(detail, Mapping):
                    raise SchemaDrift(
                        f"VTEX OMS order detail {order_id!r} is not an object",
                        merchant_id=self.id,
                    )
                parsed_order = self._parse_oms_order(detail)
                if since is not None and parsed_order.placed_at.date() < since:
                    continue
                orders.append(parsed_order)

            if page >= total_pages or (since is not None and all_older_than_since):
                break

        return orders

    def _parse_oms_order(self, detail: Mapping[str, Any]) -> Order:
        """Normalize a VTEX OMS order detail JSON object into Order (INV-8, INV-3)."""
        order_id = detail.get("orderId")
        if not isinstance(order_id, str) or not order_id:
            raise SchemaDrift("VTEX OMS order detail missing orderId", merchant_id=self.id)
        placed_at = _parse_vtex_datetime(detail.get("creationDate"))
        raw_total = detail.get("value")
        if raw_total is None:
            raw_total = detail.get("totalValue")
        total = from_vtex_minor_units(raw_total, field_name="oms.order.value")

        raw_items = detail.get("items")
        if not isinstance(raw_items, list):
            raise SchemaDrift("VTEX OMS order detail missing 'items' list", merchant_id=self.id)

        lines: list[OrderLine] = []
        for item in raw_items:
            if not isinstance(item, Mapping):
                raise SchemaDrift("VTEX OMS order item is not an object", merchant_id=self.id)
            sku = item.get("id") or item.get("skuId")
            name = item.get("name")
            if not isinstance(sku, str) or not sku or not isinstance(name, str) or not name:
                raise SchemaDrift("VTEX OMS order item missing id or name", merchant_id=self.id)

            raw_qty = item.get("quantity", 1)
            if isinstance(raw_qty, bool) or not isinstance(raw_qty, int | float):
                raise SchemaDrift(
                    "VTEX OMS order item quantity must be numeric",
                    merchant_id=self.id,
                )

            raw_unit_price = item.get("sellingPrice")
            if raw_unit_price is None:
                raw_unit_price = item.get("price")
            unit_price = from_vtex_minor_units(
                raw_unit_price,
                field_name="oms.item.sellingPrice",
            )

            price_def = item.get("priceDefinition")
            if isinstance(price_def, Mapping) and price_def.get("total") is not None:
                line_total = from_vtex_minor_units(
                    price_def["total"],
                    field_name="oms.item.priceDefinition.total",
                )
            elif isinstance(raw_qty, int):
                line_total = multiply_money(unit_price, raw_qty)
            else:
                line_total = multiply_money(unit_price, Decimal(str(raw_qty)))

            ean_raw = item.get("ean")
            if not ean_raw and isinstance(item.get("additionalInfo"), Mapping):
                ean_raw = item["additionalInfo"].get("ean")
            ean = str(ean_raw).strip() if isinstance(ean_raw, str) and ean_raw.strip() else None

            seller_raw = item.get("seller")
            seller = str(seller_raw) if seller_raw is not None else None

            lines.append(
                OrderLine(
                    sku=sku,
                    name=name,
                    qty=raw_qty,
                    unit_price=unit_price,
                    line_total=line_total,
                    ean=ean,
                    seller=seller,
                )
            )

        status_raw = detail.get("statusDescription") or detail.get("status")
        status = str(status_raw) if status_raw is not None else None

        scrubbed_json = redact_text(json.dumps(dict(detail), ensure_ascii=False))
        return Order(
            merchant_id=self.id,
            external_id=order_id,
            placed_at=placed_at,
            total=total,
            lines=tuple(lines),
            status=status,
            raw_json_scrubbed=scrubbed_json,
        )

    async def search(
        self,
        query: str,
        *,
        ean: str | None = None,
        limit: int = 10,
    ) -> list[Offer]:
        """P-2: Search catalog via Intelligent Search with Legacy Catalog fallback."""
        if limit <= 0:
            return []

        if (
            self._config.use_region_in_search
            and self._active_region_id is None
            and self._default_address is not None
        ):
            await self.resolve_region(self._default_address)

        search_term = ean.strip() if ean is not None else query.strip()
        is_params: dict[str, str] = {
            "query": search_term,
            "count": str(limit),
            "locale": self._config.locale,
        }
        if self._config.use_region_in_search and self._active_region_id:
            is_params["regionId"] = self._active_region_id

        offers: list[Offer] = []
        fallback_needed = False

        try:
            is_payload = await self._request_json(
                "GET",
                "/api/io/_v/api/intelligent-search/product_search/",
                params=is_params,
            )
            offers = self._parse_search_products(
                is_payload,
                ean_filter=ean.strip() if ean is not None else None,
                limit=limit,
                expect_wrapper=True,
            )
            if not offers and ean is not None:
                fallback_needed = True
        except Unavailable as exc:
            # Never fall back after a Cloudflare WAF challenge (§19).
            if exc.detail == "cloudflare_challenge":
                raise
            fallback_needed = True

        if fallback_needed:
            if ean is not None:
                legacy_payload, _ = await self._request_json_with_headers(
                    "GET",
                    "/api/catalog_system/pub/products/search",
                    params={"fq": f"alternateIds_Ean:{ean.strip()}"},
                )
                offers = self._parse_search_products(
                    legacy_payload,
                    ean_filter=ean.strip(),
                    limit=limit,
                    expect_wrapper=False,
                )
            else:
                capped_limit = min(limit, VTEX_MAX_CATALOG_RESULTS)
                offset = 0
                while len(offers) < capped_limit and offset < VTEX_MAX_CATALOG_RESULTS:
                    remaining = capped_limit - len(offers)
                    page_end = min(
                        offset + 49,
                        offset + remaining - 1,
                        VTEX_MAX_CATALOG_RESULTS - 1,
                    )
                    legacy_payload, resp_headers = await self._request_json_with_headers(
                        "GET",
                        "/api/catalog_system/pub/products/search",
                        params={
                            "ft": query.strip(),
                            "_from": str(offset),
                            "_to": str(page_end),
                        },
                    )
                    page_offers = self._parse_search_products(
                        legacy_payload,
                        ean_filter=None,
                        limit=capped_limit - len(offers),
                        expect_wrapper=False,
                    )
                    if not page_offers and isinstance(legacy_payload, list) and not legacy_payload:
                        break
                    offers.extend(page_offers)
                    if capped_limit <= 50 or len(offers) >= capped_limit:
                        break
                    parsed_resources = parse_vtex_resources_header(
                        self._header_ci(resp_headers, "resources")
                    )
                    if parsed_resources is None:
                        break
                    _, res_end, res_total = parsed_resources
                    next_offset = res_end + 1
                    if next_offset <= offset or next_offset >= res_total:
                        break
                    offset = next_offset

        return offers[:limit]

    async def fetch_offers_by_sku_ids(
        self,
        sku_ids: Sequence[str],
        *,
        batch_size: int = VTEX_SKU_BATCH_SIZE,
    ) -> list[Offer]:
        """Fetch and normalize catalog offers by SKU IDs in chunks of up to 25 SKUs.

        Passes explicit ``_from=0&_to=<len(chunk)-1>`` on every chunk so VTEX does
        not silently truncate batches at its default 10-item page size (INV-8).
        """
        if batch_size <= 0 or batch_size > VTEX_SKU_BATCH_SIZE:
            raise ValueError(
                f"batch_size must be between 1 and {VTEX_SKU_BATCH_SIZE}, got {batch_size}"
            )
        cleaned_ids = list(
            dict.fromkeys(
                sku.strip()
                for sku in sku_ids
                if isinstance(sku, str) and sku.strip()
            )
        )
        if not cleaned_ids:
            return []

        requested_set = set(cleaned_ids)
        offers_by_sku: dict[str, Offer] = {}

        for start in range(0, len(cleaned_ids), batch_size):
            chunk = cleaned_ids[start : start + batch_size]
            params: list[tuple[str, str]] = [("fq", f"skuId:{sku_id}") for sku_id in chunk]
            params.extend([("_from", "0"), ("_to", str(len(chunk) - 1))])
            payload = await self._request_json(
                "GET",
                "/api/catalog_system/pub/products/search",
                params=params,
            )
            parsed = self._parse_search_products(
                payload,
                ean_filter=None,
                limit=None,
                expect_wrapper=False,
            )
            for offer in parsed:
                if offer.sku in requested_set and offer.sku not in offers_by_sku:
                    offers_by_sku[offer.sku] = offer

        return list(offers_by_sku.values())

    def _convert_search_price(self, raw_price: object, *, field_name: str) -> Money:
        """Convert search API price to integer centavos per config.search_price_unit (INV-8)."""
        if isinstance(raw_price, bool) or not isinstance(raw_price, int | float | Decimal | str):
            raise SchemaDrift(
                f"Expected numeric {field_name} in search response, got {raw_price!r}",
                merchant_id=self.id,
            )
        if self._config.search_price_unit == "pesos":
            return from_external_pesos(raw_price)
        return from_vtex_minor_units(raw_price, field_name=field_name)

    def _parse_search_products(
        self,
        payload: object,
        *,
        ean_filter: str | None,
        limit: int | None,
        expect_wrapper: bool,
    ) -> list[Offer]:
        """Parse VTEX Intelligent Search or Legacy Catalog product list into Offers."""
        if limit is not None and limit <= 0:
            return []
        products: object
        if isinstance(payload, Mapping):
            if "products" not in payload:
                raise SchemaDrift(
                    "VTEX search payload missing 'products' list",
                    merchant_id=self.id,
                )
            products = payload["products"]
        elif isinstance(payload, list) and not expect_wrapper:
            products = payload
        else:
            raise SchemaDrift(
                f"Unexpected VTEX search payload type {type(payload).__name__}",
                merchant_id=self.id,
            )

        if not isinstance(products, list):
            raise SchemaDrift("VTEX search 'products' field is not a list", merchant_id=self.id)

        observed_at = datetime.now(tz=UTC)
        offers: list[Offer] = []

        for product in products:
            if not isinstance(product, Mapping):
                raise SchemaDrift("VTEX product entry is not an object", merchant_id=self.id)
            product_name = product.get("productName") or product.get("name")
            if not isinstance(product_name, str) or not product_name.strip():
                raise SchemaDrift("VTEX product entry missing productName", merchant_id=self.id)

            raw_items = product.get("items")
            if not isinstance(raw_items, list) or not raw_items:
                raise SchemaDrift(
                    f"VTEX product {product_name!r} missing 'items' list",
                    merchant_id=self.id,
                )

            brand_raw = product.get("brand")
            brand = (
                str(brand_raw).strip()
                if isinstance(brand_raw, str) and brand_raw.strip()
                else None
            )

            raw_link = product.get("link")
            if not raw_link and isinstance(product.get("linkText"), str):
                raw_link = f"/{product['linkText']}/p"
            url: str | None = None
            if isinstance(raw_link, str) and raw_link.strip():
                stripped_link = raw_link.strip()
                if stripped_link.startswith(("http://", "https://")):
                    url = stripped_link
                else:
                    rel_path = (
                        stripped_link if stripped_link.startswith("/") else f"/{stripped_link}"
                    )
                    url = f"{self._config.public_base_url or self._config.base_url}{rel_path}"

            price_range = product.get("priceRange")
            fallback_selling = None
            fallback_list = None
            if isinstance(price_range, Mapping):
                sp = price_range.get("sellingPrice")
                lp = price_range.get("listPrice")
                if isinstance(sp, Mapping):
                    fallback_selling = sp.get("lowPrice")
                if isinstance(lp, Mapping):
                    fallback_list = lp.get("lowPrice")

            for item in raw_items:
                if not isinstance(item, Mapping):
                    raise SchemaDrift("VTEX product item is not an object", merchant_id=self.id)
                sku = item.get("itemId")
                if not isinstance(sku, str) or not sku.strip():
                    raise SchemaDrift("VTEX product item missing itemId", merchant_id=self.id)

                item_ean_raw = item.get("ean")
                item_ean = (
                    str(item_ean_raw).strip()
                    if isinstance(item_ean_raw, str) and item_ean_raw.strip()
                    else None
                )
                if ean_filter is not None and item_ean is not None and item_ean != ean_filter:
                    continue

                sellers = item.get("sellers")
                if not isinstance(sellers, list) or not sellers:
                    continue

                chosen_seller = self._select_catalog_seller(sellers)
                if chosen_seller is None:
                    continue
                seller_id = str(chosen_seller.get("sellerId") or self._config.default_seller)
                comm_offer = chosen_seller.get("commertialOffer")
                if not isinstance(comm_offer, Mapping):
                    raise SchemaDrift(
                        f"VTEX SKU {sku!r} seller missing commertialOffer",
                        merchant_id=self.id,
                    )

                if "Price" not in comm_offer and fallback_selling is None:
                    raise SchemaDrift(
                        f"VTEX SKU {sku!r} commertialOffer missing Price",
                        merchant_id=self.id,
                    )

                raw_price = comm_offer.get("Price")
                if raw_price is None:
                    raw_price = comm_offer.get("spotPrice")
                if raw_price is None:
                    raw_price = fallback_selling
                if raw_price is None or (isinstance(raw_price, int | float) and raw_price <= 0):
                    # Regionalized VTEX returns Price: 0 when SKU is unavailable in the region.
                    continue

                price = self._convert_search_price(raw_price, field_name="commertialOffer.Price")

                raw_list = comm_offer.get("ListPrice")
                if raw_list is None:
                    raw_list = fallback_list
                list_price: Money | None = None
                if raw_list is not None and not (
                    isinstance(raw_list, int | float) and raw_list <= 0
                ):
                    list_price = self._convert_search_price(
                        raw_list,
                        field_name="commertialOffer.ListPrice",
                    )

                promo = (
                    (list_price is not None and price < list_price)
                    or bool(comm_offer.get("discountHighlights"))
                    or bool(comm_offer.get("teasers"))
                )
                item_name = item.get("nameComplete") or item.get("name") or product_name

                offers.append(
                    Offer(
                        merchant_id=self.id,
                        sku=sku.strip(),
                        ean=item_ean,
                        name=str(item_name).strip(),
                        brand=brand,
                        price=price,
                        list_price=list_price,
                        promo=promo,
                        url=url,
                        seller=seller_id,
                        observed_at=observed_at,
                    )
                )
                if limit is not None and len(offers) >= limit:
                    return offers

        return offers

    @staticmethod
    def _seller_has_positive_price(seller: Mapping[str, Any]) -> bool:
        """Return True when seller's commertialOffer carries a positive numeric Price."""
        comm_offer = seller.get("commertialOffer")
        if not isinstance(comm_offer, Mapping):
            return False
        raw_price = comm_offer.get("Price")
        if raw_price is None:
            raw_price = comm_offer.get("spotPrice")
        return (
            not isinstance(raw_price, bool)
            and isinstance(raw_price, int | float | Decimal)
            and raw_price > 0
        )

    def _pick_preferred_seller(self, candidates: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
        """Select default_seller, else sellerDefault=True, else first candidate."""
        for seller in candidates:
            if str(seller.get("sellerId", "")) == self._config.default_seller:
                return seller
        for seller in candidates:
            if seller.get("sellerDefault") is True:
                return seller
        return candidates[0]

    def _select_catalog_seller(self, sellers: Sequence[object]) -> Mapping[str, Any] | None:
        """Select the winning seller, enforcing first_party_seller_pattern when configured."""
        valid = [s for s in sellers if isinstance(s, Mapping)]
        if not valid:
            raise SchemaDrift("VTEX item sellers list contains no objects", merchant_id=self.id)

        if self._first_party_seller_re is None:
            return self._pick_preferred_seller(valid)

        first_party: list[Mapping[str, Any]] = []
        unnamed: list[Mapping[str, Any]] = []
        third_party: list[Mapping[str, Any]] = []
        for seller in valid:
            raw_name = seller.get("sellerName")
            if not isinstance(raw_name, str) or not raw_name.strip():
                unnamed.append(seller)
            elif self._first_party_seller_re.search(raw_name):
                first_party.append(seller)
            else:
                third_party.append(seller)

        if first_party:
            priced_first_party = [
                s for s in first_party if self._seller_has_positive_price(s)
            ]
            if priced_first_party:
                return self._pick_preferred_seller(priced_first_party)
            if self._config.allow_third_party_sellers:
                priced_third_party = [
                    s for s in third_party if self._seller_has_positive_price(s)
                ]
                if priced_third_party:
                    return self._pick_preferred_seller(priced_third_party)
            return self._pick_preferred_seller(first_party)

        if unnamed:
            return self._pick_preferred_seller(unnamed)

        if self._config.allow_third_party_sellers:
            priced_third_party = [
                s for s in third_party if self._seller_has_positive_price(s)
            ]
            return self._pick_preferred_seller(priced_third_party or third_party)

        return None

    async def _simulate_order_form(
        self,
        items: Sequence[QtySku],
        address: Address,
    ) -> Mapping[str, Any]:
        """Run stateless POST /api/checkout/pub/orderForms/simulation (INV-2)."""
        body: dict[str, Any] = {
            "items": [
                {
                    "id": item.sku,
                    "quantity": item.qty,
                    "seller": item.seller or self._config.default_seller,
                }
                for item in items
            ],
            "postalCode": address.postal_code,
            "country": address.country or self._config.country,
        }
        geo = address.geo_coordinates_vtex()
        if geo is not None:
            body["geoCoordinates"] = geo

        params: dict[str, str] = {"sc": self._config.sales_channel}
        if self._config.region_in_simulation:
            region_id = await self.resolve_region(address)
            if region_id is not None:
                params["regionId"] = region_id

        payload = await self._request_json(
            "POST",
            "/api/checkout/pub/orderForms/simulation",
            params=params,
            json_body=body,
        )
        if not isinstance(payload, Mapping):
            raise SchemaDrift(
                "VTEX orderForms/simulation returned non-object payload",
                merchant_id=self.id,
            )
        if not isinstance(payload.get("items"), list) or not isinstance(
            payload.get("logisticsInfo"), list
        ):
            raise SchemaDrift(
                "VTEX orderForms/simulation missing 'items' or 'logisticsInfo'",
                merchant_id=self.id,
            )
        return payload

    def _convert_sim_money(self, raw_value: object, *, field_name: str) -> Money:
        """Convert simulation/orderForm money to integer centavos (INV-8)."""
        if self._config.simulation_price_unit == "centavos":
            return from_vtex_minor_units(raw_value, field_name=field_name)
        if isinstance(raw_value, bool) or not isinstance(raw_value, int | float | Decimal | str):
            raise SchemaDrift(
                f"Expected numeric {field_name}, got {raw_value!r}",
                merchant_id=self.id,
            )
        return from_external_pesos(raw_value)

    async def check_availability(
        self,
        items: list[QtySku],
        address: Address,
    ) -> list[Availability]:
        """P-3: Check deliverability in a single batched stateless simulation (INV-2)."""
        if not items:
            return []

        sim = await self._simulate_order_form(items, address)
        sim_items: list[Any] = sim["items"]
        logistics_info: list[Any] = sim["logisticsInfo"]

        logistics_by_index: dict[int, Mapping[str, Any]] = {}
        for idx, entry in enumerate(logistics_info):
            if isinstance(entry, Mapping):
                item_idx = entry.get("itemIndex", idx)
                if isinstance(item_idx, int):
                    logistics_by_index[item_idx] = entry

        sim_by_req_idx: dict[int, Mapping[str, Any]] = {}
        for idx, sim_item in enumerate(sim_items):
            if not isinstance(sim_item, Mapping):
                raise SchemaDrift(
                    "VTEX simulation item is not an object",
                    merchant_id=self.id,
                )
            req_idx = sim_item.get("requestIndex", idx)
            if isinstance(req_idx, int):
                sim_by_req_idx[req_idx] = sim_item

        checked_at = datetime.now(tz=UTC)
        addr_hash = address.address_hash()
        results: list[Availability] = []

        for idx, req in enumerate(items):
            sim_item = sim_by_req_idx.get(idx)
            if sim_item is None:
                results.append(
                    Availability(
                        merchant_id=self.id,
                        sku=req.sku,
                        deliverable=False,
                        reason="missing_from_simulation",
                        max_qty=0,
                        checked_at=checked_at,
                        address_hash=addr_hash,
                    )
                )
                continue

            availability_str = str(sim_item.get("availability") or "")
            if not availability_str:
                raise SchemaDrift(
                    f"VTEX simulation item {req.sku!r} missing 'availability'",
                    merchant_id=self.id,
                )

            logistics = logistics_by_index.get(idx, {})
            raw_slas = logistics.get("slas")
            slas = (
                [s for s in raw_slas if isinstance(s, Mapping)]
                if isinstance(raw_slas, list)
                else []
            )
            delivery_slas = [
                s for s in slas if str(s.get("deliveryChannel") or "") != "pickup-in-point"
            ]

            if availability_str == "available" and delivery_slas:
                results.append(
                    Availability(
                        merchant_id=self.id,
                        sku=req.sku,
                        deliverable=True,
                        reason=None,
                        max_qty=None,
                        checked_at=checked_at,
                        address_hash=addr_hash,
                    )
                )
            else:
                if availability_str != "available":
                    reason = availability_str
                elif slas:
                    reason = "pickup_only_no_delivery_sla"
                else:
                    reason = "no_delivery_sla"
                results.append(
                    Availability(
                        merchant_id=self.id,
                        sku=req.sku,
                        deliverable=False,
                        reason=reason,
                        max_qty=0,
                        checked_at=checked_at,
                        address_hash=addr_hash,
                    )
                )

        return results

    async def estimate_shipping(
        self,
        items: list[QtySku],
        address: Address,
    ) -> ShippingQuote:
        """P-5: Estimate shipping fee, ETA, and min-order via stateless simulation (INV-2)."""
        observed_at = datetime.now(tz=UTC)
        if not items:
            return ShippingQuote(
                merchant_id=self.id,
                subtotal=0,
                fee=0,
                min_order=self._config.min_order_centavos,
                free_over=self._config.free_over_centavos,
                observed_at=observed_at,
            )

        sim = await self._simulate_order_form(items, address)
        subtotal = self._extract_simulation_subtotal(sim)

        logistics_info: list[Any] = sim["logisticsInfo"]
        selected_slas: list[tuple[str, Mapping[str, Any]]] = []
        any_slas_present = False
        used_delivery_slas = False

        for entry in logistics_info:
            if not isinstance(entry, Mapping):
                continue
            raw_slas = entry.get("slas")
            if not isinstance(raw_slas, list) or not raw_slas:
                continue
            valid_slas = [s for s in raw_slas if isinstance(s, Mapping)]
            if not valid_slas:
                continue
            any_slas_present = True
            delivery_slas = [
                s for s in valid_slas if str(s.get("deliveryChannel") or "") != "pickup-in-point"
            ]
            if delivery_slas:
                used_delivery_slas = True
                chosen = min(
                    delivery_slas,
                    key=lambda s: self._convert_sim_money(
                        s.get("price", 0),
                        field_name="sla.price",
                    ),
                )
            else:
                # Fall back to pickup SLA only when no delivery SLA exists for that item.
                chosen = min(
                    valid_slas,
                    key=lambda s: self._convert_sim_money(
                        s.get("price", 0),
                        field_name="sla.price",
                    ),
                )
            warehouse_key = self._sla_package_key(chosen)
            selected_slas.append((warehouse_key, chosen))

        if not any_slas_present:
            raise Unavailable(
                f"No shipping SLAs available for {self.id} at postal_code={address.postal_code!r}",
                merchant_id=self.id,
            )

        # Avoid counting the same dock/package SLA fee multiple times across items in one basket.
        fee_by_package: dict[str, Money] = {}
        fee_sum: Money = 0
        representative_sla: Mapping[str, Any] | None = None
        for pkg_key, sla in selected_slas:
            if used_delivery_slas and str(sla.get("deliveryChannel") or "") == "pickup-in-point":
                continue
            sla_fee = self._convert_sim_money(sla.get("price", 0), field_name="sla.price")
            fee_sum += sla_fee
            if pkg_key not in fee_by_package:
                fee_by_package[pkg_key] = sla_fee
            if representative_sla is None:
                representative_sla = sla

        if representative_sla is None:
            representative_sla = selected_slas[0][1]

        if self._config.simulation_fee_mode == "sum":
            fee = ensure_money(fee_sum, field_name="simulation.fee")
        elif fee_by_package:
            fee = sum(fee_by_package.values())
        else:
            fee = self._convert_sim_money(
                representative_sla.get("price", 0),
                field_name="sla.price",
            )

        eta_raw = representative_sla.get("shippingEstimate")
        eta_text = str(eta_raw).strip() if isinstance(eta_raw, str) and eta_raw.strip() else None
        eta_min_h, eta_max_h = _parse_shipping_estimate_hours(eta_text)
        window = _format_delivery_window(representative_sla)

        raw_min_order = sim.get("minimumOrderValue")
        min_order = self._config.min_order_centavos
        if raw_min_order is not None:
            sim_min = self._convert_sim_money(raw_min_order, field_name="minimumOrderValue")
            if sim_min > 0 or min_order is None:
                min_order = sim_min

        return ShippingQuote(
            merchant_id=self.id,
            subtotal=subtotal,
            fee=fee,
            eta_text=eta_text,
            eta_min_hours=eta_min_h,
            eta_max_hours=eta_max_h,
            window=window,
            min_order=min_order,
            free_over=self._config.free_over_centavos,
            observed_at=observed_at,
        )

    def _sla_package_key(self, sla: Mapping[str, Any]) -> str:
        """Build a deduplication key for VTEX logistics package fees."""
        sla_id = str(sla.get("id") or "")
        delivery_ids = sla.get("deliveryIds")
        if isinstance(delivery_ids, list) and delivery_ids and isinstance(delivery_ids[0], Mapping):
            first_del = delivery_ids[0]
            warehouse_id = str(first_del.get("warehouseId") or "")
            courier_id = str(first_del.get("courierId") or "")
            return f"{sla_id}:{warehouse_id}:{courier_id}"
        return sla_id

    def _extract_simulation_subtotal(self, sim: Mapping[str, Any]) -> Money:
        """Extract integer centavos item subtotal from VTEX simulation payload."""
        totals = sim.get("totals")
        if isinstance(totals, list):
            for total_entry in totals:
                if (
                    isinstance(total_entry, Mapping)
                    and total_entry.get("id") == "Items"
                    and total_entry.get("value") is not None
                ):
                    return self._convert_sim_money(
                        total_entry["value"],
                        field_name="totals.Items.value",
                    )

        subtotal = 0
        for sim_item in sim.get("items", []):
            if not isinstance(sim_item, Mapping):
                continue
            price_def = sim_item.get("priceDefinition")
            if isinstance(price_def, Mapping) and price_def.get("total") is not None:
                subtotal += self._convert_sim_money(
                    price_def["total"],
                    field_name="item.priceDefinition.total",
                )
                continue
            selling = sim_item.get("sellingPrice")
            if selling is None:
                selling = sim_item.get("price")
            qty = sim_item.get("quantity", 1)
            if selling is not None and isinstance(qty, int) and not isinstance(qty, bool):
                unit_money = self._convert_sim_money(selling, field_name="item.sellingPrice")
                subtotal += multiply_money(unit_money, qty)
        return ensure_money(subtotal, field_name="simulation.subtotal")

    async def _fetch_order_form(self) -> Mapping[str, Any]:
        """Fetch current VTEX orderForm via GET /api/checkout/pub/orderForm (read-only)."""
        payload = await self._request_json("GET", "/api/checkout/pub/orderForm")
        if not isinstance(payload, Mapping) or not isinstance(payload.get("orderFormId"), str):
            raise SchemaDrift(
                "VTEX orderForm response missing orderFormId",
                merchant_id=self.id,
            )
        self._order_form_id = payload["orderFormId"]
        return payload

    def _order_form_to_snapshot(
        self,
        order_form: Mapping[str, Any],
        *,
        snapshot_id: str = "",
    ) -> CartSnapshot:
        """Convert a VTEX orderForm JSON payload into an immutable CartSnapshot."""
        raw_items = order_form.get("items")
        if not isinstance(raw_items, list):
            raise SchemaDrift("VTEX orderForm missing 'items' list", merchant_id=self.id)

        cart_items: list[CartItem] = []
        computed_subtotal = 0

        for item in raw_items:
            if not isinstance(item, Mapping):
                raise SchemaDrift("VTEX orderForm item is not an object", merchant_id=self.id)
            sku = item.get("id")
            name = item.get("name")
            qty = item.get("quantity")
            if (
                not isinstance(sku, str)
                or not sku
                or not isinstance(name, str)
                or isinstance(qty, bool)
                or not isinstance(qty, int)
                or qty <= 0
            ):
                raise SchemaDrift(
                    "VTEX orderForm item missing valid id/name/quantity",
                    merchant_id=self.id,
                )

            raw_unit = item.get("sellingPrice")
            if raw_unit is None:
                raw_unit = item.get("price", 0)
            unit_price = self._convert_sim_money(raw_unit, field_name="orderForm.item.sellingPrice")

            price_def = item.get("priceDefinition")
            if isinstance(price_def, Mapping) and price_def.get("total") is not None:
                line_total = self._convert_sim_money(
                    price_def["total"],
                    field_name="orderForm.item.priceDefinition.total",
                )
            else:
                line_total = multiply_money(unit_price, qty)

            computed_subtotal += line_total
            seller_raw = item.get("seller")
            seller = str(seller_raw) if seller_raw is not None else None
            avail_raw = item.get("availability")
            deliverable = (avail_raw == "available") if avail_raw is not None else None

            cart_items.append(
                CartItem(
                    sku=sku,
                    name=name,
                    qty=qty,
                    unit_price=unit_price,
                    line_total=line_total,
                    seller=seller,
                    deliverable=deliverable,
                )
            )

        subtotal = computed_subtotal
        totalizers = order_form.get("totalizers")
        if isinstance(totalizers, list):
            for tot in totalizers:
                if (
                    isinstance(tot, Mapping)
                    and tot.get("id") == "Items"
                    and tot.get("value") is not None
                ):
                    subtotal = self._convert_sim_money(
                        tot["value"],
                        field_name="orderForm.totalizers.Items.value",
                    )
                    break
        elif not cart_items and order_form.get("value") is not None:
            subtotal = self._convert_sim_money(
                order_form["value"],
                field_name="orderForm.value",
            )

        return CartSnapshot(
            merchant_id=self.id,
            captured_at=datetime.now(tz=UTC),
            items=tuple(cart_items),
            subtotal=subtotal,
            snapshot_id=snapshot_id,
        )

    async def read_cart(self) -> CartSnapshot:
        """Read current VTEX orderForm contents without modifying state (INV-2)."""
        order_form = await self._fetch_order_form()
        return self._order_form_to_snapshot(order_form)

    async def snapshot_cart(self) -> CartSnapshot:
        """Capture an immutable CartSnapshot prior to any replace operation (INV-2)."""
        order_form = await self._fetch_order_form()
        order_form_id = str(order_form["orderFormId"])
        snap_id = f"snap-{order_form_id[:8]}-{uuid4().hex[:8]}"
        return self._order_form_to_snapshot(order_form, snapshot_id=snap_id)

    async def restore_cart(self, snapshot: CartSnapshot) -> None:
        """Restore VTEX orderForm items to match a previously captured CartSnapshot (INV-2)."""
        if snapshot.merchant_id != self.id:
            raise ValueError(
                f"Snapshot belongs to {snapshot.merchant_id!r}, cannot restore to {self.id!r}"
            )

        current_form = await self._fetch_order_form()
        order_form_id = str(current_form["orderFormId"])
        current_items = current_form.get("items")
        if not isinstance(current_items, list):
            raise SchemaDrift("VTEX orderForm missing 'items' list", merchant_id=self.id)

        current_signature = [
            (
                str(it.get("id", "")),
                int(it.get("quantity", 0)),
                str(it.get("seller") or self._config.default_seller),
            )
            for it in current_items
            if isinstance(it, Mapping)
        ]
        target_signature = [
            (item.sku, item.qty, item.seller or self._config.default_seller)
            for item in snapshot.items
        ]
        if current_signature == target_signature:
            return

        if current_items:
            clear_payload = {
                "orderItems": [
                    {"index": idx, "quantity": 0}
                    for idx in range(len(current_items))
                ]
            }
            await self._request_json(
                "POST",
                f"/api/checkout/pub/orderForm/{quote(order_form_id, safe='')}/items/update",
                json_body=clear_payload,
            )

        if snapshot.items:
            add_payload = {
                "orderItems": [
                    {
                        "id": item.sku,
                        "quantity": item.qty,
                        "seller": item.seller or self._config.default_seller,
                    }
                    for item in snapshot.items
                ]
            }
            await self._request_json(
                "POST",
                f"/api/checkout/pub/orderForm/{quote(order_form_id, safe='')}/items",
                json_body=add_payload,
            )

    async def add_to_cart(self, items: list[QtySku]) -> CartSnapshot:
        """P-4: Add items via VTEX orderForm/{id}/items (call via execute_guarded_add_to_cart)."""
        if not items:
            raise ValueError("add_to_cart requires at least one QtySku")

        order_form_id = self._order_form_id
        if not order_form_id:
            current = await self._fetch_order_form()
            order_form_id = str(current["orderFormId"])

        payload = {
            "orderItems": [
                {
                    "id": req.sku,
                    "quantity": req.qty,
                    "seller": req.seller or self._config.default_seller,
                }
                for req in items
            ]
        }
        updated_form = await self._request_json(
            "POST",
            f"/api/checkout/pub/orderForm/{quote(order_form_id, safe='')}/items",
            json_body=payload,
        )
        if not isinstance(updated_form, Mapping) or not isinstance(
            updated_form.get("orderFormId"), str
        ):
            raise SchemaDrift(
                "VTEX add_to_cart response missing orderFormId",
                merchant_id=self.id,
            )
        self._order_form_id = updated_form["orderFormId"]
        return self._order_form_to_snapshot(updated_form)

    @property
    def last_order_form_id(self) -> str | None:
        """Return the most recently observed VTEX orderFormId, if any."""
        return self._order_form_id

    def build_cart_handoff_url(self, items: Sequence[QtySku | CartItem]) -> str:
        """Format a storefront cart-add URL so the owner opens items in browser (INV-1 safe)."""
        base = (self._config.public_base_url or self._config.base_url).rstrip("/")
        if not items:
            return f"{base}/checkout/#/cart"
        pairs: list[tuple[str, str]] = []
        for item in items:
            pairs.append(("sku", str(item.sku)))
            pairs.append(("qty", str(item.qty)))
            pairs.append(("seller", str(item.seller or self._config.default_seller)))
            pairs.append(("sc", str(self._config.sales_channel)))
        return f"{base}/checkout/cart/add?{urlencode(pairs)}"

    def build_order_form_url(self) -> str | None:
        """Format direct VTEX checkout URL for the active server-side orderFormId, if known."""
        if not self._order_form_id:
            return None
        base = (self._config.public_base_url or self._config.base_url).rstrip("/")
        return f"{base}/checkout/?orderFormId={quote(self._order_form_id, safe='')}#/cart"

    async def add_to_cart_with_approval(
        self,
        items: list[QtySku],
        *,
        plan: PurchasePlan,
        policy_choice: CartPolicyChoice | None,
        plan_approval: PlanApproval | None,
    ) -> CartSnapshot:
        """INV-2 helper enforcing dual approval and snapshot/replace before mutating cart."""
        return await execute_guarded_add_to_cart(
            self,
            items=items,
            plan=plan,
            policy_choice=policy_choice,
            plan_approval=plan_approval,
        )
