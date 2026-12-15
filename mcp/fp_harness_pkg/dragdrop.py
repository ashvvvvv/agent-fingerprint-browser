"""Pointer drag between marked controls or sibling grabbable list items in one document."""
from __future__ import annotations

import asyncio
import math
import random
import re

from . import checkpoints, constants as const, observation

_FIELDS = {"type", "action", "ref", "target_ref", "expect", "expect_timeout_ms", "drop_x_percent", "drop_y_percent"}
_REF = re.compile(r"@e[1-9][0-9]{0,2}")
_MOVE_PAUSE = (0.008, 0.020)


def validate(step):
    refs = step.get("ref"), step.get("target_ref")
    if (set(step) - _FIELDS or any(not isinstance(ref, str) or not _REF.fullmatch(ref) for ref in refs)
            or refs[0] == refs[1] or "expect" not in step):
        raise const.HarnessError(
            "drag_to needs distinct fresh ref/target_ref and a result checkpoint (expect).",
            "BAD_REQUEST", 400,
        )

    if ("drop_x_percent" in step or "drop_y_percent" in step) and (
            not all(type(step.get(axis)) in (int, float) and 1 <= step[axis] <= 99
                    for axis in ("drop_x_percent", "drop_y_percent"))):
        raise const.HarnessError("Board placement needs both drop percentages between 1 and 99.",
                                 "BAD_REQUEST", 400)


async def drag_to(cdp, step):
    def unsafe():
        return const.HarnessError(
            "Use visible drag-source and drop-target refs or two rows from one sort-group. Observe before retrying.",
            "DRAG_TARGET_UNSAFE", 409,
        )

    def identity():
        return cdp.active_session_id, cdp.active_target_id, cdp.active_loader_id, cdp.active_url

    initial = identity()
    sid = initial[0]
    placement = "drop_x_percent" in step
    source = cdp.ref_table.get(int(step["ref"][2:]))
    if source is None:
        raise const.StaleRefError(step["ref"])

    target = cdp.ref_table.get(int(step["target_ref"][2:]))
    if target is None:
        raise const.StaleRefError(step["target_ref"])
    sorting = any(state.startswith("sort-group=") for state in source.states + target.states)
    if sorting:
        groups = {state for state in source.states if state.startswith("sort-group=")}
        if (placement or len(groups) != 1 or not groups.intersection(target.states)
                or not source.sort_parent_id or source.sort_parent_id != target.sort_parent_id
                or any(r.tag != "LI" or r.in_subframe or not r.name or "disabled" in r.states for r in (source, target))
                or not checkpoints.text_condition(step["expect"])):
            raise unsafe()

    def current():
        return bool(sid and initial == identity() and not cdp.open_dialogs)

    async def send(method, params):
        if not current():
            raise unsafe()
        response = await cdp.send(method, params, session_id=sid, timeout=4.0)
        if not current():
            raise unsafe()
        return response

    async def check_rows():
        # Re-read the live parent relationship and computed cursors. Never
        # authorize a drag solely from the labels of an older observation.
        snapshot = await send("DOMSnapshot.captureSnapshot", observation.SNAPSHOT_OPTIONS)
        refs, parents, _ = observation._extract_candidates_from_snapshot(
            snapshot, {}, css_w=cdp.css_w, css_h=cdp.css_h, page_scroll_x=0, page_scroll_y=0, dpr=cdp.dpr,
        )
        eligible = {r.backend_node_id: r for r in refs if not r.in_subframe
                    and any(state.startswith("sort-group=") for state in r.states)}
        a, b = source.backend_node_id, target.backend_node_id
        if (parents.get(a) != source.sort_parent_id or parents.get(a) != parents.get(b)
                or a not in eligible or b not in eligible
                or any(r.name and eligible[r.backend_node_id].name != r.name for r in (source, target))):
            raise unsafe()

    async def viewport():
        vp = (await send("Page.getLayoutMetrics", {})).get("cssVisualViewport") or {}
        sx, sy = vp.get("pageX"), vp.get("pageY")
        if (vp.get("scale", 1) != 1
                or any(type(v) not in (int, float) or not math.isfinite(v) for v in (sx, sy))):
            raise unsafe()
        return sx, sy

    async def point(ref_text, marker):
        ref = cdp.ref_table.get(int(ref_text[2:]))
        if ref is None:
            raise const.StaleRefError(ref_text)
        if ref.in_subframe or ref.frame_offset != (0.0, 0.0) or not ref.backend_node_id:
            raise unsafe()
        params = {"backendNodeId": ref.backend_node_id}
        dom, geometry, (sx, sy) = await observation.gather_reads(
            send("DOM.describeNode", {**params, "depth": 2}), send("DOM.getContentQuads", params), viewport(),
        )
        node = dom.get("node") or {}
        attrs = node.get("attributes") or []
        attrs = dict(zip(attrs[::2], attrs[1::2]))
        endpoint_ok = node.get("localName") == "li" if sorting else marker in attrs
        if (not endpoint_ok
                or node.get("backendNodeId") != ref.backend_node_id
                or "disabled" in attrs or attrs.get("aria-disabled", "").lower() == "true"
                or node.get("localName") in {"input", "iframe", "canvas", "object", "embed"}):
            raise unsafe()
        board_target = placement and marker == "data-fp-drop-target"
        if placement:
            if node.get("localName") not in {"div", "section"}:
                raise unsafe()
            if board_target:
                if ("data-fp-placement-board" not in attrs or not any(
                        child.get("backendNodeId") == source.backend_node_id
                        for child in node.get("children") or [])):
                    raise unsafe()
            elif "data-fp-placement-card" not in attrs:
                raise unsafe()
        quads = geometry.get("quads") or []
        if len(quads) != 1 or len(quads[0]) != 8 or not all(math.isfinite(v) for v in quads[0]):
            raise unsafe()
        quad = quads[0]
        if board_target:
            left, top, rx, ty, right, bottom, lx, by = quad
            if (max(abs(rx - right), abs(ty - top), abs(lx - left), abs(by - bottom)) > 0.01
                    or not (0 <= left < right <= cdp.css_w and 0 <= top < bottom <= cdp.css_h)):
                raise unsafe()
            x = round(left + (right - left) * step["drop_x_percent"] / 100)
            y = round(top + (bottom - top) * step["drop_y_percent"] / 100)
            if not (left < x < right and top < y < bottom):
                raise unsafe()
        else:
            x = round(sum(quad[::2]) / 4)
            y = round(sum(quad[1::2]) / 4)
        if not (1 <= x < cdp.css_w - 1 and 1 <= y < cdp.css_h - 1):
            raise unsafe()

        # Accept the element or an ordinary descendant, but not another
        # interactive control covering its center.
        def allowed(n, root=False):
            if not root and n.get("localName") in {"a", "button", "input", "select", "textarea", "iframe", "canvas"}:
                return
            yield n.get("backendNodeId")
            for child in n.get("children") or []:
                yield from allowed(child)

        hx, hy = round(x + sx), round(y + sy)
        hit = await send("DOM.getNodeForLocation", {"x": hx, "y": hy, "includeUserAgentShadowDOM": False})
        bnid = hit.get("backendNodeId")
        if board_target and bnid != ref.backend_node_id:
            raise unsafe()  # A board placement must land on empty board space.
        allowed_nodes = set(allowed(node, root=True))
        if sorting:
            row_nodes.update(n for n in allowed_nodes if n)
        if not bnid or bnid not in allowed_nodes:
            raise unsafe()
        return x, y

    async def endpoints():
        reads = [point(step["ref"], "data-fp-drag-source"), point(step["target_ref"], "data-fp-drop-target")]
        if sorting:
            row_nodes.clear()
            reads.append(check_rows())
        return (await observation.gather_reads(*reads))[:2]

    # A sort checkpoint must describe an actual change, not a label already on the page.
    gate = await checkpoints.check_page(cdp, checkpoints.text_condition(step["expect"]) if sorting else {}, refresh=False)
    if gate.gate_reason:
        return gate.gate_reason
    if gate.code != ("checkpoint_mismatch" if sorting else None) or not current():
        raise unsafe()
    row_nodes = set()
    start, end = await endpoints()
    if math.dist(start, end) < 12:
        raise unsafe()

    async def event(kind, xy, held):
        await send("Input.dispatchMouseEvent", {
            "type": kind, "x": xy[0], "y": xy[1],
            "button": "left" if held or kind != "mouseMoved" else "none",
            "buttons": int(held), "force": 0.5 if held else 0,
            "pointerType": "mouse", "clickCount": 0 if kind == "mouseMoved" else 1,
        })

    async def check_slot():
        # A moving preview may cover the destination. Only the original rows
        # or their non-interactive content may receive this pointer location.
        sx, sy = await viewport()
        hit = await send("DOM.getNodeForLocation", {"x": round(end[0] + sx), "y": round(end[1] + sy)})
        if hit.get("backendNodeId") not in row_nodes:
            raise unsafe()

    await event("mouseMoved", start, False)
    # Hover handlers can change an endpoint. Recheck before pressing.
    if await endpoints() != [start, end]:
        raise unsafe()
    last = start
    try:
        await event("mousePressed", start, True)
        await asyncio.sleep(random.uniform(*_MOVE_PAUSE))
        middle = tuple(round((a + b) / 2) for a, b in zip(start, end))
        await event("mouseMoved", middle, True)
        last = middle
        await asyncio.sleep(random.uniform(*_MOVE_PAUSE))
        # In a sortable list the destination itself can slide away as soon
        # as the pointer crosses it. Verify the original slot, not its new center.
        if not sorting and await point(step["target_ref"], "data-fp-drop-target") != end:
            raise unsafe()
        if sorting:
            await check_slot()
        await event("mouseMoved", end, True)
        if sorting:
            await check_slot()
        if placement and await point(step["target_ref"], "data-fp-drop-target") != end:
            raise unsafe()
        last = end
    except BaseException:
        if current():
            try:
                # Never silently commit a preview at an intermediate list slot.
                if sorting:
                    last = start
                await event("mouseReleased", last, False)
                cdp.last_mouse_xy = last
            except Exception:
                pass
        raise
    await event("mouseReleased", end, False)
    cdp.last_mouse_xy = end
