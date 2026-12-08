"""Lossless local screencast sampling with a screenshot fallback for quiet pages."""
from __future__ import annotations

import asyncio
import base64
import time

from PIL import Image

from . import constants as const
from . import vision


def _viewport_frame(data, full_size, region, size):
    """Use one resampling path for streamed frames and fallback snapshots."""
    frame = vision.decode_png(base64.b64decode(data))
    if frame.size != full_size:
        frame = frame.resize(full_size, Image.Resampling.LANCZOS)
    if region is not None:
        x, y, w, h = region
        frame = frame.crop((x, y, x + w, y + h))
    if frame.size != size:
        frame = frame.resize(size, Image.Resampling.LANCZOS)
    return frame


async def capture_burst(cdp, sid, params, count, gap_ms, size, full_size, region, *, prefer_stream=False):
    captured, times = [], []
    method = "screenshot"
    viewport_snapshots = False
    if prefer_stream:
        queue = cdp.subscribe_events("Page.screencastFrame", sid)
        started = False
        try:
            try:
                await cdp.send("Page.startScreencast", {
                    "format": "png", "everyNthFrame": 1,
                }, session_id=sid, timeout=5)
                started = True
            except const.HarnessError as exc:
                if exc.error_code != "CDP_ERROR" or exc.details.get("cdp_code") != -32601:
                    raise
            if started:
                method = "png_stream"
                next_due = None
                while len(captured) < count:
                    try:
                        item = await asyncio.wait_for(queue.get(), timeout=max(.25, gap_ms / 1000 + .1))
                    except asyncio.TimeoutError:
                        # Screencast emits on repaint. A quiet page should not
                        # hang or invent timed duplicates: take real snapshots.
                        method = "png_stream+screenshot" if captured else "screenshot_fallback"
                        break
                    if isinstance(item, BaseException):
                        raise item
                    mono, wall, packet = item
                    await cdp.send("Page.screencastFrameAck", {"sessionId": packet["sessionId"]}, session_id=sid, timeout=3)
                    metadata = packet.get("metadata") or {}
                    if metadata.get("offsetTop", 0) or abs(float(metadata.get("pageScaleFactor", 1)) - 1) > .001:
                        # Existing samples may use incompatible viewport geometry.
                        captured.clear()
                        times.clear()
                        method = "screenshot_fallback"
                        break
                    if next_due is not None and mono + .0005 < next_due:
                        continue
                    frame = _viewport_frame(packet["data"], full_size, region, size)
                    captured.append((wall, frame))
                    times.append(mono)
                    next_due = (mono if next_due is None else max(next_due, mono - gap_ms / 1000)) + gap_ms / 1000
                viewport_snapshots = bool(captured)
        finally:
            cdp.unsubscribe_events("Page.screencastFrame", sid)
            if started:
                try:
                    await cdp.send("Page.stopScreencast", session_id=sid, timeout=3)
                except (Exception, asyncio.CancelledError):
                    pass

    # Clipping in Chrome then resizing is not equivalent to resizing the full
    # viewport then cropping. Mixing them makes static edges look like motion.
    snapshot_params = {k: v for k, v in params.items() if k != "clip"} if viewport_snapshots else params
    last_start = time.monotonic() - gap_ms / 1000
    while len(captured) < count:
        await asyncio.sleep(max(0, gap_ms / 1000 - (time.monotonic() - last_start)))
        last_start = time.monotonic()
        shot = await cdp.send("Page.captureScreenshot", snapshot_params, session_id=sid, timeout=15)
        times.append(time.monotonic())
        wall = time.time()
        if viewport_snapshots:
            frame = _viewport_frame(shot["data"], full_size, region, size)
        else:
            frame = vision.decode_png(base64.b64decode(shot["data"]))
            if frame.size != size:
                frame = frame.resize(size, Image.Resampling.LANCZOS)
        captured.append((wall, frame))
    return captured, times, method
