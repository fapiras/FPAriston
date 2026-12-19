"""Support for Ariston sensors."""

from __future__ import annotations

import logging
from datetime import datetime

from homeassistant.components.sensor import SensorEntity, SensorDeviceClass
from homeassistant.const import EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from .vendor.ariston_net_api.lydos_hybrid_device import AristonLydosHybridDevice
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .vendor.ariston_net_api import SystemType
from .vendor.ariston_net_api.const import ConsumptionType, DeviceFeatures, WheType

from .const import (
    ARISTON_SENSOR_TYPES, COORDINATOR, EvoOneDeviceProperties,
    DOMAIN,
    ENERGY_COORDINATOR,
    AristonSensorEntityDescription,
)
from .coordinator import DeviceDataUpdateCoordinator
from .entity import AristonEntity

_LOGGER = logging.getLogger(__name__)

_LYDOS_HYBRID_ENERGY_FEATURES = {
    ConsumptionType.DOMESTIC_HOT_WATER_HEATING_PUMP_ELECTRICITY.name,
    ConsumptionType.DOMESTIC_HOT_WATER_RESISTOR_ELECTRICITY.name,
}


def _is_known_lydos_hybrid_energy_sensor(
    coordinator: DeviceDataUpdateCoordinator,
    description: AristonSensorEntityDescription,
) -> bool:
    """Keep known Lydos energy sensors subscribed after an initial HTTP 500."""
    required_features = set(description.device_features or [])
    return (
        description.coordinator == ENERGY_COORDINATOR
        and coordinator.device.system_type == SystemType.VELIS
        and coordinator.device.whe_type == WheType.LydosHybrid
        and DeviceFeatures.HAS_METERING in required_features
        and bool(required_features & _LYDOS_HYBRID_ENERGY_FEATURES)
    )


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities
) -> None:
    """Set up the Ariston sensors from config entry."""
    ariston_sensors: list[AristonSensor] = []

    for description in ARISTON_SENSOR_TYPES:
        coordinator: DeviceDataUpdateCoordinator = hass.data[DOMAIN][entry.unique_id][
            description.coordinator
        ]
        if (
            coordinator
            and coordinator.device
            and (
                coordinator.device.are_device_features_available(
                    description.device_features,
                    description.system_types,
                    description.whe_types,
                )
                or _is_known_lydos_hybrid_energy_sensor(coordinator, description)
            )
        ):
            ariston_sensors.append(
                AristonSensor(
                    coordinator,
                    description,
                )
            )

    async_add_entities(ariston_sensors)
    main = hass.data[DOMAIN][entry.unique_id][COORDINATOR]
    if isinstance(main.device, AristonLydosHybridDevice):
        async_add_entities([
            CommunicationSensor(main, "connection", "Stato comunicazione"),
            CommunicationSensor(main, "last_read", "Ultima lettura riuscita"),
            CommunicationSensor(main, "failures", "Errori consecutivi"),
        ])
    from .manual_sensor import async_setup_entry as setup_manual
    await setup_manual(hass, entry, async_add_entities)


class CommunicationSensor(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, key, name):
        super().__init__(coordinator)
        self.key = key
        self._attr_name = name
        gateway = coordinator.device.gateway
        self._attr_unique_id = f"{DOMAIN}:{gateway}:diagnostic:{key}"
        self._attr_device_info = {"identifiers": {(DOMAIN, gateway)}}
        if key == "last_read":
            self._attr_device_class = SensorDeviceClass.TIMESTAMP

    @property
    def available(self):
        return True

    @property
    def native_value(self):
        c = self.coordinator
        if self.key == "connection":
            if c.recovering:
                return "recupero"
            return "regolare" if c.last_update_success and c.last_read else "disconnesso"
        return getattr(c, self.key)


class AristonSensor(AristonEntity, SensorEntity):
    """Base class for specific ariston sensors."""

    def __init__(
        self,
        coordinator: DeviceDataUpdateCoordinator,
        description: AristonSensorEntityDescription,
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator, description)

    @property
    def _is_temperature(self):
        return (self.entity_description.key == EvoOneDeviceProperties.TEMP
                and isinstance(self.device, AristonLydosHybridDevice))

    @property
    def available(self):
        return super().available or (self._is_temperature and self.coordinator.recovering
                                     and self.coordinator.cached_temperature is not None)

    @property
    def extra_state_attributes(self):
        attrs = super().extra_state_attributes
        if self._is_temperature:
            return {**(attrs or {}), "dato_obsoleto": not self.coordinator.last_update_success}
        return attrs

    @property
    def native_value(self):
        if self._is_temperature and self.coordinator.recovering:
            return self.coordinator.cached_temperature
        return self.entity_description.get_native_value(self)

    @property
    def native_unit_of_measurement(self):
        """Return the nateive unit of measurement."""
        if self.entity_description.get_native_unit_of_measurement is not None:
            return self.entity_description.get_native_unit_of_measurement(self)

        if self.entity_description.native_unit_of_measurement is not None:
            return self.entity_description.native_unit_of_measurement

        return None

    @property
    def last_reset(self) -> datetime | None:
        """Return the time when the sensor was last reset, if any."""
        if self.entity_description.get_last_reset is not None:
            return self.entity_description.get_last_reset(self)

        return None
