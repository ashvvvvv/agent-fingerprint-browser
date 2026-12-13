"""Common browser pointer actions and exact scroll deltas."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from test_checked_batches import fixture_page
from fp_harness_pkg import constants as const, harness
from fp_harness_pkg import input_dispatch as inp


def test_triple_click_preserves_modifiers_and_click_count(monkeypatch):
    core = harness.BrowserHarnessCore()
    page = fixture_page("Text")
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    core._resolve_action_target = AsyncMock(return_value=(20, 40, None))
    monkeypatch.setattr(inp.asyncio, "sleep", AsyncMock())
    _, _, result = asyncio.run(core.act("env-01", [
        {"type": "triple_click", "x": 20, "y": 40, "coord_space": "viewport_css",
         "modifiers": ["Control", "Shift"]}
    ], observe_after="none"))
    assert result["executed_steps"] == 1
    sent = [args.args[1] for args in page.send.await_args_list]
    assert all(event["modifiers"] == 10 for event in sent)
    assert [event["clickCount"] for event in sent if event["type"] == "mousePressed"] == [1, 2, 3]


def test_middle_click_sends_auxiliary_button(monkeypatch):
    page = fixture_page("Link")
    monkeypatch.setattr(inp.asyncio, "sleep", AsyncMock())
    asyncio.run(inp.dispatch_mouse_click_sequence(page, 20, 40, button="middle"))
    pressed, released = [args.args[1] for args in page.send.await_args_list[-2:]]
    assert (pressed["button"], pressed["buttons"], released["button"], released["buttons"]) == (
        "middle", 4, "middle", 0,
    )
    assert "modifiers" not in pressed


@pytest.mark.parametrize("kind", ["middle_click", "triple_click"])
def test_new_clicks_respect_chat_only_gate(kind):
    core = harness.BrowserHarnessCore()
    page = fixture_page("Verification")
    page.last_ax_texts = ["Verify you are human"]
    page._last_compliance_url = page.active_url
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    _, _, result = asyncio.run(core.act("env-01", [{"type": kind, "ref": "@e1"}], observe_after="none"))
    assert result["executed_steps"] == 0
    assert result["next_action"] == "notify_user_in_chat"
    page.send.assert_not_awaited()


@pytest.mark.parametrize("delta", [-7, 0, 1, 87])
def test_scroll_delta_exact_without_default_vertical(delta):
    page = fixture_page("Scrollable")
    result = asyncio.run(inp.dispatch_scroll(page, 20, 40, {"delta_x": delta}))
    sent = [args.args[1] for args in page.send.await_args_list]
    assert result == (delta, 0)
    assert sum(e["deltaX"] for e in sent) == delta
    assert all(e["deltaY"] == 0 for e in sent)
    if not delta:
        assert sent == []


@pytest.mark.parametrize("step", [
    {"type": "click", "modifiers": ["Shift", "Shift"]},
    {"type": "click", "modifiers": "Shift"},
    {"type": "press", "modifiers": ["Shift"]},
    {"type": "scroll", "delta_x": True},
])
def test_invalid_mouse_options_rejected_before_first_batch_action(step):
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock()
    with pytest.raises(const.HarnessError) as err:
        asyncio.run(core.act("env-01", [{"type": "click", "ref": "@e1"}, step]))
    assert err.value.error_code == "BAD_REQUEST"
    core._get_exclusive_session.assert_not_awaited()
