"""
Rating breakdown picture for the review panel's "Show more info" button.

One row per star level (5 at the top): a labelled box, a dotted track, a solid red bar scaled to the
biggest count, and the count on the right. Drawn with Pillow, so it looks the same in Discord.
"""
import io
import os

from PIL import Image, ImageDraw, ImageFont

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_FONT_CANDIDATES = [
    os.path.join(_ROOT, "assets", "fonts", "DejaVuSans-Bold.ttf"),          # bundled with the project
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]

BG = (14, 15, 20)
LABEL_BG = (24, 26, 34)
LABEL_BORDER = (52, 55, 68)
RED = (226, 72, 78)
DOT = (96, 30, 34)

WIDTH = 560
ROW = 44
PAD_TOP = 20
LABEL_W, LABEL_H = 66, 32
BAR_W = 400


def _font(size: int):
    for path in _FONT_CANDIDATES:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()   # last resort: no ★ glyph, so the labels may show as boxes


def render_breakdown(counts: dict) -> io.BytesIO:
    """counts: {5: n, 4: n, 3: n, 2: n, 1: n}. Returns a PNG in a BytesIO."""
    height = PAD_TOP * 2 + ROW * 5 - (ROW - LABEL_H)
    img = Image.new("RGB", (WIDTH, height), BG)
    draw = ImageDraw.Draw(img)
    label_font = _font(18)
    count_font = _font(20)

    peak = max(counts.values()) if counts else 0
    peak = peak or 1
    x_bar = 16 + LABEL_W + 14

    for i, stars in enumerate((5, 4, 3, 2, 1)):
        y = PAD_TOP + i * ROW
        # label box with the star count
        draw.rounded_rectangle([16, y, 16 + LABEL_W, y + LABEL_H], radius=6,
                               fill=LABEL_BG, outline=LABEL_BORDER, width=1)
        text = f"{stars}★"
        tw = draw.textlength(text, font=label_font)
        draw.text((16 + (LABEL_W - tw) / 2, y + 5), text, font=label_font, fill=RED)

        # dotted track
        for dx in range(x_bar, x_bar + BAR_W, 5):
            for dy in range(y + 4, y + LABEL_H - 3, 5):
                draw.rectangle([dx, dy, dx + 1, dy + 1], fill=DOT)

        # solid bar scaled to the biggest count
        count = int(counts.get(stars, 0))
        if count:
            fill_w = max(6, round(count / peak * BAR_W))
            draw.rounded_rectangle([x_bar, y + 4, x_bar + fill_w, y + LABEL_H - 4], radius=3, fill=RED)

        # the number
        draw.text((x_bar + BAR_W + 14, y + 4), str(count), font=count_font, fill=RED)

    buf = io.BytesIO()
    img.save(buf, "PNG")
    buf.seek(0)
    return buf
