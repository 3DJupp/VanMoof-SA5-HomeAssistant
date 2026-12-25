"""Sensor entities for VanMoof SA5."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfLength
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval

from .const import CONF_LOCATION_NAMES, DOMAIN, LOCATION_INTERVAL
from .coordinator import VanMoofDataUpdateCoordinator
from .entity import VanMoofEntity
from .location import LocationTracker, async_get_readings, async_get_scanner_locations


@dataclass(frozen=True, kw_only=True)
class VanMoofSensorDescription(SensorEntityDescription):
    value_fn: Callable[[Any], Any]
    attributes_fn: Callable[[Any], dict[str, Any]] | None = None


SENSORS: tuple[VanMoofSensorDescription, ...] = (
    VanMoofSensorDescription(
        key="battery",
        translation_key="battery",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda state: state.battery_level,
    ),
    VanMoofSensorDescription(
        key="module_battery",
        translation_key="module_battery",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda state: state.module_battery,
    ),
    VanMoofSensorDescription(
        key="distance",
        translation_key="distance",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda state: state.distance_km,
    ),
    VanMoofSensorDescription(
        key="lock_state",
        translation_key="lock_state",
        device_class=SensorDeviceClass.ENUM,
        options=["locked", "unlocking", "unlocked"],
        value_fn=lambda state: state.lock_state,
    ),
    VanMoofSensorDescription(
        key="bike_state",
        translation_key="bike_state",
        device_class=SensorDeviceClass.ENUM,
        options=["off", "shipping", "standby", "on"],
        value_fn=lambda state: state.bike_state,
    ),
    VanMoofSensorDescription(
        key="region",
        translation_key="region",
        device_class=SensorDeviceClass.ENUM,
        options=["eu", "us", "japan", "offroad"],
        value_fn=lambda state: state.region,
    ),
    VanMoofSensorDescription(
        key="speed_limit",
        translation_key="speed_limit",
        value_fn=lambda state: state.speed_limit,
    ),
    # Kept for backwards compatibility; the select entities are the primary
    # way to read and change these settings now.
    VanMoofSensorDescription(
        key="power_level",
        translation_key="power_level",
        entity_registry_enabled_default=False,
        value_fn=lambda state: state.power_level,
    ),
    VanMoofSensorDescription(
        key="light_mode",
        translation_key="light_mode",
        entity_registry_enabled_default=False,
        value_fn=lambda state: state.light_mode,
    ),
    VanMoofSensorDescription(
        key="connection_state",
        translation_key="connection_state",
        value_fn=lambda state: state.connection_state,
    ),
    VanMoofSensorDescription(
        key="last_seen",
        translation_key="last_seen",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda state: state.last_seen,
    ),
    VanMoofSensorDescription(
        key="firmware_version",
        translation_key="firmware_version",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda state: state.firmware_version,
    ),
    VanMoofSensorDescription(
        key="find_my_version",
        translation_key="find_my_version",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda state: state.find_my_version,
    ),
    VanMoofSensorDescription(
        key="firmware_info",
        translation_key="firmware_info",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda state: state.firmware_info,
    ),
    VanMoofSensorDescription(
        key="errors",
        translation_key="errors",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda state: state.error_count,
        attributes_fn=lambda state: {
            "bike_errors": state.bike_errors,
            "connection_error": state.errors,
        },
    ),
)



async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: VanMoofDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[SensorEntity] = []
    for bike_id in coordinator.data.bikes:
        entities.extend(VanMoofSensor(coordinator, bike_id, description) for description in SENSORS)
        entities.append(VanMoofLocationSensor(coordinator, bike_id))
    async_add_entities(entities)


class VanMoofSensor(VanMoofEntity, SensorEntity):
    """VanMoof sensor entity."""

    entity_description: VanMoofSensorDescription

    def __init__(
        self,
        coordinator: VanMoofDataUpdateCoordinator,
        bike_id: str,
        description: VanMoofSensorDescription,
    ) -> None:
        super().__init__(coordinator, bike_id)
        self.entity_description = description
        self._attr_unique_id = f"{bike_id}_{description.key}"

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.bike_state)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.attributes_fn is None:
            return None
        return self.entity_description.attributes_fn(self.bike_state)

    @property
    def available(self) -> bool:
        if self.entity_description.key in ("connection_state", "last_seen", "errors"):
            return True
        return self.bike_state.available


class VanMoofLocationSensor(VanMoofEntity, SensorEntity):
    """Where the bike is, based on the Bluetooth proxy that hears it best."""

    _attr_translation_key = "location"
    # Changes with nearly every sample and is only useful for a look right now
    _unrecorded_attributes = frozenset({"signals"})

    def __init__(self, coordinator: VanMoofDataUpdateCoordinator, bike_id: str) -> None:
        super().__init__(coordinator, bike_id)
        self._attr_unique_id = f"{bike_id}_location"
        self._tracker = LocationTracker()
        self._signals: dict[str, float] = {}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_time_interval(
                self.hass, self._async_sample, timedelta(seconds=LOCATION_INTERVAL)
            )
        )
        self._async_update_location()

    @callback
    def _async_sample(self, _now: datetime) -> None:
        self._async_update_location()
        self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        # Samples come from the timer; only react to the bike coming or going
        if self.bike_state.in_range != (self._tracker.location is not None):
            self._async_update_location()
        super()._handle_coordinator_update()

    @callback
    def _async_update_location(self) -> None:
        address = self.bike.ble_address
        if not address or not self.bike_state.in_range:
            self._tracker.reset()
            self._signals = {}
            return
        self._signals = self._tracker.update(
            async_get_readings(self.hass, address),
            async_get_scanner_locations(
                self.hass, self.coordinator.options.get(CONF_LOCATION_NAMES) or {}
            ),
        )

    @property
    def native_value(self) -> str | None:
        return self._tracker.location

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        strongest_first = sorted(self._signals.items(), key=lambda item: -item[1])
        return {"signals": {name: round(level) for name, level in strongest_first}}

    @property
    def available(self) -> bool:
        return True
