"""montage={'detect': ...} plumbing: spec parsing, detector dispatch and HUD wiring."""
import asyncio
import base64
import io
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw

from fp_harness_pkg import constants, harness, observation, tiles
from test_checked_batches import fixture_page


def _board_png(w=400, h=300):
    im = Image.new("RGB", (w, h), (236, 236, 236))
    d = ImageDraw.Draw(im)
    d.rectangle((20, 20, 80, 60), fill=(200, 40, 40))
    d.rectangle((120, 20, 180, 60), fill=(40, 120, 200))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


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


def test_parse_montage_detect_spec():
    assert tiles.parse_montage_spec({"detect": "piles"}) == {
        "mode": "detect", "detect": "piles", "rows": 0, "cols": 4, "cell": 360, "tighten": False}
    assert tiles.parse_montage_spec({"detect": "PILES"})["cols"] == 4
    spec = tiles.parse_montage_spec({"detect": "piles", "cols": 2, "cell": 400, "tighten": True})
    assert spec["cols"] == 2 and spec["cell"] == 400 and spec["tighten"] is True
    for bad in ({"detect": "cross"}, {"detect": "overlays"}, {"detect": "letter"},
                {"detect": "piles", "cols": 9}, {"detect": "piles", "cell": 100},
                {"detect": "piles", "tighten": "yes"}):
        with pytest.raises(constants.HarnessError) as err:
            tiles.parse_montage_spec(bad)
        assert err.value.error_code == "BAD_REQUEST"


def test_detect_montage_builds_boxes_from_detector(monkeypatch):
    core = harness.BrowserHarnessCore()
    page = _mock_page(_board_png(400, 300), 400, 300)
    monkeypatch.setattr(observation, "_extract_candidates_from_snapshot", lambda *a, **k: ([], {}, 5))
    seen = {}

    def fake_detect(im, kind):
        seen["size"] = im.size
        seen["kind"] = kind
        return [(20, 20, 60, 40), (120, 20, 60, 40)], ["match: #1 #2"]

    monkeypatch.setattr(tiles.pcv, "detect_puzzle", fake_detect)
    lease = constants.LeaseRecord("env-01", "exclusive", "lease", "tester", 90, "", "", 0)
    text, img, meta = asyncio.run(core._capture_once_on_session(
        page, lease=lease, env_meta=None, mode="som", full_ax=False, max_elements=10,
        montage={"detect": "piles", "cols": 2, "cell": 200},
    ))
    assert seen == {"size": (400, 300), "kind": "piles"}
    assert img is not None and Image.open(io.BytesIO(img)).size == (424, 238)
    assert "[MONTAGE: detect:piles tiles=2 | match: #1 #2" in text
    assert "#1 (50,40)" in text and "#2 (150,40)" in text
    m = meta["montage"]
    assert m["mode"] == "detect" and m["detect"] == "piles" and m["notes"] == ["match: #1 #2"]
    assert m["tiles"][0]["css_cx"] == 50.0 and m["tiles"][1]["css_cx"] == 150.0


def test_detect_montage_honours_crop_region(monkeypatch):
    core = harness.BrowserHarnessCore()
    page = _mock_page(_board_png(400, 300), 400, 300)
    monkeypatch.setattr(observation, "_extract_candidates_from_snapshot", lambda *a, **k: ([], {}, 5))
    seen = {}

    def fake_detect(im, kind):
        seen["size"] = im.size
        return [(10, 10, 20, 20)], []

    monkeypatch.setattr(tiles.pcv, "detect_puzzle", fake_detect)
    lease = constants.LeaseRecord("env-01", "exclusive", "lease", "tester", 90, "", "", 0)
    _t, _img, meta = asyncio.run(core._capture_once_on_session(
        page, lease=lease, env_meta=None, mode="som", full_ax=False, max_elements=10,
        crop=(100.0, 50.0, 200.0, 100.0), montage={"detect": "piles"},
    ))
    assert seen["size"] == (200, 100)
    tile = meta["montage"]["tiles"][0]
    # raw box (10,10,20,20) inside region at css (100,50) -> centre (20,20) -> css (120,70)
    assert tile["css_cx"] == 120.0 and tile["css_cy"] == 70.0
    assert meta["montage"]["region_css"] == [100.0, 50.0, 200.0, 100.0]


def test_detect_montage_empty_result_returns_raw_png(monkeypatch):
    core = harness.BrowserHarnessCore()
    png = _board_png(400, 300)
    page = _mock_page(png, 400, 300)
    monkeypatch.setattr(observation, "_extract_candidates_from_snapshot", lambda *a, **k: ([], {}, 5))
    monkeypatch.setattr(tiles.pcv, "detect_puzzle", lambda im, kind: ([], ["nothing found"]))
    lease = constants.LeaseRecord("env-01", "exclusive", "lease", "tester", 90, "", "", 0)
    text, img, meta = asyncio.run(core._capture_once_on_session(
        page, lease=lease, env_meta=None, mode="som", full_ax=False, max_elements=10,
        montage={"detect": "piles"},
    ))
    assert img == png and meta["montage"]["tiles"] == [] and meta["montage"]["notes"] == ["nothing found"]
    assert "[MONTAGE: no tiles detected" in text


def test_puzzle_cv_dispatch_and_canon():
    from fp_harness_pkg import puzzle_cv as pcv
    blank = Image.new("RGB", (120, 90), (128, 128, 128))
    boxes, notes = pcv.detect_puzzle(blank, "piles")
    assert boxes == [] and notes == ["piles: none detected"]
    for bad_kind in ("nope", "overlays", "letter"):
        with pytest.raises(constants.HarnessError) as err:
            pcv.detect_puzzle(blank, bad_kind)
        assert err.value.error_code == "BAD_REQUEST"
    # The same footprint under the 4 yaw rotations must canonicalise to one key.
    base = [(0, 0), (1, 0), (2, 0), (0, 1)]
    rots = [base, [(-j, i) for i, j in base], [(-i, -j) for i, j in base], [(j, -i) for i, j in base]]
    assert len({pcv._canon(r) for r in rots}) == 1
    assert pcv._canon([(0, 0), (1, 0), (0, 1)]) != pcv._canon(base)
    assert pcv._key_str([(0, 0), (1, 0), (0, 1)]) == "##/#."


def test_estimate_basis_recovers_lattice_steps():
    from fp_harness_pkg import puzzle_cv as pcv
    a, b = (30.0, 15.0), (-30.0, 15.0)
    blobs = []
    for i in range(3):
        for j in range(3):
            blobs.append({"cx": 100.0 + i * a[0] + j * b[0], "cy": 100.0 + i * a[1] + j * b[1],
                          "area": 200, "x0": 0, "y0": 0, "x1": 10, "y1": 10})
    af, bf = pcv._estimate_basis(blobs, 18.0, 58.0, 6.0)
    assert af and bf
    assert abs(af[0][1][0] - 30.0) < 1.0 and abs(af[0][1][1] - 15.0) < 1.0
    assert abs(bf[0][1][0] + 30.0) < 1.0 and abs(bf[0][1][1] - 15.0) < 1.0


def test_lattice_fit_recovers_occupied_cells():
    from fp_harness_pkg import puzzle_cv as pcv
    a, b = (32.0, 16.0), (-32.0, 16.0)
    base = (200.0, 150.0)
    shape = [(0, 0), (1, 0), (2, 0), (0, 1), (0, 2)]
    im = Image.new("L", (400, 320), 128)
    px = im.load()
    for i, j in shape:
        cx = base[0] + i * a[0] + j * b[0]
        cy = base[1] + i * a[1] + j * b[1]
        for u in pcv._UV:
            for v in pcv._UV:
                x, y = int(round(cx + u * a[0] + v * b[0])), int(round(cy + u * a[1] + v * b[1]))
                for dy in (-3, -2, -1, 0, 1, 2, 3):
                    for dx in (-3, -2, -1, 0, 1, 2, 3):
                        if 0 <= x + dx < 400 and 0 <= y + dy < 320:
                            px[x + dx, y + dy] = 220
    lat = pcv._Lattice(im)
    _O, _cells, occ, _obj = lat.fit(base, a, b, (120, 80, 320, 260), ir=range(-3, 4))
    main = pcv._main_cluster(occ)
    assert pcv._canon(main) == pcv._canon(shape)
    assert pcv._key_str(pcv._canon(main)) == "###/#../#.."
