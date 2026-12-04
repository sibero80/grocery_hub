"""Config flow and options flow for the Grocery Hub integration (§14)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.config_entries import (  # type: ignore[import-not-found]
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback  # type: ignore[import-not-found]
from homeassistant.helpers import selector  # type: ignore[import-not-found]

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from .core.whatsapp_groups import WhatsAppGroup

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
    CONF_WHATSAPP_GROUP_NAME,
    CONF_WHATSAPP_INGEST_ENABLED,
    CONF_WHATSAPP_OWNER_NUMBERS,
    CONF_WHATSAPP_TARGET,
    DAILY_CAP_KEYS,
    DEFAULT_CITY,
    DEFAULT_COUNTRY,
    DEFAULT_DAILY_CAP,
    DEFAULT_DANE_CODE,
    DEFAULT_ENABLED_MERCHANTS,
    DEFAULT_FALLBACK_CHANNEL,
    DEFAULT_GROCY_URL,
    DEFAULT_GROCY_VERIFY_SSL,
    DEFAULT_LLM_ENABLED,
    DEFAULT_LLM_ENDPOINT,
    DEFAULT_LLM_MODEL,
    DEFAULT_LLM_STRICT_PLAN_AUDIT,
    DEFAULT_LLM_TIMEOUT_S,
    DEFAULT_MATCHER_ASK_OWNER,
    DEFAULT_MATCHER_AUTO_ACCEPT,
    DEFAULT_MATCHER_BOOTSTRAP_THRESHOLD,
    DEFAULT_MAX_MERCHANTS,
    DEFAULT_POSTAL_CODE,
    DEFAULT_RATE_LIMIT_INTERVAL_S,
    DEFAULT_SECRETS_DIR,
    DEFAULT_STATE,
    DEFAULT_WHATSAPP_APPROVAL_MODE,
    DEFAULT_WHATSAPP_BUTTONS_AS_POLLS,
    DEFAULT_WHATSAPP_INGEST_ENABLED,
    DOMAIN,
    FALLBACK_CHANNELS,
    MERCHANT_DISPLAY_NAMES,
    RATE_LIMIT_INTERVAL_KEYS,
    SUPPORTED_MERCHANTS,
    WHATSAPP_APPROVAL_MODES,
)
from .core.errors import AuthError, GroceryHubError
from .core.grocy_client import GrocyClient, GrocyTransport
from .core.secrets import RedactedSecret
from .core.whatsapp_groups import extract_phone_digits
from .whatsapp_bridge import async_discover_whatsapp_groups


def default_config_values() -> dict[str, Any]:
    """Return canonical default configuration values for Grocery Hub."""
    defaults: dict[str, Any] = {
        CONF_ENABLED_MERCHANTS: list(DEFAULT_ENABLED_MERCHANTS),
        CONF_SECRETS_DIR: DEFAULT_SECRETS_DIR,
        CONF_GROCY_URL: DEFAULT_GROCY_URL,
        CONF_GROCY_API_KEY: "",
        CONF_GROCY_VERIFY_SSL: DEFAULT_GROCY_VERIFY_SSL,
        CONF_WHATSAPP_TARGET: "",
        CONF_WHATSAPP_ACCOUNT: "",
        CONF_WHATSAPP_GROUP_NAME: "",
        CONF_WHATSAPP_OWNER_NUMBERS: "",
        CONF_WHATSAPP_INGEST_ENABLED: DEFAULT_WHATSAPP_INGEST_ENABLED,
        CONF_WHATSAPP_APPROVAL_MODE: DEFAULT_WHATSAPP_APPROVAL_MODE,
        CONF_WHATSAPP_BUTTONS_AS_POLLS: DEFAULT_WHATSAPP_BUTTONS_AS_POLLS,
        CONF_FALLBACK_CHANNEL: DEFAULT_FALLBACK_CHANNEL,
        CONF_MOBILE_NOTIFY_SERVICE: "",
        CONF_POSTAL_CODE: DEFAULT_POSTAL_CODE,
        CONF_DANE_CODE: DEFAULT_DANE_CODE,
        CONF_CITY: DEFAULT_CITY,
        CONF_STATE: DEFAULT_STATE,
        CONF_COUNTRY: DEFAULT_COUNTRY,
        CONF_NEIGHBORHOOD: "",
        CONF_STREET: "",
        CONF_MAX_MERCHANTS: DEFAULT_MAX_MERCHANTS,
        CONF_MATCHER_AUTO_ACCEPT: DEFAULT_MATCHER_AUTO_ACCEPT,
        CONF_MATCHER_ASK_OWNER: DEFAULT_MATCHER_ASK_OWNER,
        CONF_MATCHER_BOOTSTRAP_THRESHOLD: DEFAULT_MATCHER_BOOTSTRAP_THRESHOLD,
        CONF_LLM_ENABLED: DEFAULT_LLM_ENABLED,
        CONF_LLM_ENDPOINT: DEFAULT_LLM_ENDPOINT,
        CONF_LLM_MODEL: DEFAULT_LLM_MODEL,
        CONF_LLM_TIMEOUT_S: DEFAULT_LLM_TIMEOUT_S,
        CONF_LLM_STRICT_PLAN_AUDIT: DEFAULT_LLM_STRICT_PLAN_AUDIT,
    }
    for merchant_id in SUPPORTED_MERCHANTS:
        defaults[RATE_LIMIT_INTERVAL_KEYS[merchant_id]] = DEFAULT_RATE_LIMIT_INTERVAL_S
        defaults[DAILY_CAP_KEYS[merchant_id]] = DEFAULT_DAILY_CAP
    return defaults


def get_merged_entry_config(
    data: Mapping[str, Any],
    options: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge defaults, ConfigEntry.data, and ConfigEntry.options."""
    merged = default_config_values()
    for key, val in data.items():
        if val is not None:
            merged[key] = val
    if options:
        for key, val in options.items():
            if val is not None:
                merged[key] = val
            elif key in (CONF_LATITUDE, CONF_LONGITUDE):
                merged.pop(key, None)
    return merged


def _merchant_selector() -> Any:  # noqa: ANN401
    options = [
        selector.SelectOptionDict(
            value=merchant_id,
            label=MERCHANT_DISPLAY_NAMES.get(merchant_id, merchant_id),
        )
        for merchant_id in SUPPORTED_MERCHANTS
    ]
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=options,
            multiple=True,
            mode=selector.SelectSelectorMode.LIST,
        )
    )


def _fallback_channel_selector() -> Any:  # noqa: ANN401
    options = [
        selector.SelectOptionDict(value=ch, label=ch)
        for ch in FALLBACK_CHANNELS
    ]
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=options,
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    )


def _approval_mode_selector() -> Any:  # noqa: ANN401
    options = [
        selector.SelectOptionDict(value=mode, label=mode)
        for mode in WHATSAPP_APPROVAL_MODES
    ]
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=options,
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    )


def _whatsapp_target_selector(
    groups: Sequence[WhatsAppGroup],
    *,
    account_number: str = "",
    current_target: str = "",
) -> Any:  # noqa: ANN401
    options: list[Any] = [
        selector.SelectOptionDict(value="", label="(Disabled / Configure later)"),
    ]
    seen_values: set[str] = {""}
    for grp in groups:
        count_part = (
            f", {grp.participants_count} miembros" if grp.participants_count is not None else ""
        )
        options.append(
            selector.SelectOptionDict(
                value=grp.jid,
                label=f"{grp.name} (Grupo{count_part})",
            )
        )
        seen_values.add(grp.jid)

    acct_digits = extract_phone_digits(account_number)
    if acct_digits.isdigit() and acct_digits not in seen_values:
        options.append(
            selector.SelectOptionDict(
                value=acct_digits,
                label=f"Chat directo ({account_number.strip()})",
            )
        )
        seen_values.add(acct_digits)

    clean_current = current_target.strip()
    if clean_current and clean_current not in seen_values:
        options.append(
            selector.SelectOptionDict(value=clean_current, label=clean_current)
        )

    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=options,
            mode=selector.SelectSelectorMode.DROPDOWN,
            custom_value=True,
        )
    )


def _resolve_group_name(target: str, groups: Sequence[WhatsAppGroup]) -> str:
    clean = target.strip()
    if not clean:
        return ""
    for grp in groups:
        if grp.jid.casefold() == clean.casefold():
            return grp.name
    return ""


def _whatsapp_channel_schema_dict(
    defaults: Mapping[str, Any],
    groups: Sequence[WhatsAppGroup],
) -> dict[Any, Any]:
    current_target = str(defaults.get(CONF_WHATSAPP_TARGET, ""))
    account_number = str(defaults.get(CONF_WHATSAPP_ACCOUNT, ""))
    default_target = current_target or (groups[0].jid if len(groups) == 1 else "")
    return {
        vol.Optional(CONF_WHATSAPP_TARGET, default=default_target): _whatsapp_target_selector(
            groups,
            account_number=account_number,
            current_target=current_target,
        ),
        vol.Optional(
            CONF_WHATSAPP_OWNER_NUMBERS,
            default=str(defaults.get(CONF_WHATSAPP_OWNER_NUMBERS, "")),
        ): str,
        vol.Optional(
            CONF_WHATSAPP_INGEST_ENABLED,
            default=bool(
                defaults.get(CONF_WHATSAPP_INGEST_ENABLED, DEFAULT_WHATSAPP_INGEST_ENABLED)
            ),
        ): bool,
        vol.Required(
            CONF_WHATSAPP_APPROVAL_MODE,
            default=str(
                defaults.get(CONF_WHATSAPP_APPROVAL_MODE, DEFAULT_WHATSAPP_APPROVAL_MODE)
            ),
        ): _approval_mode_selector(),
    }


def _user_schema_dict(
    defaults: Mapping[str, Any],
    *,
    require_api_key: bool,
    discovered_groups: Sequence[WhatsAppGroup] = (),
) -> dict[Any, Any]:
    api_key_marker: Any = (
        vol.Required(CONF_GROCY_API_KEY, default=str(defaults.get(CONF_GROCY_API_KEY, "")))
        if require_api_key
        else vol.Optional(CONF_GROCY_API_KEY, default="")
    )
    current_target = str(defaults.get(CONF_WHATSAPP_TARGET, ""))
    account_number = str(defaults.get(CONF_WHATSAPP_ACCOUNT, ""))
    target_validator: Any = (
        _whatsapp_target_selector(
            discovered_groups,
            account_number=account_number,
            current_target=current_target,
        )
        if discovered_groups
        else str
    )
    return {
        vol.Required(
            CONF_ENABLED_MERCHANTS,
            default=list(defaults.get(CONF_ENABLED_MERCHANTS, DEFAULT_ENABLED_MERCHANTS)),
        ): _merchant_selector(),
        vol.Optional(
            CONF_SECRETS_DIR,
            default=str(defaults.get(CONF_SECRETS_DIR, DEFAULT_SECRETS_DIR)),
        ): str,
        vol.Required(
            CONF_GROCY_URL,
            default=str(defaults.get(CONF_GROCY_URL, DEFAULT_GROCY_URL)),
        ): str,
        api_key_marker: selector.TextSelector(
            selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
        ),
        vol.Optional(
            CONF_GROCY_VERIFY_SSL,
            default=bool(defaults.get(CONF_GROCY_VERIFY_SSL, DEFAULT_GROCY_VERIFY_SSL)),
        ): bool,
        vol.Optional(
            CONF_WHATSAPP_TARGET,
            default=current_target,
        ): target_validator,
        vol.Optional(
            CONF_WHATSAPP_ACCOUNT,
            default=account_number,
        ): str,
        vol.Optional(
            CONF_WHATSAPP_OWNER_NUMBERS,
            default=str(defaults.get(CONF_WHATSAPP_OWNER_NUMBERS, "")),
        ): str,
        vol.Optional(
            CONF_WHATSAPP_INGEST_ENABLED,
            default=bool(
                defaults.get(CONF_WHATSAPP_INGEST_ENABLED, DEFAULT_WHATSAPP_INGEST_ENABLED)
            ),
        ): bool,
        vol.Required(
            CONF_WHATSAPP_APPROVAL_MODE,
            default=str(
                defaults.get(CONF_WHATSAPP_APPROVAL_MODE, DEFAULT_WHATSAPP_APPROVAL_MODE)
            ),
        ): _approval_mode_selector(),
        vol.Optional(
            CONF_WHATSAPP_BUTTONS_AS_POLLS,
            default=bool(
                defaults.get(CONF_WHATSAPP_BUTTONS_AS_POLLS, DEFAULT_WHATSAPP_BUTTONS_AS_POLLS)
            ),
        ): bool,
        vol.Required(
            CONF_FALLBACK_CHANNEL,
            default=str(defaults.get(CONF_FALLBACK_CHANNEL, DEFAULT_FALLBACK_CHANNEL)),
        ): _fallback_channel_selector(),
        vol.Optional(
            CONF_MOBILE_NOTIFY_SERVICE,
            default=str(defaults.get(CONF_MOBILE_NOTIFY_SERVICE, "")),
        ): str,
    }


def _address_schema_dict(defaults: Mapping[str, Any]) -> dict[Any, Any]:
    fields: dict[Any, Any] = {
        vol.Required(
            CONF_POSTAL_CODE,
            default=str(defaults.get(CONF_POSTAL_CODE, DEFAULT_POSTAL_CODE)),
        ): str,
        vol.Optional(
            CONF_DANE_CODE,
            default=str(defaults.get(CONF_DANE_CODE, DEFAULT_DANE_CODE)),
        ): str,
        vol.Optional(
            CONF_CITY,
            default=str(defaults.get(CONF_CITY, DEFAULT_CITY)),
        ): str,
        vol.Optional(
            CONF_STATE,
            default=str(defaults.get(CONF_STATE, DEFAULT_STATE)),
        ): str,
        vol.Optional(
            CONF_COUNTRY,
            default=str(defaults.get(CONF_COUNTRY, DEFAULT_COUNTRY)),
        ): str,
        vol.Optional(
            CONF_NEIGHBORHOOD,
            default=str(defaults.get(CONF_NEIGHBORHOOD, "")),
        ): str,
        vol.Optional(
            CONF_STREET,
            default=str(defaults.get(CONF_STREET, "")),
        ): str,
    }
    lat_val = defaults.get(CONF_LATITUDE)
    lon_val = defaults.get(CONF_LONGITUDE)
    if lat_val is not None:
        fields[vol.Optional(CONF_LATITUDE, default=float(lat_val))] = vol.Coerce(float)
    else:
        fields[vol.Optional(CONF_LATITUDE)] = vol.Coerce(float)
    if lon_val is not None:
        fields[vol.Optional(CONF_LONGITUDE, default=float(lon_val))] = vol.Coerce(float)
    else:
        fields[vol.Optional(CONF_LONGITUDE)] = vol.Coerce(float)
    return fields


def _settings_schema_dict(defaults: Mapping[str, Any]) -> dict[Any, Any]:
    fields: dict[Any, Any] = {
        vol.Required(
            CONF_MAX_MERCHANTS,
            default=int(defaults.get(CONF_MAX_MERCHANTS, DEFAULT_MAX_MERCHANTS)),
        ): vol.All(vol.Coerce(int), vol.Range(min=1, max=8)),
        vol.Required(
            CONF_MATCHER_AUTO_ACCEPT,
            default=float(defaults.get(CONF_MATCHER_AUTO_ACCEPT, DEFAULT_MATCHER_AUTO_ACCEPT)),
        ): vol.All(vol.Coerce(float), vol.Range(min=0.5, max=1.0)),
        vol.Required(
            CONF_MATCHER_ASK_OWNER,
            default=float(defaults.get(CONF_MATCHER_ASK_OWNER, DEFAULT_MATCHER_ASK_OWNER)),
        ): vol.All(vol.Coerce(float), vol.Range(min=0.1, max=0.99)),
        vol.Required(
            CONF_MATCHER_BOOTSTRAP_THRESHOLD,
            default=float(
                defaults.get(
                    CONF_MATCHER_BOOTSTRAP_THRESHOLD,
                    DEFAULT_MATCHER_BOOTSTRAP_THRESHOLD,
                )
            ),
        ): vol.All(vol.Coerce(float), vol.Range(min=0.5, max=1.0)),
    }
    for merchant_id in SUPPORTED_MERCHANTS:
        interval_key = RATE_LIMIT_INTERVAL_KEYS[merchant_id]
        cap_key = DAILY_CAP_KEYS[merchant_id]
        fields[
            vol.Required(
                interval_key,
                default=float(defaults.get(interval_key, DEFAULT_RATE_LIMIT_INTERVAL_S)),
            )
        ] = vol.All(vol.Coerce(float), vol.Range(min=0.5, max=300.0))
        fields[
            vol.Required(
                cap_key,
                default=int(defaults.get(cap_key, DEFAULT_DAILY_CAP)),
            )
        ] = vol.All(vol.Coerce(int), vol.Range(min=1, max=50000))
    fields[
        vol.Optional(
            CONF_LLM_ENABLED,
            default=bool(defaults.get(CONF_LLM_ENABLED, DEFAULT_LLM_ENABLED)),
        )
    ] = bool
    fields[
        vol.Optional(
            CONF_LLM_ENDPOINT,
            default=str(defaults.get(CONF_LLM_ENDPOINT, DEFAULT_LLM_ENDPOINT)),
        )
    ] = str
    fields[
        vol.Optional(
            CONF_LLM_MODEL,
            default=str(defaults.get(CONF_LLM_MODEL, DEFAULT_LLM_MODEL)),
        )
    ] = str
    fields[
        vol.Optional(
            CONF_LLM_TIMEOUT_S,
            default=float(defaults.get(CONF_LLM_TIMEOUT_S, DEFAULT_LLM_TIMEOUT_S)),
        )
    ] = vol.All(vol.Coerce(float), vol.Range(min=2.0, max=120.0))
    fields[
        vol.Optional(
            CONF_LLM_STRICT_PLAN_AUDIT,
            default=bool(
                defaults.get(CONF_LLM_STRICT_PLAN_AUDIT, DEFAULT_LLM_STRICT_PLAN_AUDIT)
            ),
        )
    ] = bool
    return fields


async def async_validate_grocy_connection(
    url: str,
    api_key: str,
    *,
    verify_ssl: bool = True,
    transport: GrocyTransport | None = None,
) -> str | None:
    """Probe Grocy with the entered URL/key and return a config error key if it fails."""
    if not api_key.strip():
        return "invalid_auth"
    client = GrocyClient(
        base_url=url,
        api_key=RedactedSecret(api_key.strip()),
        verify_ssl=verify_ssl,
        timeout_s=10.0,
        max_retries=0,
        transport=transport,
    )
    try:
        # Cheapest authenticated endpoint: proves URL, key, and JSON shape at once.
        await client.get_quantity_units(use_cache=False)
    except AuthError:
        return "invalid_auth"
    except (GroceryHubError, TimeoutError, OSError):
        return "cannot_connect"
    finally:
        await client.close()
    return None


def validate_user_input(user_input: Mapping[str, Any]) -> dict[str, str]:
    """Validate Grocy, merchant selection, and notification fields."""
    errors: dict[str, str] = {}
    merchants = [m for m in user_input.get(CONF_ENABLED_MERCHANTS, ()) if m in SUPPORTED_MERCHANTS]
    if not merchants:
        errors[CONF_ENABLED_MERCHANTS] = "no_merchants"

    grocy_url = str(user_input.get(CONF_GROCY_URL, "")).strip()
    if not grocy_url.startswith(("http://", "https://")):
        errors[CONF_GROCY_URL] = "invalid_grocy_url"

    mobile_service = str(user_input.get(CONF_MOBILE_NOTIFY_SERVICE, "")).strip()
    if mobile_service and "." not in mobile_service:
        errors[CONF_MOBILE_NOTIFY_SERVICE] = "invalid_mobile_service"

    return errors


def validate_address_input(user_input: Mapping[str, Any]) -> dict[str, str]:
    """Validate delivery address fields including postal code and coordinates."""
    errors: dict[str, str] = {}
    if not str(user_input.get(CONF_POSTAL_CODE, "")).strip():
        errors[CONF_POSTAL_CODE] = "invalid_postal_code"

    lat = user_input.get(CONF_LATITUDE)
    lon = user_input.get(CONF_LONGITUDE)
    if (lat is None) != (lon is None):
        errors["base"] = "incomplete_coordinates"
    elif lat is not None and lon is not None:
        if not -90.0 <= float(lat) <= 90.0:
            errors[CONF_LATITUDE] = "invalid_coordinates"
        if not -180.0 <= float(lon) <= 180.0:
            errors[CONF_LONGITUDE] = "invalid_coordinates"

    return errors


def validate_settings_input(user_input: Mapping[str, Any]) -> dict[str, str]:
    """Validate matcher thresholds, max_merchants, and per-merchant rate limits."""
    errors: dict[str, str] = {}
    auto_accept = float(user_input.get(CONF_MATCHER_AUTO_ACCEPT, DEFAULT_MATCHER_AUTO_ACCEPT))
    ask_owner = float(user_input.get(CONF_MATCHER_ASK_OWNER, DEFAULT_MATCHER_ASK_OWNER))
    if ask_owner >= auto_accept:
        errors[CONF_MATCHER_ASK_OWNER] = "invalid_thresholds"

    for merchant_id in SUPPORTED_MERCHANTS:
        interval = float(
            user_input.get(
                RATE_LIMIT_INTERVAL_KEYS[merchant_id],
                DEFAULT_RATE_LIMIT_INTERVAL_S,
            )
        )
        cap = int(user_input.get(DAILY_CAP_KEYS[merchant_id], DEFAULT_DAILY_CAP))
        if interval < 0.5 or cap < 1:
            errors["base"] = "invalid_rate_limit"
            break

    llm_enabled = bool(user_input.get(CONF_LLM_ENABLED, DEFAULT_LLM_ENABLED))
    llm_endpoint = str(user_input.get(CONF_LLM_ENDPOINT, "")).strip()
    if (llm_enabled and not llm_endpoint) or (
        llm_endpoint and not llm_endpoint.startswith(("http://", "https://"))
    ):
        errors[CONF_LLM_ENDPOINT] = "invalid_llm_endpoint"

    return errors


class GroceryHubConfigFlow(ConfigFlow, domain=DOMAIN):  # type: ignore[call-arg, misc]
    """Multi-step config flow for Grocery Hub."""

    VERSION = 1
    MINOR_VERSION = 1

    def __init__(self) -> None:
        """Initialize accumulated config flow state."""
        super().__init__()
        self._data: dict[str, Any] = default_config_values()
        self._discovered_groups: list[WhatsAppGroup] = []

    async def async_step_user(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Step 1: Merchants, secrets directory, Grocy, and owner notification settings."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = validate_user_input(user_input)
            if not errors and getattr(self, "hass", None) is not None:
                # Only HA can reach the network here; bare unit-test flows skip the probe.
                grocy_error = await async_validate_grocy_connection(
                    str(user_input.get(CONF_GROCY_URL, "")).strip(),
                    str(user_input.get(CONF_GROCY_API_KEY, "")),
                    verify_ssl=bool(user_input.get(CONF_GROCY_VERIFY_SSL, True)),
                )
                if grocy_error is not None:
                    err_field = (
                        CONF_GROCY_URL if grocy_error == "cannot_connect" else CONF_GROCY_API_KEY
                    )
                    errors[err_field] = grocy_error
            if not errors:
                self._data.update(user_input)
                account = str(user_input.get(CONF_WHATSAPP_ACCOUNT, "")).strip()
                target = str(user_input.get(CONF_WHATSAPP_TARGET, "")).strip()
                if account and not target and getattr(self, "hass", None) is not None:
                    self._discovered_groups = await async_discover_whatsapp_groups(
                        self.hass,
                        account_number=account,
                    )
                    if self._discovered_groups:
                        return await self.async_step_whatsapp_channel()
                if target:
                    self._data[CONF_WHATSAPP_GROUP_NAME] = _resolve_group_name(
                        target,
                        self._discovered_groups,
                    )
                else:
                    self._data[CONF_WHATSAPP_GROUP_NAME] = ""
                return await self.async_step_address()

        defaults = {**self._data, **(user_input or {})}
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                _user_schema_dict(
                    defaults,
                    require_api_key=True,
                    discovered_groups=self._discovered_groups,
                )
            ),
            errors=errors,
        )

    async def async_step_whatsapp_channel(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Optional step: select a discovered WhatsApp group or DM channel."""
        if user_input is not None:
            self._data.update(user_input)
            target = str(user_input.get(CONF_WHATSAPP_TARGET, "")).strip()
            self._data[CONF_WHATSAPP_GROUP_NAME] = _resolve_group_name(
                target,
                self._discovered_groups,
            )
            return await self.async_step_address()

        return self.async_show_form(
            step_id="whatsapp_channel",
            data_schema=vol.Schema(
                _whatsapp_channel_schema_dict(self._data, self._discovered_groups)
            ),
            errors={},
        )

    async def async_step_address(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Step 2: Delivery address (postal code, DANE, city, neighborhood, coordinates)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = validate_address_input(user_input)
            if not errors:
                self._data.update(user_input)
                return await self.async_step_settings()

        defaults = {**self._data, **(user_input or {})}
        return self.async_show_form(
            step_id="address",
            data_schema=vol.Schema(_address_schema_dict(defaults)),
            errors=errors,
        )

    async def async_step_settings(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Step 3: Matcher thresholds, max_merchants, and per-merchant rate limits."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = validate_settings_input(user_input)
            if not errors:
                self._data.update(user_input)
                await self.async_set_unique_id(DOMAIN)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title="Grocery Hub", data=dict(self._data))

        defaults = {**self._data, **(user_input or {})}
        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema(_settings_schema_dict(defaults)),
            errors=errors,
        )

    @staticmethod
    @callback  # type: ignore[untyped-decorator]
    def async_get_options_flow(
        config_entry: Any,  # noqa: ANN401, ARG004
    ) -> GroceryHubOptionsFlow:
        """Return the HA 2026.11 OptionsFlow without setting self.config_entry."""
        return GroceryHubOptionsFlow()


class GroceryHubOptionsFlow(OptionsFlow):  # type: ignore[misc]
    """Options flow allowing live tuning of Grocery Hub configuration."""

    def __init__(self) -> None:
        """Initialize ephemeral state for multi-step WhatsApp group discovery."""
        super().__init__()
        self._pending_options: dict[str, Any] = {}
        self._discovered_groups: list[WhatsAppGroup] = []

    async def async_step_init(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Edit merchants, secrets, address, Grocy, rate limits, thresholds, and dialog."""
        current = get_merged_entry_config(
            self.config_entry.data,
            self.config_entry.options,
        )
        errors: dict[str, str] = {}

        if user_input is not None:
            errors.update(validate_user_input(user_input))
            errors.update(validate_address_input(user_input))
            errors.update(validate_settings_input(user_input))
            effective_api_key = str(user_input.get(CONF_GROCY_API_KEY, "")).strip() or str(
                current.get(CONF_GROCY_API_KEY, "")
            )
            if not errors and getattr(self, "hass", None) is not None:
                grocy_error = await async_validate_grocy_connection(
                    str(user_input.get(CONF_GROCY_URL, "")).strip(),
                    effective_api_key,
                    verify_ssl=bool(user_input.get(CONF_GROCY_VERIFY_SSL, True)),
                )
                if grocy_error is not None:
                    err_field = (
                        CONF_GROCY_URL if grocy_error == "cannot_connect" else CONF_GROCY_API_KEY
                    )
                    errors[err_field] = grocy_error
            if not errors:
                # Preserve existing Grocy API key if omitted/blank on options submit.
                merged_options = dict(user_input)
                if not str(merged_options.get(CONF_GROCY_API_KEY, "")).strip():
                    merged_options[CONF_GROCY_API_KEY] = str(
                        current.get(CONF_GROCY_API_KEY, "")
                    )
                if CONF_LATITUDE not in merged_options:
                    merged_options[CONF_LATITUDE] = None
                if CONF_LONGITUDE not in merged_options:
                    merged_options[CONF_LONGITUDE] = None

                account = str(merged_options.get(CONF_WHATSAPP_ACCOUNT, "")).strip()
                target = str(merged_options.get(CONF_WHATSAPP_TARGET, "")).strip()
                if account and not target and getattr(self, "hass", None) is not None:
                    self._discovered_groups = await async_discover_whatsapp_groups(
                        self.hass,
                        account_number=account,
                    )
                    if self._discovered_groups:
                        self._pending_options = merged_options
                        return await self.async_step_whatsapp_channel()

                merged_options[CONF_WHATSAPP_GROUP_NAME] = (
                    _resolve_group_name(target, self._discovered_groups)
                    or (
                        str(current.get(CONF_WHATSAPP_GROUP_NAME, ""))
                        if target == str(current.get(CONF_WHATSAPP_TARGET, "")).strip()
                        else ""
                    )
                )
                return self.async_create_entry(title="", data=merged_options)
            current = {**current, **user_input}

        if not self._discovered_groups and getattr(self, "hass", None) is not None:
            account_filter = str(current.get(CONF_WHATSAPP_ACCOUNT, "")).strip() or None
            self._discovered_groups = await async_discover_whatsapp_groups(
                self.hass,
                account_number=account_filter,
            )

        schema_dict: dict[Any, Any] = {}
        schema_dict.update(
            _user_schema_dict(
                current,
                require_api_key=False,
                discovered_groups=self._discovered_groups,
            )
        )
        schema_dict.update(_address_schema_dict(current))
        schema_dict.update(_settings_schema_dict(current))

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(schema_dict),
            errors=errors,
        )

    async def async_step_whatsapp_channel(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Select a discovered WhatsApp group or DM channel for the configured account."""
        if user_input is not None:
            self._pending_options.update(user_input)
            target = str(user_input.get(CONF_WHATSAPP_TARGET, "")).strip()
            self._pending_options[CONF_WHATSAPP_GROUP_NAME] = _resolve_group_name(
                target,
                self._discovered_groups,
            )
            return self.async_create_entry(title="", data=self._pending_options)

        return self.async_show_form(
            step_id="whatsapp_channel",
            data_schema=vol.Schema(
                _whatsapp_channel_schema_dict(self._pending_options, self._discovered_groups)
            ),
            errors={},
        )
