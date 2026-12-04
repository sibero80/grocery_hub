"""DataUpdateCoordinator and runtime wiring for Grocery Hub (§8, §10-§14)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from homeassistant.core import callback as ha_callback  # type: ignore[import-not-found]
from homeassistant.helpers import issue_registry as ir  # type: ignore[import-not-found]
from homeassistant.helpers.storage import Store  # type: ignore[import-not-found]
from homeassistant.helpers.update_coordinator import (  # type: ignore[import-not-found]
    DataUpdateCoordinator,
    UpdateFailed,
)

from .config_flow import get_merged_entry_config
from .const import (
    CONF_CITY,
    CONF_COUNTRY,
    CONF_DANE_CODE,
    CONF_ENABLED_MERCHANTS,
    CONF_FALLBACK_CHANNEL,
    CONF_GROCY_API_KEY,
    CONF_GROCY_URL,
    CONF_GROCY_VERIFY_SSL,
    CONF_LATITUDE,
    CONF_LLM_ENABLED,
    CONF_LLM_ENDPOINT,
    CONF_LLM_MODEL,
    CONF_LLM_STRICT_PLAN_AUDIT,
    CONF_LLM_TIMEOUT_S,
    CONF_LONGITUDE,
    CONF_MATCHER_ASK_OWNER,
    CONF_MATCHER_AUTO_ACCEPT,
    CONF_MATCHER_BOOTSTRAP_THRESHOLD,
    CONF_MAX_MERCHANTS,
    CONF_MOBILE_NOTIFY_SERVICE,
    CONF_NEIGHBORHOOD,
    CONF_POSTAL_CODE,
    CONF_SECRETS_DIR,
    CONF_STATE,
    CONF_STREET,
    CONF_WHATSAPP_ACCOUNT,
    CONF_WHATSAPP_APPROVAL_MODE,
    CONF_WHATSAPP_BUTTONS_AS_POLLS,
    CONF_WHATSAPP_INGEST_ENABLED,
    CONF_WHATSAPP_OWNER_NUMBERS,
    CONF_WHATSAPP_TARGET,
    DAILY_CAP_KEYS,
    DEFAULT_COUNTRY,
    DEFAULT_DAILY_CAP,
    DEFAULT_FALLBACK_CHANNEL,
    DEFAULT_GROCY_URL,
    DEFAULT_GROCY_VERIFY_SSL,
    DEFAULT_LLM_ENABLED,
    DEFAULT_LLM_MODEL,
    DEFAULT_LLM_STRICT_PLAN_AUDIT,
    DEFAULT_LLM_TIMEOUT_S,
    DEFAULT_MATCHER_ASK_OWNER,
    DEFAULT_MATCHER_AUTO_ACCEPT,
    DEFAULT_MATCHER_BOOTSTRAP_THRESHOLD,
    DEFAULT_MAX_MERCHANTS,
    DEFAULT_POSTAL_CODE,
    DEFAULT_RATE_LIMIT_INTERVAL_S,
    DEFAULT_UPDATE_INTERVAL,
    DEFAULT_WHATSAPP_APPROVAL_MODE,
    DEFAULT_WHATSAPP_BUTTONS_AS_POLLS,
    DEFAULT_WHATSAPP_INGEST_ENABLED,
    DOMAIN,
    EVENT_CART_POPULATED,
    EVENT_ERROR,
    EVENT_QUESTION,
    EVENT_QUOTE_READY,
    EVENT_WHATSAPP_INGEST,
    ISSUE_AUTH_FAILED_PREFIX,
    ISSUE_SCHEMA_DRIFT_PREFIX,
    MERCHANT_DISPLAY_NAMES,
    RATE_LIMIT_INTERVAL_KEYS,
    SERVICE_RESET_LOGIN_LOCKOUT,
    SUPPORTED_MERCHANTS,
)
from .core.adapters.d1 import D1Adapter
from .core.adapters.euro import EuroAdapter
from .core.adapters.exito import ExitoAdapter
from .core.adapters.vaquita import VaquitaAdapter
from .core.adapters.vtex import VtexAdapter
from .core.cache import ResponseCache
from .core.dialog import DialogLevel, UserDialogChannel
from .core.dialog_channels import (
    FallbackDialogChannel,
    HaNotifyChannel,
    IncomingWhatsAppMessage,
    WhatsAppApprovalMode,
    WhatsAppOwnerChannel,
)
from .core.email_code import ENV_LOGIN, N8nCodeProvider, provider_from_config, provider_from_env
from .core.errors import (
    AuthError,
    GroceryHubError,
    LoginLockoutError,
    PlanApprovalRequiredError,
    SchemaDrift,
    Unavailable,
)
from .core.grocy_client import GrocyClient, GrocyProductGroup
from .core.grocy_client import GrocyProduct as ClientGrocyProduct
from .core.http_client import ManagedHttpSessionFactory
from .core.invariants import LoginAttemptGuard
from .core.llm_assistant import (
    LocalLlmAssistant,
    LocalLlmConfig,
    OpenAiLocalLlmAssistant,
)
from .core.matcher import (
    BootstrapResult,
    GrocyProduct,
    MatcherConfig,
    bootstrap_from_orders,
    parse_brand_policy,
    parse_product_lock,
    parse_required_attributes,
)
from .core.models import (
    Address,
    Answer,
    Availability,
    CartItem,
    CartPolicy,
    CartPolicyChoice,
    CartSnapshot,
    Demand,
    MatchLevel,
    Merchant,
    MerchantKind,
    Option,
    PlanApproval,
    PurchasePlan,
    ShippingQuote,
    compute_basket_hash,
)
from .core.money import Money, ensure_money, format_cop
from .core.optimizer import OptimizerConfig
from .core.planner import (
    PlannerConfig,
    QuotePlanner,
    QuoteResult,
    parse_shopping_list_with_llm,
)
from .core.ratelimit import (
    BOGOTA_TZ,
    MerchantBudgetStatus,
    MerchantRateConfig,
    RateLimiter,
    is_in_refresh_window,
)
from .core.secrets import (
    RedactedSecret,
    RedactingLogFilter,
    SecretsLoader,
    load_cookie_file,
    redact_text,
)
from .core.store import GroceryStore
from .core.whatsapp_groups import parse_owner_numbers
from .whatsapp_bridge import (
    async_detect_whatsapp_send_schema,
    async_discover_whatsapp_accounts,
    async_resolve_group_owner_lids,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from homeassistant.core import HomeAssistant

    from .const import GroceryHubConfigEntry
    from .core.adapters.base import MerchantAdapter
    from .core.planner import ProgressCallback

_LOGGER = logging.getLogger(__name__)
if not any(isinstance(f, RedactingLogFilter) for f in _LOGGER.filters):
    _LOGGER.addFilter(RedactingLogFilter())

_LOGIN_GUARD_STORAGE_VERSION = 1
_LOGIN_GUARD_SAVE_DELAY_S = 1.0

_MERCHANT_BASE_URLS: dict[str, str] = {
    "exito": "https://www.exito.com",
    "d1": "https://www.d1.com.co",
    "euro": "https://www.eurosupermercados.com.co",
    "vaquita": "https://vaquitaexpress.com.co",
}


@dataclass(frozen=True, slots=True)
class MerchantStatusSnapshot:
    """Observable per-merchant status exposed to HA sensor entities (§14)."""

    merchant_id: str
    status: str
    last_success: datetime | None
    circuit_state: str
    daily_budget_used: int
    daily_cap: int
    canary_ok: bool | None
    canary_checked_at: datetime | None
    last_error: str | None
    capabilities: dict[str, str]
    login_locked: bool = False
    lock_reason: str | None = None


@dataclass(frozen=True, slots=True)
class GroceryHubCoordinatorData:
    """Top-level coordinator snapshot consumed by Grocery Hub entities."""

    merchants: dict[str, MerchantStatusSnapshot]
    last_quote_total: Money | None
    last_quote_id: str | None
    pending_questions_count: int
    in_refresh_window: bool
    grocy_products_count: int
    updated_at: datetime


_STEP_LABELS_ES: dict[str, str] = {
    "search": "búsqueda",
    "availability": "disponibilidad",
    "shipping": "envío",
    "cart": "carrito",
}


class _CallbackEventSubscriber:
    """Wraps hass.bus so listeners always carry Home Assistant's @callback marker."""

    def __init__(self, bus: Any) -> None:  # noqa: ANN401
        self._bus = bus

    def async_listen(
        self,
        event_type: str,
        listener: Callable[[Any], Any],
    ) -> Callable[[], None]:
        def _wrapped(event: Any) -> Any:  # noqa: ANN401
            return listener(event)

        wrapped_cb: Any = ha_callback(_wrapped)
        return self._bus.async_listen(event_type, wrapped_cb)  # type: ignore[no-any-return]


class _TrackedDialogChannel(UserDialogChannel):
    """Wraps a UserDialogChannel to track pending questions and emit HA events."""

    def __init__(
        self,
        inner: UserDialogChannel,
        *,
        on_question_start: Callable[[str, str, Sequence[Option]], None],
        on_question_end: Callable[[str, Answer | None], None],
    ) -> None:
        self._inner = inner
        self._on_start = on_question_start
        self._on_end = on_question_end

    async def notify(self, text: str, *, level: DialogLevel = "info") -> None:
        await self._inner.notify(text, level=level)

    async def ask_choice(
        self,
        question_id: str,
        text: str,
        options: list[Option],
        timeout_s: int,
        default: str | None,
    ) -> Answer:
        self._on_start(question_id, text, options)
        answer: Answer | None = None
        try:
            answer = await self._inner.ask_choice(question_id, text, options, timeout_s, default)
            return answer
        finally:
            self._on_end(question_id, answer)

    async def ask_text(
        self,
        question_id: str,
        text: str,
        timeout_s: int,
    ) -> Answer:
        self._on_start(question_id, text, ())
        answer: Answer | None = None
        try:
            answer = await self._inner.ask_text(question_id, text, timeout_s)
            return answer
        finally:
            self._on_end(question_id, answer)


def _to_matcher_grocy_product(
    item: ClientGrocyProduct,
    barcodes: Sequence[str] = (),
    *,
    product_groups: Mapping[int, GrocyProductGroup] | None = None,
    products_by_id: Mapping[int, ClientGrocyProduct] | None = None,
    parent_ids: set[int] | None = None,
) -> GrocyProduct:
    """Convert a GrocyClient product record into a matcher GrocyProduct."""
    uf = item.userfields
    parent = (
        products_by_id.get(item.parent_product_id)
        if item.parent_product_id is not None and products_by_id is not None
        else None
    )
    parent_uf = parent.userfields if parent is not None else {}

    group = None
    if product_groups is not None:
        gid = item.product_group_id or (parent.product_group_id if parent is not None else None)
        if gid is not None:
            group = product_groups.get(gid)

    raw_pref = str(uf.get("preferred_merchants") or parent_uf.get("preferred_merchants") or "")
    preferred = tuple(
        part.strip().lower()
        for part in raw_pref.split(",")
        if part.strip()
    )
    allow_subs_raw = uf.get("allow_substitutes")
    allow_subs = (
        True
        if allow_subs_raw is None
        else str(allow_subs_raw).lower() not in {"0", "false"}
    )
    watch_raw = uf.get("watch_price")
    watch_price = (
        str(watch_raw).strip().lower() in {"1", "true", "yes", "si"}
        if watch_raw is not None
        else False
    )
    size_text = (
        str(uf["size_text"]).strip()
        if uf.get("size_text")
        else (str(parent_uf["size_text"]).strip() if parent_uf.get("size_text") else None)
    )
    brand_policy = parse_brand_policy(uf.get("brand_policy")) or parse_brand_policy(
        parent_uf.get("brand_policy")
    )
    product_lock = parse_product_lock(uf.get("product_lock")) or parse_product_lock(
        parent_uf.get("product_lock")
    )
    group_brand_policy = (
        parse_brand_policy(group.userfields.get("brand_policy")) if group is not None else None
    )
    req_attrs = parse_required_attributes(uf.get("required_attributes")) or (
        parse_required_attributes(parent_uf.get("required_attributes"))
    )
    search_query = (
        str(uf["search_query"]).strip()
        if uf.get("search_query")
        else (str(parent_uf["search_query"]).strip() if parent_uf.get("search_query") else None)
    )
    return GrocyProduct(
        id=item.id,
        name=item.name,
        brand=str(uf["brand"]).strip() if uf.get("brand") else None,
        variant=str(uf["variant"]).strip() if uf.get("variant") else None,
        size_text=size_text,
        category=group.name if group is not None else None,
        barcodes=tuple(barcodes),
        preferred_merchants=preferred,
        allow_substitutes=allow_subs,
        watch_price=watch_price,
        parent_product_id=item.parent_product_id,
        is_generic_parent=bool(parent_ids and item.id in parent_ids),
        brand_policy=brand_policy,
        group_brand_policy=group_brand_policy,
        product_lock=product_lock,
        required_attributes=req_attrs,
        search_query=search_query,
    )


def build_address_from_config(config: Mapping[str, Any]) -> Address:
    """Build an Address model from merged config/options values."""
    postal = str(config.get(CONF_POSTAL_CODE) or "").strip()
    dane = str(config.get(CONF_DANE_CODE) or "").strip()
    # Keep 5-digit DANE code accessible via postal_code fallback when postal is unset,
    # while preserving Colombian 4-72 postal_code when provided.
    effective_postal = postal or dane or DEFAULT_POSTAL_CODE
    lat_raw = config.get(CONF_LATITUDE)
    lon_raw = config.get(CONF_LONGITUDE)
    lat = float(lat_raw) if lat_raw is not None and lat_raw != "" else None
    lon = float(lon_raw) if lon_raw is not None and lon_raw != "" else None
    return Address(
        postal_code=effective_postal,
        country=str(config.get(CONF_COUNTRY) or DEFAULT_COUNTRY).strip() or DEFAULT_COUNTRY,
        state=str(config.get(CONF_STATE) or "").strip() or None,
        city=str(config.get(CONF_CITY) or "").strip() or None,
        neighborhood=str(config.get(CONF_NEIGHBORHOOD) or "").strip() or None,
        street=str(config.get(CONF_STREET) or "").strip() or None,
        lat=lat,
        lon=lon,
    )


class GroceryHubCoordinator(DataUpdateCoordinator[GroceryHubCoordinatorData]):  # type: ignore[misc]
    """Central HA coordinator orchestrating adapters, Grocy, store, limiter, and planner."""

    config_entry: GroceryHubConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: GroceryHubConfigEntry,
        *,
        store: GroceryStore | None = None,
        adapters: Mapping[str, MerchantAdapter] | None = None,
        grocy_client: GrocyClient | None = None,
        dialog_channel: UserDialogChannel | None = None,
        llm_assistant: LocalLlmAssistant | None = None,
        now_wall: Callable[[], datetime] | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=DEFAULT_UPDATE_INTERVAL,
        )
        self._config = get_merged_entry_config(entry.data, entry.options)
        self._now_wall = now_wall or (lambda: datetime.now(tz=UTC))

        data_dir = Path(hass.config.path("grocery_hub"))
        self._data_dir = data_dir
        configured_secrets = str(self._config.get(CONF_SECRETS_DIR, "")).strip()
        env_secrets = os.environ.get("GROCERY_SECRETS_DIR", "").strip()
        self._secrets_dir = (
            Path(configured_secrets)
            if configured_secrets
            else (Path(env_secrets) if env_secrets else data_dir / "secrets")
        )
        self._secrets_loader = SecretsLoader(self._secrets_dir)
        self._extra_secrets: tuple[RedactedSecret, ...] = ()

        self._enabled_merchants: tuple[str, ...] = tuple(
            m for m in self._config.get(CONF_ENABLED_MERCHANTS, SUPPORTED_MERCHANTS)
            if m in SUPPORTED_MERCHANTS
        ) or SUPPORTED_MERCHANTS

        self.address: Address = build_address_from_config(self._config)
        self.store: GroceryStore = store or GroceryStore(data_dir / "grocery_hub.db")

        rate_configs = {
            merchant_id: MerchantRateConfig(
                min_interval_s=float(
                    self._config.get(
                        RATE_LIMIT_INTERVAL_KEYS[merchant_id],
                        DEFAULT_RATE_LIMIT_INTERVAL_S,
                    )
                ),
                daily_cap=int(
                    self._config.get(DAILY_CAP_KEYS[merchant_id], DEFAULT_DAILY_CAP)
                ),
            )
            for merchant_id in SUPPORTED_MERCHANTS
        }
        self.rate_limiter = RateLimiter(
            merchant_configs=rate_configs,
            store=self.store,
            on_circuit_open=self._on_circuit_open,
            now_wall=self._now_wall,
        )
        self.cache = ResponseCache(store=self.store, now_wall=self._now_wall)
        self.login_guard = LoginAttemptGuard()
        # INV-5: an in-memory guard forgets the lockout on every HA restart, which
        # would let a locked merchant be retried once per reboot. Persist it.
        self._login_guard_store: Store[dict[str, Any]] = Store(
            hass, _LOGIN_GUARD_STORAGE_VERSION, f"{DOMAIN}.login_guard"
        )
        self.login_guard.on_change = self._schedule_login_guard_save

        self.session_factory = ManagedHttpSessionFactory(
            self.rate_limiter,
            sessions_dir=data_dir / "sessions",
            store=self.store,
            logger=_LOGGER,
        )

        self._injected_adapters = dict(adapters) if adapters is not None else None
        self.adapters: dict[str, MerchantAdapter] = (
            dict(adapters) if adapters is not None else self._build_adapters()
        )

        self.grocy_client: GrocyClient | None = grocy_client
        if self.grocy_client is None:
            raw_key = str(self._config.get(CONF_GROCY_API_KEY, "")).strip()
            if raw_key:
                self.grocy_client = GrocyClient(
                    base_url=str(self._config.get(CONF_GROCY_URL, DEFAULT_GROCY_URL)),
                    api_key=RedactedSecret(raw_key),
                    verify_ssl=bool(
                        self._config.get(CONF_GROCY_VERIFY_SSL, DEFAULT_GROCY_VERIFY_SSL)
                    ),
                )

        self.llm_assistant: LocalLlmAssistant | None = (
            llm_assistant if llm_assistant is not None else self._build_llm_assistant()
        )
        self._whatsapp_channel: WhatsAppOwnerChannel | None = None
        self._ingest_tasks: set[asyncio.Task[Any]] = set()
        self._ingest_lock = asyncio.Lock()
        base_dialog = dialog_channel or self._build_dialog_channel()
        self._pending_questions: dict[str, dict[str, Any]] = {}
        self.dialog: UserDialogChannel = _TrackedDialogChannel(
            base_dialog,
            on_question_start=self._on_question_started,
            on_question_end=self._on_question_resolved,
        )

        matcher_cfg = MatcherConfig(
            auto_accept=float(
                self._config.get(CONF_MATCHER_AUTO_ACCEPT, DEFAULT_MATCHER_AUTO_ACCEPT)
            ),
            ask_owner=float(
                self._config.get(CONF_MATCHER_ASK_OWNER, DEFAULT_MATCHER_ASK_OWNER)
            ),
            bootstrap_auto_threshold=float(
                self._config.get(
                    CONF_MATCHER_BOOTSTRAP_THRESHOLD,
                    DEFAULT_MATCHER_BOOTSTRAP_THRESHOLD,
                )
            ),
        )
        optimizer_cfg = OptimizerConfig(
            max_merchants=int(self._config.get(CONF_MAX_MERCHANTS, DEFAULT_MAX_MERCHANTS)),
        )
        strict_audit = bool(
            self._config.get(CONF_LLM_STRICT_PLAN_AUDIT, DEFAULT_LLM_STRICT_PLAN_AUDIT)
        )
        self.planner = QuotePlanner(
            adapters=self.adapters,
            store=self.store,
            cache=self.cache,
            dialog=self.dialog,
            config=PlannerConfig(
                matcher_config=matcher_cfg,
                optimizer_config=optimizer_cfg,
                strict_plan_audit=strict_audit,
            ),
            clock=self._now_wall,
            llm_assistant=self.llm_assistant,
        )

        self._canary_state: dict[str, dict[str, Any]] = {
            merchant_id: {
                "ok": None,
                "status": "unknown",
                "checked_at": None,
                "error": None,
                "capabilities": (
                    self.adapters[merchant_id].capabilities().to_dict()
                    if merchant_id in self.adapters
                    else {}
                ),
            }
            for merchant_id in self._enabled_merchants
        }
        self._auth_failures: dict[str, str] = {}
        self._grocy_products: list[ClientGrocyProduct] = []
        self._grocy_groups: dict[int, GrocyProductGroup] = {}
        self._grocy_barcodes: dict[int, tuple[str, ...]] = {}
        self._product_names: dict[int, str] = {}
        self._last_quote_result: QuoteResult | None = None
        self._last_quote_total: Money | None = None
        self._last_quote_id: str | None = None
        self._preselected_policies: dict[str, CartPolicyChoice] = {}
        self._quote_policies: dict[str, dict[str, CartPolicyChoice]] = {}
        self._exito_code_provider: N8nCodeProvider | None = None
        self._last_nightly_refresh_date: str | None = None
        self._nightly_refresh_task: asyncio.Task[Any] | None = None
        self._initialized: bool = False

    def _warn_if_secret_permissive(self, path: Path) -> None:
        try:
            mode = path.stat().st_mode & 0o777
        except OSError:
            mode = 0
        if mode and mode & 0o077:
            _LOGGER.warning(
                "%s is accessible to group/others (mode %o); chmod 600 %s",
                path.name,
                mode,
                path,
            )

    def _merchant_secret_kv(self, merchant_id: str) -> dict[str, RedactedSecret]:
        """Load optional ``<merchant>.json`` secret file without ever logging values."""
        filename = f"{merchant_id}.json"
        path = self._secrets_dir / filename
        self._warn_if_secret_permissive(path)
        try:
            return self._secrets_loader.load_kv(filename, missing_ok=True)
        except (OSError, ValueError) as exc:
            _LOGGER.warning("Ignoring %s config: %s", filename, exc)
            return {}

    def _merchant_cookie_secrets(self, merchant_id: str) -> dict[str, RedactedSecret]:
        """Load optional per-merchant cookie files from secrets_dir."""
        candidates = [f"{merchant_id}_cookies.json", f"{merchant_id}_cookies.txt"]
        if merchant_id == "exito":
            candidates.append("exito_cookies.text")
        merged: dict[str, RedactedSecret] = {}
        for filename in candidates:
            path = self._secrets_dir / filename
            if not path.is_file():
                continue
            self._warn_if_secret_permissive(path)
            try:
                loaded = load_cookie_file(path, skip_expired=True, now=self._now_wall())
            except (OSError, ValueError) as exc:
                _LOGGER.warning("Ignoring %s cookie file: %s", filename, exc)
                continue
            merged.update(loaded)
        return merged

    def _extract_credentials(
        self,
        kv: Mapping[str, RedactedSecret],
    ) -> tuple[RedactedSecret, RedactedSecret] | None:
        user = (
            kv.get("email")
            or kv.get("username")
            or kv.get("login")
            or kv.get("user")
            or kv.get("access_key_login")
        )
        password = kv.get("password") or kv.get("passwd")
        if (
            user is not None
            and password is not None
            and user.reveal().strip()
            and password.reveal()
        ):
            return (RedactedSecret(user.reveal().strip()), password)
        return None

    def _build_adapters(self) -> dict[str, MerchantAdapter]:
        built: dict[str, MerchantAdapter] = {}
        access_key_provider = provider_from_env()
        env_login = os.environ.get(ENV_LOGIN, "").strip()
        access_key_login = RedactedSecret(env_login) if env_login else None
        for merchant_id in self._enabled_merchants:
            if merchant_id == "exito":
                built[merchant_id] = ExitoAdapter(
                    self.session_factory,
                    login_guard=self.login_guard,
                    default_address=self.address,
                    access_key_provider=access_key_provider,
                    access_key_login=access_key_login,
                )
            elif merchant_id == "d1":
                built[merchant_id] = D1Adapter(
                    self.session_factory,
                    login_guard=self.login_guard,
                    default_address=self.address,
                )
            elif merchant_id == "euro":
                built[merchant_id] = EuroAdapter(
                    self.session_factory,
                    login_guard=self.login_guard,
                    default_address=self.address,
                )
            elif merchant_id == "vaquita":
                built[merchant_id] = VaquitaAdapter(
                    self.session_factory,
                    login_guard=self.login_guard,
                )
        return built

    def _build_llm_assistant(self) -> LocalLlmAssistant | None:
        if not bool(self._config.get(CONF_LLM_ENABLED, DEFAULT_LLM_ENABLED)):
            return None
        endpoint = str(self._config.get(CONF_LLM_ENDPOINT, "")).strip()
        if not endpoint:
            return None
        cfg = LocalLlmConfig(
            endpoint=endpoint,
            model=str(self._config.get(CONF_LLM_MODEL, DEFAULT_LLM_MODEL)),
            timeout_s=float(self._config.get(CONF_LLM_TIMEOUT_S, DEFAULT_LLM_TIMEOUT_S)),
            strict_plan_audit=bool(
                self._config.get(CONF_LLM_STRICT_PLAN_AUDIT, DEFAULT_LLM_STRICT_PLAN_AUDIT)
            ),
        )
        return OpenAiLocalLlmAssistant(cfg, logger=_LOGGER)

    def _build_dialog_channel(self) -> UserDialogChannel:
        fallback_mode = str(
            self._config.get(CONF_FALLBACK_CHANNEL, DEFAULT_FALLBACK_CHANNEL)
        )
        mobile_service = str(self._config.get(CONF_MOBILE_NOTIFY_SERVICE, "")).strip() or None
        callback_bus = _CallbackEventSubscriber(self.hass.bus)
        ha_notify = HaNotifyChannel(
            self.hass.services,
            event_subscriber=callback_bus,
            mobile_notify_service=mobile_service if fallback_mode == "mobile_app" else None,
            now_wall=self._now_wall,
        )
        wa_target = str(self._config.get(CONF_WHATSAPP_TARGET, "")).strip()
        if not wa_target:
            return ha_notify

        wa_account = str(self._config.get(CONF_WHATSAPP_ACCOUNT, "")).strip() or None
        raw_owners = self._config.get(CONF_WHATSAPP_OWNER_NUMBERS, "")
        owner_numbers = parse_owner_numbers(raw_owners)
        raw_approval_mode = str(
            self._config.get(CONF_WHATSAPP_APPROVAL_MODE, DEFAULT_WHATSAPP_APPROVAL_MODE)
        ).strip()
        approval_mode: WhatsAppApprovalMode = (
            "any_group_member" if raw_approval_mode == "any_group_member" else "owner_only"
        )
        ingest_enabled = bool(
            self._config.get(CONF_WHATSAPP_INGEST_ENABLED, DEFAULT_WHATSAPP_INGEST_ENABLED)
        )
        wa_channel = WhatsAppOwnerChannel(
            self.hass.services,
            callback_bus,
            owner_target=RedactedSecret(wa_target),
            account=RedactedSecret(wa_account) if wa_account else None,
            buttons_as_polls=bool(
                self._config.get(
                    CONF_WHATSAPP_BUTTONS_AS_POLLS,
                    DEFAULT_WHATSAPP_BUTTONS_AS_POLLS,
                )
            ),
            authorized_owner_numbers=owner_numbers,
            approval_mode=approval_mode,
            on_incoming_message=self._on_whatsapp_incoming if ingest_enabled else None,
            llm_assistant=self.llm_assistant,
            now_wall=self._now_wall,
            logger=_LOGGER,
        )
        self._whatsapp_channel = wa_channel
        return FallbackDialogChannel(wa_channel, ha_notify, logger=_LOGGER)

    @property
    def enabled_merchants(self) -> tuple[str, ...]:
        """Return tuple of enabled merchant IDs."""
        return self._enabled_merchants

    @property
    def pending_questions(self) -> dict[str, dict[str, Any]]:
        """Return copy of currently unanswered owner questions."""
        return dict(self._pending_questions)

    def redaction_secrets(self) -> tuple[RedactedSecret, ...]:
        """Return loaded RedactedSecrets for INV-3 diagnostics/logging scrubbing."""
        secrets_list: list[RedactedSecret] = list(self._extra_secrets)
        for key in (
            CONF_GROCY_API_KEY,
            CONF_WHATSAPP_TARGET,
            CONF_WHATSAPP_ACCOUNT,
            CONF_STREET,
        ):
            val = str(self._config.get(key, "")).strip()
            if val:
                secrets_list.append(RedactedSecret(val))
        for owner_num in parse_owner_numbers(self._config.get(CONF_WHATSAPP_OWNER_NUMBERS, "")):
            secrets_list.append(RedactedSecret(owner_num))
        if self._whatsapp_channel is not None:
            secrets_list.extend(self._whatsapp_channel.redaction_secrets())
        return tuple(secrets_list)

    def get_canary_statuses(self) -> dict[str, dict[str, Any]]:
        """Return per-merchant schema-drift canary statuses for the WP8 GUI panel."""
        return {mid: dict(info) for mid, info in self._canary_state.items()}

    def get_product_names(self) -> dict[int, str]:
        """Return cached Grocy product ID -> name mapping for the WP8 GUI panel."""
        return dict(self._product_names)

    def _scrub(self, text: str) -> str:
        return redact_text(text, extra_secrets=self.redaction_secrets())

    def _fire_event(self, event_type: str, payload: Mapping[str, Any]) -> None:
        self.hass.bus.async_fire(event_type, dict(payload))

    def _on_question_started(
        self,
        question_id: str,
        text: str,
        options: Sequence[Option],
    ) -> None:
        entry = {
            "question_id": question_id,
            "text": self._scrub(text),
            "options": [opt.to_dict() for opt in options],
            "asked_at": self._now_wall().isoformat(),
        }
        self._pending_questions[question_id] = entry
        self._fire_event(EVENT_QUESTION, entry)
        if self.data is not None:
            self.async_set_updated_data(self._build_coordinator_data())

    def _on_question_resolved(self, question_id: str, answer: Answer | None) -> None:
        self._pending_questions.pop(question_id, None)
        if answer is not None and answer.timed_out:
            self._fire_event(
                EVENT_QUESTION,
                {
                    "question_id": question_id,
                    "resolved": True,
                    "timed_out": True,
                    "value": answer.value,
                },
            )
        if self.data is not None:
            self.async_set_updated_data(self._build_coordinator_data())

    def _on_circuit_open(self, merchant_id: str, reason: str) -> None:
        scrubbed = self._scrub(reason)
        self._fire_event(
            EVENT_ERROR,
            {
                "merchant_id": merchant_id,
                "error_type": "circuit_open",
                "detail": scrubbed,
            },
        )

    def _create_auth_issue(self, merchant_id: str, detail: str) -> None:
        scrubbed = self._scrub(detail)
        self._auth_failures[merchant_id] = scrubbed
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"{ISSUE_AUTH_FAILED_PREFIX}{merchant_id}",
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.ERROR,
            translation_key="auth_failed",
            translation_placeholders={
                "merchant": MERCHANT_DISPLAY_NAMES.get(merchant_id, merchant_id),
                "detail": scrubbed,
            },
        )
        self._fire_event(
            EVENT_ERROR,
            {
                "merchant_id": merchant_id,
                "error_type": "auth_failed",
                "detail": scrubbed,
            },
        )

    def _clear_auth_issue(self, merchant_id: str) -> None:
        self._auth_failures.pop(merchant_id, None)
        ir.async_delete_issue(self.hass, DOMAIN, f"{ISSUE_AUTH_FAILED_PREFIX}{merchant_id}")

    def _lock_detail(self, merchant_id: str, reason: str) -> str:
        """Explain an INV-5 lockout and how the owner clears it."""
        merchant_label = MERCHANT_DISPLAY_NAMES.get(merchant_id, merchant_id)
        return (
            f"INV-5 login lockout active for {merchant_label} (reason: {reason}). "
            f"Fix the cause, then call the {DOMAIN}.{SERVICE_RESET_LOGIN_LOCKOUT} "
            "service for this merchant."
        )

    def _apply_login_lock_state(self, merchant_id: str) -> str | None:
        """Surface a persisted/login-guard lockout as an auth repair issue."""
        reason = self.login_guard.lock_reason(merchant_id)
        if reason is None:
            return None
        detail = self._lock_detail(merchant_id, reason)
        if self._auth_failures.get(merchant_id) != detail:
            self._create_auth_issue(merchant_id, detail)
        return detail

    def _login_guard_payload(self) -> dict[str, Any]:
        """Build the persisted INV-5 payload (no secrets: only counts, reasons, msg IDs)."""
        payload: dict[str, Any] = {"merchants": self.login_guard.export_state()}
        if self._exito_code_provider is not None:
            payload["seen_message_ids"] = self._exito_code_provider.export_seen_message_ids()
        return payload

    def _schedule_login_guard_save(self) -> None:
        """Debounce-persist the guard state after every change."""
        self._login_guard_store.async_delay_save(
            self._login_guard_payload, _LOGIN_GUARD_SAVE_DELAY_S
        )

    async def async_restore_login_guard(self) -> None:
        """Restore persisted INV-5 lockouts and consumed OTP message IDs across restarts."""
        try:
            stored = await self._login_guard_store.async_load()
        except Exception as exc:  # pragma: no cover - corrupted/unreadable store
            _LOGGER.warning(
                "Could not read persisted login lockout state: %s", type(exc).__name__
            )
            return
        if not isinstance(stored, dict):
            return
        self.login_guard.restore_state(stored.get("merchants"))
        if self._exito_code_provider is not None:
            self._exito_code_provider.restore_seen_message_ids(stored.get("seen_message_ids"))
        for merchant_id in self.login_guard.locked_merchants():
            self._apply_login_lock_state(merchant_id)

    async def async_reset_login_lockout(self, merchant_id: str | None = None) -> dict[str, Any]:
        """Clear INV-5 lockout state for one merchant (or all) after owner action."""
        targets = (
            [merchant_id]
            if merchant_id is not None
            else sorted(set(self.adapters) | set(self.login_guard.locked_merchants()))
        )
        cleared: list[str] = []
        for target in targets:
            self.login_guard.reset(target)
            self._clear_auth_issue(target)
            cleared.append(target)
        await self._login_guard_store.async_save(self._login_guard_payload())
        self.async_set_updated_data(self._build_coordinator_data())
        return {"cleared": cleared, "locked": self.login_guard.locked_merchants()}

    def _create_drift_issue(self, merchant_id: str, detail: str) -> None:
        scrubbed = self._scrub(detail)
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"{ISSUE_SCHEMA_DRIFT_PREFIX}{merchant_id}",
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="schema_drift",
            translation_placeholders={
                "merchant": MERCHANT_DISPLAY_NAMES.get(merchant_id, merchant_id),
                "detail": scrubbed,
            },
        )
        self._fire_event(
            EVENT_ERROR,
            {
                "merchant_id": merchant_id,
                "error_type": "schema_drift",
                "detail": scrubbed,
            },
        )

    def _clear_drift_issue(self, merchant_id: str) -> None:
        ir.async_delete_issue(self.hass, DOMAIN, f"{ISSUE_SCHEMA_DRIFT_PREFIX}{merchant_id}")

    def _init_storage_and_secrets_sync(self) -> dict[str, Any]:
        """Run blocking directory creation, secret loading, and SQLite init in executor."""
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self.store.initialize()
        for merchant_id in self._enabled_merchants:
            kind: MerchantKind = "web" if merchant_id == "vaquita" else "vtex"
            self.store.upsert_merchant(
                Merchant(
                    id=merchant_id,
                    name=MERCHANT_DISPLAY_NAMES.get(merchant_id, merchant_id),
                    kind=kind,
                    base_url=_MERCHANT_BASE_URLS.get(merchant_id, ""),
                    enabled=True,
                )
            )
        tokens = list(self._secrets_loader.load_tokens_for_scrubbing())
        merchant_kv: dict[str, dict[str, RedactedSecret]] = {}
        merchant_cookies: dict[str, dict[str, RedactedSecret]] = {}
        for merchant_id in self._enabled_merchants:
            kv = self._merchant_secret_kv(merchant_id)
            if kv:
                merchant_kv[merchant_id] = kv
                tokens.extend(kv.values())
            cookies = self._merchant_cookie_secrets(merchant_id)
            if cookies:
                merchant_cookies[merchant_id] = cookies
                tokens.extend(cookies.values())

        dedup_tokens: list[RedactedSecret] = []
        seen_raw: set[str] = set()
        for tok in tokens:
            raw_tok = tok.reveal()
            if len(raw_tok) >= 4 and raw_tok not in seen_raw:
                seen_raw.add(raw_tok)
                dedup_tokens.append(tok)

        latest_quotes = self.store.list_quotes(limit=1)
        return {
            "tokens": tuple(dedup_tokens),
            "latest_quotes": latest_quotes,
            "merchant_kv": merchant_kv,
            "merchant_cookies": merchant_cookies,
        }

    async def async_initialize(self) -> None:
        """Initialize SQLite store, secrets redaction, and cached quote metadata off-loop."""
        if self._initialized:
            return
        init_res = await self.hass.async_add_executor_job(self._init_storage_and_secrets_sync)
        tokens: tuple[RedactedSecret, ...] = init_res["tokens"]
        self._extra_secrets = tokens
        for filt in _LOGGER.filters:
            if isinstance(filt, RedactingLogFilter):
                filt.update_secrets(self.redaction_secrets())

        await self.rate_limiter.async_warm_merchants(self._enabled_merchants)

        merchant_kv: Mapping[str, Mapping[str, RedactedSecret]] = init_res["merchant_kv"]
        merchant_cookies: Mapping[str, Mapping[str, RedactedSecret]] = init_res["merchant_cookies"]
        if self._injected_adapters is None:
            for merchant_id, adapter in self.adapters.items():
                kv = merchant_kv.get(merchant_id, {})
                cookies = merchant_cookies.get(merchant_id, {})
                if isinstance(adapter, VtexAdapter):
                    creds = self._extract_credentials(kv)
                    adapter.configure_auth(
                        credentials=creds,
                        session_broker_cookies=cookies or None,
                    )
                    if merchant_id == "exito":
                        access_key_provider = provider_from_config(kv) or provider_from_env()
                        if access_key_provider is not None:
                            object.__setattr__(
                                access_key_provider,
                                "on_seen_change",
                                self._schedule_login_guard_save,
                            )
                            self._exito_code_provider = access_key_provider
                        access_key_login: RedactedSecret | None = (
                            kv.get("access_key_login")
                            or kv.get("login")
                            or kv.get("email")
                        )
                        if access_key_login is None:
                            env_login = os.environ.get(ENV_LOGIN, "").strip()
                            access_key_login = RedactedSecret(env_login) if env_login else None
                        adapter.configure_access_key(
                            provider=access_key_provider,
                            login=access_key_login,
                        )
                elif isinstance(adapter, VaquitaAdapter):
                    email = kv.get("email") or kv.get("login") or kv.get("username")
                    password = kv.get("password") or kv.get("passwd")
                    bearer = kv.get("bearer_token") or kv.get("token")
                    adapter.configure_auth(
                        email=email,
                        password=password,
                        bearer_token=bearer,
                    )

        await self.async_restore_login_guard()

        if self._whatsapp_channel is not None:
            schema = await async_detect_whatsapp_send_schema(self.hass)
            self._whatsapp_channel.set_send_schema(schema)
            if not str(self._config.get(CONF_WHATSAPP_ACCOUNT, "")).strip():
                accounts = await async_discover_whatsapp_accounts(self.hass)
                discovered_num = next(
                    (
                        str(acc.get("number", "")).strip()
                        for acc in accounts
                        if str(acc.get("number", "")).strip()
                    ),
                    "",
                )
                if discovered_num:
                    self._whatsapp_channel.set_account(RedactedSecret(discovered_num))
                    seen_extra = {s.reveal() for s in self._extra_secrets}
                    if discovered_num not in seen_extra:
                        self._extra_secrets = (
                            *self._extra_secrets,
                            RedactedSecret(discovered_num),
                        )
                        for filt in _LOGGER.filters:
                            if isinstance(filt, RedactingLogFilter):
                                filt.update_secrets(self.redaction_secrets())
            if self._whatsapp_channel.is_group_target:
                wa_target = str(self._config.get(CONF_WHATSAPP_TARGET, "")).strip()
                wa_account = str(self._config.get(CONF_WHATSAPP_ACCOUNT, "")).strip() or None
                owner_lids = await async_resolve_group_owner_lids(
                    self.hass,
                    wa_target,
                    account_number=wa_account,
                )
                if owner_lids:
                    self._whatsapp_channel.set_authorized_owner_lids(
                        [RedactedSecret(lid) for lid in owner_lids]
                    )
                    for filt in _LOGGER.filters:
                        if isinstance(filt, RedactingLogFilter):
                            filt.update_secrets(self.redaction_secrets())
            if bool(
                self._config.get(CONF_WHATSAPP_INGEST_ENABLED, DEFAULT_WHATSAPP_INGEST_ENABLED)
            ):
                self._whatsapp_channel.start_listening()

        latest_quotes = init_res["latest_quotes"]
        if latest_quotes:
            self._last_quote_total = latest_quotes[0].plan.total
            self._last_quote_id = latest_quotes[0].id
        self._initialized = True

    def _on_whatsapp_incoming(self, msg: IncomingWhatsAppMessage) -> None:
        """Schedule passive shopping-list ingest when a WhatsApp channel message arrives."""
        if not msg.text.strip():
            return

        def _schedule() -> None:
            coro = self._async_process_whatsapp_ingest(msg)
            task: asyncio.Task[None] = (
                self.hass.async_create_task(coro)
                if hasattr(self.hass, "async_create_task")
                else asyncio.create_task(coro)
            )
            self._ingest_tasks.add(task)
            task.add_done_callback(self._ingest_tasks.discard)

        hass_loop = getattr(self.hass, "loop", None)
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None

        if running is not None and (hass_loop is None or running is hass_loop):
            _schedule()
        elif hass_loop is not None:
            hass_loop.call_soon_threadsafe(_schedule)
        elif hasattr(self.hass, "add_job"):
            self.hass.add_job(self._async_process_whatsapp_ingest, msg)

    async def _async_process_whatsapp_ingest(self, msg: IncomingWhatsAppMessage) -> None:
        """Parse an incoming WhatsApp list, run read-only quote, and prompt owner approval."""
        async with self._ingest_lock:
            try:
                await self.async_initialize()
                await self._async_refresh_grocy_catalog()
                matcher_products = self._build_matcher_products()
                demands, unparsed = await parse_shopping_list_with_llm(
                    msg.text,
                    grocy_products=matcher_products,
                    llm_assistant=self.llm_assistant,
                )
                if not demands:
                    return

                preview_items = [
                    f"{int(d.qty) if float(d.qty).is_integer() else d.qty}x {d.raw_text}"
                    for d in demands[:6]
                ]
                if len(demands) > 6:
                    preview_items.append(f"(+{len(demands) - 6} más)")
                preview = ", ".join(preview_items)
                unparsed_note = (
                    f" (ignoradas {len(unparsed)} línea(s) no reconocidas)"
                    if unparsed
                    else ""
                )
                await self.dialog.notify(
                    f"🛒 Recibí {len(demands)} artículo(s): {preview}. "
                    f"Buscando en {len(self.adapters)} comercio(s)...{unparsed_note}",
                    level="info",
                )

                async def _report_progress(stage: str, payload: Mapping[str, Any]) -> None:
                    with contextlib.suppress(Exception):
                        if stage == "searching_merchant":
                            mid = str(payload.get("merchant_id", ""))
                            name = MERCHANT_DISPLAY_NAMES.get(mid, mid)
                            idx = int(payload.get("index", 1))
                            total = int(payload.get("total", 1))
                            await self.dialog.notify(
                                f"🔎 Buscando en {name} ({idx}/{total})...",
                                level="info",
                            )
                        elif stage == "merchant_error":
                            mid = str(payload.get("merchant_id", ""))
                            name = MERCHANT_DISPLAY_NAMES.get(mid, mid)
                            step = str(payload.get("step", "consulta"))
                            step_es = _STEP_LABELS_ES.get(step, step)
                            err = self._scrub(str(payload.get("error", "")))
                            await self.dialog.notify(
                                f"⚠️ {name} falló en {step_es}: {err}",
                                level="warning",
                            )
                        elif stage == "checking_availability":
                            mids = payload.get("merchants") or ()
                            names = [
                                MERCHANT_DISPLAY_NAMES.get(str(m), str(m)) for m in mids
                            ]
                            if names:
                                await self.dialog.notify(
                                    "📦 Verificando disponibilidad y envío en "
                                    f"{', '.join(names)}...",
                                    level="info",
                                )

                quote_out = await self.async_quote_list(
                    items_text_or_demands=demands,
                    use_grocy_shopping_list=False,
                    request_approval=True,
                    on_progress=_report_progress,
                    continue_on_merchant_error=True,
                )
                plan_dict = quote_out["plan"]
                approval = quote_out.get("approval") or {}
                approved = bool(approval.get("approved")) if isinstance(approval, dict) else False
                merchant_errors = quote_out.get("merchant_errors") or {}

                self._fire_event(
                    EVENT_WHATSAPP_INGEST,
                    {
                        "is_group": msg.is_group,
                        "item_count": len(demands),
                        "unparsed_count": max(
                            len(unparsed),
                            len(quote_out.get("unparsed_lines", ())),
                        ),
                        "quote_id": plan_dict["quote_id"],
                        "total": plan_dict["total"],
                        "approved": approved,
                    },
                )
                if not plan_dict.get("per_merchant"):
                    demand_names = {d.request_item_id: d.raw_text for d in demands}
                    unfulfilled = plan_dict.get("unfulfilled") or []
                    unfulfilled_names: list[str] = []
                    for u in unfulfilled[:6]:
                        if not isinstance(u, Mapping):
                            continue
                        did = str(u.get("demand_id", ""))
                        label = demand_names.get(did, did or "artículo")
                        reason = u.get("reason", "no disponible")
                        unfulfilled_names.append(f"{label} ({reason})")
                    unfulfilled_summary = (
                        ", ".join(unfulfilled_names) or f"{len(demands)} artículo(s)"
                    )
                    err_note = (
                        f" ({len(merchant_errors)} comercio(s) con error)"
                        if merchant_errors
                        else ""
                    )
                    await self.dialog.notify(
                        f"❌ No se pudieron cotizar artículos disponibles ({unfulfilled_summary})."
                        f"{err_note}",
                        level="warning",
                    )
                elif approved:
                    total_fmt = format_cop(plan_dict["total"])
                    merchant_ids = [
                        str(mp.get("merchant_id", ""))
                        for mp in plan_dict.get("per_merchant", ())
                        if isinstance(mp, Mapping) and mp.get("merchant_id")
                    ]
                    merchant_names = [
                        MERCHANT_DISPLAY_NAMES.get(mid, mid) for mid in merchant_ids
                    ]
                    target_note = (
                        f" en {', '.join(merchant_names)}" if merchant_names else ""
                    )
                    await self.dialog.notify(
                        f"✅ Plan {plan_dict['quote_id']} aprobado ({total_fmt}). "
                        f"Agregando artículos al carrito{target_note}...",
                        level="info",
                    )
                    try:
                        pop_res = await self.async_populate_carts(quote_id=plan_dict["quote_id"])
                    except Exception as exc:
                        detail = self._scrub(str(exc) or type(exc).__name__)
                        _LOGGER.warning(
                            "Cart population after WhatsApp approval failed: %s",
                            detail,
                        )
                        await self.dialog.notify(
                            f"⚠️ Plan {plan_dict['quote_id']} aprobado, pero falló al "
                            f"llenar el carrito ({type(exc).__name__}): {detail}",
                            level="warning",
                        )
                    else:
                        carts = pop_res.get("carts") or {}
                        cart_urls = pop_res.get("cart_urls") or {}
                        lines = [f"🛒 Carrito actualizado (plan {plan_dict['quote_id']}):"]
                        for mid, snap_dict in carts.items():
                            m_name = MERCHANT_DISPLAY_NAMES.get(mid, mid)
                            items_n = len(snap_dict.get("items", ()))
                            sub_fmt = format_cop(int(snap_dict.get("subtotal", 0)))
                            lines.append(f"• {m_name}: {items_n} artículo(s) ({sub_fmt})")
                            url = cart_urls.get(mid)
                            if url:
                                lines.append(f"  🔗 Abrir carrito: {url}")
                        if cart_urls:
                            lines.append(
                                "Toca el enlace para cargar los productos en tu navegador o app."
                            )
                        await self.dialog.notify("\n".join(lines), level="info")
                elif approval:
                    await self.dialog.notify(
                        f"Plan {plan_dict['quote_id']} no aprobado. Ningún carrito fue modificado.",
                        level="info",
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                detail = self._scrub(str(exc) or type(exc).__name__)
                _LOGGER.warning("WhatsApp ingest processing failed: %s", detail)
                with contextlib.suppress(Exception):
                    await self.dialog.notify(
                        f"❌ Error al cotizar tu mensaje ({type(exc).__name__}): {detail}",
                        level="error",
                    )

    async def async_shutdown(self) -> None:
        """Cleanly close HTTP sessions, Grocy client, dialog listeners, and SQLite store.

        Each resource is closed independently so one failing close cannot keep the
        config entry loaded or leave the SQLite handle open.
        """
        for task in list(self._ingest_tasks):
            task.cancel()
        self._ingest_tasks.clear()
        if self._nightly_refresh_task is not None and not self._nightly_refresh_task.done():
            self._nightly_refresh_task.cancel()
        self._nightly_refresh_task = None
        if self._whatsapp_channel is not None:
            try:
                self._whatsapp_channel.close()
            except Exception as exc:  # pragma: no cover - defensive cleanup
                _LOGGER.warning("WhatsApp channel close failed: %s", type(exc).__name__)
        try:
            await self.session_factory.close_all()
        except Exception as exc:  # pragma: no cover - defensive cleanup
            _LOGGER.warning("HTTP session close failed: %s", type(exc).__name__)
        if self.grocy_client is not None:
            try:
                await self.grocy_client.close()
            except Exception as exc:  # pragma: no cover - defensive cleanup
                _LOGGER.warning("Grocy client close failed: %s", type(exc).__name__)
        try:
            # Flush the debounced INV-5 state on unload/reload.
            await self._login_guard_store.async_save(self._login_guard_payload())
        except Exception as exc:  # pragma: no cover - defensive cleanup
            _LOGGER.warning("Login guard save failed: %s", type(exc).__name__)
        try:
            await self.hass.async_add_executor_job(self.store.close)
        except Exception as exc:  # pragma: no cover - defensive cleanup
            _LOGGER.warning("Store close failed: %s", type(exc).__name__)

    def _derive_merchant_snapshot(
        self,
        merchant_id: str,
        budget: MerchantBudgetStatus,
    ) -> MerchantStatusSnapshot:
        canary = self._canary_state.get(merchant_id, {})
        canary_ok = canary.get("ok")
        auth_err = self._auth_failures.get(merchant_id)
        lock_reason = self.login_guard.lock_reason(merchant_id)
        if lock_reason is not None:
            status = "auth_failed"
            last_error: str | None = self._lock_detail(merchant_id, lock_reason)
        elif auth_err:
            status = "auth_failed"
            last_error = auth_err
        elif canary_ok is False:
            status = str(canary.get("status", "schema_drift"))
            last_error = canary.get("error")
        elif budget.circuit_state == "open":
            status = "circuit_open"
            last_error = budget.last_error
        elif budget.backoff_until is not None:
            status = "rate_limited"
            last_error = budget.last_error
        elif budget.last_error:
            status = "degraded"
            last_error = budget.last_error
        elif canary_ok is True or budget.last_success_at is not None:
            status = "healthy"
            last_error = None
        else:
            status = "idle"
            last_error = None

        return MerchantStatusSnapshot(
            merchant_id=merchant_id,
            status=status,
            last_success=budget.last_success_at,
            circuit_state=budget.circuit_state,
            daily_budget_used=budget.daily_count,
            daily_cap=budget.daily_cap,
            canary_ok=canary_ok if isinstance(canary_ok, bool) else None,
            canary_checked_at=canary.get("checked_at"),
            last_error=self._scrub(str(last_error)) if last_error else None,
            capabilities=dict(canary.get("capabilities", {})),
            login_locked=lock_reason is not None,
            lock_reason=lock_reason,
        )

    def _build_coordinator_data(self) -> GroceryHubCoordinatorData:
        now_wall = self._now_wall()
        merchants: dict[str, MerchantStatusSnapshot] = {}
        for merchant_id in self._enabled_merchants:
            budget = self.rate_limiter.get_merchant_budget_status(merchant_id)
            merchants[merchant_id] = self._derive_merchant_snapshot(merchant_id, budget)
        return GroceryHubCoordinatorData(
            merchants=merchants,
            last_quote_total=self._last_quote_total,
            last_quote_id=self._last_quote_id,
            pending_questions_count=len(self._pending_questions),
            in_refresh_window=is_in_refresh_window(now_wall),
            grocy_products_count=len(self._grocy_products),
            updated_at=now_wall,
        )

    def _build_matcher_products(self) -> list[GrocyProduct]:
        products_by_id = {p.id: p for p in self._grocy_products}
        parent_ids = {
            p.parent_product_id
            for p in self._grocy_products
            if p.parent_product_id is not None
        }
        return [
            _to_matcher_grocy_product(
                p,
                self._grocy_barcodes.get(p.id, ()),
                product_groups=self._grocy_groups,
                products_by_id=products_by_id,
                parent_ids=parent_ids,
            )
            for p in self._grocy_products
        ]

    async def _async_refresh_grocy_catalog(self) -> None:
        if self.grocy_client is None:
            return
        try:
            products = await self.grocy_client.get_products(use_cache=False)
            barcodes_list = await self.grocy_client.get_product_barcodes(use_cache=False)
            groups: list[GrocyProductGroup] = []
            try:
                groups = await self.grocy_client.get_product_groups(use_cache=False)
            except GroceryHubError as exc:
                _LOGGER.debug("Grocy product_groups refresh skipped: %s", self._scrub(str(exc)))
        except AuthError as exc:
            self._fire_event(
                EVENT_ERROR,
                {
                    "merchant_id": "grocy",
                    "error_type": "auth_failed",
                    "detail": self._scrub(str(exc)),
                },
            )
            return
        except GroceryHubError as exc:
            _LOGGER.warning("Grocy product refresh failed: %s", self._scrub(str(exc)))
            return
        barcode_map: dict[int, list[str]] = {}
        for bc in barcodes_list:
            if bc.barcode.strip():
                barcode_map.setdefault(bc.product_id, []).append(bc.barcode.strip())
        self._grocy_products = products
        self._grocy_groups = {g.id: g for g in groups}
        self._grocy_barcodes = {pid: tuple(codes) for pid, codes in barcode_map.items()}
        self._product_names = {p.id: p.name for p in products}

    async def async_run_canaries(
        self,
        merchants: Sequence[str] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Run health_canary() sequentially across requested merchants and manage repair issues."""
        targets = (
            [m for m in merchants if m in self.adapters]
            if merchants is not None
            else list(self.adapters)
        )
        results: dict[str, dict[str, Any]] = {}
        for merchant_id in targets:
            adapter = self.adapters[merchant_id]
            checked_at = self._now_wall()
            caps = adapter.capabilities().to_dict()
            try:
                ok = await adapter.health_canary()
                # A public/anonymous canary can succeed while login is locked out.
                # Clearing the auth issue then would hide an INV-5 lockout.
                lock_detail = self._apply_login_lock_state(merchant_id)
                if lock_detail is not None:
                    ok = False
                else:
                    self._clear_auth_issue(merchant_id)
                if ok:
                    self._clear_drift_issue(merchant_id)
                elif lock_detail is None:
                    self._create_drift_issue(merchant_id, "health_canary returned False")
                entry = {
                    "ok": bool(ok),
                    "status": "ok" if ok else ("auth_failed" if lock_detail else "drift"),
                    "checked_at": checked_at,
                    "error": lock_detail or (None if ok else "health_canary returned False"),
                    "capabilities": caps,
                }
            except (AuthError, LoginLockoutError) as exc:
                detail = self._scrub(str(exc))
                self._create_auth_issue(merchant_id, detail)
                entry = {
                    "ok": False,
                    "status": "error",
                    "checked_at": checked_at,
                    "error": detail,
                    "capabilities": caps,
                }
            except SchemaDrift as exc:
                detail = self._scrub(str(exc))
                self._create_drift_issue(merchant_id, detail)
                entry = {
                    "ok": False,
                    "status": "drift",
                    "checked_at": checked_at,
                    "error": detail,
                    "capabilities": caps,
                }
            except GroceryHubError as exc:
                detail = self._scrub(str(exc))
                entry = {
                    "ok": False,
                    "status": "error",
                    "checked_at": checked_at,
                    "error": detail,
                    "capabilities": caps,
                }
            self._canary_state[merchant_id] = entry
            results[merchant_id] = dict(entry)
        return results

    async def async_refresh_prices(
        self,
        *,
        merchants: Sequence[str] | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Refresh watchlist Grocy product prices and run schema-drift canaries (§10, §14)."""
        await self.async_initialize()
        now_wall = self._now_wall()
        in_window = is_in_refresh_window(now_wall)
        if not force and not in_window:
            return {
                "skipped": True,
                "reason": "outside_refresh_window",
                "window": "01:00-05:00 America/Bogota",
                "canaries": {},
                "refreshed_products": 0,
                "observations_recorded": 0,
            }

        await self._async_refresh_grocy_catalog()
        canary_results = await self.async_run_canaries(merchants)

        target_merchants = (
            [m for m in merchants if m in self.adapters]
            if merchants is not None
            else list(self.adapters)
        )

        # Watchlist: products marked watch_price or below min_stock_amount (§14)
        watched_products: list[ClientGrocyProduct] = []
        stock_by_product: dict[int, float] = {}
        if self.grocy_client is not None:
            try:
                for entry in await self.grocy_client.get_stock(use_cache=False):
                    stock_by_product[entry.product_id] = (
                        stock_by_product.get(entry.product_id, 0.0) + entry.amount
                    )
            except GroceryHubError as exc:
                _LOGGER.debug("Grocy stock read skipped: %s", self._scrub(str(exc)))
        for prod in self._grocy_products:
            watch_flag = str(prod.userfields.get("watch_price", "")).lower() in {"1", "true", "yes"}
            below_min = prod.min_stock_amount > 0 and (
                stock_by_product.get(prod.id, 0.0) < prod.min_stock_amount
            )
            if watch_flag or below_min:
                watched_products.append(prod)

        observations_recorded = 0
        for prod in watched_products:
            barcodes = self._grocy_barcodes.get(prod.id, ())
            ean = barcodes[0] if barcodes else None
            for merchant_id in target_merchants:
                adapter = self.adapters[merchant_id]
                try:
                    offers = await adapter.search(prod.name, ean=ean, limit=3)
                except (AuthError, LoginLockoutError) as exc:
                    self._create_auth_issue(merchant_id, str(exc))
                    continue
                except SchemaDrift as exc:
                    self._create_drift_issue(merchant_id, str(exc))
                    continue
                except GroceryHubError:
                    continue

                for offer in offers:
                    await self.store.async_record_offer(offer, source="search")
                    observations_recorded += 1

        self.async_set_updated_data(self._build_coordinator_data())
        return {
            "skipped": False,
            "in_refresh_window": in_window,
            "canaries": {
                mid: {
                    "ok": info["ok"],
                    "status": info["status"],
                    "checked_at": (
                        info["checked_at"].isoformat()
                        if isinstance(info.get("checked_at"), datetime)
                        else info.get("checked_at")
                    ),
                    "error": info.get("error"),
                }
                for mid, info in canary_results.items()
            },
            "refreshed_products": len(watched_products),
            "observations_recorded": observations_recorded,
        }

    def _schedule_nightly_refresh(self) -> None:
        """Schedule nightly price refresh without blocking initial integration startup."""
        if self._nightly_refresh_task is not None and not self._nightly_refresh_task.done():
            return

        async def _run_bg() -> None:
            try:
                await self.async_refresh_prices(force=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _LOGGER.warning(
                    "Background nightly refresh failed: %s",
                    self._scrub(str(exc) or type(exc).__name__),
                )

        if hasattr(self.hass, "async_create_background_task"):
            task: asyncio.Task[Any] = self.hass.async_create_background_task(
                _run_bg(), name="grocery_hub_nightly_refresh"
            )
        elif hasattr(self.hass, "async_create_task"):
            task = self.hass.async_create_task(_run_bg())
        else:
            task = asyncio.create_task(_run_bg())
        self._nightly_refresh_task = task

    async def _async_update_data(self) -> GroceryHubCoordinatorData:
        """Periodic coordinator poll: refresh Grocy cache and run nightly watchlist refresh."""
        try:
            await self.async_initialize()
            await self._async_refresh_grocy_catalog()

            now_wall = self._now_wall()
            bogota_date = now_wall.astimezone(ZoneInfo("America/Bogota")).date().isoformat()
            if (
                is_in_refresh_window(now_wall)
                and self._last_nightly_refresh_date != bogota_date
            ):
                self._last_nightly_refresh_date = bogota_date
                if self.data is None:
                    self._schedule_nightly_refresh()
                else:
                    await self.async_refresh_prices(force=True)

            latest_quotes = await self.hass.async_add_executor_job(
                partial(self.store.list_quotes, limit=1)
            )
            if latest_quotes:
                self._last_quote_total = latest_quotes[0].plan.total
                self._last_quote_id = latest_quotes[0].id

            return self._build_coordinator_data()
        except Exception as err:
            raise UpdateFailed(f"Grocery Hub update failed: {self._scrub(str(err))}") from err

    async def async_quote_list(
        self,
        *,
        items_text_or_demands: str | Sequence[Demand] | None = None,
        use_grocy_shopping_list: bool = True,
        request_approval: bool = False,
        on_progress: ProgressCallback | None = None,
        continue_on_merchant_error: bool = True,
    ) -> dict[str, Any]:
        """Run QuotePlanner.quote_list and publish grocery_hub_quote_ready."""
        await self.async_initialize()
        await self._async_refresh_grocy_catalog()
        matcher_products = self._build_matcher_products()

        quote_input: str | list[Demand]
        if items_text_or_demands is None or isinstance(items_text_or_demands, str):
            quote_input = (items_text_or_demands or "").strip()
        else:
            quote_input = list(items_text_or_demands)
        if not quote_input and use_grocy_shopping_list and self.grocy_client is not None:
            sl_items = await self.grocy_client.get_shopping_list(use_cache=False)
            grocy_demands: list[Demand] = []
            for item in sl_items:
                if item.done:
                    continue
                prod_name = self._product_names.get(item.product_id or -1)
                label = (prod_name or item.note or "").strip()
                if label:
                    qty_int = max(1, round(item.amount))
                    grocy_demands.append(
                        Demand(
                            request_item_id=f"item-{len(grocy_demands) + 1:03d}",
                            raw_text=label,
                            qty=float(qty_int),
                            grocy_product_id=item.product_id,
                        )
                    )
            quote_input = grocy_demands

        preselected = dict(self._preselected_policies)
        self._preselected_policies.clear()
        try:
            result = await self.planner.quote_list(
                quote_input,
                address=self.address,
                grocy_products=matcher_products,
                preselected_policies=preselected or None,
                on_progress=on_progress,
                continue_on_merchant_error=continue_on_merchant_error,
            )
        except (AuthError, LoginLockoutError) as exc:
            if exc.merchant_id:
                self._create_auth_issue(exc.merchant_id, str(exc))
            raise
        except SchemaDrift as exc:
            if exc.merchant_id:
                self._create_drift_issue(exc.merchant_id, str(exc))
            raise

        for mid, err_detail in result.merchant_errors.items():
            err_type = result.merchant_error_types.get(mid, "")
            if err_type in {"AuthError", "LoginLockoutError"}:
                self._create_auth_issue(mid, err_detail)
            elif err_type == "SchemaDrift":
                self._create_drift_issue(mid, err_detail)

        self._last_quote_result = result
        self._last_quote_total = result.plan.total
        self._last_quote_id = result.plan.quote_id

        approval_payload: dict[str, Any] | None = None
        if request_approval and result.plan.per_merchant:
            approval = await self.planner.request_plan_approval(
                result.plan,
                availabilities=result.availabilities,
                shipping_quotes=result.live_shipping_quotes,
                runner_ups=result.runner_up_by_demand,
            )
            await self.store.async_save_quote_approval(
                result.plan.quote_id,
                approval,
                updated_at=self._now_wall(),
            )
            if approval.approved:
                await self.hass.async_add_executor_job(
                    self.store.update_quote_status,
                    result.plan.quote_id,
                    "approved",
                )
            approval_payload = approval.to_dict()

        plan_dict = result.plan.to_dict()
        self._fire_event(
            EVENT_QUOTE_READY,
            {
                "quote_id": result.plan.quote_id,
                "total": result.plan.total,
                "basket_hash": result.plan.basket_hash,
                "merchants": [mp.merchant for mp in result.plan.per_merchant],
                "unfulfilled_count": len(result.plan.unfulfilled),
            },
        )
        self.async_set_updated_data(self._build_coordinator_data())

        return {
            "plan": plan_dict,
            "unparsed_lines": list(result.unparsed_lines),
            "pending_question_ids": list(result.pending_question_ids),
            "proposed_grocy_products": [p.to_dict() for p in result.proposed_grocy_products],
            "approval": approval_payload,
            "merchant_errors": {
                mid: self._scrub(err) for mid, err in result.merchant_errors.items()
            },
        }

    async def _load_plan_for_quote(self, quote_id: str) -> PurchasePlan:
        if (
            self._last_quote_result is not None
            and self._last_quote_result.plan.quote_id == quote_id
        ):
            return self._last_quote_result.plan
        record = await self.store.async_get_quote(quote_id)
        if record is None:
            raise ValueError(f"Unknown quote_id: {quote_id!r}")
        return record.plan

    async def async_approve_plan(
        self,
        *,
        quote_id: str,
        basket_hash: str,
        max_total: int,
        approved: bool = True,
    ) -> dict[str, Any]:
        """Record an explicit INV-2 / INV-7 PlanApproval decoupled from populate_carts."""
        await self.async_initialize()
        checked_max = ensure_money(max_total, field_name="max_total")
        plan = await self._load_plan_for_quote(quote_id)
        canonical_hash = compute_basket_hash(plan.per_merchant, currency=plan.currency)
        if basket_hash != plan.basket_hash or basket_hash != canonical_hash:
            raise PlanApprovalRequiredError(
                "INV-2 / INV-7 violation: basket_hash does not match quote"
            )
        if approved and plan.total > checked_max:
            raise PlanApprovalRequiredError(
                f"INV-2 / INV-7 violation: plan total {plan.total} exceeds max_total {checked_max}"
            )
        now_ts = self._now_wall()
        approval = PlanApproval(
            quote_id=quote_id,
            basket_hash=basket_hash,
            max_total=checked_max,
            approved_at=now_ts,
            approved=approved,
            approver="owner",
        )
        await self.store.async_save_quote_approval(
            quote_id,
            approval,
            updated_at=now_ts,
        )
        status = "approved" if approved else "rejected"
        await self.hass.async_add_executor_job(self.store.update_quote_status, quote_id, status)
        await self.store.async_record_audit(
            "owner",
            "approve_plan",
            f"quote_id={quote_id} approved={approved} max_total={checked_max}",
            ts=now_ts,
        )
        return approval.to_dict()

    def _build_merchant_cart_url(self, merchant_id: str, snap: CartSnapshot) -> str:
        """Return a clickable storefront cart handoff URL for a populated merchant cart."""
        adapter = self.adapters.get(merchant_id)
        builder = getattr(adapter, "build_cart_handoff_url", None) if adapter is not None else None
        if callable(builder):
            return str(builder(snap.items))
        base = _MERCHANT_BASE_URLS.get(merchant_id, "").rstrip("/")
        return f"{base}/checkout/cart/" if base else ""

    async def async_populate_carts(
        self,
        *,
        quote_id: str,
        basket_hash: str | None = None,
        max_total: int | None = None,
        approved: bool | None = None,
    ) -> dict[str, Any]:
        """Populate merchant carts for an approved quote (INV-2; NEVER places order)."""
        await self.async_initialize()

        plan: PurchasePlan | None = None
        availabilities: Sequence[Availability] = ()
        shipping_quotes: Sequence[ShippingQuote] = ()
        policies: dict[str, CartPolicyChoice] = {}

        if (
            self._last_quote_result is not None
            and self._last_quote_result.plan.quote_id == quote_id
        ):
            plan = self._last_quote_result.plan
            availabilities = self._last_quote_result.availabilities
            shipping_quotes = self._last_quote_result.live_shipping_quotes
            policies.update(self._last_quote_result.cart_policies)
        else:
            record = await self.store.async_get_quote(quote_id)
            if record is not None:
                plan = record.plan

        if plan is None:
            raise ValueError(f"Unknown quote_id: {quote_id!r}")

        meta = await self.store.async_get_quote_metadata(quote_id)
        if meta is not None:
            if not availabilities:
                availabilities = meta.availabilities
            if not shipping_quotes:
                shipping_quotes = meta.shipping_quotes
            for mid, pol in meta.cart_policies.items():
                policies.setdefault(mid, pol)

        for mid, pol in self._quote_policies.pop(quote_id, {}).items():
            policies[mid] = pol
        for mid, pol in self._preselected_policies.items():
            policies.setdefault(mid, pol)
        self._preselected_policies.clear()

        persisted_approval = meta.approval if meta is not None else None
        if basket_hash is None or max_total is None or approved is None:
            if persisted_approval is None or not persisted_approval.approved:
                raise PlanApprovalRequiredError(
                    "INV-2 violation: quote must be approved via approve_plan or inline args"
                )
            approval = persisted_approval
        else:
            checked_max = ensure_money(max_total, field_name="max_total")
            if persisted_approval is not None:
                if not persisted_approval.approved:
                    raise PlanApprovalRequiredError(
                        "INV-2 violation: persisted plan approval was rejected"
                    )
                if persisted_approval.basket_hash != basket_hash:
                    raise PlanApprovalRequiredError(
                        "INV-2 / INV-7 violation: basket_hash differs from persisted approval"
                    )
                if checked_max > persisted_approval.max_total:
                    raise PlanApprovalRequiredError(
                        "INV-2 / INV-7 violation: max_total exceeds persisted approval"
                    )
            approval = PlanApproval(
                quote_id=quote_id,
                basket_hash=basket_hash,
                max_total=checked_max,
                approved_at=self._now_wall(),
                approved=approved,
            )

        snapshots = await self.planner.populate_carts(
            plan,
            policies,
            approval,
            availabilities=availabilities,
            shipping_quotes=shipping_quotes,
        )
        await self.hass.async_add_executor_job(
            self.store.update_quote_status,
            quote_id,
            "carts_populated",
        )
        self._fire_event(
            EVENT_CART_POPULATED,
            {
                "quote_id": quote_id,
                "basket_hash": approval.basket_hash,
                "merchants": sorted(snapshots.keys()),
            },
        )
        cart_urls = {
            mid: url
            for mid, snap in snapshots.items()
            if (url := self._build_merchant_cart_url(mid, snap))
        }
        return {
            "quote_id": quote_id,
            "carts": {mid: snap.to_dict() for mid, snap in snapshots.items()},
            "cart_urls": cart_urls,
        }

    async def async_restore_cart(
        self,
        *,
        merchant_id: str,
        snapshot_id: str | None = None,
    ) -> dict[str, Any]:
        """Restore a merchant cart to a previously saved CartSnapshot (INV-2)."""
        await self.async_initialize()
        restored = await self.planner.restore_cart_from_snapshot(
            merchant_id,
            snapshot_id,
        )
        return restored.to_dict()

    async def async_import_orders(
        self,
        *,
        merchants: Sequence[str] | None = None,
        since: date | None = None,
        bootstrap_mappings: bool = True,
    ) -> dict[str, Any]:
        """Import historical orders from enabled merchants and optionally bootstrap sku_map."""
        await self.async_initialize()
        targets = (
            [m for m in merchants if m in self.adapters]
            if merchants is not None
            else list(self.adapters)
        )
        imported_orders = 0
        all_orders = []
        errors: dict[str, str] = {}
        for merchant_id in targets:
            adapter = self.adapters[merchant_id]
            try:
                await adapter.login()
                orders = await adapter.get_orders(since=since)
                self._clear_auth_issue(merchant_id)
            except (AuthError, LoginLockoutError) as exc:
                detail = self._scrub(str(exc))
                self._create_auth_issue(merchant_id, detail)
                errors[merchant_id] = detail
                continue
            except SchemaDrift as exc:
                detail = self._scrub(str(exc))
                self._create_drift_issue(merchant_id, detail)
                errors[merchant_id] = detail
                continue
            except Unavailable as exc:
                errors[merchant_id] = self._scrub(str(exc))
                continue

            for order in orders:
                await self.store.async_record_order(order)
                all_orders.append(order)
                imported_orders += 1

        bootstrap_res: BootstrapResult | None = None
        if bootstrap_mappings and all_orders:
            await self._async_refresh_grocy_catalog()
            matcher_products = [
                _to_matcher_grocy_product(p, self._grocy_barcodes.get(p.id, ()))
                for p in self._grocy_products
            ]
            from .core.planner import _StoreSkuMapAdapter

            sku_store = _StoreSkuMapAdapter(self.store)
            bootstrap_res = await bootstrap_from_orders(
                all_orders,
                matcher_products,
                sku_map_store=sku_store,
                dialog=self.dialog,
                config=self.planner.config.matcher_config,
                now=self._now_wall(),
            )

        self.async_set_updated_data(self._build_coordinator_data())
        return {
            "imported_orders": imported_orders,
            "auto_mapped": len(bootstrap_res.auto_mapped) if bootstrap_res else 0,
            "confirmed_by_owner": len(bootstrap_res.owner_confirmed) if bootstrap_res else 0,
            "pending_confirmations": (
                len(bootstrap_res.pending_confirmations) if bootstrap_res else 0
            ),
            "unresolved_lines": len(bootstrap_res.unmatched_lines) if bootstrap_res else 0,
            "errors": errors,
        }

    async def async_resolve_mapping(
        self,
        *,
        grocy_product_id: int,
        merchant_id: str,
        sku: str | None = None,
        sku_id: int | None = None,
        active: bool = True,
        level: MatchLevel = "exact_sku",
    ) -> dict[str, Any]:
        """Confirm or deactivate a Grocy-product <-> merchant-SKU mapping in SQLite."""
        await self.async_initialize()
        if (sku is None or not sku.strip()) and sku_id is None:
            raise ValueError("Either sku or sku_id must be provided to resolve_mapping")

        def _persist() -> tuple[int, int, str]:
            resolved_sku_id: int
            resolved_sku_code: str
            if sku_id is not None:
                sku_rec = self.store.get_sku(sku_id)
                if sku_rec is None:
                    raise ValueError(f"Unknown sku_id: {sku_id}")
                if sku_rec.merchant_id != merchant_id:
                    raise ValueError(
                        f"sku_id {sku_id} belongs to {sku_rec.merchant_id!r}, not {merchant_id!r}"
                    )
                resolved_sku_id = sku_rec.id
                resolved_sku_code = sku_rec.sku
            else:
                assert sku is not None
                resolved_sku_code = sku.strip()
                sku_rec = self.store.get_sku_by_merchant_sku(merchant_id, resolved_sku_code)
                resolved_sku_id = (
                    sku_rec.id
                    if sku_rec is not None
                    else self.store.upsert_sku(
                        merchant_id,
                        resolved_sku_code,
                        resolved_sku_code,
                        seen_at=self._now_wall(),
                    )
                )
            map_id = self.store.upsert_sku_map(
                grocy_product_id,
                merchant_id,
                resolved_sku_id,
                level=level,
                confirmed_by="owner",
                confirmed_at=self._now_wall(),
                active=active,
            )
            return map_id, resolved_sku_id, resolved_sku_code

        map_id, resolved_sku_id, resolved_sku_code = await self.hass.async_add_executor_job(
            _persist
        )
        await self.store.async_record_audit(
            "owner",
            "resolve_mapping",
            (
                f"grocy_product_id={grocy_product_id} merchant={merchant_id} "
                f"sku={resolved_sku_code} sku_id={resolved_sku_id} active={active}"
            ),
        )
        return {
            "map_id": map_id,
            "grocy_product_id": grocy_product_id,
            "merchant_id": merchant_id,
            "sku": resolved_sku_code,
            "sku_id": resolved_sku_id,
            "active": active,
            "level": level,
        }

    async def async_set_cart_policy(
        self,
        *,
        merchant_id: str,
        policy: CartPolicy,
        confirmed_replace: bool = False,
        quote_id: str | None = None,
    ) -> dict[str, Any]:
        """Record an explicit INV-2 cart policy choice for a merchant."""
        await self.async_initialize()
        adapter = self.adapters.get(merchant_id)
        if adapter is None:
            raise ValueError(f"Merchant {merchant_id!r} is not enabled")

        snapshot: CartSnapshot | None = None
        removed_items: tuple[CartItem, ...] = ()
        confirmed_by_owner = policy != "replace"
        if policy == "replace":
            snapshot = await adapter.snapshot_cart()
            await self.store.async_save_cart_snapshot(snapshot)
            if not snapshot.is_empty:
                if not confirmed_replace:
                    raise ValueError(
                        "confirmed_replace=True is required when replacing a non-empty cart"
                    )
                removed_items = snapshot.items
                confirmed_by_owner = True

        choice = CartPolicyChoice(
            merchant_id=merchant_id,
            policy=policy,
            decided_at=self._now_wall(),
            timed_out=False,
            snapshot=snapshot,
            removed_items_confirmed=removed_items,
            confirmed_by_owner=confirmed_by_owner,
        )
        if quote_id:
            self._quote_policies.setdefault(quote_id, {})[merchant_id] = choice
            meta = await self.store.async_get_quote_metadata(quote_id)
            if meta is not None:
                updated_pols = dict(meta.cart_policies)
                updated_pols[merchant_id] = choice
                await self.store.async_save_quote_metadata(
                    quote_id,
                    availabilities=meta.availabilities,
                    shipping_quotes=meta.shipping_quotes,
                    cart_policies=updated_pols,
                    approval=meta.approval,
                    updated_at=self._now_wall(),
                )
        else:
            self._preselected_policies[merchant_id] = choice
        await self.store.async_record_audit(
            "owner",
            "set_cart_policy",
            f"merchant={merchant_id} policy={policy} quote_id={quote_id or ''}",
        )
        return choice.to_dict()


# Ensure BOGOTA_TZ stays referenced for callers inspecting timezone constants.
__all__ = [
    "BOGOTA_TZ",
    "GroceryHubCoordinator",
    "GroceryHubCoordinatorData",
    "MerchantStatusSnapshot",
    "build_address_from_config",
]
