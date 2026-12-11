"""Pointer drag between two app-opted-in controls in one document."""
from __future__ import annotations

import asyncio
import math
import random
import re

from . import checkpoints, constants as const

_FIELDS = {"type", "action", "ref", "target_ref", "expect", "expect_timeout_ms"}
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


async def drag_to(cdp, step):
    def unsafe():
        return const.HarnessError(
            "Drag requires two visible, unobstructed, opted-in elements on the same page.",
            "DRAG_TARGET_UNSAFE", 409,
        )

    def identity():
        return cdp.active_session_id, cdp.active_target_id, cdp.active_loader_id, cdp.active_url

    initial = identity()
    sid = initial[0]

    def current():
        return bool(sid and initial == identity() and not cdp.open_dialogs)

    async def send(method, params):
        if not current():
            raise unsafe()
        return await cdp.send(method, params, session_id=sid, timeout=4.0)

    async def point(ref_text, marker):
        ref = cdp.ref_table.get(int(ref_text[2:]))
        if ref is None:
            raise const.StaleRefError(ref_text)
        if ref.in_subframe or ref.frame_offset != (0.0, 0.0) or not ref.backend_node_id:
            raise unsafe()
        params = {"backendNodeId": ref.backend_node_id}
        node = (await send("DOM.describeNode", {**params, "depth": 2})).get("node") or {}
        attrs = node.get("attributes") or []
        attrs = dict(zip(attrs[::2], attrs[1::2]))
        if (marker not in attrs or "disabled" in attrs or attrs.get("aria-disabled") == "true"
                or node.get("localName") in {"input", "iframe", "canvas", "object", "embed"}):
            raise unsafe()
        quads = (await send("DOM.getContentQuads", params)).get("quads") or []
        if len(quads) != 1 or len(quads[0]) != 8 or not all(math.isfinite(v) for v in quads[0]):
            raise unsafe()
        x = round(sum(quads[0][::2]) / 4)
        y = round(sum(quads[0][1::2]) / 4)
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

        hit = await send("DOM.getNodeForLocation", {"x": x, "y": y, "includeUserAgentShadowDOM": False})
        bnid = hit.get("backendNodeId")
        if not bnid or bnid not in set(allowed(node, root=True)):
            raise unsafe()
        return x, y

    gate = await checkpoints.check_page(cdp, {}, refresh=False)
    if gate.gate_reason:
        return gate.gate_reason
    if gate.code or not current():
        raise unsafe()
    start = await point(step["ref"], "data-fp-drag-source")
    end = await point(step["target_ref"], "data-fp-drop-target")
    if math.dist(start, end) < 12:
        raise unsafe()

    async def event(kind, xy, held):
        await send("Input.dispatchMouseEvent", {
            "type": kind, "x": xy[0], "y": xy[1],
            "button": "left" if held or kind != "mouseMoved" else "none",
            "buttons": int(held), "force": 0.5 if held else 0,
            "pointerType": "mouse", "clickCount": 0 if kind == "mouseMoved" else 1,
        })

    await event("mouseMoved", start, False)
    # Hover handlers can change an endpoint. Recheck before pressing.
    if await point(step["ref"], "data-fp-drag-source") != start:
        raise unsafe()
    last = start
    try:
        await event("mousePressed", start, True)
        await asyncio.sleep(random.uniform(*_MOVE_PAUSE))
        middle = tuple(round((a + b) / 2) for a, b in zip(start, end))
        await event("mouseMoved", middle, True)
        last = middle
        await asyncio.sleep(random.uniform(*_MOVE_PAUSE))
        if await point(step["target_ref"], "data-fp-drop-target") != end:
            raise unsafe()
        await event("mouseMoved", end, True)
        last = end
    except BaseException:
        if current():
            try:
                # The owning app sees a release at the last confirmed point.
                await event("mouseReleased", last, False)
                cdp.last_mouse_xy = last
            except Exception:
                pass
        raise
    await event("mouseReleased", end, False)
    cdp.last_mouse_xy = end
