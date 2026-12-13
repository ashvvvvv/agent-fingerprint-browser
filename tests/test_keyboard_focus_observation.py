import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
from fp_harness_pkg import constants, harness, observation


def ax_node(backend, role, *, focused=True):
    return {"backendDOMNodeId": backend, "role": {"value": role},
            "properties": [{"name": "focused", "value": {"value": focused}}]}


def ref(index=1, backend=20, *, in_subframe=False):
    return constants.InteractiveRef(index, backend, "textbox", "INPUT", "Name", "",
                                    (1, 1, 10, 10), (6, 6), in_subframe=in_subframe)


@pytest.mark.parametrize(("nodes", "refs", "expected"), [
    ([ax_node(1, "RootWebArea"), ax_node(20, "textbox")], [ref(index=3)], "@e3"),
    ([ax_node(1, "RootWebArea")], [ref()], None),
    ([ax_node(20, "textbox", focused=False)], [ref()], None),
    ([ax_node(20, "textbox")], [ref(backend=21)], None),
    ([ax_node(20, "textbox")], [ref(in_subframe=True)], None),
    ([ax_node(20, "textbox"), ax_node(21, "textbox")], [ref()], None),
])
def test_focus_resolves_only_to_unambiguous_published_ref(nodes, refs, expected):
    by_backend, _ = observation._parse_ax_map({"nodes": nodes})
    assert observation.keyboard_focus_ref(by_backend, refs) == expected


@pytest.mark.parametrize(("changes_document", "gate", "expected"), [
    (False, "clear", "@e2"),
    (True, "clear", None),
    (False, "handoff_required", None),
])
def test_compact_focus_header_reuses_existing_observation_reads(monkeypatch, changes_document, gate, expected):
    core = harness.BrowserHarnessCore()
    cdp = SimpleNamespace(
        active_session_id="session", active_target_id="target", active_loader_id="document",
        active_url="https://example.test", active_title="Fixture", css_w=100, css_h=100, dpr=1,
        shot_css_w=100, shot_css_h=100, _prev_url_for_delta="", _prev_signatures=set(),
        open_dialogs=[], auto_followed_from=None,
        refresh_tab_list=AsyncMock(return_value=([], 1)),
    )

    async def send(method, *args, **kwargs):
        if method == "Page.getLayoutMetrics":
            return {
                "cssVisualViewport": {"pageX": 17, "pageY": 23, "clientWidth": 100, "clientHeight": 100},
                "cssLayoutViewport": {"pageX": 2, "pageY": 9, "clientWidth": 200, "clientHeight": 200},
            }
        if method == "Accessibility.getFullAXTree":
            return {"nodes": [ax_node(20, "textbox")]}
        return {}

    async def cull(*args, **kwargs):
        if changes_document:
            cdp.active_loader_id = "new-document"
        return [ref(index=2)]

    cdp.send = AsyncMock(side_effect=send)
    def extract(*args, **kwargs):
        # The separate readback must not change existing pointer geometry.
        assert (kwargs["page_scroll_x"], kwargs["page_scroll_y"]) == (17, 23)
        return [ref()], {}, 9

    monkeypatch.setattr(observation, "_extract_candidates_from_snapshot", extract)
    monkeypatch.setattr(observation, "cull_occluded_refs", cull)
    monkeypatch.setattr(observation, "detect_passive_compliance_gate", lambda *a: (gate, ""))
    lease = constants.LeaseRecord("env-01", "exclusive", "lease", "tester", 90, "", "", 0)
    text, image, meta = asyncio.run(core._capture_once_on_session(
        cdp, lease=lease, env_meta=None, mode="compact", full_ax=False, max_elements=10,
    ))
    if gate == "clear":
        assert f"[KEYBOARD_FOCUS: {expected or 'unavailable'}]" in text
    else:
        assert "KEYBOARD_FOCUS" not in text
    assert meta["keyboard_focus_ref"] == expected
    if changes_document or gate != "clear":
        assert meta["root_scroll_css"] is None
        assert "[ROOT_SCROLL: x=" not in text
    else:
        assert meta["root_scroll_css"] == {"x": 2, "y": 9}
        assert "[ROOT_SCROLL: x=2 y=9 CSS px]" in text
    assert image is None
    assert [call.args[0] for call in cdp.send.await_args_list] == [
        "Page.getLayoutMetrics", "Accessibility.getFullAXTree", "DOMSnapshot.captureSnapshot",
    ]


@pytest.mark.parametrize(("layout", "expected"), [
    ({"pageX": 0, "pageY": 0}, (0, 0)),
    ({"pageX": -0.5, "pageY": 22.25}, (-0.5, 22.25)),
    ({"pageX": 12}, None),
    ({"pageX": False, "pageY": 0}, None),
    ({"pageX": "12", "pageY": 0}, None),
    ({"pageX": float("inf"), "pageY": 0}, None),
    ({"pageX": 0, "pageY": float("nan")}, None),
    (None, None),
])
def test_root_scroll_only_uses_known_css_layout_viewport_values(layout, expected):
    metrics = {"cssVisualViewport": {"pageX": 11, "pageY": 17}}
    if layout is not None:
        metrics["cssLayoutViewport"] = layout
    assert observation.root_scroll_offset(metrics) == expected
