"""Measure real client/server capture on a temporary, self-authored animation tab.

Uses FP_BROWSER_CDP_URL (or the standard MCP configuration environment). Never
modifies existing tabs, exports source frames, or prints gateway credentials.
"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys
import time
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "mcp"))
from fp_harness_pkg.harness import BrowserHarnessCore

SCENE = """<!doctype html><title>Owned frame benchmark</title><style>
body{margin:0;background:#fff}#scene{position:absolute;left:40px;top:80px;
width:640px;height:360px;background:#e5e5e5;overflow:hidden}
#object{position:absolute;width:30px;height:36px;background:#eccfd3;
animation:move .8s linear infinite alternate}
@keyframes move{from{transform:translate(10px,30px)}to{transform:translate(580px,300px)}}
#control{position:absolute;top:470px;left:40px}</style>
<div id=scene><div id=object></div></div><button id=control onclick="this.textContent='Clicked'">Test button</button>"""


async def run(env_id, output, *, backends=("server",)):
    core = BrowserHarnessCore(default_owner="owned-frame-benchmark")
    target_id = None
    old_target = None
    report = {"scene": "self-authored CSS animation", "env_id": env_id, "cases": []}
    try:
        await core.claim_env(env_id, purpose="temporary owned animation benchmark", ttl_sec=300)
        cdp, _ = await core._get_exclusive_session(env_id)
        old_target = cdp.active_target_id
        target_id = (await cdp.send("Target.createTarget", {"url": "data:text/html," + quote(SCENE)}))["targetId"]
        await cdp.attach_page(target_id)
        await cdp.micro_settle(base_wait_ms=150, max_settle_ms=1500)
        for backend in backends:
            cases = ((16, 30),) if backend == "client" else ((16, 30), (30, 30), (60, 60))
            for count, fps in cases:
                started = time.monotonic()
                _, images, meta = await core.frames(env_id, selector="#scene", count=count, fps=fps,
                                                    backend=backend, reference_index=0, max_dim=0)
                case = {"backend": backend, "count": count, "target_fps": fps,
                        "wall_ms": round((time.monotonic() - started) * 1000)}
                case.update({key: meta[key] for key in ("actual_fps", "span_ms", "max_gap_ms", "capture_ms",
                             "processing_ms", "output_size", "region_css", "backend", "capture_method")})
                case["motion_pixels"] = meta["stats"]["composition"]["motion_pixels"]
                assert len(images) == 2 and meta["captured"] == count
                # Regions are rounded in downscaled image_px before conversion
                # back to CSS; allow one CSS pixel at a non-integer image scale.
                assert all(abs(a - b) <= 1 for a, b in zip(meta["region_css"], [40., 80., 640., 360.])), meta["region_css"]
                assert case["motion_pixels"] > 0
                report["cases"].append(case)
                if output:
                    output.mkdir(parents=True, exist_ok=True)
                    for index, (_, png) in enumerate(images):
                        (output / f"{backend}-{count}-{fps}-{index}.png").write_bytes(png)
                print(json.dumps(case), flush=True)
        # Check that post-server image_px mapping still dispatches to the correct CSS location.
        text, _, _ = await core.act(env_id, [{"type": "click", "x": 80 * cdp.sent_img_w / cdp.shot_css_w,
                                            "y": 480 * cdp.sent_img_h / cdp.shot_css_h,
                                            "coord_space": "image_px"}], observe_after="compact")
        assert '"Clicked"' in text, text[:800]
        report["post_capture_click"] = "passed"
        await cdp.attach_page(old_target)
        if output:
            (output / "benchmark.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        return report
    finally:
        if target_id:
            try:
                if old_target:
                    await core._sessions[env_id].attach_page(old_target)
                await core._sessions[env_id].send("Target.closeTarget", {"targetId": target_id})
            except Exception:
                pass
        await core.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-id", required=True, help="An authorized, free test workspace")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--compare-client", action="store_true")
    args = parser.parse_args()
    report = asyncio.run(run(args.env_id, args.output,
                            backends=("client", "server") if args.compare_client else ("server",)))
    print(json.dumps({"status": "passed", **report}, indent=2))
