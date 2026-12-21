#!/usr/bin/env python3
'''
Lunatico CloudWatcher Python -to- MQTT Bridge
by Michael J. Kidd
https://github.com/linuxkidd/

- Provides decoded packet data to MQTT in JSON format.

Implements CloudWatcher protocol versions 1.0 to 1.4

For command line option help, please run with --help.
'''
import argparse
import json
import math
import numbers
import signal
import sys
import time
from typing import Optional
import CloudWatcher as cf

list_limits = { 'cloud': 21, 'wind': 25 }

POLLED = [ 'hum_temp', 'humidity', 'values', 'rain_freq', 'pressure', 'atm_temp',
           'sensor_temp', 'wind_speed', 'sky_irtemp' ]

# A command that gets no reply this many times in a row, while other commands
# do get replies, is skipped for SKIP_CYCLES cycles, so an absent sensor does
# not cost 5 s per read. When nothing replies, the device is the problem and
# nothing is skipped.
MAX_TIMEOUTS = 2
SKIP_CYCLES = 20

# Sky temperature correction coefficients K1..K7 ( see README ); -k overrides
# Lunatico's default: a linear correction
DEFAULT_SKY_MODEL = cf.SkyTemperatureModel(33, 0, 0, 0, 0, 0, 0)

def signal_handler(signum, frame): # pylint: disable=unused-argument
    """Exit cleanly on SIGINT / SIGTERM ( lets Bridge.run clean up )"""
    print(f'{signal.Signals(signum).name} received.  Terminating.', flush=True)
    sys.exit(0)

def get_avg(mylist: list):
    """Mean of a list"""
    return sum(mylist)/len(mylist)

def get_stdev(mylist: list):
    """Sample standard deviation of a list"""
    avg = get_avg(mylist)
    if len(mylist) > 1:
        return math.sqrt( sum((i - avg)**2 for i in mylist) / (len(mylist) - 1) )
    return 0

def trim_list(mylist: list):
    '''
    Drop entries which fall outside of 1 stdev of the mean
    ( Rs232_Comms_v100, operational recommendation 2 )
    '''
    avg = get_avg(mylist)
    stdev = get_stdev(mylist)
    low = avg - stdev
    high = avg + stdev
    return [ x for x in mylist if low <= x <= high ]

def is_reading(entry) -> bool:
    """True for a decoded reading with a numeric value"""
    return (isinstance(entry, dict) and isinstance(entry.get('value'), numbers.Real)
            and not isinstance(entry.get('value'), bool))


class Bridge: # pylint: disable=too-many-instance-attributes
    """Polls a CloudWatcher and publishes the readings"""

    def __init__(self, cw, publish, interval: int = 15, # pylint: disable=too-many-arguments
                 sky_model: cf.SkyTemperatureModel = DEFAULT_SKY_MODEL,
                 heater: Optional[cf.RainHeater] = None):
        """
        cw:        CloudWatcher instance
        publish:   callable(topic_key, payload_dict, retain_override=None)
        sky_model: sky temperature correction coefficients K1..K7
        heater:    rain sensor heater control, or None to leave the heater alone
        """
        self.cw = cw
        self.publish = publish
        self.interval = interval
        self.sky_model = sky_model
        self.heater = heater
        self.clock = time.monotonic     # seconds, for the heater control
        # None: not known yet; "device": read with M!; "defaults": M! not supported
        self.constants = None
        self.constants_failures = 0
        self.lists = {}
        self.cloud_list = []
        self.timeouts = {}      # command name -> consecutive timeouts
        self.skip = {}          # command name -> cycles left to skip

    def send(self, resp: dict, retain=None):
        """Publish each entry of a response dict"""
        for key, value in resp.items():
            self.publish(key, value, retain)

    def startup(self):
        """Reset the device's RS232 buffers, then publish its static information, retained"""
        self.cw.reset_serial_buffers()
        for getter in (self.cw.get_serial, self.cw.get_version):
            self.send(getter(), retain=True)
        self.read_constants()
        if self.heater:
            # carry on from the device's current heater power
            pwm = self.cw.get_pwm().get('pwm')
            if is_reading(pwm):
                self.heater.power = self.heater.clamp(pwm["value"])
            print(f"Rain heater control on: {self.heater.config}, "
                  f"starting at {self.heater.power:.1f} %", flush=True)

    def read_constants(self):
        """
        Read the electrical constants ( M! ), which the rain sensor and supply
        voltage conversions use. A timeout is retried every cycle; a reply without
        constants means the firmware has no M! ( before 3.xx ): the defaults apply.
        """
        if self.constants:
            return
        res = self.cw.get_constants()
        if self.cw.constants_read:
            self.constants = "device"
            self.send(res, retain=True)
            print("Electrical constants read from the device", flush=True)
        elif not self.cw.errors:
            self.constants = "defaults"
            print("The device does not report its electrical constants: using the defaults",
                  flush=True)
        else:
            if not self.constants_failures:
                print("Could not read the electrical constants: retrying every cycle",
                      flush=True)
            self.constants_failures += 1
            return
        if self.constants_failures:
            print(f"( after {self.constants_failures} failed attempts )", flush=True)

    def poll(self) -> dict:
        """Read every sensor 5 times; returns the latest reading of each key"""
        last = {}
        replied = False
        for name in list(self.skip):
            self.skip[name] -= 1
            if self.skip[name] <= 0:
                del self.skip[name]
        for _ in range(5):
            for name in POLLED:
                if name in self.skip or (replied and
                                         self.timeouts.get(name, 0) >= MAX_TIMEOUTS):
                    continue
                temp = getattr(self.cw, 'get_' + name)()
                replied = self.track_reply(name) or replied
                if not isinstance(temp, dict):
                    print(f"Could not retrieve '{name}', got: {temp}", flush=True)
                    continue
                for k, entry in temp.items():
                    if not is_reading(entry):
                        print(f"Ignoring '{k}' from '{name}': {entry}", flush=True)
                        continue
                    entry['epoch'] = math.floor(time.time())
                    last[k] = entry
                    self.lists.setdefault(k, []).append(entry['value'])
        for name, count in self.timeouts.items():
            if count >= MAX_TIMEOUTS and replied:
                print(f"No reply to '{name}': skipping it for {SKIP_CYCLES} cycles",
                      flush=True)
                self.skip[name] = SKIP_CYCLES
        for name in self.skip:
            self.timeouts[name] = 0
        return last

    def track_reply(self, name: str) -> bool:
        """Count consecutive timeouts of a command; True when it got a reply"""
        if self.cw.errors:
            self.timeouts[name] = self.timeouts.get(name, 0) + 1
            return False
        self.timeouts[name] = 0
        return True

    def cycle(self) -> dict:
        """One full read / average / publish cycle; returns the status dict"""
        self.read_constants()
        last = self.poll()
        now = math.floor(time.time())

        for k in list(last.keys()):
            values = self.lists[k]
            if k in list_limits and len(values) > list_limits[k]:
                del values[:len(values) - list_limits[k]]
            if len(values) > 1:
                tmplist = values if k == "wind" else trim_list(values)
                last[k]['value'] = round(get_avg(tmplist), 2)
                last[k]['list'] = list(values)

            self.send({ k: last[k] })

            if k == "wind":
                last['gust'] = { 'name': 'Wind Gust', 'value': max(values), 'unit': 'km/h',
                                 'epoch': now }
                self.send({ 'gust': last['gust'] })
            else:
                self.lists[k] = []

        self.update_clouds(last, now)
        self.update_dewpoint(last, now)
        self.update_heater(last, now)
        self.send({ 'status': last })
        return last

    def ambient(self, last: dict) -> Optional[float]:
        """Averaged ambient of this cycle: RH sensor, else IR sensor temperature"""
        if 'hum_temp' in last:
            return last['hum_temp']['value']
        if 'ambir' in last:
            return last['ambir']['value']
        if self.cw.ambient_temp > -999:
            return self.cw.ambient_temp
        return None

    def update_heater(self, last: dict, now: int):
        """Run one step of the rain sensor heater control and set the heater power"""
        if not self.heater:
            return
        # Without the constants, the rain sensor temperature may be wrong
        rain_temp = last['rain_temp']['value'] if 'rain_temp' in last and self.constants else None
        power = self.heater.update(
            self.ambient(last),
            rain_temp,
            last['rain_freq']['value'] if 'rain_freq' in last else None,
            self.clock())
        reply = self.cw.set_pwm(round(power * 1023 / 100))
        status = self.heater.status()
        status['heater']['epoch'] = now
        status['heater']['pwm'] = reply['pwm']['raw'] if is_reading(reply.get('pwm')) else None
        last.update(status)
        self.send(status)

    def stop_heater(self):
        """Leave the heater at its minimum power, e.g. when exiting"""
        if not self.heater:
            return
        try:
            self.cw.set_pwm(round(self.heater.config.min_power * 1023 / 100))
        except Exception as exc: # pylint: disable=broad-exception-caught
            print(f"Could not set the rain heater to its minimum: {exc}", flush=True)

    def update_clouds(self, last: dict, now: int):
        """Corrected sky temperature, averaged over recent cycles"""
        if 'skyir' in last:
            ambient = self.ambient(last)
            sky = None if ambient is None else \
                self.cw.get_adjusted_sky(last['skyir']['value'], ambient, self.sky_model)
            if sky is not None:
                self.cloud_list.append(sky)
            else:
                print("No ambient temperature available: cannot compute clouds", flush=True)

        if len(self.cloud_list) > list_limits['cloud']:
            del self.cloud_list[:len(self.cloud_list) - list_limits['cloud']]

        if self.cloud_list and 'skyir' in last:
            last['clouds'] = { 'name': 'Clouds', 'value': round(get_avg(self.cloud_list), 1),
                               'unit': 'degC', 'epoch': now,
                               'cloud_list': list(self.cloud_list) }
            self.send({ 'clouds': last['clouds'] })

    def update_dewpoint(self, last: dict, now: int):
        """Dew point and dew delta, from the RH sensor"""
        if 'hum' not in last or 'hum_temp' not in last:
            return
        hum = last['hum']['value']
        temp = last['hum_temp']['value']
        if hum <= 0:
            return
        dew_hum_part  = math.log(hum / 100)
        dew_temp_part = ( 17.625 * temp ) / ( 243.04 + temp )
        last['dewpt'] = { 'name': 'Dew Point', 'unit': 'degC', 'epoch': now,
                          'value': round(( 243.04 * ( dew_hum_part + dew_temp_part ) )
                                         / ( 17.625 - dew_hum_part - dew_temp_part ), 1) }
        self.send({ 'dewpt': last['dewpt'] })
        last['dew_delta'] = { 'name': 'Dew Delta', 'unit': 'degC', 'epoch': now,
                              'value': round(temp - last['dewpt']['value'], 1) }
        self.send({ 'dew_delta': last['dew_delta'] })

    def run(self):
        """Poll forever"""
        try:
            self.startup()
            while True:
                started = time.time()
                self.cycle()
                time.sleep(max(self.interval - ( time.time() - started ), 0))
        finally:
            # also on SIGINT / SIGTERM: do not leave the heater at e.g. 100 %
            self.stop_heater()


def make_mqtt_publisher(broker: str, topic: str, retain: bool, port: int = 1883):
    """
    Connect to the broker in the background (paho reconnects by itself) and
    return a publish function.
    """
    import paho.mqtt.client as mqtt # pylint: disable=import-outside-toplevel

    def on_connect(client, userdata, flags, reason_code, *args): # pylint: disable=unused-argument
        print(f"MQTT connected to {broker}: {reason_code}", flush=True)

    def on_disconnect(client, userdata, *args): # pylint: disable=unused-argument
        print(f"MQTT disconnected from {broker}: {args}", flush=True)

    # An empty client id lets the broker tell several instances apart
    if hasattr(mqtt, "CallbackAPIVersion"):
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    else:   # paho-mqtt 1.x
        client = mqtt.Client()
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.reconnect_delay_set(min_delay=1, max_delay=60)
    client.connect_async(broker, port=port)
    client.loop_start()

    def publish(key, payload, retain_override=None):
        keep = retain if retain_override is None else retain_override
        info = client.publish(f"{topic}/{key}", json.dumps(payload), retain=keep)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            print(f"MQTT publish of '{key}' failed: {mqtt.error_string(info.rc)}", flush=True)

    return publish


def make_stdout_publisher(topic: str):
    """Print what would be published, when no broker is given"""
    def publish(key, payload, retain_override=None): # pylint: disable=unused-argument
        print(f"{topic}/{key} {json.dumps(payload)}", flush=True)
    return publish


def main(argv=None):
    """Command line entry point"""
    parser = argparse.ArgumentParser()
    parser.add_argument("-b", "--broker",   default = "",
                        help="MQTT Broker to publish to ( none: print to stdout )")
    parser.add_argument("-e", "--elevation", default = 0, type=int,
                        help="Elevation above Sea Level in Meters "
                             "( for relative atmospheric pressure calculation )")
    parser.add_argument("-i", "--interval", default = 15, type=int,
                        help="MQTT update interval ( default 15 second )")
    parser.add_argument("-p", "--port",     default = "/dev/ttyAMA3",
                        help="Comm port descriptor, e.g /dev/ttyUSB0 or COM1")
    parser.add_argument("-r", "--retain",   action = 'store_true', help="MQTT Retain?")
    parser.add_argument("-t", "--topic",    default = "cloudwatcher", help="MQTT topic prefix")
    parser.add_argument("-a", "--anemometer", choices = [ "black", "gray" ], default = "black",
                        help="Anemometer model ( default black; gray is the original model )")
    parser.add_argument("-s", "--sqm-reference", default = 19.6, type=float,
                        help="SQReference for the MPSAS light sensor "
                             "( default 19.6, as in Lunatico's software )")
    default_k = [ getattr(DEFAULT_SKY_MODEL, f"k_{i}") for i in range(1, 8) ]
    parser.add_argument("-k", "--sky-model", nargs=7, type=float, default=default_k,
                        metavar=("K1", "K2", "K3", "K4", "K5", "K6", "K7"),
                        help="Sky temperature correction coefficients, as in Lunatico's "
                             "software ( default: " + " ".join(map(str, default_k)) + " )")
    heater = parser.add_argument_group(
        "rain sensor heater", "Control the rain sensor heater as Lunatico's software does "
        "( RainSensorHeaterAlgorithm.pdf ). Off unless --heater is given.")
    defaults = cf.RainHeaterConfig()

    def shown(*values):
        return "( default: " + " ".join(f"{v:g}" for v in values) + " )"
    heater.add_argument("--heater", action="store_true", help="Control the rain sensor heater")
    heater.add_argument("--heater-low", nargs=2, type=float, metavar=("TEMP", "DELTA"),
                        default=[defaults.low_temp, defaults.low_delta],
                        help="Below ambient TEMP, keep the sensor at TEMP + DELTA "
                             + shown(defaults.low_temp, defaults.low_delta))
    heater.add_argument("--heater-high", nargs=2, type=float, metavar=("TEMP", "DELTA"),
                        default=[defaults.high_temp, defaults.high_delta],
                        help="Above ambient TEMP, keep the sensor at ambient + DELTA; "
                             "in between, DELTA is interpolated "
                             + shown(defaults.high_temp, defaults.high_delta))
    heater.add_argument("--heater-min", type=float, metavar="PERCENT",
                        default=defaults.min_power,
                        help="Minimum heater power, 10 to 20 for stable behavior "
                             + shown(defaults.min_power))
    heater.add_argument("--heater-impulse", nargs=3, type=float,
                        metavar=("TEMP", "DURATION", "CYCLE"),
                        default=[defaults.impulse_temp, defaults.impulse_duration,
                                 defaults.impulse_cycle],
                        help="After CYCLE seconds of wet / rain, heat the sensor to ambient + "
                             "TEMP for DURATION seconds; any 0 disables it "
                             + shown(defaults.impulse_temp, defaults.impulse_duration,
                                     defaults.impulse_cycle))
    heater.add_argument("--rain-dry", type=float, metavar="FREQ",
                        default=defaults.dry_threshold,
                        help="Rain frequency at or above which the sensor is dry "
                             + shown(defaults.dry_threshold))
    args = parser.parse_args(argv)

    heater_config = None
    if args.heater:
        if args.heater_high[0] <= args.heater_low[0]:
            parser.error("--heater-high TEMP must be above --heater-low TEMP")
        if not 0 <= args.heater_min <= 100:
            parser.error("--heater-min must be between 0 and 100")
        if min(args.heater_impulse) < 0:
            parser.error("--heater-impulse values cannot be negative")
        heater_config = cf.RainHeaterConfig(
            low_temp=args.heater_low[0], low_delta=args.heater_low[1],
            high_temp=args.heater_high[0], high_delta=args.heater_high[1],
            min_power=args.heater_min,
            impulse_temp=args.heater_impulse[0], impulse_duration=args.heater_impulse[1],
            impulse_cycle=args.heater_impulse[2],
            dry_threshold=args.rain_dry)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    if args.broker:
        publish = make_mqtt_publisher(args.broker, args.topic, args.retain)
    else:
        publish = make_stdout_publisher(args.topic)

    cw = cf.CloudWatcher(args.port, args.elevation,
                         wind_sensor = cf.WIND_GRAY if args.anemometer == "gray" else cf.WIND_BLACK,
                         sky_quality_reference = args.sqm_reference)
    sky_model = cf.SkyTemperatureModel(*args.sky_model)
    print(f"Sky temperature model: {sky_model}", flush=True)
    Bridge(cw, publish, args.interval, sky_model,
           cf.RainHeater(heater_config) if heater_config else None).run()

if __name__ == "__main__":
    main()
