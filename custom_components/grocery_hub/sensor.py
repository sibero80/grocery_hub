"""Sensor entities for Grocery Hub per-merchant health, quote totals, and questions (§14)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import (  # type: ignore[import-not-found]
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory  # type: ignore[import-not-found]
from homeassistant.helpers.device_registry import DeviceInfo  # type: ignore[import-not-found]
from homeassistant.helpers.update_coordinator import (  # type: ignore[import-not-found]
    CoordinatorEntity,
)

from .const import DOMAIN, MERCHANT_DISPLAY_NAMES
from .coordinator import GroceryHubCoordinator, GroceryHubCoordinatorData
from .core.money import format_cop

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.core import HomeAssistant  # type: ignore[import-not-found]
    from homeassistant.helpers.entity_platform import (  # type: ignore[import-not-found]
        AddEntitiesCallback,
    )

    from .const import GroceryHubConfigEntry

type SensorValue = str | int | float | datetime | None


@dataclass(frozen=True, kw_only=True)
class GroceryHubSensorDescription(SensorEntityDescription):  # type: ignore[misc]
    """Entity description with deterministic value & attribute extractors."""

    value_fn: Callable[[GroceryHubCoordinatorData], SensorValue]
    attrs_fn: Callable[[GroceryHubCoordinatorData], dict[str, Any]] | None = None


def _build_merchant_descriptions(
    merchant_id: str,
) -> tuple[GroceryHubSensorDescription, ...]:
    def _status_val(data: GroceryHubCoordinatorData, mid: str = merchant_id) -> SensorValue:
        snap = data.merchants.get(mid)
        return snap.status if snap is not None else None

    def _status_attrs(data: GroceryHubCoordinatorData, mid: str = merchant_id) -> dict[str, Any]:
        snap = data.merchants.get(mid)
        if snap is None:
            return {}
        return {
            "merchant_id": mid,
            "canary_ok": snap.canary_ok,
            "last_error": snap.last_error,
            "capabilities": snap.capabilities,
            "login_locked": snap.login_locked,
            "lock_reason": snap.lock_reason,
        }

    def _last_success_val(
        data: GroceryHubCoordinatorData, mid: str = merchant_id
    ) -> SensorValue:
        snap = data.merchants.get(mid)
        return snap.last_success if snap is not None else None

    def _circuit_val(data: GroceryHubCoordinatorData, mid: str = merchant_id) -> SensorValue:
        snap = data.merchants.get(mid)
        return snap.circuit_state if snap is not None else None

    def _budget_val(data: GroceryHubCoordinatorData, mid: str = merchant_id) -> SensorValue:
        snap = data.merchants.get(mid)
        return snap.daily_budget_used if snap is not None else None

    def _budget_attrs(data: GroceryHubCoordinatorData, mid: str = merchant_id) -> dict[str, Any]:
        snap = data.merchants.get(mid)
        if snap is None:
            return {}
        return {
            "daily_cap": snap.daily_cap,
            "daily_remaining": max(0, snap.daily_cap - snap.daily_budget_used),
        }

    return (
        GroceryHubSensorDescription(
            key=f"{merchant_id}_status",
            translation_key=f"{merchant_id}_status",
            icon="mdi:store-check-outline",
            value_fn=_status_val,
            attrs_fn=_status_attrs,
        ),
        GroceryHubSensorDescription(
            key=f"{merchant_id}_last_success",
            translation_key=f"{merchant_id}_last_success",
            device_class=SensorDeviceClass.TIMESTAMP,
            entity_category=EntityCategory.DIAGNOSTIC,
            value_fn=_last_success_val,
        ),
        GroceryHubSensorDescription(
            key=f"{merchant_id}_circuit_state",
            translation_key=f"{merchant_id}_circuit_state",
            entity_category=EntityCategory.DIAGNOSTIC,
            icon="mdi:electric-switch",
            value_fn=_circuit_val,
        ),
        GroceryHubSensorDescription(
            key=f"{merchant_id}_daily_budget_used",
            translation_key=f"{merchant_id}_daily_budget_used",
            entity_category=EntityCategory.DIAGNOSTIC,
            native_unit_of_measurement="requests",
            icon="mdi:counter",
            value_fn=_budget_val,
            attrs_fn=_budget_attrs,
        ),
    )


def _last_quote_total_value(data: GroceryHubCoordinatorData) -> SensorValue:
    if data.last_quote_total is None:
        return None
    return round(data.last_quote_total / 100.0, 2)


def _last_quote_total_attrs(data: GroceryHubCoordinatorData) -> dict[str, Any]:
    return {
        "quote_id": data.last_quote_id,
        "total_centavos": data.last_quote_total,
        "formatted_cop": format_cop(data.last_quote_total)
        if data.last_quote_total is not None
        else None,
    }


def _pending_questions_value(data: GroceryHubCoordinatorData) -> SensorValue:
    return data.pending_questions_count


GLOBAL_SENSOR_DESCRIPTIONS: tuple[GroceryHubSensorDescription, ...] = (
    GroceryHubSensorDescription(
        key="last_quote_total",
        translation_key="last_quote_total",
        native_unit_of_measurement="COP",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        icon="mdi:cash-multiple",
        value_fn=_last_quote_total_value,
        attrs_fn=_last_quote_total_attrs,
    ),
    GroceryHubSensorDescription(
        key="pending_questions",
        translation_key="pending_questions",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:comment-question-outline",
        value_fn=_pending_questions_value,
    ),
)


def build_sensor_descriptions(
    enabled_merchants: tuple[str, ...],
) -> tuple[GroceryHubSensorDescription, ...]:
    """Build ordered tuple of sensor descriptions for enabled merchants and global sensors."""
    descriptions: list[GroceryHubSensorDescription] = []
    for merchant_id in enabled_merchants:
        descriptions.extend(_build_merchant_descriptions(merchant_id))
    descriptions.extend(GLOBAL_SENSOR_DESCRIPTIONS)
    return tuple(descriptions)


class GroceryHubSensor(CoordinatorEntity[GroceryHubCoordinator], SensorEntity):  # type: ignore[misc]
    """Coordinator-backed sensor entity for Grocery Hub."""

    _attr_has_entity_name = True
    entity_description: GroceryHubSensorDescription

    def __init__(
        self,
        coordinator: GroceryHubCoordinator,
        description: GroceryHubSensorDescription,
        entry: GroceryHubConfigEntry,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title or "Grocery Hub",
            manufacturer="Grocery Hub",
            model="Colombian Grocery Optimizer",
        )

    @property
    def native_value(self) -> SensorValue:
        """Return current sensor value derived from coordinator data."""
        if self.coordinator.data is None:
            return None
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return optional scrubbed sensor attributes."""
        if self.coordinator.data is None:
            return None
        if self.entity_description.key == "pending_questions":
            return {
                "question_ids": sorted(self.coordinator.pending_questions.keys()),
                "in_refresh_window": self.coordinator.data.in_refresh_window,
                "grocy_products_count": self.coordinator.data.grocy_products_count,
            }
        if self.entity_description.attrs_fn is not None:
            return self.entity_description.attrs_fn(self.coordinator.data)
        return None


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001
    entry: GroceryHubConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Grocery Hub sensor entities from a config entry."""
    coordinator = entry.runtime_data
    descriptions = build_sensor_descriptions(coordinator.enabled_merchants)
    entities = [
        GroceryHubSensor(coordinator, description, entry)
        for description in descriptions
    ]
    async_add_entities(entities)


__all__ = [
    "GLOBAL_SENSOR_DESCRIPTIONS",
    "MERCHANT_DISPLAY_NAMES",
    "GroceryHubSensor",
    "GroceryHubSensorDescription",
    "async_setup_entry",
    "build_sensor_descriptions",
]
