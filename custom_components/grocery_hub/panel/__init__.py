"""Home Assistant custom sidebar panel registration for Grocery Hub (§15, AC-7)."""

from __future__ import annotations

import importlib
import inspect
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from .api import (
    DOMAIN,
    PANEL_STATE_KEY,
    CanaryStatusProvider,
    PanelRuntimeState,
    ProductNamesProvider,
    build_health_payload,
    build_mappings_payload,
    build_panel_views,
    build_product_comparison_payload,
    build_product_history_payload,
    build_products_payload,
    build_quotes_payload,
    scrub_payload,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ..core.ratelimit import RateLimiter
    from ..core.secrets import RedactedSecret
    from ..core.store import GroceryStore

PANEL_ELEMENT_NAME: Final[str] = "grocery-hub-panel"
PANEL_FRONTEND_URL: Final[str] = "grocery_hub"
PANEL_STATIC_URL: Final[str] = "/grocery_hub_panel/grocery-hub-panel.js"
PANEL_JS_PATH: Final[Path] = Path(__file__).resolve().parent / "frontend" / "grocery-hub-panel.js"
PANEL_HTTP_REGISTERED_KEY: Final[str] = "panel_http_registered"
PANEL_REGISTERED_KEY: Final[str] = "panel_registered"

__all__ = [
    "PANEL_ELEMENT_NAME",
    "PANEL_FRONTEND_URL",
    "PANEL_JS_PATH",
    "PANEL_STATIC_URL",
    "PanelRuntimeState",
    "async_register_panel",
    "async_unregister_panel",
    "build_health_payload",
    "build_mappings_payload",
    "build_product_comparison_payload",
    "build_product_history_payload",
    "build_products_payload",
    "build_quotes_payload",
    "scrub_payload",
]


async def async_register_panel(
    hass: Any,  # noqa: ANN401
    store: GroceryStore,
    rate_limiter: RateLimiter | None = None,
    canary_status_provider: CanaryStatusProvider | None = None,
    *,
    product_names_provider: ProductNamesProvider | None = None,
    extra_secrets: Sequence[str | RedactedSecret] = (),
) -> PanelRuntimeState:
    """Register the self-contained sidebar panel and read-only HTTP endpoints idempotently."""
    panel_custom: Any = importlib.import_module("homeassistant.components.panel_custom")
    http_comp: Any = importlib.import_module("homeassistant.components.http")
    static_path_config = http_comp.StaticPathConfig

    domain_data: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    existing_state = domain_data.get(PANEL_STATE_KEY)
    if isinstance(existing_state, PanelRuntimeState):
        existing_state.update(
            store,
            rate_limiter=rate_limiter,
            canary_status_provider=canary_status_provider,
            product_names_provider=product_names_provider,
            extra_secrets=extra_secrets,
        )
        state = existing_state
    else:
        state = PanelRuntimeState(
            store,
            rate_limiter=rate_limiter,
            canary_status_provider=canary_status_provider,
            product_names_provider=product_names_provider,
            extra_secrets=extra_secrets,
        )
        domain_data[PANEL_STATE_KEY] = state

    if not domain_data.get(PANEL_HTTP_REGISTERED_KEY):
        await hass.http.async_register_static_paths(
            [static_path_config(PANEL_STATIC_URL, str(PANEL_JS_PATH), False)]
        )
        for view in build_panel_views(lambda: domain_data[PANEL_STATE_KEY]):
            hass.http.register_view(view)
        domain_data[PANEL_HTTP_REGISTERED_KEY] = True

    if not domain_data.get(PANEL_REGISTERED_KEY):
        await panel_custom.async_register_panel(
            hass,
            webcomponent_name=PANEL_ELEMENT_NAME,
            frontend_url_path=PANEL_FRONTEND_URL,
            sidebar_title="Grocery Hub",
            sidebar_icon="mdi:cart-outline",
            module_url=PANEL_STATIC_URL,
            require_admin=False,
        )
        domain_data[PANEL_REGISTERED_KEY] = True

    return state


async def async_unregister_panel(hass: Any) -> None:  # noqa: ANN401
    """Remove the custom sidebar panel on integration unload if registered."""
    panel_custom: Any = importlib.import_module("homeassistant.components.panel_custom")

    domain_data = hass.data.get(DOMAIN)
    if not isinstance(domain_data, dict):
        return
    if domain_data.get(PANEL_REGISTERED_KEY):
        res = panel_custom.async_remove_panel(hass, PANEL_FRONTEND_URL)
        if inspect.isawaitable(res):
            await res
        domain_data[PANEL_REGISTERED_KEY] = False
