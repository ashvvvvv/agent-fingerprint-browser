"""One checked keyboard movement on a native single-select."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from fp_harness_pkg import choice, constants as const, harness
from test_checked_batches import fixture_page

ACTION = {"type":"move_select", "ref":"@e1", "select_move":"next", "expected_label":"Standard"}


def dropdown(states=(), *, tag="select", attrs=None, gate=False):
    page = fixture_page("Settings")
    page.ref_table[1] = const.InteractiveRef(1, 21, "combobox", tag, "Delivery", "", (10, 10, 20, 20), (20, 20))
    calls = []
    states = iter(states)
    async def send(method, params=None, **_):
        calls.append((method, params))
        if method == "Accessibility.getFullAXTree":
            return {"nodes": [{"name": {"value":"Verify you are human" if gate else "Settings"}}]}
        if method == "DOM.describeNode":
            return {"node":{"localName":tag,"attributes":attrs or []}}
        if method == "Accessibility.getPartialAXTree":
            value, focused, expanded = next(states)
            return {"nodes":[{"backendDOMNodeId":21, "role":{"value":"combobox"}, "value":{"value":value},
                "properties":[{"name":"focused","value":{"value":focused}},
                              {"name":"expanded","value":{"value":expanded}}]}]}
        assert method in ("DOM.focus","Input.dispatchKeyEvent")
        return {}
    page.send = send
    return page,calls


def test_native_select_moves_once_and_checks_the_result():
    page,calls=dropdown([("Economy",False,False),("Economy",True,False),("Standard",True,False)])
    asyncio.run(choice.move_select(page,ACTION))
    assert [(p["type"],p["key"]) for m,p in calls if m.startswith("Input.")] == [
        ("rawKeyDown","ArrowDown"),("keyUp","ArrowDown")]
    assert sum(m=="DOM.focus" for m,_ in calls)==1
    assert calls[-1][0]=="Accessibility.getPartialAXTree"


def test_already_selected_is_a_noop():
    page,calls=dropdown([("Standard",False,False)])
    asyncio.run(choice.move_select(page,ACTION))
    assert not any(m=="DOM.focus" or m.startswith("Input.") for m,_ in calls)


@pytest.mark.parametrize("kwargs", [
    {"attrs":["multiple",""]}, {"attrs":["size","4"]}, {"tag":"div"}, {"attrs":["disabled",""]},
    {"states":[("Eco",True,True)]}, {"states":[("Eco",False,False),("Eco",False,False)]},
])
def test_unverified_select_never_sends_keys(kwargs):
    page,calls=dropdown(**kwargs)
    with pytest.raises(const.HarnessError) as err:
        asyncio.run(choice.move_select(page,ACTION))
    assert err.value.error_code=="SELECT_UNSAFE"
    assert not any(m.startswith("Input.") for m,_ in calls)


def test_wrong_label_is_not_replayed_or_followed_by_later_actions():
    page,calls=dropdown([("Eco",True,False),("Express",True,False)])
    core=harness.BrowserHarnessCore()
    core._get_exclusive_session=AsyncMock(return_value=(page,None))
    with pytest.raises(const.HarnessError) as err:
        asyncio.run(core.act("env-01",[ACTION,{"type":"press","key":"Tab"}],observe_after="none"))
    assert err.value.error_code=="SELECT_NOT_CONFIRMED"
    assert [p["key"] for m,p in calls if m.startswith("Input.")]==["ArrowDown","ArrowDown"]


def test_human_check_only_reports_chat():
    page,calls=dropdown(gate=True)
    core=harness.BrowserHarnessCore()
    core._get_exclusive_session=AsyncMock(return_value=(page,None))
    core.request_handoff=AsyncMock()
    _,_,result=asyncio.run(core.act("env-01",[ACTION],observe_after="none"))
    assert result["executed_steps"]==0 and result["next_action"]=="notify_user_in_chat"
    core.request_handoff.assert_not_awaited()
    assert [m for m,_ in calls]==["Accessibility.getFullAXTree"]


@pytest.mark.parametrize("invalid", [{"expected_label":""},{"select_move":"choose"},{"select_move":[]},{"ref":"1"},{"x":50}])
def test_malformed_move_is_preflighted_before_prior_action(invalid):
    core=harness.BrowserHarnessCore()
    core._get_exclusive_session=AsyncMock()
    with pytest.raises(const.HarnessError):
        asyncio.run(core.act("env-01",[{"type":"press","key":"Tab"},{**ACTION,**invalid}]))
    core._get_exclusive_session.assert_not_awaited()
