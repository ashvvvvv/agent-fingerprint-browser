"""Human handoff queue, trigger/resume state machine, and wait-resume long polling."""

from __future__ import annotations

import asyncio
import secrets
import time

from . import config as cfg


class HandoffMixin:
    """Human-in-the-loop handoff mixin for FingerprintManager."""

    def _init_handoff_state(self) -> None:
        self.handoffs: dict[str, dict] = {}
        self.handoff_events: dict[str, asyncio.Event] = {}
        self.handoff_queue: list[str] = []

    def _get_handoff_event(self, env_id: str) -> asyncio.Event:
        ev = self.handoff_events.get(env_id)
        if ev is None:
            ev = asyncio.Event()
            ev.set()
            self.handoff_events[env_id] = ev
        return ev

    def _public_handoff_locked(self, env_id: str) -> dict:
        h = self.handoffs.get(env_id)
        if not h:
            return {
                "state": "none",
                "seq": 0,
                "reason": None,
                "reason_label": "",
                "message": "",
                "requested_by": None,
                "requested_at": None,
                "last_resolved_at": None,
                "is_queue_head": False,
                "queue_position": None,
            }
        out = dict(h)
        is_pending = out.get("state") == "pending"
        out["is_queue_head"] = bool(is_pending and self.handoff_queue and self.handoff_queue[0] == env_id)
        out["queue_position"] = (
            (self.handoff_queue.index(env_id) + 1) if (is_pending and env_id in self.handoff_queue) else None
        )
        return out

    async def _trigger_handoff_internal(
        self,
        env_id: str,
        payload: dict,
        req_lease_id: str | None,
        require_agent_perm: bool,
    ) -> dict:
        raw_reason = str(payload.get("reason") or "manual_assist").strip().lower()
        reason = raw_reason if cfg.REASON_KEY_RE.fullmatch(raw_reason) else "manual_assist"
        reason_label = cfg.HANDOFF_REASON_LABELS.get(reason, "人工协助")
        message = str(payload.get("message") or f"请人工处理：{reason_label}").strip()[:80]
        lease_action = str(payload.get("lease_action") or "pause").strip().lower()
        notice_channel = "chat" if payload.get("notice_channel") == "chat" else "console"
        req_lid = (req_lease_id or payload.get("lease_id") or "").strip()

        async with self.state_lock:
            now_mono = time.monotonic()
            self._sweep_expired_locked(now_mono)
            if require_agent_perm:
                prof_ref = self._require_agent_profile_locked(env_id)
            else:
                prof_ref = self.find_profile(env_id)
                if not prof_ref:
                    raise KeyError(f"工作区 '{env_id}' 不存在")
            prof = dict(prof_ref)

            ex = self.exclusive_leases.get(env_id)
            if require_agent_perm and ex is not None:
                if not req_lid:
                    raise cfg.LockedError(
                        f"工作区 '{env_id}' 已被 '{ex['owner']}' 独占锁定，无权发起挂起",
                        "ENV_LEASED",
                        {"env_id": env_id, "owner": ex["owner"]},
                    )
                if not secrets.compare_digest(req_lid, ex["lease_id"]):
                    raise cfg.LockedError(
                        "提供的租约已过期或无效，无权发起挂起",
                        "LEASE_EXPIRED",
                        {"env_id": env_id, "owner": ex["owner"]},
                    )
            elif require_agent_perm and req_lid:
                ro_map = self.readonly_leases.get(env_id) or {}
                if req_lid not in ro_map:
                    raise cfg.LockedError("提供的租约已过期或无效", "LEASE_EXPIRED", {"env_id": env_id})

            # Bump epoch & drop all readonly/implicit access immediately
            self._bump_epoch_locked(env_id)
            self.readonly_leases.pop(env_id, None)
            self.implicit_ws_slots.pop(env_id, None)
            self.implicit_presence.pop(env_id, None)

            requested_by = str(payload.get("owner") or (ex["owner"] if ex else "agent")).strip()[:48]
            if ex is not None:
                if lease_action == "release":
                    self.exclusive_leases.pop(env_id, None)
                else:
                    ex["paused_by_handoff"] = True
                    ex["handoff_max_expires_mono"] = now_mono + 1800.0

            cur_h = self.handoffs.get(env_id) or {"seq": 0, "last_resolved_at": None}
            reuse_occurrence = cur_h.get("state") == "pending" and cur_h.get("reason") == reason
            new_seq = int(cur_h.get("seq", 0)) + (0 if reuse_occurrence else 1)
            handoff_id = (cur_h.get("handoff_id") if reuse_occurrence else None) or secrets.token_urlsafe(16)
            if reuse_occurrence:
                notice_channel = cur_h.get("notice_channel", "console")
            h_state = {
                "state": "pending",
                "notice_channel": notice_channel,
                "seq": new_seq,
                "handoff_id": handoff_id,
                "reason": reason,
                "reason_label": reason_label,
                "message": message,
                "requested_by": requested_by,
                "requested_at": cfg.utc_now_iso(),
                "last_resolved_at": cur_h.get("last_resolved_at"),
            }
            self.handoffs[env_id] = h_state
            self._get_handoff_event(env_id).clear()
            if env_id not in self.handoff_queue:
                self.handoff_queue.append(env_id)
            active_id = self.state.get("agent_active_id") or ""
            rt_cur = self.runtimes.get(env_id)
            already_running = rt_cur is not None and rt_cur.proc.returncode is None

        # Never block on profile_lock if another coroutine is already mid-cold-start!
        prof_lock = self._get_profile_lock(env_id)
        if not already_running and not prof_lock.locked():
            await self.start_profile(env_id, focus_window=False, from_agent=True)

        # Treat legacy focus requests as notification-only. Only the separate
        # authenticated operator Focus action may activate a browser window.
        await self._sync_handoff_x11()

        prof_out = await self.serialize_profile(prof, active_id, include_tabs=False)
        res = {
            "ok": True,
            "env_id": env_id,
            "focused": False,
            "queue_position": (self.handoff_queue.index(env_id) + 1) if env_id in self.handoff_queue else 1,
            "handoff": h_state,
            "profile": prof_out,
        }
        return res

    async def _resume_handoff_internal(
        self, env_id: str, require_agent_perm: bool, expected_handoff_id: str | None = None
    ) -> dict:
        next_focus_eid: str | None = None
        async with self.state_lock:
            now_mono = time.monotonic()
            self._sweep_expired_locked(now_mono)
            if require_agent_perm:
                prof_ref = self._require_agent_profile_locked(env_id)
            else:
                prof_ref = self.find_profile(env_id)
                if not prof_ref:
                    raise KeyError(f"工作区 '{env_id}' 不存在")
            prof = dict(prof_ref)

            cur_h = self.handoffs.get(env_id) or {"seq": 0}
            if expected_handoff_id is not None and (
                cur_h.get("state") != "pending" or cur_h.get("handoff_id") != expected_handoff_id
            ):
                raise cfg.ConflictError("此接管请求已变更，请刷新后查看。", "STALE_HANDOFF")

            was_head = bool(self.handoff_queue and self.handoff_queue[0] == env_id)
            if env_id in self.handoff_queue:
                self.handoff_queue = [x for x in self.handoff_queue if x != env_id]
            if was_head and self.handoff_queue:
                next_focus_eid = self.handoff_queue[0]

            resolved_iso = cfg.utc_now_iso()
            h_state = {
                "state": "none",
                "seq": int(cur_h.get("seq", 0)),
                "reason": None,
                "reason_label": "",
                "message": "",
                "requested_by": None,
                "requested_at": None,
                "last_resolved_at": resolved_iso,
            }
            self.handoffs[env_id] = h_state
            self._get_handoff_event(env_id).set()

            ex = self.exclusive_leases.get(env_id)
            if ex and ex.get("paused_by_handoff"):
                ex["paused_by_handoff"] = False
                ex["expires_mono"] = now_mono + max(int(ex.get("ttl_sec", 120)), 90)
            active_id = self.state.get("agent_active_id") or ""

        await self._sync_handoff_x11()

        prof_out = await self.serialize_profile(prof, active_id, include_tabs=True)
        return {
            "ok": True,
            "env_id": env_id,
            "resolved": True,
            "handoff": h_state,
            "next_handoff_env_id": next_focus_eid,
            "next_handoff_focused": False,
            "profile": prof_out,
        }

    async def agent_wait_resume(
        self, env_id: str, seq: int = 0, timeout_sec: float = 25.0, *, status_only: bool = False
    ) -> dict:
        wait_s = max(0.1, min(28.0, float(timeout_sec)))
        async with self.state_lock:
            self._require_agent_profile_locked(env_id)
            cur_h = self.handoffs.get(env_id) or {"state": "none", "seq": 0}
            ev = self._get_handoff_event(env_id)
            stale = seq > 0 and int(cur_h.get("seq", 0)) != seq
            already_done = cur_h.get("state") != "pending" or stale

        if not already_done:
            try:
                await asyncio.wait_for(ev.wait(), timeout=wait_s)
            except asyncio.TimeoutError:
                pass

        async with self.state_lock:
            prof = self._require_agent_profile_locked(env_id)
            if not status_only:
                prof = dict(prof)
            h_after = self._public_handoff_locked(env_id)
            stale = seq > 0 and int(h_after.get("seq", 0)) != seq
            resolved = h_after.get("state") != "pending" and not stale
            active_id = self.state.get("agent_active_id") or ""

        if status_only:
            return {
                "ok": True, "env_id": env_id, "stale": stale, "resolved": resolved,
                "handoff": {"state": h_after["state"], "seq": h_after["seq"]},
            }
        prof_out = await self.serialize_profile(prof, active_id, include_tabs=resolved)
        return {
            "ok": True,
            "env_id": env_id,
            "resolved": resolved,
            "stale": stale,
            "handoff": h_after,
            "profile": prof_out,
        }

    async def admin_resume_profile(self, env_id: str, expected_handoff_id: str | None = None) -> dict:
        return await self._resume_handoff_internal(
            env_id, require_agent_perm=False, expected_handoff_id=expected_handoff_id
        )

    async def serialize_handoff_inbox(self) -> dict:
        """Small, admin-only list for notifications, independent of profile rendering."""
        async with self.state_lock:
            self._sweep_expired_locked(time.monotonic())
            items = []
            for eid in self.handoff_queue:
                h = self.handoffs.get(eid) or {}
                # This is the proactive inbox, not the workspace's actual state.
                # Chat-first handoffs still appear on the workspace row and stay locked.
                if h.get("state") == "pending" and h.get("notice_channel") != "chat":
                    items.append({
                        "env_id": eid,
                        "handoff_id": h.get("handoff_id"),
                        "reason_label": h.get("reason_label", ""),
                        "requested_at": h.get("requested_at"),
                    })
            return {"items": items[:32], "total": len(items)}

    async def admin_handoff_profile(self, env_id: str, payload: dict) -> dict:
        return await self._trigger_handoff_internal(env_id, payload, None, require_agent_perm=False)

    async def admin_force_release(self, env_id: str) -> dict:
        async with self.state_lock:
            prof = self.find_profile(env_id)
            if not prof:
                raise KeyError(f"工作区 '{env_id}' 不存在")
            self._purge_env_agent_state_locked(env_id, clear_handoff=False)
        return {"ok": True, "env_id": env_id, "released": True}
