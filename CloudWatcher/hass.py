'''
Home Assistant MQTT discovery for cw2mqtt

Publishes a retained discovery config for each reading the CloudWatcher
actually delivered, so Home Assistant only shows the sensors a unit has.
A config is published again when it changes, e.g. when the firmware version
becomes known or a sensor reports through another variant.

See https://www.home-assistant.io/integrations/mqtt/#mqtt-discovery
'''
import re
from dataclasses import dataclass, replace
from typing import Callable, Dict, Optional, Tuple

from CloudWatcher import __version__

MANUFACTURER = "Lunatico Astro"
MODEL = "AAG CloudWatcher"
REPO = "https://github.com/AstronomyAcres/cloudwatcher-serial2mqtt-py"

HEATER_MODES = ("normal", "impulse", "impulse_hold", "no_data")
RAIN_CONDITIONS = ("dry", "wet", "rain", "unknown")


@dataclass(frozen=True)
class Entity: # pylint: disable=too-many-instance-attributes
    """One Home Assistant sensor, read from a field of a published reading"""
    name: str
    device_class: Optional[str] = None
    unit: Optional[str] = None
    icon: Optional[str] = None
    precision: Optional[int] = None
    state_class: Optional[str] = "measurement"
    category: Optional[str] = None      # None, or "diagnostic"
    field: str = "value"                # field of the published JSON
    suffix: str = ""                    # unique id / topic suffix, for a 2nd entity
    options: Optional[Tuple[str, ...]] = None
    component: str = "sensor"           # or "binary_sensor"
    template: Optional[str] = None      # value_template, instead of the field's value


def _temp(name: str, icon: str = "mdi:thermometer", **kwargs) -> Entity:
    return Entity(name, "temperature", "°C", icon, 1, **kwargs)


# Published key -> its entities
ENTITIES: Dict[str, Tuple[Entity, ...]] = {
    # Sky and clouds
    'skyir':      ( _temp("Sky IR temperature", "mdi:weather-night"), ),
    'clouds':     ( _temp("Sky temperature (corrected)", "mdi:weather-cloudy"), ),
    # Ambient temperatures, named after the sensor that measured them
    'hum_temp':   ( _temp("Ambient temperature (RH sensor)"), ),
    'ambir':      ( _temp("Ambient temperature (IR sensor)"), ),
    'ntc_temp':   ( _temp("Ambient temperature (NTC)"), ),
    'atm_temp':   ( _temp("Pressure sensor temperature", category="diagnostic"), ),
    # Humidity and dew
    'hum':        ( Entity("Humidity", "humidity", "%", "mdi:water-percent", 1), ),
    'dewpt':      ( _temp("Dew point", "mdi:thermometer-water"), ),
    # A difference of temperatures: converted as one ( 2 degC -> 3.6 degF ).
    # temperature_delta needs Home Assistant 2025.11 or later.
    'dew_delta':  ( Entity("Dew point margin", "temperature_delta", "°C", "mdi:delta", 1), ),
    # Pressure
    'abspress':   ( Entity("Absolute pressure", "atmospheric_pressure", "hPa", "mdi:gauge", 1), ),
    'relpress':   ( Entity("Sea level pressure", "atmospheric_pressure", "hPa", "mdi:gauge", 1), ),
    # Rain sensor
    'rain_freq':  ( Entity("Rain sensor frequency", "frequency", "Hz", "mdi:weather-rainy", 0), ),
    'rain_temp':  ( _temp("Rain sensor temperature", "mdi:thermometer-water"), ),
    # Rain condition: Lunatico's four, and on / off for automations ( unknown: unknown )
    'rain_state': ( Entity("Rain condition", "enum", None, "mdi:weather-pouring", None,
                           state_class=None, options=RAIN_CONDITIONS),
                    Entity("Rain", "moisture", None, None, None, state_class=None,
                           component="binary_sensor", suffix="_detected",
                           template="{% if value_json.value in ('wet', 'rain') %}ON"
                                    "{% elif value_json.value == 'dry' %}OFF"
                                    "{% else %}None{% endif %}") ),
    # Wind
    'wind':       ( Entity("Wind speed", "wind_speed", "km/h", "mdi:weather-windy", 1), ),
    'gust':       ( Entity("Wind gust", "wind_speed", "km/h", "mdi:weather-windy-variant", 1), ),
    # Light: the old LDR and the new MPSAS sensor
    'light':      ( Entity("Sky brightness (LDR)", None, "kΩ", "mdi:brightness-6", 1), ),
    'mpsas':      ( Entity("Sky quality (MPSAS)", None, "mag/arcsec²",
                           "mdi:star-four-points", 1), ),
    # Device
    'zvolt':      ( Entity("Supply voltage", "voltage", "V", "mdi:flash", 2,
                           category="diagnostic"), ),
    # Rain sensor heater ( --heater )
    'heater':     ( Entity("Rain heater power", None, "%", "mdi:heating-coil", 0),
                    _temp("Rain heater target", "mdi:thermometer-chevron-up",
                          field="target", suffix="_target"),
                    Entity("Rain heater mode", "enum", None, "mdi:radiator", None,
                           state_class=None, category="diagnostic", field="mode",
                           suffix="_mode", options=HEATER_MODES) ),
}

# ( key, variant from CloudWatcher.sources ) -> changes to its first entity.
# Low resolution RH readings step by 1.25 % and 1.76 degC.
VARIANTS = {
    ('hum', 'low_res'):      { 'precision': 0 },
    ('hum_temp', 'low_res'): { 'precision': 0 },
    # A Hydreon's two levels are no frequency worth a graph: diagnostic only
    ('rain_freq', 'hydreon'): { 'name': "Rain sensor signal (Hydreon)",
                                'category': "diagnostic" },
}


def node_id(topic: str) -> str:
    """A discovery node id from the MQTT topic prefix, e.g. cloudwatcher_allsky"""
    return re.sub(r"[^A-Za-z0-9_-]", "_", topic).strip("_") or "cloudwatcher"


def default_name(topic: str) -> str:
    """Device name: "CloudWatcher", or "CloudWatcher allsky" for cloudwatcher/allsky"""
    last = topic.rstrip("/").split("/")[-1]
    return "CloudWatcher" if last.lower() in ("", "cloudwatcher") else f"CloudWatcher {last}"


class Discovery: # pylint: disable=too-many-instance-attributes,too-few-public-methods
    """Publishes Home Assistant discovery configs for the detected readings"""

    def __init__(self, publish_topic: Callable, topic: str, *, prefix: str = "homeassistant",
                 name: Optional[str] = None, expire_after: int = 300):
        """
        publish_topic: callable(full_topic, payload_dict, retain)
        topic:         cw2mqtt topic prefix, e.g. cloudwatcher/allsky
        prefix:        Home Assistant discovery prefix
        name:          device name in Home Assistant
        expire_after:  seconds without a reading before an entity is unavailable
        """
        self.publish_topic = publish_topic
        self.topic = topic.rstrip("/")
        self.prefix = prefix.rstrip("/")
        self.node = node_id(self.topic)
        self.name = name or default_name(self.topic)
        self.expire_after = expire_after
        self.sent: Dict[str, dict] = {}

    @property
    def availability_topic(self) -> str:
        """Where cw2mqtt publishes online / offline"""
        return f"{self.topic}/availability"

    def device(self, info: dict) -> dict:
        """The device block, with what is known of the unit"""
        dev = { 'identifiers': [ self.node ], 'name': self.name,
                'manufacturer': MANUFACTURER, 'model': MODEL }
        if info.get('version') is not None:
            dev['sw_version'] = str(info['version'])
        if info.get('serial'):
            dev['serial_number'] = str(info['serial'])
        return dev

    def config(self, key: str, entity: Entity, device: dict) -> dict:
        """The discovery config of one entity"""
        cfg = {
            'name': entity.name,
            'unique_id': f"{self.node}_{key}{entity.suffix}",
            'state_topic': f"{self.topic}/{key}",
            'value_template': entity.template or f"{{{{ value_json.{entity.field} }}}}",
            'availability_topic': self.availability_topic,
            'expire_after': self.expire_after,
            'device': device,
            'origin': { 'name': 'cw2mqtt', 'sw_version': __version__, 'support_url': REPO },
        }
        for field, value in (('device_class', entity.device_class),
                             ('unit_of_measurement', entity.unit),
                             ('icon', entity.icon),
                             ('suggested_display_precision', entity.precision),
                             ('state_class', entity.state_class),
                             ('entity_category', entity.category)):
            if value is not None:
                cfg[field] = value
        if entity.options:
            cfg['options'] = list(entity.options)
        return cfg

    def update(self, readings, info: dict, sources: dict) -> int:
        """
        Publish the configs of readings seen for the first time, or whose
        config changed. readings: keys published this cycle; info: 'serial',
        'version'; sources: CloudWatcher.sources. Returns the number published.
        """
        device = self.device(info)
        count = 0
        for key in readings:
            for i, entity in enumerate(ENTITIES.get(key, ())):
                if i == 0 and (key, sources.get(key)) in VARIANTS:
                    entity = replace(entity, **VARIANTS[(key, sources.get(key))])
                topic = (f"{self.prefix}/{entity.component}/{self.node}/"
                         f"{key}{entity.suffix}/config")
                cfg = self.config(key, entity, device)
                if self.sent.get(topic) != cfg:
                    self.publish_topic(topic, cfg, True)
                    self.sent[topic] = cfg
                    count += 1
        return count
