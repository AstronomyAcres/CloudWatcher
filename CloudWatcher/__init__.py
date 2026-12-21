'''
Packet processing functions for cw2mqtt
See: https://github.com/AstronomyAcres/cloudwatcher-serial2mqtt-py
'''

__version__ = "1.5.0"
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

    def __init__(self, port: str, hasl: float, *,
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
        # True once the electrical constants were read from the device ( M! )
        self.constants_read = False
        # Which variant of a sensor produced a reading, e.g. {'hum': 'high_res'}
        self.sources = {}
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
                    self.serial.reset_input_buffer()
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
        # Two letter types ( hh, th ) first, then one letter ( h, t, 1 ... )
        for end in (3, 2):
            method = getattr(self, f"process_{block[1:end].decode('ascii', 'replace').strip()}",
                             None)
            if callable(method):
                return method(block)
        return { f"unknown_{block[1:2].decode('ascii', 'replace').strip()}": f"{block}"}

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
        self.sources['light'] = 'ldr'
        return { 'light': { 'raw': raw, 'name': 'Ambient Light', 'unit': 'kOhm',
                            'value': round(self.constants.ldr_pull_up_resistance
                                           / ( ( 1023 / raw ) - 1 ), 1) } }

    def process_5(self, packet: bytes):
        """
        NTC Temperature of Rain Sensor. An open NTC reads near full scale ( 1022 ..
        1023; dropped from 1000 up ), a shorted one near 0: no reading, e.g. with a
        Hydreon optical rain sensor, whose adapter leaves the capacitive sensor's
        NTC unconnected.
        """
        raw = int(str(packet[2:], "ascii").strip())
        if raw <= 0 or raw >= RAIN_NTC_OPEN_RAW:
            return None
        temp = self.process_ntc( raw, self.constants.rain_pull_up_resistance,
                                 self.constants.rain_res_at_25, self.constants.rain_beta )
        if temp > RAIN_NTC_MAX:
            return None
        return { 'rain_temp': { 'raw': raw, 'name': 'Rain Sensor NTC Temperature', 'value':
            temp, 'unit': 'degC'} }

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
        self.sources['mpsas'] = 'mpsas'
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
        self.sources['hum'] = 'low_res'
        return { 'hum': { 'raw': raw, 'name': 'Humidity', 'value': round( rh_val, 1 ),
                         'unit': '%' } }

    def process_hh(self, packet: bytes):
        """High Res Humidity"""
        raw = int(str(packet[3:], "ascii").strip())
        if not self.rh_sensor_valid:
            return None
        rh_val = min(max(raw * 125 / 65536 - 6, 0), 100)
        self.sources['hum'] = 'high_res'
        return { 'hum': { 'raw': raw, 'name': 'Humidity',
                         'value': round( rh_val, 1 ), 'unit': '%' } }

    def process_K(self, packet: bytes):
        """Serial Number"""
        return { 'serial': { 'name': 'Serial Number',
                            'value': str(packet[2:14], "ascii").strip(" \x00") } }

    def process_M(self, packet: bytes):
        """Constants"""
        raw = packet[2:]
        self.analog_cache.zener_voltage        = ( 256 * raw[0] + raw[1] ) / 100
        self.constants.ldr_max_resistance      =   256 * raw[2] + raw[3]
        self.constants.ldr_pull_up_resistance  = ( 256 * raw[4] + raw[5] ) / 10
        self.constants.rain_beta               =   256 * raw[6] + raw[7]
        self.constants.rain_res_at_25          = ( 256 * raw[8] + raw[9] ) / 10
        self.constants.rain_pull_up_resistance = ( 256 * raw[10] + raw[11] ) / 10
        self.constants_read = True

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
        """
        Temperature of Atmospheric Pressure Sensor, in 1/100 degC.
        The firmware sends it as an unsigned 16 bit value: below 0 degC it wraps
        ( -5.76 degC arrives as 64960 ), so read it as two's complement.
        """
        raw = int(str(packet[2:],"ascii").strip())
        val = raw - 65536 if raw >= 32768 else raw
        return { 'atm_temp': { 'raw': raw, 'name': 'Temperature at Atm Press Sensor',
                             'value': round( val / 100, 1 ) + 0.0, 'unit': 'degC' } }

    def process_R(self, packet: bytes):
        """
        Rain sensor frequency, in Hz: the frequency read, 0 .. ~6000 ( Rs232_Comms_v130;
        Lunatico's manual counts it in cycles ). Dry is high, rain is low.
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
        self.sources['hum_temp'] = 'low_res'
        return { 'hum_temp': { 'raw': raw, 'name': 'Temperature at Humidity Sensor',
                          'value': round( val, 1), 'unit': 'degC' } }

    def process_th(self, packet: bytes):
        """High Res Temperature of Relative Humidity sensor"""
        raw = int(str(packet[3:],"ascii").strip())
        val = ( raw * 175.72 / 65536 ) - 46.85
        if not self._set_rh_temp(val):
            return None
        self.sources['hum_temp'] = 'high_res'
        return { 'hum_temp': { 'raw': raw, 'name': 'Temperature at Humidity Sensor',
                              'value': round( val, 1 ), 'unit': 'degC' } }

    def process_V(self, packet: bytes):
        """
        Firmware Version Number, sent as e.g. "5.89" or "589". Some units end the
        block with a NUL instead of a space: "!V        5.89\x00"
        """
        text = str(packet[2:],"ascii").strip(" \x00")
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
        self.sources['wind'] = 'black' if sensor == WIND_BLACK else 'gray'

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
        return self._command(b"q!")

    def get_constants(self):
        """Request the Constants"""
        return self._command(b"M!")

    def get_humidity(self):
        """Request the Humidity"""
        return self._command(b"h!")

    def get_hum_temp(self):
        """Request the Humidity Sensor Temperature"""
        return self._command(b"t!")

    def get_name(self):
        """Request the Name"""
        return self._command(b"A!")

    def get_pressure(self):
        """Request the Atmospheric Pressure"""
        return self._command(b"p!")

    def set_pwm(self,pwm):
        """Set the PWM duty cycle"""
        packet = "P"+("0000"+str(max(min(1023,pwm),0)))[-4:]+"!"
        # The device answers with !Q and a handshake; consume it
        return self._command(str.encode(packet,"ascii"))

    def get_pwm(self):
        """Request the PWM duty cycle"""
        return self._command(b"Q!")

    def get_rain_freq(self):
        """Request the Rain Sensor value ( E! )"""
        return self._command(b"E!")

    def get_sensor_temp(self):
        """Request the sensor temperature"""
        return self._command(b"T!")

    def get_serial(self):
        """Request the serial number"""
        return self._command(b"K!")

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

        return self._command(b"l" + payload + b" " * 8 + b"!")

    def get_shutdown(self):
        """Request the auto shutdown parameters"""
        return self._command(b"m!")

    def get_sky_irtemp(self):
        """Request the IR Sky Temperature"""
        return self._command(b"S!")

    def get_switch(self):
        """Request the switch state"""
        return self._command(b"F!")

    def set_switch_close(self):
        """Set the switch to 'closed' state"""
        return self._command(b"H!")

    def set_switch_open(self):
        """Set the switch to 'open' state"""
        return self._command(b"G!")

    def get_values(self):
        """Request the values list"""
        return self._command(b"C!")

    def get_version(self):
        """Request the Firmware Version"""
        return self._command(b"B!")

    def get_wind_sensor(self):
        """Request if the Wind Sensor is present"""
        return self._command(b"v!")

    def get_wind_speed(self):
        """Request the wind speed"""
        return self._command(b"V!")

    def _command(self, command: bytes) -> dict:
        """
        Send one command and read its reply. Stale input is discarded first.
        When no handshake arrives, z! resets the device's RS232 buffer pointers
        so the next command starts clean; self.errors still reports the failure.
        """
        self.serial.reset_input_buffer()
        self.serial.write(command)
        result = self.read_block()
        if self.errors:
            errors = self.errors
            self.reset_serial_buffers()
            self.errors = errors
        return result

    def reset_serial_buffers(self):
        """Reset the RS232 buffer pointers in the CloudWatcher ( z! )"""
        self.serial.reset_input_buffer()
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


# Rain sensor value at or above this is dry. Lunatico's software uses 3200, but
# capacitive sensors read in steps of 128 and some stay at 3072 for hours when dry
RAIN_DRY_LIMIT = 3072

@dataclass
class RainHeaterConfig: # pylint: disable=too-many-instance-attributes
    """
    Rain sensor heater settings, as in Lunatico's software
    ( RainSensorHeaterAlgorithm.pdf; defaults are that document's example )
    """
    low_temp: float = 0             # below this ambient ( degC ) ...
    low_delta: float = 6            # ... the target is low_temp + low_delta
    high_temp: float = 20           # above this ambient ( degC ) ...
    high_delta: float = 4           # ... the target is ambient + high_delta
    min_power: float = 10           # minimum heater power ( % )
    impulse_temp: float = 10        # heat impulse: ambient + impulse_temp ( degC ) ...
    impulse_duration: float = 60    # ... held for this many seconds ...
    impulse_cycle: float = 600      # ... after this many seconds of wet / rain
    dry_threshold: float = RAIN_DRY_LIMIT  # rain frequency at or above this is dry
    unknown_below: float = 40       # ... below this ( or above 8000 ) unknown, not wet

    @property
    def impulse_enabled(self) -> bool:
        """Setting any impulse field to zero disables the mechanism"""
        return bool(self.impulse_temp and self.impulse_duration and self.impulse_cycle)


# ( temperature difference > degC, power change in % ) for a 10 second read cycle
HEATER_STEPS = ( (8, 40), (4, 20), (3, 10), (2, 6), (1, 4), (0.5, 2), (0.3, 1) )
HEATER_STEP_PERIOD = 10
# Longest period one adjustment is scaled for, e.g. after a pause
HEATER_MAX_PERIOD = 60
# Rain sensor values outside RAIN_UNKNOWN_BELOW .. RAIN_UNKNOWN_ABOVE are
# 'Unknown' ( sensor error ), not wet. Lunatico's software: unknown below its
# Rain limit ( default 40 ), and above 8000 since version 9.2.0.
RAIN_UNKNOWN_BELOW = 40
RAIN_UNKNOWN_ABOVE = 8000
# Rain sensor NTC: a raw reading from this up is an open NTC ( about -48 degC and
# colder; an unconnected one reads 1022 .. 1023 ), above this ( degC ) a shorted one
RAIN_NTC_OPEN_RAW = 1000
RAIN_NTC_MAX = 150

# Rain conditions, as in Lunatico's software
RAIN_DRY = "dry"
RAIN_WET = "wet"
RAIN_RAIN = "rain"
RAIN_UNKNOWN = "unknown"
RAIN_CONDITIONS = ( RAIN_DRY, RAIN_WET, RAIN_RAIN, RAIN_UNKNOWN )

# Rain sensor types
RAIN_CAPACITIVE = "capacitive"      # the standard, heated capacitive sensor
RAIN_HYDREON = "hydreon"            # a Hydreon optical sensor ( RG-9 ... ), no heater


@dataclass(frozen=True)
class RainLimits:
    """
    Rain condition limits on the rain sensor value, as in Lunatico's software
    ( Limits tab ). Defaults are its capacitive sensor's, except dry: at 3072 and
    above ( Lunatico: 3200, see RAIN_DRY_LIMIT ), wet from 2800, rain from 40, unknown
    below 40 or above 8000.
    A Hydreon sensor needs limits from a calibration of its two readings.
    """
    dry: float = RAIN_DRY_LIMIT
    wet: float = 2800
    unknown_below: float = RAIN_UNKNOWN_BELOW

    def __post_init__(self):
        if not self.unknown_below < self.wet < self.dry:
            raise ValueError("rain limits must be: unknown < wet < dry, got "
                             f"{self.unknown_below:g} {self.wet:g} {self.dry:g}")

    def condition(self, value: Optional[float]) -> str:
        """dry / wet / rain / unknown, for one rain sensor value"""
        if value is None or value < self.unknown_below or value > RAIN_UNKNOWN_ABOVE:
            return RAIN_UNKNOWN
        # A dry sensor may read exactly the limit ( e.g. 3072 ): that is dry
        if value >= self.dry:
            return RAIN_DRY
        if value >= self.wet:
            return RAIN_WET
        return RAIN_RAIN

HEATER_NORMAL = "normal"
HEATER_IMPULSE = "impulse"          # heating at 100 % to the impulse temperature
HEATER_HOLD = "impulse_hold"        # holding the impulse temperature
HEATER_NO_DATA = "no_data"          # temperatures unknown: minimum power


class RainHeater: # pylint: disable=too-many-instance-attributes
    """
    Rain sensor heater control loop. It does no I/O: call update() once per
    read cycle with the latest readings, and send the returned power to the
    device ( set_pwm ).
    """

    def __init__(self, config: Optional[RainHeaterConfig] = None,
                 power: Optional[float] = None):
        self.config = config or RainHeaterConfig()
        self.power = self.clamp(self.config.min_power if power is None else power)
        self.mode = HEATER_NORMAL
        self.target = None
        self.wet_since = None
        self.phase_since = None
        self.last_update = None

    def clamp(self, power: float) -> float:
        """Limit a power to min_power .. 100 %"""
        return min(max(power, self.config.min_power, 0), 100)

    def target_temp(self, ambient: float) -> float:
        """Rain sensor target temperature for an ambient temperature"""
        cfg = self.config
        if ambient < cfg.low_temp:
            return cfg.low_temp + cfg.low_delta
        if ambient > cfg.high_temp or cfg.high_temp <= cfg.low_temp:
            return ambient + cfg.high_delta
        delta = cfg.low_delta + ( (ambient - cfg.low_temp) * (cfg.high_delta - cfg.low_delta)
                                  / (cfg.high_temp - cfg.low_temp) )
        return ambient + delta

    @staticmethod
    def step(difference: float, period: float) -> float:
        """Power change ( % ) for a temperature difference over a read period"""
        for limit, change in HEATER_STEPS:
            if abs(difference) > limit:
                return change * period / HEATER_STEP_PERIOD
        return 0

    def _regulate(self, rain_temp: float, period: float):
        difference = rain_temp - self.target
        change = self.step(difference, period)
        if difference > 0:
            self.power = self.clamp(self.power - change)
        elif difference < 0:
            self.power = self.clamp(self.power + change)

    def _track_wet(self, rain_freq: Optional[float], now: float):
        if rain_freq is None:
            return
        # A dry sensor may read exactly the threshold ( e.g. 3072 ): that is dry
        if (self.config.unknown_below <= rain_freq < self.config.dry_threshold
                and rain_freq <= RAIN_UNKNOWN_ABOVE):
            if self.wet_since is None:
                self.wet_since = now
        else:
            self.wet_since = None

    def update(self, ambient: Optional[float], rain_temp: Optional[float],
               rain_freq: Optional[float], now: float) -> float:
        """
        One control step. ambient and rain_temp in degC ( None if unknown ),
        rain_freq as read, now in seconds ( time.monotonic() ).
        Returns the heater power in %.
        """
        cfg = self.config
        period = HEATER_STEP_PERIOD if self.last_update is None else \
            min(max(now - self.last_update, 0), HEATER_MAX_PERIOD)
        self.last_update = now

        if ambient is None or rain_temp is None:
            self.mode = HEATER_NO_DATA
            self.target = None
            self.power = self.clamp(cfg.min_power)
            return self.power
        if self.mode == HEATER_NO_DATA:
            self.mode = HEATER_NORMAL

        self._track_wet(rain_freq, now)

        if (self.mode == HEATER_NORMAL and cfg.impulse_enabled and self.wet_since is not None
                and now - self.wet_since >= cfg.impulse_cycle):
            self.mode = HEATER_IMPULSE
            self.phase_since = now

        if self.mode == HEATER_IMPULSE:
            self.target = ambient + cfg.impulse_temp
            if rain_temp >= self.target:
                self.mode = HEATER_HOLD
                self.phase_since = now
            elif now - self.phase_since >= cfg.impulse_cycle:
                # never reached the impulse temperature: give up
                self._end_impulse(now)
            else:
                self.power = 100
                return self.power

        if self.mode == HEATER_HOLD:
            if now - self.phase_since >= cfg.impulse_duration:
                self._end_impulse(now)
            else:
                self.target = ambient + cfg.impulse_temp

        if self.mode == HEATER_NORMAL:
            self.target = self.target_temp(ambient)

        self._regulate(rain_temp, period)
        return self.power

    def _end_impulse(self, now: float):
        self.mode = HEATER_NORMAL
        self.phase_since = None
        # another impulse only after another full cycle of wet / rain
        if self.wet_since is not None:
            self.wet_since = now

    def status(self) -> dict:
        """The heater state, for publishing"""
        return { 'heater': { 'name': 'Rain Sensor Heater', 'value': round(self.power, 1),
                             'unit': '%', 'mode': self.mode,
                             'target': None if self.target is None else round(self.target, 1) } }
