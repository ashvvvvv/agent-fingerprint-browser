"""Built-in tile montage in fp_observe/fp_act, post_wait_ms and montage coordinate guard."""
import asyncio
import base64
import io
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw

from fp_harness_pkg import action_target, constants, harness, observation
from fp_harness_pkg import input_dispatch as inp
from fp_harness_pkg import tiles
from test_checked_batches import fixture_page


def _board_png(w=400, h=300, boxes=None):
    im = Image.new("RGB", (w, h), (236, 236, 236))
    d = ImageDraw.Draw(im)
    boxes = boxes or [(20, 20, 80, 60), (120, 20, 180, 60), (220, 20, 280, 60), (320, 20, 380, 60),
                      (20, 150, 80, 190), (120, 150, 180, 190), (220, 150, 280, 190)]
    colors = [(200, 40, 40), (40, 120, 200), (40, 160, 80), (210, 160, 30),
              (150, 60, 180), (220, 110, 40), (60, 60, 70)]
    for i, box in enumerate(boxes):
        d.rectangle(box, fill=colors[i % len(colors)])
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_parse_montage_spec():
    assert tiles.parse_montage_spec(None) is None
    assert tiles.parse_montage_spec("auto") == {"mode": "auto", "rows": 0, "cols": 0}
    assert tiles.parse_montage_spec("4x4") == {"mode": "grid", "rows": 4, "cols": 4}
    assert tiles.parse_montage_spec({"grid": "3x2"}) == {"mode": "grid", "rows": 3, "cols": 2}
    for bad in ("", "0x3", "9x9", "4x9", "foo"):
        with pytest.raises(constants.HarnessError) as err:
            tiles.parse_montage_spec(bad)
        assert err.value.error_code == "BAD_REQUEST"


def _mock_page(png, w, h):
    page = fixture_page("Fixture")
    page.css_w, page.css_h, page.dpr = w, h, 1.0

    async def send(method, *args, **kwargs):
        if method == "Page.getLayoutMetrics":
            return {"cssVisualViewport": {"pageX": 0, "pageY": 0, "clientWidth": w, "clientHeight": h},
                    "cssLayoutViewport": {"pageX": 0, "pageY": 0, "clientWidth": w, "clientHeight": h}}
        if method == "Page.captureScreenshot":
            return {"data": base64.b64encode(png).decode()}
        return {}

    page.send = AsyncMock(side_effect=send)
    return page


def test_observe_returns_grid_montage_with_hud_coords(monkeypatch):
    core = harness.BrowserHarnessCore()
    page = _mock_page(_board_png(200, 100, [(10, 10, 60, 40), (110, 10, 160, 40), (10, 55, 60, 90), (110, 55, 160, 90)]), 200, 100)
    monkeypatch.setattr(observation, "_extract_candidates_from_snapshot", lambda *a, **k: ([], {}, 5))
    lease = constants.LeaseRecord("env-01", "exclusive", "lease", "tester", 90, "", "", 0)
    text, img, meta = asyncio.run(core._capture_once_on_session(
        page, lease=lease, env_meta=None, mode="som", full_ax=False, max_elements=10,
        crop=(0.0, 0.0, 200.0, 100.0), montage="2x2",
    ))
    assert img is not None and Image.open(io.BytesIO(img)).size == (464, 508)
    assert "[MONTAGE: 2x2 tiles=4" in text
    assert "#1 (50,25)" in text and "#4 (150,75)" in text
    assert meta["montage"]["tiles"][0]["css_cx"] == 50.0 and meta["montage"]["tiles"][0]["css_cy"] == 25.0
    assert page.img_is_montage is True and page.sent_img_w == 464
    with pytest.raises(constants.CoordValidationError):
        inp.convert_tier3_coords(10, 10, "image_px", css_w=200, css_h=100, sent_img_w=464, sent_img_h=508,
                                 dpr=1.0, img_is_montage=True)
    with pytest.raises(constants.CoordValidationError):
        asyncio.run(action_target.resolve(page, {"type": "click", "x": 10, "y": 10, "coord_space": "image_px"}))
    # viewport_css clicks keep working after a montage observation.
    qx, qy, _ = asyncio.run(action_target.resolve(page, {"type": "click", "x": 50, "y": 25, "coord_space": "viewport_css"}))
    assert (qx, qy) == (50, 25)


def test_observe_auto_montage_uses_canvas_region(monkeypatch):
    core = harness.BrowserHarnessCore()
    page = _mock_page(_board_png(400, 300), 400, 300)

    def extract(snap, ax, **kw):
        kw["canvas_out"].extend([{"x": 20.0, "y": 20.0, "w": 380.0, "h": 200.0,
                                  "visible": [20.0, 20.0, 380.0, 200.0], "in_subframe": True}])
        return [], {}, 5

    monkeypatch.setattr(observation, "_extract_candidates_from_snapshot", extract)
    lease = constants.LeaseRecord("env-01", "exclusive", "lease", "tester", 90, "", "", 0)
    text, img, meta = asyncio.run(core._capture_once_on_session(
        page, lease=lease, env_meta=None, mode="som", full_ax=False, max_elements=10, montage="auto",
    ))
    assert img is not None
    assert "[CANVAS: x=20 y=20 w=380 h=200 iframe]" in text
    assert meta["montage"]["mode"] == "auto" and len(meta["montage"]["tiles"]) == 7
    assert "[MONTAGE: auto tiles=7" in text
    assert meta["montage"]["region_css"] == [14.0, 14.0, 386.0, 212.0]


def test_observe_montage_upgrades_compact_mode(monkeypatch):
    core = harness.BrowserHarnessCore()
    page = _mock_page(_board_png(200, 100, [(10, 10, 60, 40), (110, 10, 160, 40), (10, 55, 60, 90), (110, 55, 160, 90)]), 200, 100)
    monkeypatch.setattr(observation, "_extract_candidates_from_snapshot", lambda *a, **k: ([], {}, 5))
    core._gw = constants.GatewayEndpointConfig("https://x", "wss://x", "https://x", "wss://x", "")
    core._http = SimpleNamespace(request_json=AsyncMock(return_value=(404, {})))
    page._ws = SimpleNamespace(closed=False)
    lease = constants.LeaseRecord("env-01", "exclusive", "lease", "tester", 90, "", "", 0)
    text, img, meta = asyncio.run(core._observe_unlocked(
        "env-01", mode="compact", crop=(0.0, 0.0, 200.0, 100.0), montage="2x2", action_session=(page, lease),
    ))
    assert img is not None and "[MONTAGE: 2x2 tiles=4" in text


def test_act_post_wait_ms_and_montage_observe_after(monkeypatch):
    page = fixture_page("Ready")
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    monkeypatch.setattr(inp, "dispatch_key_chord", AsyncMock())
    t0 = time.monotonic()
    asyncio.run(core.act("env-01", [{"type": "press", "key": "ArrowLeft"}], observe_after="none", post_wait_ms=60))
    assert time.monotonic() - t0 >= 0.05
    core._observe_unlocked = AsyncMock(return_value=("obs", None, {}))
    _, _, meta = asyncio.run(core.act(
        "env-01", [{"type": "press", "key": "ArrowLeft"}], observe_after="receipt", montage="auto", post_wait_ms=10,
    ))
    assert core._observe_unlocked.await_args.kwargs["mode"] == "som"
    assert core._observe_unlocked.await_args.kwargs["montage"] == "auto"
    assert meta["batch"]["executed_steps"] == 1
