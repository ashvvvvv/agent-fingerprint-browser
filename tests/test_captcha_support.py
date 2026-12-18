"""Observation crop/zoom rendering, coordinate mapping, canvas meta and stale-ref partial receipts."""
import asyncio
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from fp_harness_pkg import action_target, constants, harness, observation
from fp_harness_pkg import input_dispatch as inp
from fp_harness_pkg import som_renderer as som
from test_checked_batches import fixture_page


def _quadrant_png(w=400, h=300):
    im = Image.new("RGB", (w, h), (255, 255, 255))
    px = im.load()
    for y in range(h):
        for x in range(w):
            px[x, y] = (255, 0, 0) if (x < w // 2 and y < h // 2) else (
                (0, 255, 0) if (x >= w // 2 and y < h // 2) else (
                    (0, 0, 255) if (x < w // 2 and y >= h // 2) else (255, 255, 0)))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_parse_crop_zoom_validation():
    assert som.parse_crop_zoom({"x": 10, "y": 20, "w": 100, "h": 50}, 2) == ((10.0, 20.0, 100.0, 50.0), 2.0)
    assert som.parse_crop_zoom([1, 2, 3, 4], None) == ((1.0, 2.0, 3.0, 4.0), None)
    assert som.parse_crop_zoom(None, None) == (None, None)
    assert som.parse_crop_zoom("canvas", 2.5) == ("canvas", 2.5)
    assert som.parse_crop_zoom(" Auto ", None) == ("canvas", None)
    for bad_crop, bad_zoom in (
        ({"x": 0, "y": 0, "w": 0, "h": 10}, None),
        ({"x": -1, "y": 0, "w": 10, "h": 10}, None),
        ("nope", None),
        ({"x": 0, "y": 0, "w": 10, "h": 10}, 0.5),
        ({"x": 0, "y": 0, "w": 10, "h": 10}, 6),
        ({"x": 0, "y": 0, "w": 10, "h": 10}, "wide"),
    ):
        with pytest.raises(constants.HarnessError) as err:
            som.parse_crop_zoom(bad_crop, bad_zoom)
        assert err.value.error_code == "BAD_REQUEST"


def test_render_crop_zooms_pixels_and_updates_session_mapping():
    png = _quadrant_png()
    cdp = SimpleNamespace(css_w=400, css_h=300, dpr=1.0, shot_css_w=400.0, shot_css_h=300.0,
                          sent_img_w=400, sent_img_h=300, img_crop_css=None, img_zoom=1.0)
    # Crop the top-right (green) quadrant at 100,20 100x80 and zoom 2x.
    img = som.render_observation_for_session(cdp, png, 400, 300, [], annotate=False,
                                             crop=(220.0, 20.0, 100.0, 80.0), zoom=2.0)
    out = Image.open(io.BytesIO(img)).convert("RGB")
    assert out.size == (200, 160)
    assert out.getpixel((100, 80)) == (0, 255, 0)
    assert cdp.sent_img_w == 200 and cdp.sent_img_h == 160
    assert cdp.img_crop_css == (220.0, 20.0, 100.0, 80.0) and cdp.img_zoom == 2.0
    assert "crop_css=(220,20 100x80) zoom=2" in som.crop_hud(cdp)

    # Without crop the mapping resets and the full image is returned.
    img2 = som.render_observation_for_session(cdp, png, 400, 300, [], annotate=False)
    assert Image.open(io.BytesIO(img2)).size == (400, 300)
    assert cdp.img_crop_css is None and som.crop_hud(cdp) == ""


def test_convert_image_px_maps_through_crop_rect():
    x, y = inp.convert_tier3_coords(
        100, 80, "image_px", css_w=800, css_h=600, sent_img_w=200, sent_img_h=160, dpr=1.0,
        shot_css_w=800.0, shot_css_h=600.0, img_crop_css=(200.0, 100.0, 120.0, 80.0),
    )
    assert (x, y) == (260, 140)  # center of the crop rect in viewport CSS px
    # Without a crop rect the legacy full-image mapping is unchanged.
    x2, y2 = inp.convert_tier3_coords(
        100, 80, "image_px", css_w=800, css_h=600, sent_img_w=200, sent_img_h=160, dpr=1.0,
        shot_css_w=800.0, shot_css_h=600.0,
    )
    assert (x2, y2) == (400, 300)


def test_resolve_passes_crop_mapping_for_image_px_clicks():
    page = fixture_page("Ready")
    page.img_crop_css = (100.0, 50.0, 200.0, 100.0)
    page.css_w, page.css_h, page.dpr = 800, 600, 1.0
    page.sent_img_w, page.sent_img_h = 400, 200
    qx, qy, ref = asyncio.run(action_target.resolve(page, {"type": "click", "x": 200, "y": 100,
                                                          "coord_space": "image_px"}))
    assert (qx, qy) == (200, 100) and ref is None


def test_canvas_boxes_are_reported_from_snapshot():
    strings = ["#document", "CANVAS", "block", "visible", "1", "auto"]
    snap = {"strings": strings, "documents": [{
        "nodes": {"parentIndex": [-1, 0], "nodeName": [0, 1], "backendNodeId": [1, 77], "attributes": [[], []]},
        "layout": {"nodeIndex": [1], "bounds": [[10, 20, 300, 200]], "styles": [[2, 3, 4, 5, 5]], "text": []},
        "scrollOffsetX": 0, "scrollOffsetY": 0,
    }]}
    out: list[dict] = []
    refs, _, _ = observation._extract_candidates_from_snapshot(
        snap, {}, css_w=800, css_h=600, page_scroll_x=0, page_scroll_y=0, dpr=1.0, canvas_out=out,
    )
    assert refs == []
    assert out == [{"x": 10.0, "y": 20.0, "w": 300.0, "h": 200.0,
                    "visible": [10.0, 20.0, 300.0, 200.0], "in_subframe": False}]


def test_observation_hud_and_meta_include_crop_and_canvas(monkeypatch):
    core = harness.BrowserHarnessCore()
    page = fixture_page("Fixture")
    refs = [constants.InteractiveRef(1, 10, "button", "button", "Go", "", (5, 5, 50, 20), (30, 15))]
    monkeypatch.setattr(observation, "_parse_ax_map", lambda ax: ({}, ["Hello"]))
    monkeypatch.setattr(observation, "_extract_candidates_from_snapshot",
                        lambda *a, **k: (refs, {}, 5))
    monkeypatch.setattr(observation, "cull_occluded_refs", AsyncMock(return_value=refs))

    async def send(method, *args, **kwargs):
        if method == "Page.getLayoutMetrics":
            return {"cssVisualViewport": {"pageX": 0, "pageY": 0, "clientWidth": 200, "clientHeight": 100},
                    "cssLayoutViewport": {"pageX": 0, "pageY": 0, "clientWidth": 200, "clientHeight": 100}}
        if method == "Page.captureScreenshot":
            import base64
            return {"data": base64.b64encode(_quadrant_png(200, 100)).decode()}
        return {}

    page.send = AsyncMock(side_effect=send)
    lease = constants.LeaseRecord("env-01", "exclusive", "lease", "tester", 90, "", "", 0)
    text, img, meta = asyncio.run(core._capture_once_on_session(
        page, lease=lease, env_meta=None, mode="som", full_ax=False, max_elements=10,
        crop=(0.0, 0.0, 100.0, 60.0), zoom=2.0,
    ))
    assert img is not None
    assert "crop_css=(0,0 100x60) zoom=2" in text
    assert meta["image_crop"]["zoom"] == 2.0 and meta["image_crop"]["w"] == 100.0
    assert meta["image_size"] == {"width": 200, "height": 120}


def test_stale_ref_mid_batch_returns_partial_receipt(monkeypatch):
    page = fixture_page("Ready")
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    monkeypatch.setattr(inp, "dispatch_key_chord", AsyncMock())
    core._resolve_action_target = AsyncMock(side_effect=constants.StaleRefError("@e1"))
    steps = [{"type": "press", "key": "ArrowLeft"}, {"type": "click", "ref": "@e1"}]
    text, _, meta = asyncio.run(core.act("env-01", steps, observe_after="none"))
    assert meta["executed_steps"] == 1 and meta["total_steps"] == 2
    assert meta["stopped_at_step"] == 1 and meta["reason"] == "stale_ref"
    assert meta["next_action"] == "observe_before_retry"
    assert meta["failed_step"]["step"] == 1 and meta["failed_step"]["type"] == "click"
    assert "executed=1/2" in text and "reason=stale_ref" in text and "failed_step=" in text
    assert len(meta["steps"]) == 1


def test_stale_ref_on_first_step_still_raises():
    page = fixture_page("Ready")
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    core._resolve_action_target = AsyncMock(side_effect=constants.StaleRefError("@e1"))
    with pytest.raises(constants.StaleRefError):
        asyncio.run(core.act("env-01", [{"type": "click", "ref": "@e1"}], observe_after="none"))


def test_stale_ref_inside_repeat_reports_group_state(monkeypatch):
    page = fixture_page("Ready")
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    click = AsyncMock()
    monkeypatch.setattr(inp, "dispatch_mouse_click_sequence", click)
    core._resolve_action_target = AsyncMock(side_effect=[(10, 10, None), constants.StaleRefError("@e1")])
    action = {"type": "repeat", "count": 4, "actions": [{"type": "click", "x": 10, "y": 10, "coord_space": "viewport_css"}]}
    text, _, meta = asyncio.run(core.act("env-01", [action], observe_after="none"))
    assert meta["executed_steps"] == 1 and meta["reason"] == "stale_ref"
    assert meta["repeat"] == [{"group": 0, "iterations": 1, "count": 4, "stop": "stale_ref"}]
    assert "reason=stale_ref" in text


def test_resolve_crop_canvas_sentinel_picks_largest_canvas():
    canvases = [
        {"x": 5.0, "y": 5.0, "w": 40.0, "h": 40.0},
        {"x": 99.0, "y": 21.0, "w": 500.0, "h": 470.0, "in_subframe": True},
    ]
    assert som.resolve_crop("canvas", canvases) == (99.0, 21.0, 500.0, 470.0)
    assert som.resolve_crop("canvas", []) is None
    assert som.resolve_crop("canvas", None) is None
    assert som.resolve_crop((1.0, 2.0, 3.0, 4.0), canvases) == (1.0, 2.0, 3.0, 4.0)
    assert som.resolve_crop(None, canvases) is None


def test_observe_crop_canvas_resolves_after_action_and_sets_mapping(monkeypatch):
    core = harness.BrowserHarnessCore()
    page = fixture_page("Challenge")
    page.css_w, page.css_h, page.dpr = 400, 300, 1.0
    png = _quadrant_png(400, 300)

    async def send(method, *args, **kwargs):
        if method == "Page.getLayoutMetrics":
            return {"cssVisualViewport": {"pageX": 0, "pageY": 0, "clientWidth": 400, "clientHeight": 300},
                    "cssLayoutViewport": {"pageX": 0, "pageY": 0, "clientWidth": 400, "clientHeight": 300}}
        if method == "Page.captureScreenshot":
            import base64
            return {"data": base64.b64encode(png).decode()}
        return {}

    page.send = AsyncMock(side_effect=send)

    def extract(snap, ax, **kw):
        kw["canvas_out"].extend([
            {"x": 10.0, "y": 10.0, "w": 20.0, "h": 20.0, "visible": [10.0, 10.0, 20.0, 20.0], "in_subframe": False},
            {"x": 100.0, "y": 50.0, "w": 200.0, "h": 100.0, "visible": [100.0, 50.0, 200.0, 100.0], "in_subframe": True},
        ])
        return [], {}, 5

    monkeypatch.setattr(observation, "_extract_candidates_from_snapshot", extract)
    monkeypatch.setattr(observation, "cull_occluded_refs", AsyncMock(return_value=[]))
    lease = constants.LeaseRecord("env-01", "exclusive", "lease", "tester", 90, "", "", 0)
    text, img, meta = asyncio.run(core._capture_once_on_session(
        page, lease=lease, env_meta=None, mode="som", full_ax=False, max_elements=10,
        crop="canvas", zoom=2.0,
    ))
    assert img is not None
    assert "crop_css=(100,50 200x100) zoom=2" in text, text[:400]
    assert meta["image_crop"]["x"] == 100.0 and meta["image_crop"]["w"] == 200.0
    assert meta["image_size"] == {"width": 400, "height": 200}
    assert page.img_crop_css == (100.0, 50.0, 200.0, 100.0)
    # image_px clicks map inside the resolved canvas rect.
    x, y = inp.convert_tier3_coords(
        200, 100, "image_px", css_w=400, css_h=300, sent_img_w=400, sent_img_h=200, dpr=1.0,
        shot_css_w=400.0, shot_css_h=300.0, img_crop_css=page.img_crop_css,
    )
    assert (x, y) == (200, 100)


def test_crop_without_mode_still_returns_image(monkeypatch):
    core = harness.BrowserHarnessCore()
    page = fixture_page("Ready")
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    core._gw = constants.GatewayEndpointConfig("https://x", "wss://x", "https://x", "wss://x", "")
    core._http = SimpleNamespace(request_json=AsyncMock(return_value=(404, {})))
    meta = {"url": "https://example.test/", "title": "Ready", "total_dom_nodes": 10}
    core._capture_once_on_session = AsyncMock(return_value=("obs", None, meta))
    asyncio.run(core.observe("env-01", mode="compact", crop=(0.0, 0.0, 50.0, 40.0)))
    assert core._capture_once_on_session.await_args.kwargs["mode"] == "som"
    core._capture_once_on_session.reset_mock()
    asyncio.run(core.observe("env-01", mode="compact", zoom=2))
    assert core._capture_once_on_session.await_args.kwargs["mode"] == "som"
