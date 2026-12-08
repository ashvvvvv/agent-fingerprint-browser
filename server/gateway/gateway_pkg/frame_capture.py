"""Lease-scoped server-local burst capture. No raw source frames cross the WAN."""
from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import re
import sys
import time
from urllib.parse import quote

from aiohttp import web

from . import config as cfg
from . import manager_client as mgr
from . import security as sec


def _harness_modules():
    # Docker keeps shared code at /app/mcp; source checkouts use repo/mcp.
    source = next(parent / "mcp" for parent in Path(__file__).resolve().parents if (parent / "mcp").is_dir())
    if str(source) not in sys.path:
        sys.path.insert(0, str(source))
    from fp_harness_pkg import cdp_session, constants, vision_mixin
    return cdp_session, constants, vision_mixin


def _bad_request(message):
    return web.HTTPBadRequest(text=json.dumps({"ok": False, "error_code": "BAD_REQUEST", "error": message}),
                              content_type="application/json")


async def api_frames(request: web.Request) -> web.Response:
    sec.check_token(request)
    env_id = cfg.validate_env_id(request.match_info["env_id"])
    lease_id = sec.extract_lease_id(request)
    if not lease_id:
        raise web.HTTPForbidden(text='{"ok":false,"error_code":"LEASE_REQUIRED"}', content_type="application/json")
    _, _, mode = await mgr.authorize_cdp_target(request.app, env_id, lease_id, write_intent=False)
    if mode != "exclusive":
        raise web.HTTPForbidden(text='{"ok":false,"error_code":"EXCLUSIVE_LEASE_REQUIRED"}', content_type="application/json")
    try:
        body = await request.json()
    except (ValueError, UnicodeError):
        raise _bad_request("Invalid JSON body.")
    if not isinstance(body, dict):
        raise _bad_request("Expected a JSON object.")
    target_id = body.get("target_id")
    if not isinstance(target_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", target_id):
        raise _bad_request("A valid target_id is required.")
    allowed = {"composites", "region", "selector", "iframe_contains", "count", "fps",
               "interval_ms", "grid", "max_dim", "reference_index"}
    if set(body) - allowed - {"target_id"}:
        raise _bad_request("Unknown capture option.")
    options = {key: value for key, value in body.items() if key in allowed}
    # Bound work even when called without the MCP schema validator.
    for key, low, high in (("count", 2, 120), ("max_dim", 0, 4096)):
        value = options.get(key)
        if value is not None and (type(value) is not int or not low <= value <= high):
            raise _bad_request(f"{key} must be between {low} and {high}.")
    if "composites" in options and (not isinstance(options["composites"], list) or
                                   not 1 <= len(options["composites"]) <= 10):
        raise _bad_request("composites must contain 1..10 styles.")

    locks = request.app["capture_locks"]
    lock = locks.setdefault(env_id, asyncio.Lock())
    if lock.locked():
        raise web.HTTPConflict(text='{"ok":false,"error_code":"CAPTURE_BUSY"}', content_type="application/json")
    if request.app["capture_slots"].locked():
        raise web.HTTPTooManyRequests(text='{"ok":false,"error_code":"CAPTURE_BUSY"}', content_type="application/json")
    async with lock, request.app["capture_slots"]:
        job = asyncio.create_task(_run_capture(request, env_id, lease_id, target_id, options))
        request.app["capture_jobs"].add(job)
        async def disconnected():
            while request.transport is not None and not request.transport.is_closing():
                await asyncio.sleep(.1)
        watcher = asyncio.create_task(disconnected())
        try:
            done, _ = await asyncio.wait((job, watcher), return_when=asyncio.FIRST_COMPLETED)
            if job in done:
                return await job
            raise web.HTTPRequestTimeout()
        finally:
            job.cancel()
            watcher.cancel()
            await asyncio.gather(job, watcher, return_exceptions=True)
            request.app["capture_jobs"].discard(job)


async def _run_capture(request, env_id, lease_id, target_id, options):
    session_mod, const, vision_mod = _harness_modules()
    # Connect back through our lease proxy on loopback. Existing WS revocation,
    # handoff, stopped-workspace and presence-sync protections remain in force.
    port = request.transport.get_extra_info("sockname")[1]
    token = cfg._expected_cdp_token_for_request(request)
    root = f"http://127.0.0.1:{port}/{quote(token, safe='')}"
    endpoint = const.GatewayEndpointConfig(root, root.replace("http:", "ws:", 1),
                                         f"http://127.0.0.1:{port}", f"ws://127.0.0.1:{port}", token)
    leased = root + f"/l/{quote(lease_id, safe='')}/p/{quote(env_id, safe='')}"
    http = request.app["session"]
    async with http.get(leased + "/json/version", timeout=15) as response:
        raw = await response.text()
        if response.status >= 400:
            mgr._raise_for_manager_error(response.status, raw)
        version = json.loads(raw)
    browser_path = str(version.get("webSocketDebuggerUrl") or "").split("/devtools/browser/")[-1]
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", browser_path):
        raise web.HTTPBadGateway(text='{"ok":false,"error_code":"CDP_NOT_READY"}', content_type="application/json")
    ws = leased.replace("http:", "ws:", 1) + "/devtools/browser/" + browser_path
    class CaptureSession(session_mod.NativeCDPSession):
        # DOM queries are needed for selector/iframe crops. This is only used
        # behind an exclusive lease; public readonly gateway rules stay intact.
        _READONLY_ALLOWED_METHODS = const.READONLY_WS_ALLOWED_METHODS | {
            "DOM.querySelectorAll", "Page.startScreencast", "Page.stopScreencast", "Page.screencastFrameAck",
        }

        async def ensure_active_page(self):
            if self.active_target_id != target_id or not self.active_session_id:
                raise const.HarnessError("Requested page detached during capture.", "TARGET_CLOSED", 409)

    cdp = CaptureSession(env_id, ws, "readonly", endpoint)

    class Worker(vision_mod.HarnessVisionMixin):
        _prefer_frame_stream = True

        def _op_lock_for(self, _):
            return asyncio.Lock()

        async def _get_exclusive_session(self, _):
            return cdp, None

    started = time.monotonic()
    try:
        async with asyncio.timeout(80):
            await cdp.connect(target_id=target_id)
            text, images, meta = await Worker().frames(env_id, **options, backend="client")
            # Recheck before returning any pixels if lease/handoff changed mid-capture.
            await mgr.authorize_cdp_target(request.app, env_id, lease_id, write_intent=False)
            meta["backend"] = "server"
            meta["server_total_ms"] = round((time.monotonic() - started) * 1000)
            text = text.replace("backend=client", "backend=server")
            text += f"\n[SERVER_TIMING: capture_ms={meta['capture_ms']} | processing_ms={meta['processing_ms']} | total_ms={meta['server_total_ms']}]"
            return web.json_response({"ok": True, "text": text, "meta": meta, "images": [
                {"caption": caption, "data": base64.b64encode(png).decode("ascii")}
                for caption, png in images
            ]}, headers={"Cache-Control": "no-store"})
    except const.HarnessError as exc:
        # Reauthorize first so revoked workspaces report the correct handoff/lease error.
        await mgr.authorize_cdp_target(request.app, env_id, lease_id, write_intent=False)
        return web.json_response({"ok": False, "error_code": exc.error_code,
                                  "error": "Server capture failed." if exc.status != 400 else exc.message},
                                 status=exc.status if 400 <= exc.status <= 599 else 502)
    except (TypeError, ValueError, AttributeError):
        raise _bad_request("Invalid capture options.")
    finally:
        await cdp.close()
