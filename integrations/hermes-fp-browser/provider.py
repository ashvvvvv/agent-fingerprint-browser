"""Hermes BrowserProvider implementation backed by agent-fingerprint-browser leases."""

from __future__ import annotations

import abc
import atexit
from dataclasses import dataclass
import logging
import threading
from typing import Any, Callable
import uuid

from .client import (
    FpGatewayClient,
    FpGatewayError,
    GatewayConfig,
    load_gateway_config_or_none,
    normalize_tags,
    read_scoped_env,
    redact_secrets,
    validate_env_id,
)

logger = logging.getLogger(__name__)

try:
    from agent.browser_provider import BrowserProvider as _BaseBrowserProvider  # type: ignore[import-not-found]
except ImportError:
    class _BaseBrowserProvider(abc.ABC):  # type: ignore[no-redef]
        """Standalone fallback matching Hermes Agent's BrowserProvider ABC."""

        @property
        @abc.abstractmethod
        def name(self) -> str: ...

        @property
        def display_name(self) -> str:
            return self.name

        def get_setup_schema(self) -> dict[str, Any]:
            return {"name": self.display_name, "badge": "", "tag": "", "env_vars": []}

        @abc.abstractmethod
        def is_available(self) -> bool: ...

        @abc.abstractmethod
        def create_session(self, task_id: str) -> dict[str, object]: ...

        @abc.abstractmethod
        def close_session(self, session_id: str) -> bool: ...

        @abc.abstractmethod
        def emergency_cleanup(self, session_id: str) -> None: ...


@dataclass
class WorkspacePin:
    env_id: str = ""
    tags: tuple[str, ...] = ()


@dataclass
class ActiveLeasedSession:
    session_id: str
    cache_key: str
    env_id: str
    lease_id: str
    ttl_sec: int
    cdp_url: str
    cfg: GatewayConfig
    paused_by_handoff: bool = False
    handoff_seq: int = 0


def parse_provider_session_id(session_id: str) -> tuple[str, str]:
    """Decode '<env_id>:<lease_id>' session identifier."""
    raw = str(session_id or "").strip()
    if ":" not in raw:
        return "", ""
    eid, lid = raw.split(":", 1)
    try:
        clean_eid = validate_env_id(eid)
    except ValueError:
        return "", ""
    return (clean_eid, lid.strip()) if lid.strip() else ("", "")


class FpBrowserProvider(_BaseBrowserProvider):
    """Pluggable Hermes BrowserProvider routing browser_exec & browser_vault onto fp-gateway workspaces."""

    PROVIDER_ID = "fp-browser"
    DISPLAY_LABEL = "Agent Fingerprint Browser (Self-Hosted)"
    MISSING_CONFIG_MSG = (
        "Agent Fingerprint Browser requires FP_BROWSER_CDP_URL (e.g. "
        "'https://cdp.example.com/<token>' or 'http://127.0.0.1:9224/<token>') in ~/.hermes/.env."
    )

    def __init__(
        self,
        *,
        env_reader: Callable[[str, str], str] = read_scoped_env,
        client_factory: Callable[[GatewayConfig], FpGatewayClient] = FpGatewayClient,
        heartbeat_interval_sec: float | None = None,
    ) -> None:
        self._env_reader = env_reader
        self._client_factory = client_factory
        self._heartbeat_override = heartbeat_interval_sec

        self._lock = threading.RLock()
        self._sessions_by_id: dict[str, ActiveLeasedSession] = {}
        self._session_by_key: dict[str, str] = {}
        self._pins: dict[str, WorkspacePin] = {}

        self._hb_stop = threading.Event()
        self._hb_thread: threading.Thread | None = None
        atexit.register(self.shutdown)

    @property
    def name(self) -> str:
        return self.PROVIDER_ID

    @property
    def display_name(self) -> str:
        return self.DISPLAY_LABEL

    def get_setup_schema(self) -> dict[str, Any]:
        return {
            "name": self.DISPLAY_LABEL,
            "badge": "self-hosted",
            "tag": "Multi-profile Apostate 155 stealth workspaces with per-env proxy & noVNC handoff",
            "env_vars": [
                {
                    "key": "FP_BROWSER_CDP_URL",
                    "prompt": "fp-gateway root URL including token (e.g. https://cdp.example.com/<token>)",
                },
                {
                    "key": "FP_BROWSER_TAGS",
                    "prompt": "Optional default workspace tag filter (comma-separated, leave blank for any free env)",
                },
            ],
        }

    def _load_config_or_none(self) -> GatewayConfig | None:
        return load_gateway_config_or_none(self._env_reader)

    def _require_config(self) -> GatewayConfig:
        cfg = self._load_config_or_none()
        if cfg is None:
            raise ValueError(self.MISSING_CONFIG_MSG)
        return cfg

    def is_available(self) -> bool:
        return self._load_config_or_none() is not None

    # ── Task / Named-Session Workspace Pinning ───────────────────────────────

    @staticmethod
    def _candidate_pin_keys(task_id: str, session_name: str = "") -> list[str]:
        keys: list[str] = []
        if session_name:
            keys.append(f"bu-named-{session_name}")
        if task_id:
            keys.append(task_id)
            base = task_id.split("@", 1)[0]
            if base and base not in keys:
                keys.append(base)
        keys.append("*")
        return keys

    def set_pin(self, *, task_id: str = "", session_name: str = "", env_id: str = "", tags: Any = None) -> WorkspacePin:
        clean_eid = validate_env_id(env_id, allow_empty=True)
        norm_tags = tuple(normalize_tags(tags))
        if not clean_eid and not norm_tags:
            raise ValueError("Specify 'env_id' (e.g. 'env-02') or non-empty 'tags' to pin a workspace.")
        key = f"bu-named-{session_name}" if session_name else (task_id or "*")
        pin = WorkspacePin(env_id=clean_eid, tags=norm_tags)
        stale_session_id = ""
        with self._lock:
            self._pins[key] = pin
            existing_sid = self._session_by_key.get(key)
            if existing_sid:
                cur = self._sessions_by_id.get(existing_sid)
                if cur and clean_eid and cur.env_id != clean_eid:
                    stale_session_id = existing_sid
        if stale_session_id:
            self._evict_hermes_cached_session(key, stale_session_id)
        return pin

    def clear_pin(self, *, task_id: str = "", session_name: str = "") -> bool:
        key = f"bu-named-{session_name}" if session_name else (task_id or "*")
        with self._lock:
            return self._pins.pop(key, None) is not None

    def get_effective_pin(self, cache_key: str, cfg: GatewayConfig) -> WorkspacePin:
        base_key = cache_key.split("@", 1)[0]
        with self._lock:
            for cand in (cache_key, base_key, "*"):
                if cand in self._pins:
                    return self._pins[cand]
        return WorkspacePin(env_id=cfg.default_env_id, tags=cfg.default_tags)

    def get_active_session_for_task(
        self,
        *,
        task_id: str = "",
        session_name: str = "",
        env_id: str = "",
    ) -> ActiveLeasedSession | None:
        clean_eid = validate_env_id(env_id, allow_empty=True) if env_id else ""
        with self._lock:
            if clean_eid:
                for rec in self._sessions_by_id.values():
                    if rec.env_id == clean_eid:
                        return rec
            for cand in self._candidate_pin_keys(task_id, session_name):
                sid = self._session_by_key.get(cand)
                if sid and sid in self._sessions_by_id:
                    return self._sessions_by_id[sid]
                for k, mapped_sid in self._session_by_key.items():
                    if k.split("@", 1)[0] == cand and mapped_sid in self._sessions_by_id:
                        return self._sessions_by_id[mapped_sid]
            if len(self._sessions_by_id) == 1:
                return next(iter(self._sessions_by_id.values()))
        return None

    def _evict_hermes_cached_session(self, cache_key: str, session_id: str) -> None:
        """Cleanly close an existing Hermes cached session when the user re-pins to another workspace."""
        try:
            from browser import session as _hermes_bs  # type: ignore[import-not-found]
            from tools import browser_use_cli as _hermes_bu  # type: ignore[import-not-found]
            with _hermes_bs._cleanup_lock:
                for k in list(_hermes_bs._active_sessions.keys()):
                    if k == cache_key or k.split("@", 1)[0] == cache_key:
                        _hermes_bs._active_sessions.pop(k, None)
            _hermes_bu.stop_harness_daemons()
        except Exception:
            pass
        self.close_session(session_id)

    # ── Background Lease Heartbeat ───────────────────────────────────────────

    def _ensure_heartbeat_locked(self) -> None:
        if self._hb_thread is not None and self._hb_thread.is_alive():
            return
        self._hb_stop.clear()
        t = threading.Thread(target=self._heartbeat_loop, name="fp-browser-lease-heartbeat", daemon=True)
        self._hb_thread = t
        t.start()

    def _heartbeat_loop(self) -> None:
        while not self._hb_stop.is_set():
            with self._lock:
                snapshots = list(self._sessions_by_id.values())
                if not snapshots:
                    return
                min_ttl = min(max(30, s.ttl_sec) for s in snapshots)
            wait_s = self._heartbeat_override if self._heartbeat_override is not None else max(12.0, min(45.0, min_ttl * 0.35))
            if self._hb_stop.wait(timeout=wait_s):
                return
            with self._lock:
                snapshots = [s for s in self._sessions_by_id.values() if not s.paused_by_handoff]
            for rec in snapshots:
                if self._hb_stop.is_set():
                    return
                try:
                    self._client_factory(rec.cfg).renew_lease(rec.env_id, rec.lease_id, ttl_sec=rec.ttl_sec)
                except FpGatewayError as ge:
                    if ge.status == 423 or ge.error_code == "ENV_HANDOFF_PENDING":
                        with self._lock:
                            rec.paused_by_handoff = True
                    elif ge.status in (404, 409) or ge.error_code == "LEASE_EXPIRED":
                        with self._lock:
                            self._sessions_by_id.pop(rec.session_id, None)
                            if self._session_by_key.get(rec.cache_key) == rec.session_id:
                                self._session_by_key.pop(rec.cache_key, None)
                except Exception as exc:
                    logger.debug("fp-browser lease renew transient warning (%s): %s", rec.env_id, redact_secrets(exc, rec.cfg))

    # ── Hermes BrowserProvider Lifecycle Trio ────────────────────────────────

    def create_session(self, task_id: str) -> dict[str, object]:
        cfg = self._require_config()
        client = self._client_factory(cfg)
        cache_key = str(task_id or "default")
        pin = self.get_effective_pin(cache_key, cfg)
        owner = f"hermes:{cache_key}"[:64]

        try:
            claimed = client.claim_workspace(
                env_id=pin.env_id,
                tags=pin.tags,
                owner=owner,
                purpose=f"Hermes task {cache_key}"[:160],
                ttl_sec=cfg.lease_ttl_sec,
            )
        except FpGatewayError as ge:
            raise RuntimeError(f"Failed to claim fingerprint workspace: {ge}") from None

        env_id = str(claimed.get("env_id") or (claimed.get("profile") or {}).get("id") or pin.env_id).strip()
        lease_obj = claimed.get("lease") if isinstance(claimed.get("lease"), dict) else {}
        lease_id = str(claimed.get("lease_id") or lease_obj.get("lease_id") or "").strip()
        if not env_id or not lease_id:
            raise RuntimeError("fp-gateway claim response did not include env_id and lease_id.")

        fallback_ws = str(claimed.get("cdp_ws_url") or "")
        try:
            cdp_ws_url = client.resolve_browser_ws_url(env_id, lease_id, fallback_ws_url=fallback_ws)
        except Exception as exc:
            try:
                client.release_lease(env_id, lease_id)
            except Exception:
                pass
            raise RuntimeError(f"Failed to resolve browser CDP WebSocket for '{env_id}': {redact_secrets(exc, cfg)}") from None

        session_id = f"{env_id}:{lease_id}"
        session_label = f"fp_{env_id}_{uuid.uuid4().hex[:6]}"
        rec = ActiveLeasedSession(
            session_id=session_id,
            cache_key=cache_key,
            env_id=env_id,
            lease_id=lease_id,
            ttl_sec=cfg.lease_ttl_sec,
            cdp_url=cdp_ws_url,
            cfg=cfg,
        )
        with self._lock:
            self._sessions_by_id[session_id] = rec
            self._session_by_key[cache_key] = session_id
            self._ensure_heartbeat_locked()

        prof = claimed.get("profile") if isinstance(claimed.get("profile"), dict) else {}
        return {
            "session_name": session_label,
            "bb_session_id": session_id,
            "cdp_url": cdp_ws_url,
            "features": {
                "apostate_stealth": True,
                "env_id": env_id,
                "tags": list(prof.get("tags") or pin.tags),
                "proxy_configured": bool(prof.get("proxy_configured", False)),
            },
        }

    def close_session(self, session_id: str) -> bool:
        env_id, lease_id = parse_provider_session_id(session_id)
        if not env_id or not lease_id:
            logger.warning("Invalid fp-browser session_id format on close: %r", session_id)
            return False

        with self._lock:
            rec = self._sessions_by_id.pop(session_id, None)
            for k, sid in list(self._session_by_key.items()):
                if sid == session_id:
                    self._session_by_key.pop(k, None)
            has_remaining = bool(self._sessions_by_id)
        if not has_remaining:
            self._hb_stop.set()

        cfg = rec.cfg if rec is not None else self._load_config_or_none()
        if cfg is None:
            logger.warning("Cannot release fp-browser lease for %s — missing gateway configuration", env_id)
            return False
        try:
            return self._client_factory(cfg).release_lease(env_id, lease_id, timeout=8.0)
        except FpGatewayError as ge:
            if ge.status in (404, 409) or ge.error_code == "LEASE_EXPIRED":
                return True
            logger.warning("Failed to release fp-browser workspace %s: %s", env_id, ge)
            return False
        except Exception as exc:
            logger.error("Unexpected error releasing fp-browser workspace %s: %s", env_id, redact_secrets(exc, cfg))
            return False

    def emergency_cleanup(self, session_id: str) -> None:
        env_id, lease_id = parse_provider_session_id(session_id)
        if not env_id or not lease_id:
            return
        with self._lock:
            rec = self._sessions_by_id.pop(session_id, None)
            for k, sid in list(self._session_by_key.items()):
                if sid == session_id:
                    self._session_by_key.pop(k, None)
            if not self._sessions_by_id:
                self._hb_stop.set()
        cfg = rec.cfg if rec is not None else self._load_config_or_none()
        if cfg is None:
            return
        try:
            self._client_factory(cfg).release_lease(env_id, lease_id, timeout=4.0)
        except Exception:
            pass

    def shutdown(self) -> None:
        """Stop heartbeat thread and best-effort release any remaining leases."""
        self._hb_stop.set()
        with self._lock:
            remaining = list(self._sessions_by_id.keys())
        for sid in remaining:
            self.emergency_cleanup(sid)
        t = self._hb_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)
