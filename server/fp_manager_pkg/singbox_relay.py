"""Local proxy relay supervisor (sing-box default + Xray-core auto-fallback), hot-switch rollback, and probing."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import secrets
import socket
import time
import urllib.error
import urllib.request

from . import config as cfg
from .proxy_parser import build_relay_config, parse_proxy_url


def _relay_exec_cmd(engine: str, action: str, cfg_path: Path) -> tuple[str, list[str]]:
    if engine == "xray":
        if action == "check":
            return cfg.XRAY_BIN, ["run", "-test", "-c", str(cfg_path)]
        return cfg.XRAY_BIN, ["run", "-c", str(cfg_path)]
    if action == "check":
        return cfg.SINGBOX_BIN, ["check", "-c", str(cfg_path)]
    return cfg.SINGBOX_BIN, ["run", "-c", str(cfg_path)]


def _write_0600_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw_bytes = (json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    tmp_path = Path(f"{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            try:
                os.chmod(fd, 0o600)
            except (OSError, NotImplementedError, TypeError):
                pass
            os.write(fd, raw_bytes)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _allocate_ephemeral_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class SingBoxRelay:
    """Loopback HTTP proxy listener backed by sing-box (with automatic Xray-core fallback for VLESS encryption/xhttp)."""

    def __init__(self, listen_port: int, proxy_url: str, config_path: Path | None = None):
        self.listen_port = int(listen_port)
        self.proxy_url = proxy_url
        self.cfg = parse_proxy_url(proxy_url)
        self.relay_engine: str = str(self.cfg.get("relay_engine") or "sing-box")
        self.config_path = config_path or (
            cfg.SINGBOX_TMP_DIR / f"fp-sb-port-{self.listen_port}-{secrets.token_hex(4)}.json"
        )
        self.proc: asyncio.subprocess.Process | None = None
        self._op_lock = asyncio.Lock()
        self._stderr_tail: list[str] = []
        self._stderr_task: asyncio.Task | None = None
        self._monitor_task: asyncio.Task | None = None
        self._want_running = False
        self._generation = 0
        self.unexpected_exit = False
        self.last_error = ""
        self._auto_restart_attempted = False

    @classmethod
    async def validate_proxy_config(cls, proxy_url: str) -> dict:
        engine, relay_cfg = build_relay_config(19999, proxy_url)
        chk_path = cfg.SINGBOX_TMP_DIR / f"fp-sb-chk-{secrets.token_hex(8)}.json"
        _write_0600_json(chk_path, relay_cfg)
        bin_path, cmd_args = _relay_exec_cmd(engine, "check", chk_path)
        try:
            try:
                proc = await asyncio.create_subprocess_exec(
                    bin_path,
                    *cmd_args,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=cfg._scrubbed_child_env(),
                )
            except FileNotFoundError as exc:
                default_bin = "/usr/local/bin/xray" if engine == "xray" else "/usr/local/bin/sing-box"
                if os.name == "nt" and bin_path == default_bin:
                    return relay_cfg
                raise ValueError(f"未找到 {engine} 可执行文件，无法校验代理配置") from exc
            try:
                out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            except asyncio.TimeoutError as exc:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
                raise ValueError(f"{engine} 配置校验超时") from exc
            if proc.returncode != 0:
                detail_b = err_b if (err_b and err_b.strip()) else out_b
                detail = (detail_b or b"").decode("utf-8", "replace").strip()[:200]
                raise ValueError(f"代理节点未通过 {engine} 配置校验: {detail or f'exit={proc.returncode}'}")
            return relay_cfg
        finally:
            for p in (chk_path, chk_path.with_name(chk_path.name + ".tmp")):
                try:
                    p.unlink(missing_ok=True)
                except Exception:
                    pass

    @classmethod
    async def probe_ephemeral_startup(cls, proxy_url: str) -> None:
        await cls.validate_proxy_config(proxy_url)
        eph_port = _allocate_ephemeral_loopback_port()
        eph_cfg = cfg.SINGBOX_TMP_DIR / f"fp-sb-probe-{secrets.token_hex(8)}.json"
        probe = cls(eph_port, proxy_url, config_path=eph_cfg)
        try:
            await probe.start()
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"新代理节点试启动监听失败: {exc}") from exc
        finally:
            await probe.stop()

    def is_alive(self) -> bool:
        return bool(
            self._want_running
            and not self.unexpected_exit
            and self.proc is not None
            and self.proc.returncode is None
        )

    def _cleanup_files(self) -> None:
        for p in (self.config_path, self.config_path.with_name(self.config_path.name + ".tmp")):
            try:
                p.unlink(missing_ok=True)
            except Exception:
                pass

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        if proc.stderr is None:
            return
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                txt = line.decode("utf-8", "replace").strip()
                if txt:
                    self._stderr_tail.append(txt[:240])
                    if len(self._stderr_tail) > 8:
                        self._stderr_tail = self._stderr_tail[-8:]
        except Exception:
            pass

    async def _monitor_proc(self, proc: asyncio.subprocess.Process, gen: int) -> None:
        try:
            rc = await proc.wait()
        except asyncio.CancelledError:
            return
        except Exception:
            return
        async with self._op_lock:
            if not self._want_running or self._generation != gen or self.proc is not proc:
                return
            if self._monitor_task is asyncio.current_task():
                self._monitor_task = None
            tail = "; ".join(self._stderr_tail[-2:]) if self._stderr_tail else f"code={rc}"
            self.proc = None
            self.unexpected_exit = True
            self.last_error = f"本地代理中继异常退出 ({tail})"
            self._cleanup_files()
            cfg.log(f"代理中继端口 {self.listen_port} 进程意外退出 ({tail})")
            auto_recover = os.environ.get("FP_RELAY_AUTO_RESTART", "").strip().lower() in ("1", "true", "yes", "on")
            if auto_recover and not self._auto_restart_attempted:
                self._auto_restart_attempted = True
                try:
                    engine, relay_cfg = build_relay_config(self.listen_port, self.proxy_url)
                    self._generation += 1
                    await self._spawn_locked(engine, relay_cfg)
                    self.unexpected_exit = False
                    self.last_error = ""
                    cfg.log(f"代理中继端口 {self.listen_port} 已自动恢复监听 ({engine})")
                except Exception as exc:
                    self.unexpected_exit = True
                    self.last_error = f"本地代理中继异常退出且自动恢复失败: {exc}"

    async def _terminate_proc_locked(self) -> None:
        self._generation += 1
        proc = self.proc
        self.proc = None
        cur_task = asyncio.current_task()
        if self._monitor_task is not None:
            if self._monitor_task is not cur_task:
                self._monitor_task.cancel()
            self._monitor_task = None
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=2.5)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
            except ProcessLookupError:
                pass
        if self._stderr_task is not None:
            try:
                await asyncio.wait_for(self._stderr_task, timeout=0.5)
            except Exception:
                self._stderr_task.cancel()
            self._stderr_task = None

    async def _spawn_locked(self, engine: str, relay_cfg: dict) -> None:
        _write_0600_json(self.config_path, relay_cfg)
        self._stderr_tail = []
        cur_gen = self._generation
        bin_path, cmd_args = _relay_exec_cmd(engine, "run", self.config_path)
        try:
            proc = await asyncio.create_subprocess_exec(
                bin_path,
                *cmd_args,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                env=cfg._scrubbed_child_env(),
            )
        except Exception:
            self._cleanup_files()
            raise
        self.proc = proc
        self.relay_engine = engine
        self._stderr_task = asyncio.create_task(self._drain_stderr(proc))

        deadline = time.monotonic() + 4.5
        ready = False
        while time.monotonic() < deadline:
            if proc.returncode is not None:
                err_hint = "; ".join(self._stderr_tail[-2:]) if self._stderr_tail else f"code={proc.returncode}"
                await self._terminate_proc_locked()
                self._cleanup_files()
                raise RuntimeError(f"本地代理中继进程启动失败 ({engine}: {err_hint})")
            try:
                _r, w = await asyncio.wait_for(
                    asyncio.open_connection("127.0.0.1", self.listen_port),
                    timeout=0.25,
                )
                w.close()
                try:
                    await w.wait_closed()
                except Exception:
                    pass
                ready = True
                break
            except Exception:
                await asyncio.sleep(0.025)

        if not ready:
            await self._terminate_proc_locked()
            self._cleanup_files()
            raise RuntimeError(f"本地代理中继端口 {self.listen_port} 就绪超时 ({engine})")

        self.unexpected_exit = False
        self.last_error = ""
        self._monitor_task = asyncio.create_task(self._monitor_proc(proc, cur_gen))

    async def start(self) -> None:
        engine, relay_cfg = build_relay_config(self.listen_port, self.proxy_url)
        async with self._op_lock:
            self._want_running = True
            self._auto_restart_attempted = False
            await self._terminate_proc_locked()
            await self._spawn_locked(engine, relay_cfg)

    async def switch_upstream_with_rollback(self, new_proxy_url: str, fallback_proxy_url: str) -> None:
        new_cfg = parse_proxy_url(new_proxy_url)
        new_engine, new_relay_cfg = build_relay_config(self.listen_port, new_proxy_url)
        async with self._op_lock:
            if not self._want_running:
                raise RuntimeError("代理中继已停止，取消热切换")
            await self._terminate_proc_locked()
            try:
                await self._spawn_locked(new_engine, new_relay_cfg)
                self.proxy_url = new_proxy_url
                self.cfg = new_cfg
                self.relay_engine = new_engine
                self._auto_restart_attempted = False
            except Exception as switch_exc:
                fb_url = (fallback_proxy_url or self.proxy_url).strip()
                try:
                    fb_cfg = parse_proxy_url(fb_url)
                    fb_engine, fb_relay_cfg = build_relay_config(self.listen_port, fb_url)
                    await self._terminate_proc_locked()
                    await self._spawn_locked(fb_engine, fb_relay_cfg)
                    self.proxy_url = fb_url
                    self.cfg = fb_cfg
                    self.relay_engine = fb_engine
                    self.unexpected_exit = False
                    self.last_error = ""
                except Exception as rb_exc:
                    self.unexpected_exit = True
                    self.last_error = f"代理热切换失败且回滚异常: {rb_exc}"
                    raise RuntimeError(
                        f"代理节点切换失败且原节点回滚异常: {switch_exc}; 回滚错误: {rb_exc}"
                    ) from switch_exc
                raise ValueError(
                    f"新代理节点在固定中继端口启动失败，已无损自动回滚至原代理节点: {switch_exc}"
                ) from switch_exc

    async def update_upstream(self, proxy_url: str) -> None:
        await self.switch_upstream_with_rollback(proxy_url, fallback_proxy_url=self.proxy_url)

    async def stop(self) -> None:
        async with self._op_lock:
            self._want_running = False
            self.unexpected_exit = False
            self.last_error = ""
            await self._terminate_proc_locked()
            self._cleanup_files()


LocalProxyRelay = SingBoxRelay


def _probe_via_local_http_proxy(local_port: int, timeout: float = 9.0) -> tuple[str, int]:
    proxy_url = f"http://127.0.0.1:{local_port}"
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
    )
    probes = [
        ("http://api.ipify.org/?format=json", "json"),
        ("http://checkip.amazonaws.com/", "text"),
    ]
    last_err: str = "连接超时或无响应"
    deadline = time.monotonic() + max(0.5, float(timeout))
    for idx, (target_url, fmt) in enumerate(probes):
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        left_probes = len(probes) - idx
        per_probe_tmo = rem if left_probes == 1 else max(0.2, rem * 0.6)
        t0 = time.monotonic()
        req = urllib.request.Request(
            target_url,
            headers={"User-Agent": "curl/8.0", "Connection": "close"},
        )
        try:
            with opener.open(req, timeout=per_probe_tmo) as resp:
                raw = resp.read(16384).decode("utf-8", "replace").strip()
                elapsed_ms = max(1, round((time.monotonic() - t0) * 1000))
                if fmt == "json":
                    ip_val = str(json.loads(raw).get("ip") or "").strip()
                else:
                    ip_val = raw.splitlines()[0].strip() if raw else ""
                if ip_val:
                    return ip_val, elapsed_ms
        except urllib.error.HTTPError as he:
            last_err = f"上游代理连接失败 (HTTP {he.code})"
            if he.code == 502:
                break
        except Exception as exc:
            last_err = str(exc)
    raise ConnectionError(last_err)


async def test_proxy_connectivity(proxy_url: str) -> dict:
    cfg_parsed = parse_proxy_url(proxy_url)
    temp_port = _allocate_ephemeral_loopback_port()
    temp_cfg_path = cfg.SINGBOX_TMP_DIR / f"fp-sb-test-{secrets.token_hex(8)}.json"
    relay = SingBoxRelay(temp_port, proxy_url, config_path=temp_cfg_path)
    try:
        await relay.start()
        ip_val, elapsed_ms = await asyncio.to_thread(_probe_via_local_http_proxy, temp_port, 9.0)
        return {
            "ok": True,
            "exit_ip": ip_val,
            "exit_info": ip_val,
            "latency_ms": elapsed_ms,
            "scheme": cfg_parsed["scheme"],
            "relay_engine": str(cfg_parsed.get("relay_engine") or "sing-box"),
        }
    except ValueError:
        raise
    except Exception as exc:
        return {
            "ok": False,
            "error": str(exc),
            "scheme": cfg_parsed["scheme"],
            "relay_engine": str(cfg_parsed.get("relay_engine") or "sing-box"),
        }
    finally:
        await relay.stop()
