"""Keyboard-first, verified selection of native checkbox and radio controls."""
import asyncio
import re

from . import checkpoints, constants as const, input_dispatch as inp

_FIELDS = {"type", "action", "ref", "checked", "expect", "expect_timeout_ms"}


def validate(step):
    ref = step.get("ref")
    if (set(step) - _FIELDS or not isinstance(ref, str) or not re.fullmatch(r"@e[1-9][0-9]{0,2}", ref)
            or type(step.get("checked")) is not bool):
        raise const.HarnessError("set_checked requires a fresh @eN ref and checked=true or false.", "BAD_REQUEST", 400)


async def set_checked(cdp, step):
    ref = cdp.ref_table.get(int(step["ref"][2:]))
    if ref is None:
        raise const.StaleRefError(step["ref"])

    def unsafe():
        return const.HarnessError(
            "Cannot verify a stable, enabled native choice control; observe before trying again.", "CHOICE_UNSAFE", 409,
        )

    target_type = ref.role.lower()
    if (ref.in_subframe or ref.frame_offset != (0.0, 0.0) or not ref.backend_node_id
            or ref.tag.lower() != "input" or target_type not in ("checkbox", "radio")
            or any(state in ref.states for state in ("disabled", "readonly"))):
        raise unsafe()

    desired = step["checked"]
    if target_type == "radio" and not desired:
        raise const.HarnessError("Use checked=true on the radio option to select; false is only for checkboxes.",
                                 "BAD_REQUEST", 400)

    def identity():
        return cdp.active_session_id, cdp.active_target_id, cdp.active_loader_id, cdp.active_url

    initial = identity()
    sid = initial[0]

    def current():
        if not sid or not initial[1] or cdp.open_dialogs or identity() != initial:
            raise unsafe()

    async def read(method, params):
        current()
        result = await cdp.send(method, params, session_id=sid, timeout=4.0)
        current()
        return result

    current()
    gate = await checkpoints.check_page(cdp, {}, refresh=False)
    if gate.gate_reason:
        return gate.gate_reason
    if gate.code:
        raise unsafe()

    params = {"backendNodeId": ref.backend_node_id}
    async def read_ax():
        return await read("Accessibility.getPartialAXTree", {**params, "fetchRelatives": False})

    # Both reads use the same backend node and active document. Only the
    # read-only preflight overlaps; focus and all input remain ordered.
    tasks = [asyncio.create_task(read("DOM.describeNode", params)), asyncio.create_task(read_ax())]
    try:
        dom, first_ax = await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    current()
    node = dom.get("node") or {}
    attrs = node.get("attributes") or []
    attrs = dict(zip(attrs[::2], attrs[1::2]))
    if (node.get("localName") != "input" or attrs.get("type", "").lower() != target_type
            or "disabled" in attrs or "readonly" in attrs or attrs.get("aria-disabled") == "true"):
        raise unsafe()

    def status(page):
        for item in page.get("nodes") or []:
            if (item.get("backendDOMNodeId") != ref.backend_node_id or item.get("ignored")
                    or (item.get("role") or {}).get("value") != target_type):
                continue
            props = {k.get("name"): (k.get("value") or {}).get("value") for k in (item.get("properties") or [])}
            if props.get("disabled") or props.get("readonly"):
                raise unsafe()
            checked = props.get("checked")
            if checked is True or checked == "true":
                return True, props.get("focused") is True
            if checked is False or checked == "false":
                return False, props.get("focused") is True
        raise unsafe()  # indeterminate, detached or ambiguous

    checked, focused = status(first_ax)
    if checked == desired:
        return None  # do not even focus an already-correct control
    if not focused:
        await read("DOM.focus", params)
        checked, focused = status(await read_ax())
        if checked == desired:
            return None
        if not focused:
            raise unsafe()
    # Check after focus, which can run page handlers. Never retry Space.
    await inp.dispatch_key_chord(cdp, "Space")
    checked, _ = status(await read_ax())
    if checked != desired:
        raise const.HarnessError("The page did not confirm the requested state. Do not retry blindly.",
                                 "CHOICE_NOT_CONFIRMED", 409)
    return None
