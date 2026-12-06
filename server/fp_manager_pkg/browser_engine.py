"""Pluggable Chromium browser engine adapters (default Apostate Chromium 155 + legacy Adryfish 150)."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shutil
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
            f"--remote-debugging-address={cfg.normalize_cdp_bind_addr(cfg.FP_CDP_BIND_ADDR)}",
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
