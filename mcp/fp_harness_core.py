#!/usr/bin/env python3
"""
fp_harness_core.py — Native lightweight CDP workspace execution core.

Thin backwards-compatible facade over the modular `fp_harness_pkg` package.
"""

from __future__ import annotations

from pathlib import Path
import sys
import types

_SELF_MOD = sys.modules.get(__name__)
if _SELF_MOD is not None and type(_SELF_MOD) is not types.ModuleType:
    _SELF_MOD.__class__ = types.ModuleType

_MCP_DIR = str(Path(__file__).resolve().parent)
if _MCP_DIR not in sys.path:
    sys.path.insert(0, _MCP_DIR)

import fp_harness_pkg  # noqa: E402

if globals().get("_FPH_RELOAD_GUARD"):
    fp_harness_pkg.reload_package()
_FPH_RELOAD_GUARD = True

from fp_harness_pkg import (  # noqa: E402
    constants as _const,
    config as _cfg,
    http_client as _http,
    cdp_session as _cdp,
    input_dispatch as _inp,
    observation as _obs,
    som_renderer as _som,
    vision as _vision,
    lease_mixin as _lease,
    harness as _harness,
)

# Constants & models
BACKOFF_DELAYS = _const.BACKOFF_DELAYS
TRANSIENT_NET_ERROR_SUBSTRINGS = _const.TRANSIENT_NET_ERROR_SUBSTRINGS
TRANSIENT_HTTP_TITLE_PATTERNS = _const.TRANSIENT_HTTP_TITLE_PATTERNS
INTERACTIVE_AX_ROLES = _const.INTERACTIVE_AX_ROLES
INTERACTIVE_HTML_TAGS = _const.INTERACTIVE_HTML_TAGS
VALID_COORD_SPACES = _const.VALID_COORD_SPACES
VALID_HANDOFF_REASONS = _const.VALID_HANDOFF_REASONS
READONLY_WS_ALLOWED_METHODS = _const.READONLY_WS_ALLOWED_METHODS
COLOR_BUTTON = _const.COLOR_BUTTON
COLOR_INPUT = _const.COLOR_INPUT
COLOR_LINK = _const.COLOR_LINK
ENV_ID_RE = _const.ENV_ID_RE
_TAG_SPLIT_RE = _const._TAG_SPLIT_RE
_LEASE_ID_RE = _const._LEASE_ID_RE
_GATEWAY_URL_TOKEN_RE = _const._GATEWAY_URL_TOKEN_RE
_BARE_SINGLE_SEG_TOKEN_RE = _const._BARE_SINGLE_SEG_TOKEN_RE

HarnessError = _const.HarnessError
StaleRefError = _const.StaleRefError
CoordValidationError = _const.CoordValidationError
GatewayEndpointConfig = _const.GatewayEndpointConfig
LeaseRecord = _const.LeaseRecord
InteractiveRef = _const.InteractiveRef

# Config & redaction
_extract_cdp_url_from_yaml_text = _cfg._extract_cdp_url_from_yaml_text
load_gateway_config = _cfg.load_gateway_config
_validate_env_id = _cfg._validate_env_id
normalize_tags = _cfg.normalize_tags
redact_secrets = _cfg.redact_secrets
sanitize_public_dict = _cfg.sanitize_public_dict

# HTTP & CDP session
AsyncHTTPClient = _http.AsyncHTTPClient
NativeCDPSession = _cdp.NativeCDPSession

# Input dispatch & coordinate math
quantize_coord = _inp.quantize_coord
compute_shot_css_size = _inp.compute_shot_css_size
_derive_dpr = _inp._derive_dpr
convert_tier3_coords = _inp.convert_tier3_coords
_SPECIAL_KEYS = _inp._SPECIAL_KEYS
_SHIFTED_PUNCT = _inp._SHIFTED_PUNCT
_UNSHIFTED_PUNCT = _inp._UNSHIFTED_PUNCT
_char_key_spec = _inp._char_key_spec
dispatch_mouse_click_sequence = _inp.dispatch_mouse_click_sequence
dispatch_mouse_drag = _inp.dispatch_mouse_drag
dispatch_mouse_down = _inp.dispatch_mouse_down
dispatch_mouse_up = _inp.dispatch_mouse_up
release_mouse_button_safely = _inp.release_mouse_button_safely
dispatch_key_chord = _inp.dispatch_key_chord
dispatch_text_input = _inp.dispatch_text_input

# Observation & SoM rendering
_s_get = _obs._s_get
_parse_ax_map = _obs._parse_ax_map
_extract_candidates_from_snapshot = _obs._extract_candidates_from_snapshot
_is_related_in_dom = _obs._is_related_in_dom
cull_occluded_refs = _obs.cull_occluded_refs
detect_passive_compliance_gate = _obs.detect_passive_compliance_gate
_load_som_font = _som._load_som_font
_rect_overlap_ratio = _som._rect_overlap_ratio
render_out_of_band_som_png = _som.render_out_of_band_som_png

# Precision vision helpers (region crop/zoom/grid, frame composites, cell motion stats)
DEFAULT_COMPOSITES = _vision.DEFAULT_COMPOSITES
COMPOSITE_STYLES = _vision.COMPOSITE_STYLES
STYLE_DESCRIPTIONS = _vision.STYLE_DESCRIPTIONS
decode_png = _vision.decode_png
encode_png = _vision.encode_png
render_region = _vision.render_region
render_composites = _vision.render_composites
cell_motion_stats = _vision.cell_motion_stats
draw_coordinate_grid = _vision.draw_coordinate_grid
draw_cell_grid = _vision.draw_cell_grid

# Main orchestrator
HarnessLeaseMixin = _lease.HarnessLeaseMixin
BrowserHarnessCore = _harness.BrowserHarnessCore


class _FacadeModule(types.ModuleType):
    """Propagates attribute assignments & mock.patch.object overrides into fp_harness_pkg submodules."""

    def __setattr__(self, name: str, value: object) -> None:
        super().__setattr__(name, value)
        if name.startswith("__") and name.endswith("__"):
            return
        if name in fp_harness_pkg.__dict__:
            setattr(fp_harness_pkg, name, value)
        for mod in fp_harness_pkg.SUBMODULES:
            if name in mod.__dict__:
                setattr(mod, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        if name.startswith("__") and name.endswith("__"):
            return
        if name in fp_harness_pkg.__dict__:
            delattr(fp_harness_pkg, name)
        for mod in fp_harness_pkg.SUBMODULES:
            if name in mod.__dict__:
                delattr(mod, name)


if __name__ in sys.modules:
    sys.modules[__name__].__class__ = _FacadeModule
