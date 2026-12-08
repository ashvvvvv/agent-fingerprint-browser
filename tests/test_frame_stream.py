import asyncio
import base64
import sys
import time
from pathlib import Path

from PIL import Image
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
from fp_harness_pkg import constants as const
from fp_harness_pkg.frame_stream import capture_burst
from fp_harness_pkg.vision import encode_png


class Source:
    def __init__(self, mode="stream"):
        self.mode = mode
        self.queue = asyncio.Queue()
        self.methods = []
        self.index = 0

    def subscribe_events(self, *_):
        return self.queue

    def unsubscribe_events(self, *_):
        self.methods.append("unsubscribe")

    def emit(self):
        frame = Image.new("RGB", (30, 20), (229, 229, 229))
        frame.putpixel((11, 9), (236, 207, 211))
        self.queue.put_nowait((time.monotonic() + self.index / 60, time.time(), {
            "data": base64.b64encode(encode_png(frame)).decode(),
            "sessionId": self.index, "metadata": {"pageScaleFactor": 1},
        }))
        self.index += 1

    async def send(self, method, params=None, **kwargs):
        self.methods.append(method)
        if method == "Page.startScreencast":
            if self.mode == "forbidden":
                raise const.HarnessError("Denied", "FORBIDDEN", 403)
            if self.mode == "unsupported":
                raise const.HarnessError("Unknown method", "CDP_ERROR", details={"cdp_code": -32601})
            if self.mode == "stream":
                self.emit()
        if method == "Page.screencastFrameAck" and self.index < 4:
            self.emit()
        if method == "Page.captureScreenshot":
            return {"data": base64.b64encode(encode_png(Image.new("RGB", (10, 10)))).decode()}
        return {}


def test_stream_crop_preserves_low_contrast_pixels_and_stops():
    async def run():
        source = Source()
        frames, timestamps, method = await capture_burst(source, "sid", {}, 4, 1000 / 60,
                                                        (10, 10), (30, 20), (8, 5, 10, 10), prefer_stream=True)
        assert method == "png_stream" and len(frames) == len(timestamps) == 4
        assert all(image.getpixel((3, 4)) == (236, 207, 211) for _, image in frames)
        assert source.methods.count("Page.screencastFrameAck") == 4
        assert "Page.stopScreencast" in source.methods and "unsubscribe" in source.methods
        assert "Page.captureScreenshot" not in source.methods
    asyncio.run(run())


@pytest.mark.parametrize("mode", ["quiet", "unsupported"])
def test_quiet_or_unsupported_stream_uses_real_snapshots(mode):
    async def run():
        source = Source(mode)
        frames, _, method = await capture_burst(source, "sid", {}, 2, 17, (10, 10), (30, 20), None, prefer_stream=True)
        assert len(frames) == 2 and "screenshot" in method
        assert source.methods.count("Page.captureScreenshot") == 2
        assert "unsubscribe" in source.methods
    asyncio.run(run())


def test_forbidden_stream_does_not_fallback():
    async def run():
        source = Source("forbidden")
        with pytest.raises(const.HarnessError, match="Denied"):
            await capture_burst(source, "sid", {}, 2, 17, (10, 10), (30, 20), None, prefer_stream=True)
        assert "Page.captureScreenshot" not in source.methods
    asyncio.run(run())


def test_cancelled_stream_stops_and_unsubscribes():
    async def run():
        source = Source("quiet")
        task = asyncio.create_task(capture_burst(source, "sid", {}, 2, 17, (10, 10), (30, 20), None, prefer_stream=True))
        while "Page.startScreencast" not in source.methods:
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert "Page.stopScreencast" in source.methods and "unsubscribe" in source.methods
        assert "Page.captureScreenshot" not in source.methods
    asyncio.run(run())
