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


_SELECT_KEYS = {"first": "Home", "last": "End", "next": "ArrowDown", "previous": "ArrowUp"}
_SELECT_FIELDS = {"type", "action", "ref", "select_move", "expected_label", "expect", "expect_timeout_ms"}


def validate_move_select(step):
    ref, movement, label = step.get("ref"), step.get("select_move"), step.get("expected_label")
    if (set(step) - _SELECT_FIELDS or not isinstance(ref, str) or not re.fullmatch(r"@e[1-9][0-9]{0,2}", ref)
            or not isinstance(movement, str) or movement not in _SELECT_KEYS
            or not isinstance(label, str) or not label.strip() or len(label) > 160):
        raise const.HarnessError("move_select requires a fresh ref, select_move, and an exact expected_label.",
                                 "BAD_REQUEST", 400)


async def move_select(cdp, step):
    """Drive one native keyboard transition and verify the displayed result."""
    ref = cdp.ref_table.get(int(step["ref"][2:]))
    if ref is None:
        raise const.StaleRefError(step["ref"])

    def unsafe():
        return const.HarnessError("Cannot verify a closed, enabled native single-select. Observe again.",
                                 "SELECT_UNSAFE", 409)

    if (ref.in_subframe or ref.frame_offset != (0.0, 0.0) or not ref.backend_node_id
            or ref.tag.lower() != "select" or ref.role.lower() != "combobox"
            or any(state in ref.states for state in ("disabled", "readonly", "expanded"))):
        raise unsafe()

    def identity():
        return cdp.active_session_id, cdp.active_target_id, cdp.active_loader_id, cdp.active_url

    initial = identity()
    sid = initial[0]

    def current():
        if cdp.open_dialogs:
            raise const.HarnessError("A page dialog has paused input; observe before continuing.", "PAGE_DIALOG_INPUT", 409)
        if not sid or not initial[1] or identity() != initial:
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
    node = (await read("DOM.describeNode", params)).get("node") or {}
    attrs = node.get("attributes") or []
    attrs = dict(zip(attrs[::2], attrs[1::2]))
    if (node.get("localName") != "select" or "multiple" in attrs or "disabled" in attrs
            or attrs.get("size", "1").strip() not in ("", "0", "1") or "readonly" in attrs or attrs.get("aria-disabled") == "true"):
        raise unsafe()

    async def status():
        page = await read("Accessibility.getPartialAXTree", {**params, "fetchRelatives": False})
        for item in page.get("nodes") or []:
            if (item.get("backendDOMNodeId") != ref.backend_node_id or item.get("ignored")
                    or (item.get("role") or {}).get("value") != "combobox"):
                continue
            props = {k.get("name"): (k.get("value") or {}).get("value") for k in (item.get("properties") or [])}
            if props.get("disabled") or props.get("readonly") or props.get("expanded"):
                raise unsafe()
            current_label = (item.get("value") or {}).get("value")
            return current_label, props.get("focused") is True
        raise unsafe()

    expected = step["expected_label"]
    label, focused = await status()
    if label == expected:
        return None
    if not focused:
        await read("DOM.focus", params)
        label, focused = await status()
        if label == expected:
            return None
        if not focused:
            raise unsafe()
    await inp.dispatch_key_chord(cdp, _SELECT_KEYS[step["select_move"]])
    label, _ = await status()
    if label != expected:
        raise const.HarnessError(
            "The selected label did not match. The selection may have changed; observe before continuing.",
            "SELECT_NOT_CONFIRMED", 409,
        )
    return None


_BUTTON_FIELDS = {"type", "action", "ref", "expect", "expect_timeout_ms", "button_focus"}


def validate_activate_button(step):
    ref, expect = step.get("ref"), step.get("expect")
    if (set(step) - _BUTTON_FIELDS or not isinstance(ref, str) or not re.fullmatch(r"@e[1-9][0-9]{0,2}", ref)
            or step.get("button_focus", "current") not in ("current", "element")
            or not isinstance(expect, dict) or not ("accessible_text_contains" in expect or "accessible_text_equals" in expect)):
        raise const.HarnessError("activate_button requires a fresh ref and expect.accessible_text_contains or expect.accessible_text_equals.",
                                 "BAD_REQUEST", 400)


async def activate_button(cdp, step):
    """Press Enter once on a live-verified native, non-submit button."""
    ref = cdp.ref_table.get(int(step["ref"][2:]))
    if ref is None:
        raise const.StaleRefError(step["ref"])

    def unsafe():
        return const.HarnessError(
            "Cannot verify the intended focused native type=button. Use Tab and observe before continuing.",
            "BUTTON_UNSAFE", 409,
        )

    if (ref.in_subframe or ref.frame_offset != (0.0, 0.0) or not ref.backend_node_id
            or ref.tag.lower() != "button" or ref.role != "button" or not ref.name or "disabled" in ref.states):
        raise unsafe()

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
    text_spec = checkpoints.text_condition(step["expect"])
    params = {"backendNodeId": ref.backend_node_id}
    async def preflight():
        # Resolve the gate/result first so a failed speculative DOM read
        # cannot suppress the chat notification.
        dom_task = asyncio.create_task(read("DOM.describeNode", params))
        try:
            before = await checkpoints.check_page(cdp, text_spec, refresh=False)
            if before.gate_reason:
                return before.gate_reason
            if not before.code:
                raise const.HarnessError("Expected text was already present; no key sent. Use a newly visible result.",
                                         "BUTTON_RESULT_ALREADY_VISIBLE", 409)
            if before.code != "checkpoint_mismatch":
                raise unsafe()
            node = (await dom_task).get("node") or {}
        finally:
            if not dom_task.done():
                dom_task.cancel()
            await asyncio.gather(dom_task, return_exceptions=True)
        attrs = node.get("attributes") or []
        attrs = dict(zip(attrs[::2], attrs[1::2]))
        if (node.get("localName") != "button" or attrs.get("type", "").lower() != "button"
                or "disabled" in attrs or attrs.get("aria-disabled", "").lower() == "true"):
            raise unsafe()
        return None

    async def focus_status():
        page = await read("Accessibility.getPartialAXTree", {**params, "fetchRelatives": False})
        matching = [item for item in page.get("nodes", [])
                    if item.get("backendDOMNodeId") == ref.backend_node_id and not item.get("ignored")
                    and (item.get("role") or {}).get("value") == "button"]
        if len(matching) != 1:
            raise unsafe()
        item = matching[0]
        props = {k.get("name"): (k.get("value") or {}).get("value") for k in (item.get("properties") or [])}
        name = str((item.get("name") or {}).get("value") or "").strip()
        if name != ref.name or props.get("disabled"):
            raise unsafe()
        return props.get("focused") is True

    if reason := await preflight():
        return reason
    focused = await focus_status()
    if not focused and step.get("button_focus") == "element":
        await read("DOM.focus", params)
        # Focus can run page handlers. Check the gate, button type/name,
        # result and live focus again before sending any key.
        if reason := await preflight():
            return reason
        focused = await focus_status()
    if not focused:
        raise unsafe()

    current()
    await inp.dispatch_key_chord(cdp, "Enter")
    # The batch owns the postcondition. It may retry reads, never the key.
    return None
