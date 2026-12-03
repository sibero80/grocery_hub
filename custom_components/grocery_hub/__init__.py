"""Home Assistant integration entry point for Grocery Hub (§14).

Keep top-level imports free of `homeassistant` dependencies so pure-Python
subpackages (`core/`, `panel/`) remain importable outside Home Assistant (NFR-3).
"""

from __future__ import annotations

import importlib
import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant  # type: ignore[import-not-found]
    from homeassistant.helpers.typing import ConfigType  # type: ignore[import-not-found]

    from .const import GroceryHubConfigEntry

_LOGGER = logging.getLogger(__name__)

# The integration is configured exclusively through config entries. The import is
# conditional so the pure-Python test environment (no Home Assistant installed)
# can still import ``custom_components.grocery_hub.core`` (NFR-3).
CONFIG_SCHEMA: Any
try:  # pragma: no cover - only exercised inside Home Assistant
    from homeassistant.helpers import config_validation as cv  # type: ignore[import-not-found]

    CONFIG_SCHEMA = cv.config_entry_only_config_schema("grocery_hub")
except ImportError:  # pragma: no cover - standalone core/test environment
    CONFIG_SCHEMA = None


async def _async_reload_entry(
    hass: HomeAssistant,
    entry: GroceryHubConfigEntry,
) -> None:
    """Reload config entry when options change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup(
    hass: HomeAssistant,
    config: ConfigType,  # noqa: ARG001
) -> bool:
    """Set up domain-level Grocery Hub services."""
    from .const import DOMAIN
    from .services import async_setup_services

    hass.data.setdefault(DOMAIN, {})
    await async_setup_services(hass)
    return True


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GroceryHubConfigEntry,
) -> bool:
    """Set up Grocery Hub from a config entry."""
    from .const import DOMAIN, PLATFORMS, SUPPORTED_MERCHANTS
    from .coordinator import GroceryHubCoordinator
    from .core.invariants import prewarm_builtin_denylists
    from .services import async_setup_services

    hass.data.setdefault(DOMAIN, {})
    await hass.async_add_executor_job(prewarm_builtin_denylists, SUPPORTED_MERCHANTS)
    coordinator = GroceryHubCoordinator(hass, entry)
    await coordinator.async_initialize()
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    hass.data[DOMAIN]["coordinator"] = coordinator

    await async_setup_services(hass)

    # Set up platforms first: if that fails, no panel or static route is left
    # registered for a config entry that Home Assistant is about to retry.
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    try:
        panel_mod: Any = await hass.async_add_executor_job(
            importlib.import_module, ".panel", __package__
        )
        register_fn = getattr(panel_mod, "async_register_panel", None)
        if callable(register_fn):
            await register_fn(
                hass,
                coordinator.store,
                rate_limiter=coordinator.rate_limiter,
                canary_status_provider=coordinator.get_canary_statuses,
                product_names_provider=coordinator.get_product_names,
                extra_secrets=coordinator.redaction_secrets(),
            )
    except Exception as exc:  # pragma: no cover - defensive panel hook
        _LOGGER.warning("Panel registration skipped: %s", type(exc).__name__)

    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    return True


async def async_unload_entry(
    hass: HomeAssistant,
    entry: GroceryHubConfigEntry,
) -> bool:
    """Unload a Grocery Hub config entry and clean up runtime resources."""
    from .const import DOMAIN, PLATFORMS
    from .services import async_unload_services

    unload_ok = bool(await hass.config_entries.async_unload_platforms(entry, PLATFORMS))
    coordinator: Any = getattr(entry, "runtime_data", None)
    if coordinator is not None:
        await coordinator.async_shutdown()

    remaining_entries = [
        e for e in hass.config_entries.async_entries(DOMAIN) if e.entry_id != entry.entry_id
    ]
    if not remaining_entries:
        await async_unload_services(hass)
        try:
            panel_mod: Any = await hass.async_add_executor_job(
                importlib.import_module, ".panel", __package__
            )
            unregister_fn = getattr(panel_mod, "async_unregister_panel", None)
            if callable(unregister_fn):
                await unregister_fn(hass)
        except Exception as exc:  # pragma: no cover
            _LOGGER.debug("Panel unregister skipped: %s", type(exc).__name__)
        domain_data = hass.data.get(DOMAIN)
        if isinstance(domain_data, dict):
            domain_data.pop("coordinator", None)

    return unload_ok
