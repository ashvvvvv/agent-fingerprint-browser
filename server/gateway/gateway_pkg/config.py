"""Configuration, token resolution, URL rewriting, and shared data structures for fp-gateway."""

from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import re
import time
import urllib.parse

from aiohttp import web

MANAGER_BASE: str
CDP_UPSTREAM: str
CDP_UPSTREAM_HOST: str
PORT: int
CDP_TOKEN: str
INTERNAL_TOKEN_FILE: Path
PUBLIC_WS_BASE: str
STEALTH_GUARD: bool

ENV_ID_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,31}\Z")

_IPV4_ZERO_NET = ipaddress.IPv4Network("0.0.0.0/8")
_MAX_TARGET_MSG_DEPTH = 8
_READONLY_LARGE_FRAME_BYTES = 512 * 1024
_READONLY_MAX_INFLIGHT = 2048
_READONLY_INFLIGHT_STALE_SEC = 120.0
_READONLY_MAX_SENSITIVE_NODES = 10000
_READONLY_SENSITIVE_FRAME_KEYWORDS = (
    '"documents"',
    '"root"',
    '"node"',
    '"nodes"',
    "childNodeInserted",
    "setChildNodes",
    "attributeModified",
    "receivedMessageFromTarget",
)
_READONLY_FAST_ID_RE = re.compile(r'"id"\s*:\s*(-?\d+|"(?:[^"\\]|\\.)*")')
_READONLY_FAST_SID_RE = re.compile(r'"sessionId"\s*:\s*"((?:[^"\\]|\\.)*)"')
_WS_NAV_FAST_MARKERS = (
    "Page.navigate",
    "Target.createTarget",
    "Target.sendMessageToTarget",
    "\\u",
)
_WS_STEALTH_FAST_MARKERS = (
    "hermes-dialog-bridge",
    "Target.sendMessageToTarget",
    "\\u",
)

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    "content-encoding",
    "accept-encoding",
}

ALLOWED_PROFILE_ACTIONS = frozenset({
    "activate",
    "start",
    "stop",
    "restart",
    "focus",
    "claim",
    "renew",
    "release",
    "handoff",
})

READONLY_HTTP_JSON_PATHS = frozenset({
    "json",
    "json/version",
    "json/list",
    "json/protocol",
})

# Strict C++ native read-only CDP allowlist for Swarm Verifier (mode="readonly").
# Explicitly forbids Input.*, Runtime.*, Debugger.*, Page.navigate/reload/addScript*,
# Page.getNavigationHistory/getResourceTree, DOM.getOuterHTML, DOMSnapshot.getSnapshot,
# Target.activateTarget/createTarget/closeTarget, Emulation.*, Network.getCookies/set*, Storage.*.
READONLY_WS_ALLOWED_METHODS = frozenset({
    "Browser.getVersion",
    "Browser.getWindowForTarget",
    "Browser.getWindowBounds",
    "Target.getTargets",
    "Target.getTargetInfo",
    "Target.attachToTarget",
    "Target.detachFromTarget",
    "Target.setAutoAttach",
    "Target.setDiscoverTargets",
    "Page.enable",
    "Page.disable",
    "Page.getLayoutMetrics",
    "Page.captureScreenshot",
    "Page.getFrameTree",
    "DOM.enable",
    "DOM.disable",
    "DOM.getDocument",
    "DOM.describeNode",
    "DOM.getBoxModel",
    "DOM.getContentQuads",
    "DOM.querySelector",
    "DOM.querySelectorAll",
    "DOM.getNodeForLocation",
    "DOM.getFrameOwner",
    "DOMSnapshot.enable",
    "DOMSnapshot.disable",
    "DOMSnapshot.captureSnapshot",
    "Accessibility.enable",
    "Accessibility.disable",
    "Accessibility.getFullAXTree",
    "Accessibility.getPartialAXTree",
    "Accessibility.getRootAXNode",
    "Accessibility.getAXNodeAndAncestors",
    "Accessibility.getChildAXNodes",
    "Accessibility.queryAXTree",
})


class HTTPLocked(web.HTTPClientError):
    status_code = 423
    empty_body = False


class ActiveWSConn:
    def __init__(
        self,
        env_id: str,
        ws_client: web.WebSocketResponse,
        mode: str,
        lease_id: str | None,
        conn_id: str = "",
    ):
        self.env_id = env_id
        self.ws_client = ws_client
        self.mode = mode  # "exclusive" | "readonly" | "implicit"
        self.lease_id = lease_id or None
        self.conn_id = conn_id
        self.last_activity_mono = time.monotonic()


def resolve_cdp_token(explicit_token: str | None = None) -> str:
    if explicit_token is not None:
        tok = explicit_token.strip()
        if tok:
            return tok
        raise RuntimeError("FATAL: CDP_TOKEN must be set and non-empty (Fail-Closed).")
    env_tok = os.environ.get("CDP_TOKEN", "").strip()
    if env_tok:
        return env_tok
    raise RuntimeError("FATAL: CDP_TOKEN must be set and non-empty (Fail-Closed).")


def resolve_internal_token(explicit_token: str | None = None) -> str:
    if explicit_token is not None and explicit_token.strip():
        return explicit_token.strip()
    env_tok = os.environ.get("MANAGER_INTERNAL_TOKEN", "").strip()
    if env_tok:
        return env_tok
    try:
        if INTERNAL_TOKEN_FILE.is_file():
            file_tok = INTERNAL_TOKEN_FILE.read_text(encoding="utf-8").strip()
            if file_tok:
                return file_tok
    except OSError:
        pass
    raise RuntimeError(
        "FATAL: MANAGER_INTERNAL_TOKEN is not set and /run/fp-internal.token is missing or empty (Fail-Closed)."
    )


def _expected_cdp_token_for_request(request: web.Request) -> str:
    app_ref = getattr(request, "app", None)
    if app_ref is not None and app_ref.get("explicit_cdp_token") is not None:
        return str(app_ref.get("explicit_cdp_token") or "").strip()
    if "CDP_TOKEN" in os.environ:
        return os.environ.get("CDP_TOKEN", "").strip()
    if app_ref is not None and "cdp_token" in app_ref:
        return str(app_ref.get("cdp_token") or "").strip()
    return (CDP_TOKEN or "").strip()


def _is_valid_configured_public_url(raw: str) -> bool:
    val = (raw or "").strip()
    if not val:
        return False
    return "example.com" not in val.lower()


def _resolve_public_ws_base(request: web.Request | None = None) -> str:
    env_ws = os.environ.get("PUBLIC_WS_BASE", "").strip()
    env_gw = os.environ.get("PUBLIC_GATEWAY_URL", "").strip()

    if _is_valid_configured_public_url(env_ws):
        raw_base = env_ws.rstrip("/")
    elif _is_valid_configured_public_url(env_gw):
        raw_base = env_gw.rstrip("/")
    elif request is not None:
        fwd_proto = (request.headers.get("X-Forwarded-Proto") or "").split(",", 1)[0].strip().lower()
        req_scheme = (
            fwd_proto
            if fwd_proto in ("http", "https", "ws", "wss")
            else str(getattr(request, "scheme", "") or "http").lower()
        )
        ws_scheme = "wss" if req_scheme in ("https", "wss") else "ws"
        raw_host = str(getattr(request, "host", "") or "").strip()
        if not raw_host or any(c in raw_host for c in "\r\n\t /\\@#?"):
            raw_host = f"127.0.0.1:{PORT}"
        raw_base = f"{ws_scheme}://{raw_host}".rstrip("/")
    else:
        raw_base = f"ws://127.0.0.1:{PORT}"

    if raw_base.startswith("https://"):
        ws_base = "wss://" + raw_base[8:]
    elif raw_base.startswith("http://"):
        ws_base = "ws://" + raw_base[7:]
    elif raw_base.startswith(("wss://", "ws://")):
        ws_base = raw_base
    else:
        ws_base = "wss://" + raw_base

    if request is not None:
        tok = _expected_cdp_token_for_request(request)
    else:
        tok = os.environ.get("CDP_TOKEN", "").strip() or CDP_TOKEN

    if tok:
        q_tok = urllib.parse.quote(tok, safe="")
        if not ws_base.endswith(f"/{tok}") and not ws_base.endswith(f"/{q_tok}"):
            ws_base = f"{ws_base}/{q_tok}"
    return ws_base


def _extract_host_from_url(raw_url: str) -> str:
    val = (raw_url or "").strip()
    if not val:
        return ""
    try:
        parsed = urllib.parse.urlsplit(val if "://" in val else f"http://{val}")
        return (parsed.hostname or "").strip()
    except ValueError:
        return ""


def _normalize_upstream_host(raw: object) -> str:
    if raw is None:
        return ""
    val = str(raw).strip()
    if not val:
        return ""
    if "://" in val:
        val = _extract_host_from_url(val)
    if val.startswith("["):
        close_idx = val.find("]")
        if close_idx > 1:
            after = val[close_idx + 1 :]
            if not after or (after.startswith(":") and after[1:].isdigit()):
                val = val[1:close_idx].strip()
            else:
                return ""
        else:
            return ""
    if not val or any(ord(c) < 0x20 or ord(c) == 0x7F or c in " /\\@#?" for c in val):
        return ""
    if val.count(":") == 1:
        host_part, port_part = val.split(":", 1)
        if port_part.isdigit() and host_part:
            val = host_part
        else:
            return ""
    return val


def format_url_host(host: str) -> str:
    h = _normalize_upstream_host(host) or "127.0.0.1"
    if ":" in h and not (h.startswith("[") and h.endswith("]")):
        return f"[{h}]"
    return h


def resolve_cdp_upstream_host(app: web.Application | None = None) -> str:
    if app is not None:
        app_host = _normalize_upstream_host(app.get("cdp_upstream_host"))
        if app_host:
            return app_host
    env_host = _normalize_upstream_host(os.environ.get("CDP_UPSTREAM_HOST", ""))
    if env_host:
        return env_host
    cfg_host = _normalize_upstream_host(CDP_UPSTREAM_HOST)
    if cfg_host and cfg_host != "127.0.0.1":
        return cfg_host
    env_upstream_host = _normalize_upstream_host(_extract_host_from_url(os.environ.get("CDP_UPSTREAM", "")))
    if env_upstream_host:
        return env_upstream_host
    return cfg_host or "127.0.0.1"


def _parse_bool_env(raw: str | None, *, default: bool = True) -> bool:
    if raw is None:
        return default
    val = raw.strip().lower()
    if not val:
        return default
    if val in ("0", "false", "no", "off"):
        return False
    if val in ("1", "true", "yes", "on"):
        return True
    return default


def is_stealth_guard_enabled(app: web.Application | None = None) -> bool:
    if app is not None and app.get("stealth_guard") is not None:
        return bool(app["stealth_guard"])
    if "FP_STEALTH_GUARD" in os.environ:
        return _parse_bool_env(os.environ.get("FP_STEALTH_GUARD"), default=True)
    return bool(STEALTH_GUARD)


def reload_from_env() -> None:
    """Refresh environment-backed configuration globals."""
    global MANAGER_BASE, CDP_UPSTREAM, CDP_UPSTREAM_HOST, PORT, CDP_TOKEN, INTERNAL_TOKEN_FILE, PUBLIC_WS_BASE, STEALTH_GUARD
    MANAGER_BASE = os.environ.get("MANAGER_BASE", "http://127.0.0.1:9300").rstrip("/")
    CDP_UPSTREAM = os.environ.get("CDP_UPSTREAM", "http://127.0.0.1:19201").rstrip("/")
    env_cdp_host = _normalize_upstream_host(os.environ.get("CDP_UPSTREAM_HOST", ""))
    if not env_cdp_host:
        env_cdp_host = _normalize_upstream_host(_extract_host_from_url(os.environ.get("CDP_UPSTREAM", "")))
    CDP_UPSTREAM_HOST = env_cdp_host or "127.0.0.1"
    PORT = int(os.environ.get("PORT", "9224"))
    CDP_TOKEN = os.environ.get("CDP_TOKEN", "").strip()
    INTERNAL_TOKEN_FILE = Path(os.environ.get("FP_INTERNAL_TOKEN_FILE", "/run/fp-internal.token"))
    PUBLIC_WS_BASE = _resolve_public_ws_base()
    STEALTH_GUARD = _parse_bool_env(os.environ.get("FP_STEALTH_GUARD"), default=True)


reload_from_env()


def public_http_base(request: web.Request | None = None) -> str:
    ws_base = _resolve_public_ws_base(request)
    if ws_base.startswith("wss://"):
        return "https://" + ws_base[6:]
    if ws_base.startswith("ws://"):
        return "http://" + ws_base[5:]
    return ws_base


def build_leased_urls(
    env_id: str,
    lease_id: str,
    request: web.Request | None = None,
) -> tuple[str, str]:
    q_eid = urllib.parse.quote(env_id, safe="")
    q_lid = urllib.parse.quote(lease_id, safe="")
    ws_base = _resolve_public_ws_base(request)
    http_base = public_http_base(request)
    return (
        f"{http_base}/l/{q_lid}/p/{q_eid}",
        f"{ws_base}/l/{q_lid}/p/{q_eid}",
    )


def validate_env_id(env_id: str) -> str:
    if not isinstance(env_id, str) or not ENV_ID_RE.fullmatch(env_id):
        raise web.HTTPBadRequest(
            text=json.dumps(
                {"ok": False, "error": "Invalid env_id", "error_code": "INVALID_ENV_ID"},
                ensure_ascii=False,
            ),
            content_type="application/json",
        )
    return env_id


def validate_cdp_rest(raw_rest: str | None, *, is_ws: bool) -> str:
    if raw_rest is None or raw_rest == "":
        rest = "json/version"
    else:
        if raw_rest.startswith("/"):
            raise web.HTTPNotFound(
                text=json.dumps({"ok": False, "error": "Not Found", "error_code": "NOT_FOUND"}, ensure_ascii=False),
                content_type="application/json",
            )
        rest = raw_rest

    for candidate in (rest, urllib.parse.unquote(rest)):
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in candidate):
            raise web.HTTPBadRequest(
                text=json.dumps({"ok": False, "error": "Invalid CDP path", "error_code": "INVALID_CDP_PATH"}, ensure_ascii=False),
                content_type="application/json",
            )
        if "#" in candidate or "\\" in candidate or "?" in candidate:
            raise web.HTTPBadRequest(
                text=json.dumps({"ok": False, "error": "Invalid CDP path", "error_code": "INVALID_CDP_PATH"}, ensure_ascii=False),
                content_type="application/json",
            )
        segs = candidate.split("/")
        if any(seg in ("..", ".") for seg in segs):
            raise web.HTTPBadRequest(
                text=json.dumps({"ok": False, "error": "Path traversal is forbidden", "error_code": "INVALID_CDP_PATH"}, ensure_ascii=False),
                content_type="application/json",
            )

    if "//" in rest or rest.endswith("/"):
        raise web.HTTPNotFound(
            text=json.dumps({"ok": False, "error": "Unsupported CDP path", "error_code": "NOT_FOUND"}, ensure_ascii=False),
            content_type="application/json",
        )

    if is_ws:
        if not rest.startswith("devtools/") or len(rest) <= len("devtools/"):
            raise web.HTTPNotFound(
                text=json.dumps({"ok": False, "error": "Unsupported CDP WebSocket path", "error_code": "NOT_FOUND"}, ensure_ascii=False),
                content_type="application/json",
            )
    else:
        if not (rest == "json" or rest.startswith("json/") or rest.startswith("devtools/")):
            raise web.HTTPNotFound(
                text=json.dumps({"ok": False, "error": "Unsupported CDP path", "error_code": "NOT_FOUND"}, ensure_ascii=False),
                content_type="application/json",
            )
    return rest


def rewrite_cdp_json(
    text: str,
    env_id: str,
    lease_id: str | None = None,
    request: web.Request | None = None,
) -> str:
    ws_root = _resolve_public_ws_base(request)
    q_eid = urllib.parse.quote(env_id, safe="")
    if lease_id:
        q_lid = urllib.parse.quote(lease_id, safe="")
        base_ws = f"{ws_root}/l/{q_lid}/p/{q_eid}"
    else:
        base_ws = f"{ws_root}/p/{q_eid}"
    parsed_base = urllib.parse.urlsplit(base_ws)
    text = re.sub(
        r"wss?://[^/\"'\s]+(/[^\s\"']*)",
        lambda m: f"{base_ws}{m.group(1)}",
        text,
    )
    text = re.sub(
        r"(ws=)[^&\"'\s]+(/[^\s\"'&]*)",
        lambda m: f"{m.group(1)}{parsed_base.netloc}{parsed_base.path}{m.group(2)}",
        text,
    )
    return text


def sanitize_profile_for_agent(
    prof: dict,
    viewport: dict | None = None,
    window_bounds: dict | None = None,
    request: web.Request | None = None,
) -> dict:
    http_base = public_http_base(request)
    eid = prof["id"]
    q_eid = urllib.parse.quote(eid, safe="")
    pinned = f"{http_base}/p/{q_eid}"
    out = {
        "id": eid,
        "name": prof.get("name", eid),
        "color": prof.get("color", "blue"),
        "color_hex": prof.get("color_hex", "#2563EB"),
        "seed": prof.get("seed"),
        "platform": prof.get("platform"),
        "lang": prof.get("lang"),
        "timezone": prof.get("timezone"),
        "tags": list(prof.get("tags") or []),
        "proxy_configured": bool(prof.get("proxy_configured")),
        "proxy_masked": prof.get("proxy_masked", ""),
        "applied_proxy_masked": prof.get("applied_proxy_masked", ""),
        "proxy_apply_status": prof.get("proxy_apply_status", "direct"),
        "needs_restart": bool(prof.get("needs_restart", False)),
        "cdp_port": prof.get("cdp_port"),
        "running": bool(prof.get("running")),
        "cdp_ready": bool(prof.get("cdp_ready")),
        "tabs_count": int(prof.get("tabs_count", 0)),
        "active_tab": prof.get("active_tab"),
        "agent_enabled": bool(prof.get("agent_enabled", True)),
        "pool_eligible": bool(prof.get("pool_eligible", True)),
        "is_agent_active": bool(prof.get("is_agent_active")),
        "is_default_target": bool(prof.get("is_agent_active")),
        "availability": prof.get("availability", "free"),
        "viewport": viewport,
        "window_bounds": window_bounds,
        "lease": prof.get("lease"),
        "connections": prof.get("connections", {"active_ws": 0, "readonly_ws": 0, "last_activity_at": None}),
        "handoff": prof.get("handoff", {"state": "none", "seq": 0, "reason": None, "reason_label": "", "message": ""}),
        "pinned_cdp_url": pinned,
        "actions": {
            "detail": f"{http_base}/profiles/{q_eid}",
            "claim": f"{http_base}/profiles/{q_eid}/claim",
            "renew": f"{http_base}/profiles/{q_eid}/renew",
            "release": f"{http_base}/profiles/{q_eid}/release",
            "handoff": f"{http_base}/profiles/{q_eid}/handoff",
            "wait_resume": f"{http_base}/profiles/{q_eid}/wait-resume",
            "activate": f"{http_base}/profiles/{q_eid}/activate",
            "start": f"{http_base}/profiles/{q_eid}/start",
            "stop": f"{http_base}/profiles/{q_eid}/stop",
            "restart": f"{http_base}/profiles/{q_eid}/restart",
            "focus": f"{http_base}/profiles/{q_eid}/focus",
        },
    }
    if "tabs" in prof and isinstance(prof["tabs"], list):
        out["tabs"] = prof["tabs"]
    return out
