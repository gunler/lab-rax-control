"""Animated lighting for the 10-LED WS2812B ring in the LABRAX Mini ceiling.

The strip is glued in a circle in the roof of the rack, pointing down at the
Jetson and the Pi, so every animation here is written in *angles* rather than
pixel indices: a scene decides what colour belongs at a given point on the
circle, and pixel_angle() decides which LED that is. Rotating the whole effect
is then one number, which is exactly what a physical ring that was glued down
in whatever orientation the tape allowed needs.

Deliberately hardware-free, the same way oled_face.py is: nothing is imported
but math, so the identical scene code renders to a GIF on a dev machine
(preview_led.py) and to the strip on the Jetson. Callers pass in the state,
call update(), and read pixels().

Colour is handled in floats end to end and only quantised in pixels(), because
ten LEDs at low brightness is precisely where rounding early turns a smooth
fade into four visible steps.
"""

import math

# ---------------- SCENES ----------------
# One per face mood plus the two the face has no equivalent of - the strip is a
# lamp as well as a status light, which an OLED is not.
SCENE_SLEEP = "sleep"             # VRAM empty
SCENE_WAKING = "waking"           # a request just arrived
SCENE_NEUTRAL = "neutral"         # model resident, nothing happening
SCENE_BORED = "bored"             # resident but quiet for a long time
SCENE_LOADING = "loading"         # request open, no tokens yet
SCENE_GENERATING = "generating"   # tokens flowing - speed and hue follow tok/s
SCENE_HOT = "hot"                 # GPU over threshold, outranks everything
SCENE_THERMAL = "thermal"         # the ring as a temperature gauge
SCENE_STATIC = "static"           # a plain lamp in one colour
SCENE_OFF = "off"

SCENES = (SCENE_SLEEP, SCENE_WAKING, SCENE_NEUTRAL, SCENE_BORED, SCENE_LOADING,
          SCENE_GENERATING, SCENE_HOT, SCENE_THERMAL, SCENE_STATIC, SCENE_OFF)

# ---------------- GEOMETRY ----------------
LED_COUNT = 10

# How long a scene takes to cross-fade into the next one. Long enough that
# neutral -> generating reads as the light swelling rather than a cut, short
# enough that the strip still feels like it is reacting to something.
FADE_S = 0.45

# The waking flash: one bright revolution, then whatever the state says next.
WAKE_S = 0.9

# WS2812Bs are dimmest-in-the-middle liars - a linear ramp spends most of its
# range in a narrow band of apparent brightness. 2.2 is the usual correction and
# is what makes the sleep breathing look like breathing instead of a step.
GAMMA = 2.2

# Hue endpoints for the token-rate and temperature ramps, in degrees.
HUE_RED = 0.0
HUE_AMBER = 32.0
HUE_GREEN = 120.0
HUE_CYAN = 175.0
HUE_BLUE = 220.0


def clamp(v, lo, hi):
    return lo if v < lo else (hi if v > hi else v)


def lerp(a, b, t):
    return a + (b - a) * t


def hsv_to_rgb(h, s, v):
    """h in degrees, s and v in 0..1 -> (r, g, b) floats in 0..1."""
    h = h % 360.0
    s = clamp(s, 0.0, 1.0)
    v = clamp(v, 0.0, 1.0)

    c = v * s
    x = c * (1.0 - abs((h / 60.0) % 2.0 - 1.0))
    m = v - c

    if h < 60:
        r, g, b = c, x, 0.0
    elif h < 120:
        r, g, b = x, c, 0.0
    elif h < 180:
        r, g, b = 0.0, c, x
    elif h < 240:
        r, g, b = 0.0, x, c
    elif h < 300:
        r, g, b = x, 0.0, c
    else:
        r, g, b = c, 0.0, x

    return (r + m, g + m, b + m)


def to_display(pixels):
    """Undo the gamma, for drawing a frame on a screen instead of a strip.

    pixels() emits *linear* light levels, because that is what a WS2812B's
    driver wants. A monitor does not: it expects values that have already been
    gamma-encoded, and it applies its own curve on the way to the glass. So
    painting the strip's bytes straight into a PNG or an SVG corrects twice and
    renders a lit ring as almost black. This is the inverse, and it is what
    preview_led.py and the dashboard's ring both draw with.
    """
    inv = 1.0 / GAMMA
    return [tuple(int(round(255.0 * (c / 255.0) ** inv)) for c in p)
            for p in pixels]


def angular_distance(a, b):
    """Shortest way round the circle from a to b, in degrees (0..180)."""
    d = abs((a - b) % 360.0)
    return d if d <= 180.0 else 360.0 - d


def comet(angle, head, length_deg, falloff=1.6):
    """Brightness 0..1 for a comet whose head is at `head` degrees.

    The tail trails *behind* the head in the direction of travel, so this is
    one-sided: a symmetric falloff would look like a blob orbiting rather than
    something moving. falloff above 1 keeps the tail's last third faint, which
    is what stops a 10-LED ring reading as "all of them are on, some dimmer".
    """
    if length_deg <= 0:
        return 1.0 if angular_distance(angle, head) < 18.0 else 0.0

    behind = (head - angle) % 360.0
    if behind > length_deg:
        return 0.0
    return (1.0 - behind / length_deg) ** falloff


def gauge_fraction(value, lo, hi):
    """Where `value` sits on a lo..hi scale, as 0..1. Safe when lo >= hi."""
    if value is None:
        return None
    if hi <= lo:
        return 1.0 if value >= hi else 0.0
    return clamp((value - lo) / (hi - lo), 0.0, 1.0)


# Defaults for everything a scene reads. The proxy overwrites these from its
# own LED_CONFIG; the values here are what preview_led.py and the tests run on,
# and they are kept in sync with LED_DEFAULTS in oled_proxy_v4.py.
DEFAULT_PARAMS = {
    "brightness": 45.0,
    "sleep_brightness": 12.0,
    "spin_s": 2.5,
    "comet_len": 4.0,
    "origin_deg": 0.0,
    "reverse": 0.0,
    "tps_high": 25.0,
    "tps_low": 5.0,
    "static_hue": 140.0,
    "static_sat": 55.0,
    "thermal_min_c": 35.0,
    "thermal_max_c": 80.0,
}


class Ring:
    """Holds the animation state; call update() then pixels() once per frame.

    Mirrors Face: the caller decides the scene from whatever it already knows,
    and everything about *how* that scene looks lives here.
    """

    def __init__(self, count=LED_COUNT):
        self.count = count
        self.params = dict(DEFAULT_PARAMS)

        self._scene = SCENE_SLEEP
        self._prev_scene = SCENE_SLEEP
        self._fade_start = None       # None once the cross-fade has finished

        self._t = 0.0                 # animation clock, seconds since start
        self._last_now = None
        self._phase = 0.0             # revolutions travelled, 0..1, wraps

        self._wake_start = None

        # Live inputs, set by the caller before update().
        self.tps = 0.0
        self.temp_c = None

    # ---------------- state ----------------
    @property
    def scene(self):
        return self._scene

    @property
    def busy(self):
        """True while the wake flash still has frames to play.

        Same contract as Face.busy, and the proxy uses it the same way: do not
        cut a scripted animation short just because the state moved on.
        """
        return self._wake_start is not None

    def configure(self, params):
        """Replace the parameters wholesale.

        Wholesale, never key by key, for the reason FACE_CONFIG is replaced
        that way: the render loop reads this without a lock, and a dict being
        edited underneath it would be seen half-applied - which on a light
        means one frame at somebody else's brightness.
        """
        merged = dict(DEFAULT_PARAMS)
        merged.update(params or {})
        self.params = merged

    def set_scene(self, scene):
        if scene == self._scene:
            return
        self._prev_scene = self._scene
        self._scene = scene
        self._fade_start = self._t

    def trigger_wake(self):
        self._wake_start = self._t
        self.set_scene(SCENE_WAKING)

    # ---------------- animation ----------------
    def update(self, now):
        if self._last_now is None:
            dt = 0.0
        else:
            # Same cap as the face: a stalled loop must not teleport the comet
            # a lap and a half round the ring.
            dt = min(max(now - self._last_now, 0.0), 0.25)
        self._last_now = now
        self._t += dt

        # The phase is integrated rather than derived from the clock, so a
        # change of speed continues from where the comet is instead of jumping
        # to wherever the new rate says it should have been by now.
        self._phase = (self._phase + dt / max(0.05, self._spin_s())) % 1.0

        if self._wake_start is not None and self._t - self._wake_start >= WAKE_S:
            self._wake_start = None

        if self._fade_start is not None and self._t - self._fade_start >= FADE_S:
            self._fade_start = None

    def _spin_s(self):
        """Seconds per revolution for the scene on screen right now."""
        base = self.params["spin_s"]

        if self._scene == SCENE_GENERATING:
            # Faster the harder it is working. Anchored at the two thresholds
            # the face already uses, so both surfaces change character at the
            # same token rate.
            return lerp(base * 1.8, base * 0.35, self._tps_fraction())
        if self._scene == SCENE_LOADING:
            return base * 0.6
        if self._scene == SCENE_BORED:
            return base * 6.0
        if self._scene == SCENE_WAKING:
            return WAKE_S
        return base * 2.5

    def _tps_fraction(self):
        """0 at tps_low or below, 1 at tps_high or above."""
        lo = self.params["tps_low"]
        hi = self.params["tps_high"]
        return gauge_fraction(self.tps, lo, hi) or 0.0

    # ---------------- geometry ----------------
    def pixel_angle(self, i):
        """Where LED i sits on the ceiling circle, in degrees.

        origin_deg rotates the whole picture - the strip was glued down where
        it fitted, and pixel 0 is wherever the wire happened to arrive. reverse
        covers the other half of that: which way round the ring the data runs.
        """
        step = 360.0 / self.count
        a = i * step + self.params["origin_deg"]
        if self.params["reverse"]:
            a = self.params["origin_deg"] * 2.0 - a
        return a % 360.0

    # ---------------- rendering ----------------
    def pixels(self):
        """The frame as a list of (r, g, b) ints, 0..255, gamma corrected."""
        angles = [self.pixel_angle(i) for i in range(self.count)]
        frame = self._render(self._scene, angles)

        # Cross-fade rather than cut. Ten LEDs in a small enclosure are bright
        # enough that a hard scene change reads as a flash in the corner of
        # your eye, which is a bad way to say "the model finished loading".
        if self._fade_start is not None:
            p = clamp((self._t - self._fade_start) / FADE_S, 0.0, 1.0)
            prev = self._render(self._prev_scene, angles)
            frame = [tuple(lerp(prev[i][c], frame[i][c], p) for c in range(3))
                     for i in range(self.count)]

        out = []
        for r, g, b in frame:
            out.append((
                int(round(255.0 * clamp(r, 0.0, 1.0) ** GAMMA)),
                int(round(255.0 * clamp(g, 0.0, 1.0) ** GAMMA)),
                int(round(255.0 * clamp(b, 0.0, 1.0) ** GAMMA)),
            ))
        return out

    def _brightness(self, scene):
        """Master level for a scene, 0..1."""
        if scene in (SCENE_SLEEP, SCENE_BORED):
            return clamp(self.params["sleep_brightness"] / 100.0, 0.0, 1.0)
        return clamp(self.params["brightness"] / 100.0, 0.0, 1.0)

    def _render(self, scene, angles):
        """One scene as a list of (r, g, b) floats in 0..1, pre-gamma."""
        if scene == SCENE_OFF:
            return [(0.0, 0.0, 0.0)] * self.count

        level = self._brightness(scene)
        head = (self._phase * 360.0) % 360.0

        if scene == SCENE_SLEEP:
            # The whole ring breathing at about 12 breaths a minute, deep blue
            # and dim: the rack is in a room, and a machine doing nothing has
            # no business lighting it up.
            env = 0.35 + 0.65 * (0.5 + 0.5 * math.sin(self._t * 0.62))
            return [hsv_to_rgb(HUE_BLUE, 0.95, level * env)] * self.count

        if scene == SCENE_WAKING:
            # One bright revolution, tail included, fading out as it lands.
            p = clamp((self._t - (self._wake_start or self._t)) / WAKE_S, 0.0, 1.0)
            out_frame = []
            for a in angles:
                v = comet(a, p * 360.0, 150.0, falloff=1.2)
                out_frame.append(hsv_to_rgb(HUE_CYAN, 0.35, level * v))
            return out_frame

        if scene == SCENE_NEUTRAL:
            # A slow green swell that drifts round the ring - present enough to
            # say "a model is loaded", quiet enough to sit under all evening.
            return [hsv_to_rgb(HUE_GREEN, 0.85,
                               level * (0.45 + 0.35 * math.sin(
                                   math.radians(a) - self._phase * 2.0 * math.pi)))
                    for a in angles]

        if scene == SCENE_BORED:
            # One dim dot wandering the ceiling. The long spin_s multiplier in
            # _spin_s is what makes this read as bored rather than searching.
            return [hsv_to_rgb(HUE_GREEN, 0.7, level * comet(a, head, 60.0))
                    for a in angles]

        if scene == SCENE_LOADING:
            # The universal spinner: amber comet, quick, no colour information
            # to read into - nothing is known yet, the model is still loading.
            length = self._comet_len_deg()
            return [hsv_to_rgb(HUE_AMBER, 0.9, level * comet(a, head, length))
                    for a in angles]

        if scene == SCENE_GENERATING:
            # Hue and speed both ride the token rate: deep orange and slow when
            # it is crawling, cyan-green and quick when it is flying.
            f = self._tps_fraction()
            hue = lerp(HUE_RED + 8.0, HUE_CYAN, f)
            length = self._comet_len_deg()
            base = 0.12 + 0.10 * f      # a floor glow, so the ring never goes dark
            return [hsv_to_rgb(hue, lerp(1.0, 0.75, f),
                               level * clamp(base + comet(a, head, length), 0.0, 1.0))
                    for a in angles]

        if scene == SCENE_HOT:
            # A slow red pulse on the whole ring. Deliberately not a strobe:
            # this can run for minutes while a long generation finishes, and a
            # flashing rack light is unbearable long before it is useful.
            env = 0.45 + 0.55 * (0.5 + 0.5 * math.sin(self._t * 3.4))
            return [hsv_to_rgb(HUE_RED, 1.0, level * env)] * self.count

        if scene == SCENE_THERMAL:
            return self._render_thermal(level)

        if scene == SCENE_STATIC:
            return [hsv_to_rgb(self.params["static_hue"],
                               self.params["static_sat"] / 100.0, level)] * self.count

        return [(0.0, 0.0, 0.0)] * self.count

    def _comet_len_deg(self):
        """Tail length in degrees, from a setting given in LEDs."""
        leds = clamp(self.params["comet_len"], 1.0, float(self.count))
        return leds * (360.0 / self.count)

    def _render_thermal(self, level):
        """The ring as a dial: how far round it goes is the temperature.

        A ring in a ceiling is a gauge you can read from the doorway, which is
        the one thing the OLED cannot do - so this mode spends the geometry on
        the number rather than on an animation.
        """
        f = gauge_fraction(self.temp_c, self.params["thermal_min_c"],
                           self.params["thermal_max_c"])
        if f is None:
            # No reading at all. A dark ring would be indistinguishable from
            # "cold", so say "unknown" instead: one dim white pixel at the top.
            return [hsv_to_rgb(0.0, 0.0, level * 0.25) if i == 0 else (0.0, 0.0, 0.0)
                    for i in range(self.count)]

        hue = lerp(HUE_CYAN, HUE_RED, f ** 1.3)
        lit = f * self.count

        out_frame = []
        for i in range(self.count):
            # The partially-filled LED at the end of the arc is dimmed by the
            # fraction it covers, which buys back most of the resolution ten
            # pixels cost you.
            v = clamp(lit - i, 0.0, 1.0)
            if v <= 0.0:
                out_frame.append(hsv_to_rgb(HUE_BLUE, 1.0, level * 0.05))
            else:
                out_frame.append(hsv_to_rgb(hue, 0.95, level * (0.25 + 0.75 * v)))
        return out_frame
