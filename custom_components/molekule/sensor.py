from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry
from homeassistant.components.sensor import SensorEntity, SensorDeviceClass, SensorStateClass
from homeassistant.const import PERCENTAGE
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator
from homeassistant.helpers.entity import EntityCategory
from .const import DOMAIN
import logging
from enum import Enum

# Home Assistant deprecated the CONCENTRATION_* constants in favour of the
# UnitOfDensity and UnitOfRatio enums, and logs a warning for each one at every
# start until it removes them in 2027.8. Fall back to the old names on versions
# that don't have the enums yet.
try:
    from homeassistant.const import UnitOfDensity, UnitOfRatio
    CONCENTRATION_MICROGRAMS_PER_CUBIC_METER = UnitOfDensity.MICROGRAMS_PER_CUBIC_METER
    CONCENTRATION_PARTS_PER_MILLION = UnitOfRatio.PARTS_PER_MILLION
except ImportError:
    from homeassistant.const import (
        CONCENTRATION_MICROGRAMS_PER_CUBIC_METER,
        CONCENTRATION_PARTS_PER_MILLION,
    )

_LOGGER = logging.getLogger(__name__)

# Define sensor support by model
MODEL_CAPABILITIES = {
    "Molekule Air": {
        "has_sensor_data": False,  # No sensordata endpoint support
        "supported_sensors": ["peco_filter"]
    },
    "Molekule Air Pro": {
        "has_sensor_data": True,   # Has sensordata endpoint support
        "supported_sensors": ["air_quality", "humidity", "pm25", "pm10", "voc", "co2", "peco_filter"]
    }
}

DEFAULT_CAPABILITIES = {
    "has_sensor_data": False,
    "supported_sensors": ["air_quality", "peco_filter"]
}

class AirQualityLevel(Enum):
    UNKNOWN = "unknown"
    GOOD = "good"
    MODERATE = "moderate"
    BAD = "bad"
    VERY_BAD = "very_bad"

AQI_MAPPING = {
    "good": AirQualityLevel.GOOD,
    "moderate": AirQualityLevel.MODERATE,
    "bad": AirQualityLevel.BAD,
    "very bad": AirQualityLevel.VERY_BAD,
}

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    api = hass.data[DOMAIN][entry.entry_id]["api"]
    
    sensors = []

    # __init__.py already ran the first refresh. Running it again here made a
    # second full round of cloud requests, and a cloud error at that moment
    # dropped every sensor with no retry.
    if not coordinator.data or "content" not in coordinator.data:
        _LOGGER.error("No data received from the Molekule API")
        return

    for device in coordinator.data["content"]:
        model = device.get('subProduct', {}).get('name', 'Unknown Model')
        capabilities = MODEL_CAPABILITIES.get(model, DEFAULT_CAPABILITIES)
        
        device_sensors = []
        serial = device["serialNumber"]
        
        # Only add sensors that are supported by this model
        if "air_quality" in capabilities["supported_sensors"]:
            device_sensors.append(MolekuleAirQualitySensor(coordinator, serial, api))
        
        if "peco_filter" in capabilities["supported_sensors"]:
            device_sensors.append(MolekulePECOFilterSensor(coordinator, serial, api))
            
        # Only add sensor data endpoint sensors if the model supports them
        if capabilities["has_sensor_data"]:
            if "humidity" in capabilities["supported_sensors"]:
                device_sensors.append(MolekuleHumiditySensor(coordinator, serial, api))
            if "pm25" in capabilities["supported_sensors"]:
                device_sensors.append(MolekulePM25Sensor(coordinator, serial, api))
            if "pm10" in capabilities["supported_sensors"]:
                device_sensors.append(MolekulePM10Sensor(coordinator, serial, api))
            if "voc" in capabilities["supported_sensors"]:
                device_sensors.append(MolekuleVOCSensor(coordinator, serial, api))
            if "co2" in capabilities["supported_sensors"]:
                device_sensors.append(MolekuleCO2Sensor(coordinator, serial, api))
        
        sensors.extend(device_sensors)
        _LOGGER.info(f"Created {len(device_sensors)} sensors for {model} device {device['name']}")
    
    if not sensors:
        _LOGGER.warning("No compatible Molekule devices found. No sensors created.")
    
    # No update_before_add: the coordinator already holds fresh data, and asking
    # for an update here made one more full round of cloud requests at startup.
    async_add_entities(sensors)

class MolekuleSensorBase(CoordinatorEntity, SensorEntity):
    def __init__(self, coordinator: DataUpdateCoordinator, device_id: str, api, sensor_type: str):
        super().__init__(coordinator)
        self._device_id = device_id
        self._api = api
        self._sensor_type = sensor_type
        self._attr_unique_id = f"{device_id}_{sensor_type}"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_device_info = coordinator.data[device_id]["device_info"]

    @property
    def _device(self):
        return next((device for device in self.coordinator.data["content"] if device["serialNumber"] == self._device_id), None)

    @property
    def name(self):
        return f"{self._device['name']} {self._sensor_type.replace('_', ' ').title()}" if self._device else None

    async def async_update(self):
        """Fetch new state data for the sensor."""
        await self.coordinator.async_request_refresh()

    @property
    def available(self):
        """Return if entity is available."""
        # Include the coordinator's availability. Without it, the sensors kept
        # showing their last values as current while the cloud was unreachable.
        return super().available and self._device is not None


class MolekuleAirQualitySensor(MolekuleSensorBase):
    def __init__(self, coordinator: DataUpdateCoordinator, device_id: str, api):
        super().__init__(coordinator, device_id, api, "air_quality")
        self._attr_device_class = None  
        self._attr_state_class = None  

    @property
    def native_value(self):
        aqi = self._device.get('aqi', '').lower() if self._device else None
        return AQI_MAPPING.get(aqi, AirQualityLevel.UNKNOWN).value

    @property
    def icon(self):
        return "mdi:air-filter"

    @property
    def extra_state_attributes(self):
        if not self._device:
            return {}
        return {
            "fan_speed": self._device.get("fanspeed"),
            "mode": self._device.get("mode"),
            "online": self._device.get("online"),
            "silent": self._device.get("silent"),
            "burst": self._device.get("burst"),
        }

class MolekulePECOFilterSensor(MolekuleSensorBase):
    def __init__(self, coordinator: DataUpdateCoordinator, device_id: str, api):
        super().__init__(coordinator, device_id, api, "peco_filter")
        self._attr_device_class = None
        self._attr_native_unit_of_measurement = PERCENTAGE

    @property
    def native_value(self):
        if not self._device or 'pecoFilter' not in self._device:
            return None
        try:
            return int(self._device['pecoFilter'])
        except ValueError:
            _LOGGER.error(f"Invalid pecoFilter value: {self._device['pecoFilter']}")
            return None

    @property
    def icon(self):
        if self.native_value is None:
            return "mdi:help-circle-outline"
        if self.native_value <= 10:
            return "mdi:alert-circle-outline"
        elif self.native_value <= 30:
            return "mdi:alert-outline"
        else:
            return "mdi:check-circle-outline"

class MolekuleHumiditySensor(MolekuleSensorBase):
    def __init__(self, coordinator: DataUpdateCoordinator, device_id: str, api):
        super().__init__(coordinator, device_id, api, "Humidity")
        self._attr_device_class = SensorDeviceClass.HUMIDITY
        self._attr_native_unit_of_measurement = PERCENTAGE

    @property
    def native_value(self):
        return self.coordinator.data.get(self._device_id, {}).get('RH')

    @property
    def available(self):
        """Return if entity is available."""
        # Report the Air Pro's humidity as unavailable while it is in standby
        # (mode "off"). On one Air Pro running firmware 10.1.44.3, the cloud
        # reported humidity as 0.0 every 5 minutes for about six weeks, while
        # CO2, VOC, and particle readings kept changing. With the fan on at the
        # lowest speed, humidity read 48 % at the next sample. Back in standby
        # it read 48, then 47, 47, and 47 %. This looks like a held reading
        # rather than a live one, so the sensor stays unavailable until the
        # purifier is on.
        if self._device and self._device.get("mode") == "off":
            return False
        return super().available

class MolekulePM25Sensor(MolekuleSensorBase):
    def __init__(self, coordinator: DataUpdateCoordinator, device_id: str, api):
        super().__init__(coordinator, device_id, api, "PM2.5")
        self._attr_device_class = SensorDeviceClass.PM25
        self._attr_native_unit_of_measurement = CONCENTRATION_MICROGRAMS_PER_CUBIC_METER

    @property
    def native_value(self):
        return self.coordinator.data.get(self._device_id, {}).get('PM2_5')

class MolekulePM10Sensor(MolekuleSensorBase):
    def __init__(self, coordinator: DataUpdateCoordinator, device_id: str, api):
        super().__init__(coordinator, device_id, api, "PM10")
        self._attr_device_class = SensorDeviceClass.PM10
        self._attr_native_unit_of_measurement = CONCENTRATION_MICROGRAMS_PER_CUBIC_METER

    @property
    def native_value(self):
        return self.coordinator.data.get(self._device_id, {}).get('PM10')

class MolekuleVOCSensor(MolekuleSensorBase):
    def __init__(self, coordinator: DataUpdateCoordinator, device_id: str, api):
        super().__init__(coordinator, device_id, api, "VOC")
        self._attr_device_class = SensorDeviceClass.VOLATILE_ORGANIC_COMPOUNDS
        self._attr_native_unit_of_measurement = CONCENTRATION_MICROGRAMS_PER_CUBIC_METER

    @property
    def native_value(self):
        return self.coordinator.data.get(self._device_id, {}).get('TVOC')

class MolekuleCO2Sensor(MolekuleSensorBase):
    def __init__(self, coordinator: DataUpdateCoordinator, device_id: str, api):
        super().__init__(coordinator, device_id, api, "CO2")
        self._attr_device_class = SensorDeviceClass.CO2
        self._attr_native_unit_of_measurement = CONCENTRATION_PARTS_PER_MILLION

    @property
    def native_value(self):
        return self.coordinator.data.get(self._device_id, {}).get('CO2')
