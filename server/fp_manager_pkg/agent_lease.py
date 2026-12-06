"""Agent lease arbitration, implicit WS connection slots, CDP authorization, and WS presence sync."""

from __future__ import annotations

import secrets
import time

from . import config as cfg


class AgentLeaseMixin:
    """Exclusive/readonly lease and implicit WS arbitration mixin for FingerprintManager."""

    def _init_lease_state(self) -> None:
        self.exclusive_leases: dict[str, dict] = {}
        self.readonly_leases: dict[str, dict[str, dict]] = {}
        self.implicit_ws_slots: dict[str, dict] = {}
        self.implicit_presence: dict[str, dict] = {}
        self.claim_idempotency: dict[tuple, dict] = {}
        self.state_epochs: dict[str, int] = {}
        self.ws_stats: dict[str, dict] = {}
        self.last_ws_boot_id: str = ""
        self.last_ws_seq: int = 0
        self.retired_ws_boot_ids: list[str] = []

    def _bump_epoch_locked(self, env_id: str) -> int:
        nxt = self.state_epochs.get(env_id, 0) + 1
        self.state_epochs[env_id] = nxt
        return nxt

    def _sweep_expired_locked(self, now_mono: float) -> None:
        for eid, ls in list(self.exclusive_leases.items()):
            if ls.get("paused_by_handoff"):
                if now_mono >= ls.get("handoff_max_expires_mono", now_mono + 1.0):
                    self.exclusive_leases.pop(eid, None)
            elif now_mono >= ls["expires_mono"]:
                self.exclusive_leases.pop(eid, None)

        for eid, ro_map in list(self.readonly_leases.items()):
            for lid, rls in list(ro_map.items()):
                if now_mono >= rls["expires_mono"]:
                    ro_map.pop(lid, None)
            if not ro_map:
                self.readonly_leases.pop(eid, None)

        for eid, slot in list(self.implicit_ws_slots.items()):
            phase = slot.get("phase", "active")
            if now_mono >= slot.get("expires_mono", 0.0):
                self.implicit_ws_slots.pop(eid, None)
            elif phase == "acquiring" and now_mono >= slot.get("deadline_mono", 0.0):
                self.implicit_ws_slots.pop(eid, None)
            elif phase == "handshaking" and now_mono >= slot.get("handshake_deadline_mono", 0.0):
                self.implicit_ws_slots.pop(eid, None)
            elif (
                phase == "active"
                and slot.get("missing_since_mono") is not None
                and (now_mono - slot["missing_since_mono"]) >= cfg.IMPLICIT_WS_MISSING_GRACE_SEC
            ):
                self.implicit_ws_slots.pop(eid, None)

        for eid, imp in list(self.implicit_presence.items()):
            if imp.get("active_ws", 0) <= 0 and now_mono >= imp.get("grace_until", 0.0):
                self.implicit_presence.pop(eid, None)

        for ikey, rec in list(self.claim_idempotency.items()):
            if now_mono >= rec["record_expires_mono"]:
                self.claim_idempotency.pop(ikey, None)

    def _has_active_agent_usage_locked(self, env_id: str, now_mono: float) -> tuple[bool, str]:
        if self.handoffs.get(env_id, {}).get("state") == "pending":
            return True, "handoff_pending"
        if env_id in self.exclusive_leases:
            return True, "exclusive_lease"
        if self.readonly_leases.get(env_id):
            return True, "readonly_lease"
        if env_id in self.implicit_ws_slots:
            return True, "implicit_ws"
        imp = self.implicit_presence.get(env_id)
        if imp and (imp.get("active_ws", 0) > 0 or now_mono < imp.get("grace_until", 0.0)):
            return True, "implicit_presence"
        return False, ""

    def _compute_availability_locked(self, env_id: str, now_mono: float) -> str:
        if self.handoffs.get(env_id, {}).get("state") == "pending":
            return "handoff_pending"
        if env_id in self.exclusive_leases:
            return "leased"
        if self.readonly_leases.get(env_id):
            return "verifying"
        if env_id in self.implicit_ws_slots:
            return "busy_implicit"
        imp = self.implicit_presence.get(env_id)
        if imp and (imp.get("active_ws", 0) > 0 or now_mono < imp.get("grace_until", 0.0)):
            return "busy_implicit"
        return "free"

    def _can_claim_locked(
        self,
        env_id: str,
        mode: str,
        now_mono: float,
        req_lid: str = "",
    ) -> tuple[bool, str, str, dict]:
        prof = self.find_profile(env_id)
        if not prof or not prof.get("agent_enabled", False):
            return (
                False,
                "forbidden",
                "FORBIDDEN",
                {"message": f"工作区 '{env_id}' 未授予 Agent 控制权限", "extra": {"env_id": env_id}},
            )
        if self.handoffs.get(env_id, {}).get("state") == "pending":
            return (
                False,
                "locked",
                "ENV_HANDOFF_PENDING",
                {
                    "message": f"工作区 '{env_id}' 正等待人工处理，禁止申领租约或截屏",
                    "extra": {"env_id": env_id, "handoff": self._public_handoff_locked(env_id)},
                },
            )
        avail = self._compute_availability_locked(env_id, now_mono)
        if mode == "exclusive":
            ex = self.exclusive_leases.get(env_id)
            if ex is not None:
                if req_lid and secrets.compare_digest(req_lid, ex["lease_id"]):
                    return (True, "renew_existing", "", {})
                return (
                    False,
                    "conflict",
                    "ENV_LEASED",
                    {
                        "message": f"工作区 '{env_id}' 已被 '{ex['owner']}' 独占锁定",
                        "extra": {"env_id": env_id, "lease": self._public_lease_locked(env_id, now_mono)},
                    },
                )
            if self.readonly_leases.get(env_id):
                return (
                    False,
                    "conflict",
                    "ENV_VERIFYING",
                    {
                        "message": f"工作区 '{env_id}' 正在执行只读巡检核验",
                        "extra": {"env_id": env_id},
                    },
                )
            if avail == "busy_implicit":
                return (
                    False,
                    "conflict",
                    "ENV_BUSY_IMPLICIT",
                    {
                        "message": f"工作区 '{env_id}' 存在单客户端直连活跃会话",
                        "extra": {"env_id": env_id},
                    },
                )
            return (True, "fresh", "", {})

        ro_map = self.readonly_leases.get(env_id) or {}
        if req_lid and req_lid in ro_map:
            return (True, "renew_existing", "", {})
        if len(ro_map) >= cfg.MAX_READONLY_LEASES_PER_ENV:
            return (
                False,
                "conflict",
                "TOO_MANY_READONLY_LEASES",
                {
                    "message": f"该工作区并发只读巡检连接已达上限 ({cfg.MAX_READONLY_LEASES_PER_ENV})",
                    "extra": {"env_id": env_id, "max_readonly": cfg.MAX_READONLY_LEASES_PER_ENV},
                },
            )
        return (True, "fresh", "", {})

    def _public_lease_locked(self, env_id: str, now_mono: float) -> dict | None:
        ls = self.exclusive_leases.get(env_id)
        if ls is None:
            ro_map = self.readonly_leases.get(env_id)
            if ro_map:
                ls = next(iter(ro_map.values()))
        if ls is None:
            return None
        if ls.get("paused_by_handoff"):
            rem = max(0, int(round(ls.get("handoff_max_expires_mono", now_mono) - now_mono)))
        else:
            rem = max(0, int(round(ls["expires_mono"] - now_mono)))
        lid = ls["lease_id"]
        return {
            "lease_id_hint": lid[:9] + "...",
            "owner": ls["owner"],
            "role": ls["role"],
            "mode": ls["mode"],
            "ttl_sec": ls["ttl_sec"],
            "purpose": ls.get("purpose", ""),
            "acquired_at": ls["acquired_at"],
            "expires_at": cfg.utc_offset_iso(rem),
            "expires_in_sec": rem,
            "paused_by_handoff": bool(ls.get("paused_by_handoff", False)),
        }

    def _purge_env_agent_state_locked(self, env_id: str, clear_handoff: bool = True) -> str | None:
        self._bump_epoch_locked(env_id)
        self.exclusive_leases.pop(env_id, None)
        self.readonly_leases.pop(env_id, None)
        self.implicit_ws_slots.pop(env_id, None)
        self.implicit_presence.pop(env_id, None)
        for ikey, rec in list(self.claim_idempotency.items()):
            if rec.get("env_id") == env_id:
                self.claim_idempotency.pop(ikey, None)
        next_focus_eid: str | None = None
        if clear_handoff:
            was_head = bool(self.handoff_queue and self.handoff_queue[0] == env_id)
            if env_id in self.handoff_queue:
                self.handoff_queue = [x for x in self.handoff_queue if x != env_id]
            h = self.handoffs.get(env_id)
            if h and h.get("state") == "pending":
                h["state"] = "none"
                h["reason"] = None
                h["reason_label"] = ""
                h["message"] = ""
                h["last_resolved_at"] = cfg.utc_now_iso()
            self._get_handoff_event(env_id).set()
            if was_head and self.handoff_queue:
                next_focus_eid = self.handoff_queue[0]
        return next_focus_eid

    def _require_agent_profile_locked(self, env_id: str) -> dict:
        prof = self.find_profile(env_id)
        if not prof:
            raise KeyError(f"工作区 '{env_id}' 不存在")
        if not prof.get("agent_enabled", False):
            raise PermissionError(f"工作区 '{env_id}' 未授予 Agent 控制权限")
        return prof

    async def activate_for_agent(
        self,
        env_id: str,
        auto_start: bool = True,
        allow_auto_grant: bool = False,
        req_lease_id: str | None = None,
    ) -> dict:
        req_lid = (req_lease_id or "").strip()
        async with self.state_lock:
            now_mono = time.monotonic()
            self._sweep_expired_locked(now_mono)
            prof = self.find_profile(env_id)
            if not prof:
                raise KeyError(f"工作区 '{env_id}' 不存在")
            if not prof.get("agent_enabled", False) and not allow_auto_grant:
                raise PermissionError(f"工作区 '{env_id}' 未开启 Agent 控制权限")
            if not allow_auto_grant and not prof.get("pool_eligible", True):
                raise PermissionError(f"工作区 '{env_id}' 已设为“仅点名使用”，不可设为无指定默认路由")
            if not allow_auto_grant:
                if self.handoffs.get(env_id, {}).get("state") == "pending":
                    raise cfg.LockedError(
                        f"工作区 '{env_id}' 正等待人工处理，无法切换为默认路由",
                        "ENV_HANDOFF_PENDING",
                        {"env_id": env_id},
                    )
                ex = self.exclusive_leases.get(env_id)
                ro_map = self.readonly_leases.get(env_id) or {}
                if req_lid:
                    if not (ex and secrets.compare_digest(req_lid, ex["lease_id"])):
                        if req_lid in ro_map:
                            raise cfg.LockedError(
                                f"工作区 '{env_id}' 只读巡检租约无权切换默认路由",
                                "READONLY_LEASE",
                                {"env_id": env_id},
                            )
                        raise cfg.LockedError("提供的租约已过期或无效，请重新申领", "LEASE_EXPIRED", {"env_id": env_id})
                else:
                    if ex is not None:
                        raise cfg.LockedError(
                            f"工作区 '{env_id}' 已被 '{ex['owner']}' 独占锁定",
                            "ENV_LEASED",
                            {"env_id": env_id, "owner": ex["owner"]},
                        )
                    if ro_map:
                        raise cfg.LockedError(f"工作区 '{env_id}' 正在执行只读巡检", "ENV_VERIFYING", {"env_id": env_id})
                    if (
                        env_id in self.implicit_ws_slots
                        or self._compute_availability_locked(env_id, now_mono) == "busy_implicit"
                    ):
                        raise cfg.LockedError(
                            f"工作区 '{env_id}' 存在活跃直连连接",
                            "ENV_BUSY_IMPLICIT",
                            {"env_id": env_id},
                        )
            snap_epoch = self.state_epochs.get(env_id, 0)

        if auto_start:
            await self.start_profile(env_id, focus_window=False, from_agent=(not allow_auto_grant))

        async with self.state_lock:
            now_after = time.monotonic()
            self._sweep_expired_locked(now_after)
            prof = self.find_profile(env_id)
            if not prof:
                raise KeyError(f"工作区 '{env_id}' 不存在")
            if allow_auto_grant:
                prof["agent_enabled"] = True
                prof["pool_eligible"] = True
            else:
                self._require_agent_profile_locked(env_id)
                if not prof.get("pool_eligible", True):
                    raise PermissionError(f"工作区 '{env_id}' 已设为“仅点名使用”，不可设为无指定默认路由")
                if self.handoffs.get(env_id, {}).get("state") == "pending":
                    raise cfg.LockedError(f"工作区 '{env_id}' 正等待人工处理", "ENV_HANDOFF_PENDING", {"env_id": env_id})
                ex_after = self.exclusive_leases.get(env_id)
                ro_after = self.readonly_leases.get(env_id) or {}
                if req_lid:
                    if not (ex_after and secrets.compare_digest(req_lid, ex_after["lease_id"])):
                        raise cfg.LockedError("提供的租约在切换期间已失效，请重新申领", "LEASE_EXPIRED", {"env_id": env_id})
                else:
                    if ex_after is not None:
                        raise cfg.LockedError(
                            f"工作区 '{env_id}' 已被 '{ex_after['owner']}' 独占锁定",
                            "ENV_LEASED",
                            {"env_id": env_id, "owner": ex_after["owner"]},
                        )
                    if ro_after:
                        raise cfg.LockedError(f"工作区 '{env_id}' 正在执行只读巡检", "ENV_VERIFYING", {"env_id": env_id})
                    if (
                        env_id in self.implicit_ws_slots
                        or self._compute_availability_locked(env_id, now_after) == "busy_implicit"
                    ):
                        raise cfg.LockedError(
                            f"工作区 '{env_id}' 存在活跃直连连接",
                            "ENV_BUSY_IMPLICIT",
                            {"env_id": env_id},
                        )
                    if self.state_epochs.get(env_id, 0) != snap_epoch:
                        raise cfg.LockedError(
                            f"工作区 '{env_id}' 状态已变更，请重试切换默认路由",
                            "ENV_LOCKED",
                            {"env_id": env_id},
                        )
            self.state["agent_active_id"] = env_id
            self.save_state_sync()
            prof_snap = dict(prof)

        return {
            "ok": True,
            "agent_active_id": env_id,
            "cdp_port": prof_snap["cdp_port"],
            "name": prof_snap["name"],
            "seed": prof_snap["seed"],
        }

    async def agent_authorize_cdp(
        self,
        env_id: str | None,
        req_lease_id: str | None = None,
        touch: bool = True,
        *,
        write_intent: bool = False,
    ) -> dict:
        req_lid = (req_lease_id or "").strip()
        async with self.state_lock:
            now_mono = time.monotonic()
            self._sweep_expired_locked(now_mono)
            if env_id:
                prof = self._require_agent_profile_locked(env_id)
                target_id = env_id
            else:
                if self._reconcile_agent_active():
                    self.save_state_sync()
                active_id = self.state.get("agent_active_id") or ""
                prof = self.find_profile(active_id) if active_id else None
                if not prof or not prof.get("agent_enabled", False) or not prof.get("pool_eligible", True):
                    has_explicit_only = any(
                        p.get("agent_enabled", False) and not p.get("pool_eligible", True)
                        for p in self.state.get("profiles", [])
                    )
                    if has_explicit_only:
                        raise PermissionError(
                            "当前没有开启“允许自动派号”的工作区（已授权环境均处于“仅点名使用”保护状态，请显式指定环境 ID）"
                        )
                    raise PermissionError("当前没有已授予 Agent 权限的浏览器工作区，请先在工作台开启权限")
                target_id = active_id

            if self.handoffs.get(target_id, {}).get("state") == "pending":
                raise cfg.LockedError(
                    f"工作区 '{target_id}' 正等待人工处理，已冻结一切 CDP 访问与截屏",
                    "ENV_HANDOFF_PENDING",
                    {"env_id": target_id, "handoff": self._public_handoff_locked(target_id)},
                )

            ex = self.exclusive_leases.get(target_id)
            ro_map = self.readonly_leases.get(target_id) or {}
            if req_lid:
                if ex and secrets.compare_digest(req_lid, ex["lease_id"]):
                    if touch and not ex.get("paused_by_handoff"):
                        ex["expires_mono"] = now_mono + ex["ttl_sec"]
                    effective_mode = "exclusive"
                elif req_lid in ro_map:
                    if write_intent:
                        raise PermissionError("只读巡检租约禁止执行 CDP 写操作")
                    if touch:
                        ro_map[req_lid]["expires_mono"] = now_mono + ro_map[req_lid]["ttl_sec"]
                    effective_mode = "readonly"
                else:
                    raise cfg.LockedError(
                        "提供的租约已过期或无效，请重新申领",
                        "LEASE_EXPIRED",
                        {"env_id": target_id},
                    )
            else:
                if ex is not None:
                    raise cfg.LockedError(
                        f"工作区 '{target_id}' 已被 '{ex['owner']}' 独占锁定，拒绝无租约访问",
                        "ENV_LEASED",
                        {"env_id": target_id, "owner": ex["owner"]},
                    )
                if ro_map:
                    raise cfg.LockedError(
                        f"工作区 '{target_id}' 正在执行只读巡检，拒绝无租约访问",
                        "ENV_VERIFYING",
                        {"env_id": target_id},
                    )
                if write_intent and target_id in self.implicit_ws_slots:
                    raise cfg.LockedError(
                        f"工作区 '{target_id}' 已有活跃的无租约直连连接，拒绝并发写入",
                        "ENV_BUSY_IMPLICIT",
                        {"env_id": target_id},
                    )
                effective_mode = "implicit"
            snap_epoch = self.state_epochs.get(target_id, 0)

        started = await self.start_profile(target_id, focus_window=False, from_agent=True)

        # Bug C: Mandatory post-cold-start re-validation under state_lock (TOCTOU guard)
        async with self.state_lock:
            now_after = time.monotonic()
            self._sweep_expired_locked(now_after)
            self._require_agent_profile_locked(target_id)
            if self.handoffs.get(target_id, {}).get("state") == "pending":
                raise cfg.LockedError(
                    f"工作区 '{target_id}' 正等待人工处理，已冻结一切 CDP 访问与截屏",
                    "ENV_HANDOFF_PENDING",
                    {"env_id": target_id, "handoff": self._public_handoff_locked(target_id)},
                )
            rt = self.runtimes.get(target_id)
            if not rt or rt.proc.returncode is not None:
                raise cfg.LockedError(f"工作区 '{target_id}' 已停止运行", "ENV_STOPPED", {"env_id": target_id})

            ex_after = self.exclusive_leases.get(target_id)
            ro_after = self.readonly_leases.get(target_id) or {}
            if req_lid:
                if effective_mode == "exclusive":
                    if (
                        not ex_after
                        or not secrets.compare_digest(req_lid, ex_after["lease_id"])
                        or ex_after.get("paused_by_handoff")
                    ):
                        raise cfg.LockedError("提供的租约已过期或已被释放，请重新申领", "LEASE_EXPIRED", {"env_id": target_id})
                    if touch:
                        ex_after["expires_mono"] = now_after + ex_after["ttl_sec"]
                else:
                    if req_lid not in ro_after:
                        raise cfg.LockedError("提供的只读租约已过期或已被释放，请重新申领", "LEASE_EXPIRED", {"env_id": target_id})
                    if write_intent:
                        raise PermissionError("只读巡检租约禁止执行 CDP 写操作")
                    if touch:
                        ro_after[req_lid]["expires_mono"] = now_after + ro_after[req_lid]["ttl_sec"]
            else:
                if ex_after is not None:
                    raise cfg.LockedError(
                        f"工作区 '{target_id}' 已被 '{ex_after['owner']}' 独占锁定，拒绝无租约访问",
                        "ENV_LEASED",
                        {"env_id": target_id, "owner": ex_after["owner"]},
                    )
                if ro_after:
                    raise cfg.LockedError(
                        f"工作区 '{target_id}' 正在执行只读巡检，拒绝无租约访问",
                        "ENV_VERIFYING",
                        {"env_id": target_id},
                    )
                if write_intent and target_id in self.implicit_ws_slots:
                    raise cfg.LockedError(
                        f"工作区 '{target_id}' 已有活跃的无租约直连连接，拒绝并发写入",
                        "ENV_BUSY_IMPLICIT",
                        {"env_id": target_id},
                    )
                if self.state_epochs.get(target_id, 0) != snap_epoch:
                    raise cfg.LockedError(f"工作区 '{target_id}' 状态已变更，请重试连接", "ENV_LOCKED", {"env_id": target_id})
            pid_out = rt.proc.pid

        return {
            "ok": True,
            "env_id": target_id,
            "cdp_port": started["cdp_port"],
            "pid": pid_out,
            "mode": effective_mode,
        }

    async def agent_ws_acquire(
        self,
        env_id: str | None,
        req_lease_id: str | None = None,
        conn_id: str | None = None,
        kind: str | None = None,
    ) -> dict:
        req_lid = (req_lease_id or "").strip()
        cid = (conn_id or "").strip() or ("ws_" + secrets.token_hex(10))
        norm_kind = "http_write" if str(kind or "").strip().lower() == "http_write" else "ws"
        reserved_implicit = False
        target_id = ""

        async with self.state_lock:
            now_mono = time.monotonic()
            self._sweep_expired_locked(now_mono)
            if env_id:
                self._require_agent_profile_locked(env_id)
                target_id = env_id
            else:
                if self._reconcile_agent_active():
                    self.save_state_sync()
                active_id = self.state.get("agent_active_id") or ""
                prof = self.find_profile(active_id) if active_id else None
                if not prof or not prof.get("agent_enabled", False) or not prof.get("pool_eligible", True):
                    has_explicit_only = any(
                        p.get("agent_enabled", False) and not p.get("pool_eligible", True)
                        for p in self.state.get("profiles", [])
                    )
                    if has_explicit_only:
                        raise PermissionError(
                            "当前没有开启“允许自动派号”的工作区（已授权环境均处于“仅点名使用”保护状态，请显式指定环境 ID）"
                        )
                    raise PermissionError("当前没有已授予 Agent 权限的浏览器工作区，请先在工作台开启权限")
                target_id = active_id

            if self.handoffs.get(target_id, {}).get("state") == "pending":
                raise cfg.LockedError(
                    f"工作区 '{target_id}' 正等待人工处理，已冻结一切 CDP 访问与截屏",
                    "ENV_HANDOFF_PENDING",
                    {"env_id": target_id, "handoff": self._public_handoff_locked(target_id)},
                )

            ex = self.exclusive_leases.get(target_id)
            ro_map = self.readonly_leases.get(target_id) or {}
            snap_epoch = self.state_epochs.get(target_id, 0)
            if req_lid:
                if ex and secrets.compare_digest(req_lid, ex["lease_id"]):
                    if not ex.get("paused_by_handoff"):
                        ex["expires_mono"] = now_mono + ex["ttl_sec"]
                    effective_mode = "exclusive"
                elif req_lid in ro_map:
                    if norm_kind == "http_write":
                        raise PermissionError("只读巡检租约禁止执行 CDP 写操作")
                    ro_map[req_lid]["expires_mono"] = now_mono + ro_map[req_lid]["ttl_sec"]
                    effective_mode = "readonly"
                else:
                    raise cfg.LockedError(
                        "提供的租约已过期或无效，请重新申领",
                        "LEASE_EXPIRED",
                        {"env_id": target_id},
                    )
            else:
                if ex is not None:
                    raise cfg.LockedError(
                        f"工作区 '{target_id}' 已被 '{ex['owner']}' 独占锁定，拒绝无租约访问",
                        "ENV_LEASED",
                        {"env_id": target_id, "owner": ex["owner"]},
                    )
                if ro_map:
                    raise cfg.LockedError(
                        f"工作区 '{target_id}' 正在执行只读巡检，拒绝无租约访问",
                        "ENV_VERIFYING",
                        {"env_id": target_id},
                    )
                existing_slot = self.implicit_ws_slots.get(target_id)
                if existing_slot is not None and existing_slot.get("conn_id") != cid:
                    raise cfg.LockedError(
                        f"工作区 '{target_id}' 已有活跃的无租约直连连接，拒绝并发写入",
                        "ENV_BUSY_IMPLICIT",
                        {"env_id": target_id},
                    )
                effective_mode = "implicit"
                acquire_deadline = now_mono + cfg.IMPLICIT_WS_ACQUIRE_TIMEOUT_SEC
                self.implicit_ws_slots[target_id] = {
                    "conn_id": cid,
                    "kind": norm_kind,
                    "phase": "acquiring",
                    "acquired_mono": now_mono,
                    "last_renew_mono": now_mono,
                    "last_seen_mono": None,
                    "missing_since_mono": None,
                    "acquired_at": cfg.utc_now_iso(),
                    "deadline_mono": acquire_deadline,
                    "handshake_deadline_mono": acquire_deadline + cfg.IMPLICIT_WS_HANDSHAKE_TIMEOUT_SEC,
                    "expires_mono": acquire_deadline,
                    "epoch": snap_epoch,
                }
                reserved_implicit = True

        try:
            started = await self.start_profile(target_id, focus_window=False, from_agent=True)
        except Exception:
            if reserved_implicit:
                async with self.state_lock:
                    cur_slot = self.implicit_ws_slots.get(target_id)
                    if cur_slot and cur_slot.get("conn_id") == cid:
                        self.implicit_ws_slots.pop(target_id, None)
            raise

        # Bug C: Mandatory post-cold-start re-validation under state_lock (with rollback)
        async with self.state_lock:
            now_after = time.monotonic()
            self._sweep_expired_locked(now_after)

            def _rollback_implicit() -> None:
                if reserved_implicit:
                    cur_s = self.implicit_ws_slots.get(target_id)
                    if cur_s and cur_s.get("conn_id") == cid:
                        self.implicit_ws_slots.pop(target_id, None)

            try:
                self._require_agent_profile_locked(target_id)
            except Exception:
                _rollback_implicit()
                raise

            if self.handoffs.get(target_id, {}).get("state") == "pending":
                _rollback_implicit()
                raise cfg.LockedError(
                    f"工作区 '{target_id}' 正等待人工处理，已冻结一切 CDP 访问与截屏",
                    "ENV_HANDOFF_PENDING",
                    {"env_id": target_id, "handoff": self._public_handoff_locked(target_id)},
                )

            rt = self.runtimes.get(target_id)
            if not rt or rt.proc.returncode is not None:
                _rollback_implicit()
                raise cfg.LockedError(f"工作区 '{target_id}' 已停止运行", "ENV_STOPPED", {"env_id": target_id})

            ex_after = self.exclusive_leases.get(target_id)
            ro_after = self.readonly_leases.get(target_id) or {}
            if req_lid:
                if effective_mode == "exclusive":
                    if (
                        not ex_after
                        or not secrets.compare_digest(req_lid, ex_after["lease_id"])
                        or ex_after.get("paused_by_handoff")
                    ):
                        raise cfg.LockedError("提供的租约已过期或已被释放，请重新申领", "LEASE_EXPIRED", {"env_id": target_id})
                    ex_after["expires_mono"] = now_after + ex_after["ttl_sec"]
                else:
                    if req_lid not in ro_after:
                        raise cfg.LockedError("提供的只读租约已过期或已被释放，请重新申领", "LEASE_EXPIRED", {"env_id": target_id})
                    ro_after[req_lid]["expires_mono"] = now_after + ro_after[req_lid]["ttl_sec"]
            else:
                cur_slot = self.implicit_ws_slots.get(target_id)
                if ex_after is not None:
                    _rollback_implicit()
                    raise cfg.LockedError(
                        f"工作区 '{target_id}' 已被 '{ex_after['owner']}' 独占锁定，拒绝无租约访问",
                        "ENV_LEASED",
                        {"env_id": target_id, "owner": ex_after["owner"]},
                    )
                if ro_after:
                    _rollback_implicit()
                    raise cfg.LockedError(
                        f"工作区 '{target_id}' 正在执行只读巡检，拒绝无租约访问",
                        "ENV_VERIFYING",
                        {"env_id": target_id},
                    )
                if not cur_slot or cur_slot.get("conn_id") != cid or self.state_epochs.get(target_id, 0) != snap_epoch:
                    _rollback_implicit()
                    raise cfg.LockedError(
                        f"工作区 '{target_id}' 隐式连接预约在冷启动期间已失效",
                        "ENV_LOCKED",
                        {"env_id": target_id},
                    )
                hs_window = (
                    cfg.IMPLICIT_WS_HTTP_WRITE_TIMEOUT_SEC
                    if norm_kind == "http_write"
                    else cfg.IMPLICIT_WS_HANDSHAKE_TIMEOUT_SEC
                )
                cur_slot["phase"] = "handshaking"
                cur_slot["handshake_deadline_mono"] = now_after + hs_window
                cur_slot["expires_mono"] = now_after + cfg.IMPLICIT_WS_TTL_SEC
                cur_slot["last_renew_mono"] = now_after
                cur_slot["missing_since_mono"] = None
            pid_out = rt.proc.pid

        return {
            "ok": True,
            "env_id": target_id,
            "conn_id": cid,
            "cdp_port": started["cdp_port"],
            "pid": pid_out,
            "mode": effective_mode,
        }

    async def agent_ws_release(self, env_id: str, conn_id: str) -> dict:
        eid = (env_id or "").strip()
        cid = (conn_id or "").strip()
        released = False
        async with self.state_lock:
            now_mono = time.monotonic()
            self._sweep_expired_locked(now_mono)
            cur_slot = self.implicit_ws_slots.get(eid)
            if cur_slot and cid and cur_slot.get("conn_id") == cid:
                self.implicit_ws_slots.pop(eid, None)
                self.implicit_presence.pop(eid, None)
                released = True
        return {"ok": True, "env_id": eid, "conn_id": cid, "released": released}

    async def agent_claim_profile(
        self,
        env_id: str | None,
        payload: dict,
        idempotency_key: str | None = None,
    ) -> dict:
        mode = str(payload.get("mode") or "exclusive").strip().lower()
        if mode not in ("exclusive", "readonly"):
            raise ValueError("mode 仅支持 exclusive 或 readonly")
        role = str(payload.get("role") or ("verifier" if mode == "readonly" else "worker")).strip().lower()[:24] or "worker"
        owner = str(payload.get("owner") or role).strip()[:48] or role
        purpose = str(payload.get("purpose") or "").strip()[:80]
        default_ttl = 60 if mode == "readonly" else 120
        raw_ttl = payload.get("ttl_sec")
        if raw_ttl in (None, ""):
            ttl_sec = default_ttl
        elif isinstance(raw_ttl, bool):
            raise ValueError("ttl_sec 必须为整数")
        else:
            try:
                ttl_sec = int(raw_ttl)
            except (TypeError, ValueError) as exc:
                raise ValueError("ttl_sec 必须为整数") from exc
        ttl_sec = max(15, min(1800, ttl_sec))
        req_lid = str(payload.get("lease_id") or "").strip()

        raw_idem = (idempotency_key or payload.get("request_id") or "").strip()
        idem_key = raw_idem[:128] if raw_idem else ""
        idem_tuple = (idem_key, env_id or "*", mode, owner) if idem_key else None

        created_fresh = False
        chosen_id = ""
        lease_obj: dict = {}

        async with self.state_lock:
            now_mono = time.monotonic()
            self._sweep_expired_locked(now_mono)

            # Bug E: Check short-lived claim idempotency table first
            if idem_tuple is not None and idem_tuple in self.claim_idempotency:
                prev_rec = self.claim_idempotency[idem_tuple]
                prev_eid = str(prev_rec.get("env_id") or "")
                prev_lid = str(prev_rec.get("lease_id") or "")
                prev_prof = self.find_profile(prev_eid)
                prev_valid = bool(
                    prev_prof
                    and prev_prof.get("agent_enabled", False)
                    and self.handoffs.get(prev_eid, {}).get("state") != "pending"
                )
                matched_ls: dict | None = None
                if prev_valid:
                    if mode == "exclusive":
                        ex_prev = self.exclusive_leases.get(prev_eid)
                        if ex_prev and ex_prev.get("lease_id") == prev_lid and not ex_prev.get("paused_by_handoff"):
                            matched_ls = ex_prev
                    else:
                        ro_prev = (self.readonly_leases.get(prev_eid) or {}).get(prev_lid)
                        if ro_prev:
                            matched_ls = ro_prev
                if matched_ls is not None:
                    matched_ls["ttl_sec"] = ttl_sec
                    matched_ls["expires_mono"] = now_mono + ttl_sec
                    prev_rec["record_expires_mono"] = now_mono + cfg.CLAIM_IDEMPOTENCY_TTL_SEC
                    chosen_id = prev_eid
                    lease_obj = matched_ls
                else:
                    self.claim_idempotency.pop(idem_tuple, None)

            if not chosen_id:
                if env_id:
                    self._require_agent_profile_locked(env_id)
                    ok, err_kind, err_code, err_info = self._can_claim_locked(env_id, mode, now_mono, req_lid=req_lid)
                    if not ok:
                        if err_kind == "locked":
                            raise cfg.LockedError(err_info["message"], err_code, err_info.get("extra"))
                        raise cfg.ConflictError(err_info["message"], err_code, err_info.get("extra"))

                    chosen_id = env_id
                    if err_kind == "renew_existing":
                        if mode == "exclusive":
                            ex = self.exclusive_leases[env_id]
                            ex["ttl_sec"] = ttl_sec
                            ex["expires_mono"] = now_mono + ttl_sec
                            if purpose:
                                ex["purpose"] = purpose
                            lease_obj = ex
                        else:
                            ro_ls = self.readonly_leases[env_id][req_lid]
                            ro_ls["ttl_sec"] = ttl_sec
                            ro_ls["expires_mono"] = now_mono + ttl_sec
                            lease_obj = ro_ls
                    else:
                        lid = "ls_" + secrets.token_hex(12)
                        lease_obj = {
                            "env_id": env_id,
                            "lease_id": lid,
                            "owner": owner,
                            "role": role,
                            "mode": mode,
                            "purpose": purpose,
                            "ttl_sec": ttl_sec,
                            "acquired_mono": now_mono,
                            "acquired_at": cfg.utc_now_iso(),
                            "expires_mono": now_mono + ttl_sec,
                            "paused_by_handoff": False,
                        }
                        if mode == "exclusive":
                            self.exclusive_leases[env_id] = lease_obj
                            self._bump_epoch_locked(env_id)
                        else:
                            self.readonly_leases.setdefault(env_id, {})[lid] = lease_obj
                        created_fresh = True
                else:
                    prefer_id = str(payload.get("prefer_id") or "").strip()
                    raw_excl = payload.get("exclude_ids") or []
                    excl_set = {str(x).strip() for x in raw_excl} if isinstance(raw_excl, list) else set()
                    req_plat = str(payload.get("platform") or "").strip().lower()
                    raw_req_tags = payload.get("tags") if "tags" in payload else payload.get("tag")
                    req_tags_low = {t.lower() for t in cfg.normalize_tags(raw_req_tags)} if raw_req_tags else set()

                    auth_profs = [
                        p
                        for p in self.state.get("profiles", [])
                        if p.get("agent_enabled", False)
                        and p.get("pool_eligible", True)
                        and p["id"] not in excl_set
                        and (not req_plat or p.get("platform") == req_plat)
                        and (
                            not req_tags_low
                            or req_tags_low.issubset({t.lower() for t in cfg.normalize_tags(p.get("tags"))})
                        )
                    ]
                    if not auth_profs:
                        has_explicit_only = any(
                            p.get("agent_enabled", False) and not p.get("pool_eligible", True)
                            for p in self.state.get("profiles", [])
                        )
                        if has_explicit_only and not req_tags_low and not req_plat:
                            raise PermissionError(
                                "当前没有允许自动派号的工作区（已授权环境均处于“仅点名使用”保护状态，请显式指定 env_id）"
                            )
                        raise PermissionError("当前没有符合条件且已授予 Agent 权限的工作区")

                    def _sort_key(p: dict) -> tuple[int, int]:
                        is_pref = 0 if (prefer_id and p["id"] == prefer_id) else 1
                        rt_c = self.runtimes.get(p["id"])
                        is_run = 0 if (rt_c and rt_c.proc.returncode is None) else 1
                        return (is_pref, is_run)

                    auth_profs.sort(key=_sort_key)
                    last_code = "NO_FREE_ENV"
                    for p in auth_profs:
                        cand_id = p["id"]
                        ok, _ekind, ecode, _einfo = self._can_claim_locked(cand_id, mode, now_mono, req_lid="")
                        if ok:
                            chosen_id = cand_id
                            break
                        if ecode == "TOO_MANY_READONLY_LEASES":
                            last_code = ecode

                    if not chosen_id:
                        msg = (
                            f"所有已授权工作区的并发只读巡检均已达上限 ({cfg.MAX_READONLY_LEASES_PER_ENV})"
                            if last_code == "TOO_MANY_READONLY_LEASES"
                            else "当前所有已授权工作区均在忙碌或等待人工处理"
                        )
                        raise cfg.ConflictError(msg, last_code, {})

                    lid = "ls_" + secrets.token_hex(12)
                    lease_obj = {
                        "env_id": chosen_id,
                        "lease_id": lid,
                        "owner": owner,
                        "role": role,
                        "mode": mode,
                        "purpose": purpose,
                        "ttl_sec": ttl_sec,
                        "acquired_mono": now_mono,
                        "acquired_at": cfg.utc_now_iso(),
                        "expires_mono": now_mono + ttl_sec,
                        "paused_by_handoff": False,
                    }
                    if mode == "exclusive":
                        self.exclusive_leases[chosen_id] = lease_obj
                        self._bump_epoch_locked(chosen_id)
                    else:
                        self.readonly_leases.setdefault(chosen_id, {})[lid] = lease_obj
                    created_fresh = True

                if idem_tuple is not None:
                    self.claim_idempotency[idem_tuple] = {
                        "env_id": chosen_id,
                        "lease_id": lease_obj["lease_id"],
                        "mode": mode,
                        "record_expires_mono": now_mono + cfg.CLAIM_IDEMPOTENCY_TTL_SEC,
                    }

        def _rollback_claim_locked() -> None:
            if created_fresh:
                if mode == "exclusive" and self.exclusive_leases.get(chosen_id) is lease_obj:
                    self.exclusive_leases.pop(chosen_id, None)
                elif mode == "readonly":
                    rmap = self.readonly_leases.get(chosen_id)
                    if rmap:
                        rmap.pop(lease_obj["lease_id"], None)
                        if not rmap:
                            self.readonly_leases.pop(chosen_id, None)
            if idem_tuple is not None:
                rec = self.claim_idempotency.get(idem_tuple)
                if rec and rec.get("lease_id") == lease_obj.get("lease_id"):
                    self.claim_idempotency.pop(idem_tuple, None)

        try:
            await self.start_profile(chosen_id, focus_window=False, from_agent=True)
        except Exception:
            async with self.state_lock:
                _rollback_claim_locked()
            raise

        # Bug C: Mandatory post-cold-start re-validation under state_lock (with rollback)
        async with self.state_lock:
            now_after = time.monotonic()
            self._sweep_expired_locked(now_after)
            try:
                target_prof = dict(self._require_agent_profile_locked(chosen_id))
                if not env_id and not target_prof.get("pool_eligible", True):
                    raise PermissionError(f"工作区 '{chosen_id}' 已切换为“仅点名使用”，取消自动派号")
            except Exception:
                _rollback_claim_locked()
                raise

            if self.handoffs.get(chosen_id, {}).get("state") == "pending":
                _rollback_claim_locked()
                raise cfg.LockedError(
                    f"工作区 '{chosen_id}' 正等待人工处理，禁止申领租约或截屏",
                    "ENV_HANDOFF_PENDING",
                    {"env_id": chosen_id, "handoff": self._public_handoff_locked(chosen_id)},
                )

            rt_after = self.runtimes.get(chosen_id)
            if not rt_after or rt_after.proc.returncode is not None:
                _rollback_claim_locked()
                raise cfg.LockedError(f"工作区 '{chosen_id}' 已停止运行", "ENV_STOPPED", {"env_id": chosen_id})

            if mode == "exclusive":
                if self.exclusive_leases.get(chosen_id) is not lease_obj or lease_obj.get("paused_by_handoff"):
                    _rollback_claim_locked()
                    raise cfg.LockedError("租约在启动期间已被释放或抢占，请重新申领", "LEASE_EXPIRED", {"env_id": chosen_id})
            else:
                ro_after = self.readonly_leases.get(chosen_id) or {}
                if lease_obj["lease_id"] not in ro_after:
                    _rollback_claim_locked()
                    raise cfg.LockedError("只读租约在启动期间已被释放，请重新申领", "LEASE_EXPIRED", {"env_id": chosen_id})

            lease_obj["expires_mono"] = now_after + ttl_sec
            active_id = self.state.get("agent_active_id") or ""

        rem_sec = max(0, int(round(lease_obj["expires_mono"] - time.monotonic())))
        prof_out = await self.serialize_profile(target_prof, active_id, include_tabs=True)
        return {
            "ok": True,
            "env_id": chosen_id,
            "lease_id": lease_obj["lease_id"],
            "owner": lease_obj["owner"],
            "role": lease_obj["role"],
            "mode": lease_obj["mode"],
            "ttl_sec": lease_obj["ttl_sec"],
            "acquired_at": lease_obj["acquired_at"],
            "expires_at": cfg.utc_offset_iso(rem_sec),
            "expires_in_sec": rem_sec,
            "profile": prof_out,
        }

    async def agent_renew_lease(self, env_id: str, payload: dict) -> dict:
        req_lid = str(payload.get("lease_id") or "").strip()
        async with self.state_lock:
            now_mono = time.monotonic()
            self._sweep_expired_locked(now_mono)
            prof = dict(self._require_agent_profile_locked(env_id))
            if not req_lid:
                raise ValueError("缺少 lease_id 参数")
            if self.handoffs.get(env_id, {}).get("state") == "pending":
                ex = self.exclusive_leases.get(env_id)
                if ex and secrets.compare_digest(req_lid, ex["lease_id"]):
                    return {
                        "ok": True,
                        "env_id": env_id,
                        "lease_id": ex["lease_id"],
                        "mode": ex["mode"],
                        "ttl_sec": ex["ttl_sec"],
                        "paused_by_handoff": True,
                        "expires_in_sec": max(0, int(round(ex.get("handoff_max_expires_mono", now_mono) - now_mono))),
                    }
                raise cfg.LockedError("工作区正等待人工处理", "ENV_HANDOFF_PENDING", {"env_id": env_id})

            target_ls = None
            ex = self.exclusive_leases.get(env_id)
            ro_map = self.readonly_leases.get(env_id) or {}
            if ex and secrets.compare_digest(req_lid, ex["lease_id"]):
                target_ls = ex
            elif req_lid in ro_map:
                target_ls = ro_map[req_lid]
            if target_ls is None:
                raise cfg.LockedError("租约不存在或已过期，请重新申领", "LEASE_EXPIRED", {"env_id": env_id})

            if payload.get("ttl_sec") is not None:
                raw_ttl = payload["ttl_sec"]
                if isinstance(raw_ttl, bool):
                    raise ValueError("ttl_sec 必须为整数")
                try:
                    ttl_int = int(raw_ttl)
                except (TypeError, ValueError) as exc:
                    raise ValueError("ttl_sec 必须为整数") from exc
                target_ls["ttl_sec"] = max(15, min(1800, ttl_int))
            target_ls["expires_mono"] = now_mono + target_ls["ttl_sec"]
            rem_sec = target_ls["ttl_sec"]
            active_id = self.state.get("agent_active_id") or ""

        prof_out = await self.serialize_profile(prof, active_id, include_tabs=False)
        return {
            "ok": True,
            "env_id": env_id,
            "lease_id": target_ls["lease_id"],
            "owner": target_ls["owner"],
            "mode": target_ls["mode"],
            "ttl_sec": target_ls["ttl_sec"],
            "expires_at": cfg.utc_offset_iso(rem_sec),
            "expires_in_sec": rem_sec,
            "profile": prof_out,
        }

    async def agent_release_lease(self, env_id: str, payload: dict) -> dict:
        req_lid = str(payload.get("lease_id") or "").strip()
        async with self.state_lock:
            now_mono = time.monotonic()
            self._sweep_expired_locked(now_mono)
            self._require_agent_profile_locked(env_id)
            if not req_lid:
                raise ValueError("缺少 lease_id 参数")

            ex = self.exclusive_leases.get(env_id)
            ro_map = self.readonly_leases.get(env_id) or {}
            released = False
            if ex and secrets.compare_digest(req_lid, ex["lease_id"]):
                self.exclusive_leases.pop(env_id, None)
                released = True
            elif req_lid in ro_map:
                ro_map.pop(req_lid, None)
                if not ro_map:
                    self.readonly_leases.pop(env_id, None)
                released = True
            elif ex is not None:
                raise PermissionError("lease_id 不匹配，无权释放其他 Agent 持有的独占租约")

            if released:
                for ikey, rec in list(self.claim_idempotency.items()):
                    if rec.get("env_id") == env_id and rec.get("lease_id") == req_lid:
                        self.claim_idempotency.pop(ikey, None)

            return {"ok": True, "env_id": env_id, "released": released}

    async def sync_ws_presence(self, payload: dict | list | None = None) -> dict:
        boot_id = str(payload.get("boot_id") or "").strip() if isinstance(payload, dict) else ""
        raw_seq = payload.get("seq") if isinstance(payload, dict) else None
        seq_val = int(raw_seq) if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else None
        conn_in = payload.get("connections") if isinstance(payload, dict) else {}
        if not isinstance(conn_in, dict):
            conn_in = {}
        now_mono = time.monotonic()
        now_iso = cfg.utc_now_iso()
        directives: dict[str, dict] = {}

        async with self.state_lock:
            if boot_id and seq_val is not None:
                if boot_id in self.retired_ws_boot_ids:
                    return {"ok": True, "ignored_stale": True, "directives": {}}
                if boot_id != self.last_ws_boot_id:
                    if seq_val <= 0:
                        return {"ok": True, "ignored_stale": True, "directives": {}}
                    if self.last_ws_boot_id:
                        self.retired_ws_boot_ids.append(self.last_ws_boot_id)
                        if len(self.retired_ws_boot_ids) > 64:
                            self.retired_ws_boot_ids = self.retired_ws_boot_ids[-64:]
                    self.last_ws_boot_id = boot_id
                    self.last_ws_seq = seq_val
                elif seq_val <= self.last_ws_seq:
                    return {"ok": True, "ignored_stale": True, "directives": {}}
                else:
                    self.last_ws_seq = seq_val

            self._sweep_expired_locked(now_mono)
            seen_eids = set(conn_in.keys())

            for eid in list(self.ws_stats.keys()):
                if eid not in seen_eids:
                    self.ws_stats.pop(eid, None)
            for eid, imp in list(self.implicit_presence.items()):
                if eid not in seen_eids and imp.get("active_ws", 0) > 0:
                    imp["active_ws"] = 0
                    imp["grace_until"] = now_mono + 3.0
            for eid, slot in list(self.implicit_ws_slots.items()):
                if eid not in seen_eids:
                    phase = slot.get("phase", "active")
                    if phase in ("acquiring", "handshaking"):
                        continue
                    if slot.get("missing_since_mono") is None:
                        slot["missing_since_mono"] = now_mono
                    if (now_mono - slot["missing_since_mono"]) >= cfg.IMPLICIT_WS_MISSING_GRACE_SEC:
                        self.implicit_ws_slots.pop(eid, None)

            for eid, info in conn_in.items():
                if not isinstance(info, dict):
                    continue
                act_ws = int(info.get("active_ws") or 0)
                ro_ws = int(info.get("readonly_ws") or 0)
                imp_ws = int(info.get("implicit_ws") or 0)
                imp_cids = [str(x) for x in (info.get("implicit_conn_ids") or []) if x]
                touch_lids = info.get("touch_lease_ids") or []

                prev_stat = self.ws_stats.get(eid) or {}
                self.ws_stats[eid] = {
                    "active_ws": act_ws,
                    "readonly_ws": ro_ws,
                    "last_activity_at": now_iso if act_ws > 0 else prev_stat.get("last_activity_at"),
                }

                cur_slot = self.implicit_ws_slots.get(eid)
                slot_matched = False
                if cur_slot is not None:
                    if cur_slot["conn_id"] in imp_cids:
                        slot_matched = True
                        cur_slot["phase"] = "active"
                        cur_slot["last_seen_mono"] = now_mono
                        cur_slot["last_renew_mono"] = now_mono
                        cur_slot["missing_since_mono"] = None
                        cur_slot["expires_mono"] = now_mono + cfg.IMPLICIT_WS_TTL_SEC
                    else:
                        phase = cur_slot.get("phase", "active")
                        if phase not in ("acquiring", "handshaking"):
                            if cur_slot.get("missing_since_mono") is None:
                                cur_slot["missing_since_mono"] = now_mono
                            if (now_mono - cur_slot["missing_since_mono"]) >= cfg.IMPLICIT_WS_MISSING_GRACE_SEC:
                                self.implicit_ws_slots.pop(eid, None)
                                cur_slot = None

                if imp_ws > 0 and slot_matched:
                    self.implicit_presence[eid] = {
                        "active_ws": imp_ws,
                        "grace_until": now_mono + 3.0,
                        "last_activity_at": now_iso,
                    }
                elif cur_slot is None:
                    self.implicit_presence.pop(eid, None)
                elif eid in self.implicit_presence and self.implicit_presence[eid].get("active_ws", 0) > 0:
                    self.implicit_presence[eid]["active_ws"] = 0
                    self.implicit_presence[eid]["grace_until"] = now_mono + 3.0

                ex = self.exclusive_leases.get(eid)
                ro_map = self.readonly_leases.get(eid) or {}
                for lid in touch_lids:
                    if ex and lid == ex["lease_id"] and not ex.get("paused_by_handoff"):
                        ex["expires_mono"] = now_mono + ex["ttl_sec"]
                    elif lid in ro_map:
                        ro_map[lid]["expires_mono"] = now_mono + ro_map[lid]["ttl_sec"]

                prof = self.find_profile(eid)
                agent_ok = bool(prof and prof.get("agent_enabled", False))
                handoff_pend = bool(self.handoffs.get(eid, {}).get("state") == "pending")
                valid_lids = []
                if ex:
                    valid_lids.append(ex["lease_id"])
                valid_lids.extend(ro_map.keys())
                valid_imp = (
                    [cur_slot["conn_id"]]
                    if (cur_slot and agent_ok and not handoff_pend and not ex and not ro_map)
                    else []
                )
                directives[eid] = {
                    "agent_enabled": agent_ok,
                    "handoff_pending": handoff_pend,
                    "valid_lease_ids": valid_lids,
                    "valid_implicit_conn_ids": valid_imp,
                    "has_lock": bool(ex or ro_map),
                }

        return {"ok": True, "directives": directives}

    def _validate_agent_mutating_action_locked(
        self,
        env_id: str,
        action: str,
        req_lid: str,
        now_mono: float,
    ) -> bool:
        self._sweep_expired_locked(now_mono)
        self._require_agent_profile_locked(env_id)
        if self.handoffs.get(env_id, {}).get("state") == "pending":
            raise cfg.LockedError(
                f"工作区 '{env_id}' 正等待人工处理，禁止执行 {action} 操作",
                "ENV_HANDOFF_PENDING",
                {"env_id": env_id},
            )
        ex = self.exclusive_leases.get(env_id)
        ro_map = self.readonly_leases.get(env_id) or {}
        if req_lid:
            if not (ex and secrets.compare_digest(req_lid, ex["lease_id"])):
                if req_lid in ro_map:
                    raise cfg.LockedError(
                        f"工作区 '{env_id}' 只读巡检租约无权执行 {action} 操作",
                        "READONLY_LEASE",
                        {"env_id": env_id},
                    )
                raise cfg.LockedError("提供的租约已过期或无效，请重新申领", "LEASE_EXPIRED", {"env_id": env_id})
            return True
        if ex is not None:
            raise cfg.LockedError(
                f"工作区 '{env_id}' 已被 '{ex['owner']}' 独占锁定",
                "ENV_LEASED",
                {"env_id": env_id, "owner": ex["owner"]},
            )
        if ro_map:
            raise cfg.LockedError(
                f"工作区 '{env_id}' 正在执行只读巡检",
                "ENV_VERIFYING",
                {"env_id": env_id},
            )
        if action in ("stop", "restart", "focus") and (
            env_id in self.implicit_ws_slots
            or self._compute_availability_locked(env_id, now_mono) == "busy_implicit"
        ):
            raise cfg.LockedError(
                f"工作区 '{env_id}' 存在活跃直连连接",
                "ENV_BUSY_IMPLICIT",
                {"env_id": env_id},
            )
        return False

    async def agent_profile_action(
        self,
        env_id: str,
        action: str,
        payload: dict | None = None,
        req_lease_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        body = payload if isinstance(payload, dict) else {}
        req_lid = (req_lease_id or body.get("lease_id") or "").strip()

        # Always enforce existence (404) & agent_enabled (403) before any lock/handoff state!
        async with self.state_lock:
            now_mono = time.monotonic()
            self._sweep_expired_locked(now_mono)
            self._require_agent_profile_locked(env_id)

        if action == "claim":
            return await self.agent_claim_profile(env_id, body, idempotency_key=idempotency_key)
        if action == "renew":
            return await self.agent_renew_lease(env_id, body)
        if action == "release":
            return await self.agent_release_lease(env_id, body)
        if action == "handoff":
            return await self._trigger_handoff_internal(env_id, body, req_lid or None, require_agent_perm=True)
        if action == "activate":
            return await self.activate_for_agent(env_id, auto_start=True, allow_auto_grant=False, req_lease_id=req_lid or None)

        if action == "start":
            async with self.state_lock:
                self._validate_agent_mutating_action_locked(env_id, "start", req_lid, time.monotonic())
            await self.start_profile(env_id, focus_window=False, from_agent=True)
            async with self.state_lock:
                now_after = time.monotonic()
                self._sweep_expired_locked(now_after)
                self._require_agent_profile_locked(env_id)
                if self.handoffs.get(env_id, {}).get("state") == "pending":
                    raise cfg.LockedError(f"工作区 '{env_id}' 正等待人工处理", "ENV_HANDOFF_PENDING", {"env_id": env_id})
                ex_after = self.exclusive_leases.get(env_id)
                if req_lid:
                    if not (ex_after and secrets.compare_digest(req_lid, ex_after["lease_id"])):
                        raise cfg.LockedError("租约在启动期间已失效，请重新申领", "LEASE_EXPIRED", {"env_id": env_id})
                else:
                    if ex_after is not None:
                        raise cfg.LockedError(
                            f"工作区 '{env_id}' 在启动期间已被 '{ex_after['owner']}' 独占锁定",
                            "ENV_LEASED",
                            {"env_id": env_id, "owner": ex_after["owner"]},
                        )
                    if self.readonly_leases.get(env_id):
                        raise cfg.LockedError(f"工作区 '{env_id}' 正在执行只读巡检", "ENV_VERIFYING", {"env_id": env_id})
            return {"ok": True, "env_id": env_id, "running": True}

        if action == "stop":
            def _pre_stop() -> bool:
                return self._validate_agent_mutating_action_locked(env_id, "stop", req_lid, time.monotonic())

            await self.stop_profile(
                env_id,
                preserve_lease=False,
                clear_handoff=False,
                pre_stop_validator=_pre_stop,
            )
            return {"ok": True, "env_id": env_id, "running": False}

        if action == "restart":
            def _pre_restart() -> bool:
                return self._validate_agent_mutating_action_locked(env_id, "restart", req_lid, time.monotonic())

            await self.restart_profile(
                env_id,
                from_agent=True,
                preserve_lease=False,
                clear_handoff=False,
                pre_stop_validator=_pre_restart,
                preserve_lease_from_validator=True,
            )
            async with self.state_lock:
                now_after = time.monotonic()
                self._sweep_expired_locked(now_after)
                self._require_agent_profile_locked(env_id)
                if self.handoffs.get(env_id, {}).get("state") == "pending":
                    raise cfg.LockedError(f"工作区 '{env_id}' 正等待人工处理", "ENV_HANDOFF_PENDING", {"env_id": env_id})
                ex_after = self.exclusive_leases.get(env_id)
                if req_lid:
                    if not (ex_after and secrets.compare_digest(req_lid, ex_after["lease_id"])):
                        raise cfg.LockedError("租约在重启期间已失效，请重新申领", "LEASE_EXPIRED", {"env_id": env_id})
                else:
                    if ex_after is not None:
                        raise cfg.LockedError(
                            f"工作区 '{env_id}' 在重启期间已被 '{ex_after['owner']}' 独占锁定",
                            "ENV_LEASED",
                            {"env_id": env_id, "owner": ex_after["owner"]},
                        )
                    if self.readonly_leases.get(env_id):
                        raise cfg.LockedError(f"工作区 '{env_id}' 正在执行只读巡检", "ENV_VERIFYING", {"env_id": env_id})
            return {"ok": True, "env_id": env_id, "running": True}

        if action == "focus":
            async with self.state_lock:
                self._validate_agent_mutating_action_locked(env_id, "focus", req_lid, time.monotonic())
                head_handoff = self.handoff_queue[0] if self.handoff_queue else None
            if head_handoff and head_handoff != env_id:
                return {
                    "ok": True,
                    "env_id": env_id,
                    "focused": False,
                    "suppressed_reason": "another_env_handoff_pending",
                }
            focused = await self.focus_profile_window(env_id)
            return {"ok": focused, "env_id": env_id, "focused": focused}

        raise KeyError(f"未知动作: {action}")
