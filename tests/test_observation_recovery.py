"""Reads can be repeated, input must not be replayed when a receipt is lost."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from fp_harness_pkg import constants, harness
from test_checked_batches import fixture_page


def connected(page):
    core = harness.BrowserHarnessCore()
    core._gw = page.gw
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    return core


@pytest.mark.parametrize("mode", ["receipt", "compact", "raw", "som"])
@pytest.mark.parametrize("change", ["new_loader", "tab_disappeared"])
def test_discard_cross_document_reads_before_rendering(monkeypatch, mode, change):
    page = fixture_page("Stale text")
    page.ref_table[1] = object()
    page._prev_signatures.add(("button", "old", ""))
    page._prev_url_for_delta = page.active_url
    page.pointer_viewport_hint = (("session", "tab", "loader", page.active_url), (1, 2))
    if change == "new_loader":
        def refresh():
            page.active_loader_id = "next"
            return [], 1
        page.refresh_tab_list.side_effect = refresh
    else:
        del page.refresh_tab_list
        page.send.return_value["targetInfos"] = []
    def unexpected(*args, **kwargs):
        pytest.fail("A stale snapshot should be discarded before parsing")
    monkeypatch.setattr(harness.obs, "_parse_ax_map", unexpected)
    with pytest.raises(constants.HarnessError) as error:
        asyncio.run(connected(page)._capture_once_on_session(
            page, lease=None, env_meta=None, mode=mode, full_ax=True, max_elements=10,
        ))
    assert error.value.error_code == "OBSERVATION_PAGE_CHANGED"
    assert error.value.details == {"next_action": "observe_fresh_page"}
    assert not page.ref_table and not page._prev_signatures and not page._prev_url_for_delta
    assert page.pointer_viewport_hint is None


@pytest.mark.parametrize("url, title", [
    ("chrome-error://chromewebdata/", ""), ("https://example.test/", "502 Bad Gateway"),
])
def test_observation_retry_does_not_reload(monkeypatch, url, title):
    page = fixture_page("Ready")
    core = connected(page)
    core._capture_once_on_session = AsyncMock(side_effect=[
        ("unavailable", None, {"url": url, "title": title, "total_dom_nodes": 5}),
        ("ready", None, {"url": page.active_url, "title": "Ready", "total_dom_nodes": 5}),
    ])
    monkeypatch.setattr(constants, "BACKOFF_DELAYS", [0])
    text, _, meta = asyncio.run(core.observe("env-01", max_retries=1))
    assert text.startswith("ready") and meta["retries_used"] == 1
    assert core._capture_once_on_session.await_count == 2
    page.send.assert_not_awaited()
    page.micro_settle.assert_not_awaited()


@pytest.mark.parametrize("interruption, expected", [
    (ConnectionError("read was lost"), "TRANSIENT_EXHAUSTED"),
    ("OBSERVATION_PAGE_CHANGED", "OBSERVATION_PAGE_CHANGED"),
    ("ENV_HANDOFF_PENDING", "ENV_HANDOFF_PENDING"),
    ("FORBIDDEN", "FORBIDDEN"),
])
def test_final_observation_error_preserves_progress_not_input(monkeypatch, interruption, expected):
    page = fixture_page("Saved")
    core = connected(page)
    core._resolve_action_target = AsyncMock(return_value=(10, 10, None))
    click = AsyncMock()
    write = AsyncMock()
    monkeypatch.setattr(harness.inp, "dispatch_mouse_click_sequence", click)
    monkeypatch.setattr(harness.inp, "prepare_text_target", AsyncMock(return_value=(None, None, 21, None)))
    monkeypatch.setattr(harness.inp, "dispatch_text_input", write)
    monkeypatch.setattr(constants, "BACKOFF_DELAYS", [0])
    if isinstance(interruption, str):
        interruption = constants.HarnessError("read failed", interruption, 409)
    core._capture_once_on_session = AsyncMock(side_effect=interruption)
    with pytest.raises(constants.HarnessError) as error:
        asyncio.run(core.act("env-01", [
            {"type": "fill", "ref": "@e1", "text": "fixture-private-input"},
            {"type": "click", "x": 10, "y": 10, "coord_space": "viewport_css",
             "expect": {"accessible_text_equals": "Saved"}},
        ], max_retries=1))
    write.assert_awaited_once()
    click.assert_awaited_once()
    assert core._capture_once_on_session.await_count == (2 if expected == "TRANSIENT_EXHAUSTED" else 1)
    if expected in ("ENV_HANDOFF_PENDING", "FORBIDDEN"):
        assert error.value is interruption
        return
    assert error.value.error_code == "POST_ACTION_OBSERVATION_FAILED"
    assert error.value.details == {
        "executed_steps": 2, "total_steps": 2, "verified_steps": [1],
        "observation_error": expected, "next_action": "observe_before_retry",
    }
    public = str(error.value) + json.dumps(error.value.details)
    assert "fixture-private-input" not in public and page.active_url not in public


def test_error_after_failure_retains_stop_reason_and_never_advances(monkeypatch):
    page = fixture_page("Failed")
    core = connected(page)
    core._capture_once_on_session = AsyncMock(side_effect=TimeoutError())
    press = AsyncMock()
    monkeypatch.setattr(harness.inp, "dispatch_key_chord", press)
    with pytest.raises(constants.HarnessError) as error:
        asyncio.run(core.act("env-01", [
            {"type": "press", "key": "Enter", "expect": {
                "accessible_text_equals": "Done", "fail_if_accessible_text_equals": "Failed"}},
            {"type": "press", "key": "Tab"},
        ], max_retries=0))
    press.assert_awaited_once_with(page, "Enter")
    assert error.value.error_code == "POST_ACTION_OBSERVATION_FAILED"
    assert error.value.details == {
        "executed_steps": 1, "total_steps": 2, "verified_steps": [],
        "observation_error": "TRANSIENT_EXHAUSTED", "next_action": "observe_before_retry",
        "stopped_at_step": 0, "reason": "checkpoint_failed",
    }


def _live_page(text="Ready"):
    page = fixture_page(text)
    page._ws = SimpleNamespace(closed=False, close=AsyncMock())
    return page


def _torn_read():
    return harness._DocumentChanged(
        "The active document changed during observation. Observe again for fresh references.",
        "OBSERVATION_PAGE_CHANGED", 409, {"next_action": "observe_fresh_page"},
    )


def test_torn_document_read_is_reread_in_place_on_the_same_tab():
    page = _live_page()
    core = connected(page)
    core._capture_once_on_session = AsyncMock(side_effect=[
        _torn_read(),
        ("fresh compact", None, {"url": page.active_url, "title": "Ready", "total_dom_nodes": 5}),
    ])
    text, _, meta = asyncio.run(core.observe("env-01", max_retries=2))
    assert text.startswith("fresh compact") and meta["retries_used"] == 1
    assert "[RETRY_RECOVERY: recovered_or_completed_after=1_retries]" in text
    assert core._capture_once_on_session.await_count == 2
    assert core._get_exclusive_session.await_count == 1


@pytest.mark.parametrize("change", ["other_tab", "closed", "budget"])
def test_torn_read_is_not_retried_after_tab_change_or_out_of_budget(change):
    async def check():
        page = _live_page()
        core = connected(page)

        async def torn(*args, **kwargs):
            if change == "other_tab":
                page.active_target_id = "replacement"
            elif change == "closed":
                page._ws.closed = True
            raise _torn_read()

        core._capture_once_on_session = AsyncMock(side_effect=torn)
        with pytest.raises(constants.HarnessError) as error:
            await core.observe("env-01", max_retries=0 if change == "budget" else 2)
        assert error.value.error_code == "OBSERVATION_PAGE_CHANGED"
        assert core._capture_once_on_session.await_count == 1
        assert core._get_exclusive_session.await_count == 1

    asyncio.run(check())


def test_scroll_receipt_downgrades_to_full_receipt_after_torn_read():
    page = _live_page()
    core = connected(page)
    core._capture_once_on_session = AsyncMock(side_effect=[
        _torn_read(),
        ("full receipt", None, {"url": page.active_url, "title": "Ready", "total_dom_nodes": 5}),
    ])
    text, _, _ = asyncio.run(core.observe("env-01", mode="scroll_receipt", max_retries=1))
    assert text.startswith("full receipt")
    assert [call.kwargs["mode"] for call in core._capture_once_on_session.await_args_list] == [
        "scroll_receipt", "receipt",
    ]
