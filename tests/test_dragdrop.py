"""Cross-page and ambiguous drag endpoints never receive pointer input."""
import asyncio

import pytest

from test_checked_batches import fixture_page
from fp_harness_pkg import constants as const, dragdrop, harness
from unittest.mock import AsyncMock

STEP = {"type": "drag_to", "ref": "@e1", "target_ref": "@e2",
        "expect": {"accessible_text_contains": "Card moved"}}


def setup_page(unmarked=False, covered=False, subframe=False, gate=False, board=False, member=True, skewed=False):
    page = fixture_page("Card ready")
    coords = {21: (80, 340), 22: (400, 40)}
    for index, (node, (x, y)) in enumerate(coords.items(), 1):
        page.ref_table[index] = const.InteractiveRef(
            index, node, "button", "div", f"Target {index}", "", (x, y, 80, 40), (x+40, y+20),
            in_subframe=index == 2 and subframe,
        )
    events = []
    async def send(method, params=None, **_):
        if method == "Accessibility.getFullAXTree":
            text = "Verify you are human" if gate else "Card ready"
            return {"nodes": [{"name": {"value": text}}]}
        if method == "DOM.describeNode":
            node = params["backendNodeId"]
            attrs = ["data-fp-drag-source" if node == 21 else "data-fp-drop-target", ""]
            if board:
                attrs += ["data-fp-placement-card" if node == 21 else "data-fp-placement-board", ""]
            children = [{"backendNodeId": 21, "localName": "div"}] if board and member and node == 22 else []
            return {"node": {"localName": "div", "backendNodeId": node, "children": children,
                             "attributes": [] if unmarked and node == 22 else attrs}}
        if method == "DOM.getContentQuads":
            x, y = coords[params["backendNodeId"]]
            return {"quads": [[x, y, x+80, y + (5 if skewed and params["backendNodeId"] == 22 else 0),
                                x+80, y+40, x, y+40]]}
        if method == "Page.getLayoutMetrics":
            return {"cssVisualViewport": {"pageX": 0, "pageY": 0, "scale": 1}}
        if method == "DOM.getNodeForLocation":
            return {"backendNodeId": 21 if params["x"] < 300 else (99 if covered else 22)}
        assert method == "Input.dispatchMouseEvent"
        events.append(params)
        return {}
    page.send = send
    return page, events


def test_drag_from_bottom_left_to_top_right():
    page, events = setup_page()
    asyncio.run(dragdrop.drag_to(page, STEP))
    assert [(e["type"], e["x"], e["y"], e["buttons"]) for e in events] == [
        ("mouseMoved", 120, 360, 0), ("mousePressed", 120, 360, 1),
        ("mouseMoved", 280, 210, 1), ("mouseMoved", 440, 60, 1), ("mouseReleased", 440, 60, 0),
    ]


@pytest.mark.parametrize("kwargs", [{"unmarked":True}, {"covered":True}, {"subframe":True}])
def test_bad_endpoint_rejected_without_input(kwargs):
    page, events = setup_page(**kwargs)
    with pytest.raises(const.HarnessError) as err:
        asyncio.run(dragdrop.drag_to(page, STEP))
    assert err.value.error_code == "DRAG_TARGET_UNSAFE"
    assert not events


def test_gate_detected_on_fresh_read_remains_chat_only():
    page, events = setup_page(gate=True)
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    core.request_handoff = AsyncMock()
    _, _, result = asyncio.run(core.act("env-01", [STEP], observe_after="none"))
    assert result["executed_steps"] == 0
    assert result["next_action"] == "notify_user_in_chat"
    core.request_handoff.assert_not_awaited()
    assert not events


def test_drag_requires_postcondition_no_earlier_input():
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock()
    with pytest.raises(const.HarnessError):
        asyncio.run(core.act("env-01", [{"type":"click"}, {k:v for k,v in STEP.items() if k != "expect"}]))
    core._get_exclusive_session.assert_not_awaited()


def test_pacing_is_bounded_and_does_not_change_path_or_button_sequence(monkeypatch):
    page, events = setup_page()
    samples = iter((0.008, 0.020))
    paused = []

    def pick(low, high):
        assert (low, high) == (0.008, 0.020)
        return next(samples)

    async def sleep(value):
        paused.append((value, events[-1]["type"], events[-1]["buttons"]))

    monkeypatch.setattr(dragdrop.random, "uniform", pick)
    monkeypatch.setattr(dragdrop.asyncio, "sleep", sleep)
    asyncio.run(dragdrop.drag_to(page, STEP))
    assert paused == [(0.008, "mousePressed", 1), (0.020, "mouseMoved", 1)]
    assert [(e["x"], e["y"]) for e in events] == [
        (120, 360), (120, 360), (280, 210), (440, 60), (440, 60),
    ]


PLACEMENT = {**STEP, "drop_x_percent": 85, "drop_y_percent": 15}


def test_opted_in_board_uses_position_relative_to_its_rectangle():
    page, events = setup_page(board=True)
    dragdrop.validate(PLACEMENT)
    asyncio.run(dragdrop.drag_to(page, PLACEMENT))
    assert [(e["x"], e["y"]) for e in events if e["type"] == "mouseReleased"] == [(468, 46)]


@pytest.mark.parametrize("kwargs", [
    {}, {"board": True, "member": False}, {"board": True, "skewed": True},
    {"board": True, "covered": True}, {"board": True, "subframe": True},
])
def test_placement_never_starts_if_board_or_landing_cannot_be_confirmed(kwargs):
    page, events = setup_page(**kwargs)
    with pytest.raises(const.HarnessError) as err:
        asyncio.run(dragdrop.drag_to(page, PLACEMENT))
    assert err.value.error_code == "DRAG_TARGET_UNSAFE"
    assert not events


@pytest.mark.parametrize("fields", [
    {"drop_x_percent": 30}, {"drop_x_percent": 30, "drop_y_percent": True},
    {"drop_x_percent": -5, "drop_y_percent": 60}, {"drop_x_percent": 1, "drop_y_percent": float("nan")},
])
def test_placement_coordinate_validation(fields):
    with pytest.raises(const.HarnessError) as err:
        dragdrop.validate({**STEP, **fields})
    assert err.value.error_code == "BAD_REQUEST"


def test_placement_uses_same_verification_gate():
    page, events = setup_page(board=True, gate=True)
    assert asyncio.run(dragdrop.drag_to(page, PLACEMENT)) == "captcha_challenge"
    assert not events
