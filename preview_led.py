"""Render the ceiling ring on a dev machine - no Jetson, no strip, no SPI.

led_ring.py only depends on math, so this drives the exact same Ring the LEDs
do and paints the result as a plan view of the LABRAX Mini roof: ten dots in a
circle, seen from above. Run it, open the output, and tune the scenes before
deploying anything.

    python preview_led.py

Two files land in docs/: the animated sequence, for watching a scene change
happen at the real frame rate, and a still contact sheet of every scene, which
is what the README embeds. A light is even harder to describe in prose than a
face is.

The glow is not decoration. Ten small LEDs pointed at a white-ish rack roof are
seen almost entirely as the wash they throw, so a preview drawn as ten flat
dots would tell you nothing about what the thing actually looks like in a room.
"""

import math
import os

from PIL import Image, ImageChops, ImageDraw, ImageFont

import led_ring
from led_ring import Ring

SIZE = 260                    # square, one frame of the ceiling
CAPTION_H = 22
FPS = 12
RADIUS = 84                   # where the LEDs sit, in px from the centre
GLOW_R = 46                   # how far the wash carries

# One palette for the whole animation rather than an adaptive one per frame.
# Per-frame palettes look marginally better and cost about four times the file:
# GIF can only skip an unchanged region if the two frames agree on what the
# colour numbers mean, and most of this picture never changes.
GIF_COLORS = 128

DOCS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "docs")
OUT = os.path.join(DOCS, "led_preview.gif")
SHEET_OUT = os.path.join(DOCS, "led_scenes.png")

# Captions are English for the same reason preview_face.py's are: the bundled
# bitmap font has no glyphs past ASCII, and a caption reading "f?rfr?gan" is
# worse than one reading "request".
#
# (start second, scene, tok/s, gpu degC, caption)
SCRIPT = [
    (0.0,  led_ring.SCENE_SLEEP,      0.0,  45.0, "sleep - VRAM empty, blue breathing"),
    (4.0,  None,                      0.0,  45.0, "waking - a request arrived"),
    (5.5,  led_ring.SCENE_LOADING,    0.0,  45.0, "loading - amber spinner"),
    (9.0,  led_ring.SCENE_GENERATING, 4.0,  45.0, "generating - 4 tok/s, slow and red"),
    (13.0, led_ring.SCENE_GENERATING, 40.0, 45.0, "generating - 40 tok/s, quick and cyan"),
    (17.0, led_ring.SCENE_NEUTRAL,    0.0,  45.0, "neutral - model resident, green swell"),
    (21.0, led_ring.SCENE_BORED,      0.0,  45.0, "bored - quiet a long time"),
    (25.0, led_ring.SCENE_HOT,        0.0,  78.0, "hot - GPU over threshold, red pulse"),
    (29.0, led_ring.SCENE_THERMAL,    0.0,  62.0, "thermal - the ring as a dial, 62 C"),
    (33.0, led_ring.SCENE_STATIC,     0.0,  45.0, "static - a plain lamp"),
    (36.5, None,                      0.0,  45.0, None),        # end marker
]

# (scene, tok/s, gpu degC, seconds to settle, caption). The settle matters: a
# scene cross-fades in, so capturing at t=0 photographs the previous one.
SHEET = [
    (led_ring.SCENE_SLEEP,      0.0,  45.0, 2.6, "sleep - VRAM is empty"),
    (led_ring.SCENE_WAKING,     0.0,  45.0, 0.5, "waking - a request arrived"),
    (led_ring.SCENE_LOADING,    0.0,  45.0, 1.2, "loading - the model is loading"),
    (led_ring.SCENE_GENERATING, 4.0,  45.0, 1.2, "generating - below tps_low"),
    (led_ring.SCENE_GENERATING, 40.0, 45.0, 1.2, "generating - above tps_high"),
    (led_ring.SCENE_NEUTRAL,    0.0,  45.0, 1.6, "neutral - a model is resident"),
    (led_ring.SCENE_BORED,      0.0,  45.0, 1.6, "bored - quiet for bored_after_s"),
    (led_ring.SCENE_HOT,        0.0,  78.0, 1.4, "hot - GPU over gpu_hot_c"),
    (led_ring.SCENE_THERMAL,    0.0,  62.0, 1.0, "thermal - the ring as a dial"),
    (led_ring.SCENE_STATIC,     0.0,  45.0, 1.0, "static - a plain lamp"),
]
SHEET_COLS = 2
SHEET_PAD = 10

font = ImageFont.load_default()


def glow_mask():
    """A radial falloff, built once and reused for every LED of every frame.

    Squared falloff rather than linear: it is closer to how a point source
    actually lands on a surface, and a linear one draws a disc with an edge.
    """
    mask = Image.new("L", (GLOW_R * 2, GLOW_R * 2), 0)
    px = mask.load()
    for y in range(GLOW_R * 2):
        for x in range(GLOW_R * 2):
            dx = x - GLOW_R + 0.5
            dy = y - GLOW_R + 0.5
            d = (dx * dx + dy * dy) ** 0.5 / GLOW_R
            px[x, y] = 0 if d >= 1.0 else int(255 * (1.0 - d) ** 2)
    return mask


MASK = glow_mask()


def ceiling(ring):
    """One frame: the rack roof seen from above, lit by the current pixels."""
    frame = Image.new("RGB", (SIZE, SIZE), (7, 9, 8))
    draw = ImageDraw.Draw(frame)

    cx = cy = SIZE // 2
    # The roof panel the strip is stuck to, so the ring has something to be in.
    draw.rounded_rectangle((18, 18, SIZE - 18, SIZE - 18), radius=14,
                           outline=(24, 46, 32))
    draw.ellipse((cx - RADIUS - 12, cy - RADIUS - 12,
                  cx + RADIUS + 12, cy + RADIUS + 12), outline=(20, 38, 27))

    # Gamma-decoded for the screen; see led_ring.to_display.
    pixels = led_ring.to_display(ring.pixels())
    glow = Image.new("RGB", (SIZE, SIZE), (0, 0, 0))

    for i, (r, g, b) in enumerate(pixels):
        angle = ring.pixel_angle(i)
        # 0 degrees at the top, growing clockwise - the same orientation the
        # dashboard's SVG uses, so the two pictures agree.
        rad = math.radians(angle - 90.0)
        x = cx + RADIUS * math.cos(rad)
        y = cy + RADIUS * math.sin(rad)

        if r or g or b:
            tint = Image.new("RGB", MASK.size, (r, g, b))
            layer = Image.new("RGB", (SIZE, SIZE), (0, 0, 0))
            layer.paste(tint, (int(x) - GLOW_R, int(y) - GLOW_R), MASK)
            glow = ImageChops.add(glow, layer)

    frame = ImageChops.add(frame, glow)

    # The emitter itself on top of its own wash, or a bright LED reads as a
    # smudge with no source.
    draw = ImageDraw.Draw(frame)
    for i, (r, g, b) in enumerate(pixels):
        rad = math.radians(ring.pixel_angle(i) - 90.0)
        x = cx + RADIUS * math.cos(rad)
        y = cy + RADIUS * math.sin(rad)
        draw.ellipse((x - 4, y - 4, x + 4, y + 4),
                     fill=(min(255, r + 25), min(255, g + 25), min(255, b + 25)),
                     outline=(12, 26, 17))

    return frame


def new_ring(**params):
    ring = Ring(led_ring.LED_COUNT)
    ring.configure(dict(led_ring.DEFAULT_PARAMS, **params))
    return ring


def scene_at(scene, tps, temp, settle):
    """One settled frame of a single scene."""
    ring = new_ring()
    ring.tps = tps
    ring.temp_c = temp
    if scene == led_ring.SCENE_WAKING:
        ring.trigger_wake()
    else:
        ring.set_scene(scene)
        ring._fade_start = None      # no cross-fade from nothing on a still

    t = 0.0
    while t < settle:
        ring.update(t)
        t += 1.0 / FPS
    ring.update(settle)
    return ceiling(ring)


def caption_strip(frame, text):
    out = Image.new("RGB", (SIZE, SIZE + CAPTION_H), (7, 9, 8))
    out.paste(frame, (0, 0))
    d = ImageDraw.Draw(out)
    d.line((0, SIZE, SIZE, SIZE), fill=(24, 46, 32))
    d.text((8, SIZE + 7), text, font=font, fill=(120, 200, 150))
    return out


def sheet():
    rows = (len(SHEET) + SHEET_COLS - 1) // SHEET_COLS
    out = Image.new("RGB",
                    (SHEET_COLS * (SIZE + SHEET_PAD) + SHEET_PAD,
                     rows * (SIZE + CAPTION_H + SHEET_PAD) + SHEET_PAD),
                    (7, 9, 8))
    d = ImageDraw.Draw(out)

    for i, (scene, tps, temp, settle, caption) in enumerate(SHEET):
        frame = scene_at(scene, tps, temp, settle)
        x = SHEET_PAD + (i % SHEET_COLS) * (SIZE + SHEET_PAD)
        y = SHEET_PAD + (i // SHEET_COLS) * (SIZE + CAPTION_H + SHEET_PAD)

        out.paste(frame, (x, y))
        d.rectangle((x - 1, y - 1, x + SIZE, y + SIZE), outline=(24, 46, 32))
        d.text((x + 4, y + SIZE + 6), caption, font=font, fill=(120, 200, 150))

    out.save(SHEET_OUT)
    print("wrote %s (%d scenes)" % (SHEET_OUT, len(SHEET)))


def render():
    ring = new_ring()
    total = SCRIPT[-1][0]
    frames = []
    step = 0
    caption = ""

    for i in range(int(total * FPS)):
        t = i / float(FPS)

        while step < len(SCRIPT) - 1 and t >= SCRIPT[step][0]:
            _, scene, tps, temp, text = SCRIPT[step]
            ring.tps = tps
            ring.temp_c = temp
            if scene is None:
                ring.trigger_wake()
            else:
                ring.set_scene(scene)
            if text:
                caption = text
            step += 1

        ring.update(t)
        frames.append(caption_strip(ceiling(ring), caption))

    # The palette is built from a strip of every eighth frame, so every scene
    # gets a say in it - quantising against frame 0 alone would spend all 128
    # slots on the blue sleep ring and render the amber comet as mud.
    sample = Image.new("RGB", (SIZE, (SIZE + CAPTION_H) * len(frames[::8])))
    for i, f in enumerate(frames[::8]):
        sample.paste(f, (0, i * (SIZE + CAPTION_H)))
    palette = sample.quantize(colors=GIF_COLORS)

    frames = [f.quantize(palette=palette, dither=Image.Dither.NONE)
              for f in frames]

    frames[0].save(OUT, save_all=True, append_images=frames[1:],
                   duration=int(1000 / FPS), loop=0, optimize=True)
    print("wrote %s (%d frames, %.1fs at %d fps, %.1f MB)"
          % (OUT, len(frames), total, FPS, os.path.getsize(OUT) / 1e6))


if __name__ == "__main__":
    if not os.path.isdir(DOCS):
        os.makedirs(DOCS)
    render()
    sheet()
