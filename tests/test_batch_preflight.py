import asyncio
from unittest.mock import AsyncMock

import pytest

from fp_browser_mcp import TOOLS_SPEC
from fp_harness_pkg import batch_validation, constants as const, harness


@pytest.mark.parametrize("invalid", [
    {"type": "future_action"},
    {"type": " "},
    False,
    {"type": "press", "key": ""},
    {"type": "navigate"},
    {"type": "wait", "ms": "soon"},
    {"type": "switch_tab", "tab_index": "next"},
    {"type": "switch_tab"},
    {"type": "scroll", "amount": "a lot"},
    {"type": "click", "x": 1, "coord_space": "viewport_css"},
    {"type": "click", "x": float("inf"), "y": 2, "coord_space": "viewport_css"},
    {"type": "click", "x": 5, "y": 2, "coord_space": "raw"},
])
def test_bad_second_action_cannot_claim_workspace_or_execute_first(invalid):
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock()
    actions = [{"type": "click", "ref": "@e1"}, invalid]
    with pytest.raises(const.HarnessError) as err:
        asyncio.run(core.act("env-01", actions))
    assert err.value.error_code == "BAD_REQUEST"
    assert err.value.details["action_index"] == 1
    core._get_exclusive_session.assert_not_awaited()


def test_schema_and_engine_share_action_names_and_legacy_alias():
    schema = next(x for x in TOOLS_SPEC if x["name"] == "fp_act")["inputSchema"]
    assert schema["properties"]["actions"]["items"]["properties"]["type"]["enum"] == list(batch_validation.ACTION_TYPES)
    assert batch_validation.action_kind({"action": " Close_Popup "}, 0) == "close_popup"


@pytest.mark.parametrize("invalid", [
    {"type":"click"}, {"type":"hover","ref":"@no"}, {"type":"double_click","ref":"@e0"},
    {"type":"click","mark":False}, {"type":"middle_click","mark":2.5},
    {"type":"click","coords":[4,5]}, {"type":"fill","ref":" "},
    {"type":"type","mark":""}, {"type":"scroll","coord_space":"viewport_css"},
])
def test_bad_target_syntax_prevents_earlier_input(invalid):
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock()
    with pytest.raises(const.HarnessError) as err:
        asyncio.run(core.act("env-01", [{"type":"press","key":"Tab"},invalid]))
    assert err.value.error_code == "BAD_REQUEST"
    assert err.value.details["action_index"] == 1
    core._get_exclusive_session.assert_not_awaited()


@pytest.mark.parametrize("action", [
    {"type":"type","text":"focus unchanged"}, {"type":"fill","text":""},
    {"type":"scroll","delta_y":100}, {"type":"click","ref":"e1"},
    {"type":"hover","mark":"2"}, {"type":"double_click","x":10,"y":50,"coord_space":"viewport_css"},
])
def test_legacy_valid_targets_and_implicit_focus_are_still_accepted(action):
    assert batch_validation.action_kind(action, 0) == action["type"]
