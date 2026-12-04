"""Admin session authentication, PBKDF2 verification, login rate limiting, desktop tickets, and VNC logout."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import secrets
import signal
import time

from . import config as cfg


class AdminAuthMixin:
    """Authentication and session management mixin for FingerprintManager."""

    def _init_auth_state(
        self,
        *,
        admin_password: str | None = None,
        internal_token: str | None = None,
        vnc_secret: str | None = None,
    ) -> None:
        self._explicit_admin_pw = admin_password
        self._pw_iterations = 150_000
        self._pw_salt = secrets.token_bytes(16)
        init_pw = admin_password if admin_password is not None else os.environ.get("ADMIN_PASSWORD", "")
        self._cached_pw_raw = init_pw
        self._admin_pw_enabled = bool(init_pw)
        self._pw_dk = hashlib.pbkdf2_hmac(
            "sha256",
            (init_pw or "fp-admin-disabled-placeholder").encode("utf-8"),
            self._pw_salt,
            self._pw_iterations,
        )

        self._explicit_internal_token = internal_token
        self.internal_token = cfg.load_or_init_internal_token(internal_token)
        self._vnc_secret = cfg.load_and_unlink_vnc_secret(vnc_secret)

        self.admin_sessions: dict[str, dict] = {}
        self.desktop_tickets: dict[str, dict] = {}
        self.cookie_refresh_interval_sec: float = float(cfg.ADMIN_COOKIE_REFRESH_INTERVAL_SEC)
        self.login_rl_window_sec: float = float(cfg.LOGIN_RL_WINDOW_SEC)
        self.login_rl_max_fails: int = int(cfg.LOGIN_RL_MAX_FAILS)
        self.login_rl_global_max_fails: int = int(cfg.LOGIN_RL_GLOBAL_MAX_FAILS)
        self._login_failures_by_key: dict[str, list[float]] = {}
        self._login_failures_global: list[float] = []

    def _refresh_admin_pw_cache_if_needed(self) -> None:
        if self._explicit_admin_pw is not None:
            return
        cur_pw = os.environ.get("ADMIN_PASSWORD", "")
        if cur_pw != self._cached_pw_raw:
            self._cached_pw_raw = cur_pw
            self._admin_pw_enabled = bool(cur_pw)
            self._pw_salt = secrets.token_bytes(16)
            self._pw_dk = hashlib.pbkdf2_hmac(
                "sha256",
                (cur_pw or "fp-admin-disabled-placeholder").encode("utf-8"),
                self._pw_salt,
                self._pw_iterations,
            )

    def verify_admin_password(self, candidate: str | None) -> bool:
        self._refresh_admin_pw_cache_if_needed()
        cand_str = candidate if isinstance(candidate, str) else ""
        cand_dk = hashlib.pbkdf2_hmac(
            "sha256",
            cand_str.encode("utf-8"),
            self._pw_salt,
            self._pw_iterations,
        )
        matched = secrets.compare_digest(cand_dk, self._pw_dk)
        return bool(self._admin_pw_enabled and cand_str and matched)

    def verify_internal_token(self, token: str | None) -> bool:
        expected = self.internal_token
        if self._explicit_internal_token is None:
            env_tok = os.environ.get("MANAGER_INTERNAL_TOKEN", "").strip()
            if env_tok:
                expected = env_tok
        cand = (token or "").strip()
        return bool(cand and expected and secrets.compare_digest(cand, expected))

    def get_vnc_secret(self) -> str:
        return self._vnc_secret

    def _sweep_auth_state(self, now_mono: float) -> None:
        for sid, sess in list(self.admin_sessions.items()):
            if now_mono >= sess["expires_mono"]:
                self.admin_sessions.pop(sid, None)
        for tkt, info in list(self.desktop_tickets.items()):
            if now_mono >= info["expires_mono"]:
                self.desktop_tickets.pop(tkt, None)

    def create_admin_session(self) -> dict:
        now_mono = time.monotonic()
        self._sweep_auth_state(now_mono)
        if len(self.admin_sessions) >= 256:
            oldest_sid = min(self.admin_sessions, key=lambda k: self.admin_sessions[k]["created_mono"])
            self.admin_sessions.pop(oldest_sid, None)
        sid = secrets.token_hex(32)
        csrf_token = secrets.token_hex(32)
        sess = {
            "sid": sid,
            "csrf_token": csrf_token,
            "created_mono": now_mono,
            "expires_mono": now_mono + cfg.ADMIN_SESSION_TTL_SEC,
            "cookie_refreshed_mono": now_mono,
            "created_at": cfg.utc_now_iso(),
        }
        self.admin_sessions[sid] = sess
        return sess

    def _prune_login_failures(self, now_mono: float) -> None:
        cutoff = now_mono - self.login_rl_window_sec
        self._login_failures_global = [t for t in self._login_failures_global if t > cutoff]
        for k in list(self._login_failures_by_key.keys()):
            kept = [t for t in self._login_failures_by_key[k] if t > cutoff]
            if kept:
                self._login_failures_by_key[k] = kept
            else:
                self._login_failures_by_key.pop(k, None)

    def check_login_rate_limit(self, client_key: str) -> int:
        now_mono = time.monotonic()
        self._prune_login_failures(now_mono)
        key = (client_key or "unknown").strip() or "unknown"
        per_key = self._login_failures_by_key.get(key, [])
        if len(per_key) >= self.login_rl_max_fails:
            oldest = per_key[0]
            return max(1, int(self.login_rl_window_sec - (now_mono - oldest)) + 1)
        if len(self._login_failures_global) >= self.login_rl_global_max_fails:
            oldest = self._login_failures_global[0]
            return max(1, int(self.login_rl_window_sec - (now_mono - oldest)) + 1)
        return 0

    def record_login_failure(self, client_key: str) -> None:
        now_mono = time.monotonic()
        self._prune_login_failures(now_mono)
        key = (client_key or "unknown").strip() or "unknown"
        if key not in self._login_failures_by_key and len(self._login_failures_by_key) >= cfg.LOGIN_RL_MAX_KEYS:
            oldest_k = min(self._login_failures_by_key, key=lambda k: self._login_failures_by_key[k][-1])
            self._login_failures_by_key.pop(oldest_k, None)
        self._login_failures_by_key.setdefault(key, []).append(now_mono)
        self._login_failures_global.append(now_mono)

    def clear_login_failures(self, client_key: str) -> None:
        key = (client_key or "unknown").strip() or "unknown"
        self._login_failures_by_key.pop(key, None)

    def disconnect_active_vnc_sessions(self) -> int:
        """Terminate forked websockify worker child processes on logout while keeping the master listener alive."""
        proc_root = Path("/proc")
        if not proc_root.is_dir():
            return 0
        ws_procs: dict[int, int] = {}
        try:
            for ent in proc_root.iterdir():
                if not ent.name.isdigit():
                    continue
                pid = int(ent.name)
                try:
                    cmd = (ent / "cmdline").read_bytes()
                    if b"websockify" not in cmd:
                        continue
                    stat_txt = (ent / "stat").read_text(encoding="utf-8", errors="replace")
                    rparen = stat_txt.rfind(")")
                    if rparen == -1:
                        continue
                    fields = stat_txt[rparen + 2 :].split()
                    if len(fields) < 2:
                        continue
                    ppid = int(fields[1])
                    ws_procs[pid] = ppid
                except Exception:
                    continue
        except Exception:
            return 0

        master_pids = {pid for pid, ppid in ws_procs.items() if ppid not in ws_procs}
        child_pids = [pid for pid, ppid in ws_procs.items() if ppid in master_pids and pid != os.getpid()]
        terminated = 0
        for cpid in child_pids:
            try:
                os.kill(cpid, signal.SIGTERM)
                terminated += 1
            except ProcessLookupError:
                pass
            except Exception:
                pass
        if terminated:
            cfg.log(f"退出登录已主动断开 {terminated} 个活跃 VNC/WebSocket 会话进程")
        return terminated

    def get_valid_admin_session(self, sid: str | None, *, slide: bool = True) -> dict | None:
        now_mono = time.monotonic()
        self._sweep_auth_state(now_mono)
        raw_sid = (sid or "").strip()
        if not raw_sid:
            return None
        sess = self.admin_sessions.get(raw_sid)
        if sess is None or not secrets.compare_digest(raw_sid, sess["sid"]):
            return None
        if now_mono >= sess["expires_mono"]:
            self.admin_sessions.pop(raw_sid, None)
            return None
        if slide:
            sess["expires_mono"] = now_mono + cfg.ADMIN_SESSION_TTL_SEC
        return sess

    def destroy_admin_session(self, sid: str | None) -> bool:
        raw_sid = (sid or "").strip()
        if not raw_sid:
            return False
        return self.admin_sessions.pop(raw_sid, None) is not None

    def issue_desktop_ticket(self) -> str:
        now_mono = time.monotonic()
        self._sweep_auth_state(now_mono)
        if len(self.desktop_tickets) >= 64:
            oldest_t = min(self.desktop_tickets, key=lambda k: self.desktop_tickets[k]["expires_mono"])
            self.desktop_tickets.pop(oldest_t, None)
        tkt = secrets.token_hex(24)
        self.desktop_tickets[tkt] = {
            "ticket": tkt,
            "expires_mono": now_mono + cfg.DESKTOP_TICKET_TTL_SEC,
        }
        return tkt

    def consume_desktop_ticket(self, ticket: str | None) -> dict | None:
        now_mono = time.monotonic()
        self._sweep_auth_state(now_mono)
        raw_t = (ticket or "").strip()
        if not raw_t:
            return None
        entry = self.desktop_tickets.pop(raw_t, None)
        if entry is None or not secrets.compare_digest(raw_t, entry["ticket"]):
            return None
        if now_mono >= entry["expires_mono"]:
            return None
        return self.create_admin_session()
