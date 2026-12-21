"""Tests for the CloudWatcher protocol library"""
import math
import unittest
from unittest import mock

import CloudWatcher as cf
from tests.fake_serial import FakeSerial, BASIC, FULL, blk


def make_cw(responses=None, hasl=0):
    """CloudWatcher on a fake port"""
    with mock.patch.object(cf.serial, "Serial", lambda **kw: FakeSerial(responses)):
        return cf.CloudWatcher("/dev/fake", hasl)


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


if __name__ == "__main__":
    unittest.main()
