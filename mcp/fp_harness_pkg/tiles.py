"""Tile montage helpers for CAPTCHA-like grids (pure Pillow, zero DOM injection)."""

from __future__ import annotations

import io
import math
import re
from collections import deque
from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from . import constants as const
from . import input_dispatch as inp
from . import puzzle_cv as pcv
from . import som_renderer as som

PUZZLE_KINDS = ("piles",)
PUZZLE_DEFAULT_COLS = {"piles": 4}


def _font(size: int = 14):
    for fp in ("C:/Windows/Fonts/arialbd.ttf", "C:/Windows/Fonts/segoeui.ttf",
               "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
               "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"):
        try:
            return ImageFont.truetype(fp, size=size)
        except Exception:
            continue
    return ImageFont.load_default()


def _parse_montage_boxes(raw: Any) -> list[tuple[float, float, float, float]]:
    if not isinstance(raw, (list, tuple)) or not (1 <= len(raw) <= 24):
        raise const.HarnessError(
            "montage.boxes must be a list of 1..24 rects {x,y,w,h}.", "BAD_REQUEST", 400,
        )
    out: list[tuple[float, float, float, float]] = []
    for item in raw:
        if isinstance(item, dict):
            vals = [item.get(k) for k in ("x", "y", "w", "h")]
        elif isinstance(item, (list, tuple)) and len(item) == 4:
            vals = list(item)
        else:
            raise const.HarnessError(
                "each montage box must be {x,y,w,h} or [x,y,w,h].", "BAD_REQUEST", 400,
            )
        try:
            fx, fy, fw, fh = [float(v) for v in vals]
        except (TypeError, ValueError):
            raise const.HarnessError("montage box values must be numbers.", "BAD_REQUEST", 400) from None
        if (not all(math.isfinite(v) for v in (fx, fy, fw, fh)) or fw <= 0 or fh <= 0
                or fx < 0 or fy < 0 or fw > 20000 or fh > 20000):
            raise const.HarnessError(
                "montage box requires finite x>=0, y>=0, w>0, h>0.", "BAD_REQUEST", 400,
            )
        out.append((fx, fy, fw, fh))
    return out


def parse_montage_spec(spec: Any) -> dict[str, Any] | None:
    """Parse `montage`: None, 'auto', 'ROWSxCOLS' (e.g. '4x4'), or {'boxes': [...], ...}."""
    if spec is None:
        return None
    if isinstance(spec, dict):
        if spec.get("boxes") is not None:
            boxes = _parse_montage_boxes(spec["boxes"])
            space = str(spec.get("space") or "viewport_css").strip().lower()
            if space not in ("viewport_css", "image_px"):
                raise const.HarnessError(
                    "montage.space must be 'viewport_css' or 'image_px'.", "BAD_REQUEST", 400,
                )
            try:
                cols = int(spec["cols"]) if spec.get("cols") is not None else min(4, len(boxes))
                cell = int(spec["cell"]) if spec.get("cell") is not None else 280
            except (TypeError, ValueError):
                raise const.HarnessError("montage.cols/cell must be integers.", "BAD_REQUEST", 400) from None
            if not 1 <= cols <= 8:
                raise const.HarnessError("montage.cols must be 1..8.", "BAD_REQUEST", 400)
            if not 120 <= cell <= 480:
                raise const.HarnessError("montage.cell must be 120..480.", "BAD_REQUEST", 400)
            tighten = spec.get("tighten")
            if tighten is not None and not isinstance(tighten, bool):
                raise const.HarnessError("montage.tighten must be a boolean.", "BAD_REQUEST", 400)
            return {"mode": "boxes", "boxes": boxes, "space": space, "rows": 0, "cols": cols, "cell": cell,
                    "tighten": True if tighten is None else tighten}
        detect = spec.get("detect")
        if detect is not None:
            kind = str(detect).strip().lower()
            if kind not in PUZZLE_KINDS:
                raise const.HarnessError("montage.detect must be 'piles'.", "BAD_REQUEST", 400)
            try:
                cols = int(spec["cols"]) if spec.get("cols") is not None else PUZZLE_DEFAULT_COLS[kind]
                cell = int(spec["cell"]) if spec.get("cell") is not None else 360
            except (TypeError, ValueError):
                raise const.HarnessError("montage.cols/cell must be integers.", "BAD_REQUEST", 400) from None
            if not 1 <= cols <= 8:
                raise const.HarnessError("montage.cols must be 1..8.", "BAD_REQUEST", 400)
            if not 120 <= cell <= 480:
                raise const.HarnessError("montage.cell must be 120..480.", "BAD_REQUEST", 400)
            tighten = spec.get("tighten")
            if tighten is not None and not isinstance(tighten, bool):
                raise const.HarnessError("montage.tighten must be a boolean.", "BAD_REQUEST", 400)
            return {"mode": "detect", "detect": kind, "rows": 0, "cols": cols, "cell": cell,
                    "tighten": False if tighten is None else tighten}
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
        "montage must be 'auto', 'ROWSxCOLS' such as '4x4' (max 8x8, 36 cells), "
        "or {'boxes': [[x,y,w,h], ...]} with optional space/cols/cell.", "BAD_REQUEST", 400,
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
                        font_size: int = 14, enhance: str | None = None) -> tuple[Image.Image, list[dict[str, Any]]]:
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
            if enhance:
                tile = som.apply_enhance(tile, enhance)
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


def _tighten_box(im: Image.Image, box: tuple[int, int, int, int], *, margin: float = 0.07,
                 max_side: int = 180) -> tuple[int, int, int, int] | None:
    """Shrink a requested box to its foreground content (tighter, centred montage cells)."""
    x1, y1, x2, y2 = box
    bw, bh = x2 - x1, y2 - y1
    if bw < 8 or bh < 8:
        return None
    scale = min(1.0, max_side / float(max(bw, bh)))
    crop = im.crop(box).convert("RGB")
    small = crop if scale >= 1.0 else crop.resize(
        (max(4, int(round(bw * scale))), max(4, int(round(bh * scale)))), Image.BILINEAR,
    )
    w, h = small.size
    raw = small.tobytes()
    px = [(raw[i], raw[i + 1], raw[i + 2]) for i in range(0, len(raw), 3)]
    border: list[tuple[int, int, int]] = []
    for x in range(0, w, max(1, w // 20)):
        border.append(px[x])
        border.append(px[(h - 1) * w + x])
    for y in range(0, h, max(1, h // 20)):
        border.append(px[y * w])
        border.append(px[y * w + w - 1])
    bg = tuple(sorted(c[i] for c in border)[len(border) // 2] for i in range(3))
    data = bytes(255 if max(abs(r - bg[0]), abs(g - bg[1]), abs(b - bg[2])) > 36 else 0 for r, g, b in px)
    mask = Image.frombytes("L", (w, h), data)
    comps = _components(mask, min_area=w * h * 0.02, max_area=w * h * 0.98)
    if not comps:
        return None
    ranked = sorted(comps, key=lambda c: (c[2] - c[0]) * (c[3] - c[1]), reverse=True)
    big = (ranked[0][2] - ranked[0][0]) * (ranked[0][3] - ranked[0][1])
    ux1, uy1, ux2, uy2 = w, h, 0, 0
    for c in ranked:
        if (c[2] - c[0]) * (c[3] - c[1]) < big * 0.15:
            continue
        ux1, uy1 = min(ux1, c[0]), min(uy1, c[1])
        ux2, uy2 = max(ux2, c[2]), max(uy2, c[3])
    if ux2 - ux1 < 4 or uy2 - uy1 < 4 or (ux2 - ux1) * (uy2 - uy1) >= w * h * 0.88:
        return None
    inv = 1.0 / scale
    nx1, ny1 = x1 + int(ux1 * inv), y1 + int(uy1 * inv)
    nx2, ny2 = x1 + int(math.ceil(ux2 * inv)), y1 + int(math.ceil(uy2 * inv))
    mx, my = int(round((nx2 - nx1) * margin)), int(round((ny2 - ny1) * margin))
    tx1, ty1 = max(x1, nx1 - mx), max(y1, ny1 - my)
    tx2, ty2 = min(x2, nx2 + mx), min(y2, ny2 + my)
    if tx2 - tx1 < 6 or ty2 - ty1 < 6 or (tx2 - tx1) * (ty2 - ty1) >= bw * bh * 0.92:
        return None
    return (tx1, ty1, tx2, ty2)


def _foreground_hit(im: Image.Image, box: tuple[int, int, int, int]) -> tuple[float, float] | None:
    """Return (fx, fy) fractional centroid of foreground pixels inside `box`, or None when unclear."""
    x1, y1, x2, y2 = box
    tile = im.crop((x1, y1, x2, y2)).convert("RGB")
    w, h = tile.size
    if w < 4 or h < 4:
        return None
    # Background colour = median of border pixels.
    px = tile.load()
    border: list[tuple[int, int, int]] = []
    for x in range(0, w, max(1, w // 24)):
        border.append(px[x, 0])
        border.append(px[x, h - 1])
    for y in range(0, h, max(1, h // 24)):
        border.append(px[0, y])
        border.append(px[w - 1, y])
    bg = tuple(sorted(c[i] for c in border)[len(border) // 2] for i in range(3))
    sx = sy = 0.0
    n = 0
    total = w * h
    for y in range(h):
        for x in range(w):
            r, g, b = px[x, y]
            if max(abs(r - bg[0]), abs(g - bg[1]), abs(b - bg[2])) > 34:
                sx += x + 0.5
                sy += y + 0.5
                n += 1
    if n < total * 0.015 or n > total * 0.92:
        return None
    return (sx / n) / float(w), (sy / n) / float(h)


def _resolve_box_tiles(
    boxes: list[tuple[float, float, float, float]],
    space: str,
    *,
    raw_w: int,
    raw_h: int,
    shot_w: float,
    shot_h: float,
    prev_crop: tuple[float, float, float, float] | None,
    prev_zoom: float,
    prev_img_w: int,
    prev_img_h: int,
    prev_is_montage: bool,
    prev_shot_w: float,
    prev_shot_h: float,
) -> list[tuple[int, int, int, int]]:
    """Map requested boxes (viewport CSS px, or px of the previous observation image) to raw-px tiles."""
    sx = raw_w / float(shot_w)
    sy = raw_h / float(shot_h)
    out: list[tuple[int, int, int, int]] = []
    for bx, by, bw, bh in boxes:
        if space == "image_px":
            if prev_is_montage:
                raise const.HarnessError(
                    "montage boxes in image_px cannot follow a montage observation; use viewport_css.",
                    "BAD_REQUEST", 400,
                )
            if prev_crop:
                cx, cy, _cw, _ch = [float(v) for v in prev_crop]
                z = max(0.01, float(prev_zoom or 1.0))
                x, y, w, h = cx + bx / z, cy + by / z, bw / z, bh / z
            else:
                if prev_img_w <= 0 or prev_img_h <= 0:
                    raise const.HarnessError(
                        "no previous observation image for image_px montage boxes; use viewport_css.",
                        "BAD_REQUEST", 400,
                    )
                fx = float(prev_shot_w) / float(prev_img_w)
                fy = float(prev_shot_h) / float(prev_img_h)
                x, y, w, h = bx * fx, by * fy, bw * fx, bh * fy
        else:
            x, y, w, h = bx, by, bw, bh
        x = max(0.0, min(float(shot_w) - 1.0, x))
        y = max(0.0, min(float(shot_h) - 1.0, y))
        w = max(1.0, min(float(shot_w) - x, w))
        h = max(1.0, min(float(shot_h) - y, h))
        x1 = max(0, min(raw_w - 1, int(round(x * sx))))
        y1 = max(0, min(raw_h - 1, int(round(y * sy))))
        x2 = max(x1 + 1, min(raw_w, int(round((x + w) * sx))))
        y2 = max(y1 + 1, min(raw_h, int(round((y + h) * sy))))
        out.append((x1, y1, x2, y2))
    return out


def render_montage_for_session(
    cdp: Any,
    raw_png: bytes,
    raw_w: int,
    raw_h: int,
    canvases: list[dict[str, Any]],
    *,
    crop: tuple[float, float, float, float] | None = None,
    spec: Any = "auto",
    enhance: str | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Crop/montage the observation screenshot; updates cdp image geometry and montage flag."""
    parsed = parse_montage_spec(spec) or {"mode": "auto", "rows": 0, "cols": 0}
    shot_w, shot_h = inp.compute_shot_css_size(raw_w, raw_h, cdp.css_w, cdp.css_h, cdp.dpr)
    im = Image.open(io.BytesIO(raw_png)).convert("RGB")
    sx = raw_w / float(shot_w)
    sy = raw_h / float(shot_h)
    if parsed["mode"] == "detect":
        kind = parsed["detect"]
        if crop is not None:
            region_css = crop
        elif canvases:
            cv = max(canvases, key=lambda c: float(c.get("w") or 0) * float(c.get("h") or 0))
            pad = 6.0
            region_css = (max(0.0, float(cv["x"]) - pad), max(0.0, float(cv["y"]) - pad),
                          min(float(shot_w), float(cv["x"]) + float(cv["w"]) + pad) - max(0.0, float(cv["x"]) - pad),
                          min(float(shot_h), float(cv["y"]) + float(cv["h"]) + pad) - max(0.0, float(cv["y"]) - pad))
        else:
            region_css = (0.0, 0.0, float(shot_w), float(shot_h))
        rx = max(0, min(raw_w - 1, int(round(region_css[0] * sx))))
        ry = max(0, min(raw_h - 1, int(round(region_css[1] * sy))))
        rw = max(1, min(raw_w - rx, int(round(region_css[2] * sx))))
        rh = max(1, min(raw_h - ry, int(round(region_css[3] * sy))))
        rel_boxes, notes = pcv.detect_puzzle(im.crop((rx, ry, rx + rw, ry + rh)), kind)
        tiles = []
        for bx, by, bw, bh in rel_boxes:
            x1, y1 = max(0, rx + int(bx)), max(0, ry + int(by))
            x2, y2 = min(raw_w, rx + int(bx) + int(bw)), min(raw_h, ry + int(by) + int(bh))
            if x2 - x1 >= 4 and y2 - y1 >= 4:
                tiles.append((x1, y1, x2, y2))
        if parsed.get("tighten"):
            tiles = [_tighten_box(im, t) or t for t in tiles]
        info: dict[str, Any] = {
            "mode": "detect", "detect": kind, "rows": 0, "cols": parsed["cols"],
            "region_css": [round(rx / sx, 1), round(ry / sy, 1), round(rw / sx, 1), round(rh / sy, 1)],
            "tiles": [], "image_size": [0, 0], "notes": notes,
        }
        if tiles:
            montage, tiles_info = build_montage_image(
                im, tiles, map_rect=(0.0, 0.0, float(shot_w), float(shot_h)),
                cols=parsed["cols"], cell=parsed["cell"], enhance=enhance,
            )
            buf = io.BytesIO()
            montage.save(buf, format="PNG", optimize=True)
            data = buf.getvalue()
            for tile, raw_box in zip(tiles_info, tiles):
                hit = _foreground_hit(im, raw_box)
                if hit is not None:
                    bx = tile["x"] / sx
                    by = tile["y"] / sy
                    bw = tile["w"] / sx
                    bh = tile["h"] / sy
                    tile["hit_cx"] = round(bx + hit[0] * bw, 1)
                    tile["hit_cy"] = round(by + hit[1] * bh, 1)
                else:
                    tile["hit_cx"] = None
                    tile["hit_cy"] = None
            info["tiles"] = tiles_info
            info["image_size"] = [montage.size[0], montage.size[1]]
        else:
            data = raw_png
            info["image_size"] = [raw_w, raw_h]
        cdp.shot_css_w, cdp.shot_css_h = shot_w, shot_h
        cdp.sent_img_w, cdp.sent_img_h = int(info["image_size"][0]), int(info["image_size"][1])
        cdp.img_crop_css, cdp.img_zoom = None, 1.0
        cdp.img_is_montage = bool(tiles)
        cdp.img_enhance = enhance
        return data, info
    if parsed["mode"] == "boxes":
        tiles = _resolve_box_tiles(
            parsed["boxes"], parsed["space"], raw_w=raw_w, raw_h=raw_h, shot_w=shot_w, shot_h=shot_h,
            prev_crop=getattr(cdp, "img_crop_css", None), prev_zoom=float(getattr(cdp, "img_zoom", 1.0) or 1.0),
            prev_img_w=int(getattr(cdp, "sent_img_w", 0) or 0), prev_img_h=int(getattr(cdp, "sent_img_h", 0) or 0),
            prev_is_montage=bool(getattr(cdp, "img_is_montage", False)),
            prev_shot_w=float(getattr(cdp, "shot_css_w", shot_w) or shot_w),
            prev_shot_h=float(getattr(cdp, "shot_css_h", shot_h) or shot_h),
        )
        if parsed.get("tighten", True):
            tiles = [_tighten_box(im, t) or t for t in tiles]
        montage, tiles_info = build_montage_image(
            im, tiles, map_rect=(0.0, 0.0, float(shot_w), float(shot_h)),
            cols=parsed["cols"], cell=parsed["cell"], enhance=enhance,
        )
        buf = io.BytesIO()
        montage.save(buf, format="PNG", optimize=True)
        data = buf.getvalue()
        for tile, raw_box in zip(tiles_info, tiles):
            hit = _foreground_hit(im, raw_box)
            if hit is not None:
                bx = tile["x"] / sx
                by = tile["y"] / sy
                bw = tile["w"] / sx
                bh = tile["h"] / sy
                tile["hit_cx"] = round(bx + hit[0] * bw, 1)
                tile["hit_cy"] = round(by + hit[1] * bh, 1)
            else:
                tile["hit_cx"] = None
                tile["hit_cy"] = None
        info: dict[str, Any] = {
            "mode": "boxes", "rows": 0, "cols": parsed["cols"], "region_css": None,
            "tiles": tiles_info, "image_size": [montage.size[0], montage.size[1]],
        }
        cdp.shot_css_w, cdp.shot_css_h = shot_w, shot_h
        cdp.sent_img_w, cdp.sent_img_h = int(info["image_size"][0]), int(info["image_size"][1])
        cdp.img_crop_css, cdp.img_zoom = None, 1.0
        cdp.img_is_montage = True
        cdp.img_enhance = enhance
        return data, info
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
                                                  cols=cols, enhance=enhance)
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
    cdp.img_enhance = enhance
    return data, info


def montage_hud(info: dict[str, Any], *, max_listed: int = 16) -> str:
    tiles = info.get("tiles") or []
    if not tiles:
        return "[MONTAGE: no tiles detected; pass montage='RxC' with crop]"
    if info.get("mode") == "grid":
        label = f"{info.get('rows')}x{info.get('cols')}"
    elif info.get("mode") == "boxes":
        label = "boxes"
    elif info.get("mode") == "detect":
        label = f"detect:{info.get('detect')}"
    else:
        label = "auto"
    def _pt(t: dict[str, Any]) -> str:
        hx, hy = t.get("hit_cx"), t.get("hit_cy")
        if hx is not None and hy is not None:
            return f"#{t['index']} ({hx:.0f},{hy:.0f})"
        return f"#{t['index']} ({t['css_cx']:.0f},{t['css_cy']:.0f})"
    parts = [_pt(t) for t in tiles[:max_listed]]
    more = f" +{len(tiles) - max_listed} more" if len(tiles) > max_listed else ""
    notes = " | ".join(info.get("notes") or [])
    note_str = f" | {notes}" if notes else ""
    return (f"[MONTAGE: {label} tiles={len(tiles)}{more}{note_str} | click centers in viewport_css: "
            + " ".join(parts) + "]")
