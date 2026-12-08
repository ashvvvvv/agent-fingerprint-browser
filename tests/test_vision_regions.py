import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
from fp_harness_pkg.vision_mixin import HarnessVisionMixin


class FrameDocument:
    active_session_id = "s"
    shot_css_w, shot_css_h, css_w, css_h = 800, 600, 800, 600

    async def send(self, method, params, **kwargs):
        if method == "DOM.getDocument":
            return {"root": {"nodeId": 1}}
        if method == "DOM.querySelectorAll":
            return {"nodeIds": [2, 3]}
        if method == "DOM.getBoxModel":
            return {"model": {"border": [20, 30, 220, 30, 220, 130, 20, 130]}}
        if method == "DOM.describeNode":
            attrs = (["src", "https://example.invalid/" + "x" * 300 + "#LongMatch"]
                     if params["nodeId"] == 2 else ["title", "x" * 150 + "TitleMatch"])
            return {"node": {"nodeName": "IFRAME", "attributes": attrs}}
        raise AssertionError(method)


@pytest.mark.parametrize("needle", ["longmatch", "TITLEMATCH"])
def test_iframe_filter_matches_complete_attributes_without_exposing_them(needle):
    async def run():
        core = HarnessVisionMixin()
        region, info = await core._resolve_region(FrameDocument(), region=None, selector=None,
            iframe_contains=needle, sent_w=400, sent_h=300)
        assert region == (10, 15, 100, 50)
        attrs = info["matched"]["attributes"]
        assert needle.lower() not in " ".join(attrs.values()).lower()
        assert all(len(v) <= (200 if k == "src" else 120) for k, v in attrs.items())
    asyncio.run(run())


def test_iframe_filter_rejects_nonmatch_and_probe_stays_truncated():
    async def run():
        core = HarnessVisionMixin()
        # Architecture tests deliberately reload package modules in-process.
        error_class = core._resolve_region.__globals__["const"].HarnessError
        with pytest.raises(error_class, match="No element matched") as raised:
            await core._resolve_region(FrameDocument(), region=None, selector=None,
                iframe_contains="absent", sent_w=400, sent_h=300)
        assert raised.value.error_code == "BAD_REQUEST"
        boxes = await core._measure_selector_boxes(FrameDocument(), ["iframe"])
        assert len(boxes) == 2
        assert len(boxes[0]["attributes"]["src"]) == 200
        assert len(boxes[1]["attributes"]["title"]) == 120
    asyncio.run(run())
