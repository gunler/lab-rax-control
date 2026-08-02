"""Render oled_face on a dev machine - no Jetson, no I2C.

oled_face only depends on PIL, so unlike the Pi code there is nothing to stub:
this drives the exact same Face class the panel does, just into an image buffer.
Run it, open the output, and tune the expressions before deploying.

    python preview_face.py

Two files land in docs/: the animated sequence, for watching a mood change and
a blink happen at the real frame rate, and a still contact sheet of every
expression, which is what the README embeds. Both are checked in - a face is
hard to describe in prose.

The caption strip is drawn outside the 128x64 area so what you see in the panel
region is pixel-for-pixel what the OLED gets.
"""

import os

from PIL import Image, ImageDraw, ImageFont

import oled_face
from oled_face import Face

WIDTH, HEIGHT = 128, 64
FPS = 15
SCALE = 4
CAPTION_H = 22

DOCS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "docs")
OUT = os.path.join(DOCS, "face_preview.gif")
SHEET_OUT = os.path.join(DOCS, "faces.png")

# (start second, mood or None, one-shot trigger or None, caption)
SCRIPT = [
    (0.0,  oled_face.MOOD_NEUTRAL, None,   "neutral - blinks + saccades"),
    (8.0,  oled_face.MOOD_BORED,   None,   "bored - heavy lids, looks down"),
    (12.0, None,                   "yawn", "yawn - model about to unload"),
    (14.0, oled_face.MOOD_SLEEP,   None,   "sleep - VRAM empty, breathing + zzz"),
    (22.0, None,                   "wake", "waking - a request arrived"),
    (23.5, oled_face.MOOD_NEUTRAL, None,   "neutral"),
    (26.0, oled_face.MOOD_EXCITED, None,   "excited - tokens above tps_high"),
    (31.0, oled_face.MOOD_STRAINING, None, "straining - tokens below tps_low"),
    (36.0, oled_face.MOOD_HOT,     None,   "hot - GPU over threshold"),
    (42.0, None,                   None,   None),          # end marker
]

# The still sheet: (mood, one-shot trigger, seconds to settle, caption). The
# settle time matters - a mood eases in rather than cutting, so capturing at
# t=0 would photograph the previous expression.
SHEET = [
    (oled_face.MOOD_NEUTRAL,   None,   1.5,  "neutral - a model is resident"),
    (oled_face.MOOD_BORED,     None,   1.5,  "bored - quiet for bored_after_s"),
    (None,                     "yawn", 0.6,  "yawn - close to unloading"),
    (oled_face.MOOD_SLEEP,     None,   2.0,  "sleep - VRAM is empty"),
    (None,                     "wake", 0.25, "waking - a request arrived"),
    (oled_face.MOOD_EXCITED,   None,   1.5,  "excited - above tps_high"),
    (oled_face.MOOD_STRAINING, None,   1.5,  "straining - below tps_low"),
    (oled_face.MOOD_HOT,       None,   1.5,  "hot - GPU over gpu_hot_c"),
]
SHEET_COLS = 2
SHEET_SCALE = 3
SHEET_PAD = 10

font = ImageFont.load_default()


def face_at(mood, trigger, settle, seed=7):
    """One settled frame of a single expression."""
    face = Face(WIDTH, HEIGHT, seed=seed)
    if mood is not None:
        face.set_mood(mood)
    if trigger == "yawn":
        face.trigger_yawn()
    elif trigger == "wake":
        face.trigger_wake()

    # A blink or a saccade landing on the captured frame would document a shut
    # eye or a sideways glance as if it were the expression. Push both out of
    # reach - reaching into the privates is fair game in a preview tool, and
    # the alternative is a sheet that changes every time it is regenerated.
    face._blink_at = 1e9
    face._saccade_at = 1e9

    t = 0.0
    while t < settle:
        face.update(t)
        t += 1.0 / FPS
    face.update(settle)

    panel = Image.new("1", (WIDTH, HEIGHT), 0)
    face.draw(ImageDraw.Draw(panel))
    return panel


def sheet():
    cw, ch = WIDTH * SHEET_SCALE, HEIGHT * SHEET_SCALE
    rows = (len(SHEET) + SHEET_COLS - 1) // SHEET_COLS

    out = Image.new("L", (SHEET_COLS * (cw + SHEET_PAD) + SHEET_PAD,
                          rows * (ch + CAPTION_H + SHEET_PAD) + SHEET_PAD), 0)
    d = ImageDraw.Draw(out)

    for i, (mood, trigger, settle, caption) in enumerate(SHEET):
        panel = face_at(mood, trigger, settle)
        x = SHEET_PAD + (i % SHEET_COLS) * (cw + SHEET_PAD)
        y = SHEET_PAD + (i // SHEET_COLS) * (ch + CAPTION_H + SHEET_PAD)

        out.paste(panel.convert("L").resize((cw, ch), Image.NEAREST), (x, y))
        d.rectangle((x - 1, y - 1, x + cw, y + ch), outline=70)
        d.text((x + 2, y + ch + 6), caption, font=font, fill=200)

    out.save(SHEET_OUT)
    print("wrote %s (%d expressions)" % (SHEET_OUT, len(SHEET)))


def render():
    face = Face(WIDTH, HEIGHT, seed=1)
    total = SCRIPT[-1][0]
    frames = []
    step = 0
    caption = ""

    n = int(total * FPS)
    for i in range(n):
        t = i / float(FPS)

        while step < len(SCRIPT) - 1 and t >= SCRIPT[step][0]:
            _, mood, trigger, text = SCRIPT[step]
            if mood is not None:
                face.set_mood(mood)
            if trigger == "yawn":
                face.trigger_yawn()
            elif trigger == "wake":
                face.trigger_wake()
            if text:
                caption = text
            step += 1

        face.update(t)

        panel = Image.new("1", (WIDTH, HEIGHT), 0)
        face.draw(ImageDraw.Draw(panel))

        big = panel.convert("L").resize(
            (WIDTH * SCALE, HEIGHT * SCALE), Image.NEAREST)

        canvas = Image.new("L", (WIDTH * SCALE, HEIGHT * SCALE + CAPTION_H), 0)
        canvas.paste(big, (0, 0))
        d = ImageDraw.Draw(canvas)
        d.line((0, HEIGHT * SCALE, WIDTH * SCALE, HEIGHT * SCALE), fill=90)
        d.text((6, HEIGHT * SCALE + 7), caption, font=font, fill=200)

        frames.append(canvas.convert("P"))

    frames[0].save(
        OUT,
        save_all=True,
        append_images=frames[1:],
        duration=int(1000 / FPS),
        loop=0,
    )
    print("wrote %s (%d frames, %.1fs at %d fps)" % (OUT, len(frames), total, FPS))


if __name__ == "__main__":
    if not os.path.isdir(DOCS):
        os.makedirs(DOCS)
    render()
    sheet()
