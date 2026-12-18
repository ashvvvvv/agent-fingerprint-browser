"""Declarative repeat macro and batch-level settle policy for fp_act (P0-A)."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from fp_harness_pkg import checkpoints, constants, harness
from fp_harness_pkg import input_dispatch as inp
from test_checked_batches import fixture_page


def make_core(page):
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    return core


def arrows(count):
    return [{"type": "repeat", "count": count, "actions": [{"type": "press", "key": "ArrowLeft"},
                                                           {"type": "press", "key": "ArrowRight"}]}]


def test_repeat_expands_and_runs_all_iterations(monkeypatch):
    page = fixture_page("Ready")
    core = make_core(page)
    chord = AsyncMock()
    monkeypatch.setattr(inp, "dispatch_key_chord", chord)
    text, _, meta = asyncio.run(core.act("env-01", arrows(3), observe_after="none"))
    assert chord.await_count == 6
    batch = meta
    assert batch["executed_steps"] == batch["total_steps"] == 6
    assert batch["repeat"] == [{"group": 0, "iterations": 3, "count": 3}]
    assert "[BATCH_ACT: executed=6/6 | repeat=" in text and "steps_omitted" not in text


def test_repeat_stop_on_stops_early_when_matched(monkeypatch):
    page = fixture_page("Ready")
    core = make_core(page)
    chord = AsyncMock()
    monkeypatch.setattr(inp, "dispatch_key_chord", chord)
    stop = AsyncMock(side_effect=[
        checkpoints.CheckpointResult("checkpoint_mismatch", unmatched=("accessible_text_contains",)),
        checkpoints.CheckpointResult(),
    ])
    monkeypatch.setattr(harness.checkpoints, "wait_for_page", stop)
    action = {"type": "repeat", "count": 5, "actions": [{"type": "press", "key": "ArrowLeft"}],
              "stop_on": {"expect": {"accessible_text_contains": "Done"}, "expect_timeout_ms": 250}}
    text, _, meta = asyncio.run(core.act("env-01", [action], observe_after="none"))
    assert chord.await_count == 2
    assert meta["executed_steps"] == 2 and meta["reason"] == "repeat_stop_matched"
    assert meta["repeat"] == [{"group": 0, "iterations": 2, "count": 5, "stop": "stop_on_matched"}]
    assert stop.await_count == 2 and stop.await_args.kwargs["timeout_ms"] == 250
    assert "reason=repeat_stop_matched" in text


def test_repeat_continues_while_stop_on_mismatches(monkeypatch):
    page = fixture_page("Ready")
    core = make_core(page)
    chord = AsyncMock()
    monkeypatch.setattr(inp, "dispatch_key_chord", chord)
    stop = AsyncMock(return_value=checkpoints.CheckpointResult("checkpoint_mismatch", unmatched=("x",)))
    monkeypatch.setattr(harness.checkpoints, "wait_for_page", stop)
    action = {"type": "repeat", "count": 3, "actions": [{"type": "press", "key": "ArrowLeft"}],
              "stop_on": {"expect": {"title_contains": "Done"}}}
    _, _, meta = asyncio.run(core.act("env-01", [action], observe_after="none"))
    assert chord.await_count == 3 and stop.await_count == 3
    assert meta["executed_steps"] == 3 and "reason" not in meta
    assert meta["repeat"] == [{"group": 0, "iterations": 3, "count": 3}]


def test_repeat_stops_on_navigation(monkeypatch):
    page = fixture_page("Ready")
    chord = AsyncMock()
    monkeypatch.setattr(inp, "dispatch_key_chord", chord)
    action = {"type": "repeat", "count": 3, "actions": [{"type": "press", "key": "ArrowLeft"}]}
    _, _, meta = asyncio.run(make_core(page).act("env-01", [action], observe_after="none"))
    assert meta["executed_steps"] == 3 and "reason" not in meta
    # Navigating inside an iteration stops the repeat immediately.
    page2 = fixture_page("Ready")
    page2._handle_event({"sessionId": "session", "method": "Page.frameNavigated",
                         "params": {"frame": {"id": "MAIN", "loaderId": "L2", "url": "https://example.test/next"}}})

    async def navigate_first(*args, **kwargs):
        page2._handle_event({"sessionId": "session", "method": "Page.frameNavigated",
                             "params": {"frame": {"id": "MAIN", "loaderId": "L3", "url": "https://example.test/x"}}})

    chord2 = AsyncMock(side_effect=navigate_first)
    monkeypatch.setattr(inp, "dispatch_key_chord", chord2)
    core2 = make_core(page2)
    _, _, meta2 = asyncio.run(core2.act("env-01", [action], observe_after="none"))
    assert meta2["executed_steps"] == 1 and meta2["reason"] == "navigation_or_popup"
    assert meta2["repeat"] == [{"group": 0, "iterations": 0, "count": 3, "stop": "navigation_or_popup"}]
    assert chord2.await_count == 1


@pytest.mark.parametrize("bad", [
    {"type": "repeat", "count": 0, "actions": [{"type": "press", "key": "ArrowLeft"}]},
    {"type": "repeat", "count": 101, "actions": [{"type": "press", "key": "ArrowLeft"}]},
    {"type": "repeat", "count": 2, "actions": []},
    {"type": "repeat", "count": 2, "actions": [{"type": "navigate", "url": "https://example.test/"}]},
    {"type": "repeat", "count": 2, "actions": [{"type": "press", "key": "ArrowLeft"}], "extra": 1},
    {"type": "repeat", "count": 2, "actions": [{"type": "press", "key": "ArrowLeft"}], "stop_on": {"expect": {}}},
    {"type": "repeat", "count": 2, "actions": [{"type": "press", "key": "ArrowLeft"}], "stop_on": {"expect": {"origin": "https://a.test"}, "expect_timeout_ms": 99999}},
    {"type": "repeat", "count": 31, "actions": [{"type": "press", "key": "ArrowLeft"}, {"type": "press", "key": "ArrowRight"}]},
    {"type": "repeat", "count": 2, "actions": [
        {"type": "repeat", "count": 2, "actions": [{"type": "repeat", "count": 2, "actions": [{"type": "press", "key": "Tab"}]}]},
    ]},
])
def test_repeat_rejects_invalid_or_oversized_macros(bad):
    core = harness.BrowserHarnessCore()
    with pytest.raises(constants.HarnessError) as err:
        asyncio.run(core.act("env-01", [bad], observe_after="none"))
    assert err.value.error_code == "BAD_REQUEST"


def test_settle_end_defers_non_navigating_steps_to_batch_end(monkeypatch):
    page = fixture_page("Ready")
    core = make_core(page)
    monkeypatch.setattr(inp, "dispatch_scroll", AsyncMock(return_value=(0, 600)))
    steps = [{"type": "scroll", "delta_y": 600} for _ in range(3)]
    asyncio.run(core.act("env-01", steps, observe_after="none", settle="end"))
    assert page.micro_settle.await_count == 1
    assert page.micro_settle.await_args.kwargs == {
        "base_wait_ms": 120, "max_settle_ms": 1500, "nav_window_ms": 140, "nav_mark": (0, 0, "tab"),
    }
    page.refresh_tab_list.assert_not_awaited()

    page2 = fixture_page("Ready")
    core2 = make_core(page2)
    asyncio.run(core2.act("env-01", steps, observe_after="none"))
    assert page2.micro_settle.await_count == 3
    assert page2.refresh_tab_list.await_count == 2


def test_settle_end_flushes_before_page_dependent_step(monkeypatch):
    page = fixture_page("Ready")
    core = make_core(page)
    chord = AsyncMock()
    click = AsyncMock()
    monkeypatch.setattr(inp, "dispatch_key_chord", chord)
    monkeypatch.setattr(inp, "dispatch_mouse_click_sequence", click)
    core._resolve_action_target = AsyncMock(return_value=(10, 10, None))
    steps = [{"type": "press", "key": "ArrowLeft"},
             {"type": "click", "x": 10, "y": 10, "coord_space": "viewport_css"}]
    _, _, meta = asyncio.run(core.act("env-01", steps, observe_after="none", settle="end"))
    assert meta["executed_steps"] == 2 and click.await_count == 1
    assert page.micro_settle.await_count == 2
    assert page.micro_settle.await_args_list[0].kwargs["nav_window_ms"] == 140
    assert page.micro_settle.await_args_list[1].kwargs["nav_window_ms"] == 160


def test_repeat_long_summary_is_compacted(monkeypatch):
    page = fixture_page("Ready")
    core = make_core(page)
    chord = AsyncMock()
    monkeypatch.setattr(inp, "dispatch_key_chord", chord)
    action = {"type": "repeat", "count": 25, "actions": [{"type": "press", "key": "ArrowLeft"}]}
    text, _, meta = asyncio.run(core.act("env-01", [action], observe_after="none"))
    assert meta["executed_steps"] == 25 and len(meta["steps"]) == 25
    assert meta["steps_omitted"] == 5 and meta["step_type_counts"] == {"press": 25}
    assert "steps_omitted=5" in text and "step_type_counts=" in text and len(text) < 10000


def test_repeat_hits_macro_time_limit(monkeypatch):
    page = fixture_page("Ready")
    core = make_core(page)
    clock = {"t": 1000.0}

    class FakeTime:
        def monotonic(self):
            return clock["t"]

        def perf_counter_ns(self):
            return int(clock["t"] * 1e9)

    async def slow_chord(*args, **kwargs):
        clock["t"] += 40.0

    monkeypatch.setattr(inp, "dispatch_key_chord", slow_chord)
    monkeypatch.setattr(harness, "time", FakeTime())
    action = {"type": "repeat", "count": 5, "actions": [{"type": "press", "key": "ArrowLeft"}]}
    _, _, meta = asyncio.run(core.act("env-01", [action], observe_after="none"))
    assert meta["executed_steps"] == 1 and meta["reason"] == "macro_time_limit"
    assert meta["repeat"] == [{"group": 0, "iterations": 1, "count": 5, "stop": "macro_time_limit"}]
