"""Golden archive equivalence and browser frame integration regressions."""
from __future__ import annotations
import asyncio
import base64
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import numpy as np
from PIL import Image, ImageDraw
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
from fp_harness_pkg import vision
from fp_harness_pkg.harness import BrowserHarnessCore
from fp_harness_pkg.motion import registered_sensitive_outline
from fp_browser_mcp import TOOLS_SPEC

FIXTURES = Path(__file__).parent / "fixtures" / "motion-compression"


@pytest.mark.parametrize("case", ["camera_crowded-1", "low_contrast-1"])
def test_archived_examples_are_pixel_identical(case):
    folder = FIXTURES / case
    config = json.loads((folder / "example.json").read_text(encoding="utf-8"))
    frames = [vision.decode_png(path.read_bytes()) for path in sorted((folder / "frames").glob("*.png"))]
    before = [frame.tobytes() for frame in frames]
    built, stats = vision.render_composites(
        frames, list(vision.DEFAULT_COMPOSITES), reference_index=config["reference_index"], max_dim=0,
    )
    for (style, image), expected_name in zip(built, ["reference.png", "composite.png"]):
        expected = vision.decode_png((folder / "expected" / expected_name).read_bytes())
        assert image.size == expected.size
        assert image.tobytes() == expected.tobytes(), style
    assert [frame.tobytes() for frame in frames] == before
    assert stats["composition"]["reference_index"] == config["reference_index"]
    assert stats["composition"]["time_order_encoded"] is False


@pytest.mark.parametrize("size", [(320, 180), (973, 421), (163, 97), (8, 6)])
def test_arbitrary_sizes_preserve_static_pixels(size):
    frame = Image.new("RGB", size, (203, 211, 217))
    ImageDraw.Draw(frame).rectangle((0, 0, size[0] // 3, size[1] // 3), fill=(17, 23, 31))
    result, metadata = registered_sensitive_outline([frame.copy() for _ in range(3)])
    assert result.size == size
    assert result.tobytes() == frame.tobytes()
    assert 0 <= metadata["reference_index"] < 3


def test_low_contrast_motion_keeps_original_colors_and_reference():
    frames = []
    for x in (20, 60, 100, 140):
        frame = Image.new("RGB", (220, 100), (229, 229, 229))
        ImageDraw.Draw(frame).rectangle((x, 30, x + 18, 50), fill=(236, 207, 211))
        frames.append(frame)
    built, stats = vision.render_composites(frames, list(vision.DEFAULT_COMPOSITES), reference_index=2)
    reference, composite = [image for _, image in built]
    assert reference.tobytes() == frames[2].tobytes()
    assert composite.getpixel((20, 30)) == (236, 207, 211)
    assert composite.getpixel((140, 30)) == (236, 207, 211)
    assert composite.getpixel((210, 90)) == (229, 229, 229)
    assert stats["verdict"] == "dynamic"
    assert stats["composition"]["motion_pixels"] > 0


@pytest.mark.parametrize("index", [-1, 3, True, 1.5])
def test_invalid_reference_indices(index):
    frame = Image.new("RGB", (40, 30))
    with pytest.raises(ValueError, match="reference_index"):
        registered_sensitive_outline([frame] * 3, index)


def test_different_sizes_are_rejected():
    with pytest.raises(ValueError, match="same"):
        vision.render_composites([Image.new("RGB", (40, 30)), Image.new("RGB", (41, 30))], list(vision.DEFAULT_COMPOSITES))


def test_default_output_pair_and_legacy_styles():
    specification = next(tool for tool in TOOLS_SPEC if tool["name"] == "fp_frames")
    properties = specification["inputSchema"]["properties"]
    assert properties["composites"]["default"] == list(BrowserHarnessCore.DEFAULT_COMPOSITES)
    assert properties["count"]["default"] == 16
    assert "trail" in properties["composites"]["items"]["enum"]
    frame = Image.new("RGB", (50, 40), (30, 35, 40))
    assert vision.cell_motion_stats([frame, frame], rows=2, cols=2)["static_cells"] == ["r1c1", "r1c2", "r2c1", "r2c2"]


def test_frames_normalizes_dpr_and_clamps_region():
    async def run():
        full = Image.new("RGB", (100, 60), (203, 211, 217))
        requests = []
        class Session:
            active_session_id = "local"
            active_target_id = "page"
            css_w, css_h, shot_css_w, shot_css_h, dpr = 200, 120, 200, 120, 2
            async def send(self, method, params, **kwargs):
                assert method == "Page.captureScreenshot"
                requests.append(params)
                raw = vision.encode_png(Image.new("RGB", (160, 96), (203, 211, 217)))
                return {"data": base64.b64encode(raw).decode("ascii")}
        session = Session()
        core = object.__new__(BrowserHarnessCore)
        core._op_lock_for = lambda _: asyncio.Lock()
        async def get_session(_):
            return session, None
        async def capture(_):
            return vision.encode_png(full), 100, 60, {"cssVisualViewport": {"pageX": 3, "pageY": 7}}
        core._get_exclusive_session = get_session
        core._capture_full_frame = capture
        text, images, metadata = await core.frames(
            "env-01", count=3, interval_ms=20,
            region={"x": 10, "y": 6, "w": 40, "h": 24}, reference_index=1,
        )
        assert len(requests) == 2
        assert requests[0]["clip"] == {"x": 23., "y": 19., "width": 80., "height": 48., "scale": 1.}
        assert len(images) == 2
        assert metadata["captured"] == 3
        assert metadata["reference_index"] == 1
        assert metadata["output_size"] == [40, 24]
        assert all(vision.decode_png(png).size == (40, 24) for _, png in images)
        assert "do not encode time order" in text
    asyncio.run(run())
