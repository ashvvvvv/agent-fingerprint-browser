"""Pointer dragging confined to one verified native HTML range control."""
from __future__ import annotations

import math
import re

from . import checkpoints, constants as const


_FIELDS = {"type", "action", "ref", "from_percent", "to_percent", "expect"}


def validate(step):
    ref = step.get("ref")
    start, end = step.get("from_percent"), step.get("to_percent")
    if (set(step) - _FIELDS or not isinstance(ref, str) or not re.fullmatch(r"@e[1-9][0-9]{0,2}", ref)
            or not all(type(v) in (int, float) and 0 <= v <= 100 for v in (start, end)) or start == end):
        raise const.HarnessError(
            "drag_slider requires a fresh @eN ref and distinct from_percent/to_percent numbers from 0 to 100.",
            "BAD_REQUEST", 400,
        )


async def drag_slider(cdp, step):
    ref = cdp.ref_table.get(int(step["ref"][2:]))
    if ref is None:
        raise const.StaleRefError(step["ref"])

    def unsafe():
        return const.HarnessError(
            "Drag requires one fully visible, unobstructed horizontal native range input.",
            "SLIDER_DRAG_UNSAFE", 409,
        )

    if (ref.in_subframe or not ref.backend_node_id or ref.role != "slider" or ref.tag.lower() != "input"
            or "disabled" in ref.states or "readonly" in ref.states):
        raise unsafe()

    def identity():
        return cdp.active_session_id, cdp.active_target_id, cdp.active_loader_id, cdp.active_url

    initial = identity()
    sid = initial[0]

    def current():
        return bool(sid and not cdp.open_dialogs and identity() == initial)

    async def read(method, params=None):
        return await cdp.send(method, params or {}, session_id=sid, timeout=4.0)

    params = {"backendNodeId": ref.backend_node_id}
    node = (await read("DOM.describeNode", params)).get("node") or {}
    pairs = node.get("attributes") or []
    attrs = dict(zip(pairs[::2], pairs[1::2]))
    if (node.get("localName") != "input" or attrs.get("type", "").lower() != "range"
            or "disabled" in attrs or "readonly" in attrs
            or attrs.get("aria-disabled", "").lower() == "true"):
        raise unsafe()

    quads = (await read("DOM.getContentQuads", params)).get("quads") or []
    if len(quads) != 1 or len(quads[0]) != 8:
        raise unsafe()
    left, top, rx, ty, right, bottom, lx, by = quads[0]
    if (not all(math.isfinite(v) for v in quads[0])
            or max(abs(rx-right), abs(ty-top), abs(lx-left), abs(by-bottom)) > 1
            or not (1 <= left < right <= cdp.css_w - 1 and 1 <= top < bottom <= cdp.css_h - 1)
            or right-left < max(12, 2*(bottom-top))):
        raise unsafe()
    def x_at(percent):
        return round(left + 2 + (right-left-4)*percent/100)
    start, end = x_at(step["from_percent"]), x_at(step["to_percent"])
    y = round((top+bottom)/2)
    if start == end:
        raise unsafe()
    for x in {start, end, round((start+end)/2)}:
        hit = await read("DOM.getNodeForLocation", {"x": x, "y": y, "includeUserAgentShadowDOM": False})
        if hit.get("backendNodeId") != ref.backend_node_id:
            raise unsafe()

    # Check live page signals, not only the cached state from fp_observe.
    gate = await checkpoints.check_page(cdp, {}, refresh=False)
    if gate.gate_reason:
        return gate.gate_reason
    if gate.code or not current():
        raise unsafe()

    async def event(event_type, x, buttons):
        await read("Input.dispatchMouseEvent", {
            "type": event_type, "x": x, "y": y, "button": "left",
            "buttons": buttons, "force": 0.5 if buttons else 0, "pointerType": "mouse", "clickCount": 1 if event_type != "mouseMoved" else 0,
        })

    last_x = start
    try:
        await event("mousePressed", start, 1)
        if not current():
            raise unsafe()
        await event("mouseMoved", end, 1)
        last_x = end
        if not current():
            raise unsafe()
    except BaseException:
        if current():
            try:
                await event("mouseReleased", last_x, 0)
                cdp.last_mouse_xy = (last_x, y)
            except Exception:
                # Best effort only; keep the original action/cancellation error.
                pass
        raise
    await event("mouseReleased", last_x, 0)
    cdp.last_mouse_xy = (last_x, y)
