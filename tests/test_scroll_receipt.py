"""Pure-scroll receipts read the root offset and live gate signals without a DOM snapshot."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from fp_harness_pkg import harness
from test_checked_batches import fixture_page


def _ax(*names):
    return {"nodes": [{"name": {"value": name}} for name in names]}


def _metrics(y):
    return {"cssLayoutViewport": {"pageX": 0, "pageY": y}}


def _page(metrics=None, ax=None):
    page = fixture_page("Ready")
    page._ws = SimpleNamespace(closed=False)
    responses = {
        "Page.getLayoutMetrics": _metrics(640) if metrics is None else metrics,
        "Accessibility.getFullAXTree": _ax("Skip to content", "Home", "Story title", "More") if ax is None else ax,
    }

    async def send(method, params=None, **kwargs):
        if method in responses:
            return responses[method]
        raise AssertionError(f"scroll_receipt must not request {method}")

    page.send = AsyncMock(side_effect=send)
    return page


def _capture(core, page, mode="scroll_receipt"):
    return asyncio.run(core._capture_once_on_session(
        page, lease=None, env_meta=None, mode=mode, full_ax=False, max_elements=10,
    ))


def test_scroll_receipt_reads_root_offset_and_gate_without_snapshot():
    page = _page()
    text, img, meta = _capture(harness.BrowserHarnessCore(), page)
    assert img is None
    assert "[COMPLIANCE_GATE: clear]" in text and "[ROOT_SCROLL: x=0 y=640 CSS px]" in text
    assert meta["root_scroll_css"] == {"x": 0, "y": 640} and meta["total_dom_nodes"] is None
    assert [call.args[0] for call in page.send.await_args_list] == [
        "Page.getLayoutMetrics", "Accessibility.getFullAXTree",
    ]


def test_scroll_receipt_keeps_compliance_gate_and_omits_offset():
    page = _page(ax=_ax("Verify you are human", "Home", "Story title", "More"))
    text, _, meta = _capture(harness.BrowserHarnessCore(), page)
    assert "handoff_required" in text and "captcha_challenge" in text
    assert "ROOT_SCROLL" not in text and meta["root_scroll_css"] is None


@pytest.mark.parametrize("metrics, ax", [
    ({}, _ax("Home", "Story", "More", "Extra")),
    (_metrics(640), _ax("Home", "Story")),
    (_metrics(640), _ax("", "  ", "", " ")),
])
def test_scroll_receipt_without_evidence_falls_back_to_full_receipt(monkeypatch, metrics, ax):
    page = _page(metrics=metrics, ax=ax)
    full = AsyncMock(side_effect=RuntimeError("full receipt read"))
    monkeypatch.setattr(harness.obs, "capture_read_bundle", full)
    with pytest.raises(RuntimeError, match="full receipt read"):
        _capture(harness.BrowserHarnessCore(), page)
    full.assert_awaited_once()


def test_pure_scroll_receipt_batch_uses_scroll_receipt_and_reports_root_scroll(monkeypatch):
    page = _page()
    core = harness.BrowserHarnessCore()
    core._gw = page.gw
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    core._capture_once_on_session = AsyncMock(return_value=(
        "[COMPLIANCE_GATE: clear]\n[ROOT_SCROLL: x=0 y=640 CSS px]", None,
        {"url": page.active_url, "title": page.active_title, "total_dom_nodes": None,
         "root_scroll_css": {"x": 0, "y": 640}},
    ))
    scroll = AsyncMock(return_value=(0, 640))
    monkeypatch.setattr(harness.inp, "dispatch_scroll", scroll)
    text, _, meta = asyncio.run(core.act("env-01", [{"type": "scroll", "delta_y": 640}]))
    assert "[ROOT_SCROLL: x=0 y=640 CSS px]" in text
    assert meta["root_scroll_css"] == {"x": 0, "y": 640}
    assert core._capture_once_on_session.await_args.kwargs["mode"] == "scroll_receipt"
    scroll.assert_awaited_once()


def test_scroll_batch_with_checkpoint_keeps_full_receipt(monkeypatch):
    page = _page(ax=_ax("Done", "Home", "Story title", "More"))
    core = harness.BrowserHarnessCore()
    core._gw = page.gw
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    core._capture_once_on_session = AsyncMock(return_value=(
        "[COMPLIANCE_GATE: clear]", None,
        {"url": page.active_url, "title": page.active_title, "total_dom_nodes": 12},
    ))
    monkeypatch.setattr(harness.inp, "dispatch_scroll", AsyncMock(return_value=(0, 640)))
    action = {"type": "scroll", "delta_y": 640, "expect": {"accessible_text_contains": "Done"}}
    asyncio.run(core.act("env-01", [action]))
    assert core._capture_once_on_session.await_args.kwargs["mode"] == "receipt"
