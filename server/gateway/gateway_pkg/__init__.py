"""Modular backend package for the authenticated CDP & lease gateway (fp-gateway)."""

from __future__ import annotations

import importlib

from . import (
    config,
    security,
    readonly_scrubber,
    manager_client,
    cdp_proxy,
    frame_capture,
    routes,
)

SUBMODULES = (
    config,
    security,
    readonly_scrubber,
    manager_client,
    cdp_proxy,
    frame_capture,
    routes,
)


def _bind_exports() -> None:
    globals().update({
        "ActiveWSConn": config.ActiveWSConn,
        "HTTPLocked": config.HTTPLocked,
        "resolve_cdp_token": config.resolve_cdp_token,
        "resolve_internal_token": config.resolve_internal_token,
        "public_http_base": config.public_http_base,
        "build_leased_urls": config.build_leased_urls,
        "validate_env_id": config.validate_env_id,
        "validate_cdp_rest": config.validate_cdp_rest,
        "rewrite_cdp_json": config.rewrite_cdp_json,
        "sanitize_profile_for_agent": config.sanitize_profile_for_agent,
        "check_token": security.check_token,
        "is_cdp_http_write_request": security.is_cdp_http_write_request,
        "extract_lease_id": security.extract_lease_id,
        "authorize_cdp_target": manager_client.authorize_cdp_target,
        "ws_acquire_target": manager_client.ws_acquire_target,
        "ws_release_target": manager_client.ws_release_target,
        "probe_viewport_for_profile": manager_client.probe_viewport_for_profile,
        "close_env_websockets": manager_client.close_env_websockets,
        "sync_ws_presence_once": manager_client.sync_ws_presence_once,
        "ws_sync_loop": manager_client.ws_sync_loop,
        "proxy_cdp": cdp_proxy.proxy_cdp,
        "create_app": routes.create_app,
        "main": routes.main,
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
    "ActiveWSConn",
    "HTTPLocked",
    "resolve_cdp_token",
    "resolve_internal_token",
    "public_http_base",
    "build_leased_urls",
    "validate_env_id",
    "validate_cdp_rest",
    "rewrite_cdp_json",
    "sanitize_profile_for_agent",
    "check_token",
    "is_cdp_http_write_request",
    "extract_lease_id",
    "authorize_cdp_target",
    "ws_acquire_target",
    "ws_release_target",
    "probe_viewport_for_profile",
    "close_env_websockets",
    "sync_ws_presence_once",
    "ws_sync_loop",
    "proxy_cdp",
    "create_app",
    "main",
]
