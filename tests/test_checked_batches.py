"""Checked action batches and the optional loopback MCP launcher."""
import asyncio
import json
import os
from pathlib import Path
import sys
from unittest.mock import AsyncMock

import pytest

from test_security_and_concurrency import ClusterTestEnv, _async_test
from fp_harness_pkg import cdp_session, checkpoints, constants, harness

ROOT = Path(__file__).resolve().parents[1]


def fixture_page(text):
    gw = constants.GatewayEndpointConfig("https://x", "wss://x", "https://x", "wss://x", "")
    page = cdp_session.NativeCDPSession("env-01", "wss://x", "exclusive", gw)
    page.active_session_id = "session"
    page.active_target_id = "tab"
    page.active_loader_id = "loader"
    page.active_url = "https://example.test/receipt"
    page.active_title = "My receipt"
    page.known_pages = {"tab": {"type": "page"}}
    page.send = AsyncMock(return_value={"nodes": [{"name": {"value": text}}]})
    page.refresh_tab_list = AsyncMock(return_value=([], 1))
    page.micro_settle = AsyncMock(return_value=False)
    return page


def test_checked_batch_stops_before_second_input_on_mismatch(monkeypatch):
    core = harness.BrowserHarnessCore()
    page = fixture_page("Not saved")
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    core._resolve_action_target = AsyncMock(return_value=(10, 10, None))
    click = AsyncMock()
    monkeypatch.setattr(harness.inp, "dispatch_mouse_click_sequence", click)
    step = {"type": "click", "x": 10, "y": 10, "coord_space": "viewport_css"}
    _, _, result = asyncio.run(core.act("env-01", [
        {**step, "expect": {"origin": "https://example.test:443", "accessible_text_contains": "Confirmed"}},
        step,
    ], observe_after="none"))
    assert result["executed_steps"] == 1
    assert result["reason"] == "checkpoint_mismatch"
    assert result["steps"][0]["checkpoint"]["unmatched"] == ("accessible_text_contains",)
    click.assert_awaited_once()
    page.send.assert_awaited_once()


def test_successful_checkpoint_uses_same_active_page_and_accessible_labels():
    page = fixture_page("Confirmed order")
    result = asyncio.run(checkpoints.check_page(page, {
        "origin": "https://example.test:443", "title_contains": "RECEIPT",
        "accessible_text_contains": "confirmed",
    }, refresh=True))
    assert result.code is None
    page.refresh_tab_list.assert_awaited_once()
    page.send.assert_awaited_once_with("Accessibility.getFullAXTree", session_id="session", timeout=8.0)


def test_invalid_checkpoint_prevents_earlier_actions():
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock()
    with pytest.raises(constants.HarnessError) as err:
        asyncio.run(core.act("env-01", [{"type": "click", "ref": "@e1"}, {"type": "wait", "expect": {"script": "invalid"}}]))
    assert err.value.error_code == "BAD_REQUEST"
    core._get_exclusive_session.assert_not_awaited()


def test_checkpoint_gate_only_reports_chat_without_creating_handoff(monkeypatch):
    core = harness.BrowserHarnessCore()
    page = fixture_page("Verify you are human")
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    core._resolve_action_target = AsyncMock(return_value=(10, 10, None))
    core.request_handoff = AsyncMock(side_effect=AssertionError("no automatic takeover"))
    click = AsyncMock()
    monkeypatch.setattr(harness.inp, "dispatch_mouse_click_sequence", click)
    step = {"type": "click", "x": 10, "y": 10, "coord_space": "viewport_css"}
    _, _, result = asyncio.run(core.act("env-01", [
        {**step, "expect": {"title_contains": "receipt"}}, step,
    ], observe_after="none"))
    assert result["executed_steps"] == 1
    assert result["next_action"] == "notify_user_in_chat"
    assert page.last_compliance_gate == "handoff_required"
    core.request_handoff.assert_not_awaited()
    click.assert_awaited_once()


@_async_test
async def test_loopback_launcher_through_existing_gateway():
    async with ClusterTestEnv() as env:
        launcher = ROOT / "scripts/mcp_local.py"
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-u", str(launcher), "--gateway-port", str(env.gw_port),
            env=dict(os.environ, CDP_TOKEN=env.cdp_token, FP_BROWSER_PROXY_MODE="env",
                     http_proxy="http://127.0.0.1:1", FP_BROWSER_CDP_URL="http://127.0.0.1:2/no"),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )

        async def rpc(i, method, params):
            req = {"jsonrpc": "2.0", "id": i, "method": method, "params": params}
            proc.stdin.write((json.dumps(req) + "\n").encode())
            await proc.stdin.drain()
            data = json.loads(await asyncio.wait_for(proc.stdout.readline(), 10))
            out = data["result"]
            assert not out.get("isError"), out
            return out

        try:
            init = await rpc(1, "initialize", {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "loopback-test", "version": "1"},
            })
            assert init["protocolVersion"]
            for i, tool, args in (
                (2, "fp_list_envs", {}),
                (3, "fp_claim_env", {"env_id": "env-01", "owner": "loopback-test"}),
                (4, "fp_observe", {"env_id": "env-01"}),
                (5, "fp_release_env", {"env_id": "env-01"}),
            ):
                await rpc(i, "tools/call", {"name": tool, "arguments": args})
        finally:
            proc.stdin.close()
            await asyncio.wait_for(proc.wait(), 10)


def test_insert_mode_sends_one_insert_for_plain_text():
    page = fixture_page("form")
    asyncio.run(harness.inp.dispatch_text_input(page, "plain text", text_mode="insert"))
    page.send.assert_awaited_once_with("Input.insertText", {"text": "plain text"}, session_id="session")


def test_insert_rejects_control_keys_before_any_input():
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock()
    with pytest.raises(constants.HarnessError):
        asyncio.run(core.act("env-01", [{"type": "fill", "text_mode": "insert", "text": "a\tb"}]))
    core._get_exclusive_session.assert_not_awaited()


def test_checkpoint_overlaps_independent_reads():
    page = fixture_page("Confirmed order")

    async def run():
        reading_ax, reading_tabs = asyncio.Event(), asyncio.Event()

        async def ax(*args, **kwargs):
            reading_ax.set()
            await reading_tabs.wait()
            return {"nodes": [{"name": {"value": "Confirmed order"}}]}

        async def tabs():
            reading_tabs.set()
            await reading_ax.wait()

        page.send = ax
        page.refresh_tab_list = tabs
        return await asyncio.wait_for(checkpoints.check_page(page, {
            "accessible_text_contains": "Confirmed order",
        }, refresh=True), timeout=1)

    assert asyncio.run(run()).code is None


@pytest.mark.parametrize("change", ["url", "loader", "tab_closed", "dialog"])
def test_parallel_checkpoint_rejects_mixed_page_data(change):
    page = fixture_page("Confirmed order")

    async def refresh():
        if change == "url":
            page.active_url = "https://example.test/other"
        elif change == "loader":
            page.active_loader_id = "new-loader"
        elif change == "tab_closed":
            page.known_pages.clear()
        else:
            page.open_dialogs.append({"type": "alert"})

    page.refresh_tab_list = refresh
    result = asyncio.run(checkpoints.check_page(page, {
        "accessible_text_contains": "Confirmed order",
    }, refresh=True))
    assert result.code == ("js_dialog_opened" if change == "dialog" else "checkpoint_page_changed")


def test_failed_ax_read_cancels_tab_refresh_before_returning():
    page = fixture_page("Confirmed order")

    async def run():
        refresh_started = asyncio.Event()
        refresh_drained = asyncio.Event()

        async def ax(*args, **kwargs):
            await refresh_started.wait()
            raise TimeoutError("AX unavailable")

        async def tabs():
            refresh_started.set()
            try:
                await asyncio.Future()
            finally:
                refresh_drained.set()

        page.send = ax
        page.refresh_tab_list = tabs
        with pytest.raises(TimeoutError, match="AX unavailable"):
            await asyncio.wait_for(checkpoints.check_page(page, {
                "accessible_text_contains": "Confirmed order",
            }, refresh=True), timeout=1)
        assert refresh_drained.is_set()

    asyncio.run(run())


def test_async_checkpoint_waits_for_status_without_repeating_click(monkeypatch):
    core = harness.BrowserHarnessCore()
    page = fixture_page("Pending")
    page.send.side_effect = [
        {"nodes": [{"name": {"value": "Pending"}}]},
        {"nodes": [{"name": {"value": "Confirmed"}}]},
    ]
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    core._resolve_action_target = AsyncMock(return_value=(10, 10, None))
    click = AsyncMock()
    monkeypatch.setattr(harness.inp, "dispatch_mouse_click_sequence", click)
    _, _, result = asyncio.run(core.act("env-01", [{
        "type": "click", "x": 10, "y": 10, "coord_space": "viewport_css",
        "expect": {"accessible_text_contains": "Confirmed"}, "expect_timeout_ms": 1000,
    }], observe_after="none"))
    assert result["steps"][0]["checkpoint"]["ok"]
    assert page.send.await_count == 2
    click.assert_awaited_once()


@pytest.mark.parametrize("wait_value", [-1, 8001, True, 2.5])
def test_bad_expect_timeout_is_rejected_before_actions(wait_value):
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock()
    with pytest.raises(constants.HarnessError) as err:
        asyncio.run(core.act("env-01", [{"type": "click", "ref": "@e1"}, {"type": "wait", "expect_timeout_ms": wait_value}]))
    assert err.value.error_code == "BAD_REQUEST"
    core._get_exclusive_session.assert_not_awaited()


def test_async_checkpoint_times_out_without_more_input():
    from unittest.mock import patch

    page = fixture_page("Pending")

    async def run():
        loop = asyncio.get_running_loop()
        now = loop.time()

        # Freeze wait_for's clock during the first check. Only the poll delay consumes time.
        async def advance(delay):
            nonlocal now
            now += delay

        with (
            patch.object(loop, "time", lambda: now),
            patch.object(checkpoints, "asyncio", wraps=asyncio) as local_asyncio,
        ):
            local_asyncio.sleep = advance
            return await checkpoints.wait_for_page(
                page, {"accessible_text_contains": "Confirmed"}, refresh=True, timeout_ms=30,
            )

    result = asyncio.run(run())
    assert result.code == "checkpoint_timeout"
    assert result.unmatched == ("accessible_text_contains",)
    page.send.assert_awaited_once_with("Accessibility.getFullAXTree", session_id="session", timeout=8.0)


def test_async_checkpoint_stops_on_navigation_between_polls(monkeypatch):
    page = fixture_page("Pending")

    async def nav(_):
        page.active_loader_id = "new document"

    monkeypatch.setattr(checkpoints.asyncio, "sleep", nav)
    result = asyncio.run(checkpoints.wait_for_page(
        page, {"accessible_text_contains": "Confirmed"}, refresh=True, timeout_ms=1000,
    ))
    assert result.code == "checkpoint_page_changed"
    page.send.assert_awaited_once()


def test_async_checkpoint_never_waits_through_a_live_verification_gate(monkeypatch):
    page = fixture_page("Pending")
    page.send.side_effect = [
        {"nodes": [{"name": {"value": "Pending"}}]},
        {"nodes": [{"name": {"value": "Verify you are human"}}]},
    ]
    monkeypatch.setattr(checkpoints.asyncio, "sleep", AsyncMock())
    result = asyncio.run(checkpoints.wait_for_page(
        page, {"accessible_text_contains": "Confirmed"}, refresh=True, timeout_ms=1000,
    ))
    assert result.code == "compliance_gate_blocked"
    assert page.last_compliance_gate == "handoff_required"
    assert page.send.await_count == 2


def test_checkpoint_can_find_an_exposed_name_after_the_summary_limit():
    page = fixture_page("Ready")
    page.send.return_value = {"nodes": [
        *({"name": {"value": f"Unrelated item {i}"}} for i in range(220)),
        {"name": {"value": "A" * 130 + " Unique confirmation"}},
    ]}
    result = asyncio.run(checkpoints.check_page(page, {"accessible_text_contains": "UNIQUE confirmation"}, refresh=False))
    assert not result.code
    page.send.assert_awaited_once()


def test_checkpoint_still_ignores_hidden_nodes_and_values():
    page = fixture_page("Ready")
    page.send.return_value = {"nodes": [
        {"ignored": True, "name": {"value": "Unique confirmation"}},
        {"name": {"value": "Field"}, "value": {"value": "Unique confirmation"}},
    ]}
    result = asyncio.run(checkpoints.check_page(page, {"accessible_text_contains": "Unique confirmation"}, refresh=False))
    assert result.code == "checkpoint_mismatch"


def test_full_checkpoint_match_does_not_override_verification_gate():
    page = fixture_page("Verify you are human")
    page.send.return_value["nodes"].append({"name": {"value": "Unique confirmation"}})
    result = asyncio.run(checkpoints.check_page(page, {"accessible_text_contains": "Unique confirmation"}, refresh=False))
    assert result.gate_reason == "captcha_challenge"


def test_interrupted_action_is_not_replayed_and_mcp_says_to_observe(monkeypatch):
    import fp_browser_mcp

    # The in-process cluster tests reload the harness package.
    monkeypatch.setattr(fp_browser_mcp, "HarnessError", harness.const.HarnessError)
    server = fp_browser_mcp.DualFramingStdioServer()
    core = server.core
    page = fixture_page("Ready")
    core._sessions["env-01"] = page
    page.close = AsyncMock()
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    key = AsyncMock(side_effect=[None, ConnectionError("input acknowledgement lost")])
    monkeypatch.setattr(harness.inp, "dispatch_key_chord", key)
    result = asyncio.run(server._dispatch_tool_call("fp_act", {
        "env_id": "env-01", "observe_after": "none",
        "actions": [{"type":"press","key":k} for k in ("Tab","Enter","Escape")],
    }))
    assert result["isError"]
    payload = json.loads(result["content"][0]["text"])
    assert payload["error_code"] == "ACTION_OUTCOME_UNKNOWN", payload
    assert payload["details"]["action_index"] == 1
    assert payload["details"]["next_action"] == "observe_before_retry"
    assert [call.args[1] for call in key.await_args_list] == ["Tab", "Enter"]
    assert "env-01" not in core._sessions
    page.close.assert_awaited_once()


def test_close_popup_does_not_navigate_unknown_tab_but_legacy_action_can():
    core = harness.BrowserHarnessCore()
    page = fixture_page("Existing tab")
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    page.send.return_value = {"currentIndex": 1, "entries": [{"id": 13}, {"id": 14}]}
    _, _, strict = asyncio.run(core.act("env-01", [{"type":"close_popup"}], observe_after="none"))
    assert strict["steps"][0]["closed_popup"] is False
    page.send.assert_not_awaited()

    _, _, legacy = asyncio.run(core.act("env-01", [{"type":"back_or_close_popup"}], observe_after="none"))
    assert legacy["steps"][0]["navigated_back"] is True
    assert [call.args[0] for call in page.send.await_args_list] == [
        "Page.getNavigationHistory", "Page.navigateToHistoryEntry",
    ]
