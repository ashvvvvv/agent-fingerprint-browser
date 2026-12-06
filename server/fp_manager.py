#!/usr/bin/env python3
"""Multi-profile manager & authenticated proxy relay for fingerprint-browser (PID 1).

Thin CLI entrypoint and backwards-compatible facade over `fp_manager_pkg`.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import signal
import sys
import time
import types

_SELF_MOD = sys.modules.get(__name__)
if _SELF_MOD is not None and type(_SELF_MOD) is not types.ModuleType:
    _SELF_MOD.__class__ = types.ModuleType

_SERVER_DIR = str(Path(__file__).resolve().parent)
if _SERVER_DIR not in sys.path:
    sys.path.insert(0, _SERVER_DIR)

import fp_manager_pkg  # noqa: E402

if globals().get("_FP_RELOAD_GUARD"):
    fp_manager_pkg.reload_package()
_FP_RELOAD_GUARD = True

from fp_manager_pkg import (  # noqa: E402
    config as _cfg,
    x11_bridge as _x11,
    proxy_parser as _proxy_parser,
    singbox_relay as _singbox,
    fingerprint_env as _fp_env,
    browser_engine as _engine,
    ui_assets as _ui,
    manager as _mgr,
    http_server as _http,
)

# Re-export configuration constants, exceptions, and helper functions
PROFILE_ROOT = _cfg.PROFILE_ROOT
MANAGER_DIR = _cfg.MANAGER_DIR
ENVS_DIR = _cfg.ENVS_DIR
PROFILES_FILE = _cfg.PROFILES_FILE
MANAGER_HOST = _cfg.MANAGER_HOST
MANAGER_PORT = _cfg.MANAGER_PORT
PUBLIC_GATEWAY_URL = _cfg.PUBLIC_GATEWAY_URL
DEFAULT_SEED = _cfg.DEFAULT_SEED
DEFAULT_PLATFORM = _cfg.DEFAULT_PLATFORM
DEFAULT_LANG = _cfg.DEFAULT_LANG
DEFAULT_TIMEZONE = _cfg.DEFAULT_TIMEZONE
GL_BACKEND = _cfg.GL_BACKEND
CHROME_BIN = _cfg.CHROME_BIN
SINGBOX_BIN = _cfg.SINGBOX_BIN
XRAY_BIN = _cfg.XRAY_BIN
SINGBOX_TMP_DIR = _cfg.SINGBOX_TMP_DIR
INTERNAL_TOKEN_FILE = _cfg.INTERNAL_TOKEN_FILE
INTERNAL_TOKEN_PATH = _cfg.INTERNAL_TOKEN_PATH
VNC_SECRET_FILE = _cfg.VNC_SECRET_FILE
ADMIN_SESSION_COOKIE = _cfg.ADMIN_SESSION_COOKIE
ADMIN_SESSION_TTL_SEC = _cfg.ADMIN_SESSION_TTL_SEC
ADMIN_COOKIE_REFRESH_INTERVAL_SEC = _cfg.ADMIN_COOKIE_REFRESH_INTERVAL_SEC
LOGIN_RL_WINDOW_SEC = _cfg.LOGIN_RL_WINDOW_SEC
LOGIN_RL_MAX_FAILS = _cfg.LOGIN_RL_MAX_FAILS
LOGIN_RL_GLOBAL_MAX_FAILS = _cfg.LOGIN_RL_GLOBAL_MAX_FAILS
LOGIN_RL_MAX_KEYS = _cfg.LOGIN_RL_MAX_KEYS
DESKTOP_TICKET_TTL_SEC = _cfg.DESKTOP_TICKET_TTL_SEC
IMPLICIT_WS_ACQUIRE_TIMEOUT_SEC = _cfg.IMPLICIT_WS_ACQUIRE_TIMEOUT_SEC
IMPLICIT_WS_HANDSHAKE_TIMEOUT_SEC = _cfg.IMPLICIT_WS_HANDSHAKE_TIMEOUT_SEC
IMPLICIT_WS_HTTP_WRITE_TIMEOUT_SEC = _cfg.IMPLICIT_WS_HTTP_WRITE_TIMEOUT_SEC
IMPLICIT_WS_MISSING_GRACE_SEC = _cfg.IMPLICIT_WS_MISSING_GRACE_SEC
IMPLICIT_WS_TTL_SEC = _cfg.IMPLICIT_WS_TTL_SEC
CLAIM_IDEMPOTENCY_TTL_SEC = _cfg.CLAIM_IDEMPOTENCY_TTL_SEC
MAX_READONLY_LEASES_PER_ENV = _cfg.MAX_READONLY_LEASES_PER_ENV
CDP_PORT_MIN = _cfg.CDP_PORT_MIN
CDP_PORT_MAX = _cfg.CDP_PORT_MAX
FP_CDP_BIND_ADDR = _cfg.FP_CDP_BIND_ADDR
RELAY_PORT_OFFSET = _cfg.RELAY_PORT_OFFSET
ENV_ID_RE = _cfg.ENV_ID_RE
ALLOWED_PLATFORMS = _cfg.ALLOWED_PLATFORMS
ALLOWED_DPRS = _cfg.ALLOWED_DPRS
DEFAULT_DPR = _cfg.DEFAULT_DPR
DEFAULT_WINDOW_SIZE = _cfg.DEFAULT_WINDOW_SIZE
ALLOWED_MEDIA_DEVICE_MODES = _cfg.ALLOWED_MEDIA_DEVICE_MODES
DEFAULT_MEDIA_DEVICE_MODE = _cfg.DEFAULT_MEDIA_DEVICE_MODE
FP_BROWSER_ENGINE = _cfg.FP_BROWSER_ENGINE
FP_BROWSER_USER = _cfg.FP_BROWSER_USER
FP_USE_SANDBOX = _cfg.FP_USE_SANDBOX
FP_APOSTATE_NOISE = _cfg.FP_APOSTATE_NOISE
FP_APOSTATE_ANCHOR = _cfg.FP_APOSTATE_ANCHOR
FP_DISABLE_SPOOFING = _cfg.FP_DISABLE_SPOOFING
FP_HARDWARE_CONCURRENCY_CHOICES = _cfg.FP_HARDWARE_CONCURRENCY_CHOICES
TASKBAR_HEIGHT_PX = _cfg.TASKBAR_HEIGHT_PX
WINDOW_SIZE_RE = _cfg.WINDOW_SIZE_RE
DECOR_BIN = _cfg.DECOR_BIN
PALETTE_LIST = _cfg.PALETTE_LIST
COLOR_MAP = _cfg.COLOR_MAP
MAX_TAGS_PER_ENV = _cfg.MAX_TAGS_PER_ENV
MAX_TAG_LEN = _cfg.MAX_TAG_LEN
HANDOFF_REASON_LABELS = _cfg.HANDOFF_REASON_LABELS
REASON_KEY_RE = _cfg.REASON_KEY_RE

_scrubbed_child_env = _cfg._scrubbed_child_env
normalize_cdp_bind_addr = _cfg.normalize_cdp_bind_addr
reload_from_env = _cfg.reload_from_env
normalize_tags = _cfg.normalize_tags
normalize_color = _cfg.normalize_color
resolve_color_hex = _cfg.resolve_color_hex
hex_to_skcolor = _cfg.hex_to_skcolor
utc_now_iso = _cfg.utc_now_iso
utc_offset_iso = _cfg.utc_offset_iso
UnauthorizedError = _cfg.UnauthorizedError
CSRFError = _cfg.CSRFError
ConflictError = _cfg.ConflictError
LockedError = _cfg.LockedError
RateLimitError = _cfg.RateLimitError
load_or_init_internal_token = _cfg.load_or_init_internal_token
load_and_unlink_vnc_secret = _cfg.load_and_unlink_vnc_secret
_sanitize_next_path = _cfg._sanitize_next_path
_build_active_tab = _cfg._build_active_tab
_http_json_sync = _cfg._http_json_sync
_atomic_write_json = _cfg._atomic_write_json
log = _cfg.log

# Proxy parsing & sing-box relay
ALLOWED_PROXY_SCHEMES = _proxy_parser.ALLOWED_PROXY_SCHEMES
ALWAYS_MASK_SCHEMES = _proxy_parser.ALWAYS_MASK_SCHEMES
SS_SUPPORTED_METHODS = _proxy_parser.SS_SUPPORTED_METHODS
SCHEME_PREFIX_RE = _proxy_parser.SCHEME_PREFIX_RE
parse_proxy_url = _proxy_parser.parse_proxy_url
mask_proxy_url = _proxy_parser.mask_proxy_url
build_singbox_config = _proxy_parser.build_singbox_config
build_xray_config = _proxy_parser.build_xray_config
build_relay_config = _proxy_parser.build_relay_config
SingBoxRelay = _singbox.SingBoxRelay
LocalProxyRelay = _singbox.LocalProxyRelay
test_proxy_connectivity = _singbox.test_proxy_connectivity

# Fingerprint environment, display & fontconfig
extract_primary_lang = _fp_env.extract_primary_lang
build_accept_languages = _fp_env.build_accept_languages
build_posix_locale = _fp_env.build_posix_locale
normalize_dpr = _fp_env.normalize_dpr
_norm_locale_key = _fp_env._norm_locale_key
_get_installed_glibc_locales = _fp_env._get_installed_glibc_locales
build_child_locale_env = _fp_env.build_child_locale_env
normalize_media_device_mode = _fp_env.normalize_media_device_mode
get_desktop_screen_size = _fp_env.get_desktop_screen_size
normalize_window_size = _fp_env.normalize_window_size
parse_window_size = _fp_env.parse_window_size
compute_host_device_memory_gb = _fp_env.compute_host_device_memory_gb
derive_hardware_concurrency = _fp_env.derive_hardware_concurrency
compute_effective_display = _fp_env.compute_effective_display
build_platform_fontconfig_xml = _fp_env.build_platform_fontconfig_xml
ensure_platform_fontconfig = _fp_env.ensure_platform_fontconfig

# Pluggable Chromium engine adapter
BrowserLaunchSpec = _engine.BrowserLaunchSpec
BrowserEngineAdapter = _engine.BrowserEngineAdapter
ApostateChromiumEngine = _engine.ApostateChromiumEngine
AdryfishChromiumEngine = _engine.AdryfishChromiumEngine
CdpBridgeForwarder = _engine.CdpBridgeForwarder
discover_bridge_bind_ips = _engine.discover_bridge_bind_ips
get_browser_engine = _engine.get_browser_engine
register_browser_engine = _engine.register_browser_engine
_sanitize_profile_before_launch = _engine._sanitize_profile_before_launch

# X11 bridge
_x11_sync_handoff_sync = _x11._x11_sync_handoff_sync
_query_x11_screen_size = _x11._query_x11_screen_size

# Manager, HTTP server & static assets
ProfileRuntime = _mgr.ProfileRuntime
FingerprintManager = _mgr.FingerprintManager
CONSOLE_FAVICON_SVG = _ui.CONSOLE_FAVICON_SVG
WEB_UI_HTML = _ui.WEB_UI_HTML
FP_CHECK_HTML = _ui.FP_CHECK_HTML
AsyncHTTPServer = _http.AsyncHTTPServer
main = _http.main


class _FacadeModule(types.ModuleType):
    """Propagates attribute assignments & mock.patch.object overrides into fp_manager_pkg submodules."""

    def __setattr__(self, name: str, value: object) -> None:
        super().__setattr__(name, value)
        if name.startswith("__") and name.endswith("__"):
            return
        if name == "INTERNAL_TOKEN_FILE":
            super().__setattr__("INTERNAL_TOKEN_PATH", value)
            _cfg.INTERNAL_TOKEN_PATH = value
        elif name == "INTERNAL_TOKEN_PATH":
            super().__setattr__("INTERNAL_TOKEN_FILE", value)
            _cfg.INTERNAL_TOKEN_FILE = value
        elif name == "SingBoxRelay":
            super().__setattr__("LocalProxyRelay", value)
            _singbox.LocalProxyRelay = value
        if name in fp_manager_pkg.__dict__:
            setattr(fp_manager_pkg, name, value)
        for mod in fp_manager_pkg.SUBMODULES:
            if name in mod.__dict__:
                setattr(mod, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        if name.startswith("__") and name.endswith("__"):
            return
        if name in fp_manager_pkg.__dict__:
            delattr(fp_manager_pkg, name)
        for mod in fp_manager_pkg.SUBMODULES:
            if name in mod.__dict__:
                delattr(mod, name)


if __name__ in sys.modules:
    sys.modules[__name__].__class__ = _FacadeModule


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        sys.exit(0)
