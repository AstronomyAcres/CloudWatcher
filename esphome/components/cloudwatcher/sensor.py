"""The numeric readings; the keys are the MQTT topics of cw2mqtt.py"""
from esphome import codegen as cg, config_validation as cv
from esphome.components import sensor
from esphome.const import (
    CONF_HEATER,
    DEVICE_CLASS_ATMOSPHERIC_PRESSURE,
    DEVICE_CLASS_FREQUENCY,
    DEVICE_CLASS_HUMIDITY,
    DEVICE_CLASS_TEMPERATURE,
    DEVICE_CLASS_VOLTAGE,
    DEVICE_CLASS_WIND_SPEED,
    ENTITY_CATEGORY_DIAGNOSTIC,
    STATE_CLASS_MEASUREMENT,
    UNIT_CELSIUS,
    UNIT_HECTOPASCAL,
    UNIT_HERTZ,
    UNIT_KILOMETER_PER_HOUR,
    UNIT_PERCENT,
    UNIT_VOLT,
)

from . import CLOUDWATCHER_CHILD_SCHEMA, CONF_CLOUDWATCHER_ID

DEPENDENCIES = ["cloudwatcher"]

CONF_HEATER_TARGET = "heater_target"


def reading(unit, device_class=None, icon=None, decimals=1, **kwargs):
    """The schema of one reading"""
    if device_class is not None:
        kwargs["device_class"] = device_class
    if icon is not None:
        kwargs["icon"] = icon
    return sensor.sensor_schema(
        unit_of_measurement=unit,
        accuracy_decimals=decimals,
        state_class=STATE_CLASS_MEASUREMENT,
        **kwargs,
    )


def temperature(icon="mdi:thermometer", **kwargs):
    """The schema of a temperature"""
    return reading(UNIT_CELSIUS, DEVICE_CLASS_TEMPERATURE, icon, **kwargs)


# As ENTITIES in CloudWatcher/hass.py
SENSORS = {
    "skyir": temperature("mdi:weather-night"),
    "clouds": temperature("mdi:weather-cloudy"),
    "hum_temp": temperature(),
    "ambir": temperature(),
    "ntc_temp": temperature(),
    "atm_temp": temperature(entity_category=ENTITY_CATEGORY_DIAGNOSTIC),
    "hum": reading(UNIT_PERCENT, DEVICE_CLASS_HUMIDITY, "mdi:water-percent"),
    "dewpt": temperature("mdi:thermometer-water"),
    # A difference of temperatures: converted as one ( 2 degC -> 3.6 degF )
    "dew_delta": reading(UNIT_CELSIUS, "temperature_delta", "mdi:delta"),
    "abspress": reading(UNIT_HECTOPASCAL, DEVICE_CLASS_ATMOSPHERIC_PRESSURE, "mdi:gauge"),
    "relpress": reading(UNIT_HECTOPASCAL, DEVICE_CLASS_ATMOSPHERIC_PRESSURE, "mdi:gauge"),
    "rain_freq": reading(UNIT_HERTZ, DEVICE_CLASS_FREQUENCY, "mdi:weather-rainy", 0),
    "rain_temp": temperature("mdi:thermometer-water"),
    "wind": reading(UNIT_KILOMETER_PER_HOUR, DEVICE_CLASS_WIND_SPEED, "mdi:weather-windy"),
    "gust": reading(
        UNIT_KILOMETER_PER_HOUR, DEVICE_CLASS_WIND_SPEED, "mdi:weather-windy-variant"
    ),
    "light": reading("kΩ", None, "mdi:brightness-6"),
    "mpsas": reading("mag/arcsec²", None, "mdi:star-four-points"),
    "zvolt": reading(
        UNIT_VOLT,
        DEVICE_CLASS_VOLTAGE,
        "mdi:flash",
        2,
        entity_category=ENTITY_CATEGORY_DIAGNOSTIC,
    ),
    CONF_HEATER: reading(UNIT_PERCENT, None, "mdi:heating-coil", 0),
    CONF_HEATER_TARGET: temperature("mdi:thermometer-chevron-up"),
}

CONFIG_SCHEMA = CLOUDWATCHER_CHILD_SCHEMA.extend(
    {cv.Optional(key): schema for key, schema in SENSORS.items()}
)


async def to_code(config):
    """Generate the setup code"""
    parent = await cg.get_variable(config[CONF_CLOUDWATCHER_ID])
    for key in SENSORS:
        if key in config:
            var = await sensor.new_sensor(config[key])
            target = key == CONF_HEATER_TARGET
            cg.add(parent.add_sensor(CONF_HEATER if target else key, target, var))
