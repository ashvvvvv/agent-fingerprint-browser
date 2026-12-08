"""Repeat image-to-input roundtrips on owned pages; not a CAPTCHA pass-rate test.

The colored target is deliberately trivial: this isolates capture, crop/resize
mapping, native input and asynchronous completion receipt from model reasoning.
Only a temporary tab is changed. Existing tabs and session data are preserved.
"""
from __future__ import annotations

import argparse
import asyncio
import html
import json
from pathlib import Path
import statistics
import sys
import time
from urllib.parse import quote

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "mcp"))
from fp_harness_pkg.harness import BrowserHarnessCore
from fp_harness_pkg.vision import decode_png


CASES = [
    {"name": "selector", "width": 640, "height": 360},
    {"name": "resized", "width": 640, "height": 360, "max_dim": 240},
    {"name": "scrolled", "width": 540, "height": 300, "scroll": 160},
    {"name": "iframe", "width": 540, "height": 300, "iframe": True},
    {"name": "static", "width": 340, "height": 200, "static": True},
    {"name": "small_resized", "width": 340, "height": 200, "max_dim": 180},
]


def scene(case):
    w, h = case["width"], case["height"]
    animation = "" if case.get("static") else "animation:move .8s linear infinite alternate"
    content = f"""<style>
    body{{margin:0;background:#e5e5e5}}
    #scene{{position:relative;width:{w}px;height:{h}px;background:#e5e5e5;overflow:hidden}}
    #object{{position:absolute;left:10px;top:10px;width:24px;height:24px;background:#eccfd3;{animation}}}
    @keyframes move{{from{{transform:translate(0px,0px)}}to{{transform:translate({w-45}px,{h-40}px)}}}}
    #target{{position:absolute;left:{w//2}px;top:{h//2}px;width:44px;height:28px;border:0;padding:0;background:#c89a3e}}
    </style><div id=scene><div id=object></div>
    <button id=target aria-label="owned image target" onclick="this.disabled=true;
    setTimeout(()=>document.getElementById('ack').value='accepted',150)"></button></div>
    <input type=hidden id=ack name=owned_ack value="">"""
    top = 80 + case.get("scroll", 0)
    if case.get("iframe"):
        child = "data:text/html," + quote("<!doctype html>" + content) + "#owned-roundtrip"
        body = f'<iframe id=frame style="border:2px solid #aaa;width:{w}px;height:{h}px" src="{html.escape(child, quote=True)}"></iframe>'
    else:
        body = content
    return f'<!doctype html><title>Owned roundtrip</title><style>body{{margin:0;height:1800px}}#holder{{position:absolute;left:43px;top:{top}px}}</style><div id=holder>{body}</div>'


async def receipt(core, cdp):
    return (await core._read_input_values(cdp, ["owned_ack"])).get("owned_ack") == "accepted"


async def run(env_id, output, rounds=2):
    if rounds < 1 or rounds > 10:
        raise ValueError("rounds must be between 1 and 10")
    output.mkdir(parents=True, exist_ok=False)
    core = BrowserHarnessCore(default_owner="owned-roundtrip-check")
    target = old = None
    report = {"scope": "owned pages; deterministic color target, no model reasoning or external verification", "cases": []}
    try:
        await core.claim_env(env_id, purpose="owned image/input completion checks", ttl_sec=900)
        cdp, _ = await core._get_exclusive_session(env_id)
        old = cdp.active_target_id
        target = (await cdp.send("Target.createTarget", {"url": "about:blank"}))["targetId"]
        await cdp.attach_page(target)
        action_calls = None
        original_send = cdp.send
        async def timed_send(method, *args, **kwargs):
            start = time.monotonic()
            try:
                return await original_send(method, *args, **kwargs)
            finally:
                if action_calls is not None:
                    stats = action_calls.setdefault(method, {"count": 0, "total_ms": 0})
                    stats["count"] += 1
                    stats["total_ms"] += round((time.monotonic() - start) * 1000)
        cdp.send = timed_send
        for repeat in range(rounds):
            for case in CASES:
                row = {"name": case["name"], "repeat": repeat + 1}
                start = time.monotonic()
                stage = "setup"
                try:
                    await cdp.send("Page.navigate", {"url": "data:text/html," + quote(scene(case))}, session_id=cdp.active_session_id)
                    await cdp.micro_settle(base_wait_ms=180, max_settle_ms=2000)
                    if case.get("scroll"):
                        await core.act(env_id, [{"type": "scroll", "direction": "down", "amount": case["scroll"]}], observe_after="none")
                    row["setup_ms"] = round((time.monotonic() - start) * 1000)
                    stage = "capture"
                    mark = time.monotonic()
                    options = {"iframe_contains": "owned-roundtrip"} if case.get("iframe") else {"selector": "#scene"}
                    _, images, meta = await core.frames(env_id, **options, count=8, fps=30, backend="server",
                                                        reference_index=0, max_dim=case.get("max_dim", 0))
                    row.update({key: meta[key] for key in ("actual_fps", "capture_ms", "processing_ms", "capture_method", "output_size", "region_css")})
                    row["frames_wall_ms"] = round((time.monotonic() - mark) * 1000)
                    row["motion_pixels"] = meta["stats"]["composition"]["motion_pixels"]
                    assert len(images) == 2 and meta["captured"] == 8
                    if not case.get("static"):
                        assert row["motion_pixels"] > 0, "Motion absent"
                    else:
                        assert row["motion_pixels"] == 0, "Static edges falsely reported as motion"
                    stage = "image_mapping"
                    image = decode_png(images[0][1]).convert("RGB")
                    px = np.asarray(image).astype(np.int16)
                    mask = np.max(np.abs(px - np.array([200, 154, 62])), axis=2) <= 8
                    ys, xs = np.where(mask)
                    assert len(xs) >= 8, "Owned colored target not captured"
                    local_x, local_y = float(np.median(xs)), float(np.median(ys))
                    rx, ry, rw, rh = meta["region_css"]
                    css_x = rx + local_x * rw / image.width
                    css_y = ry + local_y * rh / image.height
                    row["target_css"] = [round(css_x, 2), round(css_y, 2)]
                    # fp_act image_px is full-frame. A crop's local pixel must
                    # first be mapped through its offset and output dimensions.
                    transform = meta["output_to_image_px"]
                    action_x = transform["offset"][0] + local_x * transform["scale"][0]
                    action_y = transform["offset"][1] + local_y * transform["scale"][1]
                    assert abs(action_x * cdp.shot_css_w / cdp.sent_img_w - css_x) < .15
                    assert abs(action_y * cdp.shot_css_h / cdp.sent_img_h - css_y) < .15
                    stage = "negative_control"
                    assert not await receipt(core, cdp), "Premature acceptance"
                    if repeat == 0 and case["name"] == "selector":
                        await core.act(env_id, [{"type": "click", "x": 12, "y": 12, "coord_space": "viewport_css"}], observe_after="none")
                        assert not await receipt(core, cdp), "Blank click falsely accepted"
                        report["blank_click_rejected"] = True
                    stage = "action"
                    mark = time.monotonic()
                    action_calls = {}
                    try:
                        await core.act(env_id, [{"type": "click", "x": action_x, "y": action_y, "coord_space": "image_px"}], observe_after="none")
                    finally:
                        row["action_cdp"] = action_calls
                        action_calls = None
                    row["action_ms"] = round((time.monotonic() - mark) * 1000)
                    stage = "completion_receipt"
                    mark = time.monotonic()
                    accepted = False
                    for _ in range(4):
                        accepted = await receipt(core, cdp)
                        if accepted:
                            break
                        await asyncio.sleep(.15)
                    row["receipt_ms"] = round((time.monotonic() - mark) * 1000)
                    assert accepted, "No asynchronous completion receipt"
                    row["passed"] = True
                    if repeat == 0:
                        for index, (_, png) in enumerate(images):
                            (output / f'{case["name"]}-{index}.png').write_bytes(png)
                except Exception as exc:
                    row.update(passed=False, failed_stage=stage, error_type=type(exc).__name__)
                    if getattr(exc, "error_code", None):
                        row["error_code"] = exc.error_code
                    # Never print exception text that might contain a private URL.
                row["total_ms"] = round((time.monotonic() - start) * 1000)
                report["cases"].append(row)
                (output / "roundtrip.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
                print(json.dumps(row), flush=True)
        report["passed"] = sum(row["passed"] for row in report["cases"])
        report["attempts"] = len(report["cases"])
        report["success_rate"] = round(report["passed"] / report["attempts"], 4)
        for field in ("frames_wall_ms", "capture_ms", "processing_ms", "action_ms", "receipt_ms"):
            values = [row[field] for row in report["cases"] if field in row]
            if values:
                report[field + "_median"] = statistics.median(values)
        return report
    finally:
        if target:
            try:
                if old:
                    await cdp.attach_page(old)
                await cdp.send("Target.closeTarget", {"targetId": target})
                report["temporary_tab_closed"] = True
                report["original_target_preserved"] = old in cdp.known_pages
            except Exception as exc:
                report["cleanup_error_type"] = type(exc).__name__
        await core.shutdown()
        (output / "roundtrip.json").write_text(json.dumps(report, indent=2), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-id", required=True)
    parser.add_argument("--rounds", type=int, default=2)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = asyncio.run(run(args.env_id, args.output, args.rounds))
    print(json.dumps({key: value for key, value in result.items() if key != "cases"}, indent=2))
