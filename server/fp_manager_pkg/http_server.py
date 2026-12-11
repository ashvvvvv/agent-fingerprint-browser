"""Asyncio stdlib HTTP server, route handlers, and daemon entrypoint."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import secrets
import signal
import time
import urllib.parse

from . import config as cfg
from . import singbox_relay
from . import ui_assets
from .manager import FingerprintManager


class AsyncHTTPServer:
    def __init__(self, mgr: FingerprintManager):
        self.mgr = mgr

    @staticmethod
    def _reason_phrase(status: int) -> str:
        return {
            200: "OK",
            201: "Created",
            302: "Found",
            400: "Bad Request",
            401: "Unauthorized",
            403: "Forbidden",
            404: "Not Found",
            405: "Method Not Allowed",
            409: "Conflict",
            423: "Locked",
            429: "Too Many Requests",
            431: "Request Header Fields Too Large",
            500: "Internal Server Error",
        }.get(status, "OK")

    @staticmethod
    def _extract_client_ip(headers: dict[str, str], writer: asyncio.StreamWriter) -> str:
        peer = writer.get_extra_info("peername")
        peer_ip = str(peer[0]) if isinstance(peer, (tuple, list)) and peer else ""
        trusted_proxy = False
        if peer_ip:
            try:
                ip_obj = ipaddress.ip_address(peer_ip)
                trusted_proxy = bool(ip_obj.is_loopback or ip_obj.is_private)
            except ValueError:
                trusted_proxy = False
        if trusted_proxy:
            xff = (headers.get("x-forwarded-for") or "").strip()
            if xff:
                # Reverse proxy appends real peer IP on the right; taking rightmost prevents client XFF spoofing
                parts = [p.strip() for p in xff.split(",") if p.strip()]
                if parts:
                    return parts[-1]
            xri = (headers.get("x-real-ip") or "").strip()
            if xri:
                return xri
        return peer_ip or "unknown"

    def _maybe_slide_cookie_headers(self, sess: dict | None, headers: dict[str, str]) -> list[tuple[str, str]]:
        if sess is None:
            return []
        now_mono = time.monotonic()
        last_ref = float(sess.get("cookie_refreshed_mono", 0.0))
        if now_mono - last_ref >= self.mgr.cookie_refresh_interval_sec:
            sess["cookie_refreshed_mono"] = now_mono
            return [("Set-Cookie", self._build_session_cookie(sess["sid"], headers, clear=False))]
        return []

    @staticmethod
    def _build_session_cookie(sid: str, headers: dict[str, str], *, clear: bool = False) -> str:
        xfp = (headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
        force_sec = os.environ.get("COOKIE_SECURE", "").strip().lower() in ("1", "true", "yes", "on")
        is_secure = (xfp == "https") or force_sec
        if clear:
            parts = [
                f"{cfg.ADMIN_SESSION_COOKIE}=",
                "HttpOnly",
                "SameSite=Strict",
                "Path=/",
                "Max-Age=0",
            ]
        else:
            parts = [
                f"{cfg.ADMIN_SESSION_COOKIE}={sid}",
                "HttpOnly",
                "SameSite=Strict",
                "Path=/",
                f"Max-Age={cfg.ADMIN_SESSION_TTL_SEC}",
            ]
        if is_secure:
            parts.append("Secure")
        return "; ".join(parts)

    def _find_session_from_headers(self, headers: dict[str, str], *, slide: bool = True) -> dict | None:
        raw_cookie = headers.get("cookie") or ""
        if not raw_cookie:
            return None
        for seg in raw_cookie.split(";"):
            k, eq, v = seg.strip().partition("=")
            if eq == "=" and k.strip() == cfg.ADMIN_SESSION_COOKIE:
                cand_sid = v.strip()
                sess = self.mgr.get_valid_admin_session(cand_sid, slide=slide)
                if sess is not None:
                    return sess
        return None

    def _require_admin(self, headers: dict[str, str], method: str) -> dict:
        sess = self._find_session_from_headers(headers, slide=True)
        if sess is None:
            raise cfg.UnauthorizedError("未登录或管理员会话已过期，请先登录", "UNAUTHORIZED")
        if method in ("POST", "PATCH", "PUT", "DELETE"):
            csrf_hdr = (headers.get("x-csrf-token") or "").strip()
            if not csrf_hdr or not secrets.compare_digest(csrf_hdr, sess["csrf_token"]):
                raise cfg.CSRFError("CSRF 令牌缺失或校验失败", "CSRF_INVALID")
        return sess

    def _require_internal(self, headers: dict[str, str]) -> None:
        tok = headers.get("x-internal-token")
        if not self.mgr.verify_internal_token(tok):
            raise cfg.UnauthorizedError("内部服务鉴权失败，缺少有效 X-Internal-Token", "UNAUTHORIZED")

    async def _send_json(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        data: dict,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        reason = self._reason_phrase(status)
        hdr_lines = [
            f"HTTP/1.1 {status} {reason}",
            "Content-Type: application/json; charset=utf-8",
            f"Content-Length: {len(body)}",
            "Cache-Control: no-store",
            "X-Content-Type-Options: nosniff",
        ]
        for hk, hv in (extra_headers or ()):
            hdr_lines.append(f"{hk}: {hv}")
        hdr_lines.append("Connection: close")
        hdr = ("\r\n".join(hdr_lines) + "\r\n\r\n").encode("latin-1")
        writer.write(hdr + body)
        await writer.drain()

    async def _send_text(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        ctype: str,
        text: str,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        body = text.encode("utf-8")
        reason = self._reason_phrase(status)
        hdr_lines = [
            f"HTTP/1.1 {status} {reason}",
            f"Content-Type: {ctype}",
            f"Content-Length: {len(body)}",
            "Cache-Control: no-store",
            "X-Content-Type-Options: nosniff",
        ]
        for hk, hv in (extra_headers or ()):
            hdr_lines.append(f"{hk}: {hv}")
        hdr_lines.append("Connection: close")
        hdr = ("\r\n".join(hdr_lines) + "\r\n\r\n").encode("latin-1")
        writer.write(hdr + body)
        await writer.drain()

    async def _send_redirect(
        self,
        writer: asyncio.StreamWriter,
        location: str,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        clean_loc = str(location or "/").replace("\r", "").replace("\n", "")
        safe_loc = urllib.parse.quote(clean_loc, safe="/?:@&=+$,;~-_.!*'()#%")
        hdr_lines = [
            "HTTP/1.1 302 Found",
            f"Location: {safe_loc}",
            "Content-Length: 0",
            "Cache-Control: no-store",
        ]
        for hk, hv in (extra_headers or ()):
            hdr_lines.append(f"{hk}: {hv}")
        hdr_lines.append("Connection: close")
        writer.write(("\r\n".join(hdr_lines) + "\r\n\r\n").encode("latin-1"))
        await writer.drain()

    @staticmethod
    def _safe_inline_json(obj: object) -> str:
        return ui_assets.safe_inline_json(obj)

    @classmethod
    def _render_web_ui(
        cls,
        sess: dict | None,
        initial_data: dict | None = None,
        *,
        has_safe_next: bool = False,
    ) -> str:
        return ui_assets.render_web_ui(
            sess,
            initial_data,
            has_safe_next=has_safe_next,
            template_html=ui_assets.WEB_UI_HTML,
        )

    @staticmethod
    def _parse_json_body(raw_body: bytes) -> dict:
        if not raw_body:
            return {}
        try:
            obj = json.loads(raw_body.decode("utf-8"))
        except Exception as exc:
            raise ValueError("请求体 JSON 格式无效") from exc
        if not isinstance(obj, dict):
            raise ValueError("请求体必须为 JSON 对象")
        return obj

    async def _handle_public_route(
        self,
        writer: asyncio.StreamWriter,
        method: str,
        path: str,
        parsed: urllib.parse.SplitResult,
        headers: dict[str, str],
        raw_body: bytes,
    ) -> bool:
        if method == "GET" and path in ("/", "/index.html"):
            sess = self._find_session_from_headers(headers, slide=True)
            qmap = urllib.parse.parse_qs(parsed.query)
            raw_next = (qmap.get("next") or [""])[0].strip()
            safe_next = cfg._sanitize_next_path(raw_next) if raw_next else ""
            is_external_next = bool(
                safe_next
                and safe_next != "/panel"
                and not safe_next.startswith("/panel/")
            )
            slide_hdrs = self._maybe_slide_cookie_headers(sess, headers)
            if sess is not None and is_external_next:
                await self._send_redirect(writer, safe_next, extra_headers=[("Vary", "Cookie")] + slide_hdrs)
                return True
            initial_data = None
            if sess is not None:
                try:
                    initial_data = await asyncio.wait_for(self.mgr.serialize_profiles(), timeout=1.5)
                except Exception:
                    initial_data = None
            page_html = self._render_web_ui(sess, initial_data, has_safe_next=is_external_next)
            await self._send_text(
                writer,
                200,
                "text/html; charset=utf-8",
                page_html,
                extra_headers=[("Pragma", "no-cache"), ("Vary", "Cookie")] + slide_hdrs,
            )
            return True

        if method == "GET" and path == "/fp-check":
            await self._send_text(
                writer,
                200,
                "text/html; charset=utf-8",
                ui_assets.FP_CHECK_HTML,
                extra_headers=[("X-Frame-Options", "SAMEORIGIN"), ("Referrer-Policy", "no-referrer")],
            )
            return True

        if method == "GET" and path in ("/favicon.svg", "/favicon.ico"):
            await self._send_text(writer, 200, "image/svg+xml; charset=utf-8", ui_assets.CONSOLE_FAVICON_SVG)
            return True

        if method == "GET" and path == "/api/health":
            await self._send_json(writer, 200, {"ok": True, "status": "healthy"})
            return True

        if method == "POST" and path == "/api/auth/login":
            client_key = self._extract_client_ip(headers, writer)
            retry_after = self.mgr.check_login_rate_limit(client_key)
            if retry_after > 0:
                raise cfg.RateLimitError(f"登录尝试过于频繁，请 {retry_after} 秒后重试", retry_after=retry_after)
            payload = self._parse_json_body(raw_body)
            pw_in = payload.get("password")
            if not isinstance(pw_in, str) or not await asyncio.to_thread(self.mgr.verify_admin_password, pw_in):
                self.mgr.record_login_failure(client_key)
                raise cfg.UnauthorizedError("管理员登录失败，凭据无效", "AUTH_FAILED")
            self.mgr.clear_login_failures(client_key)
            sess = self.mgr.create_admin_session()
            cookie_hdr = self._build_session_cookie(sess["sid"], headers, clear=False)
            await self._send_json(
                writer,
                200,
                {
                    "ok": True,
                    "authenticated": True,
                    "csrf_token": sess["csrf_token"],
                    "expires_in": cfg.ADMIN_SESSION_TTL_SEC,
                },
                extra_headers=[("Set-Cookie", cookie_hdr)],
            )
            return True

        if method == "GET" and path == "/auth/desktop-bootstrap":
            qmap = urllib.parse.parse_qs(parsed.query)
            tkt_in = (qmap.get("ticket") or [""])[0]
            sess = self.mgr.consume_desktop_ticket(tkt_in)
            if sess is None:
                raise cfg.UnauthorizedError("桌面登录票据无效或已过期", "TICKET_INVALID")
            cookie_hdr = self._build_session_cookie(sess["sid"], headers, clear=False)
            await self._send_redirect(writer, "/", extra_headers=[("Set-Cookie", cookie_hdr)])
            return True

        if method == "GET" and path == "/api/auth/verify":
            # Do NOT call _maybe_slide_cookie_headers here: Caddy forward_auth drops Set-Cookie
            # on 200 OK by default, which would poison cookie_refreshed_mono before /api/auth/session.
            sess = self._find_session_from_headers(headers, slide=True)
            if sess is not None:
                await self._send_json(writer, 200, {"ok": True})
                return True
            upgrade_hdr = (headers.get("upgrade") or "").strip().lower()
            is_ws = (
                upgrade_hdr == "websocket"
                or bool((headers.get("sec-websocket-key") or "").strip())
                or bool((headers.get("sec-websocket-version") or "").strip())
            )
            accept_hdr = (headers.get("accept") or "").lower()
            xf_method = (headers.get("x-forwarded-method") or "").strip().upper()
            xf_uri = (headers.get("x-forwarded-uri") or "").strip()
            qmap = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            if xf_uri and parsed.query == f"next={xf_uri}":
                raw_next = xf_uri
            elif "next" in qmap:
                raw_next = qmap["next"][0]
            else:
                raw_next = xf_uri
            target_path = urllib.parse.urlsplit(raw_next or "/").path
            is_ws_path = target_path == "/websockify" or target_path.startswith("/websockify/")
            is_html_nav = (
                not is_ws
                and not is_ws_path
                and ("text/html" in accept_hdr)
                and (not xf_method or xf_method in ("GET", "HEAD"))
            )
            if not is_html_nav:
                await self._send_json(
                    writer,
                    401,
                    {"ok": False, "error": "未登录或管理员会话已过期，请先登录", "error_code": "UNAUTHORIZED"},
                )
                return True
            safe_next = cfg._sanitize_next_path(raw_next)
            encoded_next = urllib.parse.quote(safe_next, safe="/")
            await self._send_redirect(writer, f"/panel/?next={encoded_next}")
            return True

        return False

    async def _handle_internal_route(
        self,
        writer: asyncio.StreamWriter,
        method: str,
        path: str,
        parsed: urllib.parse.SplitResult,
        headers: dict[str, str],
        raw_body: bytes,
    ) -> None:
        self._require_internal(headers)

        if method == "GET" and path == "/api/taskbar":
            run_cnt = sum(1 for rt in self.mgr.runtimes.values() if rt.proc.returncode is None)
            tot_cnt = len(self.mgr.state.get("profiles", []))
            pend_cnt = len(self.mgr.handoff_queue)
            tb_label = f" 浏览环境  {run_cnt}/{tot_cnt} "
            if pend_cnt > 0:
                tb_label = f" 浏览环境  {run_cnt}/{tot_cnt} · 待人工({pend_cnt}) "
            await self._send_text(writer, 200, "text/plain; charset=utf-8", tb_label)
        elif method == "GET" and path == "/api/internal/decor-state":
            await self._send_json(writer, 200, await self.mgr.serialize_decor_state())
        elif method == "POST" and path == "/api/internal/desktop-ticket":
            tkt = self.mgr.issue_desktop_ticket()
            accept_hdr = (headers.get("accept") or "").lower()
            if "application/json" in accept_hdr:
                await self._send_json(
                    writer, 200, {"ok": True, "ticket": tkt, "expires_in": int(cfg.DESKTOP_TICKET_TTL_SEC)}
                )
            else:
                await self._send_text(writer, 200, "text/plain; charset=utf-8", tkt)
        elif method == "POST" and path == "/api/internal/ws-sync":
            payload = self._parse_json_body(raw_body)
            await self._send_json(writer, 200, await self.mgr.sync_ws_presence(payload))
        elif method == "POST" and path == "/api/agent/authorize-cdp":
            payload = self._parse_json_body(raw_body)
            eid_in = payload.get("env_id") or None
            if eid_in is not None and (not isinstance(eid_in, str) or not cfg.ENV_ID_RE.fullmatch(eid_in)):
                raise ValueError("工作区 ID 格式无效")
            res = await self.mgr.agent_authorize_cdp(
                eid_in,
                payload.get("lease_id") or headers.get("x-lease-id") or None,
                write_intent=bool(payload.get("write_intent", False)),
            )
            await self._send_json(writer, 200, res)
        elif method == "POST" and path == "/api/agent/ws-acquire":
            payload = self._parse_json_body(raw_body)
            eid_in = payload.get("env_id") or None
            if eid_in is not None and (not isinstance(eid_in, str) or not cfg.ENV_ID_RE.fullmatch(eid_in)):
                raise ValueError("工作区 ID 格式无效")
            res = await self.mgr.agent_ws_acquire(
                eid_in,
                payload.get("lease_id") or headers.get("x-lease-id") or None,
                payload.get("conn_id") or None,
                payload.get("kind") or None,
            )
            await self._send_json(writer, 200, res)
        elif method == "POST" and path == "/api/agent/ws-release":
            payload = self._parse_json_body(raw_body)
            eid_raw = payload.get("env_id")
            if eid_raw not in (None, "") and (not isinstance(eid_raw, str) or not cfg.ENV_ID_RE.fullmatch(eid_raw)):
                raise ValueError("工作区 ID 格式无效")
            res = await self.mgr.agent_ws_release(
                str(eid_raw or ""),
                str(payload.get("conn_id") or ""),
            )
            await self._send_json(writer, 200, res)
        elif method == "GET" and path == "/api/agent/profiles":
            qmap = urllib.parse.parse_qs(parsed.query)
            tag_q = (qmap.get("tag") or qmap.get("tags") or [""])[0].strip() or None
            await self._send_json(writer, 200, await self.mgr.agent_list_profiles(tag_filter=tag_q))
        elif method == "POST" and path == "/api/agent/profiles/claim":
            payload = self._parse_json_body(raw_body)
            if headers.get("x-lease-id") and "lease_id" not in payload:
                payload["lease_id"] = headers["x-lease-id"]
            await self._send_json(
                writer,
                200,
                await self.mgr.agent_claim_profile(
                    None,
                    payload,
                    idempotency_key=headers.get("idempotency-key"),
                ),
            )
        elif path.startswith("/api/agent/profiles/"):
            raw_segs = path[len("/api/agent/profiles/") :].rstrip("/").split("/")
            if any(not s for s in raw_segs):
                await self._send_json(writer, 404, {"ok": False, "error": "路由不存在", "error_code": "NOT_FOUND"})
            else:
                rest = [urllib.parse.unquote(s) for s in raw_segs]
                if not cfg.ENV_ID_RE.fullmatch(rest[0]):
                    raise ValueError("工作区 ID 格式无效")
                if len(rest) == 1 and method == "GET":
                    await self._send_json(writer, 200, await self.mgr.agent_get_profile(rest[0]))
                elif len(rest) == 2 and method == "GET" and rest[1] == "wait-resume":
                    qmap = urllib.parse.parse_qs(parsed.query)
                    try:
                        seq_val = int((qmap.get("seq") or ["0"])[0] or 0)
                        tmo_val = float((qmap.get("timeout") or ["25"])[0] or 25.0)
                    except ValueError as exc:
                        raise ValueError("seq 或 timeout 参数格式无效") from exc
                    status_only = qmap.get("view") == ["status"]
                    await self._send_json(writer, 200, await self.mgr.agent_wait_resume(
                        rest[0], seq=seq_val, timeout_sec=tmo_val, status_only=status_only
                    ))
                elif len(rest) == 2 and method == "POST":
                    payload = self._parse_json_body(raw_body)
                    res = await self.mgr.agent_profile_action(
                        rest[0],
                        rest[1],
                        payload,
                        headers.get("x-lease-id"),
                        idempotency_key=headers.get("idempotency-key"),
                    )
                    await self._send_json(writer, 200, res)
                else:
                    await self._send_json(writer, 404, {"ok": False, "error": "路由不存在", "error_code": "NOT_FOUND"})
        else:
            await self._send_json(writer, 404, {"ok": False, "error": "路由不存在", "error_code": "NOT_FOUND"})

    async def _handle_admin_route(
        self,
        writer: asyncio.StreamWriter,
        method: str,
        path: str,
        headers: dict[str, str],
        raw_body: bytes,
    ) -> None:
        sess = self._require_admin(headers, method)

        if method == "GET" and path == "/api/auth/session":
            slide_hdrs = self._maybe_slide_cookie_headers(sess, headers)
            await self._send_json(
                writer,
                200,
                {
                    "ok": True,
                    "authenticated": True,
                    "csrf_token": sess["csrf_token"],
                },
                extra_headers=slide_hdrs or None,
            )
        elif method == "POST" and path == "/api/auth/logout":
            self.mgr.destroy_admin_session(sess["sid"])
            disconnected_vnc = await asyncio.to_thread(self.mgr.disconnect_active_vnc_sessions)
            clear_hdr = self._build_session_cookie("", headers, clear=True)
            await self._send_json(
                writer,
                200,
                {"ok": True, "disconnected_vnc": disconnected_vnc},
                extra_headers=[("Set-Cookie", clear_hdr)],
            )
        elif method == "POST" and path == "/api/auth/vnc-credential":
            vnc_pw = self.mgr.get_vnc_secret()
            if not vnc_pw:
                await self._send_json(
                    writer,
                    404,
                    {"ok": False, "error": "当前未启用 VNC 凭据分发", "error_code": "VNC_DISABLED"},
                )
            else:
                await self._send_json(
                    writer,
                    200,
                    {"ok": True, "password": vnc_pw},
                    extra_headers=[("Pragma", "no-cache")],
                )
        elif method == "GET" and path == "/api/handoffs":
            await self._send_json(writer, 200, await self.mgr.serialize_handoff_inbox())
        elif method == "GET" and path == "/api/profiles":
            slide_hdrs = self._maybe_slide_cookie_headers(sess, headers)
            await self._send_json(
                writer,
                200,
                await self.mgr.serialize_profiles(),
                extra_headers=slide_hdrs or None,
            )
        elif method == "POST" and path == "/api/profiles":
            payload = self._parse_json_body(raw_body)
            prof = await self.mgr.create_profile(payload)
            pub_prof = await self.mgr.serialize_profile(prof, self.mgr.state.get("agent_active_id") or "")
            await self._send_json(writer, 201, {"ok": True, "profile": pub_prof})
        elif method == "POST" and path == "/api/test-proxy":
            payload = self._parse_json_body(raw_body)
            target_proxy = str(payload.get("proxy") or "").strip()
            ref_eid = str(payload.get("env_id") or "").strip()
            if (not target_proxy or "://***" in target_proxy) and ref_eid:
                async with self.mgr.state_lock:
                    ref_prof = self.mgr.find_profile(ref_eid)
                    if not ref_prof:
                        raise KeyError(f"工作区 '{ref_eid}' 不存在")
                    target_proxy = str(ref_prof.get("proxy") or "").strip()
            res = await singbox_relay.test_proxy_connectivity(target_proxy)
            await self._send_json(writer, 200, res)
        elif method == "POST" and path == "/api/panel/open":
            ok = await self.mgr.open_panel_window()
            await self._send_json(writer, 200, {"ok": ok})
        elif path.startswith("/api/profiles/"):
            rest = [urllib.parse.unquote(s) for s in path[len("/api/profiles/") :].strip("/").split("/") if s]
            if len(rest) == 1 and method == "GET":
                async with self.mgr.state_lock:
                    prof_ref = self.mgr.find_profile(rest[0])
                    if not prof_ref:
                        raise KeyError(f"工作区 '{rest[0]}' 不存在")
                    prof = dict(prof_ref)
                    act_id = self.mgr.state.get("agent_active_id") or ""
                await self._send_json(writer, 200, await self.mgr.serialize_profile(prof, act_id, include_tabs=True))
            elif len(rest) == 1 and method in ("PATCH", "PUT"):
                payload = self._parse_json_body(raw_body)
                prof = await self.mgr.update_profile(rest[0], payload)
                pub_prof = await self.mgr.serialize_profile(prof, self.mgr.state.get("agent_active_id") or "")
                await self._send_json(writer, 200, {"ok": True, "profile": pub_prof})
            elif len(rest) == 1 and method == "DELETE":
                await self.mgr.delete_profile(rest[0])
                await self._send_json(writer, 200, {"ok": True})
            elif len(rest) == 2 and method == "POST":
                eid, action = rest
                if action == "start":
                    await self.mgr.start_profile(eid, focus_window=True)
                    await self._send_json(writer, 200, {"ok": True})
                elif action == "stop":
                    await self.mgr.stop_profile(eid)
                    await self._send_json(writer, 200, {"ok": True})
                elif action == "restart":
                    await self.mgr.restart_profile(eid)
                    await self._send_json(writer, 200, {"ok": True})
                elif action == "focus":
                    focused = await self.mgr.focus_profile_window(eid)
                    await self._send_json(writer, 200, {"ok": focused})
                elif action == "activate":
                    res = await self.mgr.activate_for_agent(eid, auto_start=True, allow_auto_grant=True)
                    await self._send_json(writer, 200, res)
                elif action == "resume":
                    payload = self._parse_json_body(raw_body) if raw_body else {}
                    occurrence = payload.get("handoff_id")
                    if occurrence is not None and (not isinstance(occurrence, str) or not occurrence):
                        raise ValueError("handoff_id 必须是非空字符串")
                    res = await self.mgr.admin_resume_profile(eid, expected_handoff_id=occurrence)
                    await self._send_json(writer, 200, res)
                elif action == "handoff":
                    payload = self._parse_json_body(raw_body)
                    res = await self.mgr.admin_handoff_profile(eid, payload)
                    await self._send_json(writer, 200, res)
                elif action == "force-release":
                    res = await self.mgr.admin_force_release(eid)
                    await self._send_json(writer, 200, res)
                elif action == "open-check":
                    res = await self.mgr.open_check_tab(eid)
                    await self._send_json(writer, 200, res)
                else:
                    await self._send_json(writer, 404, {"ok": False, "error": f"未知动作: {action}", "error_code": "NOT_FOUND"})
            else:
                await self._send_json(writer, 404, {"ok": False, "error": "路由不存在", "error_code": "NOT_FOUND"})
        else:
            await self._send_json(writer, 404, {"ok": False, "error": "路由不存在", "error_code": "NOT_FOUND"})

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = b""
            while b"\r\n\r\n" not in raw_head and len(raw_head) < 65536:
                chunk = await asyncio.wait_for(reader.read(4096), timeout=10.0)
                if not chunk:
                    return
                raw_head += chunk
            sep = raw_head.find(b"\r\n\r\n")
            if sep == -1:
                if len(raw_head) >= 65536:
                    await self._send_json(
                        writer,
                        431,
                        {"ok": False, "error": "Request Header Fields Too Large", "error_code": "HEADERS_TOO_LARGE"},
                    )
                else:
                    await self._send_json(
                        writer,
                        400,
                        {"ok": False, "error": "Malformed HTTP request", "error_code": "BAD_REQUEST"},
                    )
                return
            head_txt = raw_head[:sep].decode("latin-1")
            body_buf = raw_head[sep + 4 :]
            lines = head_txt.split("\r\n")
            parts = lines[0].split(" ", 2)
            if len(parts) < 2:
                return
            method, full_target = parts[0].upper(), parts[1]
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    kl = k.strip().lower()
                    vs = v.strip()
                    if kl == "cookie" and kl in headers:
                        headers[kl] = headers[kl] + "; " + vs
                    else:
                        headers[kl] = vs
            raw_clen = headers.get("content-length")
            if raw_clen is not None and raw_clen.strip() != "":
                try:
                    clen = int(raw_clen.strip())
                except ValueError:
                    await self._send_json(writer, 400, {"ok": False, "error": "Invalid Content-Length", "error_code": "BAD_REQUEST"})
                    return
            else:
                clen = 0
            if clen < 0 or clen > 1048576:
                await self._send_json(writer, 400, {"ok": False, "error": "Payload Too Large", "error_code": "BAD_REQUEST"})
                return
            while len(body_buf) < clen:
                chunk = await asyncio.wait_for(reader.read(min(16384, clen - len(body_buf))), timeout=10.0)
                if not chunk:
                    break
                body_buf += chunk
            raw_body = body_buf[:clen] if clen else b""
            parsed = urllib.parse.urlsplit(full_target)
            path = parsed.path

            # 1. Public Unauthenticated Endpoints (minimal attack surface, zero sensitive data)
            if await self._handle_public_route(writer, method, path, parsed, headers, raw_body):
                return

            # 2. Internal Service Endpoints (strictly require X-Internal-Token; never trust IP / XFF)
            if (
                path == "/api/taskbar"
                or path.startswith("/api/internal/")
                or path == "/api/internal"
                or path.startswith("/api/agent/")
                or path == "/api/agent"
            ):
                await self._handle_internal_route(writer, method, path, parsed, headers, raw_body)
                return

            # 3. Admin Console Endpoints (strictly require valid fp_admin_session Cookie + CSRF on writes)
            if path.startswith("/api/"):
                await self._handle_admin_route(writer, method, path, headers, raw_body)
                return

            await self._send_json(writer, 404, {"ok": False, "error": "Not Found", "error_code": "NOT_FOUND"})
        except cfg.UnauthorizedError as exc:
            await self._send_json(writer, 401, {"ok": False, "error": str(exc), "error_code": exc.error_code})
        except cfg.CSRFError as exc:
            await self._send_json(writer, 403, {"ok": False, "error": str(exc), "error_code": exc.error_code})
        except PermissionError as exc:
            await self._send_json(writer, 403, {"ok": False, "error": str(exc), "error_code": "FORBIDDEN"})
        except KeyError as exc:
            await self._send_json(writer, 404, {"ok": False, "error": str(exc).strip("'"), "error_code": "NOT_FOUND"})
        except ValueError as exc:
            await self._send_json(writer, 400, {"ok": False, "error": str(exc), "error_code": "BAD_REQUEST"})
        except cfg.ConflictError as exc:
            await self._send_json(writer, 409, {"ok": False, "error": str(exc), "error_code": exc.error_code, **exc.extra})
        except cfg.LockedError as exc:
            await self._send_json(writer, 423, {"ok": False, "error": str(exc), "error_code": exc.error_code, **exc.extra})
        except cfg.RateLimitError as exc:
            await self._send_json(
                writer,
                429,
                {"ok": False, "error": str(exc), "error_code": exc.error_code, "retry_after": exc.retry_after},
                extra_headers=[("Retry-After", str(exc.retry_after))],
            )
        except Exception as exc:
            cfg.log(f"HTTP 处理异常: {exc}")
            await self._send_json(writer, 500, {"ok": False, "error": str(exc)})
        finally:
            try:
                if not writer.is_closing():
                    writer.close()
            except Exception:
                pass


async def main() -> int:
    mgr = FingerprintManager()
    mgr.load_or_init_state()

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _on_signal(sig_name: str):
        cfg.log(f"捕获信号 {sig_name}")
        stop_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _on_signal, sig.name)
        except NotImplementedError:
            pass

    http_srv = AsyncHTTPServer(mgr)
    server = await asyncio.start_server(http_srv.handle, host=cfg.MANAGER_HOST, port=cfg.MANAGER_PORT, reuse_address=True)
    cfg.log(f"工作台 HTTP 服务已监听 {cfg.MANAGER_HOST}:{cfg.MANAGER_PORT}")
    decor_task = asyncio.create_task(mgr.run_decor_loop())

    for prof in mgr.state.get("profiles", []):
        if prof.get("auto_start"):
            try:
                await mgr.start_profile(prof["id"], focus_window=(prof["id"] == mgr.state.get("agent_active_id")))
            except Exception as exc:
                cfg.log(f"自动启动工作区 {prof['id']} 失败: {exc}")

    await stop_event.wait()
    decor_task.cancel()
    server.close()
    await server.wait_closed()
    await mgr.shutdown_all()
    return 0
