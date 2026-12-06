"""Core FingerprintManager orchestrator: profile persistence, lifecycle, proxy transactions, and serialization."""

from __future__ import annotations

import asyncio
import copy
import os
from pathlib import Path
import secrets
import shutil
import sys
import time
import urllib.parse
import json

from . import config as cfg
from . import fingerprint_env
from . import proxy_parser
from . import singbox_relay
from . import x11_bridge
from .agent_lease import AgentLeaseMixin
from .auth import AdminAuthMixin
from .browser_engine import BrowserEngineAdapter, CdpBridgeForwarder, get_browser_engine
from .handoff import HandoffMixin


class ProfileRuntime:
    def __init__(
        self,
        env_id: str,
        proc: asyncio.subprocess.Process,
        relay: singbox_relay.LocalProxyRelay | None,
        launched_proxy: str,
        launched_color: str = "blue",
        *,
        launched_seed: int | None = None,
        launched_platform: str = "",
        launched_lang: str = "",
        launched_timezone: str = "",
        launched_dpr: float | None = None,
        launched_window_size: str = "",
        launched_media_device_mode: str = "",
        runtime_metadata: dict | None = None,
        cdp_bridge: CdpBridgeForwarder | None = None,
    ):
        self.env_id = env_id
        self.proc = proc
        self.relay = relay
        self.cdp_bridge = cdp_bridge
        self.launched_proxy = launched_proxy
        self.launched_color = launched_color
        self.launched_seed = launched_seed
        self.launched_platform = launched_platform
        self.launched_lang = launched_lang
        self.launched_timezone = launched_timezone
        self.launched_dpr = launched_dpr
        self.launched_window_size = launched_window_size
        self.launched_media_device_mode = launched_media_device_mode
        self.runtime_metadata = dict(runtime_metadata) if runtime_metadata else {}
        self.started_at = cfg.utc_now_iso()


class FingerprintManager(AdminAuthMixin, AgentLeaseMixin, HandoffMixin):
    """
    Global lock ordering invariant (deadlock-free):
        config_lock(env_id) -> profile_lock(env_id) -> state_lock
    Never acquire config_lock or profile_lock while holding state_lock.
    Never acquire config_lock while holding profile_lock.
    """

    def __init__(
        self,
        *,
        admin_password: str | None = None,
        internal_token: str | None = None,
        vnc_secret: str | None = None,
        engine: BrowserEngineAdapter | None = None,
    ) -> None:
        self.state_lock = asyncio.Lock()
        self.profile_locks: dict[str, asyncio.Lock] = {}
        self.config_locks: dict[str, asyncio.Lock] = {}
        self.runtimes: dict[str, ProfileRuntime] = {}
        self.cdp_bridges: dict[str, CdpBridgeForwarder] = {}
        self.state: dict = {}
        self.shutting_down = False
        self.decor_proc: asyncio.subprocess.Process | None = None
        self.engine: BrowserEngineAdapter = engine or get_browser_engine()

        self._init_auth_state(
            admin_password=admin_password,
            internal_token=internal_token,
            vnc_secret=vnc_secret,
        )
        self._init_lease_state()
        self._init_handoff_state()

    def _get_profile_lock(self, env_id: str) -> asyncio.Lock:
        if env_id not in self.profile_locks:
            self.profile_locks[env_id] = asyncio.Lock()
        return self.profile_locks[env_id]

    def _get_config_lock(self, env_id: str) -> asyncio.Lock:
        if env_id not in self.config_locks:
            self.config_locks[env_id] = asyncio.Lock()
        return self.config_locks[env_id]

    def find_profile(self, env_id: str) -> dict | None:
        for prof in self.state.get("profiles", []):
            if prof["id"] == env_id:
                return prof
        return None

    def _reconcile_agent_active(self) -> bool:
        cur = self.state.get("agent_active_id") or ""
        cur_prof = self.find_profile(cur) if cur else None
        if cur_prof and cur_prof.get("agent_enabled", False) and cur_prof.get("pool_eligible", True):
            return False
        authorized = [
            p["id"]
            for p in self.state.get("profiles", [])
            if p.get("agent_enabled", False) and p.get("pool_eligible", True)
        ]
        new_active = authorized[0] if authorized else ""
        if new_active != cur:
            self.state["agent_active_id"] = new_active
            return True
        return False

    def load_or_init_state(self) -> None:
        cfg.ENVS_DIR.mkdir(parents=True, exist_ok=True)
        for stale_sb in cfg.SINGBOX_TMP_DIR.glob("fp-sb-*"):
            try:
                stale_sb.unlink(missing_ok=True)
            except Exception:
                pass
        if cfg.PROFILES_FILE.is_file():
            data = json.loads(cfg.PROFILES_FILE.read_text(encoding="utf-8"))
            if not data.get("profiles"):
                raise RuntimeError("profiles.json 为空，拒绝覆写")
            self.state = data
        else:
            now = cfg.utc_now_iso()
            self.state = {
                "version": 2,
                "agent_active_id": "env-01",
                "profiles": [
                    {
                        "id": "env-01",
                        "name": "默认工作区",
                        "color": "blue",
                        "agent_enabled": True,
                        "pool_eligible": True,
                        "seed": cfg.DEFAULT_SEED,
                        "platform": cfg.DEFAULT_PLATFORM,
                        "lang": cfg.DEFAULT_LANG,
                        "timezone": cfg.DEFAULT_TIMEZONE,
                        "proxy": "",
                        "tags": [],
                        "user_data_dir": str(cfg.PROFILE_ROOT),
                        "cdp_port": 19201,
                        "auto_start": True,
                        "created_at": now,
                    },
                    {
                        "id": "env-02",
                        "name": "工作区 02",
                        "color": "emerald",
                        "agent_enabled": False,
                        "pool_eligible": True,
                        "seed": 618392047,
                        "platform": cfg.DEFAULT_PLATFORM,
                        "lang": cfg.DEFAULT_LANG,
                        "timezone": cfg.DEFAULT_TIMEZONE,
                        "proxy": "",
                        "tags": [],
                        "user_data_dir": str(cfg.ENVS_DIR / "env-02"),
                        "cdp_port": 19202,
                        "auto_start": False,
                        "created_at": now,
                    },
                    {
                        "id": "env-03",
                        "name": "工作区 03",
                        "color": "amber",
                        "agent_enabled": False,
                        "pool_eligible": True,
                        "seed": 482910375,
                        "platform": cfg.DEFAULT_PLATFORM,
                        "lang": cfg.DEFAULT_LANG,
                        "timezone": cfg.DEFAULT_TIMEZONE,
                        "proxy": "",
                        "tags": [],
                        "user_data_dir": str(cfg.ENVS_DIR / "env-03"),
                        "cdp_port": 19203,
                        "auto_start": False,
                        "created_at": now,
                    },
                ],
            }
            self.save_state_sync()

        changed = False
        legacy_active = self.state.get("agent_active_id") or "env-01"
        for idx, prof in enumerate(self.state["profiles"]):
            Path(prof["user_data_dir"]).mkdir(parents=True, exist_ok=True)
            if not prof.get("color"):
                prof["color"] = cfg.PALETTE_LIST[idx % len(cfg.PALETTE_LIST)][0]
                changed = True
            if "agent_enabled" not in prof:
                prof["agent_enabled"] = bool(prof["id"] == "env-01" or prof["id"] == legacy_active)
                changed = True
            if "pool_eligible" not in prof or not isinstance(prof.get("pool_eligible"), bool):
                prof["pool_eligible"] = bool(prof.get("pool_eligible", True))
                changed = True
            norm_tags = cfg.normalize_tags(prof.get("tags"))
            if prof.get("tags") != norm_tags:
                prof["tags"] = norm_tags
                changed = True
            norm_dpr = fingerprint_env.normalize_dpr(prof.get("dpr"))
            if prof.get("dpr") != norm_dpr:
                prof["dpr"] = norm_dpr
                changed = True
            norm_ws = fingerprint_env.normalize_window_size(prof.get("window_size"))
            if prof.get("window_size") != norm_ws:
                prof["window_size"] = norm_ws
                changed = True
            norm_media = fingerprint_env.normalize_media_device_mode(prof.get("media_device_mode"))
            if prof.get("media_device_mode") != norm_media:
                prof["media_device_mode"] = norm_media
                changed = True

        if self._reconcile_agent_active():
            changed = True
        if changed:
            self.save_state_sync()

    def save_state_sync(self) -> None:
        cfg.MANAGER_DIR.mkdir(parents=True, exist_ok=True)
        tmp = Path(f"{cfg.PROFILES_FILE}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        content = json.dumps(self.state, ensure_ascii=False, indent=2) + "\n"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(content)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, cfg.PROFILES_FILE)
            try:
                os.chmod(cfg.PROFILES_FILE, 0o600)
            except OSError:
                pass
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def _generate_distinct_seed(self) -> int:
        """Generate a high-entropy seed whose low 12 bits do not collide with existing workspaces."""
        used_low12 = {int(p.get("seed", 0)) & 0xFFF for p in self.state.get("profiles", [])}
        used_seeds = {int(p.get("seed", 0)) for p in self.state.get("profiles", [])}
        candidate = secrets.randbelow(899_999_999) + 100_000_000
        for _ in range(64):
            candidate = secrets.randbelow(899_999_999) + 100_000_000
            if candidate not in used_seeds and (candidate & 0xFFF) not in used_low12:
                return candidate
        return candidate

    def _allocate_cdp_port(self) -> int:
        used = {int(p["cdp_port"]) for p in self.state.get("profiles", [])}
        for port in range(cfg.CDP_PORT_MIN, cfg.CDP_PORT_MAX + 1):
            if port not in used:
                return port
        raise RuntimeError("可用 CDP 端口已满 (19201-19299)")

    def _next_env_id(self) -> str:
        existing = {p["id"] for p in self.state.get("profiles", [])}
        idx = len(existing) + 1
        while f"env-{idx:02d}" in existing:
            idx += 1
        return f"env-{idx:02d}"

    async def _probe_cdp_tabs(self, cdp_port: int) -> tuple[bool, list[dict]]:
        try:
            return await asyncio.to_thread(self.engine.probe_cdp_tabs_sync, cdp_port)
        except Exception:
            return False, []

    async def _probe_cdp(self, cdp_port: int) -> tuple[bool, int]:
        ready, pages = await self._probe_cdp_tabs(cdp_port)
        return ready, len(pages)

    async def focus_profile_window(self, env_id: str, retry_sec: float = 1.6) -> bool:
        rt = self.runtimes.get(env_id)
        if not rt or rt.proc.returncode is not None:
            return False
        pid = rt.proc.pid
        eff_retry = retry_sec if Path("/tmp/.X11-unix").exists() else 0.0
        try:
            return await asyncio.to_thread(x11_bridge.focus_pid_window_sync, pid, eff_retry)
        except Exception:
            return False

    async def _sync_handoff_x11(self, focus_head: bool = False) -> bool:
        async with self.state_lock:
            head_eid = self.handoff_queue[0] if self.handoff_queue else None
            meta = []
            for prof in self.state.get("profiles", []):
                eid = prof["id"]
                rt = self.runtimes.get(eid)
                pid = rt.proc.pid if (rt and rt.proc.returncode is None) else None
                meta.append({
                    "id": eid,
                    "user_data_dir": prof.get("user_data_dir", ""),
                    "pid": pid,
                })
        try:
            return await asyncio.to_thread(
                x11_bridge._x11_sync_handoff_sync,
                head_eid,
                meta,
                focus_head,
                wm_classes=self.engine.window_wm_classes,
            )
        except Exception:
            return False

    async def _guard_handoff_focus_after_bg_launch(self, launched_env_id: str) -> None:
        for delay in (0.05, 0.45):
            await asyncio.sleep(delay)
            async with self.state_lock:
                head_eid = self.handoff_queue[0] if self.handoff_queue else None
            if not head_eid or head_eid == launched_env_id:
                return
            if not await asyncio.to_thread(x11_bridge.is_panel_window_active_sync):
                await self.focus_profile_window(head_eid, retry_sec=0.5)
                await self._sync_handoff_x11(focus_head=True)

    async def _stop_cdp_bridge(self, env_id: str, expected: CdpBridgeForwarder | None = None) -> None:
        async with self.state_lock:
            bridge = self.cdp_bridges.get(env_id)
            if bridge is None or (expected is not None and bridge is not expected):
                return
            self.cdp_bridges.pop(env_id, None)
        try:
            await bridge.stop()
        except Exception as exc:
            cfg.log(f"停止工作区 {env_id} CDP 桥接转发失败: {exc}")

    async def _ensure_cdp_bridge(self, env_id: str, cdp_port: int) -> CdpBridgeForwarder | None:
        await self._stop_cdp_bridge(env_id)
        bridge = CdpBridgeForwarder(cdp_port, cfg.FP_CDP_BIND_ADDR)
        if not bridge.listen_hosts:
            return None
        await bridge.start()
        async with self.state_lock:
            self.cdp_bridges[env_id] = bridge
        return bridge

    async def _watch_process(self, env_id: str, rt: ProfileRuntime) -> None:
        code = await rt.proc.wait()
        cfg.log(f"工作区 {env_id} 浏览器进程已退出 (pid={rt.proc.pid}, code={code})，容器保持运行")
        if rt.cdp_bridge is not None:
            await self._stop_cdp_bridge(env_id, expected=rt.cdp_bridge)
        if rt.relay is not None:
            await rt.relay.stop()
        async with self.state_lock:
            if self.runtimes.get(env_id) is rt:
                self.runtimes.pop(env_id, None)
                self._bump_epoch_locked(env_id)

    async def _start_profile_locked(self, env_id: str, focus_window: bool = False, from_agent: bool = False) -> dict:
        if self.shutting_down:
            raise RuntimeError(f"服务正在关闭，中止启动工作区 {env_id}")
        async with self.state_lock:
            prof_ref = self.find_profile(env_id)
            if not prof_ref:
                raise KeyError(f"工作区 '{env_id}' 不存在")
            prof_snap = dict(prof_ref)
            head_handoff = self.handoff_queue[0] if self.handoff_queue else None
        if from_agent and head_handoff and head_handoff != env_id:
            focus_window = False

        old_rt = self.runtimes.get(env_id)
        if old_rt is not None:
            if old_rt.proc.returncode is None:
                ready, _ = await self._probe_cdp(prof_snap["cdp_port"])
                if ready:
                    if env_id not in self.cdp_bridges:
                        old_rt.cdp_bridge = await self._ensure_cdp_bridge(env_id, int(prof_snap["cdp_port"]))
                    if focus_window:
                        await self.focus_profile_window(env_id)
                    async with self.state_lock:
                        latest_prof = self.find_profile(env_id)
                        if not latest_prof:
                            raise KeyError(f"工作区 '{env_id}' 不存在")
                        return latest_prof
                cfg.log(f"工作区 {env_id} 进程存活但 CDP 探活超时，正在清理旧实例后重启")
            await self._stop_profile_locked(env_id, preserve_lease=True, bump_epoch=False)

        user_data_dir = Path(prof_snap["user_data_dir"])
        self.engine.prepare_profile_dir(user_data_dir, prof_snap)

        proxy_url = (prof_snap.get("proxy") or "").strip()
        relay: singbox_relay.LocalProxyRelay | None = None
        cdp_bridge: CdpBridgeForwarder | None = None
        relay_port = int(prof_snap["cdp_port"]) + cfg.RELAY_PORT_OFFSET
        proc: asyncio.subprocess.Process | None = None
        new_rt: ProfileRuntime | None = None
        try:
            await self._stop_cdp_bridge(env_id)
            if self.shutting_down:
                raise RuntimeError(f"服务正在关闭，中止启动工作区 {env_id}")
            if proxy_url:
                relay = singbox_relay.SingBoxRelay(
                    relay_port,
                    proxy_url,
                    config_path=cfg.SINGBOX_TMP_DIR / f"fp-sb-{env_id}-{secrets.token_hex(4)}.json",
                )
                await relay.start()

            launch_spec = self.engine.build_launch_spec(
                prof_snap,
                relay_port=relay_port if relay is not None else None,
            )

            log_path = cfg.SINGBOX_TMP_DIR / f"chrome-{env_id}.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_fh = open(log_path, "w", encoding="utf-8", errors="replace")
            try:
                exec_kwargs: dict = {
                    "stdout": log_fh,
                    "stderr": asyncio.subprocess.STDOUT,
                    "env": launch_spec.env,
                }
                if launch_spec.user and os.name != "nt":
                    exec_kwargs["user"] = launch_spec.user
                    if launch_spec.group:
                        exec_kwargs["group"] = int(launch_spec.group) if launch_spec.group.isdigit() else launch_spec.group
                proc = await asyncio.create_subprocess_exec(
                    launch_spec.binary,
                    *launch_spec.args,
                    **exec_kwargs,
                )
            finally:
                log_fh.close()

            new_rt = ProfileRuntime(
                env_id,
                proc,
                relay,
                proxy_url,
                prof_snap.get("color", "blue"),
                launched_seed=int(prof_snap["seed"]),
                launched_platform=str(prof_snap["platform"]),
                launched_lang=str(prof_snap["lang"]),
                launched_timezone=str(prof_snap["timezone"]),
                launched_dpr=launch_spec.eff_dpr,
                launched_window_size=launch_spec.eff_window_size,
                launched_media_device_mode=launch_spec.eff_media_mode,
                runtime_metadata=launch_spec.runtime_metadata,
            )
            async with self.state_lock:
                self.runtimes[env_id] = new_rt
            asyncio.create_task(self._watch_process(env_id, new_rt))

            deadline = time.monotonic() + 18.0
            ready = False
            while time.monotonic() < deadline:
                if self.shutting_down:
                    raise RuntimeError(f"服务正在关闭，中止工作区 {env_id} 就绪等待")
                if proc.returncode is not None:
                    raise RuntimeError(f"工作区 {env_id} 启动失败，退出码={proc.returncode}")
                ready, _ = await self._probe_cdp(prof_snap["cdp_port"])
                if ready:
                    break
                await asyncio.sleep(0.25)

            if not ready:
                raise RuntimeError(f"工作区 {env_id} CDP 端口 {prof_snap['cdp_port']} 就绪超时")
            cdp_bridge = await self._ensure_cdp_bridge(env_id, int(prof_snap["cdp_port"]))
            new_rt.cdp_bridge = cdp_bridge
            if self.shutting_down or proc.returncode is not None:
                raise RuntimeError(f"工作区 {env_id} 启动完成前已退出或服务正在关闭")
        except Exception:
            if cdp_bridge is not None:
                await self._stop_cdp_bridge(env_id, expected=cdp_bridge)
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
            if relay is not None:
                await relay.stop()
            if new_rt is not None:
                async with self.state_lock:
                    if self.runtimes.get(env_id) is new_rt:
                        self.runtimes.pop(env_id, None)
            raise

        cfg.log(
            f"工作区 {env_id} 已启动 (pid={proc.pid}, cdp={prof_snap['cdp_port']}, "
            f"seed={prof_snap['seed']}, proxy={bool(proxy_url)})"
        )
        async with self.state_lock:
            latest_prof = self.find_profile(env_id)
        if not latest_prof:
            raise KeyError(f"工作区 '{env_id}' 不存在")
        return latest_prof

    async def _post_start_focus(self, env_id: str, focus_window: bool, from_agent: bool) -> None:
        async with self.state_lock:
            cur_head = self.handoff_queue[0] if self.handoff_queue else None
        if from_agent and cur_head and cur_head != env_id:
            focus_window = False
        if cur_head == env_id:
            await self.focus_profile_window(env_id)
            await self._sync_handoff_x11(focus_head=True)
        elif focus_window:
            if Path("/tmp/.X11-unix").exists():
                await asyncio.sleep(0.25)
            await self.focus_profile_window(env_id)
        elif cur_head and cur_head != env_id:
            asyncio.create_task(self._guard_handoff_focus_after_bg_launch(env_id))

    async def _stop_profile_locked(
        self,
        env_id: str,
        preserve_lease: bool = False,
        *,
        bump_epoch: bool = True,
        clear_handoff: bool = True,
        pre_stop_validator=None,
        preserve_lease_from_validator: bool = False,
    ) -> str | None:
        next_focus: str | None = None
        async with self.state_lock:
            eff_preserve = preserve_lease
            if pre_stop_validator is not None:
                val_res = pre_stop_validator()
                if preserve_lease_from_validator:
                    eff_preserve = bool(val_res)
            rt = self.runtimes.pop(env_id, None)
            if bump_epoch:
                self._bump_epoch_locked(env_id)
            if not eff_preserve:
                next_focus = self._purge_env_agent_state_locked(env_id, clear_handoff=clear_handoff)
                self.ws_stats.pop(env_id, None)

        await self._stop_cdp_bridge(env_id)
        if rt:
            if rt.proc.returncode is None:
                try:
                    rt.proc.terminate()
                    await asyncio.wait_for(rt.proc.wait(), timeout=6.0)
                except asyncio.TimeoutError:
                    try:
                        rt.proc.kill()
                        await rt.proc.wait()
                    except Exception:
                        pass
                except ProcessLookupError:
                    pass
            if rt.relay is not None:
                await rt.relay.stop()
            cfg.log(f"工作区 {env_id} 已停止")

        return next_focus

    async def start_profile(self, env_id: str, focus_window: bool = False, from_agent: bool = False) -> dict:
        lock = self._get_profile_lock(env_id)
        async with lock:
            prof = await self._start_profile_locked(env_id, focus_window=False, from_agent=from_agent)
        await self._post_start_focus(env_id, focus_window=focus_window, from_agent=from_agent)
        return prof

    async def stop_profile(
        self,
        env_id: str,
        preserve_lease: bool = False,
        *,
        clear_handoff: bool = True,
        pre_stop_validator=None,
    ) -> None:
        lock = self._get_profile_lock(env_id)
        async with lock:
            next_focus = await self._stop_profile_locked(
                env_id,
                preserve_lease=preserve_lease,
                clear_handoff=clear_handoff,
                pre_stop_validator=pre_stop_validator,
            )
        if next_focus:
            await self.focus_profile_window(next_focus)
        if not preserve_lease and clear_handoff:
            await self._sync_handoff_x11(focus_head=bool(next_focus))

    async def restart_profile(
        self,
        env_id: str,
        from_agent: bool = False,
        preserve_lease: bool = False,
        *,
        clear_handoff: bool = True,
        pre_stop_validator=None,
        preserve_lease_from_validator: bool = False,
    ) -> dict:
        lock = self._get_profile_lock(env_id)
        async with lock:
            next_focus = await self._stop_profile_locked(
                env_id,
                preserve_lease=preserve_lease,
                clear_handoff=clear_handoff,
                pre_stop_validator=pre_stop_validator,
                preserve_lease_from_validator=preserve_lease_from_validator,
            )
            started = await self._start_profile_locked(env_id, focus_window=False, from_agent=from_agent)
        if next_focus:
            await self.focus_profile_window(next_focus)
        if not preserve_lease and clear_handoff:
            await self._sync_handoff_x11(focus_head=bool(next_focus))
        await self._post_start_focus(env_id, focus_window=(not from_agent), from_agent=from_agent)
        return started

    async def open_panel_window(self) -> bool:
        proc = await asyncio.create_subprocess_exec(
            "/usr/local/bin/open-fp-panel",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=cfg._scrubbed_child_env(),
        )

        async def _reap() -> None:
            try:
                await proc.wait()
            except Exception:
                pass

        asyncio.create_task(_reap())
        return True

    @staticmethod
    def _compute_proxy_runtime_status(
        prof: dict,
        rt: ProfileRuntime | None,
        running: bool,
        *,
        engine: BrowserEngineAdapter | None = None,
    ) -> tuple[str, bool, str, str]:
        """Returns (proxy_apply_status, needs_restart, applied_proxy_masked, proxy_error)."""
        desired_proxy = (prof.get("proxy") or "").strip()
        if not running or rt is None:
            status = "configured" if desired_proxy else "direct"
            return status, False, "", ""

        launched_proxy = (rt.launched_proxy or "").strip()
        applied_masked = proxy_parser.mask_proxy_url(launched_proxy) if launched_proxy else ""
        active_engine = engine if engine is not None else get_browser_engine()
        fp_changed = active_engine.has_runtime_config_drifted(prof, rt)
        proxy_mismatch = desired_proxy != launched_proxy
        needs_restart = bool(proxy_mismatch or fp_changed)

        if rt.relay is not None and not rt.relay.is_alive():
            return "relay_error", needs_restart, applied_masked, (rt.relay.last_error or "本地代理中继异常退出")
        if proxy_mismatch:
            return "pending_restart", True, applied_masked, ""
        if desired_proxy and rt.relay is not None and rt.relay.is_alive() and launched_proxy == desired_proxy:
            return "applied", needs_restart, applied_masked, ""
        return "direct", needs_restart, "", ""

    async def serialize_profile(self, prof: dict, active_id: str, include_tabs: bool = False) -> dict:
        eid = prof["id"]
        rt = self.runtimes.get(eid)
        running = rt is not None and rt.proc.returncode is None
        cdp_ready = False
        tabs_count = 0
        tabs_list: list[dict] = []
        if running:
            cdp_ready, tabs_list = await self._probe_cdp_tabs(prof["cdp_port"])
            tabs_count = len(tabs_list)
        saved_proxy = (prof.get("proxy") or "").strip()
        proxy_apply_status, needs_restart, applied_proxy_masked, proxy_error = self._compute_proxy_runtime_status(
            prof, rt, running, engine=self.engine
        )
        agent_enabled = bool(prof.get("agent_enabled", False))

        async with self.state_lock:
            now_mono = time.monotonic()
            self._sweep_expired_locked(now_mono)
            availability = self._compute_availability_locked(eid, now_mono)
            lease_pub = self._public_lease_locked(eid, now_mono)
            handoff_pub = self._public_handoff_locked(eid)
            conn_pub = dict(self.ws_stats.get(eid) or {"active_ws": 0, "readonly_ws": 0, "last_activity_at": None})

        eff_dpr = fingerprint_env.normalize_dpr(prof.get("dpr"))
        eff_win_size = fingerprint_env.normalize_window_size(prof.get("window_size"))
        eff_media_mode = fingerprint_env.normalize_media_device_mode(prof.get("media_device_mode"))
        eff_canvas_noise = fingerprint_env.normalize_canvas_noise(prof.get("canvas_noise"))
        disp_geom = fingerprint_env.compute_effective_display(eff_dpr, eff_win_size)

        out = {
            "id": eid,
            "name": prof["name"],
            "color": prof.get("color", "blue"),
            "color_hex": cfg.resolve_color_hex(prof.get("color")),
            "agent_enabled": agent_enabled,
            "pool_eligible": bool(prof.get("pool_eligible", True)),
            "seed": prof["seed"],
            "platform": prof["platform"],
            "lang": prof["lang"],
            "timezone": prof["timezone"],
            "dpr": eff_dpr,
            "window_size": eff_win_size,
            "effective_screen": disp_geom["effective_screen"],
            "effective_work_area": disp_geom["effective_work_area"],
            "effective_window_size": disp_geom["effective_window_size"],
            "window_clamped": disp_geom["window_clamped"],
            "media_device_mode": eff_media_mode,
            "canvas_noise": eff_canvas_noise,
            "proxy_masked": proxy_parser.mask_proxy_url(saved_proxy),
            "applied_proxy_masked": applied_proxy_masked,
            "proxy_configured": bool(saved_proxy),
            "has_proxy": bool(saved_proxy),
            "proxy_apply_status": proxy_apply_status,
            "proxy_error": proxy_error,
            "protected": eid == "env-01",
            "tags": cfg.normalize_tags(prof.get("tags")),
            "notes": prof.get("notes", ""),
            "user_data_dir": prof["user_data_dir"],
            "cdp_port": prof["cdp_port"],
            "auto_start": bool(prof.get("auto_start", False)),
            "created_at": prof.get("created_at", ""),
            "running": running,
            "pid": rt.proc.pid if running and rt else None,
            "cdp_ready": cdp_ready,
            "tabs_count": tabs_count,
            "active_tab": cfg._build_active_tab(tabs_list),
            "is_agent_active": bool(
                agent_enabled and bool(prof.get("pool_eligible", True)) and active_id and eid == active_id
            ),
            "needs_restart": needs_restart,
            "availability": availability,
            "lease": lease_pub,
            "connections": conn_pub,
            "handoff": handoff_pub,
        }
        if include_tabs:
            out["tabs"] = tabs_list
        return out

    async def serialize_decor_state(self) -> dict:
        async with self.state_lock:
            now_mono = time.monotonic()
            self._sweep_expired_locked(now_mono)
            head_id = self.handoff_queue[0] if self.handoff_queue else None
            h_queue = list(self.handoff_queue)
            out = []
            for prof in self.state.get("profiles", []):
                eid = prof["id"]
                rt = self.runtimes.get(eid)
                running = rt is not None and rt.proc.returncode is None
                out.append({
                    "id": eid,
                    "name": prof["name"],
                    "color": prof.get("color", "blue"),
                    "color_hex": cfg.resolve_color_hex(prof.get("color")),
                    "agent_enabled": bool(prof.get("agent_enabled", False)),
                    "user_data_dir": prof["user_data_dir"],
                    "running": running,
                    "pid": rt.proc.pid if running and rt else None,
                    "availability": self._compute_availability_locked(eid, now_mono),
                    "lease": self._public_lease_locked(eid, now_mono),
                    "handoff": self._public_handoff_locked(eid),
                })
        return {
            "ok": True,
            "handoff_head_id": head_id,
            "handoff_queue": h_queue,
            "wm_classes": [c.decode("ascii", "ignore") for c in self.engine.window_wm_classes if c],
            "profiles": out,
        }

    async def serialize_profiles(self) -> dict:
        async with self.state_lock:
            active_id = self.state.get("agent_active_id") or ""
            head_id = self.handoff_queue[0] if self.handoff_queue else None
            h_queue = list(self.handoff_queue)
            profs_raw = [dict(p) for p in self.state.get("profiles", [])]
        out = []
        for prof in profs_raw:
            out.append(await self.serialize_profile(prof, active_id))
        palette_out = [{"key": k, "label": lbl, "hex": hx} for k, lbl, hx in cfg.PALETTE_LIST]
        scr_w, scr_h = fingerprint_env.get_desktop_screen_size()
        return {
            "agent_active_id": active_id or None,
            "browser_engine": self.engine.engine_id,
            "default_canvas_noise": fingerprint_env.default_canvas_noise(),
            "handoff_head_id": head_id,
            "handoff_queue": h_queue,
            "public_gateway_url": cfg.PUBLIC_GATEWAY_URL,
            "desktop_screen": {"width": scr_w, "height": scr_h, "taskbar_height": cfg.TASKBAR_HEIGHT_PX},
            "palette": palette_out,
            "profiles": out,
        }

    async def agent_list_profiles(self, tag_filter: str | None = None) -> dict:
        req_tags = cfg.normalize_tags(tag_filter) if tag_filter else []
        req_tags_low = {t.lower() for t in req_tags}
        async with self.state_lock:
            active_id = self.state.get("agent_active_id") or ""
            auth_profs = []
            for p in self.state.get("profiles", []):
                if not p.get("agent_enabled", False):
                    continue
                if req_tags_low:
                    p_tags_low = {t.lower() for t in cfg.normalize_tags(p.get("tags"))}
                    if not req_tags_low.issubset(p_tags_low):
                        continue
                auth_profs.append(dict(p))
        out = []
        for prof in auth_profs:
            out.append(await self.serialize_profile(prof, active_id))
        summary = {
            "authorized": len(out),
            "pool_eligible": sum(1 for p in out if p.get("pool_eligible", True)),
            "running": sum(1 for p in out if p.get("running")),
            "free": sum(1 for p in out if p.get("availability") == "free"),
            "leased": sum(1 for p in out if p.get("availability") == "leased"),
            "verifying": sum(1 for p in out if p.get("availability") == "verifying"),
            "busy_implicit": sum(1 for p in out if p.get("availability") == "busy_implicit"),
            "handoff_pending": sum(1 for p in out if p.get("availability") == "handoff_pending"),
        }
        return {
            "agent_active_id": active_id or None,
            "authorized_count": len(out),
            "summary": summary,
            "profiles": out,
        }

    async def agent_get_profile(self, env_id: str) -> dict:
        async with self.state_lock:
            prof = dict(self._require_agent_profile_locked(env_id))
            active_id = self.state.get("agent_active_id") or ""
        return await self.serialize_profile(prof, active_id, include_tabs=True)

    async def open_check_tab(self, env_id: str) -> dict:
        prof = await self.start_profile(env_id, focus_window=True)
        port = prof["cdp_port"]
        target_url = f"http://127.0.0.1:{cfg.MANAGER_PORT}/fp-check?env={urllib.parse.quote(env_id)}"
        tab = await asyncio.to_thread(self.engine.open_new_tab_sync, port, target_url)
        await self.focus_profile_window(env_id)
        return {"ok": True, "env_id": env_id, "tab": tab}

    @staticmethod
    def _validate_lang_and_tz(lang_raw: str, tz_raw: str) -> tuple[str, str]:
        lang_val = lang_raw.strip()
        tz_val = tz_raw.strip()
        if not lang_val or len(lang_val) > 32 or any(c in lang_val for c in (" ", "\t", "\r", "\n", ";", "\x00")):
            raise ValueError("语言参数格式无效")
        if not tz_val or len(tz_val) > 64 or any(c in tz_val for c in (" ", "\t", "\r", "\n", "\x00")):
            raise ValueError("时区参数格式无效")
        return lang_val, tz_val

    async def create_profile(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("请求体必须为 JSON 对象")
        raw_id = (payload.get("id") or "").strip().lower()
        if raw_id and not cfg.ENV_ID_RE.fullmatch(raw_id):
            raise ValueError("工作区 ID 仅允许小写字母、数字、连字符和下划线（1-32 位）")

        seed_raw = payload.get("seed")
        if isinstance(seed_raw, bool):
            raise ValueError("Seed 必须为正整数")
        if seed_raw in (None, "", 0, "0"):
            seed = self._generate_distinct_seed()
        else:
            try:
                seed = int(seed_raw)
            except (TypeError, ValueError) as exc:
                raise ValueError("Seed 必须为正整数") from exc
            if seed <= 0 or seed > 2_147_483_647:
                raise ValueError("Seed 必须为 1 ~ 2147483647 之间的正整数")

        platform = str(payload.get("platform") if payload.get("platform") is not None else cfg.DEFAULT_PLATFORM).strip().lower()
        if platform not in cfg.ALLOWED_PLATFORMS:
            raise ValueError("platform 仅支持 windows / macos / linux")

        lang_in = str(payload.get("lang") if payload.get("lang") is not None else cfg.DEFAULT_LANG) or cfg.DEFAULT_LANG
        tz_in = str(payload.get("timezone") if payload.get("timezone") is not None else cfg.DEFAULT_TIMEZONE) or cfg.DEFAULT_TIMEZONE
        lang, tz = self._validate_lang_and_tz(lang_in, tz_in)
        dpr = fingerprint_env.normalize_dpr(payload.get("dpr"), strict=True) if "dpr" in payload else cfg.DEFAULT_DPR
        window_size = (
            fingerprint_env.normalize_window_size(payload.get("window_size"), strict=True)
            if "window_size" in payload
            else cfg.DEFAULT_WINDOW_SIZE
        )
        media_device_mode = (
            fingerprint_env.normalize_media_device_mode(payload.get("media_device_mode"), strict=True)
            if "media_device_mode" in payload
            else cfg.DEFAULT_MEDIA_DEVICE_MODE
        )
        canvas_noise = (
            fingerprint_env.normalize_canvas_noise(payload.get("canvas_noise"), strict=True)
            if "canvas_noise" in payload
            else fingerprint_env.default_canvas_noise()
        )

        proxy_raw = payload.get("proxy")
        if proxy_raw is not None and not isinstance(proxy_raw, str):
            raise ValueError("proxy 必须为字符串")
        proxy = (proxy_raw or "").strip()
        if proxy:
            await singbox_relay.SingBoxRelay.probe_ephemeral_startup(proxy)

        tags = cfg.normalize_tags(payload.get("tags"), strict=True) if "tags" in payload else []
        notes = str(payload.get("notes") or "").strip()
        auto_start = bool(payload.get("auto_start", False))
        agent_enabled = bool(payload.get("agent_enabled", False))
        pool_eligible = bool(payload.get("pool_eligible", True))

        async with self.state_lock:
            env_id = raw_id or self._next_env_id()
            if not cfg.ENV_ID_RE.fullmatch(env_id):
                raise ValueError("工作区 ID 仅允许小写字母、数字、连字符和下划线（1-32 位）")
            if self.find_profile(env_id):
                raise ValueError(f"工作区 ID '{env_id}' 已存在")

            short_num = env_id[4:] if env_id.startswith("env-") else env_id
            name = str(payload.get("name") or "").strip() or f"工作区 {short_num}"
            cdp_port = self._allocate_cdp_port()
            user_data_dir = str(cfg.ENVS_DIR / env_id)
            Path(user_data_dir).mkdir(parents=True, exist_ok=True)
            color = cfg.normalize_color(payload.get("color"), len(self.state["profiles"]))

            prof = {
                "id": env_id,
                "name": name,
                "color": color,
                "agent_enabled": agent_enabled,
                "pool_eligible": pool_eligible,
                "seed": seed,
                "platform": platform,
                "lang": lang,
                "timezone": tz,
                "dpr": dpr,
                "window_size": window_size,
                "media_device_mode": media_device_mode,
                "canvas_noise": canvas_noise,
                "proxy": proxy,
                "tags": tags,
                "notes": notes,
                "user_data_dir": user_data_dir,
                "cdp_port": cdp_port,
                "auto_start": auto_start,
                "created_at": cfg.utc_now_iso(),
            }
            self.state["profiles"].append(prof)
            self._reconcile_agent_active()
            self.save_state_sync()

        if payload.get("start_now"):
            await self.start_profile(env_id, focus_window=False)
        return prof

    async def update_profile(self, env_id: str, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("请求体必须为 JSON 对象")

        cfg_lock = self._get_config_lock(env_id)
        async with cfg_lock:
            async with self.state_lock:
                now_mono = time.monotonic()
                self._sweep_expired_locked(now_mono)
                prof_cur = self.find_profile(env_id)
                if not prof_cur:
                    raise KeyError(f"工作区 '{env_id}' 不存在")
                old_prof = copy.deepcopy(prof_cur)
                rt_init = self.runtimes.get(env_id)
                was_running = bool(rt_init is not None and rt_init.proc.returncode is None)

            # Full-field transactional pre-validation (ZERO mutation before every field passes!)
            staged: dict = {}

            if "name" in payload:
                if not isinstance(payload["name"], str) or not payload["name"].strip():
                    raise ValueError("环境名称不能为空")
                staged["name"] = payload["name"].strip()

            if "color" in payload:
                if payload["color"] is None or not str(payload["color"]).strip():
                    raise ValueError("颜色标识不能为空")
                staged["color"] = cfg.normalize_color(str(payload["color"]), 0)

            if "seed" in payload:
                raw_seed = payload["seed"]
                if isinstance(raw_seed, bool) or raw_seed in (None, ""):
                    raise ValueError("Seed 必须为正整数")
                try:
                    seed_val = int(raw_seed)
                except (TypeError, ValueError) as exc:
                    raise ValueError("Seed 必须为正整数") from exc
                if seed_val <= 0 or seed_val > 2_147_483_647:
                    raise ValueError("Seed 必须为 1 ~ 2147483647 之间的正整数")
                staged["seed"] = seed_val

            if "platform" in payload:
                plat = str(payload["platform"] or "").strip().lower()
                if plat not in cfg.ALLOWED_PLATFORMS:
                    raise ValueError("platform 仅支持 windows / macos / linux")
                staged["platform"] = plat

            if "lang" in payload:
                if not isinstance(payload["lang"], str):
                    raise ValueError("语言参数必须为字符串")
                lang_val, _ = self._validate_lang_and_tz(payload["lang"], old_prof.get("timezone") or cfg.DEFAULT_TIMEZONE)
                staged["lang"] = lang_val

            if "timezone" in payload:
                if not isinstance(payload["timezone"], str):
                    raise ValueError("时区参数必须为字符串")
                _, tz_val = self._validate_lang_and_tz(old_prof.get("lang") or cfg.DEFAULT_LANG, payload["timezone"])
                staged["timezone"] = tz_val

            if "dpr" in payload:
                staged["dpr"] = fingerprint_env.normalize_dpr(payload["dpr"], strict=True)

            if "window_size" in payload:
                staged["window_size"] = fingerprint_env.normalize_window_size(payload["window_size"], strict=True)

            if "media_device_mode" in payload:
                staged["media_device_mode"] = fingerprint_env.normalize_media_device_mode(
                    payload["media_device_mode"], strict=True
                )

            if "canvas_noise" in payload:
                staged["canvas_noise"] = fingerprint_env.normalize_canvas_noise(
                    payload["canvas_noise"], strict=True
                )

            if "tags" in payload:
                staged["tags"] = cfg.normalize_tags(payload["tags"], strict=True)

            if "notes" in payload:
                if payload["notes"] is None or not isinstance(payload["notes"], str):
                    raise ValueError("备注必须为字符串")
                staged["notes"] = payload["notes"].strip()

            if "auto_start" in payload:
                if not isinstance(payload["auto_start"], bool):
                    staged["auto_start"] = bool(payload["auto_start"])
                else:
                    staged["auto_start"] = payload["auto_start"]

            if "agent_enabled" in payload:
                staged["agent_enabled"] = bool(payload["agent_enabled"])

            if "pool_eligible" in payload:
                staged["pool_eligible"] = bool(payload["pool_eligible"])

            want_immediate_restart = bool(payload.get("apply_immediately", False))
            force_restart = bool(payload.get("force", False))

            old_proxy = (old_prof.get("proxy") or "").strip()
            rt_peek = self.runtimes.get(env_id)
            relay_unhealthy = bool(
                rt_peek and rt_peek.proc.returncode is None and rt_peek.relay is not None and not rt_peek.relay.is_alive()
            )
            if "proxy" in payload:
                if payload["proxy"] is None:
                    new_proxy = ""
                elif isinstance(payload["proxy"], str):
                    new_proxy = payload["proxy"].strip()
                else:
                    raise ValueError("proxy 必须为字符串")

                if old_proxy and new_proxy == proxy_parser.mask_proxy_url(old_proxy):
                    new_proxy = old_proxy

                if new_proxy:
                    proxy_parser.parse_proxy_url(new_proxy)
                if new_proxy and (new_proxy != old_proxy or relay_unhealthy):
                    await singbox_relay.SingBoxRelay.probe_ephemeral_startup(new_proxy)
                staged["proxy"] = new_proxy

            next_focus: str | None = None
            need_runtime_lock = bool(want_immediate_restart or ("proxy" in staged))

            if need_runtime_lock:
                prof_lock = self._get_profile_lock(env_id)
                async with prof_lock:
                    if want_immediate_restart:
                        async with self.state_lock:
                            now_mono = time.monotonic()
                            self._sweep_expired_locked(now_mono)
                            prof = self.find_profile(env_id)
                            if not prof:
                                raise KeyError(f"工作区 '{env_id}' 不存在")
                            if not force_restart:
                                has_usage, usage_kind = self._has_active_agent_usage_locked(env_id, now_mono)
                                if has_usage:
                                    raise cfg.ConflictError(
                                        f"工作区 '{env_id}' 当前存在活跃租约、直连会话或待人工接管状态 ({usage_kind})，拒绝非强制立即重启",
                                        "ENV_ACTIVE_LEASE",
                                        {"env_id": env_id, "usage": usage_kind},
                                    )
                            old_prof = copy.deepcopy(prof)
                            rt_cur = self.runtimes.get(env_id)
                            was_running = bool(rt_cur is not None and rt_cur.proc.returncode is None)
                            was_enabled = bool(prof.get("agent_enabled", False))
                            prof.update(staged)
                            if force_restart or (was_enabled and not bool(prof.get("agent_enabled", False))):
                                next_focus = self._purge_env_agent_state_locked(env_id, clear_handoff=True)
                                self.ws_stats.pop(env_id, None)
                            else:
                                self._bump_epoch_locked(env_id)
                            self._reconcile_agent_active()
                            self.save_state_sync()

                        if was_running:
                            try:
                                await self._stop_profile_locked(env_id, preserve_lease=True, bump_epoch=False)
                                prof = await self._start_profile_locked(env_id, focus_window=False, from_agent=False)
                            except Exception as apply_exc:
                                async with self.state_lock:
                                    cur_prof = self.find_profile(env_id)
                                    if cur_prof is not None:
                                        cur_prof.clear()
                                        cur_prof.update(copy.deepcopy(old_prof))
                                    self._bump_epoch_locked(env_id)
                                    self._reconcile_agent_active()
                                    self.save_state_sync()
                                try:
                                    await self._start_profile_locked(env_id, focus_window=False, from_agent=False)
                                except Exception as rb_exc:
                                    raise RuntimeError(
                                        f"立即应用新配置失败，且自动回滚恢复原工作区运行态异常: {apply_exc}; 恢复错误: {rb_exc}"
                                    ) from apply_exc
                                raise RuntimeError(
                                    f"立即应用新配置失败，已自动回滚并恢复原工作区运行态: {apply_exc}"
                                ) from apply_exc
                    else:
                        rt = self.runtimes.get(env_id)
                        running = rt is not None and rt.proc.returncode is None
                        if (
                            running
                            and rt is not None
                            and rt.relay is not None
                            and rt.launched_proxy
                            and "proxy" in staged
                            and staged["proxy"] != ""
                            and (staged["proxy"] != rt.launched_proxy or not rt.relay.is_alive())
                        ):
                            prev_launched = rt.launched_proxy
                            try:
                                await rt.relay.switch_upstream_with_rollback(
                                    staged["proxy"],
                                    fallback_proxy_url=prev_launched,
                                )
                            except RuntimeError:
                                if rt.proc.returncode is None:
                                    raise
                            else:
                                if rt.proc.returncode is None:
                                    rt.launched_proxy = staged["proxy"]
                                    cfg.log(f"工作区 {env_id} 代理节点已平滑热切换 ({proxy_parser.mask_proxy_url(staged['proxy'])})")
                            finally:
                                if rt.proc.returncode is not None:
                                    await rt.relay.stop()

                        async with self.state_lock:
                            prof = self.find_profile(env_id)
                            if not prof:
                                raise KeyError(f"工作区 '{env_id}' 不存在")
                            was_enabled = bool(prof.get("agent_enabled", False))
                            prof.update(staged)
                            if was_enabled and not bool(prof.get("agent_enabled", False)):
                                next_focus = self._purge_env_agent_state_locked(env_id, clear_handoff=True)
                            self._reconcile_agent_active()
                            self.save_state_sync()
            else:
                # Direct <-> Proxy while running keeps rt.relay intact and marks pending_restart until browser restart.
                async with self.state_lock:
                    prof = self.find_profile(env_id)
                    if not prof:
                        raise KeyError(f"工作区 '{env_id}' 不存在")
                    was_enabled = bool(prof.get("agent_enabled", False))
                    prof.update(staged)
                    if was_enabled and not bool(prof.get("agent_enabled", False)):
                        next_focus = self._purge_env_agent_state_locked(env_id, clear_handoff=True)
                    self._reconcile_agent_active()
                    self.save_state_sync()

            if next_focus:
                await self.focus_profile_window(next_focus)
            if "agent_enabled" in staged or (want_immediate_restart and force_restart):
                await self._sync_handoff_x11(focus_head=bool(next_focus))
            if want_immediate_restart and was_running:
                await self._post_start_focus(env_id, focus_window=False, from_agent=False)
            return prof

    async def delete_profile(self, env_id: str) -> None:
        if env_id == "env-01":
            raise ValueError("默认工作区 env-01 绑定主持久化目录，受保护不可删除")
        cfg_lock = self._get_config_lock(env_id)
        prof_lock = self._get_profile_lock(env_id)
        next_focus: str | None = None
        async with cfg_lock:
            async with prof_lock:
                async with self.state_lock:
                    if not self.find_profile(env_id):
                        raise KeyError(f"工作区 '{env_id}' 不存在")
                await self._stop_profile_locked(env_id, preserve_lease=False)
                async with self.state_lock:
                    prof = self.find_profile(env_id)
                    if not prof:
                        raise KeyError(f"工作区 '{env_id}' 不存在")
                    next_focus = self._purge_env_agent_state_locked(env_id, clear_handoff=True)
                    self.handoffs.pop(env_id, None)
                    self.handoff_events.pop(env_id, None)
                    self.ws_stats.pop(env_id, None)
                    udir = Path(prof["user_data_dir"]).resolve()
                    self.state["profiles"] = [p for p in self.state["profiles"] if p["id"] != env_id]
                    self._reconcile_agent_active()
                    self.save_state_sync()
        envs_root = cfg.ENVS_DIR.resolve()
        if envs_root in udir.parents and udir.exists():
            shutil.rmtree(udir, ignore_errors=True)
        if next_focus:
            await self.focus_profile_window(next_focus)
        await self._sync_handoff_x11(focus_head=bool(next_focus))

    async def run_decor_loop(self) -> None:
        if not Path(cfg.DECOR_BIN).is_file():
            return
        while not self.shutting_down:
            try:
                decor_env_extra: dict[str, str] = {"DISPLAY": ":99"}
                if cfg.INTERNAL_TOKEN_FILE.is_file():
                    decor_env_extra["FP_INTERNAL_TOKEN_FILE"] = str(cfg.INTERNAL_TOKEN_FILE)
                else:
                    decor_env_extra["MANAGER_INTERNAL_TOKEN"] = self.internal_token
                self.decor_proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    cfg.DECOR_BIN,
                    env=cfg._scrubbed_child_env(decor_env_extra),
                )
                code = await self.decor_proc.wait()
                if not self.shutting_down:
                    cfg.log(f"边框装饰进程 fp_decor 退出 (code={code})，2秒后重启")
                    await asyncio.sleep(2.0)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                cfg.log(f"启动 fp_decor 异常: {exc}")
                await asyncio.sleep(2.0)

    async def shutdown_all(self) -> None:
        self.shutting_down = True
        cfg.log("收到停止信号，正在有序关闭所有浏览器工作区以刷写 Cookie 与配置...")
        if self.decor_proc and self.decor_proc.returncode is None:
            try:
                self.decor_proc.terminate()
                await asyncio.wait_for(self.decor_proc.wait(), timeout=2.0)
            except Exception:
                pass
        ids = list(dict.fromkeys(list(self.runtimes.keys()) + list(self.cdp_bridges.keys())))
        await asyncio.gather(*(self.stop_profile(eid) for eid in ids), return_exceptions=True)
        rem_bridges = list(self.cdp_bridges.keys())
        if rem_bridges:
            await asyncio.gather(*(self._stop_cdp_bridge(eid) for eid in rem_bridges), return_exceptions=True)
