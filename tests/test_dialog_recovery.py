"""Page dialogs report a scoped identity and never accept confirmations."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from test_checked_batches import fixture_page
from fp_harness_pkg import constants as const, dialogs, harness


def open_confirm(page, text="Save changes?"):
    page._handle_event({"method": "Page.javascriptDialogOpening", "sessionId": "session",
                        "params": {"type": "confirm", "message": text}})
    return page.open_dialogs[-1]["id"]


def test_pending_dialog_skips_render_probes_and_blocks_blind_click():
    page = fixture_page("Editable")
    token = open_confirm(page)
    core = harness.BrowserHarnessCore()
    core._gw = const.GatewayEndpointConfig("https://x", "wss://x", "https://x", "wss://x", "")
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    view, screenshot, meta = asyncio.run(core._observe_unlocked("env-01", mode="compact"))
    assert screenshot is None and meta["dialog"]["id"] == token
    assert "Save changes?" in view
    _, _, result = asyncio.run(core.act("env-01", [{"type": "click", "ref": "@e1"}], observe_after="none"))
    assert result["executed_steps"] == 0 and result["reason"] == "js_dialog_opened"
    page.send.assert_not_awaited()


def test_explicit_dismiss_sends_only_cancel_to_current_dialog():
    page = fixture_page("Editable")
    token = open_confirm(page)
    asyncio.run(dialogs.dismiss(page, {"dialog_id": token}))
    page.send.assert_awaited_once_with("Page.handleJavaScriptDialog", {"accept":False}, session_id="session", timeout=5.0)
    assert page.open_dialogs == []


def test_dialog_close_and_reopen_invalidates_old_id():
    page = fixture_page("Editable")
    old = open_confirm(page)
    page._handle_event({"method":"Page.javascriptDialogClosed","sessionId":"session"})
    assert not page.open_dialogs
    new = open_confirm(page)
    assert old != new
    with pytest.raises(const.HarnessError) as err:
        asyncio.run(dialogs.dismiss(page, {"dialog_id":old}))
    assert err.value.error_code == "DIALOG_CHANGED"
    page.send.assert_not_awaited()


def test_verification_gate_prevents_dismissal():
    page = fixture_page("Verification")
    token = open_confirm(page)
    page.last_compliance_gate = "handoff_required"
    with pytest.raises(const.HarnessError):
        asyncio.run(dialogs.dismiss(page, {"dialog_id":token}))
    page.send.assert_not_awaited()


def test_synchronous_dialog_unblocks_pending_input_without_waiting_for_ack():
    page = fixture_page("Editable")
    del page.send
    sent = []

    class WS:
        state = "OPEN"

        async def send(self, payload):
            sent.append(payload)
            open_confirm(page)

    page._ws = WS()

    async def check():
        with pytest.raises(const.HarnessError) as err:
            await asyncio.wait_for(
                page.send("Input.dispatchMouseEvent", {}, session_id="session"), timeout=1,
            )
        assert err.value.error_code == "PAGE_DIALOG_INPUT"
        with pytest.raises(const.HarnessError):
            await page.send("Input.dispatchMouseEvent", {}, session_id="session")

    asyncio.run(check())
    assert len(sent) == 1
    assert not page._pending and not page._pending_page_input
