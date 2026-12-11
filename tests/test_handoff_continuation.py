"""Existing handoff can be resumed later without issuing another request."""
import asyncio
import json
from unittest import mock

import aiohttp

from test_security_and_concurrency import ClusterTestEnv, _async_test
from fp_browser_mcp import DualFramingStdioServer
from fp_harness_pkg.constants import GatewayEndpointConfig


@_async_test
async def test_mcp_waits_for_existing_occurrence_and_operator_resumes():
    async with ClusterTestEnv() as env:
        server = DualFramingStdioServer()
        base = env.gw_cdp_base
        ws_base = base.replace("http://", "ws://", 1)
        server.core._gw = GatewayEndpointConfig(
            base, ws_base, base.rsplit("/", 1)[0], ws_base.rsplit("/", 1)[0], env.cdp_token
        )

        async def rpc(name, **args):
            return await server._dispatch_tool_call(name, {"env_id": "env-01", **args})

        async def check(seq):
            resp = await rpc("fp_wait_handoff", seq=seq, timeout_sec=1)
            assert not resp["isError"]
            return json.loads(resp["content"][0]["text"])

        jar = aiohttp.CookieJar(unsafe=True)
        try:
            async with aiohttp.ClientSession(cookie_jar=jar) as admin:
                h = {"X-CSRF-Token": await env.admin_login(admin)}

                async def post(action, body, expected=200):
                    async with admin.post(
                        f"{env.mgr_base}/api/profiles/env-01/{action}", headers=h, json=body
                    ) as resp:
                        assert resp.status == expected
                        return await resp.json()

                with mock.patch.object(env.mgr, "focus_profile_window") as focus:
                    requested = await rpc("fp_request_handoff", reason="manual_assist")
                    assert not requested["isError"]
                    summary, body = requested["content"][0]["text"].split("\n", 1)
                    assert "focused=False" in summary and "notice=chat" in summary
                    occurrence = json.loads(body)["handoff"]
                    seq = occurrence["seq"]
                    async with admin.get(f"{env.mgr_base}/api/handoffs") as resp:
                        assert (await resp.json())["total"] == 0
                    # Hiding proactive UI notices must not unfreeze the workspace.
                    async with admin.get(f"{base}/p/env-01/json/version") as resp:
                        assert resp.status == 423
                        assert (await resp.json())["error_code"] == "ENV_HANDOFF_PENDING"

                    # Waiting again must not create another occurrence or expose a page snapshot.
                    pending = await check(seq)
                    assert pending["state"] == "pending" and pending["next_action"] == "wait_handoff"
                    assert pending["current_seq"] == seq
                    assert "profile" not in pending

                    waiter = asyncio.create_task(check(seq))
                    assert await post("resume", {"handoff_id": occurrence["handoff_id"]})
                    resumed = await waiter
                    assert resumed["state"] == "resolved" and resumed["next_action"] == "observe_fresh_page"

                    replacement = (await post("handoff", {"reason": "manual_assist"}))["handoff"]
                    assert replacement["seq"] > seq
                    async with admin.get(f"{env.mgr_base}/api/handoffs") as resp:
                        assert (await resp.json())["total"] == 1
                    stale = await check(seq)
                    assert stale["state"] == "stale" and not stale["resolved"]
                    assert stale["current_seq"] == replacement["seq"]
                    denied = await post("resume", {"handoff_id": occurrence["handoff_id"]}, 409)
                    assert denied["error_code"] == "STALE_HANDOFF"
                    assert await post("resume", {"handoff_id": replacement["handoff_id"]})
                    focus.assert_not_called()
        finally:
            await server.core.shutdown()


@_async_test
async def test_gateway_status_view_skips_profile_and_viewport_work():
    async with ClusterTestEnv() as env, aiohttp.ClientSession() as client:
        with mock.patch.object(env.mgr, "serialize_profile", side_effect=AssertionError("not a page read")):
            async with client.get(f"{env.gw_cdp_base}/profiles/env-01/wait-resume?seq=1&view=status") as resp:
                assert resp.status == 200
                data = await resp.json()
        assert data["stale"] is True
        assert data["handoff"] == {"state": "none", "seq": 0}
        assert "profile" not in data


def test_console_inbox_completion_targets_the_visible_occurrence():
    import pathlib
    import shutil
    import subprocess
    import pytest

    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for the management-console smoke test")
    console = pathlib.Path(__file__).resolve().parents[1] / "server/fp_manager_pkg/static/console.js"
    snippet = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const create = () => ({
  children: [], events: {},
  append(el) { this.children.push(el); },
  replaceChildren() { this.children = []; },
  setAttribute() {},
  addEventListener(type, cb) { this.events[type] = cb; }
});
const nodes = Object.fromEntries(['handoffInbox','handoffInboxStatus','handoffInboxItems'].map(id => [id, create()]));
const document = { getElementById: id => nodes[id], createElement: create, querySelector: () => null, addEventListener() {} };
const calls = [];
const context = { document, calls, assert, URLSearchParams, __FP_BOOT_JSON__: {}, window: { location: { search: '' }, addEventListener() {} } };
vm.createContext(context);
const source = fs.readFileSync(process.argv[1], 'utf8').replace(/bootstrapAuth\(\);\s*$/, '');
vm.runInContext(source, context);
(async () => {
  await vm.runInContext(`
    isAuthed = true;
    api = async () => ({total: 1, items: [{env_id: 'env-test', handoff_id: 'current-id'}]});
    doAct = async (...args) => { calls.push(args.join(':')); };
    pollHandoffInbox();
  `, context);
  assert.match(document.title, /1 待接管/);
  assert.equal(calls.length, 0, 'rendering must not focus any window');
  const [open, done] = nodes.handoffInboxItems.children[0].children;
  await open.events.click();
  await done.events.click();
  assert.deepEqual(calls, ['env-test:focus', 'env-test:resume:current-id']);
  await vm.runInContext("api = async () => ({total: 0, items: []}); pollHandoffInbox()", context);
  assert.equal(nodes.handoffInbox.hidden, true);
  assert.doesNotMatch(document.title, /待接管/);
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
    result = subprocess.run([node, "-e", snippet, str(console)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
