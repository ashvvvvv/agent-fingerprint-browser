"""Constrained native slider drag; no raw coordinate or challenge actions."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from test_checked_batches import fixture_page
from fp_harness_pkg import constants as const, harness
from fp_harness_pkg import slider


STEP = {"type": "drag_slider", "ref": "@e1", "from_percent": 20, "to_percent": 75}


def setup_page(*, label="Volume", tag="input", block_point=False, navigate=False):
    page = fixture_page(label)
    page.ref_table[1] = const.InteractiveRef(1, 21, "slider", tag, label, "20", (10, 10, 200, 30), (110, 25))
    events = []

    async def send(method, params=None, **_kwargs):
        if method == "DOM.describeNode":
            return {"node": {"localName": tag, "attributes": ["type", "range"]}}
        if method == "DOM.getContentQuads":
            return {"quads": [[10, 10, 210, 10, 210, 40, 10, 40]]}
        if method == "DOM.getNodeForLocation":
            return {"backendNodeId": 999 if block_point else 21}
        if method == "Accessibility.getFullAXTree":
            return {"nodes": [{"name": {"value": label}}]}
        assert method == "Input.dispatchMouseEvent"
        events.append(params)
        if navigate and params["type"] == "mousePressed":
            page.active_loader_id = "another-document"
        return {}

    page.send = send
    return page, events


def test_native_slider_press_move_release():
    page, events = setup_page()
    asyncio.run(slider.drag_slider(page, STEP))
    assert [(e["type"], e["buttons"]) for e in events] == [
        ("mousePressed", 1), ("mouseMoved", 1), ("mouseReleased", 0),
    ]
    assert [e["x"] for e in events] == [51, 159, 159]
    assert all(e["y"] == 25 for e in events)
    assert events[1]["button"] == "left" and events[1]["force"] > 0


@pytest.mark.parametrize("changes", [{"x": 20}, {"from_percent": False}, {"to_percent": 101}, {"ref": "e1"}])
def test_bad_drag_rejected_before_first_batch_action(changes):
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock()
    with pytest.raises(const.HarnessError) as err:
        asyncio.run(core.act("env-01", [{"type": "click", "ref": "@e1"}, {**STEP, **changes}]))
    assert err.value.error_code == "BAD_REQUEST"
    core._get_exclusive_session.assert_not_awaited()


@pytest.mark.parametrize("kwargs", [{"tag": "div"}, {"block_point": True}])
def test_non_native_or_occluded_drag_no_input(kwargs):
    page, events = setup_page(**kwargs)
    with pytest.raises(const.HarnessError, match="native range"):
        asyncio.run(slider.drag_slider(page, STEP))
    assert events == []


def test_navigation_during_drag_does_not_send_more_input_into_new_page():
    page, events = setup_page(navigate=True)
    with pytest.raises(const.HarnessError):
        asyncio.run(slider.drag_slider(page, STEP))
    assert [e["type"] for e in events] == ["mousePressed"]


def test_live_gate_blocks_slider_drag_without_creating_handoff():
    page, events = setup_page(label="Verify you are human")
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    core.request_handoff = AsyncMock()
    _, _, result = asyncio.run(core.act("env-01", [STEP], observe_after="none"))
    assert result["executed_steps"] == 0
    assert result["next_action"] == "notify_user_in_chat"
    assert not events
    core.request_handoff.assert_not_awaited()


def test_failed_move_releases_button_without_replaying_press():
    page, events = setup_page()
    original = page.send

    async def send(method, params=None, **kwargs):
        if method == "Input.dispatchMouseEvent" and params["type"] == "mouseMoved":
            raise TimeoutError("move response lost")
        return await original(method, params, **kwargs)

    page.send = send
    with pytest.raises(TimeoutError, match="move response lost"):
        asyncio.run(slider.drag_slider(page, STEP))
    assert [e["type"] for e in events] == ["mousePressed", "mouseReleased"]
