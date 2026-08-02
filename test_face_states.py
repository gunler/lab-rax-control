"""Drive oled_proxy_v3's real state machine on a dev machine - no Jetson.

Same trick as testing the Pi code on Windows: stub only the things that need
hardware (luma's i2c/device/canvas and the logo bitmap), then run the actual
render_frame() against a synthetic clock and a hand-set STATE. What is being
checked is the mapping from proxy state to face mood - that sleep really means
empty VRAM, that a request wakes it, that the yawn fires once and not once per
frame, and that the dashboard never gets yanked off screen mid-generation.

    python test_face_states.py
"""

import sys
import time
import types

from PIL import Image, ImageDraw

_REAL_TIME = time.time

# ---------------- STUB THE HARDWARE ----------------
_PANEL = Image.new("1", (128, 64), 0)


class _FakeDevice(object):
    def __init__(self, *a, **kw):
        pass


class _FakeCanvas(object):
    """Stands in for luma.core.render.canvas - same context-manager contract."""

    def __init__(self, device, *a, **kw):
        self.image = Image.new("1", (128, 64), 0)

    def __enter__(self):
        return ImageDraw.Draw(self.image)

    def __exit__(self, *exc):
        global _PANEL
        _PANEL = self.image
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

    # The logo lives on the Jetson; hand the import a blank one of the right size.
    real_open = Image.open
    Image.open = lambda *a, **kw: Image.new("L", (64, 64), 255)
    return real_open


_real_open = _install_stubs()
import oled_face                                   # noqa: E402
import oled_proxy_v3 as P                          # noqa: E402
Image.open = _real_open


# ---------------- HARNESS ----------------
FPS = 15
DT = 1.0 / FPS


class Clock(object):
    """The synthetic clock, wired into time.time() for the whole run.

    RequestStats.live_tps calls time.time() directly, so without this the token
    timestamps the harness plants would sit ~1.7e9 seconds outside its trailing
    window and every rate would read as zero. Patching means the real live_tps
    is what the TPS moods are tested against.
    """

    def __init__(self, t=10000.0):
        self.t = t
        time.time = lambda: self.t

    @staticmethod
    def restore():
        time.time = _REAL_TIME

    def run(self, seconds):
        """Render frames for `seconds`; return (screens, moods) seen."""
        screens, moods = [], []
        n = int(seconds * FPS)
        for _ in range(n):
            screens.append(P.render_frame(self.t))
            moods.append(P.face.mood)
            self.t += DT
        return screens, moods


def set_models(loaded, expires_in_s=300.0):
    P.STATE["models"] = ([{"name": "gpt-oss:20b", "expires_in_s": expires_in_s}]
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


def name(m):
    return oled_face.MOOD_NAMES[m]


FAILURES = []


def check(label, ok, detail=""):
    print("  %-4s %s%s" % ("ok" if ok else "FAIL", label,
                           "" if ok else "   <- " + detail))
    if not ok:
        FAILURES.append(label)


def main():
    P.STATE["ip"] = "192.168.10.38"
    clock = Clock()

    print("\n1. cold start, nothing in VRAM")
    set_models(False)
    screens, moods = clock.run(3.0)
    check("face is the screen", set(screens) == {"face"}, str(set(screens)))
    check("mood is sleep", moods[-1] == oled_face.MOOD_SLEEP, name(moods[-1]))

    print("\n2. a request arrives while asleep")
    open_request(clock)
    screens, moods = clock.run(0.4)
    check("wakes rather than cutting to the dashboard",
          screens[0] == "face" and moods[0] == oled_face.MOOD_WAKING,
          "%s/%s" % (screens[0], name(moods[0])))
    check("face stays on screen for the whole wake",
          set(screens) == {"face"}, str(set(screens)))

    print("\n3. the whole cold load - /api/ps stays empty throughout")
    # The regression that mattered: treating empty VRAM as sleep while a request
    # was open re-armed the wake every time it finished, flicking the screen
    # between eyes and dashboard about once a second.
    screens, moods = clock.run(P.cfg("wake_hold_s") - 1.0)
    check("eyes stay up for the whole hold, no flicker",
          set(screens) == {"face"},
          "%d dashboard frames" % screens.count("stats"))
    check("awake during the load, not asleep",
          oled_face.MOOD_SLEEP not in moods,
          "fell asleep mid-load")
    flips = sum(1 for a, b in zip(screens, screens[1:]) if a != b)
    check("screen never switches during the hold", flips == 0, "%d switches" % flips)

    print("\n4. hold expires, model is now resident")
    set_models(True)
    clock.run(2.0)                                   # let the hold run out
    screens, _ = clock.run(3.0)
    check("dashboard takes over and stays", set(screens) == {"stats"}, str(set(screens)))

    print("\n5. tokens start before the hold expires")
    set_models(False)
    P.STATE["current"] = None
    P.LAST_ACTIVITY_AT = clock.t - 3600.0
    clock.run(2.0)                                   # settle back to sleep
    open_request(clock)
    clock.run(1.0)                                   # waking + hold
    set_models(True)
    open_request(clock, tokens=30)
    screens, _ = clock.run(2.0)
    check("tokens cut the hold short - numbers win",
          screens[-1] == "stats", screens[-1])

    print("\n6. generation ends, grace period")
    open_request(clock, tokens=400, done=True)
    screens, _ = clock.run(P.cfg("grace_s") - 1.0)
    check("dashboard lingers through the grace period",
          set(screens) == {"stats"}, str(set(screens)))
    screens, moods = clock.run(3.0)
    check("face returns after the grace period",
          screens[-1] == "face", screens[-1])
    check("awake, not asleep - a model is still resident",
          moods[-1] == oled_face.MOOD_NEUTRAL, name(moods[-1]))

    print("\n7. quiet for a while, model still resident")
    clock.t += P.cfg("bored_after_s")
    screens, moods = clock.run(2.0)
    check("bored, never asleep", moods[-1] == oled_face.MOOD_BORED, name(moods[-1]))

    print("\n8. model approaching unload")
    window = 30.0
    set_models(True, expires_in_s=P.cfg("yawn_below_s") - 5.0)
    starts = 0
    prev = False
    screens = []
    for _ in range(int(window * FPS)):
        screens.append(P.render_frame(clock.t))
        cur = P.face._yawn_start is not None
        if cur and not prev:
            starts += 1
        prev = cur
        clock.t += DT
    check("still on the face screen", set(screens) == {"face"}, str(set(screens)))
    expected = int(window / P.cfg("yawn_every_s"))
    check("yawns on the configured interval, not every frame",
          abs(starts - expected) <= 1,
          "%d yawns in %gs, expected about %d" % (starts, window, expected))

    print("\n9. model unloads")
    set_models(False)
    screens, moods = clock.run(3.0)
    check("falls asleep", moods[-1] == oled_face.MOOD_SLEEP, name(moods[-1]))

    print("\n10. token rate drives the expression")
    set_models(True)
    P.SYSTEM_STATE["temps_c"] = {"gpu": 45.0}
    for tps, want in ((P.cfg("tps_high") + 10, oled_face.MOOD_EXCITED),
                      (P.cfg("tps_low") - 1, oled_face.MOOD_STRAINING),
                      ((P.cfg("tps_high") + P.cfg("tps_low")) / 2,
                       oled_face.MOOD_NEUTRAL)):
        r = open_request(clock, tokens=100)
        # live_tps counts timestamps in the trailing 2s window.
        r.recent.clear()
        r.recent.extend([clock.t] * int(tps * 2))
        _, moods = clock.run(1.0)
        check("%.0f tok/s -> %s" % (tps, name(want)), moods[-1] == want,
              name(moods[-1]))

    print("\n11. hot GPU")
    P.SYSTEM_STATE["temps_c"] = {"gpu": P.cfg("gpu_hot_c") + 5}
    P.STATE["current"] = None
    clock.t += P.cfg("grace_s") + 1.0
    screens, moods = clock.run(2.0)
    check("squints and sweats", moods[-1] == oled_face.MOOD_HOT, name(moods[-1]))

    print("\n12. hot GPU while generating")
    r = open_request(clock, tokens=100)
    r.recent.extend([clock.t] * 100)
    screens, moods = clock.run(2.0)
    check("dashboard still wins the screen",
          set(screens) == {"stats"}, str(set(screens)))
    check("heat outranks a high token rate",
          moods[-1] == oled_face.MOOD_HOT, name(moods[-1]))

    print("\n13. display modes")
    # Back to a quiet, resident model - hybrid's own answer here is the face,
    # so "off" changing the screen is the mode doing it and not the state.
    P.SYSTEM_STATE["temps_c"] = {"gpu": 45.0}
    P.STATE["current"] = None
    set_models(True)
    clock.t += P.cfg("grace_s") + 1.0
    screens, _ = clock.run(2.0)
    check("hybrid shows the face while idle", set(screens) == {"face"}, str(set(screens)))

    P.apply_face_config({"mode": "off"})
    screens, _ = clock.run(2.0)
    check("alltid av: the dashboard stays up when nothing is happening",
          set(screens) == {"stats"}, str(set(screens)))
    check("the mood machine keeps running behind it",
          P.face.mood in (oled_face.MOOD_NEUTRAL, oled_face.MOOD_BORED),
          name(P.face.mood))

    P.apply_face_config({"mode": "on"})
    r = open_request(clock, tokens=100)
    r.recent.extend([clock.t] * 100)
    screens, _ = clock.run(2.0)
    check("alltid på: the face stays up even mid-generation",
          set(screens) == {"face"}, str(set(screens)))

    P.apply_face_config({"mode": "hybrid"})
    screens, _ = clock.run(2.0)
    check("back to hybrid: the numbers win again while generating",
          set(screens) == {"stats"}, str(set(screens)))

    print("\n14. config validation")
    clean, rejected = P.sanitise_face_config(
        {"tps_high": "40", "gpu_hot_c": 999, "nonsense": 1, "yawn_every_s": "abc"})
    check("good values are coerced to float",
          clean == {"tps_high": 40.0}, str(clean))
    check("out-of-range, unknown and non-numeric are all rejected",
          set(rejected) == {"gpu_hot_c", "nonsense", "yawn_every_s"}, str(rejected))

    clean, rejected = P.sanitise_face_config({"mode": "on"})
    check("mode is taken as a string, not coerced", clean == {"mode": "on"}, str(clean))
    clean, rejected = P.sanitise_face_config({"mode": "blinkenlights"})
    check("an unknown mode is refused", set(rejected) == {"mode"} and not clean,
          "%s %s" % (clean, rejected))

    before = dict(P.FACE_CONFIG)
    P.apply_face_config({"bored_after_s": 5.0})
    check("apply merges rather than replaces",
          P.FACE_CONFIG["bored_after_s"] == 5.0
          and P.FACE_CONFIG["tps_high"] == before["tps_high"],
          str(P.FACE_CONFIG))
    P.apply_face_config(before)

    Clock.restore()
    print("\n%s" % ("all checks passed" if not FAILURES
                    else "%d FAILED: %s" % (len(FAILURES), ", ".join(FAILURES))))
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
