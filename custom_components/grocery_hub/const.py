"""Constants and typed config-entry helpers for the Grocery Hub HA integration."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Final

from homeassistant.const import Platform  # type: ignore[import-not-found]

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry  # type: ignore[import-not-found]

    from .coordinator import GroceryHubCoordinator

    type GroceryHubConfigEntry = ConfigEntry[GroceryHubCoordinator]
else:
    type GroceryHubConfigEntry = object

DOMAIN: Final[str] = "grocery_hub"
PLATFORMS: Final[tuple[Platform, ...]] = (Platform.SENSOR,)

SUPPORTED_MERCHANTS: Final[tuple[str, ...]] = ("exito", "d1", "euro", "vaquita")
MERCHANT_DISPLAY_NAMES: Final[dict[str, str]] = {
    "exito": "Éxito",
    "d1": "Tiendas D1",
    "euro": "Euro Supermercados",
    "vaquita": "La Vaquita",
}

# Config / options keys
CONF_ENABLED_MERCHANTS: Final[str] = "enabled_merchants"
CONF_SECRETS_DIR: Final[str] = "secrets_dir"

# Delivery address fields (§14, §16)
CONF_POSTAL_CODE: Final[str] = "postal_code"
CONF_DANE_CODE: Final[str] = "dane_code"
CONF_CITY: Final[str] = "city"
CONF_STATE: Final[str] = "state"
CONF_COUNTRY: Final[str] = "country"
CONF_NEIGHBORHOOD: Final[str] = "neighborhood"
CONF_STREET: Final[str] = "street"
CONF_LATITUDE: Final[str] = "latitude"
CONF_LONGITUDE: Final[str] = "longitude"

# Grocy fields (§11)
CONF_GROCY_URL: Final[str] = "grocy_url"
CONF_GROCY_API_KEY: Final[str] = "grocy_api_key"
CONF_GROCY_VERIFY_SSL: Final[str] = "grocy_verify_ssl"

# Per-merchant rate limit interval & daily cap (§10)
CONF_RATE_LIMIT_INTERVAL_EXITO: Final[str] = "rate_limit_interval_exito"
CONF_RATE_LIMIT_INTERVAL_D1: Final[str] = "rate_limit_interval_d1"
CONF_RATE_LIMIT_INTERVAL_EURO: Final[str] = "rate_limit_interval_euro"
CONF_RATE_LIMIT_INTERVAL_VAQUITA: Final[str] = "rate_limit_interval_vaquita"

CONF_DAILY_CAP_EXITO: Final[str] = "daily_cap_exito"
CONF_DAILY_CAP_D1: Final[str] = "daily_cap_d1"
CONF_DAILY_CAP_EURO: Final[str] = "daily_cap_euro"
CONF_DAILY_CAP_VAQUITA: Final[str] = "daily_cap_vaquita"

RATE_LIMIT_INTERVAL_KEYS: Final[dict[str, str]] = {
    "exito": CONF_RATE_LIMIT_INTERVAL_EXITO,
    "d1": CONF_RATE_LIMIT_INTERVAL_D1,
    "euro": CONF_RATE_LIMIT_INTERVAL_EURO,
    "vaquita": CONF_RATE_LIMIT_INTERVAL_VAQUITA,
}
DAILY_CAP_KEYS: Final[dict[str, str]] = {
    "exito": CONF_DAILY_CAP_EXITO,
    "d1": CONF_DAILY_CAP_D1,
    "euro": CONF_DAILY_CAP_EURO,
    "vaquita": CONF_DAILY_CAP_VAQUITA,
}

# Matcher & optimizer settings (§7, §9)
CONF_MATCHER_AUTO_ACCEPT: Final[str] = "matcher_auto_accept"
CONF_MATCHER_ASK_OWNER: Final[str] = "matcher_ask_owner"
CONF_MATCHER_BOOTSTRAP_THRESHOLD: Final[str] = "matcher_bootstrap_threshold"
CONF_MAX_MERCHANTS: Final[str] = "max_merchants"

# Dialog / notification settings (§12)
CONF_WHATSAPP_TARGET: Final[str] = "whatsapp_target"
CONF_WHATSAPP_ACCOUNT: Final[str] = "whatsapp_account"
CONF_WHATSAPP_GROUP_NAME: Final[str] = "whatsapp_group_name"
CONF_WHATSAPP_OWNER_NUMBERS: Final[str] = "whatsapp_owner_numbers"
CONF_WHATSAPP_INGEST_ENABLED: Final[str] = "whatsapp_ingest_enabled"
CONF_WHATSAPP_APPROVAL_MODE: Final[str] = "whatsapp_approval_mode"
CONF_WHATSAPP_BUTTONS_AS_POLLS: Final[str] = "whatsapp_buttons_as_polls"
CONF_FALLBACK_CHANNEL: Final[str] = "fallback_channel"
CONF_MOBILE_NOTIFY_SERVICE: Final[str] = "mobile_notify_service"

# Local LLM settings (ambiguous conversation / Grocy linking / strict plan audit)
CONF_LLM_ENABLED: Final[str] = "llm_enabled"
CONF_LLM_ENDPOINT: Final[str] = "llm_endpoint"
CONF_LLM_MODEL: Final[str] = "llm_model"
CONF_LLM_TIMEOUT_S: Final[str] = "llm_timeout_s"
CONF_LLM_STRICT_PLAN_AUDIT: Final[str] = "llm_strict_plan_audit"

FALLBACK_CHANNELS: Final[tuple[str, ...]] = ("ha_notify", "mobile_app")
WHATSAPP_APPROVAL_MODES: Final[tuple[str, ...]] = ("owner_only", "any_group_member")

# Defaults
DEFAULT_ENABLED_MERCHANTS: Final[list[str]] = list(SUPPORTED_MERCHANTS)
DEFAULT_SECRETS_DIR: Final[str] = ""
DEFAULT_POSTAL_CODE: Final[str] = "050021"
DEFAULT_DANE_CODE: Final[str] = "05001"
DEFAULT_CITY: Final[str] = "Medellín"
DEFAULT_STATE: Final[str] = "Antioquia"
DEFAULT_COUNTRY: Final[str] = "COL"
DEFAULT_GROCY_URL: Final[str] = "http://a0d7b954-grocy"
DEFAULT_GROCY_VERIFY_SSL: Final[bool] = True
DEFAULT_RATE_LIMIT_INTERVAL_S: Final[float] = 4.0
DEFAULT_DAILY_CAP: Final[int] = 1000
DEFAULT_MATCHER_AUTO_ACCEPT: Final[float] = 0.85
DEFAULT_MATCHER_ASK_OWNER: Final[float] = 0.60
DEFAULT_MATCHER_BOOTSTRAP_THRESHOLD: Final[float] = 0.92
DEFAULT_MAX_MERCHANTS: Final[int] = 3
DEFAULT_WHATSAPP_BUTTONS_AS_POLLS: Final[bool] = False
DEFAULT_WHATSAPP_INGEST_ENABLED: Final[bool] = True
DEFAULT_WHATSAPP_APPROVAL_MODE: Final[str] = "owner_only"
DEFAULT_FALLBACK_CHANNEL: Final[str] = "ha_notify"
DEFAULT_LLM_ENABLED: Final[bool] = False
DEFAULT_LLM_ENDPOINT: Final[str] = ""
DEFAULT_LLM_MODEL: Final[str] = "default"
DEFAULT_LLM_TIMEOUT_S: Final[float] = 20.0
DEFAULT_LLM_STRICT_PLAN_AUDIT: Final[bool] = True

DEFAULT_UPDATE_INTERVAL: Final[timedelta] = timedelta(minutes=15)

# HA Bus Events (§14)
EVENT_QUOTE_READY: Final[str] = "grocery_hub_quote_ready"
EVENT_QUESTION: Final[str] = "grocery_hub_question"
EVENT_CART_POPULATED: Final[str] = "grocery_hub_cart_populated"
EVENT_WHATSAPP_INGEST: Final[str] = "grocery_hub_whatsapp_ingest"
EVENT_ERROR: Final[str] = "grocery_hub_error"

# HA Services (§14; INV-1: NEVER register place_order before Phase 3)
SERVICE_QUOTE_LIST: Final[str] = "quote_list"
SERVICE_APPROVE_PLAN: Final[str] = "approve_plan"
SERVICE_POPULATE_CARTS: Final[str] = "populate_carts"
SERVICE_RESTORE_CART: Final[str] = "restore_cart"
SERVICE_REFRESH_PRICES: Final[str] = "refresh_prices"
SERVICE_IMPORT_ORDERS: Final[str] = "import_orders"
SERVICE_RESOLVE_MAPPING: Final[str] = "resolve_mapping"
SERVICE_SET_CART_POLICY: Final[str] = "set_cart_policy"
SERVICE_RESET_LOGIN_LOCKOUT: Final[str] = "reset_login_lockout"

ALL_SERVICES: Final[tuple[str, ...]] = (
    SERVICE_QUOTE_LIST,
    SERVICE_APPROVE_PLAN,
    SERVICE_POPULATE_CARTS,
    SERVICE_RESTORE_CART,
    SERVICE_REFRESH_PRICES,
    SERVICE_IMPORT_ORDERS,
    SERVICE_RESOLVE_MAPPING,
    SERVICE_SET_CART_POLICY,
    SERVICE_RESET_LOGIN_LOCKOUT,
)

# Repairs issue prefixes (§14)
ISSUE_AUTH_FAILED_PREFIX: Final[str] = "auth_failed_"
ISSUE_SCHEMA_DRIFT_PREFIX: Final[str] = "schema_drift_"
