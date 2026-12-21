"""Rain, and whether the CloudWatcher answers"""
from esphome import codegen as cg, config_validation as cv
from esphome.components import binary_sensor
from esphome.const import (
    DEVICE_CLASS_CONNECTIVITY,
    DEVICE_CLASS_MOISTURE,
    ENTITY_CATEGORY_DIAGNOSTIC,
)

from . import CLOUDWATCHER_CHILD_SCHEMA, CONF_CLOUDWATCHER_ID

DEPENDENCIES = ["cloudwatcher"]

CONF_RAIN = "rain"
CONF_CONNECTION = "connection"

CONFIG_SCHEMA = CLOUDWATCHER_CHILD_SCHEMA.extend(
    {
        # on for wet or rain, off for dry
        cv.Optional(CONF_RAIN): binary_sensor.binary_sensor_schema(
            device_class=DEVICE_CLASS_MOISTURE
        ),
        cv.Optional(CONF_CONNECTION): binary_sensor.binary_sensor_schema(
            device_class=DEVICE_CLASS_CONNECTIVITY,
            entity_category=ENTITY_CATEGORY_DIAGNOSTIC,
        ),
    }
)


async def to_code(config):
    """Generate the setup code"""
    parent = await cg.get_variable(config[CONF_CLOUDWATCHER_ID])
    if CONF_RAIN in config:
        var = await binary_sensor.new_binary_sensor(config[CONF_RAIN])
        cg.add(parent.set_rain_binary_sensor(var))
    if CONF_CONNECTION in config:
        var = await binary_sensor.new_binary_sensor(config[CONF_CONNECTION])
        cg.add(parent.set_connection_binary_sensor(var))
