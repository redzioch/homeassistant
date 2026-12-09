from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import TronityEntity
from .const import CONF_DATA_COORDINATOR, CONF_TRACKER, DOMAIN
from .vehicle_state import VehicleStateTracker


BINARY_SENSOR_ENTITIES = [
    BinarySensorEntityDescription(
        key="charging",
        icon="mdi:battery-charging",
    ),
    BinarySensorEntityDescription(
        key="plugged",
        icon="mdi:power-plug",
    ),
]


# Documented by TRONITY but not delivered for the VW ID.4 (December 2026):
# created only when the field is present in the first response.
OPTIONAL_RAW_BINARY_SENSOR_ENTITIES = [
    BinarySensorEntityDescription(key="driving", icon="mdi:car-arrow-right"),
    BinarySensorEntityDescription(key="ignition", icon="mdi:key-variant"),
    BinarySensorEntityDescription(key="ready", icon="mdi:car-electric"),
]


@dataclass(frozen=True, kw_only=True)
class TronityDerivedBinarySensorDescription(BinarySensorEntityDescription):
    """Binary sensor computed by the vehicle state tracker."""

    value_fn: Callable[[VehicleStateTracker], bool | None]
    attrs_fn: Callable[[VehicleStateTracker], dict[str, Any]] | None = None


DERIVED_BINARY_SENSOR_ENTITIES = [
    TronityDerivedBinarySensorDescription(
        key="moving",
        device_class=BinarySensorDeviceClass.MOVING,
        value_fn=lambda tracker: tracker.moving,
        attrs_fn=lambda tracker: {
            "source": "odometer or position changed between the last two TRONITY records",
        },
    ),
    TronityDerivedBinarySensorDescription(
        key="vehicle_on",
        icon="mdi:car-key",
        value_fn=lambda tracker: tracker.vehicle_on,
        attrs_fn=lambda tracker: {
            "source": "parking position withdrawn by the vehicle (learned after the "
            "first drive without position); unknown until learned",
        },
    ),
    TronityDerivedBinarySensorDescription(
        key="data_fresh",
        icon="mdi:database-clock",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda tracker: tracker.data_fresh,
        attrs_fn=lambda tracker: {
            "stale_after_seconds": tracker.config.stale_after,
            "data_age_seconds": round(tracker.data_age)
            if tracker.data_age is not None
            else None,
        },
    ),
]


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the binary sensor platform."""
    coordinator = hass.data[DOMAIN][config_entry.entry_id][CONF_DATA_COORDINATOR]

    entities: list[BinarySensorEntity] = [
        TronityBinarySensorEntity(coordinator, description, config_entry)
        for description in BINARY_SENSOR_ENTITIES
    ]

    first_data = coordinator.data or {}
    entities.extend(
        TronityRawBinarySensorEntity(coordinator, description, config_entry)
        for description in OPTIONAL_RAW_BINARY_SENSOR_ENTITIES
        if description.key in first_data
    )

    tracker = hass.data[DOMAIN][config_entry.entry_id].get(CONF_TRACKER)
    if tracker is not None:
        entities.extend(
            TronityDerivedBinarySensorEntity(coordinator, description, config_entry, tracker)
            for description in DERIVED_BINARY_SENSOR_ENTITIES
        )

    async_add_entities(entities)


class TronityBinarySensorEntity(TronityEntity, BinarySensorEntity):
    """Representation of a Tronity vehicle binary sensor."""

    entity_description: BinarySensorEntityDescription

    def __init__(self, coordinator, description, config_entry: ConfigEntry) -> None:
        """Initialize Tronity binary sensor."""
        super().__init__(coordinator, config_entry)
        self.entity_description = description
        # Keep existing sensor unique_ids untouched and create parallel binary entities.
        self._attr_unique_id = f"{self.vehicle_id}_{description.key}_binary"

    @property
    def name(self) -> str:
        """Return name of the binary sensor."""
        return f"tronity.{self.display_name}.{self.entity_description.key}_binary"

    @property
    def is_on(self) -> bool | None:
        """Return true if the binary sensor is on."""
        value = self.data.get(self.entity_description.key)

        if value is None:
            return None

        if isinstance(value, bool):
            return value

        if isinstance(value, (int, float)):
            return value != 0

        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"true", "1", "yes", "on", "charging", "plugged"}:
                return True
            if normalized in {"false", "0", "no", "off", "not_charging", "unplugged"}:
                return False

        return None


class TronityRawBinarySensorEntity(TronityBinarySensorEntity):
    """Binary sensor for an optional raw API field (no _binary suffix)."""

    def __init__(self, coordinator, description, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator, description, config_entry)
        self._attr_unique_id = f"{self.vehicle_id}_{description.key}"

    @property
    def name(self) -> str:
        return f"tronity.{self.display_name}.{self.entity_description.key}"


class TronityDerivedBinarySensorEntity(TronityEntity, BinarySensorEntity):
    """Binary sensor computed from consecutive TRONITY records."""

    entity_description: TronityDerivedBinarySensorDescription

    def __init__(
        self,
        coordinator,
        description: TronityDerivedBinarySensorDescription,
        config_entry: ConfigEntry,
        tracker: VehicleStateTracker,
    ) -> None:
        super().__init__(coordinator, config_entry)
        self.entity_description = description
        self._tracker = tracker
        self._attr_unique_id = f"{self.vehicle_id}_{description.key}"

    @property
    def name(self) -> str:
        return f"tronity.{self.display_name}.{self.entity_description.key}"

    @property
    def available(self) -> bool:
        return self._tracker.last_api_update is not None

    @property
    def is_on(self) -> bool | None:
        return self.entity_description.value_fn(self._tracker)

    # Changes with every poll: kept out of the recorder.
    _unrecorded_attributes = frozenset({"data_age_seconds", "stale_after_seconds"})

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.attrs_fn is None:
            return None
        return self.entity_description.attrs_fn(self._tracker)
