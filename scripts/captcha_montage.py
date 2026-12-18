#!/usr/bin/env python3
"""Build a labeled, enlarged montage of CAPTCHA-like tiles from an observation screenshot.

Modes:
  --grid ROWSxCOLS   split the region into equal cells (deterministic)
  default            auto-detect foreground clusters by connected components

Each tile is labeled `#N` with its viewport CSS center (computed from --css-w/--css-h
or --map x0,y0,w,h). Pure Pillow, no network, no browser access.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import deque
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont


def _font(size: int = 14):
    for fp in ("C:/Windows/Fonts/arialbd.ttf", "C:/Windows/Fonts/segoeui.ttf",
               "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(fp, size=size)
        except Exception:
            continue
    return ImageFont.load_default()


def _parse_rect(text: str, name: str) -> tuple[float, float, float, float]:
    parts = [p for p in text.replace(" ", "").split(",") if p]
    if len(parts) != 4:
        raise SystemExit(f"{name} must be x,y,w,h")
    try:
        x, y, w, h = [float(v) for v in parts]
    except ValueError:
        raise SystemExit(f"{name} must contain numbers")
    if w <= 0 or h <= 0:
        raise SystemExit(f"{name} needs positive w,h")
    return x, y, w, h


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
    chans = [[s[i] for s in samples] for i in range(3)]
    med = []
    for vals in chans:
        vals.sort()
        med.append(vals[len(vals) // 2])
    return med[0], med[1], med[2]


def _components(mask: Image.Image, *, min_area: float, max_area: float) -> list[tuple[int, int, int, int, int]]:
    """Connected components on a small binary mask; returns (x1,y1,x2,y2,area) in mask px."""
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
            out.append((x1, y1, x2 + 1, y2 + 1, area))
    return out


def _auto_tiles(im: Image.Image, region: tuple[int, int, int, int], *, threshold: int,
                min_area_pct: float, max_tiles: int) -> list[tuple[int, int, int, int]]:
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
    tiles = []
    for x1, y1, x2, y2, _ in comps:
        ax1 = rx + int(x1 / scale)
        ay1 = ry + int(y1 / scale)
        ax2 = rx + int(x2 / scale)
        ay2 = ry + int(y2 / scale)
        tiles.append((ax1, ay1, ax2, ay2))
    if not tiles:
        return []
    heights = sorted(t[3] - t[1] for t in tiles)
    row_h = max(20, heights[len(heights) // 2])
    tiles.sort(key=lambda t: (int(((t[1] + t[3]) / 2) // max(24, row_h * 0.55)), t[0]))
    return tiles[:max_tiles]


def _grid_tiles(region: tuple[int, int, int, int], rows: int, cols: int) -> list[tuple[int, int, int, int]]:
    rx, ry, rw, rh = region
    tiles = []
    for r in range(rows):
        for c in range(cols):
            x1 = rx + int(round(rw * c / cols))
            x2 = rx + int(round(rw * (c + 1) / cols))
            y1 = ry + int(round(rh * r / rows))
            y2 = ry + int(round(rh * (r + 1) / rows))
            tiles.append((x1, y1, x2, y2))
    return tiles


def build_montage(im: Image.Image, tiles: list[tuple[int, int, int, int]], *, cell: int, cols: int,
                  map_rect: tuple[float, float, float, float], font) -> Image.Image:
    img_w, img_h = im.size
    mx, my, mw, mh = map_rect
    pad = 8
    label_h = 22
    rows = max(1, (len(tiles) + cols - 1) // cols)
    canvas = Image.new("RGB", (cols * (cell + pad) + pad, rows * (cell + label_h + pad) + pad), (24, 24, 28))
    draw = ImageDraw.Draw(canvas)
    for i, (x1, y1, x2, y2) in enumerate(tiles):
        r, c = divmod(i, cols)
        ox = pad + c * (cell + pad)
        oy = pad + r * (cell + label_h + pad)
        tile = im.crop((x1, y1, x2, y2)).convert("RGB")
        tw, th = tile.size
        if tw > 0 and th > 0:
            scale = min(cell / float(tw), cell / float(th))
            tile = tile.resize((max(1, int(tw * scale)), max(1, int(th * scale))),
                               Image.Resampling.LANCZOS if hasattr(Image, "Resampling") else Image.LANCZOS)
            canvas.paste(tile, (ox + (cell - tile.size[0]) // 2, oy + (cell - tile.size[1]) // 2))
        cx_img, cy_img = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        css_x = mx + (cx_img / float(img_w)) * mw
        css_y = my + (cy_img / float(img_h)) * mh
        draw.rectangle([ox, oy + cell, ox + cell, oy + cell + label_h], fill=(16, 16, 20))
        draw.text((ox + 6, oy + cell + 3), f"#{i + 1}  css=({css_x:.0f},{css_y:.0f})", fill=(255, 255, 255), font=font)
    return canvas


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--image", required=True)
    ap.add_argument("--out", default="")
    ap.add_argument("--grid", default="", help="ROWSxCOLS equal cells")
    ap.add_argument("--region", default="", help="x,y,w,h in image px (default full image)")
    ap.add_argument("--css-w", type=float, default=0.0)
    ap.add_argument("--css-h", type=float, default=0.0)
    ap.add_argument("--map", dest="map_rect", default="", help="CSS rect x0,y0,w,h covered by the image")
    ap.add_argument("--threshold", type=int, default=32)
    ap.add_argument("--min-area", type=float, default=1.0, help="min cluster area %% of region")
    ap.add_argument("--max-tiles", type=int, default=12)
    ap.add_argument("--cell", type=int, default=240)
    ap.add_argument("--cols", type=int, default=0)
    args = ap.parse_args(argv)

    src = Path(args.image)
    if not src.is_file():
        print(f"ERROR image not found: {src}", file=sys.stderr)
        return 2
    im = Image.open(src).convert("RGB")
    img_w, img_h = im.size
    region = _parse_rect(args.region, "--region") if args.region else (0.0, 0.0, float(img_w), float(img_h))
    rx, ry, rw, rh = [int(round(v)) for v in region]
    rx = max(0, min(img_w - 1, rx)); ry = max(0, min(img_h - 1, ry))
    rw = max(1, min(img_w - rx, rw)); rh = max(1, min(img_h - ry, rh))
    region_i = (rx, ry, rw, rh)

    if args.map_rect:
        map_rect = _parse_rect(args.map_rect, "--map")
    elif args.css_w > 0 and args.css_h > 0:
        map_rect = (0.0, 0.0, args.css_w, args.css_h)
    else:
        map_rect = (0.0, 0.0, float(img_w), float(img_h))

    mode = "grid" if args.grid else "auto"
    if args.grid:
        try:
            rows_s, cols_s = args.grid.lower().split("x", 1)
            rows, cols = int(rows_s), int(cols_s)
            if rows < 1 or cols < 1 or rows * cols > 36:
                raise ValueError
        except Exception:
            print("ERROR --grid must look like 3x3 (1..36 cells)", file=sys.stderr)
            return 2
        tiles = _grid_tiles(region_i, rows, cols)
        montage_cols = args.cols or cols
    else:
        tiles = _auto_tiles(im, region_i, threshold=args.threshold, min_area_pct=args.min_area,
                            max_tiles=max(1, args.max_tiles))
        montage_cols = args.cols or min(4, max(1, len(tiles)))

    out_path = Path(args.out) if args.out else src.with_name(src.stem + "_montage.png")
    font = _font(14)
    if tiles:
        montage = build_montage(im, tiles, cell=max(64, args.cell), cols=max(1, montage_cols),
                                map_rect=map_rect, font=font)
        montage.save(out_path, format="PNG")
    mx, my, mw, mh = map_rect
    result = {
        "image": str(src),
        "image_size": [img_w, img_h],
        "mode": mode,
        "region": [rx, ry, rw, rh],
        "map": [mx, my, mw, mh],
        "montage": str(out_path) if tiles else "",
        "count": len(tiles),
        "tiles": [],
    }
    for i, (x1, y1, x2, y2) in enumerate(tiles):
        cx_img, cy_img = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        result["tiles"].append({
            "index": i + 1, "x": x1, "y": y1, "w": x2 - x1, "h": y2 - y1,
            "css_cx": round(mx + (cx_img / float(img_w)) * mw, 1),
            "css_cy": round(my + (cy_img / float(img_h)) * mh, 1),
        })
    if tiles:
        print(f"MONTAGE {out_path} tiles={len(tiles)} mode={mode}")
    else:
        print("NO TILES DETECTED; try --grid ROWSxCOLS or lower --min-area / --threshold", file=sys.stderr)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if tiles else 1


if __name__ == "__main__":
    raise SystemExit(main())
