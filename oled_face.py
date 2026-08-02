"""Animated face for the 128x64 OLED, shown as a screensaver when Ollama is idle.

The eyes are drawn parametrically - a height, a corner radius and a gaze offset -
rather than blitted from bitmap frames, the way playfultechnology/esp32-eyes does
it. Every expression is therefore just a few numbers, transitions between them
interpolate for free, and nothing but this file has to be deployed.

Deliberately hardware-free: only PIL is imported, so the identical drawing code
renders to a GIF on a dev machine (preview_face.py) and to the panel on the
Jetson. Callers pass in a PIL ImageDraw and decide the timing.
"""

import math
import random

# ---------------- MOODS ----------------
MOOD_NEUTRAL = 0
MOOD_BORED = 1
MOOD_HOT = 2
MOOD_SLEEP = 3
MOOD_WAKING = 4
MOOD_EXCITED = 5              # tokens are flying
MOOD_STRAINING = 6            # tokens are crawling

MOOD_NAMES = {
    MOOD_NEUTRAL: "neutral",
    MOOD_BORED: "bored",
    MOOD_HOT: "hot",
    MOOD_SLEEP: "sleep",
    MOOD_WAKING: "waking",
    MOOD_EXCITED: "excited",
    MOOD_STRAINING: "straining",
}

# ---------------- GEOMETRY ----------------
EYE_W = 28
EYE_H = 34
EYE_R = 9
LEFT_CX = 42                  # eyes span x=28..56 and x=72..100
RIGHT_CX = 86
CY = 32
GAZE_X = 10                   # max px the gaze travels
GAZE_Y = 6

# (eye height, corner radius, y offset, top-inner slant, blinks?)
_PRESETS = {
    MOOD_NEUTRAL:   (EYE_H, EYE_R, 0, 0, True),
    MOOD_BORED:     (16, 6, 4, 0, True),        # heavy lids, sits low
    MOOD_HOT:       (EYE_H, EYE_R, 0, 0, False),     # drawn as > < instead
    MOOD_SLEEP:     (3, 1, 6, 0, False),
    MOOD_WAKING:    (42, 14, 0, 0, False),
    MOOD_EXCITED:   (20, 10, 0, 0, False),      # drawn as ^ ^ crescents
    MOOD_STRAINING: (15, 5, 2, 7, True),        # narrowed, inner corners down
}

# ---------------- TIMING ----------------
BLINK_MIN_S = 1.0             # MOchi's 1-6s randomisation reads as alive
BLINK_MAX_S = 6.0
BLINK_CLOSE_S = 0.10
# Without a hold the shut frame falls between two samples and the blink reads as
# a twitch: at 10 FPS a frame lands every 0.1s, so the closed state needs to last
# at least that long to be seen at all.
BLINK_HOLD_S = 0.08
BLINK_OPEN_S = 0.16
SACCADE_MIN_S = 1.5
SACCADE_MAX_S = 5.0
YAWN_S = 1.2
WAKE_S = 0.6

# Weighted toward centre so it does not look frantic.
_GAZE_TARGETS = [
    (0.0, 0.0), (0.0, 0.0), (0.0, 0.0),
    (-1.0, 0.0), (1.0, 0.0),
    (0.0, -0.8), (0.0, 0.6),
    (-0.7, -0.6), (0.7, -0.6),
    (-0.6, 0.6), (0.6, 0.6),
]


# ---------------- DRAWING PRIMITIVES ----------------
def rounded_rect(draw, box, r, fill=1):
    """A rounded rectangle built from a cross and four pieslices.

    ImageDraw.rounded_rectangle only exists from Pillow 8.2, and the Jetson's
    L4T image may predate that, so this does not depend on it.
    """
    x0, y0, x1, y1 = box
    w = x1 - x0
    h = y1 - y0
    if w <= 0 or h <= 0:
        return

    # Clamping matters most mid-blink, where h collapses toward 2px and an
    # unclamped radius would make the pieslice boxes inside out.
    r = max(0, min(int(r), w // 2, h // 2))
    if r == 0:
        draw.rectangle((x0, y0, x1, y1), fill=fill)
        return

    d = r * 2
    draw.rectangle((x0 + r, y0, x1 - r, y1), fill=fill)
    draw.rectangle((x0, y0 + r, x1, y1 - r), fill=fill)
    draw.pieslice((x0, y0, x0 + d, y0 + d), 180, 270, fill=fill)
    draw.pieslice((x1 - d, y0, x1, y0 + d), 270, 360, fill=fill)
    draw.pieslice((x0, y1 - d, x0 + d, y1), 90, 180, fill=fill)
    draw.pieslice((x1 - d, y1 - d, x1, y1), 0, 90, fill=fill)


def chevron_eye(draw, cx, cy, w, h, pointing_right, fill=1):
    """A > or < eye - the squint MOchi uses for shy/overwhelmed."""
    half_w = w // 2
    half_h = h // 2
    tip = cx + half_w if pointing_right else cx - half_w
    back = cx - half_w if pointing_right else cx + half_w
    draw.line((back, cy - half_h, tip, cy), fill=fill, width=2)
    draw.line((tip, cy, back, cy + half_h), fill=fill, width=2)


def crescent_eye(draw, cx, cy, w, h, thickness, fill=1):
    """A ^ shaped eye - an ellipse with a second one bitten out just below it.

    Assumes a cleared background, which is how canvas() hands it over.
    """
    t = max(2, int(round(thickness)))
    x0, x1 = cx - w // 2, cx + w // 2
    draw.ellipse((x0, cy - h // 2, x1, cy + h // 2), fill=fill)
    draw.ellipse((x0, cy - h // 2 + t, x1, cy + h // 2 + t), fill=0)


def slant_cut(draw, box, amount, inner_on_right, fill=0):
    """Take a wedge off the top inner corner - turns a plain eye into a frown."""
    a = int(round(amount))
    if a <= 0:
        return
    x0, y0, x1, _ = box
    if inner_on_right:
        draw.polygon(((x0, y0), (x1, y0), (x1, y0 + a)), fill=fill)
    else:
        draw.polygon(((x0, y0), (x1, y0), (x0, y0 + a)), fill=fill)


def sweat_drop(draw, x, y, fill=1):
    """A teardrop: a round body with a pointed top."""
    draw.polygon((x, y, x - 3, y + 5, x + 3, y + 5), fill=fill)
    draw.ellipse((x - 3, y + 3, x + 3, y + 9), fill=fill)


def zed(draw, x, y, s, fill=1):
    """A hand-drawn 'z' - three lines, cheaper and sharper than a font glyph."""
    draw.line((x, y, x + s, y), fill=fill)
    draw.line((x + s, y, x, y + s), fill=fill)
    draw.line((x, y + s, x + s, y + s), fill=fill)


def _lerp(a, b, t):
    return a + (b - a) * t


class Face:
    """Holds the animation state; call update() then draw() once per frame."""

    def __init__(self, width=128, height=64, seed=None):
        self.width = width
        self.height = height
        self._rng = random.Random(seed)

        self._mood = MOOD_NEUTRAL
        self._t = 0.0                 # animation clock, seconds since start
        self._last_now = None

        # Eased so a mood change opens or narrows the eyes rather than cutting.
        self._h = float(EYE_H)
        self._r = float(EYE_R)
        self._y_off = 0.0
        self._slant = 0.0

        self._blink_at = self._rng.uniform(BLINK_MIN_S, BLINK_MAX_S)
        self._blink_start = None

        self._gaze = [0.0, 0.0]
        self._gaze_target = [0.0, 0.0]
        self._saccade_at = self._rng.uniform(SACCADE_MIN_S, SACCADE_MAX_S)

        self._yawn_start = None
        self._wake_start = None

    # ---------------- state ----------------
    @property
    def mood(self):
        return self._mood

    @property
    def busy(self):
        """True while a scripted sequence still has frames left to play.

        The proxy uses this to hold the face on screen until a wake or a yawn
        has finished, instead of cutting to the dashboard mid-animation.
        """
        return self._wake_start is not None or self._yawn_start is not None

    def set_mood(self, mood):
        if mood == self._mood:
            return
        self._mood = mood
        if mood == MOOD_SLEEP:
            self._blink_start = None
            self._gaze_target = [0.0, 0.0]
        else:
            # Coming out of any mood, look ahead again before drifting off.
            self._schedule_blink()

    def trigger_yawn(self):
        if self._yawn_start is None:
            self._yawn_start = self._t

    def trigger_wake(self):
        self._mood = MOOD_WAKING
        self._wake_start = self._t
        self._blink_start = None
        self._yawn_start = None

    # ---------------- animation ----------------
    def _schedule_blink(self):
        self._blink_at = self._t + self._rng.uniform(BLINK_MIN_S, BLINK_MAX_S)

    def update(self, now):
        if self._last_now is None:
            dt = 0.0
        else:
            # A stalled loop (I2C hiccup, service pause) must not teleport the
            # animation - cap the step rather than replaying the lost time.
            dt = min(max(now - self._last_now, 0.0), 0.25)
        self._last_now = now
        self._t += dt
        t = self._t

        target_h, target_r, target_y, target_slant, blinks = _PRESETS[self._mood]

        ease = min(1.0, dt * 6.0)
        self._h = _lerp(self._h, target_h, ease)
        self._r = _lerp(self._r, target_r, ease)
        self._y_off = _lerp(self._y_off, target_y, ease)
        self._slant = _lerp(self._slant, target_slant, ease)

        # Scripted sequences own the gaze while they run.
        if self._wake_start is not None:
            p = (t - self._wake_start) / WAKE_S
            if p >= 1.0:
                self._wake_start = None
                self._schedule_blink()
                self._saccade_at = t + self._rng.uniform(SACCADE_MIN_S, SACCADE_MAX_S)
            elif p < 0.2:
                self._gaze_target = [0.0, 0.0]
            elif p < 0.5:
                self._gaze_target = [-0.9, 0.0]     # startled double-take
            elif p < 0.8:
                self._gaze_target = [0.9, 0.0]
            else:
                self._gaze_target = [0.0, 0.0]
        else:
            if blinks and self._blink_start is None and t >= self._blink_at:
                self._blink_start = t
            if self._blink_start is not None:
                if t - self._blink_start >= BLINK_CLOSE_S + BLINK_HOLD_S + BLINK_OPEN_S:
                    self._blink_start = None
                    self._schedule_blink()

            if self._mood != MOOD_SLEEP and t >= self._saccade_at:
                self._gaze_target = list(self._rng.choice(_GAZE_TARGETS))
                if self._mood == MOOD_BORED:
                    self._gaze_target[1] = abs(self._gaze_target[1])  # looks down
                self._saccade_at = t + self._rng.uniform(SACCADE_MIN_S, SACCADE_MAX_S)

        if self._yawn_start is not None and t - self._yawn_start >= YAWN_S:
            self._yawn_start = None
            self._schedule_blink()

        gaze_ease = min(1.0, dt * 8.0)
        self._gaze[0] = _lerp(self._gaze[0], self._gaze_target[0], gaze_ease)
        self._gaze[1] = _lerp(self._gaze[1], self._gaze_target[1], gaze_ease)

    def _blink_scale(self):
        """0.0 = fully open, 1.0 = shut."""
        if self._blink_start is None:
            return 0.0
        e = self._t - self._blink_start
        if e < BLINK_CLOSE_S:
            return e / BLINK_CLOSE_S
        if e < BLINK_CLOSE_S + BLINK_HOLD_S:
            return 1.0
        return max(0.0, 1.0 - (e - BLINK_CLOSE_S - BLINK_HOLD_S) / BLINK_OPEN_S)

    def _yawn_envelope(self):
        """0 -> 1 -> 0 across the yawn."""
        if self._yawn_start is None:
            return 0.0
        return math.sin(math.pi * min(1.0, (self._t - self._yawn_start) / YAWN_S))

    # ---------------- rendering ----------------
    def draw(self, draw):
        t = self._t

        # Two slow, incommensurate periods (232s and 333s) so the face wanders
        # instead of cycling - the whole point of a screensaver on an OLED.
        drift_x = int(round(3 * math.sin(t / 37.0)))
        drift_y = int(round(2 * math.sin(t / 53.0)))

        yawn = self._yawn_envelope()

        h = self._h * (1.0 - 0.65 * yawn)
        h = _lerp(h, 2.0, self._blink_scale())
        h = max(2.0, h)
        r = min(self._r, h / 2.0)

        cy = CY + self._y_off + drift_y
        if self._mood == MOOD_SLEEP:
            cy += 1.5 * math.sin(t * 0.8)          # breathing
        elif self._mood == MOOD_EXCITED:
            cy += 2.0 * math.sin(t * 9.0)          # MOchi's happy jiggle

        gx, gy = self._gaze
        dx = gx * GAZE_X
        dy = gy * GAZE_Y

        if self._mood == MOOD_STRAINING:
            dx += 0.7 * math.sin(t * 22.0)         # effort tremble

        # The trailing eye moves slightly less than the leading one; a cheap
        # parallax that stops the pair reading as one rigid object.
        dx_left = dx * (1.0 if dx < 0 else 0.85)
        dx_right = dx * (0.85 if dx < 0 else 1.0)

        if self._mood == MOOD_HOT:
            self._draw_hot(draw, drift_x, cy, dx_left, dx_right, dy)
        elif self._mood == MOOD_EXCITED:
            crescent_eye(draw, int(round(LEFT_CX + drift_x + dx_left)),
                         int(round(cy + dy)), EYE_W, 22, 5)
            crescent_eye(draw, int(round(RIGHT_CX + drift_x + dx_right)),
                         int(round(cy + dy)), EYE_W, 22, 5)
        else:
            self._draw_eye(draw, LEFT_CX + drift_x + dx_left, cy + dy, h, r,
                           inner_on_right=True)
            self._draw_eye(draw, RIGHT_CX + drift_x + dx_right, cy + dy, h, r,
                           inner_on_right=False)

        if self._mood == MOOD_SLEEP:
            self._draw_zzz(draw, drift_x, drift_y)

        if yawn > 0.02:
            self._draw_yawn_mouth(draw, drift_x, drift_y, yawn)

    def _draw_eye(self, draw, cx, cy, h, r, inner_on_right=False):
        x0 = int(round(cx - EYE_W / 2.0))
        y0 = int(round(cy - h / 2.0))
        box = (x0, y0, x0 + EYE_W, y0 + int(round(h)))
        rounded_rect(draw, box, int(round(r)))

        # Never let the wedge eat more than half the eye - mid-blink h collapses
        # toward 2px and a fixed slant would erase the eye entirely.
        if self._slant > 0.5:
            slant_cut(draw, box, min(self._slant, h / 2.0), inner_on_right)

    def _draw_hot(self, draw, drift_x, cy, dx_left, dx_right, dy):
        y = int(round(cy + dy))
        chevron_eye(draw, int(round(LEFT_CX + drift_x + dx_left)), y,
                    EYE_W - 6, 22, pointing_right=True)
        chevron_eye(draw, int(round(RIGHT_CX + drift_x + dx_right)), y,
                    EYE_W - 6, 22, pointing_right=False)

        # One drop, falling on a loop beside the right eye.
        p = (self._t * 0.7) % 1.0
        if p < 0.8:
            sweat_drop(draw, int(round(RIGHT_CX + drift_x + 22)),
                       int(round(8 + p * 18)))

    def _draw_zzz(self, draw, drift_x, drift_y):
        base_x = RIGHT_CX + drift_x + 16
        for i in range(3):
            p = ((self._t / 3.0) + i / 3.0) % 1.0
            if p > 0.85:
                continue                       # fade out at the top
            s = int(round(3 + p * 5))          # grows as it rises
            x = int(round(base_x + p * 8))
            y = int(round(28 + drift_y - p * 24))
            zed(draw, x, y, s)

    def _draw_yawn_mouth(self, draw, drift_x, drift_y, env):
        # Wider than it is tall, or it reads as a ball rather than a mouth.
        h = 3 + 15 * env
        w = 16 + 12 * env
        cx = self.width // 2 + drift_x
        cy = 49 + drift_y
        draw.ellipse((int(round(cx - w / 2.0)), int(round(cy - h / 2.0)),
                      int(round(cx + w / 2.0)), int(round(cy + h / 2.0))), fill=1)
