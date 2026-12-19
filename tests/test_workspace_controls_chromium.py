"""Opt-in real Chromium acceptance on a disposable, loopback-only test stack."""
import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import signal
import sys
from unittest import mock

import pytest

from test_security_and_concurrency import ClusterTestEnv, _async_test

ROOT = Path(__file__).resolve().parents[1]


requires_chromium = pytest.mark.skipif(
    not os.environ.get("FP_TEST_CHROME"), reason="requires an explicitly configured Chromium executable"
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
            profile = next(x.split("=", 1)[1] for x in chosen if x.startswith("--user-data-dir="))
            assert Path(profile).resolve().is_relative_to(env.tmp_dir.resolve())
            p = await real_exec(str(chrome), *chosen, "--remote-debugging-address=127.0.0.1",
                                "--headless", "--no-first-run", "--no-default-browser-check",
                                *sandbox, "--disable-background-networking", "--no-proxy-server",
                                "--window-size=1280,860", "about:blank",
                                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                                **({"start_new_session": True} if os.name == "posix" else {}))
            pgid = None
            if os.name == "posix":
                try:
                    pgid = os.getpgid(p.pid)
                except OSError:
                    pgid = None
            procs.append((p, pgid))
            return p
        try:
            with mock.patch("asyncio.create_subprocess_exec", side_effect=launch):
                yield env, real_exec
        finally:
            for proc, pgid in procs:
                if proc.returncode is None:
                    proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), 5)
                    except asyncio.TimeoutError:
                        proc.kill()
                        await proc.wait()
                # Chrome child processes can outlive the main process briefly and
                # recreate profile files while the temp tree is removed.
                if pgid is not None:
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except OSError:
                        pass
            if procs:
                await asyncio.sleep(0.2)


@requires_chromium
@_async_test
async def test_workspace_controls_through_real_mcp():
    async with real_chromium_gateway() as (env, real_exec):
        await verify(env, real_exec)


@requires_chromium
@_async_test
async def test_offline_record_success_and_failure_through_real_mcp():
    async with real_chromium_gateway() as (env, real_exec):
        await verify(env, real_exec, records=True)


@requires_chromium
@_async_test
async def test_field_tasks_through_real_mcp():
    async with real_chromium_gateway() as (env, real_exec):
        await verify(env, real_exec, field=True)


async def verify(env, real_exec, *, records=False, field=False):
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

    async def on_fixture(filename, title, workflow, *, html=None):
        if html is None:
            html = (ROOT/"tests"/"fixtures"/filename).read_bytes()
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

    async def record(text, *, fault):
        if fault:
            text = await act({"type": "set_checked", "ref": ref(text, "checkbox", "模拟故障"), "checked": True})
        name = "离线验收-乙" if fault else "离线验收-甲"
        actions = [
            {"type": "fill", "ref": ref(text, "textbox", "记录名称"), "text": name,
             "text_mode": "insert", "focus_mode": "element"},
            {"type": "click", "ref": ref(text, "button", "保存记录"), "expect_timeout_ms": 3000,
             "expect": {"accessible_text_equals": "已保存 1 次", "fail_if_accessible_text_equals": "保存失败"}},
            {"type": "activate_button", "ref": ref(text, "button", "下一步"), "button_focus": "element",
             "expect": {"accessible_text_equals": "已进入下一步 1 次"}},
        ]
        reply = await tool("fp_act", actions=actions, include_timing=True, observe_after="none")
        match = re.search(r"\| steps=(\[.*\])\]$", reply, re.MULTILINE)
        assert match, reply
        steps = json.loads(match[1])
        checkpoint = steps[1]["checkpoint"]
        assert checkpoint["reads"] >= 1 and checkpoint["ok"] is not fault, reply
        lines = [line.strip() for line in (await see()).splitlines() if line.startswith("  ")]
        summary = " | ".join(lines)
        if fault:
            assert "executed=2/3" in reply and "stopped_at_step=1 reason=checkpoint_failed" in reply, reply
            assert "next_action=observe_before_retry" in reply
            assert "保存失败" in summary and "已进入下一步 0 次" in summary and "写入完成" not in summary, summary
        else:
            assert "executed=3/3" in reply and "stopped_at_step=" not in reply, reply
            assert "已保存 1 次" in summary and name in summary and "已进入下一步 1 次" in summary, summary
        print(f"record fault={fault} reads={checkpoint['reads']} check_ms={steps[1]['checkpoint_ms']}")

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

    async def disclosure(text):
        assert '"Card actions" [collapsed]' in text and "drag-source" not in text
        text = await act({"type": "click", "ref": ref(text, "button", "Card actions")})
        assert re.search(r'"Card actions" \[.*expanded', text)
        move = ref(text, "button", "Move card to Done")
        text = await tool("fp_act", actions=[{"type": "click", "ref": move}], observe_after="compact", full_ax=True)
        assert "Card moved to Done" in text and "stopped_at_step=" not in text

    async def field_tasks(text):
        def locate(role, prefix):
            m = re.search(r'(@e\d+) \[' + role + r'\] "' + re.escape(prefix), text)
            assert m, (prefix, text[-6000:])
            return m[1]

        def exact(label):
            return {"accessible_text_equals": label}

        alpha = locate("button", "Unsorted Alpha")
        beta = locate("button", "Unsorted Beta")
        assert not any("Unsorted Alpha" in line and "sort-group=" in line for line in text.splitlines())
        await act({"type": "drag_to", "ref": alpha, "target_ref": beta,
                   "expect": exact("Unsorted Beta → Unsorted Alpha")}, error="DRAG_TARGET_UNSAFE")
        assert "Plain-list pointer presses 0" in await see()
        text = await see()
        assert "保存次数 0" in text and "[PAGE_STATUS]" in text, text[:1000]
        assert text.count("sort-group=") == 3 and text.count("[button]") < 16
        order = "水泵房 → 空调机房 → 配电室"
        sort = {"type": "drag_to", "ref": locate("listitem", "水泵房"),
                "target_ref": locate("listitem", "空调机房"), "expect": exact(order)}
        await act({**sort, "expect": exact("空调机房 → 配电室 → 水泵房")}, error="DRAG_TARGET_UNSAFE")
        text = await act(sort)
        assert order in text and "保存次数 0" in text
        assert text.index('[listitem] "水泵房') < text.index('[listitem] "空调机房') < text.index('[listitem] "配电室')
        assert '"上移水泵房" [disabled]' in text
        text = await act({"type": "scroll", "ref": locate("group", "工单搜索结果"), "delta_y": 536})
        assert "scroll-y=536/536" in text and "ROOT_SCROLL: x=0 y=0" in text
        text = await act({"type": "click", "ref": locate("button", "屋顶风机振动"), "expect": exact("GD-1052")},
                         {"type": "scroll", "ref": locate("radiogroup", "选择巡检负责人"), "delta_y": 600})
        assert "scroll-y=600/600" in text and "ROOT_SCROLL: x=0 y=0" in text
        assert '"工单优先级" val="中"' in text and '[radio] "余安' not in text
        text = await act({"type": "set_checked", "ref": locate("radio", "顾宁"), "checked": True})
        assert "顾宁 · 给排水组 · P-316" in text and "保存次数 0" in text
        assert re.search(r'\[radio\] "顾宁 [^\n]+checked', text)
        text = await act({"type": "fill", "text_mode": "insert", "focus_mode": "element",
                          "ref": locate("searchbox", "搜索工单"), "text": "空调"},
                         {"type": "move_select", "ref": locate("combobox", "工单状态"),
                          "select_move": "next", "expected_label": "待处理"})
        assert "2 条" in text and "scroll-y=0/536" not in text
        text = await act({"type": "click", "ref": locate("button", "机房空调冷凝水渗漏"), "expect": exact("GD-1048")})
        text = await act({"type": "move_select", "ref": locate("combobox", "工单优先级"),
                          "select_move": "last", "expected_label": "紧急"})
        saved = "GD-1048 已保存 · 优先级：紧急"
        text = await act({"type": "click", "ref": locate("button", "保存修改"),
                          "expect": exact(saved), "expect_timeout_ms": 3000})
        assert saved in text and "保存次数 1" in text and "2 条" in text
        assert '"工单状态" val="待处理"' in text and '"搜索工单" val="空调"' in text

    async def keyboard_move(text):
        move=ref(text,"button","Move card to Done")
        await act({"type":"activate_button","ref":move,"button_focus":"element",
                   "expect":{"accessible_text_contains":"Card moved to Done"}})

    try:
        await rpc("initialize",{"protocolVersion":"2024-11-05","capabilities":{},
                                "clientInfo":{"name":"workspace-controls-test","version":"1"}})
        await tool("fp_claim_env", owner="workspace-controls-acceptance", ttl_sec=90)
        try:
            if field:
                await on_fixture("field_tasks.html", "现场调度台", field_tasks)
                html = (ROOT / "tests/fixtures/pointer_drag_board.html").read_text(encoding="utf8")
                html = re.sub(r" data-fp-[a-z-]+", "", html)
                html = html.replace('<button type="button"', '<details><summary>Card actions</summary><button type="button"')
                await on_fixture(None, "Card drag fixture", disclosure, html=html.replace("</button>", "</button></details>").encode())
                return
            if records:
                for fault in (False, True):
                    await on_fixture("workflow_acceptance.html", "新建测试记录", lambda text: record(text, fault=fault))
                return
            await on_fixture("checked_keyboard_controls.html","Checked workspace controls",keys)
            await on_fixture("pointer_drag_board.html","Card drag fixture",drag)
            await on_fixture("pointer_drag_board.html","Card drag fixture",keyboard_move)
            await on_fixture("free_placement_board.html","Free placement fixture",place_card)
        finally:
            assert json.loads(await tool("fp_release_env"))["released"]
    finally:
        proc.stdin.close()
        await asyncio.wait_for(proc.wait(),10)

