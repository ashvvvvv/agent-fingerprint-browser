"""Two harness processes, one disposable loopback gateway and real Chromium."""
import asyncio
import base64
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from test_security_and_concurrency import _async_test
from test_workspace_controls_chromium import real_chromium_gateway, requires_chromium


@requires_chromium
@_async_test
async def test_cross_process_after_new_tab_receipt_failure():
    async with real_chromium_gateway() as (env, spawn):
        eid = "env-01"
        core = env.new_harness("original")
        html = b"<title>Offline</title><button>Same page</button>"
        action = {"type": "new_tab", "url": "data:text/html;base64," + base64.b64encode(html).decode()}
        try:
            await core.claim_env(eid)
            await core.act(eid, [action], observe_after="none")
            cdp = core._sessions[eid]
            other = cdp.active_target_id
            # Fail only the final read, after the real second Target.createTarget and attach.
            with patch.object(core, "_capture_once_on_session", side_effect=TimeoutError()):
                with pytest.raises(env.harness_mod.HarnessError) as failure:
                    await core.act(eid, [action], max_retries=0)
            assert failure.value.error_code == "POST_ACTION_OBSERVATION_FAILED"
            target, bookmark = cdp.active_target_id, failure.value.details["tab_resume"]
            assert bookmark and target and target != other
        finally:
            await core.release_env(eid)
            await core.shutdown()

        proc = await spawn(
            sys.executable, "-B", "-c", _RECLAIM, bookmark,
            cwd=Path(__file__).resolve().parents[1] / "mcp",
            env={**os.environ, "FP_BROWSER_CDP_URL": env.gw_cdp_base, "FP_BROWSER_PROXY_MODE": "direct"},
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), 45)
            assert proc.returncode == 0
            assert json.loads(out) == [target, bookmark, False]
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()


_RECLAIM = """
import asyncio, json, sys
from fp_browser_mcp import DualFramingStdioServer

async def run():
    server = DualFramingStdioServer()
    core = server.core
    eid = 'env-01'
    try:
        claim = await server._dispatch_tool_call('fp_claim_env', {'env_id':eid,'tab_resume':sys.argv[1]})
        assert not claim['isError'] and json.loads(claim['content'][0]['text'])['tab_resumed']
        result = await server._dispatch_tool_call('fp_observe', {'env_id':eid,'mode':'compact'})
        text = result['content'][0]['text']
        assert 'Same page' in text and '[TAB_RESUME: '+sys.argv[1]+']' in text
        cdp = core._sessions[eid]
        _, _, result = await core.act(eid, [{'type': 'close_popup'}], observe_after='none')
        print(json.dumps([cdp.active_target_id, core._tab_resume(cdp), result['steps'][0]['closed_popup']]))
    finally:
        await core.shutdown()

asyncio.run(run())
"""
