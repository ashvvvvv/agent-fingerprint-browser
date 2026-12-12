"""A referenced click checks the current receiver after moving and before pressing."""
import asyncio

import pytest

from fp_harness_pkg import constants as const, input_dispatch as inp
from test_checked_batches import fixture_page

REF = const.InteractiveRef(1, 21, "button", "button", "Continue", "", (30, 30, 40, 20), (50, 40))


def fixture(hits, *, child=None, scroll=(0, 0), move_navigation=False):
    page = fixture_page("form")
    commands = []
    hits = iter(hits)

    async def send(method, params=None, **_):
        commands.append((method, params))
        if method == "Input.dispatchMouseEvent":
            if move_navigation and params["type"] == "mouseMoved":
                page.active_loader_id = "new document"
            return {}
        if method == "Page.getLayoutMetrics":
            return {"cssVisualViewport": {"pageX": scroll[0], "pageY": scroll[1], "scale": 1}}
        if method == "DOM.getNodeForLocation":
            return {"backendNodeId": next(hits)}
        assert method == "DOM.describeNode"
        return {"node": {"backendNodeId": 21, "children": [{"backendNodeId": child}]}}
    page.send = send
    return page, commands


def test_overlay_appearing_after_move_prevents_all_presses():
    page, commands = fixture([42])
    with pytest.raises(const.HarnessError) as err:
        asyncio.run(inp.dispatch_mouse_click_sequence(page, 50, 40, target_ref=REF))
    assert err.value.error_code == "POINTER_TARGET_BLOCKED"
    assert err.value.details["completed_clicks"] == 0
    assert [p["type"] for m, p in commands if m.startswith("Input.")] == ["mouseMoved"]


def test_button_child_is_allowed_and_document_viewport_coordinates_agree():
    page, commands = fixture([42, 42], child=42, scroll=(5.25, 83.5))
    asyncio.run(inp.dispatch_mouse_click_sequence(page, 50, 40, target_ref=REF))
    assert [p for m, p in commands if m == "DOM.getNodeForLocation"] == [{"x": 55, "y": 124}] * 2
    inputs = [p for m, p in commands if m.startswith("Input.")]
    assert [p["type"] for p in inputs] == ["mouseMoved"] + ["mousePressed", "mouseReleased"]
    assert [(p["x"], p["y"]) for p in inputs[-2:]] == [(49.75, 40.5)] * 2


def test_second_press_is_stopped_when_first_click_covers_target():
    page, commands = fixture([21, 42])
    with pytest.raises(const.HarnessError) as err:
        asyncio.run(inp.dispatch_mouse_click_sequence(page, 50, 40, target_ref=REF, click_count=2))
    assert err.value.details["completed_clicks"] == 1
    assert [p["type"] for m, p in commands if m.startswith("Input.")][-2:] == ["mousePressed", "mouseReleased"]


def test_rehit_after_descendant_lookup_catches_changed_receiver():
    page, commands = fixture([42, 77], child=42)
    with pytest.raises(const.HarnessError) as err:
        asyncio.run(inp.dispatch_mouse_click_sequence(page, 50, 40, target_ref=REF))
    assert err.value.error_code == "POINTER_TARGET_BLOCKED"
    assert all(p["type"] == "mouseMoved" for m, p in commands if m.startswith("Input."))


def test_document_change_after_move_prevents_presses():
    page, commands = fixture([], move_navigation=True)
    with pytest.raises(const.HarnessError) as err:
        asyncio.run(inp.dispatch_mouse_click_sequence(page, 50, 40, target_ref=REF))
    assert err.value.error_code == "POINTER_TARGET_BLOCKED"
    assert all(m == "Input.dispatchMouseEvent" and p["type"] == "mouseMoved" for m, p in commands)


def test_hover_does_not_press_or_trigger_receiver_check():
    page, commands = fixture([])
    asyncio.run(inp.dispatch_mouse_click_sequence(page, 50, 40, target_ref=REF, hover_only=True))
    assert all(m == "Input.dispatchMouseEvent" and p["type"] == "mouseMoved" for m, p in commands)


def test_verified_click_only_moves_at_destination_but_coordinate_click_keeps_path():
    for ref, count in ((REF, 1), (None, 3)):
        page, commands = fixture([21] if ref else [])
        page.last_mouse_xy = (10, 10)
        asyncio.run(inp.dispatch_mouse_click_sequence(page, 50, 40, target_ref=ref))
        moves = [p for m, p in commands if m.startswith("Input.") and p["type"] == "mouseMoved"]
        assert len(moves) == count
        assert (moves[-1]["x"], moves[-1]["y"]) == (50, 40)
        assert page.last_mouse_xy == (50, 40)


@pytest.mark.parametrize("changed", [False, True])
def test_parallel_hit_read_uses_fresh_metrics_and_discards_outdated_result(changed):
    async def run():
        page, _ = fixture([])
        page.pointer_viewport_hint = (inp._pointer_identity(page), (0, 0))
        started = asyncio.Event()
        targets = []

        async def send(method, params=None, **_):
            if method == "Page.getLayoutMetrics":
                await started.wait()  # proof the hit was issued while the metrics read was outstanding
                return {"cssVisualViewport": {"pageX": 0, "pageY": 130 if changed else 0}}
            if method == "DOM.getNodeForLocation":
                targets.append(params["y"])
                started.set()
                return {"backendNodeId": (21 if params["y"] == 40 else 72)}
            assert method in ("DOM.describeNode", "Input.dispatchMouseEvent")
            if method == "DOM.describeNode":
                return {"node": {"backendNodeId": 21}}

        page.send = send
        call = inp.dispatch_mouse_click_sequence(page, 50, 40, target_ref=REF)
        if changed:
            with pytest.raises(const.HarnessError) as err:
                await asyncio.wait_for(call, timeout=1)
            assert err.value.error_code == "POINTER_TARGET_BLOCKED"
            assert err.value.details["completed_clicks"] == 0
            assert targets == [40, 170]
        else:
            await asyncio.wait_for(call, timeout=1)
            assert targets == [40]

    asyncio.run(run())


def test_scroll_hint_from_other_document_cannot_start_a_hit():
    page, commands = fixture([21], scroll=(0, 100))
    page.pointer_viewport_hint = (("session", "tab", "previous-loader", page.active_url), (0,0))
    asyncio.run(inp.dispatch_mouse_click_sequence(page, 50, 40, target_ref=REF))
    assert [p for m, p in commands if m == "DOM.getNodeForLocation"] == [{"x":50,"y":140}]
