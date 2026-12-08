"""Exercise production frames and input dispatch on self-created local pages."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys

from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "mcp"))
from fp_harness_pkg.harness import BrowserHarnessCore
from fp_harness_pkg.input_dispatch import dispatch_mouse_drag
from fp_harness_pkg.vision import decode_png


async def main():
    reports = []
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            for width, height, dpr in [(973, 621, 1), (640, 480, 2)]:
                context = await browser.new_context(
                    viewport={"width": width, "height": height}, device_scale_factor=dpr,
                )
                try:
                    page = await context.new_page()
                    await page.set_content('''
                        <style>
                        body { margin:0; height:1800px; background:#e5e5e5; }
                        #motion { position:absolute; left:40px; top:260px;
                                  width:320px; height:180px; background:#e5e5e5; }
                        #object { width:20px; height:24px; background:#eccfd3;
                                  animation:move .6s linear infinite alternate; }
                        @keyframes move { from {transform:translate(10px,30px)}
                                          to {transform:translate(260px,90px)} }
                        </style><div id=motion><div id=object></div></div>
                    ''')
                    await page.evaluate("window.scrollTo(0, 120)")
                    session = await context.new_cdp_session(page)

                    class Adapter:
                        active_session_id = "local"
                        active_target_id = "local-page"
                        last_mouse_xy = (0, 0)

                        async def send(self, method, params=None, **kwargs):
                            return await session.send(method, params or {})

                    adapter = Adapter()
                    core = object.__new__(BrowserHarnessCore)
                    core._op_lock_for = lambda _: asyncio.Lock()

                    async def get_session(_):
                        return adapter, None

                    core._get_exclusive_session = get_session
                    _, images, metadata = await core.frames(
                        "env-01", selector="#motion", count=4, interval_ms=20,
                        reference_index=1, max_dim=0,
                    )
                    sizes = [decode_png(png).size for _, png in images]
                    assert sizes == [tuple(metadata["region_px"][2:])] * 2, sizes
                    assert sizes[0][0] >= 320 and sizes[0][1] >= 180
                    assert metadata["region_css"] == [40., 140., 320., 180.], metadata
                    assert metadata["captured"] == 4
                    assert metadata["reference_index"] == 1
                    assert metadata["stats"]["composition"]["motion_pixels"] > 0
                    assert metadata["stats"]["verdict"] == "dynamic"
                    assert metadata["stats"]["composition"]["time_order_encoded"] is False
                    reports.append({
                        "viewport": [width, height], "dpr": dpr,
                        "output_size": metadata["output_size"],
                        "effective_dpr": adapter.dpr,
                        "image_scale": adapter.sent_img_w / adapter.shot_css_w,
                        "region_css": metadata["region_css"],
                        "captured": metadata["captured"], "span_ms": metadata["span_ms"],
                        "motion_pixels": metadata["stats"]["composition"]["motion_pixels"],
                    })

                    # Verify the existing drag path against the local interactive scene.
                    await page.goto(Path(__file__).with_name("index.html").as_uri())
                    box = await page.locator("#handle").bounding_box()
                    adapter.css_w, adapter.css_h, adapter.dpr = width, height, dpr
                    start = (box["x"] + 20, box["y"] + 18)
                    await dispatch_mouse_drag(
                        adapter, start, (start[0] + 180, start[1]),
                        duration_ms=240, humanize=False,
                        waypoints=[(start[0] + 60, start[1] + 20),
                                   (start[0] + 120, start[1] - 20)],
                    )
                    state = await page.evaluate("testState")
                    assert abs(state["handle"] - 180) <= 1, state
                    assert abs(state["piece"] - 150) <= 1, state
                    assert state["releases"] == 1, state
                    reports[-1]["drag"] = "passed"
                finally:
                    await context.close()
        finally:
            await browser.close()
    print(json.dumps({"status": "passed", "cases": reports}, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
