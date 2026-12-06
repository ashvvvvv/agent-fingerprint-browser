"""Companion Hermes tools for workspace selection (fp_workspaces) and human handoff (fp_handoff)."""

from __future__ import annotations

import json
from typing import Any

from .client import (
    HANDOFF_REASONS,
    FpGatewayClient,
    FpGatewayError,
    normalize_tags,
    redact_secrets,
    validate_env_id,
)
from .provider import FpBrowserProvider

FP_WORKSPACES_SCHEMA: dict[str, Any] = {
    "name": "fp_workspaces",
    "description": (
        "Inspect or pin self-hosted fingerprint browser workspaces (env-01, env-02, ...) before or "
        "during browser_exec.\n\n"
        "- action='list': list authorized workspaces with tags, masked proxy, availability, and active tab.\n"
        "- action='pin': bind the current task (or a named browser_exec session) to a specific env_id or tag "
        "set (e.g. a dedicated store/social account profile) so browser_exec drives that exact identity.\n"
        "- action='current': inspect which workspace lease and pin are active for this task.\n"
        "- action='clear_pin': remove a workspace pin and return to automatic pool selection.\n\n"
        "Stealth guidance: when driving high-sensitivity sites on fp-browser, prefer physical coordinate "
        "clicks (click_at_xy) over synthetic DOM .click(), and never attempt to solve or click through "
        "CAPTCHAs or bot challenges — call fp_handoff instead."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["list", "pin", "current", "clear_pin"],
                "description": "Operation to perform.",
            },
            "env_id": {
                "type": "string",
                "description": "Target workspace ID for action='pin' (e.g. 'env-02').",
            },
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Workspace tags filter for action='list' or required tags for action='pin'.",
            },
            "session": {
                "type": "string",
                "description": "Optional browser_exec session name to scope 'pin' / 'current' / 'clear_pin'.",
            },
        },
        "required": ["action"],
    },
}

FP_HANDOFF_SCHEMA: dict[str, Any] = {
    "name": "fp_handoff",
    "description": (
        "Pause automated browser access on the active fingerprint workspace and request human takeover "
        "via the Web noVNC / RDP desktop (e.g. for CAPTCHA, 2FA, QR-code sign-in, or risk verification).\n\n"
        "Never attempt to solve or bypass CAPTCHAs in browser_exec. Call fp_handoff with wait_for_resume=false "
        "(default), inform the user which workspace (env_id) needs manual attention on the remote desktop, "
        "and continue after the user confirms or after wait_for_resume=true returns resumed."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "reason": {
                "type": "string",
                "enum": sorted(HANDOFF_REASONS),
                "description": "Category of manual intervention needed.",
            },
            "message": {
                "type": "string",
                "description": "Clear note shown to the human operator in the browser console banner.",
            },
            "env_id": {
                "type": "string",
                "description": "Optional workspace ID override; defaults to the workspace leased by this task.",
            },
            "session": {
                "type": "string",
                "description": "Optional browser_exec session name if multiple named sessions are active.",
            },
            "wait_for_resume": {
                "type": "boolean",
                "default": False,
                "description": "If true, block until the human clicks Resume in the console (up to timeout_sec).",
            },
            "timeout_sec": {
                "type": "integer",
                "default": 180,
                "minimum": 5,
                "maximum": 300,
                "description": "Max seconds to wait when wait_for_resume=true.",
            },
        },
        "required": ["reason", "message"],
    },
}


def _summarize_profile(prof: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": prof.get("id"),
        "name": prof.get("name"),
        "tags": list(prof.get("tags") or []),
        "pool_eligible": bool(prof.get("pool_eligible", True)),
        "running": bool(prof.get("running")),
        "availability": prof.get("availability", "free"),
        "proxy_configured": bool(prof.get("proxy_configured")),
        "proxy_masked": prof.get("proxy_masked", ""),
        "active_tab": prof.get("active_tab"),
        "handoff": prof.get("handoff"),
    }


def handle_fp_workspaces(
    provider: FpBrowserProvider,
    args: dict[str, Any],
    *,
    task_id: str | None = None,
) -> str:
    action = str((args or {}).get("action") or "").strip().lower()
    session_name = str((args or {}).get("session") or (args or {}).get("session_name") or "").strip()
    tid = str(task_id or "default")

    try:
        cfg = provider._require_config()
    except ValueError as ve:
        return json.dumps({"ok": False, "error": str(ve)}, ensure_ascii=False)

    if action == "list":
        tags = normalize_tags((args or {}).get("tags"))
        tag_filter = ",".join(tags)
        try:
            profs = FpGatewayClient(cfg).list_profiles(tag=tag_filter)
            return json.dumps(
                {"ok": True, "count": len(profs), "workspaces": [_summarize_profile(p) for p in profs]},
                ensure_ascii=False,
            )
        except Exception as exc:
            return json.dumps({"ok": False, "error": redact_secrets(exc, cfg)}, ensure_ascii=False)

    if action == "pin":
        raw_eid = (args or {}).get("env_id")
        raw_tags = (args or {}).get("tags")
        try:
            pin = provider.set_pin(task_id=tid, session_name=session_name, env_id=raw_eid, tags=raw_tags)
            return json.dumps(
                {
                    "ok": True,
                    "pinned": {"env_id": pin.env_id or None, "tags": list(pin.tags)},
                    "scope": f"bu-named-{session_name}" if session_name else tid,
                    "note": "Subsequent browser_exec calls in this scope will claim the pinned workspace.",
                },
                ensure_ascii=False,
            )
        except ValueError as ve:
            return json.dumps({"ok": False, "error": str(ve)}, ensure_ascii=False)

    if action in ("clear_pin", "unpin"):
        removed = provider.clear_pin(task_id=tid, session_name=session_name)
        return json.dumps({"ok": True, "cleared": removed}, ensure_ascii=False)

    if action in ("current", "status"):
        eff_key = f"bu-named-{session_name}" if session_name else tid
        pin = provider.get_effective_pin(eff_key, cfg)
        active = provider.get_active_session_for_task(task_id=tid, session_name=session_name)
        return json.dumps(
            {
                "ok": True,
                "pin": {"env_id": pin.env_id or None, "tags": list(pin.tags)},
                "active_session": (
                    {
                        "env_id": active.env_id,
                        "session_id": active.session_id,
                        "paused_by_handoff": active.paused_by_handoff,
                    }
                    if active is not None
                    else None
                ),
            },
            ensure_ascii=False,
        )

    return json.dumps(
        {"ok": False, "error": f"Unsupported action {action!r}; expected list, pin, current, or clear_pin."},
        ensure_ascii=False,
    )


def _refresh_hermes_daemons_after_handoff() -> None:
    """Stop cached browser_harness daemons whose WS was closed with 4423 during handoff."""
    try:
        from tools import browser_use_cli as _hermes_bu  # type: ignore[import-not-found]
        _hermes_bu.stop_harness_daemons()
    except Exception:
        pass


def handle_fp_handoff(
    provider: FpBrowserProvider,
    args: dict[str, Any],
    *,
    task_id: str | None = None,
) -> str:
    tid = str(task_id or "default")
    session_name = str((args or {}).get("session") or (args or {}).get("session_name") or "").strip()
    raw_eid = str((args or {}).get("env_id") or "").strip()
    reason = str((args or {}).get("reason") or "manual_assist").strip().lower()
    message = str((args or {}).get("message") or "").strip()
    wait_for_resume = bool((args or {}).get("wait_for_resume", False))
    try:
        timeout_sec = int((args or {}).get("timeout_sec", 180))
    except (TypeError, ValueError):
        timeout_sec = 180

    try:
        cfg = provider._require_config()
    except ValueError as ve:
        return json.dumps({"ok": False, "error": str(ve)}, ensure_ascii=False)

    if raw_eid:
        try:
            raw_eid = validate_env_id(raw_eid)
        except ValueError as ve:
            return json.dumps({"ok": False, "error": str(ve)}, ensure_ascii=False)

    active = provider.get_active_session_for_task(task_id=tid, session_name=session_name, env_id=raw_eid)
    if active is None:
        return json.dumps(
            {
                "ok": False,
                "error": (
                    "No active leased fp-browser workspace found for this task. "
                    "Start browsing with browser_exec first or pass an active env_id."
                ),
            },
            ensure_ascii=False,
        )

    client = FpGatewayClient(active.cfg)
    try:
        res = client.request_handoff(active.env_id, active.lease_id, reason=reason, message=message)
    except FpGatewayError as ge:
        return json.dumps(
            {"ok": False, "env_id": active.env_id, "error": str(ge), "error_code": ge.error_code},
            ensure_ascii=False,
        )

    handoff_obj = res.get("handoff") if isinstance(res.get("handoff"), dict) else {}
    seq = int(handoff_obj.get("seq") or 0)
    active.paused_by_handoff = True
    active.handoff_seq = seq
    _refresh_hermes_daemons_after_handoff()

    if not wait_for_resume:
        return json.dumps(
            {
                "ok": True,
                "status": "handoff_pending",
                "env_id": active.env_id,
                "reason": reason,
                "seq": seq,
                "instruction": (
                    f"Workspace '{active.env_id}' is now paused for human takeover (423). "
                    "Ask the user to complete the action in the Web noVNC / RDP desktop console "
                    "and click Resume Agent, then continue once they confirm."
                ),
            },
            ensure_ascii=False,
        )

    try:
        waited = client.wait_for_handoff_resume(active.env_id, since_seq=seq, timeout_sec=timeout_sec)
    except FpGatewayError as ge:
        return json.dumps(
            {"ok": False, "env_id": active.env_id, "error": str(ge), "error_code": ge.error_code},
            ensure_ascii=False,
        )

    resumed = bool(waited.get("resolved") or waited.get("resumed"))
    if resumed:
        active.paused_by_handoff = False
        _refresh_hermes_daemons_after_handoff()
    return json.dumps(
        {
            "ok": True,
            "status": "resumed" if resumed else "handoff_still_pending",
            "resumed": resumed,
            "env_id": active.env_id,
            "handoff": waited.get("handoff"),
        },
        ensure_ascii=False,
    )


def register_companion_tools(ctx: Any, provider: FpBrowserProvider) -> None:
    """Register fp_workspaces and fp_handoff on Hermes's PluginContext without overriding built-ins."""
    if not hasattr(ctx, "register_tool"):
        return

    ctx.register_tool(
        name="fp_workspaces",
        toolset="fp-browser",
        schema=FP_WORKSPACES_SCHEMA,
        handler=lambda args, **kw: handle_fp_workspaces(provider, args or {}, task_id=kw.get("task_id")),
        check_fn=provider.is_available,
        description="List or pin self-hosted fingerprint browser workspaces for browser_exec.",
        emoji="🛡️",
        override=False,
    )
    ctx.register_tool(
        name="fp_handoff",
        toolset="fp-browser",
        schema=FP_HANDOFF_SCHEMA,
        handler=lambda args, **kw: handle_fp_handoff(provider, args or {}, task_id=kw.get("task_id")),
        check_fn=provider.is_available,
        description="Pause automated access and request human noVNC/RDP takeover on the active workspace.",
        emoji="🤝",
        override=False,
    )
