"""Report visible page JavaScript dialogs and allow explicit dismissals."""
import json
import re

from . import constants as const

_ID = re.compile(r"[0-9a-f]{12}")


def validate(step):
    token = step.get("dialog_id")
    if not isinstance(token, str) or not _ID.fullmatch(token):
        raise const.HarnessError("dismiss_dialog requires the current dialog_id.", "BAD_REQUEST", 400)


def receipt(cdp):
    dialog = dict(cdp.open_dialogs[-1])
    return f"[JS_DIALOG_OPEN: {json.dumps(dialog, ensure_ascii=False)}]", None, {
        "dialog": dialog, "url": cdp.active_url, "title": cdp.active_title, "total_dom_nodes": 0,
    }


async def dismiss(cdp, step):
    if (cdp.last_compliance_gate == "handoff_required" or not cdp.active_session_id
            or not cdp.open_dialogs or cdp.open_dialogs[-1].get("id") != step["dialog_id"]):
        raise const.HarnessError(
            "The dialog is stale or unavailable. Observe the page again; do not retry an old ID.",
            "DIALOG_CHANGED", 409,
        )
    dialog = cdp.open_dialogs[-1]
    # Cancel confirm/prompt/beforeunload; alert has only its dismiss button.
    await cdp.send("Page.handleJavaScriptDialog", {"accept": False}, session_id=cdp.active_session_id, timeout=5.0)
    if cdp.open_dialogs and cdp.open_dialogs[-1] is dialog:
        cdp.open_dialogs.clear()
