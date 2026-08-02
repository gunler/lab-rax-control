"""Render oled_face to an animated GIF on a dev machine - no Jetson, no I2C.

oled_face only depends on PIL, so unlike the Pi code there is nothing to stub:
this drives the exact same Face class the panel does, just into an image buffer.
Run it, open face_preview.gif, and tune the expressions before deploying.

    python preview_face.py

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
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "face_preview.gif")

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

font = ImageFont.load_default()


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
    render()
