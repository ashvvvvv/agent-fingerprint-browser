from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import asyncio
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
from fp_harness_pkg import harness


def test_timing_is_opt_in_and_counts_phases(monkeypatch):
    core = harness.BrowserHarnessCore()
    cdp = SimpleNamespace(
        active_session_id="session", active_target_id="target", active_loader_id="document",
        active_url="https://example.test", active_title="Test", _last_compliance_url="",
        last_ax_texts=[], ref_table={}, last_compliance_gate="clear",
        micro_settle=AsyncMock(return_value=False),
    )
    core._get_exclusive_session = AsyncMock(return_value=(cdp, None))
    core._resolve_action_target = AsyncMock(return_value=(10, 10, None))
    core._observe_unlocked = AsyncMock(return_value=("view", None, {}))
    monkeypatch.setattr(harness.inp, "dispatch_mouse_click_sequence", AsyncMock())
    ticks = iter(i * 1_000_000 for i in [0, 1, 3, 3, 5, 9, 11, 12, 20])
    # Patch the module binding, not asyncio's shared time module.
    monkeypatch.setattr(harness, "time", SimpleNamespace(
        perf_counter_ns=lambda: next(ticks), monotonic=lambda: 0,
    ))
    actions = [{"type": "click", "x": 10, "y": 10, "coord_space": "viewport_css"}]
    plain, _, plain_meta = asyncio.run(core.act("env-01", actions))
    assert "TIMING" not in plain and "timing" not in plain_meta["batch"]
    assert "action_ms" not in plain_meta["batch"]["steps"][0]
    text, _, meta = asyncio.run(core.act("env-01", actions, include_timing=True))
    assert "[TIMING:" in text
    assert meta["batch"]["steps"][0]["action_ms"] == 8.0
    assert meta["batch"]["timing"] == {
        "queue_ms": 1.0, "session_ms": 2.0, "execution_ms": 9.0,
        "settle_ms": 4.0, "observation_ms": 8.0, "total_ms": 20.0,
    }


def test_receipt_keeps_gate_without_publishing_refs_or_screenshot(monkeypatch):
    core = harness.BrowserHarnessCore()
    cdp = SimpleNamespace(
        active_session_id="session", active_target_id="target",
        active_url="https://example.test/gate", active_title="Policy test",
        css_w=100, css_h=100, dpr=1.0, open_dialogs=[],
        ref_table={1: object()}, _prev_signatures={"stale"}, _prev_url_for_delta="old",
        send=AsyncMock(return_value={}), refresh_tab_list=AsyncMock(return_value=([], 1)),
    )
    monkeypatch.setattr(harness.obs, "_parse_ax_map", lambda _data: ({}, ["fixture"]))
    candidate = object()
    monkeypatch.setattr(harness.obs, "_extract_candidates_from_snapshot", lambda *a, **kw: ([candidate], {}, 5))
    cull = AsyncMock(side_effect=AssertionError("receipt should not hit-test candidate list"))
    monkeypatch.setattr(harness.obs, "cull_occluded_refs", cull)

    def classifier(url, title, labels, refs):
        assert labels == ["fixture"] and refs == [candidate]
        return "handoff_required", "captcha_challenge"

    monkeypatch.setattr(harness.obs, "detect_passive_compliance_gate", classifier)
    status, image, meta = asyncio.run(core._capture_once_on_session(
        cdp, lease=None, env_meta=None, mode="receipt", full_ax=False, max_elements=80
    ))
    assert "Human handoff required" in status
    assert image is None and meta["refs_count"] == 0 and not cdp.ref_table
    assert cdp.last_compliance_gate == "handoff_required"
    assert cdp.last_compliance_reason == "captcha_challenge"
    assert not any(call.args[0] == "Page.captureScreenshot" for call in cdp.send.call_args_list)
    cull.assert_not_awaited()


def test_mcp_action_defaults_to_receipt_but_explicit_snapshot_survives():
    from fp_browser_mcp import DualFramingStdioServer

    server = DualFramingStdioServer()
    server.core.act = AsyncMock(return_value=("fixture result", None, {}))
    args = {"env_id": "env-01", "actions": [{"type": "wait", "ms": 100}]}
    result = asyncio.run(server._dispatch_tool_call("fp_act", args))
    assert not result["isError"]
    server.core.act.assert_awaited_once_with("env-01", args["actions"], observe_after="receipt", include_timing=False, full_ax=False)
    server.core.act.reset_mock()
    asyncio.run(server._dispatch_tool_call("fp_act", {**args, "observe_after": "compact", "include_timing": True, "full_ax": True}))
    server.core.act.assert_awaited_once_with("env-01", args["actions"], observe_after="compact", include_timing=True, full_ax=True)


def test_detected_gate_requests_chat_not_takeover(monkeypatch):
    """Detection is not a request to change workspace state."""
    core = harness.BrowserHarnessCore()
    page = SimpleNamespace(
        active_session_id="session", active_target_id="target", active_loader_id="document",
        active_url="https://example.test/gate", active_title="Policy test", _last_compliance_url="",
        last_ax_texts=[], ref_table={}, last_compliance_gate="clear",
    )
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    core.request_handoff = AsyncMock(side_effect=AssertionError("must not create a handoff"))
    core._http.request_json = AsyncMock(side_effect=AssertionError("must not change workspace state"))
    click = AsyncMock(side_effect=AssertionError("must not dispatch input"))
    monkeypatch.setattr(harness.inp, "dispatch_mouse_click_sequence", click)
    monkeypatch.setattr(harness.obs, "detect_passive_compliance_gate", lambda *args: (
        "handoff_required", "captcha_challenge",
    ))

    text, image, report = asyncio.run(core.act(
        "env-01", [{"type": "click", "x": 20, "y": 20, "coord_space": "viewport_css"}], observe_after="none"
    ))
    assert image is None
    assert report["executed_steps"] == 0
    assert report["next_action"] == "notify_user_in_chat"
    assert "next_action=notify_user_in_chat" in text
    click.assert_not_awaited()
    core.request_handoff.assert_not_awaited()
    core._http.request_json.assert_not_awaited()
