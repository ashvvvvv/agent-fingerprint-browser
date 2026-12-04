"""Modular backend package for the multi-profile fingerprint browser manager."""

from __future__ import annotations

import importlib

from . import (
    config,
    x11_bridge,
    proxy_parser,
    singbox_relay,
    fingerprint_env,
    browser_engine,
    ui_assets,
    auth,
    handoff,
    agent_lease,
    manager,
    http_server,
)

SUBMODULES = (
    config,
    x11_bridge,
    proxy_parser,
    singbox_relay,
    fingerprint_env,
    browser_engine,
    ui_assets,
    auth,
    handoff,
    agent_lease,
    manager,
    http_server,
)


def _bind_exports() -> None:
    """Bind or refresh top-level convenience exports from submodules."""
    globals().update({
        "AdryfishChromiumEngine": browser_engine.AdryfishChromiumEngine,
        "ApostateChromiumEngine": browser_engine.ApostateChromiumEngine,
        "BrowserEngineAdapter": browser_engine.BrowserEngineAdapter,
        "BrowserLaunchSpec": browser_engine.BrowserLaunchSpec,
        "_sanitize_profile_before_launch": browser_engine._sanitize_profile_before_launch,
        "get_browser_engine": browser_engine.get_browser_engine,
        "register_browser_engine": browser_engine.register_browser_engine,
        "ConflictError": config.ConflictError,
        "CSRFError": config.CSRFError,
        "LockedError": config.LockedError,
        "RateLimitError": config.RateLimitError,
        "UnauthorizedError": config.UnauthorizedError,
        "load_and_unlink_vnc_secret": config.load_and_unlink_vnc_secret,
        "load_or_init_internal_token": config.load_or_init_internal_token,
        "log": config.log,
        "normalize_color": config.normalize_color,
        "normalize_tags": config.normalize_tags,
        "resolve_color_hex": config.resolve_color_hex,
        "build_accept_languages": fingerprint_env.build_accept_languages,
        "build_child_locale_env": fingerprint_env.build_child_locale_env,
        "build_platform_fontconfig_xml": fingerprint_env.build_platform_fontconfig_xml,
        "build_posix_locale": fingerprint_env.build_posix_locale,
        "compute_effective_display": fingerprint_env.compute_effective_display,
        "compute_host_device_memory_gb": fingerprint_env.compute_host_device_memory_gb,
        "derive_hardware_concurrency": fingerprint_env.derive_hardware_concurrency,
        "ensure_platform_fontconfig": fingerprint_env.ensure_platform_fontconfig,
        "extract_primary_lang": fingerprint_env.extract_primary_lang,
        "get_desktop_screen_size": fingerprint_env.get_desktop_screen_size,
        "normalize_dpr": fingerprint_env.normalize_dpr,
        "normalize_media_device_mode": fingerprint_env.normalize_media_device_mode,
        "normalize_window_size": fingerprint_env.normalize_window_size,
        "parse_window_size": fingerprint_env.parse_window_size,
        "AsyncHTTPServer": http_server.AsyncHTTPServer,
        "main": http_server.main,
        "FingerprintManager": manager.FingerprintManager,
        "ProfileRuntime": manager.ProfileRuntime,
        "build_relay_config": proxy_parser.build_relay_config,
        "build_singbox_config": proxy_parser.build_singbox_config,
        "build_xray_config": proxy_parser.build_xray_config,
        "mask_proxy_url": proxy_parser.mask_proxy_url,
        "parse_proxy_url": proxy_parser.parse_proxy_url,
        "LocalProxyRelay": singbox_relay.LocalProxyRelay,
        "SingBoxRelay": singbox_relay.SingBoxRelay,
        "test_proxy_connectivity": singbox_relay.test_proxy_connectivity,
        "CONSOLE_FAVICON_SVG": ui_assets.CONSOLE_FAVICON_SVG,
        "FP_CHECK_HTML": ui_assets.FP_CHECK_HTML,
        "WEB_UI_HTML": ui_assets.WEB_UI_HTML,
        "_x11_sync_handoff_sync": x11_bridge._x11_sync_handoff_sync,
    })


def reload_package() -> None:
    """Reload all submodules in strict topological dependency order and refresh package exports."""
    for mod in SUBMODULES:
        importlib.reload(mod)
    _bind_exports()


_bind_exports()

__all__ = [
    "SUBMODULES",
    "reload_package",
    "FingerprintManager",
    "ProfileRuntime",
    "AsyncHTTPServer",
    "SingBoxRelay",
    "LocalProxyRelay",
    "BrowserEngineAdapter",
    "ApostateChromiumEngine",
    "AdryfishChromiumEngine",
    "BrowserLaunchSpec",
    "get_browser_engine",
    "register_browser_engine",
    "UnauthorizedError",
    "CSRFError",
    "ConflictError",
    "LockedError",
    "RateLimitError",
    "load_or_init_internal_token",
    "load_and_unlink_vnc_secret",
    "normalize_tags",
    "normalize_color",
    "resolve_color_hex",
    "parse_proxy_url",
    "mask_proxy_url",
    "build_singbox_config",
    "build_xray_config",
    "build_relay_config",
    "test_proxy_connectivity",
    "extract_primary_lang",
    "build_accept_languages",
    "build_posix_locale",
    "build_child_locale_env",
    "normalize_dpr",
    "normalize_window_size",
    "parse_window_size",
    "normalize_media_device_mode",
    "get_desktop_screen_size",
    "compute_host_device_memory_gb",
    "derive_hardware_concurrency",
    "compute_effective_display",
    "build_platform_fontconfig_xml",
    "ensure_platform_fontconfig",
    "_sanitize_profile_before_launch",
    "_x11_sync_handoff_sync",
    "CONSOLE_FAVICON_SVG",
    "FP_CHECK_HTML",
    "WEB_UI_HTML",
    "log",
    "main",
]
