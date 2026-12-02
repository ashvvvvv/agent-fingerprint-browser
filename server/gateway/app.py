import asyncio
from collections import OrderedDict
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import sys
import time
import urllib.parse

import aiohttp
from aiohttp import web

MANAGER_BASE = os.environ.get("MANAGER_BASE", "http://127.0.0.1:9300").rstrip("/")
CDP_UPSTREAM = os.environ.get("CDP_UPSTREAM", "http://127.0.0.1:19201").rstrip("/")
PORT = int(os.environ.get("PORT", "9224"))
CDP_TOKEN = os.environ.get("CDP_TOKEN", "").strip()
INTERNAL_TOKEN_FILE = Path(os.environ.get("FP_INTERNAL_TOKEN_FILE", "/run/fp-internal.token"))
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


PUBLIC_WS_BASE = _resolve_public_ws_base()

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


def _mgr_base(app: web.Application) -> str:
    return str(app.get("manager_base") or MANAGER_BASE).rstrip("/")


def _mgr_headers(app: web.Application, extra: dict[str, str] | None = None) -> dict[str, str]:
    tok = str(app.get("internal_token") or "")
    if not tok:
        tok = resolve_internal_token()
        app["internal_token"] = tok
    hdrs = {"X-Internal-Token": tok}
    if extra:
        hdrs.update(extra)
    return hdrs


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


def _parse_ipv4_lenient(host: str) -> ipaddress.IPv4Address | None:
    if not host or any(c not in "0123456789abcdefABCDEFxX." for c in host):
        return None
    parts = host.split(".")
    if not (1 <= len(parts) <= 4) or any(not p for p in parts):
        return None
    nums: list[int] = []
    for p in parts:
        try:
            if p.startswith(("0x", "0X")):
                val = int(p, 16)
            elif len(p) > 1 and p.startswith("0"):
                val = int(p, 8)
            else:
                val = int(p, 10)
        except ValueError:
            return None
        if val < 0:
            return None
        nums.append(val)
    if len(nums) == 1:
        if nums[0] > 0xFFFFFFFF:
            return None
        addr_int = nums[0]
    elif len(nums) == 2:
        if nums[0] > 0xFF or nums[1] > 0xFFFFFF:
            return None
        addr_int = (nums[0] << 24) | nums[1]
    elif len(nums) == 3:
        if nums[0] > 0xFF or nums[1] > 0xFF or nums[2] > 0xFFFF:
            return None
        addr_int = (nums[0] << 24) | (nums[1] << 16) | nums[2]
    else:
        if any(n > 0xFF for n in nums):
            return None
        addr_int = (nums[0] << 24) | (nums[1] << 16) | (nums[2] << 8) | nums[3]
    return ipaddress.IPv4Address(addr_int)


def _is_loopback_or_unspecified_host(host: str | None) -> bool:
    if not host:
        return False
    h = host.strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if "%" in h:
        h = h.split("%", 1)[0]
    h_nodot = h.rstrip(".")
    if not h_nodot:
        return False
    if h_nodot == "localhost" or h_nodot.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(h_nodot)
    except ValueError:
        ip = _parse_ipv4_lenient(h_nodot)
    if ip is None:
        return False
    if ip.is_loopback or ip.is_unspecified:
        return True
    if isinstance(ip, ipaddress.IPv4Address) and ip in _IPV4_ZERO_NET:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        mapped = ip.ipv4_mapped
        if mapped.is_loopback or mapped.is_unspecified or mapped in _IPV4_ZERO_NET:
            return True
    return False


def _check_navigation_url(raw_url: str) -> tuple[bool, str]:
    if not isinstance(raw_url, str):
        return False, "Invalid URL type"
    # Strip ASCII control characters & whitespace (WHATWG URL parser strips \t\r\n and leading/trailing C0)
    cleaned = "".join(ch for ch in raw_url if ord(ch) >= 0x20 and ord(ch) != 0x7F).strip()
    if not cleaned:
        return True, ""

    wrapped = False
    cur = cleaned
    for _ in range(8):
        low = cur.lower()
        if low.startswith("view-source:"):
            wrapped = True
            cur = cur[len("view-source:") :].strip()
            continue
        if low.startswith("blob:"):
            wrapped = True
            cur = cur[len("blob:") :].strip()
            continue
        break
    else:
        return False, "Nested URL wrapper scheme is forbidden"

    if not cur:
        return True, ""

    low_cur = cur.lower()
    if low_cur.startswith("file:") or low_cur.startswith("filesystem:"):
        scheme_name = "filesystem" if low_cur.startswith("filesystem:") else "file"
        return False, f"URL scheme '{scheme_name}' is forbidden"

    # Normalize backslashes for network schemes where Chromium treats '\' as '/'
    colon_idx = cur.find(":")
    if colon_idx > 0:
        cand_scheme = cur[:colon_idx].lower()
        if cand_scheme in ("http", "https", "ws", "wss", "ftp"):
            rest_after = cur[colon_idx + 1 :].replace("\\", "/")
            if not rest_after.startswith("//"):
                rest_after = "//" + rest_after.lstrip("/")
            cur = f"{cand_scheme}:{rest_after}"
        elif cand_scheme == "localhost":
            return False, "Loopback navigation target is forbidden"
    elif cur.startswith("\\\\"):
        cur = "//" + cur[2:].replace("\\", "/")

    try:
        parts = urllib.parse.urlsplit(cur)
    except ValueError:
        return False, "Malformed URL is forbidden"

    scheme = (parts.scheme or "").lower()
    if scheme in ("file", "filesystem"):
        return False, f"URL scheme '{scheme}' is forbidden"

    # Handle schemeless host:port (e.g. "127.0.0.1:19201/json/list") that Chrome may auto-prefix with http://
    if not scheme and not parts.netloc:
        try:
            probe = urllib.parse.urlsplit("http://" + cur.replace("\\", "/"))
            if _is_loopback_or_unspecified_host(probe.hostname):
                return False, "Loopback navigation target is forbidden"
        except ValueError:
            return False, "Malformed URL is forbidden"
        return True, ""

    try:
        host = parts.hostname
        port = parts.port
    except ValueError:
        return False, "Malformed URL port is forbidden"

    if _is_loopback_or_unspecified_host(host):
        # Sole explicit loopback exception: http://127.0.0.1:9300/fp-check (with optional query)
        if (
            not wrapped
            and scheme == "http"
            and (host or "").lower() == "127.0.0.1"
            and port == 9300
            and parts.path == "/fp-check"
            and not parts.username
            and not parts.password
        ):
            return True, ""
        return False, "Loopback navigation target is forbidden"

    return True, ""


def _check_cdp_ws_navigation_url(payload: object, depth: int = 0) -> tuple[bool, str]:
    if depth > _MAX_TARGET_MSG_DEPTH:
        return False, "Maximum Target.sendMessageToTarget nesting depth exceeded"
    if not isinstance(payload, dict):
        return True, ""
    method = str(payload.get("method") or "")
    raw_params = payload.get("params")
    params = raw_params if isinstance(raw_params, dict) else {}
    if method in ("Page.navigate", "Target.createTarget"):
        target_url = params.get("url")
        if target_url is not None:
            if not isinstance(target_url, str):
                return False, "Invalid URL parameter"
            return _check_navigation_url(target_url)
        return True, ""
    if method == "Target.sendMessageToTarget":
        raw_inner = params.get("message")
        if isinstance(raw_inner, str):
            try:
                inner = json.loads(raw_inner)
            except Exception:
                return False, "Malformed inner JSON in Target.sendMessageToTarget"
            return _check_cdp_ws_navigation_url(inner, depth=depth + 1)
    return True, ""


def _expected_cdp_token_for_request(request: web.Request) -> str:
    app_ref = getattr(request, "app", None)
    if app_ref is not None and app_ref.get("explicit_cdp_token") is not None:
        return str(app_ref.get("explicit_cdp_token") or "").strip()
    if "CDP_TOKEN" in os.environ:
        return os.environ.get("CDP_TOKEN", "").strip()
    if app_ref is not None and "cdp_token" in app_ref:
        return str(app_ref.get("cdp_token") or "").strip()
    return (CDP_TOKEN or "").strip()


def check_token(request: web.Request) -> None:
    expected_token = _expected_cdp_token_for_request(request)
    tok = (request.match_info.get("token", "") if hasattr(request, "match_info") else "").strip()
    matched = bool(expected_token and tok and secrets.compare_digest(tok, expected_token))
    if not matched:
        raise web.HTTPForbidden(
            text=json.dumps({"ok": False, "error": "Forbidden", "error_code": "FORBIDDEN"}, ensure_ascii=False),
            content_type="application/json",
        )


def is_cdp_http_write_request(method: str, rest_path: str) -> bool:
    clean_rest = (rest_path or "").strip("/")
    if not clean_rest:
        clean_rest = "json/version"
    return method.upper() != "GET" or clean_rest not in READONLY_HTTP_JSON_PATHS


def extract_lease_id(request: web.Request, body_dict: dict | None = None) -> str:
    lid = (
        request.match_info.get("lease_id")
        or request.headers.get("X-Lease-Id")
        or request.query.get("lease")
        or request.query.get("lease_id")
        or (body_dict.get("lease_id") if isinstance(body_dict, dict) else "")
        or ""
    )
    return str(lid).strip()


def _raise_for_manager_error(status: int, raw: str) -> None:
    try:
        payload = json.loads(raw) if raw else {}
    except Exception:
        payload = {"ok": False, "error": raw or f"HTTP {status}"}
    if isinstance(payload, dict):
        payload.setdefault("ok", False)
    body = json.dumps(payload, ensure_ascii=False)
    if status == 401:
        raise web.HTTPUnauthorized(text=body, content_type="application/json")
    if status == 403:
        raise web.HTTPForbidden(text=body, content_type="application/json")
    if status == 404:
        raise web.HTTPNotFound(text=body, content_type="application/json")
    if status == 400:
        raise web.HTTPBadRequest(text=body, content_type="application/json")
    if status == 409:
        raise web.HTTPConflict(text=body, content_type="application/json")
    if status == 423:
        raise HTTPLocked(text=body, content_type="application/json")
    raise web.HTTPBadGateway(text=body, content_type="application/json")


async def authorize_cdp_target(
    app: web.Application,
    env_id: str | None,
    lease_id: str | None,
    *,
    write_intent: bool = False,
) -> tuple[str, int, str]:
    session: aiohttp.ClientSession = app["session"]
    payload = {
        "env_id": env_id or "",
        "lease_id": lease_id or "",
        "write_intent": bool(write_intent),
    }
    url = f"{_mgr_base(app)}/api/agent/authorize-cdp"
    async with session.post(
        url,
        json=payload,
        headers=_mgr_headers(app),
        timeout=aiohttp.ClientTimeout(total=25),
    ) as resp:
        raw = await resp.text()
        if resp.status >= 400:
            if write_intent and resp.status in (403, 423):
                try:
                    err_obj = json.loads(raw) if raw else {}
                except Exception:
                    err_obj = {}
                if isinstance(err_obj, dict):
                    err_code = str(err_obj.get("error_code") or "")
                    err_msg = str(err_obj.get("error") or "")
                    if err_code == "READONLY_LEASE" or (
                        resp.status == 403 and ("只读" in err_msg or "readonly" in err_msg.lower())
                    ):
                        err_obj["ok"] = False
                        err_obj["error_code"] = "READONLY_LEASE"
                        raise web.HTTPForbidden(
                            text=json.dumps(err_obj, ensure_ascii=False),
                            content_type="application/json",
                        )
            _raise_for_manager_error(resp.status, raw)
        data = json.loads(raw)
        return (
            str(data["env_id"]),
            int(data["cdp_port"]),
            str(data.get("mode") or "implicit"),
        )


async def ws_acquire_target(
    app: web.Application,
    env_id: str | None,
    lease_id: str | None,
    conn_id: str,
    *,
    kind: str = "ws",
) -> tuple[str, int, str]:
    session: aiohttp.ClientSession = app["session"]
    payload = {
        "env_id": env_id or "",
        "lease_id": lease_id or "",
        "conn_id": conn_id,
        "kind": kind,
    }
    url = f"{_mgr_base(app)}/api/agent/ws-acquire"
    async with session.post(
        url,
        json=payload,
        headers=_mgr_headers(app),
        timeout=aiohttp.ClientTimeout(total=25),
    ) as resp:
        raw = await resp.text()
        if resp.status >= 400:
            _raise_for_manager_error(resp.status, raw)
        data = json.loads(raw)
        return (
            str(data["env_id"]),
            int(data["cdp_port"]),
            str(data.get("mode") or "implicit"),
        )


async def ws_release_target(
    app: web.Application,
    env_id: str,
    conn_id: str,
) -> None:
    session: aiohttp.ClientSession | None = app.get("session")
    if session is None or session.closed or not env_id or not conn_id:
        return

    async def _do_release() -> None:
        url = f"{_mgr_base(app)}/api/agent/ws-release"
        async with session.post(
            url,
            json={"env_id": env_id, "conn_id": conn_id},
            headers=_mgr_headers(app),
            timeout=aiohttp.ClientTimeout(total=3.0),
        ) as resp:
            await resp.read()

    try:
        await asyncio.shield(_do_release())
    except Exception:
        pass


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


def _check_readonly_cdp_payload(payload: object, depth: int = 0) -> tuple[bool, str]:
    if depth > _MAX_TARGET_MSG_DEPTH:
        return False, "Maximum Target.sendMessageToTarget nesting depth exceeded in readonly lease"
    if not isinstance(payload, dict):
        return False, "Invalid JSON-RPC message in readonly lease"
    method = str(payload.get("method") or "")
    raw_params = payload.get("params")
    if raw_params is not None and not isinstance(raw_params, dict):
        return False, "Invalid CDP params in readonly lease"
    params = raw_params if isinstance(raw_params, dict) else {}
    if method == "Target.setAutoAttach":
        if params.get("waitForDebuggerOnStart"):
            return False, "Target.setAutoAttach(waitForDebuggerOnStart=true) is forbidden in readonly lease"
        return True, ""
    if method in ("DOM.getDocument", "DOM.describeNode"):
        if params.get("pierce"):
            return False, f"{method}(pierce=true) is forbidden in readonly lease"
        return True, ""
    if method == "DOM.getNodeForLocation":
        if params.get("includeUserAgentShadowDOM"):
            return False, "DOM.getNodeForLocation(includeUserAgentShadowDOM=true) is forbidden in readonly lease"
        return True, ""
    if method == "Target.sendMessageToTarget":
        raw_inner = params.get("message")
        if not isinstance(raw_inner, str):
            return False, "Invalid Target.sendMessageToTarget payload"
        try:
            inner = json.loads(raw_inner)
        except Exception:
            return False, "Malformed inner JSON in Target.sendMessageToTarget"
        return _check_readonly_cdp_payload(inner, depth=depth + 1)
    if method not in READONLY_WS_ALLOWED_METHODS:
        return False, f"Method '{method}' is forbidden in readonly lease"
    return True, ""


def _extract_readonly_inflight_keys(
    payload: object,
    default_sid: str = "",
    depth: int = 0,
) -> tuple[bool, list[tuple[str, int | str]], str]:
    if depth > _MAX_TARGET_MSG_DEPTH:
        return False, [], "Maximum Target.sendMessageToTarget nesting depth exceeded"
    if not isinstance(payload, dict):
        return False, [], "Invalid JSON-RPC message in readonly lease"
    keys: list[tuple[str, int | str]] = []
    sid = str(payload.get("sessionId") or default_sid or "")
    ns_sid = sid if depth == 0 else f"msg:{depth}:{sid}"
    if "id" in payload and payload["id"] is not None:
        req_id = payload["id"]
        if not isinstance(req_id, (int, str)) or isinstance(req_id, bool):
            return False, [], "Invalid JSON-RPC request id in readonly lease"
        keys.append((ns_sid, req_id))
    method = str(payload.get("method") or "")
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
    if method == "Target.sendMessageToTarget":
        raw_inner = params.get("message")
        if not isinstance(raw_inner, str):
            return False, [], "Invalid Target.sendMessageToTarget payload"
        try:
            inner = json.loads(raw_inner)
        except Exception:
            return False, [], "Malformed inner JSON in Target.sendMessageToTarget"
        inner_sid = str(params.get("sessionId") or params.get("targetId") or sid or "")
        ok_in, inner_keys, err_in = _extract_readonly_inflight_keys(
            inner,
            default_sid=inner_sid,
            depth=depth + 1,
        )
        if not ok_in:
            return False, [], err_in
        keys.extend(inner_keys)
    return True, keys, ""


def _pop_fastpath_inflight_ids(raw_str: str, inflight_ids: OrderedDict[tuple[str, int | str], float]) -> None:
    if not inflight_ids:
        return
    if len(raw_str) <= 1024:
        window = raw_str
    else:
        window = raw_str[:512] + " " + raw_str[-512:]
    if '"result"' not in window and '"error"' not in window:
        return
    id_matches = _READONLY_FAST_ID_RE.findall(window)
    if not id_matches:
        return
    sid_candidates: list[str] = [""]
    for raw_sid in _READONLY_FAST_SID_RE.findall(window):
        try:
            decoded_sid = json.loads(f'"{raw_sid}"')
        except Exception:
            decoded_sid = raw_sid
        if decoded_sid not in sid_candidates:
            sid_candidates.append(decoded_sid)
    for raw_id in id_matches:
        try:
            parsed_id: int | str = json.loads(raw_id)
        except Exception:
            continue
        if isinstance(parsed_id, bool) or not isinstance(parsed_id, (int, str)):
            continue
        for sid_cand in sid_candidates:
            key = (sid_cand, parsed_id)
            if key in inflight_ids:
                inflight_ids.pop(key, None)


def _scrub_dom_snapshot_result(result: dict) -> bool:
    docs = result.get("documents")
    strings = result.get("strings")
    if not isinstance(docs, list) or not isinstance(strings, list):
        return False

    str_len = len(strings)
    empty_idx = -1
    for idx, val in enumerate(strings):
        if val == "":
            empty_idx = idx
            break

    def _get_str(idx: object) -> str:
        if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < str_len:
            val = strings[idx]
            if isinstance(val, str):
                return val
        return ""

    def _ensure_empty_idx() -> int:
        nonlocal empty_idx, str_len
        if empty_idx == -1:
            empty_idx = len(strings)
            strings.append("")
            str_len = len(strings)
        return empty_idx

    replaced_str_indices: set[int] = set()
    changed = False

    for doc in docs:
        if not isinstance(doc, dict):
            continue
        nodes = doc.get("nodes")
        if not isinstance(nodes, dict):
            continue
        node_names = nodes.get("nodeName")
        attrs_list = nodes.get("attributes")
        if not isinstance(node_names, list):
            continue

        sensitive_nodes: set[int] = set()
        for i, name_idx in enumerate(node_names):
            if _get_str(name_idx).lower() != "input":
                continue
            attrs = attrs_list[i] if (isinstance(attrs_list, list) and i < len(attrs_list)) else None
            if not isinstance(attrs, list):
                continue
            is_sensitive = False
            for j in range(0, len(attrs) - 1, 2):
                if _get_str(attrs[j]).lower() == "type":
                    t_val = _get_str(attrs[j + 1]).strip().lower()
                    if t_val in ("password", "hidden"):
                        is_sensitive = True
                        break
            if not is_sensitive:
                continue
            sensitive_nodes.add(i)
            for j in range(0, len(attrs) - 1, 2):
                if _get_str(attrs[j]).lower() == "value":
                    old_idx = attrs[j + 1]
                    if isinstance(old_idx, int) and not isinstance(old_idx, bool) and 0 <= old_idx < str_len:
                        e_idx = _ensure_empty_idx()
                        if old_idx != e_idx:
                            replaced_str_indices.add(old_idx)
                            attrs[j + 1] = e_idx
                            changed = True

        if not sensitive_nodes:
            continue

        # Also catch any UA shadow descendants of sensitive <input> via parentIndex
        sensitive_tree = set(sensitive_nodes)
        parent_indices = nodes.get("parentIndex")
        if isinstance(parent_indices, list):
            for i in range(len(parent_indices)):
                if i in sensitive_tree:
                    continue
                cur = parent_indices[i]
                steps = 0
                while isinstance(cur, int) and not isinstance(cur, bool) and 0 <= cur < len(parent_indices) and steps < 64:
                    if cur in sensitive_tree:
                        sensitive_tree.add(i)
                        break
                    nxt = parent_indices[cur]
                    if nxt == cur:
                        break
                    cur = nxt
                    steps += 1

        node_values = nodes.get("nodeValue")
        if isinstance(node_values, list):
            for ni in sensitive_tree:
                if ni < len(node_values):
                    old_idx = node_values[ni]
                    if isinstance(old_idx, int) and not isinstance(old_idx, bool) and 0 <= old_idx < str_len:
                        e_idx = _ensure_empty_idx()
                        if old_idx != e_idx:
                            replaced_str_indices.add(old_idx)
                            node_values[ni] = e_idx
                            changed = True

        for rare_field in ("inputValue", "textValue"):
            rare = nodes.get(rare_field)
            if not isinstance(rare, dict):
                continue
            r_indices = rare.get("index")
            r_values = rare.get("value")
            if not isinstance(r_indices, list) or not isinstance(r_values, list):
                continue
            for k in range(min(len(r_indices), len(r_values))):
                if r_indices[k] in sensitive_tree:
                    old_idx = r_values[k]
                    if isinstance(old_idx, int) and not isinstance(old_idx, bool) and 0 <= old_idx < str_len:
                        e_idx = _ensure_empty_idx()
                        if old_idx != e_idx:
                            replaced_str_indices.add(old_idx)
                            r_values[k] = e_idx
                            changed = True

        layout = doc.get("layout")
        if isinstance(layout, dict):
            l_nodes = layout.get("nodeIndex")
            l_text = layout.get("text")
            if isinstance(l_nodes, list) and isinstance(l_text, list):
                for k in range(min(len(l_nodes), len(l_text))):
                    if l_nodes[k] in sensitive_tree:
                        old_idx = l_text[k]
                        if isinstance(old_idx, int) and not isinstance(old_idx, bool) and 0 <= old_idx < str_len:
                            e_idx = _ensure_empty_idx()
                            if old_idx != e_idx:
                                replaced_str_indices.add(old_idx)
                                l_text[k] = e_idx
                                changed = True

    if replaced_str_indices:
        # Single O(N+S) pass scanning ONLY valid StringIndex fields (never backendNodeId/bounds)
        still_referenced: set[int] = set()

        def _mark(val: object) -> None:
            if isinstance(val, int) and not isinstance(val, bool) and val in replaced_str_indices:
                still_referenced.add(val)

        for doc in docs:
            if not isinstance(doc, dict):
                continue
            for doc_field in (
                "documentURL",
                "title",
                "baseURL",
                "contentLanguage",
                "encodingName",
                "publicId",
                "systemId",
                "frameId",
            ):
                _mark(doc.get(doc_field))

            nodes = doc.get("nodes")
            if isinstance(nodes, dict):
                for list_field in ("nodeName", "nodeValue"):
                    arr = nodes.get(list_field)
                    if isinstance(arr, list):
                        for item in arr:
                            _mark(item)
                attrs_list = nodes.get("attributes")
                if isinstance(attrs_list, list):
                    for attrs in attrs_list:
                        if isinstance(attrs, list):
                            for item in attrs:
                                _mark(item)
                for rare_field in (
                    "inputValue",
                    "textValue",
                    "currentSourceURL",
                    "originURL",
                    "shadowRootType",
                    "pseudoType",
                    "pseudoIdentifier",
                ):
                    rare = nodes.get(rare_field)
                    if isinstance(rare, dict):
                        vals = rare.get("value")
                        if isinstance(vals, list):
                            for item in vals:
                                _mark(item)

            layout = doc.get("layout")
            if isinstance(layout, dict):
                l_styles = layout.get("styles")
                if isinstance(l_styles, list):
                    for style_row in l_styles:
                        if isinstance(style_row, list):
                            for item in style_row:
                                _mark(item)
                for layout_list_field in ("text", "blendedBackgroundColors"):
                    arr = layout.get(layout_list_field)
                    if isinstance(arr, list):
                        for item in arr:
                            _mark(item)

        for old_idx in replaced_str_indices:
            if old_idx not in still_referenced and 0 <= old_idx < len(strings):
                if strings[old_idx] != "":
                    strings[old_idx] = ""
                    changed = True

    return changed


def _scrub_dom_node(
    node: dict,
    sid: str,
    sensitive_nodes: set[tuple[str, int]],
    depth: int = 0,
) -> bool:
    if not isinstance(node, dict) or depth > 256:
        return False
    changed = False
    nname = str(node.get("nodeName") or node.get("localName") or "").lower()
    nid = node.get("nodeId")
    nid_is_int = isinstance(nid, int) and not isinstance(nid, bool)

    if nname == "input" or (nid_is_int and (sid, nid) in sensitive_nodes):
        attrs = node.get("attributes")
        is_sensitive = nid_is_int and (sid, nid) in sensitive_nodes
        if nname == "input" and isinstance(attrs, list):
            for j in range(0, len(attrs) - 1, 2):
                if isinstance(attrs[j], str) and attrs[j].lower() == "type":
                    t_val = str(attrs[j + 1] or "").strip().lower()
                    if t_val in ("password", "hidden"):
                        is_sensitive = True
                        break
        if is_sensitive:
            if nid_is_int and len(sensitive_nodes) < _READONLY_MAX_SENSITIVE_NODES:
                sensitive_nodes.add((sid, nid))
            if isinstance(attrs, list):
                for j in range(0, len(attrs) - 1, 2):
                    if isinstance(attrs[j], str) and attrs[j].lower() == "value":
                        if attrs[j + 1] != "":
                            attrs[j + 1] = ""
                            changed = True
            if "shadowRoots" in node:
                node.pop("shadowRoots", None)
                changed = True
            if isinstance(node.get("nodeValue"), str) and node["nodeValue"] != "":
                node["nodeValue"] = ""
                changed = True

    for single_key in ("contentDocument", "templateContent", "importedDocument"):
        child = node.get(single_key)
        if isinstance(child, dict):
            if _scrub_dom_node(child, sid, sensitive_nodes, depth + 1):
                changed = True

    for list_key in ("children", "shadowRoots", "pseudoElements"):
        items = node.get(list_key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    if _scrub_dom_node(item, sid, sensitive_nodes, depth + 1):
                        changed = True

    return changed


def _scrub_readonly_message(
    data: dict,
    sensitive_nodes: set[tuple[str, int]],
    completed_ids: list[tuple[str, int | str]],
    *,
    outer_sid: str = "",
    depth: int = 0,
) -> bool:
    if not isinstance(data, dict) or depth > _MAX_TARGET_MSG_DEPTH:
        return False

    sid = str(data.get("sessionId") or outer_sid or "")
    ns_sid = sid if depth == 0 else f"msg:{depth}:{sid}"
    req_id = data.get("id")
    if (
        isinstance(req_id, (int, str))
        and not isinstance(req_id, bool)
        and ("result" in data or "error" in data)
    ):
        completed_ids.append((ns_sid, req_id))
        if depth > 0:
            completed_ids.append((sid, req_id))

    changed = False
    method = data.get("method")
    params = data.get("params")

    if method == "Target.receivedMessageFromTarget" and isinstance(params, dict):
        raw_inner = params.get("message")
        if isinstance(raw_inner, str):
            if depth >= _MAX_TARGET_MSG_DEPTH:
                params["message"] = "{}"
                return True
            inner_sid = str(params.get("sessionId") or params.get("targetId") or sid or "")
            try:
                inner_obj = json.loads(raw_inner)
            except Exception:
                inner_obj = None
            if isinstance(inner_obj, dict):
                before_len = len(completed_ids)
                inner_changed = _scrub_readonly_message(
                    inner_obj,
                    sensitive_nodes,
                    completed_ids,
                    outer_sid=inner_sid,
                    depth=depth + 1,
                )
                # Also pop by targetId if both sessionId and targetId were present
                alt_tid = str(params.get("targetId") or "")
                if alt_tid and alt_tid != inner_sid and len(completed_ids) > before_len:
                    inner_id = inner_obj.get("id")
                    if isinstance(inner_id, (int, str)) and not isinstance(inner_id, bool):
                        completed_ids.append((f"msg:{depth + 1}:{alt_tid}", inner_id))
                if inner_changed:
                    params["message"] = json.dumps(inner_obj, ensure_ascii=False, separators=(",", ":"))
                    changed = True

    if method == "DOM.attributeModified" and isinstance(params, dict):
        attr_name = str(params.get("name") or "").lower()
        nid = params.get("nodeId")
        nid_is_int = isinstance(nid, int) and not isinstance(nid, bool)
        if attr_name == "type":
            t_val = str(params.get("value") or "").strip().lower()
            if nid_is_int:
                if t_val in ("password", "hidden"):
                    if len(sensitive_nodes) < _READONLY_MAX_SENSITIVE_NODES:
                        sensitive_nodes.add((sid, nid))
                else:
                    sensitive_nodes.discard((sid, nid))
        elif attr_name == "value":
            if params.get("value") != "":
                params["value"] = ""
                changed = True

    result = data.get("result")
    if isinstance(result, dict):
        if "documents" in result and "strings" in result:
            if _scrub_dom_snapshot_result(result):
                changed = True
        if isinstance(result.get("root"), dict):
            if _scrub_dom_node(result["root"], sid, sensitive_nodes):
                changed = True
        if isinstance(result.get("node"), dict):
            if _scrub_dom_node(result["node"], sid, sensitive_nodes):
                changed = True
        if isinstance(result.get("nodes"), list):
            for item in result["nodes"]:
                if isinstance(item, dict):
                    if _scrub_dom_node(item, sid, sensitive_nodes):
                        changed = True

    if isinstance(params, dict):
        if isinstance(params.get("root"), dict):
            if _scrub_dom_node(params["root"], sid, sensitive_nodes):
                changed = True
        if isinstance(params.get("node"), dict):
            if _scrub_dom_node(params["node"], sid, sensitive_nodes):
                changed = True
        if isinstance(params.get("nodes"), list):
            for item in params["nodes"]:
                if isinstance(item, dict):
                    if _scrub_dom_node(item, sid, sensitive_nodes):
                        changed = True

    return changed


def _scrub_readonly_frame_sync(
    raw_str: str,
    sensitive_nodes: set[tuple[str, int]],
) -> tuple[str, list[tuple[str, int | str]]]:
    completed_ids: list[tuple[str, int | str]] = []
    try:
        data = json.loads(raw_str)
    except Exception:
        return raw_str, completed_ids
    if not isinstance(data, dict):
        return raw_str, completed_ids
    changed = _scrub_readonly_message(data, sensitive_nodes, completed_ids)
    if not changed:
        return raw_str, completed_ids
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")), completed_ids


def _extract_viewport_dpr(res: dict) -> float:
    vis_vp = res.get("visualViewport") or {}
    css_vp = res.get("cssVisualViewport") or res.get("cssLayoutViewport") or {}
    content_sz = res.get("contentSize") or {}
    css_content_sz = res.get("cssContentSize") or {}

    try:
        zoom = float(vis_vp.get("zoom") or 0.0)
    except (TypeError, ValueError):
        zoom = 0.0
    if zoom > 0.0 and abs(zoom - 1.0) > 1e-6:
        return round(zoom, 2)

    try:
        c_w = float(content_sz.get("width") or 0.0)
        cc_w = float(css_content_sz.get("width") or 0.0)
    except (TypeError, ValueError):
        c_w, cc_w = 0.0, 0.0
    if c_w > 0.0 and cc_w > 0.0 and abs((c_w / cc_w) - 1.0) > 1e-6:
        return round(c_w / cc_w, 2)

    try:
        vw = float(vis_vp.get("clientWidth") or 0.0)
        cw = float(css_vp.get("clientWidth") or 0.0)
    except (TypeError, ValueError):
        vw, cw = 0.0, 0.0
    if vw > 0.0 and cw > 0.0 and abs((vw / cw) - 1.0) > 1e-6:
        return round(vw / cw, 2)

    if zoom > 0.0:
        return round(zoom, 2)
    if c_w > 0.0 and cc_w > 0.0:
        return round(c_w / cc_w, 2)
    if vw > 0.0 and cw > 0.0:
        return round(vw / cw, 2)
    return 1.0


async def probe_viewport_for_profile(app: web.Application, prof: dict) -> tuple[dict | None, dict | None]:
    eid = prof.get("id")
    pid = prof.get("pid")
    cdp_port = prof.get("cdp_port")
    if not eid or not prof.get("running") or not prof.get("cdp_ready") or not cdp_port:
        return None, None
    if prof.get("availability") == "handoff_pending":
        return None, None
    handoff = prof.get("handoff")
    if isinstance(handoff, dict) and handoff.get("state") == "pending":
        return None, None

    cache: dict = app["viewport_cache"]
    now_mono = time.monotonic()
    cached = cache.get(eid)
    if cached and cached.get("pid") == pid and (now_mono - cached.get("ts", 0.0)) < 15.0:
        return cached.get("viewport"), cached.get("window_bounds")

    active_tab = prof.get("active_tab") if isinstance(prof.get("active_tab"), dict) else None
    target_id = (active_tab or {}).get("id") or ""
    session: aiohttp.ClientSession = app["session"]
    host_hdr = {"Host": f"127.0.0.1:{cdp_port}"}

    try:
        async with session.get(
            f"http://127.0.0.1:{cdp_port}/json/version",
            headers=host_hdr,
            timeout=aiohttp.ClientTimeout(total=1.2),
        ) as vresp:
            if vresp.status != 200:
                return None, None
            vdata = await vresp.json()
        browser_ws = vdata.get("webSocketDebuggerUrl")
        if not browser_ws:
            return None, None

        if not target_id:
            async with session.get(
                f"http://127.0.0.1:{cdp_port}/json/list",
                headers=host_hdr,
                timeout=aiohttp.ClientTimeout(total=1.2),
            ) as lresp:
                if lresp.status == 200:
                    tlist = await lresp.json()
                    for item in (tlist if isinstance(tlist, list) else []):
                        if item.get("type") == "page":
                            target_id = item.get("id") or ""
                            break
        if not target_id:
            return None, None

        viewport = None
        window_bounds = None
        ws = await asyncio.wait_for(
            session.ws_connect(
                browser_ws,
                headers=host_hdr,
                timeout=aiohttp.ClientWSTimeout(ws_close=2.0),
                heartbeat=15.0,
            ),
            timeout=1.5,
        )
        try:
            await ws.send_json({"id": 1, "method": "Browser.getWindowForTarget", "params": {"targetId": target_id}})
            await ws.send_json({"id": 2, "method": "Target.attachToTarget", "params": {"targetId": target_id, "flatten": True}})

            sid = None
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                rem = max(0.05, deadline - time.monotonic())
                msg = await asyncio.wait_for(ws.receive(), timeout=rem)
                if msg.type != aiohttp.WSMsgType.TEXT:
                    break
                data = json.loads(msg.data)
                mid = data.get("id")
                if mid == 1 and "result" in data:
                    b = data["result"].get("bounds") or {}
                    window_bounds = {
                        "left": int(b.get("left", 0)),
                        "top": int(b.get("top", 0)),
                        "width": int(b.get("width", 0)),
                        "height": int(b.get("height", 0)),
                        "windowState": str(b.get("windowState", "normal")),
                    }
                elif mid == 2 and "result" in data:
                    sid = data["result"].get("sessionId")
                    if sid:
                        await ws.send_json({"id": 3, "sessionId": sid, "method": "Page.getLayoutMetrics"})
                elif mid == 3 and "result" in data:
                    res = data["result"]
                    css_vp = res.get("cssVisualViewport") or res.get("cssLayoutViewport") or {}
                    cw = int(round(float(css_vp.get("clientWidth") or 0)))
                    ch = int(round(float(css_vp.get("clientHeight") or 0)))
                    dpr = _extract_viewport_dpr(res)
                    if cw > 0 and ch > 0:
                        viewport = {
                            "width": cw,
                            "height": ch,
                            "dpr": dpr,
                            "source": "cdp_layout_metrics",
                        }
                    if sid:
                        await ws.send_json({"id": 4, "method": "Target.detachFromTarget", "params": {"sessionId": sid}})
                    break
        finally:
            try:
                await ws.close()
            except Exception:
                pass

        if viewport or window_bounds:
            cache[eid] = {
                "pid": pid,
                "ts": time.monotonic(),
                "viewport": viewport,
                "window_bounds": window_bounds,
            }
        return viewport, window_bounds
    except Exception:
        return None, None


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


async def close_env_websockets(
    app: web.Application,
    env_id: str,
    code: int = 4423,
    reason: str = "ENV_LOCKED",
    only_lease_id: str | None = None,
) -> int:
    active_map: dict[str, set[ActiveWSConn]] = app["active_ws"]
    conns = list(active_map.get(env_id, ()))
    closed = 0
    msg_bytes = reason.encode("utf-8")[:120]
    for conn in conns:
        if only_lease_id and conn.lease_id != only_lease_id:
            continue
        try:
            if not conn.ws_client.closed:
                await conn.ws_client.close(code=code, message=msg_bytes)
                closed += 1
        except Exception:
            pass
    return closed


async def sync_ws_presence_once(app: web.Application) -> None:
    lock: asyncio.Lock | None = app.get("ws_sync_lock")
    if lock is None:
        lock = asyncio.Lock()
        if isinstance(getattr(app, "_state", None), dict):
            app._state["ws_sync_lock"] = lock
        else:
            app["ws_sync_lock"] = lock

    data: dict | None = None
    active_map: dict[str, set[ActiveWSConn]] = app["active_ws"]
    async with lock:
        session: aiohttp.ClientSession | None = app.get("session")
        if session is None or session.closed:
            return
        now_mono = time.monotonic()

        report: dict[str, dict] = {}
        for eid, conns in list(active_map.items()):
            live = [c for c in list(conns) if not c.ws_client.closed]
            if not live:
                active_map.pop(eid, None)
                continue
            ro_cnt = sum(1 for c in live if c.mode == "readonly")
            imp_cnt = sum(1 for c in live if c.mode == "implicit")
            imp_cids = sorted({c.conn_id for c in live if c.mode == "implicit" and c.conn_id})
            touch_lids = sorted({
                c.lease_id for c in live
                if c.lease_id and (now_mono - c.last_activity_mono) < 35.0
            })
            report[eid] = {
                "active_ws": len(live),
                "readonly_ws": ro_cnt,
                "implicit_ws": imp_cnt,
                "implicit_conn_ids": imp_cids,
                "touch_lease_ids": touch_lids,
            }

        boot_id = str(app.get("gateway_boot_id") or "").strip()
        if not boot_id:
            boot_id = secrets.token_hex(8)
            if isinstance(getattr(app, "_state", None), dict):
                app._state["gateway_boot_id"] = boot_id
            else:
                app["gateway_boot_id"] = boot_id
        sync_seq = int(app.get("ws_sync_seq") or 0) + 1
        if isinstance(getattr(app, "_state", None), dict):
            app._state["ws_sync_seq"] = sync_seq
        else:
            app["ws_sync_seq"] = sync_seq

        try:
            async with session.post(
                f"{_mgr_base(app)}/api/internal/ws-sync",
                json={
                    "boot_id": boot_id,
                    "seq": sync_seq,
                    "connections": report,
                },
                headers=_mgr_headers(app),
                timeout=aiohttp.ClientTimeout(total=2.0),
            ) as resp:
                if resp.status != 200:
                    return
                data = await resp.json()
        except Exception:
            return

    directives = data.get("directives") if isinstance(data, dict) else None
    if not isinstance(directives, dict):
        return

    for eid, st in directives.items():
        conns = list(active_map.get(eid, ()))
        if not conns or not isinstance(st, dict):
            continue
        if not st.get("agent_enabled", True):
            await close_env_websockets(app, eid, code=4403, reason="FORBIDDEN")
            continue
        if st.get("handoff_pending", False):
            await close_env_websockets(app, eid, code=4423, reason="ENV_HANDOFF_PENDING")
            continue
        valid_lids = set(st.get("valid_lease_ids") or [])
        has_valid_imp = "valid_implicit_conn_ids" in st
        valid_imp_ids = set(st.get("valid_implicit_conn_ids") or [])
        has_lock = bool(st.get("has_lock", False))
        for conn in conns:
            if conn.ws_client.closed:
                continue
            if conn.lease_id and conn.lease_id not in valid_lids:
                try:
                    await conn.ws_client.close(code=4409, message=b"LEASE_EXPIRED")
                except Exception:
                    pass
            elif conn.mode == "implicit" and (has_lock or (has_valid_imp and conn.conn_id and conn.conn_id not in valid_imp_ids)):
                try:
                    await conn.ws_client.close(code=4423, message=b"ENV_LEASED")
                except Exception:
                    pass


async def ws_sync_loop(app: web.Application) -> None:
    last_non_empty = False
    try:
        while True:
            await asyncio.sleep(0.5)
            has_any = any(bool(s) for s in app["active_ws"].values())
            if has_any or last_non_empty:
                await sync_ws_presence_once(app)
                last_non_empty = has_any
    except asyncio.CancelledError:
        pass


async def healthz(request: web.Request) -> web.Response:
    return web.json_response({"ok": True})


async def api_health(request: web.Request) -> web.Response:
    check_token(request)
    return web.json_response({"ok": True})


async def api_profiles(request: web.Request) -> web.Response:
    check_token(request)
    session: aiohttp.ClientSession = request.app["session"]
    vp_cache: dict = request.app["viewport_cache"]
    tag_q = (request.query.get("tag") or request.query.get("tags") or "").strip()
    mgr_url = f"{_mgr_base(request.app)}/api/agent/profiles"
    if tag_q:
        mgr_url += "?" + urllib.parse.urlencode({"tag": tag_q})
    async with session.get(
        mgr_url,
        headers=_mgr_headers(request.app),
        timeout=aiohttp.ClientTimeout(total=10),
    ) as resp:
        raw = await resp.text()
        if resp.status >= 400:
            _raise_for_manager_error(resp.status, raw)
        data = json.loads(raw)
        profs = []
        for p in data.get("profiles", []):
            eid = p.get("id")
            cached = vp_cache.get(eid) if eid else None
            vp = cached.get("viewport") if (cached and cached.get("pid") == p.get("pid") and p.get("running")) else None
            wb = cached.get("window_bounds") if (cached and cached.get("pid") == p.get("pid") and p.get("running")) else None
            profs.append(sanitize_profile_for_agent(p, viewport=vp, window_bounds=wb, request=request))
        http_base = public_http_base(request)
        return web.json_response({
            "ok": True,
            "agent_active_id": data.get("agent_active_id"),
            "authorized_count": len(profs),
            "summary": data.get("summary", {}),
            "default_cdp_url": http_base,
            "pool_claim_url": f"{http_base}/profiles/claim",
            "profiles": profs,
        }, status=200)


async def api_pool_claim(request: web.Request) -> web.Response:
    check_token(request)
    try:
        raw_in = await request.read()
        body_in = json.loads(raw_in.decode("utf-8")) if raw_in else {}
        if not isinstance(body_in, dict):
            body_in = {}
    except Exception:
        raise web.HTTPBadRequest(
            text=json.dumps({"ok": False, "error": "Invalid JSON body"}, ensure_ascii=False),
            content_type="application/json",
        )
    hdr_lid = extract_lease_id(request, body_in)
    if hdr_lid and "lease_id" not in body_in:
        body_in["lease_id"] = hdr_lid
    idem_hdr = (request.headers.get("Idempotency-Key") or "").strip()
    extra_hdrs = {"Idempotency-Key": idem_hdr} if idem_hdr else None
    if idem_hdr and "request_id" not in body_in:
        body_in["request_id"] = idem_hdr

    session: aiohttp.ClientSession = request.app["session"]
    async with session.post(
        f"{_mgr_base(request.app)}/api/agent/profiles/claim",
        json=body_in,
        headers=_mgr_headers(request.app, extra_hdrs),
        timeout=aiohttp.ClientTimeout(total=25),
    ) as resp:
        raw = await resp.text()
        if resp.status >= 400:
            _raise_for_manager_error(resp.status, raw)
        data = json.loads(raw)
        eid = data["env_id"]
        lid = data["lease_id"]
        leased_http, leased_ws = build_leased_urls(eid, lid, request=request)
        prof_raw = data.get("profile")
        vp, wb = (await probe_viewport_for_profile(request.app, prof_raw)) if isinstance(prof_raw, dict) else (None, None)
        data["leased_cdp_url"] = leased_http
        data["leased_ws_url"] = leased_ws
        data["pinned_cdp_url"] = f"{public_http_base(request)}/p/{urllib.parse.quote(eid, safe='')}"
        if isinstance(prof_raw, dict):
            data["profile"] = sanitize_profile_for_agent(prof_raw, viewport=vp, window_bounds=wb, request=request)
        return web.json_response(data, status=resp.status)


async def api_profile_detail(request: web.Request) -> web.Response:
    check_token(request)
    env_id = validate_env_id(request.match_info["env_id"])
    session: aiohttp.ClientSession = request.app["session"]
    url = f"{_mgr_base(request.app)}/api/agent/profiles/{urllib.parse.quote(env_id, safe='')}"
    async with session.get(
        url,
        headers=_mgr_headers(request.app),
        timeout=aiohttp.ClientTimeout(total=10),
    ) as resp:
        raw = await resp.text()
        if resp.status >= 400:
            _raise_for_manager_error(resp.status, raw)
        data = json.loads(raw)
        vp, wb = await probe_viewport_for_profile(request.app, data)
        return web.json_response({
            "ok": True,
            "profile": sanitize_profile_for_agent(data, viewport=vp, window_bounds=wb, request=request),
        }, status=200)


async def api_wait_resume(request: web.Request) -> web.Response:
    check_token(request)
    env_id = validate_env_id(request.match_info["env_id"])
    seq = request.query.get("seq", "0")
    timeout_s = request.query.get("timeout", "25")
    session: aiohttp.ClientSession = request.app["session"]
    qs = urllib.parse.urlencode({"seq": seq, "timeout": timeout_s})
    url = f"{_mgr_base(request.app)}/api/agent/profiles/{urllib.parse.quote(env_id, safe='')}/wait-resume?{qs}"
    async with session.get(
        url,
        headers=_mgr_headers(request.app),
        timeout=aiohttp.ClientTimeout(total=35),
    ) as resp:
        raw = await resp.text()
        if resp.status >= 400:
            _raise_for_manager_error(resp.status, raw)
        data = json.loads(raw)
        if isinstance(data.get("profile"), dict):
            vp, wb = await probe_viewport_for_profile(request.app, data["profile"])
            data["profile"] = sanitize_profile_for_agent(data["profile"], viewport=vp, window_bounds=wb, request=request)
        return web.json_response(data, status=200)


async def api_profile_action(request: web.Request) -> web.Response:
    check_token(request)
    env_id = validate_env_id(request.match_info["env_id"])
    action = request.match_info["action"]
    if action not in ALLOWED_PROFILE_ACTIONS:
        raise web.HTTPNotFound(
            text=json.dumps({"ok": False, "error": f"Unknown action: {action}"}, ensure_ascii=False),
            content_type="application/json",
        )
    try:
        raw_in = await request.read()
        body_in = json.loads(raw_in.decode("utf-8")) if raw_in else {}
        if not isinstance(body_in, dict):
            body_in = {}
    except Exception:
        raise web.HTTPBadRequest(
            text=json.dumps({"ok": False, "error": "Invalid JSON body"}, ensure_ascii=False),
            content_type="application/json",
        )

    lid_in = extract_lease_id(request, body_in)
    effective_lid = str(body_in.get("lease_id") or lid_in).strip()
    if effective_lid:
        body_in["lease_id"] = effective_lid
    idem_hdr = (request.headers.get("Idempotency-Key") or "").strip()
    extra_hdrs = {"Idempotency-Key": idem_hdr} if idem_hdr else None
    if idem_hdr and action == "claim" and "request_id" not in body_in:
        body_in["request_id"] = idem_hdr

    session: aiohttp.ClientSession = request.app["session"]
    url = f"{_mgr_base(request.app)}/api/agent/profiles/{urllib.parse.quote(env_id, safe='')}/{action}"
    async with session.post(
        url,
        json=body_in,
        headers=_mgr_headers(request.app, extra_hdrs),
        timeout=aiohttp.ClientTimeout(total=25),
    ) as resp:
        raw = await resp.text()
        if resp.status >= 400:
            _raise_for_manager_error(resp.status, raw)
        data = json.loads(raw) if raw else {"ok": True}

    if action == "handoff":
        await close_env_websockets(request.app, env_id, code=4423, reason="ENV_HANDOFF_PENDING")
        request.app["viewport_cache"].pop(env_id, None)
    elif action in ("stop", "restart"):
        await close_env_websockets(request.app, env_id, code=1001, reason="ENV_STOPPED")
        request.app["viewport_cache"].pop(env_id, None)
    elif action == "release" and effective_lid:
        await close_env_websockets(request.app, env_id, code=1000, reason="LEASE_RELEASED", only_lease_id=effective_lid)

    if isinstance(data, dict):
        http_base = public_http_base(request)
        data["default_cdp_url"] = http_base
        data["pinned_cdp_url"] = f"{http_base}/p/{urllib.parse.quote(env_id, safe='')}"
        out_lid = data.get("lease_id")
        if out_lid:
            leased_http, leased_ws = build_leased_urls(env_id, str(out_lid), request=request)
            data["leased_cdp_url"] = leased_http
            data["leased_ws_url"] = leased_ws
        if isinstance(data.get("profile"), dict):
            vp, wb = await probe_viewport_for_profile(request.app, data["profile"])
            data["profile"] = sanitize_profile_for_agent(data["profile"], viewport=vp, window_bounds=wb, request=request)
    return web.json_response(data, status=resp.status)


async def proxy_cdp(request: web.Request) -> web.StreamResponse:
    check_token(request)
    pinned_env = request.match_info.get("env_id")
    if pinned_env is not None:
        pinned_env = validate_env_id(pinned_env)
    req_lease_id = extract_lease_id(request)
    is_ws = request.headers.get("Upgrade", "").lower() == "websocket"
    rest = validate_cdp_rest(request.match_info.get("rest"), is_ws=is_ws)

    session: aiohttp.ClientSession = request.app["session"]

    qs = request.query_string
    if qs and not rest.startswith("json/new"):
        q_pairs = urllib.parse.parse_qsl(qs, keep_blank_values=True)
        q_filtered = [(k, v) for k, v in q_pairs if k not in ("lease", "lease_id")]
        qs = urllib.parse.urlencode(q_filtered)

    if not is_ws and (rest == "json/new" or rest.startswith("json/new/")):
        url_candidates: list[str] = []
        if rest.startswith("json/new/"):
            tail_u = rest[len("json/new/") :]
            if tail_u:
                url_candidates.extend((tail_u, urllib.parse.unquote(tail_u)))
        if qs:
            url_candidates.extend((qs, urllib.parse.unquote(qs)))
        for cand_u in url_candidates:
            ok_u, reason_u = _check_navigation_url(cand_u)
            if not ok_u:
                raise web.HTTPForbidden(
                    text=json.dumps(
                        {"ok": False, "error": reason_u, "error_code": "FORBIDDEN_URL"},
                        ensure_ascii=False,
                    ),
                    content_type="application/json",
                )

    if is_ws:
        conn_id = "wsc_" + secrets.token_hex(12)
        env_id, cdp_port, effective_mode = await ws_acquire_target(
            request.app, pinned_env, req_lease_id, conn_id
        )
        upstream_ws = f"ws://127.0.0.1:{cdp_port}/{rest}" + (f"?{qs}" if qs else "")
        conn_entry: ActiveWSConn | None = None
        ws_client = web.WebSocketResponse(max_msg_size=0, heartbeat=30.0)
        try:
            await ws_client.prepare(request)
            conn_entry = ActiveWSConn(env_id, ws_client, effective_mode, req_lease_id or None, conn_id=conn_id)
            request.app["active_ws"].setdefault(env_id, set()).add(conn_entry)
            asyncio.create_task(sync_ws_presence_once(request.app))

            ws_up = await asyncio.wait_for(
                session.ws_connect(
                    upstream_ws,
                    headers={"Host": f"127.0.0.1:{cdp_port}"},
                    max_msg_size=0,
                    timeout=aiohttp.ClientWSTimeout(ws_close=2.0),
                    heartbeat=30.0,
                ),
                timeout=10.0,
            )
            try:
                inflight_ids: OrderedDict[tuple[str, int | str], float] = OrderedDict()
                sensitive_nodes: set[tuple[str, int]] = set()

                async def c2u():
                    async for msg in ws_client:
                        now_mono = time.monotonic()
                        conn_entry.last_activity_mono = now_mono
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            if effective_mode == "readonly":
                                try:
                                    parsed_msg = json.loads(msg.data)
                                except Exception:
                                    parsed_msg = None
                                allowed, deny_reason = _check_readonly_cdp_payload(parsed_msg)
                                if not allowed:
                                    err_pkt: dict = {
                                        "id": parsed_msg.get("id") if isinstance(parsed_msg, dict) else None,
                                        "error": {"code": -32001, "message": deny_reason},
                                    }
                                    if isinstance(parsed_msg, dict) and "sessionId" in parsed_msg:
                                        err_pkt["sessionId"] = parsed_msg["sessionId"]
                                    await ws_client.send_str(json.dumps(err_pkt, ensure_ascii=False))
                                    continue

                                ok_keys, req_keys, key_err = _extract_readonly_inflight_keys(parsed_msg)
                                if not ok_keys:
                                    err_pkt = {
                                        "id": parsed_msg.get("id") if isinstance(parsed_msg, dict) else None,
                                        "error": {"code": -32001, "message": key_err},
                                    }
                                    if isinstance(parsed_msg, dict) and "sessionId" in parsed_msg:
                                        err_pkt["sessionId"] = parsed_msg["sessionId"]
                                    await ws_client.send_str(json.dumps(err_pkt, ensure_ascii=False))
                                    continue

                                if req_keys:
                                    if len(inflight_ids) >= _READONLY_MAX_INFLIGHT:
                                        cutoff = now_mono - _READONLY_INFLIGHT_STALE_SEC
                                        while inflight_ids:
                                            oldest_k, oldest_ts = next(iter(inflight_ids.items()))
                                            if oldest_ts < cutoff:
                                                inflight_ids.pop(oldest_k, None)
                                            else:
                                                break
                                    if len(set(req_keys)) != len(req_keys) or any(k in inflight_ids for k in req_keys):
                                        err_pkt = {
                                            "id": parsed_msg.get("id") if isinstance(parsed_msg, dict) else None,
                                            "error": {
                                                "code": -32001,
                                                "message": "Duplicate in-flight CDP request id in readonly lease",
                                            },
                                        }
                                        if isinstance(parsed_msg, dict) and "sessionId" in parsed_msg:
                                            err_pkt["sessionId"] = parsed_msg["sessionId"]
                                        await ws_client.send_str(json.dumps(err_pkt, ensure_ascii=False))
                                        continue
                                    if len(inflight_ids) + len(req_keys) > _READONLY_MAX_INFLIGHT:
                                        err_pkt = {
                                            "id": parsed_msg.get("id") if isinstance(parsed_msg, dict) else None,
                                            "error": {
                                                "code": -32001,
                                                "message": "Too many in-flight CDP requests in readonly lease",
                                            },
                                        }
                                        if isinstance(parsed_msg, dict) and "sessionId" in parsed_msg:
                                            err_pkt["sessionId"] = parsed_msg["sessionId"]
                                        await ws_client.send_str(json.dumps(err_pkt, ensure_ascii=False))
                                        continue
                                    for k in req_keys:
                                        inflight_ids[k] = now_mono
                            else:
                                if any(m in msg.data for m in _WS_NAV_FAST_MARKERS):
                                    try:
                                        parsed_nav = json.loads(msg.data)
                                    except Exception:
                                        parsed_nav = None
                                    if parsed_nav is not None:
                                        ok_nav, nav_reason = _check_cdp_ws_navigation_url(parsed_nav)
                                        if not ok_nav:
                                            err_pkt = {
                                                "id": parsed_nav.get("id") if isinstance(parsed_nav, dict) else None,
                                                "error": {"code": -32003, "message": f"FORBIDDEN_URL: {nav_reason}"},
                                            }
                                            if isinstance(parsed_nav, dict) and "sessionId" in parsed_nav:
                                                err_pkt["sessionId"] = parsed_nav["sessionId"]
                                            await ws_client.send_str(json.dumps(err_pkt, ensure_ascii=False))
                                            continue
                            await ws_up.send_str(msg.data)
                        elif msg.type == aiohttp.WSMsgType.BINARY:
                            if effective_mode == "readonly":
                                continue
                            await ws_up.send_bytes(msg.data)
                        elif msg.type == aiohttp.WSMsgType.CLOSE:
                            await ws_up.close()

                async def u2c():
                    async for msg in ws_up:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            raw_data = msg.data
                            if effective_mode == "readonly":
                                if not any(kw in raw_data for kw in _READONLY_SENSITIVE_FRAME_KEYWORDS):
                                    _pop_fastpath_inflight_ids(raw_data, inflight_ids)
                                    await ws_client.send_str(raw_data)
                                    continue
                                if len(raw_data) > _READONLY_LARGE_FRAME_BYTES:
                                    out_data, completed_ids = await asyncio.to_thread(
                                        _scrub_readonly_frame_sync,
                                        raw_data,
                                        sensitive_nodes,
                                    )
                                else:
                                    out_data, completed_ids = _scrub_readonly_frame_sync(
                                        raw_data,
                                        sensitive_nodes,
                                    )
                                for ckey in completed_ids:
                                    inflight_ids.pop(ckey, None)
                                await ws_client.send_str(out_data)
                            else:
                                await ws_client.send_str(raw_data)
                        elif msg.type == aiohttp.WSMsgType.BINARY:
                            if effective_mode == "readonly":
                                continue
                            await ws_client.send_bytes(msg.data)
                        elif msg.type == aiohttp.WSMsgType.CLOSE:
                            await ws_client.close()

                tasks = [asyncio.create_task(c2u()), asyncio.create_task(u2c())]
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for t in pending:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                try:
                    await ws_up.close()
                except Exception:
                    pass
        except Exception:
            if ws_client.prepared and not ws_client.closed:
                try:
                    await ws_client.close(code=1011, message=b"UPSTREAM_WS_ERROR")
                except Exception:
                    pass
            else:
                raise
        finally:
            if conn_entry is not None:
                env_set = request.app["active_ws"].get(env_id)
                if env_set is not None:
                    env_set.discard(conn_entry)
                    if not env_set:
                        request.app["active_ws"].pop(env_id, None)
            await ws_release_target(request.app, env_id, conn_id)
            asyncio.create_task(sync_ws_presence_once(request.app))
        return ws_client

    is_http_write = is_cdp_http_write_request(request.method, rest)
    body = await request.read()

    http_write_conn_id = ""
    if is_http_write and not req_lease_id:
        http_write_conn_id = "httpw_" + secrets.token_hex(12)
        env_id, cdp_port, effective_mode = await ws_acquire_target(
            request.app,
            pinned_env,
            "",
            http_write_conn_id,
            kind="http_write",
        )
    else:
        env_id, cdp_port, effective_mode = await authorize_cdp_target(
            request.app,
            pinned_env,
            req_lease_id,
            write_intent=is_http_write,
        )

    try:
        if effective_mode == "readonly" and is_http_write:
            raise web.HTTPForbidden(
                text=json.dumps({
                    "ok": False,
                    "error": f"HTTP {request.method} /{rest} is forbidden in readonly lease",
                    "error_code": "READONLY_LEASE",
                }, ensure_ascii=False),
                content_type="application/json",
            )
        if effective_mode == "implicit" and is_http_write and not http_write_conn_id:
            http_write_conn_id = "httpw_" + secrets.token_hex(12)
            env_id, cdp_port, effective_mode = await ws_acquire_target(
                request.app,
                env_id,
                "",
                http_write_conn_id,
                kind="http_write",
            )

        upstream_http = f"http://127.0.0.1:{cdp_port}/{rest}" + (f"?{qs}" if qs else "")
        fwd_headers = {
            k: v for k, v in request.headers.items()
            if k.lower() not in HOP_BY_HOP and k.lower() not in ("x-lease-id", "x-internal-token", "idempotency-key")
        }
        fwd_headers["Host"] = f"127.0.0.1:{cdp_port}"

        async with session.request(
            request.method,
            upstream_http,
            headers=fwd_headers,
            data=body if body else None,
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            resp_headers = {
                k: v for k, v in resp.headers.items() if k.lower() not in HOP_BY_HOP
            }
            ctype = resp.headers.get("Content-Type", "")
            if "json" in ctype.lower() or rest.startswith("json"):
                text = await resp.text(errors="replace")
                text = rewrite_cdp_json(text, env_id, req_lease_id or None, request=request)
                json_headers = {k: v for k, v in resp_headers.items() if k.lower() != "content-type"}
                return web.Response(status=resp.status, text=text, headers=json_headers, content_type="application/json")
            raw = await resp.read()
            return web.Response(status=resp.status, body=raw, headers=resp_headers)
    finally:
        if http_write_conn_id:
            await ws_release_target(request.app, env_id, http_write_conn_id)


async def on_startup(app: web.Application) -> None:
    if not app.get("internal_token"):
        app["internal_token"] = resolve_internal_token()
    if not str(app.get("cdp_token") or "").strip():
        app["cdp_token"] = resolve_cdp_token()
    if not app.get("gateway_boot_id"):
        app["gateway_boot_id"] = secrets.token_hex(8)
    app["ws_sync_lock"] = asyncio.Lock()
    app["ws_sync_seq"] = 0
    app["session"] = aiohttp.ClientSession()
    app["active_ws"] = {}
    app["viewport_cache"] = {}
    app["ws_sync_task"] = asyncio.create_task(ws_sync_loop(app))


async def on_shutdown(app: web.Application) -> None:
    active_map: dict[str, set[ActiveWSConn]] = app.get("active_ws") or {}
    for eid in list(active_map.keys()):
        await close_env_websockets(app, eid, code=1001, reason="GATEWAY_SHUTDOWN")


async def on_cleanup(app: web.Application) -> None:
    sync_task = app.get("ws_sync_task")
    if sync_task:
        sync_task.cancel()
        try:
            await sync_task
        except Exception:
            pass
    active_map: dict[str, set[ActiveWSConn]] = app.get("active_ws") or {}
    for eid in list(active_map.keys()):
        await close_env_websockets(app, eid, code=1001, reason="GATEWAY_SHUTDOWN")
    session: aiohttp.ClientSession | None = app.get("session")
    if session is not None and not session.closed:
        await session.close()


def create_app(
    *,
    manager_base: str | None = None,
    internal_token: str | None = None,
    cdp_token: str | None = None,
) -> web.Application:
    tok = resolve_internal_token(internal_token)
    cdp_tok = resolve_cdp_token(cdp_token)
    app = web.Application()
    app["internal_token"] = tok
    app["cdp_token"] = cdp_tok
    app["explicit_cdp_token"] = cdp_tok if cdp_token is not None else None
    app["gateway_boot_id"] = secrets.token_hex(8)
    app["ws_sync_lock"] = asyncio.Lock()
    app["ws_sync_seq"] = 0
    if manager_base:
        app["manager_base"] = manager_base.rstrip("/")
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    app.on_cleanup.append(on_cleanup)
    app.router.add_get("/healthz", healthz)
    app.router.add_get("/{token}/health", api_health)
    app.router.add_get("/{token}/profiles", api_profiles)
    app.router.add_post("/{token}/profiles/claim", api_pool_claim)
    app.router.add_get("/{token}/profiles/{env_id}", api_profile_detail)
    app.router.add_get("/{token}/profiles/{env_id}/wait-resume", api_wait_resume)
    app.router.add_post("/{token}/profiles/{env_id}/{action}", api_profile_action)
    app.router.add_route("*", "/{token}/l/{lease_id}/p/{env_id}", proxy_cdp)
    app.router.add_route("*", "/{token}/l/{lease_id}/p/{env_id}/{rest:.*}", proxy_cdp)
    app.router.add_route("*", "/{token}/p/{env_id}", proxy_cdp)
    app.router.add_route("*", "/{token}/p/{env_id}/{rest:.*}", proxy_cdp)
    app.router.add_route("*", "/{token}", proxy_cdp)
    app.router.add_route("*", "/{token}/{rest:.*}", proxy_cdp)
    return app


def main() -> None:
    try:
        application = create_app()
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr, flush=True)
        sys.exit(1)
    web.run_app(application, host="0.0.0.0", port=PORT)


if __name__ == "__main__":
    main()
