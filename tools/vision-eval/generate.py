"""Controlled dynamic-puzzle generator for choosing fp_frames default composites.

Builds a handful of animated puzzles with KNOWN answers as frame bursts, then renders
every composite style (plus a couple of two-style combinations) so the model's reading
accuracy can be measured per style.

Run:  python tools/vision-eval/generate.py
Out:  tools/vision-eval/out/<puzzle>/<style>.png  +  out/manifest.json
"""

from __future__ import annotations

import json
import random
import sys
from pathlib import Path

from PIL import Image, ImageDraw

_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_ROOT / "mcp"))

from fp_harness_pkg import vision  # noqa: E402

OUT = Path(__file__).resolve().parent / "out"
SIZE = 300
CELLS = 3
FRAMES = 12
STYLES = list(vision.COMPOSITE_STYLES)
COMBOS = [("motion", "trail"), ("motion", "energy")]


def background(seed: int) -> Image.Image:
    rng = random.Random(seed)
    img = Image.new("RGB", (SIZE, SIZE), (14, 16, 24))
    draw = ImageDraw.Draw(img)
    for _ in range(140):
        x, y = rng.randrange(SIZE), rng.randrange(SIZE)
        r = rng.choice((0, 0, 1))
        shade = rng.randrange(60, 170)
        draw.ellipse([x - r, y - r, x + r, y + r], fill=(shade, shade, shade + 20))
    return img


def cell_box(row: int, col: int) -> tuple[int, int, int, int]:
    cw = SIZE / CELLS
    ch = SIZE / CELLS
    x0 = int(col * cw)
    y0 = int(row * ch)
    return x0, y0, int(x0 + cw), int(y0 + ch)


def draw_blob(draw: ImageDraw.ImageDraw, cx: float, cy: float, radius: int = 12,
              fill: tuple[int, int, int] = (245, 245, 245)) -> None:
    draw.ellipse([cx - radius, cy - radius, cx + radius, cy + radius], outline=fill, width=3)


def _cell_center(row: int, col: int) -> tuple[float, float]:
    x0, y0, x1, y1 = cell_box(row, col)
    return (x0 + x1) / 2.0, (y0 + y1) / 2.0


def puzzle_moving_cell() -> tuple[list[Image.Image], dict]:
    """Only cell r2c3 contains a moving object."""
    frames = []
    for i in range(FRAMES):
        img = background(11)
        d = ImageDraw.Draw(img)
        for (r, c) in [(0, 0), (0, 1), (1, 0), (1, 1), (2, 0), (2, 1), (0, 2), (2, 2)]:
            cx, cy = _cell_center(r, c)
            draw_blob(d, cx, cy)
        cx, cy = _cell_center(1, 2)
        x0, _, x1, _ = cell_box(1, 2)
        travel = x1 - x0 - 40
        draw_blob(d, x0 + 20 + travel * i / (FRAMES - 1), cy, fill=(255, 210, 90))
        frames.append(img)
    return frames, {
        "question": "Which cell contains a moving object? Answer with rNcM.",
        "answer": "r2c3",
    }


def puzzle_static_cell() -> tuple[list[Image.Image], dict]:
    """Every cell's object moves except r3c1."""
    frames = []
    moving = [(0, 0), (0, 1), (0, 2), (1, 0), (1, 1), (1, 2), (2, 1), (2, 2)]
    for i in range(FRAMES):
        img = background(23)
        d = ImageDraw.Draw(img)
        for (r, c) in moving:
            cx, cy = _cell_center(r, c)
            x0, _, x1, _ = cell_box(r, c)
            travel = x1 - x0 - 40
            draw_blob(d, x0 + 20 + travel * i / (FRAMES - 1), cy)
        cx, cy = _cell_center(2, 0)
        draw_blob(d, cx, cy, fill=(120, 220, 255))
        frames.append(img)
    return frames, {
        "question": "Which cell's object never moves at all? Answer with rNcM.",
        "answer": "r3c1",
    }


def puzzle_jump_height() -> tuple[list[Image.Image], dict]:
    """Three objects bounce with different amplitudes; r1c2 jumps highest."""
    frames = []
    amps = {(0, 0): 12, (0, 1): 34, (0, 2): 20}
    for i in range(FRAMES):
        img = background(37)
        d = ImageDraw.Draw(img)
        for (r, c), amp in amps.items():
            cx, cy = _cell_center(r, c)
            phase = (i / (FRAMES - 1)) * 2.0
            offset = amp * abs(((phase * 2.0) % 2.0) - 1.0)
            draw_blob(d, cx, cy + 20 - offset)
        frames.append(img)
    return frames, {
        "question": "Which cell contains the object that jumps the highest? Answer with rNcM.",
        "answer": "r1c2",
    }


def puzzle_direction() -> tuple[list[Image.Image], dict]:
    """r2c1 moves left to right, r2c3 moves right to left."""
    frames = []
    for i in range(FRAMES):
        img = background(53)
        d = ImageDraw.Draw(img)
        for (r, c, forward) in [(1, 0, True), (1, 2, False)]:
            x0, _, x1, _ = cell_box(r, c)
            cy = _cell_center(r, c)[1]
            travel = x1 - x0 - 40
            t = i / (FRAMES - 1)
            x = x0 + 20 + (travel * t if forward else travel * (1 - t))
            draw_blob(d, x, cy)
        frames.append(img)
    return frames, {
        "question": "In which cell does the object move from left to right? Answer with rNcM.",
        "answer": "r2c1",
    }


PUZZLES = {
    "moving_cell": puzzle_moving_cell,
    "static_cell": puzzle_static_cell,
    "jump_height": puzzle_jump_height,
    "direction": puzzle_direction,
}


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    manifest = {"size": SIZE, "cells": CELLS, "frames": FRAMES, "puzzles": {}}

    for name, builder in PUZZLES.items():
        frames, qa = builder()
        pdir = OUT / name
        pdir.mkdir(parents=True, exist_ok=True)

        built, stats = vision.render_composites(frames, STYLES, grid=(CELLS, CELLS))
        files = {}
        for style, img in built:
            fp = pdir / f"{style}.png"
            img.save(fp)
            files[style] = {"path": str(fp.relative_to(OUT)).replace("\\", "/"), "bytes": fp.stat().st_size}

        combo_files = {}
        for combo in COMBOS:
            built_c, _ = vision.render_composites(frames, list(combo), grid=(CELLS, CELLS))
            label = "+".join(combo)
            for style, img in built_c:
                fp = pdir / f"combo_{style}.png"
                img.save(fp)
                combo_files.setdefault(label, []).append({
                    "style": style,
                    "path": str(fp.relative_to(OUT)).replace("\\", "/"),
                    "bytes": fp.stat().st_size,
                })

        cell_stats = vision.cell_motion_stats(frames, rows=CELLS, cols=CELLS)
        manifest["puzzles"][name] = {
            "question": qa["question"],
            "answer": qa["answer"],
            "stats": stats,
            "cell_motion": cell_stats,
            "single_styles": files,
            "combos": combo_files,
        }
        print(f"{name}: verdict={stats['verdict']} peak_px={stats['peak_changed_pixels']} "
              f"static_cells={cell_stats['static_cells']}")

    (OUT / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nmanifest -> {OUT / 'manifest.json'}")


if __name__ == "__main__":
    main()
