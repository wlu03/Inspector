from __future__ import annotations

import io
import math

from ..models import Element


def render_set_of_mark(image_bytes: bytes, elements: list[Element]) -> bytes:
    """Draw numbered boxes (Set-of-Mark) over the screenshot.

    The host agent reads the numbers and picks an element id; the action
    dispatcher maps that id back to the element's bbox center.
    """
    from PIL import Image, ImageDraw, ImageFont  # lazy (pillow)

    # An empty/invalid screenshot (CDP/adb hiccup, renderer mid-reload) must NOT crash
    # the whole loop — return a 1px placeholder so observe()/act() keep going.
    if not image_bytes:
        return _blank_png()
    try:
        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    except Exception:
        return _blank_png()
    draw = ImageDraw.Draw(img)
    width, height = img.size
    try:
        font = ImageFont.load_default(size=max(13, min(26, max(width, height) // 90)))
    except (TypeError, OSError):  # Pillow 10.0 or a build without FreeType
        font = ImageFont.load_default()

    for el in elements:
        bx = (el.bbox + [0, 0, 0, 0])[:4]
        if max(bx) <= 1.5:  # ratios -> pixels
            bx = [bx[0] * width, bx[1] * height, bx[2] * width, bx[3] * height]
        x1, y1, x2, y2 = bx
        if not all(map(math.isfinite, bx)) or x2 <= x1 or y2 <= y1:
            continue
        color = (255, 0, 0) if el.interactivity else (0, 128, 255)
        draw.rectangle([x1, y1, x2, y2], outline=color, width=2)

        label = str(el.id)
        tb = draw.textbbox((0, 0), label, font=font)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        # Prefer the left margin to avoid covering labels in vertically stacked lists.
        left, top = (x1 - tw - 4, y1) if x1 >= tw + 4 else (x1, y1 - th - 4)
        left = max(0, min(left, width - tw - 5))
        top = max(0, min(top, height - th - 5))
        draw.rectangle([left, top, left + tw + 4, top + th + 4], fill=color)
        draw.text((left + 2 - tb[0], top + 2 - tb[1]), label, fill="white", font=font)

    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def _blank_png() -> bytes:
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", (2, 2), (20, 22, 28)).save(out, format="PNG")
    return out.getvalue()
