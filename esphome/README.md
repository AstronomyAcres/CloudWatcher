# CloudWatcher on an ESP32, with ESPHome
An [ESPHome](https://esphome.io) component that does what `cw2mqtt.py` does, on an
ESP32 wired to the CloudWatcher's serial port: the same polling, averaging,
calculations, rain condition and rain sensor heater control, with the same
options. Needs ESPHome 2026.12 ( the version it was tested with ) or later.

| File                    | For                                                         |
|-------------------------|-------------------------------------------------------------|
| `cloudwatcher.yaml`     | Home Assistant, through ESPHome's own API                   |
| `cloudwatcher-mqtt.yaml`| the same, plus the MQTT messages of `cw2mqtt.py`            |
| `cloudwatcher-c3.yaml`  | an ESP32-C3 SuperMini, e.g. inside the CloudWatcher         |
| `components/`           | the component                                               |

It was tested with a simulated CloudWatcher, not yet with a real unit.

## Wiring
```
12 V ─┬─ fuse ───────────────────────────────── CloudWatcher power jack
      └─ fuse ── ISOLATED 12 V → 5 V, 3 W or more ── ESP32 5V / VIN and GND
                                                       │
                                             3V3, GND, GPIO16, GPIO17
                                                       │
                                                    MAX3232 ── DB9 ── CloudWatcher
```

| ESP32          | MAX3232 TTL side | MAX3232 RS-232 side | CloudWatcher DB9            |
|----------------|------------------|---------------------|-----------------------------|
| GPIO16 ( RX )  | R1OUT            | R1IN                | 2, data from the CloudWatcher |
| GPIO17 ( TX )  | T1IN             | T1OUT               | 3, data to the CloudWatcher |
| GND            | GND              | GND                 | 5, ground                   |
| 3V3            | VCC              |                     |                             |

- **Use an isolated converter.** The CloudWatcher has a rectifier bridge at its
  power input ( manual, appendix 2 ), so its ground is about a diode drop above
  the negative side of the supply. With an ordinary converter, the serial ground
  wire would bridge that diode, and carry return current of the CloudWatcher and
  its heater through the ESP32 board. For the same reason, do not connect the
  ESP32's ground to the supply's negative side anywhere else.
- **Use a MAX3232 module at 3.3 V.** RS-232 levels destroy the ESP32's pins.
- **Check the DB9 pins** before connecting: Lunatico publishes no pinout, these are
  the usual ones of a device that plugs into a PC. With the CloudWatcher
  powered, pin 2 idles at -5 V or lower against pin 5. Many MAX3232 modules
  with a DB9 socket have 2 and 3 the other way around.
- **Supply**: 12 V, 2 A. The CloudWatcher takes 12 to 18 V; Lunatico recommends
  15 V, and its heater is likely to be weaker at 12 V. For 15 V, choose a
  converter that accepts it.
- GPIO16 and 17 are free on an ESP32-WROOM, not on boards with PSRAM ( WROVER ):
  set other pins with `tx_pin` and `rx_pin`. The USB port has its own UART and
  keeps working for logs. While USB is connected to a computer, the grounds of
  the two are connected.

## Inside the CloudWatcher
A small ESP32-C3 board should fit in the CloudWatcher's case, so that its cable only has
to bring 12 V. Use `cloudwatcher-c3.yaml`. This is worked out from Lunatico's
photos and diagram of board v2.6 ( 2022 ), **and has not been built yet**: other
versions may differ, so check and measure yours. See
[Replacing the lid](https://lunaticoastro.com/docs/CloudWatcherLidReplacement.pdf)
( how to open it ) and
[Connecting the board](https://lunaticoastro.com/docs/ConnectingTheCWBoard.pdf)
( its terminals ). Get it working on the bench, through the DB9 connector, first.
```
12 V input, + ── fuse ── Schottky diode ── small 12 V → 5 V buck ── C3 5V
GND terminal ─────────────── ground of the buck, the C3 and the MAX3232
TXD terminal ── R1IN  MAX3232 R1OUT ── C3 GPIO3
RXD terminal ── T1OUT MAX3232 T1IN ─── C3 GPIO4
                      MAX3232 VCC ──── C3 3V3
```
- Here the converter need not be isolated: with its ground on the board's `GND`
  terminal, everything is on the same side of the CloudWatcher's rectifier. Do not
  use the negative wire of the 12 V input as ground.
- The diode protects the converter when the supply is connected the other way
  around, which the CloudWatcher itself accepts. The C3 is then off.
- Do not take 5 V from the CloudWatcher's board: what it can spare is not
  documented, and the current peaks of Wi-Fi could upset its readings.

With the case open and only the original wiring, measure against `GND`:
1. The two wires of the 12 V input ( red and black in the diagram ): the positive one
   goes to the fuse.
2. `TXD`, idle: negative or about 0 V fits the MAX3232. About +5 V is a logic level:
   use a 5 V to 3.3 V level shifter instead of the MAX3232.

Then, with the power off:
- Take the serial wires of the main cable ( yellow and green in the diagram ) off
  `TXD` and `RXD`, and insulate them: only one device can send to `RXD`.
- Remove or cover the LEDs of the C3 board: the light sensor is in the same case.
- Keep the vent holes and the window of the light sensor free, and the C3 away from
  the sensors: its heat may raise their temperature readings slightly.
- Coat the boards against condensation, but not the antenna or the USB port.
- Check the Wi-Fi signal where the unit will be mounted. The antenna of these boards is
  weak; there are versions with a connector for an external one.
- Try an update over Wi-Fi before closing the case: USB is out of reach afterwards.

## Installation
1. Create `secrets.yaml` in this folder ( see the top of `cloudwatcher.yaml` )
2. Set your options in `cloudwatcher.yaml`, and remove the sensors your unit does
   not have
3. `esphome run cloudwatcher.yaml` ( or `cloudwatcher-mqtt.yaml` ), the first time
   over USB

With the ESPHome dashboard, copy the YAML there, and use the `github://` source in
`external_components` instead of `components`.

## Options
Under `cloudwatcher:`. The defaults are those of `cw2mqtt.py`, and the
[main README](../README.md) explains the sky model, rain sensor and heater.

| cw2mqtt.py                | ESPHome                                              |
|---------------------------|------------------------------------------------------|
| `-e 1222`                 | `elevation: 1222`                                    |
| `-i 15`                   | `interval: 15s`                                      |
| `-a gray`                 | `anemometer: gray`                                   |
| `-s 19.6`                 | `sqm_reference: 19.6`                                |
| `-k 33 0 0 0 0 0 0`       | `sky_model: [33, 0, 0, 0, 0, 0, 0]`                  |
| `--rain-sensor hydreon`   | `rain_sensor: hydreon`                               |
| `--rain-dry`, `--rain-wet`, `--rain-unknown` | `rain_dry`, `rain_wet`, `rain_unknown` |
| `--heater`                | `heater: true`                                       |
| `--heater-low 0 6`        | `heater_low: [0, 6]`                                 |
| `--heater-high 20 4`      | `heater_high: [20, 4]`                               |
| `--heater-min 10`         | `heater_min: 10`                                     |
| `--heater-impulse 10 60 600` | `heater_impulse: [10, 60, 600]`                   |
| `-t cloudwatcher/allsky`  | `topic: cloudwatcher/allsky` ( needs `mqtt:` )       |
| `-r`                      | `retain: true` ( with `topic` )                      |
| `-p`                      | `uart:`                                              |
| `-b`                      | `mqtt:` `broker`                                     |
| `--ha-discovery`, `--ha-prefix` | `mqtt:` `discovery`, `discovery_prefix`        |
| `--ha-name`               | `esphome:` `friendly_name`                           |

For a Hydreon sensor:
```yaml
cloudwatcher:
  rain_sensor: hydreon
  # from a calibration ( see the main README ); without them there is no rain condition
  rain_dry: 1500
  rain_wet: 1400
  rain_unknown: 100
```
and remove `rain_temp`; `heater: true` is refused, as in `cw2mqtt.py`.

## Sensors
The keys are the MQTT topics of `cw2mqtt.py`:
- `sensor`: `skyir`, `clouds`, `hum_temp`, `ambir`, `ntc_temp`, `atm_temp`, `hum`,
  `dewpt`, `dew_delta`, `abspress`, `relpress`, `rain_freq`, `rain_temp`, `wind`,
  `gust`, `light`, `mpsas`, `zvolt`, `heater`, `heater_target`
- `text_sensor`: `rain_state` ( dry / wet / rain / unknown ), `heater_mode`, `serial`,
  `version`
- `binary_sensor`: `rain` ( on for wet or rain ), `connection` ( off when the
  CloudWatcher has not replied for 30 seconds )

A sensor without a new reading for 5 intervals ( at least 2 minutes ) becomes
unknown, instead of keeping its last value. For a roof or dome, treat `unknown`
and `unavailable` as unsafe.

## Differences from cw2mqtt.py
- ESPHome cannot add sensors by itself: those in the YAML exist, also when the unit
  has no such sensor.
- `epoch` is left out of the MQTT messages until the clock is set ( `time:` ).
- `<topic>/availability` comes from the `birth_message` and `will_message` of `mqtt:`.
- The serial number and firmware version are asked again when the CloudWatcher did
  not answer at startup, as both start together on one supply.
- Before a restart or after an update the heater is set to its minimum. After a
  crash or power loss of the ESP32 it stays at its last power until the ESP32 is
  back, or the CloudWatcher's own auto-shutdown applies its stored heater power.

## Tests
`make test` in the main folder also builds `cw_core.cpp` for the computer it runs on,
if there is a C++20 compiler, and compares it with the Python version: the same
simulated unit must give the same commands and readings. Change both together.
