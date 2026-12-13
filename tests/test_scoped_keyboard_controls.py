"""Only a live, focused, opted-in ordinary control receives a named key."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from fp_harness_pkg import constants as const, harness
from test_checked_batches import fixture_page


def run(kind, movement, *, focused=True, marked=True, gate=False, stale=False, done=False):
    page = fixture_page("Ready")
    role, tag, marker = (("region", "div", "data-fp-scroll-panel") if kind == "scroll_panel"
                         else ("menuitem", "button", "data-fp-menu-item"))
    attrs = ["tabindex", "0"] if kind == "scroll_panel" else ["type", "button"]
    if marked:
        attrs += [marker, ""]
    page.ref_table[1] = const.InteractiveRef(1, 21, role, tag.upper(), "Test control", "",
                                            (10, 10, 20, 20), (20, 20), in_subframe=stale)
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    sent = []
    calls = []

    async def send(method, params=None, **_):
        calls.append(method)
        if method == "Accessibility.getFullAXTree":
            name = "Verify you are human" if gate else "New result" if sent or done else "Ready"
            return {"nodes": [{"name": {"value": name}}]}
        if method == "DOM.describeNode":
            return {"node": {"localName": tag, "attributes": attrs}}
        if method == "Accessibility.getPartialAXTree":
            return {"nodes": [{"backendDOMNodeId": 21, "role": {"value": role},
                               "name": {"value": "Test control"},
                               "properties": [{"name": "focused", "value": {"value": focused}}]}]}
        assert method == "Input.dispatchKeyEvent", method
        sent.append(params["key"])
        return {}

    page.send = send
    action = {"type": kind, "ref": "@e1", "control_move": movement,
              "expect": {"accessible_text_contains": "New result"}}
    return core.act("env-01", [action], observe_after="none"), sent, calls


@pytest.mark.parametrize(("kind", "move", "key"), [
    ("scroll_panel", "down", "PageDown"), ("scroll_panel", "start", "Home"),
    ("menu_key", "next", "ArrowDown"), ("menu_key", "activate", "Enter"),
])
def test_scoped_key_dispatch_and_postcondition(kind, move, key):
    operation, sent, calls = run(kind, move)
    _, _, result = asyncio.run(operation)
    assert result["steps"][0]["checkpoint"]["ok"]
    assert sent == [key, key]
    assert calls[-4:] == ["Accessibility.getPartialAXTree", "Input.dispatchKeyEvent",
                          "Input.dispatchKeyEvent", "Accessibility.getFullAXTree"]


@pytest.mark.parametrize("kwargs", [{"focused": False}, {"marked": False}, {"stale": True}, {"done": True}])
def test_no_input_when_scope_cannot_be_confirmed(kwargs):
    operation, sent, _ = run("menu_key", "activate", **kwargs)
    with pytest.raises(const.HarnessError) as err:
        asyncio.run(operation)
    assert err.value.error_code in ("SCOPED_CONTROL_UNSAFE", "CONTROL_RESULT_ALREADY_VISIBLE")
    assert not sent


def test_gate_still_requires_chat_without_input():
    operation, sent, calls = run("scroll_panel", "down", gate=True)
    _, _, result = asyncio.run(operation)
    assert result["next_action"] == "notify_user_in_chat"
    assert not sent and calls == ["Accessibility.getFullAXTree"]


@pytest.mark.parametrize("malformed", [{"control_move": "activate"}, {"expect": {}}, {"ref": "e1"}])
def test_static_validation_prevents_partial_batch(malformed):
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock()
    step = {"type": "scroll_panel", "ref": "@e1", "control_move": "down",
            "expect": {"accessible_text_contains": "New result"}, **malformed}
    with pytest.raises(const.HarnessError):
        asyncio.run(core.act("env-01", [{"type": "press", "key": "Tab"}, step]))
    core._get_exclusive_session.assert_not_awaited()
