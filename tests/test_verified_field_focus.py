"""Direct focus must not send text unless the intended editable field really focused."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from test_checked_batches import fixture_page
from fp_harness_pkg import constants, harness, input_dispatch


@pytest.mark.parametrize("focused", [True, False])
def test_element_fill_verifies_focus_before_emitting_any_input(monkeypatch, focused):
    core = harness.BrowserHarnessCore()
    page = fixture_page("form")
    field = constants.InteractiveRef(1, 45, "textbox", "input", "Name", "", (5, 5, 40, 20), (20, 12))
    page.send.side_effect = [
        {},
        {"nodes": [{"backendDOMNodeId": 45, "role": {"value": "textbox"},
                    "properties": [{"name": "focused", "value": {"value": focused}}]}]},
    ]
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    core._resolve_action_target = AsyncMock(return_value=(20, 12, field))
    mouse = AsyncMock(side_effect=AssertionError("element mode must not click"))
    send_text = AsyncMock()
    monkeypatch.setattr(input_dispatch, "dispatch_mouse_click_sequence", mouse)
    monkeypatch.setattr(input_dispatch, "dispatch_text_input", send_text)
    act = core.act("env-01", [{
        "type": "fill", "ref": "@e1", "focus_mode": "element", "text_mode": "insert", "text": "ordinary text",
    }], observe_after="none")
    if focused:
        _, _, result = asyncio.run(act)
        assert result["executed_steps"] == 1
        send_text.assert_awaited_once_with(page, "ordinary text", backend_node_id=None, clear_first=True, text_mode="insert")
    else:
        with pytest.raises(constants.HarnessError) as err:
            asyncio.run(act)
        assert err.value.error_code == "FIELD_FOCUS_UNSAFE"
        send_text.assert_not_awaited()
    mouse.assert_not_awaited()
    assert [step.args[0] for step in page.send.await_args_list] == ["DOM.focus", "Accessibility.getPartialAXTree"]


def test_element_focus_rejects_kind_or_missing_ref_before_opening_session():
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock()
    for step in (
        {"type": "click", "ref": "@e1", "focus_mode": "element", "text_mode": "insert"},
        {"type": "fill", "x": 20, "y": 10, "focus_mode": "element", "text_mode": "insert"},
        {"type": "fill", "ref": "@e1", "focus_mode": "element", "text_mode": "keys"},
    ):
        with pytest.raises(constants.HarnessError) as err:
            asyncio.run(core.act("env-01", [step], observe_after="none"))
        assert err.value.error_code == "BAD_REQUEST"
    core._get_exclusive_session.assert_not_awaited()


def test_element_focus_rejects_iframe_without_sending_cdp_commands():
    page = fixture_page("form")
    ref = constants.InteractiveRef(1, 45, "textbox", "input", "Name", "", (5, 5, 40, 20), (20, 12), in_subframe=True)
    with pytest.raises(constants.HarnessError) as err:
        asyncio.run(input_dispatch.focus_verified_text_field(page, ref))
    assert err.value.error_code == "FIELD_FOCUS_UNSAFE"
    page.send.assert_not_awaited()
