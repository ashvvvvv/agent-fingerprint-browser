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


def test_button_metadata_overlaps_gate_but_focus_still_runs_last():
    page, calls = button()
    send = page.send
    dom_started = asyncio.Event()
    gate_released = asyncio.Event()

    async def overlapped(method, params=None, **kw):
        if method == "Accessibility.getFullAXTree" and not gate_released.is_set():
            await asyncio.wait_for(dom_started.wait(), 1)
            gate_released.set()
        if method == "DOM.describeNode":
            dom_started.set()
            await asyncio.wait_for(gate_released.wait(), 1)
        return await send(method, params, **kw)

    page.send = overlapped
    run(page, ACTION)
    methods = [m for m, _ in calls]
    focus = methods.index("Accessibility.getPartialAXTree")
    assert set(methods[:focus]) == {"DOM.describeNode", "Accessibility.getFullAXTree"}
    assert methods[focus + 1] == "Input.dispatchKeyEvent"


def test_rejected_button_cancels_pending_dom_read_without_sending_input():
    page, calls = button(before="Verify you are human")
    send = page.send
    dom_started = asyncio.Event()
    dom_cancelled = asyncio.Event()

    async def blocked(method, params=None, **kw):
        if method == "DOM.describeNode":
            dom_started.set()
            try:
                await asyncio.Future()
            finally:
                dom_cancelled.set()
        if method == "Accessibility.getFullAXTree":
            await asyncio.wait_for(dom_started.wait(), 1)
        return await send(method, params, **kw)

    page.send = blocked
    _, _, result = run(page, ACTION)
    assert dom_cancelled.is_set()
    assert result["executed_steps"] == 0 and result["next_action"] == "notify_user_in_chat"
    assert not sent_events(calls)


@pytest.mark.parametrize("focus_effect", ["valid", "stolen", "verification", "submit", "already_done"])
def test_direct_button_revalidates_after_page_focus_handlers(focus_effect):
    page, calls = button(focused=False)
    send = page.send
    focus_called = False

    async def with_focus_effect(method, params=None, **kw):
        nonlocal focus_called
        if method == "DOM.focus":
            calls.append((method, params))
            focus_called = True
            return {}
        response = await send(method, params, **kw)
        if focus_called:
            if method == "Accessibility.getPartialAXTree" and focus_effect != "stolen":
                response["nodes"][0]["properties"][0]["value"]["value"] = True
            if method == "Accessibility.getFullAXTree" and focus_effect in ("verification", "already_done"):
                response["nodes"][0]["name"]["value"] = (
                    "Verify you are human" if focus_effect == "verification" else "Panel opened"
                )
            if method == "DOM.describeNode" and focus_effect == "submit":
                response["node"]["attributes"] = ["type", "submit"]
        return response

    page.send = with_focus_effect
    action = {**ACTION, "button_focus": "element"}
    if focus_effect in ("stolen", "submit", "already_done"):
        with pytest.raises(const.HarnessError) as err:
            run(page, action)
        assert err.value.error_code in ("BUTTON_UNSAFE", "BUTTON_RESULT_ALREADY_VISIBLE")
    else:
        _, _, result = run(page, action)
        if focus_effect == "verification":
            assert result["executed_steps"] == 0 and result["next_action"] == "notify_user_in_chat"
        else:
            assert result["steps"][0]["checkpoint"]["ok"]
    assert sum(method == "DOM.focus" for method, _ in calls) == 1
    assert sent_events(calls) == ([("keyDown", "Enter"), ("keyUp", "Enter")] if focus_effect == "valid" else [])


@pytest.mark.parametrize("action", [{**ACTION, "button_focus": True},
                                    {"type":"press","key":"Tab","button_focus":"element"}])
def test_bad_button_focus_rejected_before_claim(action):
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock()
    with pytest.raises(const.HarnessError) as err:
        asyncio.run(core.act("env-01", [action]))
    assert err.value.error_code == "BAD_REQUEST"
    core._get_exclusive_session.assert_not_awaited()
