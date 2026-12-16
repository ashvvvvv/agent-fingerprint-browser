"""Exercise the real input path and inject an acknowledgement loss after dispatch."""
from test_security_and_concurrency import _async_test
from test_workspace_controls_chromium import real_chromium_gateway, requires_chromium


@requires_chromium
@_async_test
async def test_workflow_recovers_without_replaying_input():
    async with real_chromium_gateway():
        await verify()


async def verify():
    import base64
    import importlib
    import json
    import re
    from unittest.mock import patch

    import fp_browser_mcp
    from fp_harness_pkg import constants, observation

    # ClusterTestEnv reloads the harness; match its current error classes.
    server = importlib.reload(fp_browser_mcp).DualFramingStdioServer()
    core = server.core
    eid = "env-01"
    title = "Offline acceptance report"
    fillers = "".join(f'<h3 aria-label="Filler heading {i}">Filler heading {i}</h3>' for i in range(220))
    html = f"""<!doctype html><meta charset=utf-8><title>{title}</title>
    <div style="width:700px"><button type=button id=save>Save test record</button>
    <button type=button id=dialog>Open safety dialog</button>
    <button type=button id=next>Unwanted next input</button>
    <h2 id=sentinel>Sentinel count 0</h2></div>{fillers}
    <h2 id=status>Save count 0</h2>
    <script>
    let n=0;
    save.onclick=()=>document.querySelector('#status').textContent='Save count '+(++n)+' complete';
    next.onclick=()=>sentinel.textContent='Sentinel count 1';
    dialog.onclick=()=>confirm('Confirm test');
    </script>"""
    url = "data:text/html;base64,"+base64.b64encode(html.encode()).decode()
    tid = None
    async def current():
        text, _, meta = await core.observe(eid, mode="compact")
        if tid:
            assert core._sessions[eid].active_target_id == tid
        assert meta["url"] == url and title in text, "unexpected tab"
        return text
    def reference(observed, name):
        return re.search(r'(@e\d+) \[button\] "'+re.escape(name)+r'"', observed)[1]
    def activation(target, count):
        return {"type":"activate_button", "ref":target, "button_focus":"element",
                "expect":{"accessible_text_contains":f"Save count {count} complete"}}
    await core.claim_env(eid, owner="rc-acceptance", ttl_sec=120)
    try:
        _, _, parent = await core.observe(eid, mode="compact")
        parent_tid = core._sessions[eid].active_target_id
        _, _, no_close=await core.act(eid,[{"type":"close_popup"}],observe_after="none")
        assert no_close["steps"][0] == {"step":0,"type":"close_popup","closed_popup":False}
        _, _, unchanged=await core.observe(eid, mode="compact")
        assert unchanged["url"] == parent["url"]
        await core.act(eid,[{"type":"new_tab","url":url}],observe_after="none")
        text=await current()
        session=core._sessions[eid]
        tid=session.active_target_id
        button=reference(text,"Save test record")
        _, _, result = await core.act(eid,[activation(button,1),{"type":"press","key":"Tab"}],observe_after="none")
        assert result["steps"][0]["checkpoint"]["ok"] and result["executed_steps"]==2
        before=await session.send("Accessibility.getFullAXTree",session_id=session.active_session_id)
        _, old_labels=observation._parse_ax_map(before)
        assert not any("Save count 1 complete" in label for label in old_labels), "fixture did not exceed old summary limit"
        text=await current()
        button=reference(text,"Save test record")
        send=session.send
        dropped=0
        async def lost_ack(method, params=None, **kw):
            nonlocal dropped
            answer=await send(method,params,**kw)
            if method=="Input.dispatchKeyEvent" and params.get("key")=="Enter" and params.get("type")=="keyDown":
                dropped+=1
                await session.close()
                raise ConnectionError("simulated acknowledgement lost after real Enter")
            return answer
        session.send=lost_ack
        rpc=await server._dispatch_tool_call("fp_act",{"env_id":eid,"observe_after":"none",
            "actions":[activation(button,2),{"type":"click","ref":reference(text,"Unwanted next input")}]})
        assert rpc["isError"], rpc
        assert json.loads(rpc["content"][0]["text"])["error_code"] == "ACTION_OUTCOME_UNKNOWN", rpc
        text=await current()
        assert core._sessions[eid] is not session and dropped==1
        after=await core._sessions[eid].send("Accessibility.getFullAXTree",session_id=core._sessions[eid].active_session_id)
        def has(snapshot, label):
            return any((node.get("name") or {}).get("value")==label for node in snapshot["nodes"])
        assert has(after,"Save count 2 complete") and has(after,"Sentinel count 0")
        dialog=reference(text,"Open safety dialog")
        _, _, response=await core.act(eid,[{"type":"click","ref":dialog},{"type":"click",
                    "ref":reference(text,"Unwanted next input")}],observe_after="none")
        batch=response.get("batch",response)
        assert batch["reason"]=="js_dialog_opened", response
        live=core._sessions[eid]
        dialog_token=live.open_dialogs[-1]["id"]
        await core.act(eid,[{"type":"dismiss_dialog","dialog_id":dialog_token}],observe_after="none")
        text=await current()
        after=await live.send("Accessibility.getFullAXTree",session_id=live.active_session_id)
        assert has(after,"Sentinel count 0"), "dialog did not block subsequent input"
        assert core._sessions[eid].active_target_id == tid
        test_child = "data:text/html;charset=utf-8,%3Ctitle%3EOffline%20child%20tab%3C%2Ftitle%3E"
        save=reference(text,"Save test record")
        _, _, switched = await core.act(eid,[{"type":"new_tab","url":test_child},
                                          activation(save,3)],observe_after="none")
        assert switched["executed_steps"] == 1 and switched["reason"] == "navigation_or_popup"
        _, _, child = await core.observe(eid, mode="compact")
        assert child["url"] == test_child
        _, _, closed_child = await core.act(eid,[{"type":"close_popup"}],observe_after="none")
        assert closed_child["steps"][0]["closed_popup"] is True
        text=await current()
        assert core._sessions[eid].active_target_id == tid

        # Lose the trailing observation only, after the real Enter and its
        # checkpoint have both completed. Only the reads may be repeated.
        read_bundle = observation.capture_read_bundle

        async def lose_snapshot(*args, **kwargs):
            await read_bundle(*args, **kwargs)
            raise ConnectionError("simulated loss of the post-action snapshot")

        with patch.object(observation, "capture_read_bundle", side_effect=lose_snapshot) as read, \
                patch.object(constants, "BACKOFF_DELAYS", [0]):
            rpc = await server._dispatch_tool_call("fp_act", {
                "env_id": eid, "observe_after": "receipt",
                "actions": [activation(reference(text, "Save test record"), 3)],
            })
        assert read.await_count > 1 and rpc["isError"]
        error = json.loads(rpc["content"][0]["text"])
        assert error["error_code"] == "POST_ACTION_OBSERVATION_FAILED"
        assert error["details"].pop("tab_resume") == core._tab_resume(live)
        assert error["details"] == {
            "executed_steps": 1, "total_steps": 1, "verified_steps": [0],
            "observation_error": "TRANSIENT_EXHAUSTED", "next_action": "observe_before_retry",
        }
        await current()
        live = core._sessions[eid]
        after = await live.send("Accessibility.getFullAXTree", session_id=live.active_session_id)
        assert has(after, "Save count 3 complete") and has(after, "Sentinel count 0")
    finally:
        try:
            if tid and eid in core._sessions:
                assert (await core._sessions[eid].send("Target.closeTarget",{"targetId":tid})).get("success")
        finally:
            assert (await core.release_env(eid)).get("released")
            await core._http.close()
