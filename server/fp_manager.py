#!/usr/bin/env python3
"""Multi-profile manager & authenticated proxy relay for fingerprint-browser (PID 1)."""

import asyncio
import base64
import copy
import ctypes
from datetime import datetime, timedelta, timezone
import hashlib
import html
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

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
SINGBOX_TMP_DIR = Path(
    os.environ.get("FP_TMP_DIR") or ("/tmp" if os.name != "nt" else tempfile.gettempdir())
)
INTERNAL_TOKEN_FILE = Path(os.environ.get("FP_INTERNAL_TOKEN_FILE", "/run/fp-internal.token"))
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
RELAY_PORT_OFFSET = int(os.environ.get("FP_RELAY_PORT_OFFSET", "1000"))
ENV_ID_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,31}\Z")
ALLOWED_PLATFORMS = {"windows", "macos", "linux"}
ALLOWED_DPRS = (1.0, 1.25, 1.5)
DEFAULT_DPR = 1.0
DEFAULT_WINDOW_SIZE = "maximized"
ALLOWED_MEDIA_DEVICE_MODES = ("fake", "none", "real")
DEFAULT_MEDIA_DEVICE_MODE = "fake"
# Temporary workaround for Chromium 150.0.7871.186 canvas measureText/getImageData spoofing bug.
FP_DISABLE_SPOOFING = "canvas,clientrects"
FP_HARDWARE_CONCURRENCY_CHOICES = (4, 8, 12, 16)
TASKBAR_HEIGHT_PX = max(0, int(os.environ.get("FP_TASKBAR_HEIGHT", "40")))
WINDOW_SIZE_RE = re.compile(r"\A(\d{3,4})\s*[xX,*]\s*(\d{3,4})\Z")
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
ALLOWED_PROXY_SCHEMES = {
    "http",
    "https",
    "socks4",
    "socks4a",
    "socks5",
    "socks5h",
    "ss",
    "vless",
    "vmess",
    "trojan",
    "hysteria2",
    "hy2",
    "tuic",
}
ALWAYS_MASK_SCHEMES = {
    "ss",
    "vless",
    "vmess",
    "trojan",
    "hysteria2",
    "hy2",
    "tuic",
}
SS_SUPPORTED_METHODS = {
    "2022-blake3-aes-128-gcm": 16,
    "2022-blake3-aes-256-gcm": 32,
    "2022-blake3-chacha20-poly1305": 32,
    "aes-128-gcm": 0,
    "aes-192-gcm": 0,
    "aes-256-gcm": 0,
    "chacha20-ietf-poly1305": 0,
    "xchacha20-ietf-poly1305": 0,
    "none": 0,
    "aes-128-ctr": 0,
    "aes-192-ctr": 0,
    "aes-256-ctr": 0,
    "aes-128-cfb": 0,
    "aes-192-cfb": 0,
    "aes-256-cfb": 0,
    "rc4-md5": 0,
    "chacha20-ietf": 0,
    "xchacha20": 0,
}
SCHEME_PREFIX_RE = re.compile(r"\A([a-zA-Z][a-zA-Z0-9+.-]{0,15})://")
DECOR_BIN = "/usr/local/bin/fp_decor.py"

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
    return (datetime.now(timezone.utc) + timedelta(seconds=max(0.0, seconds))).replace(microsecond=0).isoformat().replace("+00:00", "Z")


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


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[fp-manager {ts}] {msg}", flush=True)


def _b64_decode_bytes(raw: str) -> bytes:
    s = (raw or "").strip()
    if not s:
        raise ValueError("Base64 内容为空")
    if "%" in s:
        s = urllib.parse.unquote(s)
    s = re.sub(r"\s+", "", s)
    s = s.replace("-", "+").replace("_", "/")
    s = s.rstrip("=")
    if not s or not re.fullmatch(r"[A-Za-z0-9+/]+", s):
        raise ValueError("无效的 Base64 编码")
    pad = (4 - (len(s) % 4)) % 4
    if pad == 3:
        raise ValueError("无效的 Base64 长度")
    return base64.b64decode((s + ("=" * pad)).encode("ascii"))


def _b64_decode_str(raw: str) -> str:
    return _b64_decode_bytes(raw).decode("utf-8")


def _parse_host_port(hostport: str, default_port: int | None = None) -> tuple[str, int]:
    hp = (hostport or "").strip().rstrip("/")
    if not hp:
        raise ValueError("代理主机名无效")
    host = ""
    port: int | None = None
    if hp.startswith("["):
        end = hp.find("]")
        if end == -1:
            raise ValueError("IPv6 地址缺少闭合括号")
        host = hp[1:end].strip()
        try:
            ipaddress.ip_address(host)
        except ValueError as exc:
            raise ValueError("括号内的 IP 地址格式无效") from exc
        rest = hp[end + 1 :].strip()
        if rest:
            if not rest.startswith(":") or not rest[1:].isdigit():
                raise ValueError("代理端口格式无效")
            port = int(rest[1:])
    else:
        if ":" in hp:
            h_part, p_part = hp.rsplit(":", 1)
            if ":" in h_part:
                raise ValueError("IPv6 地址必须使用方括号包裹，例如 [::1]:443")
            if not p_part.isdigit():
                raise ValueError("代理端口格式无效")
            host = h_part.strip()
            port = int(p_part)
        else:
            host = hp.strip()
        if ":" in host:
            raise ValueError("IPv6 地址必须使用方括号包裹，例如 [::1]:443")

    if not host or any(c in host for c in (" ", "\t", "\r", "\n", "/", "?", "#", "@")):
        raise ValueError("代理主机名无效")
    if port is None:
        if default_port is None:
            raise ValueError("缺少代理端口")
        port = default_port
    if not (1 <= port <= 65535):
        raise ValueError("代理端口超出范围")
    return host, port


def _parse_query_exact(qs: str) -> dict[str, list[str]]:
    """Parse URL query string without converting '+' to space."""
    out: dict[str, list[str]] = {}
    if not qs:
        return out
    for seg in qs.split("&"):
        if not seg:
            continue
        k_raw, eq, v_raw = seg.partition("=")
        k = urllib.parse.unquote(k_raw)
        v = urllib.parse.unquote(v_raw) if eq else ""
        out.setdefault(k, []).append(v)
    return out


def _qfirst(qmap: dict[str, list[str]], *keys: str, default: str = "") -> str:
    for k in keys:
        vals = qmap.get(k)
        if vals and vals[0] != "":
            return vals[0]
    return default


def _qbool(qmap: dict[str, list[str]], *keys: str, default: bool = False) -> bool:
    val = _qfirst(qmap, *keys, default="").strip().lower()
    if not val:
        return default
    return val in ("1", "true", "yes", "on")


def _build_tls_config(
    *,
    enabled: bool,
    host: str,
    sni: str = "",
    insecure: bool = False,
    alpn: str = "",
    fp: str = "",
    reality_pbk: str = "",
    reality_sid: str = "",
) -> dict | None:
    if not enabled and not reality_pbk:
        return None
    tls: dict = {"enabled": True}
    server_name = sni.strip()
    if not server_name:
        try:
            ipaddress.ip_address(host.strip("[]"))
        except ValueError:
            server_name = host
    if server_name:
        tls["server_name"] = server_name
    if insecure:
        tls["insecure"] = True
    if alpn.strip():
        alpn_list = [x.strip() for x in alpn.split(",") if x.strip()]
        if alpn_list:
            tls["alpn"] = alpn_list
    if reality_pbk.strip():
        use_fp = fp.strip() or "chrome"
        tls["utls"] = {"enabled": True, "fingerprint": use_fp}
        tls["reality"] = {
            "enabled": True,
            "public_key": reality_pbk.strip(),
            "short_id": reality_sid.strip(),
        }
    elif fp.strip():
        tls["utls"] = {"enabled": True, "fingerprint": fp.strip()}
    return tls


def _build_v2ray_transport(
    net: str,
    *,
    path: str = "",
    req_host: str = "",
    service_name: str = "",
    header_type: str = "",
) -> dict | None:
    t = (net or "tcp").strip().lower()
    if t in ("", "tcp", "raw", "none"):
        if header_type.strip().lower() == "http":
            tr: dict = {"type": "http"}
            if path.strip():
                tr["path"] = path.strip()
            if req_host.strip():
                tr["host"] = [x.strip() for x in req_host.split(",") if x.strip()]
            return tr
        return None
    if t in ("ws", "websocket"):
        ws_path = path.strip() or "/"
        early_data = 0
        if "?" in ws_path:
            base_path, _, raw_q = ws_path.partition("?")
            kept_segs: list[str] = []
            for seg in raw_q.split("&"):
                k_raw, eq, v_raw = seg.partition("=")
                if eq and urllib.parse.unquote(k_raw) == "ed":
                    v_unq = urllib.parse.unquote(v_raw)
                    if v_unq.isdigit():
                        early_data = int(v_unq)
                        continue
                kept_segs.append(seg)
            base_path = base_path or "/"
            ws_path = f"{base_path}?{'&'.join(kept_segs)}" if kept_segs else base_path
        tr = {"type": "ws", "path": ws_path}
        if req_host.strip():
            tr["headers"] = {"Host": req_host.strip()}
        if early_data > 0:
            tr["max_early_data"] = early_data
            tr["early_data_header_name"] = "Sec-WebSocket-Protocol"
        return tr
    if t == "grpc":
        tr = {"type": "grpc"}
        sn = (service_name or path).strip().lstrip("/")
        if sn:
            tr["service_name"] = sn
        return tr
    if t in ("h2", "http"):
        tr = {"type": "http", "path": path.strip() or "/"}
        if req_host.strip():
            tr["host"] = [x.strip() for x in req_host.split(",") if x.strip()]
        return tr
    if t == "httpupgrade":
        tr = {"type": "httpupgrade", "path": path.strip() or "/"}
        if req_host.strip():
            tr["host"] = req_host.strip()
        return tr
    if t == "quic":
        return {"type": "quic"}
    raise ValueError(f"不支持的传输层类型 '{t}'")


def _validate_ss_method_and_key(method: str, password: str) -> tuple[str, str]:
    m = method.strip().lower()
    if m == "chacha20-poly1305":
        m = "chacha20-ietf-poly1305"
    if m not in SS_SUPPORTED_METHODS:
        raise ValueError(f"不支持的 Shadowsocks 加密方式 '{method}'")
    if m != "none" and not password:
        raise ValueError("Shadowsocks 密码不能为空")
    req_key_len = SS_SUPPORTED_METHODS[m]
    if req_key_len > 0:
        for part in password.split(":"):
            try:
                raw_k = base64.b64decode(part.strip(), validate=True)
            except Exception as exc:
                raise ValueError(f"Shadowsocks 2022 密钥必须为有效 Base64 ({m})") from exc
            if len(raw_k) != req_key_len:
                raise ValueError(f"Shadowsocks 2022 密钥长度错误: 需要 {req_key_len} 字节，实际 {len(raw_k)} 字节")
    return m, password


def parse_proxy_url(proxy_url: str) -> dict:
    raw_url = (proxy_url or "").strip()
    if not raw_url:
        raise ValueError("代理地址不能为空")
    if "://***" in raw_url:
        raise ValueError("请输入完整的代理节点链接，不能提交脱敏占位符")
    m = SCHEME_PREFIX_RE.match(raw_url)
    if not m:
        raise ValueError("代理地址缺少协议前缀 (例如 ss://, vless://, socks5://)")
    scheme = m.group(1).lower()
    if scheme not in ALLOWED_PROXY_SCHEMES:
        raise ValueError(
            f"不支持的代理协议 '{scheme}'，支持 http / https / socks4 / socks5 / ss / vless / vmess / trojan / hy2 / tuic"
        )

    after_scheme = raw_url[m.end() :]
    main_part, _, _fragment = after_scheme.partition("#")
    if not main_part:
        raise ValueError("代理地址内容为空")

    # 1. Shadowsocks (SIP002, Legacy Full-Base64, Plaintext; AEAD & Shadowsocks 2022)
    if scheme == "ss":
        auth_part, _, query_str = main_part.partition("?")
        auth_raw = auth_part.strip()
        qmap = _parse_query_exact(query_str)
        if "@" not in auth_raw:
            try:
                decoded = _b64_decode_str(auth_raw)
            except ValueError:
                if auth_raw.endswith("/"):
                    decoded = _b64_decode_str(auth_raw.rstrip("/"))
                else:
                    raise
            if "@" not in decoded or ":" not in decoded:
                raise ValueError("无效的 ss:// Base64 节点链接")
            userinfo, hostport = decoded.rsplit("@", 1)
            method_raw, password = userinfo.split(":", 1)
        else:
            auth_clean = auth_raw.rstrip("/")
            raw_userinfo, hostport = auth_clean.rsplit("@", 1)
            unquoted_u = urllib.parse.unquote(raw_userinfo)
            if ":" in unquoted_u:
                method_raw, password = unquoted_u.split(":", 1)
            else:
                decoded_u = _b64_decode_str(raw_userinfo)
                if ":" not in decoded_u:
                    raise ValueError("ss:// 用户信息缺少加密方式与密码分隔符")
                method_raw, password = decoded_u.split(":", 1)

        host, port = _parse_host_port(hostport)
        method, password = _validate_ss_method_and_key(method_raw, password)
        outbound: dict = {
            "type": "shadowsocks",
            "tag": "proxy",
            "server": host,
            "server_port": port,
            "method": method,
            "password": password,
        }
        plugin_raw = _qfirst(qmap, "plugin")
        if plugin_raw:
            p_name, p_opts = plugin_raw.split(";", 1) if ";" in plugin_raw else (plugin_raw, "")
            p_name = p_name.strip()
            if p_name == "simple-obfs":
                p_name = "obfs-local"
            if p_name:
                outbound["plugin"] = p_name
                if p_opts:
                    outbound["plugin_opts"] = p_opts
        if _qbool(qmap, "uot", "udp-over-tcp"):
            outbound["udp_over_tcp"] = True
        return {
            "scheme": scheme,
            "host": host,
            "port": port,
            "has_auth": True,
            "outbound": outbound,
        }

    # 2. VMess (V2RayN Base64-JSON & Standard / Shadowrocket URL)
    if scheme == "vmess":
        auth_part, _has_q, query_str = main_part.partition("?")
        auth_raw = auth_part.strip()
        qmap = _parse_query_exact(query_str)
        if "@" not in auth_raw:
            try:
                decoded = _b64_decode_str(auth_raw)
            except ValueError:
                if auth_raw.endswith("/"):
                    decoded = _b64_decode_str(auth_raw.rstrip("/"))
                else:
                    raise
            if decoded.lstrip().startswith("{"):
                try:
                    j = json.loads(decoded)
                except Exception as exc:
                    raise ValueError("无效的 vmess:// JSON 配置") from exc
                if not isinstance(j, dict):
                    raise ValueError("无效的 vmess:// JSON 对象")
                host_raw = str(j.get("add") or "").strip()
                port_raw = str(j.get("port") or "").strip()
                if not port_raw.isdigit():
                    raise ValueError("vmess:// 端口无效")
                hp_expr = f"[{host_raw}]:{port_raw}" if (":" in host_raw and not host_raw.startswith("[")) else f"{host_raw}:{port_raw}"
                host, port = _parse_host_port(hp_expr)
                uuid = str(j.get("id") or "").strip()
                if not uuid:
                    raise ValueError("vmess:// 缺少 UUID (id)")
                aid_raw = str(j.get("aid") if j.get("aid") is not None else (j.get("alterId") or "0")).strip()
                aid = int(aid_raw) if aid_raw.isdigit() else 0
                scy = str(j.get("scy") or j.get("security") or "auto").strip().lower() or "auto"
                net = str(j.get("net") or "tcp").strip().lower()
                header_type = str(j.get("type") or "none").strip().lower()
                req_host = str(j.get("host") or "").strip()
                path = str(j.get("path") or "").strip()
                service_name = str(j.get("serviceName") or "").strip()
                tls_val = str(j.get("tls") or "").strip().lower()
                tls_enabled = tls_val in ("tls", "1", "true", "yes")
                sni = str(j.get("sni") or req_host or "").strip()
                alpn_raw = j.get("alpn")
                if isinstance(alpn_raw, (list, tuple)):
                    alpn = ",".join(str(x).strip() for x in alpn_raw if str(x).strip())
                else:
                    alpn = str(alpn_raw or "").strip()
                fp = str(j.get("fp") or "").strip()
                insecure = str(j.get("allowInsecure") or j.get("insecure") or "").strip().lower() in ("1", "true", "yes")

                outbound = {
                    "type": "vmess",
                    "tag": "proxy",
                    "server": host,
                    "server_port": port,
                    "uuid": uuid,
                    "security": scy,
                    "alter_id": aid,
                }
                tls_cfg = _build_tls_config(enabled=tls_enabled, host=host, sni=sni, insecure=insecure, alpn=alpn, fp=fp)
                if tls_cfg:
                    outbound["tls"] = tls_cfg
                tr_cfg = _build_v2ray_transport(net, path=path, req_host=req_host, service_name=service_name, header_type=header_type)
                if tr_cfg:
                    outbound["transport"] = tr_cfg
                return {
                    "scheme": scheme,
                    "host": host,
                    "port": port,
                    "has_auth": True,
                    "outbound": outbound,
                }
            if "@" in decoded:
                auth_clean = decoded.strip().rstrip("/")
            else:
                raise ValueError("无效的 vmess:// 链接格式")
        else:
            auth_clean = auth_raw.rstrip("/")

        raw_userinfo, hostport = auth_clean.rsplit("@", 1)

        host, port = _parse_host_port(hostport)
        u_unq = urllib.parse.unquote(raw_userinfo)
        if ":" in u_unq:
            scy, uuid = u_unq.split(":", 1)
        else:
            uuid = u_unq
            scy = _qfirst(qmap, "encryption", "scy", "security_cipher", default="auto")
        if scy in ("none", "tls", "reality"):
            scy = "auto"
        uuid = uuid.strip()
        if not uuid:
            raise ValueError("vmess:// 缺少 UUID")
        aid_str = _qfirst(qmap, "alterId", "aid", default="0")
        aid = int(aid_str) if aid_str.isdigit() else 0
        net = _qfirst(qmap, "type", "net", "obfs", default="tcp").lower()
        if net == "websocket":
            net = "ws"
        req_host = _qfirst(qmap, "host", "obfsParam", default="")
        path = _qfirst(qmap, "path", default="")
        service_name = _qfirst(qmap, "serviceName", "service_name", default="")
        sec = _qfirst(qmap, "security", default="").lower()
        tls_enabled = (sec == "tls") or _qbool(qmap, "tls")
        sni = _qfirst(qmap, "sni", "peer", default=req_host)
        alpn = _qfirst(qmap, "alpn", default="")
        fp = _qfirst(qmap, "fp", default="")
        insecure = _qbool(qmap, "insecure", "allowInsecure", "allow_insecure", "skip-cert-verify")

        outbound = {
            "type": "vmess",
            "tag": "proxy",
            "server": host,
            "server_port": port,
            "uuid": uuid,
            "security": scy or "auto",
            "alter_id": aid,
        }
        tls_cfg = _build_tls_config(enabled=tls_enabled, host=host, sni=sni, insecure=insecure, alpn=alpn, fp=fp)
        if tls_cfg:
            outbound["tls"] = tls_cfg
        tr_cfg = _build_v2ray_transport(net, path=path, req_host=req_host, service_name=service_name)
        if tr_cfg:
            outbound["transport"] = tr_cfg
        return {
            "scheme": scheme,
            "host": host,
            "port": port,
            "has_auth": True,
            "outbound": outbound,
        }

    # 3. VLESS (Reality, TLS, WS, gRPC, HTTPUpgrade, TCP)
    if scheme == "vless":
        auth_part, _, query_str = main_part.partition("?")
        auth_clean = auth_part.strip().rstrip("/")
        if "@" not in auth_clean:
            raise ValueError("vless:// 缺少 UUID@host:port")
        raw_userinfo, hostport = auth_clean.rsplit("@", 1)
        uuid = urllib.parse.unquote(raw_userinfo).strip()
        if not uuid:
            raise ValueError("vless:// UUID 不能为空")
        host, port = _parse_host_port(hostport, default_port=443)
        qmap = _parse_query_exact(query_str)

        flow = _qfirst(qmap, "flow").strip()
        net = _qfirst(qmap, "type", "net", default="tcp")
        header_type = _qfirst(qmap, "headerType", default="")
        req_host = _qfirst(qmap, "host", default="")
        path = _qfirst(qmap, "path", default="")
        service_name = _qfirst(qmap, "serviceName", "service_name", default="")
        sec = _qfirst(qmap, "security", default="none").strip().lower()
        pbk = _qfirst(qmap, "pbk", "publicKey", default="").strip()
        sid = _qfirst(qmap, "sid", "shortId", default="").strip()
        if sec == "reality" and not pbk:
            raise ValueError("vless:// Reality 模式缺少 pbk 公钥参数")
        tls_enabled = sec in ("tls", "reality") or bool(pbk)
        sni = _qfirst(qmap, "sni", "peer", "servername", default=req_host)
        alpn = _qfirst(qmap, "alpn", default="")
        fp = _qfirst(qmap, "fp", default="")
        insecure = _qbool(qmap, "insecure", "allowInsecure", "allow_insecure", "skip-cert-verify")

        outbound = {
            "type": "vless",
            "tag": "proxy",
            "server": host,
            "server_port": port,
            "uuid": uuid,
            "packet_encoding": _qfirst(qmap, "packetEncoding", "packet_encoding", default="xudp") or "xudp",
        }
        if flow:
            outbound["flow"] = flow
        tls_cfg = _build_tls_config(
            enabled=tls_enabled,
            host=host,
            sni=sni,
            insecure=insecure,
            alpn=alpn,
            fp=fp,
            reality_pbk=pbk if (sec == "reality" or pbk) else "",
            reality_sid=sid,
        )
        if tls_cfg:
            outbound["tls"] = tls_cfg
        tr_cfg = _build_v2ray_transport(net, path=path, req_host=req_host, service_name=service_name, header_type=header_type)
        if tr_cfg:
            outbound["transport"] = tr_cfg
        return {
            "scheme": scheme,
            "host": host,
            "port": port,
            "has_auth": True,
            "outbound": outbound,
        }

    # 4. Trojan
    if scheme == "trojan":
        auth_part, _, query_str = main_part.partition("?")
        auth_clean = auth_part.strip().rstrip("/")
        if "@" not in auth_clean:
            raise ValueError("trojan:// 缺少 password@host:port")
        raw_userinfo, hostport = auth_clean.rsplit("@", 1)
        password = urllib.parse.unquote(raw_userinfo)
        if not password:
            raise ValueError("trojan:// 密码不能为空")
        host, port = _parse_host_port(hostport, default_port=443)
        qmap = _parse_query_exact(query_str)

        net = _qfirst(qmap, "type", "net", default="tcp")
        req_host = _qfirst(qmap, "host", default="")
        path = _qfirst(qmap, "path", default="")
        service_name = _qfirst(qmap, "serviceName", "service_name", default="")
        sec = _qfirst(qmap, "security", default="tls").strip().lower()
        pbk = _qfirst(qmap, "pbk", default="").strip()
        sid = _qfirst(qmap, "sid", default="").strip()
        tls_enabled = sec != "none"
        sni = _qfirst(qmap, "sni", "peer", default=req_host)
        alpn = _qfirst(qmap, "alpn", default="")
        fp = _qfirst(qmap, "fp", default="")
        insecure = _qbool(qmap, "insecure", "allowInsecure", "allow_insecure", "skip-cert-verify")

        outbound = {
            "type": "trojan",
            "tag": "proxy",
            "server": host,
            "server_port": port,
            "password": password,
        }
        tls_cfg = _build_tls_config(
            enabled=tls_enabled,
            host=host,
            sni=sni,
            insecure=insecure,
            alpn=alpn,
            fp=fp,
            reality_pbk=pbk if sec == "reality" else "",
            reality_sid=sid,
        )
        if tls_cfg:
            outbound["tls"] = tls_cfg
        tr_cfg = _build_v2ray_transport(net, path=path, req_host=req_host, service_name=service_name)
        if tr_cfg:
            outbound["transport"] = tr_cfg
        return {
            "scheme": scheme,
            "host": host,
            "port": port,
            "has_auth": True,
            "outbound": outbound,
        }

    # 5. Hysteria2 / hy2
    if scheme in ("hysteria2", "hy2"):
        auth_part, _, query_str = main_part.partition("?")
        auth_clean = auth_part.strip().rstrip("/")
        if "@" in auth_clean:
            raw_userinfo, hostport = auth_clean.rsplit("@", 1)
            password = urllib.parse.unquote(raw_userinfo)
        else:
            password = ""
            hostport = auth_clean
        host, port = _parse_host_port(hostport, default_port=443)
        qmap = _parse_query_exact(query_str)
        if not password:
            password = _qfirst(qmap, "auth", "password")
        if not password:
            raise ValueError(f"{scheme}:// 缺少认证密码")

        sni = _qfirst(qmap, "sni", "peer", default="")
        alpn = _qfirst(qmap, "alpn", default="")
        insecure = _qbool(qmap, "insecure", "allowInsecure", "allow_insecure", "skip-cert-verify")
        obfs_type = _qfirst(qmap, "obfs", default="").strip().lower()
        obfs_pw = _qfirst(qmap, "obfs-password", "obfs_password", default="")
        up_mbps = _qfirst(qmap, "upmbps", "up_mbps", default="")
        down_mbps = _qfirst(qmap, "downmbps", "down_mbps", default="")

        outbound = {
            "type": "hysteria2",
            "tag": "proxy",
            "server": host,
            "server_port": port,
            "password": password,
            "tls": _build_tls_config(enabled=True, host=host, sni=sni, insecure=insecure, alpn=alpn),
        }
        if obfs_type == "salamander":
            outbound["obfs"] = {"type": "salamander", "password": obfs_pw}
        elif obfs_type and obfs_type != "none":
            raise ValueError(f"不支持的 Hysteria2 混淆类型 '{obfs_type}'")
        if up_mbps.isdigit() and int(up_mbps) > 0:
            outbound["up_mbps"] = int(up_mbps)
        if down_mbps.isdigit() and int(down_mbps) > 0:
            outbound["down_mbps"] = int(down_mbps)
        return {
            "scheme": scheme,
            "host": host,
            "port": port,
            "has_auth": True,
            "outbound": outbound,
        }

    # 6. TUIC
    if scheme == "tuic":
        auth_part, _, query_str = main_part.partition("?")
        auth_clean = auth_part.strip().rstrip("/")
        if "@" not in auth_clean:
            raise ValueError("tuic:// 缺少 uuid:password@host:port")
        raw_userinfo, hostport = auth_clean.rsplit("@", 1)
        u_unq = urllib.parse.unquote(raw_userinfo)
        if ":" in u_unq:
            uuid, password = u_unq.split(":", 1)
        else:
            uuid, password = u_unq, ""
        if not uuid:
            raise ValueError("tuic:// UUID 不能为空")
        host, port = _parse_host_port(hostport, default_port=443)
        qmap = _parse_query_exact(query_str)
        if not password:
            password = _qfirst(qmap, "password", default="")

        sni = _qfirst(qmap, "sni", "peer", default="")
        alpn = _qfirst(qmap, "alpn", default="")
        insecure = _qbool(qmap, "insecure", "allowInsecure", "allow_insecure", "skip-cert-verify")
        cc = _qfirst(qmap, "congestion_control", "cc", default="bbr")
        udp_mode = _qfirst(qmap, "udp_relay_mode", default="native")

        outbound = {
            "type": "tuic",
            "tag": "proxy",
            "server": host,
            "server_port": port,
            "uuid": uuid,
            "password": password,
            "congestion_control": cc,
            "udp_relay_mode": udp_mode,
            "tls": _build_tls_config(enabled=True, host=host, sni=sni, insecure=insecure, alpn=alpn),
        }
        return {
            "scheme": scheme,
            "host": host,
            "port": port,
            "has_auth": True,
            "outbound": outbound,
        }

    # 7. HTTP / HTTPS / SOCKS4 / SOCKS4A / SOCKS5 / SOCKS5H
    auth_part, _, query_str = main_part.partition("?")
    auth_clean = auth_part.strip().rstrip("/")
    username: str | None = None
    password_opt: str | None = None
    if "@" in auth_clean:
        raw_userinfo, hostport = auth_clean.rsplit("@", 1)
        if ":" in raw_userinfo:
            u_raw, p_raw = raw_userinfo.split(":", 1)
            username = urllib.parse.unquote(u_raw)
            password_opt = urllib.parse.unquote(p_raw)
        else:
            username = urllib.parse.unquote(raw_userinfo)
    else:
        hostport = auth_clean

    def_port = 443 if scheme == "https" else (8080 if scheme == "http" else 1080)
    host, port = _parse_host_port(hostport, default_port=def_port)
    qmap = _parse_query_exact(query_str)
    has_auth = bool(username is not None or password_opt is not None)

    if scheme in ("socks4", "socks4a", "socks5", "socks5h"):
        ver = "4a" if scheme in ("socks4", "socks4a") else "5"
        outbound = {
            "type": "socks",
            "tag": "proxy",
            "server": host,
            "server_port": port,
            "version": ver,
        }
        if username:
            outbound["username"] = username
        if ver == "5" and password_opt is not None:
            outbound["password"] = password_opt
    else:
        outbound = {
            "type": "http",
            "tag": "proxy",
            "server": host,
            "server_port": port,
        }
        if username is not None:
            outbound["username"] = username
        if password_opt is not None:
            outbound["password"] = password_opt
        if scheme == "https":
            sni = _qfirst(qmap, "sni", "peer", default="")
            insecure = _qbool(qmap, "insecure", "allowInsecure", "allow_insecure", "skip-cert-verify")
            outbound["tls"] = _build_tls_config(enabled=True, host=host, sni=sni, insecure=insecure)

    return {
        "scheme": scheme,
        "host": host,
        "port": port,
        "has_auth": has_auth,
        "outbound": outbound,
    }


def mask_proxy_url(proxy_url: str) -> str:
    raw = (proxy_url or "").strip()
    if not raw:
        return ""
    try:
        cfg = parse_proxy_url(raw)
        scheme = cfg["scheme"]
        host = cfg["host"]
        port = cfg["port"]
        host_fmt = f"[{host}]" if (":" in host and not host.startswith("[")) else host
        if scheme in ALWAYS_MASK_SCHEMES or cfg.get("has_auth"):
            return f"{scheme}://***@{host_fmt}:{port}"
        return f"{scheme}://{host_fmt}:{port}"
    except Exception:
        m = SCHEME_PREFIX_RE.match(raw)
        if m:
            return f"{m.group(1).lower()}://***"
        return "***"


def build_singbox_config(listen_port: int, proxy_url: str) -> dict:
    cfg = parse_proxy_url(proxy_url)
    return {
        "log": {"level": "error"},
        "dns": {
            "servers": [
                {"type": "local", "tag": "dns-bootstrap"},
            ]
        },
        "inbounds": [
            {
                "type": "http",
                "tag": "http-in",
                "listen": "127.0.0.1",
                "listen_port": int(listen_port),
            }
        ],
        "outbounds": [
            cfg["outbound"],
        ],
        "route": {
            "final": "proxy",
            "default_domain_resolver": "dns-bootstrap",
        },
    }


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
    """Loopback HTTP proxy listener backed by sing-box supporting SS/SS2022/VLESS/VMess/Trojan/HY2/TUIC/SOCKS/HTTP."""

    def __init__(self, listen_port: int, proxy_url: str, config_path: Path | None = None):
        self.listen_port = int(listen_port)
        self.proxy_url = proxy_url
        self.cfg = parse_proxy_url(proxy_url)
        self.config_path = config_path or (
            SINGBOX_TMP_DIR / f"fp-sb-port-{self.listen_port}-{secrets.token_hex(4)}.json"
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
        sb_cfg = build_singbox_config(19999, proxy_url)
        chk_path = SINGBOX_TMP_DIR / f"fp-sb-chk-{secrets.token_hex(8)}.json"
        _write_0600_json(chk_path, sb_cfg)
        try:
            try:
                proc = await asyncio.create_subprocess_exec(
                    SINGBOX_BIN,
                    "check",
                    "-c",
                    str(chk_path),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=_scrubbed_child_env(),
                )
            except FileNotFoundError as exc:
                if os.name == "nt" and SINGBOX_BIN == "/usr/local/bin/sing-box":
                    return sb_cfg
                raise ValueError("未找到 sing-box 可执行文件，无法校验代理配置") from exc
            try:
                out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            except asyncio.TimeoutError as exc:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
                raise ValueError("sing-box 配置校验超时") from exc
            if proc.returncode != 0:
                detail = (err_b or out_b or b"").decode("utf-8", "replace").strip()[:200]
                raise ValueError(f"代理节点未通过 sing-box 配置校验: {detail or f'exit={proc.returncode}'}")
            return sb_cfg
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
        eph_cfg = SINGBOX_TMP_DIR / f"fp-sb-probe-{secrets.token_hex(8)}.json"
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
            log(f"代理中继端口 {self.listen_port} 进程意外退出 ({tail})")
            auto_recover = os.environ.get("FP_RELAY_AUTO_RESTART", "").strip().lower() in ("1", "true", "yes", "on")
            if auto_recover and not self._auto_restart_attempted:
                self._auto_restart_attempted = True
                try:
                    sb_cfg = build_singbox_config(self.listen_port, self.proxy_url)
                    self._generation += 1
                    await self._spawn_locked(sb_cfg)
                    self.unexpected_exit = False
                    self.last_error = ""
                    log(f"代理中继端口 {self.listen_port} 已自动恢复监听")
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

    async def _spawn_locked(self, sb_cfg: dict) -> None:
        _write_0600_json(self.config_path, sb_cfg)
        self._stderr_tail = []
        cur_gen = self._generation
        try:
            proc = await asyncio.create_subprocess_exec(
                SINGBOX_BIN,
                "run",
                "-c",
                str(self.config_path),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                env=_scrubbed_child_env(),
            )
        except Exception:
            self._cleanup_files()
            raise
        self.proc = proc
        self._stderr_task = asyncio.create_task(self._drain_stderr(proc))

        deadline = time.monotonic() + 4.5
        ready = False
        while time.monotonic() < deadline:
            if proc.returncode is not None:
                err_hint = "; ".join(self._stderr_tail[-2:]) if self._stderr_tail else f"code={proc.returncode}"
                await self._terminate_proc_locked()
                self._cleanup_files()
                raise RuntimeError(f"本地代理中继进程启动失败 ({err_hint})")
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
            raise RuntimeError(f"本地代理中继端口 {self.listen_port} 就绪超时")

        self.unexpected_exit = False
        self.last_error = ""
        self._monitor_task = asyncio.create_task(self._monitor_proc(proc, cur_gen))

    async def start(self) -> None:
        sb_cfg = build_singbox_config(self.listen_port, self.proxy_url)
        async with self._op_lock:
            self._want_running = True
            self._auto_restart_attempted = False
            await self._terminate_proc_locked()
            await self._spawn_locked(sb_cfg)

    async def switch_upstream_with_rollback(self, new_proxy_url: str, fallback_proxy_url: str) -> None:
        new_cfg = parse_proxy_url(new_proxy_url)
        new_sb_cfg = build_singbox_config(self.listen_port, new_proxy_url)
        async with self._op_lock:
            if not self._want_running:
                raise RuntimeError("代理中继已停止，取消热切换")
            await self._terminate_proc_locked()
            try:
                await self._spawn_locked(new_sb_cfg)
                self.proxy_url = new_proxy_url
                self.cfg = new_cfg
                self._auto_restart_attempted = False
            except Exception as switch_exc:
                fb_url = (fallback_proxy_url or self.proxy_url).strip()
                try:
                    fb_cfg = parse_proxy_url(fb_url)
                    fb_sb_cfg = build_singbox_config(self.listen_port, fb_url)
                    await self._terminate_proc_locked()
                    await self._spawn_locked(fb_sb_cfg)
                    self.proxy_url = fb_url
                    self.cfg = fb_cfg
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
    cfg = parse_proxy_url(proxy_url)
    temp_port = _allocate_ephemeral_loopback_port()
    temp_cfg_path = SINGBOX_TMP_DIR / f"fp-sb-test-{secrets.token_hex(8)}.json"
    relay = SingBoxRelay(temp_port, proxy_url, config_path=temp_cfg_path)
    try:
        await relay.start()
        ip_val, elapsed_ms = await asyncio.to_thread(_probe_via_local_http_proxy, temp_port, 9.0)
        return {
            "ok": True,
            "exit_ip": ip_val,
            "exit_info": ip_val,
            "latency_ms": elapsed_ms,
            "scheme": cfg["scheme"],
        }
    except ValueError:
        raise
    except Exception as exc:
        return {
            "ok": False,
            "error": str(exc),
            "scheme": cfg["scheme"],
        }
    finally:
        await relay.stop()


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
    return _clean_bcp47_tag(DEFAULT_LANG) or "en-US"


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
        primary = extract_primary_lang(DEFAULT_LANG)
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
        return DEFAULT_DPR
    if isinstance(raw, bool):
        if strict:
            raise ValueError("缩放倍率 (DPR) 仅支持 1 / 1.25 / 1.5")
        return DEFAULT_DPR
    try:
        val = round(float(raw), 2)
    except (TypeError, ValueError) as exc:
        if strict:
            raise ValueError("缩放倍率 (DPR) 仅支持 1 / 1.25 / 1.5") from exc
        return DEFAULT_DPR
    for allowed in ALLOWED_DPRS:
        if abs(val - allowed) < 1e-6:
            return allowed
    if strict:
        raise ValueError("缩放倍率 (DPR) 仅支持 1 / 1.25 / 1.5")
    return DEFAULT_DPR


_INSTALLED_GLIBC_LOCALES: set[str] | None = None


def _norm_locale_key(name: str) -> str:
    return (name or "").strip().lower().replace("-", "")


def _get_installed_glibc_locales() -> set[str]:
    global _INSTALLED_GLIBC_LOCALES
    if _INSTALLED_GLIBC_LOCALES is not None:
        return _INSTALLED_GLIBC_LOCALES
    found: set[str] = set()
    try:
        res = subprocess.run(["locale", "-a"], capture_output=True, text=True, env=_scrubbed_child_env(), timeout=2)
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
        return DEFAULT_MEDIA_DEVICE_MODE
    if not isinstance(raw, str):
        if strict:
            raise ValueError("媒体外设模式仅支持 fake / none / real")
        return DEFAULT_MEDIA_DEVICE_MODE
    val = raw.strip().lower()
    if val in ALLOWED_MEDIA_DEVICE_MODES:
        return val
    if strict:
        raise ValueError("媒体外设模式仅支持 fake / none / real")
    return DEFAULT_MEDIA_DEVICE_MODE


def _query_x11_screen_size() -> tuple[int, int] | None:
    if os.name == "nt" or not Path("/tmp/.X11-unix").exists():
        return None
    try:
        lib = _get_x11_lib()
        dpy = lib.XOpenDisplay(os.environ.get("DISPLAY", ":99").encode("ascii"))
        if not dpy:
            return None
        try:
            lib.XDefaultScreen.argtypes = [ctypes.c_void_p]
            lib.XDefaultScreen.restype = ctypes.c_int
            lib.XDisplayWidth.argtypes = [ctypes.c_void_p, ctypes.c_int]
            lib.XDisplayWidth.restype = ctypes.c_int
            lib.XDisplayHeight.argtypes = [ctypes.c_void_p, ctypes.c_int]
            lib.XDisplayHeight.restype = ctypes.c_int
            scr = lib.XDefaultScreen(dpy)
            w = int(lib.XDisplayWidth(dpy, scr))
            h = int(lib.XDisplayHeight(dpy, scr))
            if 640 <= w <= 7680 and 480 <= h <= 4320:
                return w, h
        finally:
            lib.XCloseDisplay(dpy)
    except Exception:
        return None
    return None


def get_desktop_screen_size() -> tuple[int, int]:
    """Resolve active virtual desktop size from SCREEN_SIZE env or live X11 display (fallback 1920x1080)."""
    raw_env = (os.environ.get("SCREEN_SIZE") or "").strip()
    if raw_env:
        m = WINDOW_SIZE_RE.fullmatch(raw_env)
        if m:
            w, h = int(m.group(1)), int(m.group(2))
            if 640 <= w <= 7680 and 480 <= h <= 4320:
                return w, h
    x11_wh = _query_x11_screen_size()
    if x11_wh is not None:
        return x11_wh
    return 1920, 1080


def normalize_window_size(raw: object, *, strict: bool = False) -> str:
    if raw is None:
        return DEFAULT_WINDOW_SIZE
    if not isinstance(raw, str):
        if strict:
            raise ValueError("窗口尺寸必须为字符串（maximized 或 宽x高，如 1440x900）")
        return DEFAULT_WINDOW_SIZE
    s = raw.strip().lower()
    if not s or s in ("maximized", "max", "full", "auto"):
        return DEFAULT_WINDOW_SIZE
    m = WINDOW_SIZE_RE.fullmatch(s)
    if not m:
        if strict:
            raise ValueError("窗口尺寸格式无效，请填 maximized 或 宽x高（如 1440x900）")
        return DEFAULT_WINDOW_SIZE
    w, h = int(m.group(1)), int(m.group(2))
    if not (640 <= w <= 3840 and 480 <= h <= 2160):
        if strict:
            raise ValueError("窗口尺寸超出范围（宽 640-3840，高 480-2160）")
        return DEFAULT_WINDOW_SIZE
    return f"{w}x{h}"


def parse_window_size(raw: object) -> tuple[int, int] | None:
    norm = normalize_window_size(raw, strict=False)
    if norm == DEFAULT_WINDOW_SIZE:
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
        seed_int = DEFAULT_SEED
    digest = hashlib.sha256(f"fp-hc:{seed_int}".encode("ascii")).digest()
    idx = int.from_bytes(digest[:4], "big") % len(FP_HARDWARE_CONCURRENCY_CHOICES)
    return FP_HARDWARE_CONCURRENCY_CHOICES[idx]


def compute_effective_display(
    dpr: object,
    window_size: object,
    screen_wh: tuple[int, int] | None = None,
) -> dict:
    """Compute effective logical screen, work area, and clamped window geometry from actual desktop screen size."""
    base_w, base_h = screen_wh if screen_wh is not None else get_desktop_screen_size()
    eff_dpr = normalize_dpr(dpr)
    work_phys_h = max(480, base_h - TASKBAR_HEIGHT_PX)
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
            "effective_window_size": DEFAULT_WINDOW_SIZE,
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
    if plat not in ALLOWED_PLATFORMS:
        plat = "windows"
    SINGBOX_TMP_DIR.mkdir(parents=True, exist_ok=True)
    target = SINGBOX_TMP_DIR / f"fp-fontconfig-{plat}.conf"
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
        log(f"平台字体配置写入跳过 ({target}): {exc}")
        return None


def _sanitize_profile_before_launch(user_data_dir: Path, prof: dict | None = None) -> None:
    user_data_dir.mkdir(parents=True, exist_ok=True)
    (user_data_dir / "Default").mkdir(parents=True, exist_ok=True)
    for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        lp = user_data_dir / lock_name
        try:
            if lp.is_symlink() or lp.exists():
                lp.unlink()
        except Exception:
            pass

    color_hex = resolve_color_hex(prof.get("color") if prof else "blue")
    sk_color = hex_to_skcolor(color_hex)
    display_name = f"[{prof['id']}] {prof['name']}" if prof else "env-01"
    accept_langs = build_accept_languages(prof.get("lang") if prof else DEFAULT_LANG)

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
        if prof is not None and parse_window_size(prof.get("window_size")) is not None:
            brw.pop("window_placement", None)
        media_mode = normalize_media_device_mode(prof.get("media_device_mode") if prof else DEFAULT_MEDIA_DEVICE_MODE)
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
        _atomic_write_json(prefs_file, data)
    except Exception as exc:
        log(f"Preferences 主题与清理跳过 ({prefs_file}): {exc}")

    local_state_file = user_data_dir / "Local State"
    try:
        ls_data = json.loads(local_state_file.read_text(encoding="utf-8")) if local_state_file.is_file() else {}
        dinfo = ls_data.setdefault("profile", {}).setdefault("info_cache", {}).setdefault("Default", {})
        dinfo["name"] = display_name
        dinfo["is_using_default_name"] = False
        dinfo["profile_color_seed"] = sk_color
        dinfo["profile_highlight_color"] = sk_color
        _atomic_write_json(local_state_file, ls_data)
    except Exception as exc:
        log(f"Local State 主题写入跳过 ({local_state_file}): {exc}")


class _X11ClientMessageData(ctypes.Union):
    _fields_ = [
        ("b", ctypes.c_char * 20),
        ("s", ctypes.c_short * 10),
        ("l", ctypes.c_long * 5),
    ]


class _X11ClientMessageEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("message_type", ctypes.c_ulong),
        ("format", ctypes.c_int),
        ("data", _X11ClientMessageData),
    ]


class _X11Event(ctypes.Union):
    _fields_ = [
        ("type", ctypes.c_int),
        ("xclient", _X11ClientMessageEvent),
        ("pad", ctypes.c_long * 24),
    ]


_X11_ERR_HANDLER_TYPE = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
_X11_IGNORE_ERR = _X11_ERR_HANDLER_TYPE(lambda _dpy, _err: 0)
_X11_HANDLE = None


def _get_x11_lib():
    global _X11_HANDLE
    if _X11_HANDLE is not None:
        return _X11_HANDLE
    lib = ctypes.CDLL("libX11.so.6")
    lib.XSetErrorHandler.argtypes = [_X11_ERR_HANDLER_TYPE]
    lib.XSetErrorHandler.restype = ctypes.c_void_p
    lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
    lib.XOpenDisplay.restype = ctypes.c_void_p
    lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
    lib.XCloseDisplay.restype = ctypes.c_int
    lib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    lib.XDefaultRootWindow.restype = ctypes.c_ulong
    lib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    lib.XInternAtom.restype = ctypes.c_ulong
    lib.XChangeProperty.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong,
        ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
    ]
    lib.XChangeProperty.restype = ctypes.c_int
    lib.XGetWindowProperty.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_long, ctypes.c_long,
        ctypes.c_int, ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    lib.XGetWindowProperty.restype = ctypes.c_int
    lib.XFree.argtypes = [ctypes.c_void_p]
    lib.XFree.restype = ctypes.c_int
    lib.XSendEvent.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_long, ctypes.POINTER(_X11Event)]
    lib.XSendEvent.restype = ctypes.c_int
    lib.XRaiseWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    lib.XRaiseWindow.restype = ctypes.c_int
    lib.XSetInputFocus.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    lib.XSetInputFocus.restype = ctypes.c_int
    lib.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.XSync.restype = ctypes.c_int
    lib.XSetErrorHandler(_X11_IGNORE_ERR)
    _X11_HANDLE = lib
    return lib


def _x11_get_ulongs(lib, dpy, wid: int, atom: int, req_type: int) -> list[int]:
    actual_type = ctypes.c_ulong()
    actual_fmt = ctypes.c_int()
    nitems = ctypes.c_ulong()
    bytes_after = ctypes.c_ulong()
    data = ctypes.c_void_p()
    rc = lib.XGetWindowProperty(
        dpy, wid, atom, 0, 1024, 0, req_type,
        ctypes.byref(actual_type), ctypes.byref(actual_fmt),
        ctypes.byref(nitems), ctypes.byref(bytes_after), ctypes.byref(data),
    )
    if rc != 0 or not data.value:
        return []
    try:
        if actual_fmt.value == 32 and nitems.value > 0:
            arr = ctypes.cast(data.value, ctypes.POINTER(ctypes.c_ulong))
            return [int(arr[i]) for i in range(nitems.value)]
        return []
    finally:
        lib.XFree(data)


def _x11_get_bytes(lib, dpy, wid: int, atom: int, req_type: int) -> bytes:
    actual_type = ctypes.c_ulong()
    actual_fmt = ctypes.c_int()
    nitems = ctypes.c_ulong()
    bytes_after = ctypes.c_ulong()
    data = ctypes.c_void_p()
    rc = lib.XGetWindowProperty(
        dpy, wid, atom, 0, 1024, 0, req_type,
        ctypes.byref(actual_type), ctypes.byref(actual_fmt),
        ctypes.byref(nitems), ctypes.byref(bytes_after), ctypes.byref(data),
    )
    if rc != 0 or not data.value:
        return b""
    try:
        if actual_fmt.value == 8 and nitems.value > 0:
            return ctypes.string_at(data.value, nitems.value)
        return b""
    finally:
        lib.XFree(data)


def _x11_sync_handoff_sync(head_eid: str | None, profiles_meta: list[dict], focus_head: bool) -> bool:
    lib = _get_x11_lib()
    dpy = lib.XOpenDisplay(os.environ.get("DISPLAY", ":99").encode("ascii"))
    if not dpy:
        return False
    try:
        root = lib.XDefaultRootWindow(dpy)
        atom_client_list = lib.XInternAtom(dpy, b"_NET_CLIENT_LIST", 0)
        atom_active_win = lib.XInternAtom(dpy, b"_NET_ACTIVE_WINDOW", 0)
        atom_wm_pid = lib.XInternAtom(dpy, b"_NET_WM_PID", 0)
        atom_wm_state = lib.XInternAtom(dpy, b"_NET_WM_STATE", 0)
        atom_above = lib.XInternAtom(dpy, b"_NET_WM_STATE_ABOVE", 0)
        atom_fp_head = lib.XInternAtom(dpy, b"_FP_HANDOFF_HEAD", 0)

        XA_ATOM = 4
        XA_CARDINAL = 6
        XA_STRING = 31
        XA_WINDOW = 33
        XA_WM_CLASS = 67
        EWMH_MASK = (1 << 20) | (1 << 19)

        head_marker = (head_eid or "-").encode("utf-8")
        lib.XChangeProperty(dpy, root, atom_fp_head, XA_STRING, 8, 0, head_marker, len(head_marker))

        clients = _x11_get_ulongs(lib, dpy, root, atom_client_list, XA_WINDOW)
        head_wids: list[int] = []
        expected_above: list[tuple[int, bool]] = []

        def _send_above(wid: int, add: bool) -> None:
            ev = _X11Event()
            ev.xclient.type = 33
            ev.xclient.serial = 0
            ev.xclient.send_event = 1
            ev.xclient.display = dpy
            ev.xclient.window = wid
            ev.xclient.message_type = atom_wm_state
            ev.xclient.format = 32
            ev.xclient.data.l[0] = 1 if add else 0
            ev.xclient.data.l[1] = atom_above
            ev.xclient.data.l[2] = 0
            ev.xclient.data.l[3] = 2
            ev.xclient.data.l[4] = 0
            lib.XSendEvent(dpy, root, 0, EWMH_MASK, ctypes.byref(ev))

        def _send_activate(wid: int) -> None:
            ev = _X11Event()
            ev.xclient.type = 33
            ev.xclient.serial = 0
            ev.xclient.send_event = 1
            ev.xclient.display = dpy
            ev.xclient.window = wid
            ev.xclient.message_type = atom_active_win
            ev.xclient.format = 32
            ev.xclient.data.l[0] = 2
            ev.xclient.data.l[1] = 0
            ev.xclient.data.l[2] = 0
            ev.xclient.data.l[3] = 0
            ev.xclient.data.l[4] = 0
            lib.XSendEvent(dpy, root, 0, EWMH_MASK, ctypes.byref(ev))
            lib.XRaiseWindow(dpy, wid)
            lib.XSetInputFocus(dpy, wid, 2, 0)

        for wid in clients:
            wm_class = _x11_get_bytes(lib, dpy, wid, XA_WM_CLASS, 0)
            wm_low = wm_class.lower()
            if b"fp-manager-ui" in wm_class:
                states = _x11_get_ulongs(lib, dpy, wid, atom_wm_state, XA_ATOM)
                if atom_above not in states:
                    _send_above(wid, True)
                continue

            matched_id = None
            for pm in profiles_meta:
                udir = pm.get("user_data_dir") or ""
                if udir and f"({udir})".encode("utf-8") in wm_class:
                    matched_id = pm["id"]
                    break
            if matched_id is None:
                pids = _x11_get_ulongs(lib, dpy, wid, atom_wm_pid, XA_CARDINAL)
                if pids:
                    wpid = pids[0]
                    for pm in profiles_meta:
                        if pm.get("pid") and pm["pid"] == wpid:
                            matched_id = pm["id"]
                            break

            is_browser = (matched_id is not None) or (b"chromium-browser" in wm_low or b"chrome" in wm_low)
            if not is_browser:
                continue

            want_above = bool(head_eid and matched_id == head_eid)
            states = _x11_get_ulongs(lib, dpy, wid, atom_wm_state, XA_ATOM)
            has_above = atom_above in states
            if want_above != has_above:
                _send_above(wid, want_above)
            expected_above.append((wid, want_above))
            if want_above:
                head_wids.append(wid)

        if focus_head and head_wids:
            _send_activate(head_wids[-1])

        lib.XSync(dpy, 0)

        for _ in range(16):
            all_ok = True
            for wid, want in expected_above:
                states = _x11_get_ulongs(lib, dpy, wid, atom_wm_state, XA_ATOM)
                if (atom_above in states) != want:
                    all_ok = False
                    break
            if all_ok and focus_head and head_wids:
                act = _x11_get_ulongs(lib, dpy, root, atom_active_win, XA_WINDOW)
                if not act or act[0] not in head_wids:
                    all_ok = False
            if all_ok:
                break
            time.sleep(0.01)

        return bool(head_wids) if head_eid else True
    finally:
        lib.XCloseDisplay(dpy)


class ProfileRuntime:
    def __init__(
        self,
        env_id: str,
        proc: asyncio.subprocess.Process,
        relay: LocalProxyRelay | None,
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
    ):
        self.env_id = env_id
        self.proc = proc
        self.relay = relay
        self.launched_proxy = launched_proxy
        self.launched_color = launched_color
        self.launched_seed = launched_seed
        self.launched_platform = launched_platform
        self.launched_lang = launched_lang
        self.launched_timezone = launched_timezone
        self.launched_dpr = launched_dpr
        self.launched_window_size = launched_window_size
        self.launched_media_device_mode = launched_media_device_mode
        self.started_at = utc_now_iso()


class FingerprintManager:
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
    ) -> None:
        self.state_lock = asyncio.Lock()
        self.profile_locks: dict[str, asyncio.Lock] = {}
        self.config_locks: dict[str, asyncio.Lock] = {}
        self.runtimes: dict[str, ProfileRuntime] = {}
        self.state: dict = {}
        self.shutting_down = False
        self.decor_proc: asyncio.subprocess.Process | None = None

        # Dual-track credentials (strictly separated from CDP_TOKEN)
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
        self.internal_token = load_or_init_internal_token(internal_token)
        self._vnc_secret = load_and_unlink_vnc_secret(vnc_secret)

        # In-memory Web admin sessions, login rate limiting & one-time desktop bootstrap tickets
        self.admin_sessions: dict[str, dict] = {}
        self.desktop_tickets: dict[str, dict] = {}
        self.cookie_refresh_interval_sec: float = float(ADMIN_COOKIE_REFRESH_INTERVAL_SEC)
        self.login_rl_window_sec: float = float(LOGIN_RL_WINDOW_SEC)
        self.login_rl_max_fails: int = int(LOGIN_RL_MAX_FAILS)
        self.login_rl_global_max_fails: int = int(LOGIN_RL_GLOBAL_MAX_FAILS)
        self._login_failures_by_key: dict[str, list[float]] = {}
        self._login_failures_global: list[float] = []

        # In-memory Swarm lease, atomic implicit WS slots, idempotency & Handoff state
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
        self.handoffs: dict[str, dict] = {}
        self.handoff_events: dict[str, asyncio.Event] = {}
        self.handoff_queue: list[str] = []

    # ------------------------- Auth & Session Helpers -------------------------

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
            "expires_mono": now_mono + ADMIN_SESSION_TTL_SEC,
            "cookie_refreshed_mono": now_mono,
            "created_at": utc_now_iso(),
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
        if key not in self._login_failures_by_key and len(self._login_failures_by_key) >= LOGIN_RL_MAX_KEYS:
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
            log(f"退出登录已主动断开 {terminated} 个活跃 VNC/WebSocket 会话进程")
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
            sess["expires_mono"] = now_mono + ADMIN_SESSION_TTL_SEC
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
            "expires_mono": now_mono + DESKTOP_TICKET_TTL_SEC,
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

    # ------------------------- Epoch, Lease & State Helpers -------------------------

    def _bump_epoch_locked(self, env_id: str) -> int:
        nxt = self.state_epochs.get(env_id, 0) + 1
        self.state_epochs[env_id] = nxt
        return nxt

    def _get_handoff_event(self, env_id: str) -> asyncio.Event:
        ev = self.handoff_events.get(env_id)
        if ev is None:
            ev = asyncio.Event()
            ev.set()
            self.handoff_events[env_id] = ev
        return ev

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
                and (now_mono - slot["missing_since_mono"]) >= IMPLICIT_WS_MISSING_GRACE_SEC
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
        if len(ro_map) >= MAX_READONLY_LEASES_PER_ENV:
            return (
                False,
                "conflict",
                "TOO_MANY_READONLY_LEASES",
                {
                    "message": f"该工作区并发只读巡检连接已达上限 ({MAX_READONLY_LEASES_PER_ENV})",
                    "extra": {"env_id": env_id, "max_readonly": MAX_READONLY_LEASES_PER_ENV},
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
            "expires_at": utc_offset_iso(rem),
            "expires_in_sec": rem,
            "paused_by_handoff": bool(ls.get("paused_by_handoff", False)),
        }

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
        out["queue_position"] = (self.handoff_queue.index(env_id) + 1) if (is_pending and env_id in self.handoff_queue) else None
        return out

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
                h["last_resolved_at"] = utc_now_iso()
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
        if cur_prof and cur_prof.get("agent_enabled", False):
            return False
        authorized = [p["id"] for p in self.state.get("profiles", []) if p.get("agent_enabled", False)]
        new_active = authorized[0] if authorized else ""
        if new_active != cur:
            self.state["agent_active_id"] = new_active
            return True
        return False

    def load_or_init_state(self) -> None:
        MANAGER_DIR.mkdir(parents=True, exist_ok=True)
        ENVS_DIR.mkdir(parents=True, exist_ok=True)
        for stale_sb in SINGBOX_TMP_DIR.glob("fp-sb-*"):
            try:
                stale_sb.unlink(missing_ok=True)
            except Exception:
                pass
        if PROFILES_FILE.is_file():
            data = json.loads(PROFILES_FILE.read_text(encoding="utf-8"))
            if not data.get("profiles"):
                raise RuntimeError("profiles.json 为空，拒绝覆写")
            self.state = data
        else:
            now = utc_now_iso()
            self.state = {
                "version": 2,
                "agent_active_id": "env-01",
                "profiles": [
                    {
                        "id": "env-01",
                        "name": "默认工作区",
                        "color": "blue",
                        "agent_enabled": True,
                        "seed": DEFAULT_SEED,
                        "platform": DEFAULT_PLATFORM,
                        "lang": DEFAULT_LANG,
                        "timezone": DEFAULT_TIMEZONE,
                        "proxy": "",
                        "tags": [],
                        "user_data_dir": str(PROFILE_ROOT),
                        "cdp_port": 19201,
                        "auto_start": True,
                        "created_at": now,
                    },
                    {
                        "id": "env-02",
                        "name": "工作区 02",
                        "color": "emerald",
                        "agent_enabled": False,
                        "seed": 618392047,
                        "platform": DEFAULT_PLATFORM,
                        "lang": DEFAULT_LANG,
                        "timezone": DEFAULT_TIMEZONE,
                        "proxy": "",
                        "tags": [],
                        "user_data_dir": str(ENVS_DIR / "env-02"),
                        "cdp_port": 19202,
                        "auto_start": False,
                        "created_at": now,
                    },
                    {
                        "id": "env-03",
                        "name": "工作区 03",
                        "color": "amber",
                        "agent_enabled": False,
                        "seed": 482910375,
                        "platform": DEFAULT_PLATFORM,
                        "lang": DEFAULT_LANG,
                        "timezone": DEFAULT_TIMEZONE,
                        "proxy": "",
                        "tags": [],
                        "user_data_dir": str(ENVS_DIR / "env-03"),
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
                prof["color"] = PALETTE_LIST[idx % len(PALETTE_LIST)][0]
                changed = True
            if "agent_enabled" not in prof:
                prof["agent_enabled"] = bool(prof["id"] == "env-01" or prof["id"] == legacy_active)
                changed = True
            norm_tags = normalize_tags(prof.get("tags"))
            if prof.get("tags") != norm_tags:
                prof["tags"] = norm_tags
                changed = True
            norm_dpr = normalize_dpr(prof.get("dpr"))
            if prof.get("dpr") != norm_dpr:
                prof["dpr"] = norm_dpr
                changed = True
            norm_ws = normalize_window_size(prof.get("window_size"))
            if prof.get("window_size") != norm_ws:
                prof["window_size"] = norm_ws
                changed = True
            norm_media = normalize_media_device_mode(prof.get("media_device_mode"))
            if prof.get("media_device_mode") != norm_media:
                prof["media_device_mode"] = norm_media
                changed = True

        if self._reconcile_agent_active():
            changed = True
        if changed:
            self.save_state_sync()

    def save_state_sync(self) -> None:
        MANAGER_DIR.mkdir(parents=True, exist_ok=True)
        tmp = Path(f"{PROFILES_FILE}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        content = json.dumps(self.state, ensure_ascii=False, indent=2) + "\n"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(content)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, PROFILES_FILE)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def _allocate_cdp_port(self) -> int:
        used = {int(p["cdp_port"]) for p in self.state.get("profiles", [])}
        for port in range(CDP_PORT_MIN, CDP_PORT_MAX + 1):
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
        def _probe():
            ver = _http_json_sync(f"http://127.0.0.1:{cdp_port}/json/version", timeout=0.8)
            tabs = _http_json_sync(f"http://127.0.0.1:{cdp_port}/json/list", timeout=0.8)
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

        try:
            return await asyncio.to_thread(_probe)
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

        def _focus():
            deadline = time.monotonic() + max(0.0, eff_retry)
            wids: list[str] = []
            x11_env = _scrubbed_child_env({"DISPLAY": ":99"})
            while True:
                res = subprocess.run(
                    ["xdotool", "search", "--onlyvisible", "--pid", str(pid)],
                    capture_output=True,
                    text=True,
                    env=x11_env,
                    timeout=3,
                )
                wids = [w.strip() for w in res.stdout.splitlines() if w.strip()]
                if wids or time.monotonic() >= deadline:
                    break
                time.sleep(0.15)
            if not wids:
                return False
            target_wid = wids[-1]
            subprocess.run(
                ["xdotool", "windowraise", target_wid],
                capture_output=True,
                env=x11_env,
                timeout=3,
            )
            subprocess.run(
                ["xdotool", "windowactivate", "--sync", target_wid],
                capture_output=True,
                env=x11_env,
                timeout=3,
            )
            return True

        try:
            return await asyncio.to_thread(_focus)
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
            return await asyncio.to_thread(_x11_sync_handoff_sync, head_eid, meta, focus_head)
        except Exception:
            return False

    async def _guard_handoff_focus_after_bg_launch(self, launched_env_id: str) -> None:
        for delay in (0.05, 0.45):
            await asyncio.sleep(delay)
            async with self.state_lock:
                head_eid = self.handoff_queue[0] if self.handoff_queue else None
            if not head_eid or head_eid == launched_env_id:
                return

            def _is_panel_active() -> bool:
                try:
                    x11_env = _scrubbed_child_env({"DISPLAY": ":99"})
                    aw = subprocess.run(
                        ["xdotool", "getactivewindow"],
                        capture_output=True,
                        text=True,
                        env=x11_env,
                        timeout=2,
                    ).stdout.strip()
                    if not aw:
                        return False
                    xp = subprocess.run(
                        ["xprop", "-id", aw, "WM_CLASS"],
                        capture_output=True,
                        text=True,
                        env=x11_env,
                        timeout=2,
                    ).stdout
                    return "fp-manager-ui" in xp
                except Exception:
                    return False

            if not await asyncio.to_thread(_is_panel_active):
                await self.focus_profile_window(head_eid, retry_sec=0.5)
                await self._sync_handoff_x11(focus_head=True)

    async def _watch_process(self, env_id: str, rt: ProfileRuntime) -> None:
        code = await rt.proc.wait()
        log(f"工作区 {env_id} 浏览器进程已退出 (pid={rt.proc.pid}, code={code})，容器保持运行")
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
                    if focus_window:
                        await self.focus_profile_window(env_id)
                    async with self.state_lock:
                        latest_prof = self.find_profile(env_id)
                        if not latest_prof:
                            raise KeyError(f"工作区 '{env_id}' 不存在")
                        return latest_prof
                log(f"工作区 {env_id} 进程存活但 CDP 探活超时，正在清理旧实例后重启")
            await self._stop_profile_locked(env_id, preserve_lease=True, bump_epoch=False)

        user_data_dir = Path(prof_snap["user_data_dir"])
        _sanitize_profile_before_launch(user_data_dir, prof_snap)

        proxy_url = (prof_snap.get("proxy") or "").strip()
        relay: LocalProxyRelay | None = None
        relay_port = int(prof_snap["cdp_port"]) + RELAY_PORT_OFFSET
        proc: asyncio.subprocess.Process | None = None
        new_rt: ProfileRuntime | None = None
        try:
            if self.shutting_down:
                raise RuntimeError(f"服务正在关闭，中止启动工作区 {env_id}")
            if proxy_url:
                relay = LocalProxyRelay(
                    relay_port,
                    proxy_url,
                    config_path=SINGBOX_TMP_DIR / f"fp-sb-{env_id}-{secrets.token_hex(4)}.json",
                )
                await relay.start()

            primary_lang = extract_primary_lang(prof_snap.get("lang"))
            accept_langs = build_accept_languages(prof_snap.get("lang"))
            locale_env_updates, remove_lc_all = build_child_locale_env(primary_lang)
            fontconfig_path = ensure_platform_fontconfig(prof_snap.get("platform") or DEFAULT_PLATFORM)
            eff_dpr = normalize_dpr(prof_snap.get("dpr"))
            eff_win_size = normalize_window_size(prof_snap.get("window_size"))
            eff_media_mode = normalize_media_device_mode(prof_snap.get("media_device_mode"))
            disp_geom = compute_effective_display(eff_dpr, eff_win_size)
            eff_mem_gb = compute_host_device_memory_gb()
            eff_hc = derive_hardware_concurrency(prof_snap["seed"])

            cmd = [
                CHROME_BIN,
                "--hide-crash-restore-bubble",
                "--no-sandbox",
                f"--fingerprint={prof_snap['seed']}",
                f"--fingerprint-platform={prof_snap['platform']}",
                "--fingerprint-brand=Chrome",
                f"--disable-spoofing={FP_DISABLE_SPOOFING}",
                f"--fingerprint-memory={eff_mem_gb}",
                f"--fingerprint-hardware-concurrency={eff_hc}",
                f"--lang={primary_lang}",
                f"--accept-lang={accept_langs}",
                f"--timezone={prof_snap['timezone']}",
                "--webrtc-ip-handling-policy=disable_non_proxied_udp",
                "--enable-unsafe-swiftshader",
                "--use-gl=angle",
                f"--use-angle={GL_BACKEND}",
                "--ignore-gpu-blocklist",
                "--disable-backgrounding-occluded-windows",
                "--disable-renderer-backgrounding",
                "--disable-background-timer-throttling",
                "--remote-debugging-address=127.0.0.1",
                f"--remote-debugging-port={prof_snap['cdp_port']}",
                f"--user-data-dir={prof_snap['user_data_dir']}",
                "--no-first-run",
                "--no-default-browser-check",
            ]
            if eff_media_mode == "fake":
                cmd.append("--use-fake-device-for-media-stream")
            if abs(eff_dpr - 1.0) > 1e-6:
                cmd.append(f"--force-device-scale-factor={eff_dpr:g}")
            if disp_geom["win_rect"] is not None:
                ww, wh, wx, wy = disp_geom["win_rect"]
                cmd.append(f"--window-size={ww},{wh}")
                cmd.append(f"--window-position={wx},{wy}")
            else:
                cmd.append("--start-maximized")
            if relay is not None:
                cmd.append(f"--proxy-server=http://127.0.0.1:{relay_port}")
                cmd.append("--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1 , EXCLUDE localhost , EXCLUDE ::1")
            cmd.append("about:blank")

            log_path = SINGBOX_TMP_DIR / f"chrome-{env_id}.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_fh = open(log_path, "w", encoding="utf-8", errors="replace")
            child_env = _scrubbed_child_env({
                "DISPLAY": ":99",
                "TZ": prof_snap["timezone"],
            })
            if remove_lc_all:
                child_env.pop("LC_ALL", None)
            child_env.update(locale_env_updates)
            if fontconfig_path is not None:
                child_env["FONTCONFIG_FILE"] = str(fontconfig_path)
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=log_fh,
                    stderr=asyncio.subprocess.STDOUT,
                    env=child_env,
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
                launched_dpr=eff_dpr,
                launched_window_size=eff_win_size,
                launched_media_device_mode=eff_media_mode,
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
        except Exception:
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

        log(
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
            log(f"工作区 {env_id} 已停止")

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
            env=_scrubbed_child_env(),
        )

        async def _reap() -> None:
            try:
                await proc.wait()
            except Exception:
                pass

        asyncio.create_task(_reap())
        return True

    @staticmethod
    def _compute_proxy_runtime_status(prof: dict, rt: ProfileRuntime | None, running: bool) -> tuple[str, bool, str, str]:
        """Returns (proxy_apply_status, needs_restart, applied_proxy_masked, proxy_error)."""
        desired_proxy = (prof.get("proxy") or "").strip()
        if not running or rt is None:
            status = "configured" if desired_proxy else "direct"
            return status, False, "", ""

        launched_proxy = (rt.launched_proxy or "").strip()
        applied_masked = mask_proxy_url(launched_proxy) if launched_proxy else ""
        fp_changed = bool(
            (rt.launched_seed is not None and int(prof.get("seed", 0)) != rt.launched_seed)
            or (rt.launched_platform and str(prof.get("platform", "")) != rt.launched_platform)
            or (rt.launched_lang and str(prof.get("lang", "")) != rt.launched_lang)
            or (rt.launched_timezone and str(prof.get("timezone", "")) != rt.launched_timezone)
            or (rt.launched_dpr is not None and abs(normalize_dpr(prof.get("dpr")) - rt.launched_dpr) > 1e-6)
            or (rt.launched_window_size and normalize_window_size(prof.get("window_size")) != rt.launched_window_size)
            or (
                rt.launched_media_device_mode
                and normalize_media_device_mode(prof.get("media_device_mode")) != rt.launched_media_device_mode
            )
        )
        proxy_mismatch = (desired_proxy != launched_proxy)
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
            prof, rt, running
        )
        agent_enabled = bool(prof.get("agent_enabled", False))

        async with self.state_lock:
            now_mono = time.monotonic()
            self._sweep_expired_locked(now_mono)
            availability = self._compute_availability_locked(eid, now_mono)
            lease_pub = self._public_lease_locked(eid, now_mono)
            handoff_pub = self._public_handoff_locked(eid)
            conn_pub = dict(self.ws_stats.get(eid) or {"active_ws": 0, "readonly_ws": 0, "last_activity_at": None})

        eff_dpr = normalize_dpr(prof.get("dpr"))
        eff_win_size = normalize_window_size(prof.get("window_size"))
        eff_media_mode = normalize_media_device_mode(prof.get("media_device_mode"))
        disp_geom = compute_effective_display(eff_dpr, eff_win_size)

        out = {
            "id": eid,
            "name": prof["name"],
            "color": prof.get("color", "blue"),
            "color_hex": resolve_color_hex(prof.get("color")),
            "agent_enabled": agent_enabled,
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
            "proxy_masked": mask_proxy_url(saved_proxy),
            "applied_proxy_masked": applied_proxy_masked,
            "proxy_configured": bool(saved_proxy),
            "has_proxy": bool(saved_proxy),
            "proxy_apply_status": proxy_apply_status,
            "proxy_error": proxy_error,
            "protected": (eid == "env-01"),
            "tags": normalize_tags(prof.get("tags")),
            "notes": prof.get("notes", ""),
            "user_data_dir": prof["user_data_dir"],
            "cdp_port": prof["cdp_port"],
            "auto_start": bool(prof.get("auto_start", False)),
            "created_at": prof.get("created_at", ""),
            "running": running,
            "pid": rt.proc.pid if running and rt else None,
            "cdp_ready": cdp_ready,
            "tabs_count": tabs_count,
            "active_tab": _build_active_tab(tabs_list),
            "is_agent_active": bool(agent_enabled and active_id and eid == active_id),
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
                    "color_hex": resolve_color_hex(prof.get("color")),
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
        palette_out = [{"key": k, "label": lbl, "hex": hx} for k, lbl, hx in PALETTE_LIST]
        scr_w, scr_h = get_desktop_screen_size()
        return {
            "agent_active_id": active_id or None,
            "handoff_head_id": head_id,
            "handoff_queue": h_queue,
            "public_gateway_url": PUBLIC_GATEWAY_URL,
            "desktop_screen": {"width": scr_w, "height": scr_h, "taskbar_height": TASKBAR_HEIGHT_PX},
            "palette": palette_out,
            "profiles": out,
        }

    async def agent_list_profiles(self, tag_filter: str | None = None) -> dict:
        req_tags = normalize_tags(tag_filter) if tag_filter else []
        req_tags_low = {t.lower() for t in req_tags}
        async with self.state_lock:
            active_id = self.state.get("agent_active_id") or ""
            auth_profs = []
            for p in self.state.get("profiles", []):
                if not p.get("agent_enabled", False):
                    continue
                if req_tags_low:
                    p_tags_low = {t.lower() for t in normalize_tags(p.get("tags"))}
                    if not req_tags_low.issubset(p_tags_low):
                        continue
                auth_profs.append(dict(p))
        out = []
        for prof in auth_profs:
            out.append(await self.serialize_profile(prof, active_id))
        summary = {
            "authorized": len(out),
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
        target_url = f"http://127.0.0.1:{MANAGER_PORT}/fp-check?env={urllib.parse.quote(env_id)}"

        def _open():
            try:
                return _http_json_sync(f"http://127.0.0.1:{port}/json/new?{urllib.parse.quote(target_url, safe='')}", method="PUT", timeout=3.0)
            except urllib.error.HTTPError:
                return _http_json_sync(f"http://127.0.0.1:{port}/json/new?{urllib.parse.quote(target_url, safe='')}", method="GET", timeout=3.0)

        tab = await asyncio.to_thread(_open)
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
        if raw_id and not ENV_ID_RE.fullmatch(raw_id):
            raise ValueError("工作区 ID 仅允许小写字母、数字、连字符和下划线（1-32 位）")

        seed_raw = payload.get("seed")
        if isinstance(seed_raw, bool):
            raise ValueError("Seed 必须为正整数")
        if seed_raw in (None, "", 0, "0"):
            seed = secrets.randbelow(899_999_999) + 100_000_000
        else:
            try:
                seed = int(seed_raw)
            except (TypeError, ValueError) as exc:
                raise ValueError("Seed 必须为正整数") from exc
            if seed <= 0 or seed > 2_147_483_647:
                raise ValueError("Seed 必须为 1 ~ 2147483647 之间的正整数")

        platform = str(payload.get("platform") if payload.get("platform") is not None else DEFAULT_PLATFORM).strip().lower()
        if platform not in ALLOWED_PLATFORMS:
            raise ValueError("platform 仅支持 windows / macos / linux")

        lang_in = str(payload.get("lang") if payload.get("lang") is not None else DEFAULT_LANG) or DEFAULT_LANG
        tz_in = str(payload.get("timezone") if payload.get("timezone") is not None else DEFAULT_TIMEZONE) or DEFAULT_TIMEZONE
        lang, tz = self._validate_lang_and_tz(lang_in, tz_in)
        dpr = normalize_dpr(payload.get("dpr"), strict=True) if "dpr" in payload else DEFAULT_DPR
        window_size = normalize_window_size(payload.get("window_size"), strict=True) if "window_size" in payload else DEFAULT_WINDOW_SIZE
        media_device_mode = (
            normalize_media_device_mode(payload.get("media_device_mode"), strict=True)
            if "media_device_mode" in payload
            else DEFAULT_MEDIA_DEVICE_MODE
        )

        proxy_raw = payload.get("proxy")
        if proxy_raw is not None and not isinstance(proxy_raw, str):
            raise ValueError("proxy 必须为字符串")
        proxy = (proxy_raw or "").strip()
        if proxy:
            await SingBoxRelay.probe_ephemeral_startup(proxy)

        tags = normalize_tags(payload.get("tags"), strict=True) if "tags" in payload else []
        notes = str(payload.get("notes") or "").strip()
        auto_start = bool(payload.get("auto_start", False))
        agent_enabled = bool(payload.get("agent_enabled", False))

        async with self.state_lock:
            env_id = raw_id or self._next_env_id()
            if not ENV_ID_RE.fullmatch(env_id):
                raise ValueError("工作区 ID 仅允许小写字母、数字、连字符和下划线（1-32 位）")
            if self.find_profile(env_id):
                raise ValueError(f"工作区 ID '{env_id}' 已存在")

            short_num = env_id[4:] if env_id.startswith("env-") else env_id
            name = str(payload.get("name") or "").strip() or f"工作区 {short_num}"
            cdp_port = self._allocate_cdp_port()
            user_data_dir = str(ENVS_DIR / env_id)
            Path(user_data_dir).mkdir(parents=True, exist_ok=True)
            color = normalize_color(payload.get("color"), len(self.state["profiles"]))

            prof = {
                "id": env_id,
                "name": name,
                "color": color,
                "agent_enabled": agent_enabled,
                "seed": seed,
                "platform": platform,
                "lang": lang,
                "timezone": tz,
                "dpr": dpr,
                "window_size": window_size,
                "media_device_mode": media_device_mode,
                "proxy": proxy,
                "tags": tags,
                "notes": notes,
                "user_data_dir": user_data_dir,
                "cdp_port": cdp_port,
                "auto_start": auto_start,
                "created_at": utc_now_iso(),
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
                staged["color"] = normalize_color(str(payload["color"]), 0)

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
                if plat not in ALLOWED_PLATFORMS:
                    raise ValueError("platform 仅支持 windows / macos / linux")
                staged["platform"] = plat

            if "lang" in payload:
                if not isinstance(payload["lang"], str):
                    raise ValueError("语言参数必须为字符串")
                lang_val, _ = self._validate_lang_and_tz(payload["lang"], old_prof.get("timezone") or DEFAULT_TIMEZONE)
                staged["lang"] = lang_val

            if "timezone" in payload:
                if not isinstance(payload["timezone"], str):
                    raise ValueError("时区参数必须为字符串")
                _, tz_val = self._validate_lang_and_tz(old_prof.get("lang") or DEFAULT_LANG, payload["timezone"])
                staged["timezone"] = tz_val

            if "dpr" in payload:
                staged["dpr"] = normalize_dpr(payload["dpr"], strict=True)

            if "window_size" in payload:
                staged["window_size"] = normalize_window_size(payload["window_size"], strict=True)

            if "media_device_mode" in payload:
                staged["media_device_mode"] = normalize_media_device_mode(payload["media_device_mode"], strict=True)

            if "tags" in payload:
                staged["tags"] = normalize_tags(payload["tags"], strict=True)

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

                if old_proxy and new_proxy == mask_proxy_url(old_proxy):
                    new_proxy = old_proxy

                if new_proxy:
                    parse_proxy_url(new_proxy)
                if new_proxy and (new_proxy != old_proxy or relay_unhealthy):
                    await SingBoxRelay.probe_ephemeral_startup(new_proxy)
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
                                    raise ConflictError(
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
                                    log(f"工作区 {env_id} 代理节点已平滑热切换 ({mask_proxy_url(staged['proxy'])})")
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
                # Note: Direct -> Proxy A or Proxy A -> Direct while running NEVER stops rt.relay here!
                # Proxy A -> Direct keeps rt.relay alive so Chrome with --proxy-server never loses network,
                # marking needs_restart=True & proxy_apply_status="pending_restart" until browser restart.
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
        envs_root = ENVS_DIR.resolve()
        if envs_root in udir.parents and udir.exists():
            shutil.rmtree(udir, ignore_errors=True)
        if next_focus:
            await self.focus_profile_window(next_focus)
        await self._sync_handoff_x11(focus_head=bool(next_focus))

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
            if not allow_auto_grant:
                if self.handoffs.get(env_id, {}).get("state") == "pending":
                    raise LockedError(
                        f"工作区 '{env_id}' 正等待人工处理，无法切换为默认路由",
                        "ENV_HANDOFF_PENDING",
                        {"env_id": env_id},
                    )
                ex = self.exclusive_leases.get(env_id)
                ro_map = self.readonly_leases.get(env_id) or {}
                if req_lid:
                    if not (ex and secrets.compare_digest(req_lid, ex["lease_id"])):
                        if req_lid in ro_map:
                            raise LockedError(
                                f"工作区 '{env_id}' 只读巡检租约无权切换默认路由",
                                "READONLY_LEASE",
                                {"env_id": env_id},
                            )
                        raise LockedError("提供的租约已过期或无效，请重新申领", "LEASE_EXPIRED", {"env_id": env_id})
                else:
                    if ex is not None:
                        raise LockedError(
                            f"工作区 '{env_id}' 已被 '{ex['owner']}' 独占锁定",
                            "ENV_LEASED",
                            {"env_id": env_id, "owner": ex["owner"]},
                        )
                    if ro_map:
                        raise LockedError(f"工作区 '{env_id}' 正在执行只读巡检", "ENV_VERIFYING", {"env_id": env_id})
                    if (
                        env_id in self.implicit_ws_slots
                        or self._compute_availability_locked(env_id, now_mono) == "busy_implicit"
                    ):
                        raise LockedError(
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
            else:
                self._require_agent_profile_locked(env_id)
                if self.handoffs.get(env_id, {}).get("state") == "pending":
                    raise LockedError(f"工作区 '{env_id}' 正等待人工处理", "ENV_HANDOFF_PENDING", {"env_id": env_id})
                ex_after = self.exclusive_leases.get(env_id)
                ro_after = self.readonly_leases.get(env_id) or {}
                if req_lid:
                    if not (ex_after and secrets.compare_digest(req_lid, ex_after["lease_id"])):
                        raise LockedError("提供的租约在切换期间已失效，请重新申领", "LEASE_EXPIRED", {"env_id": env_id})
                else:
                    if ex_after is not None:
                        raise LockedError(
                            f"工作区 '{env_id}' 已被 '{ex_after['owner']}' 独占锁定",
                            "ENV_LEASED",
                            {"env_id": env_id, "owner": ex_after["owner"]},
                        )
                    if ro_after:
                        raise LockedError(f"工作区 '{env_id}' 正在执行只读巡检", "ENV_VERIFYING", {"env_id": env_id})
                    if (
                        env_id in self.implicit_ws_slots
                        or self._compute_availability_locked(env_id, now_after) == "busy_implicit"
                    ):
                        raise LockedError(
                            f"工作区 '{env_id}' 存在活跃直连连接",
                            "ENV_BUSY_IMPLICIT",
                            {"env_id": env_id},
                        )
                    if self.state_epochs.get(env_id, 0) != snap_epoch:
                        raise LockedError(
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
                if not prof or not prof.get("agent_enabled", False):
                    raise PermissionError("当前没有已授予 Agent 权限的浏览器工作区，请先在工作台开启权限")
                target_id = active_id

            if self.handoffs.get(target_id, {}).get("state") == "pending":
                raise LockedError(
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
                    raise LockedError(
                        "提供的租约已过期或无效，请重新申领",
                        "LEASE_EXPIRED",
                        {"env_id": target_id},
                    )
            else:
                if ex is not None:
                    raise LockedError(
                        f"工作区 '{target_id}' 已被 '{ex['owner']}' 独占锁定，拒绝无租约访问",
                        "ENV_LEASED",
                        {"env_id": target_id, "owner": ex["owner"]},
                    )
                if ro_map:
                    raise LockedError(
                        f"工作区 '{target_id}' 正在执行只读巡检，拒绝无租约访问",
                        "ENV_VERIFYING",
                        {"env_id": target_id},
                    )
                if write_intent and target_id in self.implicit_ws_slots:
                    raise LockedError(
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
                raise LockedError(
                    f"工作区 '{target_id}' 正等待人工处理，已冻结一切 CDP 访问与截屏",
                    "ENV_HANDOFF_PENDING",
                    {"env_id": target_id, "handoff": self._public_handoff_locked(target_id)},
                )
            rt = self.runtimes.get(target_id)
            if not rt or rt.proc.returncode is not None:
                raise LockedError(f"工作区 '{target_id}' 已停止运行", "ENV_STOPPED", {"env_id": target_id})

            ex_after = self.exclusive_leases.get(target_id)
            ro_after = self.readonly_leases.get(target_id) or {}
            if req_lid:
                if effective_mode == "exclusive":
                    if not ex_after or not secrets.compare_digest(req_lid, ex_after["lease_id"]) or ex_after.get("paused_by_handoff"):
                        raise LockedError("提供的租约已过期或已被释放，请重新申领", "LEASE_EXPIRED", {"env_id": target_id})
                    if touch:
                        ex_after["expires_mono"] = now_after + ex_after["ttl_sec"]
                else:
                    if req_lid not in ro_after:
                        raise LockedError("提供的只读租约已过期或已被释放，请重新申领", "LEASE_EXPIRED", {"env_id": target_id})
                    if write_intent:
                        raise PermissionError("只读巡检租约禁止执行 CDP 写操作")
                    if touch:
                        ro_after[req_lid]["expires_mono"] = now_after + ro_after[req_lid]["ttl_sec"]
            else:
                if ex_after is not None:
                    raise LockedError(
                        f"工作区 '{target_id}' 已被 '{ex_after['owner']}' 独占锁定，拒绝无租约访问",
                        "ENV_LEASED",
                        {"env_id": target_id, "owner": ex_after["owner"]},
                    )
                if ro_after:
                    raise LockedError(
                        f"工作区 '{target_id}' 正在执行只读巡检，拒绝无租约访问",
                        "ENV_VERIFYING",
                        {"env_id": target_id},
                    )
                if write_intent and target_id in self.implicit_ws_slots:
                    raise LockedError(
                        f"工作区 '{target_id}' 已有活跃的无租约直连连接，拒绝并发写入",
                        "ENV_BUSY_IMPLICIT",
                        {"env_id": target_id},
                    )
                if self.state_epochs.get(target_id, 0) != snap_epoch:
                    raise LockedError(f"工作区 '{target_id}' 状态已变更，请重试连接", "ENV_LOCKED", {"env_id": target_id})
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
                if not prof or not prof.get("agent_enabled", False):
                    raise PermissionError("当前没有已授予 Agent 权限的浏览器工作区，请先在工作台开启权限")
                target_id = active_id

            if self.handoffs.get(target_id, {}).get("state") == "pending":
                raise LockedError(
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
                    raise LockedError(
                        "提供的租约已过期或无效，请重新申领",
                        "LEASE_EXPIRED",
                        {"env_id": target_id},
                    )
            else:
                if ex is not None:
                    raise LockedError(
                        f"工作区 '{target_id}' 已被 '{ex['owner']}' 独占锁定，拒绝无租约访问",
                        "ENV_LEASED",
                        {"env_id": target_id, "owner": ex["owner"]},
                    )
                if ro_map:
                    raise LockedError(
                        f"工作区 '{target_id}' 正在执行只读巡检，拒绝无租约访问",
                        "ENV_VERIFYING",
                        {"env_id": target_id},
                    )
                existing_slot = self.implicit_ws_slots.get(target_id)
                if existing_slot is not None and existing_slot.get("conn_id") != cid:
                    raise LockedError(
                        f"工作区 '{target_id}' 已有活跃的无租约直连连接，拒绝并发写入",
                        "ENV_BUSY_IMPLICIT",
                        {"env_id": target_id},
                    )
                effective_mode = "implicit"
                acquire_deadline = now_mono + IMPLICIT_WS_ACQUIRE_TIMEOUT_SEC
                self.implicit_ws_slots[target_id] = {
                    "conn_id": cid,
                    "kind": norm_kind,
                    "phase": "acquiring",
                    "acquired_mono": now_mono,
                    "last_renew_mono": now_mono,
                    "last_seen_mono": None,
                    "missing_since_mono": None,
                    "acquired_at": utc_now_iso(),
                    "deadline_mono": acquire_deadline,
                    "handshake_deadline_mono": acquire_deadline + IMPLICIT_WS_HANDSHAKE_TIMEOUT_SEC,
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
                raise LockedError(
                    f"工作区 '{target_id}' 正等待人工处理，已冻结一切 CDP 访问与截屏",
                    "ENV_HANDOFF_PENDING",
                    {"env_id": target_id, "handoff": self._public_handoff_locked(target_id)},
                )

            rt = self.runtimes.get(target_id)
            if not rt or rt.proc.returncode is not None:
                _rollback_implicit()
                raise LockedError(f"工作区 '{target_id}' 已停止运行", "ENV_STOPPED", {"env_id": target_id})

            ex_after = self.exclusive_leases.get(target_id)
            ro_after = self.readonly_leases.get(target_id) or {}
            if req_lid:
                if effective_mode == "exclusive":
                    if not ex_after or not secrets.compare_digest(req_lid, ex_after["lease_id"]) or ex_after.get("paused_by_handoff"):
                        raise LockedError("提供的租约已过期或已被释放，请重新申领", "LEASE_EXPIRED", {"env_id": target_id})
                    ex_after["expires_mono"] = now_after + ex_after["ttl_sec"]
                else:
                    if req_lid not in ro_after:
                        raise LockedError("提供的只读租约已过期或已被释放，请重新申领", "LEASE_EXPIRED", {"env_id": target_id})
                    ro_after[req_lid]["expires_mono"] = now_after + ro_after[req_lid]["ttl_sec"]
            else:
                cur_slot = self.implicit_ws_slots.get(target_id)
                if ex_after is not None:
                    _rollback_implicit()
                    raise LockedError(
                        f"工作区 '{target_id}' 已被 '{ex_after['owner']}' 独占锁定，拒绝无租约访问",
                        "ENV_LEASED",
                        {"env_id": target_id, "owner": ex_after["owner"]},
                    )
                if ro_after:
                    _rollback_implicit()
                    raise LockedError(
                        f"工作区 '{target_id}' 正在执行只读巡检，拒绝无租约访问",
                        "ENV_VERIFYING",
                        {"env_id": target_id},
                    )
                if not cur_slot or cur_slot.get("conn_id") != cid or self.state_epochs.get(target_id, 0) != snap_epoch:
                    _rollback_implicit()
                    raise LockedError(
                        f"工作区 '{target_id}' 隐式连接预约在冷启动期间已失效",
                        "ENV_LOCKED",
                        {"env_id": target_id},
                    )
                hs_window = (
                    IMPLICIT_WS_HTTP_WRITE_TIMEOUT_SEC
                    if norm_kind == "http_write"
                    else IMPLICIT_WS_HANDSHAKE_TIMEOUT_SEC
                )
                cur_slot["phase"] = "handshaking"
                cur_slot["handshake_deadline_mono"] = now_after + hs_window
                cur_slot["expires_mono"] = now_after + IMPLICIT_WS_TTL_SEC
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
                    prev_rec["record_expires_mono"] = now_mono + CLAIM_IDEMPOTENCY_TTL_SEC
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
                            raise LockedError(err_info["message"], err_code, err_info.get("extra"))
                        raise ConflictError(err_info["message"], err_code, err_info.get("extra"))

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
                            "acquired_at": utc_now_iso(),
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
                    req_tags_low = {t.lower() for t in normalize_tags(raw_req_tags)} if raw_req_tags else set()

                    auth_profs = [
                        p for p in self.state.get("profiles", [])
                        if p.get("agent_enabled", False)
                        and p["id"] not in excl_set
                        and (not req_plat or p.get("platform") == req_plat)
                        and (not req_tags_low or req_tags_low.issubset({t.lower() for t in normalize_tags(p.get("tags"))}))
                    ]
                    if not auth_profs:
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
                            f"所有已授权工作区的并发只读巡检均已达上限 ({MAX_READONLY_LEASES_PER_ENV})"
                            if last_code == "TOO_MANY_READONLY_LEASES"
                            else "当前所有已授权工作区均在忙碌或等待人工处理"
                        )
                        raise ConflictError(msg, last_code, {})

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
                        "acquired_at": utc_now_iso(),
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
                        "record_expires_mono": now_mono + CLAIM_IDEMPOTENCY_TTL_SEC,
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
            except Exception:
                _rollback_claim_locked()
                raise

            if self.handoffs.get(chosen_id, {}).get("state") == "pending":
                _rollback_claim_locked()
                raise LockedError(
                    f"工作区 '{chosen_id}' 正等待人工处理，禁止申领租约或截屏",
                    "ENV_HANDOFF_PENDING",
                    {"env_id": chosen_id, "handoff": self._public_handoff_locked(chosen_id)},
                )

            rt_after = self.runtimes.get(chosen_id)
            if not rt_after or rt_after.proc.returncode is not None:
                _rollback_claim_locked()
                raise LockedError(f"工作区 '{chosen_id}' 已停止运行", "ENV_STOPPED", {"env_id": chosen_id})

            if mode == "exclusive":
                if self.exclusive_leases.get(chosen_id) is not lease_obj or lease_obj.get("paused_by_handoff"):
                    _rollback_claim_locked()
                    raise LockedError("租约在启动期间已被释放或抢占，请重新申领", "LEASE_EXPIRED", {"env_id": chosen_id})
            else:
                ro_after = self.readonly_leases.get(chosen_id) or {}
                if lease_obj["lease_id"] not in ro_after:
                    _rollback_claim_locked()
                    raise LockedError("只读租约在启动期间已被释放，请重新申领", "LEASE_EXPIRED", {"env_id": chosen_id})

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
            "expires_at": utc_offset_iso(rem_sec),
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
                raise LockedError("工作区正等待人工处理", "ENV_HANDOFF_PENDING", {"env_id": env_id})

            target_ls = None
            ex = self.exclusive_leases.get(env_id)
            ro_map = self.readonly_leases.get(env_id) or {}
            if ex and secrets.compare_digest(req_lid, ex["lease_id"]):
                target_ls = ex
            elif req_lid in ro_map:
                target_ls = ro_map[req_lid]
            if target_ls is None:
                raise LockedError("租约不存在或已过期，请重新申领", "LEASE_EXPIRED", {"env_id": env_id})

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
            "expires_at": utc_offset_iso(rem_sec),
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

    async def _trigger_handoff_internal(
        self,
        env_id: str,
        payload: dict,
        req_lease_id: str | None,
        require_agent_perm: bool,
    ) -> dict:
        raw_reason = str(payload.get("reason") or "manual_assist").strip().lower()
        reason = raw_reason if REASON_KEY_RE.fullmatch(raw_reason) else "manual_assist"
        reason_label = HANDOFF_REASON_LABELS.get(reason, "人工协助")
        message = str(payload.get("message") or f"请人工处理：{reason_label}").strip()[:80]
        lease_action = str(payload.get("lease_action") or "pause").strip().lower()
        want_focus = bool(payload.get("focus", True))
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
                    raise LockedError(
                        f"工作区 '{env_id}' 已被 '{ex['owner']}' 独占锁定，无权发起挂起",
                        "ENV_LEASED",
                        {"env_id": env_id, "owner": ex["owner"]},
                    )
                if not secrets.compare_digest(req_lid, ex["lease_id"]):
                    raise LockedError(
                        "提供的租约已过期或无效，无权发起挂起",
                        "LEASE_EXPIRED",
                        {"env_id": env_id, "owner": ex["owner"]},
                    )
            elif require_agent_perm and req_lid:
                ro_map = self.readonly_leases.get(env_id) or {}
                if req_lid not in ro_map:
                    raise LockedError("提供的租约已过期或无效", "LEASE_EXPIRED", {"env_id": env_id})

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
            new_seq = int(cur_h.get("seq", 0)) + 1 if cur_h.get("state") != "pending" else int(cur_h.get("seq", 1))
            h_state = {
                "state": "pending",
                "seq": new_seq,
                "reason": reason,
                "reason_label": reason_label,
                "message": message,
                "requested_by": requested_by,
                "requested_at": utc_now_iso(),
                "last_resolved_at": cur_h.get("last_resolved_at"),
            }
            self.handoffs[env_id] = h_state
            self._get_handoff_event(env_id).clear()
            if env_id not in self.handoff_queue:
                self.handoff_queue.append(env_id)
            is_queue_head = (self.handoff_queue[0] == env_id)
            active_id = self.state.get("agent_active_id") or ""
            rt_cur = self.runtimes.get(env_id)
            already_running = rt_cur is not None and rt_cur.proc.returncode is None

        # Never block on profile_lock if another coroutine is already mid-cold-start!
        prof_lock = self._get_profile_lock(env_id)
        if not already_running and not prof_lock.locked():
            await self.start_profile(env_id, focus_window=False, from_agent=True)

        focused = False
        suppressed_reason = None
        if want_focus:
            if is_queue_head:
                focused = await self.focus_profile_window(env_id)
            else:
                suppressed_reason = "queued_behind_active_handoff"
        x11_ok = await self._sync_handoff_x11(focus_head=bool(want_focus and is_queue_head))
        if want_focus and is_queue_head and x11_ok:
            focused = True

        prof_out = await self.serialize_profile(prof, active_id, include_tabs=False)
        res = {
            "ok": True,
            "env_id": env_id,
            "focused": focused,
            "queue_position": (self.handoff_queue.index(env_id) + 1) if env_id in self.handoff_queue else 1,
            "handoff": h_state,
            "profile": prof_out,
        }
        if suppressed_reason:
            res["suppressed_reason"] = suppressed_reason
        return res

    async def _resume_handoff_internal(self, env_id: str, require_agent_perm: bool) -> dict:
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

            was_head = bool(self.handoff_queue and self.handoff_queue[0] == env_id)
            if env_id in self.handoff_queue:
                self.handoff_queue = [x for x in self.handoff_queue if x != env_id]
            if was_head and self.handoff_queue:
                next_focus_eid = self.handoff_queue[0]

            cur_h = self.handoffs.get(env_id) or {"seq": 0}
            resolved_iso = utc_now_iso()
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

        next_focused = False
        if next_focus_eid:
            next_focused = await self.focus_profile_window(next_focus_eid)
        x11_next_ok = await self._sync_handoff_x11(focus_head=bool(next_focus_eid))
        if next_focus_eid and x11_next_ok:
            next_focused = True

        prof_out = await self.serialize_profile(prof, active_id, include_tabs=True)
        return {
            "ok": True,
            "env_id": env_id,
            "resolved": True,
            "handoff": h_state,
            "next_handoff_env_id": next_focus_eid,
            "next_handoff_focused": next_focused,
            "profile": prof_out,
        }

    async def agent_wait_resume(self, env_id: str, seq: int = 0, timeout_sec: float = 25.0) -> dict:
        wait_s = max(0.1, min(28.0, float(timeout_sec)))
        async with self.state_lock:
            self._require_agent_profile_locked(env_id)
            cur_h = self.handoffs.get(env_id) or {"state": "none", "seq": 0}
            ev = self._get_handoff_event(env_id)
            already_done = (cur_h.get("state") != "pending") or (seq > 0 and int(cur_h.get("seq", 0)) > seq and cur_h.get("state") != "pending")

        if not already_done:
            try:
                await asyncio.wait_for(ev.wait(), timeout=wait_s)
            except asyncio.TimeoutError:
                pass

        async with self.state_lock:
            prof = dict(self._require_agent_profile_locked(env_id))
            h_after = self._public_handoff_locked(env_id)
            resolved = h_after.get("state") != "pending"
            active_id = self.state.get("agent_active_id") or ""

        prof_out = await self.serialize_profile(prof, active_id, include_tabs=resolved)
        return {
            "ok": True,
            "env_id": env_id,
            "resolved": resolved,
            "handoff": h_after,
            "profile": prof_out,
        }

    async def admin_resume_profile(self, env_id: str) -> dict:
        return await self._resume_handoff_internal(env_id, require_agent_perm=False)

    async def admin_handoff_profile(self, env_id: str, payload: dict) -> dict:
        return await self._trigger_handoff_internal(env_id, payload, None, require_agent_perm=False)

    async def admin_force_release(self, env_id: str) -> dict:
        async with self.state_lock:
            prof = self.find_profile(env_id)
            if not prof:
                raise KeyError(f"工作区 '{env_id}' 不存在")
            self._purge_env_agent_state_locked(env_id, clear_handoff=False)
        return {"ok": True, "env_id": env_id, "released": True}

    async def sync_ws_presence(self, payload: dict | list | None = None) -> dict:
        boot_id = str(payload.get("boot_id") or "").strip() if isinstance(payload, dict) else ""
        raw_seq = payload.get("seq") if isinstance(payload, dict) else None
        seq_val = int(raw_seq) if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else None
        conn_in = payload.get("connections") if isinstance(payload, dict) else {}
        if not isinstance(conn_in, dict):
            conn_in = {}
        now_mono = time.monotonic()
        now_iso = utc_now_iso()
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
                        # Never evict cold-start acquiring or handshaking reservations via ws-sync;
                        # phase-specific deadlines are enforced exclusively by _sweep_expired_locked.
                        continue
                    if slot.get("missing_since_mono") is None:
                        slot["missing_since_mono"] = now_mono
                    if (now_mono - slot["missing_since_mono"]) >= IMPLICIT_WS_MISSING_GRACE_SEC:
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
                        cur_slot["expires_mono"] = now_mono + IMPLICIT_WS_TTL_SEC
                    else:
                        phase = cur_slot.get("phase", "active")
                        if phase not in ("acquiring", "handshaking"):
                            if cur_slot.get("missing_since_mono") is None:
                                cur_slot["missing_since_mono"] = now_mono
                            if (now_mono - cur_slot["missing_since_mono"]) >= IMPLICIT_WS_MISSING_GRACE_SEC:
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
            raise LockedError(
                f"工作区 '{env_id}' 正等待人工处理，禁止执行 {action} 操作",
                "ENV_HANDOFF_PENDING",
                {"env_id": env_id},
            )
        ex = self.exclusive_leases.get(env_id)
        ro_map = self.readonly_leases.get(env_id) or {}
        if req_lid:
            if not (ex and secrets.compare_digest(req_lid, ex["lease_id"])):
                if req_lid in ro_map:
                    raise LockedError(
                        f"工作区 '{env_id}' 只读巡检租约无权执行 {action} 操作",
                        "READONLY_LEASE",
                        {"env_id": env_id},
                    )
                raise LockedError("提供的租约已过期或无效，请重新申领", "LEASE_EXPIRED", {"env_id": env_id})
            return True
        if ex is not None:
            raise LockedError(
                f"工作区 '{env_id}' 已被 '{ex['owner']}' 独占锁定",
                "ENV_LEASED",
                {"env_id": env_id, "owner": ex["owner"]},
            )
        if ro_map:
            raise LockedError(
                f"工作区 '{env_id}' 正在执行只读巡检",
                "ENV_VERIFYING",
                {"env_id": env_id},
            )
        if action in ("stop", "restart", "focus") and (
            env_id in self.implicit_ws_slots
            or self._compute_availability_locked(env_id, now_mono) == "busy_implicit"
        ):
            raise LockedError(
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
                    raise LockedError(f"工作区 '{env_id}' 正等待人工处理", "ENV_HANDOFF_PENDING", {"env_id": env_id})
                ex_after = self.exclusive_leases.get(env_id)
                if req_lid:
                    if not (ex_after and secrets.compare_digest(req_lid, ex_after["lease_id"])):
                        raise LockedError("租约在启动期间已失效，请重新申领", "LEASE_EXPIRED", {"env_id": env_id})
                else:
                    if ex_after is not None:
                        raise LockedError(
                            f"工作区 '{env_id}' 在启动期间已被 '{ex_after['owner']}' 独占锁定",
                            "ENV_LEASED",
                            {"env_id": env_id, "owner": ex_after["owner"]},
                        )
                    if self.readonly_leases.get(env_id):
                        raise LockedError(f"工作区 '{env_id}' 正在执行只读巡检", "ENV_VERIFYING", {"env_id": env_id})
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
                    raise LockedError(f"工作区 '{env_id}' 正等待人工处理", "ENV_HANDOFF_PENDING", {"env_id": env_id})
                ex_after = self.exclusive_leases.get(env_id)
                if req_lid:
                    if not (ex_after and secrets.compare_digest(req_lid, ex_after["lease_id"])):
                        raise LockedError("租约在重启期间已失效，请重新申领", "LEASE_EXPIRED", {"env_id": env_id})
                else:
                    if ex_after is not None:
                        raise LockedError(
                            f"工作区 '{env_id}' 在重启期间已被 '{ex_after['owner']}' 独占锁定",
                            "ENV_LEASED",
                            {"env_id": env_id, "owner": ex_after["owner"]},
                        )
                    if self.readonly_leases.get(env_id):
                        raise LockedError(f"工作区 '{env_id}' 正在执行只读巡检", "ENV_VERIFYING", {"env_id": env_id})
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

    async def run_decor_loop(self) -> None:
        if not Path(DECOR_BIN).is_file():
            return
        while not self.shutting_down:
            try:
                self.decor_proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    DECOR_BIN,
                    env=_scrubbed_child_env({
                        "DISPLAY": ":99",
                        "MANAGER_INTERNAL_TOKEN": self.internal_token,
                    }),
                )
                code = await self.decor_proc.wait()
                if not self.shutting_down:
                    log(f"边框装饰进程 fp_decor 退出 (code={code})，2秒后重启")
                    await asyncio.sleep(2.0)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log(f"启动 fp_decor 异常: {exc}")
                await asyncio.sleep(2.0)

    async def shutdown_all(self) -> None:
        self.shutting_down = True
        log("收到停止信号，正在有序关闭所有浏览器工作区以刷写 Cookie 与配置...")
        if self.decor_proc and self.decor_proc.returncode is None:
            try:
                self.decor_proc.terminate()
                await asyncio.wait_for(self.decor_proc.wait(), timeout=2.0)
            except Exception:
                pass
        ids = list(self.runtimes.keys())
        await asyncio.gather(*(self.stop_profile(eid) for eid in ids), return_exceptions=True)


CONSOLE_FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    '<rect x="1" y="1" width="30" height="30" rx="8" fill="#2563eb"/>'
    '<path d="M8.5 21.5V15a7.5 7.5 0 0 1 15 0v2.5" fill="none" stroke="#ffffff" stroke-width="2.4" stroke-linecap="round"/>'
    '<path d="M12.2 22.8V15.2a3.8 3.8 0 0 1 7.6 0v4.8" fill="none" stroke="#ffffff" stroke-width="2.4" stroke-linecap="round"/>'
    '<path d="M16 15.6v6.8" fill="none" stroke="#ffffff" stroke-width="2.4" stroke-linecap="round"/>'
    "</svg>"
)

WEB_UI_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#f7f7f8">
<title>__FP_TITLE__</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%2032%2032%22%3E%3Crect%20x%3D%221%22%20y%3D%221%22%20width%3D%2230%22%20height%3D%2230%22%20rx%3D%228%22%20fill%3D%22%232563eb%22%2F%3E%3Cpath%20d%3D%22M8.5%2021.5V15a7.5%207.5%200%200%201%2015%200v2.5%22%20fill%3D%22none%22%20stroke%3D%22%23ffffff%22%20stroke-width%3D%222.4%22%20stroke-linecap%3D%22round%22%2F%3E%3Cpath%20d%3D%22M12.2%2022.8V15.2a3.8%203.8%200%200%201%207.6%200v4.8%22%20fill%3D%22none%22%20stroke%3D%22%23ffffff%22%20stroke-width%3D%222.4%22%20stroke-linecap%3D%22round%22%2F%3E%3Cpath%20d%3D%22M16%2015.6v6.8%22%20fill%3D%22none%22%20stroke%3D%22%23ffffff%22%20stroke-width%3D%222.4%22%20stroke-linecap%3D%22round%22%2F%3E%3C%2Fsvg%3E">
<style>
  :root {
    --bg-sidebar: #f7f7f8;
    --bg-surface: #ffffff;
    --bg-subtle: #fafafa;
    --bg-hover: #f4f4f5;
    --border: #e4e4e7;
    --border-row: #f1f1f3;
    --border-strong: #d4d4d8;
    --fg: #09090b;
    --fg-2: #3f3f46;
    --fg-muted: #71717a;
    --fg-faint: #a1a1aa;
    --accent: #18181b;
    --accent-hover: #27272a;
    --green: #10b981;
    --amber: #d97706;
    --danger: #dc2626;
    --sans: -apple-system, BlinkMacSystemFont, "Inter", "PingFang SC", "Noto Sans CJK SC", "Microsoft YaHei", sans-serif;
    --mono: "JetBrains Mono", "SFMono-Regular", Consolas, "Liberation Mono", monospace;
  }

  * { box-sizing: border-box; }
  html, body {
    margin: 0;
    padding: 0;
    height: 100%;
    font-family: var(--sans);
    font-size: 13px;
    line-height: 1.45;
    color: var(--fg);
    background: var(--bg-surface);
    -webkit-font-smoothing: antialiased;
  }

  .mono {
    font-family: var(--mono);
    font-variant-numeric: tabular-nums;
  }

  /* App Shell */
  .shell {
    display: flex;
    height: 100vh;
    width: 100%;
    overflow: hidden;
  }

  /* Left Sidebar */
  .sidebar {
    width: 204px;
    flex: 0 0 204px;
    background: var(--bg-sidebar);
    border-right: 1px solid var(--border);
    display: flex;
    flex-direction: column;
    user-select: none;
  }
  .sb-brand {
    height: 52px;
    padding: 0 14px;
    display: flex;
    align-items: center;
    gap: 9px;
    border-bottom: 1px solid var(--border);
    font-size: 13.5px;
    font-weight: 600;
    letter-spacing: -0.01em;
    color: var(--fg);
  }
  .brand-mark {
    width: 22px;
    height: 22px;
    border-radius: 6px;
    background: var(--accent);
    color: #ffffff;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
  }
  .brand-mark svg {
    width: 14px;
    height: 14px;
    display: block;
  }
  .nav-live-dot {
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: var(--green);
    flex-shrink: 0;
    margin-left: 2px;
  }
  .btn:focus-visible,
  .nav-item:focus-visible,
  .sb-logout-btn:focus-visible {
    outline: 2px solid rgba(24, 24, 27, 0.18);
    outline-offset: 1px;
  }
  .pane-body,
  .drawer-body,
  .fp-pop-list {
    scrollbar-width: thin;
    scrollbar-color: #d4d4d8 transparent;
  }
  .pane-body::-webkit-scrollbar,
  .drawer-body::-webkit-scrollbar,
  .fp-pop-list::-webkit-scrollbar {
    width: 6px;
    height: 6px;
  }
  .pane-body::-webkit-scrollbar-track,
  .drawer-body::-webkit-scrollbar-track,
  .fp-pop-list::-webkit-scrollbar-track {
    background: transparent;
  }
  .pane-body::-webkit-scrollbar-thumb,
  .drawer-body::-webkit-scrollbar-thumb,
  .fp-pop-list::-webkit-scrollbar-thumb {
    background: #d4d4d8;
    border-radius: 999px;
  }
  .pane-body::-webkit-scrollbar-thumb:hover,
  .drawer-body::-webkit-scrollbar-thumb:hover,
  .fp-pop-list::-webkit-scrollbar-thumb:hover {
    background: #a1a1aa;
  }
  .sb-nav {
    flex: 1;
    padding: 12px 10px;
    overflow-y: auto;
  }
  .sb-group-label {
    padding: 0 8px 6px;
    font-size: 11px;
    font-weight: 500;
    color: var(--fg-muted);
    letter-spacing: 0.02em;
  }
  .sb-group + .sb-group {
    margin-top: 18px;
  }
  .nav-item {
    width: 100%;
    height: 31px;
    padding: 0 9px;
    margin-bottom: 2px;
    border: 0;
    border-radius: 6px;
    background: transparent;
    color: var(--fg-2);
    font-family: inherit;
    font-size: 13px;
    font-weight: 450;
    display: flex;
    align-items: center;
    justify-content: space-between;
    cursor: pointer;
    text-align: left;
    text-decoration: none;
    transition: background 0.1s, color 0.1s;
  }
  .nav-item:hover {
    background: rgba(24, 24, 27, 0.05);
    color: var(--fg);
  }
  .nav-item.active {
    background: #e9e9ec;
    color: var(--fg);
    font-weight: 500;
  }
  .nav-left {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    min-width: 0;
  }
  .nav-left svg {
    width: 14px;
    height: 14px;
    color: var(--fg-muted);
    flex-shrink: 0;
  }
  .nav-item.active .nav-left svg {
    color: var(--fg);
  }
  .nav-count {
    font-family: var(--mono);
    font-size: 11.5px;
    color: var(--fg-muted);
    font-variant-numeric: tabular-nums;
  }
  .sb-footer {
    padding: 12px 14px;
    border-top: 1px solid var(--border);
    display: flex;
    flex-direction: column;
    gap: 5px;
    font-size: 11.5px;
    color: var(--fg-muted);
  }
  .sb-foot-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }
  .sb-foot-val {
    color: var(--fg-2);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  /* Main Pane */
  .main {
    flex: 1;
    min-width: 0;
    display: flex;
    flex-direction: column;
    background: var(--bg-surface);
  }
  .toolbar {
    height: 52px;
    flex: 0 0 52px;
    padding: 0 24px;
    border-bottom: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
  }
  .toolbar-left {
    display: flex;
    align-items: baseline;
    gap: 8px;
    min-width: 0;
  }
  .view-title {
    margin: 0;
    font-size: 15px;
    font-weight: 600;
    letter-spacing: -0.01em;
    color: var(--fg);
    white-space: nowrap;
  }
  .view-meta {
    font-size: 12px;
    color: var(--fg-muted);
    white-space: nowrap;
  }
  .toolbar-right {
    display: flex;
    align-items: center;
    gap: 8px;
  }

  /* Right-Pane Status & Tag Filter Bar */
  .filter-bar {
    min-height: 44px;
    flex: 0 0 auto;
    padding: 6px 22px;
    border-bottom: 1px solid var(--border);
    background: var(--bg-surface);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 14px;
    flex-wrap: wrap;
  }
  .seg-tabs {
    display: inline-flex;
    align-items: center;
    gap: 2px;
    padding: 3px;
    border-radius: 8px;
    background: #f4f4f5;
    flex-shrink: 0;
  }
  .seg-tab {
    height: 26px;
    padding: 0 10px;
    border: 0;
    border-radius: 6px;
    background: transparent;
    color: var(--fg-2);
    font-family: inherit;
    font-size: 12px;
    font-weight: 500;
    display: inline-flex;
    align-items: center;
    gap: 6px;
    cursor: pointer;
    white-space: nowrap;
    transition: background 0.12s, color 0.12s, box-shadow 0.12s;
  }
  .seg-tab:hover:not(.active) {
    color: var(--fg);
  }
  .seg-tab.active {
    background: #ffffff;
    color: var(--fg);
    box-shadow: 0 1px 2px rgba(9, 9, 11, 0.08);
  }
  .seg-dot {
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: var(--green);
    flex-shrink: 0;
  }
  .seg-cnt {
    font-family: var(--mono);
    font-size: 11px;
    color: var(--fg-muted);
    font-variant-numeric: tabular-nums;
  }
  .seg-tab.active .seg-cnt {
    color: var(--fg-2);
  }
  .tag-filter-strip {
    display: flex;
    align-items: center;
    gap: 6px;
    flex-wrap: wrap;
    min-width: 0;
  }
  .tag-filter-lbl {
    font-size: 11.5px;
    color: var(--fg-faint);
    white-space: nowrap;
  }
  .tag-filter-btn {
    height: 24px;
    padding: 0 8px;
    border: 1px solid var(--border);
    border-radius: 999px;
    background: var(--bg-subtle);
    color: var(--fg-2);
    font-family: inherit;
    font-size: 11.5px;
    font-weight: 450;
    display: inline-flex;
    align-items: center;
    gap: 4px;
    cursor: pointer;
    white-space: nowrap;
    transition: background 0.1s, border-color 0.1s, color 0.1s;
  }
  .tag-filter-btn:hover {
    background: var(--bg-hover);
    border-color: var(--border-strong);
    color: var(--fg);
  }
  .tag-filter-btn.active {
    background: var(--accent);
    border-color: var(--accent);
    color: #ffffff;
  }
  .tag-filter-cnt {
    font-family: var(--mono);
    font-size: 10.5px;
    opacity: 0.68;
  }
  .tag-mode-btn {
    height: 24px;
    padding: 0 7px;
    border: 1px dashed var(--border-strong);
    border-radius: 6px;
    background: var(--bg);
    color: var(--fg-2);
    font-family: inherit;
    font-size: 11px;
    font-weight: 500;
    display: inline-flex;
    align-items: center;
    cursor: pointer;
    white-space: nowrap;
    transition: background 0.1s, border-color 0.1s, color 0.1s;
  }
  .tag-mode-btn:hover {
    background: var(--bg-hover);
    border-color: var(--fg-muted);
    color: var(--fg);
  }
  .tag-clear-btn {
    height: 24px;
    padding: 0 7px;
    border: 1px solid transparent;
    border-radius: 999px;
    background: transparent;
    color: var(--fg-muted);
    font-family: inherit;
    font-size: 11.5px;
    display: inline-flex;
    align-items: center;
    cursor: pointer;
    white-space: nowrap;
    transition: background 0.1s, border-color 0.1s, color 0.1s;
  }
  .tag-clear-btn:hover {
    background: var(--bg-hover);
    border-color: var(--border);
    color: var(--fg);
  }

  /* Row Tags & Drawer Interactive Tag Chip Editor */
  .env-sub-row {
    margin-top: 3px;
    display: flex;
    align-items: center;
    gap: 5px;
    min-width: 0;
    overflow: hidden;
  }
  .env-id-txt {
    font-size: 11.5px;
    color: var(--fg-muted);
    flex-shrink: 0;
  }
  .row-tags {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    min-width: 0;
    overflow: hidden;
  }
  .row-tag {
    height: 18px;
    padding: 0 6px;
    border: 1px solid var(--border);
    border-radius: 999px;
    background: var(--bg-subtle);
    color: var(--fg-2);
    font-family: inherit;
    font-size: 11px;
    line-height: 16px;
    display: inline-flex;
    align-items: center;
    cursor: pointer;
    white-space: nowrap;
    flex-shrink: 0;
    transition: background 0.1s, border-color 0.1s, color 0.1s;
  }
  .row-tag:hover {
    background: var(--bg-hover);
    border-color: var(--border-strong);
    color: var(--fg);
  }
  .row-tag.active {
    background: var(--accent);
    border-color: var(--accent);
    color: #ffffff;
  }
  .tag-box {
    min-height: 38px;
    padding: 5px 8px;
    border: 1px solid var(--border);
    border-radius: 7px;
    background: var(--bg-surface);
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 5px;
    cursor: text;
    transition: border-color 0.14s, box-shadow 0.14s;
  }
  .tag-box:hover {
    border-color: var(--border-strong);
  }
  .tag-box:focus-within {
    border-color: var(--accent);
    box-shadow: 0 0 0 3px rgba(24, 24, 27, 0.08);
  }
  .tag-chip {
    height: 22px;
    padding: 0 4px 0 8px;
    border-radius: 999px;
    background: #f4f4f5;
    border: 1px solid #e4e4e7;
    color: var(--fg);
    font-size: 12px;
    display: inline-flex;
    align-items: center;
    gap: 3px;
    max-width: 100%;
  }
  .tag-chip-txt {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .tag-chip-x {
    width: 16px;
    height: 16px;
    padding: 0;
    border: 0;
    border-radius: 50%;
    background: transparent;
    color: var(--fg-muted);
    font-size: 13px;
    line-height: 1;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    cursor: pointer;
  }
  .tag-chip-x:hover {
    background: #e4e4e7;
    color: var(--fg);
  }
  .tag-inline-input {
    flex: 1 1 110px;
    min-width: 96px;
    height: 24px;
    border: 0;
    outline: 0;
    padding: 0 2px;
    background: transparent;
    color: var(--fg);
    font-family: inherit;
    font-size: 12.5px;
  }
  .tag-inline-input::placeholder {
    color: var(--fg-faint);
  }
  .tag-suggest {
    margin-top: 6px;
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 5px;
  }
  .tag-suggest-lbl {
    font-size: 11px;
    color: var(--fg-faint);
  }
  .tag-suggest-btn {
    height: 21px;
    padding: 0 7px;
    border: 1px dashed var(--border-strong);
    border-radius: 999px;
    background: transparent;
    color: var(--fg-muted);
    font-family: inherit;
    font-size: 11px;
    cursor: pointer;
    transition: background 0.1s, border-color 0.1s, color 0.1s;
  }
  .tag-suggest-btn:hover {
    background: var(--bg-hover);
    border-style: solid;
    color: var(--fg);
  }

  /* Flexbox Search Field: zero absolute positioning, impossible to overlap */
  .search-box {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    width: 236px;
    height: 32px;
    padding: 0 9px;
    background: var(--bg-subtle);
    border: 1px solid var(--border);
    border-radius: 6px;
    transition: border-color 0.12s, background 0.12s;
  }
  .search-box:focus-within {
    background: var(--bg-surface);
    border-color: var(--fg-muted);
  }
  .search-ico {
    width: 14px;
    height: 14px;
    flex: 0 0 14px;
    color: var(--fg-muted);
  }
  .search-input {
    flex: 1 1 auto;
    min-width: 0;
    border: 0;
    outline: 0;
    margin: 0;
    padding: 0;
    background: transparent;
    font-family: inherit;
    font-size: 12.5px;
    color: var(--fg);
  }
  .search-input::placeholder {
    color: var(--fg-faint);
  }
  .kbd-hint {
    flex: 0 0 auto;
    padding: 0 5px;
    height: 17px;
    line-height: 15px;
    border: 1px solid var(--border);
    border-radius: 4px;
    background: var(--bg-surface);
    color: var(--fg-faint);
    font-family: var(--mono);
    font-size: 10.5px;
  }

  /* Buttons */
  .btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    height: 32px;
    padding: 0 12px;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: var(--bg-surface);
    color: var(--fg-2);
    font-family: inherit;
    font-size: 12.5px;
    font-weight: 500;
    cursor: pointer;
    white-space: nowrap;
    transition: background 0.1s, border-color 0.1s, color 0.1s;
  }
  .btn:hover:not(:disabled) {
    background: var(--bg-hover);
    border-color: var(--border-strong);
    color: var(--fg);
  }
  .btn:disabled {
    opacity: 0.45;
    cursor: not-allowed;
  }
  .btn-primary {
    background: var(--accent);
    border-color: var(--accent);
    color: #ffffff;
  }
  .btn-primary:hover:not(:disabled) {
    background: var(--accent-hover);
    border-color: var(--accent-hover);
    color: #ffffff;
  }
  .btn-sm {
    height: 27px;
    padding: 0 10px;
    font-size: 12px;
    border-radius: 5px;
  }
  .btn-danger-hover:hover:not(:disabled) {
    color: var(--danger);
    border-color: #fecaca;
    background: #fef2f2;
  }
  .btn-icon {
    width: 27px;
    height: 27px;
    padding: 0;
    border-radius: 5px;
    border: 1px solid transparent;
    background: transparent;
    color: var(--fg-muted);
    font-size: 15px;
    line-height: 1;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    justify-content: center;
  }
  .btn-icon:hover {
    background: var(--bg-hover);
    border-color: var(--border);
    color: var(--fg);
  }

  /* Content Scroll Area */
  .pane-body {
    flex: 1;
    overflow-y: auto;
    overflow-x: auto;
  }

  /* Data Table */
  .data-table {
    width: 100%;
    min-width: 680px;
    border-collapse: collapse;
    table-layout: fixed;
  }
  .data-table thead th {
    position: sticky;
    top: 0;
    z-index: 5;
    height: 35px;
    padding: 0 12px;
    background: var(--bg-subtle);
    border-bottom: 1px solid var(--border);
    font-size: 11.5px;
    font-weight: 500;
    color: var(--fg-muted);
    text-align: left;
    white-space: nowrap;
  }
  .data-table thead th:first-child { padding-left: 20px; }
  .data-table thead th:last-child { padding-right: 18px; text-align: right; }

  .data-table tbody tr {
    border-bottom: 1px solid var(--border-row);
    transition: background 0.08s;
  }
  .data-table tbody tr:hover {
    background: #fafafa;
  }
  .data-table tbody td {
    height: 58px;
    padding: 8px 12px;
    vertical-align: middle;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .data-table tbody td:first-child { padding-left: 20px; }
  .data-table tbody td:last-child { padding-right: 18px; text-align: right; overflow: visible; }

  /* Table Cells */
  .env-cell {
    display: flex;
    align-items: center;
    gap: 11px;
    min-width: 0;
  }
  .color-bar {
    width: 3px;
    height: 28px;
    border-radius: 1.5px;
    flex: 0 0 3px;
  }
  .env-main {
    min-width: 0;
    flex: 1;
  }
  .env-title-row {
    display: flex;
    align-items: center;
    gap: 6px;
    min-width: 0;
  }
  .env-name-btn {
    border: 0;
    padding: 0;
    margin: 0;
    background: transparent;
    font-family: inherit;
    font-size: 13.5px;
    font-weight: 500;
    color: var(--fg);
    cursor: pointer;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .env-name-btn:hover {
    text-decoration: underline;
    text-underline-offset: 3px;
  }
  .env-sub {
    margin-top: 2px;
    font-size: 12px;
    color: var(--fg-muted);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .tag-plain {
    display: inline-flex;
    align-items: center;
    height: 18px;
    padding: 0 5px;
    border: 1px solid var(--border);
    border-radius: 4px;
    background: var(--bg-subtle);
    color: var(--fg-muted);
    font-size: 11px;
    font-weight: 450;
    flex-shrink: 0;
  }
  .tag-warn {
    border-color: #fde68a;
    background: #fffbeb;
    color: #b45309;
  }
  .tag-danger {
    border-color: #fecaca;
    background: #fef2f2;
    color: #dc2626;
  }
  .tag-lease {
    border-color: #bfdbfe;
    background: #eff6ff;
    color: #1d4ed8;
  }

  /* Status Cell */
  .status-wrap {
    display: inline-flex;
    align-items: center;
    gap: 7px;
  }
  .dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    flex-shrink: 0;
  }
  .dot-on { background: var(--green); }
  .dot-off { background: #d4d4d8; }
  .st-on { color: var(--fg); font-weight: 500; }
  .st-off { color: var(--fg-muted); }
  .st-tabs { color: var(--fg-muted); font-size: 12px; }

  /* Two-line Spec Cell */
  .cell-primary {
    color: var(--fg-2);
    font-size: 12.5px;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .cell-secondary {
    margin-top: 2px;
    color: var(--fg-muted);
    font-size: 11.5px;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  /* Compact Monochrome Switch */
  .perm-wrap {
    display: inline-flex;
    align-items: center;
    gap: 8px;
  }
  .switch {
    position: relative;
    display: inline-block;
    width: 30px;
    height: 17px;
    flex-shrink: 0;
  }
  .switch input {
    opacity: 0;
    width: 0;
    height: 0;
    margin: 0;
  }
  .switch-track {
    position: absolute;
    inset: 0;
    background: #e4e4e7;
    border-radius: 999px;
    cursor: pointer;
    transition: background 0.14s;
  }
  .switch-track::before {
    content: "";
    position: absolute;
    width: 13px;
    height: 13px;
    left: 2px;
    top: 2px;
    background: #ffffff;
    border-radius: 50%;
    box-shadow: 0 1px 2px rgba(0, 0, 0, 0.14);
    transition: transform 0.14s;
  }
  .switch input:checked + .switch-track {
    background: var(--accent);
  }
  .switch input:checked + .switch-track::before {
    transform: translateX(13px);
  }

  .row-actions {
    display: inline-flex;
    align-items: center;
    justify-content: flex-end;
    gap: 6px;
  }

  /* Empty State */
  .empty-row td {
    height: 180px !important;
    text-align: center !important;
    color: var(--fg-muted);
  }

  /* Floating Row Context Menu */
  .ctx-menu {
    position: fixed;
    z-index: 200;
    min-width: 168px;
    padding: 4px;
    background: var(--bg-surface);
    border: 1px solid var(--border);
    border-radius: 7px;
    box-shadow: 0 8px 24px rgba(9, 9, 11, 0.08), 0 1px 3px rgba(9, 9, 11, 0.05);
    display: none;
  }
  .ctx-menu.open { display: block; }
  .ctx-item {
    width: 100%;
    height: 30px;
    padding: 0 10px;
    border: 0;
    border-radius: 5px;
    background: transparent;
    color: var(--fg-2);
    font-family: inherit;
    font-size: 12.5px;
    text-align: left;
    display: flex;
    align-items: center;
    justify-content: space-between;
    cursor: pointer;
  }
  .ctx-item:hover {
    background: var(--bg-hover);
    color: var(--fg);
  }
  .ctx-item.danger { color: var(--danger); }
  .ctx-item.danger:hover { background: #fef2f2; }
  .ctx-sep {
    height: 1px;
    margin: 4px 0;
    background: var(--border-row);
  }

  /* Gateway / API Reference View */
  .api-view {
    display: none;
    padding: 24px;
    max-width: 980px;
  }
  .api-view.active { display: block; }
  .kv-strip {
    display: grid;
    grid-template-columns: 1.05fr 1.45fr 0.75fr 0.85fr;
    border: 1px solid var(--border);
    border-radius: 6px;
    background: var(--bg-subtle);
    margin-bottom: 24px;
  }
  .kv-cell {
    padding: 12px 16px;
    border-right: 1px solid var(--border);
  }
  .kv-cell:last-child { border-right: 0; }
  .kv-k {
    font-size: 11.5px;
    color: var(--fg-muted);
    margin-bottom: 4px;
  }
  .kv-v {
    font-size: 13px;
    font-weight: 500;
    color: var(--fg);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .sec-block {
    margin-bottom: 24px;
  }
  .sec-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-bottom: 10px;
  }
  .sec-title {
    margin: 0;
    font-size: 13.5px;
    font-weight: 600;
    color: var(--fg);
  }
  .sec-desc {
    margin: 4px 0 12px;
    font-size: 12.5px;
    color: var(--fg-muted);
  }
  .ep-table {
    width: 100%;
    border-collapse: collapse;
    border: 1px solid var(--border);
    border-radius: 6px;
    overflow: hidden;
  }
  .ep-table th {
    height: 32px;
    padding: 0 12px;
    background: var(--bg-subtle);
    border-bottom: 1px solid var(--border);
    font-size: 11.5px;
    font-weight: 500;
    color: var(--fg-muted);
    text-align: left;
  }
  .ep-table td {
    padding: 10px 12px;
    border-bottom: 1px solid var(--border-row);
    font-size: 12.5px;
    vertical-align: middle;
  }
  .ep-table tr:last-child td { border-bottom: 0; }
  .mth {
    display: inline-block;
    min-width: 42px;
    text-align: center;
    padding: 1px 5px;
    border-radius: 4px;
    border: 1px solid var(--border);
    background: var(--bg-subtle);
    font-family: var(--mono);
    font-size: 11px;
    color: var(--fg-2);
  }
  .route-bar {
    display: flex;
    align-items: center;
    gap: 8px;
  }

  /* Right Slide-Over Inspector Drawer */
  .drawer-backdrop {
    position: fixed;
    inset: 0;
    z-index: 100;
    background: rgba(9, 9, 11, 0.22);
    display: none;
  }
  .drawer-backdrop.open { display: block; }
  .drawer {
    position: fixed;
    top: 0;
    right: 0;
    bottom: 0;
    width: 460px;
    max-width: 100vw;
    z-index: 101;
    background: var(--bg-surface);
    border-left: 1px solid var(--border);
    box-shadow: -8px 0 28px rgba(9, 9, 11, 0.07);
    display: flex;
    flex-direction: column;
    transform: translateX(100%);
    transition: transform 0.16s cubic-bezier(0.16, 1, 0.3, 1);
  }
  .drawer.open { transform: translateX(0); }
  .drawer-head {
    height: 52px;
    padding: 0 22px;
    border-bottom: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: space-between;
  }
  .drawer-title {
    margin: 0;
    font-size: 14px;
    font-weight: 600;
    color: var(--fg);
  }
  .drawer-body {
    flex: 1;
    overflow-y: auto;
    padding: 18px 22px 22px;
  }
  .drawer-foot {
    height: 56px;
    padding: 0 22px;
    border-top: 1px solid var(--border);
    background: var(--bg-subtle);
    display: flex;
    align-items: center;
    justify-content: flex-end;
    gap: 8px;
  }

  /* Form Elements inside Drawer */
  .f-sec {
    padding-bottom: 16px;
    margin-bottom: 16px;
    border-bottom: 1px solid var(--border-row);
  }
  .f-sec:last-child {
    border-bottom: 0;
    margin-bottom: 0;
    padding-bottom: 0;
  }
  .f-sec-title {
    font-size: 11.5px;
    font-weight: 600;
    color: var(--fg-muted);
    letter-spacing: 0.02em;
    margin-bottom: 12px;
  }
  .f-grid {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 12px;
  }
  .f-row { margin-bottom: 12px; }
  .f-row:last-child { margin-bottom: 0; }
  .f-label {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    margin-bottom: 6px;
    font-size: 12px;
    font-weight: 500;
    color: var(--fg-2);
  }
  .f-label > span:first-child {
    white-space: nowrap;
    flex-shrink: 0;
  }
  .f-label-hint {
    font-weight: 400;
    font-size: 11.5px;
    color: var(--fg-muted);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .f-hint {
    margin-top: 5px;
    font-size: 11.5px;
    line-height: 1.45;
    color: var(--fg-muted);
  }
  .f-link {
    border: 0;
    padding: 0;
    background: transparent;
    color: var(--fg-muted);
    font-family: inherit;
    font-size: 11.5px;
    cursor: pointer;
    text-decoration: underline;
    text-underline-offset: 2px;
    white-space: nowrap;
    flex-shrink: 0;
  }
  .f-link:hover { color: var(--fg); }

  .field-input, .field-select {
    width: 100%;
    height: 34px;
    padding: 0 10px;
    border: 1px solid var(--border);
    border-radius: 7px;
    background: var(--bg-surface);
    color: var(--fg);
    font-family: inherit;
    font-size: 12.5px;
    outline: none;
    transition: border-color 0.14s, box-shadow 0.14s, background 0.14s;
  }
  .field-input.mono { font-family: var(--mono); font-size: 12px; }
  .field-input:hover:not(:disabled):not(:focus) {
    border-color: var(--border-strong);
  }
  .field-input:focus, .field-select:focus {
    border-color: var(--accent);
    box-shadow: 0 0 0 3px rgba(24, 24, 27, 0.08);
    outline: none;
  }
  .field-input:disabled {
    background: var(--bg-subtle);
    color: var(--fg-muted);
    cursor: not-allowed;
  }

  /* Custom Select & Searchable Combobox */
  .fp-combo {
    position: relative;
    display: flex;
    align-items: center;
    width: 100%;
  }
  .fp-combo .field-input {
    padding-right: 32px;
  }
  .fp-combo.open .field-input {
    border-color: var(--accent);
    box-shadow: 0 0 0 3px rgba(24, 24, 27, 0.08);
  }
  .fp-combo-btn {
    position: absolute;
    right: 3px;
    width: 28px;
    height: 28px;
    border: 0;
    border-radius: 5px;
    background: transparent;
    color: var(--fg-muted);
    display: inline-flex;
    align-items: center;
    justify-content: center;
    cursor: pointer;
    transition: background 0.12s, color 0.12s;
  }
  .fp-combo-btn:hover {
    background: var(--bg-hover);
    color: var(--fg);
  }
  .fp-chevron {
    width: 14px;
    height: 14px;
    flex-shrink: 0;
    color: var(--fg-muted);
    transition: transform 0.16s ease, color 0.12s ease;
  }
  .fp-combo.open .fp-chevron,
  .fp-select-btn.open .fp-chevron {
    transform: rotate(180deg);
    color: var(--fg);
  }
  .fp-select-btn {
    width: 100%;
    height: 34px;
    padding: 0 9px 0 10px;
    border: 1px solid var(--border);
    border-radius: 7px;
    background: var(--bg-surface);
    color: var(--fg);
    font-family: inherit;
    font-size: 12.5px;
    display: inline-flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    cursor: pointer;
    text-align: left;
    outline: none;
    transition: border-color 0.14s, box-shadow 0.14s, background 0.14s;
  }
  .fp-select-btn:hover:not(:disabled) {
    border-color: var(--border-strong);
  }
  .fp-select-btn:focus,
  .fp-select-btn.open {
    border-color: var(--accent);
    box-shadow: 0 0 0 3px rgba(24, 24, 27, 0.08);
  }
  .fp-select-btn:disabled {
    background: var(--bg-subtle);
    color: var(--fg-muted);
    cursor: not-allowed;
  }
  .fp-select-label {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .fp-pop {
    position: fixed;
    z-index: 260;
    display: none;
    background: var(--bg-surface);
    border: 1px solid var(--border);
    border-radius: 9px;
    box-shadow: 0 12px 32px rgba(9, 9, 11, 0.12), 0 2px 6px rgba(9, 9, 11, 0.05);
    padding: 4px;
  }
  .fp-pop.open { display: block; }
  .fp-pop-list {
    max-height: 232px;
    overflow-y: auto;
  }
  .fp-pop-item {
    width: 100%;
    min-height: 32px;
    padding: 6px 9px;
    border: 0;
    border-radius: 6px;
    background: transparent;
    color: var(--fg);
    font-family: inherit;
    font-size: 12.5px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    text-align: left;
    cursor: pointer;
    transition: background 0.08s;
  }
  .fp-pop-item:hover,
  .fp-pop-item.hl {
    background: var(--bg-hover);
  }
  .fp-pop-item.selected {
    background: #f4f4f5;
    font-weight: 500;
  }
  .fp-pop-main {
    min-width: 0;
    display: flex;
    align-items: baseline;
    gap: 8px;
    flex: 1;
    overflow: hidden;
  }
  .fp-pop-val {
    color: var(--fg);
    white-space: nowrap;
    flex-shrink: 0;
  }
  .fp-pop-val.mono {
    font-family: var(--mono);
    font-size: 12px;
  }
  .fp-pop-sub {
    color: var(--fg-muted);
    font-size: 11.5px;
    font-weight: 400;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .fp-pop-chk {
    width: 14px;
    height: 14px;
    flex-shrink: 0;
    color: var(--fg);
    opacity: 0;
  }
  .fp-pop-item.selected .fp-pop-chk {
    opacity: 1;
  }
  .fp-pop-empty {
    padding: 12px 10px;
    text-align: center;
    font-size: 12px;
    color: var(--fg-muted);
  }

  .input-inline {
    display: flex;
    align-items: center;
    gap: 6px;
  }
  .input-inline .btn {
    height: 34px;
  }
  .proxy-feedback {
    margin-top: 6px;
    font-size: 12px;
    color: var(--fg-muted);
    display: none;
  }
  .proxy-feedback.show { display: block; }
  .proxy-feedback.ok { color: #047857; }
  .proxy-feedback.err { color: var(--danger); }

  /* Color Swatches */
  .swatches {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }
  .swatch {
    width: 20px;
    height: 20px;
    border-radius: 50%;
    border: 2px solid transparent;
    padding: 0;
    cursor: pointer;
    position: relative;
  }
  .swatch.active {
    box-shadow: 0 0 0 2px var(--bg-surface), 0 0 0 3.5px var(--fg);
  }

  /* Toggle Rows inside Drawer */
  .toggle-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 7px 0;
  }
  .toggle-row-title {
    font-size: 12.5px;
    font-weight: 500;
    color: var(--fg);
  }
  .toggle-row-sub {
    font-size: 11.5px;
    color: var(--fg-muted);
    margin-top: 1px;
  }

  /* Toast */
  .toast {
    position: fixed;
    right: 20px;
    bottom: 20px;
    z-index: 300;
    padding: 8px 14px;
    border-radius: 6px;
    background: var(--accent);
    color: #fafafa;
    font-size: 12.5px;
    box-shadow: 0 4px 14px rgba(0, 0, 0, 0.14);
    opacity: 0;
    transform: translateY(6px);
    pointer-events: none;
    transition: opacity 0.14s, transform 0.14s;
  }
  .toast.show {
    opacity: 1;
    transform: translateY(0);
  }

  /* Login Gate */
  .login-gate {
    min-height: 100vh;
    width: 100%;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 24px;
    background: radial-gradient(circle at 50% 0%, #ffffff 0%, #f4f4f6 100%);
  }
  .login-card {
    width: 100%;
    max-width: 380px;
    padding: 30px 28px 24px;
    background: var(--bg-surface);
    border: 1px solid var(--border);
    border-radius: 12px;
    box-shadow: 0 12px 32px rgba(9, 9, 11, 0.06), 0 1px 2px rgba(9, 9, 11, 0.04);
  }
  .login-brand {
    display: flex;
    align-items: center;
    gap: 10px;
    font-size: 16px;
    font-weight: 600;
    letter-spacing: -0.015em;
    color: var(--fg);
    margin-bottom: 8px;
  }
  .login-brand .brand-mark {
    width: 30px;
    height: 30px;
    border-radius: 8px;
  }
  .login-brand .brand-mark svg {
    width: 18px;
    height: 18px;
  }
  .login-sub {
    font-size: 12.5px;
    line-height: 1.55;
    color: var(--fg-muted);
    margin: 0 0 20px;
  }
  .pw-wrap {
    position: relative;
    display: flex;
    align-items: center;
  }
  .pw-wrap .field-input {
    height: 36px;
    padding-right: 36px;
  }
  .pw-toggle {
    position: absolute;
    right: 4px;
    width: 28px;
    height: 28px;
    border: 0;
    border-radius: 5px;
    background: transparent;
    color: var(--fg-muted);
    display: inline-flex;
    align-items: center;
    justify-content: center;
    cursor: pointer;
    transition: background 0.12s, color 0.12s;
  }
  .pw-toggle:hover {
    background: var(--bg-hover);
    color: var(--fg);
  }
  .pw-toggle svg {
    width: 15px;
    height: 15px;
  }
  .login-err {
    margin-top: 8px;
    font-size: 12px;
    color: var(--danger);
    min-height: 17px;
  }
  .login-submit {
    width: 100%;
    height: 36px;
    margin-top: 8px;
    border-radius: 7px;
    font-size: 13px;
  }
  .login-foot {
    margin-top: 16px;
    padding-top: 13px;
    border-top: 1px solid var(--border-row);
    font-size: 11.5px;
    color: var(--fg-faint);
    text-align: center;
  }
  .sb-logout-btn {
    margin-top: 6px;
    width: 100%;
    height: 27px;
    border: 1px solid var(--border);
    border-radius: 5px;
    background: var(--bg-surface);
    color: var(--fg-2);
    font-family: inherit;
    font-size: 11.5px;
    cursor: pointer;
  }
  .sb-logout-btn:hover {
    background: var(--bg-hover);
    color: var(--fg);
  }

  @media (max-width: 860px) {
    .sidebar { width: 168px; flex-basis: 168px; }
    .search-box { width: 170px; }
    .kv-strip { grid-template-columns: 1fr 1fr; }
  }
</style>
</head>
<body>

<div id="loginGate" class="login-gate" style="__FP_LOGIN_STYLE__">
  <form class="login-card" onsubmit="submitLogin(event)">
    <div class="login-brand">
      <span class="brand-mark" aria-hidden="true">
        <svg viewBox="0 0 32 32" fill="none">
          <path d="M8.5 21.5V15a7.5 7.5 0 0 1 15 0v2.5" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"/>
          <path d="M12.2 22.8V15.2a3.8 3.8 0 0 1 7.6 0v4.8" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"/>
          <path d="M16 15.6v6.8" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"/>
        </svg>
      </span>
      <span>指纹浏览器</span>
    </div>
    <p id="loginSubText" class="login-sub">请输入管理员密码，一次登录即可访问远程桌面与控制台</p>
    <div class="f-row">
      <label class="f-label" for="loginPwInput">管理员密码</label>
      <div class="pw-wrap">
        <input id="loginPwInput" class="field-input" type="password" autocomplete="current-password" required placeholder="请输入管理员密码">
        <button type="button" id="btnTogglePw" class="pw-toggle" onclick="toggleLoginPw()" title="显示或隐藏密码" aria-label="显示或隐藏密码">
          <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">
            <path d="M1.5 8s2.4-4 6.5-4 6.5 4 6.5 4-2.4 4-6.5 4-6.5-4-6.5-4z"/>
            <circle cx="8" cy="8" r="1.8"/>
          </svg>
        </button>
      </div>
    </div>
    <div id="loginErr" class="login-err"></div>
    <button id="btnLoginSubmit" type="submit" class="btn btn-primary login-submit">__FP_LOGIN_BTN__</button>
    <div class="login-foot">会话有效期 24 小时 · 自动保护远程桌面与工作区控制台</div>
  </form>
</div>

<div id="appShell" class="shell" style="__FP_SHELL_STYLE__">
  <!-- Sidebar -->
  <aside class="sidebar">
    <div class="sb-brand">
      <span class="brand-mark" aria-hidden="true">
        <svg viewBox="0 0 32 32" fill="none">
          <path d="M8.5 21.5V15a7.5 7.5 0 0 1 15 0v2.5" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"/>
          <path d="M12.2 22.8V15.2a3.8 3.8 0 0 1 7.6 0v4.8" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"/>
          <path d="M16 15.6v6.8" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"/>
        </svg>
      </span>
      <span>指纹浏览器</span>
    </div>

    <nav class="sb-nav">
      <div class="sb-group">
        <div class="sb-group-label">工作区</div>
        <button class="nav-item active" data-view="envs" onclick="switchView('envs')">
          <span class="nav-left">
            <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4"><rect x="2" y="2.5" width="12" height="3" rx="0.8"/><rect x="2" y="7" width="12" height="3" rx="0.8"/><rect x="2" y="11.5" width="7.5" height="2" rx="0.6"/></svg>
            <span>浏览环境</span>
          </span>
          <span class="nav-count" id="sbCntAll">0</span>
        </button>
      </div>

      <div class="sb-group">
        <div class="sb-group-label">接入与工具</div>
        <a class="nav-item" href="/" target="_blank" rel="noopener">
          <span class="nav-left">
            <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4"><rect x="2" y="2.5" width="12" height="8.5" rx="1.2"/><line x1="5.5" y1="13.5" x2="10.5" y2="13.5"/><line x1="8" y1="11" x2="8" y2="13.5"/></svg>
            <span>远程桌面</span>
            <span class="nav-live-dot" aria-hidden="true"></span>
          </span>
          <span class="nav-count"><svg viewBox="0 0 12 12" width="11" height="11" fill="none" stroke="currentColor" stroke-width="1.4"><path d="M3.5 8.5L8.5 3.5M4.5 3.5h4v4"/></svg></span>
        </a>
        <button class="nav-item" data-view="api" onclick="switchView('api')">
          <span class="nav-left">
            <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4"><polyline points="5.5,4.5 2,8 5.5,11.5"/><polyline points="10.5,4.5 14,8 10.5,11.5"/><line x1="9" y1="3" x2="7" y2="13"/></svg>
            <span>网关接口</span>
          </span>
        </button>
        <a class="nav-item" href="./fp-check" target="_blank" rel="noopener">
          <span class="nav-left">
            <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4"><circle cx="8" cy="8" r="5.5"/><polyline points="5.5,8.2 7.2,9.9 10.6,6.3"/></svg>
            <span>本机指纹自检</span>
          </span>
          <span class="nav-count"><svg viewBox="0 0 12 12" width="11" height="11" fill="none" stroke="currentColor" stroke-width="1.4"><path d="M3.5 8.5L8.5 3.5M4.5 3.5h4v4"/></svg></span>
        </a>
      </div>
    </nav>

    <div class="sb-footer">
      <div class="sb-foot-row">
        <span>CDP 网关</span>
        <span class="sb-foot-val mono">:9224</span>
      </div>
      <div class="sb-foot-row">
        <span>默认路由</span>
        <span class="sb-foot-val mono" id="sbDefaultRoute">-</span>
      </div>
      <button type="button" class="sb-logout-btn" onclick="doLogout()">退出登录</button>
    </div>
  </aside>

  <!-- Main Workspace -->
  <main class="main">
    <header class="toolbar">
      <div class="toolbar-left">
        <h1 class="view-title" id="viewTitle">浏览环境</h1>
        <span class="view-meta" id="viewMeta"></span>
      </div>
      <div class="toolbar-right">
        <label class="search-box" id="searchBoxWrap">
          <svg class="search-ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5">
            <circle cx="7" cy="7" r="4.6"/>
            <line x1="10.4" y1="10.4" x2="13.8" y2="13.8"/>
          </svg>
          <input id="qInput" class="search-input" type="text" placeholder="搜索名称、ID、标签..." oninput="render()">
          <kbd class="kbd-hint">/</kbd>
        </label>
        <button class="btn" onclick="loadProfiles(true)">刷新</button>
        <button class="btn btn-primary" onclick="openEditor(null)">新建环境</button>
      </div>
    </header>

    <div id="filterBar" class="filter-bar">
      <div class="seg-tabs" role="tablist" aria-label="环境状态筛选">
        <button type="button" class="seg-tab active" data-status="all" onclick="setStatusFilter('all')">
          <span>全部</span>
          <span class="seg-cnt" id="cntAll">0</span>
        </button>
        <button type="button" class="seg-tab" data-status="running" onclick="setStatusFilter('running')">
          <span class="seg-dot" aria-hidden="true"></span>
          <span>运行中</span>
          <span class="seg-cnt" id="cntRun">0</span>
        </button>
        <button type="button" class="seg-tab" data-status="agent" onclick="setStatusFilter('agent')">
          <span>Agent 授权</span>
          <span class="seg-cnt" id="cntAgent">0</span>
        </button>
      </div>
      <div id="tagFilterStrip" class="tag-filter-strip"></div>
    </div>

    <div class="pane-body">
      <!-- Table View -->
      <div id="tableView">
        <table class="data-table">
          <thead>
            <tr>
              <th>环境</th>
              <th style="width:126px">状态</th>
              <th style="width:22%">指纹参数</th>
              <th style="width:14%">代理网络</th>
              <th style="width:112px">Agent 权限</th>
              <th style="width:158px">操作</th>
            </tr>
          </thead>
          <tbody id="tbody"></tbody>
        </table>
      </div>

      <!-- API / Gateway View -->
      <div id="apiView" class="api-view">
        <div class="kv-strip">
          <div class="kv-cell">
            <div class="kv-k">网关监听端口</div>
            <div class="kv-v mono">127.0.0.1:9224</div>
          </div>
          <div class="kv-cell">
            <div class="kv-k">公网接入域名</div>
            <div class="kv-v mono" id="apiPubUrl">-</div>
          </div>
          <div class="kv-cell">
            <div class="kv-k">已授权环境数</div>
            <div class="kv-v mono" id="apiAuthCnt">0</div>
          </div>
          <div class="kv-cell">
            <div class="kv-k">单地址默认路由</div>
            <div class="kv-v mono" id="apiDefTarget">-</div>
          </div>
        </div>

        <div class="sec-block">
          <div class="sec-head">
            <h2 class="sec-title">默认路由目标</h2>
          </div>
          <p class="sec-desc">当外部工具固定连接根路径 <span class="mono">/&lt;CDP_TOKEN&gt;</span> 时，网关自动转发至以下已授权环境：</p>
          <div class="route-bar">
            <input type="hidden" id="defRouteSelect" value="">
            <button type="button" id="defRouteBtn" class="fp-select-btn" style="width:268px" onclick="toggleSelectMenu(event, 'route')">
              <span class="fp-select-label" id="defRouteLabel">当前无已授权环境</span>
              <svg class="fp-chevron" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><polyline points="4,6 8,10 12,6"/></svg>
            </button>
            <button class="btn" onclick="saveDefaultRoute()">设为默认路由</button>
          </div>
        </div>

        <div class="sec-block">
          <div class="sec-head">
            <h2 class="sec-title">HTTP / WebSocket 接入端点</h2>
          </div>
          <p class="sec-desc">未开启“Agent 权限”的环境不会出现在发现列表，任何访问请求均直接返回 <span class="mono">403 Forbidden</span>。凭据与代理账密不在接口中暴露。</p>
          <table class="ep-table">
            <thead>
              <tr>
                <th style="width:76px">方法</th>
                <th style="width:38%">路径（拼接于 /&lt;CDP_TOKEN&gt; 后）</th>
                <th>说明</th>
                <th style="width:74px;text-align:right">操作</th>
              </tr>
            </thead>
            <tbody id="epTbody"></tbody>
          </table>
        </div>
      </div>
    </div>
  </main>
</div>

<!-- Row Context Menu -->
<div id="ctxMenu" class="ctx-menu"></div>

<!-- Custom Dropdown / Combobox Popover -->
<div id="fpPopMenu" class="fp-pop" role="listbox" onclick="event.stopPropagation()"></div>

<!-- Slide-Over Inspector / Editor Drawer -->
<div id="drawerBackdrop" class="drawer-backdrop" onclick="closeEditor()"></div>
<aside id="drawer" class="drawer" aria-hidden="true">
  <div class="drawer-head">
    <h2 class="drawer-title" id="drawerTitle">新建环境</h2>
    <button class="btn-icon" onclick="closeEditor()" title="关闭 (Esc)">×</button>
  </div>
  <form id="envForm" class="drawer-body" onsubmit="submitEditor(event)">
    <div class="f-sec">
      <div class="f-sec-title">基本信息</div>
      <div class="f-grid">
        <div class="f-row">
          <label class="f-label" for="fName"><span>环境名称</span></label>
          <input id="fName" class="field-input" type="text" required placeholder="例如：工作区 04">
        </div>
        <div class="f-row">
          <label class="f-label" for="fId"><span>环境 ID</span></label>
          <input id="fId" class="field-input mono" type="text" placeholder="留空自动分配">
        </div>
      </div>
      <div class="f-row">
        <label class="f-label"><span>窗口边框标识色</span></label>
        <div id="swatchWrap" class="swatches"></div>
      </div>
      <div class="f-row">
        <label class="f-label" for="fTagInput"><span>环境标签</span><span class="f-label-hint">同步传给 Agent 识别与筛选</span></label>
        <div id="tagBox" class="tag-box" onclick="document.getElementById('fTagInput').focus()">
          <div id="tagChips" style="display:contents"></div>
          <input id="fTagInput" class="tag-inline-input" type="text" maxlength="24" placeholder="输入标签后按回车添加，如 跨境 / 社媒"
            onkeydown="handleTagInputKeydown(event)"
            onblur="commitPendingTagInput()">
        </div>
        <div id="tagSuggest" class="tag-suggest"></div>
        <div class="f-hint">按 Enter 或逗号添加，最多 12 个标签；Agent 发现和申领环境时会携带标签</div>
      </div>
    </div>

    <div class="f-sec">
      <div class="f-sec-title">浏览器指纹</div>
      <div class="f-grid">
        <div class="f-row">
          <label class="f-label" for="fPlatformBtn"><span>操作系统</span></label>
          <input type="hidden" id="fPlatform" value="windows">
          <button type="button" id="fPlatformBtn" class="fp-select-btn" onclick="toggleSelectMenu(event, 'platform')">
            <span class="fp-select-label" id="fPlatformLabel">Windows</span>
            <svg class="fp-chevron" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><polyline points="4,6 8,10 12,6"/></svg>
          </button>
        </div>
        <div class="f-row">
          <label class="f-label" for="fSeed">
            <span>Fingerprint Seed</span>
            <button type="button" class="f-link" onclick="rollSeed()">随机生成</button>
          </label>
          <input id="fSeed" class="field-input mono" type="number" min="1" max="2147483647" required>
        </div>
      </div>
      <div class="f-grid">
        <div class="f-row">
          <label class="f-label" for="fLang"><span>界面语言</span></label>
          <div class="fp-combo" id="comboLang">
            <input id="fLang" class="field-input mono" type="text" autocomplete="off" required placeholder="en-US"
              onfocus="openComboMenu('lang', false)"
              onclick="openComboMenu('lang', false)"
              oninput="openComboMenu('lang', true)">
            <button type="button" class="fp-combo-btn" tabindex="-1" title="选择界面语言" aria-label="选择界面语言" onmousedown="event.preventDefault()" onclick="toggleComboMenu(event, 'lang')">
              <svg class="fp-chevron" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><polyline points="4,6 8,10 12,6"/></svg>
            </button>
          </div>
        </div>
        <div class="f-row">
          <label class="f-label" for="fTz"><span>时区 (IANA)</span></label>
          <div class="fp-combo" id="comboTz">
            <input id="fTz" class="field-input mono" type="text" autocomplete="off" required placeholder="UTC"
              onfocus="openComboMenu('tz', false)"
              onclick="openComboMenu('tz', false)"
              oninput="openComboMenu('tz', true)">
            <button type="button" class="fp-combo-btn" tabindex="-1" title="选择时区" aria-label="选择时区" onmousedown="event.preventDefault()" onclick="toggleComboMenu(event, 'tz')">
              <svg class="fp-chevron" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><polyline points="4,6 8,10 12,6"/></svg>
            </button>
          </div>
        </div>
      </div>
      <div class="f-grid">
        <div class="f-row">
          <label class="f-label" for="fDprBtn"><span>屏幕缩放 (DPR)</span></label>
          <input type="hidden" id="fDpr" value="1">
          <button type="button" id="fDprBtn" class="fp-select-btn" onclick="toggleSelectMenu(event, 'dpr')">
            <span class="fp-select-label" id="fDprLabel">1.0x · 1920×1080</span>
            <svg class="fp-chevron" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><polyline points="4,6 8,10 12,6"/></svg>
          </button>
        </div>
        <div class="f-row">
          <label class="f-label" for="fWinSize"><span>初始窗口尺寸</span></label>
          <div class="fp-combo" id="comboWinSize">
            <input id="fWinSize" class="field-input mono" type="text" autocomplete="off" placeholder="maximized"
              onfocus="openComboMenu('winsize', false)"
              onclick="openComboMenu('winsize', false)"
              oninput="openComboMenu('winsize', true);updateDisplayHint()">
            <button type="button" class="fp-combo-btn" tabindex="-1" title="选择初始窗口尺寸" aria-label="选择初始窗口尺寸" onmousedown="event.preventDefault()" onclick="toggleComboMenu(event, 'winsize')">
              <svg class="fp-chevron" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><polyline points="4,6 8,10 12,6"/></svg>
            </button>
          </div>
        </div>
      </div>
      <div class="f-hint" id="displayHint">原生缩放无 JS 钩子；窗口尺寸填 maximized 或 宽x高（如 1440x900）</div>
      <div class="f-row" style="margin-top:10px">
        <label class="f-label" for="fMediaModeBtn"><span>媒体外设 (摄像头/麦克风)</span></label>
        <input type="hidden" id="fMediaMode" value="fake">
        <button type="button" id="fMediaModeBtn" class="fp-select-btn" onclick="toggleSelectMenu(event, 'media')">
          <span class="fp-select-label" id="fMediaModeLabel">模拟桌面三件套 (推荐)</span>
          <svg class="fp-chevron" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><polyline points="4,6 8,10 12,6"/></svg>
        </button>
      </div>
    </div>

    <div class="f-sec">
      <div class="f-sec-title">网络代理</div>
      <div class="f-row">
        <label class="f-label" for="fProxy"><span>上游代理地址</span><span class="f-label-hint">留空直连</span></label>
        <div class="input-inline">
          <input id="fProxy" class="field-input mono" type="text" oninput="proxyDirty=true" placeholder="ss://... 或 vless:// / vmess:// / trojan:// / hy2:// / socks5://">
          <button type="button" class="btn" id="btnProxyTest" onclick="checkProxy()">检测</button>
        </div>
        <div class="f-hint">支持 http / https / socks4 / socks5 / ss / vless / vmess / trojan / hy2 / tuic</div>
        <div id="proxyFeedback" class="proxy-feedback"></div>
      </div>
    </div>

    <div class="f-sec">
      <div class="f-sec-title">权限与启动</div>
      <div class="toggle-row">
        <div>
          <div class="toggle-row-title">允许 Agent 网关控制</div>
          <div class="toggle-row-sub">开启后可通过受控 CDP 网关发现并连接此环境</div>
        </div>
        <label class="switch">
          <input id="fAgent" type="checkbox">
          <span class="switch-track"></span>
        </label>
      </div>
      <div class="toggle-row">
        <div>
          <div class="toggle-row-title">随容器启动自动运行</div>
          <div class="toggle-row-sub">容器重启后自动在后台拉起该浏览器窗口</div>
        </div>
        <label class="switch">
          <input id="fAutoStart" type="checkbox">
          <span class="switch-track"></span>
        </label>
      </div>
    </div>
  </form>
  <div class="drawer-foot">
    <button type="button" class="btn" onclick="closeEditor()">取消</button>
    <button type="submit" form="envForm" class="btn btn-primary" id="btnSaveEnv">保存</button>
  </div>
</aside>

<div id="toast" class="toast"></div>

<script>
const PLATFORM_OPTIONS = [
  { value: 'windows', label: 'Windows', sub: '桌面端' },
  { value: 'macos', label: 'macOS', sub: 'Apple' },
  { value: 'linux', label: 'Linux', sub: '桌面端' }
];

const DPR_BASE_OPTIONS = [
  { value: '1', sub: '标准桌面 (100%)' },
  { value: '1.25', sub: '笔记本默认 (125%)' },
  { value: '1.5', sub: '高分缩放 (150%)' }
];

const MEDIA_MODE_OPTIONS = [
  { value: 'fake', label: '模拟桌面三件套 (推荐)', sub: '无物理声卡容器下返回标准外设列表，仍需弹窗授权' },
  { value: 'none', label: '禁用媒体外设', sub: '不启用模拟设备并默认拒绝摄像头与麦克风访问' },
  { value: 'real', label: '透传物理外设', sub: '不添加模拟参数，直通容器挂载的真实硬件设备' }
];

const WINSIZE_OPTIONS = [
  { value: 'maximized', sub: '最大化 · 填满桌面' },
  { value: '1440x900', sub: '窗口化 · 16:10 宽屏' },
  { value: '1366x768', sub: '窗口化 · 经典笔记本' },
  { value: '1280x800', sub: '窗口化 · 紧凑 16:10' },
  { value: '1280x720', sub: '窗口化 · 720p' },
  { value: '1600x900', sub: '窗口化 · 大屏窗口' }
];

const LANG_OPTIONS = [
  { value: 'en-US', sub: '英语 · 美国' },
  { value: 'en-GB', sub: '英语 · 英国' },
  { value: 'zh-CN', sub: '简体中文' },
  { value: 'zh-TW', sub: '繁体中文 · 台湾' },
  { value: 'zh-HK', sub: '繁体中文 · 香港' },
  { value: 'ja-JP', sub: '日语 · 日本' },
  { value: 'ko-KR', sub: '韩语 · 韩国' },
  { value: 'de-DE', sub: '德语 · 德国' },
  { value: 'fr-FR', sub: '法语 · 法国' },
  { value: 'es-ES', sub: '西班牙语 · 西班牙' },
  { value: 'pt-BR', sub: '葡萄牙语 · 巴西' },
  { value: 'ru-RU', sub: '俄语 · 俄罗斯' }
];

const TZ_OPTIONS = [
  { value: 'UTC', sub: '协调世界时 · UTC+0' },
  { value: 'America/New_York', sub: '纽约 · UTC-5' },
  { value: 'America/Chicago', sub: '芝加哥 · UTC-6' },
  { value: 'America/Los_Angeles', sub: '洛杉矶 · UTC-8' },
  { value: 'America/Sao_Paulo', sub: '圣保罗 · UTC-3' },
  { value: 'Europe/London', sub: '伦敦 · UTC+0' },
  { value: 'Europe/Madrid', sub: '马德里 · UTC+1' },
  { value: 'Europe/Paris', sub: '巴黎 · UTC+1' },
  { value: 'Europe/Berlin', sub: '柏林 · UTC+1' },
  { value: 'Europe/Amsterdam', sub: '阿姆斯特丹 · UTC+1' },
  { value: 'Asia/Shanghai', sub: '上海 / 北京 · UTC+8' },
  { value: 'Asia/Hong_Kong', sub: '香港 · UTC+8' },
  { value: 'Asia/Taipei', sub: '台北 · UTC+8' },
  { value: 'Asia/Singapore', sub: '新加坡 · UTC+8' },
  { value: 'Asia/Tokyo', sub: '东京 · UTC+9' },
  { value: 'Asia/Seoul', sub: '首尔 · UTC+9' },
  { value: 'Australia/Sydney', sub: '悉尼 · UTC+10' }
];

let popState = { kind: null, items: [], hlIdx: -1 };
let routeOptions = [];

const SWATCH_FALLBACK = [
  { key: 'blue', hex: '#2563EB', label: '蓝' },
  { key: 'emerald', hex: '#059669', label: '绿' },
  { key: 'amber', hex: '#D97706', label: '琥珀' },
  { key: 'violet', hex: '#7C3AED', label: '紫' },
  { key: 'rose', hex: '#E11D48', label: '玫红' },
  { key: 'cyan', hex: '#0891B2', label: '青' },
  { key: 'indigo', hex: '#4F46E5', label: '靛蓝' },
  { key: 'teal', hex: '#0D9488', label: '松石' }
];

const ENDPOINTS = [
  { m: 'GET', p: '/profiles', d: '列出所有已授权环境（含 tags 标签、可用态、活动标签页摘要、租约与挂起状态，支持 ?tag= 筛选）' },
  { m: 'POST', p: '/profiles/claim', d: '池化原子申领空闲已授权环境（支持按 tags 标签筛选）并返回租约 Capability URL' },
  { m: 'GET', p: '/profiles/<env_id>', d: '查询单个已授权环境详情、标签、视口尺寸及打开的标签页列表 tabs[]' },
  { m: 'POST', p: '/profiles/<env_id>/claim', d: '指定环境申领独占或只读巡检租约（另有 /renew、/release）' },
  { m: 'CDP', p: '/l/<lease_id>/p/<env_id>/json/version', d: '绑定租约直连指定环境 CDP（防并发互踩，支持只读巡检沙箱）' },
  { m: 'CDP', p: '/p/<env_id>/json/version', d: '按环境 ID 独立直连 CDP（单客户端兼容，空闲态自动放行）' },
  { m: 'POST', p: '/profiles/<env_id>/handoff', d: '挂起当前环境转人工协同处理（自动置顶红框提醒并冻结 CDP）' },
  { m: 'GET', p: '/profiles/<env_id>/wait-resume', d: '长轮询等待人工在管理员 Web 控制台完成接管恢复（resume 仅限管理员控制台触发）' },
  { m: 'POST', p: '/profiles/<env_id>/start', d: '启动指定已授权环境（另有 /stop、/restart、/focus、/activate）' }
];

let state = {
  profiles: [],
  palette: SWATCH_FALLBACK,
  agent_active_id: null,
  public_gateway_url: '',
  desktop_screen: { width: 1920, height: 1080, taskbar_height: 40 }
};
let curView = 'envs';
let statusFilter = 'all';
let tagFilters = [];
let tagMatchMode = 'and';
let editingId = null;
let editingTags = [];
let proxyDirty = false;
let pickedColor = 'blue';
let menuTargetId = null;
let csrfToken = '';
let isAuthed = false;
let pollTimer = null;

function esc(v) {
  return String(v == null ? '' : v)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

let toastTimer = null;
function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('show'), 2400);
}

function syncPageTitle() {
  if (!isAuthed) {
    document.title = '登录 · 指纹控制台';
    return;
  }
  document.title = (curView === 'api') ? '指纹控制台 · 网关接口' : '指纹控制台';
}

function toggleLoginPw() {
  const inp = document.getElementById('loginPwInput');
  const btn = document.getElementById('btnTogglePw');
  if (!inp || !btn) return;
  const show = inp.type === 'password';
  inp.type = show ? 'text' : 'password';
  btn.title = show ? '隐藏密码' : '显示密码';
  btn.setAttribute('aria-label', btn.title);
  btn.innerHTML = show
    ? '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><path d="M2 2l12 12"/><path d="M6.4 6.5a2 2 0 0 0 2.8 2.8"/><path d="M4.2 4.6C2.6 5.6 1.5 8 1.5 8s2.4 4 6.5 4c1.3 0 2.4-.4 3.4-1"/><path d="M9.9 4.3A7 7 0 0 1 14.5 8s-.9 1.6-2.4 2.7"/></svg>'
    : '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><path d="M1.5 8s2.4-4 6.5-4 6.5 4 6.5 4-2.4 4-6.5 4-6.5-4-6.5-4z"/><circle cx="8" cy="8" r="1.8"/></svg>';
}

function enterLoginView(errMsg = '') {
  isAuthed = false;
  csrfToken = '';
  state.profiles = [];
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
  closeRowMenu();
  closeEditor();
  document.getElementById('tbody').innerHTML = '';
  document.getElementById('appShell').style.display = 'none';
  document.getElementById('loginGate').style.display = 'flex';
  document.getElementById('loginErr').textContent = errMsg || '';
  const hasNext = Boolean(getSafeNextUrl());
  const btn = document.getElementById('btnLoginSubmit');
  if (btn) btn.textContent = hasNext ? '登录并进入远程桌面' : '登录控制台';
  syncPageTitle();
  setTimeout(() => {
    const inp = document.getElementById('loginPwInput');
    if (inp) inp.focus();
  }, 40);
}

function enterAppShell(newCsrf) {
  isAuthed = true;
  if (newCsrf) csrfToken = newCsrf;
  document.getElementById('loginErr').textContent = '';
  document.getElementById('loginGate').style.display = 'none';
  document.getElementById('appShell').style.display = 'flex';
  syncPageTitle();
  if (!pollTimer) {
    pollTimer = setInterval(() => {
      if (isAuthed && !editingId && !menuTargetId) loadProfiles();
    }, 4000);
  }
}

async function api(path, opts = {}) {
  const clean = path.replace(/^\//, '');
  const method = String(opts.method || 'GET').toUpperCase();
  const headers = Object.assign({ 'Content-Type': 'application/json' }, opts.headers || {});
  if (csrfToken && (method === 'POST' || method === 'PATCH' || method === 'PUT' || method === 'DELETE')) {
    headers['X-CSRF-Token'] = csrfToken;
  }
  const res = await fetch('./' + clean, Object.assign({ credentials: 'same-origin' }, opts, { method, headers }));
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && clean !== 'api/auth/login') {
    enterLoginView('登录会话已失效，请重新登录');
    throw new Error(data.error || '请先登录');
  }
  if (!res.ok) throw new Error(data.error || ('请求失败 (' + res.status + ')'));
  return data;
}

function getSafeNextUrl() {
  try {
    const params = new URLSearchParams(window.location.search || '');
    const raw = (params.get('next') || '').trim();
    if (!raw || raw.length > 1024) return null;
    if (!raw.startsWith('/') || raw.startsWith('//')) return null;
    if (raw.includes('\\') || /[\x00-\x1f\x7f]/.test(raw)) return null;
    const lower = raw.toLowerCase();
    if (lower.includes('%0d') || lower.includes('%0a') || lower.includes('%5c')) return null;
    const parsed = new URL(raw, window.location.origin);
    if (parsed.origin !== window.location.origin) return null;
    const p = parsed.pathname || '/';
    if (p === '/panel' || p.startsWith('/panel/')) return null;
    if (p === window.location.pathname && !parsed.search && !parsed.hash) return null;
    return parsed.pathname + parsed.search + parsed.hash;
  } catch (_) {
    return null;
  }
}

async function submitLogin(ev) {
  ev.preventDefault();
  const pwInput = document.getElementById('loginPwInput');
  const errEl = document.getElementById('loginErr');
  const btn = document.getElementById('btnLoginSubmit');
  const pw = pwInput.value;
  if (!pw) return;
  const nextUrl = getSafeNextUrl();
  const prevLabel = btn.textContent;
  btn.disabled = true;
  btn.textContent = nextUrl ? '正在进入远程桌面…' : '正在验证…';
  errEl.textContent = '';
  let navigating = false;
  try {
    const r = await api('api/auth/login', {
      method: 'POST',
      body: JSON.stringify({ password: pw })
    });
    pwInput.value = '';
    if (nextUrl) {
      navigating = true;
      window.location.replace(nextUrl);
      return;
    }
    enterAppShell(r.csrf_token || '');
    await loadProfiles();
  } catch (e) {
    errEl.textContent = e.message || '管理员登录失败';
  } finally {
    if (!navigating) {
      btn.disabled = false;
      btn.textContent = prevLabel;
    }
  }
}

async function doLogout() {
  try {
    await api('api/auth/logout', { method: 'POST', body: '{}' });
  } catch (_) {}
  enterLoginView('');
  toast('已安全退出');
}

function applyProfilesPayload(data) {
  if (!data || typeof data !== 'object') return;
  state.profiles = data.profiles || [];
  if (Array.isArray(data.palette) && data.palette.length) state.palette = data.palette;
  if (data.desktop_screen && data.desktop_screen.width && data.desktop_screen.height) {
    state.desktop_screen = data.desktop_screen;
  }
  state.agent_active_id = data.agent_active_id || null;
  if (data.public_gateway_url) state.public_gateway_url = data.public_gateway_url;
  render();
}

const FP_BOOT = __FP_BOOT_JSON__;

async function bootstrapAuth() {
  if (FP_BOOT && FP_BOOT.authenticated === true) {
    const nextUrl = getSafeNextUrl();
    if (nextUrl) {
      window.location.replace(nextUrl);
      return;
    }
    enterAppShell(FP_BOOT.csrf_token || '');
    if (FP_BOOT.initial_data) {
      applyProfilesPayload(FP_BOOT.initial_data);
    } else {
      await loadProfiles();
    }
    return;
  }
  if (FP_BOOT && FP_BOOT.authenticated === false) {
    enterLoginView('');
    return;
  }
  try {
    const res = await fetch('./api/auth/session', {
      method: 'GET',
      credentials: 'same-origin',
      headers: { 'Accept': 'application/json' }
    });
    if (res.ok) {
      const data = await res.json().catch(() => ({}));
      if (data && data.authenticated) {
        const nextUrl = getSafeNextUrl();
        if (nextUrl) {
          window.location.replace(nextUrl);
          return;
        }
        enterAppShell(data.csrf_token || '');
        await loadProfiles();
        return;
      }
    }
  } catch (_) {}
  enterLoginView('');
}

async function loadProfiles(manual = false) {
  try {
    const data = await api('api/profiles', { method: 'GET', headers: {} });
    applyProfilesPayload(data);
    if (manual) toast('列表已刷新');
  } catch (e) {
    toast(e.message);
  }
}

function switchView(v) {
  curView = (v === 'api') ? 'api' : 'envs';
  document.querySelectorAll('.nav-item[data-view]').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.view === curView);
  });
  const isApi = (curView === 'api');
  document.getElementById('tableView').style.display = isApi ? 'none' : 'block';
  document.getElementById('filterBar').style.display = isApi ? 'none' : 'flex';
  document.getElementById('apiView').classList.toggle('active', isApi);
  document.getElementById('searchBoxWrap').style.display = isApi ? 'none' : 'inline-flex';
  syncPageTitle();
  render();
}

function setStatusFilter(f) {
  statusFilter = (f === 'running' || f === 'agent') ? f : 'all';
  document.querySelectorAll('.seg-tab[data-status]').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.status === statusFilter);
  });
  render();
}

function toggleTagFilter(tag) {
  const clean = String(tag || '').trim();
  if (!clean) {
    tagFilters = [];
    tagMatchMode = 'and';
  } else {
    const low = clean.toLowerCase();
    const idx = tagFilters.findIndex(t => t.toLowerCase() === low);
    if (idx >= 0) {
      tagFilters.splice(idx, 1);
    } else {
      tagFilters.push(clean);
    }
  }
  render();
}

function toggleTagMatchMode() {
  tagMatchMode = (tagMatchMode === 'or') ? 'and' : 'or';
  render();
}

function clearAllFilters() {
  statusFilter = 'all';
  tagFilters = [];
  tagMatchMode = 'and';
  const qi = document.getElementById('qInput');
  if (qi) qi.value = '';
  document.querySelectorAll('.seg-tab[data-status]').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.status === 'all');
  });
  render();
}

function collectAllTags(profiles) {
  const counts = new Map();
  const labels = new Map();
  (profiles || []).forEach(p => {
    (Array.isArray(p.tags) ? p.tags : []).forEach(t => {
      const clean = String(t || '').trim();
      if (!clean) return;
      const k = clean.toLowerCase();
      if (!labels.has(k)) labels.set(k, clean);
      counts.set(k, (counts.get(k) || 0) + 1);
    });
  });
  return Array.from(labels.entries()).map(([k, label]) => ({
    key: k,
    label,
    count: counts.get(k) || 0
  }));
}

function platLabel(p) {
  if (p === 'windows') return 'Windows';
  if (p === 'macos') return 'macOS';
  if (p === 'linux') return 'Linux';
  return p || '-';
}

function render() {
  const all = state.profiles;
  const runCnt = all.filter(p => p.running).length;
  const authList = all.filter(p => p.agent_enabled);

  const sbAll = document.getElementById('sbCntAll');
  if (sbAll) sbAll.textContent = all.length;
  document.getElementById('cntAll').textContent = all.length;
  document.getElementById('cntRun').textContent = runCnt;
  document.getElementById('cntAgent').textContent = authList.length;
  document.getElementById('sbDefaultRoute').textContent = state.agent_active_id || '未设置';

  if (curView === 'api') {
    document.getElementById('viewTitle').textContent = '网关接口';
    document.getElementById('viewMeta').textContent = '受控 CDP 协议兼容层';
    renderApiView(authList);
    return;
  }

  document.getElementById('viewTitle').textContent = '浏览环境';

  // Render dynamic multi-select tag filter pills in right-pane filter bar
  const allTagItems = collectAllTags(all);
  const validTagKeys = new Set(allTagItems.map(it => it.key));
  tagFilters = tagFilters.filter(t => validTagKeys.has(t.toLowerCase()));
  const activeTagSet = new Set(tagFilters.map(t => t.toLowerCase()));
  const tagStrip = document.getElementById('tagFilterStrip');
  if (tagStrip) {
    if (!allTagItems.length) {
      tagStrip.innerHTML = '';
    } else {
      const modeBtn = (tagFilters.length >= 2)
        ? '<button type="button" class="tag-mode-btn" onclick="toggleTagMatchMode()" ' +
          'title="点击切换多选匹配方式：全部满足（交集） / 任一满足（并集）">' +
          (tagMatchMode === 'or' ? '任一满足' : '全部满足') + '</button>'
        : '';
      const pills = allTagItems.map(it => {
        const isAct = activeTagSet.has(it.key);
        return (
          '<button type="button" class="tag-filter-btn' + (isAct ? ' active' : '') + '" ' +
          'aria-pressed="' + (isAct ? 'true' : 'false') + '" ' +
          'data-tag="' + esc(it.label) + '" ' +
          'onclick="toggleTagFilter(this.dataset.tag)">' +
            '<span>#' + esc(it.label) + '</span>' +
            '<span class="tag-filter-cnt">' + it.count + '</span>' +
          '</button>'
        );
      }).join('');
      const clrBtn = tagFilters.length
        ? '<button type="button" class="tag-clear-btn" onclick="toggleTagFilter(\'\')">' +
          (tagFilters.length > 1 ? ('清除 (' + tagFilters.length + ')') : '清除') + '</button>'
        : '';
      tagStrip.innerHTML = '<span class="tag-filter-lbl">标签</span>' + modeBtn + pills + clrBtn;
    }
  }

  const q = (document.getElementById('qInput').value || '').trim().toLowerCase();
  const rows = all.filter(p => {
    if (statusFilter === 'running' && !p.running) return false;
    if (statusFilter === 'agent' && !p.agent_enabled) return false;
    const pTags = Array.isArray(p.tags) ? p.tags : [];
    if (activeTagSet.size) {
      const pTagSet = new Set(pTags.map(t => String(t).toLowerCase()));
      if (tagMatchMode === 'or') {
        let hit = false;
        for (const k of activeTagSet) {
          if (pTagSet.has(k)) { hit = true; break; }
        }
        if (!hit) return false;
      } else {
        for (const k of activeTagSet) {
          if (!pTagSet.has(k)) return false;
        }
      }
    }
    if (!q) return true;
    const hay = [p.id, p.name, pTags.join(' '), p.platform, p.lang, p.timezone, p.proxy_masked].join(' ').toLowerCase();
    return hay.includes(q);
  });

  const hasFilter = Boolean(statusFilter !== 'all' || tagFilters.length || q);
  const metaParts = [all.length + ' 个环境', runCnt + ' 个运行中'];
  if (hasFilter) {
    metaParts.push('当前显示 ' + rows.length + ' 个');
  }
  document.getElementById('viewMeta').textContent = metaParts.join(' · ');

  const tbody = document.getElementById('tbody');
  if (!rows.length) {
    const resetHtml = hasFilter
      ? ' <button type="button" class="btn btn-sm" style="margin-left:8px" onclick="clearAllFilters()">清空筛选</button>'
      : '';
    tbody.innerHTML = '<tr class="empty-row"><td colspan="6">没有符合当前筛选条件的浏览器环境' + resetHtml + '</td></tr>';
    return;
  }

  tbody.innerHTML = rows.map(p => {
    const pTags = Array.isArray(p.tags) ? p.tags : [];
    const rowTagHtml = pTags.length
      ? '<span class="row-tags">' + pTags.map(t => {
          const isAct = activeTagSet.has(String(t).toLowerCase());
          return '<button type="button" class="row-tag' + (isAct ? ' active' : '') + '" data-tag="' + esc(t) + '" onclick="event.stopPropagation();toggleTagFilter(this.dataset.tag)" title="点击添加/取消标签 #' + esc(t) + ' 筛选（支持多选）">#' + esc(t) + '</button>';
        }).join('') + '</span>'
      : '';

    const tags = [];
    if (p.protected) tags.push('<span class="tag-plain">主目录</span>');
    if (p.auto_start) tags.push('<span class="tag-plain">自启</span>');
    if (p.proxy_apply_status === 'relay_error') {
      tags.push('<span class="tag-plain tag-danger" title="' + esc(p.proxy_error || '代理中继进程异常退出') + '">代理进程异常</span>');
    } else if (p.needs_restart || p.proxy_apply_status === 'pending_restart') {
      tags.push('<span class="tag-plain tag-warn">配置待重启生效</span>');
    }
    if (p.handoff && p.handoff.state === 'pending') {
      const hLbl = p.handoff.reason_label ? ('待人工 · ' + p.handoff.reason_label) : '待人工处理';
      tags.push('<span class="tag-plain tag-danger" title="' + esc(p.handoff.message || hLbl) + '">' + esc(hLbl) + '</span>');
    } else if (p.availability === 'leased' && p.lease) {
      tags.push('<span class="tag-plain tag-lease" title="独占租约: ' + esc(p.lease.owner) + '">AI · ' + esc(p.lease.owner) + '</span>');
    } else if (p.availability === 'verifying') {
      tags.push('<span class="tag-plain tag-lease">巡检中</span>');
    } else if (p.availability === 'busy_implicit') {
      tags.push('<span class="tag-plain tag-lease" title="单客户端无租约直连活跃会话">AI · 直连</span>');
    }

    const statusHtml = p.running
      ? '<span class="status-wrap"><span class="dot dot-on"></span><span class="st-on">运行中</span><span class="st-tabs mono">' + (p.tabs_count || 0) + ' 页</span></span>'
      : '<span class="status-wrap"><span class="dot dot-off"></span><span class="st-off">已停止</span></span>';

    let proxyHtml = '<div class="cell-secondary" style="margin-top:0">本机直连</div>';
    if (p.proxy_apply_status === 'relay_error') {
      const dispPx = p.applied_proxy_masked || p.proxy_masked || '本地中继';
      proxyHtml = '<div class="cell-primary mono" title="' + esc(dispPx) + '">' + esc(dispPx) + '</div><div class="cell-secondary" style="color:var(--danger)">代理进程异常</div>';
    } else if (p.proxy_apply_status === 'pending_restart') {
      if (p.has_proxy) {
        proxyHtml = '<div class="cell-primary mono" title="' + esc(p.proxy_masked) + '">' + esc(p.proxy_masked) + '</div><div class="cell-secondary" style="color:var(--amber)">配置待重启生效</div>';
      } else {
        proxyHtml = '<div class="cell-primary">待切回本机直连</div><div class="cell-secondary" style="color:var(--amber)">原代理维持中 · 待重启生效</div>';
      }
    } else if (p.proxy_apply_status === 'applied') {
      proxyHtml = '<div class="cell-primary mono" title="' + esc(p.proxy_masked) + '">' + esc(p.proxy_masked) + '</div><div class="cell-secondary" style="color:#047857">代理已生效</div>';
    } else if (p.has_proxy) {
      proxyHtml = '<div class="cell-primary mono" title="' + esc(p.proxy_masked) + '">' + esc(p.proxy_masked) + '</div><div class="cell-secondary">已配置 · 启动后生效</div>';
    }

    const isDef = p.agent_enabled && (p.id === state.agent_active_id);
    const permHtml =
      '<div class="perm-wrap">' +
        '<label class="switch" title="切换 Agent 控制权限">' +
          '<input type="checkbox" ' + (p.agent_enabled ? 'checked' : '') + ' onchange="togglePerm(\'' + esc(p.id) + '\', this.checked)">' +
          '<span class="switch-track"></span>' +
        '</label>' +
        (isDef ? '<span class="tag-plain">默认</span>' : '') +
      '</div>';

    const resumeBtn = (p.handoff && p.handoff.state === 'pending')
      ? '<button class="btn btn-sm btn-primary" onclick="doAct(\'' + esc(p.id) + '\', \'resume\')">完成接管</button>'
      : '';
    const actBtns = resumeBtn + (p.running
      ? '<button class="btn btn-sm" onclick="doAct(\'' + esc(p.id) + '\', \'focus\')">置顶</button>' +
        '<button class="btn btn-sm btn-danger-hover" onclick="doAct(\'' + esc(p.id) + '\', \'stop\')">停止</button>'
      : '<button class="btn btn-sm" onclick="doAct(\'' + esc(p.id) + '\', \'start\')">启动</button>');

    const dispMetaParts = [];
    if (p.dpr && Math.abs(Number(p.dpr) - 1) > 0.001) dispMetaParts.push(String(p.dpr) + 'x');
    if (p.window_size && p.window_size !== 'maximized') {
      const effWs = p.effective_window_size || p.window_size;
      dispMetaParts.push(p.window_clamped ? (effWs + ' (已适配)') : effWs);
    }
    if (p.media_device_mode && p.media_device_mode !== 'fake') {
      dispMetaParts.push(p.media_device_mode === 'none' ? '禁外设' : '真外设');
    }
    const dispMetaSuffix = dispMetaParts.length ? (' · ' + dispMetaParts.join(' · ')) : '';

    return (
      '<tr>' +
        '<td>' +
          '<div class="env-cell">' +
            '<span class="color-bar" style="background:' + esc(p.color_hex || '#2563EB') + '"></span>' +
            '<div class="env-main">' +
              '<div class="env-title-row">' +
                '<button type="button" class="env-name-btn" onclick="openEditor(\'' + esc(p.id) + '\')">' + esc(p.name) + '</button>' +
                tags.join('') +
              '</div>' +
              '<div class="env-sub-row"><span class="env-id-txt mono">' + esc(p.id) + '</span>' + rowTagHtml + '</div>' +
            '</div>' +
          '</div>' +
        '</td>' +
        '<td>' + statusHtml + '</td>' +
        '<td>' +
          '<div class="cell-primary">' + esc(platLabel(p.platform)) + ' · <span class="mono">' + esc(p.lang) + esc(dispMetaSuffix) + '</span></div>' +
          '<div class="cell-secondary mono">' + esc(p.seed) + ' · ' + esc(p.timezone) + '</div>' +
        '</td>' +
        '<td>' + proxyHtml + '</td>' +
        '<td>' + permHtml + '</td>' +
        '<td>' +
          '<div class="row-actions">' +
            actBtns +
            '<button type="button" class="btn-icon" onclick="openRowMenu(event, \'' + esc(p.id) + '\')" title="更多操作">···</button>' +
          '</div>' +
        '</td>' +
      '</tr>'
    );
  }).join('');
}

function renderApiView(authList) {
  document.getElementById('apiAuthCnt').textContent = authList.length + ' / ' + state.profiles.length;
  document.getElementById('apiDefTarget').textContent = state.agent_active_id || '无';
  if (state.public_gateway_url) document.getElementById('apiPubUrl').textContent = state.public_gateway_url;

  const sel = document.getElementById('defRouteSelect');
  const btn = document.getElementById('defRouteBtn');
  const lbl = document.getElementById('defRouteLabel');
  if (!authList.length) {
    routeOptions = [];
    sel.value = '';
    btn.disabled = true;
    lbl.textContent = '当前无已授权环境';
  } else {
    routeOptions = authList.map(p => ({
      value: p.id,
      label: p.name + ' (' + p.id + ')',
      sub: p.running ? '运行中' : '已停止'
    }));
    btn.disabled = false;
    const picked = authList.find(p => p.id === state.agent_active_id) || authList[0];
    setDefRouteValue(picked.id);
  }

  document.getElementById('epTbody').innerHTML = ENDPOINTS.map(ep =>
    '<tr>' +
      '<td><span class="mth">' + esc(ep.m) + '</span></td>' +
      '<td class="mono">' + esc(ep.p) + '</td>' +
      '<td style="color:var(--fg-2)">' + esc(ep.d) + '</td>' +
      '<td style="text-align:right"><button class="btn btn-sm" onclick="copyText(\'' + esc(ep.p) + '\')">复制</button></td>' +
    '</tr>'
  ).join('');
}

async function copyText(txt) {
  try {
    await navigator.clipboard.writeText(txt);
    toast('已复制: ' + txt);
  } catch (_) {
    toast(txt);
  }
}

async function saveDefaultRoute() {
  const val = document.getElementById('defRouteSelect').value;
  if (!val) return;
  await doAct(val, 'activate');
}

async function togglePerm(id, enabled) {
  try {
    await api('api/profiles/' + encodeURIComponent(id), {
      method: 'PATCH',
      body: JSON.stringify({ agent_enabled: enabled })
    });
    toast(enabled ? ('已开启 ' + id + ' 的 Agent 权限') : ('已关闭 ' + id + ' 的 Agent 权限'));
    await loadProfiles();
  } catch (e) {
    toast(e.message);
    await loadProfiles();
  }
}

async function doAct(id, action) {
  closeRowMenu();
  const tips = {
    start: '正在启动 ' + id + '...',
    stop: '正在停止 ' + id + '...',
    restart: '正在重启 ' + id + '...',
    focus: '已置顶 ' + id + ' 窗口',
    activate: '已将 ' + id + ' 设为默认路由',
    resume: '已完成接管并恢复 ' + id,
    'force-release': '已释放 ' + id + ' 的租约锁',
    'open-check': '已在 ' + id + ' 中打开自检页'
  };
  try {
    if (tips[action]) toast(tips[action]);
    await api('api/profiles/' + encodeURIComponent(id) + '/' + action, { method: 'POST', body: '{}' });
    await loadProfiles();
  } catch (e) {
    toast(e.message);
  }
}

async function removeEnv(id) {
  closeRowMenu();
  const p = state.profiles.find(x => x.id === id);
  if (!p) return;
  if (!confirm('确认永久删除环境“' + p.name + ' (' + id + ')”及其独立缓存与 Cookie 目录？')) return;
  try {
    await api('api/profiles/' + encodeURIComponent(id), { method: 'DELETE' });
    toast('已删除 ' + id);
    await loadProfiles();
  } catch (e) {
    toast(e.message);
  }
}

/* Context Menu */
function openRowMenu(ev, id) {
  ev.stopPropagation();
  const p = state.profiles.find(x => x.id === id);
  if (!p) return;
  menuTargetId = id;
  const menu = document.getElementById('ctxMenu');

  const items = [];
  items.push('<button class="ctx-item" onclick="closeRowMenu();openEditor(\'' + esc(id) + '\')"><span>编辑配置</span></button>');
  items.push('<button class="ctx-item" onclick="doAct(\'' + esc(id) + '\', \'open-check\')"><span>打开指纹自检页</span></button>');
  if (p.handoff && p.handoff.state === 'pending') {
    items.push('<button class="ctx-item" onclick="doAct(\'' + esc(id) + '\', \'resume\')"><span>完成人工接管</span></button>');
  }
  if (p.lease || p.availability === 'verifying' || p.availability === 'busy_implicit') {
    items.push('<button class="ctx-item" onclick="doAct(\'' + esc(id) + '\', \'force-release\')"><span>强制释放租约</span></button>');
  }
  if (p.running) {
    items.push('<button class="ctx-item" onclick="doAct(\'' + esc(id) + '\', \'restart\')"><span>重启浏览器进程</span></button>');
  }
  if (p.agent_enabled && p.id !== state.agent_active_id) {
    items.push('<button class="ctx-item" onclick="doAct(\'' + esc(id) + '\', \'activate\')"><span>设为默认网关路由</span></button>');
  }
  if (!p.protected) {
    items.push('<div class="ctx-sep"></div>');
    items.push('<button class="ctx-item danger" onclick="removeEnv(\'' + esc(id) + '\')"><span>删除环境</span></button>');
  }
  menu.innerHTML = items.join('');
  menu.classList.add('open');

  const rect = ev.currentTarget.getBoundingClientRect();
  const mw = 172;
  const mh = menu.offsetHeight || 150;
  let left = rect.right - mw;
  let top = rect.bottom + 4;
  if (left < 8) left = 8;
  if (top + mh > window.innerHeight - 8) top = rect.top - mh - 4;
  menu.style.left = left + 'px';
  menu.style.top = top + 'px';
}

function closeRowMenu() {
  document.getElementById('ctxMenu').classList.remove('open');
  menuTargetId = null;
}

/* Custom Select & Searchable Combobox Popover */
const CHK_SVG = '<svg class="fp-pop-chk" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polyline points="3.5,8.5 6.5,11.5 12.5,4.8"/></svg>';

function setPlatformValue(val) {
  const clean = PLATFORM_OPTIONS.some(o => o.value === val) ? val : 'windows';
  document.getElementById('fPlatform').value = clean;
  const opt = PLATFORM_OPTIONS.find(o => o.value === clean);
  document.getElementById('fPlatformLabel').textContent = opt ? opt.label : clean;
}

function getDprOptions() {
  const ds = state.desktop_screen || { width: 1920, height: 1080, taskbar_height: 40 };
  const bw = Number(ds.width) || 1920;
  const bh = Number(ds.height) || 1080;
  return DPR_BASE_OPTIONS.map(o => {
    const d = Number(o.value);
    const sw = Math.round(bw / d);
    const sh = Math.round(bh / d);
    return { value: o.value, label: Number(d).toFixed(d === 1 ? 1 : (d === 1.5 ? 1 : 2)) + 'x · ' + sw + '×' + sh, sub: o.sub };
  });
}

function updateDisplayHint() {
  const hint = document.getElementById('displayHint');
  if (!hint) return;
  const ds = state.desktop_screen || { width: 1920, height: 1080, taskbar_height: 40 };
  const bw = Number(ds.width) || 1920;
  const bh = Number(ds.height) || 1080;
  const tbh = Number(ds.taskbar_height != null ? ds.taskbar_height : 40);
  const dpr = Number(document.getElementById('fDpr').value || '1') || 1;
  const scrW = Math.round(bw / dpr);
  const scrH = Math.round(bh / dpr);
  const workW = Math.round(bw / dpr);
  const workH = Math.round(Math.max(480, bh - tbh) / dpr);
  const rawWs = (document.getElementById('fWinSize').value || '').trim().toLowerCase();
  const m = rawWs.match(/^(\d{3,4})\s*[x,*]\s*(\d{3,4})$/);
  if (m) {
    const rw = Number(m[1]), rh = Number(m[2]);
    const ew = Math.min(rw, workW), eh = Math.min(rh, workH);
    if (ew !== rw || eh !== rh) {
      hint.textContent = '屏幕 ' + scrW + '×' + scrH + ' (可用 ' + workW + '×' + workH + ')：请求窗口 ' + rw + '×' + rh + ' 超出可用区，实际将以 ' + ew + '×' + eh + ' 启动';
      hint.style.color = 'var(--amber)';
      return;
    }
    hint.textContent = '屏幕 ' + scrW + '×' + scrH + ' (可用 ' + workW + '×' + workH + ') · 实际窗口 ' + ew + '×' + eh + '（原生缩放，0 JS 钩子）';
    hint.style.color = '';
    return;
  }
  hint.textContent = '屏幕 ' + scrW + '×' + scrH + ' (可用 ' + workW + '×' + workH + ') · 最大化满屏启动（原生缩放，0 JS 钩子）';
  hint.style.color = '';
}

function setDprValue(val) {
  const num = Number(val);
  const opts = getDprOptions();
  const opt = opts.find(o => Math.abs(Number(o.value) - num) < 0.001) || opts[0];
  document.getElementById('fDpr').value = opt.value;
  document.getElementById('fDprLabel').textContent = opt.label;
  updateDisplayHint();
}

function setMediaModeValue(val) {
  const opt = MEDIA_MODE_OPTIONS.find(o => o.value === val) || MEDIA_MODE_OPTIONS[0];
  document.getElementById('fMediaMode').value = opt.value;
  document.getElementById('fMediaModeLabel').textContent = opt.label;
}

function setDefRouteValue(val) {
  const opt = routeOptions.find(o => o.value === val) || routeOptions[0];
  document.getElementById('defRouteSelect').value = opt ? opt.value : '';
  document.getElementById('defRouteLabel').textContent = opt ? opt.label : '当前无已授权环境';
}

function getPopAnchor(kind) {
  if (kind === 'lang') return document.getElementById('comboLang');
  if (kind === 'tz') return document.getElementById('comboTz');
  if (kind === 'winsize') return document.getElementById('comboWinSize');
  if (kind === 'platform') return document.getElementById('fPlatformBtn');
  if (kind === 'dpr') return document.getElementById('fDprBtn');
  if (kind === 'media') return document.getElementById('fMediaModeBtn');
  if (kind === 'route') return document.getElementById('defRouteBtn');
  return null;
}

function closePopMenu() {
  const menu = document.getElementById('fpPopMenu');
  if (menu) menu.classList.remove('open');
  ['comboLang', 'comboTz', 'comboWinSize', 'fPlatformBtn', 'fDprBtn', 'fMediaModeBtn', 'defRouteBtn'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.classList.remove('open');
  });
  popState = { kind: null, items: [], hlIdx: -1 };
}

function positionPopMenu(anchor, minW, alignRight) {
  const menu = document.getElementById('fpPopMenu');
  const rect = anchor.getBoundingClientRect();
  const w = Math.min(Math.max(rect.width, minW || 0), window.innerWidth - 16);
  menu.style.width = w + 'px';
  menu.classList.add('open');

  const mh = Math.min(menu.offsetHeight || 240, 244);
  const spaceBelow = window.innerHeight - rect.bottom - 10;
  const spaceAbove = rect.top - 10;
  let top = (spaceBelow >= mh || spaceBelow >= spaceAbove)
    ? (rect.bottom + 5)
    : Math.max(8, rect.top - mh - 5);
  let left = alignRight ? (rect.right - w) : rect.left;
  if (left + w > window.innerWidth - 8) left = window.innerWidth - w - 8;
  if (left < 8) left = 8;
  menu.style.left = left + 'px';
  menu.style.top = top + 'px';
}

function renderPopMenu(kind, items, currentVal, monoVal, minW, alignRight) {
  const anchor = getPopAnchor(kind);
  if (!anchor) return;
  closeRowMenu();
  ['comboLang', 'comboTz', 'comboWinSize', 'fPlatformBtn', 'fDprBtn', 'fMediaModeBtn', 'defRouteBtn'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.classList.toggle('open', el === anchor);
  });

  const curLower = String(currentVal || '').trim().toLowerCase();
  let selIdx = items.findIndex(it => String(it.value).toLowerCase() === curLower);
  popState = { kind, items, hlIdx: selIdx >= 0 ? selIdx : (items.length ? 0 : -1) };

  const menu = document.getElementById('fpPopMenu');
  if (!items.length) {
    menu.innerHTML = '<div class="fp-pop-empty">无匹配预设，可直接输入自定义值</div>';
  } else {
    menu.innerHTML = '<div class="fp-pop-list">' + items.map((it, idx) => {
      const isSel = String(it.value).toLowerCase() === curLower;
      const cls = 'fp-pop-item' + (isSel ? ' selected' : '') + (idx === popState.hlIdx ? ' hl' : '');
      const valText = it.label || it.value;
      return (
        '<button type="button" class="' + cls + '" data-idx="' + idx + '" ' +
        'onmousedown="event.preventDefault()" ' +
        'onmouseenter="setPopHighlight(' + idx + ')" ' +
        'onclick="selectPopItem(' + idx + ')">' +
          '<span class="fp-pop-main">' +
            '<span class="fp-pop-val' + (monoVal ? ' mono' : '') + '">' + esc(valText) + '</span>' +
            (it.sub ? '<span class="fp-pop-sub">' + esc(it.sub) + '</span>' : '') +
          '</span>' +
          CHK_SVG +
        '</button>'
      );
    }).join('') + '</div>';
  }

  positionPopMenu(anchor, minW, alignRight);
  if (selIdx >= 0) {
    const selBtn = menu.querySelector('.fp-pop-item[data-idx="' + selIdx + '"]');
    if (selBtn) selBtn.scrollIntoView({ block: 'nearest' });
  }
}

function setPopHighlight(idx) {
  popState.hlIdx = idx;
  const menu = document.getElementById('fpPopMenu');
  if (!menu) return;
  menu.querySelectorAll('.fp-pop-item').forEach((el, i) => {
    el.classList.toggle('hl', i === idx);
  });
}

function selectPopItem(idx) {
  const it = popState.items[idx];
  const kind = popState.kind;
  if (!it || !kind) return;
  if (kind === 'lang') {
    document.getElementById('fLang').value = it.value;
  } else if (kind === 'tz') {
    document.getElementById('fTz').value = it.value;
  } else if (kind === 'winsize') {
    document.getElementById('fWinSize').value = it.value;
    updateDisplayHint();
  } else if (kind === 'platform') {
    setPlatformValue(it.value);
  } else if (kind === 'dpr') {
    setDprValue(it.value);
  } else if (kind === 'media') {
    setMediaModeValue(it.value);
  } else if (kind === 'route') {
    setDefRouteValue(it.value);
  }
  closePopMenu();
}

function openComboMenu(kind, filterMode) {
  const inputId = kind === 'lang' ? 'fLang' : (kind === 'tz' ? 'fTz' : 'fWinSize');
  const input = document.getElementById(inputId);
  const src = kind === 'lang' ? LANG_OPTIONS : (kind === 'tz' ? TZ_OPTIONS : WINSIZE_OPTIONS);
  const cur = (input.value || '').trim();
  const q = filterMode ? cur.toLowerCase() : '';
  let list = src;
  if (q) {
    list = src.filter(o =>
      o.value.toLowerCase().includes(q) || (o.sub && o.sub.toLowerCase().includes(q))
    );
    if (cur && !src.some(o => o.value.toLowerCase() === q)) {
      list = list.concat([{ value: cur, label: cur, sub: '使用自定义值' }]);
    }
  }
  const minW = (kind === 'tz') ? 276 : (kind === 'winsize' ? 236 : 228);
  renderPopMenu(kind, list, cur, true, minW, kind === 'tz' || kind === 'winsize');
}

function toggleComboMenu(ev, kind) {
  ev.stopPropagation();
  if (popState.kind === kind) {
    closePopMenu();
    return;
  }
  const inputId = kind === 'lang' ? 'fLang' : (kind === 'tz' ? 'fTz' : 'fWinSize');
  const input = document.getElementById(inputId);
  input.focus();
  openComboMenu(kind, false);
}

function toggleSelectMenu(ev, kind) {
  ev.stopPropagation();
  if (popState.kind === kind) {
    closePopMenu();
    return;
  }
  if (kind === 'platform') {
    const cur = document.getElementById('fPlatform').value || 'windows';
    renderPopMenu('platform', PLATFORM_OPTIONS, cur, false, 190, false);
  } else if (kind === 'dpr') {
    const cur = document.getElementById('fDpr').value || '1';
    renderPopMenu('dpr', getDprOptions(), cur, false, 232, false);
  } else if (kind === 'media') {
    const cur = document.getElementById('fMediaMode').value || 'fake';
    renderPopMenu('media', MEDIA_MODE_OPTIONS, cur, false, 310, false);
  } else if (kind === 'route') {
    if (!routeOptions.length) return;
    const cur = document.getElementById('defRouteSelect').value || '';
    renderPopMenu('route', routeOptions, cur, false, 268, false);
  }
}

function handlePopKeydown(ev) {
  if (!popState.kind) {
    if (ev.key === 'ArrowDown') {
      const id = ev.target && ev.target.id;
      if (id === 'fLang') { ev.preventDefault(); openComboMenu('lang', false); }
      else if (id === 'fTz') { ev.preventDefault(); openComboMenu('tz', false); }
      else if (id === 'fWinSize') { ev.preventDefault(); openComboMenu('winsize', false); }
    }
    return;
  }
  if (ev.key === 'ArrowDown') {
    ev.preventDefault();
    if (!popState.items.length) return;
    const next = (popState.hlIdx + 1) % popState.items.length;
    setPopHighlight(next);
    const el = document.querySelector('#fpPopMenu .fp-pop-item[data-idx="' + next + '"]');
    if (el) el.scrollIntoView({ block: 'nearest' });
  } else if (ev.key === 'ArrowUp') {
    ev.preventDefault();
    if (!popState.items.length) return;
    const prev = (popState.hlIdx <= 0 ? popState.items.length - 1 : popState.hlIdx - 1);
    setPopHighlight(prev);
    const el = document.querySelector('#fpPopMenu .fp-pop-item[data-idx="' + prev + '"]');
    if (el) el.scrollIntoView({ block: 'nearest' });
  } else if (ev.key === 'Enter') {
    if (popState.hlIdx >= 0 && popState.items[popState.hlIdx]) {
      ev.preventDefault();
      selectPopItem(popState.hlIdx);
    }
  } else if (ev.key === 'Escape') {
    ev.preventDefault();
    ev.stopPropagation();
    closePopMenu();
  } else if (ev.key === 'Tab') {
    closePopMenu();
  }
}

/* Drawer Editor */
function renderSwatches() {
  const wrap = document.getElementById('swatchWrap');
  wrap.innerHTML = state.palette.map(c =>
    '<button type="button" class="swatch' + (c.key === pickedColor ? ' active' : '') + '" ' +
    'style="background:' + esc(c.hex) + '" title="' + esc(c.label) + '" ' +
    'onclick="selectSwatch(\'' + esc(c.key) + '\')"></button>'
  ).join('');
}

function selectSwatch(k) {
  pickedColor = k;
  renderSwatches();
}

function rollSeed() {
  document.getElementById('fSeed').value = Math.floor(100000000 + Math.random() * 899999999);
}

/* Drawer Tag Chip Editor */
function normalizeTagText(raw) {
  return String(raw || '').trim().replace(/^#+/, '').trim().slice(0, 24);
}

function renderEditorTags() {
  const chipsEl = document.getElementById('tagChips');
  if (chipsEl) {
    chipsEl.innerHTML = editingTags.map((t, i) =>
      '<span class="tag-chip">' +
        '<span class="tag-chip-txt">#' + esc(t) + '</span>' +
        '<button type="button" class="tag-chip-x" onclick="event.stopPropagation();removeEditorTag(' + i + ')" title="移除标签" aria-label="移除标签">×</button>' +
      '</span>'
    ).join('');
  }
  const suggestEl = document.getElementById('tagSuggest');
  if (suggestEl) {
    const curSet = new Set(editingTags.map(t => t.toLowerCase()));
    const avail = collectAllTags(state.profiles).filter(it => !curSet.has(it.key)).slice(0, 8);
    if (!avail.length) {
      suggestEl.innerHTML = '';
    } else {
      suggestEl.innerHTML = '<span class="tag-suggest-lbl">常用标签:</span>' + avail.map(it =>
        '<button type="button" class="tag-suggest-btn" data-tag="' + esc(it.label) + '" onclick="addEditorTag(this.dataset.tag)">+ #' + esc(it.label) + '</button>'
      ).join('');
    }
  }
}

function addEditorTag(raw) {
  const parts = String(raw || '').split(/[,，\n]+/);
  let added = false;
  for (const part of parts) {
    const clean = normalizeTagText(part);
    if (!clean) continue;
    if (editingTags.some(t => t.toLowerCase() === clean.toLowerCase())) continue;
    if (editingTags.length >= 12) {
      toast('单个环境最多设置 12 个标签');
      break;
    }
    editingTags.push(clean);
    added = true;
  }
  if (added) renderEditorTags();
  return added;
}

function removeEditorTag(idx) {
  editingTags.splice(idx, 1);
  renderEditorTags();
}

function commitPendingTagInput() {
  const inp = document.getElementById('fTagInput');
  if (!inp) return;
  const val = inp.value;
  if (val && val.trim()) {
    addEditorTag(val);
    inp.value = '';
  }
}

function handleTagInputKeydown(ev) {
  const inp = ev.target;
  if (ev.key === 'Enter' || ev.key === ',' || ev.key === '，') {
    ev.preventDefault();
    if (inp.value && inp.value.trim()) {
      addEditorTag(inp.value);
      inp.value = '';
    }
  } else if (ev.key === 'Backspace' && !inp.value && editingTags.length) {
    editingTags.pop();
    renderEditorTags();
  }
}

function openEditor(id) {
  closePopMenu();
  editingId = id;
  proxyDirty = false;
  const fb = document.getElementById('proxyFeedback');
  fb.className = 'proxy-feedback';
  fb.textContent = '';

  const fId = document.getElementById('fId');
  const tagInp = document.getElementById('fTagInput');
  if (tagInp) tagInp.value = '';
  if (!id) {
    document.getElementById('drawerTitle').textContent = '新建环境';
    const idx = state.profiles.length + 1;
    document.getElementById('fName').value = '工作区 ' + String(idx).padStart(2, '0');
    fId.value = '';
    fId.disabled = false;
    pickedColor = state.palette[(idx - 1) % state.palette.length].key;
    editingTags = [];
    setPlatformValue('windows');
    rollSeed();
    document.getElementById('fLang').value = 'en-US';
    document.getElementById('fTz').value = 'UTC';
    document.getElementById('fWinSize').value = 'maximized';
    setDprValue(1);
    setMediaModeValue('fake');
    document.getElementById('fProxy').value = '';
    document.getElementById('fAgent').checked = false;
    document.getElementById('fAutoStart').checked = false;
  } else {
    const p = state.profiles.find(x => x.id === id);
    if (!p) return;
    document.getElementById('drawerTitle').textContent = '编辑环境 · ' + p.id;
    document.getElementById('fName').value = p.name || '';
    fId.value = p.id;
    fId.disabled = true;
    pickedColor = p.color || 'blue';
    editingTags = Array.isArray(p.tags) ? p.tags.slice() : [];
    setPlatformValue(p.platform || 'windows');
    document.getElementById('fSeed').value = p.seed;
    document.getElementById('fLang').value = p.lang || 'en-US';
    document.getElementById('fTz').value = p.timezone || 'UTC';
    document.getElementById('fWinSize').value = p.window_size || 'maximized';
    setDprValue(p.dpr || 1);
    setMediaModeValue(p.media_device_mode || 'fake');
    document.getElementById('fProxy').value = p.proxy_masked || '';
    document.getElementById('fAgent').checked = !!p.agent_enabled;
    document.getElementById('fAutoStart').checked = !!p.auto_start;
  }
  renderSwatches();
  renderEditorTags();
  document.getElementById('drawerBackdrop').classList.add('open');
  document.getElementById('drawer').classList.add('open');
  setTimeout(() => document.getElementById('fName').focus(), 60);
}

function closeEditor() {
  closePopMenu();
  document.getElementById('drawerBackdrop').classList.remove('open');
  document.getElementById('drawer').classList.remove('open');
  editingId = null;
  editingTags = [];
  proxyDirty = false;
}

async function checkProxy() {
  const raw = document.getElementById('fProxy').value.trim();
  const fb = document.getElementById('proxyFeedback');
  const btn = document.getElementById('btnProxyTest');
  if (!raw) {
    fb.className = 'proxy-feedback show';
    fb.textContent = '未填写代理，将使用宿主机网络直连。';
    return;
  }
  btn.disabled = true;
  fb.className = 'proxy-feedback show';
  fb.textContent = '正在检测代理连通性...';
  try {
    const reqBody = editingId ? (proxyDirty ? { env_id: editingId, proxy: raw } : { env_id: editingId }) : { proxy: raw };
    const r = await api('api/test-proxy', { method: 'POST', body: JSON.stringify(reqBody) });
    if (r.ok) {
      fb.className = 'proxy-feedback show ok';
      fb.textContent = '连通正常 · 出口 ' + (r.exit_ip || r.exit_info || '已响应') + ' (' + r.latency_ms + ' ms)';
    } else {
      fb.className = 'proxy-feedback show err';
      fb.textContent = '连接失败：' + (r.error || '未知错误');
    }
  } catch (e) {
    fb.className = 'proxy-feedback show err';
    fb.textContent = '检测出错：' + e.message;
  } finally {
    btn.disabled = false;
  }
}

async function submitEditor(ev) {
  ev.preventDefault();
  commitPendingTagInput();
  const payload = {
    name: document.getElementById('fName').value.trim(),
    color: pickedColor,
    platform: document.getElementById('fPlatform').value,
    seed: Number(document.getElementById('fSeed').value),
    lang: document.getElementById('fLang').value.trim(),
    timezone: document.getElementById('fTz').value.trim(),
    dpr: Number(document.getElementById('fDpr').value || '1'),
    window_size: document.getElementById('fWinSize').value.trim() || 'maximized',
    media_device_mode: document.getElementById('fMediaMode').value || 'fake',
    tags: editingTags.slice(),
    agent_enabled: document.getElementById('fAgent').checked,
    auto_start: document.getElementById('fAutoStart').checked
  };
  if (!editingId || proxyDirty) {
    payload.proxy = document.getElementById('fProxy').value.trim();
  }
  const btn = document.getElementById('btnSaveEnv');
  btn.disabled = true;
  try {
    if (!editingId) {
      const cid = document.getElementById('fId').value.trim();
      if (cid) payload.id = cid;
      await api('api/profiles', { method: 'POST', body: JSON.stringify(payload) });
      toast('环境已创建');
    } else {
      await api('api/profiles/' + encodeURIComponent(editingId), { method: 'PATCH', body: JSON.stringify(payload) });
      toast('配置已保存');
    }
    closeEditor();
    await loadProfiles();
  } catch (e) {
    toast(e.message);
  } finally {
    btn.disabled = false;
  }
}

/* Global Listeners & Keyboard Shortcuts */
document.addEventListener('click', ev => {
  closeRowMenu();
  if (!ev.target || !ev.target.closest('.fp-combo, .fp-select-btn, .fp-pop')) {
    closePopMenu();
  }
});
window.addEventListener('resize', () => closePopMenu());
const drawerBodyEl = document.querySelector('.drawer-body');
if (drawerBodyEl) {
  drawerBodyEl.addEventListener('scroll', () => closePopMenu(), { passive: true });
}
document.addEventListener('keydown', ev => {
  if (!isAuthed) return;
  if (popState.kind && (ev.key === 'ArrowDown' || ev.key === 'ArrowUp' || ev.key === 'Enter' || ev.key === 'Escape' || ev.key === 'Tab')) {
    handlePopKeydown(ev);
    return;
  }
  if (!popState.kind && ev.key === 'ArrowDown' && ev.target && (ev.target.id === 'fLang' || ev.target.id === 'fTz' || ev.target.id === 'fWinSize')) {
    handlePopKeydown(ev);
    return;
  }
  const tag = (ev.target && ev.target.tagName) || '';
  const inField = (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT');
  if (ev.key === 'Escape') {
    closeRowMenu();
    closeEditor();
    if (inField) ev.target.blur();
  } else if (ev.key === '/' && !inField && curView !== 'api') {
    ev.preventDefault();
    document.getElementById('qInput').focus();
  }
});

if (getSafeNextUrl()) {
  const initBtn = document.getElementById('btnLoginSubmit');
  if (initBtn) initBtn.textContent = '登录并进入远程桌面';
}
bootstrapAuth();
</script>
</body>
</html>
"""


FP_CHECK_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#ffffff">
<title>指纹核验</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%2032%2032%22%3E%3Crect%20x%3D%221%22%20y%3D%221%22%20width%3D%2230%22%20height%3D%2230%22%20rx%3D%228%22%20fill%3D%22%23059669%22%2F%3E%3Cpath%20d%3D%22M16%206.5l8%203.2v5.8c0%205-3.4%209.1-8%2010.5-4.6-1.4-8-5.5-8-10.5V9.7l8-3.2z%22%20fill%3D%22none%22%20stroke%3D%22%23ffffff%22%20stroke-width%3D%222.2%22%20stroke-linejoin%3D%22round%22%2F%3E%3Cpath%20d%3D%22M12.5%2016.2l2.4%202.4%204.8-5%22%20fill%3D%22none%22%20stroke%3D%22%23ffffff%22%20stroke-width%3D%222.3%22%20stroke-linecap%3D%22round%22%20stroke-linejoin%3D%22round%22%2F%3E%3C%2Fsvg%3E">
<style>
  :root {
    --border: #e4e4e7;
    --border-row: #f1f1f3;
    --fg: #09090b;
    --fg-2: #3f3f46;
    --fg-muted: #71717a;
    --bg-subtle: #fafafa;
    --sans: -apple-system, BlinkMacSystemFont, "Inter", "PingFang SC", "Noto Sans CJK SC", "Microsoft YaHei", sans-serif;
    --mono: "JetBrains Mono", "SFMono-Regular", Consolas, "Liberation Mono", monospace;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    padding: 36px 24px;
    background: #ffffff;
    color: var(--fg);
    font-family: var(--sans);
    font-size: 13px;
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
  }
  .wrap { max-width: 860px; margin: 0 auto; }
  .head {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    padding-bottom: 14px;
    margin-bottom: 18px;
    border-bottom: 1px solid var(--border);
  }
  h1 { margin: 0; font-size: 16px; font-weight: 600; letter-spacing: -0.01em; }
  .status {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    font-size: 12.5px;
    color: var(--fg-2);
  }
  .dot { width: 7px; height: 7px; border-radius: 50%; background: #10b981; }
  .dot.err { background: #dc2626; }
  table {
    width: 100%;
    border-collapse: collapse;
    border: 1px solid var(--border);
  }
  th, td {
    padding: 10px 14px;
    border-bottom: 1px solid var(--border-row);
    text-align: left;
    vertical-align: top;
  }
  tr:last-child th, tr:last-child td { border-bottom: 0; }
  th {
    width: 210px;
    background: var(--bg-subtle);
    border-right: 1px solid var(--border);
    color: var(--fg-muted);
    font-weight: 500;
    font-size: 12px;
  }
  td {
    font-family: var(--mono);
    font-size: 12px;
    color: var(--fg);
    word-break: break-all;
  }
</style>
</head>
<body>
<div class="wrap">
  <div class="head">
    <h1>浏览器指纹参数核验</h1>
    <span class="status" id="stWrap"><span class="dot" id="stDot"></span><span id="stTxt">检测中...</span></span>
  </div>
  <table><tbody id="tbl"></tbody></table>
</div>
<script>
(async () => {
  const envParam = new URLSearchParams(location.search).get('env') || '当前实例';
  const glCanvas = document.createElement('canvas');
  const gl = glCanvas.getContext('webgl') || glCanvas.getContext('experimental-webgl');
  let vendor = 'N/A', renderer = 'N/A';
  if (gl) {
    const dbg = gl.getExtension('WEBGL_debug_renderer_info');
    vendor = dbg ? gl.getParameter(dbg.UNMASKED_VENDOR_WEBGL) : gl.getParameter(gl.VENDOR);
    renderer = dbg ? gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER);
  }

  const c2d = document.createElement('canvas');
  c2d.width = 240; c2d.height = 48;
  const ctx = c2d.getContext('2d');
  ctx.textBaseline = 'top';
  ctx.font = '15px Arial';
  ctx.fillStyle = '#2563eb';
  ctx.fillRect(10, 8, 90, 24);
  ctx.fillStyle = '#0f172a';
  ctx.fillText('FP-Canvas-Check-99', 14, 12);
  const dataUrl = c2d.toDataURL();
  let hash = 2166136261;
  for (let i = 0; i < dataUrl.length; i++) {
    hash ^= dataUrl.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  const canvasHash = '0x' + (hash >>> 0).toString(16).padStart(8, '0');

  let audioHash = 'N/A';
  try {
    const oac = new OfflineAudioContext(1, 4410, 44100);
    const osc = oac.createOscillator();
    osc.type = 'triangle';
    osc.frequency.setValueAtTime(10000, 0);
    const comp = oac.createDynamicsCompressor();
    osc.connect(comp);
    comp.connect(oac.destination);
    osc.start(0);
    const abuf = await oac.startRendering();
    const ch = abuf.getChannelData(0);
    let ah = 2166136261;
    for (let i = 450; i < 650; i++) {
      const sv = ch[i].toFixed(8);
      for (let j = 0; j < sv.length; j++) {
        ah ^= sv.charCodeAt(j);
        ah = Math.imul(ah, 16777619);
      }
    }
    audioHash = '0x' + (ah >>> 0).toString(16).padStart(8, '0');
  } catch (_) {}

  const fontSamples = ['Arial', 'Times New Roman', 'Courier New', 'Segoe UI', 'Calibri', 'Consolas', 'Helvetica Neue', 'Menlo', 'PingFang SC', 'Microsoft YaHei', 'DejaVu Sans', 'Liberation Sans'];
  const detectedFonts = [];
  try {
    const bases = ['monospace', 'sans-serif', 'serif'];
    const sp = document.createElement('span');
    sp.style.cssText = 'position:absolute;left:-9999px;font-size:72px;';
    sp.textContent = 'mmmmmmmmmmlliWWWW0123';
    document.body.appendChild(sp);
    const baseMetrics = {};
    for (const bf of bases) {
      sp.style.fontFamily = bf;
      baseMetrics[bf] = [sp.offsetWidth, sp.offsetHeight];
    }
    for (const fn of fontSamples) {
      for (const bf of bases) {
        sp.style.fontFamily = '"' + fn + '",' + bf;
        if (sp.offsetWidth !== baseMetrics[bf][0] || sp.offsetHeight !== baseMetrics[bf][1]) {
          detectedFonts.push(fn);
          break;
        }
      }
    }
    sp.remove();
  } catch (_) {}

  let mediaInfo = 'N/A (非安全上下文)';
  try {
    if (navigator.mediaDevices && navigator.mediaDevices.enumerateDevices) {
      const devs = await navigator.mediaDevices.enumerateDevices();
      const kinds = devs.map(d => d.kind);
      mediaInfo = devs.length + (kinds.length ? ' (' + kinds.join(', ') + ')' : ' (无外设)');
    }
  } catch (_) {}

  let rtcCands = [];
  try {
    const pc = new RTCPeerConnection({ iceServers: [{ urls: 'stun:stun.l.google.com:19302' }] });
    pc.createDataChannel('chk');
    const gatherDone = new Promise(resolve => {
      pc.onicecandidate = e => {
        if (e.candidate && e.candidate.candidate) {
          rtcCands.push(e.candidate.candidate);
        } else if (!e.candidate) {
          resolve();
        }
      };
      pc.onicegatheringstatechange = () => {
        if (pc.iceGatheringState === 'complete') resolve();
      };
    });
    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);
    await Promise.race([gatherDone, new Promise(r => setTimeout(r, 700))]);
    pc.close();
  } catch (_) {}

  const wd = navigator.webdriver;
  document.getElementById('stDot').className = wd ? 'dot err' : 'dot';
  document.getElementById('stTxt').textContent = wd ? 'webdriver = true (异常)' : 'webdriver = false (正常)';

  const dtOpt = Intl.DateTimeFormat().resolvedOptions();
  const nowDate = new Date();
  const rtcHasHost = rtcCands.some(c => /\btyp\s+host\b/i.test(c));
  const rtcHasSrflx = rtcCands.some(c => /\btyp\s+srflx\b/i.test(c));
  const rtcKinds = [rtcHasHost ? 'host' : '', rtcHasSrflx ? 'srflx' : ''].filter(Boolean).join('/');
  const rtcSummary = rtcCands.length
    ? rtcCands.length + ' (' + (rtcKinds ? rtcKinds + ' ' : '') + '请核查)'
    : '0 (未泄露非代理 UDP/局域网候选)';
  const rows = [
    ['环境标识', envParam],
    ['navigator.webdriver', String(navigator.webdriver)],
    ['navigator.platform', navigator.platform],
    ['navigator.userAgent', navigator.userAgent],
    ['硬件并发 / 内存', navigator.hardwareConcurrency + ' Cores / ' + (navigator.deviceMemory || '?') + ' GB'],
    ['语言与区域', navigator.language + ' · ' + JSON.stringify(navigator.languages) + ' · Intl=' + dtOpt.locale],
    ['时区与本地时间', dtOpt.timeZone + ' · 本地 ' + nowDate.toLocaleString() + ' · UTC ' + nowDate.toISOString()],
    ['屏幕与窗口', '屏幕 ' + screen.width + 'x' + screen.height + ' (可用 ' + screen.availWidth + 'x' + screen.availHeight + ') · 窗口 ' + innerWidth + 'x' + innerHeight + ' · DPR=' + devicePixelRatio],
    ['色彩偏好', matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark'],
    ['WebGL 渲染器', vendor + ' | ' + renderer],
    ['Canvas 摘要', canvasHash],
    ['Audio 摘要', audioHash],
    ['命中字体样本', detectedFonts.length ? detectedFonts.join(', ') : '(无)'],
    ['媒体外设', mediaInfo],
    ['WebRTC 候选数', rtcSummary]
  ];
  const tbl = document.getElementById('tbl');
  const frag = document.createDocumentFragment();
  for (const [k, v] of rows) {
    const tr = document.createElement('tr');
    const th = document.createElement('th');
    th.textContent = String(k);
    const td = document.createElement('td');
    td.textContent = String(v == null ? '' : v);
    tr.appendChild(th);
    tr.appendChild(td);
    frag.appendChild(tr);
  }
  tbl.textContent = '';
  tbl.appendChild(frag);
})();
</script>
</body>
</html>
"""


class AsyncHTTPServer:
    def __init__(self, mgr: FingerprintManager):
        self.mgr = mgr

    @staticmethod
    def _reason_phrase(status: int) -> str:
        return {
            200: "OK",
            201: "Created",
            302: "Found",
            400: "Bad Request",
            401: "Unauthorized",
            403: "Forbidden",
            404: "Not Found",
            405: "Method Not Allowed",
            409: "Conflict",
            423: "Locked",
            429: "Too Many Requests",
            431: "Request Header Fields Too Large",
            500: "Internal Server Error",
        }.get(status, "OK")

    @staticmethod
    def _extract_client_ip(headers: dict[str, str], writer: asyncio.StreamWriter) -> str:
        peer = writer.get_extra_info("peername")
        peer_ip = str(peer[0]) if isinstance(peer, (tuple, list)) and peer else ""
        trusted_proxy = False
        if peer_ip:
            try:
                ip_obj = ipaddress.ip_address(peer_ip)
                trusted_proxy = bool(ip_obj.is_loopback or ip_obj.is_private)
            except ValueError:
                trusted_proxy = False
        if trusted_proxy:
            xff = (headers.get("x-forwarded-for") or "").strip()
            if xff:
                # Reverse proxy appends real peer IP on the right; taking rightmost prevents client XFF spoofing
                parts = [p.strip() for p in xff.split(",") if p.strip()]
                if parts:
                    return parts[-1]
            xri = (headers.get("x-real-ip") or "").strip()
            if xri:
                return xri
        return peer_ip or "unknown"

    def _maybe_slide_cookie_headers(self, sess: dict | None, headers: dict[str, str]) -> list[tuple[str, str]]:
        if sess is None:
            return []
        now_mono = time.monotonic()
        last_ref = float(sess.get("cookie_refreshed_mono", 0.0))
        if now_mono - last_ref >= self.mgr.cookie_refresh_interval_sec:
            sess["cookie_refreshed_mono"] = now_mono
            return [("Set-Cookie", self._build_session_cookie(sess["sid"], headers, clear=False))]
        return []

    @staticmethod
    def _build_session_cookie(sid: str, headers: dict[str, str], *, clear: bool = False) -> str:
        xfp = (headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
        force_sec = os.environ.get("COOKIE_SECURE", "").strip().lower() in ("1", "true", "yes", "on")
        is_secure = (xfp == "https") or force_sec
        if clear:
            parts = [
                f"{ADMIN_SESSION_COOKIE}=",
                "HttpOnly",
                "SameSite=Strict",
                "Path=/",
                "Max-Age=0",
            ]
        else:
            parts = [
                f"{ADMIN_SESSION_COOKIE}={sid}",
                "HttpOnly",
                "SameSite=Strict",
                "Path=/",
                f"Max-Age={ADMIN_SESSION_TTL_SEC}",
            ]
        if is_secure:
            parts.append("Secure")
        return "; ".join(parts)

    def _find_session_from_headers(self, headers: dict[str, str], *, slide: bool = True) -> dict | None:
        raw_cookie = headers.get("cookie") or ""
        if not raw_cookie:
            return None
        for seg in raw_cookie.split(";"):
            k, eq, v = seg.strip().partition("=")
            if eq == "=" and k.strip() == ADMIN_SESSION_COOKIE:
                cand_sid = v.strip()
                sess = self.mgr.get_valid_admin_session(cand_sid, slide=slide)
                if sess is not None:
                    return sess
        return None

    def _require_admin(self, headers: dict[str, str], method: str) -> dict:
        sess = self._find_session_from_headers(headers, slide=True)
        if sess is None:
            raise UnauthorizedError("未登录或管理员会话已过期，请先登录", "UNAUTHORIZED")
        if method in ("POST", "PATCH", "PUT", "DELETE"):
            csrf_hdr = (headers.get("x-csrf-token") or "").strip()
            if not csrf_hdr or not secrets.compare_digest(csrf_hdr, sess["csrf_token"]):
                raise CSRFError("CSRF 令牌缺失或校验失败", "CSRF_INVALID")
        return sess

    def _require_internal(self, headers: dict[str, str]) -> None:
        tok = headers.get("x-internal-token")
        if not self.mgr.verify_internal_token(tok):
            raise UnauthorizedError("内部服务鉴权失败，缺少有效 X-Internal-Token", "UNAUTHORIZED")

    async def _send_json(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        data: dict,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        reason = self._reason_phrase(status)
        hdr_lines = [
            f"HTTP/1.1 {status} {reason}",
            "Content-Type: application/json; charset=utf-8",
            f"Content-Length: {len(body)}",
            "Cache-Control: no-store",
            "X-Content-Type-Options: nosniff",
        ]
        for hk, hv in (extra_headers or ()):
            hdr_lines.append(f"{hk}: {hv}")
        hdr_lines.append("Connection: close")
        hdr = ("\r\n".join(hdr_lines) + "\r\n\r\n").encode("latin-1")
        writer.write(hdr + body)
        await writer.drain()

    async def _send_text(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        ctype: str,
        text: str,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        body = text.encode("utf-8")
        reason = self._reason_phrase(status)
        hdr_lines = [
            f"HTTP/1.1 {status} {reason}",
            f"Content-Type: {ctype}",
            f"Content-Length: {len(body)}",
            "Cache-Control: no-store",
            "X-Content-Type-Options: nosniff",
        ]
        for hk, hv in (extra_headers or ()):
            hdr_lines.append(f"{hk}: {hv}")
        hdr_lines.append("Connection: close")
        hdr = ("\r\n".join(hdr_lines) + "\r\n\r\n").encode("latin-1")
        writer.write(hdr + body)
        await writer.drain()

    async def _send_redirect(
        self,
        writer: asyncio.StreamWriter,
        location: str,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        clean_loc = str(location or "/").replace("\r", "").replace("\n", "")
        safe_loc = urllib.parse.quote(clean_loc, safe="/?:@&=+$,;~-_.!*'()#%")
        hdr_lines = [
            "HTTP/1.1 302 Found",
            f"Location: {safe_loc}",
            "Content-Length: 0",
            "Cache-Control: no-store",
        ]
        for hk, hv in (extra_headers or ()):
            hdr_lines.append(f"{hk}: {hv}")
        hdr_lines.append("Connection: close")
        writer.write(("\r\n".join(hdr_lines) + "\r\n\r\n").encode("latin-1"))
        await writer.drain()

    @staticmethod
    def _safe_inline_json(obj: object) -> str:
        raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        return (
            raw.replace("&", "\\u0026")
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029")
        )

    @classmethod
    def _render_web_ui(
        cls,
        sess: dict | None,
        initial_data: dict | None = None,
        *,
        has_safe_next: bool = False,
    ) -> str:
        if sess is not None:
            title = "指纹控制台"
            login_style = "display:none"
            shell_style = "display:flex"
            login_btn = "登录控制台"
            boot_obj: dict = {
                "authenticated": True,
                "csrf_token": str(sess.get("csrf_token") or ""),
            }
            if initial_data is not None:
                boot_obj["initial_data"] = initial_data
        else:
            title = "登录 · 指纹控制台"
            login_style = "display:flex"
            shell_style = "display:none"
            login_btn = "登录并进入远程桌面" if has_safe_next else "登录控制台"
            boot_obj = {"authenticated": False}

        return (
            WEB_UI_HTML
            .replace("__FP_TITLE__", title, 1)
            .replace("__FP_LOGIN_STYLE__", login_style, 1)
            .replace("__FP_LOGIN_BTN__", login_btn, 1)
            .replace("__FP_SHELL_STYLE__", shell_style, 1)
            .replace("__FP_BOOT_JSON__", cls._safe_inline_json(boot_obj), 1)
        )

    @staticmethod
    def _parse_json_body(raw_body: bytes) -> dict:
        if not raw_body:
            return {}
        try:
            obj = json.loads(raw_body.decode("utf-8"))
        except Exception as exc:
            raise ValueError("请求体 JSON 格式无效") from exc
        if not isinstance(obj, dict):
            raise ValueError("请求体必须为 JSON 对象")
        return obj

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = b""
            while b"\r\n\r\n" not in raw_head and len(raw_head) < 65536:
                chunk = await asyncio.wait_for(reader.read(4096), timeout=10.0)
                if not chunk:
                    return
                raw_head += chunk
            sep = raw_head.find(b"\r\n\r\n")
            if sep == -1:
                if len(raw_head) >= 65536:
                    await self._send_json(
                        writer,
                        431,
                        {"ok": False, "error": "Request Header Fields Too Large", "error_code": "HEADERS_TOO_LARGE"},
                    )
                else:
                    await self._send_json(
                        writer,
                        400,
                        {"ok": False, "error": "Malformed HTTP request", "error_code": "BAD_REQUEST"},
                    )
                return
            head_txt = raw_head[:sep].decode("latin-1")
            body_buf = raw_head[sep + 4 :]
            lines = head_txt.split("\r\n")
            parts = lines[0].split(" ", 2)
            if len(parts) < 2:
                return
            method, full_target = parts[0].upper(), parts[1]
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    kl = k.strip().lower()
                    vs = v.strip()
                    if kl == "cookie" and kl in headers:
                        headers[kl] = headers[kl] + "; " + vs
                    else:
                        headers[kl] = vs
            raw_clen = headers.get("content-length")
            if raw_clen is not None and raw_clen.strip() != "":
                try:
                    clen = int(raw_clen.strip())
                except ValueError:
                    await self._send_json(writer, 400, {"ok": False, "error": "Invalid Content-Length", "error_code": "BAD_REQUEST"})
                    return
            else:
                clen = 0
            if clen < 0 or clen > 1048576:
                await self._send_json(writer, 400, {"ok": False, "error": "Payload Too Large", "error_code": "BAD_REQUEST"})
                return
            while len(body_buf) < clen:
                chunk = await asyncio.wait_for(reader.read(min(16384, clen - len(body_buf))), timeout=10.0)
                if not chunk:
                    break
                body_buf += chunk
            raw_body = body_buf[:clen] if clen else b""
            parsed = urllib.parse.urlsplit(full_target)
            path = parsed.path

            # 1. Public Unauthenticated Endpoints (minimal attack surface, zero sensitive data)
            if method == "GET" and path in ("/", "/index.html"):
                sess = self._find_session_from_headers(headers, slide=True)
                qmap = urllib.parse.parse_qs(parsed.query)
                raw_next = (qmap.get("next") or [""])[0].strip()
                safe_next = _sanitize_next_path(raw_next) if raw_next else ""
                is_external_next = bool(
                    safe_next
                    and safe_next != "/panel"
                    and not safe_next.startswith("/panel/")
                )
                slide_hdrs = self._maybe_slide_cookie_headers(sess, headers)
                if sess is not None and is_external_next:
                    await self._send_redirect(writer, safe_next, extra_headers=[("Vary", "Cookie")] + slide_hdrs)
                    return
                initial_data = None
                if sess is not None:
                    try:
                        initial_data = await asyncio.wait_for(self.mgr.serialize_profiles(), timeout=1.5)
                    except Exception:
                        initial_data = None
                page_html = self._render_web_ui(sess, initial_data, has_safe_next=is_external_next)
                await self._send_text(
                    writer,
                    200,
                    "text/html; charset=utf-8",
                    page_html,
                    extra_headers=[("Pragma", "no-cache"), ("Vary", "Cookie")] + slide_hdrs,
                )
                return

            if method == "GET" and path == "/fp-check":
                await self._send_text(
                    writer,
                    200,
                    "text/html; charset=utf-8",
                    FP_CHECK_HTML,
                    extra_headers=[("X-Frame-Options", "SAMEORIGIN"), ("Referrer-Policy", "no-referrer")],
                )
                return

            if method == "GET" and path in ("/favicon.svg", "/favicon.ico"):
                await self._send_text(writer, 200, "image/svg+xml; charset=utf-8", CONSOLE_FAVICON_SVG)
                return

            if method == "GET" and path == "/api/health":
                await self._send_json(writer, 200, {"ok": True, "status": "healthy"})
                return

            if method == "POST" and path == "/api/auth/login":
                client_key = self._extract_client_ip(headers, writer)
                retry_after = self.mgr.check_login_rate_limit(client_key)
                if retry_after > 0:
                    raise RateLimitError(f"登录尝试过于频繁，请 {retry_after} 秒后重试", retry_after=retry_after)
                payload = self._parse_json_body(raw_body)
                pw_in = payload.get("password")
                if not isinstance(pw_in, str) or not await asyncio.to_thread(self.mgr.verify_admin_password, pw_in):
                    self.mgr.record_login_failure(client_key)
                    raise UnauthorizedError("管理员登录失败，凭据无效", "AUTH_FAILED")
                self.mgr.clear_login_failures(client_key)
                sess = self.mgr.create_admin_session()
                cookie_hdr = self._build_session_cookie(sess["sid"], headers, clear=False)
                await self._send_json(
                    writer,
                    200,
                    {
                        "ok": True,
                        "authenticated": True,
                        "csrf_token": sess["csrf_token"],
                        "expires_in": ADMIN_SESSION_TTL_SEC,
                    },
                    extra_headers=[("Set-Cookie", cookie_hdr)],
                )
                return

            if method == "GET" and path == "/auth/desktop-bootstrap":
                qmap = urllib.parse.parse_qs(parsed.query)
                tkt_in = (qmap.get("ticket") or [""])[0]
                sess = self.mgr.consume_desktop_ticket(tkt_in)
                if sess is None:
                    raise UnauthorizedError("桌面登录票据无效或已过期", "TICKET_INVALID")
                cookie_hdr = self._build_session_cookie(sess["sid"], headers, clear=False)
                await self._send_redirect(writer, "/", extra_headers=[("Set-Cookie", cookie_hdr)])
                return

            if method == "GET" and path == "/api/auth/verify":
                # Do NOT call _maybe_slide_cookie_headers here: Caddy forward_auth drops Set-Cookie
                # on 200 OK by default, which would poison cookie_refreshed_mono before /api/auth/session.
                sess = self._find_session_from_headers(headers, slide=True)
                if sess is not None:
                    await self._send_json(writer, 200, {"ok": True})
                    return
                upgrade_hdr = (headers.get("upgrade") or "").strip().lower()
                is_ws = (
                    upgrade_hdr == "websocket"
                    or bool((headers.get("sec-websocket-key") or "").strip())
                    or bool((headers.get("sec-websocket-version") or "").strip())
                )
                accept_hdr = (headers.get("accept") or "").lower()
                xf_method = (headers.get("x-forwarded-method") or "").strip().upper()
                xf_uri = (headers.get("x-forwarded-uri") or "").strip()
                qmap = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                if xf_uri and parsed.query == f"next={xf_uri}":
                    raw_next = xf_uri
                elif "next" in qmap:
                    raw_next = qmap["next"][0]
                else:
                    raw_next = xf_uri
                target_path = urllib.parse.urlsplit(raw_next or "/").path
                is_ws_path = target_path == "/websockify" or target_path.startswith("/websockify/")
                is_html_nav = (
                    not is_ws
                    and not is_ws_path
                    and ("text/html" in accept_hdr)
                    and (not xf_method or xf_method in ("GET", "HEAD"))
                )
                if not is_html_nav:
                    await self._send_json(
                        writer,
                        401,
                        {"ok": False, "error": "未登录或管理员会话已过期，请先登录", "error_code": "UNAUTHORIZED"},
                    )
                    return
                safe_next = _sanitize_next_path(raw_next)
                encoded_next = urllib.parse.quote(safe_next, safe="/")
                await self._send_redirect(writer, f"/panel/?next={encoded_next}")
                return

            # 2. Internal Service Endpoints (strictly require X-Internal-Token; never trust IP / XFF)
            if (
                path == "/api/taskbar"
                or path.startswith("/api/internal/")
                or path == "/api/internal"
                or path.startswith("/api/agent/")
                or path == "/api/agent"
            ):
                self._require_internal(headers)

                if method == "GET" and path == "/api/taskbar":
                    run_cnt = sum(1 for rt in self.mgr.runtimes.values() if rt.proc.returncode is None)
                    tot_cnt = len(self.mgr.state.get("profiles", []))
                    pend_cnt = len(self.mgr.handoff_queue)
                    tb_label = f" 浏览环境  {run_cnt}/{tot_cnt} "
                    if pend_cnt > 0:
                        tb_label = f" 浏览环境  {run_cnt}/{tot_cnt} · 待人工({pend_cnt}) "
                    await self._send_text(writer, 200, "text/plain; charset=utf-8", tb_label)
                elif method == "GET" and path == "/api/internal/decor-state":
                    await self._send_json(writer, 200, await self.mgr.serialize_decor_state())
                elif method == "POST" and path == "/api/internal/desktop-ticket":
                    tkt = self.mgr.issue_desktop_ticket()
                    accept_hdr = (headers.get("accept") or "").lower()
                    if "application/json" in accept_hdr:
                        await self._send_json(writer, 200, {"ok": True, "ticket": tkt, "expires_in": int(DESKTOP_TICKET_TTL_SEC)})
                    else:
                        await self._send_text(writer, 200, "text/plain; charset=utf-8", tkt)
                elif method == "POST" and path == "/api/internal/ws-sync":
                    payload = self._parse_json_body(raw_body)
                    await self._send_json(writer, 200, await self.mgr.sync_ws_presence(payload))
                elif method == "POST" and path == "/api/agent/authorize-cdp":
                    payload = self._parse_json_body(raw_body)
                    eid_in = payload.get("env_id") or None
                    if eid_in is not None and (not isinstance(eid_in, str) or not ENV_ID_RE.fullmatch(eid_in)):
                        raise ValueError("工作区 ID 格式无效")
                    res = await self.mgr.agent_authorize_cdp(
                        eid_in,
                        payload.get("lease_id") or headers.get("x-lease-id") or None,
                        write_intent=bool(payload.get("write_intent", False)),
                    )
                    await self._send_json(writer, 200, res)
                elif method == "POST" and path == "/api/agent/ws-acquire":
                    payload = self._parse_json_body(raw_body)
                    eid_in = payload.get("env_id") or None
                    if eid_in is not None and (not isinstance(eid_in, str) or not ENV_ID_RE.fullmatch(eid_in)):
                        raise ValueError("工作区 ID 格式无效")
                    res = await self.mgr.agent_ws_acquire(
                        eid_in,
                        payload.get("lease_id") or headers.get("x-lease-id") or None,
                        payload.get("conn_id") or None,
                        payload.get("kind") or None,
                    )
                    await self._send_json(writer, 200, res)
                elif method == "POST" and path == "/api/agent/ws-release":
                    payload = self._parse_json_body(raw_body)
                    eid_raw = payload.get("env_id")
                    if eid_raw not in (None, "") and (not isinstance(eid_raw, str) or not ENV_ID_RE.fullmatch(eid_raw)):
                        raise ValueError("工作区 ID 格式无效")
                    res = await self.mgr.agent_ws_release(
                        str(eid_raw or ""),
                        str(payload.get("conn_id") or ""),
                    )
                    await self._send_json(writer, 200, res)
                elif method == "GET" and path == "/api/agent/profiles":
                    qmap = urllib.parse.parse_qs(parsed.query)
                    tag_q = (qmap.get("tag") or qmap.get("tags") or [""])[0].strip() or None
                    await self._send_json(writer, 200, await self.mgr.agent_list_profiles(tag_filter=tag_q))
                elif method == "POST" and path == "/api/agent/profiles/claim":
                    payload = self._parse_json_body(raw_body)
                    if headers.get("x-lease-id") and "lease_id" not in payload:
                        payload["lease_id"] = headers["x-lease-id"]
                    await self._send_json(
                        writer,
                        200,
                        await self.mgr.agent_claim_profile(
                            None,
                            payload,
                            idempotency_key=headers.get("idempotency-key"),
                        ),
                    )
                elif path.startswith("/api/agent/profiles/"):
                    raw_segs = path[len("/api/agent/profiles/") :].rstrip("/").split("/")
                    if any(not s for s in raw_segs):
                        await self._send_json(writer, 404, {"ok": False, "error": "路由不存在", "error_code": "NOT_FOUND"})
                    else:
                        rest = [urllib.parse.unquote(s) for s in raw_segs]
                        if not ENV_ID_RE.fullmatch(rest[0]):
                            raise ValueError("工作区 ID 格式无效")
                        if len(rest) == 1 and method == "GET":
                            await self._send_json(writer, 200, await self.mgr.agent_get_profile(rest[0]))
                        elif len(rest) == 2 and method == "GET" and rest[1] == "wait-resume":
                            qmap = urllib.parse.parse_qs(parsed.query)
                            try:
                                seq_val = int((qmap.get("seq") or ["0"])[0] or 0)
                                tmo_val = float((qmap.get("timeout") or ["25"])[0] or 25.0)
                            except ValueError as exc:
                                raise ValueError("seq 或 timeout 参数格式无效") from exc
                            await self._send_json(writer, 200, await self.mgr.agent_wait_resume(rest[0], seq=seq_val, timeout_sec=tmo_val))
                        elif len(rest) == 2 and method == "POST":
                            payload = self._parse_json_body(raw_body)
                            res = await self.mgr.agent_profile_action(
                                rest[0],
                                rest[1],
                                payload,
                                headers.get("x-lease-id"),
                                idempotency_key=headers.get("idempotency-key"),
                            )
                            await self._send_json(writer, 200, res)
                        else:
                            await self._send_json(writer, 404, {"ok": False, "error": "路由不存在", "error_code": "NOT_FOUND"})
                else:
                    await self._send_json(writer, 404, {"ok": False, "error": "路由不存在", "error_code": "NOT_FOUND"})
                return

            # 3. Admin Console Endpoints (strictly require valid fp_admin_session Cookie + CSRF on writes)
            if path.startswith("/api/"):
                sess = self._require_admin(headers, method)

                if method == "GET" and path == "/api/auth/session":
                    slide_hdrs = self._maybe_slide_cookie_headers(sess, headers)
                    await self._send_json(
                        writer,
                        200,
                        {
                            "ok": True,
                            "authenticated": True,
                            "csrf_token": sess["csrf_token"],
                        },
                        extra_headers=slide_hdrs or None,
                    )
                elif method == "POST" and path == "/api/auth/logout":
                    self.mgr.destroy_admin_session(sess["sid"])
                    disconnected_vnc = await asyncio.to_thread(self.mgr.disconnect_active_vnc_sessions)
                    clear_hdr = self._build_session_cookie("", headers, clear=True)
                    await self._send_json(
                        writer,
                        200,
                        {"ok": True, "disconnected_vnc": disconnected_vnc},
                        extra_headers=[("Set-Cookie", clear_hdr)],
                    )
                elif method == "POST" and path == "/api/auth/vnc-credential":
                    vnc_pw = self.mgr.get_vnc_secret()
                    if not vnc_pw:
                        await self._send_json(
                            writer,
                            404,
                            {"ok": False, "error": "当前未启用 VNC 凭据分发", "error_code": "VNC_DISABLED"},
                        )
                    else:
                        await self._send_json(
                            writer,
                            200,
                            {"ok": True, "password": vnc_pw},
                            extra_headers=[("Pragma", "no-cache")],
                        )
                elif method == "GET" and path == "/api/profiles":
                    slide_hdrs = self._maybe_slide_cookie_headers(sess, headers)
                    await self._send_json(
                        writer,
                        200,
                        await self.mgr.serialize_profiles(),
                        extra_headers=slide_hdrs or None,
                    )
                elif method == "POST" and path == "/api/profiles":
                    payload = self._parse_json_body(raw_body)
                    prof = await self.mgr.create_profile(payload)
                    pub_prof = await self.mgr.serialize_profile(prof, self.mgr.state.get("agent_active_id") or "")
                    await self._send_json(writer, 201, {"ok": True, "profile": pub_prof})
                elif method == "POST" and path == "/api/test-proxy":
                    payload = self._parse_json_body(raw_body)
                    target_proxy = str(payload.get("proxy") or "").strip()
                    ref_eid = str(payload.get("env_id") or "").strip()
                    if (not target_proxy or "://***" in target_proxy) and ref_eid:
                        async with self.mgr.state_lock:
                            ref_prof = self.mgr.find_profile(ref_eid)
                            if not ref_prof:
                                raise KeyError(f"工作区 '{ref_eid}' 不存在")
                            target_proxy = str(ref_prof.get("proxy") or "").strip()
                    res = await test_proxy_connectivity(target_proxy)
                    await self._send_json(writer, 200, res)
                elif method == "POST" and path == "/api/panel/open":
                    ok = await self.mgr.open_panel_window()
                    await self._send_json(writer, 200, {"ok": ok})
                elif path.startswith("/api/profiles/"):
                    rest = [urllib.parse.unquote(s) for s in path[len("/api/profiles/") :].strip("/").split("/") if s]
                    if len(rest) == 1 and method == "GET":
                        async with self.mgr.state_lock:
                            prof_ref = self.mgr.find_profile(rest[0])
                            if not prof_ref:
                                raise KeyError(f"工作区 '{rest[0]}' 不存在")
                            prof = dict(prof_ref)
                            act_id = self.mgr.state.get("agent_active_id") or ""
                        await self._send_json(writer, 200, await self.mgr.serialize_profile(prof, act_id, include_tabs=True))
                    elif len(rest) == 1 and method in ("PATCH", "PUT"):
                        payload = self._parse_json_body(raw_body)
                        prof = await self.mgr.update_profile(rest[0], payload)
                        pub_prof = await self.mgr.serialize_profile(prof, self.mgr.state.get("agent_active_id") or "")
                        await self._send_json(writer, 200, {"ok": True, "profile": pub_prof})
                    elif len(rest) == 1 and method == "DELETE":
                        await self.mgr.delete_profile(rest[0])
                        await self._send_json(writer, 200, {"ok": True})
                    elif len(rest) == 2 and method == "POST":
                        eid, action = rest
                        if action == "start":
                            await self.mgr.start_profile(eid, focus_window=True)
                            await self._send_json(writer, 200, {"ok": True})
                        elif action == "stop":
                            await self.mgr.stop_profile(eid)
                            await self._send_json(writer, 200, {"ok": True})
                        elif action == "restart":
                            await self.mgr.restart_profile(eid)
                            await self._send_json(writer, 200, {"ok": True})
                        elif action == "focus":
                            focused = await self.mgr.focus_profile_window(eid)
                            await self._send_json(writer, 200, {"ok": focused})
                        elif action == "activate":
                            res = await self.mgr.activate_for_agent(eid, auto_start=True, allow_auto_grant=True)
                            await self._send_json(writer, 200, res)
                        elif action == "resume":
                            res = await self.mgr.admin_resume_profile(eid)
                            await self._send_json(writer, 200, res)
                        elif action == "handoff":
                            payload = self._parse_json_body(raw_body)
                            res = await self.mgr.admin_handoff_profile(eid, payload)
                            await self._send_json(writer, 200, res)
                        elif action == "force-release":
                            res = await self.mgr.admin_force_release(eid)
                            await self._send_json(writer, 200, res)
                        elif action == "open-check":
                            res = await self.mgr.open_check_tab(eid)
                            await self._send_json(writer, 200, res)
                        else:
                            await self._send_json(writer, 404, {"ok": False, "error": f"未知动作: {action}", "error_code": "NOT_FOUND"})
                    else:
                        await self._send_json(writer, 404, {"ok": False, "error": "路由不存在", "error_code": "NOT_FOUND"})
                else:
                    await self._send_json(writer, 404, {"ok": False, "error": "路由不存在", "error_code": "NOT_FOUND"})
                return

            await self._send_json(writer, 404, {"ok": False, "error": "Not Found", "error_code": "NOT_FOUND"})
        except UnauthorizedError as exc:
            await self._send_json(writer, 401, {"ok": False, "error": str(exc), "error_code": exc.error_code})
        except CSRFError as exc:
            await self._send_json(writer, 403, {"ok": False, "error": str(exc), "error_code": exc.error_code})
        except PermissionError as exc:
            await self._send_json(writer, 403, {"ok": False, "error": str(exc), "error_code": "FORBIDDEN"})
        except KeyError as exc:
            await self._send_json(writer, 404, {"ok": False, "error": str(exc).strip("'"), "error_code": "NOT_FOUND"})
        except ValueError as exc:
            await self._send_json(writer, 400, {"ok": False, "error": str(exc), "error_code": "BAD_REQUEST"})
        except ConflictError as exc:
            await self._send_json(writer, 409, {"ok": False, "error": str(exc), "error_code": exc.error_code, **exc.extra})
        except LockedError as exc:
            await self._send_json(writer, 423, {"ok": False, "error": str(exc), "error_code": exc.error_code, **exc.extra})
        except RateLimitError as exc:
            await self._send_json(
                writer,
                429,
                {"ok": False, "error": str(exc), "error_code": exc.error_code, "retry_after": exc.retry_after},
                extra_headers=[("Retry-After", str(exc.retry_after))],
            )
        except Exception as exc:
            log(f"HTTP 处理异常: {exc}")
            await self._send_json(writer, 500, {"ok": False, "error": str(exc)})
        finally:
            try:
                if not writer.is_closing():
                    writer.close()
            except Exception:
                pass


async def main() -> int:
    mgr = FingerprintManager()
    mgr.load_or_init_state()

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _on_signal(sig_name: str):
        log(f"捕获信号 {sig_name}")
        stop_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _on_signal, sig.name)
        except NotImplementedError:
            pass

    http_srv = AsyncHTTPServer(mgr)
    server = await asyncio.start_server(http_srv.handle, host=MANAGER_HOST, port=MANAGER_PORT, reuse_address=True)
    log(f"工作台 HTTP 服务已监听 {MANAGER_HOST}:{MANAGER_PORT}")
    decor_task = asyncio.create_task(mgr.run_decor_loop())

    for prof in mgr.state.get("profiles", []):
        if prof.get("auto_start"):
            try:
                await mgr.start_profile(prof["id"], focus_window=(prof["id"] == mgr.state.get("agent_active_id")))
            except Exception as exc:
                log(f"自动启动工作区 {prof['id']} 失败: {exc}")

    await stop_event.wait()
    decor_task.cancel()
    server.close()
    await server.wait_closed()
    await mgr.shutdown_all()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        sys.exit(0)
