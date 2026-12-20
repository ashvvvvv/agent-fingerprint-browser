"""Enhancement filters, tightened box montage, blank-canvas re-capture and fast first reads."""
import asyncio
import base64
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw

from fp_harness_pkg import constants, harness, observation
from fp_harness_pkg import som_renderer as som
from fp_harness_pkg import tiles
from test_checked_batches import fixture_page


def _png(im):
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _blank_canvas_png(w=800, h=600):
    im = Image.new("RGB", (w, h), (255, 255, 255))
    return _png(im)


def _skeleton_png(w=800, h=600):
    im = Image.new("RGB", (w, h), (255, 255, 255))
    d = ImageDraw.Draw(im)
    for i in range(3):
        for j in range(3):
            d.rectangle((40 + j * 240, 40 + i * 180, 220 + j * 240, 170 + i * 180), fill=(228, 228, 228))
    return _png(im)


def _colorful_png(w=800, h=600):
    im = Image.new("RGB", (w, h), (60, 120, 200))
    px = im.load()
    for y in range(h):
        for x in range(w):
            px[x, y] = ((x * 3) % 256, (y * 5) % 256, ((x + y) * 7) % 256)
    return _png(im)


def _canvas_page(png, w, h):
    page = fixture_page("Fixture")
    page.css_w, page.css_h, page.dpr = w, h, 1.0
    page._ws = SimpleNamespace(closed=False)

    async def send(method, *args, **kwargs):
        if method == "Page.getLayoutMetrics":
            vp = {"pageX": 0, "pageY": 0, "clientWidth": w, "clientHeight": h}
            return {"cssVisualViewport": vp, "cssLayoutViewport": vp}
        if method == "Page.captureScreenshot":
            return {"data": base64.b64encode(png).decode()}
        return {}

    page.send = AsyncMock(side_effect=send)
    return page


def _with_canvas(rect):
    def extract(snap, ax, **kw):
        x, y, cw, ch = rect
        kw["canvas_out"].extend([{"x": float(x), "y": float(y), "w": float(cw), "h": float(ch),
                                  "visible": [float(x), float(y), float(cw), float(ch)], "in_subframe": True}])
        return [], {}, 5

    return extract


def test_parse_enhance_validation():
    assert som.parse_enhance(None) is None
    assert som.parse_enhance(" Sharp ") == "sharp"
    assert som.parse_enhance("gray+contrast+gray") == "gray+contrast"
    assert som.parse_enhance("edges, invert") == "edges+invert"
    assert som.parse_enhance("Vivid+anomaly") == "vivid+anomaly"
    for bad in ("blur", "sharp+unknown", 3):
        with pytest.raises(constants.HarnessError) as err:
            som.parse_enhance(bad)
        assert err.value.error_code == "BAD_REQUEST"


def test_apply_enhance_ops_keep_size_and_mode():
    im = Image.new("RGB", (40, 30), (120, 130, 140))
    d = ImageDraw.Draw(im)
    d.rectangle((5, 5, 25, 20), fill=(160, 170, 180))
    for spec in ("contrast", "gray", "edges", "sharp", "invert", "vivid", "anomaly", "gray+contrast"):
        out = som.apply_enhance(im, spec)
        assert out.size == (40, 30) and out.mode == "RGB"
    gray = som.apply_enhance(im, "gray")
    r, g, b = gray.getpixel((10, 10))
    assert r == g == b
    inv = som.apply_enhance(im, "invert")
    assert inv.getpixel((0, 0)) == (255 - 120, 255 - 130, 255 - 140)
    # vivid boosts chroma of a tinted patch; anomaly turns a flat patch dark and its edge bright.
    tinted = Image.new("RGB", (60, 60), (90, 90, 90))
    ImageDraw.Draw(tinted).rectangle((15, 15, 45, 45), fill=(170, 70, 70))
    vv = som.apply_enhance(tinted, "vivid")
    base_spread = max(tinted.getpixel((30, 30))) - min(tinted.getpixel((30, 30)))
    vivid_spread = max(vv.getpixel((30, 30))) - min(vv.getpixel((30, 30)))
    assert vivid_spread >= base_spread
    an = som.apply_enhance(tinted, "anomaly")
    edge_l, center_l = an.getpixel((15, 30))[0], an.getpixel((30, 30))[0]
    assert edge_l > center_l
    assert som.apply_enhance(im, None) is im


def test_render_observation_applies_enhance_and_reports_hud():
    png = _colorful_png(200, 100)
    cdp = SimpleNamespace(css_w=200, css_h=100, dpr=1.0, shot_css_w=200.0, shot_css_h=100.0,
                          sent_img_w=200, sent_img_h=100, img_crop_css=None, img_zoom=1.0,
                          img_is_montage=False, img_enhance=None)
    plain = som.render_observation_for_session(cdp, png, 200, 100, [], annotate=False,
                                               crop=(0.0, 0.0, 100.0, 50.0), zoom=2.0)
    sharp = som.render_observation_for_session(cdp, png, 200, 100, [], annotate=False,
                                               crop=(0.0, 0.0, 100.0, 50.0), zoom=2.0, enhance="gray+contrast")
    assert Image.open(io.BytesIO(sharp)).size == (200, 100)
    assert cdp.img_enhance == "gray+contrast"
    hud = som.crop_hud(cdp)
    assert "enhance=gray+contrast" in hud and "crop_css=(0,0 100x50) zoom=2" in hud
    # Without crop the enhance marker still shows, and reset clears it.
    som.render_observation_for_session(cdp, png, 200, 100, [], annotate=False)
    assert cdp.img_enhance is None and som.crop_hud(cdp) == ""
    assert plain != sharp


def _header_skeleton_png(w=800, h=600):
    """Teal header with a white/unloaded puzzle body (real hCaptcha loading state)."""
    im = Image.new("RGB", (w, h), (255, 255, 255))
    d = ImageDraw.Draw(im)
    d.rectangle((0, 0, w, 120), fill=(0, 130, 145))
    d.text((20, 20), "Click the FOUR matching shapes", fill=(255, 255, 255))
    return _png(im)


def test_canvas_crop_unready_flags_blank_and_skeleton():
    crop = (100.0, 50.0, 500.0, 400.0)
    assert som.canvas_crop_unready(_blank_canvas_png(), crop, 800, 600, 1.0) is True
    assert som.canvas_crop_unready(_skeleton_png(), crop, 800, 600, 1.0) is True
    assert som.canvas_crop_unready(_header_skeleton_png(), crop, 800, 600, 1.0) is True
    assert som.canvas_crop_unready(_colorful_png(), crop, 800, 600, 1.0) is False
    # Small canvases are ignored (avoids waiting on decorative canvases).
    assert som.canvas_crop_unready(_blank_canvas_png(), (0.0, 0.0, 200.0, 100.0), 800, 600, 1.0) is False


def test_refresh_blank_canvas_recovers_and_reports_still_blank(monkeypatch):
    monkeypatch.setattr(observation.asyncio, "sleep", AsyncMock())

    # First capture is blank, re-capture returns colourful content.
    class RecoverPage:
        def __init__(self):
            self.calls = 0

        async def send(self, method, *args, **kwargs):
            assert method == "Page.captureScreenshot"
            self.calls += 1
            return {"data": base64.b64encode(_colorful_png()).decode()}

    page = RecoverPage()
    png, w, h, note = asyncio.run(observation.refresh_blank_canvas(
        page, "sid", _blank_canvas_png(), 800, 600, (100.0, 50.0, 500.0, 400.0),
        css_w=800, css_h=600, dpr=1.0, attempts=2, delay=0.6,
    ))
    assert note == "recovered_after_0.6s" and page.calls == 1 and (w, h) == (800, 600)
    assert som.canvas_crop_unready(png, (100.0, 50.0, 500.0, 400.0), 800, 600, 1.0) is False

    # Still blank after every attempt.
    class BlankPage:
        def __init__(self):
            self.calls = 0

        async def send(self, method, *args, **kwargs):
            self.calls += 1
            return {"data": base64.b64encode(_blank_canvas_png()).decode()}

    page2 = BlankPage()
    _png2, _w, _h, note2 = asyncio.run(observation.refresh_blank_canvas(
        page2, "sid", _blank_canvas_png(), 800, 600, (100.0, 50.0, 500.0, 400.0),
        css_w=800, css_h=600, dpr=1.0, attempts=2, delay=0.6,
    ))
    assert note2 == "still_blank_after_1.2s" and page2.calls == 2

    # Colourful first capture never triggers re-capture.
    class QuietPage:
        def __init__(self):
            self.calls = 0

        async def send(self, *a, **k):
            self.calls += 1
            raise AssertionError("should not re-capture")

    quiet = QuietPage()
    _p, _w, _h, note3 = asyncio.run(observation.refresh_blank_canvas(
        quiet, "sid", _colorful_png(), 800, 600, (100.0, 50.0, 500.0, 400.0),
        css_w=800, css_h=600, dpr=1.0,
    ))
    assert note3 == "" and quiet.calls == 0


def test_tighten_box_shrinks_to_foreground_and_keeps_blank_boxes():
    im = Image.new("RGB", (400, 300), (236, 236, 236))
    ImageDraw.Draw(im).rectangle((140, 100, 200, 150), fill=(200, 40, 40))
    tight = tiles._tighten_box(im, (100, 60, 260, 200))
    assert tight is not None
    x1, y1, x2, y2 = tight
    assert x1 <= 140 and y1 <= 100 and x2 >= 201 and y2 >= 151
    assert (x2 - x1) < 160 and (y2 - y1) < 140
    assert tiles._tighten_box(im, (300, 220, 380, 280)) is None
    assert tiles._tighten_box(im, (10, 10, 14, 14)) is None


def test_boxes_montage_tighten_default_and_enhance(monkeypatch):
    im = Image.new("RGB", (400, 300), (236, 236, 236))
    d = ImageDraw.Draw(im)
    d.rectangle((40, 30, 100, 70), fill=(120, 140, 160))
    d.rectangle((240, 120, 300, 160), fill=(160, 140, 120))
    png = _png(im)
    monkeypatch.setattr(observation, "_extract_candidates_from_snapshot", lambda *a, **k: ([], {}, 5))
    lease = constants.LeaseRecord("env-01", "exclusive", "lease", "tester", 90, "", "", 0)
    core = harness.BrowserHarnessCore()
    page = _canvas_page(png, 400, 300)
    _t1, img_plain, m1 = asyncio.run(core._capture_once_on_session(
        page, lease=lease, env_meta=None, mode="som", full_ax=False, max_elements=10,
        montage={"boxes": [[20, 10, 140, 120], [220, 100, 140, 120]], "cols": 2, "cell": 200},
    ))
    _t2, img_sharp, m2 = asyncio.run(core._capture_once_on_session(
        page, lease=lease, env_meta=None, mode="som", full_ax=False, max_elements=10,
        montage={"boxes": [[20, 10, 140, 120], [220, 100, 140, 120]], "cols": 2, "cell": 200},
        enhance="sharp",
    ))
    assert img_plain != img_sharp
    assert m1["montage"]["tiles"][0]["w"] < 140 and m1["montage"]["tiles"][1]["w"] < 140
    assert m2["image_size"] == m1["image_size"]
    assert page.img_enhance == "sharp"


def test_canvas_blank_auto_wait_recovers_inside_observe(monkeypatch):
    pngs = iter([_blank_canvas_png(), _colorful_png()])
    state = {"shots": 0}

    page = fixture_page("Fixture")
    page.css_w, page.css_h, page.dpr = 800, 600, 1.0
    page._ws = SimpleNamespace(closed=False)

    async def send(method, *args, **kwargs):
        if method == "Page.getLayoutMetrics":
            vp = {"pageX": 0, "pageY": 0, "clientWidth": 800, "clientHeight": 600}
            return {"cssVisualViewport": vp, "cssLayoutViewport": vp}
        if method == "Page.captureScreenshot":
            state["shots"] += 1
            return {"data": base64.b64encode(next(pngs)).decode()}
        return {}

    page.send = AsyncMock(side_effect=send)
    monkeypatch.setattr(observation, "_extract_candidates_from_snapshot", _with_canvas((100, 50, 500, 400)))
    monkeypatch.setattr(observation.asyncio, "sleep", AsyncMock())
    lease = constants.LeaseRecord("env-01", "exclusive", "lease", "tester", 90, "", "", 0)
    core = harness.BrowserHarnessCore()
    text, img, meta = asyncio.run(core._capture_once_on_session(
        page, lease=lease, env_meta=None, mode="raw", full_ax=False, max_elements=10,
        crop="canvas", zoom=2.5,
    ))
    assert img is not None and meta["render_wait"] == "recovered_after_0.7s"
    assert "[RENDER_WAIT: canvas recovered_after_0.7s]" in text
    assert state["shots"] == 2 and meta["image_crop"]["w"] == 500.0


def test_fast_first_attempt_scales_read_timeouts(monkeypatch):
    page = _canvas_page(_colorful_png(), 400, 300)
    monkeypatch.setattr(observation, "_extract_candidates_from_snapshot", lambda *a, **k: ([], {}, 5))
    monkeypatch.setattr(observation, "cull_occluded_refs", AsyncMock(return_value=[]))
    lease = constants.LeaseRecord("env-01", "exclusive", "lease", "tester", 90, "", "", 0)
    core = harness.BrowserHarnessCore()
    asyncio.run(core._capture_once_on_session(
        page, lease=lease, env_meta=None, mode="som", full_ax=False, max_elements=10, timeout_scale=0.5,
    ))
    sent = {c.args[0]: c.kwargs.get("timeout") for c in page.send.await_args_list}
    assert sent["Page.getLayoutMetrics"] == pytest.approx(5.0)
    assert sent["Accessibility.getFullAXTree"] == pytest.approx(6.0)
    assert sent["DOMSnapshot.captureSnapshot"] == pytest.approx(6.0)
    assert sent["Page.captureScreenshot"] == pytest.approx(7.5)
    page.send.reset_mock()
    asyncio.run(core._capture_once_on_session(
        page, lease=lease, env_meta=None, mode="som", full_ax=False, max_elements=10,
    ))
    sent2 = {c.args[0]: c.kwargs.get("timeout") for c in page.send.await_args_list}
    assert sent2["Page.captureScreenshot"] == pytest.approx(15.0)


def test_observe_survives_profile_meta_failure_and_upgrades_mode_for_enhance(monkeypatch):
    page = _canvas_page(_colorful_png(), 400, 300)
    page._ws = SimpleNamespace(closed=False)
    monkeypatch.setattr(observation, "_extract_candidates_from_snapshot", lambda *a, **k: ([], {}, 5))
    monkeypatch.setattr(observation, "cull_occluded_refs", AsyncMock(return_value=[]))
    core = harness.BrowserHarnessCore()
    core._gw = constants.GatewayEndpointConfig("https://x", "wss://x", "https://x", "wss://x", "")
    core._http = SimpleNamespace(request_json=AsyncMock(side_effect=ConnectionError("meta down")))
    lease = constants.LeaseRecord("env-01", "exclusive", "lease", "tester", 90, "", "", 0)
    text, img, meta = asyncio.run(core._observe_unlocked(
        "env-01", mode="compact", enhance="sharp", action_session=(page, lease),
    ))
    assert img is not None and "[VIEWPORT:" in text
    assert "ENV: env-01 (env-01)" in text and "enhance=sharp" in text
    # Profile fetch is best-effort with a short timeout and no retry.
    kwargs = core._http.request_json.await_args.kwargs
    assert kwargs["timeout"] == 4.0 and kwargs["retries"] == 0


def test_parse_grid_validation():
    assert som.parse_grid(None) is None and som.parse_grid(False) is None
    assert som.parse_grid(True) == 25.0
    assert som.parse_grid(40) == 40.0 and som.parse_grid("50") == 50.0
    for bad in (5, 500, "abc", [], object()):
        with pytest.raises(constants.HarnessError) as err:
            som.parse_grid(bad)
        assert err.value.error_code == "BAD_REQUEST"


def test_render_grid_overlay_draws_css_lines_and_hud():
    png = _colorful_png(200, 100)
    cdp = SimpleNamespace(css_w=200, css_h=100, dpr=1.0, shot_css_w=200.0, shot_css_h=100.0,
                          sent_img_w=200, sent_img_h=100, img_crop_css=None, img_zoom=1.0,
                          img_is_montage=False, img_enhance=None, img_grid=None)
    kw = dict(annotate=False, crop=(0.0, 0.0, 100.0, 50.0), zoom=2.0)
    plain = Image.open(io.BytesIO(som.render_observation_for_session(cdp, png, 200, 100, [], **kw))).convert("RGB")
    assert cdp.img_grid is None and "grid=" not in som.crop_hud(cdp)
    gridded = Image.open(io.BytesIO(som.render_observation_for_session(cdp, png, 200, 100, [], grid=25.0, **kw))).convert("RGB")
    assert gridded.size == plain.size == (200, 100)
    assert cdp.img_grid == 25.0 and "crop_css=(0,0 100x50) zoom=2 grid=25" in som.crop_hud(cdp)
    # CSS x=25 -> image px 50 (vertical line); CSS y=25 -> image px 50 (horizontal line).
    assert gridded.getpixel((50, 40)) != plain.getpixel((50, 40))
    assert gridded.getpixel((20, 50)) != plain.getpixel((20, 50))
    # A cell interior away from lines/labels stays untouched.
    assert gridded.getpixel((60, 80)) == plain.getpixel((60, 80))
    # Omitting grid clears the marker on the next render.
    som.render_observation_for_session(cdp, png, 200, 100, [], **kw)
    assert cdp.img_grid is None and "grid=" not in som.crop_hud(cdp)


def test_observe_grid_upgrades_mode_and_reaches_hud(monkeypatch):
    page = _canvas_page(_colorful_png(), 400, 300)
    monkeypatch.setattr(observation, "_extract_candidates_from_snapshot", lambda *a, **k: ([], {}, 5))
    monkeypatch.setattr(observation, "cull_occluded_refs", AsyncMock(return_value=[]))
    core = harness.BrowserHarnessCore()
    core._gw = constants.GatewayEndpointConfig("https://x", "wss://x", "https://x", "wss://x", "")
    core._http = SimpleNamespace(request_json=AsyncMock(side_effect=ConnectionError("meta down")))
    lease = constants.LeaseRecord("env-01", "exclusive", "lease", "tester", 90, "", "", 0)
    text, img, meta = asyncio.run(core._observe_unlocked(
        "env-01", mode="compact", crop=(0.0, 0.0, 200.0, 150.0), zoom=2.0, grid=50.0, action_session=(page, lease),
    ))
    assert img is not None and "grid=50" in text and "[VIEWPORT:" in text
    assert meta["image_crop"]["zoom"] == 2.0
