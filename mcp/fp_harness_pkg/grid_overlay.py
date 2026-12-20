"""Optional viewport-CSS coordinate grid drawn onto cropped/zoomed observation images.

The overlay is opt-in (`grid=true` or a CSS-px step). It lets a vision model read
viewport CSS coordinates straight off a single raw crop image instead of asking
for a separate annotated screenshot, which saves one image round-trip per puzzle.
"""

from __future__ import annotations

import math
import os
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from . import constants as const

_GRID_MIN = 10.0
_GRID_MAX = 200.0
_DEFAULT_STEP = 25.0


def parse_grid(value: Any) -> float | None:
    """Validate optional grid overlay: true -> 25 CSS px, or a step between 10 and 200 CSS px."""
    if value is None or value is False:
        return None
    if value is True:
        return _DEFAULT_STEP
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        step = float(value)
    elif isinstance(value, str):
        try:
            step = float(value.strip())
        except ValueError:
            raise const.HarnessError(
                "grid must be true or a step between 10 and 200 CSS px.", "BAD_REQUEST", 400,
            ) from None
    else:
        raise const.HarnessError(
            "grid must be true or a step between 10 and 200 CSS px.", "BAD_REQUEST", 400,
        )
    if not math.isfinite(step) or not (_GRID_MIN <= step <= _GRID_MAX):
        raise const.HarnessError("grid step must be between 10 and 200 CSS px.", "BAD_REQUEST", 400)
    return step


def _load_font(size: int) -> Any:
    for fp in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
        "C:/Windows/Fonts/segoeui.ttf",
    ):
        if os.path.isfile(fp):
            try:
                return ImageFont.truetype(fp, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _label(draw: ImageDraw.ImageDraw, font: Any, text: str, xy: tuple[float, float], w: int, h: int) -> None:
    try:
        tb = draw.textbbox((0, 0), text, font=font)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
    except Exception:
        tw, th = len(text) * 7, 12
    x = max(0, min(w - tw - 6, int(round(xy[0]))))
    y = max(0, min(h - th - 4, int(round(xy[1]))))
    draw.rectangle([x - 1, y - 1, x + tw + 5, y + th + 3], fill=(0, 0, 0, 165))
    draw.text((x + 2, y), text, fill=(255, 255, 0, 255), font=font)


def draw_css_grid(
    img: Image.Image,
    *,
    origin_css: tuple[float, float],
    px_per_css: float,
    step: float,
) -> Image.Image:
    """Draw a CSS-coordinate grid over `img` (already cropped/zoomed) and return RGB.

    `origin_css` is the viewport CSS coordinate of the image's top-left pixel and
    `px_per_css` converts CSS px to image px. Labels show the viewport CSS value.
    """
    if px_per_css <= 0 or step <= 0:
        return img
    w, h = img.size
    ox, oy = float(origin_css[0]), float(origin_css[1])
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    font = _load_font(size=max(10, int(round(min(13, 3.0 + step * 0.18)))))
    label_every = step if step >= 50.0 else 50.0
    gx = math.ceil(ox / step) * step
    while (gx - ox) * px_per_css < w:
        px = (gx - ox) * px_per_css
        if px >= 0:
            major = abs(gx % 100.0) < 1e-6
            draw.line([(px, 0), (px, h)], fill=(255, 0, 0, 130) if major else (255, 230, 0, 95), width=1)
            if major or abs(gx % label_every) < 1e-6:
                _label(draw, font, str(int(round(gx))), (px + 2, 2), w, h)
        gx += step
    gy = math.ceil(oy / step) * step
    while (gy - oy) * px_per_css < h:
        py = (gy - oy) * px_per_css
        if py >= 0:
            major = abs(gy % 100.0) < 1e-6
            draw.line([(0, py), (w, py)], fill=(0, 220, 255, 130) if major else (0, 220, 255, 95), width=1)
            if major or abs(gy % label_every) < 1e-6:
                _label(draw, font, str(int(round(gy))), (2, py + 1), w, h)
        gy += step
    return Image.alpha_composite(img.convert("RGBA"), layer).convert("RGB")


__all__ = ["parse_grid", "draw_css_grid"]
