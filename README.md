# cloudwatcher-serial2mqtt-py
Python bridge from a Lunatico AAG CloudWatcher's serial port to MQTT, with Home Assistant discovery

# Why?
There are a couple of other CloudWatcher python libraries available. However,
each of them I tried either didn't work at all, or were so strict in their
application of the protocol spec that they crashed at the first variation in
response from the CloudWatcher device, whether that was due to communication
error, or due to a different configuration from the original authors own unit.

The approach of this library is to process the received bytes based on the
leading character of each block, and ignoring anything that is unexpected
or unknown.  This approach, in my opinion, is especially critical since
the CloudWatcher device may be responsible for the safety of your
( potentially expensive ) equipment.

## Syntax Help:
```
usage: cw2mqtt.py [-h] [-b BROKER] [-e ELEVATION] [-i INTERVAL] [-p PORT] [-r] [-t TOPIC]
                  [-a {black,gray}] [-s SQM_REFERENCE] [-k K1 K2 K3 K4 K5 K6 K7] [--heater]
                  [--heater-low TEMP DELTA] [--heater-high TEMP DELTA] [--heater-min PERCENT]
                  [--heater-impulse TEMP DURATION CYCLE] [--rain-sensor {capacitive,hydreon}]
                  [--rain-dry FREQ] [--rain-wet FREQ] [--rain-unknown FREQ] [--ha-discovery]
                  [--ha-prefix HA_PREFIX] [--ha-name HA_NAME]

options:
  -h, --help            show this help message and exit
  -b, --broker BROKER   MQTT Broker to publish to ( none: print to stdout )
  -e, --elevation ELEVATION
                        Elevation above Sea Level in Meters ( for relative atmospheric pressure
                        calculation )
  -i, --interval INTERVAL
                        MQTT update interval ( default 15 second )
  -p, --port PORT       Comm port descriptor, e.g /dev/ttyUSB0 or COM1
  -r, --retain          MQTT Retain?
  -t, --topic TOPIC     MQTT topic prefix
  -a, --anemometer {black,gray}
                        Anemometer model ( default black; gray is the original model )
  -s, --sqm-reference SQM_REFERENCE
                        SQReference for the MPSAS light sensor ( default 19.6, as in Lunatico's
                        software )
  -k, --sky-model K1 K2 K3 K4 K5 K6 K7
                        Sky temperature correction coefficients, as in Lunatico's software (
                        default: 33 0 0 0 0 0 0 )

rain sensor heater:
  Control the rain sensor heater as Lunatico's software does ( RainSensorHeaterAlgorithm.pdf ).
  Off unless --heater is given.

  --heater              Control the rain sensor heater
  --heater-low TEMP DELTA
                        Below ambient TEMP, keep the sensor at TEMP + DELTA ( default: 0 6 )
  --heater-high TEMP DELTA
                        Above ambient TEMP, keep the sensor at ambient + DELTA; in between, DELTA
                        is interpolated ( default: 20 4 )
  --heater-min PERCENT  Minimum heater power, 10 to 20 for stable behavior ( default: 10 )
  --heater-impulse TEMP DURATION CYCLE
                        After CYCLE seconds of wet / rain, heat the sensor to ambient + TEMP for
                        DURATION seconds; any 0 disables it ( default: 10 60 600 )

rain sensor:
  The rain condition ( dry / wet / rain / unknown ) is published as rain_state, from the rain
  sensor frequency ( rain_freq ). Defaults are Lunatico's for the capacitive sensor, except
  --rain-dry ( Lunatico: 3200 ); a Hydreon sensor needs --rain-dry and --rain-wet from a
  calibration ( see README ).

  --rain-sensor {capacitive,hydreon}
                        Rain sensor type: the standard capacitive one, or a Hydreon optical sensor
                        ( no heater, no rain sensor temperature ) ( default: capacitive )
  --rain-dry FREQ       At or above this the sensor is dry; also the heater's dry limit ( default:
                        3072 )
  --rain-wet FREQ       At or above this, and below --rain-dry, wet; below it, rain ( default:
                        2800 )
  --rain-unknown FREQ   Below this ( or above 8000 ) unknown, a sensor error ( default: 40 )

Home Assistant:
  MQTT discovery of the sensors the unit has. Off unless --ha-discovery is given.

  --ha-discovery        Publish Home Assistant discovery configs
  --ha-prefix HA_PREFIX
                        Discovery prefix ( default: homeassistant )
  --ha-name HA_NAME     Device name in Home Assistant ( default: CloudWatcher, plus the last part
                        of the topic, e.g. 'CloudWatcher allsky' )
```

Sensors that never answer ( e.g. no pressure sensor fitted ) are polled less
often, so they do not slow down every update.

## Sky temperature model:
The clouds value is the sky temperature corrected for the ambient
temperature, using Lunatico's model ( CloudWatcher manual, appendices 6 and
7 ). Its seven coefficients depend on the site, so set them with
`-k K1 K2 K3 K4 K5 K6 K7`, e.g. in `OPTS` in `/etc/default/cloudwatcher`:
```
OPTS='-b localhost -k 33 0 8 100 100 0 0 ...'
```

| Coefficients          | Notes                                                    |
|-----------------------|----------------------------------------------------------|
| `33 0 0 0 0 0 0`      | Lunatico's default, a linear correction ( the default )  |
| `33 0 8 100 100 0 0`  | Lunatico's suggestion, more correction above 30 degC     |
| `100 0 0 0 0 0 0`     | no model: sky temperature minus ambient temperature      |

To tune it, follow the clouds value through a clear day: it should stay
level as the ambient temperature changes. If it drifts down as it gets
warmer, the correction must be increased: raise K1 a little if this happens
below 25 degC, adjust K3..K5 if above 30 degC. If it is level but too low,
adjust K2: a smaller K2 shifts the correction upwards ( negative values are
allowed ).

## Rain sensor:
The rain sensor frequency is published as is to `<topic>/rain_freq`, in Hz
( Lunatico's manual counts it in cycles ): high when dry, lower when wet. The rain condition is published next to it, to
`<topic>/rain_state` ( key `rain_state` in `status` ), as in Lunatico's
software:
```
{"name": "Rain Condition", "value": "dry", "freq": 3200, "epoch": 1797819365}
```

| Condition | Rain sensor value ( default limits )          | Option           |
|-----------|-----------------------------------------------|------------------|
| `dry`     | at or above `--rain-dry` ( 3072 )             | `--rain-dry`     |
| `wet`     | from `--rain-wet` ( 2800 ) up to `--rain-dry` | `--rain-wet`     |
| `rain`    | from `--rain-unknown` ( 40 ) up to `--rain-wet` | `--rain-unknown` |
| `unknown` | below `--rain-unknown`, or above 8000: a sensor error |          |

The defaults are Lunatico's for the standard capacitive sensor, except the
dry limit: Lunatico uses 3200, but the sensor reads in steps of 128 ( 3200,
3072, 2944, ... ) and some stay at 3072 for hours when dry, which 3200 would
call `wet`. For Lunatico's limit, use `--rain-dry 3200`. The
condition comes from the median of the cycle's readings ( `freq` is that
reading ), not their average: a change shows within a cycle, without a
passing `wet` in between, and a single odd reading does not flip it ( a dry
capacitive sensor may jitter, e.g. between 3199 and 3200 ).

### Hydreon optical rain sensor:
A CloudWatcher adapted for a Hydreon sensor ( RG-9, RG-15 ) reads it on the
same input, as two levels: one for dry, a lower one for rain. Both depend on
the unit and its cable, so there are no default limits: use
`--rain-sensor hydreon`, then calibrate as Lunatico describes
( [How the Hydreon works with the CloudWatcher](https://lunaticoastro.com/how-the-hydreon-works-with-the-cloudwatcher/) ):
1. note `rain_freq` while the sensor is dry,
2. sprinkle a few drops of water on it, or touch it, until the value drops, and note it,
3. set `--rain-dry` and `--rain-wet` between the two, `--rain-unknown` well
   below the rain value. For dry 2000 and rain 500, Lunatico suggests
   `--rain-dry 1500 --rain-wet 1400 --rain-unknown 100`. Keep a margin: the
   readings vary slightly with temperature.

Until `--rain-dry` and `--rain-wet` are given, no rain condition is
published. With `--rain-sensor hydreon`:
- `--heater` is refused: the adapter disconnects the capacitive sensor and
  its heater,
- the rain sensor temperature is not published, as for any unconnected
  rain sensor NTC ( it reads full scale, which used to show as -86.7 °C ),
- Home Assistant shows the value as a diagnostic "Rain sensor signal
  (Hydreon)".

## Rain sensor heater:
The CloudWatcher only exposes the rain sensor heater power; keeping the
sensor dry is up to the host software. With `--heater`, cw2mqtt does this as
Lunatico's software does ( see [RainSensorHeaterAlgorithm.pdf](https://lunaticoastro.com/aagcw/TechInfo/RainSensorHeaterAlgorithm.pdf) ),
and publishes the power, target temperature and mode to `<topic>/heater`.
Without `--heater`, the heater is left alone.

Each cycle the sensor's target temperature is set from the ambient
temperature, and the heater power is stepped towards it, never below
`--heater-min`:

| Ambient temperature              | Rain sensor target         |
|----------------------------------|----------------------------|
| below `--heater-low` TEMP        | low TEMP + low DELTA       |
| between low and high TEMP        | ambient + DELTA, DELTA interpolated from low to high |
| above `--heater-high` TEMP       | ambient + high DELTA       |

When the sensor stays wet ( rain sensor frequency below `--rain-dry` ) for
CYCLE seconds, a heat impulse dries it: 100 % until it reaches ambient +
TEMP, then held there for DURATION seconds ( `--heater-impulse TEMP DURATION
CYCLE` ). The defaults are the example of Lunatico's document:
```
--heater-low 0 6 --heater-high 20 4 --heater-min 10 --heater-impulse 10 60 600 --rain-dry 3072
```

Where that document is open to interpretation, cw2mqtt:
- keeps the sensor at low TEMP + low DELTA below low TEMP ( the same as
  "DELTA" in the document's example, where low TEMP is 0 ),
- changes the power by percentage points of full power, scaled from the
  document's 10 second cycle to the actual time between cycles,
- treats a sensor too warm and too cold alike, by the size of the difference.

For safety it also:
- uses the minimum power while the ambient or rain sensor temperature is
  unknown,
- ends an impulse that has not reached its temperature after CYCLE seconds,
- sets the minimum power when it stops ( SIGINT / SIGTERM ).

If cw2mqtt stops without that, the heater stays at its last power until the
device's own auto-shutdown applies its stored heater power.

## Home Assistant:
With `--ha-discovery`, cw2mqtt announces its readings to Home Assistant's
[MQTT discovery](https://www.home-assistant.io/integrations/mqtt/#mqtt-discovery),
as one device with a sensor per reading. Only the readings the unit actually
delivers get a sensor: no humidity sensor without an RH sensor, no wind
without an anemometer, and the old light sensor ( "Sky brightness (LDR)" ) or
the new one ( "Sky quality (MPSAS)" ), whichever is fitted. Each ambient
temperature is named after the sensor that measured it ( RH sensor, IR
sensor, NTC, pressure sensor ).

| Readings                                              | Device class           | Unit        |
|-------------------------------------------------------|------------------------|-------------|
| Temperatures, dew point, corrected sky temperature    | `temperature`          | °C          |
| Dew point margin ( temperature minus dew point )      | `temperature_delta`    | °C          |
| Humidity                                              | `humidity`             | %           |
| Absolute and sea level pressure                       | `atmospheric_pressure` | hPa         |
| Wind speed and gust                                   | `wind_speed`           | km/h        |
| Rain sensor frequency                                 | `frequency`            | Hz          |
| Supply voltage                                        | `voltage`              | V           |
| Sky quality, sky brightness, rain heater power        | none                   | mag/arcsec², kΩ, % |
| Rain heater mode ( with `--heater` )                  | `enum`                 |             |
| Rain condition: dry / wet / rain / unknown            | `enum`                 |             |
| Rain: on for wet or rain, off for dry ( binary sensor ) | `moisture`           |             |

All numeric sensors have state class `measurement`, so Home Assistant keeps
long term statistics for them. Supply voltage, pressure sensor temperature
and heater mode are diagnostic sensors. Home Assistant converts the units to
yours ( e.g. °F, mph, inHg ). `temperature_delta` needs Home Assistant 2025.11
or later.

The configs are retained, under `<--ha-prefix>/sensor/<node>/` ( and
`binary_sensor` for Rain ), where the node is the topic with `/` replaced by
`_`: for `-t cloudwatcher/allsky`, `homeassistant/sensor/cloudwatcher_allsky/`. The device is named
`--ha-name`, by default "CloudWatcher" plus the last part of the topic. A
sensor becomes unavailable when it has not reported for 5 update intervals
( at least 2 minutes ), and all of them when cw2mqtt stops: it publishes
`online` / `offline` to `<topic>/availability`, also without
`--ha-discovery`.

## ESP32 / ESPHome:
The same can run on an ESP32 wired to the CloudWatcher's serial port, without a
computer: see [esphome/](esphome/README.md) for the component, example configs and
wiring.

## Installation:
```
git clone https://github.com/AstronomyAcres/cloudwatcher-serial2mqtt-py.git
cd cloudwatcher-serial2mqtt-py
make install
```

## Configuration:
1. Edit `/etc/default/cloudwatcher` with your favorite editor
  ( `make install` keeps this file once it exists )
2. Set the `OPTS=` parameters, excluding the Port ( `-p` ) option
3. Reload the SystemD daemon:
```
systemctl daemon-reload
```
4. Enable and start the SystemD unit file:
```
systemctl enable --now cloudwatcher@ttyUSB0
```
  - Note: Adjust the `ttyUSB0` port to match the port on which your CloudWatcher is connected
5. Check `systemctl` for any reported errors:
```
systemctl status cloudwatcher@ttyUSB0
```
  - Note: Again, use the correct port, in place of `ttyUSB0`



## Upgrading from 1.4:
The default `--rain-dry` is now 3072 ( was Lunatico's 3200 ), for the rain
condition and the heater: a sensor reading 3072 is now `dry`, not `wet`. To
keep 3200, add `--rain-dry 3200` to `OPTS` in `/etc/default/cloudwatcher`.

The rain sensor value moves back from `<topic>/rain_mvolt` to
`<topic>/rain_freq` ( key `rain_freq` in `status` ), named `Rain Sensor
Frequency` in `Hz`; the value is the same. In `rain_state`, `mvolt` is now
`freq`. Update anything subscribed to `rain_mvolt`. With `--ha-discovery`,
"Rain sensor voltage" is replaced by "Rain sensor frequency": remove the old
entity in Home Assistant, and its retained config with
`mosquitto_pub -r -n -t homeassistant/sensor/<node>/rain_mvolt/config`.

## Upgrading from 1.3:
- A new reading, `<topic>/rain_state` ( and `rain_state` in `status` ): dry /
  wet / rain / unknown ( see Rain sensor above ).
- `--rain-dry` now also sets the dry limit of the rain condition, with the
  new `--rain-wet` and `--rain-unknown`; the heater uses the same limits.
- A rain sensor NTC reading of raw 1000 or more ( about -48 °C and colder; an
  unconnected NTC reads 1022 .. 1023, shown as -86.7 °C ) or above 150 °C
  ( shorted ) is no longer published.
- With a Hydreon optical rain sensor, add `--rain-sensor hydreon` ( and
  calibrate it, see above ).
- The pressure sensor temperature ( `atm_temp` ) below 0 °C was published
  as about 650 °C; it is now read as a negative value.
- With `--ha-discovery`, Home Assistant gets two new entities: "Rain
  condition" and "Rain" ( a moisture binary sensor ).

## Upgrading from 1.2:
Nothing changes unless you add `--ha-discovery` ( see Home Assistant above ).
With a broker, cw2mqtt now also publishes `online` / `offline` to
`<topic>/availability`.

## Upgrading from 1.1:
No options change. The rain sensor value stays at `<topic>/rain_freq`, as
`Rain Sensor Frequency` in `Hz` ( 1.2 to 1.4 published it as `rain_mvolt`,
in `mV` ).

## Upgrading from 1.0:
Two defaults changed, and they change published values. To keep the 1.0
values, add these to `OPTS` in `/etc/default/cloudwatcher`:
- `-s 22`: the MPSAS reference was 22, it is now Lunatico's 19.6
  ( `mpsas` reads 2.4 lower ).
- `-k 43 50 20 30 80 0 0`: the sky model was fixed to these values, it is
  now Lunatico's linear `33 0 0 0 0 0 0` ( `clouds` changes ).

Other changes visible on MQTT:
- `rain_freq` is named `Rain Sensor Frequency` in `Hz` ( was `Rain Sensor
  Voltage` in `mV` ); the topic and value are the same.
- `<topic>/heater` is new, published only with `--heater`.
- `gust`, `clouds`, `dewpt` and `dew_delta` are only published when their
  readings are available in that cycle.
- `hum` is limited to 0..100 %, and readings of an RH sensor that reports an
  error or an impossible temperature are dropped.
- Serial number, firmware version and constants are always retained.
- Without `-b`, the readings are printed instead of published.

## Tests:
The tests use a simulated CloudWatcher on a fake serial port, so no hardware
is needed:
```
make test
```
With a C++20 compiler they also compare the ESPHome component with the Python version.
