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


def test_parse_montage_boxes_spec():
    spec = tiles.parse_montage_spec({"boxes": [[10, 20, 30, 40], {"x": 1, "y": 2, "w": 3, "h": 4}]})
    assert spec == {"mode": "boxes", "boxes": [(10.0, 20.0, 30.0, 40.0), (1.0, 2.0, 3.0, 4.0)],
                    "space": "viewport_css", "rows": 0, "cols": 2, "cell": 280, "tighten": True}
    spec_loose = tiles.parse_montage_spec({"boxes": [[0, 0, 10, 10]], "tighten": False})
    assert spec_loose["tighten"] is False
    spec2 = tiles.parse_montage_spec({"boxes": [[0, 0, 10, 10]], "space": "image_px", "cols": 1, "cell": 160})
    assert spec2["space"] == "image_px" and spec2["cols"] == 1 and spec2["cell"] == 160
    for bad in ({"boxes": []}, {"boxes": [[0, 0, 0, 5]]}, {"boxes": [[0, 0, 5, 5]], "space": "page"},
                {"boxes": [[0, 0, 5, 5]], "cols": 9}, {"boxes": [[0, 0, 5, 5]], "cell": 100},
                {"boxes": "x"}, {"boxes": [[0, 0, 5]]}, {"boxes": [[0, 0, 5, 5]] * 25}):
        with pytest.raises(constants.HarnessError) as err:
            tiles.parse_montage_spec(bad)
        assert err.value.error_code == "BAD_REQUEST"


def test_observe_boxes_montage_from_viewport_css(monkeypatch):
    core = harness.BrowserHarnessCore()
    page = _mock_page(_board_png(400, 300), 400, 300)
    monkeypatch.setattr(observation, "_extract_candidates_from_snapshot", lambda *a, **k: ([], {}, 5))
    lease = constants.LeaseRecord("env-01", "exclusive", "lease", "tester", 90, "", "", 0)
    text, img, meta = asyncio.run(core._capture_once_on_session(
        page, lease=lease, env_meta=None, mode="som", full_ax=False, max_elements=10,
        montage={"boxes": [[20, 20, 60, 40], [120, 20, 60, 40]], "cols": 2, "cell": 200},
    ))
    assert img is not None and Image.open(io.BytesIO(img)).size == (424, 238)
    assert "[MONTAGE: boxes tiles=2" in text and "#1 (50,40)" in text and "#2 (150,40)" in text
    assert meta["montage"]["mode"] == "boxes" and meta["montage"]["tiles"][0]["css_cx"] == 50.0
    assert page.img_is_montage is True and page.sent_img_w == 424
    with pytest.raises(constants.CoordValidationError):
        asyncio.run(action_target.resolve(page, {"type": "click", "x": 10, "y": 10, "coord_space": "image_px"}))


def test_observe_boxes_montage_from_image_px_after_crop(monkeypatch):
    core = harness.BrowserHarnessCore()
    page = _mock_page(_board_png(400, 300), 400, 300)
    monkeypatch.setattr(observation, "_extract_candidates_from_snapshot", lambda *a, **k: ([], {}, 5))
    monkeypatch.setattr(observation, "cull_occluded_refs", AsyncMock(return_value=[]))
    lease = constants.LeaseRecord("env-01", "exclusive", "lease", "tester", 90, "", "", 0)
    # First: crop+zoom observation sets the image mapping: css (100,50 200x100) at zoom 2 -> 400x200 image
    _t1, _img1, m1 = asyncio.run(core._capture_once_on_session(
        page, lease=lease, env_meta=None, mode="som", full_ax=False, max_elements=10,
        crop=(100.0, 50.0, 200.0, 100.0), zoom=2.0,
    ))
    assert m1["image_crop"]["x"] == 100.0 and page.img_crop_css == (100.0, 50.0, 200.0, 100.0)
    # Boxes read off that image (image_px) map back through crop/zoom: (40,20,40,40) -> css (120,60,20,20)
    _t2, _img2, m2 = asyncio.run(core._capture_once_on_session(
        page, lease=lease, env_meta=None, mode="som", full_ax=False, max_elements=10,
        montage={"boxes": [[40, 20, 40, 40]], "space": "image_px"},
    ))
    assert m2["montage"]["mode"] == "boxes" and len(m2["montage"]["tiles"]) == 1
    tile = m2["montage"]["tiles"][0]
    assert tile["css_cx"] == 130.0 and tile["css_cy"] == 70.0
    assert tile["w"] == 20 and tile["h"] == 20
    # A second image_px montage after a montage observation is rejected.
    with pytest.raises(constants.HarnessError) as err:
        asyncio.run(core._capture_once_on_session(
            page, lease=lease, env_meta=None, mode="som", full_ax=False, max_elements=10,
            montage={"boxes": [[0, 0, 10, 10]], "space": "image_px"},
        ))
    assert err.value.error_code == "BAD_REQUEST"


def test_boxes_montage_reports_foreground_hit_point(monkeypatch):
    core = harness.BrowserHarnessCore()
    # 400x300 board: a single coloured box at raw (40,30)-(100,70); the requested crop is larger and off-centre.
    png = _board_png(400, 300, boxes=[(40, 30, 100, 70)])
    page = _mock_page(png, 400, 300)
    monkeypatch.setattr(observation, "_extract_candidates_from_snapshot", lambda *a, **k: ([], {}, 5))
    lease = constants.LeaseRecord("env-01", "exclusive", "lease", "tester", 90, "", "", 0)
    text, _img, meta = asyncio.run(core._capture_once_on_session(
        page, lease=lease, env_meta=None, mode="som", full_ax=False, max_elements=10,
        montage={"boxes": [[20, 10, 140, 120]], "cols": 1, "cell": 200},
    ))
    tile = meta["montage"]["tiles"][0]
    # Boxes are tightened to the coloured rect by default: the crop is centred on it.
    assert abs(tile["css_cx"] - 70.5) <= 2.0 and abs(tile["css_cy"] - 50.5) <= 2.0
    assert tile["w"] < 140 and tile["h"] < 120
    # Foreground centroid sits on the box centre (70, 50), not the requested crop centre.
    assert abs(tile["hit_cx"] - 70.0) <= 2.0 and abs(tile["hit_cy"] - 50.0) <= 2.0
    assert "#1 (70,50)" in text or "#1 (71,50)" in text or "#1 (69,50)" in text, text[:600]
    # tighten=False keeps the requested box framing.
    _t3, _img3, meta3 = asyncio.run(core._capture_once_on_session(
        page, lease=lease, env_meta=None, mode="som", full_ax=False, max_elements=10,
        montage={"boxes": [[20, 10, 140, 120]], "cols": 1, "cell": 200, "tighten": False},
    ))
    tile3 = meta3["montage"]["tiles"][0]
    assert tile3["css_cx"] == 90.0 and tile3["css_cy"] == 70.0 and tile3["w"] == 140 and tile3["h"] == 120
    # A crop with no clear foreground falls back to the box centre.
    text2, _img2, meta2 = asyncio.run(core._capture_once_on_session(
        page, lease=lease, env_meta=None, mode="som", full_ax=False, max_elements=10,
        montage={"boxes": [[250, 200, 80, 60]], "cols": 1, "cell": 200},
    ))
    tile2 = meta2["montage"]["tiles"][0]
    assert tile2["hit_cx"] is None and "#1 (290,230)" in text2, text2[:600]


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
