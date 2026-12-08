"""Out-of-band Pillow Set-of-Marks (SoM) PNG annotation renderer (zero DOM mutation)."""

from __future__ import annotations

import io
import os

from PIL import Image, ImageDraw, ImageFont

from . import constants as const
from . import input_dispatch as inp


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


def render_out_of_band_som_png(
    raw_png: bytes,
    refs: list[const.InteractiveRef],
    *,
    css_w: int,
    css_h: int,
    dpr: float = 1.0,
    annotate: bool = True,
    max_dim: int = 1344,
) -> tuple[bytes, int, int]:
    """Composite Set-of-Marks `[N]` strictly on local decoded PNG pixels (ZERO DOM injection!)."""
    with Image.open(io.BytesIO(raw_png)) as src_im:
        if not annotate and (not max_dim or max(src_im.size) <= max_dim):
            return raw_png, *src_im.size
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
    sent_w, sent_h = out_img.size
    if max_dim and max(sent_w, sent_h) > max_dim:
        ratio = max_dim / float(max(sent_w, sent_h))
        sent_w = max(1, int(round(sent_w * ratio)))
        sent_h = max(1, int(round(sent_h * ratio)))
        resample = getattr(Image, "Resampling", Image).LANCZOS
        out_img = out_img.resize((sent_w, sent_h), resample=resample)

    buf = io.BytesIO()
    # PNG stays lossless; level 3 avoids expensive compression on each observation.
    out_img.save(buf, format="PNG", compress_level=3)
    return buf.getvalue(), sent_w, sent_h
