"""Pipelined CDP input batches and narrower settle waits on busy pages."""
import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from fp_harness_pkg import cdp_session, constants, harness
from fp_harness_pkg import input_dispatch as inp
from test_checked_batches import fixture_page


def live_session(batch_sizes, responder=None):
    """Resolve pending replies only after every frame of a batch has been written."""
    gw = constants.GatewayEndpointConfig("https://x", "wss://x", "https://x", "wss://x", "")
    session = cdp_session.NativeCDPSession("env-01", "wss://x/test", "exclusive", gw)
    session.active_session_id = "session"
    session.active_target_id = "tab"
    session.active_loader_id = "loader"
    session.active_url = "https://example.test/"
    session.known_pages = {"tab": {"type": "page"}}
    session._reader_task = asyncio.get_running_loop().create_future()
    sent = []
    thresholds = []
    total = 0
    for n in batch_sizes:
        total += n
        thresholds.append(total)

    async def send(data):
        sent.append(json.loads(data))
        if thresholds and len(sent) == thresholds[0]:
            thresholds.pop(0)
            for pkt in sent:
                fut = session._pending.get(pkt["id"])
                if fut is not None and not fut.done():
                    reply = responder(pkt) if responder else {"result": {"ok": True}}
                    fut.set_result({"id": pkt["id"], **reply})

    session._ws = SimpleNamespace(closed=False, send=send)
    return session, sent


def test_send_batch_pipelines_frames_and_returns_ordered_results():
    async def run():
        session, sent = live_session([3], responder=lambda pkt: {"result": {"method": pkt["method"]}})
        results = await session.send_batch([
            ("Page.getLayoutMetrics", {}, "session"),
            ("Accessibility.getFullAXTree", {}, "session"),
            ("Browser.getVersion", None, None),
        ])
        assert [p["method"] for p in sent] == [
            "Page.getLayoutMetrics", "Accessibility.getFullAXTree", "Browser.getVersion",
        ]
        assert [r["method"] for r in results] == [p["method"] for p in sent]
        assert not session._pending and session.recently_responsive

    asyncio.run(run())


def test_send_batch_surfaces_cdp_error_and_clears_pending():
    async def run():
        session, _ = live_session([2], responder=lambda pkt: (
            {"error": {"code": -32000, "message": "nope"}} if pkt["method"] == "Page.reload" else {"result": {}}
        ))
        with pytest.raises(constants.HarnessError) as err:
            await session.send_batch([("Page.getLayoutMetrics", {}, "session"), ("Page.reload", {}, "session")])
        assert err.value.error_code == "CDP_ERROR" and not session._pending

    asyncio.run(run())


def test_key_chord_pipelines_keydown_and_keyup_in_one_batch():
    async def run():
        session, sent = live_session([2])
        await inp.dispatch_key_chord(session, "ArrowLeft")
        assert [p["method"] for p in sent] == ["Input.dispatchKeyEvent"] * 2
        assert [p["params"]["type"] for p in sent] == ["rawKeyDown", "keyUp"]
        assert all(p["sessionId"] == "session" for p in sent)

    asyncio.run(run())


def test_text_input_keys_pipelines_clear_and_all_key_events():
    async def run():
        session, sent = live_session([10])
        await inp.dispatch_text_input(session, "A", text_mode="keys", clear_first=True)
        assert [p["params"]["type"] for p in sent] == [
            "rawKeyDown", "rawKeyDown", "keyUp", "keyUp",  # Control+a
            "rawKeyDown", "keyUp",                          # Backspace
            "rawKeyDown", "keyDown", "keyUp", "keyUp",      # Shift+A
        ]
        assert sent[1]["params"]["key"] == "a" and sent[1]["params"]["modifiers"] == 2
        assert sent[7]["params"]["text"] == "A"

    asyncio.run(run())


def test_coordinate_click_pipelines_moves_and_button_events():
    async def run():
        session, sent = live_session([3, 2])
        await inp.dispatch_mouse_click_sequence(session, 100, 50)
        assert [p["params"]["type"] for p in sent] == [
            "mouseMoved", "mouseMoved", "mouseMoved", "mousePressed", "mouseReleased",
        ]

    asyncio.run(run())


def test_subframe_requests_do_not_extend_network_quiet():
    page = fixture_page("Ready")
    page._handle_event({
        "sessionId": "session", "method": "Page.frameNavigated",
        "params": {"frame": {"id": "MAIN", "loaderId": "L1", "url": "https://example.test/"}},
    })
    page._handle_event({
        "sessionId": "session", "method": "Network.requestWillBeSent",
        "params": {"requestId": "ad-1", "type": "XHR", "frameId": "AD-FRAME"},
    })
    assert not page.inflight_requests
    page._handle_event({
        "sessionId": "session", "method": "Network.requestWillBeSent",
        "params": {"requestId": "main-1", "type": "Fetch", "frameId": "MAIN"},
    })
    assert page.inflight_requests == {"main-1"}


def test_micro_settle_can_skip_network_quiet_hold():
    async def run():
        page = fixture_page("Busy")
        page.inflight_requests.add("ad-request")
        page.last_net_activity_mono = time.monotonic()
        settle = cdp_session.NativeCDPSession.micro_settle
        t0 = time.monotonic()
        await settle(page, base_wait_ms=80, max_settle_ms=220)
        waited = time.monotonic() - t0
        t1 = time.monotonic()
        await settle(page, base_wait_ms=80, max_settle_ms=220, network_wait=False)
        skipped = time.monotonic() - t1
        assert waited >= 0.20 and skipped < 0.16

    asyncio.run(run())


def test_press_and_scroll_use_short_non_network_settle(monkeypatch):
    page = fixture_page("Ready")
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    monkeypatch.setattr(harness.inp, "dispatch_key_chord", AsyncMock())
    asyncio.run(core.act("env-01", [{"type": "press", "key": "ArrowLeft"}], observe_after="none"))
    assert page.micro_settle.await_args.kwargs == {
        "base_wait_ms": 80, "max_settle_ms": 450, "network_wait": False,
        "nav_window_ms": 100, "nav_mark": (0, 0, "tab"),
    }
    page.micro_settle.reset_mock()
    asyncio.run(core.act("env-01", [{"type": "press", "key": "Enter"}], observe_after="none"))
    assert page.micro_settle.await_args.kwargs == {
        "base_wait_ms": 150, "max_settle_ms": 2500, "network_wait": True,
        "nav_window_ms": 0, "nav_mark": (0, 0, "tab"),
    }
    page.micro_settle.reset_mock()
    monkeypatch.setattr(harness.inp, "dispatch_scroll", AsyncMock(return_value=(0, 600)))
    asyncio.run(core.act("env-01", [{"type": "scroll", "delta_y": 600}], observe_after="none"))
    assert page.micro_settle.await_args.kwargs == {
        "base_wait_ms": 100, "max_settle_ms": 600, "network_wait": False,
        "nav_window_ms": 100, "nav_mark": (0, 0, "tab"),
    }


def test_passive_key_batches_skip_intermediate_tab_refresh(monkeypatch):
    page = fixture_page("Ready")
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    monkeypatch.setattr(harness.inp, "dispatch_key_chord", AsyncMock())
    arrows = [{"type": "press", "key": k} for k in ("ArrowLeft", "ArrowDown", "ArrowRight", "ArrowUp")]
    asyncio.run(core.act("env-01", arrows, observe_after="none"))
    page.refresh_tab_list.assert_not_awaited()
    asyncio.run(core.act("env-01", [{"type": "press", "key": "Enter"}, {"type": "press", "key": "ArrowLeft"}], observe_after="none"))
    page.refresh_tab_list.assert_awaited_once()
