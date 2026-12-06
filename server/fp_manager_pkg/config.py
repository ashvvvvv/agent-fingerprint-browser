"""Shared configuration, constants, error types, and core helpers for fp_manager_pkg."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import urllib.parse
import urllib.request

PROFILE_ROOT: Path
MANAGER_DIR: Path
ENVS_DIR: Path
PROFILES_FILE: Path

MANAGER_HOST: str
MANAGER_PORT: int
PUBLIC_GATEWAY_URL: str
DEFAULT_SEED: int
DEFAULT_PLATFORM: str
DEFAULT_LANG: str
DEFAULT_TIMEZONE: str
GL_BACKEND: str
CHROME_BIN: str
SINGBOX_BIN: str
XRAY_BIN: str
SINGBOX_TMP_DIR: Path
INTERNAL_TOKEN_FILE: Path
INTERNAL_TOKEN_PATH: Path
VNC_SECRET_FILE: Path
ADMIN_SESSION_COOKIE: str
ADMIN_SESSION_TTL_SEC: int
ADMIN_COOKIE_REFRESH_INTERVAL_SEC: int
LOGIN_RL_WINDOW_SEC: int
LOGIN_RL_MAX_FAILS: int
LOGIN_RL_GLOBAL_MAX_FAILS: int
LOGIN_RL_MAX_KEYS: int
DESKTOP_TICKET_TTL_SEC: float
IMPLICIT_WS_ACQUIRE_TIMEOUT_SEC: float
IMPLICIT_WS_HANDSHAKE_TIMEOUT_SEC: float
IMPLICIT_WS_HTTP_WRITE_TIMEOUT_SEC: float
IMPLICIT_WS_MISSING_GRACE_SEC: float
IMPLICIT_WS_TTL_SEC: float
CLAIM_IDEMPOTENCY_TTL_SEC: float
MAX_READONLY_LEASES_PER_ENV: int

CDP_PORT_MIN: int
CDP_PORT_MAX: int
FP_CDP_BIND_ADDR: str
RELAY_PORT_OFFSET: int
ENV_ID_RE: re.Pattern[str]
ALLOWED_PLATFORMS: set[str]
ALLOWED_DPRS: tuple[float, ...]
DEFAULT_DPR: float
DEFAULT_WINDOW_SIZE: str
ALLOWED_MEDIA_DEVICE_MODES: tuple[str, ...]
DEFAULT_MEDIA_DEVICE_MODE: str
FP_BROWSER_ENGINE: str
FP_BROWSER_USER: str
FP_USE_SANDBOX: str
FP_APOSTATE_NOISE: bool
FP_APOSTATE_ANCHOR: str
FP_DISABLE_SPOOFING: str
FP_HARDWARE_CONCURRENCY_CHOICES: tuple[int, ...]
TASKBAR_HEIGHT_PX: int
WINDOW_SIZE_RE: re.Pattern[str]
DECOR_BIN: str


def normalize_cdp_bind_addr(raw: str | None) -> str:
    """Validate and normalize Chromium --remote-debugging-address IP literal."""
    if raw is None:
        return "127.0.0.1"
    val = str(raw).strip(" \t")
    if not val:
        return "127.0.0.1"
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in val):
        raise ValueError("FP_CDP_BIND_ADDR must not contain whitespace or control characters")
    bracketed = val.startswith("[") and val.endswith("]")
    cand = val[1:-1] if bracketed else val
    if "%" in cand:
        raise ValueError("FP_CDP_BIND_ADDR must not include a zone/scope identifier")
    ip = ipaddress.ip_address(cand)
    if bracketed and ip.version != 6:
        raise ValueError("Bracketed FP_CDP_BIND_ADDR is only valid for IPv6 literals")
    return ip.compressed


_RELOADED_CONFIG_KEYS: tuple[str, ...] = (
    "PROFILE_ROOT", "MANAGER_DIR", "ENVS_DIR", "PROFILES_FILE",
    "MANAGER_HOST", "MANAGER_PORT", "PUBLIC_GATEWAY_URL",
    "DEFAULT_SEED", "DEFAULT_PLATFORM", "DEFAULT_LANG", "DEFAULT_TIMEZONE",
    "GL_BACKEND", "CHROME_BIN", "SINGBOX_BIN", "XRAY_BIN", "SINGBOX_TMP_DIR",
    "INTERNAL_TOKEN_FILE", "INTERNAL_TOKEN_PATH", "VNC_SECRET_FILE",
    "ADMIN_SESSION_COOKIE", "ADMIN_SESSION_TTL_SEC", "ADMIN_COOKIE_REFRESH_INTERVAL_SEC",
    "LOGIN_RL_WINDOW_SEC", "LOGIN_RL_MAX_FAILS", "LOGIN_RL_GLOBAL_MAX_FAILS", "LOGIN_RL_MAX_KEYS",
    "DESKTOP_TICKET_TTL_SEC",
    "IMPLICIT_WS_ACQUIRE_TIMEOUT_SEC", "IMPLICIT_WS_HANDSHAKE_TIMEOUT_SEC",
    "IMPLICIT_WS_HTTP_WRITE_TIMEOUT_SEC", "IMPLICIT_WS_MISSING_GRACE_SEC", "IMPLICIT_WS_TTL_SEC",
    "CLAIM_IDEMPOTENCY_TTL_SEC", "MAX_READONLY_LEASES_PER_ENV",
    "CDP_PORT_MIN", "CDP_PORT_MAX", "FP_CDP_BIND_ADDR", "RELAY_PORT_OFFSET", "ENV_ID_RE",
    "ALLOWED_PLATFORMS", "ALLOWED_DPRS", "DEFAULT_DPR", "DEFAULT_WINDOW_SIZE",
    "ALLOWED_MEDIA_DEVICE_MODES", "DEFAULT_MEDIA_DEVICE_MODE",
    "FP_BROWSER_ENGINE", "FP_BROWSER_USER", "FP_USE_SANDBOX", "FP_APOSTATE_NOISE", "FP_APOSTATE_ANCHOR",
    "FP_DISABLE_SPOOFING", "FP_HARDWARE_CONCURRENCY_CHOICES",
    "TASKBAR_HEIGHT_PX", "WINDOW_SIZE_RE", "DECOR_BIN",
)


def reload_from_env() -> None:
    """Populate configuration globals from current process environment variables."""
    global PROFILE_ROOT, MANAGER_DIR, ENVS_DIR, PROFILES_FILE
    global MANAGER_HOST, MANAGER_PORT, PUBLIC_GATEWAY_URL
    global DEFAULT_SEED, DEFAULT_PLATFORM, DEFAULT_LANG, DEFAULT_TIMEZONE
    global GL_BACKEND, CHROME_BIN, SINGBOX_BIN, XRAY_BIN, SINGBOX_TMP_DIR
    global INTERNAL_TOKEN_FILE, INTERNAL_TOKEN_PATH, VNC_SECRET_FILE
    global ADMIN_SESSION_COOKIE, ADMIN_SESSION_TTL_SEC, ADMIN_COOKIE_REFRESH_INTERVAL_SEC
    global LOGIN_RL_WINDOW_SEC, LOGIN_RL_MAX_FAILS, LOGIN_RL_GLOBAL_MAX_FAILS, LOGIN_RL_MAX_KEYS
    global DESKTOP_TICKET_TTL_SEC
    global IMPLICIT_WS_ACQUIRE_TIMEOUT_SEC, IMPLICIT_WS_HANDSHAKE_TIMEOUT_SEC
    global IMPLICIT_WS_HTTP_WRITE_TIMEOUT_SEC, IMPLICIT_WS_MISSING_GRACE_SEC, IMPLICIT_WS_TTL_SEC
    global CLAIM_IDEMPOTENCY_TTL_SEC, MAX_READONLY_LEASES_PER_ENV
    global CDP_PORT_MIN, CDP_PORT_MAX, FP_CDP_BIND_ADDR, RELAY_PORT_OFFSET, ENV_ID_RE
    global ALLOWED_PLATFORMS, ALLOWED_DPRS, DEFAULT_DPR, DEFAULT_WINDOW_SIZE
    global ALLOWED_MEDIA_DEVICE_MODES, DEFAULT_MEDIA_DEVICE_MODE
    global FP_BROWSER_ENGINE, FP_BROWSER_USER, FP_USE_SANDBOX, FP_APOSTATE_NOISE, FP_APOSTATE_ANCHOR
    global FP_DISABLE_SPOOFING, FP_HARDWARE_CONCURRENCY_CHOICES
    global TASKBAR_HEIGHT_PX, WINDOW_SIZE_RE, DECOR_BIN

    PROFILE_ROOT = Path(os.environ.get("FP_PROFILE_ROOT", "/profile"))
    MANAGER_DIR = PROFILE_ROOT / "_fp_manager"
    ENVS_DIR = MANAGER_DIR / "envs"
    PROFILES_FILE = MANAGER_DIR / "profiles.json"

    MANAGER_HOST = os.environ.get("FP_MANAGER_HOST", "0.0.0.0")
    MANAGER_PORT = int(os.environ.get("FP_MANAGER_PORT", "9300"))
    PUBLIC_GATEWAY_URL = (
        os.environ.get("PUBLIC_GATEWAY_URL", "").strip()
        or "https://your-cdp-domain.example.com"
    ).rstrip("/")
    DEFAULT_SEED = int(os.environ.get("FP_SEED", "10042001"))
    DEFAULT_PLATFORM = os.environ.get("FP_PLATFORM", "windows")
    DEFAULT_LANG = os.environ.get("FP_LANG", "en-US")
    DEFAULT_TIMEZONE = os.environ.get("FP_TIMEZONE", "UTC")
    GL_BACKEND = os.environ.get("GL_BACKEND", "gl")
    CHROME_BIN = os.environ.get("FP_CHROME_BIN", "/opt/fp-chromium/chrome")
    SINGBOX_BIN = os.environ.get("SINGBOX_BIN", "/usr/local/bin/sing-box")
    XRAY_BIN = os.environ.get("XRAY_BIN", "/usr/local/bin/xray")
    SINGBOX_TMP_DIR = Path(
        os.environ.get("FP_TMP_DIR") or ("/tmp" if os.name != "nt" else tempfile.gettempdir())
    )
    INTERNAL_TOKEN_FILE = Path(os.environ.get("FP_INTERNAL_TOKEN_FILE", "/run/fp-internal.token"))
    INTERNAL_TOKEN_PATH = INTERNAL_TOKEN_FILE
    VNC_SECRET_FILE = Path(os.environ.get("FP_VNC_SECRET_FILE", "/run/fp-vnc.secret"))
    ADMIN_SESSION_COOKIE = "fp_admin_session"
    ADMIN_SESSION_TTL_SEC = max(60, int(os.environ.get("ADMIN_SESSION_TTL", "86400")))
    ADMIN_COOKIE_REFRESH_INTERVAL_SEC = min(3600, max(1, ADMIN_SESSION_TTL_SEC // 2))
    LOGIN_RL_WINDOW_SEC = max(10, int(os.environ.get("LOGIN_RL_WINDOW_SEC", "60")))
    LOGIN_RL_MAX_FAILS = max(1, int(os.environ.get("LOGIN_RL_MAX_FAILS", "5")))
    LOGIN_RL_GLOBAL_MAX_FAILS = max(LOGIN_RL_MAX_FAILS, int(os.environ.get("LOGIN_RL_GLOBAL_MAX_FAILS", "30")))
    LOGIN_RL_MAX_KEYS = 1024
    DESKTOP_TICKET_TTL_SEC = 15.0
    IMPLICIT_WS_ACQUIRE_TIMEOUT_SEC = 30.0
    IMPLICIT_WS_HANDSHAKE_TIMEOUT_SEC = 15.0
    IMPLICIT_WS_HTTP_WRITE_TIMEOUT_SEC = 25.0
    IMPLICIT_WS_MISSING_GRACE_SEC = 5.0
    IMPLICIT_WS_TTL_SEC = 45.0
    CLAIM_IDEMPOTENCY_TTL_SEC = 120.0
    MAX_READONLY_LEASES_PER_ENV = 5

    CDP_PORT_MIN = 19201
    CDP_PORT_MAX = 19299
    FP_CDP_BIND_ADDR = normalize_cdp_bind_addr(os.environ.get("FP_CDP_BIND_ADDR"))
    RELAY_PORT_OFFSET = int(os.environ.get("FP_RELAY_PORT_OFFSET", "1000"))
    ENV_ID_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,31}\Z")
    ALLOWED_PLATFORMS = {"windows", "macos", "linux"}
    ALLOWED_DPRS = (1.0, 1.25, 1.5)
    DEFAULT_DPR = 1.0
    DEFAULT_WINDOW_SIZE = "maximized"
    ALLOWED_MEDIA_DEVICE_MODES = ("fake", "none", "real")
    DEFAULT_MEDIA_DEVICE_MODE = "fake"
    FP_BROWSER_ENGINE = os.environ.get("FP_BROWSER_ENGINE", "apostate-chromium").strip() or "apostate-chromium"
    FP_BROWSER_USER = os.environ.get("FP_BROWSER_USER", "").strip()
    FP_USE_SANDBOX = os.environ.get("FP_USE_SANDBOX", "auto").strip().lower() or "auto"
    # Apostate Canvas/WebGL edge readback noise (--fingerprint-noise), default OFF (false).
    # Tradeoff:
    # - OFF (default, recommended): 100% native unmodified pixels; passes PixelScan ("No masking detected")
    #   and multi-scale Canvas checks by blending into common real-machine hashes (Linux vs Windows personas
    #   still naturally produce distinct native hashes). Best for AI/SaaS/Cloudflare single or low-volume accounts.
    # - ON (per-workspace canvas_noise=true or FP_APOSTATE_NOISE=true): deterministic +/-1 edge-pixel perturbation
    #   per seed (toDataURL === toBlob, solid fills clean) so same-OS workspaces on one host yield distinct Canvas
    #   hashes for heavy multi-account anti-correlation, at the cost of triggering anti-noise detectors (e.g.
    #   PixelScan "Masking detected" / 100% unique Canvas hash / sharp-edge pixel delta checks).
    FP_APOSTATE_NOISE = os.environ.get("FP_APOSTATE_NOISE", "false").strip().lower() in ("1", "true", "yes", "on")
    FP_APOSTATE_ANCHOR = os.environ.get("FP_APOSTATE_ANCHOR", "").strip()
    # Legacy workaround only used by the optional Adryfish Chromium 150 adapter.
    FP_DISABLE_SPOOFING = "canvas,clientrects"
    FP_HARDWARE_CONCURRENCY_CHOICES = (4, 8, 12, 16)
    TASKBAR_HEIGHT_PX = max(0, int(os.environ.get("FP_TASKBAR_HEIGHT", "40")))
    WINDOW_SIZE_RE = re.compile(r"\A(\d{3,4})\s*[xX,*]\s*(\d{3,4})\Z")
    DECOR_BIN = "/usr/local/bin/fp_decor.py"

    fp_mod = sys.modules.get("fp_manager")
    if fp_mod is not None and getattr(fp_mod, "_FP_RELOAD_GUARD", False):
        cfg_globals = globals()
        for key in _RELOADED_CONFIG_KEYS:
            if key in fp_mod.__dict__:
                fp_mod.__dict__[key] = cfg_globals[key]


reload_from_env()

_SCRUBBED_CHILD_ENV_KEYS = frozenset({
    "ADMIN_PASSWORD",
    "ADMIN_PW",
    "MANAGER_INTERNAL_TOKEN",
    "CDP_TOKEN",
    "VNC_PASSWORD",
    "VNC_PW",
    "RDP_PASSWORD",
    "RDP_PW",
    "FP_VNC_SECRET_FILE",
})


def _scrubbed_child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _SCRUBBED_CHILD_ENV_KEYS}
    if extra:
        env.update(extra)
    return env


PALETTE_LIST = [
    ("blue", "晴空蓝", "#2563EB"),
    ("emerald", "薄荷绿", "#059669"),
    ("amber", "琥珀橙", "#D97706"),
    ("violet", "鸢尾紫", "#7C3AED"),
    ("rose", "珊瑚粉", "#E11D48"),
    ("cyan", "碧海青", "#0891B2"),
    ("lime", "青柠绿", "#65A30D"),
    ("indigo", "靛青蓝", "#4F46E5"),
    ("teal", "松石青", "#0D9488"),
]
COLOR_MAP = {k: h for k, _label, h in PALETTE_LIST}

MAX_TAGS_PER_ENV = 12
MAX_TAG_LEN = 24

HANDOFF_REASON_LABELS = {
    "login_expired": "登录失效",
    "2fa_required": "二次验证",
    "captcha_challenge": "人机验证",
    "high_risk_confirm": "高危确认",
    "manual_assist": "人工协助",
}
REASON_KEY_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,31}\Z")


class UnauthorizedError(Exception):
    def __init__(self, message: str = "未授权访问，请先完成身份认证", error_code: str = "UNAUTHORIZED"):
        super().__init__(message)
        self.error_code = error_code


class CSRFError(Exception):
    def __init__(self, message: str = "CSRF 令牌缺失或校验失败", error_code: str = "CSRF_INVALID"):
        super().__init__(message)
        self.error_code = error_code


class ConflictError(Exception):
    def __init__(self, message: str, error_code: str = "CONFLICT", extra: dict | None = None):
        super().__init__(message)
        self.error_code = error_code
        self.extra = extra or {}


class LockedError(Exception):
    def __init__(self, message: str, error_code: str = "LOCKED", extra: dict | None = None):
        super().__init__(message)
        self.error_code = error_code
        self.extra = extra or {}


class RateLimitError(Exception):
    def __init__(self, message: str, retry_after: int = 60, error_code: str = "RATE_LIMITED"):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))
        self.error_code = error_code


def normalize_tags(raw: object, *, strict: bool = False) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        parts: list[object] = re.split(r"[,，\n]+", raw)
    elif isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        if strict:
            raise ValueError("tags 必须为字符串数组")
        return []

    out: list[str] = []
    seen: set[str] = set()
    for item in parts:
        if not isinstance(item, str):
            if strict:
                raise ValueError("每个标签必须为字符串")
            continue
        cleaned = item.strip().lstrip("#").strip()
        if not cleaned:
            continue
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
            if strict:
                raise ValueError("标签包含非法控制字符")
            continue
        if len(cleaned) > MAX_TAG_LEN:
            if strict:
                raise ValueError(f"单个标签长度不能超过 {MAX_TAG_LEN} 个字符")
            cleaned = cleaned[:MAX_TAG_LEN]
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(cleaned)
        if len(out) > MAX_TAGS_PER_ENV:
            if strict:
                raise ValueError(f"单个环境最多设置 {MAX_TAGS_PER_ENV} 个标签")
            return out[:MAX_TAGS_PER_ENV]
    return out


def normalize_color(val: str | None, fallback_idx: int = 0) -> str:
    v = (val or "").strip()
    if v.lower() in COLOR_MAP:
        return v.lower()
    if re.fullmatch(r"\A#[0-9a-fA-F]{6}\Z", v):
        return v.upper()
    return PALETTE_LIST[fallback_idx % len(PALETTE_LIST)][0]


def resolve_color_hex(val: str | None) -> str:
    v = (val or "").strip()
    if v.lower() in COLOR_MAP:
        return COLOR_MAP[v.lower()]
    if re.fullmatch(r"\A#[0-9a-fA-F]{6}\Z", v):
        return v.upper()
    return "#2563EB"


def hex_to_skcolor(hex_rgb: str) -> int:
    val = 0xFF000000 | int(hex_rgb.lstrip("#"), 16)
    return val - 0x100000000 if val >= 0x80000000 else val


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def utc_offset_iso(seconds: float) -> str:
    return (
        (datetime.now(timezone.utc) + timedelta(seconds=max(0.0, seconds)))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[fp-manager {ts}] {msg}", flush=True)


def load_or_init_internal_token(explicit_token: str | None = None) -> str:
    if explicit_token is not None and explicit_token.strip():
        return explicit_token.strip()
    env_tok = os.environ.get("MANAGER_INTERNAL_TOKEN", "").strip()
    if env_tok:
        return env_tok
    try:
        if INTERNAL_TOKEN_FILE.is_file():
            file_tok = INTERNAL_TOKEN_FILE.read_text(encoding="utf-8").strip()
            if file_tok:
                return file_tok
    except OSError:
        pass
    gen_tok = secrets.token_hex(32)
    try:
        INTERNAL_TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp_tok = Path(f"{INTERNAL_TOKEN_FILE}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        try:
            fd = os.open(str(tmp_tok), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                try:
                    os.chmod(fd, 0o600)
                except (OSError, NotImplementedError, TypeError):
                    pass
                os.write(fd, (gen_tok + "\n").encode("ascii"))
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp_tok, INTERNAL_TOKEN_FILE)
        except Exception:
            try:
                tmp_tok.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        try:
            os.chmod(INTERNAL_TOKEN_FILE, 0o600)
        except OSError:
            pass
    except OSError as exc:
        log(f"内部服务令牌文件写入跳过 ({INTERNAL_TOKEN_FILE}): {exc}")
    return gen_tok


def load_and_unlink_vnc_secret(explicit_secret: str | None = None) -> str:
    if explicit_secret is not None:
        return explicit_secret.rstrip("\r\n")
    secret_val = ""
    secret_path = VNC_SECRET_FILE
    try:
        if secret_path.is_file():
            secret_val = secret_path.read_text(encoding="utf-8").rstrip("\r\n")
    except OSError as exc:
        log(f"读取 VNC 凭据文件失败 ({secret_path}): {exc}")
    finally:
        try:
            if secret_path.exists() or secret_path.is_symlink():
                secret_path.unlink()
        except OSError as exc:
            log(f"清理 VNC 凭据文件失败 ({secret_path}): {exc}")
    if secret_val:
        return secret_val
    env_val = os.environ.get("VNC_PASSWORD") or os.environ.get("VNC_PW") or ""
    return env_val.rstrip("\r\n")


def _sanitize_next_path(raw: str | None) -> str:
    val = (raw or "").strip()
    if not val or len(val) > 1024:
        return "/"
    if not val.startswith("/") or val.startswith("//") or "\\" in val:
        return "/"
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in val):
        return "/"
    lower_val = val.lower()
    if "%0d" in lower_val or "%0a" in lower_val or "%5c" in lower_val:
        return "/"
    try:
        sp = urllib.parse.urlsplit(val)
    except ValueError:
        return "/"
    if sp.scheme or sp.netloc:
        return "/"
    if not sp.path.startswith("/") or sp.path.startswith("//"):
        return "/"
    if "://" in sp.path:
        return "/"
    unq_path = urllib.parse.unquote(sp.path)
    if not unq_path.startswith("/") or unq_path.startswith("//") or "\\" in unq_path:
        return "/"
    return val


def _build_active_tab(tabs_list: list[dict]) -> dict | None:
    if not tabs_list:
        return None
    t = tabs_list[0]
    url = str(t.get("url") or "")
    domain = ""
    try:
        domain = urllib.parse.urlsplit(url).hostname or ""
    except Exception:
        domain = ""
    is_blank = url in ("", "about:blank", "chrome://newtab/", "chrome://new-tab-page/")
    return {
        "id": str(t.get("id") or ""),
        "title": str(t.get("title") or "")[:160],
        "url": url[:512],
        "domain": domain,
        "is_blank": is_blank,
    }


def _http_json_sync(url: str, method: str = "GET", timeout: float = 1.5):
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
        return json.loads(raw) if raw else {}


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(f"{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
