"""The rain condition, the heater mode and what identifies the unit"""
from esphome import codegen as cg, config_validation as cv
from esphome.components import text_sensor
from esphome.const import CONF_VERSION, ENTITY_CATEGORY_DIAGNOSTIC

from . import CLOUDWATCHER_CHILD_SCHEMA, CONF_CLOUDWATCHER_ID

DEPENDENCIES = ["cloudwatcher"]

# Option -> the reading it shows
READINGS = {
    "rain_state": "rain_state",
    "heater_mode": "heater",
    "serial": "serial",
    CONF_VERSION: "version",
}

CONFIG_SCHEMA = CLOUDWATCHER_CHILD_SCHEMA.extend(
    {
        # dry / wet / rain / unknown
        cv.Optional("rain_state"): text_sensor.text_sensor_schema(icon="mdi:weather-pouring"),
        # normal / impulse / impulse_hold / no_data
        cv.Optional("heater_mode"): text_sensor.text_sensor_schema(
            icon="mdi:radiator", entity_category=ENTITY_CATEGORY_DIAGNOSTIC
        ),
        cv.Optional("serial"): text_sensor.text_sensor_schema(
            icon="mdi:identifier", entity_category=ENTITY_CATEGORY_DIAGNOSTIC
        ),
        cv.Optional(CONF_VERSION): text_sensor.text_sensor_schema(
            icon="mdi:chip", entity_category=ENTITY_CATEGORY_DIAGNOSTIC
        ),
    }
)


async def to_code(config):
    """Generate the setup code"""
    parent = await cg.get_variable(config[CONF_CLOUDWATCHER_ID])
    for option, key in READINGS.items():
        if option in config:
            var = await text_sensor.new_text_sensor(config[option])
            cg.add(parent.add_text_sensor(key, var))
