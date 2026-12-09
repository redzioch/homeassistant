from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.const import EntityCategory, UnitOfPower, UnitOfSpeed, UnitOfTime
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.components.sensor import (
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
    SensorDeviceClass,
)
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.typing import StateType

from . import TronityEntity
from .const import DOMAIN, CONF_DATA_COORDINATOR, CONF_TRACKER
from .vehicle_state import TRIP_KEYS, VEHICLE_STATES, VehicleStateTracker, to_float


SENSOR_ENTITIES = [
    SensorEntityDescription(
        key="odometer",
        icon="mdi:speedometer",
        device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement="km",
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    SensorEntityDescription(
        key="range",
        icon="mdi:ev-station",
        device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement="km",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="level",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement="%",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="charging",
        icon="mdi:battery-charging",
    ),
    SensorEntityDescription(
        key="plugged",
        icon="mdi:power-plug",
        device_class=SensorDeviceClass.ENUM,
        options=[False, True],
    ),
    SensorEntityDescription(
        key="chargerPower",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement="kW",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="chargeRemainingTime",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement="s",
        state_class=SensorStateClass.MEASUREMENT,
    ),
]


# Raw API fields that TRONITY documents but does not deliver for every brand
# (not for the VW ID.4 tested in December 2026). An entity is created only when
# the field is present in the first response, so no entity shows a made-up value.
OPTIONAL_RAW_SENSOR_ENTITIES = [
    SensorEntityDescription(
        key="speed",
        icon="mdi:speedometer",
        device_class=SensorDeviceClass.SPEED,
        native_unit_of_measurement=UnitOfSpeed.KILOMETERS_PER_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="power",
        icon="mdi:engine",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="gear",
        icon="mdi:car-shift-pattern",
    ),
    SensorEntityDescription(
        key="consumption",
        icon="mdi:lightning-bolt",
        state_class=SensorStateClass.MEASUREMENT,
    ),
]


@dataclass(frozen=True, kw_only=True)
class TronityDerivedSensorDescription(SensorEntityDescription):
    """Sensor computed by the vehicle state tracker."""

    value_fn: Callable[[VehicleStateTracker], Any]
    attrs_fn: Callable[[VehicleStateTracker], dict[str, Any]] | None = None


DERIVED_SENSOR_ENTITIES = [
    TronityDerivedSensorDescription(
        key="vehicle_state",
        translation_key="vehicle_state",
        icon="mdi:car-info",
        device_class=SensorDeviceClass.ENUM,
        options=VEHICLE_STATES,
        value_fn=lambda tracker: tracker.state,
        attrs_fn=lambda tracker: tracker.attributes(),
    ),
    TronityDerivedSensorDescription(
        key="average_speed",
        icon="mdi:speedometer-medium",
        device_class=SensorDeviceClass.SPEED,
        native_unit_of_measurement=UnitOfSpeed.KILOMETERS_PER_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda tracker: tracker.last_interval.average_speed_kmh
        if tracker.last_interval
        else None,
        attrs_fn=lambda tracker: {
            "source": "average over the last interval between two TRONITY records",
            "interval_seconds": tracker.last_interval.seconds
            if tracker.last_interval
            else None,
        },
    ),
    TronityDerivedSensorDescription(
        key="last_trip",
        icon="mdi:map-marker-path",
        device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement="km",
        suggested_display_precision=0,
        value_fn=lambda tracker: tracker.last_trip.get("distance_km")
        if tracker.last_trip
        else None,
        attrs_fn=lambda tracker: {
            **(tracker.last_trip or {}),
            "source": "trip derived from TRONITY records, times accurate to one record interval",
        },
    ),
    TronityDerivedSensorDescription(
        key="last_record_timestamp",
        icon="mdi:clock-check-outline",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda tracker: tracker.last_record_time,
    ),
    TronityDerivedSensorDescription(
        key="vehicle_last_update",
        icon="mdi:car-clock",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda tracker: tracker.vehicle_time,
        attrs_fn=lambda tracker: {
            "source": "lastUpdate of /v1/vehicles/{id}/charge: time of the car's own data",
        },
    ),
    TronityDerivedSensorDescription(
        key="last_api_update",
        icon="mdi:cloud-download-outline",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda tracker: tracker.last_api_update,
    ),
    TronityDerivedSensorDescription(
        key="data_age",
        icon="mdi:timer-sand",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda tracker: round(tracker.data_age)
        if tracker.data_age is not None
        else None,
        attrs_fn=lambda tracker: {
            "note": "age of the last TRONITY record when Home Assistant last polled",
            "record_cadence_seconds": tracker.cadence,
        },
    ),
]


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the sensor platform."""
    coordinator = hass.data[DOMAIN][config_entry.entry_id][CONF_DATA_COORDINATOR]

    entities: list[SensorEntity] = [DisplayName(coordinator, config_entry)]

    for description in SENSOR_ENTITIES:
        entities.append(TronitySensorEntity(coordinator, description, config_entry))

    first_data = coordinator.data or {}
    for description in OPTIONAL_RAW_SENSOR_ENTITIES:
        if description.key in first_data:
            entities.append(TronitySensorEntity(coordinator, description, config_entry))

    tracker = hass.data[DOMAIN][config_entry.entry_id].get(CONF_TRACKER)
    if tracker is not None:
        for description in DERIVED_SENSOR_ENTITIES:
            entity_class = RESTORING_SENSOR_CLASSES.get(
                description.key, TronityDerivedSensorEntity
            )
            entities.append(entity_class(coordinator, description, config_entry, tracker))

    async_add_entities(entities)


class TronitySensorEntity(SensorEntity, TronityEntity):
    """Representation of a Tronity vehicle sensor."""

    entity_description: SensorEntityDescription

    def __init__(self, coordinator, description, config_entry: ConfigEntry) -> None:
        """Initialize Tronity sensor."""
        super().__init__(coordinator, config_entry)
        self.entity_description = description
        self._attr_unique_id = f"{self.vehicle_id}_{description.key}"

    @property
    def name(self) -> str:
        """Return name of the sensor."""
        return f"tronity.{self.display_name}.{self.entity_description.key}"

    @property
    def native_value(self) -> StateType:
        """Return the state of the sensor."""
        return self.data.get(self.entity_description.key)


class DisplayName(SensorEntity, TronityEntity):
    """Fetch display name."""

    entity_description: SensorEntityDescription

    def __init__(self, coordinator, config_entry: ConfigEntry) -> None:
        """Initialize Tronity sensor."""
        super().__init__(coordinator, config_entry)
        self._attr_unique_id = f"{self.vehicle_id}_display_name"
        self._attr_icon = "mdi:car"

    @property
    def name(self) -> str:
        """Return name of the sensor."""
        return "tronity.display_name"

    @property
    def native_value(self) -> StateType:
        """Return the state of the sensor."""
        return self.display_name


class TronityDerivedSensorEntity(SensorEntity, TronityEntity):
    """Sensor computed from consecutive TRONITY records."""

    entity_description: TronityDerivedSensorDescription

    def __init__(
        self,
        coordinator,
        description: TronityDerivedSensorDescription,
        config_entry: ConfigEntry,
        tracker: VehicleStateTracker,
    ) -> None:
        super().__init__(coordinator, config_entry)
        self.entity_description = description
        self._tracker = tracker
        self._attr_unique_id = f"{self.vehicle_id}_{description.key}"

    @property
    def name(self) -> str:
        """Return name of the sensor (same pattern as the original sensors)."""
        return f"tronity.{self.display_name}.{self.entity_description.key}"

    @property
    def available(self) -> bool:
        """Stay available after failed polls: the tracker reports stale data itself."""
        return self._tracker.last_api_update is not None

    @property
    def native_value(self) -> StateType:
        return self.entity_description.value_fn(self._tracker)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.attrs_fn is None:
            return None
        return self.entity_description.attrs_fn(self._tracker)


class TronityVehicleStateSensorEntity(TronityDerivedSensorEntity, RestoreEntity):
    """Vehicle state that resumes an open trip after a Home Assistant restart."""

    # Change with every poll: kept out of the recorder (restore does not use it).
    _unrecorded_attributes = frozenset(
        {
            "source",
            "data_age_seconds",
            "publish_lag_seconds",
            "record_cadence_seconds",
            "interval_seconds",
            "interval_odometer_delta_km",
            "interval_distance_m",
            "vehicle_data_age_seconds",
        }
    )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is not None and self._tracker.restore(dict(last_state.attributes)):
            self.async_write_ha_state()


class TronityLastTripSensorEntity(TronityDerivedSensorEntity, RestoreEntity):
    """Last finished trip; keeps the summary across Home Assistant restarts."""

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is None:
            return
        attributes = {key: last_state.attributes.get(key) for key in TRIP_KEYS}
        if attributes.get("distance_km") is None:
            attributes["distance_km"] = to_float(last_state.state)
        if self._tracker.restore_last_trip(attributes):
            self.async_write_ha_state()


RESTORING_SENSOR_CLASSES = {
    "vehicle_state": TronityVehicleStateSensorEntity,
    "last_trip": TronityLastTripSensorEntity,
}
