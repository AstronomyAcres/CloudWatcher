"""Tests for the MQTT bridge"""
# pylint: disable=missing-function-docstring
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import CloudWatcher as cf
from CloudWatcher import cw2mqtt
from tests.fake_serial import FakeSerial, BASIC, FULL, blk


class Recorder:
    """Collects what the bridge publishes"""
    def __init__(self):
        self.calls = []         # readings: ( key, payload, retain )
        self.topics = []        # other topics: ( topic, payload, retain )
        self.log = []           # everything, in order: key or topic

    def __call__(self, key, payload, retain=None):
        self.calls.append((key, json.loads(json.dumps(payload)), retain))
        self.log.append(key)

    def publish_topic(self, topic, payload, retain):
        """Publish to a full topic"""
        self.topics.append((topic, json.loads(json.dumps(payload)), retain))
        self.log.append(topic)

    def keys(self):
        """Published keys, in order"""
        return [c[0] for c in self.calls]

    def last(self, key):
        """Last payload published for key"""
        return [c[1] for c in self.calls if c[0] == key][-1]


class RainStateTest(unittest.TestCase):
    """The rain condition, published as rain_state next to rain_mvolt"""

    def bridge(self, **kwargs):
        rec = Recorder()
        return cw2mqtt.Bridge(mock.MagicMock(), rec, interval=0, **kwargs), rec

    def condition(self, samples, limits=cf.RainLimits()):
        bridge, rec = self.bridge(rain_limits=limits)
        bridge.update_rain_state({ 'rain_mvolt': { 'value': sum(samples) / len(samples),
                                                   'list': samples } }, 1)
        state = rec.last('rain_state')
        return state['value'], state['mvolt']

    def test_from_median_sample(self):
        """Not the average: 3200 3200 900 900 900 averages 1980, but it rains"""
        bridge, rec = self.bridge()
        last = { 'rain_mvolt': { 'value': 1980.0, 'list': [3200, 3200, 900, 900, 900] } }
        bridge.update_rain_state(last, 1000)
        self.assertEqual(rec.last('rain_state'), { 'name': 'Rain Condition', 'value': 'rain',
                                                   'mvolt': 900, 'epoch': 1000 })
        self.assertEqual(last['rain_mvolt']['value'], 1980.0)      # unchanged
        self.assertEqual(rec.keys(), ['rain_state'])

    def test_dry_jitter_and_glitches(self):
        """allsky, dry, reads 3199 in some samples; obs2 once read 2085 among 2605s"""
        self.assertEqual(self.condition([3200, 3199, 3200, 3200, 3199]), ('dry', 3200))
        self.assertEqual(self.condition([3200, 3200, 3200, 3200, 900]), ('dry', 3200))
        self.assertEqual(self.condition([2605, 2606, 2085, 2606, 2603],
                                        cf.RainLimits(2400, 2300, 100)), ('dry', 2605))

    def test_two_levels_never_in_between(self):
        """A Hydreon reads dry or rain: the condition is one of them, never 'wet'"""
        hydreon = cf.RainLimits(1500, 1400, 100)
        self.assertEqual(self.condition([2000, 2000, 500, 500, 500], hydreon), ('rain', 500))
        self.assertEqual(self.condition([2000, 2000, 2000, 500, 500], hydreon), ('dry', 2000))
        self.assertEqual(self.condition([2000, 500, 500, 2000], hydreon), ('rain', 500))

    def test_single_sample(self):
        bridge, rec = self.bridge()
        bridge.update_rain_state({ 'rain_mvolt': { 'value': 3200 } }, 1)
        self.assertEqual(rec.last('rain_state')['value'], 'dry')

    def test_no_rain_reading_or_no_limits(self):
        bridge, rec = self.bridge()
        bridge.update_rain_state({}, 1)
        bridge, rec2 = self.bridge(rain_limits=None)
        bridge.update_rain_state({ 'rain_mvolt': { 'value': 900 } }, 1)
        self.assertEqual(rec.calls + rec2.calls, [])

    def test_custom_limits(self):
        bridge, rec = self.bridge(rain_limits=cf.RainLimits(1500, 1400, 100))
        bridge.update_rain_state({ 'rain_mvolt': { 'value': 2000 } }, 1)
        self.assertEqual(rec.last('rain_state')['value'], 'dry')


class BridgeTestCase(unittest.TestCase):
    """Bridge on a fake device, without real sleeps or console noise"""

    def setUp(self):
        patcher = mock.patch.object(cf.time, "sleep", lambda s: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_bridge(self, responses):
        """Bridge, recorder and captured stdout"""
        with mock.patch.object(cf.serial, "Serial", lambda **kw: FakeSerial(responses)):
            cw = cf.CloudWatcher("/dev/fake", 0)
        rec = Recorder()
        return cw2mqtt.Bridge(cw, rec, interval=0), rec

    def cycles(self, bridge, count=1):
        """Run cycles quietly; returns the last status"""
        status = None
        with redirect_stdout(io.StringIO()):
            for _ in range(count):
                status = bridge.cycle()
        return status


class TrimListTest(unittest.TestCase):
    """Outlier filter ( avg +/- 1 stdev )"""

    def test_drops_outlier(self):
        self.assertEqual(cw2mqtt.trim_list([10, 10, 10, 10, 100]), [10, 10, 10, 10])

    def test_keeps_identical_values(self):
        self.assertEqual(cw2mqtt.trim_list([5, 5, 5]), [5, 5, 5])

    def test_never_empty(self):
        self.assertEqual(cw2mqtt.trim_list([0, 10]), [0, 10])


class BasicUnitTest(BridgeTestCase):
    """Older unit: no RH sensor, no anemometer"""

    def test_cycles_without_crashing(self):
        bridge, rec = self.make_bridge(BASIC)
        status = self.cycles(bridge, 3)
        self.assertIn('skyir', status)
        self.assertNotIn('gust', rec.keys())
        self.assertNotIn('dewpt', rec.keys())
        self.assertEqual(rec.keys()[-1], 'status')

    def test_clouds_use_ir_sensor_temperature(self):
        bridge, rec = self.make_bridge(BASIC)
        self.cycles(bridge)
        expected = bridge.cw.get_adjusted_sky(-15.0, 12.0, cw2mqtt.DEFAULT_SKY_MODEL)
        self.assertEqual(rec.last('clouds')['value'], round(expected, 1))

    def test_no_clouds_without_any_ambient(self):
        responses = dict(BASIC)
        del responses[b"T!"]
        bridge, rec = self.make_bridge(responses)
        self.cycles(bridge, 2)
        self.assertNotIn('clouds', rec.keys())
        self.assertEqual(bridge.cloud_list, [])

    def test_rain_state_next_to_rain_mvolt(self):
        bridge, rec = self.make_bridge(BASIC)
        status = self.cycles(bridge)
        self.assertEqual(rec.last('rain_mvolt')['value'], 3300)      # as before
        self.assertEqual(rec.last('rain_state')['value'], 'dry')
        self.assertEqual(status['rain_state']['mvolt'], 3300)
        responses = dict(BASIC)
        responses[b"E!"] = [blk("!R        950")]
        bridge, rec = self.make_bridge(responses)
        self.cycles(bridge)
        self.assertEqual((rec.last('rain_mvolt')['value'], rec.last('rain_state')['value']),
                         (950, 'rain'))

    def test_open_rain_ntc_not_published(self):
        responses = dict(BASIC)
        responses[b"C!"] = [blk("!6        950"), blk("!4        200"), blk("!5       1023")]
        bridge, rec = self.make_bridge(responses)
        status = self.cycles(bridge)
        self.assertNotIn('rain_temp', rec.keys())
        self.assertIn('rain_state', status)

    def test_custom_sky_model(self):
        bridge, rec = self.make_bridge(BASIC)
        bridge.sky_model = cf.SkyTemperatureModel(100, 0, 0, 0, 0, 0, 0)
        self.cycles(bridge)
        self.assertEqual(rec.last('clouds')['value'], -27.0)     # -15 - 12

    def test_startup_is_retained(self):
        bridge, rec = self.make_bridge(BASIC)
        with redirect_stdout(io.StringIO()):
            bridge.startup()
        self.assertIn('serial', rec.keys())
        self.assertTrue(all(c[2] is True for c in rec.calls))
        self.assertEqual(bridge.cw.serial.written[0], b"z!")

    def test_cycle_sends_no_resets(self):
        bridge, _ = self.make_bridge(FULL)
        with redirect_stdout(io.StringIO()):
            bridge.startup()
        bridge.cw.serial.written.clear()
        self.cycles(bridge)
        written = bridge.cw.serial.written
        self.assertNotIn(b"z!", written)
        self.assertEqual(len(written), 5 * len(cw2mqtt.POLLED))


class FullUnitTest(BridgeTestCase):
    """Unit with RH sensor and anemometer"""

    def test_gust_dewpoint_clouds(self):
        bridge, rec = self.make_bridge(FULL)
        status = self.cycles(bridge, 2)
        self.assertEqual(rec.last('gust')['value'], 11.4)
        self.assertEqual(status['hum']['value'], 69.0)
        self.assertIn('dewpt', status)
        self.assertIn('clouds', status)
        # wind keeps a rolling list across cycles
        self.assertEqual(len(bridge.lists['wind']), 10)

    def test_wind_lost_drops_gust(self):
        """No stale gust once the anemometer stops answering"""
        bridge, rec = self.make_bridge(FULL)
        self.cycles(bridge)
        del bridge.cw.serial.responses[b"V!"]
        rec.calls.clear()
        status = self.cycles(bridge)
        self.assertNotIn('gust', rec.keys())
        self.assertNotIn('gust', status)

    def test_averages_without_outlier(self):
        bridge, rec = self.make_bridge(FULL)
        answers = iter([blk("!1      -1500")] * 4 + [blk("!1       2000")])
        real_write = bridge.cw.serial.write

        def write(data):
            if data == b"S!":
                bridge.cw.serial.responses[b"S!"] = [next(answers)]
            return real_write(data)
        bridge.cw.serial.write = write
        self.cycles(bridge)
        self.assertEqual(rec.last('skyir')['value'], -15.0)


class RobustnessTest(BridgeTestCase):
    """Unexpected replies must not stop the bridge"""

    def test_unknown_block_ignored(self):
        responses = dict(FULL)
        responses[b"C!"] = FULL[b"C!"] + [blk("!Z  future")]
        bridge, rec = self.make_bridge(responses)
        status = self.cycles(bridge, 2)
        self.assertNotIn('unknown_Z', rec.keys())
        self.assertIn('zvolt', status)

    def test_non_numeric_value_ignored(self):
        responses = dict(FULL)
        responses[b"E!"] = [blk("!X")]          # switch state, value "open"
        bridge, rec = self.make_bridge(responses)
        self.cycles(bridge)
        self.assertNotIn('switch', rec.keys())

    def test_garbage_ignored(self):
        responses = dict(FULL)
        responses[b"S!"] = [blk(b"!1  \xff\xfe garbage")]
        bridge, rec = self.make_bridge(responses)
        status = self.cycles(bridge)
        self.assertNotIn('skyir', status)
        self.assertNotIn('clouds', rec.keys())


class SilentCommandTest(BridgeTestCase):
    """Commands that get no reply at all"""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(cf, "REPLY_TIMEOUT", 0.01)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_absent_sensor_skipped(self):
        bridge, _ = self.make_bridge(FULL)
        bridge.cw.serial.silent.add(b"p!")
        self.cycles(bridge)
        sent = bridge.cw.serial.written
        self.assertEqual(sent.count(b"p!"), cw2mqtt.MAX_TIMEOUTS)
        before = sent.count(b"p!")
        self.cycles(bridge, 3)
        self.assertEqual(sent.count(b"p!"), before)
        self.assertEqual(sent.count(b"S!"), 20)

    def test_absent_sensor_retried(self):
        bridge, _ = self.make_bridge(FULL)
        bridge.cw.serial.silent.add(b"p!")
        self.cycles(bridge)
        bridge.cw.serial.silent.clear()
        bridge.cw.serial.responses[b"p!"] = [blk("!p      16000")]
        status = self.cycles(bridge, cw2mqtt.SKIP_CYCLES + 1)
        self.assertIn('abspress', status)

    def test_silent_device_skips_nothing(self):
        bridge, _ = self.make_bridge(FULL)
        bridge.cw.serial.dead = True
        self.cycles(bridge, 2)
        self.assertEqual(bridge.skip, {})


class ConstantsTest(BridgeTestCase):
    """The electrical constants ( M! ) are read until they are known"""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(cf, "REPLY_TIMEOUT", 0.01)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_read_at_startup(self):
        bridge, rec = self.make_bridge(BASIC)
        with redirect_stdout(io.StringIO()):
            bridge.startup()
        self.assertEqual(bridge.constants, "device")
        self.assertEqual(rec.last('rain_beta')['value'], 3450)
        self.cycles(bridge, 2)
        self.assertEqual(bridge.cw.serial.written.count(b"M!"), 1)

    def test_retried_after_timeout(self):
        bridge, rec = self.make_bridge(BASIC)
        bridge.cw.serial.silent.add(b"M!")
        with redirect_stdout(io.StringIO()) as out:
            bridge.startup()
            for _ in range(2):
                bridge.cycle()
        self.assertIsNone(bridge.constants)
        self.assertEqual(out.getvalue().count("Could not read the electrical constants"), 1)
        bridge.cw.serial.silent.clear()
        self.cycles(bridge)
        self.assertEqual(bridge.constants, "device")
        self.assertEqual(bridge.cw.serial.written.count(b"M!"), 4)
        self.assertTrue([c for c in rec.calls if c[0] == 'zener_voltage' and c[2] is True])
        self.cycles(bridge)
        self.assertEqual(bridge.cw.serial.written.count(b"M!"), 4)

    def test_old_firmware_uses_defaults(self):
        """Firmware before 3.xx answers M! with a handshake only"""
        responses = dict(BASIC)
        del responses[b"M!"]
        bridge, rec = self.make_bridge(responses)
        with redirect_stdout(io.StringIO()):
            bridge.startup()
        self.cycles(bridge)
        self.assertEqual(bridge.constants, "defaults")
        self.assertEqual(bridge.cw.serial.written.count(b"M!"), 1)
        self.assertNotIn('zener_voltage', rec.keys())

    def test_heater_waits_for_constants(self):
        bridge, rec = self.make_bridge(BASIC)
        bridge.cw.serial.silent.add(b"M!")
        bridge.cw.serial.pwm = 900
        bridge.heater = cf.RainHeater()
        with redirect_stdout(io.StringIO()):
            bridge.startup()
        self.cycles(bridge)
        self.assertEqual(rec.last('heater')['mode'], 'no_data')
        self.assertEqual(bridge.cw.serial.pwm, round(10 * 1023 / 100))
        bridge.cw.serial.silent.clear()
        self.cycles(bridge)
        self.assertEqual(rec.last('heater')['mode'], 'normal')


class HeaterBridgeTest(BridgeTestCase):
    """Rain sensor heater control in the polling cycle"""

    def heated_bridge(self, responses=None, pwm=0):
        """Bridge with heater control on, device heater at pwm"""
        bridge, rec = self.make_bridge(BASIC if responses is None else responses)
        bridge.cw.serial.pwm = pwm
        bridge.heater = cf.RainHeater()
        with redirect_stdout(io.StringIO()):
            bridge.startup()
        return bridge, rec

    def test_off_by_default(self):
        bridge, rec = self.make_bridge(BASIC)
        with redirect_stdout(io.StringIO()):
            bridge.startup()
        self.cycles(bridge, 2)
        self.assertFalse([c for c in bridge.cw.serial.written if c[:1] in (b"P", b"Q")])
        self.assertNotIn('heater', rec.keys())

    def test_sets_heater_each_cycle(self):
        bridge, rec = self.heated_bridge()
        bridge.clock = iter(range(0, 1000, 10)).__next__     # 10 s per cycle
        status = self.cycles(bridge)
        # ambient 12 ( IR sensor ) -> target 16.8; rain sensor 16.3: 0.5 low -> +1 %
        self.assertEqual(status['heater']['target'], 16.8)
        self.assertEqual(rec.last('heater')['value'], 11.0)
        self.assertEqual(rec.last('heater')['mode'], 'normal')
        self.assertEqual(bridge.cw.serial.written[-1], b"P0113!")     # 11 % of 1023
        self.assertEqual(rec.last('heater')['pwm'], 113)
        self.cycles(bridge)
        self.assertEqual(bridge.cw.serial.pwm, round(12 * 1023 / 100))

    def test_starts_from_device_power(self):
        bridge, _ = self.heated_bridge(pwm=512)
        self.assertAlmostEqual(bridge.heater.power, 512 * 100 / 1023, places=1)

    def test_no_rain_sensor_reading_gives_minimum(self):
        responses = dict(BASIC)
        responses[b"C!"] = BASIC[b"C!"][:2]          # no !5 block
        bridge, rec = self.heated_bridge(responses, pwm=900)
        self.cycles(bridge)
        self.assertEqual(rec.last('heater')['mode'], 'no_data')
        self.assertEqual(bridge.cw.serial.pwm, round(10 * 1023 / 100))

    def test_exit_leaves_heater_at_minimum(self):
        bridge, _ = self.heated_bridge(pwm=900)
        bridge.heater.power = 100

        def interrupted(*args):
            raise SystemExit(0)
        with mock.patch.object(cw2mqtt.Bridge, "cycle", interrupted), \
             redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            bridge.run()
        self.assertEqual(bridge.cw.serial.written[-1], b"P0102!")     # 10 %

    def test_exit_with_device_gone(self):
        bridge, _ = self.heated_bridge()

        def unplugged(*args):
            raise OSError("device gone")
        with mock.patch.object(bridge.cw, "set_pwm", unplugged), \
             redirect_stdout(io.StringIO()) as out:
            bridge.stop_heater()
        self.assertIn("Could not set the rain heater", out.getvalue())


class MainTest(unittest.TestCase):
    """Command line and MQTT setup"""

    def test_no_broker_prints_instead_of_crashing(self):
        with mock.patch.object(cf.serial, "Serial", lambda **kw: FakeSerial(BASIC)), \
             mock.patch.object(cw2mqtt.Bridge, "run", lambda self: self.startup()), \
             mock.patch.object(cf.time, "sleep", lambda s: None), \
             mock.patch.object(cw2mqtt, "make_mqtt_publisher") as mqtt_pub:
            out = io.StringIO()
            with redirect_stdout(out):
                cw2mqtt.main(["-p", "/dev/fake", "-t", "cw"])
        mqtt_pub.assert_not_called()
        self.assertIn('cw/serial {"name": "Serial Number", "value": "1234"}', out.getvalue())

    def test_sensor_options(self):
        with mock.patch.object(cf, "CloudWatcher") as ctor, \
             mock.patch.object(cw2mqtt.Bridge, "run", lambda self: None):
            cw2mqtt.main(["-p", "/dev/fake", "-a", "gray", "-s", "19.6", "-e", "1222"])
        ctor.assert_called_once_with("/dev/fake", 1222, wind_sensor=cf.WIND_GRAY,
                                     sky_quality_reference=19.6)

    def run_main(self, argv):
        """Run main() and return the Bridge it built"""
        bridges = []

        def run(bridge):
            bridges.append(bridge)
        with mock.patch.object(cf, "CloudWatcher"), \
             mock.patch.object(cw2mqtt.Bridge, "run", run), \
             redirect_stdout(io.StringIO()):
            cw2mqtt.main(["-p", "/dev/fake"] + argv)
        return bridges[0]

    def test_sky_model_default(self):
        self.assertEqual(self.run_main([]).sky_model, cw2mqtt.DEFAULT_SKY_MODEL)

    def test_sky_model_option(self):
        model = self.run_main(["-k", "33", "0", "8", "100", "100", "-1.5", "0"]).sky_model
        self.assertEqual(model, cf.SkyTemperatureModel(33, 0, 8, 100, 100, -1.5, 0))
        self.assertEqual(self.run_main(["--sky-model"] + ["1"] * 7).sky_model,
                         cf.SkyTemperatureModel(*[1.0] * 7))

    def test_sky_model_needs_seven_values(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.run_main(["-k", "33", "0", "8"])

    def test_heater_off_unless_asked(self):
        self.assertIsNone(self.run_main([]).heater)

    def test_heater_defaults(self):
        heater = self.run_main(["--heater"]).heater
        self.assertEqual(heater.config, cf.RainHeaterConfig())

    def test_heater_options(self):
        heater = self.run_main([
            "--heater", "--heater-low", "-5", "8", "--heater-high", "15", "3",
            "--heater-min", "15", "--heater-impulse", "12", "90", "900",
            "--rain-dry", "2900"]).heater
        self.assertEqual(heater.config, cf.RainHeaterConfig(
            low_temp=-5, low_delta=8, high_temp=15, high_delta=3, min_power=15,
            impulse_temp=12, impulse_duration=90, impulse_cycle=900, dry_threshold=2900))

    def test_rain_defaults(self):
        bridge = self.run_main([])
        self.assertEqual((bridge.rain_sensor, bridge.rain_limits),
                         (cf.RAIN_CAPACITIVE, cf.RainLimits()))

    def test_rain_options(self):
        bridge = self.run_main(["--rain-dry", "3000", "--rain-wet", "2500", "--rain-unknown",
                                "100", "--heater"])
        self.assertEqual(bridge.rain_limits, cf.RainLimits(3000, 2500, 100))
        # the heater's dry / unknown limits are the same
        self.assertEqual((bridge.heater.config.dry_threshold,
                          bridge.heater.config.unknown_below), (3000, 100))

    def test_hydreon(self):
        bridge = self.run_main(["--rain-sensor", "hydreon"])
        self.assertEqual(bridge.rain_sensor, cf.RAIN_HYDREON)
        self.assertIsNone(bridge.rain_limits)        # not calibrated: no rain_state
        bridge = self.run_main(["--rain-sensor", "hydreon", "--rain-dry", "1500",
                                "--rain-wet", "1400", "--rain-unknown", "100"])
        self.assertEqual(bridge.rain_limits, cf.RainLimits(1500, 1400, 100))

    def test_rain_option_errors(self):
        for argv in (["--rain-sensor", "hydreon", "--heater"],
                     ["--rain-sensor", "hydreon", "--rain-dry", "1500"],
                     ["--rain-dry", "2700"],                 # below the default wet 2800
                     ["--rain-wet", "3000", "--rain-dry", "3000"],
                     ["--rain-unknown", "2900"],
                     ["--rain-sensor", "optical"]):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), \
                 self.assertRaises(SystemExit):
                self.run_main(argv)

    def test_heater_option_errors(self):
        for argv in (["--heater-high", "0", "4"], ["--heater-min", "120"],
                     ["--heater-impulse", "10", "-60", "600"]):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), \
                 self.assertRaises(SystemExit):
                self.run_main(["--heater"] + argv)

    def test_sigterm_handled(self):
        with mock.patch.object(cw2mqtt.signal, "signal") as handlers:
            self.run_main([])
        self.assertIn(mock.call(cw2mqtt.signal.SIGTERM, cw2mqtt.signal_handler),
                      handlers.call_args_list)

    @staticmethod
    def mqtt_publisher(retain=False):
        """MqttPublisher on a mock paho client; returns ( publisher, client, constructor )"""
        import paho.mqtt.client as mqtt # pylint: disable=import-outside-toplevel
        client = mock.MagicMock()
        client.publish.return_value.rc = mqtt.MQTT_ERR_SUCCESS
        with mock.patch.object(mqtt, "Client", return_value=client) as ctor:
            publisher = cw2mqtt.make_mqtt_publisher("broker.local", "cw", retain=retain)
        return publisher, client, ctor

    @staticmethod
    def connack(name="Success"):
        """A CONNACK result: a reason code with paho 2.x, the return code with 1.x"""
        from paho.mqtt import reasoncodes # pylint: disable=import-outside-toplevel
        if not hasattr(reasoncodes, "ReasonCode"):              # paho 1.x
            return {"Success": 0, "Not authorized": 5}[name]
        from paho.mqtt.packettypes import PacketTypes # pylint: disable=import-outside-toplevel
        return reasoncodes.ReasonCode(PacketTypes.CONNACK, name)

    def connect(self, publisher, client, name="Success"):
        with redirect_stdout(io.StringIO()):
            publisher.on_connect(client, None, {}, self.connack(name), None)

    def test_mqtt_publisher_runs_network_loop(self):
        publisher, client, ctor = self.mqtt_publisher()
        # no fixed client id: several instances can share a broker
        self.assertEqual(ctor.call_args.args[1:], ())
        self.assertNotIn("client_id", ctor.call_args.kwargs)
        client.will_set.assert_called_once_with("cw/availability", "offline", retain=True)
        client.connect_async.assert_called_once_with("broker.local", port=1883)
        client.loop_start.assert_called_once()
        client.reconnect_delay_set.assert_called_once()

        self.connect(publisher, client)
        client.publish.assert_called_with("cw/availability", "online", retain=True)
        publisher("skyir", {"value": 1})
        client.publish.assert_called_with("cw/skyir", '{"value": 1}', retain=False)
        publisher("serial", {"value": "1"}, True)
        client.publish.assert_called_with("cw/serial", '{"value": "1"}', retain=True)
        publisher.publish_topic("ha/sensor/x/config", {"name": "X"}, True)
        client.publish.assert_called_with("ha/sensor/x/config", '{"name": "X"}', retain=True)

    def test_retained_sent_again_on_connect(self):
        """Retained messages published while disconnected are not lost"""
        publisher, client, _ = self.mqtt_publisher()
        publisher("serial", {"value": "1234"}, True)
        publisher("skyir", {"value": -15})                       # not retained: dropped
        publisher.publish_topic("ha/sensor/x/config", {"name": "X"}, True)
        client.publish.assert_not_called()

        self.connect(publisher, client)
        sent = [c.args for c in client.publish.call_args_list]
        self.assertEqual(sent, [("cw/availability", "online"),
                                ("cw/serial", '{"value": "1234"}'),
                                ("ha/sensor/x/config", '{"name": "X"}')])
        # and again after a reconnect, e.g. a broker restart
        client.publish.reset_mock()
        with redirect_stdout(io.StringIO()):
            publisher.on_disconnect(client, None, {}, 0, None)
        publisher("serial", {"value": "1234"}, True)             # while disconnected
        client.publish.assert_not_called()
        self.connect(publisher, client)
        self.assertEqual(client.publish.call_count, 3)

    def test_retain_option(self):
        publisher, client, _ = self.mqtt_publisher(retain=True)
        self.connect(publisher, client)
        publisher("skyir", {"value": 1})
        client.publish.assert_called_with("cw/skyir", '{"value": 1}', retain=True)

    def test_failed_connect(self):
        publisher, client, _ = self.mqtt_publisher()
        self.connect(publisher, client, "Not authorized")
        self.assertFalse(publisher.connected.is_set())
        client.publish.assert_not_called()

    def test_paho_1_callbacks(self):
        publisher, client, _ = self.mqtt_publisher()
        with redirect_stdout(io.StringIO()):
            publisher.on_connect(client, None, {}, 5)            # 1.x: refused
            self.assertFalse(publisher.connected.is_set())
            publisher.on_connect(client, None, {}, 0)            # 1.x: ok
            self.assertTrue(publisher.connected.is_set())
            publisher.on_disconnect(client, None, 0)

    def test_close_announces_offline(self):
        publisher, client, _ = self.mqtt_publisher()
        self.connect(publisher, client)
        publisher.close()
        client.publish.assert_called_with("cw/availability", "offline", retain=True)
        client.disconnect.assert_called_once()
        client.loop_stop.assert_called_once()

    def test_ha_discovery_off_by_default(self):
        self.assertIsNone(self.run_main([]).discovery)

    def test_ha_discovery_options(self):
        with redirect_stdout(io.StringIO()):
            disc = self.run_main(["--ha-discovery", "-t", "obs/roof", "-i", "60"]).discovery
        self.assertEqual((disc.prefix, disc.name, disc.node, disc.expire_after),
                         ("homeassistant", "CloudWatcher roof", "obs_roof", 300))
        disc = self.run_main(["--ha-discovery", "--ha-prefix", "ha", "--ha-name", "Roof"]
                             ).discovery
        self.assertEqual((disc.prefix, disc.name, disc.expire_after), ("ha", "Roof", 120))

    def test_main_closes_publisher(self):
        publisher = mock.MagicMock()
        with mock.patch.object(cw2mqtt, "make_mqtt_publisher", return_value=publisher):
            self.run_main(["-b", "broker.local"])
        publisher.wait_connected.assert_called_once()
        publisher.close.assert_called_once()

if __name__ == "__main__":
    unittest.main()
