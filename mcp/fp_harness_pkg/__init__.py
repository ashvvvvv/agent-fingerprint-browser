"""Modular native CDP workspace execution package for fp-browser MCP."""

from __future__ import annotations

import importlib

from . import (
    constants,
    config,
    http_client,
    cdp_session,
    input_dispatch,
    observation,
    som_renderer,
    motion,
    vision,
    frame_stream,
    lease_mixin,
    vision_mixin,
    harness,
)

SUBMODULES = (
    constants,
    config,
    http_client,
    cdp_session,
    input_dispatch,
    observation,
    som_renderer,
    motion,
    vision,
    frame_stream,
    lease_mixin,
    vision_mixin,
    harness,
)


def _bind_exports() -> None:
    globals().update({
        "HarnessError": constants.HarnessError,
        "StaleRefError": constants.StaleRefError,
        "CoordValidationError": constants.CoordValidationError,
        "GatewayEndpointConfig": constants.GatewayEndpointConfig,
        "LeaseRecord": constants.LeaseRecord,
        "InteractiveRef": constants.InteractiveRef,
        "load_gateway_config": config.load_gateway_config,
        "normalize_tags": config.normalize_tags,
        "redact_secrets": config.redact_secrets,
        "sanitize_public_dict": config.sanitize_public_dict,
        "AsyncHTTPClient": http_client.AsyncHTTPClient,
        "NativeCDPSession": cdp_session.NativeCDPSession,
        "quantize_coord": input_dispatch.quantize_coord,
        "compute_shot_css_size": input_dispatch.compute_shot_css_size,
        "convert_tier3_coords": input_dispatch.convert_tier3_coords,
        "dispatch_mouse_click_sequence": input_dispatch.dispatch_mouse_click_sequence,
        "dispatch_mouse_drag": input_dispatch.dispatch_mouse_drag,
        "dispatch_mouse_down": input_dispatch.dispatch_mouse_down,
        "dispatch_mouse_up": input_dispatch.dispatch_mouse_up,
        "release_mouse_button_safely": input_dispatch.release_mouse_button_safely,
        "dispatch_key_chord": input_dispatch.dispatch_key_chord,
        "dispatch_text_input": input_dispatch.dispatch_text_input,
        "cull_occluded_refs": observation.cull_occluded_refs,
        "detect_passive_compliance_gate": observation.detect_passive_compliance_gate,
        "render_out_of_band_som_png": som_renderer.render_out_of_band_som_png,
        "COMPOSITE_STYLES": vision.COMPOSITE_STYLES,
        "render_region": vision.render_region,
        "render_composites": vision.render_composites,
        "cell_motion_stats": vision.cell_motion_stats,
        "HarnessLeaseMixin": lease_mixin.HarnessLeaseMixin,
        "BrowserHarnessCore": harness.BrowserHarnessCore,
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
    "HarnessError",
    "StaleRefError",
    "CoordValidationError",
    "GatewayEndpointConfig",
    "LeaseRecord",
    "InteractiveRef",
    "load_gateway_config",
    "normalize_tags",
    "redact_secrets",
    "sanitize_public_dict",
    "AsyncHTTPClient",
    "NativeCDPSession",
    "quantize_coord",
    "compute_shot_css_size",
    "convert_tier3_coords",
    "dispatch_mouse_click_sequence",
    "dispatch_mouse_drag",
    "dispatch_mouse_down",
    "dispatch_mouse_up",
    "release_mouse_button_safely",
    "dispatch_key_chord",
    "dispatch_text_input",
    "cull_occluded_refs",
    "detect_passive_compliance_gate",
    "render_out_of_band_som_png",
    "COMPOSITE_STYLES",
    "render_region",
    "render_composites",
    "cell_motion_stats",
    "HarnessLeaseMixin",
    "BrowserHarnessCore",
]
