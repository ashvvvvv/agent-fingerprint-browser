"""HTTP API route handlers, aiohttp lifecycle hooks, app factory, and CLI entrypoint for fp-gateway."""

from __future__ import annotations

import asyncio
import json
import secrets
import sys
import urllib.parse

import aiohttp
from aiohttp import web

from . import cdp_proxy
from . import config as cfg
from . import manager_client as mgr_client
from . import security as sec


_HEALTH_MAX_BODY_BYTES = 65536


@web.middleware
async def upstream_error_middleware(request: web.Request, handler):
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError, TimeoutError, OSError):
        transport = getattr(request, "transport", None)
        if transport is not None and transport.is_closing():
            raise
        return web.json_response(
            {"ok": False, "error": "upstream_unreachable", "error_code": "UPSTREAM_UNREACHABLE"},
            status=502,
        )


async def healthz(request: web.Request) -> web.Response:
    return web.json_response({"ok": True})


async def api_health(request: web.Request) -> web.Response:
    sec.check_token(request)
    session: aiohttp.ClientSession | None = request.app.get("session")
    if session is None or session.closed:
        return web.json_response({"ok": False, "error": "manager_unreachable"}, status=503)
    try:
        async with session.get(
            f"{mgr_client._mgr_base(request.app)}/api/health",
            timeout=aiohttp.ClientTimeout(total=2.0),
            allow_redirects=False,
        ) as resp:
            if resp.status != 200:
                return web.json_response({"ok": False, "error": "manager_unreachable"}, status=503)
            raw_chunks = bytearray()
            while len(raw_chunks) <= _HEALTH_MAX_BODY_BYTES:
                chunk = await resp.content.read(_HEALTH_MAX_BODY_BYTES + 1 - len(raw_chunks))
                if not chunk:
                    break
                raw_chunks.extend(chunk)
            if len(raw_chunks) > _HEALTH_MAX_BODY_BYTES:
                return web.json_response({"ok": False, "error": "manager_unreachable"}, status=503)
            data = json.loads(raw_chunks.decode("utf-8"))
            if not isinstance(data, dict) or data.get("ok") is not True:
                return web.json_response({"ok": False, "error": "manager_unreachable"}, status=503)
    except Exception:
        return web.json_response({"ok": False, "error": "manager_unreachable"}, status=503)
    return web.json_response({"ok": True, "manager": "ok"}, status=200)


async def api_profiles(request: web.Request) -> web.Response:
    sec.check_token(request)
    session: aiohttp.ClientSession = request.app["session"]
    vp_cache: dict = request.app["viewport_cache"]
    tag_q = (request.query.get("tag") or request.query.get("tags") or "").strip()
    mgr_url = f"{mgr_client._mgr_base(request.app)}/api/agent/profiles"
    if tag_q:
        mgr_url += "?" + urllib.parse.urlencode({"tag": tag_q})
    async with session.get(
        mgr_url,
        headers=mgr_client._mgr_headers(request.app),
        timeout=aiohttp.ClientTimeout(total=10),
    ) as resp:
        raw = await resp.text()
        if resp.status >= 400:
            mgr_client._raise_for_manager_error(resp.status, raw)
        data = json.loads(raw)
        profs = []
        for p in data.get("profiles", []):
            eid = p.get("id")
            cached = vp_cache.get(eid) if eid else None
            vp = cached.get("viewport") if (cached and cached.get("pid") == p.get("pid") and p.get("running")) else None
            wb = cached.get("window_bounds") if (cached and cached.get("pid") == p.get("pid") and p.get("running")) else None
            profs.append(cfg.sanitize_profile_for_agent(p, viewport=vp, window_bounds=wb, request=request))
        http_base = cfg.public_http_base(request)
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
    sec.check_token(request)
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
    hdr_lid = sec.extract_lease_id(request, body_in)
    if hdr_lid and "lease_id" not in body_in:
        body_in["lease_id"] = hdr_lid
    idem_hdr = (request.headers.get("Idempotency-Key") or "").strip()
    extra_hdrs = {"Idempotency-Key": idem_hdr} if idem_hdr else None
    if idem_hdr and "request_id" not in body_in:
        body_in["request_id"] = idem_hdr

    session: aiohttp.ClientSession = request.app["session"]
    async with session.post(
        f"{mgr_client._mgr_base(request.app)}/api/agent/profiles/claim",
        json=body_in,
        headers=mgr_client._mgr_headers(request.app, extra_hdrs),
        timeout=aiohttp.ClientTimeout(total=25),
    ) as resp:
        raw = await resp.text()
        if resp.status >= 400:
            mgr_client._raise_for_manager_error(resp.status, raw)
        data = json.loads(raw)
        eid = data["env_id"]
        lid = data["lease_id"]
        leased_http, leased_ws = cfg.build_leased_urls(eid, lid, request=request)
        prof_raw = data.get("profile")
        vp, wb = (await mgr_client.probe_viewport_for_profile(request.app, prof_raw)) if isinstance(prof_raw, dict) else (None, None)
        data["leased_cdp_url"] = leased_http
        data["leased_ws_url"] = leased_ws
        data["pinned_cdp_url"] = f"{cfg.public_http_base(request)}/p/{urllib.parse.quote(eid, safe='')}"
        if isinstance(prof_raw, dict):
            data["profile"] = cfg.sanitize_profile_for_agent(prof_raw, viewport=vp, window_bounds=wb, request=request)
        return web.json_response(data, status=resp.status)


async def api_profile_detail(request: web.Request) -> web.Response:
    sec.check_token(request)
    env_id = cfg.validate_env_id(request.match_info["env_id"])
    session: aiohttp.ClientSession = request.app["session"]
    url = f"{mgr_client._mgr_base(request.app)}/api/agent/profiles/{urllib.parse.quote(env_id, safe='')}"
    async with session.get(
        url,
        headers=mgr_client._mgr_headers(request.app),
        timeout=aiohttp.ClientTimeout(total=10),
    ) as resp:
        raw = await resp.text()
        if resp.status >= 400:
            mgr_client._raise_for_manager_error(resp.status, raw)
        data = json.loads(raw)
        vp, wb = await mgr_client.probe_viewport_for_profile(request.app, data)
        return web.json_response({
            "ok": True,
            "profile": cfg.sanitize_profile_for_agent(data, viewport=vp, window_bounds=wb, request=request),
        }, status=200)


async def api_wait_resume(request: web.Request) -> web.Response:
    sec.check_token(request)
    env_id = cfg.validate_env_id(request.match_info["env_id"])
    seq = request.query.get("seq", "0")
    timeout_s = request.query.get("timeout", "25")
    session: aiohttp.ClientSession = request.app["session"]
    wait_query = {"seq": seq, "timeout": timeout_s}
    status_only = request.query.get("view") == "status"
    if status_only:
        wait_query["view"] = "status"
    qs = urllib.parse.urlencode(wait_query)
    url = f"{mgr_client._mgr_base(request.app)}/api/agent/profiles/{urllib.parse.quote(env_id, safe='')}/wait-resume?{qs}"
    async with session.get(
        url,
        headers=mgr_client._mgr_headers(request.app),
        timeout=aiohttp.ClientTimeout(total=35),
    ) as resp:
        raw = await resp.text()
        if resp.status >= 400:
            mgr_client._raise_for_manager_error(resp.status, raw)
        data = json.loads(raw)
        if status_only:
            # Also keep the response small during a rolling manager upgrade.
            handoff = data.get("handoff") or {}
            data = {
                "ok": bool(data.get("ok")), "env_id": env_id, "stale": bool(data.get("stale")),
                "resolved": bool(data.get("resolved")),
                "handoff": {"state": handoff.get("state"), "seq": handoff.get("seq")},
            }
        elif isinstance(data.get("profile"), dict):
            vp, wb = await mgr_client.probe_viewport_for_profile(request.app, data["profile"])
            data["profile"] = cfg.sanitize_profile_for_agent(data["profile"], viewport=vp, window_bounds=wb, request=request)
        return web.json_response(data, status=200)


async def api_profile_action(request: web.Request) -> web.Response:
    sec.check_token(request)
    env_id = cfg.validate_env_id(request.match_info["env_id"])
    action = request.match_info["action"]
    if action not in cfg.ALLOWED_PROFILE_ACTIONS:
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

    lid_in = sec.extract_lease_id(request, body_in)
    effective_lid = str(body_in.get("lease_id") or lid_in).strip()
    if effective_lid:
        body_in["lease_id"] = effective_lid
    idem_hdr = (request.headers.get("Idempotency-Key") or "").strip()
    extra_hdrs = {"Idempotency-Key": idem_hdr} if idem_hdr else None
    if idem_hdr and action == "claim" and "request_id" not in body_in:
        body_in["request_id"] = idem_hdr

    session: aiohttp.ClientSession = request.app["session"]
    url = f"{mgr_client._mgr_base(request.app)}/api/agent/profiles/{urllib.parse.quote(env_id, safe='')}/{action}"
    async with session.post(
        url,
        json=body_in,
        headers=mgr_client._mgr_headers(request.app, extra_hdrs),
        timeout=aiohttp.ClientTimeout(total=25),
    ) as resp:
        raw = await resp.text()
        if resp.status >= 400:
            mgr_client._raise_for_manager_error(resp.status, raw)
        data = json.loads(raw) if raw else {"ok": True}

    if action == "handoff":
        await mgr_client.close_env_websockets(request.app, env_id, code=4423, reason="ENV_HANDOFF_PENDING")
        request.app["viewport_cache"].pop(env_id, None)
    elif action in ("stop", "restart"):
        await mgr_client.close_env_websockets(request.app, env_id, code=1001, reason="ENV_STOPPED")
        request.app["viewport_cache"].pop(env_id, None)
    elif action == "release" and effective_lid:
        await mgr_client.close_env_websockets(request.app, env_id, code=1000, reason="LEASE_RELEASED", only_lease_id=effective_lid)

    if isinstance(data, dict):
        http_base = cfg.public_http_base(request)
        data["default_cdp_url"] = http_base
        data["pinned_cdp_url"] = f"{http_base}/p/{urllib.parse.quote(env_id, safe='')}"
        out_lid = data.get("lease_id")
        if out_lid:
            leased_http, leased_ws = cfg.build_leased_urls(env_id, str(out_lid), request=request)
            data["leased_cdp_url"] = leased_http
            data["leased_ws_url"] = leased_ws
        if isinstance(data.get("profile"), dict):
            vp, wb = await mgr_client.probe_viewport_for_profile(request.app, data["profile"])
            data["profile"] = cfg.sanitize_profile_for_agent(data["profile"], viewport=vp, window_bounds=wb, request=request)
    return web.json_response(data, status=resp.status)


async def on_startup(app: web.Application) -> None:
    if not app.get("internal_token"):
        app["internal_token"] = cfg.resolve_internal_token()
    if not str(app.get("cdp_token") or "").strip():
        app["cdp_token"] = cfg.resolve_cdp_token()
    if not app.get("gateway_boot_id"):
        app["gateway_boot_id"] = secrets.token_hex(8)
    app["ws_sync_lock"] = asyncio.Lock()
    app["ws_sync_seq"] = 0
    app["session"] = aiohttp.ClientSession(connector=aiohttp.TCPConnector(ttl_dns_cache=3))
    app["active_ws"] = {}
    app["viewport_cache"] = {}
    if not isinstance(app.get("resolved_internal_ips"), set):
        app["resolved_internal_ips"] = set()
    try:
        await sec.refresh_internal_host_ips(app)
    except Exception:
        pass
    app["ws_sync_task"] = asyncio.create_task(mgr_client.ws_sync_loop(app))


async def on_shutdown(app: web.Application) -> None:
    active_map: dict[str, set[cfg.ActiveWSConn]] = app.get("active_ws") or {}
    for eid in list(active_map.keys()):
        await mgr_client.close_env_websockets(app, eid, code=1001, reason="GATEWAY_SHUTDOWN")


async def on_cleanup(app: web.Application) -> None:
    try:
        sync_task = app.get("ws_sync_task")
        if sync_task:
            sync_task.cancel()
            try:
                await sync_task
            except (asyncio.CancelledError, Exception):
                pass
        active_map: dict[str, set[cfg.ActiveWSConn]] = app.get("active_ws") or {}
        for eid in list(active_map.keys()):
            await mgr_client.close_env_websockets(app, eid, code=1001, reason="GATEWAY_SHUTDOWN")
    finally:
        session: aiohttp.ClientSession | None = app.get("session")
        if session is not None and not session.closed:
            await session.close()


def create_app(
    *,
    manager_base: str | None = None,
    internal_token: str | None = None,
    cdp_token: str | None = None,
    cdp_upstream_host: str | None = None,
) -> web.Application:
    tok = cfg.resolve_internal_token(internal_token)
    cdp_tok = cfg.resolve_cdp_token(cdp_token)
    app = web.Application(middlewares=[upstream_error_middleware])
    app["internal_token"] = tok
    app["cdp_token"] = cdp_tok
    app["explicit_cdp_token"] = cdp_tok if cdp_token is not None else None
    app["gateway_boot_id"] = secrets.token_hex(8)
    app["ws_sync_lock"] = asyncio.Lock()
    app["ws_sync_seq"] = 0
    app["resolved_internal_ips"] = set()
    if manager_base:
        app["manager_base"] = manager_base.rstrip("/")
    if cdp_upstream_host:
        norm_cdp_host = cfg._normalize_upstream_host(cdp_upstream_host)
        if norm_cdp_host:
            app["cdp_upstream_host"] = norm_cdp_host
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
    app.router.add_route("*", "/{token}/l/{lease_id}/p/{env_id}", cdp_proxy.proxy_cdp)
    app.router.add_route("*", "/{token}/l/{lease_id}/p/{env_id}/{rest:.*}", cdp_proxy.proxy_cdp)
    app.router.add_route("*", "/{token}/p/{env_id}", cdp_proxy.proxy_cdp)
    app.router.add_route("*", "/{token}/p/{env_id}/{rest:.*}", cdp_proxy.proxy_cdp)
    app.router.add_route("*", "/{token}", cdp_proxy.proxy_cdp)
    app.router.add_route("*", "/{token}/{rest:.*}", cdp_proxy.proxy_cdp)
    return app


def main() -> None:
    try:
        application = create_app()
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr, flush=True)
        sys.exit(1)
    web.run_app(application, host="0.0.0.0", port=cfg.PORT)
