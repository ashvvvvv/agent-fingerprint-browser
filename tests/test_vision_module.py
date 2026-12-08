"""Offline self-test for fp_harness_pkg.vision (no browser, no CDP).

Run directly:  python tests/test_vision_module.py
Or with pytest: python -m pytest tests/test_vision_module.py
"""

from __future__ import annotations

import sys
from pathlib import Path

_MCP_DIR = Path(__file__).resolve().parent.parent / "mcp"
if str(_MCP_DIR) not in sys.path:
    sys.path.insert(0, str(_MCP_DIR))

from PIL import Image, ImageDraw  # noqa: E402

from fp_harness_pkg import vision  # noqa: E402

GRID_COLOR = (255, 235, 59)


def _static_background(w: int = 300, h: int = 300) -> Image.Image:
    img = Image.new("RGB", (w, h), (18, 20, 26))
    draw = ImageDraw.Draw(img)
    for i in range(0, w, 25):
        draw.line([(i, 0), (i, h)], fill=(30, 34, 44))
    return img


def _burst_with_moving_cell(rows: int = 3, cols: int = 3, frames: int = 8) -> list[Image.Image]:
    """A bright square drifting inside cell r1c1; every other cell never changes."""
    out: list[Image.Image] = []
    w = h = 300
    cell_w = w / cols
    cell_h = h / rows
    for i in range(frames):
        img = _static_background(w, h)
        draw = ImageDraw.Draw(img)
        x = int(cell_w * 0.15 + (cell_w * 0.6) * i / max(1, frames - 1))
        y = int(cell_h * 0.3)
        draw.rectangle([x, y, x + 18, y + 18], fill=(240, 240, 240))
        out.append(img)
    return out


def test_auto_grid_step():
    assert vision.auto_grid_step(300) == 50
    assert vision.auto_grid_step(60) == 10
    assert vision.auto_grid_step(0) == 0


def test_render_region_geometry():
    frame = _static_background(400, 300)
    img, info = vision.render_region(frame, region=(100, 50, 200, 100), zoom=2.0, grid_step=25)
    assert info["region_px"] == [100, 50, 200, 100]
    assert info["zoom"] == 2.0
    assert info["grid_step"] == 25
    assert info["output_size"] == [400, 200]
    assert img.size == (400, 200)


def test_grid_labels_use_absolute_coordinates():
    frame = _static_background(500, 400)
    img, _ = vision.render_region(frame, region=(130, 70, 300, 200), zoom=1.0, grid_step=100)
    px = img.load()
    # absolute label 200 -> output x = 200 - 130 = 70
    assert px[70, 100] == GRID_COLOR
    # absolute label 300 -> output x = 300 - 130 = 170
    assert px[170, 100] == GRID_COLOR
    # output x = 100 would be a line only if labels were crop-local (100); absolute label is 230
    assert px[100, 100] != GRID_COLOR
    # absolute label 200 on the y axis -> output y = 200 - 70 = 130
    assert px[100, 130] == GRID_COLOR
    # output y = 100 would be crop-local 100; absolute label is 170
    assert px[100, 100] != GRID_COLOR


def test_render_region_full_frame_and_cap():
    frame = _static_background(400, 300)
    img, info = vision.render_region(frame, zoom=1.0, grid_step=0)
    assert info["region_px"] == [0, 0, 400, 300]
    assert info["grid_step"] == 0
    assert img.size == (400, 300)

    capped, cinfo = vision.render_region(frame, region=(0, 0, 400, 300), zoom=4.0, max_dim=400)
    assert cinfo["output_capped"] is True
    assert max(capped.size) == 400


def test_all_composite_styles_build():
    frames = _burst_with_moving_cell()
    built, stats = vision.render_composites(frames, list(vision.COMPOSITE_STYLES))
    assert [s for s, _ in built] == list(vision.COMPOSITE_STYLES)
    for style, im in built:
        assert im.size == (300, 300), style
    assert stats["verdict"] == "dynamic"
    assert stats["frame_count"] == len(frames)
    assert len(stats["pair_change_ratio"]) == len(frames) - 1


def test_static_burst_verdict():
    frames = [_static_background(200, 200) for _ in range(5)]
    _, stats = vision.render_composites(frames, ["motion", "energy"])
    assert stats["verdict"] == "static"
    assert stats["peak_change_ratio"] == 0.0


def test_motion_composite_only_touches_moving_cell():
    frames = _burst_with_moving_cell()
    built, _ = vision.render_composites(frames, ["motion"])
    motion = dict(built)["motion"]
    px = motion.load()
    magenta = (255, 0, 255)
    assert px[20, 40] == magenta          # inside r1c1 where the square travelled
    assert px[250, 250] != magenta        # bottom-right cell never changed


def test_cell_motion_stats():
    frames = _burst_with_moving_cell()
    stats = vision.cell_motion_stats(frames, rows=3, cols=3)
    energies = {c["cell"]: c["energy"] for c in stats["cells"]}
    assert energies["r1c1"] == 100
    assert stats["static_cells"], "expected static cells to be reported"
    assert "r1c1" not in stats["static_cells"]
    for cell in stats["static_cells"]:
        assert energies[cell] <= 5


def test_cell_grid_labels():
    img = vision.draw_cell_grid(_static_background(300, 300), rows=3, cols=3)
    assert img.size == (300, 300)
    px = img.load()
    assert px[100, 150] == (0, 255, 255)   # vertical divider at x=100
    assert px[150, 100] == (0, 255, 255)   # horizontal divider at y=100


def test_unknown_style_and_frame_count():
    frames = _burst_with_moving_cell(frames=3)
    try:
        vision.render_composites(frames, ["nope"])
    except ValueError as exc:
        assert "nope" in str(exc)
    else:
        raise AssertionError("unknown style must raise")

    try:
        vision.render_composites(frames[:1], ["motion"])
    except ValueError:
        pass
    else:
        raise AssertionError("single frame must raise")


def _run_all() -> None:
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_") or not callable(fn):
            continue
        try:
            fn()
            print(f"PASS {name}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"FAIL {name}: {type(exc).__name__}: {exc}")
    print(f"\n{'ALL PASSED' if failures == 0 else str(failures) + ' FAILED'}")
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    _run_all()
