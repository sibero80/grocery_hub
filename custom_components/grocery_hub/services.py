"""Home Assistant service handlers for Grocery Hub (§14, INV-1, INV-2)."""

from __future__ import annotations

from datetime import date
from functools import wraps
from typing import TYPE_CHECKING, Any, cast

import voluptuous as vol
from homeassistant.core import (  # type: ignore[import-not-found]
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import (  # type: ignore[import-not-found]
    HomeAssistantError,
    ServiceValidationError,
)

from .const import (
    ALL_SERVICES,
    DOMAIN,
    SERVICE_APPROVE_PLAN,
    SERVICE_IMPORT_ORDERS,
    SERVICE_POPULATE_CARTS,
    SERVICE_QUOTE_LIST,
    SERVICE_REFRESH_PRICES,
    SERVICE_RESET_LOGIN_LOCKOUT,
    SERVICE_RESOLVE_MAPPING,
    SERVICE_RESTORE_CART,
    SERVICE_SET_CART_POLICY,
    SUPPORTED_MERCHANTS,
)
from .core.errors import GroceryHubError, LoginLockoutError
from .core.invariants import assert_order_placement_disabled

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .coordinator import GroceryHubCoordinator
    from .core.models import CartPolicy, MatchLevel

_VALID_MATCH_LEVELS: tuple[str, ...] = (
    "exact_sku",
    "ean",
    "same_brand_variant",
    "same_brand_other_size",
    "substitute",
)
_VALID_CART_POLICIES: tuple[str, ...] = ("leave", "include", "replace")

QUOTE_LIST_SCHEMA = vol.Schema(
    {
        vol.Optional("items"): vol.Any(str, [str]),
        vol.Optional("use_grocy_shopping_list", default=True): bool,
        vol.Optional("request_approval", default=False): bool,
    }
)

APPROVE_PLAN_SCHEMA = vol.Schema(
    {
        vol.Required("quote_id"): str,
        vol.Required("basket_hash"): str,
        vol.Required("max_total"): vol.All(vol.Coerce(int), vol.Range(min=0)),
        vol.Optional("approved", default=True): bool,
    }
)

POPULATE_CARTS_SCHEMA = vol.Schema(
    {
        vol.Required("quote_id"): str,
        vol.Optional("basket_hash"): str,
        vol.Optional("max_total"): vol.All(vol.Coerce(int), vol.Range(min=0)),
        vol.Optional("approved"): bool,
    }
)

RESTORE_CART_SCHEMA = vol.Schema(
    {
        vol.Required("merchant_id"): vol.In(SUPPORTED_MERCHANTS),
        vol.Optional("snapshot_id"): str,
    }
)

REFRESH_PRICES_SCHEMA = vol.Schema(
    {
        vol.Optional("merchants"): [vol.In(SUPPORTED_MERCHANTS)],
        vol.Optional("force", default=False): bool,
    }
)

IMPORT_ORDERS_SCHEMA = vol.Schema(
    {
        vol.Optional("merchants"): [vol.In(SUPPORTED_MERCHANTS)],
        vol.Optional("since"): str,
        vol.Optional("bootstrap_mappings", default=True): bool,
    }
)

_VALID_RESOLVE_DECISIONS: tuple[str, ...] = ("confirm", "deactivate", "reject")


def _validate_resolve_mapping_payload(data: dict[str, Any]) -> dict[str, Any]:
    has_sku = isinstance(data.get("sku"), str) and bool(str(data["sku"]).strip())
    has_sku_id = data.get("sku_id") is not None
    if not has_sku and not has_sku_id:
        raise vol.Invalid("Either 'sku' or 'sku_id' must be provided")
    return data


RESOLVE_MAPPING_SCHEMA = vol.Schema(
    vol.All(
        {
            vol.Required("grocy_product_id"): vol.All(vol.Coerce(int), vol.Range(min=1)),
            vol.Required("merchant_id"): vol.In(SUPPORTED_MERCHANTS),
            vol.Optional("sku"): str,
            vol.Optional("sku_id"): vol.All(vol.Coerce(int), vol.Range(min=1)),
            vol.Optional("active"): bool,
            vol.Optional("decision"): vol.In(_VALID_RESOLVE_DECISIONS),
            vol.Optional("level", default="exact_sku"): vol.In(_VALID_MATCH_LEVELS),
        },
        _validate_resolve_mapping_payload,
    )
)

SET_CART_POLICY_SCHEMA = vol.Schema(
    {
        vol.Required("merchant_id"): vol.In(SUPPORTED_MERCHANTS),
        vol.Required("policy"): vol.In(_VALID_CART_POLICIES),
        vol.Optional("confirmed_replace", default=False): bool,
        vol.Optional("quote_id"): str,
    }
)

RESET_LOGIN_LOCKOUT_SCHEMA = vol.Schema(
    {
        vol.Optional("merchant_id"): vol.In(SUPPORTED_MERCHANTS),
    }
)


def _translate_service_errors(
    handler: Callable[[ServiceCall], Awaitable[ServiceResponse]],
) -> Callable[[ServiceCall], Awaitable[ServiceResponse]]:
    """Map core exceptions onto the HA service error types the UI understands."""

    @wraps(handler)
    async def _wrapper(call: ServiceCall) -> ServiceResponse:
        try:
            return await handler(call)
        except (ServiceValidationError, HomeAssistantError):
            raise
        except vol.Invalid as exc:
            raise ServiceValidationError(f"Invalid service data: {exc}") from exc
        except ValueError as exc:
            raise ServiceValidationError(str(exc)) from exc
        except LoginLockoutError as exc:
            raise HomeAssistantError(
                f"{exc} (INV-5: clear it with {DOMAIN}.{SERVICE_RESET_LOGIN_LOCKOUT} "
                "after fixing the underlying cause)"
            ) from exc
        except GroceryHubError as exc:
            raise HomeAssistantError(f"{DOMAIN}: {exc}") from exc
        except RuntimeError as exc:
            raise HomeAssistantError(f"{DOMAIN}: {exc}") from exc
        except TimeoutError as exc:
            raise HomeAssistantError(f"{DOMAIN}: service timed out") from exc

    return _wrapper


def _get_coordinator(hass: HomeAssistant) -> GroceryHubCoordinator:
    entries = hass.config_entries.async_entries(DOMAIN)
    for entry in entries:
        runtime_data = getattr(entry, "runtime_data", None)
        if runtime_data is not None:
            return cast("GroceryHubCoordinator", runtime_data)
    domain_data = hass.data.get(DOMAIN)
    if isinstance(domain_data, dict) and domain_data.get("coordinator") is not None:
        return cast("GroceryHubCoordinator", domain_data["coordinator"])
    raise RuntimeError("No active Grocery Hub config entry is loaded")


async def async_setup_services(hass: HomeAssistant) -> None:
    """Register all Grocery Hub services (INV-1: never registers place_order)."""
    assert_order_placement_disabled()

    async def _handle_quote_list(call: ServiceCall) -> ServiceResponse:
        coord = _get_coordinator(hass)
        raw_items = call.data.get("items")
        items_text = "\n".join(raw_items) if isinstance(raw_items, list) else raw_items
        return await coord.async_quote_list(
            items_text_or_demands=items_text,
            use_grocy_shopping_list=bool(call.data.get("use_grocy_shopping_list", True)),
            request_approval=bool(call.data.get("request_approval", False)),
        )

    async def _handle_approve_plan(call: ServiceCall) -> ServiceResponse:
        assert_order_placement_disabled()
        coord = _get_coordinator(hass)
        return await coord.async_approve_plan(
            quote_id=str(call.data["quote_id"]),
            basket_hash=str(call.data["basket_hash"]),
            max_total=int(call.data["max_total"]),
            approved=bool(call.data.get("approved", True)),
        )

    async def _handle_populate_carts(call: ServiceCall) -> ServiceResponse:
        assert_order_placement_disabled()
        coord = _get_coordinator(hass)
        raw_max = call.data.get("max_total")
        raw_approved = call.data.get("approved")
        return await coord.async_populate_carts(
            quote_id=str(call.data["quote_id"]),
            basket_hash=str(call.data["basket_hash"])
            if call.data.get("basket_hash") is not None
            else None,
            max_total=int(raw_max) if raw_max is not None else None,
            approved=bool(raw_approved) if raw_approved is not None else None,
        )

    async def _handle_restore_cart(call: ServiceCall) -> ServiceResponse:
        assert_order_placement_disabled()
        coord = _get_coordinator(hass)
        raw_snap = call.data.get("snapshot_id")
        return await coord.async_restore_cart(
            merchant_id=str(call.data["merchant_id"]),
            snapshot_id=str(raw_snap) if isinstance(raw_snap, str) and raw_snap.strip() else None,
        )

    async def _handle_refresh_prices(call: ServiceCall) -> ServiceResponse:
        coord = _get_coordinator(hass)
        return await coord.async_refresh_prices(
            merchants=call.data.get("merchants"),
            force=bool(call.data.get("force", False)),
        )

    async def _handle_import_orders(call: ServiceCall) -> ServiceResponse:
        coord = _get_coordinator(hass)
        since_raw = call.data.get("since")
        since_date = (
            date.fromisoformat(since_raw)
            if isinstance(since_raw, str) and since_raw
            else None
        )
        return await coord.async_import_orders(
            merchants=call.data.get("merchants"),
            since=since_date,
            bootstrap_mappings=bool(call.data.get("bootstrap_mappings", True)),
        )

    async def _handle_resolve_mapping(call: ServiceCall) -> ServiceResponse:
        coord = _get_coordinator(hass)
        level = cast("MatchLevel", str(call.data.get("level", "exact_sku")))
        decision = call.data.get("decision")
        if decision is not None:
            active = str(decision) == "confirm"
        else:
            active = bool(call.data.get("active", True))
        return await coord.async_resolve_mapping(
            grocy_product_id=int(call.data["grocy_product_id"]),
            merchant_id=str(call.data["merchant_id"]),
            sku=str(call.data["sku"]) if call.data.get("sku") is not None else None,
            sku_id=int(call.data["sku_id"]) if call.data.get("sku_id") is not None else None,
            active=active,
            level=level,
        )

    async def _handle_set_cart_policy(call: ServiceCall) -> ServiceResponse:
        coord = _get_coordinator(hass)
        policy = cast("CartPolicy", str(call.data["policy"]))
        return await coord.async_set_cart_policy(
            merchant_id=str(call.data["merchant_id"]),
            policy=policy,
            confirmed_replace=bool(call.data.get("confirmed_replace", False)),
            quote_id=call.data.get("quote_id"),
        )

    async def _handle_reset_login_lockout(call: ServiceCall) -> ServiceResponse:
        coord = _get_coordinator(hass)
        merchant_id = call.data.get("merchant_id")
        return await coord.async_reset_login_lockout(
            None if merchant_id is None else str(merchant_id)
        )

    service_specs: tuple[tuple[str, Any, vol.Schema, Any], ...] = (
        (SERVICE_QUOTE_LIST, _handle_quote_list, QUOTE_LIST_SCHEMA, SupportsResponse.ONLY),
        (
            SERVICE_APPROVE_PLAN,
            _handle_approve_plan,
            APPROVE_PLAN_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
        (
            SERVICE_POPULATE_CARTS,
            _handle_populate_carts,
            POPULATE_CARTS_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
        (
            SERVICE_RESTORE_CART,
            _handle_restore_cart,
            RESTORE_CART_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
        (
            SERVICE_REFRESH_PRICES,
            _handle_refresh_prices,
            REFRESH_PRICES_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
        (
            SERVICE_IMPORT_ORDERS,
            _handle_import_orders,
            IMPORT_ORDERS_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
        (
            SERVICE_RESOLVE_MAPPING,
            _handle_resolve_mapping,
            RESOLVE_MAPPING_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
        (
            SERVICE_SET_CART_POLICY,
            _handle_set_cart_policy,
            SET_CART_POLICY_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
        (
            SERVICE_RESET_LOGIN_LOCKOUT,
            _handle_reset_login_lockout,
            RESET_LOGIN_LOCKOUT_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
    )

    for service_name, handler, schema, supports_response in service_specs:
        if not hass.services.has_service(DOMAIN, service_name):
            hass.services.async_register(
                DOMAIN,
                service_name,
                _translate_service_errors(handler),
                schema=schema,
                supports_response=supports_response,
            )


async def async_unload_services(hass: HomeAssistant) -> None:
    """Unregister all Grocery Hub services when the last entry unloads."""
    for service_name in ALL_SERVICES:
        if hass.services.has_service(DOMAIN, service_name):
            hass.services.async_remove(DOMAIN, service_name)
