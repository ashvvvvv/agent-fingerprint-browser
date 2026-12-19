"""Real Chromium acceptance for batched ref resolution, focus batch, repeat macro and settle=end."""
import asyncio
import base64
import json
import os
import re
import struct
import sys

from test_security_and_concurrency import _async_test
from test_workspace_controls_chromium import ROOT, real_chromium_gateway, requires_chromium

HTML = b"""<!doctype html><html><head><title>Speed Batch Fixture</title></head><body>
<input id="name" aria-label="Name" oninput="document.getElementById('echo').textContent='Echo:'+this.value">
<div id="echo">Echo:</div>
<div id="count">Count 0</div>
<div style="height:650px"></div>
<button style="height:200px;width:200px" onclick="document.getElementById('out').textContent='Far clicked'">Far Button</button>
<div id="out">not clicked</div>
<div id="dragsrc" style="position:absolute;left:20px;top:260px;width:60px;height:40px;background:#333"></div>
<div id="dragdst" style="position:absolute;left:400px;top:260px;width:120px;height:60px;border:2px solid #888"></div>
<div id="dragpos">idle</div>
<canvas id="pad" width="200" height="100" style="position:absolute;left:600px;top:20px;width:200px;height:100px;border:1px solid #444" onclick="const r=this.getBoundingClientRect();document.getElementById('canvasout').textContent='Canvas hit '+Math.round((event.clientX-r.left)*200/r.width)+','+Math.round((event.clientY-r.top)*100/r.height)"></canvas>
<div id="canvasout">canvas idle</div>
<script>
let n = 0;
document.addEventListener('keydown', e => {
  if (e.key === 'ArrowRight') { n += 1; document.getElementById('count').textContent = 'Count ' + n; }
});
let dragging = false;
document.getElementById('dragsrc').addEventListener('mousedown', () => { dragging = true; });
document.addEventListener('mousemove', e => {
  if (dragging) { document.getElementById('dragpos').textContent = 'Moving ' + Math.round(e.clientX) + ',' + Math.round(e.clientY); }
});
document.addEventListener('mouseup', e => {
  if (dragging) { dragging = false; document.getElementById('dragpos').textContent = 'Dropped ' + Math.round(e.clientX) + ',' + Math.round(e.clientY); }
});
</script></body></html>"""


@requires_chromium
@_async_test
async def test_speed_batches_through_real_mcp():
    async with real_chromium_gateway() as (env, real_exec):
        await verify(env, real_exec)


async def verify(env, real_exec):
    proc = await real_exec(sys.executable, str(ROOT / "scripts" / "mcp_local.py"),
                           "--gateway-port", str(env.gw_port), env={**os.environ, "CDP_TOKEN": env.cdp_token},
                           stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    seq = 0

    async def rpc(method, params):
        nonlocal seq
        seq += 1
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": seq, "method": method, "params": params}) + "\n").encode())
        await proc.stdin.drain()
        out = json.loads(await asyncio.wait_for(proc.stdout.readline(), 30))
        assert out["id"] == seq
        return out["result"]

    async def tool_rsp(name, **kw):
        rsp = await rpc("tools/call", {"name": name, "arguments": {"env_id": "env-01", **kw}})
        text = "\n".join(item["text"] for item in rsp["content"] if item.get("type") == "text")
        assert not rsp.get("isError"), text[:500]
        return text, rsp

    async def tool(name, **kw):
        text, _ = await tool_rsp(name, **kw)
        return text

    def ref(text, role, name):
        match = re.search(r"(@e\d+) \[" + role + r'\] "' + re.escape(name) + r'"', text)
        assert match, f"missing {role} {name} in:\n{text[:800]}"
        return match[1]

    url = "data:text/html;base64," + base64.b64encode(HTML).decode()
    await tool("fp_act", actions=[{"type": "new_tab", "url": url}], observe_after="none")
    text = await tool("fp_observe", mode="compact", full_ax=True)
    assert "Speed Batch Fixture" in text and "Count 0" in text

    # 1) fill merges DOM.focus + select-all + keys into one batch; expect checkpoint verifies the value.
    name_ref = ref(text, "textbox", "Name")
    reply = await tool("fp_act", actions=[{
        "type": "fill", "ref": name_ref, "text": "abc123",
        "expect": {"accessible_text_contains": "Echo:abc123"},
    }], observe_after="none")
    assert "executed=1/1" in reply and "stopped_at_step=" not in reply, reply

    # 2) Offscreen (partially below fold) ref: scrollIntoViewIfNeeded + getContentQuads travel in one batch.
    far_ref = ref(text, "button", "Far Button")
    reply = await tool("fp_act", actions=[{
        "type": "click", "ref": far_ref,
        "expect_timeout_ms": 1500, "expect": {"accessible_text_contains": "Far clicked"},
    }], observe_after="none")
    assert "executed=1/1" in reply and "stopped_at_step=" not in reply, reply

    # 3) repeat + stop_on + settle=end: four deferred key presses, early stop when the counter reaches 4.
    macro = [{
        "type": "repeat", "count": 6, "actions": [{"type": "press", "key": "ArrowRight"}],
        "stop_on": {"expect": {"accessible_text_contains": "Count 4"}},
    }]
    reply = await tool("fp_act", actions=macro, settle="end", observe_after="none")
    assert "executed=4/6" in reply and "reason=repeat_stop_matched" in reply, reply
    assert "stop_on_matched" in reply and "steps_omitted" not in reply, reply
    text = await tool("fp_observe", mode="compact", full_ax=True)
    assert "Count 4" in text

    # 4) settle=end scroll repeat keeps the root scroll offset after the single end-of-batch settle.
    reply = await tool("fp_act", actions=[{"type": "repeat", "count": 3, "actions": [{"type": "scroll", "delta_y": 200}]}],
                       settle="end", observe_after="receipt")
    assert "executed=3/3" in reply and "ROOT_SCROLL" in reply, reply
    match = re.search(r"ROOT_SCROLL: x=[-\d.]+ y=(\d+)", reply)
    assert match and int(match[1]) >= 100, reply

    # 5) crop + zoom returns a magnified region and image_px maps inside the crop rect.
    await tool("fp_act", actions=[{"type": "scroll", "delta_y": -900}], observe_after="none")
    crop_text, rsp = await tool_rsp("fp_observe", mode="som", crop={"x": 0, "y": 0, "w": 300, "h": 80}, zoom=2)
    assert "crop_css=(0,0 300x80) zoom=2" in crop_text, crop_text[:500]
    images = [b for b in rsp["content"] if b.get("type") == "image"]
    assert images, "crop observe returned no image"
    png = base64.b64decode(images[0]["data"])
    assert struct.unpack(">II", png[16:24]) == (600, 160)
    # Name input center css ~ (96, 22) -> crop image_px (192, 44)
    reply = await tool("fp_act", actions=[{"type": "click", "x": 192, "y": 44, "coord_space": "image_px"}],
                       observe_after="compact", post_wait_ms=50)
    assert "executed=1/1" in reply and "KEYBOARD_FOCUS: @e1" in reply, reply

    # 5b) built-in tile montage: one call returns an enlarged labeled grid with CSS centers.
    montage_text, mrsp = await tool_rsp("fp_observe", montage="2x2", crop={"x": 0, "y": 0, "w": 300, "h": 80})
    assert "[MONTAGE: 2x2 tiles=4" in montage_text and "#1 (" in montage_text, montage_text[:600]
    mimg = base64.b64decode([b for b in mrsp["content"] if b.get("type") == "image"][0]["data"])
    assert struct.unpack(">II", mimg[16:24]) == (464, 508)

    # 5c) crop="canvas" resolves to the detected canvas and image_px clicks map inside it.
    await tool("fp_act", actions=[{"type": "scroll", "delta_y": -900}], observe_after="none")
    ctext, crsp = await tool_rsp("fp_observe", crop="canvas", zoom=2, mode="som")
    assert "crop_css=(600,20 202x102) zoom=2" in ctext, ctext[:600]
    cimg = base64.b64decode([b for b in crsp["content"] if b.get("type") == "image"][0]["data"])
    assert struct.unpack(">II", cimg[16:24]) == (404, 204)
    reply = await tool("fp_act", actions=[{
        "type": "click", "x": 100, "y": 100, "coord_space": "image_px",
        "expect_timeout_ms": 1500, "expect": {"accessible_text_contains": "Canvas hit"},
    }], observe_after="compact", post_wait_ms=50)
    assert "executed=1/1" in reply and "stopped_at_step=" not in reply, reply
    etext, ersp = await tool_rsp("fp_observe", crop="canvas", zoom=2, mode="raw", enhance="gray+contrast")
    assert "enhance=gray+contrast" in etext, etext[:600]
    eimg = base64.b64decode([b for b in ersp["content"] if b.get("type") == "image"][0]["data"])
    assert struct.unpack(">II", eimg[16:24]) == (404, 204)

    # 5d) multi-box montage enlarges chosen regions (viewport_css or previous-image px).
    btext, brsp = await tool_rsp("fp_observe", montage={"boxes": [[0, 0, 300, 80]], "cols": 1, "cell": 200})
    assert "[MONTAGE: boxes tiles=1" in btext and "#1 (" in btext, btext[:600]
    bimg = base64.b64decode([b for b in brsp["content"] if b.get("type") == "image"][0]["data"])
    assert struct.unpack(">II", bimg[16:24]) == (216, 238)

    # 6) stale ref mid-batch returns a partial receipt instead of swallowing completed steps.
    reply = await tool("fp_act", actions=[
        {"type": "press", "key": "ArrowRight"},
        {"type": "click", "ref": "@e99"},
    ], observe_after="none")
    assert "executed=1/2" in reply and "stopped_at_step=1 reason=stale_ref" in reply, reply
    assert "next_action=observe_before_retry" in reply and "failed_step=" in reply, reply

    # 7) coordinate drag (canvas/iframe drag challenges): press, interpolated moves, release.
    reply = await tool("fp_act", actions=[{
        "type": "drag_xy", "from_x": 50, "from_y": 280, "to_x": 460, "to_y": 290,
        "coord_space": "viewport_css", "steps": 10,
        "expect_timeout_ms": 1500, "expect": {"accessible_text_contains": "Dropped"},
    }], observe_after="none")
    assert "executed=1/1" in reply and "stopped_at_step=" not in reply, reply

    await tool("fp_act", actions=[{"type": "close_popup"}], observe_after="none")
