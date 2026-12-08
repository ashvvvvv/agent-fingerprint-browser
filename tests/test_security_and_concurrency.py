#!/usr/bin/env python3
"""
Automated regression test suite for v2.0.1 security, proxy transactions, and concurrency.

Covers all mandatory verification scenarios using deterministic asyncio primitives
(asyncio.Barrier and asyncio.Event) without blind sleep-based race timing:
  1. Admin session authentication, CSRF enforcement, single-use desktop-ticket,
     X-Internal-Token isolation, and redacted /api/health probe (Section 3.4).
  2. Proxy state machine transitions (direct <-> proxy, proxy A -> proxy B hot switch,
     broken config / fixed-port failure automatic rollback to proxy A, unexpected
     sing-box exit detection, concurrent PATCH serialization, atomic validation) (Section 4.7).
  3. All 11 multi-agent Swarm & MCP concurrency race conditions (Section 5.8).
  4. Round-2 targeted race & fail-closed regression tests (T1..T6):
     - T1: apply_immediately=True three failure-compensation rollbacks (direct->B, A->B, Chrome crash/timeout).
     - T2: apply_immediately=True precheck-window new lease race protection (409 ENV_ACTIVE_LEASE).
     - T3: Cold-start >5s sync_ws_presence preservation across acquiring & handshaking phases.
     - T4: ENABLE_NOVNC=false Compose parsing without VNC_PASSWORD requirement.
     - T5: Gateway empty/whitespace CDP_TOKEN startup fail-closed enforcement.
     - T6: Unleased CDP HTTP write mutual exclusion against active implicit WS & concurrent HTTP writes.
  5. Round-3 release finalization regression tests (T7..T8):
     - T7: Stopped workspace + apply_immediately=True validates & saves config without unexpectedly launching Chrome.
     - T8: Gateway sync_ws_presence_once lock serialization, monotonic (boot_id, seq) stale-packet rejection & restart reset.
  6. v2.0.2 Unified SSO forward_auth & in-memory VncAuth credential handoff regression test:
     - /api/auth/verify (WS/non-HTML 401, HTML 302, open-redirect/CRLF defense, authenticated 200).
     - /api/auth/vnc-credential (401 unauth, 403 CSRF, 200 no-store with secret, 404 when VNC disabled).
     - /run/fp-vnc.secret immediate startup unlink & zero child-env leakage.
"""

from __future__ import annotations

import asyncio
import base64
import builtins
import copy
import ctypes
import functools
import importlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any
from unittest import mock
import urllib.parse

import aiohttp
from aiohttp import web
from PIL import Image
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = REPO_ROOT / "server"
GATEWAY_DIR = SERVER_DIR / "gateway"
MCP_DIR = REPO_ROOT / "mcp"

for _p in (str(SERVER_DIR), str(GATEWAY_DIR), str(MCP_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

PROXY_A = "socks5://usera:passa@proxy-a.example.test:1080"
PROXY_B = "socks5://userb:passb@proxy-b.example.test:1081"
PROXY_BAD_CHECK = "socks5://userx:passx@bad-check.example.test:1080"
PROXY_FAIL_FIXED_PORT = "socks5://userf:passf@fail-fixed-port.example.test:1080"


def _async_test(coro_fn: Any) -> Any:
    """Run async coroutine tests cleanly under plain pytest or unittest without pytest-asyncio."""
    @functools.wraps(coro_fn)
    def _runner() -> None:
        asyncio.run(coro_fn())

    return _runner


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _pick_free_relay_offset() -> int:
    """Prefer default +1000 relay offset; fall back cleanly if OS (e.g. Windows WinNAT) excludes 20201..20206."""
    for candidate in (1000, 4000, 5000, 6000, 7000):
        ok = True
        for p in range(19201 + candidate, 19207 + candidate):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                try:
                    s.bind(("127.0.0.1", p))
                except OSError:
                    ok = False
                    break
        if ok:
            return candidate
    return 1000


def _make_blank_png_b64(width: int = 1280, height: int = 860) -> str:
    im = Image.new("RGB", (width, height), (248, 250, 252))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


_BLANK_PNG_B64 = _make_blank_png_b64()


class FakeAsyncProcess:
    """In-process asyncio.subprocess.Process stand-in backed by asyncio.Event."""

    _next_pid = 41000

    def __init__(
        self,
        *,
        on_stop: Any = None,
        initial_returncode: int | None = None,
        stderr_bytes: bytes = b"",
    ) -> None:
        FakeAsyncProcess._next_pid += 1
        self.pid = FakeAsyncProcess._next_pid
        self.returncode: int | None = initial_returncode
        self._exit_event = asyncio.Event()
        self._on_stop = on_stop
        self.stdout = None
        self.stderr = asyncio.StreamReader()
        if stderr_bytes:
            self.stderr.feed_data(stderr_bytes)
        if initial_returncode is not None:
            self.stderr.feed_eof()
            self._exit_event.set()

    async def communicate(self) -> tuple[bytes, bytes]:
        await self.wait()
        data = await self.stderr.read()
        return b"", data

    async def wait(self) -> int:
        await self._exit_event.wait()
        return int(self.returncode or 0)

    def _finish(self, code: int) -> None:
        if self.returncode is None:
            self.returncode = code
            self.stderr.feed_eof()
            if self._on_stop is not None:
                cb = self._on_stop
                self._on_stop = None
                try:
                    res = cb()
                    if asyncio.iscoroutine(res):
                        asyncio.create_task(res)
                except Exception:
                    pass
            self._exit_event.set()

    def terminate(self) -> None:
        self._finish(0)

    def kill(self) -> None:
        self._finish(-9)

    def crash(self, code: int = 2) -> None:
        self._finish(code)


class FakeSingBoxCluster:
    """Deterministic loopback sing-box simulator with real TCP HTTP listeners."""

    def __init__(self, relay_offset: int = 1000) -> None:
        self.relay_offset = relay_offset
        self.listeners: dict[int, asyncio.AbstractServer] = {}
        self.procs_by_port: dict[int, FakeAsyncProcess] = {}
        self.upstream_by_port: dict[int, str] = {}
        self.crashed_servers: set[str] = set()
        self.crash_events: dict[int, asyncio.Event] = {}

    def check_config_sync(self, cfg_path: str) -> tuple[int, bytes]:
        try:
            cfg = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
            outbounds = cfg.get("outbounds") or []
            server = str((outbounds[0] if outbounds else {}).get("server") or "")
        except Exception as exc:
            return 1, f"invalid json: {exc}\n".encode("utf-8")
        if "bad-check" in server:
            return 1, b"FATAL: sing-box check rejected outbound configuration\n"
        return 0, b""

    async def spawn_run(self, cfg_path: str) -> FakeAsyncProcess:
        cfg = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
        listen_port = int(cfg["inbounds"][0]["listen_port"])
        server_host = str(cfg["outbounds"][0].get("server") or "direct")

        # Fixed workspace relay ports are cdp_port (19201..19299) + relay_offset
        is_fixed_relay_port = (19201 + self.relay_offset) <= listen_port <= (19299 + self.relay_offset)
        if "fail-all-ports" in server_host:
            return FakeAsyncProcess(initial_returncode=1, stderr_bytes=b"FATAL: bind failed\n")
        if "fail-fixed-port" in server_host and is_fixed_relay_port:
            return FakeAsyncProcess(initial_returncode=1, stderr_bytes=b"FATAL: fixed relay port failed\n")
        if server_host in self.crashed_servers:
            return FakeAsyncProcess(initial_returncode=2, stderr_bytes=b"FATAL: upstream permanently down\n")

        prev_srv = self.listeners.pop(listen_port, None)
        if prev_srv is not None:
            prev_srv.close()
            try:
                await prev_srv.wait_closed()
            except Exception:
                pass

        async def _handle_proxy_http(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                await asyncio.wait_for(reader.read(2048), timeout=2.0)
                payload = json.dumps({"ip": server_host, "port": listen_port}).encode("utf-8")
                hdr = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/json\r\n"
                    + f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode("ascii")
                )
                writer.write(hdr + payload)
                await writer.drain()
            except Exception:
                pass
            finally:
                writer.close()

        try:
            tcp_srv = await asyncio.start_server(_handle_proxy_http, host="127.0.0.1", port=listen_port)
        except OSError as exc:
            return FakeAsyncProcess(initial_returncode=1, stderr_bytes=f"bind error: {exc}\n".encode("utf-8"))

        self.listeners[listen_port] = tcp_srv
        self.upstream_by_port[listen_port] = server_host

        async def _stop_listener() -> None:
            cur = self.listeners.get(listen_port)
            if cur is tcp_srv:
                self.listeners.pop(listen_port, None)
                self.upstream_by_port.pop(listen_port, None)
            tcp_srv.close()
            try:
                await tcp_srv.wait_closed()
            except Exception:
                pass
            ev = self.crash_events.get(listen_port)
            if ev is not None:
                ev.set()

        proc = FakeAsyncProcess(on_stop=_stop_listener)
        self.procs_by_port[listen_port] = proc
        return proc

    async def shutdown(self) -> None:
        for p in list(self.procs_by_port.values()):
            p.terminate()
        for srv in list(self.listeners.values()):
            srv.close()
            try:
                await srv.wait_closed()
            except Exception:
                pass
        self.listeners.clear()
        self.procs_by_port.clear()


class FakeChromeInstance:
    """Lightweight loopback CDP HTTP + WebSocket server representing one Chromium workspace."""

    def __init__(self, cdp_port: int, cmd_args: list[str], spawned_env: dict[str, str] | None = None) -> None:
        self.cdp_port = cdp_port
        self.cmd_args = list(cmd_args)
        self.spawned_env = dict(spawned_env or {})
        self.proxy_arg = next((a.split("=", 1)[1] for a in cmd_args if a.startswith("--proxy-server=")), "")
        self.url = f"https://app.example.test/workspace/{cdp_port}"
        self.title = f"Workspace {cdp_port}"
        self.buttons: list[dict[str, Any]] = [
            {"bnid": 101, "label": "Primary Action", "bbox": [100, 120, 160, 40]},
            {"bnid": 102, "label": "Secondary Action", "bbox": [300, 120, 160, 40]},
        ]
        self.mutate_labels_on_click = False
        self.click_count = 0
        self.clicked_points: list[tuple[float, float]] = []
        self.action_gate: tuple[asyncio.Event, asyncio.Event] | None = None
        self.http_new_gate: tuple[asyncio.Event, asyncio.Event] | None = None
        self.ws_handshake_gate: tuple[asyncio.Event, asyncio.Event] | None = None
        self.custom_ws_responder: Any = None
        self.new_tab_count = 0
        self.closed_targets: list[str] = []
        self.activated_targets: list[str] = []
        self.enforce_host_header = False
        self.recorded_http_requests: list[tuple[str, str]] = []
        self.recorded_ws_requests: list[tuple[str, str]] = []
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._ws_seq = 0
        self._open_ws: set[web.WebSocketResponse] = set()

    def _record_and_check_host(self, request: web.Request, *, is_ws: bool = False) -> web.Response | None:
        host_val = str(request.headers.get("Host") or "")
        entry = (request.path, host_val)
        if is_ws:
            self.recorded_ws_requests.append(entry)
        else:
            self.recorded_http_requests.append(entry)
        if self.enforce_host_header and host_val != f"127.0.0.1:{self.cdp_port}":
            return web.Response(
                status=500,
                text="Host header is specified and is not an IP address or localhost.",
                content_type="text/plain",
            )
        return None

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/json/version", self._handle_version)
        app.router.add_get("/json/list", self._handle_list)
        app.router.add_get("/json", self._handle_list)
        app.router.add_route("*", "/json/new", self._handle_new)
        app.router.add_route("*", "/json/close/{target_id:.*}", self._handle_close)
        app.router.add_route("*", "/json/activate/{target_id:.*}", self._handle_activate)
        app.router.add_get("/devtools/{tail:.*}", self._handle_ws)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, "127.0.0.1", self.cdp_port)
        await self._site.start()

    async def stop(self) -> None:
        for ws in list(self._open_ws):
            try:
                await ws.close()
            except Exception:
                pass
        self._open_ws.clear()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _handle_version(self, request: web.Request) -> web.Response:
        err = self._record_and_check_host(request)
        if err is not None:
            return err
        return web.json_response({
            "Browser": "Chrome/134.0.0.0",
            "Protocol-Version": "1.3",
            "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.cdp_port}/devtools/browser/fake-{self.cdp_port}",
        })

    async def _handle_list(self, request: web.Request) -> web.Response:
        err = self._record_and_check_host(request)
        if err is not None:
            return err
        return web.json_response([
            {
                "id": "page-1",
                "type": "page",
                "title": self.title,
                "url": self.url,
                "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.cdp_port}/devtools/page/page-1",
            }
        ])

    async def _handle_new(self, request: web.Request) -> web.Response:
        err = self._record_and_check_host(request)
        if err is not None:
            return err
        gate = self.http_new_gate
        if gate is not None:
            entered_ev, release_ev = gate
            entered_ev.set()
            await release_ev.wait()
        self.new_tab_count += 1
        target_u = request.query_string or "about:blank"
        return web.json_response({
            "id": f"page-new-{self.new_tab_count}",
            "type": "page",
            "url": target_u,
            "title": "Check",
            "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.cdp_port}/devtools/page/page-new-{self.new_tab_count}",
        })

    async def _handle_close(self, request: web.Request) -> web.Response:
        err = self._record_and_check_host(request)
        if err is not None:
            return err
        tid = str(request.match_info.get("target_id") or "")
        self.closed_targets.append(tid)
        return web.Response(status=200, text="Target is closing", content_type="text/plain")

    async def _handle_activate(self, request: web.Request) -> web.Response:
        err = self._record_and_check_host(request)
        if err is not None:
            return err
        tid = str(request.match_info.get("target_id") or "")
        self.activated_targets.append(tid)
        return web.Response(status=200, text="Target activated", content_type="text/plain")

    def _build_dom_and_ax(self) -> tuple[dict[str, Any], dict[str, Any]]:
        ax_nodes = [
            {
                "nodeId": "1",
                "ignored": False,
                "role": {"type": "role", "value": "RootWebArea"},
                "name": {"type": "computedString", "value": self.title},
                "backendDOMNodeId": 1,
            }
        ]
        strings = [
            "HTML", "BODY", "MAIN", "SECTION", "DIV", "BUTTON",
            "block", "visible", "1", "auto", "pointer", "id",
        ]

        def _s_idx(val: str) -> int:
            if val not in strings:
                strings.append(val)
            return strings.index(val)

        parent_index = [-1, 0, 1, 2, 3]
        node_names = [_s_idx("HTML"), _s_idx("BODY"), _s_idx("MAIN"), _s_idx("SECTION"), _s_idx("DIV")]
        backend_ids = [1, 2, 3, 4, 5]
        attributes: list[list[int]] = [[], [], [], [], []]
        clickable_indices: list[int] = []

        layout_node_idx = [0, 1, 2, 3, 4]
        layout_bounds = [
            [0, 0, 1280, 860],
            [0, 0, 1280, 860],
            [0, 0, 1280, 860],
            [10, 10, 1200, 800],
            [20, 20, 1100, 700],
        ]
        base_style = [_s_idx("block"), _s_idx("visible"), _s_idx("1"), _s_idx("auto"), _s_idx("auto")]
        btn_style = [_s_idx("block"), _s_idx("visible"), _s_idx("1"), _s_idx("auto"), _s_idx("pointer")]
        layout_styles = [base_style, base_style, base_style, base_style, base_style]
        layout_text = [-1, -1, -1, -1, -1]

        for btn in self.buttons:
            n_pos = len(node_names)
            parent_index.append(4)
            node_names.append(_s_idx("BUTTON"))
            backend_ids.append(int(btn["bnid"]))
            attributes.append([_s_idx("id"), _s_idx(f"btn-{btn['bnid']}")])
            clickable_indices.append(n_pos)

            layout_node_idx.append(n_pos)
            layout_bounds.append(list(btn["bbox"]))
            layout_styles.append(btn_style)
            layout_text.append(_s_idx(str(btn["label"])))

            ax_nodes.append({
                "nodeId": str(btn["bnid"]),
                "ignored": False,
                "role": {"type": "role", "value": "button"},
                "name": {"type": "computedString", "value": str(btn["label"])},
                "value": {"type": "computedString", "value": ""},
                "properties": [],
                "backendDOMNodeId": int(btn["bnid"]),
            })

        snap = {
            "strings": strings,
            "documents": [
                {
                    "documentURL": _s_idx(self.url),
                    "title": _s_idx(self.title),
                    "contentWidth": 1280,
                    "contentHeight": 860,
                    "scrollOffsetX": 0,
                    "scrollOffsetY": 0,
                    "nodes": {
                        "parentIndex": parent_index,
                        "nodeName": node_names,
                        "backendNodeId": backend_ids,
                        "attributes": attributes,
                        "isClickable": {"index": clickable_indices},
                    },
                    "layout": {
                        "nodeIndex": layout_node_idx,
                        "bounds": layout_bounds,
                        "styles": layout_styles,
                        "text": layout_text,
                    },
                }
            ],
        }
        return {"nodes": ax_nodes}, snap

    async def _handle_ws(self, request: web.Request) -> web.StreamResponse:
        err = self._record_and_check_host(request, is_ws=True)
        if err is not None:
            return err
        hs_gate = self.ws_handshake_gate
        if hs_gate is not None:
            entered_ev, release_ev = hs_gate
            entered_ev.set()
            await release_ev.wait()
        ws = web.WebSocketResponse(max_msg_size=0)
        await ws.prepare(request)
        self._open_ws.add(ws)
        self._ws_seq += 1
        conn_id = self._ws_seq
        try:
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    continue
                pkt = json.loads(msg.data)
                if self.custom_ws_responder is not None:
                    handled = await self.custom_ws_responder(ws, pkt)
                    if handled:
                        continue
                req_id = pkt.get("id")
                method = str(pkt.get("method") or "")
                params = pkt.get("params") or {}
                sid = pkt.get("sessionId")
                result: dict[str, Any] = {}

                if method == "Browser.getVersion":
                    result = {"product": "Chrome/134.0.0.0", "userAgent": "Mozilla/5.0"}
                elif method in ("Browser.getWindowForTarget", "Browser.getWindowBounds"):
                    result = {
                        "windowId": 1,
                        "bounds": {"left": 0, "top": 0, "width": 1280, "height": 860, "windowState": "normal"},
                    }
                elif method == "Target.getTargets":
                    result = {
                        "targetInfos": [
                            {
                                "targetId": "page-1",
                                "type": "page",
                                "title": self.title,
                                "url": self.url,
                                "attached": True,
                            }
                        ]
                    }
                elif method == "Target.attachToTarget":
                    new_sid = f"sid-{conn_id}-1"
                    await ws.send_json({
                        "method": "Target.attachedToTarget",
                        "params": {
                            "sessionId": new_sid,
                            "targetInfo": {"targetId": "page-1", "type": "page", "title": self.title, "url": self.url},
                            "waitingForDebugger": False,
                        },
                    })
                    result = {"sessionId": new_sid}
                elif method == "Page.getFrameTree":
                    result = {"frameTree": {"frame": {"id": "main-frame", "url": self.url, "loaderId": "ldr-1"}}}
                elif method == "Page.getLayoutMetrics":
                    result = {
                        "cssVisualViewport": {"clientWidth": 1280, "clientHeight": 860, "pageX": 0, "pageY": 0},
                        "visualViewport": {"clientWidth": 1280, "clientHeight": 860},
                    }
                elif method in ("Accessibility.getFullAXTree", "DOMSnapshot.captureSnapshot"):
                    ax_data, snap_data = self._build_dom_and_ax()
                    result = ax_data if method == "Accessibility.getFullAXTree" else snap_data
                elif method == "DOM.getNodeForLocation":
                    x = float(params.get("x") or 0)
                    y = float(params.get("y") or 0)
                    hit = 5
                    for btn in self.buttons:
                        bx, by, bw, bh = btn["bbox"]
                        if bx <= x <= bx + bw and by <= y <= by + bh:
                            hit = int(btn["bnid"])
                            break
                    result = {"backendNodeId": hit, "nodeId": hit}
                elif method == "DOM.getContentQuads":
                    bnid = int(params.get("backendNodeId") or 0)
                    found = next((b for b in self.buttons if int(b["bnid"]) == bnid), None)
                    if found is None:
                        resp_err: dict[str, Any] = {
                            "id": req_id,
                            "error": {"code": -32000, "message": "No node with given id found"},
                        }
                        if sid:
                            resp_err["sessionId"] = sid
                        await ws.send_json(resp_err)
                        continue
                    bx, by, bw, bh = found["bbox"]
                    result = {"quads": [[bx, by, bx + bw, by, bx + bw, by + bh, bx, by + bh]]}
                elif method == "Page.captureScreenshot":
                    result = {"data": _BLANK_PNG_B64}
                elif method == "Page.navigate":
                    self.url = str(params.get("url") or self.url)
                    result = {"frameId": "main-frame", "loaderId": f"ldr-{conn_id}"}
                elif method == "Input.dispatchMouseEvent":
                    if params.get("type") == "mousePressed":
                        gate = self.action_gate
                        if gate is not None:
                            entered_ev, release_ev = gate
                            entered_ev.set()
                            await release_ev.wait()
                        self.click_count += 1
                        self.clicked_points.append((float(params.get("x") or 0), float(params.get("y") or 0)))
                        if self.mutate_labels_on_click:
                            # Shift button positions/labels on every click to test RefTable consistency
                            shift = (self.click_count % 3) * 45
                            self.buttons = [
                                {"bnid": 200 + self.click_count * 2, "label": f"StepA-{self.click_count}", "bbox": [100 + shift, 180, 150, 40]},
                                {"bnid": 201 + self.click_count * 2, "label": f"StepB-{self.click_count}", "bbox": [320 + shift, 180, 150, 40]},
                            ]
                    result = {}
                else:
                    result = {}

                reply: dict[str, Any] = {"id": req_id, "result": result}
                if sid:
                    reply["sessionId"] = sid
                await ws.send_json(reply)
        finally:
            self._open_ws.discard(ws)
        return ws


class ClusterTestEnv:
    """Full end-to-end in-process cluster: fp_manager + fp-gateway + FakeSingBox + FakeChrome + MCP Harness."""

    def __init__(self, *, vnc_secret_file_content: str | None = None) -> None:
        self.tmp_obj = tempfile.TemporaryDirectory(prefix="fp_v201_test_")
        self.tmp_dir = Path(self.tmp_obj.name)
        self.vnc_secret_file_content = vnc_secret_file_content
        self.vnc_secret_path = self.tmp_dir / "fp-vnc.secret"
        self.mgr_port = _free_tcp_port()
        self.gw_port = _free_tcp_port()
        self.admin_password = "Admin_" + secrets.token_hex(12)
        self.internal_token = "int_" + secrets.token_hex(24)
        self.cdp_token = "cdp_" + secrets.token_hex(18)

        self.mgr_base = f"http://127.0.0.1:{self.mgr_port}"
        self.gw_origin = f"http://127.0.0.1:{self.gw_port}"
        self.gw_cdp_base = f"{self.gw_origin}/{self.cdp_token}"
        self.relay_offset = _pick_free_relay_offset()

        self.singbox = FakeSingBoxCluster(relay_offset=self.relay_offset)
        self.chromes: dict[int, FakeChromeInstance] = {}
        self.chrome_procs: dict[int, FakeAsyncProcess] = {}
        self.fail_next_chrome_mode: str | None = None
        self.next_chrome_ws_handshake_gate: tuple[asyncio.Event, asyncio.Event] | None = None

        self._patches: list[Any] = []
        self.fp_manager: Any = None
        self.gateway_app_mod: Any = None
        self.harness_mod: Any = None

        self.mgr: Any = None
        self.mgr_http_srv: Any = None
        self.mgr_tcp_server: asyncio.AbstractServer | None = None
        self.gw_app: web.Application | None = None
        self.gw_runner: web.AppRunner | None = None
        self.gw_site: web.TCPSite | None = None

    async def __aenter__(self) -> "ClusterTestEnv":
        env_overrides = {
            "ADMIN_PASSWORD": self.admin_password,
            "MANAGER_INTERNAL_TOKEN": self.internal_token,
            "CDP_TOKEN": self.cdp_token,
            "FP_MANAGER_HOST": "127.0.0.1",
            "FP_MANAGER_PORT": str(self.mgr_port),
            "MANAGER_BASE": self.mgr_base,
            "PORT": str(self.gw_port),
            "PUBLIC_GATEWAY_URL": self.gw_origin,
            "PUBLIC_WS_BASE": f"ws://127.0.0.1:{self.gw_port}",
            "FP_BROWSER_CDP_URL": self.gw_cdp_base,
            "FP_RELAY_PORT_OFFSET": str(self.relay_offset),
            "COOKIE_SECURE": "false",
        }
        env_patch = mock.patch.dict(os.environ, env_overrides, clear=False)
        env_patch.start()
        self._patches.append(env_patch)

        # Safe os.chmod wrapper on Windows when an integer file descriptor is passed
        orig_chmod = os.chmod

        def _safe_chmod(target: Any, mode: int, *args: Any, **kwargs: Any) -> None:
            if isinstance(target, int) and os.chmod not in os.supports_fd:
                return
            try:
                orig_chmod(target, mode, *args, **kwargs)
            except (NotImplementedError, PermissionError):
                pass

        chmod_patch = mock.patch("os.chmod", side_effect=_safe_chmod)
        chmod_patch.start()
        self._patches.append(chmod_patch)

        # Redirect /tmp/chrome-*.log and /run/fp-internal.token opens into isolated tmp_dir
        orig_open = builtins.open
        tmp_root = self.tmp_dir

        def _redirect_open(file: Any, *args: Any, **kwargs: Any) -> Any:
            s = str(file).replace("\\", "/")
            if s.startswith("/tmp/chrome-") or s == "/run/fp-internal.token":
                redirected = tmp_root / Path(s).name
                redirected.parent.mkdir(parents=True, exist_ok=True)
                return orig_open(redirected, *args, **kwargs)
            return orig_open(file, *args, **kwargs)

        open_patch = mock.patch("builtins.open", side_effect=_redirect_open)
        open_patch.start()
        self._patches.append(open_patch)

        import fp_manager as fpm
        import app as gw_mod
        import fp_harness_core as fph

        self.fp_manager = importlib.reload(fpm)
        self.gateway_app_mod = importlib.reload(gw_mod)
        self.harness_mod = importlib.reload(fph)

        # Point fp_manager filesystem constants into isolated tmp_dir
        profile_root = self.tmp_dir / "profile"
        mgr_dir = profile_root / "_fp_manager"
        envs_dir = mgr_dir / "envs"
        sb_dir = self.tmp_dir / "sb_tmp"
        sb_dir.mkdir(parents=True, exist_ok=True)

        self.fp_manager.PROFILE_ROOT = profile_root
        self.fp_manager.MANAGER_DIR = mgr_dir
        self.fp_manager.ENVS_DIR = envs_dir
        self.fp_manager.PROFILES_FILE = mgr_dir / "profiles.json"
        self.fp_manager.SINGBOX_TMP_DIR = sb_dir
        self.fp_manager.DECOR_BIN = str(self.tmp_dir / "nonexistent_decor.py")
        if hasattr(self.fp_manager, "INTERNAL_TOKEN_PATH"):
            self.fp_manager.INTERNAL_TOKEN_PATH = self.tmp_dir / "fp-internal.token"
        if hasattr(self.fp_manager, "INTERNAL_TOKEN_FILE"):
            self.fp_manager.INTERNAL_TOKEN_FILE = self.tmp_dir / "fp-internal.token"
        if hasattr(self.fp_manager, "VNC_SECRET_FILE"):
            self.fp_manager.VNC_SECRET_FILE = self.vnc_secret_path
        if self.vnc_secret_file_content is not None:
            self.vnc_secret_path.write_text(self.vnc_secret_file_content, encoding="utf-8")

        # Patch X11 window operations for headless cross-platform test execution
        p_x11 = mock.patch.object(self.fp_manager, "_x11_sync_handoff_sync", return_value=True)
        p_x11.start()
        self._patches.append(p_x11)

        # Patch subprocess.run and asyncio.create_subprocess_exec for fake Chrome & sing-box
        orig_subproc_run = subprocess.run
        singbox_bin = self.fp_manager.SINGBOX_BIN
        chrome_bin = self.fp_manager.CHROME_BIN

        def _fake_subprocess_run(cmd: Any, *args: Any, **kwargs: Any) -> subprocess.CompletedProcess:
            if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]) == str(singbox_bin):
                if len(cmd) >= 4 and cmd[1] == "check" and cmd[2] == "-c":
                    rc, err_b = self.singbox.check_config_sync(str(cmd[3]))
                    if kwargs.get("text"):
                        return subprocess.CompletedProcess(cmd, rc, "", err_b.decode("utf-8", "replace"))
                    return subprocess.CompletedProcess(cmd, rc, b"", err_b)
            if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]) in ("xdotool", "xprop"):
                return subprocess.CompletedProcess(cmd, 0, "" if kwargs.get("text") else b"", "" if kwargs.get("text") else b"")
            return orig_subproc_run(cmd, *args, **kwargs)

        p_srun = mock.patch("subprocess.run", side_effect=_fake_subprocess_run)
        p_srun.start()
        self._patches.append(p_srun)

        orig_create_subproc = asyncio.create_subprocess_exec

        async def _fake_create_subproc(program: Any, *args: Any, **kwargs: Any) -> Any:
            prog_s = str(program)
            str_args = [str(a) for a in args]
            if prog_s == str(singbox_bin):
                if len(str_args) >= 3 and str_args[0] == "check" and str_args[1] == "-c":
                    rc, err_b = self.singbox.check_config_sync(str_args[2])
                    return FakeAsyncProcess(initial_returncode=rc, stderr_bytes=err_b)
                if len(str_args) >= 3 and str_args[0] == "run" and str_args[1] == "-c":
                    return await self.singbox.spawn_run(str_args[2])
            if prog_s == str(chrome_bin):
                port_arg = next(a.split("=", 1)[1] for a in str_args if a.startswith("--remote-debugging-port="))
                cdp_port = int(port_arg)
                prev_inst = self.chromes.pop(cdp_port, None)
                if prev_inst is not None:
                    await prev_inst.stop()
                fail_mode = self.fail_next_chrome_mode
                if fail_mode is not None:
                    self.fail_next_chrome_mode = None
                    if fail_mode == "exit":
                        proc = FakeAsyncProcess(
                            initial_returncode=1,
                            stderr_bytes=b"Simulated Chromium immediate startup crash\n",
                        )
                        self.chrome_procs[cdp_port] = proc
                        return proc
                    if fail_mode == "unready":
                        proc = FakeAsyncProcess()
                        self.chrome_procs[cdp_port] = proc
                        return proc
                inst = FakeChromeInstance(cdp_port, str_args, spawned_env=kwargs.get("env"))
                if self.next_chrome_ws_handshake_gate is not None:
                    inst.ws_handshake_gate = self.next_chrome_ws_handshake_gate
                    self.next_chrome_ws_handshake_gate = None
                await inst.start()
                self.chromes[cdp_port] = inst

                async def _stop_chrome() -> None:
                    cur = self.chromes.get(cdp_port)
                    if cur is inst:
                        self.chromes.pop(cdp_port, None)
                    await inst.stop()

                proc = FakeAsyncProcess(on_stop=_stop_chrome)
                self.chrome_procs[cdp_port] = proc
                return proc
            return await orig_create_subproc(program, *args, **kwargs)

        p_asub = mock.patch("asyncio.create_subprocess_exec", side_effect=_fake_create_subproc)
        p_asub.start()
        self._patches.append(p_asub)

        # Speed up client backoff delays in unit tests while preserving exact retry count & logic
        self.harness_mod.BACKOFF_DELAYS = (0.02, 0.04, 0.06)

        # Start real FingerprintManager + AsyncHTTPServer
        self.mgr = self.fp_manager.FingerprintManager()
        self.mgr.load_or_init_state()
        self.mgr_http_srv = self.fp_manager.AsyncHTTPServer(self.mgr)
        self.mgr_tcp_server = await asyncio.start_server(
            self.mgr_http_srv.handle, host="127.0.0.1", port=self.mgr_port
        )

        # Start real fp-gateway aiohttp application
        self.gw_app = self.gateway_app_mod.create_app()
        self.gw_runner = web.AppRunner(self.gw_app)
        await self.gw_runner.setup()
        self.gw_site = web.TCPSite(self.gw_runner, "127.0.0.1", self.gw_port)
        await self.gw_site.start()

        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.gw_runner is not None:
            await self.gw_runner.cleanup()
        if self.mgr_tcp_server is not None:
            self.mgr_tcp_server.close()
            await self.mgr_tcp_server.wait_closed()
        if self.mgr is not None:
            await self.mgr.shutdown_all()
        for inst in list(self.chromes.values()):
            await inst.stop()
        self.chromes.clear()
        await self.singbox.shutdown()
        for p in reversed(self._patches):
            p.stop()
        self._patches.clear()
        self.tmp_obj.cleanup()

    async def admin_login(self, session: aiohttp.ClientSession, extra_headers: dict[str, str] | None = None) -> str:
        async with session.post(
            f"{self.mgr_base}/api/auth/login",
            json={"password": self.admin_password},
            headers=extra_headers or {},
        ) as resp:
            assert resp.status == 200, f"Admin login failed: {resp.status} {await resp.text()}"
            data = await resp.json()
            csrf = str(data.get("csrf_token") or "")
            assert csrf, f"Missing csrf_token in login response: {data}"
            return csrf

    def new_harness(self, owner: str = "worker-test") -> Any:
        return self.harness_mod.BrowserHarnessCore(default_owner=owner)


# ===========================================================================
# 1. Section 3.4 — Admin Session Auth, CSRF, Desktop Ticket & Internal Token
# ===========================================================================


@_async_test
async def test_server_frames_preserves_lease_mapping_and_rejects_unauthorized_work() -> None:
    async with ClusterTestEnv() as env:
        harness = env.new_harness("frame-worker")
        try:
            await harness.claim_env("env-01", purpose="frame-test", ttl_sec=120)
            text, images, meta = await harness.frames("env-01", count=3, fps=60, backend="server", max_dim=0)
            assert len(images) == 2 and meta["captured"] == 3
            assert meta["backend"] == "server" and "backend=server" in text
            assert meta["requested_fps"] == 60
            assert meta["actual_fps"] > 0 and meta["roundtrip_ms"] >= meta["span_ms"]
            # A real per-session selector roundtrip must remain available to the
            # restricted capture worker without expanding public readonly rules.
            from PIL import Image
            from fp_harness_pkg import vision
            import base64
            chrome = next(iter(env.chromes.values()))
            async def selector_responder(ws, packet):
                method = packet.get("method")
                payload = {
                    "DOM.getDocument": {"root": {"nodeId": 1}},
                    "DOM.querySelectorAll": {"nodeIds": [2]},
                    "DOM.getBoxModel": {"model": {"border": [40, 80, 680, 80, 680, 440, 40, 440]}},
                    "DOM.describeNode": {"node": {"nodeName": "DIV", "attributes": ["id", "scene"]}},
                    "Page.captureScreenshot": {"data": base64.b64encode(vision.encode_png(Image.new("RGB", (640, 480)))).decode()},
                }.get(method)
                if payload is None:
                    return False
                response = {"id": packet["id"], "result": payload}
                if packet.get("sessionId"):
                    response["sessionId"] = packet["sessionId"]
                await ws.send_json(response)
                return True
            chrome.custom_ws_responder = selector_responder
            try:
                _, cropped, crop_meta = await harness.frames("env-01", selector="#scene", count=2, backend="server")
                assert len(cropped) == 2 and crop_meta["region_css"] is not None
            finally:
                chrome.custom_ws_responder = None
            session = harness._sessions["env-01"]
            assert [session.sent_img_w, session.sent_img_h] == crop_meta["full_frame_image_px"]
            assert "env-01" in env.mgr.exclusive_leases, "Worker disconnect must not release the client's lease"
            lease = harness._leases[("env-01", "exclusive")]
            url = lease.leased_http_base + "/frames"
            async with aiohttp.ClientSession() as client:
                async with client.post(url, json={"target_id": "unknown", "count": 2}) as response:
                    assert response.status == 400
                async with client.post(url, json={"target_id": session.active_target_id, "count": 121}) as response:
                    assert response.status == 400
                async with client.post(url, json={"target_id": session.active_target_id, "count": 2, "fps": 61}) as response:
                    assert response.status == 400
                async with client.post(env.gw_cdp_base + "/l/invalid/p/env-01/frames", json={"target_id": "unknown"}) as response:
                    assert response.status in (403, 423)
                readonly, _ = await harness._claim_lease_record("env-01", mode="readonly")
                async with client.post(readonly.leased_http_base + "/frames", json={"target_id": session.active_target_id}) as response:
                    assert response.status == 403
        finally:
            await harness.shutdown()


@_async_test
async def test_server_frames_cancels_disconnected_clients_and_serializes_workspace() -> None:
    async with ClusterTestEnv() as env:
        from gateway_pkg import frame_capture
        harness = env.new_harness("frame-cancel")
        try:
            await harness.claim_env("env-01", purpose="frame-cancel-test", ttl_sec=120)
            cdp, lease = await harness._get_exclusive_session("env-01")
            entered, cleaned = asyncio.Event(), asyncio.Event()
            async def hold(*args):
                entered.set()
                try:
                    await asyncio.Future()
                finally:
                    cleaned.set()
            async with aiohttp.ClientSession() as client:
                async def start():
                    async with client.post(lease.leased_http_base + "/frames", json={"target_id": cdp.active_target_id}) as response:
                        await response.read()
                with mock.patch.object(frame_capture, "_run_capture", side_effect=hold):
                    task = asyncio.create_task(start())
                    await asyncio.wait_for(entered.wait(), 3)
                    async with client.post(lease.leased_http_base + "/frames", json={"target_id": cdp.active_target_id}) as response:
                        assert response.status == 409
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    await asyncio.wait_for(cleaned.wait(), 3)
            assert not env.gw_app["capture_locks"]["env-01"].locked()
        finally:
            await harness.shutdown()


@_async_test
async def test_frame_client_does_not_retry_or_fallback_on_permission_errors() -> None:
    async with ClusterTestEnv() as env:
        harness = env.new_harness("frame-fallback")
        try:
            await harness.claim_env("env-01", purpose="frame-test", ttl_sec=120)
            cdp, lease = await harness._get_exclusive_session("env-01")
            original = harness._http.request_json
            seen = []
            async def unavailable(method, url, **kwargs):
                if url.endswith("/frames"):
                    seen.append(kwargs)
                    return 404, {}
                return await original(method, url, **kwargs)
            with mock.patch.object(harness._http, "request_json", side_effect=unavailable):
                _, _, meta = await harness.frames("env-01", count=2, fps=30)
            assert meta["backend"] == "client" and len(seen) == 1 and seen[0]["retries"] == 0
            async def forbidden(*args, **kwargs):
                return 403, {"error_code": "FORBIDDEN", "error": "Denied"}
            with mock.patch.object(harness._http, "request_json", side_effect=forbidden):
                with pytest.raises(env.harness_mod.HarnessError):
                    await harness._server_frames(cdp, lease, {"count": 2})
        finally:
            await harness.shutdown()

@_async_test
async def test_3_4_admin_and_internal_authentication_matrix() -> None:
    async with ClusterTestEnv() as env:
        # 1) Unauthenticated requests to admin endpoints MUST return 401 (even with spoofed X-Forwarded-For)
        spoof_hdrs = {"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1"}
        async with aiohttp.ClientSession() as anon:
            unauth_checks = [
                ("GET", "/api/profiles", None),
                ("POST", "/api/profiles", {"name": "unauth"}),
                ("GET", "/api/profiles/env-01", None),
                ("PATCH", "/api/profiles/env-01", {"notes": "unauth"}),
                ("DELETE", "/api/profiles/env-02", None),
                ("POST", "/api/profiles/env-01/force-release", {}),
                ("POST", "/api/profiles/env-01/start", {}),
                ("POST", "/api/test-proxy", {"proxy": PROXY_A}),
            ]
            for method, path, body in unauth_checks:
                async with anon.request(method, f"{env.mgr_base}{path}", json=body, headers=spoof_hdrs) as r:
                    assert r.status == 401, f"Expected 401 for unauthenticated {method} {path}, got {r.status}"

            # Wrong admin password -> 401
            async with anon.post(f"{env.mgr_base}/api/auth/login", json={"password": "wrong-password"}) as r:
                assert r.status == 401
                err_txt = await r.text()
                assert env.admin_password not in err_txt

            # /api/health unauthenticated -> 200 and zero workspace/sensitive fields
            async with anon.get(f"{env.mgr_base}/api/health") as r:
                assert r.status == 200
                hdata = await r.json()
                assert hdata.get("ok") is True
                for forbidden_key in ("profiles", "total", "running", "agent_active_id", "agent_authorized", "public_gateway_url"):
                    assert forbidden_key not in hdata, f"/api/health leaked field {forbidden_key}: {hdata}"

            # 2) Missing or wrong X-Internal-Token on /api/agent/*, /api/internal/*, /api/taskbar -> 401
            internal_checks = [
                ("GET", "/api/agent/profiles", None),
                ("POST", "/api/agent/profiles/claim", {"owner": "x"}),
                ("POST", "/api/agent/authorize-cdp", {"env_id": "env-01"}),
                ("POST", "/api/internal/ws-sync", {"connections": {}}),
                ("POST", "/api/internal/desktop-ticket", {}),
                ("GET", "/api/taskbar", None),
            ]
            for hdr_variant in ({}, {"X-Internal-Token": "wrong-token-value"}, spoof_hdrs):
                for method, path, body in internal_checks:
                    async with anon.request(method, f"{env.mgr_base}{path}", json=body, headers=hdr_variant) as r:
                        assert r.status == 401, f"Expected 401 on {method} {path} with headers={hdr_variant}, got {r.status}"

            # With valid X-Internal-Token -> taskbar & gateway endpoints work normally
            int_hdr = {"X-Internal-Token": env.internal_token}
            async with anon.get(f"{env.mgr_base}/api/taskbar", headers=int_hdr) as r:
                assert r.status == 200
            async with anon.get(f"{env.gw_cdp_base}/profiles") as r:
                assert r.status == 200
                gw_profs = await r.json()
                assert gw_profs["ok"] is True
                assert gw_profs["authorized_count"] >= 1

        # 3) Admin login Cookie attributes + CSRF enforcement
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as admin_sess:
            # Verify Secure flag when behind HTTPS reverse proxy
            async with admin_sess.post(
                f"{env.mgr_base}/api/auth/login",
                json={"password": env.admin_password},
                headers={"X-Forwarded-Proto": "https"},
            ) as r_sec:
                assert r_sec.status == 200
                set_cookie_sec = r_sec.headers.get("Set-Cookie", "")
                assert "HttpOnly" in set_cookie_sec
                assert "SameSite=Strict" in set_cookie_sec
                assert "Secure" in set_cookie_sec

        jar_http = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar_http) as admin_sess:
            csrf = await env.admin_login(admin_sess)

            # Authenticated GET works
            async with admin_sess.get(f"{env.mgr_base}/api/profiles") as r:
                assert r.status == 200

            # Authenticated write WITHOUT X-CSRF-Token or WITH wrong X-CSRF-Token -> 403
            write_checks = [
                ("POST", "/api/profiles", {"name": "csrf-test"}),
                ("PATCH", "/api/profiles/env-01", {"notes": "csrf-test"}),
                ("DELETE", "/api/profiles/env-03", None),
                ("POST", "/api/profiles/env-01/force-release", {}),
                ("POST", "/api/test-proxy", {"proxy": PROXY_A}),
            ]
            for bad_csrf_hdr in ({}, {"X-CSRF-Token": "invalid-csrf-token"}):
                for method, path, body in write_checks:
                    async with admin_sess.request(method, f"{env.mgr_base}{path}", json=body, headers=bad_csrf_hdr) as r:
                        assert r.status == 403, f"Expected 403 for {method} {path} with {bad_csrf_hdr}, got {r.status}"

            # Authenticated write WITH valid Cookie + X-CSRF-Token -> succeeds!
            csrf_hdr = {"X-CSRF-Token": csrf}
            async with admin_sess.post(f"{env.mgr_base}/api/profiles", json={"id": "env-04", "name": "CreatedOK"}, headers=csrf_hdr) as r:
                assert r.status in (200, 201)
            async with admin_sess.patch(f"{env.mgr_base}/api/profiles/env-04", json={"notes": "UpdatedOK"}, headers=csrf_hdr) as r:
                assert r.status == 200
            async with admin_sess.post(f"{env.mgr_base}/api/test-proxy", json={"proxy": PROXY_A}, headers=csrf_hdr) as r:
                assert r.status == 200
                tp_data = await r.json()
                assert tp_data.get("ok") is True
            async with admin_sess.delete(f"{env.mgr_base}/api/profiles/env-04", headers=csrf_hdr) as r:
                assert r.status == 200

            # Logout invalidates session
            async with admin_sess.post(f"{env.mgr_base}/api/auth/logout", json={}, headers=csrf_hdr) as r:
                assert r.status == 200
            async with admin_sess.get(f"{env.mgr_base}/api/profiles") as r:
                assert r.status == 401

        # 4) Desktop one-time ticket exchange -> 302 login + replay fails
        async with aiohttp.ClientSession() as int_sess:
            async with int_sess.post(
                f"{env.mgr_base}/api/internal/desktop-ticket",
                headers={"X-Internal-Token": env.internal_token},
            ) as r_tkt:
                assert r_tkt.status == 200
                raw_tkt = (await r_tkt.text()).strip()
                if raw_tkt.startswith("{"):
                    ticket = str(json.loads(raw_tkt).get("ticket") or "")
                else:
                    ticket = raw_tkt
                assert ticket, f"Empty desktop ticket: {raw_tkt!r}"

        desk_jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=desk_jar) as desk_sess:
            async with desk_sess.get(
                f"{env.mgr_base}/auth/desktop-bootstrap?ticket={ticket}",
                allow_redirects=False,
            ) as r_boot1:
                assert r_boot1.status == 302
                assert "fp_admin_session=" in r_boot1.headers.get("Set-Cookie", "")

            # Session established by ticket works on admin API
            async with desk_sess.get(f"{env.mgr_base}/api/profiles") as r_p:
                assert r_p.status == 200

            # Replay exact same ticket in a second session -> MUST fail!
        replay_jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=replay_jar) as replay_sess:
            async with replay_sess.get(
                f"{env.mgr_base}/auth/desktop-bootstrap?ticket={ticket}",
                allow_redirects=False,
            ) as r_boot2:
                assert r_boot2.status in (400, 401, 403), f"Expected replay rejection, got {r_boot2.status}"
                assert "fp_admin_session=" not in r_boot2.headers.get("Set-Cookie", "")


@_async_test
async def test_3_4_fail_closed_defaults_token_file_and_child_env_scrubbing() -> None:
    async with ClusterTestEnv() as env:
        # 1) When ADMIN_PASSWORD is empty/unset, login MUST fail-closed for any password (including "")
        with mock.patch.dict(os.environ, {"ADMIN_PASSWORD": ""}, clear=False):
            assert env.mgr.verify_admin_password("") is False
            assert env.mgr.verify_admin_password(env.admin_password) is False
            async with aiohttp.ClientSession() as anon:
                for cand in ("", "admin", env.admin_password):
                    async with anon.post(f"{env.mgr_base}/api/auth/login", json={"password": cand}) as r:
                        assert r.status == 401

        # 2) Gateway resolve_internal_token MUST fail-closed when both env var and token file are absent
        missing_file = env.tmp_dir / "missing-internal.token"
        with mock.patch.dict(os.environ, {"MANAGER_INTERNAL_TOKEN": ""}, clear=False), mock.patch.object(
            env.gateway_app_mod, "INTERNAL_TOKEN_FILE", missing_file
        ):
            with pytest.raises(RuntimeError):
                env.gateway_app_mod.resolve_internal_token()

        # 3) Token file fallback (/run/fp-internal.token) contract between fp_manager and gateway
        shared_tok_file = env.tmp_dir / "shared-fp-internal.token"
        with mock.patch.dict(os.environ, {"MANAGER_INTERNAL_TOKEN": ""}, clear=False), mock.patch.object(
            env.fp_manager, "INTERNAL_TOKEN_FILE", shared_tok_file
        ), mock.patch.object(env.gateway_app_mod, "INTERNAL_TOKEN_FILE", shared_tok_file):
            gen_tok = env.fp_manager.load_or_init_internal_token()
            assert len(gen_tok) == 64
            assert shared_tok_file.read_text(encoding="utf-8").strip() == gen_tok
            assert env.gateway_app_mod.resolve_internal_token() == gen_tok

        # 4) /api/internal/decor-state requires X-Internal-Token and returns sanitized decor snapshot
        async with aiohttp.ClientSession() as sess:
            async with sess.get(f"{env.mgr_base}/api/internal/decor-state") as r_unauth:
                assert r_unauth.status == 401
            async with sess.get(
                f"{env.mgr_base}/api/internal/decor-state",
                headers={"X-Internal-Token": env.internal_token},
            ) as r_dec:
                assert r_dec.status == 200
                dec_data = await r_dec.json()
                assert "profiles" in dec_data

        # 5) Child Chrome workspace processes must NOT inherit server credentials in env
        await env.mgr.start_profile("env-01", focus_window=False)
        spawned_env = env.chromes[19201].spawned_env
        for secret_key in ("ADMIN_PASSWORD", "MANAGER_INTERNAL_TOKEN", "CDP_TOKEN", "VNC_PASSWORD", "RDP_PASSWORD"):
            assert secret_key not in spawned_env, f"Browser child process leaked {secret_key} in environment!"


# ===========================================================================
# 2. Section 4.7 — Proxy State Machine, Rollback, Crash & Atomic Validation
# ===========================================================================

@_async_test
async def test_4_7_proxy_state_machine_rollback_and_atomic_patch() -> None:
    async with ClusterTestEnv() as env:
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as admin:
            csrf = await env.admin_login(admin)
            hdr = {"X-CSRF-Token": csrf}

            # --- 1) Direct -> Proxy while running: marks needs_restart=True, does NOT lie that proxy is applied ---
            async with admin.post(f"{env.mgr_base}/api/profiles/env-01/start", json={}, headers=hdr) as r:
                assert r.status == 200
            assert env.chromes[19201].proxy_arg == ""

            async with admin.patch(f"{env.mgr_base}/api/profiles/env-01", json={"proxy": PROXY_A}, headers=hdr) as r:
                assert r.status == 200
                p1 = (await r.json())["profile"]
                assert p1["running"] is True
                assert p1["needs_restart"] is True
                assert p1.get("proxy_apply_status") != "applied", f"Direct Chrome must not claim proxy applied: {p1}"

            # --- 2) Proxy -> Direct while running: keeps old sing-box relay alive (no disconnect!) + needs_restart=True ---
            async with admin.patch(f"{env.mgr_base}/api/profiles/env-02", json={"proxy": PROXY_A}, headers=hdr) as r:
                assert r.status == 200
            async with admin.post(f"{env.mgr_base}/api/profiles/env-02/start", json={}, headers=hdr) as r:
                assert r.status == 200

            relay_port_02 = 19202 + env.relay_offset
            assert env.chromes[19202].proxy_arg == f"http://127.0.0.1:{relay_port_02}"
            assert env.singbox.upstream_by_port.get(relay_port_02) == "proxy-a.example.test"

            async with admin.get(f"{env.mgr_base}/api/profiles/env-02") as r:
                p2_init = await r.json()
                assert p2_init["needs_restart"] is False
                assert p2_init.get("proxy_apply_status") == "applied"

            # Switch env-02 from PROXY_A -> Direct ("") while browser is running
            async with admin.patch(f"{env.mgr_base}/api/profiles/env-02", json={"proxy": ""}, headers=hdr) as r:
                assert r.status == 200
                p2_to_dir = (await r.json())["profile"]
                assert p2_to_dir["running"] is True
                assert p2_to_dir["needs_restart"] is True
                assert p2_to_dir.get("proxy_apply_status") == "pending_restart"

            # Crucial check: old relay on relay_port_02 MUST still be listening so running Chrome does not lose network!
            assert relay_port_02 in env.singbox.listeners, "Old sing-box relay was killed while Chrome still uses --proxy-server!"
            reader, writer = await asyncio.open_connection("127.0.0.1", relay_port_02)
            writer.close()
            await writer.wait_closed()

            # Restart env-02 with PROXY_A so we can test hot-switch A -> B and A -> broken rollback
            async with admin.patch(f"{env.mgr_base}/api/profiles/env-02", json={"proxy": PROXY_A}, headers=hdr) as r:
                assert r.status == 200
            async with admin.post(f"{env.mgr_base}/api/profiles/env-02/restart", json={}, headers=hdr) as r:
                assert r.status == 200
            pid_before_switch = env.mgr.runtimes["env-02"].proc.pid

            # --- 3) Proxy A -> Proxy B while running: smooth hot switch without restarting Chrome ---
            async with admin.patch(f"{env.mgr_base}/api/profiles/env-02", json={"proxy": PROXY_B}, headers=hdr) as r:
                assert r.status == 200
                p2_b = (await r.json())["profile"]
                assert p2_b["running"] is True
                assert p2_b["needs_restart"] is False
                assert p2_b.get("proxy_apply_status") == "applied"
                assert "proxy-b.example.test" in p2_b["proxy_masked"]
            assert env.mgr.runtimes["env-02"].proc.pid == pid_before_switch
            assert env.singbox.upstream_by_port.get(relay_port_02) == "proxy-b.example.test"

            # --- 4a) Proxy B -> invalid sing-box check config: rejected before touching running relay ---
            async with admin.patch(f"{env.mgr_base}/api/profiles/env-02", json={"proxy": PROXY_BAD_CHECK}, headers=hdr) as r:
                assert r.status == 400
            assert env.singbox.upstream_by_port.get(relay_port_02) == "proxy-b.example.test"

            # --- 4b) Proxy B -> fixed-port start failure: automatically rolls back and restores Proxy B (never drops to direct!) ---
            async with admin.patch(f"{env.mgr_base}/api/profiles/env-02", json={"proxy": PROXY_FAIL_FIXED_PORT}, headers=hdr) as r:
                assert r.status >= 400, f"Expected error status when fixed-port switch fails, got {r.status}"

            assert relay_port_02 in env.singbox.listeners, "Rollback failed to restore listening relay!"
            assert env.singbox.upstream_by_port.get(relay_port_02) == "proxy-b.example.test"
            assert env.mgr.runtimes["env-02"].launched_proxy == PROXY_B
            assert env.mgr.find_profile("env-02")["proxy"] == PROXY_B

            # --- 5) Running sing-box unexpected exit status perception ---
            crash_ev = asyncio.Event()
            env.singbox.crash_events[relay_port_02] = crash_ev
            env.singbox.crashed_servers.add("proxy-b.example.test")
            sb_proc = env.singbox.procs_by_port[relay_port_02]
            sb_proc.crash(code=2)
            await asyncio.wait_for(crash_ev.wait(), timeout=2.0)
            # Yield once to event loop so manager's relay monitor task processes proc.wait()
            for _ in range(20):
                await asyncio.sleep(0)
                async with admin.get(f"{env.mgr_base}/api/profiles/env-02") as r:
                    p2_crashed = await r.json()
                if p2_crashed.get("proxy_apply_status") == "relay_error":
                    break
            assert p2_crashed.get("proxy_apply_status") == "relay_error", (
                f"Expected proxy_apply_status='relay_error' after sing-box crash, got {p2_crashed}"
            )
            env.singbox.crashed_servers.discard("proxy-b.example.test")

            # --- 6) Same-workspace concurrent PATCH serial consistency ---
            barrier = asyncio.Barrier(8)

            async def _patch_worker(idx: int) -> int:
                await barrier.wait()
                async with admin.patch(
                    f"{env.mgr_base}/api/profiles/env-03",
                    json={"name": f"Concurrent-{idx}", "notes": f"Note-{idx}", "seed": 200000 + idx},
                    headers=hdr,
                ) as resp:
                    return resp.status

            statuses = await asyncio.gather(*(_patch_worker(i) for i in range(8)))
            assert all(st == 200 for st in statuses)
            persisted = json.loads(env.fp_manager.PROFILES_FILE.read_text(encoding="utf-8"))
            p3_disk = next(p for p in persisted["profiles"] if p["id"] == "env-03")
            p3_mem = env.mgr.find_profile("env-03")
            assert p3_disk == p3_mem
            won_idx = int(p3_mem["name"].split("-")[1])
            assert p3_mem["notes"] == f"Note-{won_idx}" and p3_mem["seed"] == 200000 + won_idx

            # --- 7) Mixed valid + invalid fields request MUST atomically reject with zero partial mutation ---
            # Ensure env-01 has an active lease and agent_enabled=True before sending mixed invalid PATCH
            async with admin.patch(
                f"{env.mgr_base}/api/profiles/env-01",
                json={"agent_enabled": True, "name": "KeepOriginalName", "notes": "KeepOriginalNotes"},
                headers=hdr,
            ) as r:
                assert r.status == 200
            async with admin.post(
                f"{env.gw_cdp_base}/profiles/env-01/claim",
                json={"owner": "atomic-guard", "mode": "exclusive"},
            ) as r_cl:
                assert r_cl.status == 200

            # Attempt to disable agent_enabled=False + mutate name/notes + invalid platform in one PATCH
            async with admin.patch(
                f"{env.mgr_base}/api/profiles/env-01",
                json={
                    "agent_enabled": False,
                    "name": "DirtyPartialName",
                    "notes": "DirtyPartialNotes",
                    "platform": "solaris-invalid",
                },
                headers=hdr,
            ) as r_bad1:
                assert r_bad1.status == 400

            p1_after = env.mgr.find_profile("env-01")
            assert p1_after["agent_enabled"] is True, "agent_enabled was partially mutated before platform validation!"
            assert p1_after["name"] == "KeepOriginalName"
            assert p1_after["notes"] == "KeepOriginalNotes"
            assert "env-01" in env.mgr.exclusive_leases, "Active lease was prematurely purged on rejected PATCH!"

            # Also test valid fields + invalid proxy URL -> 400 with zero partial mutation
            async with admin.patch(
                f"{env.mgr_base}/api/profiles/env-01",
                json={"agent_enabled": False, "name": "DirtyProxyName", "proxy": "not-a-valid-proxy-uri"},
                headers=hdr,
            ) as r_bad2:
                assert r_bad2.status == 400
            assert env.mgr.find_profile("env-01")["agent_enabled"] is True
            assert env.mgr.find_profile("env-01")["name"] == "KeepOriginalName"
            assert "env-01" in env.mgr.exclusive_leases


# ===========================================================================
# 3. Section 5.8 — All 11 Concurrency & Race Condition Tests
# ===========================================================================

@_async_test
async def test_5_8_races_1_2_3_pool_and_exclusive_claims() -> None:
    async with ClusterTestEnv() as env:
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as admin:
            csrf = await env.admin_login(admin)
            hdr = {"X-CSRF-Token": csrf}
            # Create env-04 and env-05, enable agent_enabled on env-01..env-05 and pre-start for pure lock race
            for eid in ("env-04", "env-05"):
                async with admin.post(
                    f"{env.mgr_base}/api/profiles",
                    json={"id": eid, "agent_enabled": True},
                    headers=hdr,
                ) as r:
                    assert r.status in (200, 201)
            for eid in ("env-01", "env-02", "env-03", "env-04", "env-05"):
                async with admin.patch(
                    f"{env.mgr_base}/api/profiles/{eid}",
                    json={"agent_enabled": True},
                    headers=hdr,
                ) as r:
                    assert r.status == 200

        async with aiohttp.ClientSession() as client:
            # --- Race (1): 20 coroutines simultaneously claim same env-01 exclusive -> 1x 200, 19x 409 ---
            b1 = asyncio.Barrier(20)

            async def _race_same_env(i: int) -> tuple[int, dict]:
                await b1.wait()
                async with client.post(
                    f"{env.gw_cdp_base}/profiles/env-01/claim",
                    json={"owner": f"worker-{i}", "mode": "exclusive"},
                ) as resp:
                    return resp.status, await resp.json()

            res1 = await asyncio.gather(*(_race_same_env(i) for i in range(20)))
            ok1 = [d for st, d in res1 if st == 200]
            conf1 = [d for st, d in res1 if st == 409]
            assert len(ok1) == 1, f"Expected exactly 1 winner, got {len(ok1)}"
            assert len(conf1) == 19, f"Expected 19 conflicts (409), got {[s for s, _ in res1]}"

            # Release env-01 before Race (2)
            async with client.post(
                f"{env.gw_cdp_base}/profiles/env-01/release",
                json={"lease_id": ok1[0]["lease_id"]},
            ) as r_rel:
                assert r_rel.status == 200

            # --- Race (2): 20 coroutines simultaneously pooled claim across 5 workspaces -> 5 unique 200, 15x 409 ---
            b2 = asyncio.Barrier(20)

            async def _race_pool_claim(i: int) -> tuple[int, dict]:
                await b2.wait()
                async with client.post(
                    f"{env.gw_cdp_base}/profiles/claim",
                    json={"owner": f"pool-worker-{i}", "mode": "exclusive"},
                ) as resp:
                    return resp.status, await resp.json()

            res2 = await asyncio.gather(*(_race_pool_claim(i) for i in range(20)))
            ok2 = [d for st, d in res2 if st == 200]
            conf2 = [d for st, d in res2 if st == 409]
            assert len(ok2) == 5, f"Expected 5 pooled winners for 5 envs, got {len(ok2)}"
            assert len(conf2) == 15
            claimed_eids = [d["env_id"] for d in ok2]
            assert len(set(claimed_eids)) == 5, f"Duplicate exclusive workspace assignment! {claimed_eids}"

            for d in ok2:
                async with client.post(
                    f"{env.gw_cdp_base}/profiles/{d['env_id']}/release",
                    json={"lease_id": d["lease_id"]},
                ) as r_rel:
                    assert r_rel.status == 200

            # --- Race (3): Workspace with 5 readonly leases is skipped by pooled claim(readonly) (never > 5) ---
            # Keep only env-01 and env-02 enabled for clear verification
            async with aiohttp.ClientSession(cookie_jar=jar) as admin:
                for eid in ("env-03", "env-04", "env-05"):
                    async with admin.patch(
                        f"{env.mgr_base}/api/profiles/{eid}",
                        json={"agent_enabled": False},
                        headers=hdr,
                    ) as r:
                        assert r.status == 200

            ro_env01: list[str] = []
            for i in range(5):
                async with client.post(
                    f"{env.gw_cdp_base}/profiles/env-01/claim",
                    json={"owner": f"v-{i}", "mode": "readonly"},
                ) as r:
                    assert r.status == 200
                    ro_env01.append((await r.json())["lease_id"])
            assert len(env.mgr.readonly_leases["env-01"]) == 5

            # Pooled readonly claim MUST skip env-01 and pick env-02
            ro_env02: list[str] = []
            for i in range(5):
                async with client.post(
                    f"{env.gw_cdp_base}/profiles/claim",
                    json={"owner": f"pool-v-{i}", "mode": "readonly"},
                ) as r:
                    assert r.status == 200
                    d = await r.json()
                    assert d["env_id"] == "env-02", f"Pooled readonly claim breached 5-cap on env-01: {d}"
                    ro_env02.append(d["lease_id"])
            assert len(env.mgr.readonly_leases["env-01"]) == 5
            assert len(env.mgr.readonly_leases["env-02"]) == 5

            # Now both authorized workspaces are at 5/5 readonly cap -> next pooled readonly claim MUST return 409
            async with client.post(
                f"{env.gw_cdp_base}/profiles/claim",
                json={"owner": "pool-v-overflow", "mode": "readonly"},
            ) as r_over:
                assert r_over.status == 409


@_async_test
async def test_5_8_races_4_6_mcp_concurrent_verify_and_act_isolation() -> None:
    async with ClusterTestEnv() as env:
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as admin:
            csrf = await env.admin_login(admin)
            async with admin.patch(
                f"{env.mgr_base}/api/profiles/env-02",
                json={"agent_enabled": True},
                headers={"X-CSRF-Token": csrf},
            ) as r:
                assert r.status == 200

        harness = env.new_harness(owner="mcp-main")
        try:
            # Establish exclusive session + RefTable on env-01 first
            await harness.claim_env("env-01", mode="exclusive")
            _, _, meta_init = await harness.observe("env-01", mode="compact")
            assert meta_init["refs_count"] == 2
            excl_cdp = harness._sessions["env-01"]
            orig_ref1_name = excl_cdp.ref_table[1].name
            assert orig_ref1_name == "Primary Action"

            # Mutate underlying DOM button labels BEFORE concurrent verify_readonly runs,
            # so we prove verify_readonly neither overwrites excl_cdp.ref_table nor clobbers sibling LeaseRecord!
            env.chromes[19201].buttons = [
                {"bnid": 501, "label": "ReadonlyViewBtn1", "bbox": [110, 130, 150, 40]},
                {"bnid": 502, "label": "ReadonlyViewBtn2", "bbox": [310, 130, 150, 40]},
            ]

            # --- Race (4): 2 concurrent verify_readonly on same env-01 in same MCP process ---
            ro_barrier = asyncio.Barrier(2)
            release_first = asyncio.Event()
            release_second = asyncio.Event()
            seen_ro_leases: list[str] = []
            orig_capture = harness._capture_once_on_session

            async def _hooked_capture(cdp_sess: Any, **kwargs: Any) -> Any:
                res = await orig_capture(cdp_sess, **kwargs)
                ls = kwargs.get("lease")
                if ls and ls.mode == "readonly":
                    idx = len(seen_ro_leases)
                    seen_ro_leases.append(ls.lease_id)
                    await ro_barrier.wait()
                    if idx == 0:
                        await release_first.wait()
                    else:
                        await release_second.wait()
                return res

            with mock.patch.object(harness, "_capture_once_on_session", side_effect=_hooked_capture):
                t_v1 = asyncio.create_task(harness.verify_readonly("env-01", mode="som"))
                t_v2 = asyncio.create_task(harness.verify_readonly("env-01", mode="som"))

                # Wait until both concurrent verify_readonly coroutines hold active readonly leases simultaneously
                while len(seen_ro_leases) < 2:
                    await asyncio.sleep(0.01)

                assert len(set(seen_ro_leases)) == 2, f"Expected 2 distinct readonly lease_ids: {seen_ro_leases}"
                assert set(env.mgr.readonly_leases["env-01"].keys()) == set(seen_ro_leases)

                # Let first verify_readonly exit; second's lease MUST still remain active on manager!
                release_first.set()
                await asyncio.sleep(0.05)
                remaining_lids = set(env.mgr.readonly_leases.get("env-01", {}).keys())
                assert seen_ro_leases[1] in remaining_lids, "First verify_readonly clobbered/released second's lease!"
                assert seen_ro_leases[0] not in remaining_lids

                # Let second verify_readonly finish -> 0 readonly leases remain
                release_second.set()
                (txt1, img1, _), (txt2, img2, _) = await asyncio.gather(t_v1, t_v2)

            assert "ReadonlyViewBtn1" in txt1 and "ReadonlyViewBtn1" in txt2
            assert img1 is not None and img2 is not None
            assert len(env.mgr.readonly_leases.get("env-01", {})) == 0
            # Exclusive session's RefTable MUST remain untouched by readonly verifiers
            assert excl_cdp.ref_table[1].name == "Primary Action"

            # Restore env-01 buttons and initialize env-02 exclusive session for Race (6)
            env.chromes[19201].buttons = [
                {"bnid": 101, "label": "Primary Action", "bbox": [100, 120, 160, 40]},
                {"bnid": 102, "label": "Secondary Action", "bbox": [300, 120, 160, 40]},
            ]
            await harness.observe("env-01", mode="compact")
            await harness.claim_env("env-02", mode="exclusive")
            await harness.observe("env-02", mode="compact")

            # --- Race (6a): Different workspaces (env-01 vs env-02) execute fp_act in parallel without blocking ---
            env1_in_click = asyncio.Event()
            env1_allow_done = asyncio.Event()
            env.chromes[19201].action_gate = (env1_in_click, env1_allow_done)

            t_act_env1 = asyncio.create_task(
                harness.act("env-01", [{"type": "click", "ref": "@e1"}], observe_after="compact")
            )
            await asyncio.wait_for(env1_in_click.wait(), timeout=5.0)

            # While env-01 is paused mid-click, env-02 MUST complete fp_act without waiting on env-01!
            txt_env2, _, meta_env2 = await asyncio.wait_for(
                harness.act("env-02", [{"type": "click", "ref": "@e1"}], observe_after="compact"),
                timeout=3.0,
            )
            assert meta_env2["batch"]["executed_steps"] == 1
            assert not t_act_env1.done(), "env-01 should still be parked on env1_allow_done"

            env.chromes[19201].action_gate = None
            env1_allow_done.set()
            await t_act_env1

            # --- Race (6b): Same-workspace concurrent fp_act + observe serialize cleanly without corrupting @eN ---
            env.chromes[19201].mutate_labels_on_click = True
            await harness.observe("env-01", mode="compact")

            active_in_env01 = 0
            overlap_detected = False
            timeline: list[str] = []
            orig_resolve = harness._resolve_action_target

            async def _tracked_resolve(cdp_sess: Any, act_step: dict[str, Any]) -> Any:
                nonlocal active_in_env01, overlap_detected
                if cdp_sess.env_id == "env-01":
                    if active_in_env01 > 0:
                        overlap_detected = True
                    active_in_env01 += 1
                    timeline.append("enter_act")
                try:
                    return await orig_resolve(cdp_sess, act_step)
                finally:
                    if cdp_sess.env_id == "env-01":
                        active_in_env01 -= 1
                        timeline.append("leave_resolve")

            start_same_ws = asyncio.Barrier(2)

            async def _same_ws_worker(tag: str) -> dict[str, Any]:
                await start_same_ws.wait()
                _, _, m = await harness.act(
                    "env-01",
                    [{"type": "click", "ref": "@e1"}],
                    observe_after="compact",
                )
                timeline.append(f"done_{tag}")
                return m

            with mock.patch.object(harness, "_resolve_action_target", side_effect=_tracked_resolve):
                m_a, m_b = await asyncio.gather(_same_ws_worker("A"), _same_ws_worker("B"))

            assert not overlap_detected, f"Concurrent same-workspace fp_act overlapped! timeline={timeline}"
            assert m_a["batch"]["executed_steps"] == 1
            assert m_b["batch"]["executed_steps"] == 1
        finally:
            await harness.shutdown()


@_async_test
async def test_5_8_races_5_7_8_9_10_11_gateway_and_manager_races() -> None:
    async with ClusterTestEnv() as env:
        int_hdr = {"X-Internal-Token": env.internal_token}
        jar = aiohttp.CookieJar(unsafe=True)

        async with aiohttp.ClientSession() as client, aiohttp.ClientSession(cookie_jar=jar) as admin:
            csrf = await env.admin_login(admin)
            adm_hdr = {"X-CSRF-Token": csrf}

            # Ensure env-01 is running for Race (5)
            async with admin.post(f"{env.mgr_base}/api/profiles/env-01/start", json={}, headers=adm_hdr) as r:
                assert r.status == 200

            # --- Race (5): 2 implicit write connections via Barrier hit ws-acquire simultaneously ---
            b5 = asyncio.Barrier(2)

            async def _implicit_acquire(cid: str) -> tuple[int, dict]:
                await b5.wait()
                async with client.post(
                    f"{env.mgr_base}/api/agent/ws-acquire",
                    json={"env_id": "env-01", "lease_id": "", "conn_id": cid},
                    headers=int_hdr,
                ) as resp:
                    return resp.status, await resp.json()

            r5 = await asyncio.gather(_implicit_acquire("imp-conn-1"), _implicit_acquire("imp-conn-2"))
            statuses_5 = sorted(st for st, _ in r5)
            assert statuses_5 == [200, 423], f"Expected [200, 423] on concurrent implicit ws-acquire, got {r5}"
            locked_pkt = next(d for st, d in r5 if st == 423)
            assert locked_pkt.get("error_code") == "ENV_BUSY_IMPLICIT"

            winner_cid = "imp-conn-1" if r5[0][0] == 200 else "imp-conn-2"
            async with client.post(
                f"{env.mgr_base}/api/agent/ws-release",
                json={"env_id": "env-01", "conn_id": winner_cid},
                headers=int_hdr,
            ) as r_rel5:
                assert r_rel5.status == 200

            # Also verify end-to-end through gateway WebSocket proxy: 2nd implicit WS gets 423 until 1st closes
            ws1 = await client.ws_connect(f"ws://127.0.0.1:{env.gw_port}/{env.cdp_token}/p/env-01/devtools/browser/fake")
            with pytest.raises(aiohttp.WSServerHandshakeError) as ws_err_info:
                await client.ws_connect(f"ws://127.0.0.1:{env.gw_port}/{env.cdp_token}/p/env-01/devtools/browser/fake")
            assert ws_err_info.value.status == 423
            await ws1.close()
            for _ in range(50):
                if "env-01" not in env.mgr.implicit_ws_slots:
                    break
                await asyncio.sleep(0.005)

            # After disconnect, new implicit WS succeeds!
            ws_re = await client.ws_connect(f"ws://127.0.0.1:{env.gw_port}/{env.cdp_token}/p/env-01/devtools/browser/fake")
            await ws_re.close()
            for _ in range(50):
                if "env-01" not in env.mgr.implicit_ws_slots:
                    break
                await asyncio.sleep(0.005)

            # --- Race (7): Exclusive lease expires -> reclaimed -> old lease_id gets 423 LEASE_EXPIRED ---
            async with client.post(
                f"{env.gw_cdp_base}/profiles/env-01/claim",
                json={"owner": "old-agent", "mode": "exclusive", "ttl_sec": 30},
            ) as r_old:
                assert r_old.status == 200
                old_lid = (await r_old.json())["lease_id"]

            # Deterministically expire old lease on manager
            async with env.mgr.state_lock:
                env.mgr.exclusive_leases["env-01"]["expires_mono"] = time.monotonic() - 5.0

            async with client.post(
                f"{env.gw_cdp_base}/profiles/env-01/claim",
                json={"owner": "new-agent", "mode": "exclusive", "ttl_sec": 60},
            ) as r_new:
                assert r_new.status == 200
                new_lid = (await r_new.json())["lease_id"]
            assert new_lid != old_lid

            async with client.get(f"{env.gw_cdp_base}/l/{old_lid}/p/env-01/json/version") as r_old_use:
                assert r_old_use.status == 423
                old_err = await r_old_use.json()
                assert old_err.get("error_code") == "LEASE_EXPIRED"

            async with client.get(f"{env.gw_cdp_base}/l/{new_lid}/p/env-01/json/version") as r_new_use:
                assert r_new_use.status == 200

            async with client.post(
                f"{env.gw_cdp_base}/profiles/env-01/release",
                json={"lease_id": new_lid},
            ) as r:
                assert r.status == 200

            # --- Race (8): Claim server succeeds but 1st HTTP response drops -> client retries with same Idempotency-Key ---
            idem_harness = env.new_harness(owner="idem-worker")
            try:
                orig_do_once = idem_harness._http._do_once
                seen_idem_headers: list[str] = []
                server_created_lid: list[str] = []
                call_count = 0

                async def _drop_first_claim_response(
                    method: str, url: str, body: bytes | None, headers: dict[str, str], timeout: float
                ) -> tuple[int, str]:
                    nonlocal call_count
                    st, txt = await orig_do_once(method, url, body, headers, timeout)
                    if method.upper() == "POST" and url.endswith("/claim"):
                        call_count += 1
                        seen_idem_headers.append(headers.get("Idempotency-Key") or headers.get("idempotency-key") or "")
                        if call_count == 1:
                            assert st == 200
                            server_created_lid.append(json.loads(txt)["lease_id"])
                            raise ConnectionError("Simulated TCP reset after server committed lease")
                    return st, txt

                with mock.patch.object(idem_harness._http, "_do_once", side_effect=_drop_first_claim_response):
                    claim_res = await idem_harness.claim_env("env-01", mode="exclusive")

                assert call_count == 2, f"Expected 1 retry (2 total attempts), got {call_count}"
                assert seen_idem_headers[0] != "", "Client did not send Idempotency-Key header!"
                assert seen_idem_headers[0] == seen_idem_headers[1], (
                    f"Idempotency-Key changed across retries! {seen_idem_headers}"
                )
                recovered_rec = idem_harness._leases[("env-01", "exclusive")]
                assert recovered_rec.lease_id == server_created_lid[0], (
                    f"Expected original lease_id {server_created_lid[0]}, got {recovered_rec.lease_id}"
                )
                await idem_harness.release_env("env-01")
            finally:
                await idem_harness.shutdown()

            # --- Race (9): Event holds start_profile in cold-start window while handoff / agent_enabled=False fires ---
            # 9a: Handoff triggered during cold start -> post-start TOCTOU recheck returns 423 & rolls back lease!
            async with admin.post(f"{env.mgr_base}/api/profiles/env-01/stop", json={}, headers=adm_hdr) as r:
                assert r.status == 200

            orig_start_profile = env.mgr.start_profile
            cs_entered = asyncio.Event()
            cs_release = asyncio.Event()
            gate_armed = True

            async def _gated_start_profile(env_id: str, *args: Any, **kwargs: Any) -> dict:
                nonlocal gate_armed
                res = await orig_start_profile(env_id, *args, **kwargs)
                if gate_armed and env_id == "env-01":
                    gate_armed = False
                    cs_entered.set()
                    await cs_release.wait()
                return res

            with mock.patch.object(env.mgr, "start_profile", side_effect=_gated_start_profile):
                claim_task_9a = asyncio.create_task(
                    client.post(
                        f"{env.gw_cdp_base}/profiles/env-01/claim",
                        json={"owner": "cold-worker-a", "mode": "exclusive"},
                    )
                )
                await asyncio.wait_for(cs_entered.wait(), timeout=5.0)

                # Trigger admin handoff during the cold-start window!
                async with admin.post(
                    f"{env.mgr_base}/api/profiles/env-01/handoff",
                    json={"reason": "2fa_required", "focus": False},
                    headers=adm_hdr,
                ) as r_ho:
                    assert r_ho.status == 200

                cs_release.set()
                resp_9a = await claim_task_9a
                async with resp_9a:
                    assert resp_9a.status == 423, f"Expected 423 after cold-start handoff, got {resp_9a.status}"
                assert "env-01" not in env.mgr.exclusive_leases, "Cold-start handoff failed to roll back lease!"

            # Resume handoff and test 9b: agent_enabled=False revoked during cold start -> 403 & rolls back!
            async with admin.post(f"{env.mgr_base}/api/profiles/env-01/resume", json={}, headers=adm_hdr) as r:
                assert r.status == 200
            async with admin.post(f"{env.mgr_base}/api/profiles/env-01/stop", json={}, headers=adm_hdr) as r:
                assert r.status == 200

            cs_entered_b = asyncio.Event()
            cs_release_b = asyncio.Event()
            gate_armed_b = True

            async def _gated_start_profile_b(env_id: str, *args: Any, **kwargs: Any) -> dict:
                nonlocal gate_armed_b
                res = await orig_start_profile(env_id, *args, **kwargs)
                if gate_armed_b and env_id == "env-01":
                    gate_armed_b = False
                    cs_entered_b.set()
                    await cs_release_b.wait()
                return res

            with mock.patch.object(env.mgr, "start_profile", side_effect=_gated_start_profile_b):
                claim_task_9b = asyncio.create_task(
                    client.post(
                        f"{env.gw_cdp_base}/profiles/env-01/claim",
                        json={"owner": "cold-worker-b", "mode": "exclusive"},
                    )
                )
                await asyncio.wait_for(cs_entered_b.wait(), timeout=5.0)

                async with admin.patch(
                    f"{env.mgr_base}/api/profiles/env-01",
                    json={"agent_enabled": False},
                    headers=adm_hdr,
                ) as r_rev:
                    assert r_rev.status == 200

                cs_release_b.set()
                resp_9b = await claim_task_9b
                async with resp_9b:
                    assert resp_9b.status == 403, f"Expected 403 after cold-start revoke, got {resp_9b.status}"
                assert "env-01" not in env.mgr.exclusive_leases

            # Re-enable env-01 and test 9c: implicit ws-acquire cold-start window + handoff -> 423 & rolls back implicit_ws_slots!
            async with admin.patch(
                f"{env.mgr_base}/api/profiles/env-01",
                json={"agent_enabled": True},
                headers=adm_hdr,
            ) as r:
                assert r.status == 200
            async with admin.post(f"{env.mgr_base}/api/profiles/env-01/stop", json={}, headers=adm_hdr) as r:
                assert r.status == 200

            cs_entered_c = asyncio.Event()
            cs_release_c = asyncio.Event()
            gate_armed_c = True

            async def _gated_start_profile_c(env_id: str, *args: Any, **kwargs: Any) -> dict:
                nonlocal gate_armed_c
                res = await orig_start_profile(env_id, *args, **kwargs)
                if gate_armed_c and env_id == "env-01":
                    gate_armed_c = False
                    cs_entered_c.set()
                    await cs_release_c.wait()
                return res

            with mock.patch.object(env.mgr, "start_profile", side_effect=_gated_start_profile_c):
                wsa_task_9c = asyncio.create_task(
                    client.post(
                        f"{env.mgr_base}/api/agent/ws-acquire",
                        json={"env_id": "env-01", "lease_id": "", "conn_id": "cold-imp-9c"},
                        headers=int_hdr,
                    )
                )
                await asyncio.wait_for(cs_entered_c.wait(), timeout=5.0)
                async with admin.post(
                    f"{env.mgr_base}/api/profiles/env-01/handoff",
                    json={"reason": "manual_assist", "focus": False},
                    headers=adm_hdr,
                ) as r_ho_c:
                    assert r_ho_c.status == 200
                cs_release_c.set()
                resp_9c = await wsa_task_9c
                async with resp_9c:
                    assert resp_9c.status == 423
                assert "env-01" not in env.mgr.implicit_ws_slots, "ws-acquire failed to roll back implicit slot!"

            async with admin.post(f"{env.mgr_base}/api/profiles/env-01/resume", json={}, headers=adm_hdr) as r:
                assert r.status == 200

            # --- Race (10): Agent disconnect / orphan lease & implicit slot TTL reclamation ---
            # 10a: Exclusive agent disappears while holding open WS; TTL expires -> WS closed with 4409 & env free
            async with client.post(
                f"{env.gw_cdp_base}/profiles/env-01/claim",
                json={"owner": "vanished-agent", "mode": "exclusive", "ttl_sec": 30},
            ) as r_v:
                assert r_v.status == 200
                vanished_lid = (await r_v.json())["lease_id"]

            ws_vanish = await client.ws_connect(
                f"ws://127.0.0.1:{env.gw_port}/{env.cdp_token}/l/{vanished_lid}/p/env-01/devtools/browser/fake"
            )
            # Simulate quiet idle connection + expired lease TTL
            for conn_entry in env.gw_app["active_ws"].get("env-01", ()):
                conn_entry.last_activity_mono = time.monotonic() - 120.0
            async with env.mgr.state_lock:
                env.mgr.exclusive_leases["env-01"]["expires_mono"] = time.monotonic() - 2.0

            await env.gateway_app_mod.sync_ws_presence_once(env.gw_app)
            close_msg = await asyncio.wait_for(ws_vanish.receive(), timeout=3.0)
            assert close_msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED)
            observed_close_code = close_msg.data if close_msg.type == aiohttp.WSMsgType.CLOSE else ws_vanish.close_code
            assert observed_close_code == 4409

            # 10b: Orphan implicit ws-acquire slot expires -> swept cleanly so next exclusive claim succeeds
            async with client.post(
                f"{env.mgr_base}/api/agent/ws-acquire",
                json={"env_id": "env-01", "lease_id": "", "conn_id": "orphan-imp"},
                headers=int_hdr,
            ) as r_orp:
                assert r_orp.status == 200

            async with env.mgr.state_lock:
                slot = env.mgr.implicit_ws_slots.get("env-01")
                if isinstance(slot, dict):
                    slot["expires_mono"] = time.monotonic() - 2.0
                imp_pres = env.mgr.implicit_presence.get("env-01")
                if isinstance(imp_pres, dict):
                    imp_pres["active_ws"] = 0
                    imp_pres["grace_until"] = time.monotonic() - 2.0

            async with client.post(
                f"{env.gw_cdp_base}/profiles/env-01/claim",
                json={"owner": "reclaimer", "mode": "exclusive"},
            ) as r_rec:
                assert r_rec.status == 200
                rec_lid = (await r_rec.json())["lease_id"]
            async with client.post(
                f"{env.gw_cdp_base}/profiles/env-01/release",
                json={"lease_id": rec_lid},
            ) as r:
                assert r.status == 200

            # --- Race (11): Same-workspace concurrent config updates + start/stop/restart without deadlock ---
            b11 = asyncio.Barrier(12)

            async def _lifecycle_hammer(idx: int) -> None:
                await b11.wait()
                for round_i in range(3):
                    op = (idx + round_i) % 4
                    if op == 0:
                        async with admin.patch(
                            f"{env.mgr_base}/api/profiles/env-02",
                            json={
                                "notes": f"stress-{idx}-{round_i}",
                                "proxy": PROXY_A if (round_i % 2 == 0) else PROXY_B,
                            },
                            headers=adm_hdr,
                        ) as r_op:
                            assert r_op.status == 200
                    elif op == 1:
                        async with admin.post(
                            f"{env.mgr_base}/api/profiles/env-02/start",
                            json={},
                            headers=adm_hdr,
                        ) as r_op:
                            assert r_op.status == 200
                    elif op == 2:
                        async with admin.post(
                            f"{env.mgr_base}/api/profiles/env-02/restart",
                            json={},
                            headers=adm_hdr,
                        ) as r_op:
                            assert r_op.status == 200
                    else:
                        async with admin.post(
                            f"{env.mgr_base}/api/profiles/env-02/stop",
                            json={},
                            headers=adm_hdr,
                        ) as r_op:
                            assert r_op.status == 200

            await asyncio.wait_for(
                asyncio.gather(*(_lifecycle_hammer(i) for i in range(12))),
                timeout=15.0,
            )


# ===========================================================================
# 4. Round-2 Targeted Regression Suite (T1 .. T6)
# ===========================================================================

@_async_test
async def test_r2_t1_apply_immediately_failure_compensation_rollbacks() -> None:
    """T1: apply_immediately=True three failure-compensation rollbacks (direct->B, A->B, Chrome crash/timeout)."""
    async with ClusterTestEnv() as env:
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as admin:
            csrf = await env.admin_login(admin)
            hdr = {"X-CSRF-Token": csrf}
            relay_port_01 = 19201 + env.relay_offset

            # --- T1(a): Running Direct -> Proxy B (apply_immediately=True) with fixed relay_port failure ---
            async with admin.patch(
                f"{env.mgr_base}/api/profiles/env-01",
                json={
                    "proxy": "",
                    "seed": 111001,
                    "platform": "windows",
                    "lang": "en-US",
                    "timezone": "UTC",
                    "notes": "orig-direct",
                    "agent_enabled": True,
                },
                headers=hdr,
            ) as r_init:
                assert r_init.status == 200
            async with admin.post(f"{env.mgr_base}/api/profiles/env-01/start", json={}, headers=hdr) as r_st:
                assert r_st.status == 200

            snap_direct = copy.deepcopy(env.mgr.find_profile("env-01"))
            assert env.chromes[19201].proxy_arg == ""
            assert relay_port_01 not in env.singbox.listeners

            async with admin.patch(
                f"{env.mgr_base}/api/profiles/env-01",
                json={
                    "proxy": PROXY_FAIL_FIXED_PORT,
                    "seed": 999001,
                    "platform": "macos",
                    "lang": "ja-JP",
                    "timezone": "Asia/Tokyo",
                    "notes": "dirty-direct-to-b",
                    "agent_enabled": False,
                    "apply_immediately": True,
                },
                headers=hdr,
            ) as r_fail_a:
                assert r_fail_a.status >= 500, f"Expected failure status on fixed-port startup error, got {r_fail_a.status}"
                err_a = await r_fail_a.json()
                assert "回滚" in str(err_a.get("error") or ""), f"Expected rollback notice in error: {err_a}"

            # Config on memory and disk MUST roll back to direct, and workspace MUST auto-recover running!
            assert env.mgr.find_profile("env-01") == snap_direct
            disk_a = next(
                p for p in json.loads(env.fp_manager.PROFILES_FILE.read_text(encoding="utf-8"))["profiles"] if p["id"] == "env-01"
            )
            assert disk_a == snap_direct
            rt_after_a = env.mgr.runtimes.get("env-01")
            assert rt_after_a is not None and rt_after_a.proc.returncode is None
            assert rt_after_a.launched_proxy == ""
            assert env.chromes[19201].proxy_arg == ""
            assert relay_port_01 not in env.singbox.listeners
            async with admin.get(f"{env.mgr_base}/api/profiles/env-01") as r_get_a:
                p_after_a = await r_get_a.json()
                assert p_after_a["running"] is True
                assert p_after_a["needs_restart"] is False

            # --- T1(b): Running Proxy A -> Proxy B (apply_immediately=True) with fixed relay_port failure ---
            async with admin.patch(
                f"{env.mgr_base}/api/profiles/env-01",
                json={
                    "proxy": PROXY_A,
                    "seed": 222002,
                    "platform": "linux",
                    "lang": "en-US",
                    "timezone": "UTC",
                    "notes": "orig-proxy-a",
                    "agent_enabled": True,
                    "apply_immediately": True,
                },
                headers=hdr,
            ) as r_to_a:
                assert r_to_a.status == 200

            snap_proxy_a = copy.deepcopy(env.mgr.find_profile("env-01"))
            assert env.singbox.upstream_by_port.get(relay_port_01) == "proxy-a.example.test"
            assert env.chromes[19201].proxy_arg == f"http://127.0.0.1:{relay_port_01}"

            async with admin.patch(
                f"{env.mgr_base}/api/profiles/env-01",
                json={
                    "proxy": PROXY_FAIL_FIXED_PORT,
                    "seed": 888002,
                    "platform": "windows",
                    "notes": "dirty-a-to-b",
                    "apply_immediately": True,
                },
                headers=hdr,
            ) as r_fail_b:
                assert r_fail_b.status >= 500
                err_b = await r_fail_b.json()
                assert "回滚" in str(err_b.get("error") or "")

            assert env.mgr.find_profile("env-01") == snap_proxy_a
            disk_b = next(
                p for p in json.loads(env.fp_manager.PROFILES_FILE.read_text(encoding="utf-8"))["profiles"] if p["id"] == "env-01"
            )
            assert disk_b == snap_proxy_a
            assert relay_port_01 in env.singbox.listeners
            assert env.singbox.upstream_by_port.get(relay_port_01) == "proxy-a.example.test"
            rt_after_b = env.mgr.runtimes.get("env-01")
            assert rt_after_b is not None and rt_after_b.proc.returncode is None
            assert rt_after_b.launched_proxy == PROXY_A
            assert env.chromes[19201].proxy_arg == f"http://127.0.0.1:{relay_port_01}"
            async with admin.get(f"{env.mgr_base}/api/profiles/env-01") as r_get_b:
                p_after_b = await r_get_b.json()
                assert p_after_b["running"] is True
                assert p_after_b["needs_restart"] is False
                assert p_after_b.get("proxy_apply_status") == "applied"

            # --- T1(c): Running apply_immediately=True with new Chromium process exit AND CDP readiness timeout ---
            # (c1) New Chromium exits immediately with non-zero code
            env.fail_next_chrome_mode = "exit"
            async with admin.patch(
                f"{env.mgr_base}/api/profiles/env-01",
                json={
                    "proxy": PROXY_B,
                    "seed": 777003,
                    "platform": "macos",
                    "lang": "ja-JP",
                    "timezone": "Asia/Tokyo",
                    "notes": "crash-chrome-c1",
                    "agent_enabled": False,
                    "apply_immediately": True,
                },
                headers=hdr,
            ) as r_fail_c1:
                assert r_fail_c1.status >= 500
                err_c1 = await r_fail_c1.json()
                assert "回滚" in str(err_c1.get("error") or "")

            assert env.mgr.find_profile("env-01") == snap_proxy_a
            disk_c1 = next(
                p for p in json.loads(env.fp_manager.PROFILES_FILE.read_text(encoding="utf-8"))["profiles"] if p["id"] == "env-01"
            )
            assert disk_c1 == snap_proxy_a
            assert env.singbox.upstream_by_port.get(relay_port_01) == "proxy-a.example.test"
            rt_after_c1 = env.mgr.runtimes.get("env-01")
            assert rt_after_c1 is not None and rt_after_c1.proc.returncode is None
            assert rt_after_c1.launched_proxy == PROXY_A
            assert rt_after_c1.launched_seed == 222002

            # (c2) New Chromium hangs without opening CDP port -> deterministic CDP readiness timeout
            real_mono_fn = time.monotonic
            orig_probe_cdp = env.mgr._probe_cdp
            clock_jump = [0.0]
            hung_procs: list[FakeAsyncProcess] = []
            fake_time_c2 = mock.MagicMock(wraps=time)
            fake_time_c2.monotonic.side_effect = lambda: real_mono_fn() + clock_jump[0]

            async def _fast_timeout_probe(port: int) -> tuple[bool, Any]:
                ready, data = await orig_probe_cdp(port)
                if not ready and port == 19201 and port not in env.chromes:
                    if env.chrome_procs.get(19201) is not None:
                        hung_procs.append(env.chrome_procs[19201])
                    clock_jump[0] += 19.0
                return ready, data

            env.fail_next_chrome_mode = "unready"
            with mock.patch.object(env.fp_manager, "time", fake_time_c2), mock.patch.object(
                env.mgr, "_probe_cdp", side_effect=_fast_timeout_probe
            ):
                async with admin.patch(
                    f"{env.mgr_base}/api/profiles/env-01",
                    json={
                        "proxy": "",
                        "seed": 777004,
                        "notes": "timeout-chrome-c2",
                        "apply_immediately": True,
                    },
                    headers=hdr,
                ) as r_fail_c2:
                    assert r_fail_c2.status >= 500
                    err_c2 = await r_fail_c2.json()
                    assert "超时" in str(err_c2.get("error") or "")
                    assert "回滚" in str(err_c2.get("error") or "")

            assert hung_procs and hung_procs[0].returncode is not None, "Hung Chromium process was not killed on timeout!"
            assert env.mgr.find_profile("env-01") == snap_proxy_a
            assert env.singbox.upstream_by_port.get(relay_port_01) == "proxy-a.example.test"
            rt_after_c2 = env.mgr.runtimes.get("env-01")
            assert rt_after_c2 is not None and rt_after_c2.proc.returncode is None
            assert rt_after_c2.launched_proxy == PROXY_A
            assert env.chromes[19201].proxy_arg == f"http://127.0.0.1:{relay_port_01}"


@_async_test
async def test_r2_t2_apply_immediately_precheck_window_lease_race_protection() -> None:
    """T2: Lease claimed during update_profile(..., apply_immediately=True) async precheck returns 409 ENV_ACTIVE_LEASE."""
    async with ClusterTestEnv() as env:
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as admin, aiohttp.ClientSession() as agent:
            csrf = await env.admin_login(admin)
            hdr = {"X-CSRF-Token": csrf}

            async with admin.patch(
                f"{env.mgr_base}/api/profiles/env-01",
                json={"proxy": PROXY_A, "seed": 310001, "notes": "protected-cfg", "agent_enabled": True},
                headers=hdr,
            ) as r:
                assert r.status == 200
            async with admin.post(f"{env.mgr_base}/api/profiles/env-01/start", json={}, headers=hdr) as r:
                assert r.status == 200

            orig_pid = env.mgr.runtimes["env-01"].proc.pid
            orig_prof = copy.deepcopy(env.mgr.find_profile("env-01"))
            orig_probe_ephemeral = env.fp_manager.SingBoxRelay.probe_ephemeral_startup

            # Helper to park update_profile deterministically inside probe_ephemeral_startup
            for usage_mode in ("exclusive", "readonly", "implicit"):
                precheck_entered = asyncio.Event()
                precheck_release = asyncio.Event()

                async def _gated_probe(proxy_url: str) -> None:
                    await orig_probe_ephemeral(proxy_url)
                    precheck_entered.set()
                    await precheck_release.wait()

                with mock.patch.object(
                    env.fp_manager.SingBoxRelay,
                    "probe_ephemeral_startup",
                    side_effect=_gated_probe,
                ):
                    patch_task = asyncio.create_task(
                        admin.patch(
                            f"{env.mgr_base}/api/profiles/env-01",
                            json={
                                "proxy": PROXY_B,
                                "seed": 919191,
                                "notes": f"tampered-{usage_mode}",
                                "apply_immediately": True,
                            },
                            headers=hdr,
                        )
                    )
                    await asyncio.wait_for(precheck_entered.wait(), timeout=5.0)

                    lease_id = ""
                    imp_ws: aiohttp.ClientWebSocketResponse | None = None
                    if usage_mode in ("exclusive", "readonly"):
                        async with agent.post(
                            f"{env.gw_cdp_base}/profiles/env-01/claim",
                            json={"owner": f"race-agent-{usage_mode}", "mode": usage_mode},
                        ) as r_claim:
                            assert r_claim.status == 200
                            lease_id = (await r_claim.json())["lease_id"]
                    else:
                        imp_ws = await agent.ws_connect(
                            f"ws://127.0.0.1:{env.gw_port}/{env.cdp_token}/p/env-01/devtools/browser/fake"
                        )

                    # Release update_profile from precheck -> MUST reject with 409 ENV_ACTIVE_LEASE!
                    precheck_release.set()
                    resp_patch = await patch_task
                    async with resp_patch:
                        assert resp_patch.status == 409, f"Expected 409 for {usage_mode}, got {resp_patch.status}"
                        err_body = await resp_patch.json()
                        assert err_body.get("error_code") == "ENV_ACTIVE_LEASE"

                    # Browser PID, running state, config, and Agent lease/WS MUST be 100% intact!
                    assert env.mgr.runtimes["env-01"].proc.pid == orig_pid
                    assert env.mgr.runtimes["env-01"].proc.returncode is None
                    assert env.mgr.find_profile("env-01") == orig_prof

                    if usage_mode == "exclusive":
                        assert env.mgr.exclusive_leases["env-01"]["lease_id"] == lease_id
                        async with agent.get(f"{env.gw_cdp_base}/l/{lease_id}/p/env-01/json/version") as r_v:
                            assert r_v.status == 200
                        async with agent.post(
                            f"{env.gw_cdp_base}/profiles/env-01/release",
                            json={"lease_id": lease_id},
                        ) as r_rel:
                            assert r_rel.status == 200
                    elif usage_mode == "readonly":
                        assert lease_id in env.mgr.readonly_leases["env-01"]
                        async with agent.get(f"{env.gw_cdp_base}/l/{lease_id}/p/env-01/json/version") as r_v:
                            assert r_v.status == 200
                        async with agent.post(
                            f"{env.gw_cdp_base}/profiles/env-01/release",
                            json={"lease_id": lease_id},
                        ) as r_rel:
                            assert r_rel.status == 200
                    else:
                        assert imp_ws is not None
                        await imp_ws.send_json({"id": 77, "method": "Browser.getVersion"})
                        ws_reply = await asyncio.wait_for(imp_ws.receive_json(), timeout=3.0)
                        assert ws_reply.get("id") == 77
                        await imp_ws.close()
                        for _ in range(50):
                            if "env-01" not in env.mgr.implicit_ws_slots:
                                break
                            await asyncio.sleep(0.005)


@_async_test
async def test_r2_t3_cold_start_sync_ws_presence_preserves_implicit_reservation() -> None:
    """T3: Cold start >5s + repeated sync_ws_presence never evicts acquiring/handshaking implicit slots."""
    async with ClusterTestEnv() as env:
        int_hdr = {"X-Internal-Token": env.internal_token}
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as admin, aiohttp.ClientSession() as client:
            csrf = await env.admin_login(admin)
            adm_hdr = {"X-CSRF-Token": csrf}

            async with admin.patch(
                f"{env.mgr_base}/api/profiles/env-01",
                json={"agent_enabled": True},
                headers=adm_hdr,
            ) as r:
                assert r.status == 200
            async with admin.post(f"{env.mgr_base}/api/profiles/env-01/stop", json={}, headers=adm_hdr) as r:
                assert r.status == 200

            real_mono_fn = time.monotonic
            clock_offset = [0.0]
            fake_time_t3 = mock.MagicMock(wraps=time)
            fake_time_t3.monotonic.side_effect = lambda: real_mono_fn() + clock_offset[0]

            orig_start_profile = env.mgr.start_profile
            orig_gw_ws_acquire = env.gateway_app_mod.ws_acquire_target
            cold_entered = asyncio.Event()
            cold_release = asyncio.Event()
            hs_entered = asyncio.Event()
            hs_release = asyncio.Event()
            cold_gate_armed = True
            hs_gate_armed = True

            async def _gated_cold_start(env_id: str, *args: Any, **kwargs: Any) -> dict:
                nonlocal cold_gate_armed
                res = await orig_start_profile(env_id, *args, **kwargs)
                if cold_gate_armed and env_id == "env-01":
                    cold_gate_armed = False
                    cold_entered.set()
                    await cold_release.wait()
                return res

            async def _gated_gw_ws_acquire(
                app_obj: Any, env_id: str | None, lease_id: str | None, conn_id: str, **kwargs: Any
            ) -> tuple[str, int, str]:
                nonlocal hs_gate_armed
                res = await orig_gw_ws_acquire(app_obj, env_id, lease_id, conn_id, **kwargs)
                if hs_gate_armed and res[0] == "env-01":
                    hs_gate_armed = False
                    hs_entered.set()
                    await hs_release.wait()
                return res

            with mock.patch.object(env.fp_manager, "time", fake_time_t3), mock.patch.object(
                env.mgr, "start_profile", side_effect=_gated_cold_start
            ), mock.patch.object(env.gateway_app_mod, "ws_acquire_target", side_effect=_gated_gw_ws_acquire):
                ws1_task = asyncio.create_task(
                    client.ws_connect(f"ws://127.0.0.1:{env.gw_port}/{env.cdp_token}/p/env-01/devtools/browser/fake")
                )
                try:
                    # --- Phase 1: "acquiring" during >6s cold start ---
                    await asyncio.wait_for(cold_entered.wait(), timeout=5.0)
                    assert "env-01" in env.mgr.implicit_ws_slots
                    assert env.mgr.implicit_ws_slots["env-01"]["phase"] == "acquiring"

                    # Simulate 8.5s elapsed (>5s!) and 12 periodic background ws-sync ticks with empty connections
                    for _ in range(12):
                        clock_offset[0] += 8.5 / 12.0
                        await env.mgr.sync_ws_presence([])
                        await env.mgr.sync_ws_presence({"connections": {}})
                        await env.gateway_app_mod.sync_ws_presence_once(env.gw_app)

                    # (a) acquiring reservation MUST NOT be evicted
                    assert "env-01" in env.mgr.implicit_ws_slots, "sync_ws_presence prematurely evicted acquiring slot!"
                    assert env.mgr.implicit_ws_slots["env-01"]["phase"] == "acquiring"

                    # (b) 2nd unleased client attempting ws-acquire / WS connect MUST get 423 ENV_BUSY_IMPLICIT
                    async with client.post(
                        f"{env.mgr_base}/api/agent/ws-acquire",
                        json={"env_id": "env-01", "lease_id": "", "conn_id": "intruder-acquiring"},
                        headers=int_hdr,
                    ) as r_int1:
                        assert r_int1.status == 423
                        assert (await r_int1.json()).get("error_code") == "ENV_BUSY_IMPLICIT"

                    with pytest.raises(aiohttp.WSServerHandshakeError) as ws_err_acq:
                        await client.ws_connect(
                            f"ws://127.0.0.1:{env.gw_port}/{env.cdp_token}/p/env-01/devtools/browser/fake"
                        )
                    assert ws_err_acq.value.status == 423

                    # --- Phase 2: "handshaking" after ws-acquire returns, before Gateway reports conn_id in ws-sync ---
                    cold_release.set()
                    await asyncio.wait_for(hs_entered.wait(), timeout=5.0)
                    assert "env-01" in env.mgr.implicit_ws_slots
                    assert env.mgr.implicit_ws_slots["env-01"]["phase"] == "handshaking"

                    # Simulate another 6.5s elapsed (>5s, within 15s handshake window) + repeated ws-sync ticks
                    for _ in range(10):
                        clock_offset[0] += 6.5 / 10.0
                        await env.mgr.sync_ws_presence([])
                        await env.mgr.sync_ws_presence({"connections": {}})
                        await env.gateway_app_mod.sync_ws_presence_once(env.gw_app)

                    assert "env-01" in env.mgr.implicit_ws_slots, "sync_ws_presence prematurely evicted handshaking slot!"
                    assert env.mgr.implicit_ws_slots["env-01"]["phase"] == "handshaking"

                    async with client.post(
                        f"{env.mgr_base}/api/agent/ws-acquire",
                        json={"env_id": "env-01", "lease_id": "", "conn_id": "intruder-handshaking"},
                        headers=int_hdr,
                    ) as r_int2:
                        assert r_int2.status == 423
                        assert (await r_int2.json()).get("error_code") == "ENV_BUSY_IMPLICIT"

                    with pytest.raises(aiohttp.WSServerHandshakeError) as ws_err_hs:
                        await client.ws_connect(
                            f"ws://127.0.0.1:{env.gw_port}/{env.cdp_token}/p/env-01/devtools/browser/fake"
                        )
                    assert ws_err_hs.value.status == 423

                    # --- Phase 3: (c) Release handshake -> Client 1 connects, upgrades to active, disconnects & frees ---
                    hs_release.set()
                    ws1 = await asyncio.wait_for(ws1_task, timeout=5.0)

                    await env.gateway_app_mod.sync_ws_presence_once(env.gw_app)
                    assert env.mgr.implicit_ws_slots["env-01"]["phase"] == "active"

                    await ws1.send_json({"id": 301, "method": "Browser.getVersion"})
                    rep = await asyncio.wait_for(ws1.receive_json(), timeout=3.0)
                    assert rep.get("id") == 301
                    assert "Chrome/" in rep["result"]["product"]

                    await ws1.close()
                    for _ in range(50):
                        if "env-01" not in env.mgr.implicit_ws_slots:
                            break
                        await asyncio.sleep(0.005)
                    assert "env-01" not in env.mgr.implicit_ws_slots

                    # Subsequent client can now acquire cleanly
                    ws2 = await client.ws_connect(
                        f"ws://127.0.0.1:{env.gw_port}/{env.cdp_token}/p/env-01/devtools/browser/fake"
                    )
                    await ws2.close()
                finally:
                    cold_release.set()
                    hs_release.set()


def test_r2_t4_compose_enable_novnc_false_without_vnc_password() -> None:
    """T4: compose.yaml resolves cleanly when ENABLE_NOVNC=false and VNC_PASSWORD is unset (no ':?' block)."""
    compose_path = SERVER_DIR / "compose.yaml"
    raw = compose_path.read_text(encoding="utf-8")

    # 1) Must not enforce ':?' on VNC_PASSWORD
    assert "VNC_PASSWORD:?" not in raw
    assert 'VNC_PASSWORD: "${VNC_PASSWORD:-}"' in raw

    # 2) Strictly evaluate all ${VAR...} Compose interpolations with VNC_PASSWORD omitted
    interp_re = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?\?|:-|-)(.*?))?\}")

    def _interpolate_compose(text: str, env_map: dict[str, str]) -> str:
        def _sub(match: re.Match[str]) -> str:
            var = match.group(1)
            op = match.group(2)
            arg = match.group(3) or ""
            is_set = var in env_map
            val = env_map.get(var, "")
            if op == ":?":
                if not is_set or val == "":
                    raise ValueError(f"Missing required variable {var}: {arg}")
                return val
            if op == "?":
                if not is_set:
                    raise ValueError(f"Unset required variable {var}: {arg}")
                return val
            if op == ":-":
                return val if (is_set and val != "") else arg
            if op == "-":
                return val if is_set else arg
            return val

        return interp_re.sub(_sub, text)

    rendered = _interpolate_compose(
        raw,
        {
            "ENABLE_NOVNC": "false",
            "RDP_PASSWORD": "rdp_test_only_value",
            "ADMIN_PASSWORD": "admin_test_only_value",
            "MANAGER_INTERNAL_TOKEN": "internal_test_only_value",
            "CDP_TOKEN": "cdp_test_only_value",
        },
    )
    assert 'ENABLE_NOVNC: "false"' in rendered
    assert 'VNC_PASSWORD: ""' in rendered

    # Sanity check: omitting CDP_TOKEN or ADMIN_PASSWORD still fails-closed in Compose interpolation
    with pytest.raises(ValueError, match="CDP_TOKEN"):
        _interpolate_compose(
            raw,
            {
                "ENABLE_NOVNC": "false",
                "RDP_PASSWORD": "rdp_test_only_value",
                "ADMIN_PASSWORD": "admin_test_only_value",
                "MANAGER_INTERNAL_TOKEN": "internal_test_only_value",
            },
        )


def test_r2_t5_gateway_empty_cdp_token_fail_closed() -> None:
    """T5: Gateway startup (resolve_cdp_token / create_app / main) & check_token fail-closed on empty CDP_TOKEN."""
    import app as gw_mod

    with tempfile.TemporaryDirectory(prefix="fp_gw_t5_") as td:
        tok_file = Path(td) / "fp-internal.token"
        tok_file.write_text("int_" + secrets.token_hex(24) + "\n", encoding="utf-8")

        for bad_tok in ("", "   ", "\t\n  "):
            with mock.patch.dict(
                os.environ,
                {
                    "MANAGER_INTERNAL_TOKEN": "int_" + secrets.token_hex(16),
                    "CDP_TOKEN": bad_tok,
                },
                clear=False,
            ):
                reloaded = importlib.reload(gw_mod)
                with pytest.raises(RuntimeError, match="CDP_TOKEN"):
                    reloaded.resolve_cdp_token()
                with pytest.raises(RuntimeError, match="CDP_TOKEN"):
                    reloaded.resolve_cdp_token(bad_tok)
                with pytest.raises(RuntimeError, match="CDP_TOKEN"):
                    reloaded.create_app()
                with pytest.raises(RuntimeError, match="CDP_TOKEN"):
                    reloaded.create_app(cdp_token=bad_tok)
                with pytest.raises(SystemExit) as exit_info:
                    reloaded.main()
                assert exit_info.value.code == 1

                # check_token MUST also fail-closed with 403 even if called directly with empty CDP_TOKEN
                dummy_req = mock.Mock()
                dummy_req.app = {}
                dummy_req.match_info = {"token": ""}
                with pytest.raises(web.HTTPForbidden):
                    reloaded.check_token(dummy_req)
                dummy_req.match_info = {"token": "any-token"}
                with pytest.raises(web.HTTPForbidden):
                    reloaded.check_token(dummy_req)

        # Also test when CDP_TOKEN is completely absent from os.environ
        clean_env = {k: v for k, v in os.environ.items() if k != "CDP_TOKEN"}
        clean_env["FP_INTERNAL_TOKEN_FILE"] = str(tok_file)
        with mock.patch.dict(os.environ, clean_env, clear=True):
            reloaded_unset = importlib.reload(gw_mod)
            with pytest.raises(RuntimeError, match="CDP_TOKEN"):
                reloaded_unset.resolve_cdp_token()
            with pytest.raises(RuntimeError, match="CDP_TOKEN"):
                reloaded_unset.create_app()


@_async_test
async def test_r2_t6_unleased_cdp_http_write_mutual_exclusion() -> None:
    """T6: Unleased CDP HTTP write endpoints enforce mutual exclusion with active implicit WS and concurrent writes."""
    async with ClusterTestEnv() as env:
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as admin, aiohttp.ClientSession() as client:
            csrf = await env.admin_login(admin)
            adm_hdr = {"X-CSRF-Token": csrf}

            async with admin.patch(
                f"{env.mgr_base}/api/profiles/env-01",
                json={"agent_enabled": True},
                headers=adm_hdr,
            ) as r:
                assert r.status == 200
            async with admin.post(f"{env.mgr_base}/api/profiles/env-01/start", json={}, headers=adm_hdr) as r:
                assert r.status == 200

            chrome = env.chromes[19201]

            # --- 1) While Client 1 holds active implicit WS, Client 2 unleased HTTP writes get 423 ENV_BUSY_IMPLICIT ---
            ws1 = await client.ws_connect(
                f"ws://127.0.0.1:{env.gw_port}/{env.cdp_token}/p/env-01/devtools/browser/fake"
            )
            try:
                new_before = chrome.new_tab_count
                closed_before = list(chrome.closed_targets)
                activated_before = list(chrome.activated_targets)

                write_probes = [
                    ("PUT", f"{env.gw_cdp_base}/p/env-01/json/new"),
                    ("GET", f"{env.gw_cdp_base}/p/env-01/json/new?https://example.test"),
                    ("GET", f"{env.gw_cdp_base}/p/env-01/json/close/t1"),
                    ("GET", f"{env.gw_cdp_base}/p/env-01/json/activate/t1"),
                ]
                for method, url in write_probes:
                    async with client.request(method, url) as r_w:
                        assert r_w.status == 423, f"Expected 423 for {method} {url} during active WS, got {r_w.status}"
                        err_w = await r_w.json()
                        assert err_w.get("error_code") == "ENV_BUSY_IMPLICIT"

                # Readonly discovery endpoint remains accessible without mutating browser state
                async with client.get(f"{env.gw_cdp_base}/p/env-01/json/version") as r_ro:
                    assert r_ro.status == 200

                assert chrome.new_tab_count == new_before
                assert chrome.closed_targets == closed_before
                assert chrome.activated_targets == activated_before
            finally:
                await ws1.close()

            for _ in range(50):
                if "env-01" not in env.mgr.implicit_ws_slots:
                    break
                await asyncio.sleep(0.005)
            assert "env-01" not in env.mgr.implicit_ws_slots

            # --- 2) With NO active WS, 2 concurrent unleased json/new via Barrier + Event strictly exclude each other ---
            entered_new = asyncio.Event()
            release_new = asyncio.Event()
            chrome.http_new_gate = (entered_new, release_new)
            barrier = asyncio.Barrier(2)
            base_new_cnt = chrome.new_tab_count

            async def _concurrent_json_new() -> tuple[int, dict[str, Any]]:
                await barrier.wait()
                async with client.put(f"{env.gw_cdp_base}/p/env-01/json/new") as resp:
                    return resp.status, await resp.json()

            t_a = asyncio.create_task(_concurrent_json_new())
            t_b = asyncio.create_task(_concurrent_json_new())

            # Wait until winner enters upstream /json/new handler holding the implicit http_write slot,
            # and wait until loser completes with 423 before releasing winner!
            await asyncio.wait_for(entered_new.wait(), timeout=5.0)
            done_first, pending_winner = await asyncio.wait(
                {t_a, t_b},
                return_when=asyncio.FIRST_COMPLETED,
                timeout=5.0,
            )
            assert len(done_first) == 1, "Expected concurrent loser to fail immediately with 423 while winner holds slot!"
            loser_status, loser_body = next(iter(done_first)).result()
            assert loser_status == 423
            assert loser_body.get("error_code") == "ENV_BUSY_IMPLICIT"

            chrome.http_new_gate = None
            release_new.set()
            winner_status, winner_body = await asyncio.wait_for(next(iter(pending_winner)), timeout=5.0)
            assert winner_status == 200
            assert "id" in winner_body
            assert chrome.new_tab_count == base_new_cnt + 1

            # --- 3) After winner releases slot in finally, subsequent unleased HTTP write calls succeed again ---
            assert "env-01" not in env.mgr.implicit_ws_slots
            async with client.put(f"{env.gw_cdp_base}/p/env-01/json/new") as r_after_new:
                assert r_after_new.status == 200
            async with client.get(f"{env.gw_cdp_base}/p/env-01/json/activate/t1") as r_after_act:
                assert r_after_act.status == 200
            async with client.get(f"{env.gw_cdp_base}/p/env-01/json/close/t1") as r_after_cls:
                assert r_after_cls.status == 200
            assert chrome.activated_targets == ["t1"]
            assert chrome.closed_targets == ["t1"]


# ===========================================================================
# 5. Round-3 Release Finalization Regression Suite (T7 .. T8)
# ===========================================================================

@_async_test
async def test_r3_t7_stopped_profile_apply_immediately_saves_without_launching() -> None:
    """T7: Stopped workspace + apply_immediately=True validates and saves config without launching Chrome."""
    async with ClusterTestEnv() as env:
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as admin:
            csrf = await env.admin_login(admin)
            hdr = {"X-CSRF-Token": csrf}
            relay_port_02 = 19202 + env.relay_offset

            # Ensure env-02 is stopped initially
            async with admin.post(f"{env.mgr_base}/api/profiles/env-02/stop", json={}, headers=hdr) as r_stop:
                assert r_stop.status == 200
            assert "env-02" not in env.mgr.runtimes
            assert 19202 not in env.chromes
            assert relay_port_02 not in env.singbox.listeners

            # 1) PATCH stopped env-02 with apply_immediately=True -> saves config, stays stopped, needs_restart=False
            async with admin.patch(
                f"{env.mgr_base}/api/profiles/env-02",
                json={
                    "proxy": PROXY_B,
                    "seed": 505001,
                    "platform": "macos",
                    "lang": "ja-JP",
                    "timezone": "Asia/Tokyo",
                    "notes": "stopped-immediate-save",
                    "apply_immediately": True,
                },
                headers=hdr,
            ) as r_patch:
                assert r_patch.status == 200
                p2 = (await r_patch.json())["profile"]
                assert p2["running"] is False, f"Stopped workspace must NOT be started by apply_immediately: {p2}"
                assert p2["pid"] is None
                assert p2["needs_restart"] is False
                assert p2["proxy_apply_status"] == "configured"
                assert "proxy-b.example.test" in p2["proxy_masked"]
                assert p2["seed"] == 505001
                assert p2["platform"] == "macos"

            assert "env-02" not in env.mgr.runtimes
            assert 19202 not in env.chromes
            assert relay_port_02 not in env.singbox.listeners
            disk_p2 = next(
                p for p in json.loads(env.fp_manager.PROFILES_FILE.read_text(encoding="utf-8"))["profiles"] if p["id"] == "env-02"
            )
            assert disk_p2["proxy"] == PROXY_B
            assert disk_p2["seed"] == 505001

            # 2) Invalid proxy on stopped env-02 with apply_immediately=True -> atomically rejected (400), still stopped
            async with admin.patch(
                f"{env.mgr_base}/api/profiles/env-02",
                json={
                    "proxy": PROXY_BAD_CHECK,
                    "seed": 999999,
                    "notes": "must-not-save",
                    "apply_immediately": True,
                },
                headers=hdr,
            ) as r_bad:
                assert r_bad.status == 400
            assert "env-02" not in env.mgr.runtimes
            assert env.mgr.find_profile("env-02")["proxy"] == PROXY_B
            assert env.mgr.find_profile("env-02")["seed"] == 505001

            # 3) Next manual start naturally applies saved configuration
            async with admin.post(f"{env.mgr_base}/api/profiles/env-02/start", json={}, headers=hdr) as r_start:
                assert r_start.status == 200
            async with admin.get(f"{env.mgr_base}/api/profiles/env-02") as r_get:
                p2_run = await r_get.json()
                assert p2_run["running"] is True
                assert p2_run["needs_restart"] is False
                assert p2_run["proxy_apply_status"] == "applied"
            assert env.chromes[19202].proxy_arg == f"http://127.0.0.1:{relay_port_02}"
            assert env.singbox.upstream_by_port.get(relay_port_02) == "proxy-b.example.test"


@_async_test
async def test_r3_t8_ws_sync_serialization_and_out_of_order_boot_seq_guard() -> None:
    """T8: Gateway ws_sync_lock serializes sync_ws_presence_once and Manager rejects stale seq while resetting on new boot_id."""
    async with ClusterTestEnv() as env:
        int_hdr = {"X-Internal-Token": env.internal_token}
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as admin, aiohttp.ClientSession() as client:
            csrf = await env.admin_login(admin)
            adm_hdr = {"X-CSRF-Token": csrf}

            async with admin.patch(
                f"{env.mgr_base}/api/profiles/env-01",
                json={"agent_enabled": True},
                headers=adm_hdr,
            ) as r:
                assert r.status == 200
            async with admin.post(f"{env.mgr_base}/api/profiles/env-01/start", json={}, headers=adm_hdr) as r:
                assert r.status == 200

            assert isinstance(env.gw_app.get("ws_sync_lock"), asyncio.Lock)
            gw_boot = str(env.gw_app.get("gateway_boot_id") or "")
            assert len(gw_boot) == 16

            # 1) Verify Gateway ws_sync_lock serializes concurrent sync_ws_presence_once calls & sends monotonic seq
            ws1 = await client.ws_connect(
                f"ws://127.0.0.1:{env.gw_port}/{env.cdp_token}/p/env-01/devtools/browser/fake"
            )
            try:
                gw_sess = env.gw_app["session"]
                orig_post = gw_sess.post
                in_flight = 0
                max_in_flight = 0
                observed_seqs: list[int] = []
                first_entered = asyncio.Event()
                allow_first_exit = asyncio.Event()
                gated_once = False

                def _hooked_post(url: str, *args: Any, **kwargs: Any) -> Any:
                    if not str(url).endswith("/api/internal/ws-sync"):
                        return orig_post(url, *args, **kwargs)

                    class _PostCtx:
                        def __init__(self) -> None:
                            self._inner: Any = None

                        async def __aenter__(self) -> Any:
                            nonlocal in_flight, max_in_flight, gated_once
                            in_flight += 1
                            max_in_flight = max(max_in_flight, in_flight)
                            pkt = kwargs.get("json") or {}
                            if isinstance(pkt, dict) and isinstance(pkt.get("seq"), int):
                                observed_seqs.append(int(pkt["seq"]))
                            if not gated_once:
                                gated_once = True
                                first_entered.set()
                                await allow_first_exit.wait()
                            self._inner = orig_post(url, *args, **kwargs)
                            return await self._inner.__aenter__()

                        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
                            nonlocal in_flight
                            try:
                                return await self._inner.__aexit__(exc_type, exc, tb)
                            finally:
                                in_flight -= 1

                    return _PostCtx()

                with mock.patch.object(gw_sess, "post", side_effect=_hooked_post):
                    sync_tasks = [
                        asyncio.create_task(env.gateway_app_mod.sync_ws_presence_once(env.gw_app))
                        for _ in range(5)
                    ]
                    await asyncio.wait_for(first_entered.wait(), timeout=5.0)
                    await asyncio.sleep(0)
                    assert max_in_flight == 1, f"ws_sync_lock failed to serialize concurrent syncs: {max_in_flight}"
                    allow_first_exit.set()
                    await asyncio.gather(*sync_tasks)

                assert max_in_flight == 1
                assert len(observed_seqs) >= 5
                assert observed_seqs == sorted(observed_seqs) and len(set(observed_seqs)) == len(observed_seqs)

                # 2) Out-of-order / duplicate sequence numbers for same boot_id MUST be ignored without mutating state
                async with env.gw_app["ws_sync_lock"]:
                    assert env.mgr.last_ws_boot_id == gw_boot
                    cur_seq = env.mgr.last_ws_seq
                    assert cur_seq >= observed_seqs[-1]
                    active_cid = env.mgr.implicit_ws_slots["env-01"]["conn_id"]
                    assert env.mgr.ws_stats["env-01"]["active_ws"] == 1
                    assert env.mgr.implicit_ws_slots["env-01"].get("missing_since_mono") is None

                    for stale_seq in (cur_seq - 1, cur_seq):
                        async with client.post(
                            f"{env.mgr_base}/api/internal/ws-sync",
                            json={"boot_id": gw_boot, "seq": stale_seq, "connections": {}},
                            headers=int_hdr,
                        ) as r_stale:
                            assert r_stale.status == 200
                            stale_body = await r_stale.json()
                            assert stale_body.get("ignored_stale") is True
                            assert stale_body.get("directives") == {}

                    # Manager WS stats and implicit slot MUST remain completely untouched by stale empty snapshot!
                    assert env.mgr.last_ws_boot_id == gw_boot
                    assert env.mgr.last_ws_seq == cur_seq
                    assert env.mgr.ws_stats.get("env-01", {}).get("active_ws") == 1
                    assert env.mgr.implicit_ws_slots["env-01"]["conn_id"] == active_cid
                    assert env.mgr.implicit_ws_slots["env-01"].get("missing_since_mono") is None
            finally:
                await ws1.close()

            for _ in range(50):
                if "env-01" not in env.mgr.implicit_ws_slots:
                    break
                await asyncio.sleep(0.005)

            # 3) Newer seq on same boot_id applies normally, then new boot_id (container restart) resets seq tracking
            async with env.gw_app["ws_sync_lock"]:
                next_seq = env.mgr.last_ws_seq + 10
                async with client.post(
                    f"{env.mgr_base}/api/internal/ws-sync",
                    json={
                        "boot_id": gw_boot,
                        "seq": next_seq,
                        "connections": {
                            "env-01": {
                                "active_ws": 3,
                                "readonly_ws": 2,
                                "implicit_ws": 0,
                                "implicit_conn_ids": [],
                                "touch_lease_ids": [],
                            }
                        },
                    },
                    headers=int_hdr,
                ) as r_newer:
                    assert r_newer.status == 200
                    newer_body = await r_newer.json()
                    assert not newer_body.get("ignored_stale")
                assert env.mgr.last_ws_seq == next_seq
                assert env.mgr.ws_stats["env-01"]["active_ws"] == 3

                # Simulate fp-gateway container restart with a fresh boot_id starting back at seq=1 (< next_seq!)
                restarted_boot = secrets.token_hex(8)
                assert restarted_boot != gw_boot
                async with client.post(
                    f"{env.mgr_base}/api/internal/ws-sync",
                    json={
                        "boot_id": restarted_boot,
                        "seq": 1,
                        "connections": {
                            "env-01": {
                                "active_ws": 1,
                                "readonly_ws": 1,
                                "implicit_ws": 0,
                                "implicit_conn_ids": [],
                                "touch_lease_ids": [],
                            }
                        },
                    },
                    headers=int_hdr,
                ) as r_reboot:
                    assert r_reboot.status == 200
                    reboot_body = await r_reboot.json()
                    assert not reboot_body.get("ignored_stale")

                assert env.mgr.last_ws_boot_id == restarted_boot
                assert env.mgr.last_ws_seq == 1
                assert env.mgr.ws_stats["env-01"]["active_ws"] == 1
                assert env.mgr.ws_stats["env-01"]["readonly_ws"] == 1


# ===========================================================================
# 6. v2.0.2 Unified SSO (forward_auth + /api/auth/vnc-credential + unlink)
# ===========================================================================

@_async_test
async def test_sso_forward_auth_and_vnc_credential_handoff() -> None:
    """Verify Caddy forward_auth /api/auth/verify, CSRF-protected /api/auth/vnc-credential, and secret file unlink."""
    test_vnc_pw = "VncSso_" + secrets.token_hex(8)

    with mock.patch.dict(os.environ, {"VNC_PASSWORD": "", "VNC_PW": ""}, clear=False):
        async with ClusterTestEnv(vnc_secret_file_content=test_vnc_pw) as env:
            # 1) Startup MUST read /run/fp-vnc.secret into memory and unlink the file immediately
            assert not env.vnc_secret_path.exists(), "VNC secret file was NOT unlinked during startup!"
            assert env.mgr.get_vnc_secret() == test_vnc_pw

            # Chrome child processes must never inherit VNC/admin/internal credentials
            await env.mgr.start_profile("env-01", focus_window=False)
            spawned_env = env.chromes[19201].spawned_env
            for secret_key in (
                "ADMIN_PASSWORD",
                "MANAGER_INTERNAL_TOKEN",
                "CDP_TOKEN",
                "VNC_PASSWORD",
                "VNC_PW",
                "RDP_PASSWORD",
                "FP_VNC_SECRET_FILE",
            ):
                assert secret_key not in spawned_env, f"Browser child process leaked {secret_key}!"

            async with aiohttp.ClientSession() as anon:
                # 2) Unauthenticated /api/auth/verify for WebSocket & non-HTML MUST return 401 (hard block)
                ws_cases = [
                    (
                        "/api/auth/verify?next=/websockify",
                        {"Upgrade": "websocket", "Connection": "Upgrade", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="},
                    ),
                    (
                        "/api/auth/verify?next=/websockify",
                        {"Accept": "text/html", "Upgrade": "websocket"},
                    ),
                    (
                        "/api/auth/verify?next=/websockify",
                        {"Accept": "text/html", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="},
                    ),
                    (
                        "/api/auth/verify?next=/websockify",
                        {"Accept": "text/html", "X-Forwarded-Uri": "/websockify"},
                    ),
                    (
                        "/api/auth/verify?next=/",
                        {"Accept": "*/*"},
                    ),
                    (
                        "/api/auth/verify?next=/",
                        {"Accept": "application/json"},
                    ),
                    (
                        "/api/auth/verify?next=/",
                        {"Accept": "text/html", "X-Forwarded-Method": "POST"},
                    ),
                ]
                for req_path, req_hdrs in ws_cases:
                    async with anon.get(f"{env.mgr_base}{req_path}", headers=req_hdrs, allow_redirects=False) as r:
                        assert r.status == 401, f"Expected 401 for {req_path} hdrs={req_hdrs}, got {r.status}"
                        assert "WWW-Authenticate" not in r.headers
                        assert "no-store" in r.headers.get("Cache-Control", "").lower()

                # 3) Unauthenticated HTML browser navigation -> 302 to /panel/?next=<safe>
                async with anon.get(
                    f"{env.mgr_base}/api/auth/verify?next=/",
                    headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
                    allow_redirects=False,
                ) as r_html:
                    assert r_html.status == 302
                    assert r_html.headers.get("Location") == "/panel/?next=/"
                    assert "WWW-Authenticate" not in r_html.headers
                    assert "no-store" in r_html.headers.get("Cache-Control", "").lower()

                # Caddy forward_auth style ?next={uri} with query parameters preserved via X-Forwarded-Uri
                orig_uri = "/vnc.html?autoconnect=true&resize=remote"
                async with anon.get(
                    f"{env.mgr_base}/api/auth/verify?next={orig_uri}",
                    headers={"Accept": "text/html", "X-Forwarded-Uri": orig_uri},
                    allow_redirects=False,
                ) as r_qs:
                    assert r_qs.status == 302
                    assert r_qs.headers.get("Location") == "/panel/?next=/vnc.html%3Fautoconnect%3Dtrue%26resize%3Dremote"

                # Compatibility fallback to X-Forwarded-Uri when ?next= is omitted
                async with anon.get(
                    f"{env.mgr_base}/api/auth/verify",
                    headers={"Accept": "text/html", "X-Forwarded-Uri": "/vnc.html"},
                    allow_redirects=False,
                ) as r_xfu:
                    assert r_xfu.status == 302
                    assert r_xfu.headers.get("Location") == "/panel/?next=/vnc.html"

                # 4) Open-redirect & CRLF injection vectors MUST be sanitized back to /panel/?next=/
                evil_nexts = [
                    "//evil.com",
                    "///evil.com/phish",
                    "https://evil.com/login",
                    "http://evil.com",
                    "javascript:alert(1)",
                    "/\\evil.com",
                    "/%5cevil.com",
                    "/%2fevil.com",
                    "/http://evil.com",
                    "/foo%0d%0aSet-Cookie:pwn=1",
                ]
                for evil in evil_nexts:
                    q_evil = urllib.parse.quote(evil, safe="")
                    async with anon.get(
                        f"{env.mgr_base}/api/auth/verify?next={q_evil}",
                        headers={"Accept": "text/html"},
                        allow_redirects=False,
                    ) as r_evil:
                        assert r_evil.status == 302, f"Expected 302 for evil next={evil!r}, got {r_evil.status}"
                        assert r_evil.headers.get("Location") == "/panel/?next=/", (
                            f"Open redirect not blocked for {evil!r}: got {r_evil.headers.get('Location')!r}"
                        )

                # 5) Unauthenticated /api/auth/vnc-credential MUST return 401
                async with anon.post(f"{env.mgr_base}/api/auth/vnc-credential", json={}) as r_unauth_vnc:
                    assert r_unauth_vnc.status == 401

                # Web UI HTML contains safe next-redirect logic, remote desktop link & unified tab identity (unauthenticated SSR -> login gate, zero profile/csrf leak)
                async with anon.get(f"{env.mgr_base}/") as r_ui:
                    assert r_ui.status == 200
                    assert "no-store" in r_ui.headers.get("Cache-Control", "").lower()
                    ui_html = await r_ui.text()
                    assert "<title>登录 · 指纹控制台</title>" in ui_html
                    assert 'id="loginGate" class="login-gate" style="display:flex"' in ui_html
                    assert 'id="appShell" class="shell" style="display:none"' in ui_html
                    assert '"authenticated":false' in ui_html
                    assert '"csrf_token"' not in ui_html
                    assert 'rel="icon" type="image/svg+xml"' in ui_html
                    assert "getSafeNextUrl" in ui_html
                    assert "window.location.replace(nextUrl)" in ui_html
                    assert 'href="/"' in ui_html
                    assert "远程桌面" in ui_html

                async with anon.get(f"{env.mgr_base}/fp-check") as r_fp:
                    assert r_fp.status == 200
                    fp_html = await r_fp.text()
                    assert "<title>指纹核验</title>" in fp_html
                    assert 'rel="icon" type="image/svg+xml"' in fp_html

                for fav_path in ("/favicon.svg", "/favicon.ico"):
                    async with anon.get(f"{env.mgr_base}{fav_path}") as r_fav:
                        assert r_fav.status == 200
                        assert "image/svg+xml" in r_fav.headers.get("Content-Type", "").lower()
                        assert "<svg" in (await r_fav.text())

                entrypoint_src = (REPO_ROOT / "server" / "entrypoint.sh").read_text(encoding="utf-8")
                novnc_assets_dir = REPO_ROOT / "server" / "novnc_assets"
                assert '-desktop "Fingerprint Browser"' in entrypoint_src
                assert "fp-favicon.svg" in entrypoint_src
                assert "fp-ui.css" in entrypoint_src
                assert "patch_vnc_html.py" in entrypoint_src
                assert "-SecurityTypes VncAuth" in entrypoint_src

                css_src = (novnc_assets_dir / "fp-ui.css").read_text(encoding="utf-8")
                idx_src = (novnc_assets_dir / "index.html").read_text(encoding="utf-8")
                def_src = (novnc_assets_dir / "defaults.json").read_text(encoding="utf-8")
                patcher_path = novnc_assets_dir / "patch_vnc_html.py"
                patcher_src = patcher_path.read_text(encoding="utf-8")

                assert '@charset "UTF-8";' in css_src
                assert "<title>指纹桌面</title>" in idx_src
                assert '<meta charset="utf-8">' in idx_src
                assert 'href="fp-favicon.svg?v=215"' in idx_src
                assert 'ASSET_VER = "215"' in patcher_src
                assert "?v=210" not in patcher_src and "?v=210" not in idx_src
                assert "?v=214" not in patcher_src and "?v=214" not in idx_src
                assert 'vnc.html?autoconnect=true&resize=scale' in idx_src
                assert 'localStorage.removeItem("password")' in idx_src
                assert 'localStorage.setItem("resize", "scale")' in idx_src
                assert 'localStorage.setItem("view_clip", "false")' in idx_src
                assert 'localStorage.removeItem("noVNC_setting_password")' in idx_src
                assert 'localStorage.removeItem("noVNC_setting_resize")' in idx_src
                assert 'localStorage.removeItem("noVNC_setting_clip")' in idx_src
                assert '{"resize": "scale"}' in def_src

                spec_patcher = importlib.util.spec_from_file_location("fp_novnc_patcher", str(patcher_path))
                assert spec_patcher is not None and spec_patcher.loader is not None
                patcher_mod = importlib.util.module_from_spec(spec_patcher)
                spec_patcher.loader.exec_module(patcher_mod)

                sample_vnc_html = (
                    '<!DOCTYPE html>\n'
                    '<html lang="en" class="noVNC_loading">\n'
                    '<head>\n'
                    '    <!-- upstream noVNC header without meta charset -->\n'
                    '    <title>noVNC</title>\n'
                    '    <meta name="theme-color" content="#313131">\n'
                    '    <link rel="stylesheet" href="app/styles/input.css">\n'
                    '    <script type="module" src="app/error-handler.js"></script>\n'
                    '</head>\n<body></body>\n</html>\n'
                )
                # 5a) Empty/missing {app,core,vendor} dirs -> clean patch with zero modulepreload tags & byte-identical 2nd run
                with tempfile.TemporaryDirectory() as novnc_td:
                    fake_vnc = Path(novnc_td) / "vnc.html"
                    fake_vnc.write_text(sample_vnc_html, encoding="utf-8")
                    patcher_mod.patch_vnc_html_file(fake_vnc)
                    first_empty_bytes = fake_vnc.read_bytes()
                    patcher_mod.patch_vnc_html_file(fake_vnc)
                    patched_bytes = fake_vnc.read_bytes()
                    assert patched_bytes == first_empty_bytes
                    patched_html = patched_bytes.decode("utf-8")
                    assert patched_html.count('<meta charset="utf-8">') == 1
                    assert re.search(r'<head>\s*<meta charset="utf-8">', patched_html) is not None
                    charset_pos = patched_bytes.find(b'<meta charset="utf-8">')
                    title_pos = patched_bytes.find("<title>指纹桌面</title>".encode("utf-8"))
                    assert 0 <= charset_pos < title_pos and charset_pos < 1024
                    assert '<html lang="zh-CN" class="noVNC_loading">' in patched_html
                    assert 'data-fp-preload="1"' not in patched_html
                    assert 'href="fp-favicon.svg?v=215"' in patched_html
                    assert 'href="fp-ui.css?v=215"' in patched_html
                    assert 'src="fp-sso.js?v=215"' in patched_html

                # 5b) Populated {app,core,vendor} dirs -> ONLY the 5 curated core ESM modules are preloaded (plus is_file guard)
                with tempfile.TemporaryDirectory() as novnc_pop_td:
                    pop_root = Path(novnc_pop_td)
                    pop_vnc = pop_root / "vnc.html"
                    pop_vnc.write_text(sample_vnc_html, encoding="utf-8")
                    for rel_f in (
                        "app/ui.js",
                        "app/webutil.js",
                        "app/localization.js",
                        "core/rfb.js",
                        "core/util/logging.js",
                        "app/nested/helper.js",
                        "vendor/pako/lib/inflate.js",
                        "app/styles/input.css",
                        "core/config.json",
                        "vendor/readme.txt",
                    ):
                        fp = pop_root / rel_f
                        fp.parent.mkdir(parents=True, exist_ok=True)
                        fp.write_text("// stub\n", encoding="utf-8")
                    # Directory literally named *.js must be excluded by is_file() guard
                    (pop_root / "app" / "fake-dir.js").mkdir(parents=True, exist_ok=True)

                    patcher_mod.patch_vnc_html_file(pop_vnc)
                    first_pop_bytes = pop_vnc.read_bytes()
                    patcher_mod.patch_vnc_html_file(pop_vnc)
                    second_pop_bytes = pop_vnc.read_bytes()
                    assert second_pop_bytes == first_pop_bytes

                    pop_html = second_pop_bytes.decode("utf-8")
                    assert pop_html.count('<meta charset="utf-8">') == 1
                    assert re.search(r'<head>\s*<meta charset="utf-8">', pop_html) is not None
                    pop_charset_pos = second_pop_bytes.find(b'<meta charset="utf-8">')
                    pop_title_pos = second_pop_bytes.find("<title>指纹桌面</title>".encode("utf-8"))
                    assert 0 <= pop_charset_pos < pop_title_pos and pop_charset_pos < 1024

                    preload_hrefs = re.findall(
                        r'<link rel="modulepreload" data-fp-preload="1" href="([^"]+)">',
                        pop_html,
                    )
                    assert preload_hrefs == [
                        "app/ui.js",
                        "app/webutil.js",
                        "app/localization.js",
                        "core/rfb.js",
                        "core/util/logging.js",
                    ]
                    assert "app/nested/helper.js" not in preload_hrefs
                    assert "vendor/pako/lib/inflate.js" not in preload_hrefs
                    assert "app/fake-dir.js" not in preload_hrefs
                    assert "app/styles/input.css" not in preload_hrefs
                    assert "core/config.json" not in preload_hrefs
                    assert "vendor/readme.txt" not in preload_hrefs

                    css_pos = pop_html.index('href="fp-ui.css?v=215"')
                    first_preload_pos = pop_html.index('data-fp-preload="1"')
                    last_preload_pos = pop_html.rindex('data-fp-preload="1"')
                    sso_pos = pop_html.index('src="fp-sso.js?v=215"')
                    assert css_pos < first_preload_pos <= last_preload_pos < sso_pos
                    assert 'href="fp-favicon.svg?v=215"' in pop_html

                # 5c) If one of the 5 curated paths is a directory rather than a regular file, is_file() skips it
                with tempfile.TemporaryDirectory() as novnc_dir_td:
                    dir_root = Path(novnc_dir_td)
                    dir_vnc = dir_root / "vnc.html"
                    dir_vnc.write_text(sample_vnc_html, encoding="utf-8")
                    (dir_root / "app" / "ui.js").mkdir(parents=True, exist_ok=True)
                    (dir_root / "core").mkdir(parents=True, exist_ok=True)
                    (dir_root / "core" / "rfb.js").write_text("// stub\n", encoding="utf-8")
                    patcher_mod.patch_vnc_html_file(dir_vnc)
                    dir_preloads = re.findall(
                        r'<link rel="modulepreload" data-fp-preload="1" href="([^"]+)">',
                        dir_vnc.read_text(encoding="utf-8"),
                    )
                    assert dir_preloads == ["core/rfb.js"]

            # 6) Authenticated session -> SSR zero-flash console + /api/auth/verify 200 + /api/auth/vnc-credential CSRF checks
            jar = aiohttp.CookieJar(unsafe=True)
            async with aiohttp.ClientSession(cookie_jar=jar) as admin_sess:
                csrf = await env.admin_login(admin_sess)

                # Authenticated GET / directly renders appShell (zero login gate flash) + pre-hydrated profiles
                async with admin_sess.get(f"{env.mgr_base}/", allow_redirects=False) as r_authed_ui:
                    assert r_authed_ui.status == 200
                    assert "no-store" in r_authed_ui.headers.get("Cache-Control", "").lower()
                    assert "cookie" in r_authed_ui.headers.get("Vary", "").lower()
                    authed_html = await r_authed_ui.text()
                    assert "<title>指纹控制台</title>" in authed_html
                    assert 'id="loginGate" class="login-gate" style="display:none"' in authed_html
                    assert 'id="appShell" class="shell" style="display:flex"' in authed_html
                    assert '"authenticated":true' in authed_html
                    assert '"initial_data":' in authed_html

                # Authenticated GET /?next=/ skips HTML completely via instant 302
                async with admin_sess.get(f"{env.mgr_base}/?next=/", allow_redirects=False) as r_authed_next:
                    assert r_authed_next.status == 302
                    assert r_authed_next.headers.get("Location") == "/"

                # Authenticated open-redirect attempt still sanitized to /
                async with admin_sess.get(f"{env.mgr_base}/?next=//evil.example/pwn", allow_redirects=False) as r_authed_evil:
                    assert r_authed_evil.status == 302
                    assert r_authed_evil.headers.get("Location") == "/"

                # Authenticated ?next=/panel/ does not loop
                async with admin_sess.get(f"{env.mgr_base}/?next=/panel/", allow_redirects=False) as r_authed_self:
                    assert r_authed_self.status == 200

                async with admin_sess.get(
                    f"{env.mgr_base}/api/auth/verify?next=/",
                    headers={"Accept": "text/html"},
                    allow_redirects=False,
                ) as r_ok_html:
                    assert r_ok_html.status == 200
                    assert (await r_ok_html.json()).get("ok") is True

                async with admin_sess.get(
                    f"{env.mgr_base}/api/auth/verify?next=/websockify",
                    headers={"Upgrade": "websocket", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="},
                    allow_redirects=False,
                ) as r_ok_ws:
                    assert r_ok_ws.status == 200
                    assert (await r_ok_ws.json()).get("ok") is True

                # Missing or wrong CSRF token -> 403
                for bad_hdr in ({}, {"X-CSRF-Token": "wrong-csrf-token"}):
                    async with admin_sess.post(
                        f"{env.mgr_base}/api/auth/vnc-credential",
                        json={},
                        headers=bad_hdr,
                    ) as r_csrf:
                        assert r_csrf.status == 403, f"Expected 403 without valid CSRF, got {r_csrf.status}"

                # GET method disallowed on vnc-credential
                async with admin_sess.get(f"{env.mgr_base}/api/auth/vnc-credential") as r_get_vnc:
                    assert r_get_vnc.status == 404

                # Valid Cookie + valid CSRF -> 200 + Cache-Control: no-store + exact VNC secret
                async with admin_sess.post(
                    f"{env.mgr_base}/api/auth/vnc-credential",
                    json={},
                    headers={"X-CSRF-Token": csrf},
                ) as r_vnc:
                    assert r_vnc.status == 200
                    assert "no-store" in r_vnc.headers.get("Cache-Control", "").lower()
                    vdata = await r_vnc.json()
                    assert vdata == {"ok": True, "password": test_vnc_pw}

                # Logout immediately revokes both /api/auth/verify and /api/auth/vnc-credential
                async with admin_sess.post(
                    f"{env.mgr_base}/api/auth/logout",
                    json={},
                    headers={"X-CSRF-Token": csrf},
                ) as r_lo:
                    assert r_lo.status == 200

                async with admin_sess.get(
                    f"{env.mgr_base}/api/auth/verify?next=/",
                    headers={"Accept": "text/html"},
                    allow_redirects=False,
                ) as r_after_html:
                    assert r_after_html.status == 302
                    assert r_after_html.headers.get("Location") == "/panel/?next=/"

                async with admin_sess.get(
                    f"{env.mgr_base}/api/auth/verify?next=/websockify",
                    headers={"Upgrade": "websocket"},
                    allow_redirects=False,
                ) as r_after_ws:
                    assert r_after_ws.status == 401

                async with admin_sess.post(
                    f"{env.mgr_base}/api/auth/vnc-credential",
                    json={},
                    headers={"X-CSRF-Token": csrf},
                ) as r_after_vnc:
                    assert r_after_vnc.status == 401

        # 7) When VNC is disabled (no secret file & no env password), /api/auth/vnc-credential returns 404
        async with ClusterTestEnv(vnc_secret_file_content=None) as env_novnc:
            assert env_novnc.mgr.get_vnc_secret() == ""
            jar2 = aiohttp.CookieJar(unsafe=True)
            async with aiohttp.ClientSession(cookie_jar=jar2) as admin_sess:
                csrf2 = await env_novnc.admin_login(admin_sess)
                async with admin_sess.post(
                    f"{env_novnc.mgr_base}/api/auth/vnc-credential",
                    json={},
                    headers={"X-CSRF-Token": csrf2},
                ) as r_404:
                    assert r_404.status == 404
                    d404 = await r_404.json()
                    assert d404.get("error_code") == "VNC_DISABLED"

    # 8) Verify entrypoint.sh & novnc_assets security invariants (VncAuth enforced, secret handoff before unset, no URL/storage password)
    entry_txt = (SERVER_DIR / "entrypoint.sh").read_text(encoding="utf-8")
    sso_js_txt = (SERVER_DIR / "novnc_assets" / "fp-sso.js").read_text(encoding="utf-8")
    assert "-SecurityTypes VncAuth -PasswordFile /tmp/.vncpasswd" in entry_txt
    assert "-SecurityTypes None" not in entry_txt
    assert "/run/fp-vnc.secret" in entry_txt
    secret_write_pos = entry_txt.index('printf \'%s\' "$VNC_PASSWORD" > /run/fp-vnc.secret')
    unset_after_write = entry_txt.index("unset VNC_PASSWORD VNC_PW", secret_write_pos)
    assert secret_write_pos < unset_after_write
    assert "/panel/api/auth/session" in sso_js_txt
    assert "/panel/api/auth/vnc-credential" in sso_js_txt
    assert "sendCredentials" in sso_js_txt
    assert "?password=" not in entry_txt and "#password=" not in entry_txt
    assert "?password=" not in sso_js_txt and "#password=" not in sso_js_txt


@_async_test
async def test_workspace_tags_end_to_end_and_filter_bar_ui() -> None:
    """Verify workspace tags CRUD, normalization, Gateway/MCP tag exposure & filtering, and UI filter-bar layout."""
    async with ClusterTestEnv() as env:
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as admin_sess, aiohttp.ClientSession() as agent_sess:
            csrf = await env.admin_login(admin_sess)
            hdr = {"X-CSRF-Token": csrf}

            # 1) Create & update with tags (dedup, strip leading '#', preserve order)
            async with admin_sess.patch(
                f"{env.mgr_base}/api/profiles/env-01",
                json={"agent_enabled": True, "tags": ["#跨境电商", " 社媒 ", "社媒", ""]},
                headers=hdr,
            ) as r1:
                assert r1.status == 200
                p1 = (await r1.json())["profile"]
                assert p1["tags"] == ["跨境电商", "社媒"]

            async with admin_sess.patch(
                f"{env.mgr_base}/api/profiles/env-02",
                json={"agent_enabled": True, "tags": ["巡检", "测试"]},
                headers=hdr,
            ) as r2:
                assert r2.status == 200
                p2 = (await r2.json())["profile"]
                assert p2["tags"] == ["巡检", "测试"]

            # Invalid tags payload rejected cleanly with 400
            async with admin_sess.patch(
                f"{env.mgr_base}/api/profiles/env-02",
                json={"tags": 12345},
                headers=hdr,
            ) as r_bad:
                assert r_bad.status == 400

            async with admin_sess.patch(
                f"{env.mgr_base}/api/profiles/env-02",
                json={"tags": [f"tag-{i}" for i in range(13)]},
                headers=hdr,
            ) as r_too_many:
                assert r_too_many.status == 400

            # 2) Agent Gateway /profiles returns tags (not legacy notes) and supports ?tag= filtering
            async with agent_sess.get(f"{env.gw_cdp_base}/profiles") as r_all:
                assert r_all.status == 200
                all_data = await r_all.json()
                by_id = {p["id"]: p for p in all_data["profiles"]}
                assert by_id["env-01"]["tags"] == ["跨境电商", "社媒"]
                assert by_id["env-02"]["tags"] == ["巡检", "测试"]
                assert "notes" not in by_id["env-01"]

            async with agent_sess.get(f"{env.gw_cdp_base}/profiles", params={"tag": "巡检"}) as r_flt:
                assert r_flt.status == 200
                flt_data = await r_flt.json()
                assert [p["id"] for p in flt_data["profiles"]] == ["env-02"]

            async with agent_sess.get(f"{env.gw_cdp_base}/profiles", params={"tag": "跨境电商,社媒"}) as r_multi:
                assert r_multi.status == 200
                multi_data = await r_multi.json()
                assert [p["id"] for p in multi_data["profiles"]] == ["env-01"]

            # 3) Pooled claim with tags filter selects only matching workspace and returns tags
            async with agent_sess.post(
                f"{env.gw_cdp_base}/profiles/claim",
                json={"owner": "tag-worker", "tags": ["巡检"]},
            ) as r_claim:
                assert r_claim.status == 200
                cdata = await r_claim.json()
                assert cdata["env_id"] == "env-02"
                assert cdata["profile"]["tags"] == ["巡检", "测试"]

            # Pooled claim for nonexistent tag fails with 403
            async with agent_sess.post(
                f"{env.gw_cdp_base}/profiles/claim",
                json={"owner": "tag-worker-2", "tags": ["不存在的标签"]},
            ) as r_miss:
                assert r_miss.status == 403

            # 4) MCP BrowserHarnessCore forwards tag filter and receives tags
            core = env.harness_mod.BrowserHarnessCore(default_owner="mcp-tag-agent")
            try:
                listed = await core.list_envs(tag="跨境电商")
                assert [p["id"] for p in listed["profiles"]] == ["env-01"]
                assert listed["profiles"][0]["tags"] == ["跨境电商", "社媒"]

                claimed = await core.claim_env("auto", tags=["跨境电商"])
                assert claimed["env_id"] == "env-01"
                assert claimed["profile"]["tags"] == ["跨境电商", "社媒"]
            finally:
                await core.shutdown()

            # 5) Web UI has no legacy notes input, places status tabs in right-pane filterBar, and renders tag editor
            async with admin_sess.get(f"{env.mgr_base}/") as r_ui:
                assert r_ui.status == 200
                ui_html = await r_ui.text()
                assert "用途备注" not in ui_html
                assert 'id="fNotes"' not in ui_html
                assert 'id="fTagInput"' in ui_html
                assert 'id="filterBar"' in ui_html
                assert 'id="tagFilterStrip"' in ui_html
                assert 'let tagFilters = []' in ui_html
                assert 'function toggleTagMatchMode()' in ui_html
                assert 'function clearAllFilters()' in ui_html
                assert 'data-status="running"' in ui_html
                assert 'data-status="agent"' in ui_html
                assert 'data-view="running"' not in ui_html
                assert 'data-view="agent"' not in ui_html


@_async_test
async def test_v210_security_hardening_xss_ratelimit_cookie_slide_and_logout_vnc() -> None:
    """Verify v2.0.10 security fixes: /fp-check XSS, editor tag-suggest XSS, login rate limit, sliding cookie Set-Cookie, and logout VNC disconnect."""
    async with ClusterTestEnv() as env:
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as admin_sess, aiohttp.ClientSession() as anon:
            # 1) /fp-check MUST NOT use innerHTML (prevents reflected XSS on env= parameter) & sets hardening headers
            async with anon.get(f"{env.mgr_base}/fp-check", params={"env": "<img src=x onerror=alert(1)>"}) as r_chk:
                assert r_chk.status == 200
                chk_html = await r_chk.text()
                assert ".innerHTML" not in chk_html
                assert "createElement('tr')" in chk_html
                assert "textContent" in chk_html
                assert r_chk.headers.get("X-Frame-Options") == "SAMEORIGIN"
                assert r_chk.headers.get("Referrer-Policy") == "no-referrer"

            # 2) Login rate limiting: 5 failures from same client IP -> 6th returns 429 + Retry-After (leftmost XFF spoof cannot bypass)
            for idx in range(5):
                async with anon.post(
                    f"{env.mgr_base}/api/auth/login",
                    json={"password": f"wrong-{idx}"},
                    headers={"X-Forwarded-For": f"10.0.0.{idx}, 203.0.113.10"},
                ) as r_bad:
                    assert r_bad.status == 401

            async with anon.post(
                f"{env.mgr_base}/api/auth/login",
                json={"password": env.admin_password},
                headers={"X-Forwarded-For": "198.51.100.99, 203.0.113.10"},
            ) as r_429:
                assert r_429.status == 429
                assert int(r_429.headers.get("Retry-After", "0")) >= 1
                d429 = await r_429.json()
                assert d429.get("error_code") == "RATE_LIMITED"

            # Another client IP is not blocked and clears failure counter on success
            async with anon.post(
                f"{env.mgr_base}/api/auth/login",
                json={"password": "wrong-once"},
                headers={"X-Forwarded-For": "203.0.113.20"},
            ) as r_other_bad:
                assert r_other_bad.status == 401
            async with anon.post(
                f"{env.mgr_base}/api/auth/login",
                json={"password": env.admin_password},
                headers={"X-Forwarded-For": "203.0.113.20"},
            ) as r_other_ok:
                assert r_other_ok.status == 200
                assert "203.0.113.20" not in env.mgr._login_failures_by_key

            # 3) Editor tag suggestion & UI XSS hardening + tagMatchMode reset
            csrf = await env.admin_login(admin_sess)
            hdr = {"X-CSRF-Token": csrf}
            tricky_tag = r"a\'\"<img src=x>"
            async with admin_sess.patch(
                f"{env.mgr_base}/api/profiles/env-01",
                json={"tags": [tricky_tag]},
                headers=hdr,
            ) as r_tag:
                assert r_tag.status == 200
                assert (await r_tag.json())["profile"]["tags"] == [tricky_tag]

            async with admin_sess.get(f"{env.mgr_base}/") as r_ui:
                assert r_ui.status == 200
                ui_html = await r_ui.text()
                assert 'onclick="addEditorTag(this.dataset.tag)"' in ui_html
                assert 'onclick="toggleTagFilter(this.dataset.tag)"' in ui_html
                assert "addEditorTag('" not in ui_html
                assert "replace(/'/g, '&#39;')" in ui_html
                assert "tagMatchMode = 'and';" in ui_html

            # 4) Sliding cookie renewal re-emits Set-Cookie after refresh interval
            env.mgr.cookie_refresh_interval_sec = 0.05
            async with admin_sess.get(f"{env.mgr_base}/api/auth/session") as r_s0:
                assert r_s0.status == 200
                assert "Set-Cookie" not in r_s0.headers
            await asyncio.sleep(0.08)
            async with admin_sess.get(f"{env.mgr_base}/api/auth/session") as r_s1:
                assert r_s1.status == 200
                sc_slide = r_s1.headers.get("Set-Cookie", "")
                assert "fp_admin_session=" in sc_slide
                assert "HttpOnly" in sc_slide
                assert "SameSite=Strict" in sc_slide

            # 5) Logout destroys session AND actively invokes disconnect_active_vnc_sessions
            called_order: list[str] = []
            orig_destroy = env.mgr.destroy_admin_session

            def _tracked_destroy(sid: str | None) -> bool:
                called_order.append("destroy")
                return orig_destroy(sid)

            def _fake_disconnect_vnc() -> int:
                called_order.append("disconnect_vnc")
                return 2

            with mock.patch.object(env.mgr, "destroy_admin_session", side_effect=_tracked_destroy), mock.patch.object(
                env.mgr, "disconnect_active_vnc_sessions", side_effect=_fake_disconnect_vnc
            ):
                async with admin_sess.post(f"{env.mgr_base}/api/auth/logout", json={}, headers=hdr) as r_out:
                    assert r_out.status == 200
                    d_out = await r_out.json()
                    assert d_out.get("ok") is True
                    assert d_out.get("disconnected_vnc") == 2
                    assert called_order == ["destroy", "disconnect_vnc"]

        # 6) Verify /proc scanning in disconnect_active_vnc_sessions ONLY kills forked websockify children (never master or unrelated PIDs)
        fake_proc = env.tmp_dir / "fake_proc"
        (fake_proc / "109").mkdir(parents=True)
        (fake_proc / "109" / "cmdline").write_bytes(b"/usr/bin/python3\x00/usr/bin/websockify\x006080\x00")
        (fake_proc / "109" / "stat").write_text("109 (websockify) S 1 109 109 0 -1\n", encoding="utf-8")
        (fake_proc / "220").mkdir(parents=True)
        (fake_proc / "220" / "cmdline").write_bytes(b"/usr/bin/python3\x00/usr/bin/websockify\x006080\x00")
        (fake_proc / "220" / "stat").write_text("220 (websockify) S 109 109 109 0 -1\n", encoding="utf-8")
        (fake_proc / "330").mkdir(parents=True)
        (fake_proc / "330" / "cmdline").write_bytes(b"/usr/bin/X0tigervnc\x00:99\x00")
        (fake_proc / "330" / "stat").write_text("330 (X0tigervnc) S 113 113 113 0 -1\n", encoding="utf-8")

        killed: list[tuple[int, int]] = []
        orig_path_cls = env.fp_manager.Path

        def _fake_path(arg: Any) -> Any:
            if str(arg) == "/proc":
                return fake_proc
            return orig_path_cls(arg)

        with mock.patch.object(env.fp_manager, "Path", side_effect=_fake_path), mock.patch.object(
            os, "kill", side_effect=lambda p, sig: killed.append((p, sig))
        ):
            cnt = env.mgr.disconnect_active_vnc_sessions()
            assert cnt == 1
            assert killed == [(220, env.fp_manager.signal.SIGTERM)]


@_async_test
async def test_v211_language_and_platform_fontconfig_isolation() -> None:
    """Verify v2.0.11 language propagation (CLI + Preferences + POSIX locale) and per-OS fontconfig isolation."""
    async with ClusterTestEnv() as env:
        fm = env.fp_manager
        # 1) Pure language helpers (no ;q= weights inside accept_languages)
        assert fm.extract_primary_lang("zh-CN") == "zh-CN"
        assert fm.extract_primary_lang("zh_cn") == "zh-CN"
        assert fm.extract_primary_lang("zh-CN,en-US") == "zh-CN"
        assert fm.build_accept_languages("zh-CN") == "zh-CN,zh"
        assert fm.build_accept_languages("en-US") == "en-US,en"
        assert fm.build_accept_languages("zh-Hans-CN") == "zh-Hans-CN,zh-Hans,zh"
        assert fm.build_accept_languages("fr") == "fr"
        assert fm.build_accept_languages("ja-JP,en-US") == "ja-JP,en-US"
        assert ";q=" not in fm.build_accept_languages("zh-CN;q=0.9")
        assert fm.build_posix_locale("zh-CN") == "zh_CN.UTF-8"
        assert fm.build_posix_locale("zh-Hans-CN") == "zh_CN.UTF-8"
        assert fm.build_posix_locale("ja-JP") == "ja_JP.UTF-8"
        assert fm.build_posix_locale("en") == "en.UTF-8"

        # 2) Per-platform fontconfig XML separation (Windows vs macOS vs Linux)
        win_xml = fm.build_platform_fontconfig_xml("windows")
        mac_xml = fm.build_platform_fontconfig_xml("macos")
        lin_xml = fm.build_platform_fontconfig_xml("linux")
        assert '<alias binding="same"><family>Segoe UI</family><prefer>' in win_xml
        assert "<family>Microsoft YaHei</family>" in win_xml
        assert "<family>PingFang SC</family>" not in win_xml and "<family>Helvetica Neue</family>" not in win_xml
        assert '<alias binding="same"><family>Helvetica Neue</family><prefer>' in mac_xml
        assert "<family>PingFang SC</family>" in mac_xml
        assert "<family>Segoe UI</family>" not in mac_xml and "<family>Microsoft YaHei</family>" not in mac_xml
        assert "<family>Segoe UI</family>" not in lin_xml and "<family>PingFang SC</family>" not in lin_xml
        assert "<family>DejaVu Sans</family>" in lin_xml

        # 3) Profile launch propagates --lang, --accept-lang, Default/Preferences intl.accept_languages, LANG/LC_ALL & FONTCONFIG_FILE
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as admin_sess:
            csrf = await env.admin_login(admin_sess)
            hdr = {"X-CSRF-Token": csrf}

            fake_fc = env.tmp_dir / "fp-fontconfig-macos.conf"
            fake_fc.write_text(mac_xml, encoding="utf-8")

            with mock.patch.object(fm, "ensure_platform_fontconfig", return_value=fake_fc), mock.patch.object(
                fm,
                "_get_installed_glibc_locales",
                return_value={fm._norm_locale_key("C.UTF-8"), fm._norm_locale_key("zh_CN.UTF-8")},
            ):
                async with admin_sess.post(
                    f"{env.mgr_base}/api/profiles",
                    json={
                        "name": "Mac CN Lang Test",
                        "platform": "macos",
                        "lang": "zh-CN",
                        "timezone": "Asia/Tokyo",
                        "start_now": True,
                    },
                    headers=hdr,
                ) as r_create:
                    assert r_create.status == 201, await r_create.text()
                    prof = (await r_create.json())["profile"]
                    cdp_port = int(prof["cdp_port"])
                    user_data_dir = Path(prof["user_data_dir"])

            inst = env.chromes[cdp_port]
            # Default Apostate 155 engine propagates --fingerprint-locale, --fingerprint-timezone, locale env & GOOGLE_API_KEY=no
            assert "--fingerprint-locale=zh-CN" in inst.cmd_args
            assert "--fingerprint-timezone=Asia/Tokyo" in inst.cmd_args
            assert "--fingerprint-noise" not in inst.cmd_args
            assert prof.get("canvas_noise") is False
            assert inst.spawned_env.get("LANG") == "zh_CN.UTF-8"
            assert inst.spawned_env.get("LC_ALL") == "zh_CN.UTF-8"
            assert inst.spawned_env.get("LANGUAGE") == "zh_CN"
            assert inst.spawned_env.get("GOOGLE_API_KEY") == "no"
            assert "FONTCONFIG_FILE" not in inst.spawned_env

            # Legacy Adryfish 150 adapter still propagates --lang, --accept-lang, and platform FONTCONFIG_FILE
            with mock.patch.object(fm, "ensure_platform_fontconfig", return_value=fake_fc), mock.patch.object(
                fm,
                "_get_installed_glibc_locales",
                return_value={fm._norm_locale_key("C.UTF-8"), fm._norm_locale_key("zh_CN.UTF-8")},
            ):
                adry_spec = fm.get_browser_engine("adryfish-chromium").build_launch_spec(prof)
            assert "--lang=zh-CN" in adry_spec.args
            assert "--accept-lang=zh-CN,zh" in adry_spec.args
            assert adry_spec.env.get("FONTCONFIG_FILE") == str(fake_fc)

            prefs = json.loads((user_data_dir / "Default" / "Preferences").read_text(encoding="utf-8"))
            assert prefs["intl"]["accept_languages"] == "zh-CN,zh"
            assert prefs["intl"]["selected_languages"] == "zh-CN,zh"

            # 4) /fp-check keeps zero innerHTML while surfacing audio, font, intl locale, WebGPU & viewport checks
            async with admin_sess.get(f"{env.mgr_base}/fp-check") as r_chk:
                assert r_chk.status == 200
                chk_html = await r_chk.text()
                assert ".innerHTML" not in chk_html
                assert "Audio 摘要" in chk_html
                assert "WebGPU 适配器" in chk_html
                assert "命中字体样本" in chk_html
                assert "媒体外设" in chk_html
                assert "Intl=" in chk_html
                assert "innerWidth" in chk_html


@_async_test
async def test_v212_dpr_window_size_media_device_and_macos_font_rejection() -> None:
    """Verify v2.0.12 native DPR scaling, per-workspace window_size, --use-fake-device-for-media-stream, and macOS Carlito/Caladea rejection."""
    async with ClusterTestEnv() as env:
        fm = env.fp_manager
        # 1) Validators for DPR and window_size
        assert fm.normalize_dpr(None) == 1.0
        assert fm.normalize_dpr("1.25", strict=True) == 1.25
        assert fm.normalize_dpr(1.5, strict=True) == 1.5
        for bad_dpr in (True, 2.0, 0.5, "abc"):
            with pytest.raises(ValueError):
                fm.normalize_dpr(bad_dpr, strict=True)

        assert fm.normalize_window_size(None) == "maximized"
        assert fm.normalize_window_size("1440X900", strict=True) == "1440x900"
        assert fm.normalize_window_size("1366,768", strict=True) == "1366x768"
        for bad_ws in ("500x400", "4000x3000", "1440x2500", "not-a-size"):
            with pytest.raises(ValueError):
                fm.normalize_window_size(bad_ws, strict=True)

        # 2) macOS fontconfig rejects Carlito & Caladea (eliminates Calibri/Cambria leak on macOS), Windows keeps them
        mac_xml = fm.build_platform_fontconfig_xml("macos")
        win_xml = fm.build_platform_fontconfig_xml("windows")
        assert "<rejectfont>" in mac_xml and "<string>Carlito</string>" in mac_xml and "<string>Caladea</string>" in mac_xml
        assert "<rejectfont>" not in win_xml

        # 3) Profile launch with dpr=1.25 & window_size=1366x768 emits native flags & strips stale window_placement
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as admin_sess:
            csrf = await env.admin_login(admin_sess)
            hdr = {"X-CSRF-Token": csrf}

            async with admin_sess.post(
                f"{env.mgr_base}/api/profiles",
                json={
                    "name": "Win Laptop 125",
                    "platform": "windows",
                    "lang": "en-US",
                    "timezone": "America/New_York",
                    "dpr": 1.25,
                    "window_size": "1366x768",
                    "start_now": True,
                },
                headers=hdr,
            ) as r_create:
                assert r_create.status == 201, await r_create.text()
                prof = (await r_create.json())["profile"]
                assert prof["dpr"] == 1.25
                assert prof["window_size"] == "1366x768"
                cdp_port = int(prof["cdp_port"])
                eid = prof["id"]
                udd = Path(prof["user_data_dir"])

            inst = env.chromes[cdp_port]
            assert "--force-device-scale-factor=1.25" in inst.cmd_args
            assert "--window-size=1366,768" in inst.cmd_args
            assert any(a.startswith("--window-position=") for a in inst.cmd_args)
            assert "--start-maximized" not in inst.cmd_args
            assert "--use-fake-device-for-media-stream" in inst.cmd_args
            assert "--use-fake-ui-for-media-stream" not in inst.cmd_args

            # Stale browser.window_placement is cleared when launching explicit window_size
            prefs_path = udd / "Default" / "Preferences"
            prefs_obj = json.loads(prefs_path.read_text(encoding="utf-8"))
            prefs_obj.setdefault("browser", {})["window_placement"] = {"maximized": True}
            prefs_path.write_text(json.dumps(prefs_obj), encoding="utf-8")
            fm._sanitize_profile_before_launch(udd, {"id": eid, "name": "Win Laptop 125", "window_size": "1366x768", "lang": "en-US"})
            prefs_after = json.loads(prefs_path.read_text(encoding="utf-8"))
            assert "window_placement" not in prefs_after.get("browser", {})

            # Changing dpr or window_size on a running profile flags needs_restart=True
            async with admin_sess.patch(
                f"{env.mgr_base}/api/profiles/{eid}",
                json={"dpr": 1.5, "window_size": "maximized"},
                headers=hdr,
            ) as r_patch:
                assert r_patch.status == 200
                p_upd = (await r_patch.json())["profile"]
                assert p_upd["dpr"] == 1.5
                assert p_upd["window_size"] == "maximized"
                assert p_upd["needs_restart"] is True

            # Verify console UI includes new controls without XSS regressions
            async with admin_sess.get(f"{env.mgr_base}/") as r_ui:
                assert r_ui.status == 200
                ui_html = await r_ui.text()
                assert 'id="fDprBtn"' in ui_html
                assert 'id="fWinSize"' in ui_html
                assert 'id="fMediaModeBtn"' in ui_html
                assert "DPR_BASE_OPTIONS" in ui_html
                assert "MEDIA_MODE_OPTIONS" in ui_html
                assert "WINSIZE_OPTIONS" in ui_html


@_async_test
async def test_v213_locale_fallback_dynamic_screen_clamping_and_media_device_modes() -> None:
    """Verify v2.0.13 fixes for GPT P2-1 (locale fallback), P2-2 (SCREEN_SIZE & clamping feedback), and P2-3 (media_device_mode)."""
    async with ClusterTestEnv() as env:
        fm = env.fp_manager

        # 1) P2-1: Installed glibc locale -> LC_ALL set; missing exotic locale -> C.UTF-8 CTYPE & no invalid LC_ALL
        fake_installed = {fm._norm_locale_key("C"), fm._norm_locale_key("C.UTF-8"), fm._norm_locale_key("zh_CN.UTF-8")}
        with mock.patch.object(fm, "_get_installed_glibc_locales", return_value=fake_installed):
            env_zh, rm_zh = fm.build_child_locale_env("zh-CN")
            assert rm_zh is False and env_zh["LANG"] == "zh_CN.UTF-8" and env_zh["LC_ALL"] == "zh_CN.UTF-8"
            env_sv, rm_sv = fm.build_child_locale_env("sv-SE")
            assert rm_sv is True and env_sv["LANG"] == "sv_SE.UTF-8" and env_sv["LC_CTYPE"] == "C.UTF-8"
            assert "LC_ALL" not in env_sv

        # 2) P2-2: Dynamic SCREEN_SIZE & DPR clamping calculation + explicit API feedback
        g1 = fm.compute_effective_display(1.5, "1366x768", screen_wh=(1920, 1080))
        assert g1["effective_screen"] == "1280x720"
        assert g1["effective_work_area"] == "1280x693"
        assert g1["effective_window_size"] == "1280x693"
        assert g1["window_clamped"] is True
        assert g1["win_rect"][:2] == (1280, 693)

        g2 = fm.compute_effective_display(1.0, "1440x900", screen_wh=(1280, 720))
        assert g2["effective_screen"] == "1280x720"
        assert g2["effective_work_area"] == "1280x680"
        assert g2["effective_window_size"] == "1280x680"
        assert g2["window_clamped"] is True
        assert g2["win_rect"] == (1280, 680, 0, 0)

        # 3) P2-2 & P2-3 end-to-end via API with custom SCREEN_SIZE + media_device_mode (none / real / fake)
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as admin_sess:
            csrf = await env.admin_login(admin_sess)
            hdr = {"X-CSRF-Token": csrf}

            with mock.patch.dict(os.environ, {"SCREEN_SIZE": "1280,720"}):
                async with admin_sess.post(
                    f"{env.mgr_base}/api/profiles",
                    json={
                        "name": "SmallScreen NoneMedia",
                        "platform": "windows",
                        "lang": "zh-CN",
                        "timezone": "Asia/Shanghai",
                        "dpr": 1.0,
                        "window_size": "1440x900",
                        "media_device_mode": "none",
                        "start_now": True,
                    },
                    headers=hdr,
                ) as r_c1:
                    assert r_c1.status == 201, await r_c1.text()
                    p1 = (await r_c1.json())["profile"]
                    assert p1["effective_screen"] == "1280x720"
                    assert p1["effective_work_area"] == "1280x680"
                    assert p1["effective_window_size"] == "1280x680"
                    assert p1["window_clamped"] is True
                    assert p1["media_device_mode"] == "none"
                    inst1 = env.chromes[int(p1["cdp_port"])]
                    assert "--window-size=1280,680" in inst1.cmd_args
                    assert "--use-fake-device-for-media-stream" not in inst1.cmd_args
                    prefs1 = json.loads((Path(p1["user_data_dir"]) / "Default" / "Preferences").read_text(encoding="utf-8"))
                    cvals1 = prefs1["profile"]["default_content_setting_values"]
                    assert cvals1["media_stream_mic"] == 2 and cvals1["media_stream_camera"] == 2

                # GET /api/profiles includes desktop_screen matching SCREEN_SIZE
                async with admin_sess.get(f"{env.mgr_base}/api/profiles") as r_list:
                    assert r_list.status == 200
                    ldata = await r_list.json()
                    assert ldata["desktop_screen"]["width"] == 1280 and ldata["desktop_screen"]["height"] == 720

                # Switching media_device_mode to real flags needs_restart and clears mic/cam block after restart
                async with admin_sess.patch(
                    f"{env.mgr_base}/api/profiles/{p1['id']}",
                    json={"media_device_mode": "real"},
                    headers=hdr,
                ) as r_p:
                    assert r_p.status == 200
                    p_upd = (await r_p.json())["profile"]
                    assert p_upd["media_device_mode"] == "real"
                    assert p_upd["needs_restart"] is True

                async with admin_sess.post(f"{env.mgr_base}/api/profiles/{p1['id']}/restart", json={}, headers=hdr) as r_rs:
                    assert r_rs.status == 200
                    inst2 = env.chromes[int(p1["cdp_port"])]
                    assert "--use-fake-device-for-media-stream" not in inst2.cmd_args
                    prefs2 = json.loads((Path(p1["user_data_dir"]) / "Default" / "Preferences").read_text(encoding="utf-8"))
                    cvals2 = prefs2["profile"].get("default_content_setting_values", {})
                    assert "media_stream_mic" not in cvals2 and "media_stream_camera" not in cvals2

                # Invalid media_device_mode -> 400
                async with admin_sess.patch(
                    f"{env.mgr_base}/api/profiles/{p1['id']}",
                    json={"media_device_mode": "invalid_mode"},
                    headers=hdr,
                ) as r_bad:
                    assert r_bad.status == 400


@_async_test
async def test_v214_chromium_compatibility_flags_and_conditional_webrtc() -> None:
    """Verify legacy Adryfish Chromium 150 compatibility flags (disable-spoofing canvas/clientrects, dynamic host device_memory, seed-derived hc, uniform real WebRTC UDP policy)."""
    async with ClusterTestEnv() as env:
        fm = env.fp_manager
        env.mgr.engine = fm.get_browser_engine("adryfish-chromium")
        expected_mem_gb = fm.compute_host_device_memory_gb()
        assert expected_mem_gb in (2, 4, 8, 16, 32)
        expected_mem_flag = f"--fingerprint-memory={expected_mem_gb}"

        # 1) Deterministic seed-derived hardware concurrency in (4, 8, 12, 16)
        allowed_hc = {4, 8, 12, 16}
        seen_hc: set[int] = set()
        for sample_seed in range(1, 40):
            hc_a = fm.derive_hardware_concurrency(sample_seed)
            hc_b = fm.derive_hardware_concurrency(sample_seed)
            assert hc_a == hc_b
            assert hc_a in allowed_hc
            seen_hc.add(hc_a)
        assert seen_hc == allowed_hc
        assert fm.derive_hardware_concurrency("not-an-int") == fm.derive_hardware_concurrency(fm.DEFAULT_SEED)

        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as admin_sess:
            csrf = await env.admin_login(admin_sess)
            hdr = {"X-CSRF-Token": csrf}

            # 2) Direct workspace (no proxy): compatibility flags + uniform real WebRTC non-proxied UDP policy
            direct_seed = 618392047
            expected_direct_hc = fm.derive_hardware_concurrency(direct_seed)
            assert expected_direct_hc in allowed_hc
            async with admin_sess.post(
                f"{env.mgr_base}/api/profiles",
                json={
                    "name": "Direct Compat Env",
                    "seed": direct_seed,
                    "platform": "windows",
                    "lang": "en-US",
                    "timezone": "Europe/Madrid",
                    "proxy": "",
                    "start_now": True,
                },
                headers=hdr,
            ) as r_direct:
                assert r_direct.status == 201, await r_direct.text()
                p_direct = (await r_direct.json())["profile"]
                direct_port = int(p_direct["cdp_port"])
                direct_id = p_direct["id"]

            inst_direct = env.chromes[direct_port]
            assert "--disable-spoofing=canvas,clientrects" in inst_direct.cmd_args
            assert expected_mem_flag in inst_direct.cmd_args
            assert f"--fingerprint-hardware-concurrency={expected_direct_hc}" in inst_direct.cmd_args
            assert "--webrtc-ip-handling-policy=disable_non_proxied_udp" in inst_direct.cmd_args
            assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" not in inst_direct.cmd_args
            assert not any(a.startswith("--proxy-server=") for a in inst_direct.cmd_args)

            # 3) Proxied workspace: compatibility flags + uniform real WebRTC non-proxied UDP policy + proxy flags
            proxy_seed = 254425970
            expected_proxy_hc = fm.derive_hardware_concurrency(proxy_seed)
            assert expected_proxy_hc in allowed_hc
            async with admin_sess.post(
                f"{env.mgr_base}/api/profiles",
                json={
                    "name": "Proxy Compat Env",
                    "seed": proxy_seed,
                    "platform": "windows",
                    "lang": "en-US",
                    "timezone": "America/Los_Angeles",
                    "proxy": PROXY_A,
                    "start_now": True,
                },
                headers=hdr,
            ) as r_proxied:
                assert r_proxied.status == 201, await r_proxied.text()
                p_proxied = (await r_proxied.json())["profile"]
                proxied_port = int(p_proxied["cdp_port"])
                proxied_id = p_proxied["id"]

            inst_proxied = env.chromes[proxied_port]
            assert "--disable-spoofing=canvas,clientrects" in inst_proxied.cmd_args
            assert expected_mem_flag in inst_proxied.cmd_args
            assert f"--fingerprint-hardware-concurrency={expected_proxy_hc}" in inst_proxied.cmd_args
            assert "--webrtc-ip-handling-policy=disable_non_proxied_udp" in inst_proxied.cmd_args
            assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" not in inst_proxied.cmd_args
            assert any(a.startswith("--proxy-server=http://127.0.0.1:") for a in inst_proxied.cmd_args)
            assert any(a.startswith("--host-resolver-rules=") for a in inst_proxied.cmd_args)

            # 4) Transitions direct -> proxy -> direct keep uniform WebRTC policy & dynamic memory flag cleanly on restart
            async with admin_sess.patch(
                f"{env.mgr_base}/api/profiles/{direct_id}",
                json={"proxy": PROXY_B, "apply_immediately": True},
                headers=hdr,
            ) as r_to_proxy:
                assert r_to_proxy.status == 200, await r_to_proxy.text()
            inst_after_proxy = env.chromes[direct_port]
            assert "--disable-spoofing=canvas,clientrects" in inst_after_proxy.cmd_args
            assert expected_mem_flag in inst_after_proxy.cmd_args
            assert f"--fingerprint-hardware-concurrency={expected_direct_hc}" in inst_after_proxy.cmd_args
            assert "--webrtc-ip-handling-policy=disable_non_proxied_udp" in inst_after_proxy.cmd_args
            assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" not in inst_after_proxy.cmd_args

            async with admin_sess.patch(
                f"{env.mgr_base}/api/profiles/{direct_id}",
                json={"proxy": "", "apply_immediately": True},
                headers=hdr,
            ) as r_to_direct:
                assert r_to_direct.status == 200, await r_to_direct.text()
            inst_after_direct = env.chromes[direct_port]
            assert "--disable-spoofing=canvas,clientrects" in inst_after_direct.cmd_args
            assert expected_mem_flag in inst_after_direct.cmd_args
            assert f"--fingerprint-hardware-concurrency={expected_direct_hc}" in inst_after_direct.cmd_args
            assert "--webrtc-ip-handling-policy=disable_non_proxied_udp" in inst_after_direct.cmd_args
            assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" not in inst_after_direct.cmd_args

            # 5) Failed proxy rollbacks (apply_immediately=True) preserve exact WebRTC policy & compatibility flags
            # 5a) direct -> PROXY_FAIL_FIXED_PORT rolls back to direct keeping uniform WebRTC UDP policy
            async with admin_sess.patch(
                f"{env.mgr_base}/api/profiles/{direct_id}",
                json={"proxy": PROXY_FAIL_FIXED_PORT, "apply_immediately": True},
                headers=hdr,
            ) as r_rb_direct:
                assert r_rb_direct.status >= 500, await r_rb_direct.text()
                assert "回滚" in str((await r_rb_direct.json()).get("error") or "")
            inst_rb_direct = env.chromes[direct_port]
            assert inst_rb_direct.proxy_arg == ""
            assert "--disable-spoofing=canvas,clientrects" in inst_rb_direct.cmd_args
            assert expected_mem_flag in inst_rb_direct.cmd_args
            assert f"--fingerprint-hardware-concurrency={expected_direct_hc}" in inst_rb_direct.cmd_args
            assert "--webrtc-ip-handling-policy=disable_non_proxied_udp" in inst_rb_direct.cmd_args
            assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" not in inst_rb_direct.cmd_args

            # 5b) proxy -> PROXY_FAIL_FIXED_PORT rolls back to PROXY_A keeping uniform WebRTC UDP policy
            async with admin_sess.patch(
                f"{env.mgr_base}/api/profiles/{proxied_id}",
                json={"proxy": PROXY_FAIL_FIXED_PORT, "apply_immediately": True},
                headers=hdr,
            ) as r_rb_proxy:
                assert r_rb_proxy.status >= 500, await r_rb_proxy.text()
                assert "回滚" in str((await r_rb_proxy.json()).get("error") or "")
            inst_rb_proxy = env.chromes[proxied_port]
            assert inst_rb_proxy.proxy_arg.startswith("http://127.0.0.1:")
            assert "--disable-spoofing=canvas,clientrects" in inst_rb_proxy.cmd_args
            assert expected_mem_flag in inst_rb_proxy.cmd_args
            assert f"--fingerprint-hardware-concurrency={expected_proxy_hc}" in inst_rb_proxy.cmd_args
            assert "--webrtc-ip-handling-policy=disable_non_proxied_udp" in inst_rb_proxy.cmd_args
            assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" not in inst_rb_proxy.cmd_args


# ===========================================================================
# 7. v2.1.0 Comprehensive Regression Suite (Gateway, Isolation, MCP, Server)
# ===========================================================================

@_async_test
async def test_v210_p0_1_path_traversal_catchall_newline_and_removed_routes() -> None:
    """P0-1: ENV_ID_RE newline/traversal rejection, strict CDP catch-all (zero cold-start), readonly write_intent, and removed /api/ensure-* routes."""
    import fp_browser_mcp as mcp_mod
    from yarl import URL

    async with ClusterTestEnv() as env:
        # 1) ENV_ID_RE across all 4 modules strictly uses \A...\Z + .fullmatch() (rejects trailing \n and traversal)
        for mod_name, pat in (
            ("gateway", env.gateway_app_mod.ENV_ID_RE),
            ("fp_manager", env.fp_manager.ENV_ID_RE),
            ("fp_harness_core", env.harness_mod.ENV_ID_RE),
            ("fp_browser_mcp", mcp_mod.ENV_ID_RE),
        ):
            for good in ("env-01", "a", "work_space-99", "0abc"):
                assert pat.fullmatch(good) is not None, f"{mod_name} ENV_ID_RE rejected valid {good!r}"
            for bad in ("../env-01", "env-01\n", "env-01\r", "env-01/x", "ENV-01", "-env", "", "a" * 33, ".."):
                assert pat.fullmatch(bad) is None, f"{mod_name} ENV_ID_RE accepted invalid {bad!r}"

        # 2) Ensure all workspaces are stopped so any accidental cold-start is immediately detected
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as admin, aiohttp.ClientSession() as client:
            csrf = await env.admin_login(admin)
            adm_hdr = {"X-CSRF-Token": csrf}
            int_hdr = {"X-Internal-Token": env.internal_token}
            for eid in ("env-01", "env-02", "env-03"):
                async with admin.post(f"{env.mgr_base}/api/profiles/{eid}/stop", json={}, headers=adm_hdr) as r:
                    assert r.status == 200
            assert not env.mgr.runtimes

            # 3) Path traversal, trailing newline, and malformed catch-all paths MUST fail 400/404 with ZERO cold-start
            malformed_gw_urls = [
                ("GET", f"{env.gw_cdp_base}/profiles/env-01%0a"),
                ("POST", f"{env.gw_cdp_base}/profiles/env-01%0a/claim"),
                ("GET", f"{env.gw_cdp_base}/profiles/%2e%2e%2fapi%2fhealth"),
                ("GET", f"{env.gw_cdp_base}/profiles/ENV-UPPER"),
                ("GET", f"{env.gw_cdp_base}/profiles/env-01%0a/wait-resume"),
                ("GET", f"{env.gw_cdp_base}/profiles/"),
                ("POST", f"{env.gw_cdp_base}/profiles/"),
                ("GET", f"{env.gw_cdp_base}/l/ls_deadbeef123456/json/version"),
                ("PUT", f"{env.gw_cdp_base}/l/ls_deadbeef123456/json/new"),
                ("GET", f"{env.gw_cdp_base}/p//json/version"),
                ("GET", f"{env.gw_cdp_base}/p/env-01%0a/json/version"),
                ("GET", f"{env.gw_cdp_base}/p/%2e%2e/json/version"),
                ("GET", f"{env.gw_cdp_base}/p/env-01/json/version/.."),
                ("GET", f"{env.gw_cdp_base}/p/env-01/json/%2e%2e/version"),
                ("GET", f"{env.gw_cdp_base}/p/env-01/json/version%23frag"),
                ("GET", f"{env.gw_cdp_base}/p/env-01/json/version/"),
                ("GET", f"{env.gw_cdp_base}/unknown/route"),
                ("POST", f"{env.gw_cdp_base}/unknown/route"),
            ]
            for method, raw_url in malformed_gw_urls:
                async with client.request(method, URL(raw_url, encoded=True)) as r:
                    assert r.status in (400, 404), f"Expected 400/404 for {method} {raw_url}, got {r.status} {await r.text()}"
            with pytest.raises(web.HTTPBadRequest):
                env.gateway_app_mod.validate_cdp_rest("json/version#frag", is_ws=False)
            assert not env.mgr.runtimes, f"Malformed gateway path triggered cold-start: {list(env.mgr.runtimes)}"

            # Manager direct /api/agent/profiles/* also rejects trailing newline / traversal
            for bad_mgr in (
                f"{env.mgr_base}/api/agent/profiles/env-01%0a",
                f"{env.mgr_base}/api/agent/profiles/%2e%2e",
                f"{env.mgr_base}/api/agent/profiles/env-01%0a/wait-resume",
            ):
                async with client.get(URL(bad_mgr, encoded=True), headers=int_hdr) as r:
                    assert r.status in (400, 404), f"Expected 400/404 for {bad_mgr}, got {r.status}"

            # 4) Removed /api/ensure-* and /api/agent/ensure-* routes MUST return 404 (admin & internal)
            removed_routes = [
                ("POST", "/api/ensure-active", admin, adm_hdr),
                ("GET", "/api/ensure-active", admin, {}),
                ("POST", "/api/ensure-running/env-01", admin, adm_hdr),
                ("POST", "/api/agent/ensure-active", client, int_hdr),
                ("POST", "/api/agent/ensure-running/env-01", client, int_hdr),
            ]
            for method, path, sess, hdrs in removed_routes:
                async with sess.request(method, f"{env.mgr_base}{path}", json={} if method == "POST" else None, headers=hdrs) as r:
                    assert r.status == 404, f"Removed route {method} {path} still returned {r.status}!"
            assert not env.mgr.runtimes

            # 5) Readonly lease HTTP write on a stopped workspace returns 403 READONLY_LEASE WITHOUT cold-start or TTL touch
            async with client.post(
                f"{env.gw_cdp_base}/profiles/env-01/claim",
                json={"owner": "ro-write-check", "mode": "readonly", "ttl_sec": 60},
            ) as r_ro:
                assert r_ro.status == 200
                ro_lid = (await r_ro.json())["lease_id"]

            await env.mgr.stop_profile("env-01", preserve_lease=True)
            assert "env-01" not in env.mgr.runtimes
            async with env.mgr.state_lock:
                orig_exp = time.monotonic() + 20.0
                env.mgr.readonly_leases["env-01"][ro_lid]["expires_mono"] = orig_exp

            async with client.put(f"{env.gw_cdp_base}/l/{ro_lid}/p/env-01/json/new") as r_row:
                assert r_row.status == 403
                d_row = await r_row.json()
                assert d_row.get("error_code") == "READONLY_LEASE"
            assert "env-01" not in env.mgr.runtimes, "Readonly HTTP write cold-started Chrome before 403!"
            assert env.mgr.readonly_leases["env-01"][ro_lid]["expires_mono"] == orig_exp, (
                "Readonly HTTP write unexpectedly extended lease TTL!"
            )


@_async_test
async def test_v210_p0_2_gateway_resume_removed_and_focus_lease_guard() -> None:
    """P0-2 & Focus Guard: gateway rejects /resume while Admin console /api/profiles/<id>/resume works; /focus enforces lease/readonly/busy_implicit."""
    async with ClusterTestEnv() as env:
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as admin, aiohttp.ClientSession() as client:
            csrf = await env.admin_login(admin)
            adm_hdr = {"X-CSRF-Token": csrf}
            int_hdr = {"X-Internal-Token": env.internal_token}

            # Start env-01 & claim exclusive lease
            async with client.post(
                f"{env.gw_cdp_base}/profiles/env-01/claim",
                json={"owner": "holder-a", "mode": "exclusive"},
            ) as r_cl:
                assert r_cl.status == 200
                lid_a = (await r_cl.json())["lease_id"]

            # 1) P0-2: Put env-01 into handoff_pending; gateway & /api/agent/ MUST reject /resume (404)
            async with client.post(
                f"{env.gw_cdp_base}/profiles/env-01/handoff",
                json={"reason": "2fa_required", "message": "Need OTP"},
                headers={"X-Lease-Id": lid_a},
            ) as r_ho:
                assert r_ho.status == 200

            assert "resume" not in env.gateway_app_mod.ALLOWED_PROFILE_ACTIONS
            async with client.get(f"{env.gw_cdp_base}/profiles/env-01") as r_det:
                assert r_det.status == 200
                acts = (await r_det.json())["profile"]["actions"]
                assert "resume" not in acts
                assert "wait_resume" in acts

            async with client.post(
                f"{env.gw_cdp_base}/profiles/env-01/resume",
                json={},
                headers={"X-Lease-Id": lid_a},
            ) as r_gw_res:
                assert r_gw_res.status == 404, f"Gateway must reject /resume, got {r_gw_res.status}"

            async with client.post(
                f"{env.mgr_base}/api/agent/profiles/env-01/resume",
                json={},
                headers=int_hdr,
            ) as r_ag_res:
                assert r_ag_res.status == 404, f"Manager /api/agent /resume must be removed, got {r_ag_res.status}"

            # Focus is also rejected while handoff_pending even for exclusive holder
            async with client.post(
                f"{env.gw_cdp_base}/profiles/env-01/focus",
                json={},
                headers={"X-Lease-Id": lid_a},
            ) as r_foc_ho:
                assert r_foc_ho.status == 423
                assert (await r_foc_ho.json()).get("error_code") == "ENV_HANDOFF_PENDING"

            # Admin Web Console /api/profiles/env-01/resume MUST still succeed and clear handoff
            async with admin.post(
                f"{env.mgr_base}/api/profiles/env-01/resume",
                json={},
                headers=adm_hdr,
            ) as r_adm_res:
                assert r_adm_res.status == 200
                assert (await r_adm_res.json()).get("resolved") is True

            # 2) Focus Guard while exclusive lease lid_a is active
            with mock.patch.object(env.mgr, "focus_profile_window", return_value=True):
                # Unleased caller -> 423 ENV_LEASED
                async with client.post(f"{env.gw_cdp_base}/profiles/env-01/focus", json={}) as r_f_un:
                    assert r_f_un.status == 423
                    assert (await r_f_un.json()).get("error_code") == "ENV_LEASED"

                # Other-tenant / invalid lease_id -> 423 LEASE_EXPIRED
                async with client.post(
                    f"{env.gw_cdp_base}/profiles/env-01/focus",
                    json={},
                    headers={"X-Lease-Id": "ls_other000000000000"},
                ) as r_f_other:
                    assert r_f_other.status == 423
                    assert (await r_f_other.json()).get("error_code") == "LEASE_EXPIRED"

                # Valid exclusive lease holder -> 200 OK
                async with client.post(
                    f"{env.gw_cdp_base}/profiles/env-01/focus",
                    json={},
                    headers={"X-Lease-Id": lid_a},
                ) as r_f_ok:
                    assert r_f_ok.status == 200
                    assert (await r_f_ok.json()).get("focused") is True

                # Release lid_a, claim readonly lease -> focus rejected for BOTH readonly holder and unleased caller
                async with client.post(
                    f"{env.gw_cdp_base}/profiles/env-01/release",
                    json={"lease_id": lid_a},
                ) as r_rel:
                    assert r_rel.status == 200

                async with client.post(
                    f"{env.gw_cdp_base}/profiles/env-01/claim",
                    json={"owner": "ro-viewer", "mode": "readonly"},
                ) as r_ro:
                    assert r_ro.status == 200
                    ro_lid = (await r_ro.json())["lease_id"]

                async with client.post(
                    f"{env.gw_cdp_base}/profiles/env-01/focus",
                    json={},
                    headers={"X-Lease-Id": ro_lid},
                ) as r_f_ro:
                    assert r_f_ro.status == 423
                    assert (await r_f_ro.json()).get("error_code") == "READONLY_LEASE"

                async with client.post(f"{env.gw_cdp_base}/profiles/env-01/focus", json={}) as r_f_ver:
                    assert r_f_ver.status == 423
                    assert (await r_f_ver.json()).get("error_code") == "ENV_VERIFYING"

                async with client.post(
                    f"{env.gw_cdp_base}/profiles/env-01/release",
                    json={"lease_id": ro_lid},
                ) as r_rel_ro:
                    assert r_rel_ro.status == 200

                # Active implicit WS -> unleased focus rejected with 423 ENV_BUSY_IMPLICIT
                ws_imp = await client.ws_connect(
                    f"ws://127.0.0.1:{env.gw_port}/{env.cdp_token}/p/env-01/devtools/browser/fake"
                )
                try:
                    async with client.post(f"{env.gw_cdp_base}/profiles/env-01/focus", json={}) as r_f_imp:
                        assert r_f_imp.status == 423
                        assert (await r_f_imp.json()).get("error_code") == "ENV_BUSY_IMPLICIT"
                finally:
                    await ws_imp.close()


@_async_test
async def test_v210_new_p0_url_and_loopback_isolation() -> None:
    """New P0: Chromium managed isolation policy in entrypoint.sh + Gateway URL/loopback blocking on /json/new & CDP WS."""
    # 1) Verify /etc/chromium/policies/managed/fp-isolation.json generated cleanly by entrypoint.sh
    entry_src = (SERVER_DIR / "entrypoint.sh").read_text(encoding="utf-8")
    pol_m = re.search(
        r"cat << 'POLICYEOF' > /etc/chromium/policies/managed/fp-isolation\.json\n(.*?)\nPOLICYEOF",
        entry_src,
        flags=re.S,
    )
    assert pol_m is not None, "fp-isolation.json policy heredoc missing from entrypoint.sh"
    pol_obj = json.loads(pol_m.group(1))
    assert "chmod 644 /etc/chromium/policies/managed/fp-isolation.json" in entry_src
    blocklist = set(pol_obj.get("URLBlocklist") or [])
    allowlist = set(pol_obj.get("URLAllowlist") or [])
    for req_blocked in ("file://*", "filesystem://*", "127.0.0.1", "localhost", "[::1]", "0.0.0.0"):
        assert req_blocked in blocklist, f"Missing {req_blocked} in URLBlocklist: {blocklist}"
    assert allowlist == {"http://127.0.0.1:9300"}, f"Unexpected URLAllowlist: {allowlist}"

    # 2) Unit + live Gateway defense-in-depth checks
    async with ClusterTestEnv() as env:
        gw = env.gateway_app_mod
        blocked_urls = [
            "file:///run/fp-internal.token",
            "FILE:///etc/passwd",
            "filesystem:http://example.com/temporary/secret",
            "view-source:file:///run/fp-internal.token",
            "blob:http://127.0.0.1:19202/uuid",
            "http://127.0.0.1:19202/json/list",
            "http://localhost:19202/json/list",
            "http://foo.localhost:19202/json/list",
            "http://2130706433:19202/json/list",       # decimal 127.0.0.1
            "http://0x7f000001:19202/json/list",       # hex 127.0.0.1
            "http://0177.0.0.1:19202/json/list",       # octal 127.0.0.1
            "http://127.1:19202/json/list",            # shorthand 127.0.0.1
            "http://[::1]:19202/json/list",            # IPv6 loopback
            "http://[::ffff:127.0.0.1]:19202/json/list",
            "http://0.0.0.0:19202/json/list",
            "http://[::]:19202/json/list",
            "http://127.0.0.1:9300/api/profiles",      # loopback manager API (not /fp-check)
            "127.0.0.1:19202/json/list",               # schemeless loopback
        ]
        for u in blocked_urls:
            ok, _reason = gw._check_navigation_url(u)
            assert ok is False, f"_check_navigation_url MUST block {u!r}"

        allowed_urls = [
            "http://127.0.0.1:9300/fp-check",
            "http://127.0.0.1:9300/fp-check?env=env-01",
            "https://example.org/dashboard",
            "about:blank",
        ]
        for u in allowed_urls:
            ok, reason = gw._check_navigation_url(u)
            assert ok is True, f"_check_navigation_url wrongly blocked {u!r}: {reason}"

        async with aiohttp.ClientSession() as client:
            async with client.post(
                f"{env.gw_cdp_base}/profiles/env-01/claim",
                json={"owner": "iso-tester", "mode": "exclusive"},
            ) as r_cl:
                assert r_cl.status == 200
                lid = (await r_cl.json())["lease_id"]

            chrome = env.chromes[19201]
            tabs_before = chrome.new_tab_count

            # 3) HTTP /json/new blocks raw & percent-encoded forbidden URLs with 403 FORBIDDEN_URL
            for bad_u in (
                "file:///run/fp-internal.token",
                "filesystem:http://example.com/temporary/a",
                "http://127.0.0.1:19202/json/list",
                "http://2130706433:19202/json/list",
                "http://0x7f000001:19202/json/list",
                "http://[::1]:19202/json/list",
            ):
                for qs_val in (bad_u, urllib.parse.quote(bad_u, safe="")):
                    async with client.put(f"{env.gw_cdp_base}/l/{lid}/p/env-01/json/new?{qs_val}") as r_bad:
                        assert r_bad.status == 403, f"Expected 403 for /json/new?{qs_val}, got {r_bad.status}"
                        assert (await r_bad.json()).get("error_code") == "FORBIDDEN_URL"
            assert chrome.new_tab_count == tabs_before

            # Allowed exception: http://127.0.0.1:9300/fp-check succeeds on /json/new
            async with client.put(
                f"{env.gw_cdp_base}/l/{lid}/p/env-01/json/new?http://127.0.0.1:9300/fp-check"
            ) as r_ok_tab:
                assert r_ok_tab.status == 200
            assert chrome.new_tab_count == tabs_before + 1

            # 4) CDP WebSocket Page.navigate & Target.createTarget (including \u escapes & Target.sendMessageToTarget)
            orig_url = chrome.url
            ws = await client.ws_connect(
                f"ws://127.0.0.1:{env.gw_port}/{env.cdp_token}/l/{lid}/p/env-01/devtools/browser/fake"
            )
            try:
                ws_blocked_frames = [
                    json.dumps({"id": 10, "method": "Page.navigate", "params": {"url": "file:///run/fp-internal.token"}}),
                    json.dumps({"id": 11, "method": "Page.navigate", "params": {"url": "http://127.0.0.1:19202/json/list"}}),
                    json.dumps({"id": 12, "method": "Page.navigate", "params": {"url": "http://2130706433:19202/json/list"}}),
                    json.dumps({"id": 13, "method": "Page.navigate", "params": {"url": "http://0x7f000001:19202/json/list"}}),
                    json.dumps({"id": 14, "method": "Target.createTarget", "params": {"url": "http://[::1]:19202/json/list"}}),
                    json.dumps({"id": 15, "method": "Target.createTarget", "params": {"url": "filesystem:http://example.com/temp/x"}}),
                    '{"id":16,"method":"Page.\\u006eavigate","params":{"url":"file:///etc/passwd"}}',
                    json.dumps({
                        "id": 17,
                        "method": "Target.sendMessageToTarget",
                        "params": {
                            "sessionId": "sid-1",
                            "message": json.dumps({
                                "id": 170,
                                "method": "Page.navigate",
                                "params": {"url": "http://127.0.0.1:19202/json/list"},
                            }),
                        },
                    }),
                ]
                for frame_s in ws_blocked_frames:
                    await ws.send_str(frame_s)
                    rep = await asyncio.wait_for(ws.receive_json(), timeout=3.0)
                    assert "error" in rep, f"Expected WS error for {frame_s}, got {rep}"
                    assert rep["error"]["code"] == -32003
                    assert "FORBIDDEN_URL" in rep["error"]["message"]
                assert chrome.url == orig_url, "Blocked CDP navigation reached upstream Chrome!"

                # Allowed http://127.0.0.1:9300/fp-check via Page.navigate succeeds
                await ws.send_json({
                    "id": 18,
                    "method": "Page.navigate",
                    "params": {"url": "http://127.0.0.1:9300/fp-check?env=env-01"},
                })
                rep_ok = await asyncio.wait_for(ws.receive_json(), timeout=3.0)
                assert rep_ok.get("id") == 18 and "result" in rep_ok
                assert chrome.url == "http://127.0.0.1:9300/fp-check?env=env-01"
            finally:
                await ws.close()


@_async_test
async def test_v210_p1_4_readonly_cdp_sandbox_and_scrubbing() -> None:
    """P1-4: readonly CDP sandbox blocks dangerous methods/flags/duplicate in-flight IDs & scrubs DOMSnapshot/DOM.Node/attributeModified cleanly."""
    async with ClusterTestEnv() as env:
        gw = env.gateway_app_mod

        # 1) Unit verification of DOMSnapshot scrubber: wipes orphaned secret strings WITHOUT corrupting shared strings or backendNodeId
        secret_pw = "SuperSecretPass_98765"
        secret_hidden = "CsrfHiddenTok_54321"
        shared_txt = "SharedVisibleValue"
        strings = [
            "HTML",          # 0
            "INPUT",         # 1
            "DIV",           # 2
            "type",          # 3
            "password",      # 4
            "hidden",        # 5
            "text",          # 6
            "value",         # 7
            secret_pw,       # 8  <- also used numerically as a node's backendNodeId below!
            secret_hidden,   # 9
            shared_txt,      # 10 <- shared by hidden input AND visible DIV text!
            "ShadowSecret",  # 11 <- UA shadow child of password input
        ]
        snap_payload = {
            "strings": list(strings),
            "documents": [
                {
                    "documentURL": 0,
                    "nodes": {
                        "parentIndex": [-1, 0, 1, 0, 0, 0],
                        "nodeName": [0, 1, 2, 1, 1, 2],
                        "nodeValue": [-1, -1, 11, -1, -1, -1],
                        "backendNodeId": [1, 8, 9, 10, 11, 12],
                        "attributes": [
                            [],
                            [3, 4, 7, 8],     # <input type="password" value=secret_pw>
                            [],               # UA shadow child under node 1
                            [3, 5, 7, 9],     # <input type="hidden" value=secret_hidden>
                            [3, 5, 7, 10],    # <input type="hidden" value=shared_txt>
                            [3, 6, 7, 10],    # visible non-sensitive node referencing shared_txt
                        ],
                        "inputValue": {"index": [1, 3], "value": [8, 9]},
                        "textValue": {"index": [1, 2], "value": [8, 11]},
                    },
                    "layout": {
                        "nodeIndex": [1, 2, 5],
                        "text": [8, 11, 10],
                    },
                }
            ],
        }
        changed = gw._scrub_dom_snapshot_result(snap_payload)
        assert changed is True
        res_strings = snap_payload["strings"]
        doc0 = snap_payload["documents"][0]
        # Orphaned secret strings MUST be wiped even though backendNodeId contains 8, 9, 11!
        assert res_strings[8] == "", f"Orphaned password string slot was not wiped: {res_strings}"
        assert res_strings[9] == "", f"Orphaned hidden string slot was not wiped: {res_strings}"
        assert res_strings[11] == "", f"Orphaned shadow secret slot was not wiped: {res_strings}"
        # Shared string MUST remain intact for visible nodes!
        assert res_strings[10] == shared_txt
        # backendNodeId MUST NOT be modified!
        assert doc0["nodes"]["backendNodeId"] == [1, 8, 9, 10, 11, 12]
        # Sensitive node values, attributes, inputValue, textValue, and layout.text MUST point to empty string
        for attr_row in (doc0["nodes"]["attributes"][1], doc0["nodes"]["attributes"][3], doc0["nodes"]["attributes"][4]):
            assert res_strings[attr_row[3]] == ""
        assert all(res_strings[v] == "" for v in doc0["nodes"]["inputValue"]["value"])
        assert all(res_strings[v] == "" for v in doc0["nodes"]["textValue"]["value"])
        assert res_strings[doc0["nodes"]["nodeValue"][2]] == ""
        assert res_strings[doc0["layout"]["text"][0]] == ""
        assert res_strings[doc0["layout"]["text"][1]] == ""
        assert res_strings[doc0["layout"]["text"][2]] == shared_txt

        # 2) Unit verification of recursive DOM.Node (contentDocument / templateContent / shadowRoots) & DOM.attributeModified
        sens_nodes: set[tuple[str, int]] = set()
        dom_tree_msg = {
            "id": 50,
            "sessionId": "s1",
            "result": {
                "root": {
                    "nodeId": 1,
                    "nodeName": "#document",
                    "children": [
                        {
                            "nodeId": 2,
                            "nodeName": "IFRAME",
                            "contentDocument": {
                                "nodeId": 3,
                                "nodeName": "#document",
                                "children": [
                                    {
                                        "nodeId": 4,
                                        "nodeName": "INPUT",
                                        "attributes": ["type", "password", "value", "IframeSecret"],
                                        "shadowRoots": [{"nodeId": 5, "nodeName": "#document-fragment", "nodeValue": "Leak"}],
                                    }
                                ],
                            },
                        },
                        {
                            "nodeId": 6,
                            "nodeName": "TEMPLATE",
                            "templateContent": {
                                "nodeId": 7,
                                "nodeName": "#document-fragment",
                                "children": [
                                    {
                                        "nodeId": 8,
                                        "nodeName": "INPUT",
                                        "attributes": ["type", "hidden", "value", "TemplateSecret"],
                                    }
                                ],
                            },
                        },
                        {
                            "nodeId": 9,
                            "nodeName": "DIV",
                            "shadowRoots": [
                                {
                                    "nodeId": 10,
                                    "nodeName": "#document-fragment",
                                    "children": [
                                        {
                                            "nodeId": 11,
                                            "nodeName": "INPUT",
                                            "attributes": ["type", "password", "value", "ShadowHostSecret"],
                                        }
                                    ],
                                }
                            ],
                        },
                    ],
                }
            },
        }
        out_str, done_ids = gw._scrub_readonly_frame_sync(json.dumps(dom_tree_msg), sens_nodes)
        assert ("s1", 50) in done_ids
        assert "IframeSecret" not in out_str
        assert "TemplateSecret" not in out_str
        assert "ShadowHostSecret" not in out_str
        parsed_dom = json.loads(out_str)
        iframe_inp = parsed_dom["result"]["root"]["children"][0]["contentDocument"]["children"][0]
        assert iframe_inp["attributes"][3] == ""
        assert "shadowRoots" not in iframe_inp
        assert ("s1", 4) in sens_nodes and ("s1", 8) in sens_nodes and ("s1", 11) in sens_nodes

        attr_mod_msg = {
            "method": "DOM.attributeModified",
            "sessionId": "s1",
            "params": {"nodeId": 99, "name": "value", "value": "TypedSecretValue"},
        }
        out_attr, _ = gw._scrub_readonly_frame_sync(json.dumps(attr_mod_msg), sens_nodes)
        assert "TypedSecretValue" not in out_attr
        assert json.loads(out_attr)["params"]["value"] == ""

        # 3) Live end-to-end readonly WS sandbox test through Gateway
        async with aiohttp.ClientSession() as client:
            async with client.post(
                f"{env.gw_cdp_base}/profiles/env-01/claim",
                json={"owner": "ro-sandbox", "mode": "readonly"},
            ) as r_ro:
                assert r_ro.status == 200
                ro_lid = (await r_ro.json())["lease_id"]

            chrome = env.chromes[19201]
            gate_entered = asyncio.Event()
            gate_release = asyncio.Event()

            async def _custom_ro_chrome(ws_up: web.WebSocketResponse, pkt: dict[str, Any]) -> bool:
                method = str(pkt.get("method") or "")
                rid = pkt.get("id")
                sid = pkt.get("sessionId")
                if method == "Page.getLayoutMetrics" and rid == 700:
                    gate_entered.set()
                    await gate_release.wait()
                    reply: dict[str, Any] = {"id": rid, "result": {"cssVisualViewport": {"clientWidth": 1280, "clientHeight": 860}}}
                    if sid:
                        reply["sessionId"] = sid
                    await ws_up.send_json(reply)
                    return True
                if method == "DOMSnapshot.captureSnapshot" and rid == 710:
                    reply = {"id": rid, "result": copy.deepcopy(snap_payload)}
                    if sid:
                        reply["sessionId"] = sid
                    await ws_up.send_json(reply)
                    await ws_up.send_json({
                        "method": "DOM.attributeModified",
                        "sessionId": sid or "s-ro",
                        "params": {"nodeId": 77, "name": "value", "value": "LiveEventSecret"},
                    })
                    return True
                if method == "Page.captureScreenshot" and rid == 720:
                    # Fast-path response (no sensitive keywords) MUST still clear inflight id 720
                    reply = {"id": rid, "result": {"data": _BLANK_PNG_B64}}
                    if sid:
                        reply["sessionId"] = sid
                    await ws_up.send_json(reply)
                    return True
                return False

            chrome.custom_ws_responder = _custom_ro_chrome
            ws = await client.ws_connect(
                f"ws://127.0.0.1:{env.gw_port}/{env.cdp_token}/l/{ro_lid}/p/env-01/devtools/browser/fake"
            )
            try:
                # 3a) Forbidden methods & flags return -32001 immediately
                forbidden_cmds = [
                    {"id": 601, "method": "DOM.getOuterHTML", "params": {"nodeId": 1}},
                    {"id": 602, "method": "DOMSnapshot.getSnapshot", "params": {"computedStyleWhitelist": []}},
                    {"id": 603, "method": "Page.getNavigationHistory"},
                    {"id": 604, "method": "Page.getResourceTree"},
                    {"id": 605, "method": "DOM.getDocument", "params": {"depth": -1, "pierce": True}},
                    {"id": 606, "method": "DOM.describeNode", "params": {"nodeId": 1, "pierce": True}},
                    {"id": 607, "method": "DOM.getNodeForLocation", "params": {"x": 10, "y": 10, "includeUserAgentShadowDOM": True}},
                    {
                        "id": 608,
                        "method": "Target.sendMessageToTarget",
                        "params": {
                            "sessionId": "s-ro",
                            "message": json.dumps({"id": 6080, "method": "DOM.getOuterHTML", "params": {"nodeId": 1}}),
                        },
                    },
                ]
                for cmd in forbidden_cmds:
                    await ws.send_json(cmd)
                    rep = await asyncio.wait_for(ws.receive_json(), timeout=3.0)
                    assert rep.get("id") == cmd["id"]
                    assert "error" in rep and rep["error"]["code"] == -32001, f"Expected -32001 for {cmd}, got {rep}"

                # 3b) Duplicate in-flight (sessionId, id) is rejected while first request is still pending
                await ws.send_json({"id": 700, "sessionId": "s-ro", "method": "Page.getLayoutMetrics"})
                await asyncio.wait_for(gate_entered.wait(), timeout=3.0)
                await ws.send_json({"id": 700, "sessionId": "s-ro", "method": "Browser.getVersion"})
                dup_rep = await asyncio.wait_for(ws.receive_json(), timeout=3.0)
                assert dup_rep.get("id") == 700 and dup_rep.get("sessionId") == "s-ro"
                assert dup_rep["error"]["code"] == -32001
                assert "Duplicate in-flight" in dup_rep["error"]["message"]

                # Release first request -> completes cleanly, and reusing (s-ro, 700) afterwards succeeds
                gate_release.set()
                first_rep = await asyncio.wait_for(ws.receive_json(), timeout=3.0)
                assert first_rep.get("id") == 700 and "result" in first_rep
                await ws.send_json({"id": 700, "sessionId": "s-ro", "method": "Browser.getVersion"})
                reused_rep = await asyncio.wait_for(ws.receive_json(), timeout=3.0)
                assert reused_rep.get("id") == 700 and "result" in reused_rep

                # 3c) Live DOMSnapshot + DOM.attributeModified scrubbing over WS
                await ws.send_json({"id": 710, "sessionId": "s-ro", "method": "DOMSnapshot.captureSnapshot", "params": {"computedStyles": []}})
                snap_rep = await asyncio.wait_for(ws.receive_json(), timeout=3.0)
                ev_rep = await asyncio.wait_for(ws.receive_json(), timeout=3.0)
                raw_snap_rep = json.dumps(snap_rep)
                assert secret_pw not in raw_snap_rep and secret_hidden not in raw_snap_rep
                assert shared_txt in raw_snap_rep
                assert ev_rep.get("method") == "DOM.attributeModified"
                assert ev_rep["params"]["value"] == ""

                # 3d) Fast-path screenshot pops inflight id so reusing id=720 works cleanly
                await ws.send_json({"id": 720, "sessionId": "s-ro", "method": "Page.captureScreenshot"})
                shot1 = await asyncio.wait_for(ws.receive_json(), timeout=3.0)
                assert shot1.get("id") == 720 and "result" in shot1
                await ws.send_json({"id": 720, "sessionId": "s-ro", "method": "Page.captureScreenshot"})
                shot2 = await asyncio.wait_for(ws.receive_json(), timeout=3.0)
                assert shot2.get("id") == 720 and "result" in shot2
            finally:
                chrome.custom_ws_responder = None
                gate_release.set()
                await ws.close()


@_async_test
async def test_v210_mcp_coordinates_dpr_iframe_som_and_stale_ref() -> None:
    """P0-3/P1-3/P2: DPR 1.25/1.5 snap_scale, scrollOffset=None, cull_occluded_refs scroll, hidden/clipped iframe, no double-offset, StaleRefError & SoM/image_px/norm_1000 scrollbar drift."""
    import fp_harness_core as fph

    # 1) _derive_dpr handles Blink's visualViewport.clientWidth == cssVisualViewport.clientWidth correctly
    assert fph._derive_dpr(
        {
            "visualViewport": {"clientWidth": 1024, "clientHeight": 640, "zoom": 1.25},
            "cssVisualViewport": {"clientWidth": 1024, "clientHeight": 640},
        },
        cw=1024,
        ch=640,
    ) == 1.25
    assert fph._derive_dpr(
        {
            "visualViewport": {"clientWidth": 1280, "clientHeight": 720},
            "cssVisualViewport": {"clientWidth": 1280, "clientHeight": 720},
            "contentSize": {"width": 1920, "height": 2400},
            "cssContentSize": {"width": 1280, "height": 1600},
        },
        cw=1280,
        ch=720,
    ) == 1.5
    assert fph._derive_dpr(
        {
            "visualViewport": {"clientWidth": 1280, "clientHeight": 720},
            "cssVisualViewport": {"clientWidth": 1280, "clientHeight": 720},
        },
        cw=1280,
        ch=720,
        raw_png_w=1920,
        raw_png_h=1080,
    ) == 1.5

    # 2) snap_scale at DPR 1.25 & 1.5 (with AdjustInt rounding drift) AND scrollOffset=None uses CSS page_scroll directly
    for test_dpr in (1.25, 1.5):
        strings = ["HTML", "BUTTON", "block", "visible", "1", "auto", "pointer", "id", "dpr-btn"]
        # Element sits at CSS document (300, 350, 120, 40); physical bounds in DOMSnapshot are * test_dpr.
        # Page is scrolled by CSS (100, 200) -> expected CSS viewport bbox is (200, 150, 120, 40).
        snap_dpr = {
            "strings": strings,
            "documents": [
                {
                    # Slight +1px Blink AdjustInt rounding drift on contentWidth
                    "contentWidth": int(round(1280 * test_dpr)) + 1,
                    "contentHeight": int(round(1600 * test_dpr)),
                    "scrollOffsetX": None,
                    "scrollOffsetY": None,
                    "nodes": {
                        "parentIndex": [-1, 0],
                        "nodeName": [0, 1],
                        "backendNodeId": [1, 101],
                        "attributes": [[], [7, 8]],
                        "isClickable": {"index": [1]},
                    },
                    "layout": {
                        "nodeIndex": [0, 1],
                        "bounds": [
                            [0, 0, 1280 * test_dpr, 1600 * test_dpr],
                            [300 * test_dpr, 350 * test_dpr, 120 * test_dpr, 40 * test_dpr],
                        ],
                        "styles": [
                            [2, 3, 4, 5, 5],
                            [2, 3, 4, 5, 6],
                        ],
                        "text": [-1, -1],
                    },
                }
            ],
        }
        lm_dpr = {
            "contentSize": {"width": int(round(1280 * test_dpr)) + 1, "height": int(round(1600 * test_dpr))},
            "cssContentSize": {"width": 1280, "height": 1600},
        }
        refs_dpr, _, _ = fph._extract_candidates_from_snapshot(
            snap_dpr,
            {101: {"role": "button", "name": f"Btn-{test_dpr}", "value": "", "states": []}},
            css_w=1280,
            css_h=720,
            page_scroll_x=100.0,
            page_scroll_y=200.0,
            dpr=test_dpr,
            layout_metrics=lm_dpr,
        )
        assert len(refs_dpr) == 1
        assert refs_dpr[0].bbox_css == (200.0, 150.0, 120.0, 40.0), (
            f"DPR {test_dpr} scrollOffset=None coordinate drift: got {refs_dpr[0].bbox_css}"
        )

    # 3) Hidden/display:none/unseeded/overflowed <iframe> filtering + '#' pseudo-node skipping + _is_related_in_dom depth 64 & cycle safety
    ifr_strings = [
        "HTML", "IFRAME", "BUTTON", "#DOCUMENT",
        "block", "none", "visible", "1", "auto", "pointer",
        "id", "hidden-btn", "vis-btn", "clip-btn", "out-btn", "orphan-btn",
    ]
    auto_style = [4, 6, 7, 8, 8]
    vis_style = [4, 6, 7, 8, 9]
    none_style = [5, 6, 7, 8, 9]
    ifr_snap = {
        "strings": ifr_strings,
        "documents": [
            # doc 0: main doc with display:none iframe -> doc 1, visible iframe (100,100,300,200) -> doc 2, and #DOCUMENT pseudo-node
            {
                "contentWidth": 1280,
                "contentHeight": 800,
                "scrollOffsetX": 0,
                "scrollOffsetY": 0,
                "nodes": {
                    "parentIndex": [-1, 0, 0, 0],
                    "nodeName": [0, 1, 1, 3],
                    "backendNodeId": [1, 10, 20, 30],
                    "attributes": [[], [], [], []],
                    "isClickable": {"index": [3]},
                    "contentDocumentIndex": {"index": [1, 2], "value": [1, 2]},
                },
                "layout": {
                    "nodeIndex": [0, 1, 2, 3],
                    "bounds": [
                        [0, 0, 1280, 800],
                        [50, 50, 300, 200],
                        [100, 100, 300, 200],
                        [10, 10, 200, 50],
                    ],
                    "styles": [auto_style, none_style, auto_style, vis_style],
                    "text": [-1, -1, -1, -1],
                },
            },
            # doc 1: child of display:none iframe -> MUST NOT leak!
            {
                "scrollOffsetX": 0,
                "scrollOffsetY": 0,
                "nodes": {
                    "parentIndex": [-1, 0],
                    "nodeName": [0, 2],
                    "backendNodeId": [100, 101],
                    "attributes": [[], [10, 11]],
                    "isClickable": {"index": [1]},
                },
                "layout": {
                    "nodeIndex": [0, 1],
                    "bounds": [[0, 0, 300, 200], [10, 10, 100, 40]],
                    "styles": [vis_style, vis_style],
                    "text": [-1, -1],
                },
            },
            # doc 2: child of visible iframe (100,100..400,300) with 1 visible, 1 partially overflowing, 1 completely outside
            {
                "scrollOffsetX": 0,
                "scrollOffsetY": 0,
                "nodes": {
                    "parentIndex": [-1, 0, 0, 0],
                    "nodeName": [0, 2, 2, 2],
                    "backendNodeId": [200, 201, 202, 203],
                    "attributes": [[], [10, 12], [10, 13], [10, 14]],
                    "isClickable": {"index": [1, 2, 3]},
                },
                "layout": {
                    "nodeIndex": [0, 1, 2, 3],
                    "bounds": [
                        [0, 0, 400, 400],
                        [20, 30, 100, 40],    # fully inside -> (120, 130, 100, 40)
                        [260, 180, 100, 60],  # overflows right & bottom -> clipped to (360, 280, 40, 20)
                        [20, 250, 100, 40],   # completely below iframe bottom -> filtered out
                    ],
                    "styles": [vis_style, vis_style, vis_style, vis_style],
                    "text": [-1, -1, -1, -1],
                },
            },
            # doc 3: unseeded orphan subdocument -> MUST NOT default to (0, 0)!
            {
                "scrollOffsetX": 0,
                "scrollOffsetY": 0,
                "nodes": {
                    "parentIndex": [-1, 0],
                    "nodeName": [0, 2],
                    "backendNodeId": [300, 301],
                    "attributes": [[], [10, 15]],
                    "isClickable": {"index": [1]},
                },
                "layout": {
                    "nodeIndex": [0, 1],
                    "bounds": [[0, 0, 300, 200], [15, 15, 100, 40]],
                    "styles": [vis_style, vis_style],
                    "text": [-1, -1],
                },
            },
        ],
    }
    ifr_refs, _, _ = fph._extract_candidates_from_snapshot(
        ifr_snap,
        {},
        css_w=1280,
        css_h=800,
        page_scroll_x=0.0,
        page_scroll_y=0.0,
        dpr=1.0,
    )
    by_bnid = {r.backend_node_id: r for r in ifr_refs}
    assert set(by_bnid.keys()) == {201, 202}, f"Unexpected iframe/pseudo refs: {by_bnid}"
    assert by_bnid[201].bbox_css == (120.0, 130.0, 100.0, 40.0) and by_bnid[201].in_subframe is True
    assert by_bnid[202].bbox_css == (360.0, 280.0, 40.0, 20.0) and by_bnid[202].in_subframe is True

    # Deep DOM ancestry (>12, up to 64) + cycle guard
    deep_pmap = {i: i - 1 for i in range(2, 45)}
    assert fph._is_related_in_dom(44, 1, deep_pmap) is True
    assert fph._is_related_in_dom(1, 44, deep_pmap) is True
    cyclic_pmap = {1: 2, 2: 1}
    assert fph._is_related_in_dom(1, 999, cyclic_pmap) is False

    # 4) cull_occluded_refs adds page_scroll_x/y and skips in_subframe elements
    probed_locs: list[tuple[int, int]] = []

    class _MockCDPForCull:
        css_w = 1280
        css_h = 800
        active_session_id = "sid-cull"

        async def send(self, method: str, params: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
            assert method == "DOM.getNodeForLocation"
            probed_locs.append((int(params["x"]), int(params["y"])))
            return {"backendNodeId": 10}

    ref_top = fph.InteractiveRef(
        index=1, backend_node_id=10, role="button", tag="BUTTON", name="Top",
        value="", bbox_css=(100.0, 60.0, 40.0, 40.0), center_css=(120.0, 80.0),
        frame_offset=(0.0, 0.0), in_subframe=False,
    )
    ref_sub = fph.InteractiveRef(
        index=2, backend_node_id=201, role="button", tag="BUTTON", name="Sub",
        value="", bbox_css=(120.0, 130.0, 100.0, 40.0), center_css=(170.0, 150.0),
        frame_offset=(100.0, 100.0), in_subframe=True,
    )
    kept_refs = await fph.cull_occluded_refs(
        _MockCDPForCull(), [ref_top, ref_sub], {10: 1}, page_scroll_x=50.0, page_scroll_y=400.0
    )
    assert [r.backend_node_id for r in kept_refs] == [10, 201]
    assert probed_locs == [(170, 480)], f"Expected scrolled document coords (170, 480), got {probed_locs}"

    # 5) DOM.getContentQuads has NO double frame_offset AND _resolve_action_target raises StaleRefError on <2px / CDP_ERROR / offscreen
    core = fph.BrowserHarnessCore(default_owner="coord-test")
    sub_entry = fph.InteractiveRef(
        index=1, backend_node_id=201, role="button", tag="BUTTON", name="IframeBtn",
        value="", bbox_css=(220.0, 170.0, 100.0, 40.0), center_css=(270.0, 190.0),
        frame_offset=(200.0, 150.0), in_subframe=True,
    )

    class _MockCDPForResolve:
        def __init__(self, quad_behavior: Any) -> None:
            self.css_w = 1280
            self.css_h = 800
            self.dpr = 1.0
            self.sent_img_w = 1280
            self.sent_img_h = 800
            self.shot_css_w = 1280.0
            self.shot_css_h = 800.0
            self.active_session_id = "sid-res"
            self.ref_table = {1: sub_entry}
            self._quad_behavior = quad_behavior

        async def send(self, method: str, params: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
            if method == "DOM.scrollIntoViewIfNeeded":
                return {}
            if method == "DOM.getContentQuads":
                return self._quad_behavior()
            return {}

    # 5a) Valid subframe quad in top-level viewport coords -> NO +frame_offset double shift!
    qx, qy, _ = await core._resolve_action_target(
        _MockCDPForResolve(lambda: {"quads": [[220, 170, 320, 170, 320, 210, 220, 210]]}),
        {"type": "click", "ref": "@e1"},
    )
    assert 220 <= qx <= 320 and 170 <= qy <= 210, f"Double frame_offset detected! got ({qx}, {qy})"

    # 5b) <2px quad -> StaleRefError
    with pytest.raises(fph.StaleRefError):
        await core._resolve_action_target(
            _MockCDPForResolve(lambda: {"quads": [[100, 100, 101.2, 100, 101.2, 101.2, 100, 101.2]]}),
            {"type": "click", "ref": "@e1"},
        )

    # 5c) Non-recoverable CDP_ERROR (detached / layout object / No node / Could not compute content quads) -> StaleRefError
    for cdp_err_msg in (
        "Node is detached from document",
        "Node does not have a layout object",
        "No node with given id found",
        "Could not compute content quads",
    ):
        def _raise_cdp(msg: str = cdp_err_msg) -> Any:
            raise fph.HarnessError(msg, error_code="CDP_ERROR")

        with pytest.raises(fph.StaleRefError):
            await core._resolve_action_target(_MockCDPForResolve(_raise_cdp), {"type": "click", "ref": "@e1"})

    # 5d) Completely offscreen quad (-500) -> StaleRefError (NEVER clamp to x=1!)
    with pytest.raises(fph.StaleRefError):
        await core._resolve_action_target(
            _MockCDPForResolve(lambda: {"quads": [[-500, -400, -350, -400, -350, -360, -500, -360]]}),
            {"type": "click", "ref": "@e1"},
        )

    # 6) SoM, image_px, AND norm_1000 scrollbar drift compensation (including dual scrollbars at DPR 1.25)
    shot_w, shot_h = fph.compute_shot_css_size(raw_w=1600, raw_h=900, css_w=1265, css_h=705, dpr=1.25)
    assert shot_w == pytest.approx(1280.0) and shot_h == pytest.approx(720.0)

    nx, ny = fph.convert_tier3_coords(
        500, 500, "norm_1000",
        css_w=1265, css_h=705, sent_img_w=1280, sent_img_h=720, dpr=1.25,
        shot_css_w=shot_w, shot_css_h=shot_h,
    )
    assert nx == 640 and ny == 360

    ix, iy = fph.convert_tier3_coords(
        640, 360, "image_px",
        css_w=1265, css_h=705, sent_img_w=1280, sent_img_h=720, dpr=1.25,
        shot_css_w=shot_w, shot_css_h=shot_h,
    )
    assert ix == 640 and iy == 360

    raw_png_1600 = base64.b64decode(_make_blank_png_b64(1600, 900))
    som_png, sw, sh = fph.render_out_of_band_som_png(
        raw_png_1600, [ref_top], css_w=1265, css_h=705, dpr=1.25, annotate=True, max_dim=1344
    )
    assert sw == 1344 and sh == 756 and len(som_png) > 100


@_async_test
async def test_v210_mcp_handoff_4423_lease_ws_rewrite_redaction_and_lsp_framing() -> None:
    """P1-9 & P2: 4423 preserves _leases with paused_by_handoff (no self-lockout on resume) vs 4409/4403 pops _leases; WS rewrite overrides placeholder; redact_secrets/details/tags; LSP framing."""
    import fp_browser_mcp as mcp_mod

    async with ClusterTestEnv() as env:
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as admin:
            csrf = await env.admin_login(admin)
            adm_hdr = {"X-CSRF-Token": csrf}

            harness = env.new_harness(owner="handoff-worker")
            try:
                # 1) Claim exclusive lease + observe -> active WS session
                await harness.claim_env("env-01", mode="exclusive")
                _, _, m1 = await harness.observe("env-01", mode="compact")
                assert m1["refs_count"] == 2
                orig_lid = harness._leases[("env-01", "exclusive")].lease_id
                assert "env-01" in harness._sessions

                # Trigger human handoff -> gateway closes active WS with 4423 ENV_HANDOFF_PENDING
                async with admin.post(
                    f"{env.mgr_base}/api/profiles/env-01/handoff",
                    json={"reason": "captcha_challenge", "focus": False},
                    headers=adm_hdr,
                ) as r_ho:
                    assert r_ho.status == 200
                await env.gateway_app_mod.sync_ws_presence_once(env.gw_app)
                await asyncio.sleep(0.05)

                # act() & observe() MUST raise ENV_HANDOFF_PENDING, pop dead session, KEEP _leases with paused_by_handoff=True!
                with pytest.raises(env.harness_mod.HarnessError) as act_ho_err:
                    await harness.act("env-01", [{"type": "click", "ref": "@e1"}], observe_after="compact")
                assert act_ho_err.value.error_code == "ENV_HANDOFF_PENDING"
                assert "env-01" not in harness._sessions
                rec_after_ho = harness._leases.get(("env-01", "exclusive"))
                assert rec_after_ho is not None and rec_after_ho.lease_id == orig_lid
                assert rec_after_ho.paused_by_handoff is True

                with pytest.raises(env.harness_mod.HarnessError) as obs_ho_err:
                    await harness.observe("env-01", mode="compact")
                assert obs_ho_err.value.error_code == "ENV_HANDOFF_PENDING"
                assert ("env-01", "exclusive") in harness._leases
                assert harness._leases[("env-01", "exclusive")].paused_by_handoff is True

                # Admin completes handoff (/api/profiles/env-01/resume) -> Agent resumes cleanly with SAME lease (NO 409 self-lockout!)
                async with admin.post(
                    f"{env.mgr_base}/api/profiles/env-01/resume",
                    json={},
                    headers=adm_hdr,
                ) as r_res:
                    assert r_res.status == 200

                _, _, m_resumed = await harness.observe("env-01", mode="compact")
                assert m_resumed["refs_count"] == 2
                assert harness._leases[("env-01", "exclusive")].lease_id == orig_lid
                assert harness._leases[("env-01", "exclusive")].paused_by_handoff is False
                _, _, m_act_ok = await harness.act("env-01", [{"type": "click", "ref": "@e1"}], observe_after="compact")
                assert m_act_ok["batch"]["executed_steps"] == 1

                # 2) Contrast: mid-flight 4409 LEASE_EXPIRED inside act() pops _leases (and never replays writes)
                chrome = env.chromes[19201]
                clicks_before_4409 = chrome.click_count
                in_click = asyncio.Event()
                rel_click = asyncio.Event()
                chrome.action_gate = (in_click, rel_click)
                act_4409_task = asyncio.create_task(
                    harness.act("env-01", [{"type": "click", "ref": "@e1"}], observe_after="compact")
                )
                try:
                    await asyncio.wait_for(in_click.wait(), timeout=5.0)
                    # Expire lease + mark WS idle so gateway sync closes the open WS with 4409 LEASE_EXPIRED
                    for c_entry in env.gw_app["active_ws"].get("env-01", ()):
                        c_entry.last_activity_mono = time.monotonic() - 120.0
                    async with env.mgr.state_lock:
                        env.mgr.exclusive_leases["env-01"]["expires_mono"] = time.monotonic() - 5.0
                    await env.gateway_app_mod.sync_ws_presence_once(env.gw_app)
                    with pytest.raises(env.harness_mod.HarnessError) as exp_err:
                        await asyncio.wait_for(act_4409_task, timeout=5.0)
                    assert exp_err.value.error_code == "LEASE_EXPIRED"
                    assert ("env-01", "exclusive") not in harness._leases
                    assert "env-01" not in harness._sessions
                    assert chrome.click_count == clicks_before_4409
                finally:
                    chrome.action_gate = None
                    rel_click.set()

                # 3) Contrast: 4403 FORBIDDEN (agent_enabled=False) pops _leases
                await harness.claim_env("env-01", mode="exclusive")
                await harness.observe("env-01", mode="compact")
                async with admin.patch(
                    f"{env.mgr_base}/api/profiles/env-01",
                    json={"agent_enabled": False},
                    headers=adm_hdr,
                ) as r_dis:
                    assert r_dis.status == 200
                await env.gateway_app_mod.sync_ws_presence_once(env.gw_app)
                await asyncio.sleep(0.05)
                with pytest.raises(env.harness_mod.HarnessError) as forb_err:
                    await harness.observe("env-01", mode="compact")
                assert forb_err.value.status == 403 or forb_err.value.error_code == "FORBIDDEN"
                assert ("env-01", "exclusive") not in harness._leases

                # 4) _normalize_ws_debugger_url ALWAYS overrides placeholder PUBLIC_GATEWAY_URL
                fake_lease = env.harness_mod.LeaseRecord(
                    env_id="env-01",
                    lease_id="ls_abcdef1234567890",
                    mode="exclusive",
                    owner="w",
                    ttl_sec=120,
                    expires_mono=time.monotonic() + 120.0,
                    leased_http_base="http://127.0.0.1:9224/my_tok/l/ls_abcdef1234567890/p/env-01",
                    leased_ws_base="ws://127.0.0.1:9224/my_tok/l/ls_abcdef1234567890/p/env-01",
                )
                rewritten = harness._normalize_ws_debugger_url(
                    "wss://your-cdp-domain.example.com/my_tok/l/ls_abcdef1234567890/p/env-01/devtools/browser/abc?x=1",
                    fake_lease,
                )
                assert rewritten == "ws://127.0.0.1:9224/my_tok/l/ls_abcdef1234567890/p/env-01/devtools/browser/abc?x=1"
            finally:
                await harness.shutdown()

        # Gateway _resolve_public_ws_base ignores example.com placeholder and derives from request host + X-Forwarded-Proto
        dummy_req = mock.Mock()
        dummy_req.app = {"explicit_cdp_token": "tok_live_999"}
        dummy_req.headers = {"X-Forwarded-Proto": "https"}
        dummy_req.scheme = "http"
        dummy_req.host = "cdp.internal.lan:9224"
        with mock.patch.dict(
            os.environ,
            {"PUBLIC_GATEWAY_URL": "https://your-cdp-domain.example.com", "PUBLIC_WS_BASE": ""},
            clear=False,
        ):
            resolved_ws = env.gateway_app_mod._resolve_public_ws_base(dummy_req)
            assert resolved_ws == "wss://cdp.internal.lan:9224/tok_live_999"

        # 5) redact_secrets + sanitize_public_dict(he.details) + normalize_tags
        gw_cfg = env.harness_mod.GatewayEndpointConfig(
            http_base="https://gw.test/s3cr3t%2Btok",
            ws_base="wss://gw.test/s3cr3t%2Btok",
            origin_http="https://gw.test",
            origin_ws="wss://gw.test",
            token="s3cr3t+tok",
        )
        msg_with_secrets = (
            "Failed https://gw.test/s3cr3t%2Btok/p/env-01 raw=s3cr3t+tok lease=ls_0123456789abcdef "
            "ref=https://github.com/org/repo/issues/42"
        )
        red = env.harness_mod.redact_secrets(msg_with_secrets, gw_cfg)
        assert "s3cr3t+tok" not in red and "s3cr3t%2Btok" not in red and "ls_0123456789abcdef" not in red
        assert "https://github.com/org/repo/issues/42" in red

        # gw=None redacts gateway URL tokens without over-redacting normal GitHub URLs
        red_no_gw = env.harness_mod.redact_secrets(
            "hit https://gw.test/abcdef0123456789/profiles/env-01 and https://github.com/org/repo/issues/42",
            None,
        )
        assert "abcdef0123456789" not in red_no_gw
        assert "https://github.com/org/repo/issues/42" in red_no_gw

        # MCP _dispatch_tool_call sanitizes he.details through sanitize_public_dict
        mcp_mod = importlib.reload(mcp_mod)
        srv = mcp_mod.DualFramingStdioServer()
        srv.core._gw = gw_cfg

        async def _raise_leaky_details(*_a: Any, **_kw: Any) -> Any:
            raise mcp_mod.HarnessError(
                "Error hitting https://gw.test/s3cr3t+tok/profiles/env-01",
                error_code="ENV_LEASED",
                status=409,
                details={
                    "lease_id": "ls_deadbeef00112233",
                    "leased_cdp_url": "https://gw.test/s3cr3t+tok/l/ls_deadbeef00112233/p/env-01",
                    "hint": "raw s3cr3t+tok with ls_deadbeef00112233",
                },
            )

        with mock.patch.object(srv.core, "list_envs", side_effect=_raise_leaky_details):
            tool_out = await srv._dispatch_tool_call("fp_list_envs", {})
        assert tool_out["isError"] is True
        err_txt = tool_out["content"][0]["text"]
        assert "s3cr3t+tok" not in err_txt and "ls_deadbeef00112233" not in err_txt
        err_obj = json.loads(err_txt)
        assert "lease_id" not in err_obj["details"] and "leased_cdp_url" not in err_obj["details"]
        assert "***" in err_obj["details"]["hint"]

        # normalize_tags (string with Chinese/ASCII commas, newlines, leading '#', dedup + list)
        assert env.harness_mod.normalize_tags("#跨境电商, 社媒，测试\n#社媒, ") == ["跨境电商", "社媒", "测试"]
        assert env.harness_mod.normalize_tags(["#alpha, beta", " beta ", "#gamma"]) == ["alpha", "beta", "gamma"]

        # 6) LSP framing: arbitrary header order, malformed-line recovery without swallowing next JSON, truncated & oversized EOF
        body1 = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
        body2 = b'{"jsonrpc":"2.0","id":2,"method":"ping"}'
        stream = io.BytesIO(
            b"Content-Type: application/vscode-jsonrpc; charset=utf-8\r\n"
            + f"Content-Length: {len(body1)}\r\n\r\n".encode("ascii")
            + body1
            + b"malformed garbage line\n"
            + body2
            + b"\n"
            + b"X-Custom: foo\r\n"
            + body2
            + b"\n"
        )
        f1, cl1 = mcp_mod.DualFramingStdioServer._read_next_frame_sync(stream)
        assert f1 == body1 and cl1 is True
        f_bad, cl_bad = mcp_mod.DualFramingStdioServer._read_next_frame_sync(stream)
        assert f_bad == b"malformed garbage line" and cl_bad is False
        f2, cl2 = mcp_mod.DualFramingStdioServer._read_next_frame_sync(stream)
        assert f2 == body2 and cl2 is False
        # Non-header JSON line right after an unterminated header line is recovered instead of swallowed
        f3, cl3 = mcp_mod.DualFramingStdioServer._read_next_frame_sync(stream)
        assert f3 == body2 and cl3 is False

        # Truncated body & >64 MiB Content-Length fail closed cleanly
        trunc_stream = io.BytesIO(b"Content-Length: 50\r\n\r\nshort")
        assert mcp_mod.DualFramingStdioServer._read_next_frame_sync(trunc_stream) == (None, True)
        huge_stream = io.BytesIO(b"Content-Length: 999999999\r\n\r\n{}")
        assert mcp_mod.DualFramingStdioServer._read_next_frame_sync(huge_stream) == (None, True)


@_async_test
async def test_v210_server_memory_singbox_ws_presence_http_scrub_and_fonts() -> None:
    """P1-5/6/7/8/10/11: device_memory linear MiB bucketing, sing-box parsing, sync_ws_presence guards, HTTP/ttl_sec validation, _scrubbed_child_env, macOS fontconfig."""
    async with ClusterTestEnv() as env:
        fm = env.fp_manager

        # 1) compute_host_device_memory_gb linear MiB rounding edge cases (tie goes to lower power of 2, clamped [2, 32])
        def _mock_mem_gb(mib: int) -> int:
            page_sz = 4096
            pages = (mib * 1024 * 1024) // page_sz

            def _fake_sysconf(name: str) -> int:
                if name == "SC_PHYS_PAGES":
                    return pages
                if name == "SC_PAGE_SIZE":
                    return page_sz
                raise ValueError(name)

            with mock.patch.object(os, "sysconf", _fake_sysconf, create=True):
                return fm.compute_host_device_memory_gb()

        assert _mock_mem_gb(1024) == 2      # 1 GiB -> clamped to 2
        assert _mock_mem_gb(6144) == 4      # 6 GiB midpoint (2048 == 2048) -> linear tie goes to 4 (not log2's 8!)
        assert _mock_mem_gb(6145) == 8      # 6 GiB + 1 MiB -> 8
        assert _mock_mem_gb(12288) == 8     # 12 GiB midpoint -> 8
        assert _mock_mem_gb(12289) == 16    # 12 GiB + 1 MiB -> 16
        assert _mock_mem_gb(24576) == 16    # 24 GiB midpoint -> 16
        assert _mock_mem_gb(24577) == 32    # 24 GiB + 1 MiB -> 32
        assert _mock_mem_gb(32768) == 32    # 32 GiB -> 32
        assert _mock_mem_gb(65536) == 32    # 64 GiB -> clamped to 32

        # 2) sing-box parsing: '+' preservation, raw WS path ed= stripping, IPv6 validation, vmess:// alpn list & ?remarks=
        vless_url = (
            "vless://11111111-2222-3333-4444-555555555555@vless.example.test:443"
            "?security=reality&pbk=AbC+dEf==&sid=0a1b&type=ws"
            "&path=/ws%3Ftoken%3Da+b%3D%3D%26ed%3D2048%26keep%3Dx%252By"
        )
        p_vless = fm.parse_proxy_url(vless_url)
        out_vl = p_vless["outbound"]
        assert out_vl["tls"]["reality"]["public_key"] == "AbC+dEf=="
        assert out_vl["transport"]["type"] == "ws"
        assert out_vl["transport"]["max_early_data"] == 2048
        assert out_vl["transport"]["early_data_header_name"] == "Sec-WebSocket-Protocol"
        assert out_vl["transport"]["path"] == "/ws?token=a+b==&keep=x%2By"

        # Unbracketed IPv6 & invalid bracketed host rejected; valid bracketed IPv6 accepted
        with pytest.raises(ValueError):
            fm.parse_proxy_url("socks5://2001:db8::1:1080")
        with pytest.raises(ValueError):
            fm.parse_proxy_url("socks5://[not-an-ip]:1080")
        p_v6 = fm.parse_proxy_url("socks5://[2001:db8::1]:1080")
        assert p_v6["host"] == "2001:db8::1" and p_v6["port"] == 1080

        # vmess:// JSON with alpn list AND ?remarks= suffix
        vmess_json = {
            "v": "2",
            "ps": "Node",
            "add": "2001:db8::2",
            "port": "443",
            "id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            "aid": "0",
            "net": "ws",
            "path": "/chat?sig=p+q==&ed=1024",
            "tls": "tls",
            "sni": "vmess.example.test",
            "alpn": ["h2", "http/1.1"],
        }
        vmess_b64 = base64.b64encode(json.dumps(vmess_json).encode("utf-8")).decode("ascii")
        p_vm = fm.parse_proxy_url(f"vmess://{vmess_b64}?remarks=My+Node")
        assert p_vm["host"] == "2001:db8::2" and p_vm["port"] == 443
        assert p_vm["outbound"]["tls"]["alpn"] == ["h2", "http/1.1"]
        assert p_vm["outbound"]["transport"]["path"] == "/chat?sig=p+q=="
        assert p_vm["outbound"]["transport"]["max_early_data"] == 1024

        # 3) sync_ws_presence: post-release guard & retired boot_id rejection
        boot1 = "boot1_" + secrets.token_hex(4)
        boot2 = "boot2_" + secrets.token_hex(4)
        r_b1 = await env.mgr.sync_ws_presence({"boot_id": boot1, "seq": 5, "connections": {}})
        assert not r_b1.get("ignored_stale")
        assert env.mgr.last_ws_boot_id == boot1
        r_b2 = await env.mgr.sync_ws_presence({"boot_id": boot2, "seq": 1, "connections": {}})
        assert not r_b2.get("ignored_stale")
        assert env.mgr.last_ws_boot_id == boot2
        assert boot1 in env.mgr.retired_ws_boot_ids
        # Delayed packet from retired boot1 with higher seq MUST be ignored!
        r_old_b1 = await env.mgr.sync_ws_presence({"boot_id": boot1, "seq": 99, "connections": {}})
        assert r_old_b1.get("ignored_stale") is True
        assert env.mgr.last_ws_boot_id == boot2

        # Post-release guard: if implicit_ws_slots has no slot for env-01, a late ws-sync cannot resurrect implicit_presence
        async with env.mgr.state_lock:
            env.mgr.implicit_ws_slots.pop("env-01", None)
            env.mgr.implicit_presence.pop("env-01", None)
        r_late_imp = await env.mgr.sync_ws_presence({
            "boot_id": boot2,
            "seq": 2,
            "connections": {
                "env-01": {
                    "active_ws": 1,
                    "readonly_ws": 0,
                    "implicit_ws": 1,
                    "implicit_conn_ids": ["released-old-cid"],
                    "touch_lease_ids": [],
                }
            },
        })
        assert not r_late_imp.get("ignored_stale")
        assert "env-01" not in env.mgr.implicit_presence, (
            f"Stale ws-sync resurrected released implicit_presence: {env.mgr.implicit_presence}"
        )

        # 4) Negative / invalid Content-Length (400), oversized header (431), and ttl_sec: true (400)
        async def _raw_http_status(raw_req: bytes) -> int:
            reader, writer = await asyncio.open_connection("127.0.0.1", env.mgr_port)
            try:
                writer.write(raw_req)
                await writer.drain()
                resp = await asyncio.wait_for(reader.read(4096), timeout=3.0)
                first_line = resp.split(b"\r\n", 1)[0].decode("latin-1")
                return int(first_line.split(" ", 2)[1])
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass

        assert await _raw_http_status(b"POST /api/auth/login HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: -5\r\n\r\n") == 400
        assert await _raw_http_status(b"POST /api/auth/login HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: abc\r\n\r\n") == 400
        big_hdr = b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Pad: " + (b"A" * 70000) + b"\r\n\r\n"
        assert await _raw_http_status(big_hdr) == 431

        async with aiohttp.ClientSession() as client:
            async with client.post(
                f"{env.gw_cdp_base}/profiles/env-01/claim",
                json={"owner": "bool-ttl", "ttl_sec": True},
            ) as r_bt1:
                assert r_bt1.status == 400
            async with client.post(
                f"{env.gw_cdp_base}/profiles/env-01/claim",
                json={"owner": "ok-ttl", "ttl_sec": 60},
            ) as r_ok_c:
                assert r_ok_c.status == 200
                ok_lid = (await r_ok_c.json())["lease_id"]
            async with client.post(
                f"{env.gw_cdp_base}/profiles/env-01/renew",
                json={"lease_id": ok_lid, "ttl_sec": True},
            ) as r_bt2:
                assert r_bt2.status == 400
            async with client.post(
                f"{env.gw_cdp_base}/profiles/env-01/release",
                json={"lease_id": ok_lid},
            ) as r_rel:
                assert r_rel.status == 200

        # 5) _scrubbed_child_env() strips all 9 secret env vars while preserving safe vars & extra
        secret_fixture = {
            "ADMIN_PASSWORD": "sec1",
            "ADMIN_PW": "sec2",
            "MANAGER_INTERNAL_TOKEN": "sec3",
            "CDP_TOKEN": "sec4",
            "VNC_PASSWORD": "sec5",
            "VNC_PW": "sec6",
            "RDP_PASSWORD": "sec7",
            "RDP_PW": "sec8",
            "FP_VNC_SECRET_FILE": "/run/fp-vnc.secret",
            "SAFE_NON_SECRET_VAR": "keep_me",
        }
        with mock.patch.dict(os.environ, secret_fixture, clear=False):
            scrubbed = fm._scrubbed_child_env({"CUSTOM_EXTRA": "yes"})
            for sk in (
                "ADMIN_PASSWORD", "ADMIN_PW", "MANAGER_INTERNAL_TOKEN", "CDP_TOKEN",
                "VNC_PASSWORD", "VNC_PW", "RDP_PASSWORD", "RDP_PW", "FP_VNC_SECRET_FILE",
            ):
                assert sk not in scrubbed, f"_scrubbed_child_env failed to strip {sk}!"
            assert scrubbed.get("SAFE_NON_SECRET_VAR") == "keep_me"
            assert scrubbed.get("CUSTOM_EXTRA") == "yes"

        # 6) macOS Fontconfig: Baskerville -> Nimbus Roman/Liberation Serif, Palatino -> P052/Liberation Serif, zero Caladea/Carlito in <alias>
        mac_xml = fm.build_platform_fontconfig_xml("macos")
        assert '<alias binding="same"><family>Baskerville</family><prefer><family>Nimbus Roman</family><family>Liberation Serif</family></prefer></alias>' in mac_xml
        assert '<alias binding="same"><family>Palatino</family><prefer><family>P052</family><family>Liberation Serif</family></prefer></alias>' in mac_xml
        alias_only = re.sub(r"<selectfont>.*?</selectfont>", "", mac_xml, flags=re.S)
        assert "Caladea" not in alias_only and "Carlito" not in alias_only
        assert "<string>Caladea</string>" in mac_xml and "<string>Carlito</string>" in mac_xml


@_async_test
async def test_v210_container_fp_decor_fp_sso_compose_and_dockerfiles() -> None:
    """Verify fp_decor XDestroyWindow + snapshot grace window, fp-sso.js state machine (Node), compose.yaml, Dockerfiles, entrypoint.sh, and requirements.txt."""
    import importlib.util

    # 1) fp_decor.py: load cross-platform with mocked ctypes.CDLL; test transient snapshot grace window & XDestroyWindow cleanup
    fake_x11 = mock.MagicMock()
    fake_xfixes = mock.MagicMock()

    def _fake_cdll(name: str) -> Any:
        if "X11" in name:
            return fake_x11
        if "Xfixes" in name:
            return fake_xfixes
        return mock.MagicMock()

    with mock.patch("ctypes.CDLL", side_effect=_fake_cdll):
        spec = importlib.util.spec_from_file_location("fp_decor_tested", str(SERVER_DIR / "fp_decor.py"))
        assert spec is not None and spec.loader is not None
        decor_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(decor_mod)

    # 1a) apply_manager_snapshot transient failure grace window (~5s)
    sample_profs = [{"id": "env-01", "running": True, "user_data_dir": "/profile/env-01", "pid": 1234}]
    profs, head_eid, last_ok = decor_mod.apply_manager_snapshot([], None, None, sample_profs, "env-01", True, 100.0)
    assert profs == sample_profs and head_eid == "env-01" and last_ok == 100.0
    # Transient failure 2.0s later (< 5.0s grace) preserves BOTH profiles & api_head_eid!
    profs2, head2, last_ok2 = decor_mod.apply_manager_snapshot(profs, head_eid, last_ok, [], None, False, 102.0)
    assert profs2 == sample_profs and head2 == "env-01" and last_ok2 == 100.0
    # Persistent failure at 5.1s (>= 5.0s grace) clears stale state!
    profs3, head3, _ = decor_mod.apply_manager_snapshot(profs2, head2, last_ok2, [], None, False, 105.1)
    assert profs3 == [] and head3 is None

    # 1b) Execute main() for 2 iterations: window 1001 gets child overlay 9991, then disappears -> XDestroyWindow(dpy, 9991) + XFlush!
    fake_x11.XOpenDisplay.return_value = 0x1234
    fake_x11.XDefaultScreen.return_value = 0
    fake_x11.XDefaultRootWindow.return_value = 0x100
    fake_x11.XDefaultVisual.return_value = 0x200
    fake_x11.XDefaultDepth.return_value = 24
    fake_x11.XConnectionNumber.return_value = 5
    fake_x11.XPending.return_value = 0
    fake_x11.XCreateSimpleWindow.return_value = 9991
    atom_seq = iter(range(10, 30))
    fake_x11.XInternAtom.side_effect = lambda *_a: next(atom_seq)

    def _fake_get_geom(_dpy: Any, _wid: Any, _r: Any, _x: Any, _y: Any, w_ptr: Any, h_ptr: Any, _bw: Any, d_ptr: Any) -> int:
        w_ptr._obj.value = 1280
        h_ptr._obj.value = 800
        d_ptr._obj.value = 24
        return 1

    fake_x11.XGetGeometry.side_effect = _fake_get_geom

    stop_cb: list[Any] = []

    def _capture_signal(sig: Any, handler: Any) -> None:
        if sig == decor_mod.signal.SIGTERM:
            stop_cb.append(handler)

    cycle_idx = [0]
    fake_mono_val = [10.0]

    def _fake_ulongs(_dpy: Any, _wid: int, atom: int, _req_type: int) -> list[int]:
        # First atom (10) is _NET_CLIENT_LIST
        if atom == 10:
            return [1001] if cycle_idx[0] == 0 else []
        return []

    def _fake_bytes(_dpy: Any, wid: int, atom: int, _req_type: int) -> bytes:
        if wid == 1001 and atom == decor_mod.XA_WM_CLASS:
            return b"chromium-browser\x00Chromium-browser (/profile/env-01)\x00"
        return b""

    def _fake_select(*_a: Any) -> tuple[list, list, list]:
        cycle_idx[0] += 1
        fake_mono_val[0] += 1.0
        if cycle_idx[0] >= 2 and stop_cb:
            stop_cb[0](decor_mod.signal.SIGTERM, None)
        return [], [], []

    with mock.patch.object(decor_mod.signal, "signal", side_effect=_capture_signal), mock.patch.object(
        decor_mod, "fetch_manager_snapshot", return_value=(sample_profs, None, True)
    ), mock.patch.object(decor_mod, "get_prop_ulongs", side_effect=_fake_ulongs), mock.patch.object(
        decor_mod, "get_prop_bytes", side_effect=_fake_bytes
    ), mock.patch.object(decor_mod, "render_overlay"), mock.patch.object(
        decor_mod.select, "select", side_effect=_fake_select
    ), mock.patch.object(decor_mod.time, "monotonic", side_effect=lambda: fake_mono_val[0]):
        rc = decor_mod.main()
    assert rc == 0
    destroy_calls = [c.args for c in fake_x11.XDestroyWindow.call_args_list]
    assert (0x1234, 9991) in destroy_calls, f"Expected XDestroyWindow(dpy, 9991), got {destroy_calls}"
    assert fake_x11.XFlush.call_count >= 2

    # 2) fp-sso.js state machine verification (static + live Node.js ESM harness)
    entry_src = (SERVER_DIR / "entrypoint.sh").read_text(encoding="utf-8")
    sso_js_path = SERVER_DIR / "novnc_assets" / "fp-sso.js"
    assert sso_js_path.is_file(), "server/novnc_assets/fp-sso.js missing"
    sso_js = sso_js_path.read_text(encoding="utf-8")
    assert "const abandonedRfbs = new WeakSet();" in sso_js
    assert "watchdogForceTimer" in sso_js
    assert "UI.reconnectCallback" in sso_js
    assert "SSO_FETCH_TIMEOUT_MS" in sso_js
    assert "redirectToPanelLogin" in sso_js

    node_bin = shutil.which("node")
    if node_bin:
        with tempfile.TemporaryDirectory(prefix="fp_sso_node_") as ntd:
            nroot = Path(ntd)
            (nroot / "package.json").write_text('{"type":"module"}\n', encoding="utf-8")
            (nroot / "app").mkdir(parents=True, exist_ok=True)
            (nroot / "fp-sso.js").write_text(sso_js, encoding="utf-8")
            (nroot / "app" / "ui.js").write_text(
                """
let rfbSeq = 0;
const UI = {
    rfb: undefined,
    connected: false,
    reconnectCallback: null,
    reconnectPassword: null,
    inhibitReconnect: false,
    desktopName: "",
    _settings: { resize: "remote", reconnect: true },
    _calls: { connect: 0, origCreds: 0, origConnFin: 0, origSecFail: 0, origDiscFin: 0 },
    getSetting(k, defVal) { return (k in this._settings) ? this._settings[k] : defVal; },
    updateSetting(k, v) { this._settings[k] = v; },
    connect(ev, pw) {
        this._calls.connect += 1;
        rfbSeq += 1;
        this.rfb = {
            id: rfbSeq,
            _sock: { readyState: "connecting" },
            _rfbCredentials: { password: pw || "" },
            disconnected: false,
            sentCreds: [],
            disconnect() { this.disconnected = true; },
            sendCredentials(c) { this.sentCreds.push(c); },
        };
    },
    disconnect() { this.rfb = undefined; this.connected = false; },
    cancelReconnect() {},
    credentials() { this._calls.origCreds += 1; },
    connectFinished() { this._calls.origConnFin += 1; this.connected = true; },
    disconnectFinished() { this._calls.origDiscFin += 1; this.connected = false; this.rfb = undefined; },
    securityFailed() { this._calls.origSecFail += 1; },
    updateDesktopName() {},
    updateVisualState() {},
    showStatus() {},
};
export default UI;
""",
                encoding="utf-8",
            )
            (nroot / "run_test.mjs").write_text(
                """
import assert from "node:assert/strict";

const timers = new Map();
let nextTimerId = 1;
globalThis.setTimeout = (fn, ms) => {
    const id = nextTimerId++;
    timers.set(id, { fn, ms });
    return id;
};
globalThis.clearTimeout = (id) => { timers.delete(id); };

const store = new Map([["resize", "remote"], ["password", "old"], ["noVNC_setting_resize", "remote"]]);
globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
};
const replacedUrls = [];
const historyUrls = [];
globalThis.window = {
    location: {
        pathname: "/vnc.html",
        search: "?autoconnect=true&resize=remote",
        replace: (u) => replacedUrls.push(u),
    },
    history: { replaceState: (_s, _t, u) => historyUrls.push(u) },
};
globalThis.document = {
    readyState: "complete",
    title: "noVNC",
    head: { appendChild() {} },
    getElementById: () => null,
    querySelector: () => null,
    createElement: () => ({ setAttribute() {}, addEventListener() {} }),
};

let fetchMode = "ok";
globalThis.fetch = async (url) => {
    if (fetchMode === "401") return { status: 401, ok: false, json: async () => ({}) };
    if (url.includes("/session")) return { status: 200, ok: true, json: async () => ({ csrf_token: "c1" }) };
    return { status: 200, ok: true, json: async () => ({ ok: true, password: "vncpw" }) };
};

const { default: UI } = await import("./app/ui.js");
await import("./fp-sso.js");

// A) resize=remote migrated to scale in localStorage, UI settings, and URL history on connect
assert.equal(store.get("resize"), "scale");
assert.equal(store.has("password"), false);
assert.equal(store.has("noVNC_setting_resize"), false);
UI.connect(new Event("click"));
assert.equal(UI.getSetting("resize"), "scale");
assert.ok(historyUrls.some((u) => u.includes("resize=scale") && !u.includes("resize=remote")));

// B) 350ms watchdogForceTimer: trigger 12s watchdog -> spawns 350ms timer -> early disconnectFinished MUST cancel 350ms timer!
const rfb1 = UI.rfb;
const w12 = [...timers.entries()].find(([, t]) => t.ms === 12000);
assert.ok(w12, "Expected 12000ms handshake watchdog timer");
timers.delete(w12[0]);
w12[1].fn();
assert.equal(rfb1.disconnected, true);
const force350 = [...timers.entries()].find(([, t]) => t.ms === 350);
assert.ok(force350, "Expected 350ms watchdogForceTimer after abortStalledConnect");
UI.disconnectFinished({ target: rfb1, detail: { clean: false } });
assert.equal(timers.has(force350[0]), false, "disconnectFinished MUST clear 350ms watchdogForceTimer!");

// C) Abandoned RFB events are completely ignored across all 4 handlers
const retryT = [...timers.entries()].find(([, t]) => t.ms === 280);
assert.ok(retryT, "Expected 280ms auto-retry timer");
timers.delete(retryT[0]);
retryT[1].fn();
const rfb2 = UI.rfb;
assert.ok(rfb2 && rfb2 !== rfb1);
const snapCalls = { ...UI._calls };
await UI.credentials({ target: rfb1, detail: { types: ["password"] } });
UI.connectFinished({ target: rfb1 });
UI.securityFailed({ target: rfb1 });
UI.disconnectFinished({ target: rfb1, detail: { clean: false } });
assert.deepEqual(UI._calls, snapCalls, "Abandoned RFB events leaked into active handlers!");

// D) 401 on SSO fetch aborts active RFB and redirects to /panel/?next=... with resize=scale
fetchMode = "401";
UI.disconnect();
UI.connect(new Event("click"));
const rfb3 = UI.rfb;
await UI.credentials({ target: rfb3, detail: { types: ["password"] } });
assert.equal(rfb3.disconnected, true);
assert.equal(UI.rfb, undefined);
assert.equal(replacedUrls.length, 1);
assert.ok(replacedUrls[0].startsWith("/panel/?next="));
assert.ok(decodeURIComponent(replacedUrls[0]).includes("resize=scale"));
assert.ok(!decodeURIComponent(replacedUrls[0]).includes("resize=remote"));
console.log("FP_SSO_NODE_OK");
""",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [node_bin, str(nroot / "run_test.mjs")],
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert proc.returncode == 0, f"fp-sso.js Node test failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
            assert "FP_SSO_NODE_OK" in proc.stdout

    # 3) compose.yaml, gateway/Dockerfile, server/Dockerfile, entrypoint.sh, requirements.txt invariants + live /{token}/health
    compose_txt = (SERVER_DIR / "compose.yaml").read_text(encoding="utf-8")
    assert "init: true" in compose_txt
    assert "stop_grace_period: 25s" in compose_txt
    assert compose_txt.count("core: 0") >= 2
    assert "urllib.request.urlopen('http://127.0.0.1:9224/' + os.environ['CDP_TOKEN'] + '/health'" in compose_txt

    gw_dockerfile = (GATEWAY_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert 'CMD ["python", "-u", "/app/app.py"]' in gw_dockerfile

    srv_dockerfile = (SERVER_DIR / "Dockerfile").read_text(encoding="utf-8")
    copy_pos = srv_dockerfile.index("COPY --from=xrdp-builder /tmp/xrdp-install/ /")
    rm_cert_pos = srv_dockerfile.index("rm -f /etc/xrdp/cert.pem /etc/xrdp/key.pem")
    assert copy_pos < rm_cert_pos, "xrdp cert removal MUST come AFTER COPY --from=xrdp-builder!"

    assert "unset CDP_TOKEN" in entry_src
    assert "unset RDP_PASSWORD RDP_PW" in entry_src
    assert "websockify --file-only" in entry_src
    assert "vncconfig" not in entry_src
    assert "--fingerprint=100000" not in entry_src
    assert "/tmp/fp-panel-profile/Singleton*" in entry_src
    entry_joined = re.sub(r"\\\n[ \t]*", " ", entry_src)
    for daemon_marker in ("dbus-daemon", "dbus-launch", "/usr/lib/xorg/Xorg", "x0tigervncserver", "websockify"):
        assert re.search(rf"env -u ADMIN_PASSWORD[^\n]*{re.escape(daemon_marker)}", entry_joined), (
            f"Secret env scrubbing missing before {daemon_marker}"
        )

    req_txt = (MCP_DIR / "requirements.txt").read_text(encoding="utf-8")
    assert "websockets>=14.0" in req_txt

    # Live gateway /{token}/health endpoint (200 valid token, 403 invalid token)
    async with ClusterTestEnv() as env:
        async with aiohttp.ClientSession() as client:
            async with client.get(f"{env.gw_cdp_base}/health") as r_ok:
                assert r_ok.status == 200 and (await r_ok.json()).get("ok") is True
            async with client.get(f"{env.gw_origin}/wrong-token/health") as r_bad:
                assert r_bad.status == 403


@_async_test
async def test_scheme_a_gateway_readiness_health_vs_liveness_and_zero_leaks() -> None:
    """Scheme A Req 1: /{token}/health probes Manager readiness (200 vs 503 zero-leak) while /healthz stays 200 liveness."""
    async with ClusterTestEnv() as env:
        assert env.gw_app is not None
        orig_mgr_base = env.mgr_base

        async def _assert_unhealthy_503_no_leak(
            client: aiohttp.ClientSession,
            *,
            extra_forbidden: tuple[str, ...] = (),
        ) -> None:
            async with client.get(f"{env.gw_cdp_base}/health") as r_h:
                assert r_h.status == 503, f"Expected 503 when Manager unhealthy, got {r_h.status}"
                raw_body = await r_h.text()
                data = json.loads(raw_body)
                assert data == {"ok": False, "error": "manager_unreachable"}, f"Unexpected 503 payload: {data}"
                hdr_dump = repr(dict(r_h.headers))
                for forbidden in (
                    env.internal_token,
                    env.cdp_token,
                    str(env.mgr_port),
                    "127.0.0.1:",
                    "http://",
                    "Traceback",
                    "ClientConnectorError",
                    "TimeoutError",
                    "JSONDecodeError",
                    "Exception",
                    *extra_forbidden,
                ):
                    assert forbidden not in raw_body, f"Leaked {forbidden!r} in 503 body: {raw_body!r}"
                    assert forbidden not in hdr_dump, f"Leaked {forbidden!r} in 503 headers: {hdr_dump!r}"

            # /healthz MUST stay 200 pure process liveness even when Manager is unreachable
            async with client.get(f"{env.gw_origin}/healthz") as r_live:
                assert r_live.status == 200
                assert await r_live.json() == {"ok": True}

        async with aiohttp.ClientSession() as client:
            # 1) Manager healthy -> /{token}/health returns 200 {"ok": True, "manager": "ok"}, /healthz returns 200 {"ok": True}
            async with client.get(f"{env.gw_cdp_base}/health") as r_ok:
                assert r_ok.status == 200
                assert await r_ok.json() == {"ok": True, "manager": "ok"}
            async with client.get(f"{env.gw_origin}/healthz") as r_live:
                assert r_live.status == 200
                assert await r_live.json() == {"ok": True}

            # Invalid token MUST still return 403 regardless of health check
            async with client.get(f"{env.gw_origin}/invalid-cdp-token/health") as r_403:
                assert r_403.status == 403
                assert (await r_403.json()).get("error_code") == "FORBIDDEN"

            # 2) Dead port / connection refused -> 503 zero-leak, /healthz still 200
            dead_port = _free_tcp_port()
            env.gw_app._state["manager_base"] = f"http://127.0.0.1:{dead_port}"
            await _assert_unhealthy_503_no_leak(client, extra_forbidden=(str(dead_port),))

            # 3) Stub Manager failure modes: HTTP 500, 302 redirect, strict ok-bool checks, bad JSON, and real 2s timeout
            stub_mode = {"kind": "500"}
            hang_release = asyncio.Event()
            redirect_hits = [0]
            stub_port = _free_tcp_port()

            async def _stub_health(req: web.Request) -> web.StreamResponse:
                kind = stub_mode["kind"]
                if kind == "500":
                    return web.Response(
                        status=500,
                        text=f"UPSTREAM_500_SECRET_LEAK tok={env.internal_token}",
                        content_type="text/plain",
                    )
                if kind == "302":
                    return web.Response(
                        status=302,
                        headers={"Location": f"http://127.0.0.1:{stub_port}/redirect-target"},
                        text="REDIRECT_SENTINEL",
                    )
                if kind == "ok_false":
                    return web.json_response({"ok": False, "detail": "DEGRADED_SENTINEL"}, status=200)
                if kind == "empty_dict":
                    return web.json_response({}, status=200)
                if kind == "json_list":
                    return web.json_response(["ok"], status=200)
                if kind == "ok_str_false":
                    return web.json_response({"ok": "false"}, status=200)
                if kind == "ok_int_one":
                    return web.json_response({"ok": 1}, status=200)
                if kind == "bad_json":
                    return web.Response(status=200, text="<html>BAD_HTML_SENTINEL</html>", content_type="text/html")
                if kind == "oversized":
                    pad = "A" * 70000
                    return web.Response(
                        status=200,
                        text=json.dumps({"ok": True, "pad": pad, "secret": "OVERSIZED_BODY_SENTINEL"}),
                        content_type="application/json",
                    )
                if kind == "chunked_ok":
                    sr = web.StreamResponse(status=200, headers={"Content-Type": "application/json"})
                    await sr.prepare(req)
                    await sr.write(b'{"ok": ')
                    await asyncio.sleep(0.01)
                    await sr.write(b'true, "status": "healthy"}')
                    await sr.write_eof()
                    return sr
                if kind in ("chunked_exact_limit", "chunked_over_limit"):
                    prefix = b'{"ok":true,"pad":"'
                    suffix = b'"}' if kind == "chunked_exact_limit" else b'","s":"CHUNKED_OVER_SENTINEL"}'
                    target_len = 65536 if kind == "chunked_exact_limit" else 65537
                    payload = prefix + (b"B" * (target_len - len(prefix) - len(suffix))) + suffix
                    assert len(payload) == target_len
                    sr = web.StreamResponse(status=200, headers={"Content-Type": "application/json"})
                    await sr.prepare(req)
                    step = 16384
                    for off in range(0, len(payload), step):
                        await sr.write(payload[off : off + step])
                        await asyncio.sleep(0)
                    await sr.write_eof()
                    return sr
                if kind == "timeout":
                    await hang_release.wait()
                    return web.json_response({"ok": True}, status=200)
                return web.json_response({"ok": True, "status": "healthy"}, status=200)

            async def _stub_redirect_target(_req: web.Request) -> web.Response:
                redirect_hits[0] += 1
                return web.json_response({"ok": True, "status": "healthy"}, status=200)

            stub_app = web.Application()
            stub_app.router.add_get("/api/health", _stub_health)
            stub_app.router.add_get("/redirect-target", _stub_redirect_target)
            stub_runner = web.AppRunner(stub_app)
            await stub_runner.setup()
            stub_site = web.TCPSite(stub_runner, "127.0.0.1", stub_port)
            await stub_site.start()
            try:
                env.gw_app._state["manager_base"] = f"http://127.0.0.1:{stub_port}"

                stub_mode["kind"] = "500"
                await _assert_unhealthy_503_no_leak(
                    client,
                    extra_forbidden=(str(stub_port), "UPSTREAM_500_SECRET_LEAK"),
                )

                # Non-tautological 302 test: /redirect-target returns 200 {"ok": True}, so allow_redirects=False is required!
                stub_mode["kind"] = "302"
                await _assert_unhealthy_503_no_leak(
                    client,
                    extra_forbidden=(str(stub_port), "REDIRECT_SENTINEL", "redirect-target"),
                )
                assert redirect_hits[0] == 0, f"api_health followed 302 redirect ({redirect_hits[0]} hits)!"

                stub_mode["kind"] = "ok_false"
                await _assert_unhealthy_503_no_leak(
                    client,
                    extra_forbidden=(str(stub_port), "DEGRADED_SENTINEL"),
                )

                for strict_kind in ("empty_dict", "json_list", "ok_str_false", "ok_int_one"):
                    stub_mode["kind"] = strict_kind
                    await _assert_unhealthy_503_no_leak(client, extra_forbidden=(str(stub_port),))

                stub_mode["kind"] = "bad_json"
                await _assert_unhealthy_503_no_leak(
                    client,
                    extra_forbidden=(str(stub_port), "BAD_HTML_SENTINEL"),
                )

                # Oversized (>64 KiB) Manager health response MUST fail closed with 503
                stub_mode["kind"] = "oversized"
                await _assert_unhealthy_503_no_leak(
                    client,
                    extra_forbidden=(str(stub_port), "OVERSIZED_BODY_SENTINEL"),
                )

                # Multi-chunk streaming 200 responses (split JSON + exact 65536-byte limit) MUST succeed,
                # while chunked 65537-byte response MUST fail closed with zero-leak 503!
                for ok_chunked_kind in ("chunked_ok", "chunked_exact_limit"):
                    stub_mode["kind"] = ok_chunked_kind
                    async with client.get(f"{env.gw_cdp_base}/health") as r_ch:
                        assert r_ch.status == 200, f"Expected 200 for {ok_chunked_kind}, got {r_ch.status}: {await r_ch.text()}"
                        assert await r_ch.json() == {"ok": True, "manager": "ok"}

                stub_mode["kind"] = "chunked_over_limit"
                await _assert_unhealthy_503_no_leak(
                    client,
                    extra_forbidden=(str(stub_port), "CHUNKED_OVER_SENTINEL"),
                )

                stub_mode["kind"] = "timeout"
                t0 = time.monotonic()
                await _assert_unhealthy_503_no_leak(client, extra_forbidden=(str(stub_port),))
                elapsed = time.monotonic() - t0
                assert 1.5 <= elapsed <= 8.0, f"Expected ~2.0s readiness timeout, got {elapsed:.2f}s"

                # Recovery 503 -> 200 once stub Manager becomes healthy again
                stub_mode["kind"] = "ok"
                async with client.get(f"{env.gw_cdp_base}/health") as r_rec:
                    assert r_rec.status == 200, await r_rec.text()
                    assert await r_rec.json() == {"ok": True, "manager": "ok"}
            finally:
                hang_release.set()
                await stub_runner.cleanup()

            # 4) Real live Manager TCP listener stopped -> /{token}/health 503 + non-health routes retriable JSON 502,
            #    then restarted -> all routes recover cleanly to 200!
            env.gw_app._state["manager_base"] = orig_mgr_base
            assert env.mgr_tcp_server is not None
            env.mgr_tcp_server.close()
            await env.mgr_tcp_server.wait_closed()
            env.mgr_tcp_server = None
            await _assert_unhealthy_503_no_leak(client)

            for meth, path_tail, payload in (
                ("GET", "/profiles", None),
                ("POST", "/profiles/claim", {"owner": "outage-check", "mode": "exclusive"}),
                ("GET", "/p/env-01/json/version", None),
            ):
                async with client.request(meth, f"{env.gw_cdp_base}{path_tail}", json=payload) as r_up:
                    assert r_up.status == 502, f"Expected 502 for {meth} {path_tail} during Manager outage, got {r_up.status}"
                    raw_502 = await r_up.text()
                    data_502 = json.loads(raw_502)
                    assert data_502 == {
                        "ok": False,
                        "error": "upstream_unreachable",
                        "error_code": "UPSTREAM_UNREACHABLE",
                    }, f"Unexpected 502 body on {meth} {path_tail}: {data_502}"
                    hdr_502 = repr(dict(r_up.headers))
                    for forbidden in (
                        env.internal_token,
                        env.cdp_token,
                        str(env.mgr_port),
                        "http://",
                        "Traceback",
                        "ClientConnectorError",
                    ):
                        assert forbidden not in raw_502, f"Leaked {forbidden!r} in 502 body: {raw_502!r}"
                        assert forbidden not in hdr_502, f"Leaked {forbidden!r} in 502 headers: {hdr_502!r}"

            env.mgr_tcp_server = await asyncio.start_server(
                env.mgr_http_srv.handle, host="127.0.0.1", port=env.mgr_port
            )
            async with client.get(f"{env.gw_cdp_base}/health") as r_mgr_rec:
                assert r_mgr_rec.status == 200, await r_mgr_rec.text()
                assert await r_mgr_rec.json() == {"ok": True, "manager": "ok"}
            async with client.get(f"{env.gw_cdp_base}/profiles") as r_prof_rec:
                assert r_prof_rec.status == 200, await r_prof_rec.text()
                assert (await r_prof_rec.json()).get("ok") is True
            async with client.post(
                f"{env.gw_cdp_base}/profiles/claim",
                json={"owner": "recover-check", "mode": "exclusive"},
            ) as r_cl_rec:
                assert r_cl_rec.status == 200, await r_cl_rec.text()
                cl_data = await r_cl_rec.json()
                rec_lid = cl_data["lease_id"]
                rec_eid = cl_data["env_id"]
            async with client.get(f"{env.gw_cdp_base}/l/{rec_lid}/p/{rec_eid}/json/version") as r_ver_rec:
                assert r_ver_rec.status == 200, await r_ver_rec.text()
            async with client.post(
                f"{env.gw_cdp_base}/profiles/{rec_eid}/release",
                json={"lease_id": rec_lid},
            ) as r_rel_rec:
                assert r_rel_rec.status == 200, await r_rel_rec.text()

            # 5) Closed gateway upstream session -> 503 {"ok": False, "error": "manager_unreachable"}
            await env.gw_app["session"].close()
            await _assert_unhealthy_503_no_leak(client)

            # 6) Immediate startup -> cleanup without yielding closes ClientSession + TCPConnector cleanly (CancelledError-safe)
            ephemeral_app = env.gateway_app_mod.create_app(
                manager_base=orig_mgr_base,
                internal_token=env.internal_token,
                cdp_token=env.cdp_token,
            )
            ephemeral_runner = web.AppRunner(ephemeral_app)
            await ephemeral_runner.setup()
            eph_session = ephemeral_app["session"]
            eph_connector = eph_session.connector
            await ephemeral_runner.cleanup()
            assert eph_session.closed is True
            assert eph_connector is not None and eph_connector.closed is True


@_async_test
async def test_scheme_a_cross_container_cdp_upstream_host_and_dns_cache() -> None:
    """Scheme A Req 2: CDP_UPSTREAM_HOST cross-container HTTP/WS/probe dialing, Host: 127.0.0.1:{port}, and short DNS TTL."""
    import gateway_pkg.config as gw_cfg

    # 1) Unit checks for CDP_UPSTREAM_HOST resolution, IPv6 bracketing, reload_from_env fallback, and WS URL rewriting
    import gateway_pkg.manager_client as gw_mgr_client

    try:
        with mock.patch.dict(os.environ, {"CDP_UPSTREAM_HOST": "", "CDP_UPSTREAM": ""}, clear=False):
            gw_cfg.reload_from_env()
            assert gw_cfg.CDP_UPSTREAM_HOST == "127.0.0.1"
            assert gw_cfg.resolve_cdp_upstream_host(None) == "127.0.0.1"
        with mock.patch.dict(os.environ, {"CDP_UPSTREAM_HOST": "", "CDP_UPSTREAM": "http://fp-browser-fallback:19201"}, clear=False):
            gw_cfg.reload_from_env()
            assert gw_cfg.CDP_UPSTREAM_HOST == "fp-browser-fallback"
            assert gw_cfg.resolve_cdp_upstream_host(None) == "fp-browser-fallback"
        with mock.patch.dict(os.environ, {"CDP_UPSTREAM_HOST": "fp-browser", "CDP_UPSTREAM": "http://ignored:19201"}, clear=False):
            gw_cfg.reload_from_env()
            assert gw_cfg.CDP_UPSTREAM_HOST == "fp-browser"
            assert gw_cfg.resolve_cdp_upstream_host({"cdp_upstream_host": "app-override"}) == "app-override"
            assert gw_cfg.resolve_cdp_upstream_host({}) == "fp-browser"
        assert gw_cfg.format_url_host("fp-browser") == "fp-browser"
        assert gw_cfg.format_url_host("fd00::2") == "[fd00::2]"
        assert gw_cfg.format_url_host("[fd00::2]") == "[fd00::2]"

        assert (
            gw_mgr_client._rewrite_cdp_upstream_ws_url("ws://127.0.0.1:19201/devtools/browser/abc?k=1", "fp-browser")
            == "ws://fp-browser:19201/devtools/browser/abc?k=1"
        )
        assert (
            gw_mgr_client._rewrite_cdp_upstream_ws_url("ws://localhost:19201/devtools/browser/abc", "fd00::2")
            == "ws://[fd00::2]:19201/devtools/browser/abc"
        )
        for expanded_loopback_ws in (
            "ws://[0:0:0:0:0:0:0:0]:19201/devtools/browser/abc",
            "ws://[0:0:0:0:0:0:0:1]:19201/devtools/browser/abc",
            "ws://[::ffff:127.0.0.1]:19201/devtools/browser/abc",
        ):
            assert (
                gw_mgr_client._rewrite_cdp_upstream_ws_url(expanded_loopback_ws, "fp-browser")
                == "ws://fp-browser:19201/devtools/browser/abc"
            )
            assert (
                gw_mgr_client._rewrite_cdp_upstream_ws_url(expanded_loopback_ws, "fd00::2")
                == "ws://[fd00::2]:19201/devtools/browser/abc"
            )
        assert (
            gw_mgr_client._rewrite_cdp_upstream_ws_url("ws://other-host.test:19201/devtools/browser/abc", "fp-browser")
            == "ws://other-host.test:19201/devtools/browser/abc"
        )
    finally:
        gw_cfg.reload_from_env()

    # 2) Live end-to-end gateway + FakeChromeInstance (strict Host header enforcement!)
    async with ClusterTestEnv() as env:
        assert env.gw_app is not None
        # Verify default gateway on_startup connector uses short ttl_dns_cache (<= 5s)
        default_conn = env.gw_app["session"].connector
        assert isinstance(default_conn, aiohttp.TCPConnector)
        assert default_conn.use_dns_cache is True
        default_ttl = getattr(
            getattr(default_conn, "_cached_hosts", None),
            "_ttl",
            getattr(default_conn, "_ttl_dns_cache", None),
        )
        assert isinstance(default_ttl, (int, float)) and 0 < default_ttl <= 5, (
            f"Expected short TCPConnector ttl_dns_cache (<= 5s), got {default_ttl!r}"
        )

        # Start env-01 and enforce strict Chromium-like Host: 127.0.0.1:19201 check on FakeChromeInstance
        await env.mgr.start_profile("env-01", focus_window=False)
        chrome = env.chromes[19201]
        chrome.enforce_host_header = True

        # Spin up a real cross-container gateway configured with cdp_upstream_host="fp-browser"
        # and a custom AbstractResolver mapping "fp-browser" -> 127.0.0.1 while spying on TCPConnector kwargs & dials
        resolved_hosts: list[tuple[str, int]] = []
        captured_connector_kwargs: list[dict[str, Any]] = []
        orig_tcp_connector = aiohttp.TCPConnector

        class _FakeBridgeResolver(aiohttp.abc.AbstractResolver):
            async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[dict[str, Any]]:
                resolved_hosts.append((host, int(port)))
                target_ip = "127.0.0.1" if host in ("fp-browser", "localhost", "127.0.0.1") else host
                return [{
                    "hostname": host,
                    "host": target_ip,
                    "port": int(port),
                    "family": socket.AF_INET,
                    "proto": socket.IPPROTO_TCP,
                    "flags": socket.AI_NUMERICHOST,
                }]

            async def close(self) -> None:
                pass

        def _spy_tcp_connector(*args: Any, **kwargs: Any) -> aiohttp.TCPConnector:
            captured_connector_kwargs.append(dict(kwargs))
            kwargs["resolver"] = _FakeBridgeResolver()
            return orig_tcp_connector(*args, **kwargs)

        gw2_port = _free_tcp_port()
        gw2_origin = f"http://127.0.0.1:{gw2_port}"
        gw2_base = f"{gw2_origin}/{env.cdp_token}"
        gw2_app = env.gateway_app_mod.create_app(
            manager_base=env.mgr_base,
            internal_token=env.internal_token,
            cdp_token=env.cdp_token,
            cdp_upstream_host="fp-browser",
        )
        gw2_runner = web.AppRunner(gw2_app)
        with mock.patch("aiohttp.TCPConnector", side_effect=_spy_tcp_connector):
            await gw2_runner.setup()
        gw2_site = web.TCPSite(gw2_runner, "127.0.0.1", gw2_port)
        await gw2_site.start()

        try:
            assert captured_connector_kwargs, "Expected on_startup to instantiate aiohttp.TCPConnector"
            passed_ttl = captured_connector_kwargs[0].get("ttl_dns_cache")
            assert isinstance(passed_ttl, (int, float)) and 0 < passed_ttl <= 5, (
                f"Expected on_startup TCPConnector(ttl_dns_cache<=5), got {captured_connector_kwargs[0]!r}"
            )

            # Transparently spy on gw2_app["session"] HTTP & WS dials without mocking transport
            dialed_http: list[tuple[str, str, dict[str, str]]] = []
            dialed_ws: list[tuple[str, dict[str, str]]] = []
            gw2_sess = gw2_app["session"]
            orig_req = gw2_sess.request
            orig_get = gw2_sess.get
            orig_ws = gw2_sess.ws_connect

            def _spy_request(method: str, url: str, *args: Any, **kwargs: Any) -> Any:
                dialed_http.append((method, str(url), dict(kwargs.get("headers") or {})))
                return orig_req(method, url, *args, **kwargs)

            def _spy_get(url: str, *args: Any, **kwargs: Any) -> Any:
                dialed_http.append(("GET", str(url), dict(kwargs.get("headers") or {})))
                return orig_get(url, *args, **kwargs)

            def _spy_ws(url: str, *args: Any, **kwargs: Any) -> Any:
                dialed_ws.append((str(url), dict(kwargs.get("headers") or {})))
                return orig_ws(url, *args, **kwargs)

            gw2_sess.request = _spy_request  # type: ignore[method-assign]
            gw2_sess.get = _spy_get  # type: ignore[method-assign]
            gw2_sess.ws_connect = _spy_ws  # type: ignore[method-assign]

            async with aiohttp.ClientSession() as client:
                async with client.post(
                    f"{gw2_base}/profiles/env-01/claim",
                    json={"owner": "bridge-tester", "mode": "exclusive"},
                ) as r_cl:
                    assert r_cl.status == 200, await r_cl.text()
                    lid = (await r_cl.json())["lease_id"]

                # A) HTTP CDP proxy: /json/version and /json/list (evict idle keep-alive sockets & DNS cache so lookup is fresh)
                assert ("fp-browser", 19201) in resolved_hosts, f"Expected fp-browser DNS lookup during claim probe: {resolved_hosts}"
                assert isinstance(gw2_sess.connector, aiohttp.TCPConnector)
                for c_key, c_list in list(gw2_sess.connector._conns.items()):
                    if getattr(c_key, "host", None) == "fp-browser":
                        for proto, _ts in c_list:
                            proto.close()
                        gw2_sess.connector._conns.pop(c_key, None)
                gw2_sess.connector.clear_dns_cache()
                dialed_http.clear()
                dialed_ws.clear()
                resolved_hosts.clear()
                chrome.recorded_http_requests.clear()
                chrome.recorded_ws_requests.clear()

                async with client.get(f"{gw2_base}/l/{lid}/p/env-01/json/version") as r_ver:
                    assert r_ver.status == 200, await r_ver.text()
                    vdata = await r_ver.json()
                    assert "/devtools/browser/fake-19201" in vdata["webSocketDebuggerUrl"]
                async with client.get(f"{gw2_base}/l/{lid}/p/env-01/json/list") as r_lst:
                    assert r_lst.status == 200, await r_lst.text()
                    ldata = await r_lst.json()
                    assert isinstance(ldata, list) and ldata[0]["id"] == "page-1"

                cdp_http_dials = [(u, h) for (_m, u, h) in dialed_http if ":19201/" in u]
                assert ("http://fp-browser:19201/json/version", "127.0.0.1:19201") in [
                    (u, h.get("Host")) for u, h in cdp_http_dials
                ], f"Missing fp-browser /json/version dial: {cdp_http_dials}"
                assert ("http://fp-browser:19201/json/list", "127.0.0.1:19201") in [
                    (u, h.get("Host")) for u, h in cdp_http_dials
                ], f"Missing fp-browser /json/list dial: {cdp_http_dials}"
                assert ("fp-browser", 19201) in resolved_hosts
                assert ("/json/version", "127.0.0.1:19201") in chrome.recorded_http_requests
                assert ("/json/list", "127.0.0.1:19201") in chrome.recorded_http_requests

                # B) WebSocket CDP proxy
                dialed_ws.clear()
                chrome.recorded_ws_requests.clear()
                ws = await client.ws_connect(
                    f"ws://127.0.0.1:{gw2_port}/{env.cdp_token}/l/{lid}/p/env-01/devtools/browser/fake-19201"
                )
                try:
                    await ws.send_json({"id": 77, "method": "Browser.getVersion"})
                    rep = await asyncio.wait_for(ws.receive_json(), timeout=3.0)
                    assert rep["id"] == 77 and rep["result"]["product"] == "Chrome/134.0.0.0"
                finally:
                    await ws.close()

                assert dialed_ws, "Expected WS upstream dial"
                ws_url_dialed, ws_hdrs = dialed_ws[-1]
                assert ws_url_dialed == "ws://fp-browser:19201/devtools/browser/fake-19201"
                assert ws_hdrs.get("Host") == "127.0.0.1:19201"
                assert ("/devtools/browser/fake-19201", "127.0.0.1:19201") in chrome.recorded_ws_requests

                # C) probe_viewport_for_profile: dials fp-browser /json/version, /json/list, AND rewritten browser_ws!
                dialed_http.clear()
                dialed_ws.clear()
                chrome.recorded_http_requests.clear()
                chrome.recorded_ws_requests.clear()
                gw2_app["viewport_cache"].clear()

                vp, wb = await env.gateway_app_mod.probe_viewport_for_profile(
                    gw2_app,
                    {
                        "id": "env-01",
                        "pid": 4242,
                        "cdp_port": 19201,
                        "running": True,
                        "cdp_ready": True,
                    },
                )
                assert vp == {"width": 1280, "height": 860, "dpr": 1.0, "source": "cdp_layout_metrics"}
                assert wb is not None and wb["width"] == 1280 and wb["height"] == 860

                probe_http = [(u, h.get("Host")) for (_m, u, h) in dialed_http]
                assert ("http://fp-browser:19201/json/version", "127.0.0.1:19201") in probe_http, probe_http
                assert ("http://fp-browser:19201/json/list", "127.0.0.1:19201") in probe_http, probe_http
                assert dialed_ws == [
                    ("ws://fp-browser:19201/devtools/browser/fake-19201", {"Host": "127.0.0.1:19201"})
                ], f"Expected rewritten browser_ws dial to fp-browser with Host 127.0.0.1:19201, got {dialed_ws}"
                assert ("/json/version", "127.0.0.1:19201") in chrome.recorded_http_requests
                assert ("/json/list", "127.0.0.1:19201") in chrome.recorded_http_requests
                assert ("/devtools/browser/fake-19201", "127.0.0.1:19201") in chrome.recorded_ws_requests

                # D) Real OS-resolved non-127.0.0.1 host ("localhost") via CDP_UPSTREAM_HOST env var on default gateway
                with mock.patch.dict(os.environ, {"CDP_UPSTREAM_HOST": "localhost"}, clear=False):
                    chrome.recorded_http_requests.clear()
                    chrome.recorded_ws_requests.clear()
                    env.gw_app["viewport_cache"].clear()
                    async with client.get(f"{env.gw_cdp_base}/l/{lid}/p/env-01/json/version") as r_loc:
                        assert r_loc.status == 200, await r_loc.text()
                    vp_loc, wb_loc = await env.gateway_app_mod.probe_viewport_for_profile(
                        env.gw_app,
                        {
                            "id": "env-01",
                            "pid": 4243,
                            "cdp_port": 19201,
                            "running": True,
                            "cdp_ready": True,
                        },
                    )
                    assert vp_loc is not None and vp_loc["width"] == 1280
                    assert wb_loc is not None and wb_loc["height"] == 860
                    assert chrome.recorded_http_requests and all(h == "127.0.0.1:19201" for _, h in chrome.recorded_http_requests)
                    assert chrome.recorded_ws_requests and all(h == "127.0.0.1:19201" for _, h in chrome.recorded_ws_requests)

                # E) Live DNS IP rotation recovery (dead endpoint -> natural 3s TTL expiry -> live endpoint)
                #    + ws_sync_loop survival & periodic internal IP refresh across simulated fp-browser recreate
                dead_rot_port = _free_tcp_port()
                rot_state: dict[str, Any] = {
                    "mgr_target_port": dead_rot_port,
                    "fp_browser_ip": "172.20.0.10",
                }
                rot_resolve_calls: list[tuple[str, int]] = []

                class _RotatableBridgeResolver(aiohttp.abc.AbstractResolver):
                    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[dict[str, Any]]:
                        rot_resolve_calls.append((host, int(port)))
                        if host == "fp-browser":
                            if int(port) == 0:
                                return [{
                                    "hostname": host,
                                    "host": str(rot_state["fp_browser_ip"]),
                                    "port": 0,
                                    "family": socket.AF_INET,
                                    "proto": socket.IPPROTO_TCP,
                                    "flags": socket.AI_NUMERICHOST,
                                }]
                            return [{
                                "hostname": host,
                                "host": "127.0.0.1",
                                "port": int(rot_state["mgr_target_port"]),
                                "family": socket.AF_INET,
                                "proto": socket.IPPROTO_TCP,
                                "flags": socket.AI_NUMERICHOST,
                            }]
                        return [{
                            "hostname": host,
                            "host": "127.0.0.1",
                            "port": int(port),
                            "family": socket.AF_INET,
                            "proto": socket.IPPROTO_TCP,
                            "flags": socket.AI_NUMERICHOST,
                        }]

                    async def close(self) -> None:
                        pass

                def _rot_tcp_connector(*args: Any, **kwargs: Any) -> aiohttp.TCPConnector:
                    kwargs["resolver"] = _RotatableBridgeResolver()
                    return orig_tcp_connector(*args, **kwargs)

                gw_rot_port = _free_tcp_port()
                gw_rot_base = f"http://127.0.0.1:{gw_rot_port}/{env.cdp_token}"
                gw_rot_app = env.gateway_app_mod.create_app(
                    manager_base=f"http://fp-browser:{env.mgr_port}",
                    internal_token=env.internal_token,
                    cdp_token=env.cdp_token,
                    cdp_upstream_host="fp-browser",
                )
                gw_rot_runner = web.AppRunner(gw_rot_app)
                with mock.patch.object(gw_mgr_client, "_INTERNAL_IP_REFRESH_INTERVAL_SEC", 0.2):
                    with mock.patch("aiohttp.TCPConnector", side_effect=_rot_tcp_connector):
                        await gw_rot_runner.setup()
                    gw_rot_site = web.TCPSite(gw_rot_runner, "127.0.0.1", gw_rot_port)
                    await gw_rot_site.start()
                    try:
                        assert "172.20.0.10" in gw_rot_app["resolved_internal_ips"]

                        # 1) Initial probe hits dead endpoint -> 503 AND populates 3s DNS cache
                        async with client.get(f"{gw_rot_base}/health") as r_dead:
                            assert r_dead.status == 503
                            assert await r_dead.json() == {"ok": False, "error": "manager_unreachable"}

                        # 2) Exercise ws_sync_loop against unreachable Manager: must NOT crash or exit
                        class _DummyLiveWS:
                            closed = False

                            async def close(self, **_kw: Any) -> None:
                                self.closed = True

                        dummy_conn = env.gateway_app_mod.ActiveWSConn(
                            "env-01",
                            _DummyLiveWS(),  # type: ignore[arg-type]
                            "exclusive",
                            lid,
                            conn_id="wsc_rot_dummy",
                        )
                        gw_rot_app["active_ws"]["env-01"] = {dummy_conn}
                        try:
                            seq_before = int(gw_rot_app.get("ws_sync_seq") or 0)
                            deadline_sync = time.monotonic() + 2.5
                            while int(gw_rot_app.get("ws_sync_seq") or 0) <= seq_before and time.monotonic() < deadline_sync:
                                await asyncio.sleep(0.1)
                            assert int(gw_rot_app.get("ws_sync_seq") or 0) > seq_before, (
                                "ws_sync_loop did not tick during Manager outage"
                            )
                            assert not gw_rot_app["ws_sync_task"].done(), "ws_sync_loop crashed during Manager outage!"
                        finally:
                            gw_rot_app["active_ws"].pop("env-01", None)

                        # 3) Rotate fp-browser to live endpoint + new bridge IP WITHOUT calling clear_dns_cache()
                        mgr_lookups_before = sum(1 for h, p in rot_resolve_calls if h == "fp-browser" and p == env.mgr_port)
                        rot_state["mgr_target_port"] = env.mgr_port
                        rot_state["fp_browser_ip"] = "172.20.0.42"

                        # Wait for natural TTL expiry (ttl_dns_cache=3) -> health MUST recover 503 -> 200
                        recovered = False
                        deadline_rot = time.monotonic() + 8.0
                        while time.monotonic() < deadline_rot:
                            async with client.get(f"{gw_rot_base}/health") as r_try:
                                if r_try.status == 200 and await r_try.json() == {"ok": True, "manager": "ok"}:
                                    recovered = True
                                    break
                            await asyncio.sleep(0.25)
                        assert recovered, "Gateway failed to recover after natural DNS TTL expiry (ttl_dns_cache=3)!"
                        mgr_lookups_after = sum(1 for h, p in rot_resolve_calls if h == "fp-browser" and p == env.mgr_port)
                        assert mgr_lookups_after > mgr_lookups_before, (
                            f"Expected fresh DNS resolution after TTL expiry: {rot_resolve_calls}"
                        )

                        # 4) Verify ws_sync_loop survived recreate, refreshed new bridge IP on empty active_ws, & syncs Manager
                        assert not gw_rot_app["ws_sync_task"].done()
                        deadline_ip = time.monotonic() + 3.0
                        while "172.20.0.42" not in gw_rot_app["resolved_internal_ips"] and time.monotonic() < deadline_ip:
                            await asyncio.sleep(0.1)
                        assert "172.20.0.42" in gw_rot_app["resolved_internal_ips"], (
                            f"ws_sync_loop did not refresh rotated internal IP: {gw_rot_app['resolved_internal_ips']}"
                        )

                        gw_rot_app["active_ws"]["env-01"] = {dummy_conn}
                        try:
                            deadline_boot = time.monotonic() + 3.0
                            while env.mgr.last_ws_boot_id != gw_rot_app["gateway_boot_id"] and time.monotonic() < deadline_boot:
                                await asyncio.sleep(0.1)
                            assert env.mgr.last_ws_boot_id == gw_rot_app["gateway_boot_id"], (
                                "ws_sync_loop failed to resume syncing with recreated Manager!"
                            )
                        finally:
                            gw_rot_app["active_ws"].pop("env-01", None)
                    finally:
                        await gw_rot_runner.cleanup()
        finally:
            await gw2_runner.cleanup()


@_async_test
async def test_scheme_a_bridge_ssrf_defense_and_entrypoint_policy() -> None:
    """Scheme A Req 3: Bridge-network SSRF defense (security.py + live /json/new & WS) and entrypoint.sh policy invariants."""
    import struct as _struct

    # 1) Verify entrypoint.sh static POLICYEOF + dynamic container/gateway IP appending snippet
    entry_src = (SERVER_DIR / "entrypoint.sh").read_text(encoding="utf-8")
    assert "\r" not in entry_src, "server/entrypoint.sh must have pure LF line endings"
    pol_m = re.search(
        r"cat << 'POLICYEOF' > /etc/chromium/policies/managed/fp-isolation\.json\n(.*?)\nPOLICYEOF",
        entry_src,
        flags=re.S,
    )
    assert pol_m is not None, "Static POLICYEOF missing from entrypoint.sh"
    pol_obj = json.loads(pol_m.group(1))
    static_bl = set(pol_obj.get("URLBlocklist") or [])
    static_al = set(pol_obj.get("URLAllowlist") or [])
    for required_entry in (
        "file://*",
        "filesystem://*",
        "127.0.0.1",
        "localhost",
        "[::1]",
        "0.0.0.0",
        "[::]",
        "[::ffff:0:0]",
        "[::ffff:0.0.0.0]",
        "[::ffff:7f00:1]",
        "[::ffff:127.0.0.1]",
        "fp-browser",
        "fp-gateway",
        "fp-net",
        "*:9224",
        "*:9300",
    ):
        assert required_entry in static_bl, f"Missing {required_entry!r} in static URLBlocklist: {static_bl}"
    assert static_al == {"http://127.0.0.1:9300"}, f"URLAllowlist must stay strictly 127.0.0.1:9300, got {static_al}"

    # Verify dynamic IP snippet sits between POLICYEOF and chmod 644 and executes cleanly on edge cases
    py_m = re.search(
        r"POLICYEOF\n(.*?python3 - << 'PYEOF'.*?\n(.*?)\nPYEOF\n)chmod 644 /etc/chromium/policies/managed/fp-isolation\.json",
        entry_src,
        flags=re.S,
    )
    assert py_m is not None, "Dynamic container IP append PYEOF snippet missing between POLICYEOF and chmod 644"
    py_snippet = py_m.group(2)

    with tempfile.TemporaryDirectory(prefix="fp_policy_dyn_") as td:
        tmp_root = Path(td)
        pol_file = tmp_root / "fp-isolation.json"
        route_file = tmp_root / "route"
        resolv_file = tmp_root / "resolv.conf"
        hosts_file = tmp_root / "hosts"
        gw_hex = f"{_struct.unpack('=I', socket.inet_aton('172.20.0.1'))[0]:08X}"
        route_file.write_text(
            "Iface\tDestination\tGateway\tFlags\n"
            f"eth0\t00000000\t{gw_hex}\t0003\n"
            "eth0\t000014AC\t00000000\t0001\n",
            encoding="utf-8",
        )
        resolv_file.write_text(
            "# Docker embedded DNS\n"
            "; semicolon comment ignored.example\n"
            "nameserver 127.0.0.11\n"
            "search server_fp-net corp.local ; inline-semi-comment.test\n"
            "domain alt.internal ; domain-semi-comment.test\n",
            encoding="utf-8",
        )
        hosts_file.write_text(
            "127.0.0.1 localhost\n"
            "172.20.0.3 fp-gateway gw-alias\n",
            encoding="utf-8",
        )
        pol_file.write_text(pol_m.group(1) + "\n", encoding="utf-8")

        real_path_cls = Path

        def _redirect_path(*args: Any) -> Path:
            if len(args) == 1:
                arg = str(args[0])
                if arg == "/etc/chromium/policies/managed/fp-isolation.json":
                    return pol_file
                if arg == "/proc/net/route":
                    return route_file
                if arg == "/etc/resolv.conf":
                    return resolv_file
                if arg == "/etc/hosts":
                    return hosts_file
            return real_path_cls(*args)

        fake_gai = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("172.20.0.9", 0))]
        with mock.patch.dict(
            os.environ,
            {"RUNTIME_IPS": "172.20.0.2 127.0.0.1 0.0.0.0 fe80::1%eth0 fd00::2 172.20.0.2"},
            clear=False,
        ), mock.patch("pathlib.Path", side_effect=_redirect_path), mock.patch(
            "socket.getaddrinfo", return_value=fake_gai
        ):
            exec(compile(py_snippet, "<entrypoint_pyeof>", "exec"), {})

        dyn_pol = json.loads(pol_file.read_text(encoding="utf-8"))
        dyn_bl = dyn_pol["URLBlocklist"]
        assert dyn_pol["URLAllowlist"] == ["http://127.0.0.1:9300"]
        assert len(dyn_bl) < 1000, f"URLBlocklist exceeds Chromium 1000-entry policy cap: {len(dyn_bl)}"
        cdp_port_rules = [f"*:{p}" for p in range(19201, 19300)]
        assert len(cdp_port_rules) == 99
        for port_rule in cdp_port_rules:
            assert port_rule in dyn_bl, f"Dynamic policy missing CDP port wildcard {port_rule!r}"
        for expected_entry in (
            "172.20.0.2",
            "[::ffff:ac14:2]",
            "[::ffff:172.20.0.2]",
            "172.20.0.9",
            "[::ffff:ac14:9]",
            "[::ffff:172.20.0.9]",
            "172.20.0.1",
            "[::ffff:ac14:1]",
            "[::ffff:172.20.0.1]",
            "172.20.0.3",
            "[::ffff:ac14:3]",
            "[::ffff:172.20.0.3]",
            "[fe80::1]",
            "[fd00::2]",
            "fp-browser.server_fp-net",
            "fp-gateway.server_fp-net",
            "fp-browser.corp.local",
            "fp-gateway.corp.local",
            "fp-browser.alt.internal",
            "fp-gateway.alt.internal",
            "gw-alias",
        ):
            assert expected_entry in dyn_bl, f"Dynamic policy missing {expected_entry!r}: {dyn_bl}"
        for semi_junk in (
            "fp-browser.inline-semi-comment.test",
            "fp-gateway.inline-semi-comment.test",
            "fp-browser.domain-semi-comment.test",
            "fp-browser.ignored.example",
        ):
            assert semi_junk not in dyn_bl, f"Semicolon comment leaked into URLBlocklist: {semi_junk!r}"
        assert len(dyn_bl) == len(set(dyn_bl)), f"Duplicate entries in dynamic URLBlocklist: {dyn_bl}"

        # Offline / unavailable runtime IP, route, resolv.conf & hosts inputs: still appends *:19201..*:19299 cleanly
        pol_file.write_text(pol_m.group(1) + "\n", encoding="utf-8")
        route_file.unlink()
        resolv_file.unlink()
        hosts_file.unlink()
        with mock.patch.dict(os.environ, {"RUNTIME_IPS": ""}, clear=False), mock.patch(
            "pathlib.Path", side_effect=_redirect_path
        ), mock.patch("socket.getaddrinfo", side_effect=OSError("no dns")):
            exec(compile(py_snippet, "<entrypoint_pyeof_noop>", "exec"), {})
        noop_pol = json.loads(pol_file.read_text(encoding="utf-8"))
        assert noop_pol["URLAllowlist"] == ["http://127.0.0.1:9300"]
        assert noop_pol["URLBlocklist"] == pol_obj["URLBlocklist"] + cdp_port_rules

    # 2) Unit + live gateway bridge-network SSRF defense checks (WITHOUT setting FP_INTERNAL_BLOCKED_HOSTS!)
    async with ClusterTestEnv() as env:
        gw = env.gateway_app_mod
        saved_blocked_env = os.environ.pop("FP_INTERNAL_BLOCKED_HOSTS", None)
        try:
            bridge_blocked_urls = [
                "http://fp-browser:19201/json/list",
                "http://fp-browser:9300/api/profiles",
                "http://fp-browser:9300/fp-check",
                "http://fp-gateway:9224/tok/health",
                "fp-browser:19201/json/list",
                "fp-browser:9300/api/profiles",
                "fp-gateway:9224/tok/health",
                "view-source:http://fp-browser:9300/api/health",
                "blob:http://fp-browser:19201/uuid",
                "HTTP://FP-BROWSER:19201/json/list",
                "http://fp-browser.:19201/json/list",
                "http://user:pass@fp-browser:19201/json/list",
                "http://user@fp-gateway:9224/healthz",
                "http:\\\\fp-browser:19201/json/list",
                "\\\\fp-browser:19201/json/list",
                "//fp-browser:19201/json/list",
                "/\\fp-browser:19201/json/list",
                "\\/fp-browser:19201/json/list",
                "/\\127.0.0.1:19201/json/list",
                "\\/127.0.0.1:19201/json/list",
                "view-source:/\\fp-browser:9300/api/profiles",
                "http:///fp-browser:19201/json/list",
                "http://fp-browser.fp-net:19201/json/list",
                "http://fp-browser.server_fp-net:9300/api/profiles",
                "http://fp-gateway.server_fp-net:9224/healthz",
                "http://fp-browser.custom.local:19201/json/list",
                "http://anything.myproj_fp-net:9300/api/health",
                "http://sub.fp-gateway:9224/healthz",
                # WHATWG/Chromium empty-hex IPv4 components (0x / 0X -> 0)
                "http://127.0x.0x.1:9300/api/profiles",
                "http://127.0x.2:19202/json/list",
                "http://127.0X.0X.2:19202/json/list",
                "http://0x:19201/json/list",
                # Unicode UTS #46 ignored code points (raw & percent-encoded)
                "http://fp-\u2061browser:19201/json/list",
                "http://fp-%e2%81%a1browser:19201/json/list",
                "http://127\u2061.0.0.1:9300/api/profiles",
                "http://local\u2061host:19201/json/list",
                "http://fp-gateway\u2061:9224/healthz",
            ]
            for bad_u in bridge_blocked_urls:
                ok, _reason = gw._check_navigation_url(bad_u)
                assert ok is False, f"_check_navigation_url MUST block bridge target {bad_u!r}"

            # Non-loopback app["manager_base"] and app["cdp_upstream_host"] in _collect_internal_targets(app)
            app_scoped = {
                "manager_base": "http://app-only-mgr:9300",
                "cdp_upstream_host": "app-only-cdp",
            }
            for app_bad in (
                "http://app-only-mgr:9300/api/profiles",
                "http://app-only-cdp:19201/json/list",
                "http://app-only-cdp.proj_net:19201/json/list",
                "app-only-mgr:9300/api/health",
            ):
                assert gw._check_navigation_url(app_bad, app=app_scoped)[0] is False, (
                    f"Expected app-scoped target {app_bad!r} blocked"
                )
            assert gw._check_navigation_url("http://app-only-mgr:9300/api/profiles")[0] is True

            # Non-internal lookalikes, public URLs, and digit-leading percent-encoded IDNs must stay allowed (zero false positives)
            for ok_u in (
                "http://127.0.0.1:9300/fp-check",
                "http://127.0.0.1:9300/fp-check?env=env-01",
                "https://example.com",
                "https://example.com/path?q=fp-browser",
                "https://my-fp-browser.example.com/dashboard",
                "https://2025%e5%b9%b4.example.com/",
                "https://360%e5%ae%89%e5%85%a8.com/",
                "https://163%e9%82%ae%e7%ae%b1.cn/",
                "about:blank",
            ):
                ok, reason = gw._check_navigation_url(ok_u)
                assert ok is True, f"_check_navigation_url wrongly blocked {ok_u!r}: {reason}"

            # 2b) Automatic runtime IP discovery via refresh_internal_host_ips (NO FP_INTERNAL_BLOCKED_HOSTS!)
            orig_tcp_connector = aiohttp.TCPConnector

            class _SSRFBridgeResolver(aiohttp.abc.AbstractResolver):
                async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[dict[str, Any]]:
                    if host == "fp-browser" and int(port) == 0:
                        ip_val = "172.20.0.2"
                    elif host == "fp-gateway" and int(port) == 0:
                        ip_val = "172.20.0.3"
                    else:
                        ip_val = "127.0.0.1"
                    return [{
                        "hostname": host,
                        "host": ip_val,
                        "port": int(port),
                        "family": socket.AF_INET,
                        "proto": socket.IPPROTO_TCP,
                        "flags": socket.AI_NUMERICHOST,
                    }]

                async def close(self) -> None:
                    pass

            def _ssrf_connector(*args: Any, **kwargs: Any) -> aiohttp.TCPConnector:
                kwargs["resolver"] = _SSRFBridgeResolver()
                return orig_tcp_connector(*args, **kwargs)

            ssrf_gw_port = _free_tcp_port()
            ssrf_gw_base = f"http://127.0.0.1:{ssrf_gw_port}/{env.cdp_token}"
            ssrf_gw_app = gw.create_app(
                manager_base=env.mgr_base,
                internal_token=env.internal_token,
                cdp_token=env.cdp_token,
                cdp_upstream_host="127.0.0.1",
            )
            ssrf_runner = web.AppRunner(ssrf_gw_app)
            with mock.patch("aiohttp.TCPConnector", side_effect=_ssrf_connector):
                await ssrf_runner.setup()
            ssrf_site = web.TCPSite(ssrf_runner, "127.0.0.1", ssrf_gw_port)
            await ssrf_site.start()
            try:
                # on_startup automatically populated resolved_internal_ips from DNS WITHOUT FP_INTERNAL_BLOCKED_HOSTS
                assert "172.20.0.2" in ssrf_gw_app["resolved_internal_ips"]
                assert "172.20.0.3" in ssrf_gw_app["resolved_internal_ips"]
                assert "127.0.0.1" not in ssrf_gw_app["resolved_internal_ips"]

                # Also verify /proc/net/route default gateway ingestion via refresh_internal_host_ips
                with tempfile.TemporaryDirectory(prefix="fp_gw_route_") as rtd:
                    gw_route = Path(rtd) / "route"
                    gw_hex_2 = f"{_struct.unpack('=I', socket.inet_aton('172.20.0.1'))[0]:08X}"
                    gw_route.write_text(
                        "Iface\tDestination\tGateway\tFlags\n"
                        f"eth0\t00000000\t{gw_hex_2}\t0003\n",
                        encoding="utf-8",
                    )
                    await gw.refresh_internal_host_ips(ssrf_gw_app, route_path=str(gw_route))
                assert {"172.20.0.1", "172.20.0.2", "172.20.0.3"}.issubset(ssrf_gw_app["resolved_internal_ips"])

                resolved_ip_blocked = [
                    "http://172.20.0.2:19201/json/list",
                    "http://172.20.0.2:9300/api/profiles",
                    "http://172.20.0.3:9224/healthz",
                    "http://172.20.0.1:9224/healthz",
                    "http://[::ffff:172.20.0.2]:19201/json/list",
                    "http://[::ffff:ac14:2]:19201/json/list",
                    "http://2886991874:19201/json/list",   # decimal 172.20.0.2
                    "http://0xac140002:19201/json/list",   # hex 172.20.0.2
                    "http://0254.024.0.2:19201/json/list", # octal 172.20.0.2
                    "http://172.20.0x.2:19201/json/list",  # empty-hex 172.20.0.2
                    "http://172.20%e2%81%a1.0.2:19201/json/list",  # UTS #46 ignored code point on resolved IP
                    "http://172.20\u2061.0.2:19201/json/list",
                    "172.20.0.2:19201/json/list",
                ]
                for bad_ip_u in resolved_ip_blocked:
                    ok, _r = gw._check_navigation_url(bad_ip_u, app=ssrf_gw_app)
                    assert ok is False, f"Expected resolved bridge IP URL {bad_ip_u!r} blocked without FP_INTERNAL_BLOCKED_HOSTS"
                assert gw._check_navigation_url("http://127.0.0.1:9300/fp-check", app=ssrf_gw_app)[0] is True
                assert gw._check_navigation_url("https://example.com", app=ssrf_gw_app)[0] is True
                assert gw._check_navigation_url("https://2025%e5%b9%b4.example.com/", app=ssrf_gw_app)[0] is True

                # 3) Live gateway /json/new + CDP WS Page.navigate / Target.createTarget / Target.sendMessageToTarget
                #    running WITHOUT FP_INTERNAL_BLOCKED_HOSTS against ssrf_gw_app (real resolved_internal_ips)!
                async with aiohttp.ClientSession() as client:
                    async with client.post(
                        f"{ssrf_gw_base}/profiles/env-01/claim",
                        json={"owner": "bridge-ssrf-tester", "mode": "exclusive"},
                    ) as r_cl:
                        assert r_cl.status == 200, await r_cl.text()
                        lid = (await r_cl.json())["lease_id"]

                    chrome = env.chromes[19201]
                    tabs_before = chrome.new_tab_count
                    live_blocked = [
                        "http://fp-browser:19201/json/list",
                        "http://fp-browser:9300/api/profiles",
                        "http://fp-browser:9300/fp-check",
                        "http://fp-gateway:9224/tok/health",
                        "http://fp-browser.server_fp-net:9300/api/profiles",
                        "http://fp-gateway.server_fp-net:9224/healthz",
                        "fp-browser:19201/json/list",
                        "view-source:http://fp-browser:9300/api/health",
                        "HTTP://FP-BROWSER:19201/json/list",
                        "http://fp-browser.:19201/json/list",
                        "http://user@fp-browser:19201/json/list",
                        "/\\fp-browser:19201/json/list",
                        "\\/127.0.0.1:19201/json/list",
                        "http://172.20.0.2:19201/json/list",
                        "http://172.20.0.3:9224/healthz",
                        "http://[::ffff:172.20.0.2]:19201/json/list",
                        "http://[::ffff:ac14:2]:19201/json/list",
                        "http://2886991874:19201/json/list",
                        "http://0xac140002:19201/json/list",
                        "http://172.20.0x.2:19201/json/list",
                        "http://127.0x.0x.1:9300/api/profiles",
                        "http://127.0x.2:19202/json/list",
                        "http://0x:19201/json/list",
                        "http://fp-%e2%81%a1browser:19201/json/list",
                        "http://172.20%e2%81%a1.0.2:19201/json/list",
                    ]
                    for bad_u in live_blocked:
                        for qs_val in (bad_u, urllib.parse.quote(bad_u, safe="")):
                            async with client.put(f"{ssrf_gw_base}/l/{lid}/p/env-01/json/new?{qs_val}") as r_bad:
                                assert r_bad.status == 403, f"Expected 403 for /json/new?{qs_val}, got {r_bad.status}"
                                assert (await r_bad.json()).get("error_code") == "FORBIDDEN_URL"
                    assert chrome.new_tab_count == tabs_before

                    # Allowed URLs (including digit-leading percent-encoded IDN) succeed on live /json/new
                    for good_u in (
                        "http://127.0.0.1:9300/fp-check",
                        "https://example.com",
                        "https://2025%e5%b9%b4.example.com/",
                    ):
                        async with client.put(f"{ssrf_gw_base}/l/{lid}/p/env-01/json/new?{good_u}") as r_ok:
                            assert r_ok.status == 200, f"Expected 200 for /json/new?{good_u}, got {r_ok.status}"
                    assert chrome.new_tab_count == tabs_before + 3

                    # Live CDP WS Page.navigate, Target.createTarget, Target.sendMessageToTarget (NO FP_INTERNAL_BLOCKED_HOSTS)
                    orig_url = chrome.url
                    ws = await client.ws_connect(
                        f"ws://127.0.0.1:{ssrf_gw_port}/{env.cdp_token}/l/{lid}/p/env-01/devtools/browser/fake"
                    )
                    try:
                        ws_frames = [
                            json.dumps({"id": 101, "method": "Page.navigate", "params": {"url": "http://fp-browser:19201/json/list"}}),
                            json.dumps({"id": 102, "method": "Page.navigate", "params": {"url": "http://fp-browser:9300/api/profiles"}}),
                            json.dumps({"id": 103, "method": "Page.navigate", "params": {"url": "http://fp-browser:9300/fp-check"}}),
                            json.dumps({"id": 104, "method": "Page.navigate", "params": {"url": "http://fp-gateway:9224/tok/health"}}),
                            json.dumps({"id": 105, "method": "Page.navigate", "params": {"url": "fp-browser:19201/json/list"}}),
                            json.dumps({"id": 106, "method": "Page.navigate", "params": {"url": "view-source:http://fp-browser:9300/api/health"}}),
                            json.dumps({"id": 107, "method": "Target.createTarget", "params": {"url": "http://fp-browser.server_fp-net:9300/api/profiles"}}),
                            json.dumps({"id": 108, "method": "Page.navigate", "params": {"url": "http://172.20.0.2:19201/json/list"}}),
                            json.dumps({"id": 109, "method": "Page.navigate", "params": {"url": "http://[::ffff:ac14:2]:19201/json/list"}}),
                            json.dumps({"id": 110, "method": "Page.navigate", "params": {"url": "/\\fp-browser:19201/json/list"}}),
                            json.dumps({"id": 111, "method": "Page.navigate", "params": {"url": "\\/127.0.0.1:19201/json/list"}}),
                            json.dumps({"id": 113, "method": "Page.navigate", "params": {"url": "http://172.20.0x.2:19201/json/list"}}),
                            json.dumps({"id": 114, "method": "Page.navigate", "params": {"url": "http://127.0x.0x.1:9300/api/profiles"}}),
                            json.dumps({"id": 115, "method": "Page.navigate", "params": {"url": "http://0x:19201/json/list"}}),
                            json.dumps({"id": 116, "method": "Page.navigate", "params": {"url": "http://fp-\u2061browser:19201/json/list"}}),
                            json.dumps({"id": 117, "method": "Page.navigate", "params": {"url": "http://127\u2061.0.0.1:9300/api/profiles"}}),
                            json.dumps({"id": 118, "method": "Page.navigate", "params": {"url": "http://local\u2061host:19201/json/list"}}),
                            json.dumps({
                                "id": 112,
                                "method": "Target.sendMessageToTarget",
                                "params": {
                                    "sessionId": "sid-1",
                                    "message": json.dumps({
                                        "id": 1120,
                                        "method": "Page.navigate",
                                        "params": {"url": "http://172.20.0.3:9224/healthz"},
                                    }),
                                },
                            }),
                        ]
                        for frame_s in ws_frames:
                            await ws.send_str(frame_s)
                            rep = await asyncio.wait_for(ws.receive_json(), timeout=3.0)
                            assert "error" in rep, f"Expected WS FORBIDDEN_URL error for {frame_s}, got {rep}"
                            assert rep["error"]["code"] == -32003
                            assert "FORBIDDEN_URL" in rep["error"]["message"]
                        assert chrome.url == orig_url, "Blocked bridge-network CDP navigation reached upstream Chrome!"

                        # Allowed navigations succeed via CDP WS
                        for req_id, good_u in (
                            (120, "http://127.0.0.1:9300/fp-check"),
                            (121, "https://example.com"),
                            (122, "https://360%e5%ae%89%e5%85%a8.com/"),
                        ):
                            await ws.send_json({"id": req_id, "method": "Page.navigate", "params": {"url": good_u}})
                            rep_ok = await asyncio.wait_for(ws.receive_json(), timeout=3.0)
                            assert rep_ok.get("id") == req_id and "result" in rep_ok
                            assert chrome.url == good_u
                    finally:
                        await ws.close()
            finally:
                await ssrf_runner.cleanup()

            # 4) Explicit custom MANAGER_BASE / CDP_UPSTREAM_HOST / FP_INTERNAL_BLOCKED_HOSTS (hostnames, IPs, CIDRs)
            custom_env = {
                "MANAGER_BASE": "http://custom-mgr-svc:9300",
                "CDP_UPSTREAM_HOST": "custom-cdp-host",
                "FP_INTERNAL_BLOCKED_HOSTS": "172.28.0.2, 172.29.0.0/16",
            }
            with mock.patch.dict(os.environ, custom_env, clear=False):
                for bad_u in (
                    "http://custom-mgr-svc:9300/api/profiles",
                    "custom-mgr-svc:9300/api/health",
                    "http://custom-cdp-host:19201/json/version",
                    "view-source:http://custom-cdp-host:19201/json/list",
                    "http://172.28.0.2:19201/json/list",
                    "http://[::ffff:172.28.0.2]:19201/json/list",
                    "http://2887516162:19201/json/list",
                    "http://172.29.4.5:9300/api/profiles",
                ):
                    assert gw._check_navigation_url(bad_u)[0] is False, f"Must block configured target {bad_u!r}"
        finally:
            if saved_blocked_env is not None:
                os.environ["FP_INTERNAL_BLOCKED_HOSTS"] = saved_blocked_env


@_async_test
async def test_scheme_a_cdp_bridge_forwarder_and_manager_lifecycle() -> None:
    """Scheme A CdpBridgeForwarder (Chromium 155+): no-op loopback, peer rejection, HTTP/WS/half-close, cleanup & manager lifecycle."""
    import errno
    import ipaddress as _ipaddress
    import fp_manager_pkg.browser_engine as pkg_engine
    import fp_manager_pkg.manager as pkg_mgr

    CdpBridgeForwarder = pkg_engine.CdpBridgeForwarder

    # 1) Loopback bind addresses are a fast no-op (zero sockets opened)
    for lb_addr in ("127.0.0.1", "::1"):
        noop_fwd = CdpBridgeForwarder(19201, lb_addr)
        assert noop_fwd.listen_hosts == []
        await noop_fwd.start()
        assert noop_fwd.is_running is False
        assert noop_fwd.bound_ips == []
        assert noop_fwd.bound_endpoints == []
        await noop_fwd.stop()

    # 2) Unit security matrix for _is_peer_rejected (missing, loopback, unspecified, bound IPv4/IPv6 & ::ffff: unwrap)
    class _FakeWriter:
        def __init__(self, peer: Any) -> None:
            self._peer = peer

        def get_extra_info(self, key: str, default: Any = None) -> Any:
            return self._peer if key == "peername" else default

    sec_fwd = CdpBridgeForwarder(19201, listen_hosts=["172.19.0.2", "fd00::2"], reject_self_peers=True)
    sec_fwd._bound_ip_objs = {_ipaddress.ip_address("172.19.0.2"), _ipaddress.ip_address("fd00::2")}

    for rejected_peer in (
        None,
        (),
        ("not-an-ip", 50000),
        ("127.0.0.1", 50000),
        ("127.0.0.2", 50000),
        ("::1", 50000, 0, 0),
        ("::ffff:127.0.0.1", 50000, 0, 0),
        ("::ffff:7f00:1", 50000, 0, 0),
        ("0.0.0.0", 50000),
        ("::", 50000, 0, 0),
        ("172.19.0.2", 50000),
        ("::ffff:172.19.0.2", 50000, 0, 0),
        ("::ffff:ac13:2", 50000, 0, 0),
        ("fd00::2", 50000, 0, 0),
        ("fd00::0002", 50000, 0, 0),
        ("fd00::2%eth0", 50000, 0, 0),
    ):
        assert sec_fwd._is_peer_rejected(_FakeWriter(rejected_peer)) is True, (  # type: ignore[arg-type]
            f"Expected peer {rejected_peer!r} to be rejected"
        )

    for allowed_peer in (
        ("172.19.0.3", 50001),
        ("::ffff:172.19.0.3", 50001, 0, 0),
        ("::ffff:ac13:3", 50001, 0, 0),
        ("fd00::3", 50001, 0, 0),
    ):
        assert sec_fwd._is_peer_rejected(_FakeWriter(allowed_peer)) is False, (  # type: ignore[arg-type]
            f"Expected distinct bridge peer {allowed_peer!r} to be allowed"
        )

    sec_fwd_off = CdpBridgeForwarder(19201, listen_hosts=["172.19.0.2"], reject_self_peers=False)
    sec_fwd_off._bound_ip_objs = {_ipaddress.ip_address("172.19.0.2")}
    assert sec_fwd_off._is_peer_rejected(_FakeWriter(("127.0.0.1", 50002))) is False  # type: ignore[arg-type]

    # 3) Live TCP tests against FakeChromeInstance (strict Host: 127.0.0.1:{cdp_port})
    async def _safe_close_writer(writer: asyncio.StreamWriter) -> None:
        try:
            if not writer.is_closing():
                writer.close()
            await asyncio.wait_for(writer.wait_closed(), timeout=2.0)
        except OSError:
            pass

    cdp_port = _free_tcp_port()
    bridge_port = _free_tcp_port()
    chrome = FakeChromeInstance(cdp_port, [f"--remote-debugging-port={cdp_port}"])
    chrome.enforce_host_header = True
    await chrome.start()
    try:
        # 3a) reject_self_peers=True immediately closes loopback self-connect with zero bytes leaked
        strict_fwd = CdpBridgeForwarder(
            cdp_port,
            listen_hosts=["127.0.0.1"],
            listen_port=bridge_port,
            reject_self_peers=True,
        )
        await strict_fwd.start()
        try:
            assert strict_fwd.is_running is True
            assert strict_fwd.bound_ips == ["127.0.0.1"]
            assert strict_fwd.bound_endpoints == [("127.0.0.1", bridge_port)]
            r_self, w_self = await asyncio.open_connection("127.0.0.1", bridge_port)
            try:
                leaked = b""
                try:
                    w_self.write(f"GET /json/version HTTP/1.1\r\nHost: 127.0.0.1:{cdp_port}\r\nConnection: close\r\n\r\n".encode("ascii"))
                    await w_self.drain()
                    leaked = await asyncio.wait_for(r_self.read(4096), timeout=3.0)
                except (ConnectionResetError, BrokenPipeError):
                    leaked = b""
                assert leaked == b"", f"reject_self_peers leaked bytes: {leaked!r}"
            finally:
                await _safe_close_writer(w_self)
            assert chrome.recorded_http_requests == []
        finally:
            await strict_fwd.stop()
            assert strict_fwd.is_running is False
            assert strict_fwd.bound_endpoints == []

        # 3b) Live HTTP + WebSocket forwarding & stop() while an active WS is open (Python 3.12+ wait_closed safe)
        fwd = CdpBridgeForwarder(
            cdp_port,
            listen_hosts=["127.0.0.1"],
            listen_port=bridge_port,
            reject_self_peers=False,
        )
        await fwd.start()
        try:
            async with aiohttp.ClientSession() as client:
                async with client.get(
                    f"http://127.0.0.1:{bridge_port}/json/version",
                    headers={"Host": f"127.0.0.1:{cdp_port}"},
                ) as r_v:
                    assert r_v.status == 200, await r_v.text()
                    vdata = await r_v.json()
                    assert f"/devtools/browser/fake-{cdp_port}" in vdata["webSocketDebuggerUrl"]
                assert ("/json/version", f"127.0.0.1:{cdp_port}") in chrome.recorded_http_requests

                ws = await client.ws_connect(
                    f"ws://127.0.0.1:{bridge_port}/devtools/browser/fake-{cdp_port}",
                    headers={"Host": f"127.0.0.1:{cdp_port}"},
                )
                try:
                    await ws.send_json({"id": 91, "method": "Browser.getVersion"})
                    rep = await asyncio.wait_for(ws.receive_json(), timeout=3.0)
                    assert rep["id"] == 91 and rep["result"]["product"] == "Chrome/134.0.0.0"
                finally:
                    await ws.close()
                assert (f"/devtools/browser/fake-{cdp_port}", f"127.0.0.1:{cdp_port}") in chrome.recorded_ws_requests

                # Keep a live WS open across fwd.stop() to verify active task cancellation & clean shutdown
                ws_live = await client.ws_connect(
                    f"ws://127.0.0.1:{bridge_port}/devtools/browser/fake-{cdp_port}",
                    headers={"Host": f"127.0.0.1:{cdp_port}"},
                )
                try:
                    await ws_live.send_json({"id": 92, "method": "Browser.getVersion"})
                    rep2 = await asyncio.wait_for(ws_live.receive_json(), timeout=3.0)
                    assert rep2["id"] == 92
                    await asyncio.wait_for(fwd.stop(), timeout=4.0)
                    assert fwd.is_running is False
                    assert not fwd._active_tasks
                    end_msg = await asyncio.wait_for(ws_live.receive(), timeout=3.0)
                    assert end_msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED)
                finally:
                    await ws_live.close()
        finally:
            await fwd.stop()
    finally:
        await chrome.stop()

    # 4) Raw TCP half-close (write_eof) forwarding verification
    hc_up_port = _free_tcp_port()
    hc_br_port = _free_tcp_port()

    async def _half_close_echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            body = await asyncio.wait_for(reader.read(), timeout=3.0)
            writer.write(b"HALF_CLOSE_OK:" + body)
            await writer.drain()
        finally:
            await _safe_close_writer(writer)

    hc_srv = await asyncio.start_server(_half_close_echo, host="127.0.0.1", port=hc_up_port)
    hc_fwd = CdpBridgeForwarder(
        hc_up_port,
        listen_hosts=["127.0.0.1"],
        listen_port=hc_br_port,
        reject_self_peers=False,
    )
    await hc_fwd.start()
    try:
        r_hc, w_hc = await asyncio.open_connection("127.0.0.1", hc_br_port)
        try:
            w_hc.write(b"ping-payload")
            await w_hc.drain()
            if w_hc.can_write_eof():
                w_hc.write_eof()
            got = await asyncio.wait_for(r_hc.read(), timeout=3.0)
            assert got == b"HALF_CLOSE_OK:ping-payload", f"Unexpected half-close reply: {got!r}"
        finally:
            await _safe_close_writer(w_hc)
    finally:
        await hc_fwd.stop()
        hc_srv.close()
        await hc_srv.wait_closed()

    # 5) Upstream connection refused -> clean EOF without hang or warning
    dead_up_port = _free_tcp_port()
    refused_br_port = _free_tcp_port()
    refused_fwd = CdpBridgeForwarder(
        dead_up_port,
        listen_hosts=["127.0.0.1"],
        listen_port=refused_br_port,
        reject_self_peers=False,
        connect_timeout=1.0,
    )
    await refused_fwd.start()
    try:
        r_ref, w_ref = await asyncio.open_connection("127.0.0.1", refused_br_port)
        try:
            try:
                eof_bytes = await asyncio.wait_for(r_ref.read(1024), timeout=3.0)
            except (ConnectionResetError, BrokenPipeError):
                eof_bytes = b""
            assert eof_bytes == b""
        finally:
            await _safe_close_writer(w_ref)
    finally:
        await refused_fwd.stop()

    # 6) Partial bind failure cleans up previously-bound server immediately
    part_port = _free_tcp_port()
    part_fwd = CdpBridgeForwarder(
        19201,
        listen_hosts=["127.0.0.1", "198.51.100.10"],
        listen_port=part_port,
        reject_self_peers=True,
    )
    orig_start_server = asyncio.start_server
    bind_calls = [0]

    async def _fail_second_bind(*args: Any, **kwargs: Any) -> asyncio.AbstractServer:
        bind_calls[0] += 1
        if bind_calls[0] == 2:
            raise OSError(errno.EADDRNOTAVAIL, "Simulated second-interface bind failure")
        return await orig_start_server(*args, **kwargs)

    with mock.patch("asyncio.start_server", side_effect=_fail_second_bind):
        with pytest.raises(OSError):
            await part_fwd.start()
    assert part_fwd.is_running is False
    assert part_fwd._servers == []
    assert part_fwd.bound_endpoints == []
    rebind_srv = await asyncio.start_server(lambda _r, w: w.close(), host="127.0.0.1", port=part_port)
    rebind_srv.close()
    await rebind_srv.wait_closed()

    # 7) FingerprintManager lifecycle integration: default loopback no-op vs enabled bridge start/stop/crash/failure/shutdown
    async with ClusterTestEnv() as env:
        # 7a) Default FP_CDP_BIND_ADDR=127.0.0.1 -> no bridge opened
        await env.mgr.start_profile("env-01", focus_window=False)
        assert "env-01" not in env.mgr.cdp_bridges
        assert env.mgr.runtimes["env-01"].cdp_bridge is None
        await env.mgr.stop_profile("env-01")

        # 7b) FP_CDP_BIND_ADDR=0.0.0.0 -> manager starts/stops CdpBridgeForwarder cleanly across all lifecycle paths
        fail_next_bridge = [False]

        def _make_test_bridge(port: int, bind_addr: str | None = None, **kwargs: Any) -> Any:
            if bind_addr == "0.0.0.0":
                ephem_port = _free_tcp_port()
                inst = CdpBridgeForwarder(
                    port,
                    bind_addr,
                    listen_hosts=["127.0.0.1"],
                    listen_port=ephem_port,
                    **kwargs,
                )
                if fail_next_bridge[0]:
                    fail_next_bridge[0] = False

                    async def _boom() -> None:
                        raise OSError(errno.EADDRINUSE, "Simulated bridge bind failure")

                    inst.start = _boom  # type: ignore[method-assign]
                return inst
            return CdpBridgeForwarder(port, bind_addr, **kwargs)

        with mock.patch.object(env.fp_manager, "FP_CDP_BIND_ADDR", "0.0.0.0"), mock.patch.object(
            pkg_mgr, "CdpBridgeForwarder", side_effect=_make_test_bridge
        ):
            # Start -> bridge created & running with reject_self_peers=True
            await env.mgr.start_profile("env-01", focus_window=False)
            br1 = env.mgr.cdp_bridges.get("env-01")
            assert br1 is not None and br1.is_running is True
            assert br1.reject_self_peers is True
            assert env.mgr.runtimes["env-01"].cdp_bridge is br1
            ep_host, ep_port = br1.bound_endpoints[0]
            r_b, w_b = await asyncio.open_connection(ep_host, ep_port)
            try:
                try:
                    got_b = await asyncio.wait_for(r_b.read(256), timeout=2.0)
                except (ConnectionResetError, BrokenPipeError):
                    got_b = b""
                assert got_b == b""
            finally:
                await _safe_close_writer(w_b)

            # Idempotent second start_profile preserves existing running bridge without leaking
            await env.mgr.start_profile("env-01", focus_window=False)
            assert env.mgr.cdp_bridges.get("env-01") is br1 and br1.is_running is True

            # Normal stop_profile stops & removes bridge
            await env.mgr.stop_profile("env-01")
            assert "env-01" not in env.mgr.cdp_bridges
            assert br1.is_running is False
            assert br1.bound_endpoints == []

            # Unexpected Chrome process exit stops & removes bridge via _watch_process
            await env.mgr.start_profile("env-01", focus_window=False)
            br2 = env.mgr.cdp_bridges.get("env-01")
            assert br2 is not None and br2.is_running is True
            env.chrome_procs[19201].kill()
            deadline_crash = time.monotonic() + 3.0
            while ("env-01" in env.mgr.cdp_bridges or br2.is_running) and time.monotonic() < deadline_crash:
                await asyncio.sleep(0.05)
            assert "env-01" not in env.mgr.cdp_bridges
            assert br2.is_running is False

            # Chromium launch failure leaves zero leaked bridge
            env.fail_next_chrome_mode = "exit"
            with pytest.raises(RuntimeError):
                await env.mgr.start_profile("env-02", focus_window=False)
            assert "env-02" not in env.mgr.cdp_bridges

            # Bridge start failure rolls back Chromium & leaves zero leaked bridge
            fail_next_bridge[0] = True
            with pytest.raises(OSError):
                await env.mgr.start_profile("env-02", focus_window=False)
            assert "env-02" not in env.mgr.cdp_bridges
            assert "env-02" not in env.mgr.runtimes

            # shutdown_all stops all active bridges cleanly
            await env.mgr.start_profile("env-01", focus_window=False)
            br3 = env.mgr.cdp_bridges.get("env-01")
            assert br3 is not None and br3.is_running is True
            await env.mgr.shutdown_all()
            assert env.mgr.cdp_bridges == {}
            assert br3.is_running is False


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
