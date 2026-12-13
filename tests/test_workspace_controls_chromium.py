"""Opt-in real Chromium acceptance on a disposable, loopback-only test stack."""
import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import sys
from unittest import mock

import pytest

from test_security_and_concurrency import ClusterTestEnv, _async_test

ROOT = Path(__file__).resolve().parents[1]


requires_chromium = pytest.mark.skipif(
    not os.environ.get("FP_TEST_CHROME"), reason="requires an explicitly configured Chrome for Testing binary"
)


@asynccontextmanager
async def real_chromium_gateway():
    chrome = Path(os.environ["FP_TEST_CHROME"]).resolve()
    assert chrome.is_file() and os.access(chrome, os.X_OK)
    real_exec = asyncio.create_subprocess_exec
    sandbox = ["--no-sandbox"] if os.environ.get("FP_TEST_CHROME_NO_SANDBOX") == "1" else []
    async with ClusterTestEnv() as env:
        fake_exec = asyncio.create_subprocess_exec
        procs = []

        async def launch(program, *args, **kw):
            if str(program) != str(env.fp_manager.CHROME_BIN):
                return await fake_exec(program, *args, **kw)
            chosen = [str(x) for x in args
                      if str(x).startswith(("--remote-debugging-port=", "--user-data-dir="))]
            p = await real_exec(str(chrome), *chosen, "--remote-debugging-address=127.0.0.1",
                                *sandbox, "--disable-background-networking", "--no-proxy-server",
                                "--window-size=1280,860", "about:blank",
                                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            procs.append(p)
            return p
        try:
            with mock.patch("asyncio.create_subprocess_exec", side_effect=launch):
                yield env, real_exec
        finally:
            for proc in procs:
                if proc.returncode is None:
                    proc.terminate()
                    await proc.wait()


@requires_chromium
@_async_test
async def test_workspace_controls_through_real_mcp():
    async with real_chromium_gateway() as (env, real_exec):
        await verify(env, real_exec)


async def verify(env, real_exec):
    import base64
    import json
    import re
    proc = await real_exec(sys.executable, str(ROOT/"scripts"/"mcp_local.py"),
                           "--gateway-port", str(env.gw_port), env={**os.environ,"CDP_TOKEN":env.cdp_token},
                           stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    seq = 0

    async def rpc(method, params):
        nonlocal seq
        seq += 1
        proc.stdin.write((json.dumps({"jsonrpc":"2.0","id":seq,"method":method,"params":params})+"\n").encode())
        await proc.stdin.drain()
        out = json.loads(await asyncio.wait_for(proc.stdout.readline(),20))
        assert out["id"] == seq
        return out["result"]

    async def tool(name, *, error=None, **kw):
        rsp=await rpc("tools/call", {"name":name,"arguments":{"env_id":"env-01",**kw}})
        text="\n".join(item["text"] for item in rsp["content"] if item.get("type")=="text")
        if error:
            assert rsp.get("isError") and json.loads(text)["error_code"]==error, text[:400]
        else:
            assert not rsp.get("isError"), text[:400]
        return text

    async def act(*actions, mode="compact", error=None):
        out=await tool("fp_act", actions=list(actions), observe_after=mode, error=error)
        if not error:
            assert f"executed={len(actions)}/{len(actions)}" in out and "stopped_at_step=" not in out, out[:600]
        return out

    async def see():
        return await tool("fp_observe", mode="compact", full_ax=True)

    def ref(text, role, name):
        m=re.search(r'(@e\d+) \['+role+r'\] "'+re.escape(name)+r'"',text)
        assert m, f"Could not observe {role} {name}"
        return m[1]

    async def on_fixture(filename,title,workflow):
        html=(ROOT/"tests"/"fixtures"/filename).read_bytes()
        url="data:text/html;base64,"+base64.b64encode(html).decode()
        await act({"type":"new_tab","url":url},mode="none")
        text=await see()
        assert title in text
        try:
            await workflow(text)
        finally:
            assert title in await see()
            reply=await act({"type":"close_popup"},mode="none")
            assert '"closed_popup": true' in reply

    async def keys(text):
        panel=ref(text,"region","Recent notes panel")
        menu=ref(text,"menuitem","Compact view")
        text=await act({"type":"press","key":"Tab"})
        assert f"KEYBOARD_FOCUS: {panel}]" in text
        await act({"type":"menu_key","ref":menu,"control_move":"activate",
                   "expect":{"accessible_text_contains":"Selected Compact view"}},error="SCOPED_CONTROL_UNSAFE")
        text=await act({"type":"scroll_panel","ref":panel,"control_move":"down","expect_timeout_ms":900,
                        "expect":{"accessible_text_contains":"Notes scrolled inside panel"}})
        assert "[ROOT_SCROLL: x=0 y=0 CSS px]" in text
        text=await act({"type":"scroll_panel","ref":panel,"control_move":"start","expect_timeout_ms":900,
                        "expect":{"accessible_text_contains":"Notes at start"}})
        text=await act({"type":"press","key":"Tab"})
        assert f"KEYBOARD_FOCUS: {menu}]" in text
        text=await act({"type":"menu_key","ref":menu,"control_move":"next",
                        "expect":{"accessible_text_contains":"Menu focus on Detailed view"}})
        detailed=ref(text,"menuitem","Detailed view")
        assert f"KEYBOARD_FOCUS: {detailed}]" in text
        await act({"type":"menu_key","ref":detailed,"control_move":"activate",
                   "expect":{"accessible_text_contains":"Selected Detailed view"}})
        text=await see()
        assert "Pointer presses 0" in text and "Selected Detailed view" in text

    async def drag(text):
        card=ref(text,"button","Card to move")
        zone=ref(text,"button","Done column")
        await act({"type":"drag_to","ref":card,"target_ref":zone,
                   "expect":{"accessible_text_contains":"Card moved to Done"}})

    async def place_card(text):
        await act({"type":"scroll","coord_space":"viewport_css","x":600,"y":400,"delta_y":170})
        text = await see()
        assert re.search(r"\[ROOT_SCROLL: x=0 y=1[0-9][0-9] CSS px\]", text)
        for x, y in ((85, 15), (30, 65)):
            card = ref(text, "button", "Movable tile")
            board = ref(text, "button", "Placement board")
            await act({"type":"drag_to","ref":card,"target_ref":board,
                       "drop_x_percent":x,"drop_y_percent":y,
                       "expect":{"accessible_text_contains":f"Card at {x} {y}"}})
            text = await see()
            assert f"Card at {x} {y}" in text
        await act({"type":"drag_to","ref":ref(text,"button","Movable tile"),"target_ref":ref(text,"button","Placement board"),
                   "drop_x_percent":55,"drop_y_percent":55,"expect":{"accessible_text_contains":"Card at 55 55"}},
                  error="DRAG_TARGET_UNSAFE")
        assert "Card at 30 65" in await see()

    async def keyboard_move(text):
        move=ref(text,"button","Move card to Done")
        await act({"type":"activate_button","ref":move,"button_focus":"element",
                   "expect":{"accessible_text_contains":"Card moved to Done"}})

    try:
        await rpc("initialize",{"protocolVersion":"2024-11-05","capabilities":{},
                                "clientInfo":{"name":"workspace-controls-test","version":"1"}})
        await tool("fp_claim_env", owner="workspace-controls-acceptance", ttl_sec=90)
        try:
            await on_fixture("checked_keyboard_controls.html","Checked workspace controls",keys)
            await on_fixture("pointer_drag_board.html","Card drag fixture",drag)
            await on_fixture("pointer_drag_board.html","Card drag fixture",keyboard_move)
            await on_fixture("free_placement_board.html","Free placement fixture",place_card)
        finally:
            assert json.loads(await tool("fp_release_env"))["released"]
    finally:
        proc.stdin.close()
        await asyncio.wait_for(proc.wait(),10)

