"""Hermes Agent BrowserProvider plugin for agent-fingerprint-browser."""

from __future__ import annotations

from typing import Any

from .client import (
    FpGatewayClient,
    FpGatewayError,
    GatewayConfig,
    load_gateway_config_or_none,
    normalize_tags,
    redact_secrets,
    validate_env_id,
)
from .provider import (
    ActiveLeasedSession,
    FpBrowserProvider,
    WorkspacePin,
    parse_provider_session_id,
)
from .tools import (
    FP_HANDOFF_SCHEMA,
    FP_WORKSPACES_SCHEMA,
    handle_fp_handoff,
    handle_fp_workspaces,
    register_companion_tools,
)


def register(ctx: Any) -> FpBrowserProvider:
    """Entry point invoked by Hermes Agent's PluginManager."""
    provider = FpBrowserProvider()
    if hasattr(ctx, "register_browser_provider"):
        ctx.register_browser_provider(provider)
    register_companion_tools(ctx, provider)
    if hasattr(ctx, "on_unload"):
        ctx.on_unload(provider.shutdown)
    return provider


__all__ = [
    "ActiveLeasedSession",
    "FP_HANDOFF_SCHEMA",
    "FP_WORKSPACES_SCHEMA",
    "FpBrowserProvider",
    "FpGatewayClient",
    "FpGatewayError",
    "GatewayConfig",
    "WorkspacePin",
    "handle_fp_handoff",
    "handle_fp_workspaces",
    "load_gateway_config_or_none",
    "normalize_tags",
    "parse_provider_session_id",
    "redact_secrets",
    "register",
    "register_companion_tools",
    "validate_env_id",
]
