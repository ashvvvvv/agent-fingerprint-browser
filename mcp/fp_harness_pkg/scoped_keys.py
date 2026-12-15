"""Checked keyboard navigation for explicitly marked ordinary page controls."""
import re

from . import checkpoints, constants as const, input_dispatch as inp

_KEYS = {
    "scroll_panel": {"up": "PageUp", "down": "PageDown", "start": "Home", "end": "End"},
    "menu_key": {"next": "ArrowDown", "previous": "ArrowUp", "first": "Home",
                 "last": "End", "close": "Escape", "activate": "Enter"},
}
_ROLES = {
    "scroll_panel": {"region"},
    "menu_key": {"menuitem", "menuitemcheckbox", "menuitemradio"},
}
_MARKERS = {"scroll_panel": "data-fp-scroll-panel", "menu_key": "data-fp-menu-item"}
_FIELDS = {"type", "action", "ref", "control_move", "expect", "expect_timeout_ms"}


def _kind(step):
    return (step.get("type") or step.get("action")).strip().lower()


def validate(step):
    ref, movement, expect = step.get("ref"), step.get("control_move"), step.get("expect")
    if (set(step) - _FIELDS or not isinstance(ref, str) or not re.fullmatch(r"@e[1-9][0-9]{0,2}", ref)
            or not isinstance(movement, str) or movement not in _KEYS[_kind(step)]
            or not isinstance(expect, dict) or not ("accessible_text_contains" in expect or "accessible_text_equals" in expect)):
        raise const.HarnessError("Scoped keyboard control requires ref, a supported control_move and expect.accessible_text_contains or expect.accessible_text_equals.",
                                 "BAD_REQUEST", 400)


async def press(cdp, step):
    kind = _kind(step)
    ref = cdp.ref_table.get(int(step["ref"][2:]))
    if ref is None:
        raise const.StaleRefError(step["ref"])

    def unsafe():
        return const.HarnessError("Cannot verify a focused, marked ordinary control. Observe before retrying.",
                                 "SCOPED_CONTROL_UNSAFE", 409)

    if (ref.in_subframe or ref.frame_offset != (0.0, 0.0) or not ref.name
            or not ref.backend_node_id or ref.role not in _ROLES[kind] or "disabled" in ref.states):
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
    before = await checkpoints.check_page(cdp, checkpoints.text_condition(step["expect"]), refresh=False)
    if before.gate_reason:
        return before.gate_reason
    if not before.code:
        raise const.HarnessError("Expected text was already present; no key sent.", "CONTROL_RESULT_ALREADY_VISIBLE", 409)
    if before.code != "checkpoint_mismatch":
        raise unsafe()
    params = {"backendNodeId": ref.backend_node_id}
    node = (await read("DOM.describeNode", params)).get("node") or {}
    raw_attrs = node.get("attributes") or []
    attrs = dict(zip(raw_attrs[::2], raw_attrs[1::2]))
    local_name = node.get("localName")
    if (_MARKERS[kind] not in attrs or "disabled" in attrs or attrs.get("aria-disabled", "").lower() == "true"
            or (kind == "scroll_panel" and (local_name not in ("div", "section") or "tabindex" not in attrs))
            or (kind == "menu_key" and (local_name not in ("button", "div", "li")
                or (local_name == "button" and attrs.get("type", "").lower() != "button")))):
        raise unsafe()

    result = await read("Accessibility.getPartialAXTree", {**params, "fetchRelatives": False})
    matching = [item for item in result.get("nodes", [])
                if item.get("backendDOMNodeId") == ref.backend_node_id and not item.get("ignored")
                and (item.get("role") or {}).get("value") == ref.role]
    if len(matching) != 1:
        raise unsafe()
    item = matching[0]
    props = {k.get("name"): (k.get("value") or {}).get("value") for k in (item.get("properties") or [])}
    name = " ".join(str((item.get("name") or {}).get("value") or "").split())[:90]
    if name != ref.name or props.get("disabled") or props.get("focused") is not True:
        raise unsafe()

    current()
    await inp.dispatch_key_chord(cdp, _KEYS[kind][step["control_move"]])
    return None
