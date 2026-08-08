"""Drive oled_proxy_v4's LED state machine on a dev machine - no Jetson, no SPI.

Same trick as test_face_states.py: stub only what needs hardware, then run the
real render_led_frame() against a synthetic clock and a hand-set STATE. What is
checked is the mapping from proxy state to scene - that an empty VRAM is sleep,
that a request wakes the ring rather than cutting straight to the comet, that
heat outranks a high token rate the way it does on the face - plus the two
things that only exist down here: the SPI encoding and the power cap.

The strip is never opened, so Strip.show() takes every frame and drops it. That
is the same path the Jetson takes when SPI has not been configured, which makes
this a test of the degraded mode as well.

    python test_led_states.py
"""

import sys
import time
import types

from PIL import Image, ImageDraw

_REAL_TIME = time.time


# ---------------- STUB THE HARDWARE ----------------
class _FakeDevice(object):
    def __init__(self, *a, **kw):
        pass


class _FakeCanvas(object):
    def __init__(self, device, *a, **kw):
        self.image = Image.new("1", (128, 64), 0)

    def __enter__(self):
        return ImageDraw.Draw(self.image)

    def __exit__(self, *exc):
        return False


def _install_stubs():
    for name in ("luma", "luma.core", "luma.core.interface", "luma.oled"):
        sys.modules.setdefault(name, types.ModuleType(name))

    serial = types.ModuleType("luma.core.interface.serial")
    serial.i2c = _FakeDevice
    sys.modules["luma.core.interface.serial"] = serial

    dev = types.ModuleType("luma.oled.device")
    dev.sh1106 = _FakeDevice
    sys.modules["luma.oled.device"] = dev

    render = types.ModuleType("luma.core.render")
    render.canvas = _FakeCanvas
    sys.modules["luma.core.render"] = render

    for name in ("requests", "psutil"):
        if name not in sys.modules:
            try:
                __import__(name)
            except ImportError:
                sys.modules[name] = types.ModuleType(name)

    real_open = Image.open
    Image.open = lambda *a, **kw: Image.new("L", (64, 64), 255)
    return real_open


_real_open = _install_stubs()
import led_ring                                     # noqa: E402
import ws2812_spi                                   # noqa: E402
import oled_proxy_v4 as P                           # noqa: E402
Image.open = _real_open


# ---------------- HARNESS ----------------
FPS = 30
DT = 1.0 / FPS


class Clock(object):
    def __init__(self, t=10000.0):
        self.t = t
        time.time = lambda: self.t

    @staticmethod
    def restore():
        time.time = _REAL_TIME

    def run(self, seconds):
        """Render frames for `seconds`; return the scenes seen."""
        scenes = []
        for _ in range(int(seconds * FPS)):
            scenes.append(P.render_led_frame(self.t))
            self.t += DT
        return scenes


def set_models(loaded):
    P.STATE["models"] = ([{"name": "gpt-oss:20b", "expires_in_s": 300.0}]
                         if loaded else [])
    P.STATE["model_name"] = "gpt-oss:20b" if loaded else "None"


def open_request(clock, tokens=0, done=False):
    r = P.RequestStats(id=1, model="gpt-oss:20b", started=clock.t)
    r.output_tokens = tokens
    r.done = done
    if tokens:
        r.recent.extend([clock.t] * tokens)
    P.STATE["current"] = r
    P.LAST_ACTIVITY_AT = clock.t
    return r


def brightest(pixels):
    return max(sum(p) for p in pixels)


FAILURES = []


def check(label, ok, detail=""):
    print("  %-4s %s%s" % ("ok" if ok else "FAIL", label,
                           "" if ok else "   <- " + detail))
    if not ok:
        FAILURES.append(label)


# ---------------- THE STATE MACHINE ----------------
def test_scenes(clock):
    print("\n1. cold start, nothing in VRAM")
    set_models(False)
    scenes = clock.run(2.0)
    check("sleeps", scenes[-1] == led_ring.SCENE_SLEEP, scenes[-1])
    check("dim while asleep",
          brightest(P.strip.last_frame) < 3 * 255 * 0.25,
          str(P.strip.last_frame[0]))

    print("\n2. a request arrives while asleep")
    open_request(clock)
    scenes = clock.run(0.3)
    check("sweeps rather than cutting to the loading comet",
          scenes[0] == led_ring.SCENE_WAKING, scenes[0])
    scenes = clock.run(led_ring.WAKE_S)
    check("the whole sweep plays out",
          scenes[0] == led_ring.SCENE_WAKING, scenes[0])

    print("\n3. the model is loading - still nothing in /api/ps")
    scenes = clock.run(2.0)
    check("loading, not asleep", scenes[-1] == led_ring.SCENE_LOADING, scenes[-1])
    check("never fell asleep mid-load",
          led_ring.SCENE_SLEEP not in scenes, "slept during the load")

    print("\n4. tokens start flowing")
    set_models(True)
    r = open_request(clock, tokens=100)
    r.recent.clear()
    r.recent.extend([clock.t] * int(P.led_cfg("tps_high") * 2 + 10))
    scenes = clock.run(1.0)
    check("generating", scenes[-1] == led_ring.SCENE_GENERATING, scenes[-1])
    fast = P.ring._spin_s()

    r.recent.clear()
    r.recent.extend([clock.t] * int(P.led_cfg("tps_low") * 2))
    clock.run(1.0)
    slow = P.ring._spin_s()
    check("a high token rate spins the comet faster than a low one",
          fast < slow, "%.2fs vs %.2fs per revolution" % (fast, slow))

    print("\n5. generation ends, grace period, then quiet")
    open_request(clock, tokens=400, done=True)
    clock.t += P.cfg("grace_s") + 1.0
    scenes = clock.run(2.0)
    check("neutral with a model still resident",
          scenes[-1] == led_ring.SCENE_NEUTRAL, scenes[-1])

    clock.t += P.led_cfg("bored_after_s")
    scenes = clock.run(2.0)
    check("bored after the silence, never asleep",
          scenes[-1] == led_ring.SCENE_BORED, scenes[-1])

    print("\n6. hot GPU")
    P.SYSTEM_STATE["temps_c"] = {"gpu": P.led_cfg("gpu_hot_c") + 5}
    scenes = clock.run(2.0)
    check("red pulse", scenes[-1] == led_ring.SCENE_HOT, scenes[-1])

    r = open_request(clock, tokens=100)
    r.recent.extend([clock.t] * 200)
    scenes = clock.run(2.0)
    check("heat outranks a high token rate, same as the face",
          scenes[-1] == led_ring.SCENE_HOT, scenes[-1])

    print("\n7. the model unloads")
    P.SYSTEM_STATE["temps_c"] = {"gpu": 45.0}
    P.STATE["current"] = None
    set_models(False)
    clock.t += P.cfg("grace_s") + 1.0
    scenes = clock.run(2.0)
    check("back to sleep", scenes[-1] == led_ring.SCENE_SLEEP, scenes[-1])


def test_modes(clock):
    print("\n8. the fixed modes")
    set_models(True)
    P.STATE["current"] = None
    clock.t += P.cfg("grace_s") + 1.0

    P.apply_led_config({"mode": "off"})
    clock.run(1.0)
    check("av: every LED is actually black",
          all(p == (0, 0, 0) for p in P.strip.last_frame),
          str(P.strip.last_frame[0]))

    P.apply_led_config({"mode": "static", "static_hue": 0.0,
                        "static_sat": 100.0, "brightness": 100.0})
    clock.run(1.0)
    frame = P.strip.last_frame
    check("lampa: one colour, all ten the same", len(set(frame)) == 1, str(set(frame)))
    check("lampa: hue 0 is red", frame[0][0] > frame[0][1] and frame[0][0] > frame[0][2],
          str(frame[0]))

    P.apply_led_config({"mode": "thermal", "thermal_min_c": 30.0,
                        "thermal_max_c": 80.0})
    P.SYSTEM_STATE["temps_c"] = {"gpu": 55.0}      # dead centre of the scale
    clock.run(1.0)
    lit = sum(1 for p in P.strip.last_frame if sum(p) > 40)
    check("termometer: half the scale lights about half the ring",
          4 <= lit <= 6, "%d of 10 lit" % lit)

    P.SYSTEM_STATE["temps_c"] = {"gpu": 79.0}
    clock.run(1.0)
    hot_lit = sum(1 for p in P.strip.last_frame if sum(p) > 40)
    check("termometer: a hotter gpu lights more of it", hot_lit > lit,
          "%d then %d" % (lit, hot_lit))

    P.apply_led_config({"mode": "auto", "brightness": 45.0})
    P.SYSTEM_STATE["temps_c"] = {"gpu": 45.0}
    scenes = clock.run(2.0)
    check("back to auto: the state decides again",
          scenes[-1] in (led_ring.SCENE_NEUTRAL, led_ring.SCENE_BORED), scenes[-1])


def test_geometry():
    print("\n9. ring geometry")
    ring = led_ring.Ring(10)

    ring.configure(dict(led_ring.DEFAULT_PARAMS, origin_deg=0.0, reverse=0.0))
    angles = [ring.pixel_angle(i) for i in range(10)]
    check("ten LEDs, evenly spaced", angles == [i * 36.0 for i in range(10)],
          str(angles))

    ring.configure(dict(led_ring.DEFAULT_PARAMS, origin_deg=90.0, reverse=0.0))
    check("origin_deg turns the whole picture",
          ring.pixel_angle(0) == 90.0, str(ring.pixel_angle(0)))

    ring.configure(dict(led_ring.DEFAULT_PARAMS, origin_deg=0.0, reverse=1.0))
    check("reverse runs the other way round",
          ring.pixel_angle(1) == 324.0, str(ring.pixel_angle(1)))

    check("the comet tail is behind the head, not around it",
          led_ring.comet(0.0, 0.0, 90.0) == 1.0
          and led_ring.comet(350.0, 0.0, 90.0) > 0.0
          and led_ring.comet(10.0, 0.0, 90.0) == 0.0,
          "%.2f %.2f %.2f" % (led_ring.comet(0.0, 0.0, 90.0),
                              led_ring.comet(350.0, 0.0, 90.0),
                              led_ring.comet(10.0, 0.0, 90.0)))


# ---------------- THE WIRE ----------------
def test_encoding():
    print("\n10. WS2812B encoding")
    data = ws2812_spi.encode([(255, 0, 0)])
    body = data[ws2812_spi.PREFIX_BYTES:-ws2812_spi.RESET_BYTES]
    n = ws2812_spi.BITS_PER_BIT

    check("%d bytes per LED" % (3 * n), len(body) == 3 * n, "%d bytes" % len(body))
    # Green first: a full red pixel must send eight zero bits, then eight ones.
    check("green goes out before red", body[:n] == b"\x88" * n, repr(body[:n]))
    check("a full channel is all one-bits", body[n:2 * n] == b"\xcc" * n,
          repr(body[n:2 * n]))
    check("the frame ends with a latch",
          data[-ws2812_spi.RESET_BYTES:] == bytes(ws2812_spi.RESET_BYTES),
          "no reset tail")

    # The pulse widths are the whole reason this encoding was chosen over the
    # usual three-bit one, so they are asserted rather than left to a comment.
    bit_s = ws2812_spi.BITS_PER_BIT / ws2812_spi.SPI_HZ
    t0h = bin(ws2812_spi.SPI_ZERO).count("1") / ws2812_spi.SPI_HZ
    t1h = bin(ws2812_spi.SPI_ONE).count("1") / ws2812_spi.SPI_HZ
    check("bit period is 1.25 us", abs(bit_s - 1.25e-6) < 1e-9,
          "%.3f us" % (bit_s * 1e6))
    check("T0H inside 0.20-0.50 us", 0.20e-6 <= t0h <= 0.50e-6,
          "%.3f us" % (t0h * 1e6))
    check("T1H inside 0.55-0.85 us, not on the edge", 0.55e-6 <= t1h <= 0.80e-6,
          "%.3f us" % (t1h * 1e6))

    print("\n11. power cap")
    white = [(255, 255, 255)] * 10
    draw = ws2812_spi.frame_milliamps(white)
    check("ten LEDs at full white is about 610 mA", 590 < draw < 630,
          "%.0f mA" % draw)

    capped, factor = ws2812_spi.scale_for_power(white, 300.0)
    check("a frame over the cap is dimmed", factor < 1.0, str(factor))
    check("and then fits", ws2812_spi.frame_milliamps(capped) <= 301.0,
          "%.0f mA" % ws2812_spi.frame_milliamps(capped))
    check("uniformly - the picture is unchanged", len(set(capped)) == 1,
          str(set(capped)))

    dim = [(20, 0, 0)] * 10
    same, factor = ws2812_spi.scale_for_power(dim, 500.0)
    check("a frame under the cap is left alone", factor == 1.0 and same == dim,
          str(factor))


# ---------------- CONFIG ----------------
def test_config():
    print("\n12. config validation")
    clean, rejected = P.sanitise_led_config(
        {"brightness": "60", "spin_s": 9999, "nonsense": 1, "comet_len": "abc"})
    check("good values are coerced to float", clean == {"brightness": 60.0},
          str(clean))
    check("out-of-range, unknown and non-numeric are all rejected",
          set(rejected) == {"spin_s", "nonsense", "comet_len"}, str(rejected))

    clean, rejected = P.sanitise_led_config({"mode": "thermal"})
    check("mode is taken as a string, not coerced", clean == {"mode": "thermal"},
          str(clean))
    clean, rejected = P.sanitise_led_config({"mode": "disco"})
    check("an unknown mode is refused", set(rejected) == {"mode"} and not clean,
          "%s %s" % (clean, rejected))

    # The shared sanitiser is used by the face as well, so the face's own
    # validation is checked here too - it is the same code path now.
    clean, rejected = P.sanitise_face_config({"tps_high": "40", "gpu_hot_c": 999})
    check("the face still validates the same way",
          clean == {"tps_high": 40.0} and set(rejected) == {"gpu_hot_c"},
          "%s %s" % (clean, rejected))

    before = dict(P.LED_CONFIG)
    P.apply_led_config({"brightness": 33.0})
    check("apply merges rather than replaces",
          P.LED_CONFIG["brightness"] == 33.0
          and P.LED_CONFIG["spin_s"] == before["spin_s"], str(P.LED_CONFIG))
    check("and reaches the ring", P.ring.params["brightness"] == 33.0,
          str(P.ring.params["brightness"]))

    P.apply_led_config({"max_ma": 250.0})
    check("the power cap reaches the driver", P.strip.max_ma == 250.0,
          str(P.strip.max_ma))
    P.apply_led_config(before)

    print("\n13. degraded mode")
    check("no SPI: the driver reports why", not P.strip.ready and P.strip.error,
          str(P.strip.error))
    check("and frames are still rendered",
          P.led_status()["driver"] == "none"
          and len(P.led_status()["pixels"]) == P.LED_COUNT,
          str(P.led_status()["driver"]))


def main():
    P.STATE["ip"] = "192.168.10.38"
    P.load_led_config()          # pushes the defaults into the Ring
    P.SYSTEM_STATE["temps_c"] = {"gpu": 45.0}
    clock = Clock()

    test_scenes(clock)
    test_modes(clock)
    test_geometry()
    test_encoding()
    test_config()

    Clock.restore()
    print("\n%s" % ("all checks passed" if not FAILURES
                    else "%d FAILED: %s" % (len(FAILURES), ", ".join(FAILURES))))
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
