"""Tests for the CloudWatcher protocol library"""
# pylint: disable=missing-function-docstring
import math
import unittest
from unittest import mock

import CloudWatcher as cf
from tests.fake_serial import FakeSerial, BASIC, FULL, HANDSHAKE, blk


def make_cw(responses=None, hasl=0, **kwargs):
    """CloudWatcher on a fake port"""
    kwargs.setdefault("startup_delay", 0)
    with mock.patch.object(cf.serial, "Serial", lambda **kw: FakeSerial(responses)):
        return cf.CloudWatcher("/dev/fake", hasl, **kwargs)


def spec_sky(t_s, t_a, k):
    """Manual, appendix 6, with VB Sgn() semantics"""
    def sgn(x):
        return (x > 0) - (x < 0)
    if abs(k.k_2 / 10 - t_a) < 1:
        t67 = sgn(k.k_6) * sgn(t_a - k.k_2 / 10) * abs(k.k_2 / 10 - t_a)
    else:
        t67 = (k.k_6 / 10 * sgn(t_a - k.k_2 / 10)
               * (math.log(abs(k.k_2 / 10 - t_a)) / math.log(10) + k.k_7 / 100))
    t_d = ((k.k_1 / 100) * (t_a - k.k_2 / 10)
           + (k.k_3 / 100) * math.exp(k.k_4 / 1000 * t_a) ** (k.k_5 / 100) + t67)
    return round(t_s - t_d, 2)


class Sleepless(unittest.TestCase):
    """Skip the 50 ms polling sleeps in read_block"""
    def setUp(self):
        patcher = mock.patch.object(cf.time, "sleep", lambda s: None)
        patcher.start()
        self.addCleanup(patcher.stop)


class SkyModelTest(unittest.TestCase):
    """get_adjusted_sky against the manual's formula"""

    def test_sgn(self):
        self.assertEqual([cf.sgn(-2.5), cf.sgn(0), cf.sgn(0.0), cf.sgn(3)], [-1, 0, 0, 1])

    def test_k6_zero_near_k2_adds_nothing(self):
        """K6 = 0: the cold weather term must be 0, also within 1 degC of K2/10"""
        cw = make_cw()
        model = cf.SkyTemperatureModel(43, 50, 20, 30, 80, 0, 0)
        for t_a in (4.0, 4.5, 4.99, 5.0, 5.01, 5.5, 6.0, 6.5, -10, 30):
            with self.subTest(t_a=t_a):
                self.assertEqual(cw.get_adjusted_sky(-15, t_a, model),
                                 spec_sky(-15, t_a, model))

    def test_k6_nonzero(self):
        cw = make_cw()
        model = cf.SkyTemperatureModel(33, 0, 8, 100, 100, 12, 30)
        for t_a in (-20, -0.5, 0, 0.5, 15, 35):
            with self.subTest(t_a=t_a):
                self.assertEqual(cw.get_adjusted_sky(-10, t_a, model),
                                 spec_sky(-10, t_a, model))

    def test_default_model_is_simple_difference(self):
        self.assertEqual(make_cw().get_adjusted_sky(-15, 10), -25)

    def test_no_ambient_returns_none(self):
        self.assertIsNone(make_cw().get_adjusted_sky(-15))


class AmbientTemperatureTest(Sleepless):
    """Ambient temperature source selection"""

    def test_unknown_at_start(self):
        self.assertEqual(make_cw().ambient_temp, -999)

    def test_falls_back_to_ir_sensor_temperature(self):
        """No RH sensor: the IR sensor temperature (T!) is the ambient"""
        cw = make_cw(BASIC)
        cw.get_sensor_temp()
        self.assertEqual(cw.ambient_temp, 12.0)

    def test_prefers_rh_sensor(self):
        cw = make_cw(FULL)
        cw.get_sensor_temp()
        cw.get_hum_temp()
        self.assertAlmostEqual(cw.ambient_temp, 40 * 1.7572 - 46.85)

    def test_stale_reading_not_used(self):
        cw = make_cw(FULL)
        cw.get_hum_temp()
        with mock.patch.object(cf.time, "time", return_value=cf.time.time() + 3600):
            self.assertEqual(cw.ambient_temp, -999)

    def test_rh_error_value_does_not_become_ambient(self):
        """raw 100 is a sensor error: it must not set ambient to 128.87 degC"""
        cw = make_cw()
        cw.process_2(blk("!2       1200"))
        self.assertIsNone(cw.process_t(blk("!t        100")))
        self.assertEqual(cw.ambient_temp, 12.0)

    def test_previous_rh_reading_dropped_on_error(self):
        cw = make_cw()
        cw.process_t(blk("!t         40"))
        cw.process_t(blk("!t        100"))
        self.assertEqual(cw.ambient_temp, -999)

    def test_low_res_out_of_range(self):
        cw = make_cw()
        self.assertIsNone(cw.process_t(blk("!t        400")))     # 656 degC
        self.assertEqual(cw.ambient_temp, -999)

    def test_out_of_range_invalidates_rh_sensor(self):
        """Outside -40..80 degC both RH temperature and humidity are invalid"""
        cw = make_cw()
        # 65535 -> 128.87 degC
        self.assertIsNone(cw.process_th(blk("!th     65535")))
        self.assertEqual(cw.ambient_temp, -999)
        self.assertIsNone(cw.process_h(blk("!h         60")))
        self.assertIsNone(cw.process_hh(blk("!hh     30000")))
        # A good reading makes it valid again
        self.assertIsNotNone(cw.process_th(blk("!th     26000")))
        self.assertIsNotNone(cw.process_h(blk("!h         60")))

    def test_pressure_uses_fallback_ambient(self):
        cw = make_cw(hasl=1000)
        cw.process_2(blk("!2       1200"))
        res = cw.process_p(blk("!p      16000"))
        self.assertEqual([list(r)[0] for r in res], ['abspress', 'relpress'])


class HumidityTest(unittest.TestCase):
    """Relative humidity is limited to 0..100 %"""

    def test_low_res_clamped(self):
        cw = make_cw()
        self.assertEqual(cw.process_h(blk("!h         99"))['hum']['value'], 100)
        self.assertEqual(cw.process_h(blk("!h          2"))['hum']['value'], 0)
        self.assertEqual(cw.process_h(blk("!h         60"))['hum']['value'], 69.0)

    def test_low_res_error(self):
        self.assertIsNone(make_cw().process_h(blk("!h        100")))

    def test_high_res_clamped(self):
        cw = make_cw()
        self.assertEqual(cw.process_hh(blk("!hh     65000"))['hum']['value'], 100)
        self.assertEqual(cw.process_hh(blk("!hh       100"))['hum']['value'], 0)
        self.assertEqual(cw.process_hh(blk("!hh     32768"))['hum']['value'], 56.5)


class CommandTest(Sleepless):
    """Commands that change device state"""

    def test_set_shutdown_packet(self):
        cw = make_cw()
        cw.set_shutdown(delay=660, state=1, heat_power=50)
        units = math.floor(660 / 1.1)     # 600 = 0x0258
        self.assertEqual(cw.serial.written[-1],
                         bytes([ord("l"), units >> 8, units & 0xFF, 1, 50]) + b" " * 8 + b"!")
        self.assertEqual(len(cw.serial.written[-1]), 14)
        self.assertEqual(cw.serial.in_waiting, 0)     # handshake consumed

    def test_set_shutdown_round_trips_with_m(self):
        """What set_shutdown sends decodes back through process_m"""
        cw = make_cw()
        cw.set_shutdown(delay=3600, state=2, heat_power=10)
        payload = cw.serial.written[-1][1:5]
        cw.process_m(b"!m" + payload + b" " * 9)
        self.assertAlmostEqual(cw.auto_shutdown.delay, math.floor(3600 / 1.1) * 1.1)
        self.assertEqual((cw.auto_shutdown.switch, cw.auto_shutdown.heat), (2, 10))

    def test_set_shutdown_clamps(self):
        cw = make_cw()
        cw.set_shutdown(delay=10**9, state=7, heat_power=150)
        self.assertEqual(cw.serial.written[-1][1:5], bytes([0xFF, 0xFF, 2, 99]))
        cw.set_shutdown(delay=-5, state=-1, heat_power=-1)
        self.assertEqual(cw.serial.written[-1][1:5], bytes([0, 0, 0, 0]))

    def test_set_shutdown_refuses_bang_byte(self):
        """0x21 would end the command early in the firmware"""
        cw = make_cw()
        sent = len(cw.serial.written)
        with self.assertRaises(cf.CloudWatcherException):
            cw.set_shutdown(delay=60, state=0, heat_power=33)
        with self.assertRaises(cf.CloudWatcherException):
            cw.set_shutdown(delay=600, state=0, heat_power=50)   # 545 = 0x0221
        self.assertEqual(len(cw.serial.written), sent)

    def test_set_pwm_consumes_reply(self):
        cw = make_cw(BASIC)
        res = cw.set_pwm(512)
        self.assertEqual(cw.serial.written[-1], b"P0512!")
        self.assertEqual(res['pwm']['raw'], 512)
        self.assertEqual(cw.get_sky_irtemp()['skyir']['value'], -15.0)


class FramingTest(Sleepless):
    """read_block finds the block boundaries again after a lost or extra byte"""

    def reply(self, data):
        """CloudWatcher whose S! reply is exactly data"""
        cw = make_cw()
        cw.serial.raw[b"S!"] = data
        return cw

    def test_lost_byte(self):
        broken = blk("!2       1200")[:-1]          # 14 bytes
        cw = self.reply(broken + blk("!1      -1500") + HANDSHAKE)
        self.assertEqual(cw.get_sky_irtemp(), {'skyir': mock.ANY})
        self.assertEqual(cw.get_sky_irtemp()['skyir']['value'], -15.0)
        self.assertEqual(cw.errors, 0)

    def test_extra_bytes(self):
        cw = self.reply(b"\x00\xff" + blk("!1      -1500") + b"x" + HANDSHAKE)
        self.assertEqual(cw.get_sky_irtemp()['skyir']['value'], -15.0)
        self.assertEqual(cw.errors, 0)

    def test_reply_arriving_in_pieces(self):
        cw = make_cw(FULL)
        cw.serial.chunk = 4
        self.assertEqual(cw.get_values()['zvolt']['raw'], 950)
        self.assertEqual(cw.errors, 0)

    def test_binary_block_with_bang_byte(self):
        """Constants may contain 0x21; that is data, not a block start"""
        cw = make_cw()
        const = bytes([0x01, 0x21, 0x00, 0x00, 0x02, 0x30, 0x0d, 0x7a, 0x00, 0x0a, 0x00, 0x0a])
        cw.serial.raw[b"M!"] = b"!M" + const + b" " + HANDSHAKE
        cw.get_constants()
        self.assertAlmostEqual(cw.analog_cache.zener_voltage, (256 + 0x21) / 100)
        self.assertEqual(cw.constants.rain_beta, 0x0d7a)

    def test_binary_block_with_high_bytes(self):
        cw = make_cw()
        cw.serial.raw[b"m!"] = b"!m" + bytes([0x80, 0x00, 1, 50]) + b" " * 9 + HANDSHAKE
        res = cw.get_shutdown()
        self.assertAlmostEqual(res['auto_shutdown_delay']['value'], 0x8000 * 1.1)
        self.assertEqual(res['auto_shutdown_heater']['value'], 50)

    def test_no_handshake_counts_error(self):
        cw = make_cw()
        cw.serial.silent.add(b"S!")
        with mock.patch.object(cf, "REPLY_TIMEOUT", 0.01):
            self.assertEqual(cw.get_sky_irtemp(), {})
        self.assertEqual(cw.errors, 1)


class CommandFlowTest(Sleepless):
    """z! is only sent when needed"""

    def test_command_sent_alone(self):
        cw = make_cw()
        cw.get_sky_irtemp()
        cw.get_values()
        self.assertEqual(cw.serial.written, [b"S!", b"C!"])

    def test_stale_input_discarded(self):
        cw = make_cw()
        cw.serial.buf = blk("!1       9999") + HANDSHAKE
        self.assertEqual(cw.get_sky_irtemp()['skyir']['value'], -15.0)

    def test_timeout_resets_device_and_keeps_error(self):
        cw = make_cw()
        cw.serial.silent.add(b"S!")
        with mock.patch.object(cf, "REPLY_TIMEOUT", 0.01):
            cw.get_sky_irtemp()
        self.assertEqual(cw.serial.written, [b"S!", b"z!"])
        self.assertEqual(cw.errors, 1)
        cw.serial.silent.clear()
        cw.get_sky_irtemp()
        self.assertEqual(cw.errors, 0)

    def test_reset_serial_buffers(self):
        cw = make_cw()
        cw.reset_serial_buffers()
        self.assertEqual(cw.serial.written, [b"z!"])
        self.assertEqual(cw.errors, 0)


class DecodingTest(Sleepless):
    """Individual blocks"""

    def test_version_formats(self):
        cw = make_cw()
        self.assertEqual(cw.process_V(blk("!V        589"))['version']['value'], 5.89)
        self.assertEqual(cw.process_V(blk("!V       5.89"))['version']['value'], 5.89)

    def test_version_ending_in_nul(self):
        """Seen on a real unit ( serial 2640 ): the block ends with NUL, not a space"""
        block = b"!V        5.89\x00"
        self.assertEqual(len(block), cf.BLOCK_SIZE)
        cw = make_cw()
        self.assertEqual(cw.process_V(block)['version']['value'], 5.89)
        self.assertEqual(cw.process_K(b"!K       2640\x00")['serial']['value'], "2640")
        with mock.patch.object(cw, "serial", FakeSerial({b"B!": [block]})):
            self.assertEqual(cw.get_version()['version']['value'], 5.89)

    def test_rain_ntc_open_or_shorted(self):
        """A Hydreon adapter leaves the rain NTC open: raw 1022 .. 1023, no reading"""
        cw = make_cw()
        for raw in ("1023", "1022", "1005", "1000", "3", "0"):
            with self.subTest(raw=raw):
                self.assertIsNone(cw.process_5(blk("!5" + raw.rjust(11))))
        for raw, temp in (("600", 16.3), ("999", -47.7), ("990", -42.7), ("60", 119.1)):
            with self.subTest(raw=raw):
                self.assertEqual(cw.process_5(blk("!5" + raw.rjust(11)))['rain_temp']['value'],
                                 temp)
        cw.serial = FakeSerial({b"C!": [blk("!6        950"), blk("!5       1023")]})
        values = cw.get_values()
        self.assertNotIn('rain_temp', values)
        self.assertIn('zvolt', values)

    def test_rain_limits(self):
        limits = cf.RainLimits()
        for value, condition in ((3200, "dry"), (3500, "dry"), (3072, "dry"), (3071, "wet"),
                                 (2944, "wet"), (2800, "wet"),
                                 (2799, "rain"), (950, "rain"), (40, "rain"), (39, "unknown"),
                                 (0, "unknown"), (8000, "dry"), (8001, "unknown"),
                                 (None, "unknown")):
            with self.subTest(value=value):
                self.assertEqual(limits.condition(value), condition)
        hydreon = cf.RainLimits(dry=1500, wet=1400, unknown_below=100)
        self.assertEqual([hydreon.condition(v) for v in (2000, 1450, 500, 50)],
                         ["dry", "wet", "rain", "unknown"])
        self.assertEqual(set(cf.RAIN_CONDITIONS), {"dry", "wet", "rain", "unknown"})

    def test_rain_limits_order(self):
        for dry, wet, unknown in ((2800, 3200, 40), (3200, 3200, 40), (3200, 2800, 2800)):
            with self.subTest(limits=(dry, wet, unknown)), self.assertRaises(ValueError):
                cf.RainLimits(dry=dry, wet=wet, unknown_below=unknown)

    def test_atm_temp_below_zero(self):
        """Seen on obs2: below 0 degC the reading wraps to 65536 - n"""
        cw = make_cw()
        for block, value in (("!q       1970", 19.7), ("!q          4", 0.0),
                             ("!q      64960", -5.8), ("!q      65535", 0.0),
                             ("!q      64184", -13.5), ("!q       -576", -5.8)):
            with self.subTest(block=block):
                self.assertEqual(cw.process_q(blk(block))['atm_temp']['value'], value)

    def test_rain_frequency(self):
        res = make_cw().process_R(blk("!R       3300"))['rain_freq']
        self.assertEqual((res['value'], res['name'], res['unit']),
                         (3300, 'Rain Sensor Frequency', 'Hz'))

    def test_anemometer_models(self):
        block = blk("!w         10")
        self.assertEqual(make_cw().process_w(block)['wind']['value'], 11.4)
        gray = make_cw(wind_sensor=cf.WIND_GRAY)
        self.assertEqual(gray.process_w(block)['wind']['value'], 10)
        self.assertEqual(gray.process_w(blk("!w          0"))['wind']['value'], 0)

    def test_new_light_sensor_hides_synthesized_ldr(self):
        responses = dict(BASIC)
        responses[b"C!"] = BASIC[b"C!"] + [blk("!8      25000")]
        res = make_cw(responses).get_values()
        self.assertNotIn('light', res)
        self.assertIn('mpsas', res)

    def test_sqm_reference_default(self):
        """Lunatico's default SQReference"""
        self.assertEqual(make_cw().constants.sky_quality_refernce, 19.6)

    def test_sqm_reference(self):
        block = blk("!8      25000")      # 2.5 * log10(10) = 2.5
        self.assertEqual(make_cw(sky_quality_reference=19.6).process_8(block, 20)['mpsas']
                         ['value'], round(19.6 - 2.5 - 0.042 + 0.00212 * 20, 1))


class PortTest(unittest.TestCase):
    """Opening the port"""

    def test_startup_delay(self):
        with mock.patch.object(cf.time, "sleep") as sleep:
            make_cw(startup_delay=cf.STARTUP_DELAY)
        sleep.assert_called_once_with(2.0)

    def test_open_when_already_open(self):
        cw = make_cw()
        cw.open()
        cw.close()
        with mock.patch.object(cf.time, "sleep") as sleep:
            cw.open()
        self.assertTrue(cw.serial.is_open)
        sleep.assert_called_once_with(2.0)


if __name__ == "__main__":
    unittest.main()
