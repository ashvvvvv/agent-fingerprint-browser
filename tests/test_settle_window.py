"""Bounded navigation-window settle: ignore hanging XHR, wait only real navigations."""
import asyncio
import time
from unittest.mock import AsyncMock

import pytest

from fp_harness_pkg import cdp_session, constants, harness
from test_checked_batches import fixture_page


def nav(page, method, **params):
    page._handle_event({"sessionId": page.active_session_id, "method": method, "params": params})


def frame(page, fid="MAIN", loader="L1", url="https://example.test/"):
    nav(page, "Page.frameNavigated", frame={"id": fid, "loaderId": loader, "url": url})


def settle(page, **kwargs):
    return asyncio.run(cdp_session.NativeCDPSession.micro_settle(page, **kwargs))


def test_window_mode_ignores_hanging_requests():
    page = fixture_page("Busy")
    mark = page.settle_mark()
    page.inflight_requests.add("hang")
    page.last_net_activity_mono = time.monotonic()
    t0 = time.monotonic()
    followed = settle(page, base_wait_ms=160, max_settle_ms=2500, nav_window_ms=160, nav_mark=mark)
    elapsed = time.monotonic() - t0
    assert followed is False and 0.14 <= elapsed < 0.40


def test_window_mode_waits_for_committed_navigation_load():
    async def run():
        page = fixture_page("Nav")
        mark = page.settle_mark()
        nav(page, "Page.frameScheduledNavigation", frameId="MAIN", url="https://example.test/slow")
        nav(page, "Page.frameNavigated", frame={"id": "MAIN", "loaderId": "L2", "url": "https://example.test/slow"})
        assert page.nav_load_pending

        async def finish():
            await asyncio.sleep(0.30)
            nav(page, "Page.loadEventFired")

        task = asyncio.create_task(finish())
        t0 = time.monotonic()
        await cdp_session.NativeCDPSession.micro_settle(page, base_wait_ms=160, max_settle_ms=2500, nav_window_ms=160, nav_mark=mark)
        elapsed = time.monotonic() - t0
        await task
        assert 0.28 <= elapsed < 1.2 and not page.nav_load_pending

    asyncio.run(run())


def test_scheduled_without_commit_has_bounded_grace():
    page = fixture_page("Download")
    mark = page.settle_mark()
    nav(page, "Page.frameScheduledNavigation", frameId="MAIN", url="https://example.test/file.bin")
    t0 = time.monotonic()
    settle(page, base_wait_ms=160, max_settle_ms=2000, nav_window_ms=160, nav_mark=mark)
    elapsed = time.monotonic() - t0
    assert 0.50 <= elapsed < 1.0


def test_dialog_during_window_returns_immediately():
    page = fixture_page("Dialog")
    mark = page.settle_mark()

    async def open_dialog():
        await asyncio.sleep(0.05)
        page.open_dialogs.append({"type": "confirm"})

    async def run():
        task = asyncio.create_task(open_dialog())
        t0 = time.monotonic()
        await cdp_session.NativeCDPSession.micro_settle(page, base_wait_ms=160, max_settle_ms=2500, nav_window_ms=160, nav_mark=mark)
        elapsed = time.monotonic() - t0
        await task
        assert elapsed < 0.15

    asyncio.run(run())


def test_spa_and_subframe_navigation_do_not_extend_window():
    page = fixture_page("SPA")
    frame(page, "MAIN", "L1")
    nav(page, "Page.loadEventFired")
    assert not page.nav_load_pending
    mark = page.settle_mark()
    nav(page, "Page.navigatedWithinDocument", frameId="MAIN", url="https://example.test/#tab")
    nav(page, "Page.frameScheduledNavigation", frameId="SUB", url="https://ads.test/")
    t0 = time.monotonic()
    settle(page, base_wait_ms=160, max_settle_ms=2500, nav_window_ms=160, nav_mark=mark)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.35 and not page.nav_load_pending


def test_quiet_mode_waits_for_slow_load_after_commit():
    async def run():
        page = fixture_page("Slow")
        mark = page.settle_mark()
        nav(page, "Page.frameScheduledNavigation", frameId="MAIN", url="https://example.test/slow")
        nav(page, "Page.frameNavigated", frame={"id": "MAIN", "loaderId": "L2", "url": "https://example.test/slow"})

        async def finish():
            await asyncio.sleep(0.50)
            nav(page, "Page.loadEventFired")

        task = asyncio.create_task(finish())
        t0 = time.monotonic()
        await cdp_session.NativeCDPSession.micro_settle(page, base_wait_ms=80, max_settle_ms=2000, nav_mark=mark)
        elapsed = time.monotonic() - t0
        await task
        assert 0.48 <= elapsed < 1.5

    asyncio.run(run())


def test_click_fill_scroll_use_window_and_enter_uses_quiet_settle(monkeypatch):
    page = fixture_page("Ready")
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    core._resolve_action_target = AsyncMock(return_value=(20, 40, None))
    monkeypatch.setattr(harness.inp, "dispatch_mouse_click_sequence", AsyncMock())
    monkeypatch.setattr(harness.inp, "dispatch_key_chord", AsyncMock())
    asyncio.run(core.act("env-01", [{"type": "click", "x": 20, "y": 40, "coord_space": "viewport_css"}], observe_after="none"))
    assert page.micro_settle.await_args.kwargs == {
        "base_wait_ms": 160, "max_settle_ms": 2500, "nav_window_ms": 160, "nav_mark": (0, 0, "tab"),
    }
    page.micro_settle.reset_mock()
    asyncio.run(core.act("env-01", [{"type": "press", "key": "Enter"}], observe_after="none"))
    assert page.micro_settle.await_args.kwargs == {
        "base_wait_ms": 150, "max_settle_ms": 2500, "network_wait": True, "nav_window_ms": 0, "nav_mark": (0, 0, "tab"),
    }
