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
import functools
import importlib
import io
import json
import os
from pathlib import Path
import re
import secrets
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
        self.new_tab_count = 0
        self.closed_targets: list[str] = []
        self.activated_targets: list[str] = []
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._ws_seq = 0
        self._open_ws: set[web.WebSocketResponse] = set()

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

    async def _handle_version(self, _request: web.Request) -> web.Response:
        return web.json_response({
            "Browser": "Chrome/134.0.0.0",
            "Protocol-Version": "1.3",
            "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.cdp_port}/devtools/browser/fake-{self.cdp_port}",
        })

    async def _handle_list(self, _request: web.Request) -> web.Response:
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
        tid = str(request.match_info.get("target_id") or "")
        self.closed_targets.append(tid)
        return web.Response(status=200, text="Target is closing", content_type="text/plain")

    async def _handle_activate(self, request: web.Request) -> web.Response:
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

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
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
                assert '-desktop "Fingerprint Browser"' in entrypoint_src
                assert "fp-favicon.svg" in entrypoint_src
                assert "fp-ui.css" in entrypoint_src
                assert '@charset "UTF-8";' in entrypoint_src
                assert "<title>指纹桌面</title>" in entrypoint_src
                assert '<meta charset=\\"utf-8\\">' in entrypoint_src
                assert "-SecurityTypes VncAuth" in entrypoint_src

                # Execute the embedded vnc.html patcher twice (empty dirs & populated dirs) to verify UTF-8 charset, modulepreload, ?v=214, and byte-identical idempotency
                assert 'href="fp-favicon.svg?v=214"' in entrypoint_src
                assert 'href=\\"fp-favicon.svg?v=214\\"' in entrypoint_src
                assert 'href=\\"fp-ui.css?v=214\\"' in entrypoint_src
                assert 'src=\\"fp-sso.js?v=214\\"' in entrypoint_src
                assert "?v=210" not in entrypoint_src

                patch_m = re.search(
                    r"if \[ -f /usr/share/novnc/vnc\.html \]; then\s+python3 -c '(.*?)'\s+fi",
                    entrypoint_src,
                    flags=re.S,
                )
                assert patch_m is not None, "vnc.html patcher block missing from entrypoint.sh"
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
                    patch_code = patch_m.group(1).replace('"/usr/share/novnc/vnc.html"', repr(str(fake_vnc)))
                    exec(compile(patch_code, "entrypoint_vnc_patch", "exec"), {})
                    first_empty_bytes = fake_vnc.read_bytes()
                    exec(compile(patch_code, "entrypoint_vnc_patch", "exec"), {})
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
                    assert 'href="fp-favicon.svg?v=214"' in patched_html
                    assert 'href="fp-ui.css?v=214"' in patched_html
                    assert 'src="fp-sso.js?v=214"' in patched_html

                # 5b) Populated {app,core,vendor} dirs with nested .js, non-JS files, and a *.js directory
                with tempfile.TemporaryDirectory() as novnc_pop_td:
                    pop_root = Path(novnc_pop_td)
                    pop_vnc = pop_root / "vnc.html"
                    pop_vnc.write_text(sample_vnc_html, encoding="utf-8")
                    for rel_f in (
                        "app/ui.js",
                        "app/nested/helper.js",
                        "core/rfb.js",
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

                    pop_patch_code = patch_m.group(1).replace('"/usr/share/novnc/vnc.html"', repr(str(pop_vnc)))
                    exec(compile(pop_patch_code, "entrypoint_vnc_patch_pop", "exec"), {})
                    first_pop_bytes = pop_vnc.read_bytes()
                    exec(compile(pop_patch_code, "entrypoint_vnc_patch_pop", "exec"), {})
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
                        "app/nested/helper.js",
                        "app/ui.js",
                        "core/rfb.js",
                        "vendor/pako/lib/inflate.js",
                    ]
                    assert "app/fake-dir.js" not in preload_hrefs
                    assert "app/styles/input.css" not in preload_hrefs
                    assert "core/config.json" not in preload_hrefs
                    assert "vendor/readme.txt" not in preload_hrefs

                    css_pos = pop_html.index('href="fp-ui.css?v=214"')
                    first_preload_pos = pop_html.index('data-fp-preload="1"')
                    last_preload_pos = pop_html.rindex('data-fp-preload="1"')
                    sso_pos = pop_html.index('src="fp-sso.js?v=214"')
                    assert css_pos < first_preload_pos <= last_preload_pos < sso_pos
                    assert 'href="fp-favicon.svg?v=214"' in pop_html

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

    # 8) Verify entrypoint.sh security invariants (VncAuth enforced, secret handoff before unset, no URL/storage password)
    entry_txt = (SERVER_DIR / "entrypoint.sh").read_text(encoding="utf-8")
    assert "-SecurityTypes VncAuth -PasswordFile /tmp/.vncpasswd" in entry_txt
    assert "-SecurityTypes None" not in entry_txt
    assert "/run/fp-vnc.secret" in entry_txt
    secret_write_pos = entry_txt.index('printf \'%s\' "$VNC_PASSWORD" > /run/fp-vnc.secret')
    unset_after_write = entry_txt.index("unset VNC_PASSWORD VNC_PW", secret_write_pos)
    assert secret_write_pos < unset_after_write
    assert "/panel/api/auth/session" in entry_txt
    assert "/panel/api/auth/vnc-credential" in entry_txt
    assert "sendCredentials" in entry_txt
    assert "?password=" not in entry_txt and "#password=" not in entry_txt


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
            assert "--lang=zh-CN" in inst.cmd_args
            assert "--accept-lang=zh-CN,zh" in inst.cmd_args
            assert inst.spawned_env.get("LANG") == "zh_CN.UTF-8"
            assert inst.spawned_env.get("LC_ALL") == "zh_CN.UTF-8"
            assert inst.spawned_env.get("LANGUAGE") == "zh_CN"
            assert inst.spawned_env.get("FONTCONFIG_FILE") == str(fake_fc)

            prefs = json.loads((user_data_dir / "Default" / "Preferences").read_text(encoding="utf-8"))
            assert prefs["intl"]["accept_languages"] == "zh-CN,zh"
            assert prefs["intl"]["selected_languages"] == "zh-CN,zh"

            # 4) /fp-check keeps zero innerHTML while surfacing audio, font, intl locale & viewport checks
            async with admin_sess.get(f"{env.mgr_base}/fp-check") as r_chk:
                assert r_chk.status == 200
                chk_html = await r_chk.text()
                assert ".innerHTML" not in chk_html
                assert "Audio 摘要" in chk_html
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
    """Verify safe Chromium 150 compatibility flags (disable-spoofing canvas/clientrects, memory=8, seed-derived hc, proxy-only WebRTC UDP policy)."""
    async with ClusterTestEnv() as env:
        fm = env.fp_manager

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

            # 2) Direct workspace (no proxy): compatibility flags set, WebRTC non-proxied UDP restriction omitted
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
            assert "--fingerprint-memory=8" in inst_direct.cmd_args
            assert f"--fingerprint-hardware-concurrency={expected_direct_hc}" in inst_direct.cmd_args
            assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" not in inst_direct.cmd_args
            assert not any(a.startswith("--proxy-server=") for a in inst_direct.cmd_args)

            # 3) Proxied workspace: compatibility flags + conditional WebRTC non-proxied UDP restriction enabled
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
            assert "--fingerprint-memory=8" in inst_proxied.cmd_args
            assert f"--fingerprint-hardware-concurrency={expected_proxy_hc}" in inst_proxied.cmd_args
            assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" in inst_proxied.cmd_args
            assert any(a.startswith("--proxy-server=http://127.0.0.1:") for a in inst_proxied.cmd_args)
            assert any(a.startswith("--host-resolver-rules=") for a in inst_proxied.cmd_args)

            # 4) Transitions direct -> proxy -> direct toggle the WebRTC policy cleanly on restart
            async with admin_sess.patch(
                f"{env.mgr_base}/api/profiles/{direct_id}",
                json={"proxy": PROXY_B, "apply_immediately": True},
                headers=hdr,
            ) as r_to_proxy:
                assert r_to_proxy.status == 200, await r_to_proxy.text()
            inst_after_proxy = env.chromes[direct_port]
            assert "--disable-spoofing=canvas,clientrects" in inst_after_proxy.cmd_args
            assert "--fingerprint-memory=8" in inst_after_proxy.cmd_args
            assert f"--fingerprint-hardware-concurrency={expected_direct_hc}" in inst_after_proxy.cmd_args
            assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" in inst_after_proxy.cmd_args

            async with admin_sess.patch(
                f"{env.mgr_base}/api/profiles/{direct_id}",
                json={"proxy": "", "apply_immediately": True},
                headers=hdr,
            ) as r_to_direct:
                assert r_to_direct.status == 200, await r_to_direct.text()
            inst_after_direct = env.chromes[direct_port]
            assert "--disable-spoofing=canvas,clientrects" in inst_after_direct.cmd_args
            assert "--fingerprint-memory=8" in inst_after_direct.cmd_args
            assert f"--fingerprint-hardware-concurrency={expected_direct_hc}" in inst_after_direct.cmd_args
            assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" not in inst_after_direct.cmd_args

            # 5) Failed proxy rollbacks (apply_immediately=True) preserve exact WebRTC policy & compatibility flags
            # 5a) direct -> PROXY_FAIL_FIXED_PORT rolls back to direct WITHOUT WebRTC non-proxied UDP restriction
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
            assert "--fingerprint-memory=8" in inst_rb_direct.cmd_args
            assert f"--fingerprint-hardware-concurrency={expected_direct_hc}" in inst_rb_direct.cmd_args
            assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" not in inst_rb_direct.cmd_args

            # 5b) proxy -> PROXY_FAIL_FIXED_PORT rolls back to PROXY_A WITH WebRTC non-proxied UDP restriction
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
            assert "--fingerprint-memory=8" in inst_rb_proxy.cmd_args
            assert f"--fingerprint-hardware-concurrency={expected_proxy_hc}" in inst_rb_proxy.cmd_args
            assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" in inst_rb_proxy.cmd_args


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
