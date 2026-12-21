"""A serial port stand-in that answers like a CloudWatcher"""

HANDSHAKE = b"!\x11" + b" " * 12 + b"0"

def blk(text) -> bytes:
    """Pad a reply block to 15 bytes"""
    raw = text.encode("latin-1") if isinstance(text, str) else text
    assert len(raw) <= 15
    return raw + b" " * (15 - len(raw))

# Older unit: no RH sensor, no anemometer, no pressure sensor
BASIC = {
    b"S!": [blk("!1      -1500")],
    b"T!": [blk("!2       1200")],
    b"C!": [blk("!6        950"), blk("!4        200"), blk("!5        600")],
    b"E!": [blk("!R       3300")],
    b"K!": [blk("!K1234")],
    b"B!": [blk("!V        589")],
    b"M!": [blk(b"!M\x01\x2c\x00\x00\x02\x30\x0d\x7a\x00\x0a\x00\x0a")],
}

# Unit with RH sensor and anemometer
FULL = dict(BASIC)
FULL.update({
    b"t!": [blk("!t         40")],     # 40 * 1.7572 - 46.85 = 23.4 degC
    b"h!": [blk("!h         60")],     # 60 * 125 / 100 - 6 = 69 %
    b"V!": [blk("!w         10")],     # black model: 10 * 0.84 + 3 = 11.4 km/h
})


class FakeSerial: # pylint: disable=too-many-instance-attributes
    """Answers each command with its blocks and a handshake"""

    def __init__(self, responses=None, **kwargs): # pylint: disable=unused-argument
        self.responses = dict(responses if responses is not None else BASIC)
        self.buf = b""
        self.written = []
        self.silent = set()     # commands that get no reply at all
        self.raw = {}           # command -> exact bytes to send instead
        self.chunk = None       # deliver at most this many bytes per poll
        self.is_open = True
        self.dead = False       # nothing replies
        self.pwm = 0            # heater power, set with P, read with Q!

    @property
    def in_waiting(self):
        """Bytes ready to read ( a chunk at a time, if set )"""
        if self.chunk is None:
            return len(self.buf)
        return min(len(self.buf), self.chunk)

    def open(self):
        """Open the port"""
        self.is_open = True

    def read(self, size):
        """Read up to size bytes"""
        out, self.buf = self.buf[:size], self.buf[size:]
        return out

    def reset_input_buffer(self):
        """Drop pending input"""
        self.buf = b""

    def write(self, data):
        """Accept a command, queue the reply"""
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError(f"write() needs bytes, got {type(data).__name__}")
        self.written.append(bytes(data))
        key = bytes(data)
        if self.dead or key in self.silent:
            return len(data)
        if key in self.raw:
            self.buf += self.raw[key]
            return len(data)
        if data.startswith(b"P"):
            self.pwm = int(data[1:5])
            reply = [blk(f"!Q  {self.pwm:>11}")]
        elif key == b"Q!" and key not in self.responses:
            reply = [blk(f"!Q  {self.pwm:>11}")]
        else:
            reply = self.responses.get(key, [])
        self.buf += b"".join(reply) + HANDSHAKE
        return len(data)

    def close(self):
        """Close the port"""
        self.is_open = False
