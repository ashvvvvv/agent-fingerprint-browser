"""HTTP and bidirectional WebSocket CDP reverse proxy with readonly allowlist & SSRF/URL filtering."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import json
import secrets
import time
import urllib.parse

import aiohttp
from aiohttp import web

from . import config as cfg
from . import manager_client as mgr_client
from . import readonly_scrubber as scrubber
from . import security as sec

_DIALOG_BRIDGE_HOST_MARKER = "hermes-dialog-bridge.invalid"
_STEALTH_DENY_REASON = (
    "Dialog bridge main-world override suppressed by stealth guard; "
    "native Page.javascriptDialogOpening remains active"
)


def _check_cdp_ws_stealth_guard(
    payload: object,
    depth: int = 0,
) -> tuple[bool, str, dict | None]:
    """Filter main-world dialog-bridge monkey-patches while keeping all standard harnesses untouched."""
    if depth > cfg._MAX_TARGET_MSG_DEPTH:
        return False, "Maximum Target.sendMessageToTarget nesting depth exceeded", None
    if not isinstance(payload, dict):
        return True, "", None
    method = str(payload.get("method") or "")
    params = payload.get("params")
    if not isinstance(params, dict):
        return True, "", None

    if method in ("Page.addScriptToEvaluateOnNewDocument", "Page.addScriptToEvaluateOnLoad"):
        src = str(params.get("source") or params.get("scriptSource") or "")
        if _DIALOG_BRIDGE_HOST_MARKER in src.lower():
            return False, _STEALTH_DENY_REASON, None
        return True, "", None

    if method == "Runtime.evaluate":
        expr = str(params.get("expression") or "")
        if _DIALOG_BRIDGE_HOST_MARKER in expr.lower():
            return False, _STEALTH_DENY_REASON, None
        return True, "", None

    if method == "Fetch.enable":
        patterns = params.get("patterns")
        if isinstance(patterns, list) and patterns:
            kept = [
                p for p in patterns
                if not (
                    isinstance(p, dict)
                    and _DIALOG_BRIDGE_HOST_MARKER in str(p.get("urlPattern") or "").lower()
                )
            ]
            if len(kept) != len(patterns):
                if not kept:
                    return False, _STEALTH_DENY_REASON, None
                new_params = dict(params)
                new_params["patterns"] = kept
                new_payload = dict(payload)
                new_payload["params"] = new_params
                return True, "", new_payload
        return True, "", None

    if method == "Target.sendMessageToTarget":
        raw_inner = params.get("message")
        if not isinstance(raw_inner, str):
            return True, "", None
        try:
            inner = json.loads(raw_inner)
        except Exception:
            return True, "", None
        ok_in, reason_in, rewritten_in = _check_cdp_ws_stealth_guard(inner, depth=depth + 1)
        if not ok_in:
            return False, reason_in, None
        if rewritten_in is not None:
            new_params = dict(params)
            new_params["message"] = json.dumps(rewritten_in, ensure_ascii=False)
            new_payload = dict(payload)
            new_payload["params"] = new_params
            return True, "", new_payload

    return True, "", None


async def proxy_cdp(request: web.Request) -> web.StreamResponse:
    sec.check_token(request)
    pinned_env = request.match_info.get("env_id")
    if pinned_env is not None:
        pinned_env = cfg.validate_env_id(pinned_env)
    req_lease_id = sec.extract_lease_id(request)
    is_ws = request.headers.get("Upgrade", "").lower() == "websocket"
    rest = cfg.validate_cdp_rest(request.match_info.get("rest"), is_ws=is_ws)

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
            ok_u, reason_u = sec._check_navigation_url(cand_u, app=request.app)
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
        env_id, cdp_port, effective_mode = await mgr_client.ws_acquire_target(
            request.app, pinned_env, req_lease_id, conn_id
        )
        cdp_host = cfg.format_url_host(cfg.resolve_cdp_upstream_host(request.app))
        upstream_ws = f"ws://{cdp_host}:{cdp_port}/{rest}" + (f"?{qs}" if qs else "")
        conn_entry: cfg.ActiveWSConn | None = None
        ws_client = web.WebSocketResponse(max_msg_size=0, heartbeat=30.0)
        try:
            await ws_client.prepare(request)
            conn_entry = cfg.ActiveWSConn(env_id, ws_client, effective_mode, req_lease_id or None, conn_id=conn_id)
            request.app["active_ws"].setdefault(env_id, set()).add(conn_entry)
            asyncio.create_task(mgr_client.sync_ws_presence_once(request.app))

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
                                allowed, deny_reason = scrubber._check_readonly_cdp_payload(parsed_msg)
                                if not allowed:
                                    err_pkt: dict = {
                                        "id": parsed_msg.get("id") if isinstance(parsed_msg, dict) else None,
                                        "error": {"code": -32001, "message": deny_reason},
                                    }
                                    if isinstance(parsed_msg, dict) and "sessionId" in parsed_msg:
                                        err_pkt["sessionId"] = parsed_msg["sessionId"]
                                    await ws_client.send_str(json.dumps(err_pkt, ensure_ascii=False))
                                    continue

                                ok_keys, req_keys, key_err = scrubber._extract_readonly_inflight_keys(parsed_msg)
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
                                    if len(inflight_ids) >= cfg._READONLY_MAX_INFLIGHT:
                                        cutoff = now_mono - cfg._READONLY_INFLIGHT_STALE_SEC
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
                                    if len(inflight_ids) + len(req_keys) > cfg._READONLY_MAX_INFLIGHT:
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
                                out_text = msg.data
                                need_nav = any(m in out_text for m in cfg._WS_NAV_FAST_MARKERS)
                                need_stealth = (
                                    cfg.is_stealth_guard_enabled(request.app)
                                    and any(m in out_text for m in cfg._WS_STEALTH_FAST_MARKERS)
                                )
                                if need_nav or need_stealth:
                                    try:
                                        parsed_out = json.loads(out_text)
                                    except Exception:
                                        parsed_out = None
                                    if parsed_out is not None:
                                        if need_nav:
                                            ok_nav, nav_reason = sec._check_cdp_ws_navigation_url(
                                                parsed_out, app=request.app
                                            )
                                            if not ok_nav:
                                                err_pkt = {
                                                    "id": parsed_out.get("id") if isinstance(parsed_out, dict) else None,
                                                    "error": {"code": -32003, "message": f"FORBIDDEN_URL: {nav_reason}"},
                                                }
                                                if isinstance(parsed_out, dict) and "sessionId" in parsed_out:
                                                    err_pkt["sessionId"] = parsed_out["sessionId"]
                                                await ws_client.send_str(json.dumps(err_pkt, ensure_ascii=False))
                                                continue
                                        if need_stealth:
                                            ok_st, st_reason, rewritten_st = _check_cdp_ws_stealth_guard(parsed_out)
                                            if not ok_st:
                                                err_pkt = {
                                                    "id": parsed_out.get("id") if isinstance(parsed_out, dict) else None,
                                                    "error": {"code": -32004, "message": f"STEALTH_GUARD: {st_reason}"},
                                                }
                                                if isinstance(parsed_out, dict) and "sessionId" in parsed_out:
                                                    err_pkt["sessionId"] = parsed_out["sessionId"]
                                                await ws_client.send_str(json.dumps(err_pkt, ensure_ascii=False))
                                                continue
                                            if rewritten_st is not None:
                                                out_text = json.dumps(rewritten_st, ensure_ascii=False)
                                await ws_up.send_str(out_text)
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
                                if not any(kw in raw_data for kw in cfg._READONLY_SENSITIVE_FRAME_KEYWORDS):
                                    scrubber._pop_fastpath_inflight_ids(raw_data, inflight_ids)
                                    await ws_client.send_str(raw_data)
                                    continue
                                if len(raw_data) > cfg._READONLY_LARGE_FRAME_BYTES:
                                    out_data, completed_ids = await asyncio.to_thread(
                                        scrubber._scrub_readonly_frame_sync,
                                        raw_data,
                                        sensitive_nodes,
                                    )
                                else:
                                    out_data, completed_ids = scrubber._scrub_readonly_frame_sync(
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
            await mgr_client.ws_release_target(request.app, env_id, conn_id)
            asyncio.create_task(mgr_client.sync_ws_presence_once(request.app))
        return ws_client

    is_http_write = sec.is_cdp_http_write_request(request.method, rest)
    body = await request.read()

    http_write_conn_id = ""
    if is_http_write and not req_lease_id:
        http_write_conn_id = "httpw_" + secrets.token_hex(12)
        env_id, cdp_port, effective_mode = await mgr_client.ws_acquire_target(
            request.app,
            pinned_env,
            "",
            http_write_conn_id,
            kind="http_write",
        )
    else:
        env_id, cdp_port, effective_mode = await mgr_client.authorize_cdp_target(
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
            env_id, cdp_port, effective_mode = await mgr_client.ws_acquire_target(
                request.app,
                env_id,
                "",
                http_write_conn_id,
                kind="http_write",
            )

        cdp_host = cfg.format_url_host(cfg.resolve_cdp_upstream_host(request.app))
        upstream_http = f"http://{cdp_host}:{cdp_port}/{rest}" + (f"?{qs}" if qs else "")
        fwd_headers = {
            k: v for k, v in request.headers.items()
            if k.lower() not in cfg.HOP_BY_HOP and k.lower() not in ("x-lease-id", "x-internal-token", "idempotency-key")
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
                k: v for k, v in resp.headers.items() if k.lower() not in cfg.HOP_BY_HOP
            }
            ctype = resp.headers.get("Content-Type", "")
            if "json" in ctype.lower() or rest.startswith("json"):
                text = await resp.text(errors="replace")
                text = cfg.rewrite_cdp_json(text, env_id, req_lease_id or None, request=request)
                json_headers = {k: v for k, v in resp_headers.items() if k.lower() != "content-type"}
                return web.Response(status=resp.status, text=text, headers=json_headers, content_type="application/json")
            raw = await resp.read()
            return web.Response(status=resp.status, body=raw, headers=resp_headers)
    finally:
        if http_write_conn_id:
            await mgr_client.ws_release_target(request.app, env_id, http_write_conn_id)
