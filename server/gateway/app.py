#!/usr/bin/env python3
"""Authenticated CDP & lease gateway entrypoint (thin backwards-compatible facade over `gateway_pkg`)."""

from __future__ import annotations

from pathlib import Path
import sys
import types

_SELF_MOD = sys.modules.get(__name__)
if _SELF_MOD is not None and type(_SELF_MOD) is not types.ModuleType:
    _SELF_MOD.__class__ = types.ModuleType

_GATEWAY_DIR = str(Path(__file__).resolve().parent)
if _GATEWAY_DIR not in sys.path:
    sys.path.insert(0, _GATEWAY_DIR)

import gateway_pkg  # noqa: E402

if globals().get("_GW_RELOAD_GUARD"):
    gateway_pkg.reload_package()
_GW_RELOAD_GUARD = True

from gateway_pkg import (  # noqa: E402
    config as _cfg,
    security as _sec,
    readonly_scrubber as _scrubber,
    manager_client as _mgr,
    cdp_proxy as _proxy,
    routes as _routes,
)

# Configuration & shared types
MANAGER_BASE = _cfg.MANAGER_BASE
CDP_UPSTREAM = _cfg.CDP_UPSTREAM
CDP_UPSTREAM_HOST = _cfg.CDP_UPSTREAM_HOST
PORT = _cfg.PORT
CDP_TOKEN = _cfg.CDP_TOKEN
INTERNAL_TOKEN_FILE = _cfg.INTERNAL_TOKEN_FILE
PUBLIC_WS_BASE = _cfg.PUBLIC_WS_BASE
STEALTH_GUARD = _cfg.STEALTH_GUARD
ENV_ID_RE = _cfg.ENV_ID_RE
_IPV4_ZERO_NET = _cfg._IPV4_ZERO_NET
_MAX_TARGET_MSG_DEPTH = _cfg._MAX_TARGET_MSG_DEPTH
_READONLY_LARGE_FRAME_BYTES = _cfg._READONLY_LARGE_FRAME_BYTES
_READONLY_MAX_INFLIGHT = _cfg._READONLY_MAX_INFLIGHT
_READONLY_INFLIGHT_STALE_SEC = _cfg._READONLY_INFLIGHT_STALE_SEC
_READONLY_MAX_SENSITIVE_NODES = _cfg._READONLY_MAX_SENSITIVE_NODES
_READONLY_SENSITIVE_FRAME_KEYWORDS = _cfg._READONLY_SENSITIVE_FRAME_KEYWORDS
_READONLY_FAST_ID_RE = _cfg._READONLY_FAST_ID_RE
_READONLY_FAST_SID_RE = _cfg._READONLY_FAST_SID_RE
_WS_NAV_FAST_MARKERS = _cfg._WS_NAV_FAST_MARKERS
_WS_STEALTH_FAST_MARKERS = _cfg._WS_STEALTH_FAST_MARKERS
is_stealth_guard_enabled = _cfg.is_stealth_guard_enabled
HOP_BY_HOP = _cfg.HOP_BY_HOP
ALLOWED_PROFILE_ACTIONS = _cfg.ALLOWED_PROFILE_ACTIONS
READONLY_HTTP_JSON_PATHS = _cfg.READONLY_HTTP_JSON_PATHS
READONLY_WS_ALLOWED_METHODS = _cfg.READONLY_WS_ALLOWED_METHODS

HTTPLocked = _cfg.HTTPLocked
ActiveWSConn = _cfg.ActiveWSConn
resolve_cdp_token = _cfg.resolve_cdp_token
resolve_internal_token = _cfg.resolve_internal_token
resolve_cdp_upstream_host = _cfg.resolve_cdp_upstream_host
format_url_host = _cfg.format_url_host
_expected_cdp_token_for_request = _cfg._expected_cdp_token_for_request
_is_valid_configured_public_url = _cfg._is_valid_configured_public_url
_resolve_public_ws_base = _cfg._resolve_public_ws_base
public_http_base = _cfg.public_http_base
build_leased_urls = _cfg.build_leased_urls
validate_env_id = _cfg.validate_env_id
validate_cdp_rest = _cfg.validate_cdp_rest
rewrite_cdp_json = _cfg.rewrite_cdp_json
sanitize_profile_for_agent = _cfg.sanitize_profile_for_agent

# Security & URL filtering
_parse_ipv4_lenient = _sec._parse_ipv4_lenient
_is_loopback_or_unspecified_host = _sec._is_loopback_or_unspecified_host
_is_blocked_internal_host = _sec._is_blocked_internal_host
_read_proc_net_route_gateways = _sec._read_proc_net_route_gateways
refresh_internal_host_ips = _sec.refresh_internal_host_ips
_check_navigation_url = _sec._check_navigation_url
_check_cdp_ws_navigation_url = _sec._check_cdp_ws_navigation_url
check_token = _sec.check_token
is_cdp_http_write_request = _sec.is_cdp_http_write_request
extract_lease_id = _sec.extract_lease_id

# Read-only CDP scrubber
_check_readonly_cdp_payload = _scrubber._check_readonly_cdp_payload
_extract_readonly_inflight_keys = _scrubber._extract_readonly_inflight_keys
_pop_fastpath_inflight_ids = _scrubber._pop_fastpath_inflight_ids
_scrub_dom_snapshot_result = _scrubber._scrub_dom_snapshot_result
_scrub_dom_node = _scrubber._scrub_dom_node
_scrub_readonly_message = _scrubber._scrub_readonly_message
_scrub_readonly_frame_sync = _scrubber._scrub_readonly_frame_sync

# Manager client & WS presence sync
_mgr_base = _mgr._mgr_base
_mgr_headers = _mgr._mgr_headers
_raise_for_manager_error = _mgr._raise_for_manager_error
authorize_cdp_target = _mgr.authorize_cdp_target
ws_acquire_target = _mgr.ws_acquire_target
ws_release_target = _mgr.ws_release_target
_extract_viewport_dpr = _mgr._extract_viewport_dpr
_rewrite_cdp_upstream_ws_url = _mgr._rewrite_cdp_upstream_ws_url
probe_viewport_for_profile = _mgr.probe_viewport_for_profile
close_env_websockets = _mgr.close_env_websockets
sync_ws_presence_once = _mgr.sync_ws_presence_once
ws_sync_loop = _mgr.ws_sync_loop

# Proxy & HTTP routes
_check_cdp_ws_stealth_guard = _proxy._check_cdp_ws_stealth_guard
proxy_cdp = _proxy.proxy_cdp
upstream_error_middleware = _routes.upstream_error_middleware
healthz = _routes.healthz
api_health = _routes.api_health
api_profiles = _routes.api_profiles
api_pool_claim = _routes.api_pool_claim
api_profile_detail = _routes.api_profile_detail
api_wait_resume = _routes.api_wait_resume
api_profile_action = _routes.api_profile_action
on_startup = _routes.on_startup
on_shutdown = _routes.on_shutdown
on_cleanup = _routes.on_cleanup
create_app = _routes.create_app
main = _routes.main


class _FacadeModule(types.ModuleType):
    """Propagates attribute assignments & mock.patch.object overrides into gateway_pkg submodules."""

    def __setattr__(self, name: str, value: object) -> None:
        super().__setattr__(name, value)
        if name.startswith("__") and name.endswith("__"):
            return
        if name in gateway_pkg.__dict__:
            setattr(gateway_pkg, name, value)
        for mod in gateway_pkg.SUBMODULES:
            if name in mod.__dict__:
                setattr(mod, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        if name.startswith("__") and name.endswith("__"):
            return
        if name in gateway_pkg.__dict__:
            delattr(gateway_pkg, name)
        for mod in gateway_pkg.SUBMODULES:
            if name in mod.__dict__:
                delattr(mod, name)


if __name__ in sys.modules:
    sys.modules[__name__].__class__ = _FacadeModule


if __name__ == "__main__":
    main()
