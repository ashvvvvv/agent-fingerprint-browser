import asyncio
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


def _resolve_public_ws_base() -> str:
    raw_base = (
        os.environ.get("PUBLIC_WS_BASE", "").strip()
        or os.environ.get("PUBLIC_GATEWAY_URL", "").strip()
        or "https://your-cdp-domain.example.com"
    ).rstrip("/")
    if raw_base.startswith("https://"):
        ws_base = "wss://" + raw_base[8:]
    elif raw_base.startswith("http://"):
        ws_base = "ws://" + raw_base[7:]
    elif raw_base.startswith(("wss://", "ws://")):
        ws_base = raw_base
    else:
        ws_base = "wss://" + raw_base

    if CDP_TOKEN:
        q_tok = urllib.parse.quote(CDP_TOKEN, safe="")
        if not ws_base.endswith(f"/{CDP_TOKEN}") and not ws_base.endswith(f"/{q_tok}"):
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
    "resume",
})

READONLY_HTTP_JSON_PATHS = frozenset({
    "json",
    "json/version",
    "json/list",
    "json/protocol",
})

# Strict C++ native read-only CDP allowlist for Swarm Verifier (mode="readonly").
# Explicitly forbids Input.*, Runtime.*, Debugger.*, Page.navigate/reload/addScript*,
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
    "Page.getNavigationHistory",
    "Page.getFrameTree",
    "Page.getResourceTree",
    "DOM.enable",
    "DOM.disable",
    "DOM.getDocument",
    "DOM.describeNode",
    "DOM.getBoxModel",
    "DOM.getContentQuads",
    "DOM.getOuterHTML",
    "DOM.querySelector",
    "DOM.querySelectorAll",
    "DOM.getNodeForLocation",
    "DOM.getFrameOwner",
    "DOMSnapshot.enable",
    "DOMSnapshot.disable",
    "DOMSnapshot.captureSnapshot",
    "DOMSnapshot.getSnapshot",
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


def public_http_base() -> str:
    if PUBLIC_WS_BASE.startswith("wss://"):
        return "https://" + PUBLIC_WS_BASE[6:]
    if PUBLIC_WS_BASE.startswith("ws://"):
        return "http://" + PUBLIC_WS_BASE[5:]
    return PUBLIC_WS_BASE


def build_leased_urls(env_id: str, lease_id: str) -> tuple[str, str]:
    q_eid = urllib.parse.quote(env_id)
    q_lid = urllib.parse.quote(lease_id)
    return (
        f"{public_http_base()}/l/{q_lid}/p/{q_eid}",
        f"{PUBLIC_WS_BASE}/l/{q_lid}/p/{q_eid}",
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


def rewrite_cdp_json(text: str, env_id: str, lease_id: str | None = None) -> str:
    q_eid = urllib.parse.quote(env_id)
    if lease_id:
        q_lid = urllib.parse.quote(lease_id)
        base_ws = f"{PUBLIC_WS_BASE}/l/{q_lid}/p/{q_eid}"
    else:
        base_ws = f"{PUBLIC_WS_BASE}/p/{q_eid}"
    text = re.sub(
        r"wss?://[^/\"'\s]+(/[^\s\"']*)",
        lambda m: f"{base_ws}{m.group(1)}",
        text,
    )
    text = re.sub(
        r"(ws=)[^&\"'\s]+(/[^\s\"'&]*)",
        lambda m: f"{m.group(1)}{urllib.parse.urlsplit(base_ws).netloc}{urllib.parse.urlsplit(base_ws).path}{m.group(2)}",
        text,
    )
    return text


def _check_readonly_cdp_payload(payload: object) -> tuple[bool, str]:
    if not isinstance(payload, dict):
        return False, "Invalid JSON-RPC message in readonly lease"
    method = str(payload.get("method") or "")
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
    if method == "Target.setAutoAttach":
        if params.get("waitForDebuggerOnStart"):
            return False, "Target.setAutoAttach(waitForDebuggerOnStart=true) is forbidden in readonly lease"
        return True, ""
    if method == "Target.sendMessageToTarget":
        raw_inner = params.get("message")
        if not isinstance(raw_inner, str):
            return False, "Invalid Target.sendMessageToTarget payload"
        try:
            inner = json.loads(raw_inner)
        except Exception:
            return False, "Malformed inner JSON in Target.sendMessageToTarget"
        return _check_readonly_cdp_payload(inner)
    if method not in READONLY_WS_ALLOWED_METHODS:
        return False, f"Method '{method}' is forbidden in readonly lease"
    return True, ""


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
        async with session.ws_connect(
            browser_ws,
            headers=host_hdr,
            timeout=1.5,
            heartbeat=15.0,
        ) as ws:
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
                    vis_vp = res.get("visualViewport") or {}
                    cw = int(round(float(css_vp.get("clientWidth") or 0)))
                    ch = int(round(float(css_vp.get("clientHeight") or 0)))
                    vw = float(vis_vp.get("clientWidth") or cw)
                    dpr = round(vw / cw, 2) if cw > 0 and vw > 0 else 1.0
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
) -> dict:
    http_base = public_http_base()
    eid = prof["id"]
    q_eid = urllib.parse.quote(eid)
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
            "resume": f"{http_base}/profiles/{q_eid}/resume",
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
            profs.append(sanitize_profile_for_agent(p, viewport=vp, window_bounds=wb))
        http_base = public_http_base()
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
        leased_http, leased_ws = build_leased_urls(eid, lid)
        prof_raw = data.get("profile")
        vp, wb = (await probe_viewport_for_profile(request.app, prof_raw)) if isinstance(prof_raw, dict) else (None, None)
        data["leased_cdp_url"] = leased_http
        data["leased_ws_url"] = leased_ws
        data["pinned_cdp_url"] = f"{public_http_base()}/p/{urllib.parse.quote(eid)}"
        if isinstance(prof_raw, dict):
            data["profile"] = sanitize_profile_for_agent(prof_raw, viewport=vp, window_bounds=wb)
        return web.json_response(data, status=resp.status)


async def api_profile_detail(request: web.Request) -> web.Response:
    check_token(request)
    env_id = request.match_info["env_id"]
    session: aiohttp.ClientSession = request.app["session"]
    url = f"{_mgr_base(request.app)}/api/agent/profiles/{urllib.parse.quote(env_id)}"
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
            "profile": sanitize_profile_for_agent(data, viewport=vp, window_bounds=wb),
        }, status=200)


async def api_wait_resume(request: web.Request) -> web.Response:
    check_token(request)
    env_id = request.match_info["env_id"]
    seq = request.query.get("seq", "0")
    timeout_s = request.query.get("timeout", "25")
    session: aiohttp.ClientSession = request.app["session"]
    qs = urllib.parse.urlencode({"seq": seq, "timeout": timeout_s})
    url = f"{_mgr_base(request.app)}/api/agent/profiles/{urllib.parse.quote(env_id)}/wait-resume?{qs}"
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
            data["profile"] = sanitize_profile_for_agent(data["profile"], viewport=vp, window_bounds=wb)
        return web.json_response(data, status=200)


async def api_profile_action(request: web.Request) -> web.Response:
    check_token(request)
    env_id = request.match_info["env_id"]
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
    if lid_in and "lease_id" not in body_in:
        body_in["lease_id"] = lid_in
    idem_hdr = (request.headers.get("Idempotency-Key") or "").strip()
    extra_hdrs = {"Idempotency-Key": idem_hdr} if idem_hdr else None
    if idem_hdr and action == "claim" and "request_id" not in body_in:
        body_in["request_id"] = idem_hdr

    session: aiohttp.ClientSession = request.app["session"]
    url = f"{_mgr_base(request.app)}/api/agent/profiles/{urllib.parse.quote(env_id)}/{action}"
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
    elif action == "release" and lid_in:
        await close_env_websockets(request.app, env_id, code=1000, reason="LEASE_RELEASED", only_lease_id=lid_in)

    if isinstance(data, dict):
        http_base = public_http_base()
        data["default_cdp_url"] = http_base
        data["pinned_cdp_url"] = f"{http_base}/p/{urllib.parse.quote(env_id)}"
        out_lid = data.get("lease_id")
        if out_lid:
            leased_http, leased_ws = build_leased_urls(env_id, str(out_lid))
            data["leased_cdp_url"] = leased_http
            data["leased_ws_url"] = leased_ws
        if isinstance(data.get("profile"), dict):
            vp, wb = await probe_viewport_for_profile(request.app, data["profile"])
            data["profile"] = sanitize_profile_for_agent(data["profile"], viewport=vp, window_bounds=wb)
    return web.json_response(data, status=resp.status)


async def proxy_cdp(request: web.Request) -> web.StreamResponse:
    check_token(request)
    pinned_env = request.match_info.get("env_id")
    req_lease_id = extract_lease_id(request)
    rest = request.match_info.get("rest", "").lstrip("/")
    if not rest:
        rest = "json/version"

    session: aiohttp.ClientSession = request.app["session"]
    is_ws = request.headers.get("Upgrade", "").lower() == "websocket"

    qs = request.query_string
    if qs and not rest.startswith("json/new"):
        q_pairs = urllib.parse.parse_qsl(qs, keep_blank_values=True)
        q_filtered = [(k, v) for k, v in q_pairs if k not in ("lease", "lease_id")]
        qs = urllib.parse.urlencode(q_filtered)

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

            async with session.ws_connect(
                upstream_ws,
                headers={"Host": f"127.0.0.1:{cdp_port}"},
                max_msg_size=0,
                heartbeat=30.0,
            ) as ws_up:

                async def c2u():
                    async for msg in ws_client:
                        conn_entry.last_activity_mono = time.monotonic()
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
                            await ws_client.send_str(msg.data)
                        elif msg.type == aiohttp.WSMsgType.BINARY:
                            await ws_client.send_bytes(msg.data)
                        elif msg.type == aiohttp.WSMsgType.CLOSE:
                            await ws_client.close()

                tasks = [asyncio.create_task(c2u()), asyncio.create_task(u2c())]
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for t in pending:
                    t.cancel()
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
            write_intent=False,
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
                text = rewrite_cdp_json(text, env_id, req_lease_id or None)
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


async def on_cleanup(app: web.Application) -> None:
    sync_task = app.get("ws_sync_task")
    if sync_task:
        sync_task.cancel()
        try:
            await sync_task
        except Exception:
            pass
    for eid in list(app["active_ws"].keys()):
        await close_env_websockets(app, eid, code=1001, reason="GATEWAY_SHUTDOWN")
    await app["session"].close()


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
    app.on_cleanup.append(on_cleanup)
    app.router.add_get("/healthz", healthz)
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
