"""Out-of-band Pillow Set-of-Marks (SoM) PNG annotation renderer (zero DOM mutation)."""

from __future__ import annotations

import io
import math
import os
from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

from . import constants as const
from . import grid_overlay
from . import input_dispatch as inp

parse_grid = grid_overlay.parse_grid


def _load_som_font(size: int = 11) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    font_candidates = (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "C:/Windows/Fonts/arialbd.ttf",
        "C:/Windows/Fonts/segoeui.ttf",
    )
    for fp in font_candidates:
        if os.path.isfile(fp):
            try:
                return ImageFont.truetype(fp, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _rect_overlap_ratio(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = float((ix2 - ix1) * (iy2 - iy1))
    area_a = max(1.0, float((ax2 - ax1) * (ay2 - ay1)))
    return inter / area_a


def parse_crop_zoom(crop: Any, zoom: Any) -> tuple[tuple[float, float, float, float] | str | None, float | None]:
    """Validate optional observe crop (viewport CSS px, or 'canvas' sentinel) and zoom factor."""
    crop_t: tuple[float, float, float, float] | str | None = None
    if isinstance(crop, str):
        token = crop.strip().lower()
        if token not in ("canvas", "auto"):
            raise const.HarnessError(
                "crop must be {x, y, w, h} in viewport CSS px or 'canvas'.", "BAD_REQUEST", 400,
            )
        crop_t = "canvas"
    elif crop is not None:
        if isinstance(crop, dict):
            vals = [crop.get(k) for k in ("x", "y", "w", "h")]
        elif isinstance(crop, (list, tuple)) and len(crop) == 4:
            vals = list(crop)
        else:
            raise const.HarnessError(
                "crop must be {x, y, w, h} in viewport CSS px or 'canvas'.", "BAD_REQUEST", 400,
            )
        try:
            fx, fy, fw, fh = [float(v) for v in vals]
        except (TypeError, ValueError):
            raise const.HarnessError("crop x, y, w, h must be numbers.", "BAD_REQUEST", 400) from None
        if (not all(math.isfinite(v) for v in (fx, fy, fw, fh)) or fw <= 0 or fh <= 0
                or fx < 0 or fy < 0 or fw > 20000 or fh > 20000):
            raise const.HarnessError(
                "crop requires finite x>=0, y>=0, w>0, h>0 in viewport CSS px.", "BAD_REQUEST", 400,
            )
        crop_t = (fx, fy, fw, fh)
    zoom_f = None
    if zoom is not None:
        try:
            zoom_f = float(zoom)
        except (TypeError, ValueError):
            raise const.HarnessError("zoom must be a number between 1 and 5.", "BAD_REQUEST", 400) from None
        if not math.isfinite(zoom_f) or not 1.0 <= zoom_f <= 5.0:
            raise const.HarnessError("zoom must be between 1 and 5.", "BAD_REQUEST", 400)
    return crop_t, zoom_f


def resolve_crop(crop: Any, canvases: list[dict[str, Any]] | None) -> tuple[float, float, float, float] | None:
    """Resolve the 'canvas' sentinel to the largest detected canvas rect (None when absent)."""
    if not isinstance(crop, str):
        return crop
    if not canvases:
        return None
    cv = max(canvases, key=lambda c: float(c.get("w") or 0) * float(c.get("h") or 0))
    try:
        x, y, w, h = float(cv["x"]), float(cv["y"]), float(cv["w"]), float(cv["h"])
    except (KeyError, TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None
    return (x, y, w, h)


_ENHANCE_OPS = ("contrast", "gray", "edges", "sharp", "invert", "vivid", "anomaly")


def parse_enhance(value: Any) -> str | None:
    """Validate optional image enhancement: contrast, gray, edges, sharp, invert, vivid, anomaly (or '+'-joined combos)."""
    if value is None:
        return None
    tokens = [t.strip().lower() for t in str(value).replace(",", "+").split("+") if t.strip()]
    if not tokens:
        return None
    if any(t not in _ENHANCE_OPS for t in tokens):
        raise const.HarnessError(
            "enhance must be one of contrast, gray, edges, sharp, invert, vivid, anomaly "
            "(or '+'-joined, e.g. 'gray+contrast').",
            "BAD_REQUEST", 400,
        )
    return "+".join(dict.fromkeys(tokens))


def apply_enhance(img: Image.Image, spec: str | None) -> Image.Image:
    """Apply a validated enhancement chain (used for faint/low-contrast puzzle crops)."""
    if not spec:
        return img
    out = img.convert("RGB")
    for op in spec.split("+"):
        if op == "contrast":
            out = ImageOps.autocontrast(out, cutoff=1)
        elif op == "gray":
            out = ImageOps.autocontrast(out.convert("L"), cutoff=1).convert("RGB")
        elif op == "sharp":
            out = ImageOps.autocontrast(
                out.filter(ImageFilter.UnsharpMask(radius=2.5, percent=200, threshold=2)), cutoff=1,
            )
        elif op == "edges":
            out = ImageOps.autocontrast(out.convert("L"), cutoff=1).filter(ImageFilter.FIND_EDGES)
            out = ImageOps.autocontrast(out, cutoff=2).convert("RGB")
        elif op == "invert":
            out = ImageOps.invert(out)
        elif op == "vivid":
            # Saturation boost: makes translucent tinted overlays pop out of a busy scene.
            out = ImageOps.autocontrast(ImageEnhance.Color(out).enhance(2.3), cutoff=1)
        elif op == "anomaly":
            # Local high-pass: highlights faint ghost outlines / translucent shapes.
            blur = out.filter(ImageFilter.GaussianBlur(10))
            diff = ImageChops.difference(out, blur)
            r, g, b = diff.split()
            m = ImageChops.lighter(ImageChops.lighter(r, g), b)
            out = ImageOps.autocontrast(m, cutoff=1).convert("RGB")
    return out


def canvas_crop_unready(
    raw_png: bytes,
    crop_css: tuple[float, float, float, float],
    css_w: int,
    css_h: int,
    dpr: float,
) -> bool:
    """True when a sizeable canvas crop looks blank or like a gray loading skeleton."""
    try:
        with Image.open(io.BytesIO(raw_png)) as im:
            rgb = im.convert("RGB")
        raw_w, raw_h = rgb.size
        cx, cy, cw, ch = crop_css
        if css_w <= 0 or css_h <= 0 or raw_w <= 0 or raw_h <= 0 or cw * ch < 60000.0:
            return False
        shot_w, shot_h = inp.compute_shot_css_size(raw_w, raw_h, css_w, css_h, dpr)
        box, _ = _raw_crop_box(crop_css, raw_w, raw_h, shot_w, shot_h)
        sub = rgb.crop(box).resize((48, 48), Image.Resampling.BILINEAR)
        raw = sub.tobytes()
        px = [(raw[i], raw[i + 1], raw[i + 2]) for i in range(0, len(raw), 3)]
        n = len(px)
        lum = [0.299 * r + 0.587 * g + 0.114 * b for r, g, b in px]
        mean_l = sum(lum) / n
        std = math.sqrt(sum((v - mean_l) ** 2 for v in lum) / n)
        pale = sum(1 for r, g, b in px if min(r, g, b) >= 215 and max(r, g, b) - min(r, g, b) <= 25) / n
        colors = {(r // 32, g // 32, b // 32) for r, g, b in px}
        # Flat 2x2 patches on a 32x32 grid: skeletons are mostly featureless.
        grid = rgb.crop(box).resize((32, 32), Image.Resampling.BILINEAR).tobytes()
        lums = [0.299 * grid[i] + 0.587 * grid[i + 1] + 0.114 * grid[i + 2] for i in range(0, len(grid), 3)]
        flat = 0
        for y in range(31):
            row = y * 32
            for x in range(31):
                vals = (lums[row + x], lums[row + x + 1], lums[row + 32 + x], lums[row + 33 + x])
                m = sum(vals) / 4.0
                if sum((v - m) ** 2 for v in vals) / 4.0 < 2.0:
                    flat += 1
        return std < 8.0 or len(colors) <= 12 or pale >= 0.8 or flat >= 0.85 * 31 * 31
    except Exception:
        return False


def _raw_crop_box(crop: tuple[float, float, float, float], raw_w: int, raw_h: int,
                  shot_css_w: float, shot_css_h: float) -> tuple[tuple[int, int, int, int], tuple[float, float, float, float]]:
    sx = raw_w / float(shot_css_w)
    sy = raw_h / float(shot_css_h)
    cx, cy, cw, ch = crop
    bx1 = max(0, min(raw_w - 1, int(round(cx * sx))))
    by1 = max(0, min(raw_h - 1, int(round(cy * sy))))
    bx2 = max(bx1 + 1, min(raw_w, int(round((cx + cw) * sx))))
    by2 = max(by1 + 1, min(raw_h, int(round((cy + ch) * sy))))
    return (bx1, by1, bx2, by2), (bx1 / sx, by1 / sy, (bx2 - bx1) / sx, (by2 - by1) / sy)


def _effective_zoom(box: tuple[int, int, int, int], zoom: float | None) -> float:
    if zoom is not None:
        return float(zoom)
    return min(3.0, max(1.0, 900.0 / float(max(1, box[2] - box[0], box[3] - box[1]))))


def render_out_of_band_som_png(
    raw_png: bytes,
    refs: list[const.InteractiveRef],
    *,
    css_w: int,
    css_h: int,
    dpr: float = 1.0,
    annotate: bool = True,
    max_dim: int = 1344,
    crop: tuple[float, float, float, float] | None = None,
    zoom: float | None = None,
    enhance: str | None = None,
    grid: float | None = None,
) -> tuple[bytes, int, int]:
    """Composite Set-of-Marks `[N]` strictly on local decoded PNG pixels (ZERO DOM injection!).

    Optional `crop` is a viewport CSS-px rect; the annotated image is cropped and
    optionally upscaled by `zoom` (auto up to 3x when omitted) before size limits.
    """
    with Image.open(io.BytesIO(raw_png)) as src_im:
        base = src_im.convert("RGBA")

    raw_w, raw_h = base.size
    if annotate and refs and css_w > 0 and css_h > 0:
        shot_css_w, shot_css_h = inp.compute_shot_css_size(raw_w, raw_h, css_w, css_h, dpr)
        sx = raw_w / float(shot_css_w)
        sy = raw_h / float(shot_css_h)
        overlay = Image.new("RGBA", (raw_w, raw_h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        font = _load_som_font(size=max(10, int(round(11 * min(sx, sy)))))

        placed_tags: list[tuple[int, int, int, int]] = []
        elem_boxes: list[tuple[int, int, int, int]] = []
        for r in refs:
            rx, ry, rw, rh = r.bbox_css
            elem_boxes.append((
                int(round(rx * sx)),
                int(round(ry * sy)),
                int(round((rx + rw) * sx)),
                int(round((ry + rh) * sy)),
            ))

        for idx_pos, r in enumerate(refs):
            bx1, by1, bx2, by2 = elem_boxes[idx_pos]
            bx1 = max(0, min(raw_w - 2, bx1))
            by1 = max(0, min(raw_h - 2, by1))
            bx2 = max(bx1 + 2, min(raw_w - 1, bx2))
            by2 = max(by1 + 2, min(raw_h - 1, by2))

            if r.role in ("textbox", "searchbox", "combobox", "listbox", "slider", "spinbutton"):
                rgb = const.COLOR_INPUT
            elif r.role in ("link", "tab", "option", "treeitem"):
                rgb = const.COLOR_LINK
            else:
                rgb = const.COLOR_BUTTON

            draw.rectangle([bx1, by1, bx2, by2], fill=(*rgb, 18), outline=(*rgb, 215), width=2)

            label_txt = f"{r.index}"
            try:
                tb = draw.textbbox((0, 0), label_txt, font=font)
                tw = (tb[2] - tb[0]) + 8
                th = (tb[3] - tb[1]) + 4
                tx_off = -tb[0] + 4
                ty_off = -tb[1] + 2
            except Exception:
                tw = len(label_txt) * 7 + 8
                th = 15
                tx_off, ty_off = 4, 2

            candidates = [
                (bx1, by1 - th - 1),
                (bx2 - tw, by1 - th - 1),
                (bx1, by2 + 1),
                (bx1 + 1, by1 + 1),
            ]

            best_rect: tuple[int, int, int, int] | None = None
            best_penalty = 1e9
            for cx, cy in candidates:
                rx1 = max(1, min(raw_w - tw - 1, cx))
                ry1 = max(1, min(raw_h - th - 1, cy))
                cand_r = (rx1, ry1, rx1 + tw, ry1 + th)

                clamp_pen = 0.25 if (rx1 != cx or ry1 != cy) else 0.0
                max_tag_ov = max((_rect_overlap_ratio(cand_r, pt) for pt in placed_tags), default=0.0)
                if max_tag_ov <= 0.15 and clamp_pen == 0.0:
                    best_rect = cand_r
                    break
                pen = max_tag_ov + clamp_pen
                if pen < best_penalty:
                    best_penalty = pen
                    best_rect = cand_r

            assert best_rect is not None
            placed_tags.append(best_rect)
            tx1, ty1, tx2, ty2 = best_rect
            draw.rectangle([tx1 - 1, ty1 - 1, tx2 + 1, ty2 + 1], fill=(255, 255, 255, 235))
            draw.rectangle([tx1, ty1, tx2, ty2], fill=(*rgb, 242))
            draw.text((tx1 + tx_off, ty1 + ty_off), label_txt, fill=(255, 255, 255, 255), font=font)

        base = Image.alpha_composite(base, overlay)

    out_img = base.convert("RGB")
    if crop is not None and css_w > 0 and css_h > 0:
        shot_w, shot_h = inp.compute_shot_css_size(raw_w, raw_h, css_w, css_h, dpr)
        box, _ = _raw_crop_box(crop, raw_w, raw_h, shot_w, shot_h)
        out_img = out_img.crop(box)
        eff_zoom = _effective_zoom(box, zoom)
        if abs(eff_zoom - 1.0) > 0.01:
            resample = getattr(Image, "Resampling", Image).LANCZOS
            out_img = out_img.resize(
                (max(1, int(round(out_img.size[0] * eff_zoom))), max(1, int(round(out_img.size[1] * eff_zoom)))),
                resample=resample,
            )
    if enhance:
        out_img = apply_enhance(out_img, enhance)
    if grid:
        shot_w, shot_h = inp.compute_shot_css_size(raw_w, raw_h, css_w or raw_w, css_h or raw_h, dpr)
        if crop is not None and css_w > 0 and css_h > 0:
            gbox, geff = _raw_crop_box(crop, raw_w, raw_h, shot_w, shot_h)
            origin, pps = (geff[0], geff[1]), (raw_w / float(max(1.0, shot_w))) * _effective_zoom(gbox, zoom)
        else:
            origin, pps = (0.0, 0.0), raw_w / float(max(1.0, shot_w))
        out_img = grid_overlay.draw_css_grid(out_img, origin_css=origin, px_per_css=pps, step=grid)
    sent_w, sent_h = out_img.size
    if max_dim and max(sent_w, sent_h) > max_dim:
        ratio = max_dim / float(max(sent_w, sent_h))
        sent_w = max(1, int(round(sent_w * ratio)))
        sent_h = max(1, int(round(sent_h * ratio)))
        resample = getattr(Image, "Resampling", Image).LANCZOS
        out_img = out_img.resize((sent_w, sent_h), resample=resample)

    buf = io.BytesIO()
    out_img.save(buf, format="PNG", optimize=True)
    return buf.getvalue(), sent_w, sent_h


def render_observation_for_session(
    cdp: Any,
    raw_png: bytes,
    raw_w: int,
    raw_h: int,
    refs: list[const.InteractiveRef],
    *,
    annotate: bool,
    crop: tuple[float, float, float, float] | None = None,
    zoom: float | None = None,
    enhance: str | None = None,
    grid: float | None = None,
) -> bytes:
    """Render the observation image, update session geometry, and remember any crop mapping."""
    shot_w, shot_h = inp.compute_shot_css_size(raw_w, raw_h, cdp.css_w, cdp.css_h, cdp.dpr)
    img, sent_w, sent_h = render_out_of_band_som_png(
        raw_png, refs, css_w=cdp.css_w, css_h=cdp.css_h, dpr=cdp.dpr, annotate=annotate,
        crop=crop, zoom=zoom, enhance=enhance, grid=grid,
    )
    cdp.shot_css_w, cdp.shot_css_h = shot_w, shot_h
    cdp.sent_img_w, cdp.sent_img_h = sent_w, sent_h
    cdp.img_crop_css, cdp.img_zoom, cdp.img_is_montage = None, 1.0, False
    cdp.img_enhance = enhance
    cdp.img_grid = grid
    if crop is not None:
        box, eff = _raw_crop_box(crop, raw_w, raw_h, shot_w, shot_h)
        cdp.img_crop_css = eff
        cdp.img_zoom = round(_effective_zoom(box, zoom), 3)
    return img


def crop_hud(cdp: Any) -> str:
    crop = getattr(cdp, "img_crop_css", None)
    enh = getattr(cdp, "img_enhance", None)
    grd = getattr(cdp, "img_grid", None)
    suffix = f" enhance={enh}" if enh else ""
    if grd:
        suffix += f" grid={grd:g}"
    if not crop:
        return suffix
    x, y, w, h = crop
    z = float(getattr(cdp, "img_zoom", 1.0) or 1.0)
    return f" crop_css=({x:.0f},{y:.0f} {w:.0f}x{h:.0f}) zoom={z:g}{suffix} [image_px maps inside this crop rect]"
