"""Unit tests for WP7 Home Assistant glue layer (§14, INV-1..INV-3, NFR-3)."""

from __future__ import annotations

import asyncio
import importlib
import json
import re
import sys
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar
from zoneinfo import ZoneInfo

import pytest
import yaml  # type: ignore[import-untyped]
from custom_components.grocery_hub.core.adapters.base import MockMerchantAdapter
from custom_components.grocery_hub.core.dialog import MockDialogChannel
from custom_components.grocery_hub.core.errors import AuthError, SchemaDrift
from custom_components.grocery_hub.core.grocy_client import GrocyClient
from custom_components.grocery_hub.core.invariants import (
    ORDER_PLACEMENT_ENABLED,
    verify_no_homeassistant_imports,
)
from custom_components.grocery_hub.core.models import (
    CartItem,
    CartSnapshot,
    Offer,
    Order,
    OrderLine,
    compute_basket_hash,
)
from custom_components.grocery_hub.core.secrets import REDACTED_PLACEHOLDER, RedactedSecret

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPONENT_DIR = REPO_ROOT / "custom_components" / "grocery_hub"
_NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _install_ha_stubs(mp: pytest.MonkeyPatch) -> dict[str, Any]:
    """Install minimal Home Assistant 2026.11 module stubs into sys.modules."""
    created_issues: dict[tuple[str, str], dict[str, Any]] = {}
    deleted_issues: list[tuple[str, str]] = []

    ha_mod = ModuleType("homeassistant")
    ha_const = ModuleType("homeassistant.const")
    ha_core = ModuleType("homeassistant.core")
    ha_cfg = ModuleType("homeassistant.config_entries")
    ha_helpers = ModuleType("homeassistant.helpers")
    ha_selector = ModuleType("homeassistant.helpers.selector")
    ha_typing = ModuleType("homeassistant.helpers.typing")
    ha_storage = ModuleType("homeassistant.helpers.storage")
    ha_exc = ModuleType("homeassistant.exceptions")
    ha_ir = ModuleType("homeassistant.helpers.issue_registry")
    ha_dr = ModuleType("homeassistant.helpers.device_registry")
    ha_ep = ModuleType("homeassistant.helpers.entity_platform")
    ha_uc = ModuleType("homeassistant.helpers.update_coordinator")
    ha_comp = ModuleType("homeassistant.components")
    ha_sensor = ModuleType("homeassistant.components.sensor")
    ha_diag = ModuleType("homeassistant.components.diagnostics")
    ha_http = ModuleType("homeassistant.components.http")
    ha_panel = ModuleType("homeassistant.components.panel_custom")

    class Platform(StrEnum):
        SENSOR = "sensor"

    class EntityCategory(StrEnum):
        CONFIG = "config"
        DIAGNOSTIC = "diagnostic"

    ha_const.Platform = Platform  # type: ignore[attr-defined]
    ha_const.EntityCategory = EntityCategory  # type: ignore[attr-defined]

    class SupportsResponse(StrEnum):
        NONE = "none"
        OPTIONAL = "optional"
        ONLY = "only"

    def callback(func: Callable[..., Any]) -> Callable[..., Any]:
        func._hass_callback = True  # type: ignore[attr-defined]
        return func

    class ServiceCall:
        def __init__(self, domain: str, service: str, data: Mapping[str, Any]) -> None:
            self.domain = domain
            self.service = service
            self.data = dict(data)

    class _FakeServices:
        def __init__(self) -> None:
            self._handlers: dict[tuple[str, str], dict[str, Any]] = {}
            self.calls: list[tuple[str, str, dict[str, Any]]] = []

        def async_register(
            self,
            domain: str,
            service: str,
            handler: Callable[..., Any],
            *,
            schema: Any = None,
            supports_response: SupportsResponse = SupportsResponse.NONE,
        ) -> None:
            self._handlers[(domain, service)] = {
                "handler": handler,
                "schema": schema,
                "supports_response": supports_response,
            }

        def has_service(self, domain: str, service: str) -> bool:
            return (domain, service) in self._handlers

        def async_remove(self, domain: str, service: str) -> None:
            self._handlers.pop((domain, service), None)

        def registered_services(self, domain: str) -> list[str]:
            return [svc for dom, svc in self._handlers if dom == domain]

        async def async_call(
            self,
            domain: str,
            service: str,
            service_data: Mapping[str, Any] | None = None,
            *,
            blocking: bool = True,
            return_response: bool = False,
        ) -> Any:
            payload = dict(service_data or {})
            self.calls.append((domain, service, payload))
            entry = self._handlers.get((domain, service))
            if entry is None:
                return None
            schema = entry["schema"]
            validated = schema(payload) if schema is not None else payload
            res = entry["handler"](ServiceCall(domain, service, validated))
            if asyncio.iscoroutine(res):
                return await res
            return res

    class _FakeBus:
        def __init__(self) -> None:
            self._listeners: dict[str, list[Callable[[Any], Any]]] = {}
            self.events: list[tuple[str, dict[str, Any]]] = []

        def async_listen(
            self,
            event_type: str,
            listener: Callable[[Any], Any],
        ) -> Callable[[], None]:
            self._listeners.setdefault(event_type, []).append(listener)
            return lambda: self._listeners.get(event_type, []).remove(listener)

        def async_fire(self, event_type: str, event_data: Mapping[str, Any] | None = None) -> None:
            data = dict(event_data or {})
            self.events.append((event_type, data))
            for listener in list(self._listeners.get(event_type, [])):
                listener({"event_type": event_type, "data": data})

    class _FakeConfigEntries:
        def __init__(self) -> None:
            self._entries: list[Any] = []
            self.forwarded: list[tuple[str, tuple[Any, ...]]] = []
            self.unloaded: list[tuple[str, tuple[Any, ...]]] = []
            self.reloaded: list[str] = []

        def add_entry(self, entry: Any) -> None:
            self._entries.append(entry)

        def async_entries(self, domain: str) -> list[Any]:
            return [e for e in self._entries if getattr(e, "domain", domain) == domain]

        async def async_forward_entry_setups(self, entry: Any, platforms: Any) -> None:
            self.forwarded.append((entry.entry_id, tuple(platforms)))

        async def async_unload_platforms(self, entry: Any, platforms: Any) -> bool:
            self.unloaded.append((entry.entry_id, tuple(platforms)))
            return True

        async def async_reload(self, entry_id: str) -> None:
            self.reloaded.append(entry_id)

    class _FakeConfig:
        def __init__(self, base_dir: Path) -> None:
            self._base_dir = base_dir

        def path(self, *parts: str) -> str:
            return str(self._base_dir.joinpath(*parts))

    class _FakeHttp:
        def __init__(self) -> None:
            self.static_paths: list[Any] = []
            self.views: list[Any] = []

        async def async_register_static_paths(self, configs: list[Any]) -> None:
            self.static_paths.extend(configs)

        def register_view(self, view: Any) -> None:
            self.views.append(view)

    class HomeAssistant:
        def __init__(self, config_dir: Path) -> None:
            self.data: dict[str, Any] = {}
            self.services = _FakeServices()
            self.bus = _FakeBus()
            self.config_entries = _FakeConfigEntries()
            self.config = _FakeConfig(config_dir)
            self.http = _FakeHttp()
            self.loop: asyncio.AbstractEventLoop | None = None
            self.executor_calls: list[str] = []

        def async_create_task(self, target: Any) -> asyncio.Task[Any]:
            return asyncio.create_task(target)

        async def async_add_executor_job(
            self,
            target: Callable[..., Any],
            *args: Any,
        ) -> Any:
            self.executor_calls.append(getattr(target, "__name__", repr(target)))
            return await asyncio.to_thread(target, *args)

    ha_core.HomeAssistant = HomeAssistant  # type: ignore[attr-defined]
    ha_core.ServiceCall = ServiceCall  # type: ignore[attr-defined]
    ha_core.ServiceResponse = dict  # type: ignore[attr-defined]
    ha_core.SupportsResponse = SupportsResponse  # type: ignore[attr-defined]
    ha_core.callback = callback  # type: ignore[attr-defined]

    class ConfigEntry:
        def __init__(
            self,
            *,
            entry_id: str = "entry-1",
            domain: str = "grocery_hub",
            title: str = "Grocery Hub",
            version: int = 1,
            data: Mapping[str, Any] | None = None,
            options: Mapping[str, Any] | None = None,
        ) -> None:
            self.entry_id = entry_id
            self.domain = domain
            self.title = title
            self.version = version
            self.data = dict(data or {})
            self.options = dict(options or {})
            self.runtime_data: Any = None
            self.unload_callbacks: list[Callable[[], None]] = []
            self.update_listeners: list[Callable[..., Any]] = []

        def __class_getitem__(cls, item: Any) -> type[ConfigEntry]:
            return cls

        def async_on_unload(self, cb: Callable[[], None]) -> None:
            self.unload_callbacks.append(cb)

        def add_update_listener(self, cb: Callable[..., Any]) -> Callable[[], None]:
            self.update_listeners.append(cb)
            return lambda: None

    class ConfigFlow:
        def __init_subclass__(cls, **kwargs: Any) -> None:
            super().__init_subclass__()

        def __init__(self) -> None:
            self._unique_id: str | None = None
            self._configured_ids: set[str] = set()

        async def async_set_unique_id(self, unique_id: str) -> None:
            self._unique_id = unique_id

        def _abort_if_unique_id_configured(self) -> None:
            if self._unique_id in self._configured_ids:
                raise RuntimeError("already_configured")

        def async_show_form(
            self,
            *,
            step_id: str,
            data_schema: Any = None,
            errors: dict[str, str] | None = None,
        ) -> dict[str, Any]:
            return {
                "type": "form",
                "step_id": step_id,
                "data_schema": data_schema,
                "errors": errors or {},
            }

        def async_create_entry(
            self,
            *,
            title: str = "",
            data: Mapping[str, Any],
        ) -> dict[str, Any]:
            return {"type": "create_entry", "title": title, "data": dict(data)}

    class OptionsFlow:
        _bound_config_entry: Any = None

        @property
        def config_entry(self) -> Any:
            return self._bound_config_entry

        def async_show_form(
            self,
            *,
            step_id: str,
            data_schema: Any = None,
            errors: dict[str, str] | None = None,
        ) -> dict[str, Any]:
            return {
                "type": "form",
                "step_id": step_id,
                "data_schema": data_schema,
                "errors": errors or {},
            }

        def async_create_entry(
            self,
            *,
            title: str = "",
            data: Mapping[str, Any],
        ) -> dict[str, Any]:
            return {"type": "create_entry", "title": title, "data": dict(data)}

    ha_cfg.ConfigEntry = ConfigEntry  # type: ignore[attr-defined]
    ha_cfg.ConfigFlow = ConfigFlow  # type: ignore[attr-defined]
    ha_cfg.ConfigFlowResult = dict  # type: ignore[attr-defined]
    ha_cfg.OptionsFlow = OptionsFlow  # type: ignore[attr-defined]

    class HomeAssistantError(Exception):
        def __init__(self, message: str = "", **kwargs: Any) -> None:
            del kwargs
            super().__init__(message)
            self.message = message

    class ServiceValidationError(HomeAssistantError):
        pass

    ha_exc.HomeAssistantError = HomeAssistantError  # type: ignore[attr-defined]
    ha_exc.ServiceValidationError = ServiceValidationError  # type: ignore[attr-defined]

    storage_data: dict[str, Any] = {}

    class Store:
        def __class_getitem__(cls, item: Any) -> type[Store]:
            return cls

        def __init__(self, hass: Any, version: int, key: str) -> None:
            self.hass = hass
            self.version = version
            self.key = key

        async def async_load(self) -> Any:
            return storage_data.get(self.key)

        async def async_save(self, data: Any) -> None:
            storage_data[self.key] = json.loads(json.dumps(data))

        def async_delay_save(self, data_func: Callable[[], Any], delay: float) -> None:
            del delay
            storage_data[self.key] = json.loads(json.dumps(data_func()))

    ha_storage.Store = Store  # type: ignore[attr-defined]

    class SelectOptionDict(dict[str, str]):
        pass

    class SelectSelectorMode(StrEnum):
        LIST = "list"
        DROPDOWN = "dropdown"

    @dataclass
    class SelectSelectorConfig:
        options: list[Any]
        multiple: bool = False
        mode: SelectSelectorMode = SelectSelectorMode.DROPDOWN
        custom_value: bool = False

    class SelectSelector:
        def __init__(self, config: SelectSelectorConfig) -> None:
            self.config = config

        def __call__(self, value: Any) -> Any:
            return value

    class TextSelectorType(StrEnum):
        TEXT = "text"
        PASSWORD = "password"

    @dataclass
    class TextSelectorConfig:
        type: TextSelectorType = TextSelectorType.TEXT

    class TextSelector:
        def __init__(self, config: TextSelectorConfig) -> None:
            self.config = config

        def __call__(self, value: Any) -> str:
            return str(value)

    ha_selector.SelectOptionDict = SelectOptionDict  # type: ignore[attr-defined]
    ha_selector.SelectSelectorMode = SelectSelectorMode  # type: ignore[attr-defined]
    ha_selector.SelectSelectorConfig = SelectSelectorConfig  # type: ignore[attr-defined]
    ha_selector.SelectSelector = SelectSelector  # type: ignore[attr-defined]
    ha_selector.TextSelectorType = TextSelectorType  # type: ignore[attr-defined]
    ha_selector.TextSelectorConfig = TextSelectorConfig  # type: ignore[attr-defined]
    ha_selector.TextSelector = TextSelector  # type: ignore[attr-defined]
    ha_typing.ConfigType = dict  # type: ignore[attr-defined]

    class IssueSeverity(StrEnum):
        WARNING = "warning"
        ERROR = "error"
        CRITICAL = "critical"

    def async_create_issue(
        hass: Any,
        domain: str,
        issue_id: str,
        **kwargs: Any,
    ) -> None:
        created_issues[(domain, issue_id)] = kwargs

    def async_delete_issue(hass: Any, domain: str, issue_id: str) -> None:
        deleted_issues.append((domain, issue_id))
        created_issues.pop((domain, issue_id), None)

    ha_ir.IssueSeverity = IssueSeverity  # type: ignore[attr-defined]
    ha_ir.async_create_issue = async_create_issue  # type: ignore[attr-defined]
    ha_ir.async_delete_issue = async_delete_issue  # type: ignore[attr-defined]

    class DeviceInfo(dict[str, Any]):
        pass

    ha_dr.DeviceInfo = DeviceInfo  # type: ignore[attr-defined]
    ha_ep.AddEntitiesCallback = Callable  # type: ignore[attr-defined]

    class UpdateFailed(Exception):  # noqa: N818
        pass

    class DataUpdateCoordinator:
        def __class_getitem__(cls, item: Any) -> type[DataUpdateCoordinator]:
            return cls

        def __init__(
            self,
            hass: Any,
            logger: Any,
            *,
            config_entry: Any = None,
            name: str | None = None,
            update_interval: Any = None,
        ) -> None:
            self.hass = hass
            self.logger = logger
            self.config_entry = config_entry
            self.name = name
            self.update_interval = update_interval
            self.data: Any = None
            self.last_update_success = True

        async def async_config_entry_first_refresh(self) -> None:
            self.data = await self._async_update_data()

        async def _async_update_data(self) -> Any:
            return None

        def async_set_updated_data(self, data: Any) -> None:
            self.data = data

    class CoordinatorEntity:
        def __class_getitem__(cls, item: Any) -> type[CoordinatorEntity]:
            return cls

        def __init__(self, coordinator: Any) -> None:
            self.coordinator = coordinator

    ha_uc.DataUpdateCoordinator = DataUpdateCoordinator  # type: ignore[attr-defined]
    ha_uc.CoordinatorEntity = CoordinatorEntity  # type: ignore[attr-defined]
    ha_uc.UpdateFailed = UpdateFailed  # type: ignore[attr-defined]

    class SensorDeviceClass(StrEnum):
        TIMESTAMP = "timestamp"

    class SensorStateClass(StrEnum):
        MEASUREMENT = "measurement"

    @dataclass(frozen=True, kw_only=True)
    class SensorEntityDescription:
        key: str
        translation_key: str | None = None
        device_class: SensorDeviceClass | None = None
        state_class: SensorStateClass | None = None
        entity_category: EntityCategory | None = None
        native_unit_of_measurement: str | None = None
        suggested_display_precision: int | None = None
        icon: str | None = None

    class SensorEntity:
        pass

    ha_sensor.SensorDeviceClass = SensorDeviceClass  # type: ignore[attr-defined]
    ha_sensor.SensorStateClass = SensorStateClass  # type: ignore[attr-defined]
    ha_sensor.SensorEntityDescription = SensorEntityDescription  # type: ignore[attr-defined]
    ha_sensor.SensorEntity = SensorEntity  # type: ignore[attr-defined]

    def async_redact_data(data: Any, to_redact: set[str]) -> Any:
        if isinstance(data, dict):
            return {
                k: (
                    REDACTED_PLACEHOLDER
                    if k in to_redact
                    else async_redact_data(v, to_redact)
                )
                for k, v in data.items()
            }
        if isinstance(data, list):
            return [async_redact_data(item, to_redact) for item in data]
        return data

    ha_diag.async_redact_data = async_redact_data  # type: ignore[attr-defined]

    @dataclass
    class StaticPathConfig:
        url_path: str
        path: str
        cache_headers: bool = True

    class HomeAssistantView:
        url: str = ""
        name: str = ""
        requires_auth: bool = True

    ha_http.StaticPathConfig = StaticPathConfig  # type: ignore[attr-defined]
    ha_http.HomeAssistantView = HomeAssistantView  # type: ignore[attr-defined]

    panel_calls: list[dict[str, Any]] = []
    panel_removed: list[str] = []

    async def async_register_panel(hass: Any, **kwargs: Any) -> None:
        panel_calls.append(kwargs)

    def async_remove_panel(hass: Any, frontend_url_path: str) -> None:
        panel_removed.append(frontend_url_path)

    ha_panel.async_register_panel = async_register_panel  # type: ignore[attr-defined]
    ha_panel.async_remove_panel = async_remove_panel  # type: ignore[attr-defined]

    modules: dict[str, ModuleType] = {
        "homeassistant": ha_mod,
        "homeassistant.const": ha_const,
        "homeassistant.core": ha_core,
        "homeassistant.config_entries": ha_cfg,
        "homeassistant.helpers": ha_helpers,
        "homeassistant.helpers.selector": ha_selector,
        "homeassistant.helpers.typing": ha_typing,
        "homeassistant.helpers.storage": ha_storage,
        "homeassistant.exceptions": ha_exc,
        "homeassistant.helpers.issue_registry": ha_ir,
        "homeassistant.helpers.device_registry": ha_dr,
        "homeassistant.helpers.entity_platform": ha_ep,
        "homeassistant.helpers.update_coordinator": ha_uc,
        "homeassistant.components": ha_comp,
        "homeassistant.components.sensor": ha_sensor,
        "homeassistant.components.diagnostics": ha_diag,
        "homeassistant.components.http": ha_http,
        "homeassistant.components.panel_custom": ha_panel,
    }
    for mod_name, mod in modules.items():
        mp.setitem(sys.modules, mod_name, mod)

    return {
        "HomeAssistant": HomeAssistant,
        "ConfigEntry": ConfigEntry,
        "created_issues": created_issues,
        "deleted_issues": deleted_issues,
        "panel_calls": panel_calls,
        "panel_removed": panel_removed,
        "storage_data": storage_data,
        "ServiceValidationError": ServiceValidationError,
        "HomeAssistantError": HomeAssistantError,
    }


@pytest.fixture
def ha_env() -> Iterator[dict[str, Any]]:
    """Provide isolated Home Assistant stubs and reload HA glue modules cleanly."""
    with pytest.MonkeyPatch.context() as mp:
        ctx = _install_ha_stubs(mp)
        for mod_name in (
            "custom_components.grocery_hub.const",
            "custom_components.grocery_hub.config_flow",
            "custom_components.grocery_hub.coordinator",
            "custom_components.grocery_hub.sensor",
            "custom_components.grocery_hub.services",
            "custom_components.grocery_hub.diagnostics",
        ):
            mp.delitem(sys.modules, mod_name, raising=False)
        yield ctx


def _collect_leaf_keys(obj: Any, prefix: str = "") -> dict[str, str]:
    """Flatten JSON translation dictionary into dotted key -> leaf string."""
    leaves: dict[str, str] = {}
    if isinstance(obj, Mapping):
        for key, val in obj.items():
            full = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(val, Mapping):
                leaves.update(_collect_leaf_keys(val, full))
            else:
                leaves[full] = str(val)
    return leaves


def test_manifest_and_hacs_hassfest_rules() -> None:
    manifest_raw = (COMPONENT_DIR / "manifest.json").read_text(encoding="utf-8")
    manifest = json.loads(manifest_raw)

    keys = list(manifest.keys())
    assert keys[:2] == ["domain", "name"]
    assert keys[2:] == sorted(keys[2:]), "Keys after domain/name must be sorted for hassfest"

    assert manifest["domain"] == "grocery_hub"
    assert manifest["name"] == "Grocery Hub"
    assert re.match(r"^\d+\.\d+\.\d+$", manifest["version"])
    assert manifest["version"] == "0.3.0"
    assert manifest["iot_class"] == "cloud_polling"
    assert manifest["config_flow"] is True
    assert manifest["codeowners"] == ["@sibero80"]
    assert manifest["documentation"] == "https://github.com/sibero80/grocery_hub"
    assert manifest["issue_tracker"] == "https://github.com/sibero80/grocery_hub/issues"
    assert manifest["requirements"] == []
    assert manifest["dependencies"] == ["http", "panel_custom"]
    assert all("playwright" not in str(req).lower() for req in manifest["requirements"])

    hacs = json.loads((REPO_ROOT / "hacs.json").read_text(encoding="utf-8"))
    assert hacs["name"] == "Grocery Hub"
    assert re.match(r"^\d{4}\.\d+\.\d+$", hacs["homeassistant"])
    assert hacs["render_readme"] is True

    license_path = REPO_ROOT / "LICENSE"
    assert license_path.is_file()
    license_text = license_path.read_text(encoding="utf-8")
    assert "MIT License" in license_text
    assert "sibero80" in license_text

    readme_path = REPO_ROOT / "README.md"
    assert readme_path.is_file()
    readme_text = readme_path.read_text(encoding="utf-8")
    assert "https://github.com/sibero80/grocery_hub" in readme_text


def test_services_yaml_schema_and_inv1_no_place_order() -> None:
    assert ORDER_PLACEMENT_ENABLED is False
    services_yaml = yaml.safe_load((COMPONENT_DIR / "services.yaml").read_text(encoding="utf-8"))
    assert isinstance(services_yaml, dict)

    expected = {
        "quote_list",
        "approve_plan",
        "populate_carts",
        "restore_cart",
        "refresh_prices",
        "import_orders",
        "resolve_mapping",
        "set_cart_policy",
        "reset_login_lockout",
    }
    assert set(services_yaml.keys()) == expected
    assert "place_order" not in services_yaml

    for svc_def in services_yaml.values():
        assert isinstance(svc_def["name"], str)
        assert svc_def["name"]
        assert isinstance(svc_def["description"], str)
        assert svc_def["description"]
        assert isinstance(svc_def["fields"], dict)
        assert svc_def["fields"]
        # HA 2026.11 hassfest rejects a `response` key in custom-integration
        # services.yaml; response support is declared at registration instead
        # (SupportsResponse in services.py).
        assert "response" not in svc_def


def test_translations_en_es_exact_key_parity() -> None:
    en = json.loads((COMPONENT_DIR / "translations" / "en.json").read_text(encoding="utf-8"))
    es = json.loads((COMPONENT_DIR / "translations" / "es.json").read_text(encoding="utf-8"))

    en_leaves = _collect_leaf_keys(en)
    es_leaves = _collect_leaf_keys(es)
    assert set(en_leaves.keys()) == set(es_leaves.keys())

    for key, en_val in en_leaves.items():
        es_val = es_leaves[key]
        assert en_val.strip(), f"Empty en.json translation at {key}"
        assert es_val.strip(), f"Empty es.json translation at {key}"
        en_placeholders = set(re.findall(r"\{[a-zA-Z0-9_]+\}", en_val))
        es_placeholders = set(re.findall(r"\{[a-zA-Z0-9_]+\}", es_val))
        assert en_placeholders == es_placeholders, f"Placeholder mismatch at {key}"

    # Verify all sensor keys, issue keys, and service keys exist in translations
    for merchant_id in ("exito", "d1", "euro", "vaquita"):
        for suffix in ("status", "last_success", "circuit_state", "daily_budget_used"):
            assert f"{merchant_id}_{suffix}" in en["entity"]["sensor"]
    assert "last_quote_total" in en["entity"]["sensor"]
    assert "pending_questions" in en["entity"]["sensor"]
    assert {"auth_failed", "schema_drift"} <= set(en["issues"].keys())
    assert {
        "quote_list",
        "approve_plan",
        "populate_carts",
        "restore_cart",
        "refresh_prices",
        "import_orders",
        "resolve_mapping",
        "set_cart_policy",
        "reset_login_lockout",
    } == set(en["services"].keys())


async def test_config_and_options_flow_defaults_and_validation(ha_env: dict[str, Any]) -> None:
    cfg_mod = importlib.import_module("custom_components.grocery_hub.config_flow")
    const_mod = importlib.import_module("custom_components.grocery_hub.const")

    defaults = cfg_mod.default_config_values()
    assert defaults[const_mod.CONF_ENABLED_MERCHANTS] == ["exito", "d1", "euro", "vaquita"]
    assert defaults[const_mod.CONF_MAX_MERCHANTS] == 3
    assert defaults[const_mod.CONF_MATCHER_AUTO_ACCEPT] == 0.85
    assert defaults[const_mod.CONF_MATCHER_ASK_OWNER] == 0.60
    assert defaults[const_mod.CONF_MATCHER_BOOTSTRAP_THRESHOLD] == 0.92
    assert defaults[const_mod.CONF_FALLBACK_CHANNEL] == "ha_notify"

    flow = cfg_mod.GroceryHubConfigFlow()
    step1 = await flow.async_step_user()
    assert step1["type"] == "form"
    assert step1["step_id"] == "user"

    bad_user = await flow.async_step_user(
        {
            const_mod.CONF_ENABLED_MERCHANTS: [],
            const_mod.CONF_GROCY_URL: "ftp://invalid",
            const_mod.CONF_GROCY_API_KEY: "secret-key",
            const_mod.CONF_MOBILE_NOTIFY_SERVICE: "bad_service_name",
        }
    )
    assert bad_user["errors"] == {
        const_mod.CONF_ENABLED_MERCHANTS: "no_merchants",
        const_mod.CONF_GROCY_URL: "invalid_grocy_url",
        const_mod.CONF_MOBILE_NOTIFY_SERVICE: "invalid_mobile_service",
    }

    step2 = await flow.async_step_user(
        {
            const_mod.CONF_ENABLED_MERCHANTS: ["exito", "d1"],
            const_mod.CONF_SECRETS_DIR: "/config/secrets",
            const_mod.CONF_GROCY_URL: "http://a0d7b954-grocy",
            const_mod.CONF_GROCY_API_KEY: "grocy-secret-1234",
            const_mod.CONF_GROCY_VERIFY_SSL: True,
            const_mod.CONF_WHATSAPP_TARGET: "573001112233",
            const_mod.CONF_FALLBACK_CHANNEL: "ha_notify",
        }
    )
    assert step2["step_id"] == "address"

    bad_addr = await flow.async_step_address(
        {
            const_mod.CONF_POSTAL_CODE: "",
            const_mod.CONF_LATITUDE: 6.21,
        }
    )
    assert bad_addr["errors"][const_mod.CONF_POSTAL_CODE] == "invalid_postal_code"
    assert bad_addr["errors"]["base"] == "incomplete_coordinates"

    step3 = await flow.async_step_address(
        {
            const_mod.CONF_POSTAL_CODE: "050021",
            const_mod.CONF_DANE_CODE: "05001",
            const_mod.CONF_CITY: "Medellín",
            const_mod.CONF_NEIGHBORHOOD: "El Poblado",
            const_mod.CONF_LATITUDE: 6.2088,
            const_mod.CONF_LONGITUDE: -75.5659,
        }
    )
    assert step3["step_id"] == "settings"

    bad_settings = await flow.async_step_settings(
        {
            const_mod.CONF_MAX_MERCHANTS: 2,
            const_mod.CONF_MATCHER_AUTO_ACCEPT: 0.70,
            const_mod.CONF_MATCHER_ASK_OWNER: 0.80,
        }
    )
    assert bad_settings["errors"] == {const_mod.CONF_MATCHER_ASK_OWNER: "invalid_thresholds"}

    created = await flow.async_step_settings(
        {
            const_mod.CONF_MAX_MERCHANTS: 2,
            const_mod.CONF_MATCHER_AUTO_ACCEPT: 0.88,
            const_mod.CONF_MATCHER_ASK_OWNER: 0.62,
            const_mod.CONF_MATCHER_BOOTSTRAP_THRESHOLD: 0.94,
            const_mod.CONF_RATE_LIMIT_INTERVAL_EXITO: 6.0,
            const_mod.CONF_DAILY_CAP_EXITO: 500,
        }
    )
    assert created["type"] == "create_entry"
    assert created["data"][const_mod.CONF_ENABLED_MERCHANTS] == ["exito", "d1"]
    assert created["data"][const_mod.CONF_DANE_CODE] == "05001"
    assert created["data"][const_mod.CONF_RATE_LIMIT_INTERVAL_EXITO] == 6.0

    # OptionsFlow uses HA-provided self.config_entry without __init__ assignment
    entry = ha_env["ConfigEntry"](data=created["data"])
    options_flow = cfg_mod.GroceryHubConfigFlow.async_get_options_flow(entry)
    options_flow._bound_config_entry = entry
    opt_form = await options_flow.async_step_init()
    assert opt_form["step_id"] == "init"

    submitted = dict(created["data"])
    submitted[const_mod.CONF_GROCY_API_KEY] = ""
    submitted[const_mod.CONF_MAX_MERCHANTS] = 4
    opt_done = await options_flow.async_step_init(submitted)
    assert opt_done["type"] == "create_entry"
    assert opt_done["data"][const_mod.CONF_GROCY_API_KEY] == "grocy-secret-1234"
    assert opt_done["data"][const_mod.CONF_MAX_MERCHANTS] == 4


class _AuthFailTransport:
    """Grocy transport answering 401 for every request."""

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json_body: Any = None,
    ) -> Any:
        del method, url, headers, json_body

        class _Resp:
            status = 401
            headers: ClassVar[dict[str, str]] = {}

            async def text(self) -> str:
                return "unauthorized"

            async def json(self) -> Any:
                return {}

        return _Resp()


class _OfflineTransport:
    """Grocy transport that cannot reach the server at all."""

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json_body: Any = None,
    ) -> Any:
        del method, url, headers, json_body
        raise OSError("connection refused")


async def test_grocy_config_validation_reports_auth_and_connectivity(
    ha_env: dict[str, Any],
) -> None:
    cfg_mod = importlib.import_module("custom_components.grocery_hub.config_flow")

    assert (
        await cfg_mod.async_validate_grocy_connection(
            "http://a0d7b954-grocy", "grocy-key", transport=_FakeGrocyTransport()
        )
        is None
    )
    assert (
        await cfg_mod.async_validate_grocy_connection(
            "http://a0d7b954-grocy", "grocy-key", transport=_AuthFailTransport()
        )
        == "invalid_auth"
    )
    assert (
        await cfg_mod.async_validate_grocy_connection(
            "http://a0d7b954-grocy", "grocy-key", transport=_OfflineTransport()
        )
        == "cannot_connect"
    )
    assert (
        await cfg_mod.async_validate_grocy_connection(
            "http://a0d7b954-grocy", "   ", transport=_FakeGrocyTransport()
        )
        == "invalid_auth"
    )


async def test_config_flow_surfaces_grocy_connection_errors(
    ha_env: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_mod = importlib.import_module("custom_components.grocery_hub.config_flow")
    const_mod = importlib.import_module("custom_components.grocery_hub.const")

    flow = cfg_mod.GroceryHubConfigFlow()
    flow.hass = ha_env["HomeAssistant"](tmp_path / "ha_cfg")

    probed: list[tuple[str, str]] = []

    async def _probe(
        url: str,
        api_key: str,
        *,
        verify_ssl: bool = True,
        transport: Any = None,
    ) -> str | None:
        del verify_ssl, transport
        probed.append((url, api_key))
        return "cannot_connect"

    monkeypatch.setattr(cfg_mod, "async_validate_grocy_connection", _probe)

    result = await flow.async_step_user(
        {
            const_mod.CONF_ENABLED_MERCHANTS: ["exito"],
            const_mod.CONF_GROCY_URL: "http://grocy.local:9283",
            const_mod.CONF_GROCY_API_KEY: "grocy-key",
        }
    )

    assert result["type"] == "form"
    assert result["errors"] == {const_mod.CONF_GROCY_URL: "cannot_connect"}
    assert probed == [("http://grocy.local:9283", "grocy-key")]


async def test_options_flow_hides_stored_key_probes_grocy_and_clears_coords(
    ha_env: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_mod = importlib.import_module("custom_components.grocery_hub.config_flow")
    const_mod = importlib.import_module("custom_components.grocery_hub.const")

    entry = ha_env["ConfigEntry"](
        data={
            const_mod.CONF_ENABLED_MERCHANTS: ["exito"],
            const_mod.CONF_GROCY_URL: "http://a0d7b954-grocy",
            const_mod.CONF_GROCY_API_KEY: "stored-secret-key",
            const_mod.CONF_POSTAL_CODE: "050021",
            const_mod.CONF_LATITUDE: 6.2088,
            const_mod.CONF_LONGITUDE: -75.5659,
        }
    )
    options_flow = cfg_mod.GroceryHubConfigFlow.async_get_options_flow(entry)
    options_flow._bound_config_entry = entry
    options_flow.hass = ha_env["HomeAssistant"](tmp_path / "ha_cfg")

    form = await options_flow.async_step_init()
    api_key_marker = next(
        k
        for k in form["data_schema"].schema
        if getattr(k, "schema", None) == const_mod.CONF_GROCY_API_KEY
    )
    assert api_key_marker.default() == ""

    probed: list[tuple[str, str]] = []

    async def _probe(
        url: str,
        api_key: str,
        *,
        verify_ssl: bool = True,
        transport: Any = None,
    ) -> str | None:
        del verify_ssl, transport
        probed.append((url, api_key))
        return None

    monkeypatch.setattr(cfg_mod, "async_validate_grocy_connection", _probe)
    submitted = {
        const_mod.CONF_ENABLED_MERCHANTS: ["exito"],
        const_mod.CONF_GROCY_URL: "http://a0d7b954-grocy",
        const_mod.CONF_GROCY_API_KEY: "",
        const_mod.CONF_POSTAL_CODE: "050021",
    }
    done = await options_flow.async_step_init(submitted)
    assert done["type"] == "create_entry"
    assert probed == [("http://a0d7b954-grocy", "stored-secret-key")]
    assert done["data"][const_mod.CONF_GROCY_API_KEY] == "stored-secret-key"

    merged = cfg_mod.get_merged_entry_config(entry.data, done["data"])
    assert const_mod.CONF_LATITUDE not in merged
    assert const_mod.CONF_LONGITUDE not in merged


async def test_diagnostics_redacts_secrets_and_pii(
    ha_env: dict[str, Any],
    tmp_path: Path,
) -> None:
    coord_mod = importlib.import_module("custom_components.grocery_hub.coordinator")
    diag_mod = importlib.import_module("custom_components.grocery_hub.diagnostics")
    const_mod = importlib.import_module("custom_components.grocery_hub.const")

    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    (secrets_dir / "login").write_text(
        "exito_user=owner@example.com\nexito_pass=SuperSecretPass99!\n",
        encoding="utf-8",
    )

    hass = ha_env["HomeAssistant"](tmp_path / "ha_cfg")
    entry = ha_env["ConfigEntry"](
        data={
            const_mod.CONF_ENABLED_MERCHANTS: ["exito"],
            const_mod.CONF_SECRETS_DIR: str(secrets_dir),
            const_mod.CONF_GROCY_URL: "http://a0d7b954-grocy",
            const_mod.CONF_GROCY_API_KEY: "grocy-top-secret-key",
            const_mod.CONF_WHATSAPP_TARGET: "573105559876@s.whatsapp.net",
            const_mod.CONF_WHATSAPP_ACCOUNT: "573001234567",
            const_mod.CONF_POSTAL_CODE: "050021",
            const_mod.CONF_CITY: "Medellín",
            const_mod.CONF_NEIGHBORHOOD: "El Poblado",
            const_mod.CONF_STREET: "Calle 10 # 43A - 22 Apto 501",
            const_mod.CONF_LATITUDE: 6.208812,
            const_mod.CONF_LONGITUDE: -75.565943,
        }
    )
    adapter = MockMerchantAdapter(id="exito")
    coord = coord_mod.GroceryHubCoordinator(
        hass,
        entry,
        adapters={"exito": adapter},
        now_wall=lambda: _NOW,
    )
    await coord.async_initialize()
    coord._auth_failures["exito"] = (
        "Cookie: VtexIdclientAutCookie_exito=tok999; email owner@example.com "
        "SuperSecretPass99! 310 555 9876"
    )
    coord.data = coord._build_coordinator_data()
    entry.runtime_data = coord

    diag = await diag_mod.async_get_config_entry_diagnostics(hass, entry)
    serialized = json.dumps(diag, ensure_ascii=False)

    for sensitive in (
        "grocy-top-secret-key",
        "SuperSecretPass99!",
        "owner@example.com",
        "573105559876",
        "573001234567",
        "Calle 10 # 43A - 22",
        "6.208812",
        "-75.565943",
        "tok999",
    ):
        assert sensitive not in serialized

    assert diag["entry"]["data"][const_mod.CONF_GROCY_API_KEY] == REDACTED_PLACEHOLDER
    assert diag["coordinator"]["delivery_location"]["postal_code"] == "050021"
    assert diag["coordinator"]["delivery_location"]["city"] == "Medellín"
    assert diag["coordinator"]["delivery_location"]["address_hash"]
    await coord.async_shutdown()


def test_sensor_state_derivation_and_descriptions(ha_env: dict[str, Any]) -> None:
    coord_mod = importlib.import_module("custom_components.grocery_hub.coordinator")
    sensor_mod = importlib.import_module("custom_components.grocery_hub.sensor")
    const_mod = importlib.import_module("custom_components.grocery_hub.const")

    descriptions = sensor_mod.build_sensor_descriptions(const_mod.SUPPORTED_MERCHANTS)
    assert len(descriptions) == 4 * 4 + 2  # 4 per merchant + last_quote_total + pending_questions

    # HA 2026.11 invariant: TIMESTAMP sensors must never set state_class
    for desc in descriptions:
        if desc.key.endswith("_last_success"):
            assert desc.state_class is None

    data = coord_mod.GroceryHubCoordinatorData(
        merchants={
            "exito": coord_mod.MerchantStatusSnapshot(
                merchant_id="exito",
                status="auth_failed",
                last_success=_NOW,
                circuit_state="open",
                daily_budget_used=12,
                daily_cap=500,
                canary_ok=False,
                canary_checked_at=_NOW,
                last_error="Cloudflare 403",
                capabilities={"search": "api"},
                login_locked=True,
                lock_reason="max_consecutive_failures",
            ),
            "d1": coord_mod.MerchantStatusSnapshot(
                merchant_id="d1",
                status="healthy",
                last_success=_NOW,
                circuit_state="closed",
                daily_budget_used=4,
                daily_cap=1000,
                canary_ok=True,
                canary_checked_at=_NOW,
                last_error=None,
                capabilities={"search": "api"},
            ),
        },
        last_quote_total=1_640_000,
        last_quote_id="quote-abc123",
        pending_questions_count=2,
        in_refresh_window=False,
        grocy_products_count=5,
        updated_at=_NOW,
    )

    class _DummyCoord:
        def __init__(self, d: Any) -> None:
            self.data = d
            self.pending_questions: dict[str, Any] = {"q1": {}, "q2": {}}

    entry = ha_env["ConfigEntry"](entry_id="hub1", title="Grocery Hub")
    coord = _DummyCoord(data)

    by_key = {
        desc.key: sensor_mod.GroceryHubSensor(coord, desc, entry)
        for desc in descriptions
    }

    assert by_key["exito_status"].native_value == "auth_failed"
    assert by_key["exito_status"].extra_state_attributes["login_locked"] is True
    assert (
        by_key["exito_status"].extra_state_attributes["lock_reason"]
        == "max_consecutive_failures"
    )
    assert by_key["d1_status"].extra_state_attributes["login_locked"] is False
    assert by_key["d1_status"].extra_state_attributes["lock_reason"] is None
    assert by_key["exito_last_success"].native_value == _NOW
    assert by_key["exito_circuit_state"].native_value == "open"
    assert by_key["exito_daily_budget_used"].native_value == 12
    assert by_key["exito_daily_budget_used"].extra_state_attributes["daily_remaining"] == 488

    assert by_key["d1_status"].native_value == "healthy"
    assert by_key["last_quote_total"].native_value == 16400.0
    assert by_key["last_quote_total"].extra_state_attributes["total_centavos"] == 1_640_000
    assert by_key["pending_questions"].native_value == 2
    assert by_key["pending_questions"].extra_state_attributes["question_ids"] == ["q1", "q2"]


class _ControllableAdapter(MockMerchantAdapter):
    """MockMerchantAdapter subclass allowing deterministic canary error injection."""

    canary_exception: Exception | None = None

    async def health_canary(self) -> bool:
        if self.canary_exception is not None:
            raise self.canary_exception
        return await super().health_canary()


class _FakeGrocyTransport:
    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json_body: Any = None,
    ) -> Any:
        class _Resp:
            def __init__(self, payload: Any) -> None:
                self.status = 200
                self.headers = {"Content-Type": "application/json"}
                self._payload = payload

            async def text(self) -> str:
                return json.dumps(self._payload)

            async def json(self) -> Any:
                return self._payload

        if url.endswith("/api/objects/products"):
            return _Resp(
                [
                    {
                        "id": 10,
                        "name": "Leche Alquería Deslactosada 1L",
                        "min_stock_amount": 2,
                        "userfields": {
                            "brand": "Alquería",
                            "watch_price": "1",
                            "allow_substitutes": "1",
                        },
                    }
                ]
            )
        if url.endswith("/api/objects/product_barcodes"):
            return _Resp([{"id": 1, "product_id": 10, "barcode": "7702001053216"}])
        if url.endswith("/api/objects/stock"):
            return _Resp([{"product_id": 10, "amount": 1.0, "open": 0}])
        if url.endswith("/api/objects/shopping_list"):
            return _Resp([{"id": 1, "product_id": 10, "amount": 2.0, "done": 0}])
        return _Resp([])


async def test_inv5_lockout_is_persisted_surfaced_and_resettable(
    ha_env: dict[str, Any],
    tmp_path: Path,
) -> None:
    """A lockout must survive restarts, survive a green canary, and be clearable."""
    coord_mod = importlib.import_module("custom_components.grocery_hub.coordinator")
    services_mod = importlib.import_module("custom_components.grocery_hub.services")
    const_mod = importlib.import_module("custom_components.grocery_hub.const")

    ha_env["storage_data"][f"{const_mod.DOMAIN}.login_guard"] = {
        "merchants": {"exito": {"failures": 2, "reason": "max_consecutive_failures"}}
    }

    hass = ha_env["HomeAssistant"](tmp_path / "ha_cfg")
    entry = ha_env["ConfigEntry"](
        data={
            const_mod.CONF_ENABLED_MERCHANTS: ["exito"],
            const_mod.CONF_POSTAL_CODE: "050021",
            const_mod.CONF_CITY: "Medellín",
        }
    )
    adapter = _ControllableAdapter(id="exito", offers=[], shipping_fee=0, min_order=0)
    coord = coord_mod.GroceryHubCoordinator(
        hass,
        entry,
        adapters={"exito": adapter},
        now_wall=lambda: _NOW,
    )
    entry.runtime_data = coord
    hass.config_entries.add_entry(entry)

    await coord.async_initialize()
    assert coord.login_guard.is_locked("exito")
    assert (const_mod.DOMAIN, f"{const_mod.ISSUE_AUTH_FAILED_PREFIX}exito") in ha_env[
        "created_issues"
    ]

    snapshot = coord._build_coordinator_data().merchants["exito"]
    assert snapshot.status == "auth_failed"
    assert snapshot.login_locked is True
    assert snapshot.lock_reason == "max_consecutive_failures"

    # An anonymous canary can pass while login is locked: it must not clear the issue.
    results = await coord.async_run_canaries(["exito"])
    assert results["exito"]["status"] == "auth_failed"
    assert coord.login_guard.is_locked("exito")
    assert (const_mod.DOMAIN, f"{const_mod.ISSUE_AUTH_FAILED_PREFIX}exito") in ha_env[
        "created_issues"
    ]

    await services_mod.async_setup_services(hass)
    reset = await hass.services.async_call(
        const_mod.DOMAIN,
        const_mod.SERVICE_RESET_LOGIN_LOCKOUT,
        {"merchant_id": "exito"},
        return_response=True,
    )
    assert reset["cleared"] == ["exito"]
    assert not coord.login_guard.is_locked("exito")
    assert ha_env["storage_data"][f"{const_mod.DOMAIN}.login_guard"]["merchants"] == {}
    assert coord._build_coordinator_data().merchants["exito"].login_locked is False

    await services_mod.async_unload_services(hass)
    await coord.async_shutdown()


async def test_coordinator_wiring_canaries_repairs_nightly_refresh_and_services(
    ha_env: dict[str, Any],
    tmp_path: Path,
) -> None:
    coord_mod = importlib.import_module("custom_components.grocery_hub.coordinator")
    services_mod = importlib.import_module("custom_components.grocery_hub.services")
    const_mod = importlib.import_module("custom_components.grocery_hub.const")

    hass = ha_env["HomeAssistant"](tmp_path / "ha_cfg")
    entry = ha_env["ConfigEntry"](
        data={
            const_mod.CONF_ENABLED_MERCHANTS: ["exito", "d1"],
            const_mod.CONF_POSTAL_CODE: "050021",
            const_mod.CONF_CITY: "Medellín",
            const_mod.CONF_GROCY_URL: "http://a0d7b954-grocy",
            const_mod.CONF_GROCY_API_KEY: "grocy-secret",
            const_mod.CONF_MAX_MERCHANTS: 2,
        }
    )

    fresh_ts = datetime(2026, 12, 2, 7, 0, tzinfo=UTC)
    exito_offers = [
        Offer(
            merchant_id="exito",
            sku="EX-1001",
            ean="7702001053216",
            name="Leche Alquería Deslactosada 1L",
            brand="Alquería",
            pack_qty=1.0,
            pack_unit="L",
            price=500_000,
            observed_at=fresh_ts,
            seller="1",
        )
    ]
    d1_offers = [
        Offer(
            merchant_id="d1",
            sku="D1-2001",
            ean="7702001053216",
            name="Leche Alquería Deslactosada 1L",
            brand="Alquería",
            pack_qty=1.0,
            pack_unit="L",
            price=480_000,
            observed_at=fresh_ts,
            seller="1",
        )
    ]
    exito_orders = [
        Order(
            merchant_id="exito",
            external_id="ORD-1",
            placed_at=_NOW,
            total=1_000_000,
            lines=(
                OrderLine(
                    sku="EX-1001",
                    ean="7702001053216",
                    name="Leche Alquería Deslactosada 1L",
                    qty=2,
                    unit_price=500_000,
                    line_total=1_000_000,
                    seller="1",
                ),
            ),
        )
    ]
    exito_adapter = _ControllableAdapter(
        id="exito",
        offers=exito_offers,
        orders=exito_orders,
        shipping_fee=500_000,
        min_order=500_000,
    )
    d1_adapter = _ControllableAdapter(
        id="d1",
        offers=d1_offers,
        shipping_fee=0,
        min_order=0,
    )

    bogota_day = datetime(2026, 12, 2, 19, 0, tzinfo=UTC)  # 14:00 Bogota (outside 01-05)
    current_clock = [bogota_day]

    grocy_client = GrocyClient(
        base_url="http://a0d7b954-grocy",
        api_key=RedactedSecret("grocy-secret"),
        transport=_FakeGrocyTransport(),
    )
    coord = coord_mod.GroceryHubCoordinator(
        hass,
        entry,
        adapters={"exito": exito_adapter, "d1": d1_adapter},
        grocy_client=grocy_client,
        now_wall=lambda: current_clock[0],
    )
    entry.runtime_data = coord
    hass.config_entries.add_entry(entry)

    await coord.async_initialize()
    assert "_init_storage_and_secrets_sync" in hass.executor_calls

    await services_mod.async_setup_services(hass)
    registered = set(hass.services.registered_services(const_mod.DOMAIN))
    assert registered == set(const_mod.ALL_SERVICES)
    assert "place_order" not in registered

    # Outside nightly window -> refresh_prices(force=False) skips politely
    skipped = await hass.services.async_call(
        const_mod.DOMAIN,
        const_mod.SERVICE_REFRESH_PRICES,
        {"force": False},
        return_response=True,
    )
    assert skipped["skipped"] is True

    # Inside 01:00-05:00 America/Bogota -> nightly update runs automatically
    current_clock[0] = datetime(2026, 12, 2, 2, 30, tzinfo=ZoneInfo("America/Bogota")).astimezone(
        UTC
    )
    data = await coord._async_update_data()
    assert data.in_refresh_window is True
    assert data.grocy_products_count == 1
    assert coord.get_product_names() == {10: "Leche Alquería Deslactosada 1L"}
    canary_statuses = coord.get_canary_statuses()
    assert canary_statuses["exito"]["ok"] is True
    assert canary_statuses["d1"]["ok"] is True

    # Repairs issue creation & clearing on AuthError and SchemaDrift
    exito_adapter.canary_exception = AuthError(
        "token expired", merchant_id="exito", needs_owner_action=True
    )
    d1_adapter.canary_exception = SchemaDrift("search missing price", merchant_id="d1")

    await coord.async_run_canaries()
    assert (const_mod.DOMAIN, "auth_failed_exito") in ha_env["created_issues"]
    assert (const_mod.DOMAIN, "schema_drift_d1") in ha_env["created_issues"]
    assert any(ev[0] == const_mod.EVENT_ERROR for ev in hass.bus.events)

    # Recovering clears repair issues
    exito_adapter.canary_exception = None
    d1_adapter.canary_exception = None
    await coord.async_run_canaries()
    assert (const_mod.DOMAIN, "auth_failed_exito") not in ha_env["created_issues"]
    assert (const_mod.DOMAIN, "schema_drift_d1") not in ha_env["created_issues"]

    # quote_list service (using Grocy shopping list) fires EVENT_QUOTE_READY without touching carts
    quote_resp = await hass.services.async_call(
        const_mod.DOMAIN,
        const_mod.SERVICE_QUOTE_LIST,
        {"use_grocy_shopping_list": True},
        return_response=True,
    )
    plan = quote_resp["plan"]
    assert plan["total"] == 960_000, quote_resp  # D1 cheaper (2 * 480_000 + 0 shipping)
    assert any(ev[0] == const_mod.EVENT_QUOTE_READY for ev in hass.bus.events)
    assert compute_basket_hash(coord._last_quote_result.plan.per_merchant) == plan["basket_hash"]

    # set_cart_policy + populate_carts gated by INV-2 dual approval
    await hass.services.async_call(
        const_mod.DOMAIN,
        const_mod.SERVICE_SET_CART_POLICY,
        {"merchant_id": "d1", "policy": "include"},
        return_response=True,
    )
    cart_resp = await hass.services.async_call(
        const_mod.DOMAIN,
        const_mod.SERVICE_POPULATE_CARTS,
        {
            "quote_id": plan["quote_id"],
            "basket_hash": plan["basket_hash"],
            "max_total": plan["max_total"],
            "approved": True,
        },
        return_response=True,
    )
    assert cart_resp["carts"]["d1"]["items"][0]["sku"] == "D1-2001"

    # resolve_mapping supports both {sku, active} and WP8 panel {sku_id, decision}
    map_resp = await hass.services.async_call(
        const_mod.DOMAIN,
        const_mod.SERVICE_RESOLVE_MAPPING,
        {
            "grocy_product_id": 10,
            "merchant_id": "d1",
            "sku": "D1-2001",
            "active": True,
            "level": "exact_sku",
        },
        return_response=True,
    )
    assert map_resp["active"] is True
    resolved_sku_id = map_resp["sku_id"]

    panel_reject = await hass.services.async_call(
        const_mod.DOMAIN,
        const_mod.SERVICE_RESOLVE_MAPPING,
        {
            "grocy_product_id": 10,
            "merchant_id": "d1",
            "sku_id": resolved_sku_id,
            "decision": "reject",
        },
        return_response=True,
    )
    assert panel_reject["active"] is False
    assert panel_reject["sku"] == "D1-2001"

    panel_confirm = await hass.services.async_call(
        const_mod.DOMAIN,
        const_mod.SERVICE_RESOLVE_MAPPING,
        {
            "grocy_product_id": 10,
            "merchant_id": "d1",
            "sku_id": resolved_sku_id,
            "decision": "confirm",
        },
        return_response=True,
    )
    assert panel_confirm["active"] is True

    import voluptuous as vol

    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            const_mod.DOMAIN,
            const_mod.SERVICE_RESOLVE_MAPPING,
            {"grocy_product_id": 10, "merchant_id": "d1", "decision": "confirm"},
            return_response=True,
        )

    # build_address_from_config falls back to dane_code when postal_code is empty
    addr_dane = coord_mod.build_address_from_config(
        {const_mod.CONF_POSTAL_CODE: "", const_mod.CONF_DANE_CODE: "05001"}
    )
    assert addr_dane.postal_code == "05001"

    # _TrackedDialogChannel cleans up pending_questions on exception
    async def _raise_dialog(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("dialog channel down")

    orig_ask = coord.dialog._inner.ask_choice
    coord.dialog._inner.ask_choice = _raise_dialog
    with pytest.raises(RuntimeError, match="dialog channel down"):
        await coord.dialog.ask_choice("q-err", "Pick?", [], 10, None)
    assert "q-err" not in coord.pending_questions
    coord.dialog._inner.ask_choice = orig_ask

    orders_resp = await hass.services.async_call(
        const_mod.DOMAIN,
        const_mod.SERVICE_IMPORT_ORDERS,
        {"merchants": ["exito"], "bootstrap_mappings": True},
        return_response=True,
    )
    assert orders_resp["imported_orders"] == 1

    # Verify set_cart_policy replace requires confirmed_replace for non-empty cart
    await d1_adapter.restore_cart(
        CartSnapshot(
            merchant_id="d1",
            captured_at=_NOW,
            items=(
                CartItem(
                    sku="OLD-1",
                    name="Old Item",
                    qty=1,
                    unit_price=100_000,
                    line_total=100_000,
                ),
            ),
            subtotal=100_000,
        )
    )
    # INV-2 rejections reach the UI as a validation error, not a bare ValueError.
    with pytest.raises(ha_env["ServiceValidationError"], match="confirmed_replace"):
        await hass.services.async_call(
            const_mod.DOMAIN,
            const_mod.SERVICE_SET_CART_POLICY,
            {"merchant_id": "d1", "policy": "replace", "confirmed_replace": False},
            return_response=True,
        )

    await services_mod.async_unload_services(hass)
    assert hass.services.registered_services(const_mod.DOMAIN) == []
    await coord.async_shutdown()


async def test_integration_setup_and_unload_registers_panel(
    ha_env: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    init_mod = importlib.import_module("custom_components.grocery_hub.__init__")
    coord_mod = importlib.import_module("custom_components.grocery_hub.coordinator")
    const_mod = importlib.import_module("custom_components.grocery_hub.const")
    base_coord_cls: type[Any] = coord_mod.GroceryHubCoordinator

    # Patch GroceryHubCoordinator in coordinator module so setup_entry runs cleanly offline
    class _OfflineCoordinator(base_coord_cls):  # type: ignore[misc]
        def __init__(self, hass: Any, entry: Any) -> None:
            super().__init__(
                hass,
                entry,
                adapters={"exito": MockMerchantAdapter(id="exito")},
                now_wall=lambda: _NOW,
            )

        async def _async_update_data(self) -> Any:
            await self.async_initialize()
            return self._build_coordinator_data()

    monkeypatch.setattr(coord_mod, "GroceryHubCoordinator", _OfflineCoordinator)

    hass = ha_env["HomeAssistant"](tmp_path / "ha_cfg")
    entry = ha_env["ConfigEntry"](
        entry_id="entry-panel-1",
        data={const_mod.CONF_ENABLED_MERCHANTS: ["exito"]},
    )
    hass.config_entries.add_entry(entry)

    assert await init_mod.async_setup_entry(hass, entry) is True
    assert entry.runtime_data is not None
    assert len(ha_env["panel_calls"]) == 1
    assert hass.config_entries.forwarded == [("entry-panel-1", tuple(const_mod.PLATFORMS))]

    assert await init_mod.async_unload_entry(hass, entry) is True
    assert ha_env["panel_removed"] == ["grocery_hub"]


async def test_approve_plan_restore_cart_non_sticky_policy_and_secret_redaction(
    ha_env: dict[str, Any],
    tmp_path: Path,
) -> None:
    coord_mod = importlib.import_module("custom_components.grocery_hub.coordinator")
    services_mod = importlib.import_module("custom_components.grocery_hub.services")
    const_mod = importlib.import_module("custom_components.grocery_hub.const")

    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    (secrets_dir / "exito.json").write_text(
        json.dumps(
            {
                "code_webhook_url": "http://192.168.1.211:5678/webhook/test",
                "code_webhook_token": "webhook-secret-token-999",
                "access_key_login": "owner@example.com",
            }
        ),
        encoding="utf-8",
    )
    (secrets_dir / "d1.json").write_text(
        json.dumps({"email": "d1user@example.com", "password": "d1-secret-password"}),
        encoding="utf-8",
    )

    hass = ha_env["HomeAssistant"](tmp_path / "ha_cfg")
    entry = ha_env["ConfigEntry"](
        data={
            const_mod.CONF_ENABLED_MERCHANTS: ["exito", "d1"],
            const_mod.CONF_SECRETS_DIR: str(secrets_dir),
            const_mod.CONF_POSTAL_CODE: "050021",
            const_mod.CONF_CITY: "Medellín",
        }
    )
    d1_adapter = MockMerchantAdapter(
        id="d1",
        offers=[
            Offer(
                merchant_id="d1",
                sku="D1-2001",
                name="Leche Deslactosada 1L",
                price=450_000,
                observed_at=_NOW,
            )
        ],
        shipping_fee=0,
        min_order=0,
    )
    coord = coord_mod.GroceryHubCoordinator(
        hass,
        entry,
        adapters={"d1": d1_adapter},
        dialog_channel=MockDialogChannel(),
        now_wall=lambda: _NOW,
    )
    entry.runtime_data = coord
    hass.config_entries.add_entry(entry)
    await coord.async_initialize()
    await services_mod.async_setup_services(hass)

    # exito.json and d1.json secrets are scrubbed automatically.
    scrubbed = coord._scrub(
        "token=webhook-secret-token-999 pass=d1-secret-password user=d1user@example.com"
    )
    assert "webhook-secret-token-999" not in scrubbed
    assert "d1-secret-password" not in scrubbed
    assert "d1user@example.com" not in scrubbed

    # Preselected unquoted policy applies to the next quote ONLY (not sticky).
    await hass.services.async_call(
        const_mod.DOMAIN,
        const_mod.SERVICE_SET_CART_POLICY,
        {"merchant_id": "d1", "policy": "include"},
        return_response=True,
    )
    quote_resp = await hass.services.async_call(
        const_mod.DOMAIN,
        const_mod.SERVICE_QUOTE_LIST,
        {"items": "1 leche deslactosada 1L", "use_grocy_shopping_list": False},
        return_response=True,
    )
    assert coord._preselected_policies == {}
    plan = quote_resp["plan"]

    # Separate approve_plan service persists approval, so populate_carts works without inline args,
    # even if _last_quote_result was cleared (simulating HA restart).
    approval_resp = await hass.services.async_call(
        const_mod.DOMAIN,
        const_mod.SERVICE_APPROVE_PLAN,
        {
            "quote_id": plan["quote_id"],
            "basket_hash": plan["basket_hash"],
            "max_total": plan["max_total"],
            "approved": True,
        },
        return_response=True,
    )
    assert approval_resp["approved"] is True
    coord._last_quote_result = None

    pop_resp = await hass.services.async_call(
        const_mod.DOMAIN,
        const_mod.SERVICE_POPULATE_CARTS,
        {"quote_id": plan["quote_id"]},
        return_response=True,
    )
    assert pop_resp["carts"]["d1"]["items"][0]["sku"] == "D1-2001"
    assert any(ev[0] == const_mod.EVENT_CART_POPULATED for ev in hass.bus.events)

    restored = await hass.services.async_call(
        const_mod.DOMAIN,
        const_mod.SERVICE_RESTORE_CART,
        {"merchant_id": "d1"},
        return_response=True,
    )
    assert restored["items"] == []

    await services_mod.async_unload_services(hass)
    await coord.async_shutdown()


async def test_persisted_seen_message_ids_and_default_adapter_secret_wiring(
    ha_env: dict[str, Any],
    tmp_path: Path,
) -> None:
    coord_mod = importlib.import_module("custom_components.grocery_hub.coordinator")
    const_mod = importlib.import_module("custom_components.grocery_hub.const")

    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    (secrets_dir / "exito.json").write_text(
        json.dumps(
            {
                "code_webhook_url": "http://192.168.1.211:5678/webhook/test",
                "code_webhook_token": "webhook-secret-token-123",
                "access_key_login": "owner@example.com",
            }
        ),
        encoding="utf-8",
    )
    (secrets_dir / "d1.json").write_text(
        json.dumps({"email": "d1user@example.com", "password": "d1-secret-password"}),
        encoding="utf-8",
    )
    (secrets_dir / "vaquita.json").write_text(
        json.dumps({"email": "vaq@example.com", "password": "vaq-secret-password"}),
        encoding="utf-8",
    )

    ha_env["storage_data"][f"{const_mod.DOMAIN}.login_guard"] = {
        "merchants": {},
        "seen_message_ids": ["msg-persisted-1"],
    }

    hass = ha_env["HomeAssistant"](tmp_path / "ha_cfg")
    entry = ha_env["ConfigEntry"](
        data={
            const_mod.CONF_ENABLED_MERCHANTS: ["exito", "d1", "vaquita"],
            const_mod.CONF_SECRETS_DIR: str(secrets_dir),
            const_mod.CONF_POSTAL_CODE: "050021",
        }
    )
    coord = coord_mod.GroceryHubCoordinator(hass, entry, now_wall=lambda: _NOW)
    await coord.async_initialize()

    assert coord._exito_code_provider is not None
    assert coord._exito_code_provider.export_seen_message_ids() == ["msg-persisted-1"]
    coord._exito_code_provider._remember_message_id("msg-persisted-2")
    assert ha_env["storage_data"][f"{const_mod.DOMAIN}.login_guard"]["seen_message_ids"] == [
        "msg-persisted-1",
        "msg-persisted-2",
    ]
    assert coord.adapters["d1"]._credentials is not None
    assert coord.adapters["d1"]._credentials[0].reveal() == "d1user@example.com"
    assert coord.adapters["vaquita"]._email is not None
    assert coord.adapters["vaquita"]._email.reveal() == "vaq@example.com"
    await coord.async_shutdown()


async def test_import_orders_calls_login_before_get_orders(
    ha_env: dict[str, Any],
    tmp_path: Path,
) -> None:
    coord_mod = importlib.import_module("custom_components.grocery_hub.coordinator")
    const_mod = importlib.import_module("custom_components.grocery_hub.const")

    class _LoginTrackingAdapter(MockMerchantAdapter):
        def __init__(self) -> None:
            super().__init__(id="exito")
            self.calls: list[str] = []

        async def login(self) -> None:
            self.calls.append("login")

        async def get_orders(self, since: Any = None) -> list[Order]:
            del since
            self.calls.append("get_orders")
            assert "login" in self.calls
            return [
                Order(
                    merchant_id="exito",
                    external_id="ORD-LOGIN-1",
                    placed_at=_NOW,
                    total=500_000,
                    lines=(
                        OrderLine(
                            sku="EX-1",
                            name="Leche 1L",
                            qty=1,
                            unit_price=500_000,
                            line_total=500_000,
                        ),
                    ),
                )
            ]

    hass = ha_env["HomeAssistant"](tmp_path / "ha_cfg")
    entry = ha_env["ConfigEntry"](data={const_mod.CONF_ENABLED_MERCHANTS: ["exito"]})
    tracker = _LoginTrackingAdapter()
    coord = coord_mod.GroceryHubCoordinator(
        hass,
        entry,
        adapters={"exito": tracker},
        dialog_channel=MockDialogChannel(),
        now_wall=lambda: _NOW,
    )
    res = await coord.async_import_orders(merchants=["exito"], bootstrap_mappings=False)
    assert tracker.calls == ["login", "get_orders"]
    assert res["imported_orders"] == 1
    assert res["errors"] == {}
    await coord.async_shutdown()


async def test_grocy_pack_name_preserves_qty_and_question_updates_coordinator_data(
    ha_env: dict[str, Any],
    tmp_path: Path,
) -> None:
    """Preserve qty=1 for 'Huevos x15' and refresh sensor data on question lifecycle."""
    coord_mod = importlib.import_module("custom_components.grocery_hub.coordinator")
    const_mod = importlib.import_module("custom_components.grocery_hub.const")

    class _EggsGrocyTransport(_FakeGrocyTransport):
        async def request(
            self,
            method: str,
            url: str,
            *,
            headers: Mapping[str, str] | None = None,
            json_body: Any = None,
        ) -> Any:
            resp = await super().request(method, url, headers=headers, json_body=json_body)
            if url.endswith("/api/objects/products"):
                resp._payload = [
                    {
                        "id": 4,
                        "name": "Huevos x15",
                        "min_stock_amount": 1,
                        "userfields": {},
                    }
                ]
            elif url.endswith("/api/objects/product_barcodes"):
                resp._payload = [{"id": 1, "product_id": 4, "barcode": "7700000000015"}]
            elif url.endswith("/api/objects/shopping_list"):
                resp._payload = [{"id": 1, "product_id": 4, "amount": 1.0, "done": 0}]
            return resp

    exito_adapter = _ControllableAdapter(
        id="exito",
        offers=[
            Offer(
                merchant_id="exito",
                sku="EGG-15",
                ean="7700000000015",
                name="Huevos AAA Kikes (15 und)",
                price=1_090_000,
                observed_at=_NOW,
            )
        ],
        shipping_fee=250_000,
        min_order=0,
    )
    hass = ha_env["HomeAssistant"](tmp_path / "ha_cfg_eggs")
    entry = ha_env["ConfigEntry"](data={const_mod.CONF_ENABLED_MERCHANTS: ["exito"]})
    grocy_client = GrocyClient(
        base_url="http://127.0.0.1:9192",
        api_key=RedactedSecret("grocy-secret"),
        transport=_EggsGrocyTransport(),
    )
    coord = coord_mod.GroceryHubCoordinator(
        hass,
        entry,
        adapters={"exito": exito_adapter},
        grocy_client=grocy_client,
        dialog_channel=MockDialogChannel(),
        now_wall=lambda: _NOW,
    )
    await coord.async_initialize()
    coord.async_set_updated_data(coord._build_coordinator_data())

    # Pending-question start & resolution refresh coordinator data immediately
    coord._on_question_started("q-live", "Confirm SKU?", [])
    assert coord.data is not None
    assert coord.data.pending_questions_count == 1
    coord._on_question_resolved("q-live", None)
    assert coord.data.pending_questions_count == 0

    quote_res = await coord.async_quote_list(use_grocy_shopping_list=True)
    plan_items = quote_res["plan"]["per_merchant"][0]["items"]
    assert len(plan_items) == 1
    assert plan_items[0]["qty"] == 1
    assert plan_items[0]["grocy_product_id"] == 4
    assert quote_res["plan"]["total"] == 1_340_000
    await coord.async_shutdown()


async def test_config_and_options_flow_whatsapp_group_discovery_and_ingest(
    ha_env: dict[str, Any],
    tmp_path: Path,
) -> None:
    """ConfigFlow & OptionsFlow discover groups and coordinator ingests group lists."""
    cfg_mod = importlib.import_module("custom_components.grocery_hub.config_flow")
    coord_mod = importlib.import_module("custom_components.grocery_hub.coordinator")
    const_mod = importlib.import_module("custom_components.grocery_hub.const")
    diag_mod = importlib.import_module("custom_components.grocery_hub.diagnostics")

    hass = ha_env["HomeAssistant"](tmp_path / "ha_wa_flow")
    wa_entry = ha_env["ConfigEntry"](
        entry_id="wa-1",
        domain="whatsapp",
        title="WhatsApp (573125206457)",
        data={"url": "", "session_id": "default"},
    )

    async def _fake_get_groups() -> list[dict[str, Any]]:
        return [
            {"id": "120363555000@g.us", "subject": "Mercado", "participantsCount": 2},
            {"id": "120363111000@g.us", "subject": "Velez", "participantsCount": 4},
        ]

    class _WaRuntime:
        async def get_groups(self) -> list[dict[str, Any]]:
            return await _fake_get_groups()

    wa_entry.runtime_data = _WaRuntime()
    hass.config_entries.add_entry(wa_entry)

    # ConfigFlow discovers groups when account is given without target
    orig_probe = cfg_mod.async_validate_grocy_connection

    async def _ok_probe(*args: Any, **kwargs: Any) -> str | None:
        return None

    cfg_mod.async_validate_grocy_connection = _ok_probe
    try:
        flow2 = cfg_mod.GroceryHubConfigFlow()
        flow2.hass = hass  # type: ignore[attr-defined]
        ch_form = await flow2.async_step_user(
            {
                const_mod.CONF_ENABLED_MERCHANTS: ["exito"],
                const_mod.CONF_GROCY_URL: "http://127.0.0.1:9192",
                const_mod.CONF_GROCY_API_KEY: "grocy-secret",
                const_mod.CONF_WHATSAPP_ACCOUNT: "573125206457",
                const_mod.CONF_WHATSAPP_TARGET: "",
            }
        )
        assert ch_form["step_id"] == "whatsapp_channel"
        addr_form = await flow2.async_step_whatsapp_channel(
            {
                const_mod.CONF_WHATSAPP_TARGET: "120363555000@g.us",
                const_mod.CONF_WHATSAPP_OWNER_NUMBERS: "573001112233",
                const_mod.CONF_WHATSAPP_INGEST_ENABLED: True,
                const_mod.CONF_WHATSAPP_APPROVAL_MODE: "owner_only",
            }
        )
        assert addr_form["step_id"] == "address"
        await flow2.async_step_address({const_mod.CONF_POSTAL_CODE: "050021"})
        created = await flow2.async_step_settings({const_mod.CONF_MAX_MERCHANTS: 2})
        assert created["type"] == "create_entry"
        assert created["data"][const_mod.CONF_WHATSAPP_TARGET] == "120363555000@g.us"
        assert created["data"][const_mod.CONF_WHATSAPP_GROUP_NAME] == "Mercado"

        # OptionsFlow sets Mercado group + updates owner numbers
        entry = ha_env["ConfigEntry"](data=created["data"])
        opt_flow = cfg_mod.GroceryHubConfigFlow.async_get_options_flow(entry)
        opt_flow._bound_config_entry = entry  # type: ignore[attr-defined]
        opt_flow.hass = hass  # type: ignore[attr-defined]
        opt_init = await opt_flow.async_step_init()
        assert opt_init["step_id"] == "init"
    finally:
        cfg_mod.async_validate_grocy_connection = orig_probe

    # Coordinator passive WhatsApp group ingest
    class _HuevosGrocyTransport(_FakeGrocyTransport):
        async def request(
            self,
            method: str,
            url: str,
            *,
            headers: Mapping[str, str] | None = None,
            json_body: Any = None,
        ) -> Any:
            resp = await super().request(method, url, headers=headers, json_body=json_body)
            if url.endswith("/api/objects/products"):
                resp._payload = [
                    {"id": 10, "name": "huevos", "min_stock_amount": 1, "userfields": {}}
                ]
            elif url.endswith("/api/objects/product_barcodes"):
                resp._payload = [{"id": 1, "product_id": 10, "barcode": "7701234567890"}]
            return resp

    hass.services.async_register("whatsapp", "send_message", lambda call: None)
    adapter = _ControllableAdapter(
        id="exito",
        offers=[
            Offer(
                merchant_id="exito",
                sku="HUE-1",
                ean="7701234567890",
                name="Huevos Kikes x15",
                price=1_090_000,
                observed_at=_NOW,
            )
        ],
        shipping_fee=250_000,
        min_order=0,
    )
    ingest_entry = ha_env["ConfigEntry"](
        data={
            const_mod.CONF_ENABLED_MERCHANTS: ["exito"],
            const_mod.CONF_WHATSAPP_TARGET: "120363555000@g.us",
            const_mod.CONF_WHATSAPP_ACCOUNT: "573125206457",
            const_mod.CONF_WHATSAPP_OWNER_NUMBERS: "573001112233",
            const_mod.CONF_WHATSAPP_INGEST_ENABLED: True,
            const_mod.CONF_WHATSAPP_APPROVAL_MODE: "owner_only",
        }
    )
    ingest_grocy = GrocyClient(
        base_url="http://127.0.0.1:9192",
        api_key=RedactedSecret("grocy-secret"),
        transport=_HuevosGrocyTransport(),
    )
    coord = coord_mod.GroceryHubCoordinator(
        hass,
        ingest_entry,
        adapters={"exito": adapter},
        grocy_client=ingest_grocy,
        now_wall=lambda: _NOW,
    )
    ingest_entry.runtime_data = coord
    await coord.async_initialize()
    assert coord._whatsapp_channel is not None
    assert coord._whatsapp_channel._send_schema == "addon_v1"

    # Casual chat -> ignored cleanly
    hass.bus.async_fire(
        "new_whatsapp_message",
        {
            "key": {
                "remoteJid": "120363555000@g.us",
                "fromMe": False,
                "id": "WA-CASUAL-1",
                "participantAlt": "573009998877@s.whatsapp.net",
            },
            "message": {"conversation": "hola"},
        },
    )
    await asyncio.sleep(0.05)
    assert not any(ev[0] == const_mod.EVENT_WHATSAPP_INGEST for ev in hass.bus.events)

    # Shopping list message -> quotes read-only, then prompts owner for plan_approval
    hass.bus.async_fire(
        "new_whatsapp_message",
        {
            "key": {
                "remoteJid": "120363555000@g.us",
                "fromMe": False,
                "id": "WA-LIST-1",
                "participantAlt": "573009998877@s.whatsapp.net",
            },
            "message": {"conversation": "1 huevos"},
        },
    )
    for _ in range(50):
        if any(
            ev[0] == const_mod.EVENT_QUESTION
            and str(ev[1].get("question_id", "")).startswith("plan_approval:")
            for ev in hass.bus.events
        ):
            break
        await asyncio.sleep(0.02)

    assert any(
        ev[0] == const_mod.EVENT_QUESTION
        and str(ev[1].get("question_id", "")).startswith("plan_approval:")
        for ev in hass.bus.events
    )

    # Non-owner approval is ignored, then owner approves
    hass.bus.async_fire(
        "new_whatsapp_message",
        {
            "key": {
                "remoteJid": "120363555000@g.us",
                "fromMe": False,
                "id": "WA-NONOWNER-1",
                "participantAlt": "573009998877@s.whatsapp.net",
            },
            "message": {"conversation": "aprobar"},
        },
    )
    await asyncio.sleep(0.02)
    assert not any(ev[0] == const_mod.EVENT_WHATSAPP_INGEST for ev in hass.bus.events)

    hass.bus.async_fire(
        "new_whatsapp_message",
        {
            "key": {
                "remoteJid": "120363555000@g.us",
                "fromMe": False,
                "id": "WA-OWNER-1",
                "participantAlt": "573001112233@s.whatsapp.net",
            },
            "message": {"conversation": "aprobar"},
        },
    )
    for _ in range(50):
        if any(ev[0] == const_mod.EVENT_WHATSAPP_INGEST for ev in hass.bus.events):
            break
        await asyncio.sleep(0.02)

    ingest_evs = [ev[1] for ev in hass.bus.events if ev[0] == const_mod.EVENT_WHATSAPP_INGEST]
    assert len(ingest_evs) == 1
    assert ingest_evs[0]["approved"] is True
    assert ingest_evs[0]["total"] == 1_340_000
    assert [it.sku for it in (await adapter.read_cart()).items] == ["HUE-1"]
    assert any(ev[0] == const_mod.EVENT_CART_POPULATED for ev in hass.bus.events)
    sent_bodies = [
        str(call[2]["body"].get("text", ""))
        for call in hass.services.calls
        if call[:2] == ("whatsapp", "send_message") and isinstance(call[2].get("body"), dict)
    ]
    assert any("Carrito actualizado" in body and "/checkout/cart/" in body for body in sent_bodies)

    # Diagnostics redacts owner numbers and JIDs
    diag = await diag_mod.async_get_config_entry_diagnostics(hass, ingest_entry)
    diag_txt = json.dumps(diag)
    assert "573001112233" not in diag_txt
    assert "120363555000@g.us" not in diag_txt
    await coord.async_shutdown()


@pytest.mark.asyncio
async def test_whatsapp_callback_markers_auto_account_progress_and_thread_safety(
    ha_env: dict[str, Any],
    tmp_path: Path,
) -> None:
    import threading

    from custom_components.grocery_hub import const as const_mod
    from custom_components.grocery_hub import coordinator as coord_mod
    from custom_components.grocery_hub.core.errors import Unavailable
    from custom_components.grocery_hub.core.grocy_client import GrocyClient

    hass = ha_env["HomeAssistant"](tmp_path)
    hass.loop = asyncio.get_running_loop()
    hass.services.async_register("whatsapp", "send_message", lambda call: None)
    hass.config_entries.add_entry(
        ha_env["ConfigEntry"](
            entry_id="wa-1",
            domain="whatsapp",
            title="WhatsApp (+57 312 520 6457)",
            data={"url": "http://127.0.0.1:8066", "session_id": "default"},
        )
    )

    class _FailingSearchAdapter(_ControllableAdapter):
        async def search(
            self,
            query: str,
            *,
            ean: str | None = None,
            limit: int = 5,
        ) -> list[Offer]:
            raise Unavailable("502 Bad Gateway", merchant_id=self.id)

    d1_adapter = _ControllableAdapter(
        id="d1",
        offers=[
            Offer(
                merchant_id="d1",
                sku="D1-HUE-1",
                name="Huevos",
                price=1_090_000,
                observed_at=_NOW,
            )
        ],
        shipping_fee=200_000,
        min_order=0,
    )
    exito_adapter = _FailingSearchAdapter(id="exito", offers=[], shipping_fee=250_000)

    entry = ha_env["ConfigEntry"](
        data={
            const_mod.CONF_ENABLED_MERCHANTS: ["d1", "exito"],
            const_mod.CONF_WHATSAPP_TARGET: "120363555000@g.us",
            const_mod.CONF_WHATSAPP_ACCOUNT: "",
            const_mod.CONF_WHATSAPP_OWNER_NUMBERS: "573001112233",
            const_mod.CONF_WHATSAPP_INGEST_ENABLED: True,
            const_mod.CONF_WHATSAPP_APPROVAL_MODE: "owner_only",
        }
    )
    class _HuevosTransport(_FakeGrocyTransport):
        async def request(
            self,
            method: str,
            url: str,
            *,
            headers: Mapping[str, str] | None = None,
            json_body: Any = None,
        ) -> Any:
            resp = await super().request(method, url, headers=headers, json_body=json_body)
            if url.endswith("/api/objects/products"):
                resp._payload = [
                    {"id": 10, "name": "huevos", "min_stock_amount": 1, "userfields": {}}
                ]
            elif url.endswith("/api/objects/product_barcodes"):
                resp._payload = []
            return resp

    grocy = GrocyClient(
        base_url="http://127.0.0.1:9192",
        api_key=RedactedSecret("grocy-secret"),
        transport=_HuevosTransport(),
    )
    coord = coord_mod.GroceryHubCoordinator(
        hass,
        entry,
        adapters={"d1": d1_adapter, "exito": exito_adapter},
        grocy_client=grocy,
        now_wall=lambda: _NOW,
    )
    entry.runtime_data = coord
    await coord.async_initialize()

    # Every bus listener registered by the coordinator must have @callback marker
    for event_type in (
        "new_whatsapp_message",
        "whatsapp_message_received",
        "whatsapp_button_pressed",
    ):
        listeners = hass.bus._listeners.get(event_type, [])
        assert listeners
        assert all(getattr(fn, "_hass_callback", False) is True for fn in listeners)

    # Firing from a worker thread must safely schedule onto hass.loop without raising
    def _fire_from_thread() -> None:
        hass.bus.async_fire(
            "new_whatsapp_message",
            {
                "clientId": "573125206457@s.whatsapp.net",
                "key": {
                    "remoteJid": "120363555000@g.us",
                    "fromMe": False,
                    "id": "WA-THREAD-INGEST-1",
                    "participantAlt": "573001112233@s.whatsapp.net",
                },
                "message": {"conversation": "1 huevos"},
            },
        )

    thread = threading.Thread(target=_fire_from_thread)
    thread.start()
    thread.join(timeout=2)

    for _ in range(50):
        if any(
            ev[0] == const_mod.EVENT_QUESTION
            and str(ev[1].get("question_id", "")).startswith("plan_approval:")
            for ev in hass.bus.events
        ):
            break
        await asyncio.sleep(0.02)

    wa_calls = [call[2] for call in hass.services.calls if call[:2] == ("whatsapp", "send_message")]
    assert wa_calls
    assert all(isinstance(c.get("body"), dict) for c in wa_calls)
    bodies = [str(c["body"].get("text", "")) for c in wa_calls]
    assert all(c.get("clientId") == "573125206457@s.whatsapp.net" for c in wa_calls)
    assert any("Recibí 1 artículo(s)" in b for b in bodies)
    assert any("Buscando en Tiendas D1 (1/2)" in b for b in bodies)
    assert any("Buscando en Éxito (2/2)" in b for b in bodies)
    assert any("Éxito falló en búsqueda" in b for b in bodies)
    assert any("Verificando disponibilidad y envío" in b for b in bodies)
    assert any("¿Aprobar este plan de compra" in b for b in bodies)

    # Approve and confirm clean shutdown
    hass.bus.async_fire(
        "new_whatsapp_message",
        {
            "key": {
                "remoteJid": "120363555000@g.us",
                "fromMe": False,
                "id": "WA-THREAD-APPROVE-1",
                "participantAlt": "573001112233@s.whatsapp.net",
            },
            "message": {"conversation": "aprobar"},
        },
    )
    for _ in range(50):
        if any(ev[0] == const_mod.EVENT_WHATSAPP_INGEST for ev in hass.bus.events):
            break
        await asyncio.sleep(0.02)
    approved_bodies = [
        str(call[2]["body"].get("text", ""))
        for call in hass.services.calls
        if call[:2] == ("whatsapp", "send_message") and isinstance(call[2].get("body"), dict)
    ]
    assert any("aprobado" in body for body in approved_bodies)
    await coord.async_shutdown()


@pytest.mark.asyncio
async def test_first_refresh_inside_window_schedules_background_nightly_refresh(
    ha_env: dict[str, Any],
    tmp_path: Path,
) -> None:
    from zoneinfo import ZoneInfo

    from custom_components.grocery_hub import const as const_mod
    from custom_components.grocery_hub import coordinator as coord_mod
    from custom_components.grocery_hub.core.grocy_client import GrocyClient

    hass = ha_env["HomeAssistant"](tmp_path)
    started = asyncio.Event()
    release = asyncio.Event()

    class _SlowCanaryAdapter(_ControllableAdapter):
        async def health_canary(self) -> bool:
            started.set()
            await release.wait()
            return True

    entry = ha_env["ConfigEntry"](
        data={const_mod.CONF_ENABLED_MERCHANTS: ["exito"]}
    )
    grocy = GrocyClient(
        base_url="http://127.0.0.1:9192",
        api_key=RedactedSecret("grocy-secret"),
        transport=_FakeGrocyTransport(),
    )
    in_window_ts = datetime(2026, 12, 4, 1, 15, tzinfo=ZoneInfo("America/Bogota")).astimezone(UTC)
    coord = coord_mod.GroceryHubCoordinator(
        hass,
        entry,
        adapters={"exito": _SlowCanaryAdapter(id="exito")},
        grocy_client=grocy,
        now_wall=lambda: in_window_ts,
    )

    # First refresh must return immediately without awaiting slow nightly refresh
    await asyncio.wait_for(coord.async_config_entry_first_refresh(), timeout=1.0)
    assert coord.data is not None
    assert coord.data.in_refresh_window is True
    assert coord._nightly_refresh_task is not None

    await asyncio.wait_for(started.wait(), timeout=1.0)
    assert not coord._nightly_refresh_task.done()

    # Shutdown cancels the in-flight background nightly task cleanly
    await coord.async_shutdown()
    assert coord._nightly_refresh_task is None


@pytest.mark.asyncio
async def test_coordinator_propagates_group_policy_parent_inheritance_and_unit_prices(
    ha_env: dict[str, Any],
    tmp_path: Path,
) -> None:
    from custom_components.grocery_hub import const as const_mod
    from custom_components.grocery_hub import coordinator as coord_mod
    from custom_components.grocery_hub.core.grocy_client import GrocyClient
    from custom_components.grocery_hub.core.matcher import resolve_brand_policy

    class _GroupAndParentGrocyTransport(_FakeGrocyTransport):
        async def request(
            self,
            method: str,
            url: str,
            *,
            headers: Mapping[str, str] | None = None,
            json_body: Any = None,
        ) -> Any:
            resp = await super().request(method, url, headers=headers, json_body=json_body)
            if url.endswith("/api/objects/product_groups"):
                resp._payload = [
                    {
                        "id": 12,
                        "name": "Aseo Casa",
                        "userfields": {"brand_policy": "brand_agnostic"},
                    }
                ]
            elif url.endswith("/api/objects/products"):
                resp._payload = [
                    {
                        "id": 4,
                        "name": "Huevos x15",
                        "product_group_id": 6,
                        "userfields": {
                            "brand": "Kikes",
                            "size_text": "15 und",
                            "brand_policy": "brand_agnostic",
                            "required_attributes": "AAA",
                            "watch_price": "1",
                        },
                    },
                    {
                        "id": 24,
                        "name": "Huevos Avinal AAA x12",
                        "parent_product_id": 4,
                        "product_group_id": 6,
                        "userfields": {"brand": "Avinal", "product_lock": "type_locked"},
                    },
                    {
                        "id": 62,
                        "name": "Detergente Liquido",
                        "product_group_id": 12,
                        "userfields": {
                            "brand": "Varela",
                            "size_text": "900 ml",
                            "product_lock": "sku_locked",
                        },
                    },
                ]
            elif url.endswith("/api/objects/product_barcodes"):
                resp._payload = []
            return resp

    hass = ha_env["HomeAssistant"](tmp_path)
    entry = ha_env["ConfigEntry"](data={const_mod.CONF_ENABLED_MERCHANTS: ["exito"]})
    grocy = GrocyClient(
        base_url="http://127.0.0.1:9192",
        api_key=RedactedSecret("grocy-secret"),
        transport=_GroupAndParentGrocyTransport(),
    )
    coord = coord_mod.GroceryHubCoordinator(
        hass,
        entry,
        adapters={"exito": _ControllableAdapter(id="exito")},
        grocy_client=grocy,
        now_wall=lambda: _NOW,
    )
    await coord.async_initialize()
    await coord._async_refresh_grocy_catalog()

    matcher_prods = {p.id: p for p in coord._build_matcher_products()}
    assert matcher_prods[4].is_generic_parent is True
    assert resolve_brand_policy(matcher_prods[4]) == "brand_agnostic"
    assert matcher_prods[4].required_attributes == ("aaa",)
    # Child product inherits parent brand_policy, required_attributes, and size_text
    assert matcher_prods[24].parent_product_id == 4
    assert resolve_brand_policy(matcher_prods[24]) == "brand_agnostic"
    assert matcher_prods[24].required_attributes == ("aaa",)
    assert matcher_prods[24].size_text == "15 und"
    assert matcher_prods[24].product_lock == "type_locked"
    # Product group 12 (Aseo Casa) propagates group_brand_policy
    assert matcher_prods[62].category == "Aseo Casa"
    assert matcher_prods[62].group_brand_policy == "brand_agnostic"
    assert resolve_brand_policy(matcher_prods[62]) == "brand_agnostic"
    assert matcher_prods[62].product_lock == "sku_locked"
    await coord.async_shutdown()


@pytest.mark.asyncio
async def test_coordinator_resolves_group_owner_lids_into_whatsapp_channel(
    ha_env: dict[str, Any],
    tmp_path: Path,
) -> None:
    from custom_components.grocery_hub import const as const_mod
    from custom_components.grocery_hub import coordinator as coord_mod
    from custom_components.grocery_hub import whatsapp_bridge as bridge_mod
    from custom_components.grocery_hub.core.whatsapp_groups import WhatsAppGroupDiscoveryClient

    hass = ha_env["HomeAssistant"](tmp_path)

    class _FakeWaConfigEntry:
        domain = "whatsapp"
        entry_id = "wa-1"
        title = "573009998877"
        data: Mapping[str, Any] = {
            "url": "http://localhost:8066",
            "api_key": "wa-secret-token",
            "session_id": "default",
        }
        options: Mapping[str, Any] = {}
        runtime_data = None

    class _FakeGroupInfoClient(WhatsAppGroupDiscoveryClient):
        async def fetch_group_owner_lids(
            self,
            base_url: str,
            group_jid: str,
            *,
            api_key: str | RedactedSecret | None = None,
            session_id: str = "default",
            timeout_s: float = 8.0,
        ) -> list[str]:
            del api_key, timeout_s
            assert base_url == "http://localhost:8066"
            assert group_jid == "120363999000@g.us"
            assert session_id == "default"
            return ["111222333444@lid"]

    hass.config_entries._entries.append(_FakeWaConfigEntry())
    resolved = await bridge_mod.async_resolve_group_owner_lids(
        hass,
        "120363999000@g.us",
        client=_FakeGroupInfoClient(),
    )
    assert resolved == ["111222333444@lid"]

    orig_resolver = coord_mod.async_resolve_group_owner_lids

    async def _patched_resolve(
        h: Any,
        group_jid: str,
        *,
        account_number: str | None = None,
    ) -> list[str]:
        del h, account_number
        return ["111222333444@lid"] if group_jid == "120363999000@g.us" else []

    coord_mod.async_resolve_group_owner_lids = _patched_resolve  # type: ignore[assignment]
    try:
        entry = ha_env["ConfigEntry"](
            data={
                const_mod.CONF_ENABLED_MERCHANTS: ["exito"],
                const_mod.CONF_WHATSAPP_TARGET: "120363999000@g.us",
                const_mod.CONF_WHATSAPP_OWNER_NUMBERS: "573001112233",
                const_mod.CONF_WHATSAPP_APPROVAL_MODE: "owner_only",
            }
        )
        coord = coord_mod.GroceryHubCoordinator(
            hass,
            entry,
            adapters={"exito": _ControllableAdapter(id="exito")},
            now_wall=lambda: _NOW,
        )
        await coord.async_initialize()
        assert coord._whatsapp_channel is not None
        assert "111222333444" in coord._whatsapp_channel._owner_lid_digits_set
        assert any(
            s.reveal() == "111222333444@lid"
            for s in coord.redaction_secrets()
        )
        await coord.async_shutdown()
    finally:
        coord_mod.async_resolve_group_owner_lids = orig_resolver


def test_nfr3_core_still_has_zero_homeassistant_imports() -> None:
    assert verify_no_homeassistant_imports() == []


def test_vtex_build_cart_handoff_url_uses_public_base_url() -> None:
    from custom_components.grocery_hub.core.adapters.base import HttpSessionFactory
    from custom_components.grocery_hub.core.adapters.exito import ExitoAdapter

    class _NoopFactory(HttpSessionFactory):
        async def acquire(self, session_key: str = "default") -> Any:
            raise AssertionError("No HTTP call allowed")

        async def close_all(self) -> None:
            return None

    adapter = ExitoAdapter(_NoopFactory())
    url = adapter.build_cart_handoff_url(
        [
            CartItem(
                sku="1232624",
                name="Huevos AAA",
                qty=1,
                unit_price=1_000_000,
                line_total=1_000_000,
                seller="1",
            ),
            CartItem(
                sku="3140",
                name="Deo Roll",
                qty=2,
                unit_price=1_890_000,
                line_total=3_780_000,
                seller="1",
            ),
        ]
    )
    assert url.startswith("https://www.exito.com/checkout/cart/add?")
    assert "sku=1232624" in url
    assert "sku=3140" in url
    assert "qty=2" in url
    assert "sc=1" in url

