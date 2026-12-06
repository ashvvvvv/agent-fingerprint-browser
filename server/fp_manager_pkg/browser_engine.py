"""Pluggable Chromium browser engine adapters (default Apostate Chromium 155 + legacy Adryfish 150)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import ipaddress
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
from typing import Any
import urllib.error
import urllib.parse

try:
    import pwd  # type: ignore[import-not-found]
except ImportError:
    pwd = None  # type: ignore[assignment]

from . import config as cfg
from . import fingerprint_env

_SANDBOX_AUTO_CACHE: dict[str, bool] = {}


def resolve_browser_user() -> tuple[str | None, str | None, str | None]:
    """Resolve optional dedicated non-root Linux user for Chromium processes (enables WebGPU & UID isolation)."""
    if pwd is None or os.name == "nt" or not hasattr(os, "geteuid"):
        return None, None, None
    try:
        if os.geteuid() != 0:
            return None, None, None
    except OSError:
        return None, None, None
    want = (os.environ.get("FP_BROWSER_USER") or cfg.FP_BROWSER_USER or "").strip()
    if not want or want == "root":
        return None, None, None
    try:
        pw = pwd.getpwnam(want)
    except KeyError:
        return None, None, None
    return pw.pw_name, str(pw.pw_gid), pw.pw_dir


def _probe_userns_sandbox(browser_user: str | None) -> bool:
    """Return True if unprivileged user namespaces are usable for Chromium's real sandbox."""
    if os.name == "nt":
        return False
    cache_key = browser_user or "__self__"
    if cache_key in _SANDBOX_AUTO_CACHE:
        return _SANDBOX_AUTO_CACHE[cache_key]

    usable = False
    try:
        aa_flag = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
        if aa_flag.is_file() and aa_flag.read_text(encoding="utf-8").strip() == "1":
            _SANDBOX_AUTO_CACHE[cache_key] = False
            return False
    except OSError:
        pass

    try:
        kw: dict[str, Any] = {
            "capture_output": True,
            "timeout": 2.0,
            "env": cfg._scrubbed_child_env(),
        }
        if browser_user and pwd is not None and hasattr(os, "geteuid") and os.geteuid() == 0:
            pw = pwd.getpwnam(browser_user)
            kw["user"] = pw.pw_uid
            kw["group"] = pw.pw_gid
        res = subprocess.run(["unshare", "-Ur", "true"], **kw)
        usable = res.returncode == 0
    except Exception:
        usable = False

    _SANDBOX_AUTO_CACHE[cache_key] = usable
    return usable


def should_use_sandbox(browser_user: str | None) -> bool:
    """Determine whether Chromium should launch with its real sandbox (omitting --no-sandbox)."""
    if os.name == "nt":
        return False
    if browser_user is None and hasattr(os, "geteuid"):
        try:
            if os.geteuid() == 0:
                return False
        except OSError:
            return False
    mode = (os.environ.get("FP_USE_SANDBOX") or cfg.FP_USE_SANDBOX or "auto").strip().lower()
    if mode in ("0", "false", "no", "off"):
        return False
    if mode in ("1", "true", "yes", "on"):
        return True
    return _probe_userns_sandbox(browser_user)


def ensure_dir_owned_by_browser_user(user_data_dir: Path, browser_user: str | None) -> None:
    """Ensure workspace files touched by root manager are writable by the dedicated browser user."""
    if not browser_user or pwd is None or os.name == "nt" or not hasattr(os, "geteuid"):
        return
    try:
        if os.geteuid() != 0:
            return
        pw = pwd.getpwnam(browser_user)
        uid, gid = pw.pw_uid, pw.pw_gid
    except (KeyError, OSError):
        return

    targets = (
        user_data_dir,
        user_data_dir / "Default",
        user_data_dir / "Default" / "Preferences",
        user_data_dir / "Local State",
        user_data_dir / "apostate",
    )
    for target in targets:
        try:
            if target.exists() and not target.is_symlink():
                os.chown(target, uid, gid)
        except OSError:
            pass


@dataclass(frozen=True)
class BrowserLaunchSpec:
    """Resolved launch specification produced by a browser engine adapter."""

    binary: str
    args: list[str]
    env: dict[str, str]
    eff_dpr: float
    eff_window_size: str
    eff_media_mode: str
    runtime_metadata: dict[str, Any] = field(default_factory=dict)
    user: str | None = None
    group: str | None = None


class BrowserEngineAdapter:
    """Base contract for Chromium-compatible fingerprint browser kernels."""

    engine_id: str = "chromium-base"
    window_wm_classes: tuple[bytes, ...] = (b"chromium-browser", b"chrome")
    startup_url: str = "about:blank"
    webrtc_policy_flag: str = "--webrtc-ip-handling-policy=disable_non_proxied_udp"
    use_platform_fontconfig: bool = True

    @staticmethod
    def prepare_chromium_profile_dir(user_data_dir: Path, prof: dict | None = None) -> None:
        """Clean stale Chromium lock files and apply theme/locale/media preferences."""
        user_data_dir.mkdir(parents=True, exist_ok=True)
        (user_data_dir / "Default").mkdir(parents=True, exist_ok=True)
        for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            lp = user_data_dir / lock_name
            try:
                if lp.is_symlink() or lp.exists():
                    lp.unlink()
            except Exception:
                pass

        # Strip any Linux WidevineCdm downloaded into user_data_dir by Chromium's component updater:
        # on Linux, Widevine leaks "Linux x86-64" inside EME handshakes (triggers iphey "(whale)" & FPJS anti_detect).
        wv_dir = user_data_dir / "WidevineCdm"
        try:
            if wv_dir.is_symlink() or wv_dir.is_file():
                wv_dir.unlink(missing_ok=True)
            elif wv_dir.is_dir():
                shutil.rmtree(wv_dir, ignore_errors=True)
        except Exception:
            pass

        color_hex = cfg.resolve_color_hex(prof.get("color") if prof else "blue")
        sk_color = cfg.hex_to_skcolor(color_hex)
        display_name = f"[{prof['id']}] {prof['name']}" if prof else "env-01"
        accept_langs = fingerprint_env.build_accept_languages(prof.get("lang") if prof else cfg.DEFAULT_LANG)

        prefs_file = user_data_dir / "Default" / "Preferences"
        try:
            data = json.loads(prefs_file.read_text(encoding="utf-8")) if prefs_file.is_file() else {}
            psec = data.setdefault("profile", {})
            psec["exit_type"] = "Normal"
            psec["exited_cleanly"] = True
            psec["name"] = display_name
            psec["using_default_name"] = False
            intl_sec = data.setdefault("intl", {})
            intl_sec["accept_languages"] = accept_langs
            intl_sec["selected_languages"] = accept_langs
            data.setdefault("extensions", {}).setdefault("theme", {})["system_theme"] = 0
            brw = data.setdefault("browser", {})
            brw["custom_chrome_frame"] = True
            if prof is not None and fingerprint_env.parse_window_size(prof.get("window_size")) is not None:
                brw.pop("window_placement", None)
            media_mode = fingerprint_env.normalize_media_device_mode(
                prof.get("media_device_mode") if prof else cfg.DEFAULT_MEDIA_DEVICE_MODE
            )
            cvals = psec.setdefault("default_content_setting_values", {})
            if media_mode == "none":
                cvals["media_stream_mic"] = 2
                cvals["media_stream_camera"] = 2
            else:
                if cvals.get("media_stream_mic") == 2:
                    cvals.pop("media_stream_mic", None)
                if cvals.get("media_stream_camera") == 2:
                    cvals.pop("media_stream_camera", None)
            brw["theme"] = {
                "color_scheme2": 1,
                "follows_system_colors": False,
                "is_grayscale2": False,
                "user_color2": sk_color,
                "color_variant2": 3,
            }
            data.setdefault("autogenerated", {}).setdefault("theme", {})["color"] = sk_color
            cfg._atomic_write_json(prefs_file, data)
        except Exception as exc:
            cfg.log(f"Preferences 主题与清理跳过 ({prefs_file}): {exc}")

        local_state_file = user_data_dir / "Local State"
        try:
            ls_data = json.loads(local_state_file.read_text(encoding="utf-8")) if local_state_file.is_file() else {}
            dinfo = ls_data.setdefault("profile", {}).setdefault("info_cache", {}).setdefault("Default", {})
            dinfo["name"] = display_name
            dinfo["is_using_default_name"] = False
            dinfo["profile_color_seed"] = sk_color
            dinfo["profile_highlight_color"] = sk_color
            cfg._atomic_write_json(local_state_file, ls_data)
        except Exception as exc:
            cfg.log(f"Local State 主题写入跳过 ({local_state_file}): {exc}")

        browser_user, _, _ = resolve_browser_user()
        ensure_dir_owned_by_browser_user(user_data_dir, browser_user)

    def prepare_profile_dir(self, user_data_dir: Path, prof: dict | None = None) -> None:
        self.prepare_chromium_profile_dir(user_data_dir, prof)

    def build_common_chromium_args(
        self,
        prof_snap: dict,
        *,
        eff_dpr: float,
        eff_media_mode: str,
        disp_geom: dict,
        relay_port: int | None,
        use_sandbox: bool = False,
    ) -> list[str]:
        args = ["--hide-crash-restore-bubble"]
        if not use_sandbox:
            args.append("--no-sandbox")
        args.extend([
            self.webrtc_policy_flag,
            "--enable-unsafe-swiftshader",
            "--use-gl=angle",
            f"--use-angle={cfg.GL_BACKEND}",
            "--ignore-gpu-blocklist",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disable-background-timer-throttling",
            "--remote-debugging-address=127.0.0.1",
            f"--remote-debugging-port={prof_snap['cdp_port']}",
            f"--user-data-dir={prof_snap['user_data_dir']}",
            "--no-first-run",
            "--no-default-browser-check",
        ])
        if eff_media_mode == "fake":
            args.append("--use-fake-device-for-media-stream")
        if abs(eff_dpr - 1.0) > 1e-6:
            args.append(f"--force-device-scale-factor={eff_dpr:g}")
        if disp_geom["win_rect"] is not None:
            ww, wh, wx, wy = disp_geom["win_rect"]
            args.append(f"--window-size={ww},{wh}")
            args.append(f"--window-position={wx},{wy}")
        else:
            args.append("--start-maximized")
        if relay_port is not None:
            args.append(f"--proxy-server=http://127.0.0.1:{relay_port}")
            args.append("--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1 , EXCLUDE localhost , EXCLUDE ::1")
        return args

    def build_fingerprint_args(self, prof_snap: dict) -> list[str]:
        raise NotImplementedError

    def build_child_env(
        self,
        prof_snap: dict,
        *,
        browser_user: str | None = None,
        browser_home: str | None = None,
    ) -> dict[str, str]:
        primary_lang = fingerprint_env.extract_primary_lang(prof_snap.get("lang"))
        locale_env_updates, remove_lc_all = fingerprint_env.build_child_locale_env(primary_lang)
        extra_env: dict[str, str] = {
            "DISPLAY": ":99",
            "TZ": prof_snap["timezone"],
            "GOOGLE_API_KEY": "no",
            "GOOGLE_DEFAULT_CLIENT_ID": "no",
            "GOOGLE_DEFAULT_CLIENT_SECRET": "no",
        }
        if browser_user and browser_home:
            extra_env.update({
                "HOME": browser_home,
                "USER": browser_user,
                "LOGNAME": browser_user,
                "XDG_RUNTIME_DIR": f"/tmp/runtime-{browser_user}",
                "XDG_CONFIG_HOME": f"{browser_home}/.config",
                "XDG_CACHE_HOME": f"{browser_home}/.cache",
            })
        child_env = cfg._scrubbed_child_env(extra_env)
        if remove_lc_all:
            child_env.pop("LC_ALL", None)
        child_env.update(locale_env_updates)
        if self.use_platform_fontconfig:
            fontconfig_path = fingerprint_env.ensure_platform_fontconfig(prof_snap.get("platform") or cfg.DEFAULT_PLATFORM)
            if fontconfig_path is not None:
                child_env["FONTCONFIG_FILE"] = str(fontconfig_path)
        else:
            child_env.pop("FONTCONFIG_FILE", None)
        return child_env

    def build_launch_spec(self, prof_snap: dict, *, relay_port: int | None = None) -> BrowserLaunchSpec:
        eff_dpr = fingerprint_env.normalize_dpr(prof_snap.get("dpr"))
        eff_win_size = fingerprint_env.normalize_window_size(prof_snap.get("window_size"))
        eff_media_mode = fingerprint_env.normalize_media_device_mode(prof_snap.get("media_device_mode"))
        disp_geom = fingerprint_env.compute_effective_display(eff_dpr, eff_win_size)
        browser_user, browser_group, browser_home = resolve_browser_user()
        use_sandbox = should_use_sandbox(browser_user)

        common_args = self.build_common_chromium_args(
            prof_snap,
            eff_dpr=eff_dpr,
            eff_media_mode=eff_media_mode,
            disp_geom=disp_geom,
            relay_port=relay_port,
            use_sandbox=use_sandbox,
        )
        fp_args = self.build_fingerprint_args(prof_snap)
        prefix_len = 2 if (len(common_args) >= 2 and common_args[1] == "--no-sandbox") else 1
        args = common_args[:prefix_len] + fp_args + common_args[prefix_len:] + [self.startup_url]
        return BrowserLaunchSpec(
            binary=cfg.CHROME_BIN,
            args=args,
            env=self.build_child_env(prof_snap, browser_user=browser_user, browser_home=browser_home),
            eff_dpr=eff_dpr,
            eff_window_size=eff_win_size,
            eff_media_mode=eff_media_mode,
            user=browser_user,
            group=browser_group,
        )

    def has_runtime_config_drifted(self, prof: dict, rt: Any) -> bool:
        return bool(
            (rt.launched_seed is not None and int(prof.get("seed", 0)) != rt.launched_seed)
            or (rt.launched_platform and str(prof.get("platform", "")) != rt.launched_platform)
            or (rt.launched_lang and str(prof.get("lang", "")) != rt.launched_lang)
            or (rt.launched_timezone and str(prof.get("timezone", "")) != rt.launched_timezone)
            or (
                rt.launched_dpr is not None
                and abs(fingerprint_env.normalize_dpr(prof.get("dpr")) - rt.launched_dpr) > 1e-6
            )
            or (
                rt.launched_window_size
                and fingerprint_env.normalize_window_size(prof.get("window_size")) != rt.launched_window_size
            )
            or (
                rt.launched_media_device_mode
                and fingerprint_env.normalize_media_device_mode(prof.get("media_device_mode"))
                != rt.launched_media_device_mode
            )
        )

    def probe_cdp_tabs_sync(self, cdp_port: int) -> tuple[bool, list[dict]]:
        ver = cfg._http_json_sync(f"http://127.0.0.1:{cdp_port}/json/version", timeout=0.8)
        tabs = cfg._http_json_sync(f"http://127.0.0.1:{cdp_port}/json/list", timeout=0.8)
        pages = []
        if isinstance(tabs, list):
            for t in tabs:
                if t.get("type") == "page":
                    pages.append({
                        "id": t.get("id", ""),
                        "title": t.get("title", ""),
                        "url": t.get("url", ""),
                    })
        return bool(ver.get("webSocketDebuggerUrl")), pages

    def open_new_tab_sync(self, cdp_port: int, target_url: str) -> dict:
        encoded = urllib.parse.quote(target_url, safe="")
        try:
            return cfg._http_json_sync(f"http://127.0.0.1:{cdp_port}/json/new?{encoded}", method="PUT", timeout=3.0)
        except urllib.error.HTTPError:
            return cfg._http_json_sync(f"http://127.0.0.1:{cdp_port}/json/new?{encoded}", method="GET", timeout=3.0)


class ApostateChromiumEngine(BrowserEngineAdapter):
    """Default adapter for heretic-tech/apostate (Chromium 155, native C++ device catalogue + edge noise)."""

    engine_id: str = "apostate-chromium"
    window_wm_classes: tuple[bytes, ...] = (b"chromium-browser", b"chrome", b"apostate")
    webrtc_policy_flag: str = "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"
    use_platform_fontconfig: bool = False

    @staticmethod
    def build_locale_switch_value(raw_lang: str | None) -> str:
        """Preserve a single tag so Apostate uses Chrome's natural fallback list; keep multi-tag lists exact."""
        raw_items = [item.strip() for item in str(raw_lang or "").split(",") if item.strip()]
        if len(raw_items) <= 1:
            return fingerprint_env.extract_primary_lang(raw_lang)
        return fingerprint_env.build_accept_languages(raw_lang)

    def build_fingerprint_args(self, prof_snap: dict) -> list[str]:
        locale_val = self.build_locale_switch_value(prof_snap.get("lang"))
        args = [
            f"--fingerprint={prof_snap['seed']}",
            f"--fingerprint-platform={prof_snap['platform']}",
            f"--fingerprint-locale={locale_val}",
            f"--fingerprint-timezone={prof_snap['timezone']}",
            # Prevent Chromium's background component updater from re-downloading Linux WidevineCdm into user_data_dir
            "--disable-component-update",
        ]
        # Optional Canvas/WebGL edge readback noise (default OFF):
        # - Pros when ON: separates Canvas hashes across same-OS workspaces sharing one host (deterministic per seed).
        # - Cons when ON: alters sharp-edge pixels by +/-1, which anti-masking detectors (e.g. PixelScan) flag as
        #   "Masking detected" and produces an artificially 100%-unique hash. Keep OFF unless multi-account
        #   same-host Canvas correlation is a stronger threat than anti-masking detection.
        if fingerprint_env.normalize_canvas_noise(prof_snap.get("canvas_noise")):
            args.append("--fingerprint-noise")
        anchor = (os.environ.get("FP_APOSTATE_ANCHOR") or cfg.FP_APOSTATE_ANCHOR or "").strip()
        if anchor:
            args.append(f"--fingerprint-anchor={anchor}")
        return args

    def build_launch_spec(self, prof_snap: dict, *, relay_port: int | None = None) -> BrowserLaunchSpec:
        eff_dpr = fingerprint_env.normalize_dpr(prof_snap.get("dpr"))
        eff_win_size = fingerprint_env.normalize_window_size(prof_snap.get("window_size"))
        eff_media_mode = fingerprint_env.normalize_media_device_mode(prof_snap.get("media_device_mode"))
        eff_canvas_noise = fingerprint_env.normalize_canvas_noise(prof_snap.get("canvas_noise"))
        disp_geom = fingerprint_env.compute_effective_display(eff_dpr, eff_win_size)
        browser_user, browser_group, browser_home = resolve_browser_user()
        use_sandbox = should_use_sandbox(browser_user)

        common_args = self.build_common_chromium_args(
            prof_snap,
            eff_dpr=eff_dpr,
            eff_media_mode=eff_media_mode,
            disp_geom=disp_geom,
            relay_port=relay_port,
            use_sandbox=use_sandbox,
        )
        fp_args = self.build_fingerprint_args(prof_snap)

        # Align Apostate's reported CSS screen dimensions with the virtual desktop so window.outerWidth <= screen.width
        scr_parts = str(disp_geom.get("effective_screen") or "").split("x", 1)
        if len(scr_parts) == 2 and scr_parts[0].isdigit() and scr_parts[1].isdigit():
            fp_args.append(f"--fingerprint-screen-width={scr_parts[0]}")
            fp_args.append(f"--fingerprint-screen-height={scr_parts[1]}")

        if relay_port is not None:
            fp_args.append("--fingerprint-webrtc-udp=block")

        prefix_len = 2 if (len(common_args) >= 2 and common_args[1] == "--no-sandbox") else 1
        args = common_args[:prefix_len] + fp_args + common_args[prefix_len:] + [self.startup_url]
        return BrowserLaunchSpec(
            binary=cfg.CHROME_BIN,
            args=args,
            env=self.build_child_env(prof_snap, browser_user=browser_user, browser_home=browser_home),
            eff_dpr=eff_dpr,
            eff_window_size=eff_win_size,
            eff_media_mode=eff_media_mode,
            runtime_metadata={"engine": self.engine_id, "canvas_noise": eff_canvas_noise},
            user=browser_user,
            group=browser_group,
        )

    def has_runtime_config_drifted(self, prof: dict, rt: Any) -> bool:
        if super().has_runtime_config_drifted(prof, rt):
            return True
        meta = getattr(rt, "runtime_metadata", None) or {}
        if "canvas_noise" in meta:
            return fingerprint_env.normalize_canvas_noise(prof.get("canvas_noise")) != bool(meta["canvas_noise"])
        return False


class AdryfishChromiumEngine(BrowserEngineAdapter):
    """Optional legacy adapter for adryfish/fingerprint-chromium (Chromium 150)."""

    engine_id: str = "adryfish-chromium"
    window_wm_classes: tuple[bytes, ...] = (b"chromium-browser", b"chrome")
    webrtc_policy_flag: str = "--webrtc-ip-handling-policy=disable_non_proxied_udp"
    use_platform_fontconfig: bool = True

    def build_fingerprint_args(self, prof_snap: dict) -> list[str]:
        primary_lang = fingerprint_env.extract_primary_lang(prof_snap.get("lang"))
        accept_langs = fingerprint_env.build_accept_languages(prof_snap.get("lang"))
        eff_mem_gb = fingerprint_env.compute_host_device_memory_gb()
        eff_hc = fingerprint_env.derive_hardware_concurrency(prof_snap["seed"])
        return [
            f"--fingerprint={prof_snap['seed']}",
            f"--fingerprint-platform={prof_snap['platform']}",
            "--fingerprint-brand=Chrome",
            f"--disable-spoofing={cfg.FP_DISABLE_SPOOFING}",
            f"--fingerprint-memory={eff_mem_gb}",
            f"--fingerprint-hardware-concurrency={eff_hc}",
            f"--lang={primary_lang}",
            f"--accept-lang={accept_langs}",
            f"--timezone={prof_snap['timezone']}",
        ]


_APOSTATE_ENGINE = ApostateChromiumEngine()
_ADRYFISH_ENGINE = AdryfishChromiumEngine()
_DEFAULT_ENGINE: BrowserEngineAdapter = _APOSTATE_ENGINE

ENGINE_ALIASES: dict[str, str] = {
    "apostate": _APOSTATE_ENGINE.engine_id,
    "adryfish": _ADRYFISH_ENGINE.engine_id,
}

ENGINE_REGISTRY: dict[str, BrowserEngineAdapter] = {
    _APOSTATE_ENGINE.engine_id: _APOSTATE_ENGINE,
    _ADRYFISH_ENGINE.engine_id: _ADRYFISH_ENGINE,
}


def register_browser_engine(adapter: BrowserEngineAdapter) -> None:
    ENGINE_REGISTRY[adapter.engine_id] = adapter


def get_browser_engine(engine_id: str | None = None) -> BrowserEngineAdapter:
    raw = (engine_id or os.environ.get("FP_BROWSER_ENGINE") or cfg.FP_BROWSER_ENGINE or _DEFAULT_ENGINE.engine_id).strip()
    selected = ENGINE_ALIASES.get(raw.lower(), raw)
    if selected in ENGINE_REGISTRY:
        return ENGINE_REGISTRY[selected]
    raise ValueError(f"未知浏览器内核适配器: {raw}")


def _sanitize_profile_before_launch(user_data_dir: Path, prof: dict | None = None) -> None:
    get_browser_engine().prepare_profile_dir(user_data_dir, prof)


def _normalize_peer_ip(
    raw_host: str | None,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse a socket peer/interface IP and unwrap IPv4-mapped IPv6 addresses."""
    if not raw_host:
        return None
    try:
        ip = ipaddress.ip_address(str(raw_host).split("%", 1)[0].strip("[]"))
    except ValueError:
        return None
    if ip.version == 6 and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def discover_bridge_bind_ips(bind_addr: str | None = None) -> list[str]:
    """Resolve non-loopback container bridge IP(s) to bind for CdpBridgeForwarder.

    - Loopback (`127.0.0.1`, `::1`): returns `[]` (bridge forwarder disabled).
    - Explicit non-loopback IP (e.g. `172.19.0.2`): returns `[ip.compressed]`.
    - Unspecified (`0.0.0.0` or `::`): discovers non-loopback, non-link-local,
      non-multicast, non-reserved container interface IP(s) via `getaddrinfo`
      and `hostname -I` fallback (IPv4-only for `0.0.0.0`, IPv4+IPv6 for `::`).
    """
    norm = cfg.normalize_cdp_bind_addr(cfg.FP_CDP_BIND_ADDR if bind_addr is None else bind_addr)
    parsed = ipaddress.ip_address(norm)
    eff = parsed.ipv4_mapped if (parsed.version == 6 and parsed.ipv4_mapped is not None) else parsed

    if eff.is_loopback:
        return []
    if not eff.is_unspecified:
        return [eff.compressed]

    want_versions = (4,) if parsed.version == 4 else (4, 6)
    raw_tokens: list[str] = []
    try:
        for ai in socket.getaddrinfo(socket.gethostname(), None):
            sockaddr = ai[4]
            if sockaddr and sockaddr[0]:
                raw_tokens.append(str(sockaddr[0]))
    except OSError:
        pass

    if os.name != "nt" or not raw_tokens:
        try:
            res = subprocess.run(
                ["hostname", "-I"],
                capture_output=True,
                text=True,
                timeout=2.0,
                env=cfg._scrubbed_child_env(),
            )
            if res.returncode == 0 and res.stdout:
                raw_tokens.extend(res.stdout.split())
        except Exception:
            pass

    discovered: list[str] = []
    seen: set[str] = set()
    for tok in raw_tokens:
        cand = _normalize_peer_ip(tok)
        if cand is None or cand.version not in want_versions:
            continue
        if cand.is_loopback or cand.is_unspecified or cand.is_link_local or cand.is_multicast or cand.is_reserved:
            continue
        if cand.compressed not in seen:
            seen.add(cand.compressed)
            discovered.append(cand.compressed)
    return discovered


async def _close_stream_writer(writer: asyncio.StreamWriter) -> None:
    try:
        if not writer.is_closing():
            writer.close()
        await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
    except Exception:
        pass


class CdpBridgeForwarder:
    """Pure-stdlib raw TCP forwarder exposing Chromium's loopback CDP port on bridge IP(s) only.

    Chromium 136+ / Apostate 155 ignores `--remote-debugging-address` and binds strictly to
    `127.0.0.1:<cdp_port>`. Binding ONLY the container's non-loopback bridge IP(s) avoids
    `EADDRINUSE` conflicts with Chromium, leaves `127.0.0.2..254` unbound at kernel level,
    and optionally rejects self-connections originating from inside the same container.
    """

    def __init__(
        self,
        cdp_port: int,
        bind_addr: str | None = None,
        *,
        reject_self_peers: bool = True,
        upstream_host: str = "127.0.0.1",
        upstream_port: int | None = None,
        listen_hosts: list[str] | None = None,
        listen_port: int | None = None,
        connect_timeout: float = 5.0,
        half_close_timeout: float = 5.0,
        max_connections: int = 128,
    ) -> None:
        self.cdp_port = int(cdp_port)
        self.bind_addr = cfg.FP_CDP_BIND_ADDR if bind_addr is None else bind_addr
        self.reject_self_peers = bool(reject_self_peers)
        self.upstream_host = str(upstream_host)
        self.upstream_port = self.cdp_port if upstream_port is None else int(upstream_port)
        self.listen_port = self.cdp_port if listen_port is None else int(listen_port)
        self.connect_timeout = float(connect_timeout)
        self.half_close_timeout = float(half_close_timeout)
        self.max_connections = max(1, int(max_connections))

        if listen_hosts is not None:
            self._explicit_hosts = True
            self.listen_hosts = [str(h) for h in listen_hosts if str(h).strip()]
        else:
            norm = cfg.normalize_cdp_bind_addr(self.bind_addr)
            self._explicit_hosts = not ipaddress.ip_address(norm).is_unspecified
            self.listen_hosts = discover_bridge_bind_ips(norm)

        self._servers: list[asyncio.AbstractServer] = []
        self._bound_ips: list[str] = []
        self._bound_ip_objs: set[ipaddress.IPv4Address | ipaddress.IPv6Address] = set()
        self._active_tasks: set[asyncio.Task[Any]] = set()
        self._closing = False

    @property
    def is_running(self) -> bool:
        return bool(self._servers) and not self._closing

    @property
    def bound_ips(self) -> list[str]:
        return list(self._bound_ips)

    @property
    def bound_endpoints(self) -> list[tuple[str, int]]:
        endpoints: list[tuple[str, int]] = []
        for srv in self._servers:
            for sock in srv.sockets or ():
                try:
                    addr = sock.getsockname()
                    endpoints.append((str(addr[0]), int(addr[1])))
                except OSError:
                    pass
        return endpoints

    async def start(self) -> None:
        if self._servers:
            return
        if not self.listen_hosts:
            return
        self._closing = False
        self._bound_ips.clear()
        self._bound_ip_objs.clear()
        last_exc: OSError | None = None
        try:
            for host in self.listen_hosts:
                try:
                    srv = await asyncio.start_server(
                        self._handle_client,
                        host=host,
                        port=self.listen_port,
                        reuse_address=True,
                    )
                except OSError as exc:
                    last_exc = exc
                    if self._explicit_hosts:
                        raise
                    cfg.log(f"CDP 桥接转发跳过不可绑定地址 {host}:{self.listen_port}: {exc}")
                    continue
                self._servers.append(srv)
                self._bound_ips.append(host)
                norm_ip = _normalize_peer_ip(host)
                if norm_ip is not None:
                    self._bound_ip_objs.add(norm_ip)
            if not self._servers and last_exc is not None:
                raise last_exc
        except Exception:
            await self.stop()
            raise

    async def stop(self) -> None:
        self._closing = True
        servers = list(self._servers)
        self._servers.clear()
        for srv in servers:
            try:
                srv.close()
            except Exception:
                pass
        tasks = [t for t in self._active_tasks if not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._active_tasks.clear()
        if servers:
            await asyncio.gather(*(srv.wait_closed() for srv in servers), return_exceptions=True)
        self._bound_ips.clear()
        self._bound_ip_objs.clear()
        self._closing = False

    def _is_peer_rejected(self, client_writer: asyncio.StreamWriter) -> bool:
        if not self.reject_self_peers:
            return False
        peer = client_writer.get_extra_info("peername")
        peer_host = peer[0] if isinstance(peer, (tuple, list)) and peer else None
        peer_ip = _normalize_peer_ip(peer_host)
        if peer_ip is None:
            return True
        if peer_ip.is_loopback or peer_ip.is_unspecified:
            return True
        return peer_ip in self._bound_ip_objs

    @staticmethod
    def _set_nodelay(writer: asyncio.StreamWriter) -> None:
        sock = writer.get_extra_info("socket")
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass

    @staticmethod
    async def _pump(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
        while True:
            chunk = await src.read(65536)
            if not chunk:
                if dst.can_write_eof():
                    try:
                        dst.write_eof()
                    except (OSError, RuntimeError):
                        pass
                return
            dst.write(chunk)
            await dst.drain()

    async def _handle_client(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        cur_task = asyncio.current_task()
        if cur_task is not None:
            self._active_tasks.add(cur_task)
        upstream_writer: asyncio.StreamWriter | None = None
        pump_tasks: list[asyncio.Task[Any]] = []
        try:
            if self._closing or len(self._active_tasks) > self.max_connections:
                return
            if self._is_peer_rejected(client_writer):
                return
            try:
                upstream_reader, upstream_writer = await asyncio.wait_for(
                    asyncio.open_connection(self.upstream_host, self.upstream_port),
                    timeout=self.connect_timeout,
                )
            except (OSError, asyncio.TimeoutError):
                return
            self._set_nodelay(client_writer)
            self._set_nodelay(upstream_writer)
            t_c2u = asyncio.create_task(self._pump(client_reader, upstream_writer))
            t_u2c = asyncio.create_task(self._pump(upstream_reader, client_writer))
            pump_tasks = [t_c2u, t_u2c]
            done, pending = await asyncio.wait(pump_tasks, return_when=asyncio.FIRST_COMPLETED)
            had_error = False
            for t in done:
                if t.cancelled() or t.exception() is not None:
                    had_error = True
            if pending:
                if had_error or self._closing:
                    for p in pending:
                        p.cancel()
                else:
                    _done2, still_pending = await asyncio.wait(pending, timeout=self.half_close_timeout)
                    for p in still_pending:
                        p.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        except asyncio.CancelledError:
            for t in pump_tasks:
                if not t.done():
                    t.cancel()
            if pump_tasks:
                await asyncio.gather(*pump_tasks, return_exceptions=True)
            raise
        except Exception:
            pass
        finally:
            try:
                for t in pump_tasks:
                    if not t.done():
                        t.cancel()
                if pump_tasks:
                    await asyncio.gather(*pump_tasks, return_exceptions=True)
            finally:
                for w in (upstream_writer, client_writer):
                    if w is not None and not w.is_closing():
                        try:
                            w.close()
                        except Exception:
                            pass
                try:
                    for w in (upstream_writer, client_writer):
                        if w is not None:
                            await _close_stream_writer(w)
                finally:
                    if cur_task is not None:
                        self._active_tasks.discard(cur_task)
