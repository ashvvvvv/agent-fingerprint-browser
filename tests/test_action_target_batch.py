"""Ref resolution batches scrollIntoViewIfNeeded + getContentQuads (P1-A)."""
import asyncio

import pytest

from fp_harness_pkg import action_target, constants
from test_input_pipelining import live_session

BOX = [100, 200, 180, 200, 180, 230, 100, 230]  # 80x30 at (100, 200)


def _ref():
    return constants.InteractiveRef(1, 55, "button", "button", "Go", "", (100, 200, 80, 30), (140, 215))


def _session(batch_sizes, responder):
    session, sent = live_session(batch_sizes, responder=responder)
    session.ref_table[1] = _ref()
    return session, sent


def test_resolve_batches_scroll_and_quads_in_one_round_trip():
    async def run():
        session, sent = _session([2], responder=lambda pkt: (
            {"result": {"quads": [BOX]}} if pkt["method"] == "DOM.getContentQuads" else {"result": {}}
        ))
        qx, qy, entry = await action_target.resolve(session, {"type": "click", "ref": "@e1"})
        assert [p["method"] for p in sent] == ["DOM.scrollIntoViewIfNeeded", "DOM.getContentQuads"]
        assert all(p["params"] == {"backendNodeId": 55} for p in sent)
        assert 100 <= qx <= 180 and 200 <= qy <= 230 and entry is session.ref_table[1]

    asyncio.run(run())


def test_resolve_tolerates_scroll_error_when_quads_succeed():
    async def run():
        session, sent = _session([2], responder=lambda pkt: (
            {"error": {"code": -32000, "message": "Could not scroll"}}
            if pkt["method"] == "DOM.scrollIntoViewIfNeeded" else {"result": {"quads": [BOX]}}
        ))
        qx, qy, _ = await action_target.resolve(session, {"type": "click", "ref": "@e1"})
        assert [p["method"] for p in sent] == ["DOM.scrollIntoViewIfNeeded", "DOM.getContentQuads"]
        assert 100 <= qx <= 180 and 200 <= qy <= 230

    asyncio.run(run())


def test_resolve_maps_quads_error_to_stale_ref():
    async def run():
        session, _ = _session([2], responder=lambda pkt: (
            {"error": {"code": -32000, "message": "Could not compute content quads"}}
            if pkt["method"] == "DOM.getContentQuads" else {"result": {}}
        ))
        with pytest.raises(constants.StaleRefError):
            await action_target.resolve(session, {"type": "click", "ref": "@e1"})

    asyncio.run(run())


def test_scroll_action_skips_scroll_into_view():
    async def run():
        session, sent = _session([1], responder=lambda pkt: {"result": {"quads": [BOX]}})
        await action_target.resolve(session, {"type": "scroll", "ref": "@e1"})
        assert [p["method"] for p in sent] == ["DOM.getContentQuads"]

    asyncio.run(run())


def test_element_focus_only_scrolls_into_view():
    async def run():
        session, sent = _session([1], responder=lambda pkt: {"result": {}})
        qx, qy, entry = await action_target.resolve(session, {"type": "type", "ref": "@e1", "focus_mode": "element"})
        assert [p["method"] for p in sent] == ["DOM.scrollIntoViewIfNeeded"]
        assert (qx, qy) == (None, None) and entry is session.ref_table[1]

    asyncio.run(run())
