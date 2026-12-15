"""Unmarked list sorting, panel hints and bounded page status readback."""
import asyncio

import pytest

from fp_harness_pkg import constants, dragdrop, observation
from test_dragdrop import STEP, setup_page


def rows_snapshot(*, move=False, change=False, parent_grab=False):
    return {
        "strings": ["UL", "LI", "block", "visible", "1", "auto", "grab", "aria-label", "Target 1", "Target 2", "Other"],
        "documents": [{
            "nodes": {"nodeName": [0, 1, 1, 0], "backendNodeId": [20, 21, 22, 23],
                      "parentIndex": [-1, 0, 3 if move else 0, -1],
                      "attributes": [[], [7, 8], [7, 10 if change else 9], []]},
            "layout": {"nodeIndex": [0, 1, 2],
                       "styles": [[2, 3, 4, 5, 6 if parent_grab else 5, 3, 3],
                                  [2, 3, 4, 5, 6, 3, 3], [2, 3, 4, 5, 6, 3, 3]],
                       "bounds": [[70, 330, 340, 150], [80, 340, 80, 40], [400, 40, 80, 40]]},
        }],
    }


def row_refs(snapshot):
    refs, _, _ = observation._extract_candidates_from_snapshot(
        snapshot, {}, css_w=800, css_h=600, page_scroll_x=0, page_scroll_y=0, dpr=1,
    )
    return sorted(refs, key=lambda r: r.backend_node_id)


def test_inherited_parent_grab_cursor_does_not_publish_sortable_rows():
    refs = row_refs(rows_snapshot(parent_grab=True))
    assert all(not any(state.startswith("sort-group=") for state in ref.states) for ref in refs)


@pytest.mark.parametrize("change", ["unrelated", "renamed", "different-group", "parent-changed", "disabled",
                                    "native-html-drag", "wrong-tag", "not-grabbable", "old-result", "placement",
                                    "hover-reparent", "covered", "title-only", "new-document", "covered-during-move"])
def test_sort_fails_closed_when_live_conditions_change(change):
    page, events = setup_page(covered=change == "covered")
    a, b = row_refs(rows_snapshot())
    a.index, b.index = 1, 2
    page.ref_table = {1: a, 2: b}
    step = dict(STEP)
    if change == "different-group":
        b.states = ["sort-group=2"]
    if change == "old-result":
        step["expect"] = {"accessible_text_equals": "Card ready"}
    if change == "title-only":
        step["expect"] = {"title_contains": "Later"}
    if change == "placement":
        step.update(drop_x_percent=20, drop_y_percent=30)
    original = page.send

    async def send(method, params=None, **kwargs):
        if method == "DOMSnapshot.captureSnapshot":
            snap = rows_snapshot(move=change == "unrelated" or (change == "hover-reparent" and bool(events)),
                                 change=change == "renamed")
            doc = snap["documents"][0]
            if change == "parent-changed":
                doc["nodes"]["backendNodeId"][0] = 24
            if change in ("disabled", "native-html-drag"):
                snap["strings"].extend(["disabled" if change == "disabled" else "draggable", "true"])
                doc["nodes"]["attributes"][1].extend([11, 12])
            if change == "wrong-tag":
                snap["strings"][1] = "CANVAS"
            if change == "not-grabbable":
                snap["strings"][6] = "pointer"
            if change == "new-document":
                page.active_loader_id = "different"
            return snap
        if method == "DOM.describeNode":
            return {"node": {"localName": "li", "backendNodeId": params["backendNodeId"]}}
        if change == "covered-during-move" and method == "DOM.getNodeForLocation" and len(events) >= 3:
            return {"backendNodeId": 99}
        return await original(method, params, **kwargs)

    page.send = send
    with pytest.raises(constants.HarnessError) as exc:
        asyncio.run(dragdrop.drag_to(page, step))
    assert exc.value.error_code == "DRAG_TARGET_UNSAFE"
    if change == "covered-during-move":
        assert events[-1]["type"] == "mouseReleased"
        assert (events[-1]["x"], events[-1]["y"]) == (120, 360)
    else:
        assert all(e["type"] == "mouseMoved" and not e["buttons"] for e in events)


@pytest.mark.parametrize("scroll, styles, expected", [
    ([20, 40, 300, 600], [0, 1], ["scroll-x=10/100", "scroll-y=20/250"]),
    ([0, 0, 100, 100], [0, 0], []),
    ([0, 2, 300, 600], [2, 2], []),
    ([0, float("nan"), 100, 600], [0, 0], []),
    ([], [0, 0], []),
])
def test_only_report_known_wheel_scroll_ranges(scroll, styles, expected):
    layout = {"scrollRects": [scroll], "clientRects": [[2, 2, 100, 100]]}
    assert observation._panel_state(layout, 0, ["auto", "scroll", "hidden"], [-1] * 5 + styles, 2) == expected


def test_read_status_in_order_through_ignored_wrappers_without_copying_form_values():
    def node(i, role, name="", children=(), **props):
        return {"nodeId": i, "role": {"value": role}, "name": {"value": name}, "childIds": children, **props}
    snapshot = {"nodes": [node(1, "status", "Receipt", (2, 3, 4)), node(2, "StaticText", "Saved"),
                          node(3, "none", children=(5, 6), ignored=True), node(4, "textbox", value={"value": "private"}),
                          node(5, "StaticText", "1"), node(6, "StaticText", "ignored", ignored=True),
                          node(7, "alert", children=(7,)), node(8, "status", children=(9,)),
                          node(9, "StaticText", "A" * 200)]}
    assert observation.live_messages(snapshot) == ["Receipt Saved 1", "A" * 160]
