"""A malformed keyboard command cannot emit keys, text, or earlier batch actions."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from fp_harness_pkg import constants, harness, input_dispatch
from test_checked_batches import fixture_page


@pytest.mark.parametrize("key", [
    "SpecialKey", "中文", "Alt+Bogus", "Bogus+Enter", "Control++a",
    "Ctrl+Control+a", "Shift+", "+Tab", "\x01",
])
def test_bad_keys_stop_preflight_and_direct_dispatch(key):
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock()
    with pytest.raises(constants.HarnessError) as err:
        asyncio.run(core.act("env-01", [{"type": "click", "ref": "@e1"}, {"type": "press", "key": key}]))
    assert err.value.error_code == "BAD_REQUEST"
    assert err.value.details["action_index"] == 1
    core._get_exclusive_session.assert_not_awaited()

    page = fixture_page("form")
    with pytest.raises(constants.HarnessError):
        asyncio.run(input_dispatch.dispatch_key_chord(page, key))
    page.send.assert_not_awaited()


@pytest.mark.parametrize("key,main,mods", [
    ("Tab", "Tab", 0), ("Shift+Tab", "Tab", 8), (" CTRL + a ", "a", 2),
    ("Cmd+Shift+ArrowLeft", "ArrowLeft", 12), ("Return", "Enter", 0),
    ("Space", " ", 0), ("+", "+", 8),
])
def test_valid_chords_still_emit_native_key_events(key, main, mods):
    page = fixture_page("form")
    asyncio.run(input_dispatch.dispatch_key_chord(page, key))
    calls = [c.args for c in page.send.await_args_list]
    assert all(method == "Input.dispatchKeyEvent" for method, _ in calls)
    assert any(p["key"] == main and p["modifiers"] == mods and p["type"].lower().endswith("down") for _, p in calls)
    assert any(p["key"] == main and p["type"] == "keyUp" for _, p in calls)
