"""Internal fp-manager HTTP client, viewport prober, and WebSocket presence sync loop."""

from __future__ import annotations

import asyncio
import json
import secrets
import time
import urllib.parse

import aiohttp
from aiohttp import web

from . import config as cfg
from . import security as sec

_INTERNAL_IP_REFRESH_INTERVAL_SEC = 10.0
refresh_internal_host_ips = sec.refresh_internal_host_ips


def _mgr_base(app: web.Application) -> str:
    return str(app.get("manager_base") or cfg.MANAGER_BASE).rstrip("/")


def _mgr_headers(app: web.Application, extra: dict[str, str] | None = None) -> dict[str, str]:
    tok = str(app.get("internal_token") or "")
    if not tok:
        tok = cfg.resolve_internal_token()
        app["internal_token"] = tok
    hdrs = {"X-Internal-Token": tok}
    if extra:
        hdrs.update(extra)
    return hdrs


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
        raise cfg.HTTPLocked(text=body, content_type="application/json")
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


def _rewrite_cdp_upstream_ws_url(ws_url: str, cdp_host: str) -> str:
    """Rewrite loopback host in Chromium's webSocketDebuggerUrl to cdp_host while preserving scheme/port/path/query."""
    raw = str(ws_url or "").strip()
    if not raw:
        return raw
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return raw
    if (parts.scheme or "").lower() not in ("ws", "wss"):
        return raw
    orig_host = (parts.hostname or "").strip().lower().rstrip(".")
    if not sec._is_loopback_or_unspecified_host(orig_host):
        return raw
    target_host = cfg.format_url_host(cdp_host)
    try:
        port = parts.port
    except ValueError:
        return raw
    userinfo = ""
    if parts.username is not None:
        userinfo = parts.username
        if parts.password is not None:
            userinfo += f":{parts.password}"
        userinfo += "@"
    netloc = f"{userinfo}{target_host}" + (f":{port}" if port is not None else "")
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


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
    session: aiohttp.ClientSession | None = app.get("session")
    if session is None or session.closed:
        return None, None
    cdp_host_raw = cfg.resolve_cdp_upstream_host(app)
    cdp_host = cfg.format_url_host(cdp_host_raw)
    host_hdr = {"Host": f"127.0.0.1:{cdp_port}"}

    try:
        async with session.get(
            f"http://{cdp_host}:{cdp_port}/json/version",
            headers=host_hdr,
            timeout=aiohttp.ClientTimeout(total=1.2),
        ) as vresp:
            if vresp.status != 200:
                return None, None
            vdata = await vresp.json()
        browser_ws = vdata.get("webSocketDebuggerUrl") if isinstance(vdata, dict) else None
        if not isinstance(browser_ws, str) or not browser_ws:
            return None, None

        if not target_id:
            async with session.get(
                f"http://{cdp_host}:{cdp_port}/json/list",
                headers=host_hdr,
                timeout=aiohttp.ClientTimeout(total=1.2),
            ) as lresp:
                if lresp.status == 200:
                    tlist = await lresp.json()
                    for item in (tlist if isinstance(tlist, list) else []):
                        if isinstance(item, dict) and item.get("type") == "page":
                            target_id = item.get("id") or ""
                            break
        if not target_id:
            return None, None

        rewritten_ws = _rewrite_cdp_upstream_ws_url(browser_ws, cdp_host_raw)
        viewport = None
        window_bounds = None
        ws = await asyncio.wait_for(
            session.ws_connect(
                rewritten_ws,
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


async def close_env_websockets(
    app: web.Application,
    env_id: str,
    code: int = 4423,
    reason: str = "ENV_LOCKED",
    only_lease_id: str | None = None,
) -> int:
    active_map: dict[str, set[cfg.ActiveWSConn]] = app["active_ws"]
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
    active_map: dict[str, set[cfg.ActiveWSConn]] = app["active_ws"]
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
    last_ip_refresh = time.monotonic()
    try:
        while True:
            await asyncio.sleep(0.5)
            now_mono = time.monotonic()
            if (now_mono - last_ip_refresh) >= _INTERNAL_IP_REFRESH_INTERVAL_SEC:
                last_ip_refresh = now_mono
                try:
                    await sec.refresh_internal_host_ips(app)
                except Exception:
                    pass
            has_any = any(bool(s) for s in app["active_ws"].values())
            if has_any or last_non_empty:
                await sync_ws_presence_once(app)
                last_non_empty = has_any
    except asyncio.CancelledError:
        pass
