"""Tests for the Home Assistant discovery"""
# pylint: disable=missing-function-docstring
import io
import unittest
from contextlib import redirect_stdout
from unittest import mock

import CloudWatcher as cf
from CloudWatcher import cw2mqtt, hass
from tests.fake_serial import FakeSerial, BASIC, FULL, blk
from tests.test_cw2mqtt import Recorder

# From Home Assistant's sensor/const.py ( DEVICE_CLASS_UNITS, for the classes used )
HA_UNITS = {
    'temperature': {"°C", "°F", "K"},
    'temperature_delta': {"°C", "°F", "K"},
    'humidity': {"%"},
    'atmospheric_pressure': {"cbar", "bar", "hPa", "mmHg", "inHg", "inH₂O", "kPa", "mbar",
                             "Pa", "psi"},
    'voltage': {"μV", "mV", "V", "kV", "MV"},
    'frequency': {"Hz", "kHz", "MHz", "GHz"},
    'wind_speed': {"Beaufort", "ft/s", "in/d", "in/h", "in/s", "km/h", "kn", "m/s", "mph",
                   "mm/d", "mm/h", "mm/s"},
}
HA_KEYS = {
    'name', 'unique_id', 'state_topic', 'value_template', 'availability_topic',
    'expire_after', 'device', 'origin', 'device_class', 'unit_of_measurement', 'icon',
    'suggested_display_precision', 'state_class', 'entity_category', 'options',
}
HA_BINARY_CLASSES = {'moisture'}
HA_DEVICE_KEYS = {'identifiers', 'name', 'manufacturer', 'model', 'sw_version',
                  'serial_number'}


def all_configs(**info):
    """Discovery configs of every known reading"""
    rec = Recorder()
    disc = hass.Discovery(rec.publish_topic, "cloudwatcher/allsky")
    disc.update(list(hass.ENTITIES), info, {})
    return {topic: cfg for topic, cfg, _ in rec.topics}


class ConfigTest(unittest.TestCase):
    """Every config passes Home Assistant's MQTT sensor validation"""

    def test_valid_for_home_assistant(self):
        for topic, cfg in all_configs(version=5.89, serial="1234").items():
            with self.subTest(topic=topic):
                self.assertLessEqual(set(cfg), HA_KEYS)
                self.assertLessEqual(set(cfg['device']), HA_DEVICE_KEYS)
                device_class = cfg.get('device_class')
                if device_class in HA_UNITS:
                    self.assertIn(cfg['unit_of_measurement'], HA_UNITS[device_class])
                if 'options' in cfg:
                    self.assertEqual(device_class, 'enum')
                    self.assertNotIn('state_class', cfg)
                    self.assertNotIn('unit_of_measurement', cfg)
                if 'state_class' in cfg:
                    self.assertEqual(cfg['state_class'], 'measurement')
                self.assertIn(cfg.get('entity_category'), (None, 'diagnostic'))
                self.assertTrue(topic.endswith("/config"))
                if topic.startswith("homeassistant/binary_sensor/cloudwatcher_allsky/"):
                    # HA's binary_sensor takes none of these; its device class sets the icon
                    for field in ('unit_of_measurement', 'state_class', 'options',
                                  'suggested_display_precision', 'icon'):
                        self.assertNotIn(field, cfg)
                    self.assertIn(device_class, HA_BINARY_CLASSES)
                else:
                    self.assertTrue(topic.startswith(
                        "homeassistant/sensor/cloudwatcher_allsky/"))
                    self.assertTrue(cfg['icon'].startswith("mdi:"))

    def test_unique_ids_and_names(self):
        configs = list(all_configs().values())
        ids = [c['unique_id'] for c in configs]
        names = [c['name'] for c in configs]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(names), len(set(names)))
        self.assertTrue(all(i.startswith("cloudwatcher_allsky_") for i in ids))

    def test_reads_published_topic(self):
        cfg = all_configs()["homeassistant/sensor/cloudwatcher_allsky/skyir/config"]
        self.assertEqual(cfg['state_topic'], "cloudwatcher/allsky/skyir")
        self.assertEqual(cfg['value_template'], "{{ value_json.value }}")
        self.assertEqual(cfg['availability_topic'], "cloudwatcher/allsky/availability")
        self.assertEqual((cfg['device_class'], cfg['unit_of_measurement']),
                         ('temperature', '°C'))

    def test_heater_entities(self):
        configs = all_configs()
        base = "homeassistant/sensor/cloudwatcher_allsky/"
        power = configs[base + "heater/config"]
        target = configs[base + "heater_target/config"]
        mode = configs[base + "heater_mode/config"]
        for cfg in (power, target, mode):
            self.assertEqual(cfg['state_topic'], "cloudwatcher/allsky/heater")
        self.assertEqual(target['value_template'], "{{ value_json.target }}")
        self.assertEqual(mode['value_template'], "{{ value_json.mode }}")
        self.assertEqual(set(mode['options']),
                         {cf.HEATER_NORMAL, cf.HEATER_IMPULSE, cf.HEATER_HOLD, cf.HEATER_NO_DATA})

    def test_every_published_reading_is_described(self):
        """Readings the bridge publishes all have entities ( except 'status' )"""
        bridge_keys = {'skyir', 'ambir', 'ntc_temp', 'light', 'rain_temp', 'zvolt', 'mpsas',
                       'hum', 'hum_temp', 'abspress', 'relpress', 'atm_temp', 'rain_freq',
                       'wind', 'gust', 'clouds', 'dewpt', 'dew_delta', 'heater',
                       'rain_state'}
        self.assertEqual(set(hass.ENTITIES), bridge_keys)

    def test_rain_state_entities(self):
        configs = all_configs()
        state = configs["homeassistant/sensor/cloudwatcher_allsky/rain_state/config"]
        rain = configs["homeassistant/binary_sensor/cloudwatcher_allsky/rain_state_detected/config"]
        for cfg in (state, rain):
            self.assertEqual(cfg['state_topic'], "cloudwatcher/allsky/rain_state")
        self.assertEqual(set(state['options']), set(cf.RAIN_CONDITIONS))
        self.assertEqual(state['value_template'], "{{ value_json.value }}")
        self.assertEqual((rain['device_class'], rain['unique_id']),
                         ('moisture', 'cloudwatcher_allsky_rain_state_detected'))
        # the rain sensor reading keeps its own entity
        self.assertIn("homeassistant/sensor/cloudwatcher_allsky/rain_freq/config", configs)

    def test_rain_template(self):
        """ON for wet and rain, OFF for dry, None ( HA: unknown ) otherwise"""
        template = hass.ENTITIES['rain_state'][1].template
        try:
            import jinja2 # pylint: disable=import-outside-toplevel
        except ImportError:
            for part in ("('wet', 'rain') %}ON", "== 'dry' %}OFF", "{% else %}None"):
                self.assertIn(part, template)
            return
        render = jinja2.Environment().from_string(template).render
        for value, out in (("wet", "ON"), ("rain", "ON"), ("dry", "OFF"),
                           ("unknown", "None")):
            self.assertEqual(render(value_json={'value': value}), out)

    def test_hydreon_rain_signal(self):
        rec = Recorder()
        disc = hass.Discovery(rec.publish_topic, "cw")
        disc.update(['rain_freq'], {}, {'rain_freq': 'hydreon'})
        cfg = rec.topics[0][1]
        self.assertEqual((cfg['name'], cfg['entity_category']),
                         ("Rain sensor signal (Hydreon)", "diagnostic"))
        self.assertEqual(cfg['state_topic'], "cw/rain_freq")

    def test_device(self):
        cfg = all_configs(version=5.89, serial="1234")[
            "homeassistant/sensor/cloudwatcher_allsky/skyir/config"]
        self.assertEqual(cfg['device'], {
            'identifiers': ['cloudwatcher_allsky'], 'name': 'CloudWatcher allsky',
            'manufacturer': 'Lunatico Astro', 'model': 'AAG CloudWatcher',
            'sw_version': '5.89', 'serial_number': '1234'})
        self.assertNotIn('serial_number', all_configs()[
            "homeassistant/sensor/cloudwatcher_allsky/skyir/config"]['device'])

    def test_names(self):
        self.assertEqual(hass.default_name("cloudwatcher"), "CloudWatcher")
        self.assertEqual(hass.default_name("cloudwatcher/allsky"), "CloudWatcher allsky")
        self.assertEqual(hass.default_name("obs/cw2/"), "CloudWatcher cw2")
        self.assertEqual(hass.node_id("cloudwatcher/allsky"), "cloudwatcher_allsky")
        self.assertEqual(hass.node_id("my obs/cw #1"), "my_obs_cw__1")


class UpdateTest(unittest.TestCase):
    """Configs only for detected readings, and only when they change"""

    def setUp(self):
        self.rec = Recorder()
        self.disc = hass.Discovery(self.rec.publish_topic, "cw", prefix="ha", name="Roof",
                                   expire_after=120)

    def topics(self):
        return [t for t, _, _ in self.rec.topics]

    def test_only_detected(self):
        self.assertEqual(self.disc.update(['skyir', 'status', 'unknown_Z'], {}, {}), 1)
        self.assertEqual(self.topics(), ["ha/sensor/cw/skyir/config"])
        self.assertTrue(self.rec.topics[0][2])          # retained
        self.assertEqual(self.rec.topics[0][1]['device']['name'], "Roof")
        self.assertEqual(self.rec.topics[0][1]['expire_after'], 120)

    def test_not_repeated(self):
        self.disc.update(['skyir', 'ambir'], {}, {})
        self.assertEqual(self.disc.update(['skyir', 'ambir'], {}, {}), 0)
        self.assertEqual(self.disc.update(['skyir', 'ambir', 'wind'], {}, {}), 1)

    def test_republished_when_device_known(self):
        self.disc.update(['skyir', 'ambir'], {}, {})
        self.assertEqual(self.disc.update(['skyir', 'ambir'], {'version': 5.89}, {}), 2)

    def test_humidity_variants(self):
        self.disc.update(['hum', 'hum_temp'], {}, {'hum': 'low_res', 'hum_temp': 'low_res'})
        low = {t: c for t, c, _ in self.rec.topics}
        self.assertEqual(low["ha/sensor/cw/hum/config"]['suggested_display_precision'], 0)
        self.assertEqual(low["ha/sensor/cw/hum_temp/config"]['suggested_display_precision'], 0)
        self.assertEqual(self.disc.update(['hum', 'hum_temp'], {},
                                          {'hum': 'high_res', 'hum_temp': 'high_res'}), 2)
        high = {t: c for t, c, _ in self.rec.topics}
        self.assertEqual(high["ha/sensor/cw/hum/config"]['suggested_display_precision'], 1)
        self.assertEqual(high["ha/sensor/cw/hum/config"]['name'], "Humidity")


class BridgeDiscoveryTest(unittest.TestCase):
    """Discovery from the polling cycle"""

    def setUp(self):
        patcher = mock.patch.object(cf.time, "sleep", lambda s: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_bridge(self, responses, cycles=1, heater=False, **kwargs):
        """Bridge with discovery on a fake device; returns ( recorder, entity names )"""
        with mock.patch.object(cf.serial, "Serial", lambda **kw: FakeSerial(responses)):
            cw = cf.CloudWatcher("/dev/fake", 1222)
        rec = Recorder()
        disc = hass.Discovery(rec.publish_topic, "cw")
        bridge = cw2mqtt.Bridge(cw, rec, interval=0, discovery=disc,
                                heater=cf.RainHeater() if heater else None, **kwargs)
        with redirect_stdout(io.StringIO()):
            bridge.startup()
            for _ in range(cycles):
                bridge.cycle()
        names = {c['name'] for _, c, _ in rec.topics}
        return rec, names

    def test_basic_unit(self):
        """No RH sensor, no anemometer, no pressure sensor: no such entities"""
        _, names = self.run_bridge(BASIC)
        self.assertEqual(names, {
            "Sky IR temperature", "Sky temperature (corrected)",
            "Ambient temperature (IR sensor)", "Sky brightness (LDR)",
            "Rain sensor frequency", "Rain sensor temperature", "Supply voltage",
            "Rain condition", "Rain"})

    def test_full_unit(self):
        rec, names = self.run_bridge(FULL)
        self.assertLessEqual({"Humidity", "Ambient temperature (RH sensor)", "Dew point",
                              "Dew point margin", "Wind speed", "Wind gust"}, names)
        self.assertNotIn("Rain heater power", names)
        device = rec.topics[0][1]['device']
        self.assertEqual((device['serial_number'], device['sw_version']), ("1234", "5.89"))

    def test_new_light_sensor(self):
        responses = dict(BASIC)
        responses[b"C!"] = BASIC[b"C!"] + [blk("!8      25000")]
        _, names = self.run_bridge(responses)
        self.assertIn("Sky quality (MPSAS)", names)
        self.assertNotIn("Sky brightness (LDR)", names)

    def test_hydreon_unit(self):
        """Open rain NTC, no calibration yet: no rain temperature, no rain condition"""
        responses = dict(BASIC)
        responses[b"C!"] = [blk("!6        950"), blk("!4        200"), blk("!5       1023")]
        _, names = self.run_bridge(responses, rain_sensor=cf.RAIN_HYDREON, rain_limits=None)
        self.assertIn("Rain sensor signal (Hydreon)", names)
        for name in ("Rain sensor frequency", "Rain sensor temperature", "Rain condition", "Rain"):
            self.assertNotIn(name, names)

    def test_heater(self):
        _, names = self.run_bridge(BASIC, heater=True)
        self.assertLessEqual({"Rain heater power", "Rain heater target", "Rain heater mode"},
                             names)

    def test_configs_before_readings(self):
        rec, _ = self.run_bridge(BASIC)
        first_reading = min(rec.log.index(k) for k in ('skyir', 'ambir', 'status'))
        last_config = max(rec.log.index(t) for t, _, _ in rec.topics)
        self.assertLess(last_config, first_reading)

    def test_configs_sent_once(self):
        rec, _ = self.run_bridge(FULL, cycles=3)
        topics = [t for t, _, _ in rec.topics]
        self.assertEqual(len(topics), len(set(topics)))


if __name__ == "__main__":
    unittest.main()
