"""Language/locale normalization, fontconfig isolation, display/DPR geometry, and hardware parameter derivation."""

from __future__ import annotations

import ctypes
import hashlib
import html
import os
from pathlib import Path
import secrets
import subprocess

from . import config as cfg
from . import x11_bridge


def _clean_bcp47_tag(raw: str) -> str:
    tag = (raw or "").strip().split(";", 1)[0].strip().replace("_", "-")
    if not tag:
        return ""
    parts = [p for p in tag.split("-") if p]
    if not parts:
        return ""
    norm: list[str] = [parts[0].lower()]
    for seg in parts[1:]:
        if len(seg) == 2 and seg.isalpha():
            norm.append(seg.upper())
        elif len(seg) == 4 and seg.isalpha():
            norm.append(seg.title())
        else:
            norm.append(seg)
    return "-".join(norm)


def extract_primary_lang(raw_lang: str | None) -> str:
    for item in str(raw_lang or "").split(","):
        cleaned = _clean_bcp47_tag(item)
        if cleaned:
            return cleaned
    return _clean_bcp47_tag(cfg.DEFAULT_LANG) or "en-US"


def build_accept_languages(raw_lang: str | None) -> str:
    """Return clean comma-separated BCP-47 tags without ;q= weights for Chromium prefs & --accept-lang."""
    raw_items = [item for item in str(raw_lang or "").split(",") if item.strip()]
    tags: list[str] = []
    seen_low: set[str] = set()
    for item in raw_items:
        cleaned = _clean_bcp47_tag(item)
        if cleaned and cleaned.lower() not in seen_low:
            tags.append(cleaned)
            seen_low.add(cleaned.lower())

    if not tags:
        primary = extract_primary_lang(cfg.DEFAULT_LANG)
        tags = [primary]
        seen_low = {primary.lower()}

    if len(tags) == 1 and "-" in tags[0]:
        segs = tags[0].split("-")
        for cut in range(len(segs) - 1, 0, -1):
            fallback = "-".join(segs[:cut])
            if fallback.lower() not in seen_low:
                tags.append(fallback)
                seen_low.add(fallback.lower())
    return ",".join(tags)


def build_posix_locale(raw_lang: str | None) -> str:
    """Map primary BCP-47 tag (e.g. zh-CN, zh-Hans-CN, ja-JP, en) to a POSIX UTF-8 locale string for V8/ICU."""
    primary = extract_primary_lang(raw_lang)
    segs = primary.split("-")
    lang = segs[0].lower()
    region = ""
    for seg in segs[1:]:
        if len(seg) == 2 and seg.isalpha():
            region = seg.upper()
            break
    if region:
        return f"{lang}_{region}.UTF-8"
    return f"{lang}.UTF-8"


_PLATFORM_FONT_ALIASES: dict[str, list[tuple[str, list[str]]]] = {
    "windows": [
        ("sans-serif", ["Liberation Sans", "Noto Sans CJK SC", "Noto Color Emoji"]),
        ("serif", ["Liberation Serif", "Noto Serif CJK SC", "Noto Color Emoji"]),
        ("monospace", ["Liberation Mono", "Noto Sans Mono CJK SC", "Noto Color Emoji"]),
        ("Segoe UI", ["Open Sans"]),
        ("Segoe UI Variable", ["Open Sans"]),
        ("Calibri", ["Carlito"]),
        ("Cambria", ["Caladea"]),
        ("Consolas", ["Inconsolata"]),
        ("Lucida Console", ["DejaVu Sans Mono"]),
        ("Georgia", ["C059", "Caladea"]),
        ("Verdana", ["DejaVu Sans"]),
        ("Tahoma", ["DejaVu Sans"]),
        ("Trebuchet MS", ["Open Sans"]),
        ("Microsoft YaHei", ["Noto Sans CJK SC"]),
        ("微软雅黑", ["Noto Sans CJK SC"]),
        ("SimSun", ["Noto Serif CJK SC"]),
        ("宋体", ["Noto Serif CJK SC"]),
        ("NSimSun", ["Noto Serif CJK SC"]),
        ("SimHei", ["Noto Sans CJK SC"]),
        ("黑体", ["Noto Sans CJK SC"]),
        ("Meiryo", ["Noto Sans CJK JP"]),
        ("Yu Gothic", ["Noto Sans CJK JP"]),
        ("MS PGothic", ["Noto Sans CJK JP"]),
        ("Malgun Gothic", ["Noto Sans CJK KR"]),
    ],
    "macos": [
        ("sans-serif", ["Liberation Sans", "Noto Sans CJK SC", "Noto Color Emoji"]),
        ("serif", ["Liberation Serif", "Noto Serif CJK SC", "Noto Color Emoji"]),
        ("monospace", ["Liberation Mono", "Noto Sans Mono CJK SC", "Noto Color Emoji"]),
        ("Helvetica Neue", ["Inter"]),
        ("SF Pro", ["Inter"]),
        ("SF Pro Text", ["Inter"]),
        ("SF Pro Display", ["Inter"]),
        ("-apple-system", ["Inter"]),
        ("BlinkMacSystemFont", ["Inter"]),
        ("Menlo", ["DejaVu Sans Mono"]),
        ("Monaco", ["Inconsolata"]),
        ("Avenir", ["Open Sans"]),
        ("Avenir Next", ["Open Sans"]),
        ("Palatino", ["P052", "Liberation Serif"]),
        ("Baskerville", ["Nimbus Roman", "Liberation Serif"]),
        ("Georgia", ["C059"]),
        ("PingFang SC", ["Noto Sans CJK SC"]),
        ("PingFang TC", ["Noto Sans CJK TC"]),
        ("Hiragino Sans GB", ["Noto Sans CJK SC"]),
        ("Hiragino Sans", ["Noto Sans CJK JP"]),
        ("Hiragino Kaku Gothic ProN", ["Noto Sans CJK JP"]),
        ("STHeiti", ["Noto Sans CJK SC"]),
        ("Songti SC", ["Noto Serif CJK SC"]),
        ("Apple SD Gothic Neo", ["Noto Sans CJK KR"]),
    ],
    "linux": [
        ("sans-serif", ["DejaVu Sans", "Liberation Sans", "Noto Sans CJK SC", "Noto Color Emoji"]),
        ("serif", ["DejaVu Serif", "Liberation Serif", "Noto Serif CJK SC", "Noto Color Emoji"]),
        ("monospace", ["DejaVu Sans Mono", "Liberation Mono", "Noto Sans Mono CJK SC", "Noto Color Emoji"]),
    ],
}


def normalize_dpr(raw: object, *, strict: bool = False) -> float:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return cfg.DEFAULT_DPR
    if isinstance(raw, bool):
        if strict:
            raise ValueError("缩放倍率 (DPR) 仅支持 1 / 1.25 / 1.5")
        return cfg.DEFAULT_DPR
    try:
        val = round(float(raw), 2)
    except (TypeError, ValueError) as exc:
        if strict:
            raise ValueError("缩放倍率 (DPR) 仅支持 1 / 1.25 / 1.5") from exc
        return cfg.DEFAULT_DPR
    for allowed in cfg.ALLOWED_DPRS:
        if abs(val - allowed) < 1e-6:
            return allowed
    if strict:
        raise ValueError("缩放倍率 (DPR) 仅支持 1 / 1.25 / 1.5")
    return cfg.DEFAULT_DPR


_INSTALLED_GLIBC_LOCALES: set[str] | None = None


def _norm_locale_key(name: str) -> str:
    return (name or "").strip().lower().replace("-", "")


def _get_installed_glibc_locales() -> set[str]:
    global _INSTALLED_GLIBC_LOCALES
    if _INSTALLED_GLIBC_LOCALES is not None:
        return _INSTALLED_GLIBC_LOCALES
    found: set[str] = set()
    try:
        res = subprocess.run(["locale", "-a"], capture_output=True, text=True, env=cfg._scrubbed_child_env(), timeout=2)
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                key = _norm_locale_key(line)
                if key:
                    found.add(key)
    except Exception:
        pass
    _INSTALLED_GLIBC_LOCALES = found
    return found


def build_child_locale_env(raw_lang: str | None) -> tuple[dict[str, str], bool]:
    """Return (env_overrides, remove_lc_all) keeping V8/ICU accurate and preventing glibc ASCII C fallback."""
    primary = extract_primary_lang(raw_lang)
    posix_locale = build_posix_locale(primary)
    installed = _get_installed_glibc_locales()
    env_out: dict[str, str] = {
        "LANG": posix_locale,
        "LANGUAGE": primary.replace("-", "_"),
    }
    if not installed or _norm_locale_key(posix_locale) in installed:
        env_out["LC_ALL"] = posix_locale
        return env_out, False
    # Exotic locale not generated in glibc: preserve UTF-8 CTYPE for GTK/filesystem while V8/ICU reads LANG
    if _norm_locale_key("C.UTF-8") in installed:
        env_out["LC_CTYPE"] = "C.UTF-8"
    return env_out, True


def normalize_media_device_mode(raw: object, *, strict: bool = False) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return cfg.DEFAULT_MEDIA_DEVICE_MODE
    if not isinstance(raw, str):
        if strict:
            raise ValueError("媒体外设模式仅支持 fake / none / real")
        return cfg.DEFAULT_MEDIA_DEVICE_MODE
    val = raw.strip().lower()
    if val in cfg.ALLOWED_MEDIA_DEVICE_MODES:
        return val
    if strict:
        raise ValueError("媒体外设模式仅支持 fake / none / real")
    return cfg.DEFAULT_MEDIA_DEVICE_MODE


def default_canvas_noise() -> bool:
    """Resolve global default for Apostate --fingerprint-noise (defaults to False).

    Keep OFF by default for 100% native pixels (avoids PixelScan 'Masking detected' and edge-noise
    detection); turn ON per-workspace (or via FP_APOSTATE_NOISE=true) only when same-OS workspaces
    on one host must emit distinct Canvas/WebGL readback hashes.
    """
    env_raw = os.environ.get("FP_APOSTATE_NOISE")
    if env_raw is not None:
        return env_raw.strip().lower() in ("1", "true", "yes", "on")
    return bool(cfg.FP_APOSTATE_NOISE)


def normalize_canvas_noise(raw: object, *, strict: bool = False) -> bool:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default_canvas_noise()
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        val = raw.strip().lower()
        if val in ("1", "true", "yes", "on"):
            return True
        if val in ("0", "false", "no", "off"):
            return False
    if strict:
        raise ValueError("Canvas 噪点开关必须为布尔值 (true / false)")
    return default_canvas_noise()


def get_desktop_screen_size() -> tuple[int, int]:
    """Resolve active virtual desktop size from SCREEN_SIZE env or live X11 display (fallback 1920x1080)."""
    raw_env = (os.environ.get("SCREEN_SIZE") or "").strip()
    if raw_env:
        m = cfg.WINDOW_SIZE_RE.fullmatch(raw_env)
        if m:
            w, h = int(m.group(1)), int(m.group(2))
            if 640 <= w <= 7680 and 480 <= h <= 4320:
                return w, h
    x11_wh = x11_bridge._query_x11_screen_size()
    if x11_wh is not None:
        return x11_wh
    return 1920, 1080


def normalize_window_size(raw: object, *, strict: bool = False) -> str:
    if raw is None:
        return cfg.DEFAULT_WINDOW_SIZE
    if not isinstance(raw, str):
        if strict:
            raise ValueError("窗口尺寸必须为字符串（maximized 或 宽x高，如 1440x900）")
        return cfg.DEFAULT_WINDOW_SIZE
    s = raw.strip().lower()
    if not s or s in ("maximized", "max", "full", "auto"):
        return cfg.DEFAULT_WINDOW_SIZE
    m = cfg.WINDOW_SIZE_RE.fullmatch(s)
    if not m:
        if strict:
            raise ValueError("窗口尺寸格式无效，请填 maximized 或 宽x高（如 1440x900）")
        return cfg.DEFAULT_WINDOW_SIZE
    w, h = int(m.group(1)), int(m.group(2))
    if not (640 <= w <= 3840 and 480 <= h <= 2160):
        if strict:
            raise ValueError("窗口尺寸超出范围（宽 640-3840，高 480-2160）")
        return cfg.DEFAULT_WINDOW_SIZE
    return f"{w}x{h}"


def parse_window_size(raw: object) -> tuple[int, int] | None:
    norm = normalize_window_size(raw, strict=False)
    if norm == cfg.DEFAULT_WINDOW_SIZE:
        return None
    w_s, h_s = norm.split("x", 1)
    return int(w_s), int(h_s)


def compute_host_device_memory_gb() -> int:
    """Compute Chromium 150 ApproximatedDeviceMemory bucket (2..32 GB) using linear MiB distance."""
    mb: int = 0
    if hasattr(os, "sysconf"):
        try:
            pages = int(os.sysconf("SC_PHYS_PAGES"))
            page_size = int(os.sysconf("SC_PAGE_SIZE"))
            if pages > 0 and page_size > 0:
                mb = (pages * page_size) // (1024 * 1024)
        except (ValueError, OSError, TypeError):
            mb = 0
    if mb <= 0 and os.name != "nt":
        try:
            with open("/proc/meminfo", "r", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("MemTotal:"):
                        parts = line.split()
                        if len(parts) >= 2 and parts[1].isdigit():
                            mb = int(parts[1]) // 1024
                        break
        except OSError:
            mb = 0
    if mb <= 0 and os.name == "nt":
        try:
            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_uint32),
                    ("dwMemoryLoad", ctypes.c_uint32),
                    ("ullTotalPhys", ctypes.c_uint64),
                    ("ullAvailPhys", ctypes.c_uint64),
                    ("ullTotalPageFile", ctypes.c_uint64),
                    ("ullAvailPageFile", ctypes.c_uint64),
                    ("ullTotalVirtual", ctypes.c_uint64),
                    ("ullAvailVirtual", ctypes.c_uint64),
                    ("ullAvailExtendedVirtual", ctypes.c_uint64),
                ]

            st = _MEMORYSTATUSEX()
            st.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)) and st.ullTotalPhys > 0:
                mb = int(st.ullTotalPhys // (1024 * 1024))
        except Exception:
            mb = 0
    if mb <= 0:
        mb = 8192
    lower = 1 << (mb.bit_length() - 1)
    upper = lower << 1
    picked_mb = lower if (mb - lower) <= (upper - mb) else upper
    return max(2, min(32, picked_mb // 1024))


def derive_hardware_concurrency(seed: object) -> int:
    """Derive a deterministic, realistic consumer CPU core count from the profile seed."""
    try:
        seed_int = int(seed)
    except (TypeError, ValueError):
        seed_int = cfg.DEFAULT_SEED
    digest = hashlib.sha256(f"fp-hc:{seed_int}".encode("ascii")).digest()
    idx = int.from_bytes(digest[:4], "big") % len(cfg.FP_HARDWARE_CONCURRENCY_CHOICES)
    return cfg.FP_HARDWARE_CONCURRENCY_CHOICES[idx]


def compute_effective_display(
    dpr: object,
    window_size: object,
    screen_wh: tuple[int, int] | None = None,
) -> dict:
    """Compute effective logical screen, work area, and clamped window geometry from actual desktop screen size."""
    base_w, base_h = screen_wh if screen_wh is not None else get_desktop_screen_size()
    eff_dpr = normalize_dpr(dpr)
    work_phys_h = max(480, base_h - cfg.TASKBAR_HEIGHT_PX)
    scr_w = max(320, int(round(base_w / eff_dpr)))
    scr_h = max(240, int(round(base_h / eff_dpr)))
    work_w = max(320, int(round(base_w / eff_dpr)))
    work_h = max(240, int(round(work_phys_h / eff_dpr)))

    norm_ws = normalize_window_size(window_size)
    dims = parse_window_size(norm_ws)
    if dims is None:
        return {
            "base_screen": f"{base_w}x{base_h}",
            "effective_screen": f"{scr_w}x{scr_h}",
            "effective_work_area": f"{work_w}x{work_h}",
            "effective_window_size": cfg.DEFAULT_WINDOW_SIZE,
            "window_clamped": False,
            "win_rect": None,
        }
    req_w, req_h = dims
    eff_w = min(req_w, work_w)
    eff_h = min(req_h, work_h)
    wx = max(0, (work_w - eff_w) // 2)
    wy = max(0, (work_h - eff_h) // 2)
    return {
        "base_screen": f"{base_w}x{base_h}",
        "effective_screen": f"{scr_w}x{scr_h}",
        "effective_work_area": f"{work_w}x{work_h}",
        "effective_window_size": f"{eff_w}x{eff_h}",
        "window_clamped": bool(eff_w != req_w or eff_h != req_h),
        "win_rect": (eff_w, eff_h, wx, wy),
    }


def build_platform_fontconfig_xml(platform: str) -> str:
    plat = (platform or "windows").strip().lower()
    aliases = _PLATFORM_FONT_ALIASES.get(plat, _PLATFORM_FONT_ALIASES["windows"])
    generic_fams = {"sans-serif", "serif", "monospace"}
    lines = [
        '<?xml version="1.0"?>',
        '<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">',
        "<fontconfig>",
        '  <include ignore_missing="yes">/etc/fonts/fonts.conf</include>',
    ]
    if plat == "macos":
        lines.extend([
            "  <selectfont>",
            "    <rejectfont>",
            '      <pattern><patelt name="family"><string>Carlito</string></patelt></pattern>',
            '      <pattern><patelt name="family"><string>Caladea</string></patelt></pattern>',
            "    </rejectfont>",
            "  </selectfont>",
        ])
    for fam, prefs in aliases:
        pref_xml = "".join(f"<family>{html.escape(p)}</family>" for p in prefs)
        if fam in generic_fams:
            lines.append(f"  <alias><family>{html.escape(fam)}</family><prefer>{pref_xml}</prefer></alias>")
        else:
            lines.append(
                f'  <alias binding="same"><family>{html.escape(fam)}</family><prefer>{pref_xml}</prefer></alias>'
            )
    lines.append("</fontconfig>")
    return "\n".join(lines) + "\n"


def ensure_platform_fontconfig(platform: str) -> Path | None:
    """Materialize a per-OS fontconfig file when system fontconfig is present (Linux containers)."""
    if not Path("/etc/fonts/fonts.conf").is_file():
        return None
    plat = (platform or "windows").strip().lower()
    if plat not in cfg.ALLOWED_PLATFORMS:
        plat = "windows"
    cfg.SINGBOX_TMP_DIR.mkdir(parents=True, exist_ok=True)
    target = cfg.SINGBOX_TMP_DIR / f"fp-fontconfig-{plat}.conf"
    content = build_platform_fontconfig_xml(plat)
    try:
        if not target.is_file() or target.read_text(encoding="utf-8") != content:
            tmp = Path(f"{target}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
            try:
                tmp.write_text(content, encoding="utf-8")
                os.replace(tmp, target)
            except Exception:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
        return target
    except OSError as exc:
        cfg.log(f"平台字体配置写入跳过 ({target}): {exc}")
        return None
