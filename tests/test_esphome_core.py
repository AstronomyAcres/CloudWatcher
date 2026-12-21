"""
Compares the ESPHome component's core ( C++ ) with the Python version: the same
simulated CloudWatcher and settings must give the same commands and readings.
Needs a C++20 compiler ( CXX, else g++ or clang++ ); skipped without one.
"""
# pylint: disable=missing-function-docstring,missing-class-docstring
import json
import math
import os
import random
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import astuple
from io import StringIO
from unittest import mock

import CloudWatcher as cf
from CloudWatcher import cw2mqtt
from tests.fake_serial import HANDSHAKE, FakeSerial, blk

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMPILER = os.environ.get("CXX") or shutil.which("g++") or shutil.which("clang++")
RAIN_LEVELS = (0, 30, 900, 2688, 2816, 2944, 3071, 3072, 3199, 3200, 5000, 8001)


class Device: # pylint: disable=too-few-public-methods,too-many-instance-attributes
    """Replies that depend only on the seed and on the commands so far"""

    def __init__(self, seed, *, damage=0.0, silent=(), hydreon=False, new_light=True):
        self.rng = random.Random(seed)
        self.damage = damage
        self.silent = set(silent)
        self.hydreon = hydreon
        self.new_light = new_light
        self.high_res = self.rng.random() < 0.5
        self.pwm = self.rng.randint(0, 1023)
        self.temp = self.rng.uniform(-25, 40)
        self.rain_temp = self.temp + self.rng.uniform(-5, 15)
        self.rain = self.rng.choice(RAIN_LEVELS)
        self.static = {
            b"K!": blk(f"!K{self.rng.randint(1000, 9999)}"),
            b"B!": blk(self.rng.choice(["!V        589", "!V       5.89", "!V       5.89\x00"])),
            b"M!": blk(b"!M" + bytes([1, 0x2c, 6, 0x90, 2, 0x30, 0x0d, 0x7a, 0, 10, 0, 10])),
        }

    def _values(self):
        rng = self.rng
        kelvin = self.rain_temp + 273.15
        ntc = math.exp(3450 * (1 / kelvin - 1 / 298.15))
        raw = 1023 if self.hydreon else round(1023 * ntc / (1 + ntc))
        blocks = [f"!6 {rng.randint(900, 1000):>11}", f"!3 {rng.choice([1023, 500]):>11}",
                  f"!4 {rng.randint(0, 1023):>11}", f"!5 {raw:>11}"]
        if self.new_light:
            blocks.append(f"!8 {rng.randint(1, 60000):>11}")
        return [blk(b) for b in blocks]

    def _climate(self, humidity):
        if self.high_res:
            raw = self.rng.randint(4000, 60000) if humidity else \
                round((self.temp + 46.85) * 65536 / 175.72)
            return [blk(f"!{'hh' if humidity else 'th'} {raw:>10}")]
        raw = self.rng.randint(5, 100) if humidity else round((self.temp + 46.85) / 1.7572)
        return [blk(f"!{'h' if humidity else 't'} {raw:>11}")]

    def reply(self, command): # pylint: disable=too-many-branches
        rng = self.rng
        self.temp += rng.uniform(-0.1, 0.1)
        self.rain_temp += rng.uniform(-0.3, 0.3)
        if rng.random() < 0.01:
            self.rain = rng.choice(RAIN_LEVELS)
        if command in self.silent:
            return b""
        blocks = []
        if command in self.static:
            blocks = [self.static[command]]
        elif command == b"C!":
            blocks = self._values()
        elif command in (b"h!", b"t!"):
            blocks = self._climate(command == b"h!")
        elif command[:1] == b"P":
            self.pwm = int(command[1:5])
            blocks = [blk(f"!Q {self.pwm:>11}")]
        else:
            raw = { b"Q!": ("Q", self.pwm), b"E!": ("R", self.rain),
                    b"p!": ("p", rng.randint(13000, 16500)),
                    b"q!": ("q", round(self.temp * 100) % 65536),
                    b"T!": ("2", round(self.temp * 100)), b"V!": ("w", rng.choice([0, 1, 9, 33])),
                    b"S!": ("1", rng.randint(-4000, 2000)) }.get(command)
            if raw:
                blocks = [blk(f"!{raw[0]} {raw[1]:>11}")]
        data = b"".join(blocks) + HANDSHAKE
        if command not in self.static and rng.random() < self.damage:
            at = rng.randrange(len(data))
            data = rng.choice([data[:at] + data[at + 1:],       # a lost byte
                               b"\x00\xff" + data,              # noise before the reply
                               data[:at],                       # cut short
                               data[:at] + b"\xf0" + data[at + 1:]])    # a damaged byte
        return data


class Port(FakeSerial):
    """The Python side's serial port"""

    def __init__(self, device):
        super().__init__()
        self.device = device

    def write(self, data):
        self.written.append(bytes(data))
        self.buf += self.device.reply(bytes(data))
        return len(data)


class Clock:
    """Simulated time"""

    def __init__(self):
        self.now = 1797819365.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def settings(seed):
    """Random command line options"""
    rng = random.Random(seed)
    model = rng.choice([[33, 0, 0, 0, 0, 0, 0], [43, 50, 20, 30, 80, 0, 0],
                        [33, 0, 8, 100, 100, 0, 0], [53, 55, 20, 30, 80, 7, 12]])
    return { "elevation": rng.choice([0, 1222, -20]), "interval": rng.choice([10, 15, 30]),
             "black": rng.random() < 0.5, "sqm": rng.choice([19.6, 22]), "model": model,
             "limits": cf.RainLimits(*rng.choice([(3072, 2800, 40), (3200, 2800, 40),
                                                  (1500, 1400, 100)])),
             "heater": None }


def run_python(device, opts, cycles):
    """( commands, [ ( kind, key, payload ) ] ) of cw2mqtt's Bridge"""
    port, clock, out = Port(device), Clock(), []
    with mock.patch("CloudWatcher.serial.Serial", return_value=port), \
         mock.patch("CloudWatcher.time") as t_lib, \
         mock.patch("CloudWatcher.cw2mqtt.time") as t_cw, \
         mock.patch("CloudWatcher.cw2mqtt.sum", math.fsum, create=True), \
         redirect_stdout(StringIO()):
        # fsum: sum() rounds differently before Python 3.12
        for module in (t_lib, t_cw):
            module.time, module.monotonic, module.sleep = clock.time, clock.time, clock.sleep
        cw = cf.CloudWatcher("x", opts["elevation"], sky_quality_reference=opts["sqm"],
                             wind_sensor=cf.WIND_BLACK if opts["black"] else cf.WIND_GRAY)
        heater = opts["heater"]
        bridge = cw2mqtt.Bridge(
            cw, lambda key, value, retain=None: out.append(
                ("S" if retain else "P", key, json.loads(json.dumps(value)))),
            opts["interval"], sky_model=cf.SkyTemperatureModel(*opts["model"]),
            heater=cf.RainHeater(heater) if heater else None, rain_limits=opts["limits"])
        bridge.clock = clock.time
        bridge.startup()
        for _ in range(cycles):
            started = clock.now
            bridge.cycle()
            clock.now = max(clock.now, started + opts["interval"])
        bridge.stop_heater()
    return port.written, out


def by_cycle(messages):
    """A { kind key: payload } for each cycle: the order within one does not matter"""
    cycles = [{}]
    for kind, key, payload in messages:
        cycles[-1][f"{kind} {key}"] = payload
        if key == "status":
            cycles.append({})
    return cycles


@unittest.skipUnless(COMPILER, "no C++ compiler")
class CoreTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory() # pylint: disable=consider-using-with
        cls.addClassCleanup(cls.dir.cleanup)
        cls.program = os.path.join(cls.dir.name, "core")
        subprocess.run([COMPILER, "-std=c++20", "-O1", "-Wall", "-o", cls.program,
                        os.path.join(ROOT, "tests", "esphome_core_main.cpp"),
                        os.path.join(ROOT, "esphome", "components", "cloudwatcher", "cw_core.cpp")],
                       check=True)

    # pylint: disable-next=too-many-locals
    def run_core(self, device, opts, cycles, start=0):
        """As run_python, for the C++ core; start: where its millisecond clock starts"""
        limits, heater = opts["limits"], opts["heater"] or cf.RainHeaterConfig()
        config = [cycles, start, opts["elevation"], opts["interval"] * 1000, int(opts["black"]),
                  opts["sqm"], *opts["model"], int(limits is not None),
                  *astuple(limits or cf.RainLimits()), int(opts["heater"] is not None),
                  *astuple(heater)[:8]]
        commands, out, line = [], [], ""
        with subprocess.Popen([self.program], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True, bufsize=1) as process:
            process.stdin.write(" ".join(map(str, config)) + "\n")
            for line in process.stdout:
                kind, _, rest = line.rstrip("\n").partition(" ")
                if kind == "W":
                    commands.append(bytes.fromhex(rest))
                    process.stdin.write(device.reply(commands[-1]).hex() + "\n")
                elif kind in ("S", "P"):
                    key, _, payload = rest.partition(" ")
                    out.append((kind, key, json.loads(payload)))
        self.assertEqual(process.returncode, 0)
        self.assertEqual(line.strip(), "END")
        return commands, out

    def assert_same(self, one, two, where=""):
        """Equal, but for the last bits of the numbers; epochs only have to be there"""
        if isinstance(one, dict) and isinstance(two, dict):
            self.assertEqual(set(one), set(two), where)
            for key in one:
                if key != "epoch":
                    self.assert_same(one[key], two[key], f"{where}/{key}")
        elif isinstance(one, list) and isinstance(two, list):
            self.assertEqual(len(one), len(two), where)
            for i, (a, b) in enumerate(zip(one, two)):
                self.assert_same(a, b, f"{where}[{i}]")
        elif isinstance(one, (int, float)) and isinstance(two, (int, float)):
            self.assertAlmostEqual(one, two, places=6, msg=where)
        else:
            self.assertEqual(one, two, where)

    def compare(self, seed, opts, cycles, start=0, **device):
        with self.subTest(seed=seed, opts=opts):
            commands, expected = run_python(Device(seed, **device), opts, cycles)
            core_commands, readings = self.run_core(Device(seed, **device), opts, cycles, start)
            # assertTrue: the difference of long lists takes assertEqual very long to show
            self.assertTrue(commands == core_commands, "other commands")
            expected, received = by_cycle(expected), by_cycle(readings)
            self.assertEqual(len(expected), len(received))
            for i, (one, two) in enumerate(zip(expected, received)):
                self.assert_same(one, two, f"cycle {i}: ")
            return readings

    def test_settings(self):
        for seed in range(12):
            self.compare(seed, settings(seed), 25, new_light=seed % 2 == 0)

    def test_heater(self):
        modes = set()
        for seed in range(12):
            opts = settings(seed)
            rng = random.Random(seed)
            opts["heater"] = cf.RainHeaterConfig(
                low_temp=rng.choice([0, -5]), high_delta=rng.choice([4, 2]),
                min_power=rng.choice([10, 20]), impulse_temp=rng.choice([10, 5, 0]),
                impulse_duration=60, impulse_cycle=rng.choice([60, 200]),
                dry_threshold=opts["limits"].dry, unknown_below=opts["limits"].unknown_below)
            readings = self.compare(seed, opts, 60)
            modes |= {m[2]["mode"] for m in readings if m[1] == "heater"}
        self.assertLessEqual({"normal", "impulse", "impulse_hold"}, modes)

    def test_heater_without_rain_temperature(self):
        opts = settings(1)
        opts["heater"] = cf.RainHeaterConfig()
        readings = self.compare(1, opts, 3, hydreon=True)
        self.assertEqual({m[2]["mode"] for m in readings if m[1] == "heater"}, {"no_data"})

    def test_hydreon(self):
        for limits in (None, cf.RainLimits(1500, 1400, 100)):
            opts = settings(3)
            opts["limits"] = limits
            keys = {m[1] for m in self.compare(3, opts, 5, hydreon=True)}
            self.assertNotIn("rain_temp", keys)
            self.assertEqual("rain_state" in keys, limits is not None)

    def test_damaged_replies(self):
        for seed in range(12):
            self.compare(seed, settings(seed), 20, damage=0.15)

    def test_absent_sensors(self):
        for silent in ((b"p!", b"q!"), (b"V!",), (b"t!", b"h!"), (b"M!",)):
            self.compare(5, settings(5), 25, silent=silent)

    def test_clock_wraps(self):
        """millis() starts again at 0 after 49 days"""
        opts = settings(2)
        opts["heater"] = cf.RainHeaterConfig()
        self.compare(2, opts, 10, start=2**32 - 40000)

    def test_unit_starts_late(self):
        """The serial number and version are read later when the startup got no reply"""
        device = Device(4, silent=[b"K!", b"B!", b"M!", b"z!"])
        original, count = device.reply, []

        def reply(command):
            count.append(command)
            if len(count) == 20:
                device.silent.clear()
            return original(command)

        device.reply = reply
        _, readings = self.run_core(device, settings(4), 3)
        self.assertLessEqual({"serial", "version", "rain_beta"},
                             {m[1] for m in readings if m[0] == "S"})


if __name__ == "__main__":
    unittest.main()
