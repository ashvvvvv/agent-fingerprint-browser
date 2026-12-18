"""DOM.focus rides at the head of the text-input batch (P0-B)."""
import asyncio
from types import SimpleNamespace

import pytest

from fp_harness_pkg import constants
from fp_harness_pkg import input_dispatch as inp
from test_input_pipelining import live_session


def test_text_input_merges_dom_focus_into_first_batch():
    async def run():
        session, sent = live_session([11])
        await inp.dispatch_text_input(session, "A", backend_node_id=42, text_mode="keys", clear_first=True)
        assert sent[0]["method"] == "DOM.focus" and sent[0]["params"] == {"backendNodeId": 42}
        assert [p["method"] for p in sent[1:]] == ["Input.dispatchKeyEvent"] * 10
        assert [p["params"]["type"] for p in sent[1:]] == [
            "rawKeyDown", "rawKeyDown", "keyUp", "keyUp",
            "rawKeyDown", "keyUp",
            "rawKeyDown", "keyDown", "keyUp", "keyUp",
        ]
        assert all(p["sessionId"] == "session" for p in sent)

    asyncio.run(run())


def test_text_input_insert_mode_keeps_focus_first_in_single_batch():
    async def run():
        session, sent = live_session([8])
        await inp.dispatch_text_input(
            session, "hello", backend_node_id=7, text_mode="insert", clear_first=True,
        )
        assert [p["method"] for p in sent] == ["DOM.focus"] + ["Input.dispatchKeyEvent"] * 6 + ["Input.insertText"]
        assert sent[-1]["params"] == {"text": "hello"}

    asyncio.run(run())


def test_tolerated_dom_focus_error_still_sends_text():
    async def run():
        session, sent = live_session([2], responder=lambda pkt: (
            {"error": {"code": -32000, "message": "No node with given id"}}
            if pkt["method"] == "DOM.focus" else {"result": {}}
        ))
        results = await session.send_batch([
            ("DOM.focus", {"backendNodeId": 9}, "session", True),
            ("Input.insertText", {"text": "ok"}, "session"),
        ])
        assert [p["method"] for p in sent] == ["DOM.focus", "Input.insertText"]
        assert results == [{}, {}]

    asyncio.run(run())


def test_tolerate_flag_only_covers_marked_command():
    async def run():
        session, _ = live_session([2], responder=lambda pkt: (
            {"error": {"code": -32000, "message": "nope"}} if pkt["method"] == "Page.reload" else {"result": {}}
        ))
        with pytest.raises(constants.HarnessError) as err:
            await session.send_batch([
                ("Page.getLayoutMetrics", {}, "session", True),
                ("Page.reload", {}, "session"),
            ])
        assert err.value.error_code == "CDP_ERROR"

    asyncio.run(run())


def test_text_input_fallback_ignores_focus_failure():
    async def run():
        sent = []

        async def send(method, params=None, **kwargs):
            sent.append(method)
            if method == "DOM.focus":
                raise constants.HarnessError("no node", "CDP_ERROR")
            return {}

        cdp = SimpleNamespace(active_session_id="session", send=send)
        await inp.dispatch_text_input(cdp, "hi", backend_node_id=5, text_mode="insert")
        assert sent == ["DOM.focus", "Input.insertText"]

    asyncio.run(run())
