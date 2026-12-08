"""Precision rendering: region crop/zoom with absolute coordinate grid,
frame-burst composites for animated content, and per-cell motion statistics.

All functions here are pure (no CDP, no I/O) so they can be unit-tested offline.
Legacy composites use Pillow; registered sensitive outlines use NumPy/OpenCV.
"""

from __future__ import annotations

import io
from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageFont

DEFAULT_COMPOSITES: tuple[str, ...] = ("reference", "registered_sensitive_outline")

COMPOSITE_STYLES: tuple[str, ...] = (
    "reference",
    "registered_sensitive_outline",
    "motion",
    "trail",
    "energy",
    "max",
    "min",
    "mean",
    "first",
    "last",
)

STYLE_DESCRIPTIONS: dict[str, str] = {
    "reference": "untouched sampled frame for appearance and coordinate reference",
    "registered_sensitive_outline": "camera-aligned, original-color motion contours at equal strength; no time/order encoding",
    "motion": "original pixels kept where nothing changed; changed pixels flattened to magenta",
    "trail": "time-encoded trajectory: each pixel coloured by the moment of its largest change (early=blue, late=red)",
    "energy": "change magnitude map: brighter means larger change over the burst",
    "max": "per-pixel maximum over all frames (trails of bright objects on dark backgrounds)",
    "min": "per-pixel minimum over all frames (trails of dark objects on bright backgrounds)",
    "mean": "per-pixel temporal mean (background with transient objects averaged out)",
    "first": "first captured frame, unmodified",
    "last": "last captured frame, unmodified",
}

MOTION_THRESHOLD = 24
DEFAULT_MAX_DIM = 1600


def _load_font(size: int = 11) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    import os

    candidates = (
        "C:/Windows/Fonts/arialbd.ttf",
        "C:/Windows/Fonts/segoeui.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
    )
    for fp in candidates:
        if os.path.isfile(fp):
            try:
                return ImageFont.truetype(fp, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def decode_png(data: bytes) -> Image.Image:
    with Image.open(io.BytesIO(data)) as im:
        return im.convert("RGB")


def encode_png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG", compress_level=3)
    return buf.getvalue()


def auto_grid_step(span: int, target_lines: int = 10) -> int:
    """Pick a readable grid step (in source pixels) for a given axis span."""
    if span <= 0:
        return 0
    raw = max(1.0, span / float(max(2, target_lines)))
    for step in (5, 10, 20, 25, 50, 100, 200, 250, 500, 1000):
        if step >= raw:
            return step
    return 1000


def _clamp_region(region: tuple[int, int, int, int], w: int, h: int) -> tuple[int, int, int, int]:
    x, y, rw, rh = [int(round(v)) for v in region]
    x0 = max(0, min(w - 1, x))
    y0 = max(0, min(h - 1, y))
    x1 = max(x0 + 1, min(w, x + max(1, rw)))
    y1 = max(y0 + 1, min(h, y + max(1, rh)))
    return x0, y0, x1, y1


def draw_coordinate_grid(
    img: Image.Image,
    *,
    origin: tuple[int, int],
    zoom: float,
    step: int,
    label_size: int = 11,
) -> Image.Image:
    """Overlay a labelled grid. Labels are absolute source-pixel coordinates
    (origin + local/zoom), so they can be fed straight back as image_px."""
    if step <= 0:
        return img
    out = img.convert("RGB")
    draw = ImageDraw.Draw(out)
    font = _load_font(label_size)
    ox, oy = origin
    w, h = out.size

    first_x = ((ox // step) * step)
    gx = first_x
    while gx <= ox + int(w / zoom):
        if gx >= ox:
            px = int(round((gx - ox) * zoom))
            draw.line([(px, 0), (px, h)], fill=(255, 235, 59), width=1)
            draw.text((px + 2, 1), str(gx), fill=(255, 235, 59), font=font)
        gx += step

    first_y = ((oy // step) * step)
    gy = first_y
    while gy <= oy + int(h / zoom):
        if gy >= oy:
            py = int(round((gy - oy) * zoom))
            draw.line([(0, py), (w, py)], fill=(255, 235, 59), width=1)
            draw.text((2, max(0, py - label_size - 1)), str(gy), fill=(255, 235, 59), font=font)
        gy += step

    return out


def render_region(
    frame: Image.Image,
    *,
    region: tuple[int, int, int, int] | None = None,
    zoom: float = 1.0,
    grid_step: int = 0,
    max_dim: int = DEFAULT_MAX_DIM,
) -> tuple[Image.Image, dict[str, Any]]:
    """Crop `region` (x, y, w, h in frame pixels), upscale by `zoom`, draw an
    absolute-coordinate grid, and cap the output size.

    Returns (image, info) where info carries the crop origin and effective zoom so
    the caller can describe the coordinate contract to the model.
    """
    fw, fh = frame.size
    if region is None:
        x0, y0, x1, y1 = 0, 0, fw, fh
    else:
        x0, y0, x1, y1 = _clamp_region(region, fw, fh)

    crop = frame.crop((x0, y0, x1, y1))
    eff_zoom = max(1.0, min(4.0, float(zoom or 1.0)))
    if eff_zoom != 1.0:
        crop = crop.resize(
            (max(1, int(round(crop.width * eff_zoom))), max(1, int(round(crop.height * eff_zoom)))),
            Image.Resampling.LANCZOS,
        )

    step = int(grid_step or 0)
    if step > 0:
        crop = draw_coordinate_grid(crop, origin=(x0, y0), zoom=eff_zoom, step=step)

    capped = False
    if max_dim and max(crop.size) > max_dim:
        ratio = max_dim / float(max(crop.size))
        crop = crop.resize(
            (max(1, int(round(crop.width * ratio))), max(1, int(round(crop.height * ratio)))),
            Image.Resampling.LANCZOS,
        )
        capped = True

    info = {
        "region_px": [x0, y0, x1 - x0, y1 - y0],
        "zoom": round(eff_zoom, 3),
        "grid_step": step,
        "output_size": [crop.width, crop.height],
        "output_capped": capped,
    }
    return crop, info


def _gray(img: Image.Image) -> Image.Image:
    return img.convert("L")


def _diff_maps(frames: list[Image.Image]) -> list[Image.Image]:
    """Per adjacent frame pair, the absolute difference (grayscale)."""
    diffs: list[Image.Image] = []
    for prev, cur in zip(frames, frames[1:]):
        diffs.append(ImageChops.difference(_gray(prev), _gray(cur)))
    return diffs


def _max_diff_and_index(diffs: list[Image.Image]) -> tuple[Image.Image, Image.Image]:
    """Per-pixel maximum change and the pair index where it happened."""
    if not diffs:
        blank = Image.new("L", (1, 1), 0)
        return blank, blank
    best = diffs[0]
    best_idx = Image.new("L", best.size, 0)
    for i in range(1, len(diffs)):
        cur = diffs[i]
        delta = ImageChops.subtract(cur, best)
        mask = delta.point(lambda v: 255 if v > 0 else 0)
        if mask.getbbox() is None:
            continue
        best_idx = Image.composite(Image.new("L", best.size, i), best_idx, mask)
        best = ImageChops.lighter(best, cur)
    return best, best_idx


def _changed_ratio(diff: Image.Image, threshold: int = MOTION_THRESHOLD) -> float:
    hist = diff.histogram()
    total = sum(hist) or 1
    changed = sum(hist[threshold + 1:])
    return changed / float(total)


def _changed_pixels(diff: Image.Image, threshold: int = MOTION_THRESHOLD) -> int:
    return int(sum(diff.histogram()[threshold + 1:]))


MIN_DYNAMIC_PIXELS = 120
MIN_DYNAMIC_RATIO = 0.02


def composite_motion(frames: list[Image.Image], max_diff: Image.Image) -> Image.Image:
    """Original pixels where static; changed pixels flattened to magenta."""
    base = frames[len(frames) // 2].convert("RGB")
    mask = max_diff.point(lambda v: 255 if v > MOTION_THRESHOLD else 0)
    flat = Image.new("RGB", base.size, (255, 0, 255))
    return Image.composite(flat, base, mask)


def composite_trail(max_diff: Image.Image, best_idx: Image.Image, pair_count: int) -> Image.Image:
    """Time-encode the moment of largest change: early=blue, late=red."""
    if pair_count <= 0:
        return Image.new("RGB", max_diff.size, (0, 0, 0))
    span = max(1, pair_count - 1)
    lut_r: list[int] = []
    lut_g: list[int] = []
    lut_b: list[int] = []
    for i in range(256):
        t = min(1.0, i / float(span))
        lut_r.append(int(round(255 * t)))
        lut_g.append(int(round(90 * (1.0 - abs(2.0 * t - 1.0)))))
        lut_b.append(int(round(255 * (1.0 - t))))
    idx_rgb = Image.merge("RGB", (
        best_idx.point(lut_r),
        best_idx.point(lut_g),
        best_idx.point(lut_b),
    ))
    active = max_diff.point(lambda v: 255 if v > MOTION_THRESHOLD else 0)
    dark = Image.new("RGB", max_diff.size, (12, 12, 12))
    return Image.composite(idx_rgb, dark, active)


def composite_energy(max_diff: Image.Image) -> Image.Image:
    """Change magnitude map, contrast-stretched."""
    peak = max(1, max(max_diff.getextrema()))
    stretched = max_diff.point(lambda v: min(255, int(round(v * 255.0 / peak))))
    return stretched.convert("RGB")


def composite_extreme(frames: list[Image.Image], *, maximum: bool) -> Image.Image:
    acc = frames[0].convert("RGB")
    for f in frames[1:]:
        acc = ImageChops.lighter(acc, f.convert("RGB")) if maximum else ImageChops.darker(acc, f.convert("RGB"))
    return acc


def composite_mean(frames: list[Image.Image]) -> Image.Image:
    acc = frames[0].convert("RGB")
    for i, f in enumerate(frames[1:], start=1):
        acc = Image.blend(acc, f.convert("RGB"), 1.0 / float(i + 1))
    return acc


def render_composites(
    frames: list[Image.Image],
    styles: list[str],
    *,
    grid: tuple[int, int] | None = None,
    max_dim: int = DEFAULT_MAX_DIM,
    reference_index: int | None = None,
) -> tuple[list[tuple[str, Image.Image]], dict[str, Any]]:
    """Build the requested composites from a burst of same-size frames.

    Returns ([(style, image), ...], stats).
    """
    if len(frames) < 2:
        raise ValueError("At least 2 frames are required to build composites.")
    if any(frame.size != frames[0].size for frame in frames):
        raise ValueError("All frames must have the same size")
    unknown = [s for s in styles if s not in COMPOSITE_STYLES]
    if unknown:
        raise ValueError(f"Unknown composite style(s): {unknown}. Supported: {list(COMPOSITE_STYLES)}")

    diffs = _diff_maps(frames)
    max_diff, best_idx = _max_diff_and_index(diffs)
    ratios = [round(_changed_ratio(d), 4) for d in diffs]
    peak_ratio = max(ratios) if ratios else 0.0
    peak_px = max((_changed_pixels(d) for d in diffs), default=0)

    composition_meta: dict[str, Any] = {}
    registered = None
    if any(style in ("reference", "registered_sensitive_outline") for style in styles):
        from .motion import registered_sensitive_outline
        registered, composition_meta = registered_sensitive_outline(frames, reference_index)

    out: list[tuple[str, Image.Image]] = []
    for style in styles:
        if style == "reference":
            img = frames[composition_meta["reference_index"]].convert("RGB")
        elif style == "registered_sensitive_outline":
            img = registered
        elif style == "motion":
            img = composite_motion(frames, max_diff)
        elif style == "trail":
            img = composite_trail(max_diff, best_idx, len(diffs))
        elif style == "energy":
            img = composite_energy(max_diff)
        elif style == "max":
            img = composite_extreme(frames, maximum=True)
        elif style == "min":
            img = composite_extreme(frames, maximum=False)
        elif style == "mean":
            img = composite_mean(frames)
        elif style == "first":
            img = frames[0].convert("RGB")
        else:  # last
            img = frames[-1].convert("RGB")

        if grid is not None:
            img = draw_cell_grid(img, rows=grid[0], cols=grid[1])
        if max_dim and max(img.size) > max_dim:
            ratio = max_dim / float(max(img.size))
            img = img.resize(
                (max(1, int(round(img.width * ratio))), max(1, int(round(img.height * ratio)))),
                Image.Resampling.LANCZOS,
            )
        out.append((style, img))

    stats = {
        "composition": composition_meta,
        "frame_count": len(frames),
        "frame_size": [frames[0].width, frames[0].height],
        "pair_change_ratio": ratios,
        "peak_change_ratio": peak_ratio,
        "peak_changed_pixels": peak_px,
        "verdict": "dynamic" if (
            peak_ratio >= MIN_DYNAMIC_RATIO or peak_px >= MIN_DYNAMIC_PIXELS
            or composition_meta.get("motion_ratio", 0) >= MIN_DYNAMIC_RATIO
            or composition_meta.get("motion_pixels", 0) >= MIN_DYNAMIC_PIXELS
        ) else "static",
    }
    return out, stats


def draw_cell_grid(img: Image.Image, *, rows: int, cols: int) -> Image.Image:
    """Draw an evenly divided rows x cols cell grid with rNcM labels."""
    if rows < 1 or cols < 1:
        return img
    out = img.convert("RGB")
    draw = ImageDraw.Draw(out)
    font = _load_font(11)
    w, h = out.size
    for r in range(1, rows):
        y = int(round(h * r / float(rows)))
        draw.line([(0, y), (w, y)], fill=(0, 255, 255), width=1)
    for c in range(1, cols):
        x = int(round(w * c / float(cols)))
        draw.line([(x, 0), (x, h)], fill=(0, 255, 255), width=1)
    for r in range(rows):
        for c in range(cols):
            cx = int(round(w * (c + 0.5) / float(cols)))
            cy = int(round(h * (r + 0.5) / float(rows)))
            label = f"r{r + 1}c{c + 1}"
            tb = draw.textbbox((0, 0), label, font=font)
            tw, th = tb[2] - tb[0], tb[3] - tb[1]
            draw.rectangle([cx - tw // 2 - 2, cy - th // 2 - 2, cx + tw // 2 + 2, cy + th // 2 + 2], fill=(0, 0, 0))
            draw.text((cx - tw // 2 - tb[0], cy - th // 2 - tb[1]), label, fill=(0, 255, 255), font=font)
    return out


def cell_motion_stats(
    frames: list[Image.Image],
    *,
    rows: int,
    cols: int,
    static_ratio: float = 0.05,
) -> dict[str, Any]:
    """Per-cell motion energy (0..100, normalised to the strongest cell) plus the
    list of cells that stayed static for the whole burst."""
    if rows < 1 or cols < 1:
        raise ValueError("rows and cols must be >= 1")
    diffs = _diff_maps(frames)
    max_diff, _ = _max_diff_and_index(diffs)
    if max_diff.size == (1, 1) and not diffs:
        return {"rows": rows, "cols": cols, "cells": [], "static_cells": []}

    w, h = max_diff.size
    mask = max_diff.point(lambda v: 255 if v > MOTION_THRESHOLD else 0)
    raw: list[float] = []
    labels: list[str] = []
    for r in range(rows):
        for c in range(cols):
            x0 = int(round(w * c / float(cols)))
            y0 = int(round(h * r / float(rows)))
            x1 = max(x0 + 1, int(round(w * (c + 1) / float(cols))))
            y1 = max(y0 + 1, int(round(h * (r + 1) / float(rows))))
            cell = mask.crop((x0, y0, x1, y1))
            hist = cell.histogram()
            total = sum(hist) or 1
            raw.append(hist[255] / float(total))
            labels.append(f"r{r + 1}c{c + 1}")

    peak = max(raw) if raw else 0.0
    energy = [int(round(100.0 * v / peak)) if peak > 0 else 0 for v in raw]
    static = [lbl for lbl, e in zip(labels, energy) if e <= static_ratio * 100.0]
    return {
        "rows": rows,
        "cols": cols,
        "cells": [{"cell": lbl, "energy": e, "active_ratio": round(v, 4)} for lbl, e, v in zip(labels, energy, raw)],
        "static_cells": static,
        "peak_active_ratio": round(peak, 4),
    }
