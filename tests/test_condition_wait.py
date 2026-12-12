"""A stand-alone condition can wait without sending input or delaying an already-ready page."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from fp_harness_pkg import constants, harness
from test_checked_batches import fixture_page

WAIT = {"type": "wait_until", "expect": {"accessible_text_contains": "Confirmed"}}
CLICK = {"type": "click", "x": 10, "y": 10, "coord_space": "viewport_css"}


def attach(page):
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    return core


@pytest.mark.parametrize("extra", [
    {"expect": None}, {"expect": {"other": "ready"}}, {"ms": 100}, {"ref": "@e1"},
    {"expect_timeout_ms": 0}, {"expect_timeout_ms": True}, {"expect_timeout_ms": 8001},
])
def test_bad_wait_until_rejected_before_an_earlier_click(extra):
    core = attach(fixture_page("Pending"))
    with pytest.raises(constants.HarnessError) as err:
        asyncio.run(core.act("env-01", [CLICK, {**WAIT, **extra}], observe_after="none"))
    assert err.value.error_code == "BAD_REQUEST"
    core._get_exclusive_session.assert_not_awaited()


def test_ready_condition_checks_once_without_settle_or_input():
    page = fixture_page("Confirmed")
    _, _, result = asyncio.run(attach(page).act("env-01", [WAIT], observe_after="none"))
    assert result["steps"][0]["checkpoint"]["ok"]
    page.send.assert_awaited_once_with("Accessibility.getFullAXTree", session_id="session", timeout=8.0)
    page.refresh_tab_list.assert_awaited_once()
    page.micro_settle.assert_not_awaited()
    assert page._action_window_until_mono == 0


def test_confirmed_condition_permits_next_action_once(monkeypatch):
    page = fixture_page("Pending")
    page.send.side_effect = [
        {"nodes": [{"name": {"value": "Pending"}}]},
        {"nodes": [{"name": {"value": "Confirmed"}}]},
    ]
    click = AsyncMock()
    monkeypatch.setattr(harness.inp, "dispatch_mouse_click_sequence", click)
    _, _, result = asyncio.run(attach(page).act("env-01", [WAIT, CLICK], observe_after="none"))
    assert result["steps"][0]["checkpoint"]["ok"]
    assert page.send.await_count == 2
    assert page.refresh_tab_list.await_count == 2
    click.assert_awaited_once()


@pytest.mark.parametrize("change,reason", [
    ("timeout", "checkpoint_timeout"),
    ("page", "checkpoint_page_changed"),
    ("dialog", "js_dialog_opened"),
    ("gate", "compliance_gate_blocked (captcha_challenge)"),
])
def test_unsatisfied_or_changed_page_stops_the_batch(change, reason):
    page = fixture_page("Verify you are human" if change == "gate" else "Pending")
    core = attach(page)
    core.request_handoff = AsyncMock()
    core._resolve_action_target = AsyncMock()
    if change == "page":
        page.refresh_tab_list.side_effect = lambda: setattr(page, "active_loader_id", "new-document")
    elif change == "dialog":
        page.refresh_tab_list.side_effect = lambda: page.open_dialogs.append({"type": "alert"})
    _, _, result = asyncio.run(core.act("env-01", [
        {**WAIT, "expect_timeout_ms": 80}, CLICK,
    ], observe_after="none"))
    assert result["reason"] == reason
    assert result["stopped_at_step"] == 0
    assert not result["steps"][0]["checkpoint"]["ok"]
    core._resolve_action_target.assert_not_awaited()
    core.request_handoff.assert_not_awaited()
