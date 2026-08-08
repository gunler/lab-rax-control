"""Drive WS2812B LEDs from the Jetson's SPI port, with no kernel driver.

A WS2812B wants a 800 kHz self-clocked stream: every bit is 1.25 us long and
carries its value in how much of that time the line is high (~0.4 us for a
zero, ~0.8 us for a one). The Jetson has no PWM-plus-DMA path to a header pin
the way a Pi does, and bit-banging it from Python would be hopeless - a single
scheduler hiccup mid-frame is a strip full of random colours.

So the frame is *pre-rendered into SPI bytes* and handed to the SPI controller
in one write. Clock the bus at 3.2 MHz and one SPI bit is 0.3125 us, so four of
them are 1.25 us - exactly one WS2812B bit:

    LED bit 0  ->  SPI 0b1000   (0.31 us high, 0.94 us low)
    LED bit 1  ->  SPI 0b1100   (0.63 us high, 0.63 us low)

Four SPI bits per LED bit, 24 bits per LED, so twelve bytes per LED and the
whole ten-LED ring is 120 bytes plus a low tail to latch it. The controller
clocks that out on its own; nothing in Python has to be on time.

**Why four bits and not three.** Three bits at 2.4 MHz is the encoding every
tutorial reaches for, and it hits the same 1.25 us period with less data. It
also puts the one-bit's high time at 0.83 us, against a datasheet maximum of
0.85 - and on the strip in this rack that failed in a way worth writing down:
the first two LEDs decoded perfectly and everything after them was noise. Each
WS2812B retimes what it received before passing it on, so a marginal bit is not
a local glitch, it is an error the rest of the chain inherits. Four bits at
3.2 MHz costs a third more bytes and lands both pulses in the middle of their
windows (0.31 and 0.63 us) instead of on an edge. Ten LEDs is 168 bytes either
way; there is nothing to win by being clever here.

Wiring (Jetson Orin 40-pin header):

    pin 19  SPI1_MOSI  -> level shifter -> strip DIN
    pin 6   GND        -> strip GND  (and the supply's GND - shared ground is
                          not optional, the data line is referenced to it)
    5V                 -> strip +5V

SPI1 has to be enabled first with `sudo /opt/nvidia/jetson-io/jetson-io.py`
(Configure the 40-pin header -> spi1), which reboots. After that the device is
/dev/spidev0.0.

The strip reads a logic high as 0.7 x VDD, which at 5 V is 3.5 V - above what a
3.3 V header pin can produce. It very often works anyway and then fails on a
warm day; a 74AHCT125 on the data line, or feeding the strip through a diode so
it runs at ~4.3 V, is the difference between a light and an intermittent one.

Hardware-free by design: spidev is imported lazily, so this module can be
imported and its encoder tested on a machine that has neither.
"""

# ---------------- BUS ----------------
SPI_BUS = 0
SPI_DEVICE = 0
SPI_HZ = 3_200_000        # 4 SPI bits = one 1.25 us WS2812B bit

# How many SPI bits carry one WS2812B bit, and what they look like. Kept as
# constants rather than inlined so the encoder and the timing comment above
# cannot drift apart.
BITS_PER_BIT = 4
SPI_ZERO = 0b1000
SPI_ONE = 0b1100

# WS2812B latches when the line has been low for >50 us. At 3.2 MHz that is 20
# bytes; 64 is ~160 us, which costs nothing at 30 fps and survives a controller
# that pads or trims the tail of a transfer.
RESET_BYTES = 64

# A frame that starts mid-stream can be read as data by a strip still waiting
# for the previous latch, so every write is preceded by its own quiet period.
PREFIX_BYTES = 8

# ---------------- POWER ----------------
# Roughly what one WS2812B draws with a single channel at full: 20 mA, plus
# about 1 mA for the controller inside it doing nothing. Ten LEDs at full white
# is therefore ~610 mA, which is more than the header's 5 V pin should be asked
# for. scale_for_power() below is the cheap insurance: it dims the whole frame
# rather than letting a white flash brown out the rail.
MA_PER_CHANNEL = 20.0 / 255.0
MA_IDLE_PER_LED = 1.0

# Conservative for the header pin. Raise it if the strip has its own supply.
DEFAULT_MAX_MA = 500.0


def _byte_table():
    """256 -> BITS_PER_BIT bytes. Built once; encoding is then a lookup a byte."""
    table = []
    for value in range(256):
        bits = 0
        for i in range(8):
            bits <<= BITS_PER_BIT
            bits |= SPI_ONE if value & (0x80 >> i) else SPI_ZERO
        table.append(bits.to_bytes(BITS_PER_BIT, "big"))
    return table


_TABLE = _byte_table()


def encode(pixels):
    """(r, g, b) tuples -> the SPI byte stream that draws them.

    WS2812Bs take green first, which is the single most common reason a new
    strip lights up in the wrong colours.
    """
    out = bytearray(PREFIX_BYTES)
    for r, g, b in pixels:
        out += _TABLE[g & 0xFF]
        out += _TABLE[r & 0xFF]
        out += _TABLE[b & 0xFF]
    out += bytes(RESET_BYTES)
    return bytes(out)


def frame_milliamps(pixels):
    """What a frame would draw, in mA, at the usual 20 mA per full channel."""
    total = MA_IDLE_PER_LED * len(pixels)
    for r, g, b in pixels:
        total += (r + g + b) * MA_PER_CHANNEL
    return total


def scale_for_power(pixels, max_ma=DEFAULT_MAX_MA):
    """Dim a frame uniformly until it fits the budget. Returns (pixels, factor).

    Uniform on purpose: dropping the brightest LED to fit would change what the
    picture *says*, and on a ring where the bright pixel is the comet head that
    is the one thing worth reading.
    """
    if not max_ma:
        return pixels, 1.0

    draw = frame_milliamps(pixels)
    if draw <= max_ma:
        return pixels, 1.0

    # The idle draw is not dimmable, so only the part above it can be scaled.
    idle = MA_IDLE_PER_LED * len(pixels)
    budget = max(0.0, max_ma - idle)
    lit = max(1e-9, draw - idle)
    factor = min(1.0, budget / lit)

    return ([(int(r * factor), int(g * factor), int(b * factor))
             for r, g, b in pixels], factor)


class Strip:
    """The SPI port, or a stand-in for it when there isn't one.

    open() never raises. A missing spidev, a header that was never configured
    for SPI1, a permissions problem - all of them leave a Strip that accepts
    frames and drops them, so the proxy keeps serving the OLED and the
    dashboard instead of dying over a light. `error` says why, and the
    dashboard prints it.
    """

    def __init__(self, count, bus=SPI_BUS, device=SPI_DEVICE, hz=SPI_HZ,
                 max_ma=DEFAULT_MAX_MA):
        self.count = count
        self.bus = bus
        self.device = device
        self.hz = hz
        self.max_ma = max_ma

        self._spi = None
        self.error = "not opened"
        self.last_factor = 1.0
        # What was last put on the wire, after the power cap. Kept so callers
        # can publish the frame the strip really got rather than the one they
        # asked for - those differ exactly when it matters most.
        self.last_frame = [(0, 0, 0)] * count

    @property
    def ready(self):
        return self._spi is not None

    def open(self):
        try:
            import spidev
        except ImportError:
            self.error = "spidev saknas (pip3 install spidev)"
            return False

        try:
            spi = spidev.SpiDev()
            spi.open(self.bus, self.device)
            spi.max_speed_hz = self.hz
            spi.mode = 0
        except Exception as e:
            self.error = "/dev/spidev%d.%d: %s" % (self.bus, self.device,
                                                   str(e)[:80])
            return False

        # The strip has no chip select; leaving it alone keeps the pin free and
        # stops the controller toggling it in the middle of a frame. Not every
        # driver allows it, and it is a nicety rather than a requirement - a
        # refusal here must not cost us the strip.
        try:
            spi.no_cs = True
        except Exception:
            pass

        self._spi = spi
        self.error = None
        return True

    def show(self, pixels):
        """Write one frame. Returns True if it reached the bus."""
        pixels, self.last_factor = scale_for_power(pixels, self.max_ma)
        self.last_frame = pixels

        if self._spi is None:
            return False

        try:
            data = encode(pixels)
            # writebytes2 is the one that takes a bytes object without copying
            # it into a list of ints first; older spidev builds only have
            # writebytes, which is fine at 100-odd bytes a frame.
            if hasattr(self._spi, "writebytes2"):
                self._spi.writebytes2(data)
            else:
                self._spi.writebytes(list(data))
        except Exception as e:
            self.error = "skrivfel: %s" % str(e)[:80]
            self.close()
            return False
        return True

    def clear(self):
        self.show([(0, 0, 0)] * self.count)

    def close(self):
        if self._spi is not None:
            try:
                self._spi.close()
            except Exception:
                pass
            self._spi = None
