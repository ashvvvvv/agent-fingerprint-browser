"""Tile montage helpers for CAPTCHA-like grids (pure Pillow, zero DOM injection)."""

from __future__ import annotations

import io
import re
from collections import deque
from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from . import constants as const
from . import input_dispatch as inp


def _font(size: int = 14):
    for fp in ("C:/Windows/Fonts/arialbd.ttf", "C:/Windows/Fonts/segoeui.ttf",
               "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
               "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"):
        try:
            return ImageFont.truetype(fp, size=size)
        except Exception:
            continue
    return ImageFont.load_default()


def parse_montage_spec(spec: Any) -> dict[str, Any] | None:
    """Parse `montage`: None, 'auto' or 'ROWSxCOLS' (e.g. '4x4')."""
    if spec is None:
        return None
    if isinstance(spec, dict):
        grid = spec.get("grid")
        if grid is None and spec.get("auto"):
            return {"mode": "auto", "rows": 0, "cols": 0}
        spec = grid
    text = str(spec).strip().lower()
    if text in ("auto", "detect", "true"):
        return {"mode": "auto", "rows": 0, "cols": 0}
    m = re.fullmatch(r"(\d{1,2})\s*[x×*]\s*(\d{1,2})", text)
    if m:
        rows, cols = int(m.group(1)), int(m.group(2))
        if 1 <= rows <= 8 and 1 <= cols <= 8 and rows * cols <= 36:
            return {"mode": "grid", "rows": rows, "cols": cols}
    raise const.HarnessError(
        "montage must be 'auto' or 'ROWSxCOLS' such as '4x4' (max 8x8, 36 cells).", "BAD_REQUEST", 400,
    )


def _background_color(im: Image.Image) -> tuple[int, int, int]:
    w, h = im.size
    px = im.load()
    samples: list[tuple[int, int, int]] = []
    step_x = max(1, w // 24)
    step_y = max(1, h // 24)
    for x in range(0, w, step_x):
        samples.append(px[x, 0])
        samples.append(px[x, h - 1])
    for y in range(0, h, step_y):
        samples.append(px[0, y])
        samples.append(px[w - 1, y])
    med = []
    for i in range(3):
        vals = sorted(s[i] for s in samples)
        med.append(vals[len(vals) // 2])
    return med[0], med[1], med[2]


def _components(mask: Image.Image, *, min_area: float, max_area: float) -> list[tuple[int, int, int, int]]:
    w, h = mask.size
    data = mask.tobytes()
    seen = bytearray(w * h)
    out = []
    for start in range(w * h):
        if data[start] == 0 or seen[start]:
            continue
        seen[start] = 1
        q = deque([start])
        x1 = x2 = start % w
        y1 = y2 = start // w
        area = 0
        while q:
            idx = q.popleft()
            area += 1
            cx, cy = idx % w, idx // w
            if cx < x1: x1 = cx
            if cx > x2: x2 = cx
            if cy < y1: y1 = cy
            if cy > y2: y2 = cy
            for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
                if 0 <= nx < w and 0 <= ny < h:
                    ni = ny * w + nx
                    if data[ni] and not seen[ni]:
                        seen[ni] = 1
                        q.append(ni)
        if min_area <= area <= max_area:
            out.append((x1, y1, x2 + 1, y2 + 1))
    return out


def detect_tiles(im: Image.Image, region: tuple[int, int, int, int], *, threshold: int = 32,
                 min_area_pct: float = 1.0, max_tiles: int = 16) -> list[tuple[int, int, int, int]]:
    """Find foreground clusters inside `region` (image px); returns boxes sorted row-major."""
    rx, ry, rw, rh = region
    sub = im.crop((rx, ry, rx + rw, ry + rh)).convert("RGB")
    bg = _background_color(sub)
    diff = ImageChops.difference(sub, Image.new("RGB", sub.size, bg))
    r, g, b = diff.split()
    delta = ImageChops.lighter(ImageChops.lighter(r, g), b)
    mask = delta.point(lambda v: 255 if v > threshold else 0)
    k = max(3, (min(sub.size) // 60) | 1)
    mask = mask.filter(ImageFilter.MaxFilter(k)).filter(ImageFilter.MinFilter(k))
    scale = min(1.0, 360.0 / float(max(mask.size)))
    small = mask.resize((max(1, int(mask.size[0] * scale)), max(1, int(mask.size[1] * scale))),
                        Image.Resampling.NEAREST if hasattr(Image, "Resampling") else Image.NEAREST)
    total = small.size[0] * small.size[1]
    comps = _components(small, min_area=total * min_area_pct / 100.0, max_area=total * 0.6)
    tiles = [(rx + int(x1 / scale), ry + int(y1 / scale), rx + int(x2 / scale), ry + int(y2 / scale))
             for x1, y1, x2, y2 in comps]
    if not tiles:
        return []
    heights = sorted(t[3] - t[1] for t in tiles)
    row_h = max(20, heights[len(heights) // 2])
    tiles.sort(key=lambda t: (int(((t[1] + t[3]) / 2) // max(24, row_h * 0.55)), t[0]))
    return tiles[:max_tiles]


def grid_tiles(region: tuple[int, int, int, int], rows: int, cols: int) -> list[tuple[int, int, int, int]]:
    rx, ry, rw, rh = region
    out = []
    for r in range(rows):
        for c in range(cols):
            x1 = rx + int(round(rw * c / cols))
            x2 = rx + int(round(rw * (c + 1) / cols))
            y1 = ry + int(round(rh * r / rows))
            y2 = ry + int(round(rh * (r + 1) / rows))
            out.append((x1, y1, x2, y2))
    return out


def build_montage_image(im: Image.Image, tiles: list[tuple[int, int, int, int]], *,
                        map_rect: tuple[float, float, float, float], cell: int = 220, cols: int = 4,
                        font_size: int = 14) -> tuple[Image.Image, list[dict[str, Any]]]:
    """Compose enlarged labeled tiles into one PNG; returns (image, tile info with CSS centers)."""
    img_w, img_h = im.size
    mx, my, mw, mh = map_rect
    pad, label_h = 8, 22
    cols = max(1, cols)
    rows = max(1, (len(tiles) + cols - 1) // cols)
    canvas = Image.new("RGB", (cols * (cell + pad) + pad, rows * (cell + label_h + pad) + pad), (24, 24, 28))
    draw = ImageDraw.Draw(canvas)
    font = _font(font_size)
    info = []
    for i, (x1, y1, x2, y2) in enumerate(tiles):
        r, c = divmod(i, cols)
        ox = pad + c * (cell + pad)
        oy = pad + r * (cell + label_h + pad)
        tile = im.crop((x1, y1, x2, y2)).convert("RGB")
        tw, th = tile.size
        if tw > 0 and th > 0:
            scale = min(cell / float(tw), cell / float(th))
            resample = Image.Resampling.LANCZOS if hasattr(Image, "Resampling") else Image.LANCZOS
            tile = tile.resize((max(1, int(tw * scale)), max(1, int(th * scale))), resample=resample)
            canvas.paste(tile, (ox + (cell - tile.size[0]) // 2, oy + (cell - tile.size[1]) // 2))
        cx_img, cy_img = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        css_x = mx + (cx_img / float(img_w)) * mw
        css_y = my + (cy_img / float(img_h)) * mh
        draw.rectangle([ox, oy + cell, ox + cell, oy + cell + label_h], fill=(16, 16, 20))
        draw.text((ox + 6, oy + cell + 3), f"#{i + 1}  css=({css_x:.0f},{css_y:.0f})",
                  fill=(255, 255, 255), font=font)
        info.append({"index": i + 1, "css_cx": round(css_x, 1), "css_cy": round(css_y, 1),
                     "x": x1, "y": y1, "w": x2 - x1, "h": y2 - y1})
    return canvas, info


def render_montage_for_session(
    cdp: Any,
    raw_png: bytes,
    raw_w: int,
    raw_h: int,
    canvases: list[dict[str, Any]],
    *,
    crop: tuple[float, float, float, float] | None = None,
    spec: Any = "auto",
) -> tuple[bytes, dict[str, Any]]:
    """Crop/montage the observation screenshot; updates cdp image geometry and montage flag."""
    parsed = parse_montage_spec(spec) or {"mode": "auto", "rows": 0, "cols": 0}
    shot_w, shot_h = inp.compute_shot_css_size(raw_w, raw_h, cdp.css_w, cdp.css_h, cdp.dpr)
    im = Image.open(io.BytesIO(raw_png)).convert("RGB")
    sx = raw_w / float(shot_w)
    sy = raw_h / float(shot_h)
    region_css: tuple[float, float, float, float]
    if crop is not None:
        region_css = crop
    elif canvases:
        cv = max(canvases, key=lambda c: float(c.get("w") or 0) * float(c.get("h") or 0))
        pad = 6.0
        x = max(0.0, float(cv["x"]) - pad)
        y = max(0.0, float(cv["y"]) - pad)
        region_css = (x, y, min(float(shot_w) - x, float(cv["w"]) + 2 * pad),
                      min(float(shot_h) - y, float(cv["h"]) + 2 * pad))
    else:
        region_css = (0.0, 0.0, float(shot_w), float(shot_h))
    rx = max(0, min(raw_w - 1, int(round(region_css[0] * sx))))
    ry = max(0, min(raw_h - 1, int(round(region_css[1] * sy))))
    rw = max(1, min(raw_w - rx, int(round(region_css[2] * sx))))
    rh = max(1, min(raw_h - ry, int(round(region_css[3] * sy))))
    region_img = (rx, ry, rw, rh)
    if parsed["mode"] == "grid":
        tiles = grid_tiles(region_img, parsed["rows"], parsed["cols"])
        cols = parsed["cols"]
    else:
        tiles = detect_tiles(im, region_img)
        cols = min(4, max(1, len(tiles)))
    info: dict[str, Any] = {
        "mode": parsed["mode"], "rows": parsed["rows"], "cols": parsed["cols"],
        "region_css": [round(v, 1) for v in (rx / sx, ry / sy, rw / sx, rh / sy)],
        "tiles": [], "image_size": [0, 0],
    }
    if tiles:
        montage, tiles_info = build_montage_image(im, tiles, map_rect=(0.0, 0.0, float(shot_w), float(shot_h)),
                                                  cols=cols)
        buf = io.BytesIO()
        montage.save(buf, format="PNG", optimize=True)
        data = buf.getvalue()
        info["tiles"] = tiles_info
        info["image_size"] = [montage.size[0], montage.size[1]]
    else:
        data = raw_png
        info["image_size"] = [raw_w, raw_h]
    cdp.shot_css_w, cdp.shot_css_h = shot_w, shot_h
    cdp.sent_img_w, cdp.sent_img_h = int(info["image_size"][0]), int(info["image_size"][1])
    cdp.img_crop_css, cdp.img_zoom = None, 1.0
    cdp.img_is_montage = bool(tiles)
    return data, info


def montage_hud(info: dict[str, Any], *, max_listed: int = 16) -> str:
    tiles = info.get("tiles") or []
    if not tiles:
        return "[MONTAGE: no tiles detected; pass montage='RxC' with crop]"
    label = f"{info.get('rows')}x{info.get('cols')}" if info.get("mode") == "grid" else "auto"
    parts = [f"#{t['index']} ({t['css_cx']:.0f},{t['css_cy']:.0f})" for t in tiles[:max_listed]]
    more = f" +{len(tiles) - max_listed} more" if len(tiles) > max_listed else ""
    return (f"[MONTAGE: {label} tiles={len(tiles)}{more} | click centers in viewport_css: "
            + " ".join(parts) + "]")
