"""ESPHome component for a Lunatico AAG CloudWatcher, with the options of cw2mqtt.py"""
from esphome import codegen as cg, config_validation as cv
from esphome.components import uart
from esphome.const import CONF_HEATER, CONF_ID, CONF_INTERVAL, CONF_RETAIN, CONF_TOPIC

CODEOWNERS = ["@linuxkidd"]
DEPENDENCIES = ["uart"]
MULTI_CONF = True

CONF_CLOUDWATCHER_ID = "cloudwatcher_id"
CONF_ELEVATION = "elevation"
CONF_ANEMOMETER = "anemometer"
CONF_SQM_REFERENCE = "sqm_reference"
CONF_SKY_MODEL = "sky_model"
CONF_HEATER_LOW = "heater_low"
CONF_HEATER_HIGH = "heater_high"
CONF_HEATER_MIN = "heater_min"
CONF_HEATER_IMPULSE = "heater_impulse"
CONF_RAIN_SENSOR = "rain_sensor"
CONF_RAIN_DRY = "rain_dry"
CONF_RAIN_WET = "rain_wet"
CONF_RAIN_UNKNOWN = "rain_unknown"

CAPACITIVE = "capacitive"
HYDREON = "hydreon"

# As in CloudWatcher/__init__.py ( RainLimits )
DEFAULT_RAIN_DRY = 3072
DEFAULT_RAIN_WET = 2800
DEFAULT_RAIN_UNKNOWN = 40

cloudwatcher_ns = cg.esphome_ns.namespace("cloudwatcher")
CloudWatcherComponent = cloudwatcher_ns.class_(  # pylint: disable=invalid-name
    "CloudWatcherComponent", cg.Component, uart.UARTDevice
)

# For the sensor platforms
CLOUDWATCHER_CHILD_SCHEMA = cv.Schema(
    {cv.GenerateID(CONF_CLOUDWATCHER_ID): cv.use_id(CloudWatcherComponent)}
)


def numbers(*names):
    """A list of numbers, one for each name, as the options of cw2mqtt.py take them"""

    def validator(value):
        if isinstance(value, str):
            value = value.split()
        if not isinstance(value, list) or len(value) != len(names):
            raise cv.Invalid(f"needs {len(names)} numbers: [{', '.join(names)}]")
        return [cv.float_(v) for v in value]

    return validator


def interval(value):
    """A time, or a plain number of seconds as for -i"""
    if isinstance(value, int) and not isinstance(value, bool):
        value = f"{value}s"
    return cv.All(
        cv.positive_time_period_milliseconds,
        cv.Range(min=cv.TimePeriod(seconds=1), max=cv.TimePeriod(hours=1)),
    )(value)


def topic_prefix(value):
    """An MQTT topic without the trailing slash"""
    return cv.publish_topic(cv.string_strict(value).rstrip("/"))


def validate_rain(config):
    """The rain limits, and what a Hydreon sensor cannot have"""
    if config[CONF_RAIN_SENSOR] == HYDREON:
        if config[CONF_HEATER]:
            raise cv.Invalid(
                "a Hydreon rain sensor has no heater to control", path=[CONF_HEATER]
            )
        if (CONF_RAIN_DRY in config) != (CONF_RAIN_WET in config):
            raise cv.Invalid(
                "rain_sensor: hydreon needs both rain_dry and rain_wet",
                path=[CONF_RAIN_SENSOR],
            )
    unknown, wet, dry = rain_limits(config) or (0, 1, 2)
    if not unknown < wet < dry:
        raise cv.Invalid("rain limits must be: rain_unknown < rain_wet < rain_dry")
    return config


def rain_limits(config):
    """( unknown, wet, dry ), or None for a Hydreon sensor that is not calibrated"""
    if config[CONF_RAIN_SENSOR] == HYDREON and CONF_RAIN_DRY not in config:
        return None
    return (
        config[CONF_RAIN_UNKNOWN],
        config.get(CONF_RAIN_WET, DEFAULT_RAIN_WET),
        config.get(CONF_RAIN_DRY, DEFAULT_RAIN_DRY),
    )


def validate_heater(config):
    """The heater settings"""
    if config[CONF_HEATER_HIGH][0] <= config[CONF_HEATER_LOW][0]:
        raise cv.Invalid(
            "the temperature of heater_high must be above that of heater_low",
            path=[CONF_HEATER_HIGH],
        )
    if min(config[CONF_HEATER_IMPULSE]) < 0:
        raise cv.Invalid("cannot be negative", path=[CONF_HEATER_IMPULSE])
    return config


def validate_retain(config):
    """retain is about the messages to topic"""
    if config[CONF_RETAIN] and CONF_TOPIC not in config:
        raise cv.Invalid("retain needs topic", path=[CONF_RETAIN])
    return config


CONFIG_SCHEMA = cv.All(
    cv.Schema(
        {
            cv.GenerateID(): cv.declare_id(CloudWatcherComponent),
            cv.Optional(CONF_ELEVATION, default=0): cv.float_range(min=-500, max=9000),
            cv.Optional(CONF_INTERVAL, default="15s"): interval,
            cv.Optional(CONF_TOPIC): cv.All(cv.requires_component("mqtt"), topic_prefix),
            cv.Optional(CONF_RETAIN, default=False): cv.boolean,
            cv.Optional(CONF_ANEMOMETER, default="black"): cv.one_of(
                "black", "gray", lower=True
            ),
            cv.Optional(CONF_SQM_REFERENCE, default=19.6): cv.float_,
            cv.Optional(CONF_SKY_MODEL, default=[33, 0, 0, 0, 0, 0, 0]): numbers(
                "K1", "K2", "K3", "K4", "K5", "K6", "K7"
            ),
            cv.Optional(CONF_HEATER, default=False): cv.boolean,
            cv.Optional(CONF_HEATER_LOW, default=[0, 6]): numbers("TEMP", "DELTA"),
            cv.Optional(CONF_HEATER_HIGH, default=[20, 4]): numbers("TEMP", "DELTA"),
            cv.Optional(CONF_HEATER_MIN, default=10): cv.float_range(min=0, max=100),
            cv.Optional(CONF_HEATER_IMPULSE, default=[10, 60, 600]): numbers(
                "TEMP", "DURATION", "CYCLE"
            ),
            cv.Optional(CONF_RAIN_SENSOR, default=CAPACITIVE): cv.one_of(
                CAPACITIVE, HYDREON, lower=True
            ),
            cv.Optional(CONF_RAIN_DRY): cv.float_,
            cv.Optional(CONF_RAIN_WET): cv.float_,
            cv.Optional(CONF_RAIN_UNKNOWN, default=DEFAULT_RAIN_UNKNOWN): cv.float_,
        }
    )
    .extend(cv.COMPONENT_SCHEMA)
    .extend(uart.UART_DEVICE_SCHEMA),
    validate_rain,
    validate_heater,
    validate_retain,
)

FINAL_VALIDATE_SCHEMA = uart.final_validate_device_schema(
    "cloudwatcher",
    baud_rate=9600,
    require_tx=True,
    require_rx=True,
    data_bits=8,
    parity="NONE",
    stop_bits=1,
)


async def to_code(config):
    """Generate the setup code"""
    var = cg.new_Pvariable(config[CONF_ID])
    await cg.register_component(var, config)
    await uart.register_uart_device(var, config)

    cg.add(var.set_elevation(config[CONF_ELEVATION]))
    cg.add(var.set_interval_ms(config[CONF_INTERVAL].total_milliseconds))
    cg.add(var.set_black_anemometer(config[CONF_ANEMOMETER] == "black"))
    cg.add(var.set_sqm_reference(config[CONF_SQM_REFERENCE]))
    cg.add(var.set_sky_model(*config[CONF_SKY_MODEL]))

    limits = rain_limits(config)
    if limits is None:
        cg.add(var.clear_rain_limits())
    else:
        unknown, wet, dry = limits
        cg.add(var.set_rain_limits(dry, wet, unknown))
        if config[CONF_HEATER]:
            cg.add(
                var.set_heater(
                    *config[CONF_HEATER_LOW],
                    *config[CONF_HEATER_HIGH],
                    config[CONF_HEATER_MIN],
                    *config[CONF_HEATER_IMPULSE],
                    dry,
                    unknown,
                )
            )

    if CONF_TOPIC in config:
        cg.add(var.set_topic(config[CONF_TOPIC]))
        cg.add(var.set_retain(config[CONF_RETAIN]))
