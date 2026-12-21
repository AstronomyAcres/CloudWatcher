#!/usr/bin/env python3
'''
Lunatico CloudWatcher Python -to- MQTT Bridge
by Michael J. Kidd
https://github.com/linuxkidd/

- Provides decoded packet data to MQTT in JSON format.
- Home Assistant MQTT discovery ( --ha-discovery ).

Implements CloudWatcher protocol versions 1.0 to 1.4

For command line option help, please run with --help.
'''
import argparse
import json
import math
import numbers
import signal
import sys
import statistics
import threading
import time
from typing import Optional
import CloudWatcher as cf
from CloudWatcher import hass

list_limits = { 'cloud': 21, 'wind': 25 }

POLLED = [ 'hum_temp', 'humidity', 'values', 'rain_mvolt', 'pressure', 'atm_temp',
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

    def __init__(self, cw, publish, interval: int = 15, *, # pylint: disable=too-many-arguments
                 sky_model: cf.SkyTemperatureModel = DEFAULT_SKY_MODEL,
                 heater: Optional[cf.RainHeater] = None,
                 discovery: Optional[hass.Discovery] = None,
                 rain_limits: Optional[cf.RainLimits] = cf.RainLimits(),
                 rain_sensor: str = cf.RAIN_CAPACITIVE):
        """
        cw:          CloudWatcher instance
        publish:     callable(topic_key, payload_dict, retain_override=None)
        sky_model:   sky temperature correction coefficients K1..K7
        heater:      rain sensor heater control, or None to leave the heater alone
        discovery:   Home Assistant discovery, or None
        rain_limits: limits of the published rain condition, or None for none
        rain_sensor: cf.RAIN_CAPACITIVE or cf.RAIN_HYDREON
        """
        self.cw = cw
        self.publish = publish
        self.interval = interval
        self.sky_model = sky_model
        self.heater = heater
        self.discovery = discovery
        self.rain_limits = rain_limits
        self.rain_sensor = rain_sensor
        self.info = {}          # 'serial', 'version' of the unit, once read
        self.pending = None     # messages held back during a cycle
        self.clock = time.monotonic     # seconds, for the heater control
        # None: not known yet; "device": read with M!; "defaults": M! not supported
        self.constants = None
        self.constants_failures = 0
        self.lists = {}
        self.cloud_list = []
        self.timeouts = {}      # command name -> consecutive timeouts
        self.skip = {}          # command name -> cycles left to skip

    def send(self, resp: dict, retain=None):
        """Publish each entry of a response dict ( held back during a cycle )"""
        for key, value in resp.items():
            if self.pending is not None:
                self.pending.append((key, value, retain))
            else:
                self.publish(key, value, retain)

    def startup(self):
        """Reset the device's RS232 buffers, then publish its static information, retained"""
        self.cw.reset_serial_buffers()
        for key, getter in (('serial', self.cw.get_serial), ('version', self.cw.get_version)):
            res = getter()
            entry = res.get(key)
            if isinstance(entry, dict) and entry.get('value') not in (None, ""):
                self.info[key] = entry['value']
            self.send(res, retain=True)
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
        self.pending = []
        try:
            return self._cycle()
        finally:
            pending, self.pending = self.pending, None
            for key, value, retain in pending:
                self.publish(key, value, retain)

    def _cycle(self) -> dict:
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

        self.update_rain_state(last, now)
        self.update_clouds(last, now)
        self.update_dewpoint(last, now)
        self.update_heater(last, now)
        self.send({ 'status': last })
        if self.discovery:
            # sent before this cycle's readings, which are held back until now
            sources = dict(self.cw.sources, rain_mvolt=self.rain_sensor)
            self.discovery.update(list(last), self.info, sources)
        return last

    def update_rain_state(self, last: dict, now: int):
        """
        Rain condition ( dry / wet / rain / unknown ), from the median of the
        cycle's rain sensor samples. Not their average: averaging across a change,
        e.g. of a two-level Hydreon sensor, would show a passing 'wet'. Not the
        latest sample: a dry capacitive sensor jitters, e.g. between 3199 and 3200,
        and a single glitch would flip the condition.
        """
        if self.rain_limits is None or 'rain_mvolt' not in last:
            return
        reading = last['rain_mvolt']
        # median_low: always one of the samples, also for an even count
        sample = statistics.median_low(reading.get('list', [reading['value']]))
        last['rain_state'] = { 'name': 'Rain Condition',
                               'value': self.rain_limits.condition(sample),
                               'mvolt': sample, 'epoch': now }
        self.send({ 'rain_state': last['rain_state'] })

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
            last['rain_mvolt']['value'] if 'rain_mvolt' in last else None,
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


class MqttPublisher: # pylint: disable=too-many-instance-attributes
    """
    Publishes to an MQTT broker, connecting in the background ( paho reconnects
    by itself ). Retained messages are kept and sent again on every
    (re)connect, so they are not lost when published while disconnected, or
    when the broker restarts. <topic>/availability is "online" while
    connected, and "offline" after close() or, through the broker's last
    will, when the connection is lost.
    """

    def __init__(self, broker: str, topic: str, retain: bool, port: int = 1883):
        import paho.mqtt.client as mqtt # pylint: disable=import-outside-toplevel
        self.mqtt = mqtt
        self.broker = broker
        self.topic = topic.rstrip("/")
        self.retain = retain
        self.availability = f"{self.topic}/availability"
        self.retained = {}
        self.lock = threading.Lock()
        self.connected = threading.Event()

        # An empty client id lets the broker tell several instances apart
        if hasattr(mqtt, "CallbackAPIVersion"):
            self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        else:   # paho-mqtt 1.x
            self.client = mqtt.Client()
        self.client.on_connect = self.on_connect
        self.client.on_disconnect = self.on_disconnect
        self.client.will_set(self.availability, "offline", retain=True)
        self.client.reconnect_delay_set(min_delay=1, max_delay=60)
        self.client.connect_async(broker, port=port)
        self.client.loop_start()

    def on_connect(self, client, userdata, flags, reason_code, *args): # pylint: disable=unused-argument
        """Connected: announce availability, send the retained messages again"""
        print(f"MQTT connected to {self.broker}: {reason_code}", flush=True)
        failed = getattr(reason_code, "is_failure", reason_code != 0)
        if failed:
            return
        self.connected.set()
        client.publish(self.availability, "online", retain=True)
        with self.lock:
            retained = list(self.retained.items())
        for topic, text in retained:
            client.publish(topic, text, retain=True)

    def on_disconnect(self, client, userdata, *args): # pylint: disable=unused-argument
        """Disconnected: paho reconnects by itself"""
        self.connected.clear()
        print(f"MQTT disconnected from {self.broker}: {args}", flush=True)

    def wait_connected(self, timeout: float) -> bool:
        """Wait up to timeout seconds for the first connection"""
        return self.connected.wait(timeout)

    def __call__(self, key, payload, retain_override=None):
        """Publish a reading to <topic>/<key>"""
        keep = self.retain if retain_override is None else retain_override
        self.publish_topic(f"{self.topic}/{key}", payload, keep)

    def publish_topic(self, topic: str, payload, retain: bool):
        """Publish to any topic; a dict payload is sent as JSON"""
        text = payload if isinstance(payload, str) else json.dumps(payload)
        if retain:
            with self.lock:
                self.retained[topic] = text
        if not self.connected.is_set():
            return      # retained messages go out on connect
        info = self.client.publish(topic, text, retain=retain)
        if info.rc != self.mqtt.MQTT_ERR_SUCCESS:
            print(f"MQTT publish to '{topic}' failed: {self.mqtt.error_string(info.rc)}",
                  flush=True)

    def close(self):
        """Announce offline and disconnect"""
        if self.connected.is_set():
            info = self.client.publish(self.availability, "offline", retain=True)
            try:
                info.wait_for_publish(timeout=2)
            except (RuntimeError, ValueError):
                pass
        self.client.disconnect()
        self.client.loop_stop()


class StdoutPublisher:
    """Print what would be published, when no broker is given"""

    def __init__(self, topic: str):
        self.topic = topic.rstrip("/")

    def __call__(self, key, payload, retain_override=None): # pylint: disable=unused-argument
        """Print a reading"""
        self.publish_topic(f"{self.topic}/{key}", payload, False)

    def publish_topic(self, topic: str, payload, retain: bool): # pylint: disable=unused-argument
        """Print a message"""
        text = payload if isinstance(payload, str) else json.dumps(payload)
        print(f"{topic} {text}", flush=True)

    def close(self):
        """Nothing to close"""


def make_mqtt_publisher(broker: str, topic: str, retain: bool, port: int = 1883):
    """An MqttPublisher"""
    return MqttPublisher(broker, topic, retain, port)


def make_stdout_publisher(topic: str):
    """A StdoutPublisher"""
    return StdoutPublisher(topic)


def build_parser() -> argparse.ArgumentParser:
    """The command line options"""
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
    rain = parser.add_argument_group(
        "rain sensor", "The rain condition ( dry / wet / rain / unknown ) is published as "
        "rain_state, from the rain sensor voltage ( rain_mvolt ). Defaults are Lunatico's "
        "for the capacitive sensor, except --rain-dry ( Lunatico: 3200 ); a Hydreon sensor "
        "needs --rain-dry and --rain-wet from a calibration ( see README ).")
    limits = cf.RainLimits()
    rain.add_argument("--rain-sensor", choices=[ cf.RAIN_CAPACITIVE, cf.RAIN_HYDREON ],
                      default=cf.RAIN_CAPACITIVE,
                      help="Rain sensor type: the standard capacitive one, or a Hydreon "
                           "optical sensor ( no heater, no rain sensor temperature ) "
                           "( default: %(default)s )")
    rain.add_argument("--rain-dry", type=float, metavar="MVOLT",
                      help="At or above this the sensor is dry; also the heater's dry limit "
                           + shown(limits.dry))
    rain.add_argument("--rain-wet", type=float, metavar="MVOLT",
                      help="At or above this, and below --rain-dry, wet; below it, rain "
                           + shown(limits.wet))
    rain.add_argument("--rain-unknown", type=float, metavar="MVOLT",
                      help="Below this ( or above 8000 ) unknown, a sensor error "
                           + shown(limits.unknown_below))
    ha_group = parser.add_argument_group(
        "Home Assistant", "MQTT discovery of the sensors the unit has. Off unless "
        "--ha-discovery is given.")
    ha_group.add_argument("--ha-discovery", action="store_true",
                          help="Publish Home Assistant discovery configs")
    ha_group.add_argument("--ha-prefix", default="homeassistant",
                          help="Discovery prefix ( default: %(default)s )")
    ha_group.add_argument("--ha-name",
                          help="Device name in Home Assistant ( default: CloudWatcher, plus the "
                               "last part of the topic, e.g. 'CloudWatcher allsky' )")
    return parser


def rain_limits_from(args, parser) -> Optional[cf.RainLimits]:
    """
    The rain condition limits of the command line. None for a Hydreon sensor
    without --rain-dry and --rain-wet: its readings depend on the unit and cable.
    """
    if args.rain_sensor == cf.RAIN_HYDREON and (args.rain_dry is None or args.rain_wet is None):
        if args.rain_dry is not None or args.rain_wet is not None:
            parser.error("--rain-sensor hydreon needs both --rain-dry and --rain-wet")
        return None
    defaults = cf.RainLimits()
    try:
        return cf.RainLimits(
            dry=defaults.dry if args.rain_dry is None else args.rain_dry,
            wet=defaults.wet if args.rain_wet is None else args.rain_wet,
            unknown_below=(defaults.unknown_below if args.rain_unknown is None
                           else args.rain_unknown))
    except ValueError:
        parser.error("rain limits must be: --rain-unknown < --rain-wet < --rain-dry")
        raise   # not reached: parser.error exits


def heater_config_from(args, parser, rain_limits: Optional[cf.RainLimits] = None
                       ) -> Optional[cf.RainHeaterConfig]:
    """The heater settings of the command line, or None without --heater"""
    if not args.heater:
        return None
    if args.rain_sensor == cf.RAIN_HYDREON:
        parser.error("--heater: a Hydreon rain sensor has no heater to control")
    rain_limits = rain_limits or cf.RainLimits()
    if args.heater_high[0] <= args.heater_low[0]:
        parser.error("--heater-high TEMP must be above --heater-low TEMP")
    if not 0 <= args.heater_min <= 100:
        parser.error("--heater-min must be between 0 and 100")
    if min(args.heater_impulse) < 0:
        parser.error("--heater-impulse values cannot be negative")
    return cf.RainHeaterConfig(
        low_temp=args.heater_low[0], low_delta=args.heater_low[1],
        high_temp=args.heater_high[0], high_delta=args.heater_high[1],
        min_power=args.heater_min,
        impulse_temp=args.heater_impulse[0], impulse_duration=args.heater_impulse[1],
        impulse_cycle=args.heater_impulse[2],
        dry_threshold=rain_limits.dry, unknown_below=rain_limits.unknown_below)


def main(argv=None):
    """Command line entry point"""
    parser = build_parser()
    args = parser.parse_args(argv)
    rain_limits = rain_limits_from(args, parser)
    heater_config = heater_config_from(args, parser, rain_limits)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    if args.broker:
        publish = make_mqtt_publisher(args.broker, args.topic, args.retain)
        if not publish.wait_connected(10):
            print(f"MQTT broker {args.broker} not reachable yet: retrying in the background",
                  flush=True)
    else:
        publish = make_stdout_publisher(args.topic)

    discovery = None
    if args.ha_discovery:
        discovery = hass.Discovery(publish.publish_topic, args.topic, prefix=args.ha_prefix,
                                   name=args.ha_name,
                                   expire_after=max(5 * args.interval, 120))
        print(f"Home Assistant discovery on: '{discovery.name}', "
              f"{args.ha_prefix}/sensor/{discovery.node}/...", flush=True)

    cw = cf.CloudWatcher(args.port, args.elevation,
                         wind_sensor = cf.WIND_GRAY if args.anemometer == "gray" else cf.WIND_BLACK,
                         sky_quality_reference = args.sqm_reference)
    sky_model = cf.SkyTemperatureModel(*args.sky_model)
    print(f"Sky temperature model: {sky_model}", flush=True)
    if rain_limits:
        print(f"Rain sensor ( {args.rain_sensor} ): {rain_limits}", flush=True)
    else:
        print(f"Rain sensor ( {args.rain_sensor} ): no rain condition until --rain-dry and "
              "--rain-wet are set from a calibration", flush=True)
    try:
        Bridge(cw, publish, args.interval, sky_model=sky_model,
               heater=cf.RainHeater(heater_config) if heater_config else None,
               discovery=discovery, rain_limits=rain_limits,
               rain_sensor=args.rain_sensor).run()
    finally:
        publish.close()

if __name__ == "__main__":
    main()
