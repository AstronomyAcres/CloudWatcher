'''
Packet processing functions for cw2mqtt
See: https://github.com/linuxkidd/cw2mqtt
'''

__version__ = "1.1.0"
__author__ = "Michael J. Kidd"

from dataclasses import dataclass
from typing import Dict, Optional
import math
import time
import serial


@dataclass
class CWAnalogCache:
    """Analog values cache"""
    zener_voltage: float
    ldr_voltage: float
    rain_sensor_temp: float
    last_refresh: int

@dataclass
class CWConstants: # pylint: disable=too-many-instance-attributes
    """Contants used throughout CloudWatcher calculations"""
    abs_zero: float
    amb_pull_up_resistance: float
    amb_res_at_25: float
    amb_beta: float
    ldr_max_resistance: float
    ldr_pull_up_resistance: float
    rain_beta: float
    rain_pull_up_resistance: float
    rain_res_at_25: float
    sky_quality_refernce: float

@dataclass
class AutoShutdown:
    """Config parameters for auto-shutdown"""
    delay: int
    switch: int
    heat: int

@dataclass
class SkyTemperatureModel:
    """Parameters used in the Adjusted Sky Temperature Calculation"""
    k_1: float
    k_2: float
    k_3: float
    k_4: float
    k_5: float
    k_6: float
    k_7: float

default_sky_temperature_model = SkyTemperatureModel(100,0,0,0,0,0,0)

# Valid range for the RH sensor's temperature (Rs232_Comms_v130): outside it,
# both the temperature and humidity readings of that sensor are invalid.
RH_TEMP_MIN = -40
RH_TEMP_MAX = 80

# Readings older than this (seconds) are not used as the ambient temperature.
AMBIENT_MAX_AGE = 300

BLOCK_SIZE = 15
HANDSHAKE = b"\x21\x11"
# Blocks whose content is binary, and may hold a '!' byte
BINARY_BLOCKS = (b"M", b"m")
# Wait after opening the port before sending (Rs232_Comms_v130, pocket CloudWatcher)
STARTUP_DELAY = 2.0
REPLY_TIMEOUT = 5.0

WIND_BLACK = 1
WIND_GRAY = 0

def sgn(value: float) -> int:
    """VB-style Sgn(): -1, 0 or 1 (math.copysign never returns 0)"""
    if value > 0:
        return 1
    if value < 0:
        return -1
    return 0

class CloudWatcherException(Exception):
    """Exception class"""

class CloudWatcher: # pylint: disable=too-many-public-methods,too-many-instance-attributes
    """Main CloudWatcher class"""
    analog_cache: CWAnalogCache
    AutoShutdown: AutoShutdown
    constants: CWConstants
    errors: int
    hasl: float
    serial: serial.Serial
    has8: bool

    def __init__(self, port: str, hasl: float, # pylint: disable=too-many-arguments
                 startup_delay: float = STARTUP_DELAY, wind_sensor: int = WIND_BLACK,
                 sky_quality_reference: float = 19.6):
        """
        port:                  serial port, e.g. /dev/ttyUSB0
        hasl:                  height above sea level in meters
        startup_delay:         seconds to wait after opening the port
        wind_sensor:           WIND_BLACK (current anemometer) or WIND_GRAY (original)
        sky_quality_reference: SQReference of the MPSAS light sensor
                               ( Lunatico's default is 19.6 )
        """
        self.errors = 0
        self.wind_sensor = wind_sensor
        self.has8 = False
        self.hasl = hasl
        # (value, time.time()) of the last valid reading, or None
        self.rh_temp = None
        self.ir_sensor_temp = None
        self.rh_sensor_valid = True
        self.serial = serial.Serial(
            port = port,
            baudrate = 9600,
            parity = serial.PARITY_NONE,
            bytesize = serial.EIGHTBITS,
            xonxoff = False,
            timeout = 2,
        )
        if startup_delay > 0:
            time.sleep(startup_delay)
        self.constants = CWConstants(
            abs_zero = 273.15,
            amb_pull_up_resistance = 9.9,
            amb_res_at_25 = 10.0,
            amb_beta = 3811.0,
            ldr_max_resistance = 0,
            ldr_pull_up_resistance = 56,
            rain_beta = 3450.0,
            rain_pull_up_resistance = 1.0,
            rain_res_at_25 = 1.0,
            sky_quality_refernce = sky_quality_reference,
        )
        self.analog_cache = CWAnalogCache(
            zener_voltage = 3.0,
            ldr_voltage = 0,
            rain_sensor_temp = 0,
            last_refresh = 0,
        )
        self.auto_shutdown = AutoShutdown(
            delay = 0,
            switch = 0,
            heat = 0.
        )


    @property
    def ambient_temp(self) -> float:
        """
        Ambient temperature in degC, or -999 when unknown.
        Per the CloudWatcher manual, the RH sensor's temperature is used when
        available, otherwise the IR sensor's own temperature.
        """
        now = time.time()
        for reading in (self.rh_temp, self.ir_sensor_temp):
            if reading is not None and now - reading[1] <= AMBIENT_MAX_AGE:
                return reading[0]
        return -999

    def _set_rh_temp(self, val: float) -> bool:
        """Record an RH sensor temperature; returns False when it is out of range"""
        if RH_TEMP_MIN <= val <= RH_TEMP_MAX:
            self.rh_sensor_valid = True
            self.rh_temp = (val, time.time())
            return True
        self.rh_sensor_valid = False
        self.rh_temp = None
        return False

    def open(self, startup_delay: float = STARTUP_DELAY):
        """(Re)open the serial port, if it is closed"""
        if self.serial.is_open:
            return
        try:
            self.serial.open()
        except Exception as exc:
            raise CloudWatcherException("Fatal: cannot open port") from exc
        if startup_delay > 0:
            time.sleep(startup_delay)
        self.errors = 0

    def close(self):
        """Close the serial port"""
        self.serial.close()

    def read_block(self) -> dict:
        """
        Read the reply to a command: blocks of 15 characters, up to the handshake
        block ( begins with \x21\x11 ), which marks the end of the transmission.
        Waits up to REPLY_TIMEOUT seconds. After a lost or extra byte, the block
        boundaries are found again from the next '!'.
        """
        result = {}
        buf = b""
        start = time.monotonic()
        clean = False
        while time.monotonic() - start < REPLY_TIMEOUT:
            waiting = self.serial.in_waiting
            if waiting:
                buf += self.serial.read(waiting)
            while True:
                bang = buf.find(b"!")
                if bang < 0:
                    buf = b""
                    break
                buf = buf[bang:]
                if len(buf) < BLOCK_SIZE:
                    break
                block, rest = buf[:BLOCK_SIZE], buf[BLOCK_SIZE:]
                if block[0:2] == HANDSHAKE:
                    clean = True
                    break
                inner = block.find(b"!", 1)
                if inner > 0 and block[1:2] not in BINARY_BLOCKS:
                    # a byte was lost: this "block" runs into the next one
                    buf = buf[inner:]
                    continue
                buf = rest
                self._merge(result, block)
            if clean:
                if self.serial.in_waiting > 0:
                    self.serial.flushInput()
                break
            time.sleep(0.05)

        if not clean:
            self.errors += 1
        else:
            self.errors = 0

        # With the new light sensor, the LDR value is synthesized: ignore it
        if 'mpsas' in result:
            result.pop('light', None)
        return result

    def _merge(self, result: dict, block: bytes):
        """Decode one block into result, ignoring anything unexpected"""
        try:
            res = self.process_block(block)
        except Exception: # pylint: disable=broad-exception-caught
            return
        if isinstance(res, dict):
            result.update(res)
        elif isinstance(res, list):
            for i in res:
                if isinstance(i, dict):
                    result.update(i)

    def process_block(self, block: bytes) -> Dict[ str, float ]:
        """Process the block of 15 characters"""
        assert block[0] == 33
        # Binary blocks (M, m) may have non-ASCII bytes after the type letter
        ret = block[1:3].decode('ascii', 'replace').strip()
        method = getattr(self, f"process_{ret}", None)
        if method is None:
            ret = block[1:2].decode('ascii', 'replace').strip()
            method = getattr(self, f"process_{ret}", None)
        if method is None:
            return { f"unknown_{ret}": f"{block}"}
        return method(block)

    def process_ntc(self, raw: int,pull_up: float,at25: float,beta: float) -> float:
        """Process NTC Temperature sensor data"""
        raw = min([max([raw,1]),1022])
        res = pull_up / ( ( 1023 / raw ) - 1 )
        res = math.log( res / at25 )
        return round(1 / ( ( res / beta ) + ( 1 / ( self.constants.abs_zero + 25 ) ) )
                     - self.constants.abs_zero, 1)

    def process_1(self, packet: bytes):
        """Sky IR Tempreature"""
        raw = int(str(packet[2:], "ascii").strip())
        return { 'skyir': { 'name': 'Sky IR Temp', 'raw': raw, 'value': round(raw/100,2),
                           'unit': 'degC' } }

    def process_2(self, packet: bytes):
        """IR Ambient Temperature"""
        raw = int(str(packet[2:], "ascii").strip())
        self.ir_sensor_temp = (raw / 100, time.time())
        return { 'ambir': { 'raw': raw, 'name': 'Ambient IR Temp', 'value': round(raw/100,2),
                           'unit': 'degC' } }

    def process_3(self, packet: bytes):
        """NTC Ambient Temperature"""
        raw = int(str(packet[2:], "ascii").strip())
        val = self.process_ntc(
                raw,
                self.constants.amb_pull_up_resistance,
                self.constants.amb_res_at_25,
                self.constants.amb_beta )
        if val < -40:
            # not fitted ( firmware 3.xx and later )
            return None
        return { 'ntc_temp': { 'name': 'NTC Ambient Temp', 'raw': raw,
                               'value': val, 'unit': 'degC' } }

    def process_4(self, packet: bytes):
        """
        LDR Ambient Light
        When the NEW light sensor is present (output !8), the old output is synthesized
        but should be ignored
        """
        raw = int(str(packet[2:], "ascii").strip())
        raw = min([max([raw,1]),1022])
        if self.has8:
            return None
        return { 'light': { 'raw': raw, 'name': 'Ambient Light', 'unit': 'kOhm',
                            'value': round(self.constants.ldr_pull_up_resistance
                                           / ( ( 1023 / raw ) - 1 ), 1) } }

    def process_5(self, packet: bytes):
        """NTC Temperature of Rain Sensor"""
        raw = int(str(packet[2:], "ascii").strip())
        return { 'rain_temp': { 'raw': raw, 'name': 'Rain Sensor NTC Temperature', 'value':
            self.process_ntc(
                raw,
                self.constants.rain_pull_up_resistance,
                self.constants.rain_res_at_25,
                self.constants.rain_beta ), 'unit': 'degC'} }

    def process_6(self, packet: bytes):
        """Zener Voltage reference"""
        raw = int(str(packet[2:], "ascii").strip())
        return { 'zvolt': { 'raw': raw, 'name': 'Zener Voltage', 'value': round(1023
                                    * self.analog_cache.zener_voltage / raw,3), 'unit': 'V' } }

    def process_8(self, packet: bytes, temp: float = -999):
        """
        NEW Light Sensor
        When the NEW light sensor is present, the old output is synthesized
        but should be ignored
        """

        self.has8 = True
        raw = int(str(packet[2:], "ascii").strip())
        mpsas = self.constants.sky_quality_refernce - ( 2.5 * math.log( 250000 / raw, 10 ))
        if temp == -999:
            temp = self.ambient_temp

        if temp > -999:
            mpsas = ( mpsas - 0.042 ) + ( 0.00212 * temp )
        return { 'mpsas': { 'raw': raw, 'name': 'SQM', 'value': round(mpsas,1), 'unit': 'mpsas' } }

    def process_h(self, packet: bytes):
        """Humidity"""
        raw = int(str(packet[2:], "ascii").strip())
        if raw == 100 or not self.rh_sensor_valid:
            # sensor error
            return None
        rh_val = min(max(raw * 125 / 100 - 6, 0), 100)
        return { 'hum': { 'raw': raw, 'name': 'Humidity', 'value': round( rh_val, 1 ),
                         'unit': '%' } }

    def process_hh(self, packet: bytes):
        """High Res Humidity"""
        raw = int(str(packet[3:], "ascii").strip())
        if not self.rh_sensor_valid:
            return None
        rh_val = min(max(raw * 125 / 65536 - 6, 0), 100)
        return { 'hum': { 'raw': raw, 'name': 'Humidity',
                         'value': round( rh_val, 1 ), 'unit': '%' } }

    def process_K(self, packet: bytes):
        """Serial Number"""
        return { 'serial': { 'name': 'Serial Number',
                            'value': str(packet[2:14], "ascii").strip() } }

    def process_M(self, packet: bytes):
        """Constants"""
        raw = packet[2:]
        self.analog_cache.zener_voltage        = ( 256 * raw[0] + raw[1] ) / 100
        self.constants.ldr_max_resistance      =   256 * raw[2] + raw[3]
        self.constants.ldr_pull_up_resistance  = ( 256 * raw[4] + raw[5] ) / 10
        self.constants.rain_beta               =   256 * raw[6] + raw[7]
        self.constants.rain_res_at_25          = ( 256 * raw[8] + raw[9] ) / 10
        self.constants.rain_pull_up_resistance = ( 256 * raw[10] + raw[11] ) / 10

        return [
            { "zener_voltage": { 'name': 'Zener Constant',
                                'value': self.analog_cache.zener_voltage }},
            { "ldr_max_resistance": { 'name': 'LDR Max Resistance',
                                   'value': self.constants.ldr_max_resistance }},
            { "ldr_pull_up_resistance": { 'name': 'LDR Pull Up Resistance',
                                      'value': self.constants.ldr_pull_up_resistance }},
            { "rain_beta": { 'name': 'Rain Beta', 'value': self.constants.rain_beta }},
            { "rain_res_at_25": { 'name': 'Rain Resistance at 25C',
                              'value': self.constants.rain_res_at_25 }},
            { "rain_pull_up_resistance": { 'name': 'Rain Pull Up Resistance',
                                       'value': self.constants.rain_pull_up_resistance }},
        ]

    def process_m(self, packet: bytes):
        """Auto Shutdown Config"""
        raw = packet[2:]
        self.auto_shutdown.delay  = ( 256 * raw[0] + raw[1] ) * 1.1
        self.auto_shutdown.switch = raw[2]
        self.auto_shutdown.heat   = raw[3]
        if raw[3] > 98:
            self.auto_shutdown.heat = 10
        return [
            { "auto_shutdown_delay": { "name": "Auto Shutdown Delay",
                                      "value": self.auto_shutdown.delay, "unit": "seconds" }},
            { "auto_shutdown_switch": { "name": "Auto Shutdown Switch State",
                                       "value": self.auto_shutdown.switch }},
            { "auto_shutdown_heater": { "name": "Auto Shutdown Rain Heat Level",
                                       "value": self.auto_shutdown.heat, "unit": "%" }}
        ]

    def process_N(self, packet: bytes):
        """Name"""
        return { "name": { 'name': 'Device Name', 'value': str(packet[2:],"ascii").strip() } }

    def process_p(self, packet: bytes ):
        """Atmospheric Pressure, hPa"""
        results = []
        raw = int(str(packet[2:],"ascii").strip())
        # Rs232_Comms_v130 says raw / 16 is in Pa, but on real units it is in
        # hPa ( raw ~16000 -> ~1000 hPa ).
        press = raw / 16
        results.append({ 'abspress': { 'name': 'Absolute Pressure', "raw": raw,
                                      "value": round(press,1), "unit": "hPa" }})
        if self.hasl > -999 and self.ambient_temp > -999:
            press *= math.pow( 1 - ( 0.0065 * self.hasl / ( self.ambient_temp + 0.0065 *
                                      self.hasl + self.constants.abs_zero )), -5.275 )
            results.append({ 'relpress': { 'name': 'Relative Pressure', "raw": raw,
                                          "value": round(press,1), "unit": "hPa" }})
        return results

    def process_Q(self, packet: bytes):
        """PWM Duty Cycle"""
        raw = int(str(packet[2:],"ascii").strip())
        return { 'pwm': { 'raw': raw, 'name': 'PWM Level', 'value': round( raw * 100 / 1023, 1 ),
                         "unit": "%" } }

    def process_q(self, packet: bytes):
        """Temperature of Atmospheric Pressure Sensor"""
        raw = int(str(packet[2:],"ascii").strip())
        return { 'atm_temp': { 'raw': raw, 'name': 'Temperature at Atm Press Sensor',
                             'value': round( raw / 100, 1 ), 'unit': 'degC' } }

    def process_R(self, packet: bytes):
        """
        Rain sensor frequency: the actual frequency read, 0 .. ~6000
        ( Rs232_Comms_v130 errata ). Dry is high, rain is low.
        """
        raw = int(str(packet[2:],"ascii").strip())
        return { 'rain_freq': { 'value': raw, 'name': 'Rain Sensor Frequency', 'unit': 'Hz' } }

    def process_t(self, packet: bytes):
        """Temperature of Relative Humidity sensor"""
        raw = int(str(packet[2:],"ascii").strip())
        if raw == 100:
            # sensor error
            self._set_rh_temp(-999)
            return None
        val = ( raw * 1.7572 ) - 46.85
        if not self._set_rh_temp(val):
            return None
        return { 'hum_temp': { 'raw': raw, 'name': 'Temperature at Humidity Sensor',
                          'value': round( val, 1), 'unit': 'degC' } }

    def process_th(self, packet: bytes):
        """High Res Temperature of Relative Humidity sensor"""
        raw = int(str(packet[3:],"ascii").strip())
        val = ( raw * 175.72 / 65536 ) - 46.85
        if not self._set_rh_temp(val):
            return None
        return { 'hum_temp': { 'raw': raw, 'name': 'Temperature at Humidity Sensor',
                              'value': round( val, 1 ), 'unit': 'degC' } }

    def process_V(self, packet: bytes):
        """Firmware Version Number, sent as e.g. "5.89" or "589" """
        text = str(packet[2:],"ascii").strip()
        raw = float(text) if "." in text else int(text) / 100
        return { 'version': { 'name': 'FW Version', 'value': raw } }

    def process_v(self, packet: bytes):
        """is Wind Sensor Present"""
        raw = int(str(packet[2:],"ascii").strip())
        return { "windpresent": { 'name': 'Wind Sensor Present?', 'value': raw } }

    def process_w(self, packet: bytes, sensor: Optional[int] = None):
        """
        Wind Speed
        sensor ( default: self.wind_sensor ):
          WIND_GRAY  = 0 = gray model ( discontinued ), speed as reported
          WIND_BLACK = 1 = black model
        """
        raw = int(str(packet[2:],"ascii").strip())
        wind = raw
        if sensor is None:
            sensor = self.wind_sensor

        if sensor == WIND_BLACK:
            if wind != 0:
                wind = wind * 0.84 + 3

        return { "wind": { 'raw': raw, 'name': 'Wind Speed', 'value': round(wind,1),
                          'unit': 'km/h' } }

    def process_X(self, packet: bytes): # pylint: disable=unused-argument
        """The switch output is OPEN"""
        return { "switch": { 'name': 'Switch State', 'value': "open" } }

    def process_Y(self, packet: bytes): # pylint: disable=unused-argument
        """The switch output is CLOSED"""
        return { "switch": { 'name': 'Switch State', 'value': "closed" } }

    def get_atm_temp(self):
        """Request the Atmospheric Temperature"""
        self.reset_serial_buffers()
        self.serial.write(b"q!")
        return self.read_block()

    def get_constants(self):
        """Request the Constants"""
        self.reset_serial_buffers()
        self.serial.write(b"M!")
        return self.read_block()

    def get_humidity(self):
        """Request the Humidity"""
        self.reset_serial_buffers()
        self.serial.write(b"h!")
        return self.read_block()

    def get_hum_temp(self):
        """Request the Humidity Sensor Temperature"""
        self.reset_serial_buffers()
        self.serial.write(b"t!")
        return self.read_block()

    def get_name(self):
        """Request the Name"""
        self.reset_serial_buffers()
        self.serial.write(b"A!")
        return self.read_block()

    def get_pressure(self):
        """Request the Atmospheric Pressure"""
        self.reset_serial_buffers()
        self.serial.write(b"p!")
        return self.read_block()

    def set_pwm(self,pwm):
        """Set the PWM duty cycle"""
        packet = "P"+("0000"+str(max(min(1023,pwm),0)))[-4:]+"!"
        self.reset_serial_buffers()
        self.serial.write(str.encode(packet,"ascii"))
        # The device answers with !Q and a handshake; consume it
        return self.read_block()

    def get_pwm(self):
        """Request the PWM duty cycle"""
        self.reset_serial_buffers()
        self.serial.write(b"Q!")
        return self.read_block()

    def get_rain_freq(self):
        """Request the Rain Frequency"""
        self.reset_serial_buffers()
        self.serial.write(b"E!")
        return self.read_block()

    def get_sensor_temp(self):
        """Request the sensor temperature"""
        self.reset_serial_buffers()
        self.serial.write(b"T!")
        return self.read_block()

    def get_serial(self):
        """Request the serial number"""
        self.reset_serial_buffers()
        self.serial.write(b"K!")
        return self.read_block()

    def set_shutdown(self, delay: int, state: int, heat_power: int):
        """
        SET the auto shutdown parameters
        auto_shutdown.delay  = ( 256 * raw[0] + raw[1] ) * 1.1
        auto_shutdown.switch = raw[2]
        auto_shutdown.heat   = raw[3]
        """
        units = max(min(math.floor(delay / 1.1), 0xFFFF), 0)
        payload = bytes([
            units >> 8,
            units & 0xFF,
            max(min(2, int(state)), 0),
            max(min(99, int(heat_power)), 0),
        ])
        if b"!" in payload:
            # The firmware ends a command at '!' (0x21): this value would be
            # cut short and the stored parameters left undefined.
            raise CloudWatcherException(
                "Shutdown parameters encode a '!' byte (0x21); adjust the delay "
                "or the heater power by one unit")

        self.reset_serial_buffers()
        self.serial.write(b"l" + payload + b" " * 8 + b"!")
        return self.read_block()

    def get_shutdown(self):
        """Request the auto shutdown parameters"""
        self.reset_serial_buffers()
        self.serial.write(b"m!")
        return self.read_block()

    def get_sky_irtemp(self):
        """Request the IR Sky Temperature"""
        self.reset_serial_buffers()
        self.serial.write(b"S!")
        return self.read_block()

    def get_switch(self):
        """Request the switch state"""
        self.reset_serial_buffers()
        self.serial.write(b"F!")
        return self.read_block()

    def set_switch_close(self):
        """Set the switch to 'closed' state"""
        self.reset_serial_buffers()
        self.serial.write(b"H!")
        return self.read_block()

    def set_switch_open(self):
        """Set the switch to 'open' state"""
        self.reset_serial_buffers()
        self.serial.write(b"G!")
        return self.read_block()

    def get_values(self):
        """Request the values list"""
        self.reset_serial_buffers()
        self.serial.write(b"C!")
        return self.read_block()

    def get_version(self):
        """Request the Firmware Version"""
        self.reset_serial_buffers()
        self.serial.write(b"B!")
        return self.read_block()

    def get_wind_sensor(self):
        """Request if the Wind Sensor is present"""
        self.reset_serial_buffers()
        self.serial.write(b"v!")
        return self.read_block()

    def get_wind_speed(self):
        """Request the wind speed"""
        self.reset_serial_buffers()
        self.serial.write(b"V!")
        return self.read_block()

    def reset_serial_buffers(self):
        """Reset the serial buffers in the CloudWatcher"""
        self.serial.write(b"z!")
        self.read_block()

    def get_adjusted_sky(self, t_s: float, t_a: float = -999,
                         model: SkyTemperatureModel = default_sky_temperature_model) -> float:
        """Compute the adjuted sky temperature, per Lunatico's formula"""
        if t_a == -999:
            if self.ambient_temp > -999:
                t_a = self.ambient_temp
            else:
                return None

        if abs((model.k_2 / 10 - t_a)) < 1:
            t_67 = (
                sgn(model.k_6)
                * sgn(t_a - model.k_2 / 10)
                * abs((model.k_2 / 10 - t_a))
            )
        else:
            t_67 = (
                model.k_6
                / 10
                * sgn(t_a - model.k_2 / 10)
                * (math.log(abs((model.k_2 / 10 - t_a))) / math.log(10) + model.k_7 / 100)
            )

        t_d = (
            (model.k_1 / 100) * (t_a - model.k_2 / 10)
            + (model.k_3 / 100) * pow(math.exp(t_a * model.k_4 / 1000), model.k_5 / 100)
            + t_67
        )

        return round(t_s - t_d, 2)
