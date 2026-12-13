"""Activate only a known, focused ordinary button and never replay Enter."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from fp_harness_pkg import constants as const, harness
from test_checked_batches import fixture_page


ACTION = {"type": "activate_button", "ref": "@e1",
          "expect": {"accessible_text_contains": "Panel opened"}}


def button(*, focused=True, attrs=None, live_name="Details", before="Ready",
           after="Panel opened", change_document=False):
    page = fixture_page("Settings")
    page.ref_table[1] = const.InteractiveRef(1, 21, "button", "BUTTON", "Details", "",
                                            (10, 10, 20, 20), (20, 20))
    calls = []
    sent = False

    async def send(method, params=None, **_):
        nonlocal sent
        calls.append((method, params))
        if method == "Accessibility.getFullAXTree":
            return {"nodes": [{"name": {"value": after if sent else before}}]}
        if method == "DOM.describeNode":
            return {"node": {"localName": "button", "attributes": attrs if attrs is not None else ["type", "button"]}}
        if method == "Accessibility.getPartialAXTree":
            if change_document:
                page.active_loader_id = "different"
            return {"nodes": [{"backendDOMNodeId": 21, "role": {"value": "button"},
                               "name": {"value": live_name},
                               "properties": [{"name": "focused", "value": {"value": focused}}]}]}
        assert method == "Input.dispatchKeyEvent", method
        sent = True
        return {}

    page.send = send
    return page, calls


def run(page, *steps):
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    return asyncio.run(core.act("env-01", list(steps), observe_after="none"))


def sent_events(calls):
    return [(p["type"], p["key"]) for m, p in calls if m.startswith("Input.")]


def test_focused_button_sends_one_enter_without_focusing_or_clicking():
    page, calls = button()
    _, _, result = run(page, ACTION)
    assert result["executed_steps"] == 1
    assert sent_events(calls) == [("keyDown", "Enter"), ("keyUp", "Enter")]
    assert not any(m == "DOM.focus" for m, _ in calls)
    assert calls[-1][0] == "Accessibility.getFullAXTree"


@pytest.mark.parametrize("kwargs", [
    {"focused": False}, {"attrs": ["type", "submit"]}, {"attrs": []},
    {"attrs": ["type", "button", "disabled", ""]}, {"live_name": "Delete"},
    {"change_document": True}, {"before": "Panel opened"},
])
def test_unverified_or_already_completed_button_never_sends_input(kwargs):
    page, calls = button(**kwargs)
    with pytest.raises(const.HarnessError) as err:
        run(page, ACTION)
    assert err.value.error_code in ("BUTTON_UNSAFE", "BUTTON_RESULT_ALREADY_VISIBLE")
    assert not sent_events(calls)


def test_failed_effect_stops_batch_without_repeating_enter():
    page, calls = button(after="Still closed")
    _, _, result = run(page, {**ACTION, "expect_timeout_ms": 10}, {"type": "press", "key": "Tab"})
    assert result["executed_steps"] == 1
    assert result["reason"] == "checkpoint_timeout"
    assert sent_events(calls) == [("keyDown", "Enter"), ("keyUp", "Enter")]


def test_verification_prompt_only_reports_in_chat():
    page, calls = button(before="Verify you are human")
    _, _, result = run(page, ACTION)
    assert result["executed_steps"] == 0 and result["next_action"] == "notify_user_in_chat"
    assert not sent_events(calls)


def test_missing_result_condition_rejects_batch_before_lease():
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock()
    with pytest.raises(const.HarnessError, match="expect.accessible_text_contains"):
        asyncio.run(core.act("env-01", [{"type": "press", "key": "Tab"},
                                        {"type": "activate_button", "ref": "@e1"}]))
    core._get_exclusive_session.assert_not_awaited()
