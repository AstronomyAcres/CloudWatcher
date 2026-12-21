"""Tests for the rain sensor heater control ( RainSensorHeaterAlgorithm.pdf )"""
# pylint: disable=missing-function-docstring
import unittest

import CloudWatcher as cf

DRY = 3500
WET = 3000


class TargetTest(unittest.TestCase):
    """Target temperature from the Low / High settings"""

    def test_document_example(self):
        heater = cf.RainHeater()
        self.assertEqual(heater.target_temp(-10), 6)      # below 0: kept at 6 degC
        self.assertEqual(heater.target_temp(0), 6)
        self.assertEqual(heater.target_temp(10), 15)      # delta 5, halfway from 6 to 4
        self.assertEqual(heater.target_temp(20), 24)
        self.assertEqual(heater.target_temp(30), 34)      # above 20: ambient + 4

    def test_continuous_at_the_limits(self):
        heater = cf.RainHeater(cf.RainHeaterConfig(low_temp=-5, low_delta=8,
                                                   high_temp=15, high_delta=3))
        for edge in (-5, 15):
            with self.subTest(edge=edge):
                self.assertAlmostEqual(heater.target_temp(edge - 1e-9),
                                       heater.target_temp(edge + 1e-9), places=6)
        self.assertEqual(heater.target_temp(-20), 3)      # low_temp + low_delta


class StepTest(unittest.TestCase):
    """Power change table, for the 10 s read cycle of the document"""

    def test_table(self):
        cases = [(9, 40), (8, 20), (5, 20), (3.5, 10), (2.5, 6), (1.5, 4),
                 (0.7, 2), (0.4, 1), (0.3, 0), (0, 0)]
        for difference, change in cases:
            with self.subTest(difference=difference):
                self.assertEqual(cf.RainHeater.step(difference, 10), change)
                self.assertEqual(cf.RainHeater.step(-difference, 10), change)

    def test_limits_are_strict(self):
        """'> 1 degC' means a 1 degC difference takes the next row"""
        self.assertEqual(cf.RainHeater.step(1, 10), 2)
        self.assertEqual(cf.RainHeater.step(2, 10), 4)

    def test_scaled_to_read_cycle(self):
        self.assertEqual(cf.RainHeater.step(9, 15), 60)
        self.assertEqual(cf.RainHeater.step(1.5, 5), 2)


class RegulationTest(unittest.TestCase):
    """Steps 1 and 2 of the internal algorithm"""

    def test_cold_sensor_heats_more(self):
        heater = cf.RainHeater(power=30)
        # ambient 10 -> target 15; sensor 10: 5 degC too cold -> +20 %
        self.assertEqual(heater.update(10, 10, DRY, now=0), 50)
        self.assertEqual(heater.mode, cf.HEATER_NORMAL)
        self.assertEqual(heater.target, 15)

    def test_warm_sensor_heats_less_down_to_minimum(self):
        heater = cf.RainHeater(power=30)
        self.assertEqual(heater.update(10, 20, DRY, now=0), 10)      # 30 - 20, = min
        self.assertEqual(heater.update(10, 20, DRY, now=10), 10)     # stays at min

    def test_never_above_100(self):
        heater = cf.RainHeater(power=90)
        self.assertEqual(heater.update(10, 0, DRY, now=0), 100)

    def test_period_from_update_times(self):
        heater = cf.RainHeater(power=30)
        heater.update(10, 15, DRY, now=0)                 # on target: no change
        self.assertEqual(heater.update(10, 13.9, DRY, now=20), 38)   # 1.1 degC low: 4 % * 2
        self.assertEqual(heater.update(10, 13.9, DRY, now=1000), 62) # capped at 60 s: 4 * 6

    def test_starts_at_minimum(self):
        self.assertEqual(cf.RainHeater().power, 10)
        self.assertEqual(cf.RainHeater(power=2).power, 10)

    def test_unknown_temperatures_give_minimum(self):
        heater = cf.RainHeater(power=80)
        self.assertEqual(heater.update(None, 10, DRY, now=0), 10)
        self.assertEqual(heater.mode, cf.HEATER_NO_DATA)
        self.assertEqual(heater.update(10, None, DRY, now=10), 10)
        heater.update(10, 10, DRY, now=20)
        self.assertEqual(heater.mode, cf.HEATER_NORMAL)

    def test_status(self):
        heater = cf.RainHeater()
        heater.update(10, 10, DRY, now=0)
        self.assertEqual(heater.status(), {'heater': {
            'name': 'Rain Sensor Heater', 'value': 30, 'unit': '%',
            'mode': 'normal', 'target': 15}})


class ImpulseTest(unittest.TestCase):
    """Step 3: the heat impulse dries a sensor that stays wet"""

    def run_wet(self, heater, until, rain_temp=15, start=0):
        """Wet readings every 10 s up to 'until'"""
        for now in range(start, until + 1, 10):
            heater.update(10, rain_temp, WET, now)

    def test_full_impulse(self):
        heater = cf.RainHeater()
        self.run_wet(heater, 590)
        self.assertEqual(heater.mode, cf.HEATER_NORMAL)
        # 600 s of wet: 100 % until ambient + 10
        self.assertEqual(heater.update(10, 15, WET, 600), 100)
        self.assertEqual((heater.mode, heater.target), (cf.HEATER_IMPULSE, 20))
        self.assertEqual(heater.update(10, 18, WET, 610), 100)
        # reached: hold 20 degC by regulation, for 60 s
        heater.update(10, 20, WET, 620)
        self.assertEqual(heater.mode, cf.HEATER_HOLD)
        self.assertEqual(heater.update(10, 22.5, WET, 630), 94)      # 2.5 degC too warm: -6
        heater.update(10, 20, WET, 670)
        self.assertEqual(heater.mode, cf.HEATER_HOLD)
        # then back to normal, target 15
        heater.update(10, 20, WET, 680)
        self.assertEqual((heater.mode, heater.target), (cf.HEATER_NORMAL, 15))
        # another impulse only after another 600 s of wet
        self.run_wet(heater, 1270, start=690)
        self.assertEqual(heater.mode, cf.HEATER_NORMAL)
        heater.update(10, 15, WET, 1280)
        self.assertEqual(heater.mode, cf.HEATER_IMPULSE)

    def test_dry_reading_resets_wet_time(self):
        heater = cf.RainHeater()
        self.run_wet(heater, 500)
        heater.update(10, 15, DRY, 510)
        self.run_wet(heater, 1000, start=520)
        self.assertEqual(heater.mode, cf.HEATER_NORMAL)

    def test_threshold_reading_is_dry(self):
        """A dry sensor can read exactly 3072; that must never start an impulse"""
        heater = cf.RainHeater()
        for now in range(0, 3001, 10):
            heater.update(10, 15, 3072 if now % 20 else 3200, now)
        self.assertEqual(heater.mode, cf.HEATER_NORMAL)
        self.assertIsNone(heater.wet_since)
        heater.update(10, 15, 3071, 3010)
        self.assertEqual(heater.wet_since, 3010)

    def test_rain_counts_as_wet(self):
        heater = cf.RainHeater()
        for now in range(0, 601, 10):
            heater.update(10, 15, 1000, now)
        self.assertEqual(heater.mode, cf.HEATER_IMPULSE)

    def test_unknown_rain_value_is_not_wet(self):
        heater = cf.RainHeater()
        for now in range(0, 1201, 10):
            heater.update(10, 15, 20, now)
        self.assertEqual(heater.mode, cf.HEATER_NORMAL)

    def test_unknown_limit_is_configurable(self):
        """e.g. --rain-unknown 100: a reading of 60 is a sensor error, not rain"""
        heater = cf.RainHeater(cf.RainHeaterConfig(unknown_below=100))
        for now in range(0, 1201, 10):
            heater.update(10, 15, 60, now)
        self.assertEqual(heater.mode, cf.HEATER_NORMAL)
        heater.update(10, 15, 100, 1210)
        self.assertEqual(heater.wet_since, 1210)

    def test_missing_rain_value_keeps_wet_time(self):
        heater = cf.RainHeater()
        self.run_wet(heater, 300)
        heater.update(10, 15, None, 310)
        self.run_wet(heater, 600, start=320)
        self.assertEqual(heater.mode, cf.HEATER_IMPULSE)

    def test_gives_up_if_never_reached(self):
        heater = cf.RainHeater()
        self.run_wet(heater, 600)
        self.assertEqual(heater.mode, cf.HEATER_IMPULSE)
        self.run_wet(heater, 1190, start=610)
        self.assertEqual(heater.mode, cf.HEATER_IMPULSE)
        heater.update(10, 15, WET, 1200)
        self.assertEqual(heater.mode, cf.HEATER_NORMAL)

    def test_zero_disables_impulse(self):
        for field in ("impulse_temp", "impulse_duration", "impulse_cycle"):
            with self.subTest(field=field):
                heater = cf.RainHeater(cf.RainHeaterConfig(**{field: 0}))
                self.run_wet(heater, 3000)
                self.assertEqual(heater.mode, cf.HEATER_NORMAL)


if __name__ == "__main__":
    unittest.main()
