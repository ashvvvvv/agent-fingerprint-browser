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
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
from fp_harness_pkg import tiles as tilelib  # noqa: E402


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
    ap.add_argument("--max-tiles", type=int, default=16)
    ap.add_argument("--cell", type=int, default=220)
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
        tiles = tilelib.grid_tiles(region_i, rows, cols)
        montage_cols = args.cols or cols
    else:
        tiles = tilelib.detect_tiles(im, region_i, threshold=args.threshold,
                                     min_area_pct=args.min_area, max_tiles=max(1, args.max_tiles))
        montage_cols = args.cols or min(4, max(1, len(tiles)))

    out_path = Path(args.out) if args.out else src.with_name(src.stem + "_montage.png")
    if tiles:
        montage, tiles_info = tilelib.build_montage_image(
            im, tiles, map_rect=map_rect, cell=max(64, args.cell), cols=max(1, montage_cols),
        )
        montage.save(out_path, format="PNG")
        print(f"MONTAGE {out_path} tiles={len(tiles)} mode={mode}")
    else:
        tiles_info = []
        print("NO TILES DETECTED; try --grid ROWSxCOLS or lower --min-area / --threshold", file=sys.stderr)
    mx, my, mw, mh = map_rect
    result = {
        "image": str(src),
        "image_size": [img_w, img_h],
        "mode": mode,
        "region": [rx, ry, rw, rh],
        "map": [mx, my, mw, mh],
        "montage": str(out_path) if tiles else "",
        "count": len(tiles),
        "tiles": tiles_info,
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if tiles else 1


if __name__ == "__main__":
    raise SystemExit(main())
