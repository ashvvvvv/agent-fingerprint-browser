import asyncio
from unittest.mock import AsyncMock

import pytest

from test_checked_batches import fixture_page
from fp_harness_pkg import choice, constants as const, harness

STEP = {"type": "set_checked", "ref": "@e1", "checked": True}


def fixture(*, sequence=(("false", False), ("false", True), ("true", True)), role="checkbox",
            disabled=False, native_type=None, gate=False):
    page = fixture_page("Settings")
    page.ref_table[1] = const.InteractiveRef(1, 21, role, "input", "Test choice", "", (10, 10, 20, 20), (20, 20))
    states = iter(sequence)
    commands = []

    async def send(method, params=None, **_):
        commands.append((method, params))
        if method == "Accessibility.getFullAXTree":
            return {"nodes": [{"name": {"value": "Verify you are human" if gate else "Settings"}}]}
        if method == "DOM.describeNode":
            attrs = ["type", native_type or role] + (["disabled", ""] if disabled else [])
            return {"node": {"localName": "input", "attributes": attrs}}
        if method == "Accessibility.getPartialAXTree":
            checked, focused = next(states)
            return {"nodes": [{"backendDOMNodeId": 21, "role": {"value": role}, "properties": [
                {"name": "checked", "value": {"value": checked}},
                {"name": "focused", "value": {"value": focused}},
            ]}]}
        assert method in ("DOM.focus", "Input.dispatchKeyEvent")
        return {}

    page.send = send
    return page, commands


def test_native_choice_sends_one_space_and_verifies_state():
    page, commands = fixture()
    asyncio.run(choice.set_checked(page, STEP))
    keys = [params for method, params in commands if method == "Input.dispatchKeyEvent"]
    assert [(p["type"], p["code"]) for p in keys] == [("keyDown", "Space"), ("keyUp", "Space")]
    assert len([m for m, _ in commands if m == "DOM.focus"]) == 1
    assert commands[-1][0] == "Accessibility.getPartialAXTree"


def test_already_correct_does_not_focus_or_send_inputs():
    page, commands = fixture(sequence=(("true", False),))
    asyncio.run(choice.set_checked(page, STEP))
    assert all(m not in ("DOM.focus", "Input.dispatchKeyEvent") for m, _ in commands)


@pytest.mark.parametrize("kwargs", [
    {"sequence": (("false", False), ("false", False))},
    {"sequence": (("mixed", True),)},
    {"disabled": True},
    {"native_type": "text"},
])
def test_unverified_choice_sends_no_keyboard_event(kwargs):
    page, commands = fixture(**kwargs)
    with pytest.raises(const.HarnessError) as err:
        asyncio.run(choice.set_checked(page, STEP))
    assert err.value.error_code == "CHOICE_UNSAFE"
    assert not any(m == "Input.dispatchKeyEvent" for m, _ in commands)


def test_failed_effect_is_not_replayed():
    page, commands = fixture(sequence=(("true", True), ("true", True)))
    with pytest.raises(const.HarnessError) as err:
        asyncio.run(choice.set_checked(page, {**STEP, "checked": False}))
    assert err.value.error_code == "CHOICE_NOT_CONFIRMED"
    assert len([m for m, _ in commands if m == "Input.dispatchKeyEvent"]) == 2


def test_verification_gate_stays_chat_only():
    page, commands = fixture(gate=True)
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    core.request_handoff = AsyncMock()
    _, _, result = asyncio.run(core.act("env-01", [STEP], observe_after="none"))
    assert result["executed_steps"] == 0
    assert result["next_action"] == "notify_user_in_chat"
    core.request_handoff.assert_not_awaited()
    assert [m for m, _ in commands] == ["Accessibility.getFullAXTree"]


def test_radio_false_fails_before_interaction():
    page, commands = fixture(role="radio")
    with pytest.raises(const.HarnessError) as err:
        asyncio.run(choice.set_checked(page, {**STEP, "checked": False}))
    assert err.value.error_code == "BAD_REQUEST"
    assert not commands


def test_non_boolean_rejected_before_first_batch_action():
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock()
    with pytest.raises(const.HarnessError):
        asyncio.run(core.act("env-01", [{"type": "click", "ref": "@e1"}, {**STEP, "checked": "false"}]))
    core._get_exclusive_session.assert_not_awaited()


def test_native_and_ax_preflight_overlap_after_page_gate():
    async def exercise():
        page, commands = fixture()
        send = page.send
        dom_started, ax_started = asyncio.Event(), asyncio.Event()

        async def controlled(method, params=None, **kw):
            if method == "DOM.describeNode":
                assert [m for m, _ in commands] == ["Accessibility.getFullAXTree"]
                dom_started.set()
                await ax_started.wait()
            elif method == "Accessibility.getPartialAXTree" and not ax_started.is_set():
                ax_started.set()
                await dom_started.wait()
            return await send(method, params, **kw)

        page.send = controlled
        await asyncio.wait_for(choice.set_checked(page, STEP), timeout=1)
        assert any(m == "Input.dispatchKeyEvent" for m, _ in commands)

    asyncio.run(exercise())


@pytest.mark.parametrize("change", ["document", "dialog", "read_error"])
def test_failed_parallel_preflight_never_focuses_or_leaves_inflight_read(change):
    async def exercise():
        page, commands = fixture()
        send = page.send
        ax_started, ax_retired = asyncio.Event(), asyncio.Event()

        async def controlled(method, params=None, **kw):
            if method == "Accessibility.getPartialAXTree":
                ax_started.set()
                try:
                    if change == "read_error":
                        await asyncio.Future()
                    return await send(method, params, **kw)
                finally:
                    ax_retired.set()
            if method == "DOM.describeNode":
                await ax_started.wait()
                if change == "read_error":
                    raise const.HarnessError("DOM read failed", "CDP_ERROR", 409)
                if change == "document":
                    page.active_loader_id = "different document"
                else:
                    page.open_dialogs.append({"type": "alert"})
            return await send(method, params, **kw)

        page.send = controlled
        with pytest.raises(const.HarnessError) as err:
            await asyncio.wait_for(choice.set_checked(page, STEP), timeout=1)
        assert err.value.error_code == ("CDP_ERROR" if change == "read_error" else "CHOICE_UNSAFE")
        assert ax_retired.is_set()
        assert not any(m == "DOM.focus" or m.startswith("Input.") for m, _ in commands)

    asyncio.run(exercise())
