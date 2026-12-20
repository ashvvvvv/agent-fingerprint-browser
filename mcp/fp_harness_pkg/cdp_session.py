"""Persistent native CDP browser+target multiplexed WebSocket session."""

from __future__ import annotations

import asyncio
import json
import re
import ssl
import time
import uuid
from typing import Any

try:
    import websockets
    import websockets.exceptions as ws_exc
except ImportError:  # pragma: no cover
    websockets = None  # type: ignore[assignment]
    ws_exc = None  # type: ignore[assignment]

from . import config as cfg
from . import constants as const


if websockets is not None:
    class _GatewayConnect(websockets.connect):
        def process_redirect(self, exc: Exception) -> Exception:
            # Gateway URL paths contain credentials. Never follow a redirect.
            return exc
else:
    _GatewayConnect = None


class NativeCDPSession:
    """Persistent lightweight CDP browser+target multiplexed WebSocket client."""

    _ALLOWED_DOMAINS = frozenset({
        "Browser", "Target", "Page", "DOM", "DOMSnapshot", "Accessibility", "Input", "Network",
    })

    def __init__(
        self,
        env_id: str,
        ws_url: str,
        mode: str,
        gw: const.GatewayEndpointConfig,
    ) -> None:
        self.env_id = env_id
        self.ws_url = ws_url
        self.mode = mode  # "exclusive" | "readonly"
        self.gw = gw

        self._ws: Any = None
        self._reader_task: asyncio.Task | None = None
        self._next_id: int = 1
        self._pending: dict[int, asyncio.Future] = {}
        self._pending_page_input: set[int] = set()
        self._closed_code: int | None = None
        self._closed_reason: str = ""
        self._last_reply_mono: float | None = None

        # Active page target tracking
        self.active_target_id: str = ""
        self.active_session_id: str = ""
        self.active_url: str = ""
        self.active_title: str = ""
        self.active_loader_id: str = ""
        self.main_frame_id: str = ""
        self.auto_followed_from: int | None = None
        self.opener_stack: list[str] = []
        self.agent_opened_targets: set[str] = set()
        self.known_pages: dict[str, dict[str, Any]] = {}
        self._session_to_target: dict[str, str] = {}
        self._target_to_session: dict[str, str] = {}

        # Event-driven micro-settle counters
        self.inflight_requests: set[str] = set()
        self.last_net_activity_mono: float = 0.0
        self.last_nav_mono: float = 0.0
        self.last_load_fired_mono: float = 0.0
        self.nav_scheduled_seq: int = 0
        self.nav_commit_seq: int = 0
        self.nav_scheduled_mono: float = 0.0
        self.nav_committed_mono: float = 0.0
        self.nav_load_pending: bool = False
        self.new_popup_queue: list[str] = []
        self.open_dialogs: list[dict[str, str]] = []
        self._action_window_until_mono: float = 0.0

        # Viewport, image scale & ref state
        self.css_w: int = 1280
        self.css_h: int = 860
        self.dpr: float = 1.0
        self.shot_css_w: float = 1280.0
        self.shot_css_h: float = 860.0
        self.sent_img_w: int = 1280
        self.sent_img_h: int = 860
        self.img_crop_css: tuple[float, float, float, float] | None = None
        self.img_zoom: float = 1.0
        self.img_is_montage: bool = False
        self.img_enhance: str | None = None
        self.img_grid: float | None = None
        # Lead only for overlapping read-only pointer probes. Never used without fresh metrics.
        self.pointer_viewport_hint: tuple[tuple[str, str, str, str], tuple[float, float]] | None = None
        self.last_mouse_xy: tuple[int | float, int | float] = (640, 430)
        self.ref_table: dict[int, const.InteractiveRef] = {}
        self._prev_url_for_delta: str = ""
        self._prev_signatures: set[tuple[str, str, str]] = set()

    def invalidate_page_refs(self) -> None:
        """A backend node ID and its geometry belong to one document only."""
        self.ref_table.clear()
        self._prev_signatures.clear()
        self._prev_url_for_delta = ""
        self.pointer_viewport_hint = None

    def _clear_active_document(self) -> None:
        self.active_url = ""
        self.active_title = ""
        self.active_loader_id = ""
        self.main_frame_id = ""
        self.nav_load_pending = False
        self.inflight_requests.clear()
        self.open_dialogs.clear()
        self.img_crop_css, self.img_zoom, self.img_is_montage, self.img_enhance, self.img_grid = None, 1.0, False, None, None
        self.invalidate_page_refs()

    @property
    def recently_responsive(self) -> bool:
        """Only successful command replies count, never unsolicited events."""
        return (self.is_open and self._reader_task is not None and not self._reader_task.done()
                and self._closed_code is None and not self._pending and self._last_reply_mono is not None
                and 0 <= time.monotonic() - self._last_reply_mono < 5.0)

    @property
    def is_open(self) -> bool:
        if self._ws is None:
            return False
        # websockets 15 ClientConnection uses .state; legacy uses .closed
        state = getattr(self._ws, "state", None)
        if state is not None:
            return getattr(state, "name", str(state)) == "OPEN"
        closed = getattr(self._ws, "closed", None)
        if isinstance(closed, bool):
            return not closed
        return self._reader_task is not None and not self._reader_task.done()

    async def connect(self, timeout: float = 15.0) -> None:
        if _GatewayConnect is None:
            raise const.HarnessError("Python 'websockets' package is required.", error_code="DEPENDENCY_MISSING")
        ssl_ctx = ssl.create_default_context() if self.ws_url.startswith("wss://") else None
        try:
            self._ws = await asyncio.wait_for(
                _GatewayConnect(
                    self.ws_url,
                    proxy=True if self.gw.use_env_proxy else None,
                    ssl=ssl_ctx,
                    max_size=None,
                    ping_interval=20.0,
                    ping_timeout=20.0,
                    open_timeout=timeout,
                ),
                timeout=timeout + 2.0,
            )
        except Exception as exc:
            msg = cfg.redact_secrets(exc, self.gw)
            resp = getattr(exc, "response", None)
            status_code = getattr(resp, "status_code", None)
            if status_code is None:
                status_code = getattr(exc, "status_code", None)

            body_data: dict[str, Any] = {}
            raw_body = getattr(resp, "body", None)
            if raw_body:
                try:
                    body_text = (
                        raw_body.decode("utf-8", errors="replace")
                        if isinstance(raw_body, (bytes, bytearray))
                        else str(raw_body)
                    )
                    parsed = json.loads(body_text)
                    if isinstance(parsed, dict):
                        body_data = parsed
                except Exception:
                    pass

            err_code = str(body_data.get("error_code") or "").strip()
            err_msg = cfg.redact_secrets(body_data.get("error") or "", self.gw) if body_data.get("error") else ""
            clean_details = cfg.sanitize_public_dict(body_data, self.gw) if body_data else None

            if status_code is None:
                m_st = re.search(r"\bHTTP\s+(400|403|404|409|423)\b", msg)
                if m_st:
                    status_code = int(m_st.group(1))
                elif "403" in msg:
                    status_code = 403
                elif "423" in msg:
                    status_code = 423
                elif "409" in msg:
                    status_code = 409

            if status_code == 403:
                raise const.HarnessError(
                    err_msg or f"Workspace '{self.env_id}' access denied (403 Forbidden).",
                    err_code or "FORBIDDEN",
                    403,
                    clean_details,
                ) from None
            if status_code == 423:
                raise const.HarnessError(
                    err_msg or f"Workspace '{self.env_id}' is locked or awaiting human handoff (423).",
                    err_code or "ENV_LOCKED",
                    423,
                    clean_details,
                ) from None
            if status_code == 409:
                raise const.HarnessError(
                    err_msg or f"Workspace '{self.env_id}' lease conflict (409).",
                    err_code or "LEASE_CONFLICT",
                    409,
                    clean_details,
                ) from None
            if isinstance(status_code, int) and status_code >= 400:
                default_code = (
                    "BAD_REQUEST"
                    if status_code == 400
                    else ("NOT_FOUND" if status_code == 404 else f"HTTP_{status_code}")
                )
                raise const.HarnessError(
                    err_msg or f"CDP WebSocket handshake rejected (HTTP {status_code}): {msg}",
                    err_code or default_code,
                    status_code,
                    clean_details,
                ) from None
            raise ConnectionError(f"CDP WebSocket connect failed: {msg}") from None

        self._reader_task = asyncio.create_task(self._reader_loop())
        await self._bootstrap_targets()

    async def close(self) -> None:
        self._last_reply_mono = None
        ws = self._ws
        self._ws = None
        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, Exception):
                pass
            self._reader_task = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(ConnectionError("CDP session closed"))
        self._pending.clear()

    async def _reader_loop(self) -> None:
        try:
            async for raw_msg in self._ws:
                if isinstance(raw_msg, bytes):
                    raw_msg = raw_msg.decode("utf-8", errors="replace")
                try:
                    pkt = json.loads(raw_msg)
                except Exception:
                    continue
                if not isinstance(pkt, dict):
                    continue
                msg_id = pkt.get("id")
                if msg_id is not None:
                    fut = self._pending.pop(int(msg_id), None)
                    if fut is not None and not fut.done():
                        fut.set_result(pkt)
                else:
                    self._handle_event(pkt)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            code: int | None = None
            reason = ""
            rcvd = getattr(exc, "rcvd", None)
            if rcvd is not None:
                code = getattr(rcvd, "code", None)
                reason = getattr(rcvd, "reason", "") or ""
            else:
                if not (ws_exc is not None and isinstance(exc, getattr(ws_exc, "ConnectionClosed", ()))):
                    code = getattr(exc, "code", None)
                    reason = getattr(exc, "reason", "") or ""
            if code is None and getattr(self._ws, "close_code", None) is not None:
                code = self._ws.close_code
                reason = getattr(self._ws, "close_reason", "") or reason
            if not reason:
                reason = str(exc)
            self._closed_code = int(code) if isinstance(code, int) else None
            self._closed_reason = cfg.redact_secrets(reason, self.gw)
        finally:
            if self._ws is not None and getattr(self._ws, "close_code", None) is not None:
                if self._closed_code is None:
                    self._closed_code = self._ws.close_code
                if not self._closed_reason:
                    self._closed_reason = cfg.redact_secrets(getattr(self._ws, "close_reason", ""), self.gw)
            err = self._build_disconnect_error()
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(err)
            self._pending.clear()

    def _build_disconnect_error(self) -> Exception:
        if self._closed_code == 4423 or "HANDOFF" in self._closed_reason.upper():
            return const.HarnessError(
                f"Workspace '{self.env_id}' entered human handoff; automated access is paused (4423).",
                error_code="ENV_HANDOFF_PENDING",
                status=423,
            )
        if self._closed_code == 4403 or "FORBIDDEN" in self._closed_reason.upper():
            return const.HarnessError(
                f"Workspace '{self.env_id}' authorization was revoked (4403).",
                error_code="FORBIDDEN",
                status=403,
            )
        if self._closed_code == 4409 or "LEASE_EXPIRED" in self._closed_reason.upper():
            return const.HarnessError(
                f"Workspace '{self.env_id}' lease expired (4409).",
                error_code="LEASE_EXPIRED",
                status=409,
            )
        return ConnectionError(f"CDP WebSocket closed (code={self._closed_code}, reason={self._closed_reason})")

    def _handle_event(self, pkt: dict[str, Any]) -> None:
        method = str(pkt.get("method") or "")
        params = pkt.get("params") if isinstance(pkt.get("params"), dict) else {}
        sid = str(pkt.get("sessionId") or "")
        now = time.monotonic()

        if method in ("Target.targetCreated", "Target.targetInfoChanged"):
            tinfo = params.get("targetInfo")
            if isinstance(tinfo, dict):
                tid = str(tinfo.get("targetId") or "")
                ttype = str(tinfo.get("type") or "")
                url = str(tinfo.get("url") or "")
                if tid and ttype == "page" and not url.startswith("devtools://"):
                    is_new = tid not in self.known_pages
                    self.known_pages[tid] = tinfo
                    if tid == self.active_target_id:
                        prev_u_base = (self.active_url or "").split("#", 1)[0]
                        next_u = url or self.active_url
                        next_u_base = (next_u or "").split("#", 1)[0]
                        self.active_url = next_u
                        self.active_title = str(tinfo.get("title", self.active_title) or "")
                        if prev_u_base and next_u_base and next_u_base != prev_u_base:
                            self.invalidate_page_refs()
                    if method == "Target.targetCreated" and is_new and self.active_target_id:
                        opener = str(tinfo.get("openerId") or "")
                        in_window = now <= self._action_window_until_mono
                        if opener == self.active_target_id or (in_window and not url.startswith("chrome://newtab")):
                            if tid not in self.new_popup_queue:
                                self.new_popup_queue.append(tid)
                                self.agent_opened_targets.add(tid)

        elif method == "Target.targetDestroyed":
            tid = str(params.get("targetId") or "")
            self.known_pages.pop(tid, None)
            self.agent_opened_targets.discard(tid)
            old_sid = self._target_to_session.pop(tid, "")
            if old_sid:
                self._session_to_target.pop(old_sid, None)
            if tid and tid == self.active_target_id:
                self.active_target_id = ""
                if not old_sid or old_sid == self.active_session_id:
                    self.active_session_id = ""
                self._clear_active_document()

        elif method == "Target.attachedToTarget":
            asid = str(params.get("sessionId") or "")
            tinfo = params.get("targetInfo") if isinstance(params.get("targetInfo"), dict) else {}
            tid = str(tinfo.get("targetId") or "")
            if asid and tid:
                self._session_to_target[asid] = tid
                self._target_to_session[tid] = asid

        elif method == "Target.detachedFromTarget":
            dsid = str(params.get("sessionId") or "")
            tid = self._session_to_target.pop(dsid, "")
            if tid and self._target_to_session.get(tid) == dsid:
                self._target_to_session.pop(tid, None)
            # Only clear active page handles if the detached session is the active top-level page session (ignore OOPIF child detach)
            if dsid and dsid == self.active_session_id:
                self.active_session_id = ""
                if not tid or tid == self.active_target_id:
                    self.active_target_id = ""
                self._clear_active_document()

        elif sid and sid == self.active_session_id:
            if method == "Network.requestWillBeSent":
                rtype = str(params.get("type") or "")
                frame_id = str(params.get("frameId") or "")
                # Busy pages keep loading third-party ad iframes; only the main
                # document's own traffic should extend an action's quiet hold.
                if (rtype in ("Document", "XHR", "Fetch")
                        and (not self.main_frame_id or not frame_id or frame_id == self.main_frame_id)):
                    rid = str(params.get("requestId") or "")
                    if rid:
                        self.inflight_requests.add(rid)
                        self.last_net_activity_mono = now
            elif method in ("Network.loadingFinished", "Network.loadingFailed"):
                rid = str(params.get("requestId") or "")
                if rid in self.inflight_requests:
                    self.inflight_requests.discard(rid)
                    self.last_net_activity_mono = now
            elif method == "Page.frameScheduledNavigation":
                frame_id = str(params.get("frameId") or "")
                if not self.main_frame_id or not frame_id or frame_id == self.main_frame_id:
                    self.last_nav_mono = now
                    self.nav_scheduled_seq += 1
                    self.nav_scheduled_mono = now
            elif method == "Page.frameNavigated":
                frame = params.get("frame") if isinstance(params.get("frame"), dict) else {}
                if not frame.get("parentId"):
                    self.active_url = str(frame.get("url") or self.active_url)
                    self.active_loader_id = str(frame.get("loaderId") or self.active_loader_id)
                    self.main_frame_id = str(frame.get("id") or self.main_frame_id)
                    self.last_nav_mono = now
                    self.nav_commit_seq += 1
                    self.nav_committed_mono = now
                    self.nav_load_pending = True
                    self.invalidate_page_refs()
            elif method == "Page.loadEventFired":
                self.last_load_fired_mono = now
                self.nav_load_pending = False
            elif method == "Page.frameStoppedLoading":
                frame_id = str(params.get("frameId") or "")
                if not self.main_frame_id or not frame_id or frame_id == self.main_frame_id:
                    self.nav_load_pending = False
            elif method == "Page.javascriptDialogOpening":
                self.open_dialogs[:] = [{
                    "id": uuid.uuid4().hex[:12],
                    "type": str(params.get("type") or "alert"),
                    "message": str(params.get("message") or "")[:200],
                }]
                # A synchronous page modal can hold a CDP input reply until
                # after it is dismissed. Unblock the batch without replaying it.
                for req_id in self._pending_page_input:
                    pending = self._pending.get(req_id)
                    if pending is not None and not pending.done():
                        pending.set_exception(self._dialog_input_error())
            elif method == "Page.javascriptDialogClosed":
                self.open_dialogs.clear()

    @staticmethod
    def _dialog_input_error():
        return const.HarnessError("A page dialog has paused input; observe before continuing.", "PAGE_DIALOG_INPUT", 409)

    def _validate_outbound(self, method: str, params: dict[str, Any] | None) -> None:
        # Strict client-side positive allowlist: never allow V8 runtime/debugger, script injection, or focus-steal!
        domain = method.split(".", 1)[0]
        if (
            domain not in self._ALLOWED_DOMAINS
            or "ScriptToEvaluate" in method
            or method == "Target.activateTarget"
            or method == "DOM.setOuterHTML"
        ):
            raise const.HarnessError(f"CDP method '{method}' is prohibited by harness integrity policy.", "FORBIDDEN_CDP_METHOD")

        if self.mode == "readonly":
            if method not in const.READONLY_WS_ALLOWED_METHODS:
                raise const.HarnessError(f"CDP method '{method}' is not permitted in readonly mode.", "READONLY_RESTRICTED")
            if method == "Target.setAutoAttach" and (params or {}).get("waitForDebuggerOnStart"):
                raise const.HarnessError("waitForDebuggerOnStart=True is forbidden.", "READONLY_RESTRICTED")

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        self._validate_outbound(method, params)
        domain = method.split(".", 1)[0]

        if not self.is_open:
            raise self._build_disconnect_error()

        page_input = domain == "Input" and bool(session_id) and session_id == self.active_session_id
        if page_input and self.open_dialogs:
            raise self._dialog_input_error()
        req_id = self._next_id
        self._next_id += 1
        pkt: dict[str, Any] = {"id": req_id, "method": method}
        if params:
            pkt["params"] = params
        if session_id:
            pkt["sessionId"] = session_id

        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending[req_id] = fut
        if page_input:
            self._pending_page_input.add(req_id)
        try:
            # The socket can close after is_open but before the send. Map
            # that race in the same way as a disconnect in the reader.
            socket = self._ws
            try:
                await socket.send(json.dumps(pkt, ensure_ascii=False))
            except Exception as exc:
                if ws_exc is None or not isinstance(exc, ws_exc.ConnectionClosed):
                    raise
                frame = exc.rcvd
                if frame is not None:
                    self._closed_code = frame.code
                    self._closed_reason = cfg.redact_secrets(frame.reason, self.gw)
                elif self._closed_code is None:
                    self._closed_code = getattr(socket, "close_code", None)
                    self._closed_reason = cfg.redact_secrets(getattr(socket, "close_reason", "") or "", self.gw)
                raise self._build_disconnect_error() from None
            resp = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            self._last_reply_mono = None
            raise TimeoutError(f"CDP command '{method}' timed out after {timeout:.1f}s") from None
        finally:
            self._pending.pop(req_id, None)
            self._pending_page_input.discard(req_id)
            if fut.done() and not fut.cancelled():
                # The reader may already have set a transport exception
                # before the send itself fails.
                fut.exception()
            elif not fut.done():
                fut.cancel()

        if "error" in resp:
            err_obj = resp["error"] if isinstance(resp["error"], dict) else {"message": str(resp["error"])}
            code = int(err_obj.get("code") or -32000)
            msg = str(err_obj.get("message") or "CDP Error")
            raise const.HarnessError(f"CDP {method} error ({code}): {msg}", error_code="CDP_ERROR", details={"cdp_code": code})
        res = resp.get("result")
        if isinstance(res, dict) and self._ws is socket:
            self._last_reply_mono = time.monotonic()
        return res if isinstance(res, dict) else {}

    async def send_batch(
        self,
        commands: list[tuple[str, dict[str, Any] | None, str | None] | tuple[str, dict[str, Any] | None, str | None, bool]],
        *,
        timeout: float = 15.0,
    ) -> list[dict[str, Any]]:
        """Pipeline ordered CDP commands into one network round trip.

        Frames are written in order and Chromium executes them in the same
        order; replies are awaited together. Only use this for already-validated
        input events whose intermediate replies are not inspected. A 4-tuple
        `(method, params, session_id, True)` marks a best-effort command whose
        CDP error is tolerated (an empty result is returned for it).
        """
        if not commands:
            return []
        norm = [
            (c[0], c[1], c[2], bool(c[3])) if len(c) > 3 else (c[0], c[1], c[2], False)
            for c in commands
        ]
        for method, params, _, _ in norm:
            self._validate_outbound(method, params)
        if not self.is_open:
            raise self._build_disconnect_error()
        page_input = [
            method.split(".", 1)[0] == "Input" and bool(session_id) and session_id == self.active_session_id
            for method, _, session_id, _ in norm
        ]
        if any(page_input) and self.open_dialogs:
            raise self._dialog_input_error()

        loop = asyncio.get_running_loop()
        entries: list[tuple[int, asyncio.Future, str, dict[str, Any]]] = []
        for (method, params, session_id, _), is_input in zip(norm, page_input):
            req_id = self._next_id
            self._next_id += 1
            pkt: dict[str, Any] = {"id": req_id, "method": method}
            if params:
                pkt["params"] = params
            if session_id:
                pkt["sessionId"] = session_id
            fut: asyncio.Future = loop.create_future()
            self._pending[req_id] = fut
            if is_input:
                self._pending_page_input.add(req_id)
            entries.append((req_id, fut, method, pkt))
        socket = self._ws
        try:
            try:
                for *_, pkt in entries:
                    await socket.send(json.dumps(pkt, ensure_ascii=False))
            except Exception as exc:
                if ws_exc is None or not isinstance(exc, ws_exc.ConnectionClosed):
                    raise
                frame = exc.rcvd
                if frame is not None:
                    self._closed_code = frame.code
                    self._closed_reason = cfg.redact_secrets(frame.reason, self.gw)
                elif self._closed_code is None:
                    self._closed_code = getattr(socket, "close_code", None)
                    self._closed_reason = cfg.redact_secrets(getattr(socket, "close_reason", "") or "", self.gw)
                raise self._build_disconnect_error() from None
            resps = await asyncio.wait_for(
                asyncio.gather(*(fut for _, fut, _, _ in entries)), timeout=timeout,
            )
        except asyncio.TimeoutError:
            self._last_reply_mono = None
            raise TimeoutError(f"CDP batch ({len(commands)} commands) timed out after {timeout:.1f}s") from None
        finally:
            for req_id, fut, _, _ in entries:
                self._pending.pop(req_id, None)
                self._pending_page_input.discard(req_id)
                if fut.done() and not fut.cancelled():
                    fut.exception()
                elif not fut.done():
                    fut.cancel()

        results: list[dict[str, Any]] = []
        for (_, _, method, _), (_, _, _, tolerate), resp in zip(entries, norm, resps):
            if "error" in resp:
                if tolerate:
                    results.append({})
                    continue
                err_obj = resp["error"] if isinstance(resp["error"], dict) else {"message": str(resp["error"])}
                code = int(err_obj.get("code") or -32000)
                msg = str(err_obj.get("message") or "CDP Error")
                raise const.HarnessError(
                    f"CDP {method} error ({code}): {msg}", error_code="CDP_ERROR", details={"cdp_code": code},
                )
            res = resp.get("result")
            results.append(res if isinstance(res, dict) else {})
        if results and self._ws is socket:
            self._last_reply_mono = time.monotonic()
        return results

    async def _bootstrap_targets(self) -> None:
        if self.mode == "exclusive":
            try:
                await self.send("Target.setDiscoverTargets", {"discover": True}, timeout=5.0)
            except Exception:
                pass
        res = await self.send("Target.getTargets", timeout=8.0)
        infos = res.get("targetInfos") if isinstance(res.get("targetInfos"), list) else []
        pages: list[dict[str, Any]] = []
        for t in infos:
            if not isinstance(t, dict):
                continue
            tid = str(t.get("targetId") or "")
            ttype = str(t.get("type") or "")
            url = str(t.get("url") or "")
            if tid and ttype == "page" and not url.startswith("devtools://") and "127.0.0.1:9300" not in url:
                self.known_pages[tid] = t
                pages.append(t)
        if not pages:
            for t in infos:
                if isinstance(t, dict) and t.get("type") == "page" and t.get("targetId"):
                    tid = str(t["targetId"])
                    self.known_pages[tid] = t
                    pages.append(t)
        if not pages:
            if self.mode == "exclusive":
                created = await self.send("Target.createTarget", {"url": "about:blank"}, timeout=8.0)
                new_tid = str(created.get("targetId") or "")
                if new_tid:
                    self.known_pages[new_tid] = {"targetId": new_tid, "type": "page", "url": "about:blank", "title": ""}
                    await self.attach_page(new_tid)
                    return
            raise const.HarnessError(f"No inspectable page targets found in workspace '{self.env_id}'.", "NO_PAGE_TARGET")

        chosen = pages[0]
        for p in pages:
            u = str(p.get("url") or "")
            if u and u not in ("about:blank", "chrome://newtab/"):
                chosen = p
                break
        await self.attach_page(str(chosen["targetId"]))

    async def attach_page(self, target_id: str, *, auto_followed_from_idx: int | None = None) -> None:
        """Switch active CDP sessionId to target_id WITHOUT calling Target.activateTarget."""
        prev_sid = self.active_session_id
        att = await self.send(
            "Target.attachToTarget",
            {"targetId": target_id, "flatten": True},
            timeout=8.0,
        )
        sid = str(att.get("sessionId") or "")
        if not sid:
            raise const.HarnessError(f"Failed to attach to page target {target_id}.", "ATTACH_FAILED")

        self.active_target_id = target_id
        self.active_session_id = sid
        self.active_loader_id = ""
        self._target_to_session[target_id] = sid
        self._session_to_target[sid] = target_id
        self.auto_followed_from = auto_followed_from_idx
        self.inflight_requests.clear()
        self.open_dialogs.clear()
        self.invalidate_page_refs()
        self.shot_css_w = float(self.css_w)
        self.shot_css_h = float(self.css_h)
        self.img_crop_css, self.img_zoom, self.img_is_montage, self.img_enhance, self.img_grid = None, 1.0, False, None, None

        # Detach previous session ONLY after updating active_session_id and only when prev_sid != sid
        if prev_sid and prev_sid != sid:
            old_tid = self._session_to_target.pop(prev_sid, "")
            if old_tid and self._target_to_session.get(old_tid) == prev_sid:
                self._target_to_session.pop(old_tid, None)
            try:
                await self.send("Target.detachFromTarget", {"sessionId": prev_sid}, timeout=3.0)
            except Exception:
                pass

        tinfo = self.known_pages.get(target_id) or {}
        self.active_url = str(tinfo.get("url") or "")
        self.active_title = str(tinfo.get("title") or "")

        init_tasks = [
            self.send("Page.enable", session_id=sid, timeout=6.0),
            self.send("DOM.enable", session_id=sid, timeout=6.0),
            self.send(
                "Target.setAutoAttach",
                {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True},
                session_id=sid,
                timeout=6.0,
            ),
        ]
        if self.mode == "exclusive":
            init_tasks.append(self.send("Network.enable", {"maxPostDataSize": 0}, session_id=sid, timeout=6.0))
        await asyncio.gather(*init_tasks, return_exceptions=True)

        try:
            ft = await self.send("Page.getFrameTree", session_id=sid, timeout=5.0)
            frame = (ft.get("frameTree") or {}).get("frame") or {}
            if frame.get("url"):
                self.active_url = str(frame["url"])
            if frame.get("id"):
                self.active_loader_id = str(frame.get("loaderId") or "")
                self.main_frame_id = str(frame.get("id") or "")
                self.nav_load_pending = False
        except Exception:
            pass

    async def refresh_tab_list(self, *, timeout: float = 5.0) -> tuple[list[dict[str, Any]], int]:
        """Never report stale tab metadata as a successful read after a transport error."""
        res = await self.send("Target.getTargets", timeout=timeout)
        infos = res.get("targetInfos") if isinstance(res.get("targetInfos"), list) else []
        fresh_pages: dict[str, dict[str, Any]] = {}
        ordered: list[dict[str, Any]] = []
        for t in infos:
            if not isinstance(t, dict):
                continue
            tid = str(t.get("targetId") or "")
            ttype = str(t.get("type") or "")
            url = str(t.get("url") or "")
            if tid and ttype == "page" and not url.startswith("devtools://"):
                fresh_pages[tid] = t
                ordered.append(t)
        self.known_pages = fresh_pages
        if self.active_target_id and self.active_target_id not in fresh_pages:
            # A target can disappear before its destruction event reaches us.
            self.active_target_id = self.active_session_id = ""
            self._clear_active_document()
        active_idx = 1
        for idx, p in enumerate(ordered, start=1):
            if p.get("targetId") == self.active_target_id:
                active_idx = idx
                url = str(p.get("url") or self.active_url)
                if url.split("#", 1)[0] != self.active_url.split("#", 1)[0]:
                    self.invalidate_page_refs()
                self.active_url = url
                self.active_title = str(p.get("title", self.active_title) or "")
                break
        return ordered, active_idx

    async def ensure_active_page(self) -> None:
        """Ensure active_target_id and active_session_id refer to a live page target."""
        tabs, _ = await self.refresh_tab_list()
        if (
            self.active_target_id
            and self.active_session_id
            and self.active_target_id in self.known_pages
        ):
            return
        usable = [
            p
            for p in tabs
            if p.get("targetId")
            and not str(p.get("url") or "").startswith("devtools://")
            and "127.0.0.1:9300" not in str(p.get("url") or "")
        ]
        if not usable:
            usable = [p for p in tabs if p.get("targetId")]
        if usable:
            chosen = usable[0]
            for p in usable:
                u = str(p.get("url") or "")
                if u and u not in ("about:blank", "chrome://newtab/"):
                    chosen = p
                    break
            await self.attach_page(str(chosen["targetId"]))
            return
        if self.mode == "exclusive":
            created = await self.send("Target.createTarget", {"url": "about:blank"}, timeout=8.0)
            new_tid = str(created.get("targetId") or "")
            if new_tid:
                self.known_pages[new_tid] = {"targetId": new_tid, "type": "page", "url": "about:blank", "title": ""}
                await self.attach_page(new_tid)
                return
        raise const.HarnessError(f"No inspectable page targets found in workspace '{self.env_id}'.", "NO_PAGE_TARGET")

    async def check_and_follow_popup(self) -> bool:
        """If a click/Enter spawned a new page target, follow its sessionId without stealing X11 focus."""
        while self.new_popup_queue:
            new_tid = self.new_popup_queue.pop(0)
            if new_tid in self.known_pages and new_tid != self.active_target_id:
                _, prev_idx = await self.refresh_tab_list()
                if self.active_target_id:
                    self.opener_stack.append(self.active_target_id)
                await self.attach_page(new_tid, auto_followed_from_idx=prev_idx)
                return True
        return False

    def settle_mark(self) -> tuple[int, int, str]:
        """Snapshot local navigation state before dispatching an action."""
        return (self.nav_scheduled_seq, self.nav_commit_seq, self.active_target_id)

    def _nav_started_since(self, mark: tuple[int, int, str] | None) -> bool:
        if mark is None:
            return self.nav_load_pending or bool(self.new_popup_queue)
        s0, c0, t0 = mark
        return (self.nav_scheduled_seq != s0 or self.nav_commit_seq != c0
                or self.active_target_id != t0 or bool(self.new_popup_queue))

    def _nav_busy(self, now: float) -> bool:
        """True while a started navigation has not finished loading."""
        if self.nav_load_pending:
            return True
        # Scheduled but not committed yet: allow a bounded grace for commit.
        if self.nav_scheduled_mono and self.nav_scheduled_mono >= self.nav_committed_mono:
            elapsed = now - self.nav_scheduled_mono
            if elapsed < 0.50:
                return True
            return elapsed < 1.20 and bool(self.inflight_requests)
        return False

    async def micro_settle(
        self, *, base_wait_ms: int = 100, max_settle_ms: int = 2500, network_wait: bool = True,
        nav_window_ms: int = 0, nav_mark: tuple[int, int, str] | None = None,
    ) -> bool:
        """Event-driven micro-settle with popup follow and two bounded wait modes.

        nav_window_ms > 0: poll local event state for a bounded window (no CDP
        round trips unless a popup is queued). If a navigation started, wait
        until its load finishes (capped by max_settle_ms); otherwise return
        immediately, ignoring in-flight XHR/fetch and hanging requests.
        nav_window_ms == 0: network-quiet hold used for navigation actions.
        """
        start = time.monotonic()
        base_ms = max(80, min(500, base_wait_ms))
        deadline = start + (max(base_ms, min(5000, max_settle_ms)) / 1000.0)

        if nav_window_ms > 0:
            window_end = start + (max(base_ms, min(5000, nav_window_ms)) / 1000.0)
            followed = False
            while True:
                if self.new_popup_queue and await self.check_and_follow_popup():
                    followed = True
                    await asyncio.sleep(0.18)
                    return followed
                if self.open_dialogs or self._nav_started_since(nav_mark):
                    break
                if time.monotonic() >= window_end:
                    return followed
                await asyncio.sleep(0.02)
            if self.open_dialogs or not self._nav_started_since(nav_mark):
                return followed
            s0, c0, t0 = nav_mark if nav_mark is not None else (0, 0, "")
            while time.monotonic() < deadline:
                if self.new_popup_queue and await self.check_and_follow_popup():
                    followed = True
                if self.open_dialogs:
                    break
                now = time.monotonic()
                committed = (
                    (self.nav_commit_seq != c0 or self.active_target_id != t0)
                    if nav_mark is not None else self.nav_load_pending
                )
                if committed:
                    if not self.nav_load_pending:
                        break
                elif not self._nav_busy(now):
                    break
                await asyncio.sleep(0.025)
            return followed

        init_wait = base_ms / 1000.0
        await asyncio.sleep(init_wait)
        followed = await self.check_and_follow_popup()
        if followed:
            await asyncio.sleep(0.18)
        nav_started = (self._nav_started_since(nav_mark) if nav_mark is not None
                       else (self.last_nav_mono >= start - 0.05))
        had_activity = (
            (network_wait and (bool(self.inflight_requests) or self.last_net_activity_mono >= start - 0.05))
            or nav_started
            or followed
        )
        if not had_activity:
            return followed

        quiet_since: float | None = None
        while time.monotonic() < deadline:
            if await self.check_and_follow_popup():
                followed = True
                quiet_since = None
            if self.open_dialogs:
                break
            now = time.monotonic()
            if (not network_wait or not self.inflight_requests) and not self._nav_busy(now):
                if quiet_since is None:
                    quiet_since = now
                elif (now - quiet_since) >= 0.15:
                    break
            else:
                quiet_since = None
            await asyncio.sleep(0.05)

        return followed
