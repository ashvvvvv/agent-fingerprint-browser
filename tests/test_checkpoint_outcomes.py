"""Checkpoint outcomes on synthetic AX trees and in-memory keyboard sessions."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from test_activate_button import run as run_batch
from test_checked_batches import fixture_page
from fp_harness_pkg import checkpoints, constants as const, harness

EXACT = "accessible_text_equals"
CONTAINS = "accessible_text_contains"
FAILURE = "fail_if_accessible_text_equals"


def tree(*names):
    return {"nodes": [{"name": {"value": name}} for name in names]}


@pytest.mark.parametrize("field, label, code", [
    (EXACT, "  Saved\n", None),
    (EXACT, "saved", "checkpoint_mismatch"),
    (EXACT, "Not Saved", "checkpoint_mismatch"),
    (CONTAINS, "Already SAVED!", None),
])
def test_text_matching(field, label, code):
    page = fixture_page(label)
    result = asyncio.run(checkpoints.check_page(page, {field: "Saved"}, refresh=False))
    assert result.code == code
    assert result.unmatched == ((field,) if code else ())


@pytest.mark.parametrize("field", [EXACT, CONTAINS])
def test_only_exposed_string_names_count(field):
    page = fixture_page("Ready")
    nodes = page.send.return_value["nodes"]
    nodes.extend([None, {}, {"name": "Saved"}, {"name": {"value": 42}}, {"name": {"value": " "}}])
    for label in ("Saved", "Failed"):
        nodes.extend([{"ignored": True, "name": {"value": label}},
                      {"name": {"value": "Field"}, "value": {"value": label}}])
    spec = {field: "Saved", FAILURE: "Failed"}
    assert asyncio.run(checkpoints.check_page(page, spec, refresh=False)).code == "checkpoint_mismatch"


@pytest.mark.parametrize("first, last, code", [
    ("Pending", "Saved", None),
    ("Saved", " Failed ", "checkpoint_failed"),
])
def test_success_and_overriding_failure_beyond_summary(first, last, code):
    page = fixture_page(first)
    page.send.return_value = tree(first, "Not Failed", "FAILED", *(f"Item {i}" for i in range(160)), last)
    spec = {EXACT: "Saved", FAILURE: "Failed"}
    result = asyncio.run(checkpoints.check_page(page, spec, refresh=False))
    assert result.code == code
    assert result.reads == page.send.await_count == 1


def test_async_failure_stops_polling_and_batch_without_replaying_input(monkeypatch):
    page = fixture_page("Pending")
    page.send.side_effect = [tree("Pending"), tree("Failed"), tree("Saved")]
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    press = AsyncMock()
    monkeypatch.setattr(harness.inp, "dispatch_key_chord", press)
    monkeypatch.setattr(checkpoints.asyncio, "sleep", AsyncMock())
    _, _, result = asyncio.run(core.act("env-01", [
        {"type": "press", "key": "Enter", "expect_timeout_ms": 1000,
         "expect": {EXACT: "Saved", FAILURE: " Failed "}},
        {"type": "press", "key": "Tab"},
    ], observe_after="none", include_timing=True))
    press.assert_awaited_once_with(page, "Enter")
    assert result["reason"] == "checkpoint_failed"
    assert result["next_action"] == "observe_before_retry"
    assert result["stopped_at_step"] == 0
    assert result["executed_steps"] == len(result["steps"]) == 1
    check = result["steps"][0]["checkpoint"]
    assert check["ok"] is False
    assert check["reads"] == page.send.await_count == 2


@pytest.mark.parametrize("expect", [
    {EXACT: "Saved", CONTAINS: "Save"},
    {FAILURE: "Failed"},
    {"title_contains": "Receipt", FAILURE: "Failed"},
    {"origin": "https://example.test", FAILURE: "Failed"},
    {CONTAINS: "Saved", FAILURE: " saved "},
    {EXACT: "Saved", FAILURE: " Saved "},
    {EXACT: " "}, {EXACT: 42}, {EXACT: "x" * 241},
    {EXACT: "Saved", FAILURE: " "}, {EXACT: "Saved", FAILURE: False},
])
def test_invalid_outcome_rejected_before_lease(expect):
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock()
    with pytest.raises(const.HarnessError) as err:
        asyncio.run(core.act("env-01", [{"type": "press", "key": "Tab"},
                                        {"type": "press", "key": "Enter", "expect": expect}]))
    assert err.value.error_code == "BAD_REQUEST"
    core._get_exclusive_session.assert_not_awaited()


@pytest.mark.parametrize("action, role, key, error", [
    ({"type": "activate_button"}, "button", "Enter", "BUTTON_RESULT_ALREADY_VISIBLE"),
    ({"type": "menu_key", "control_move": "next"}, "menuitem", "ArrowDown", "CONTROL_RESULT_ALREADY_VISIBLE"),
])
@pytest.mark.parametrize("before", ["Saved", "Not Saved"])
def test_keyboard_preflight_requires_whole_name(action, role, key, error, before):
    page = fixture_page(before)
    page.ref_table[1] = const.InteractiveRef(1, 21, role, "BUTTON", "Details", "", (10, 10, 20, 20), (20, 20))
    events = []

    async def send(method, params=None, **_):
        if method == "Accessibility.getFullAXTree":
            return tree("Saved" if events else before)
        if method == "DOM.describeNode":
            return {"node": {"localName": "button", "attributes": ["type", "button", "data-fp-menu-item", ""]}}
        if method == "Accessibility.getPartialAXTree":
            return {"nodes": [{"backendDOMNodeId": 21, "role": {"value": role}, "name": {"value": "Details"},
                               "properties": [{"name": "focused", "value": {"value": True}}]}]}
        assert method == "Input.dispatchKeyEvent"
        events.append((params["type"], params["key"]))
        return {}

    page.send = send
    step = {**action, "ref": "@e1", "expect": {EXACT: " Saved ", FAILURE: "Failed"}}
    if before == "Saved":
        with pytest.raises(const.HarnessError) as err:
            run_batch(page, step)
        assert err.value.error_code == error
        assert not events
    else:
        _, _, result = run_batch(page, step)
        assert result["steps"][0]["checkpoint"]["ok"]
        down = "rawKeyDown" if key == "ArrowDown" else "keyDown"
        assert events == [(down, key), ("keyUp", key)]


@pytest.mark.parametrize("gate, expected", [
    (False, "checkpoint_mismatch"),
    (True, "compliance_gate_blocked"),
])
def test_origin_and_handoff_take_priority_over_failure_label(gate, expected):
    page = fixture_page("Failed")
    if gate:
        page.send.return_value = tree("Failed", "Verify you are human")
    spec = {EXACT: "Saved", FAILURE: "Failed", "origin": "https://other.test"}
    result = asyncio.run(checkpoints.wait_for_page(page, spec, refresh=True, timeout_ms=1000))
    assert result.code == expected
    assert gate or "origin" in result.unmatched
    page.send.assert_awaited_once()
