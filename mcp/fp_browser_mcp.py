#!/usr/bin/env python3
"""
fp_browser_mcp.py — Standard JSON-RPC 2.0 stdio MCP Server for Multi-Workspace Browser Operations.

Protocol features:
- Zero dependency on specific `mcp` SDK versions; pure standard JSON-RPC 2.0 over stdio.
- Auto-detects and replies in matching wire framing:
  1) Newline-delimited JSON (`\\n`) — standard MCP stdio transport.
  2) LSP `Content-Length: <N>\\r\\n\\r\\n` headers.
- Supports MCP protocol versions `2024-11-05` through `2026-07-28` (both `initialize` handshake
  and `server/discover`).
- Concurrent per-request async dispatch so multi-workspace `delegate_task` subagents can operate
  distinct `env_id` workspaces in parallel without head-of-line blocking.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import signal
import sys
import threading
from pathlib import Path
from typing import Any

# Ensure sibling import works regardless of working directory
_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from fp_harness_pkg.batch_validation import ACTION_TYPES  # noqa: E402
from fp_harness_core import (  # noqa: E402
    BrowserHarnessCore,
    HarnessError,
    normalize_tags,
    parse_crop_zoom,
    parse_enhance,
    parse_grid,
    redact_secrets,
    sanitize_public_dict,
)

SERVER_NAME = "fp-browser-mcp"
SERVER_VERSION = "2.0.0"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
_DATE_VER_RE = re.compile(r"\A202\d-\d{2}-\d{2}\Z")
ENV_ID_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,31}\Z")


def _crop_zoom_kwargs(args: dict[str, Any]) -> dict[str, Any]:
    extra: dict[str, Any] = {}
    if args.get("crop") is not None or args.get("zoom") is not None:
        crop, zoom = parse_crop_zoom(args.get("crop"), args.get("zoom"))
        extra.update(crop=crop, zoom=zoom)
    if args.get("enhance") is not None:
        extra["enhance"] = parse_enhance(args.get("enhance"))
    if args.get("grid") is not None:
        extra["grid"] = parse_grid(args.get("grid"))
    return extra
_MAX_LSP_CONTENT_LENGTH = 64 * 1024 * 1024  # 64 MiB
_LSP_HEADER_LINE_RE = re.compile(rb"^[A-Za-z][A-Za-z0-9-]*\s*:")


def _validate_mcp_env_id(raw_eid: Any, *, allow_auto: bool = False) -> str:
    if raw_eid is None:
        if allow_auto:
            return ""
        raise HarnessError("Parameter 'env_id' is required.", "BAD_REQUEST", 400)
    raw = str(raw_eid)
    if "\n" in raw or "\r" in raw:
        raise HarnessError("Invalid 'env_id' format.", "BAD_REQUEST", 400)
    clean = raw.strip()
    if not clean:
        if allow_auto:
            return ""
        raise HarnessError("Parameter 'env_id' is required.", "BAD_REQUEST", 400)
    if allow_auto and clean.lower() == "auto":
        return ""
    if not ENV_ID_RE.fullmatch(clean):
        raise HarnessError("Invalid 'env_id' format.", "BAD_REQUEST", 400)
    return clean


# ---------------------------------------------------------------------------
# Tool Definitions (Provider-Safe JSON Schemas + Gentle Enterprise Wording)
# ---------------------------------------------------------------------------

TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "fp_list_envs",
        "description": (
            "List authorized remote browser workspaces, including workspace ID, display name, "
            "tags (user-defined labels for identifying workspace purpose or account group), "
            "pool_eligible (true = in auto-allocation pool; false = explicit-only account protected from random pool claims), "
            "window border color, running status, availability (free, leased, verifying, "
            "busy_implicit, handoff_pending), active tab summary, viewport dimensions, and "
            "human handoff state. Optionally filter by tag."
        ),
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "tag": {
                    "type": "string",
                    "description": "Optional tag filter (comma-separated for multiple tags) to list only matching authorized workspaces.",
                },
            },
        },
    },
    {
        "name": "fp_claim_env",
        "description": (
            "Claim an exclusive operational lease on a specific authorized browser workspace "
            "(or omit env_id to claim any free pool_eligible workspace from the auto-allocation pool, "
            "optionally filtered by tags; workspaces marked pool_eligible=false require an explicit env_id). "
            "Automatically starts the browser process in the background if stopped without stealing desktop window focus."
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "env_id": {
                    "type": "string",
                    "description": "Target workspace ID (e.g. 'env-01', 'env-02'), or 'auto' to pick a free workspace.",
                },
                "tab_resume": {
                    "type": "string", "pattern": "^tab1_[0-9a-f]{32}$",
                    "description": "Reclaim an exact open tab after restart using TAB_RESUME and explicit env_id. Observe before acting.",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of required workspace tags when claiming from the pool (env_id omitted or 'auto').",
                },
                "owner": {
                    "type": "string",
                    "description": "Short identifier for the worker or task claiming this workspace (e.g. 'worker-a').",
                },
                "purpose": {
                    "type": "string",
                    "description": "Brief summary of the inspection or operational task.",
                },
                "ttl_sec": {
                    "type": "integer",
                    "description": "Lease TTL in seconds (default 120, sliding auto-renewed while active).",
                    "default": 120,
                },
            },
        },
    },
    {
        "name": "fp_observe",
        "description": (
            "Capture a read-only workspace snapshot with page status and "
            "interactive element table (@e1, @e2, ...). Use mode='compact' for fast text-only "
            "inspection, mode='som' to attach an out-of-band annotated screenshot with [N] visual "
            "boxes matching @eN, or mode='raw' for an unannotated screenshot. Optional crop "
            "({x,y,w,h} viewport CSS px) and zoom (1-5) return a magnified region; image_px "
            "coordinates then map inside that crop. Pass mode='raw' with crop/zoom/montage for a "
            "clean image with no [N] boxes (omitting mode upgrades to som and draws marks). Automatically "
            "retries transient network jitter without triggering handoff."
        ),
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "env_id": {
                    "type": "string",
                    "description": "Target workspace ID (e.g. 'env-01').",
                },
                "mode": {
                    "type": "string",
                    "enum": ["compact", "som", "raw"],
                    "default": "compact",
                    "description": "Observation mode: 'compact' (text refs only), 'som' (text + [N] visual marks), or 'raw' (text + clean image; best for crop/zoom puzzle reading).",
                },
                "full_ax": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include a bounded accessibility text summary. Text can be offscreen. Use refs to target visible controls.",
                },
                "max_elements": {
                    "type": "integer",
                    "default": 80,
                    "description": "Maximum number of visible interactive elements to index (10..150).",
                },
                "crop": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {"x": {"type": "number"}, "y": {"type": "number"},
                                           "w": {"type": "number"}, "h": {"type": "number"}},
                            "required": ["x", "y", "w", "h"],
                        },
                        {"type": "string", "enum": ["canvas"]},
                    ],
                    "description": "Optional viewport CSS-px region {x,y,w,h} cropped from the returned image (som/raw), or 'canvas' to crop to the largest detected canvas after the action.",
                },
                "zoom": {
                    "type": "number", "minimum": 1, "maximum": 5,
                    "description": "Upscale factor for the cropped image; defaults to auto (up to 3x) when crop is set.",
                },
                "grid": {
                    "anyOf": [{"type": "boolean"}, {"type": "number", "minimum": 10, "maximum": 200}],
                    "description": "Optional viewport-CSS coordinate grid drawn over the crop/zoom image (true = 25 CSS px step, or a step in CSS px 10-200): lines and edge labels show viewport CSS x/y so click/drag coordinates can be read straight off one image.",
                },
                "enhance": {
                    "type": "string",
                    "description": "Optional image enhancement for crop/montage/zoom: contrast, gray, edges, sharp, invert, vivid (saturation boost for tinted translucent shapes), anomaly (local high-pass for faint ghost outlines) or '+'-joined (e.g. 'sharp' for blurry tiles).",
                },
                "montage": {
                    "anyOf": [
                        {"type": "string"},
                        {
                            "type": "object",
                            "properties": {
                                "boxes": {
                                    "type": "array",
                                    "items": {
                                        "anyOf": [
                                            {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4},
                                            {"type": "object", "properties": {"x": {"type": "number"}, "y": {"type": "number"}, "w": {"type": "number"}, "h": {"type": "number"}}, "required": ["x", "y", "w", "h"]},
                                        ],
                                    },
                                    "description": "1..24 rects to crop and enlarge into one labeled montage.",
                                },
                                "space": {"type": "string", "enum": ["viewport_css", "image_px"], "default": "viewport_css",
                                          "description": "Coordinate space of boxes: viewport CSS px, or pixel coordinates of the previous observation image."},
                                "cols": {"type": "integer", "minimum": 1, "maximum": 8},
                                "cell": {"type": "integer", "minimum": 120, "maximum": 480, "default": 280},
                                "tighten": {"type": "boolean", "default": True,
                                            "description": "boxes mode: shrink each box to its foreground content for tighter, centred cells (false keeps the exact box)."},
                                "grid": {"type": "string"},
                                "detect": {"type": "string", "enum": ["piles"],
                                           "description": "Local CV candidate detection inside the canvas (region: crop, else largest canvas): 'piles' finds the 7 isometric block piles of the 'Select the FOUR shapes that match' puzzle, names the 4 matching piles in the HUD notes, and returns one labeled tile per pile with [MONTAGE] click centers; optional cols/cell/tighten."},
                            },
                        },
                    ],
                    "description": "Return one enlarged labeled tile montage instead of the plain screenshot: 'auto' detects tiles (region: crop, else largest canvas, else viewport), 'ROWSxCOLS' like '4x4', {'boxes': [[x,y,w,h], ...]} to enlarge chosen regions (space=viewport_css|image_px; boxes are tightened to foreground by default; use image_px with coordinates read off the previous crop/zoom image), or {'detect': 'piles'} to auto-detect the 7 isometric block piles of the FOUR-matching-shapes puzzle with local Pillow CV. Implies mode som; click using viewport_css centers listed in [MONTAGE].",
                },
            },
            "required": ["env_id"],
        },
    },
    {
        "name": "fp_act",
        "description": (
            "Start with click, fill, press or scroll on fresh @eN refs. Use scroll with the panel ref for scroll-y/x. "
            "Batch predictable steps and check executed/stopped. Use type=repeat with count/actions (optional stop_on) "
            "for short loops; settle=end defers non-navigating settle to batch end. For scrolling alone use the default "
            "receipt (root offset). Request observe_after=compact for fresh refs. For coordinates specify x, y and "
            "coord_space. If action outcome is unknown, observe the page before retrying; do not replay the batch."
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "env_id": {
                    "type": "string",
                    "description": "Target workspace ID (e.g. 'env-01').",
                },
                "actions": {
                    "type": "array",
                    "description": "Ordered actions. May stop early on navigation, dialog or a failed checkpoint.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "enum": list(ACTION_TYPES),
                                "description": "Prefer wait_until with expect to fixed waits. activate_button sends Enter to a native non-submit button with ref and text expect.",
                            },
                            "modifiers": {
                                "type": "array", "uniqueItems": True,
                                "items": {"type": "string", "enum": ["Alt", "Control", "Meta", "Shift"]},
                                "description": "Modifiers for click, double_click, triple_click, right_click or middle_click.",
                            },
                            "ref": {
                                "type": "string",
                                "description": "Fresh @eN from the latest observation.",
                            },
                            "checked": {
                                "type": "boolean",
                                "description": "set_checked: native checkbox state or true for radio.",
                            },
                            "select_move": {
                                "type": "string", "enum": ["first", "last", "next", "previous"],
                                "description": "move_select: one key on a closed native single-select.",
                            },
                            "expected_label": {
                                "type": "string", "minLength": 1, "maxLength": 160,
                                "description": "move_select: exact target label. No-op if selected. On mismatch observe first.",
                            },
                            "target_ref": {
                                "type": "string",
                                "description": "drag_to: pair drag-source with drop-target or two items in one sort-group. Requires fresh ref, target_ref and expect for the new result. Otherwise use the page's move controls.",
                            },
                            "drop_x_percent": {
                                "type": "number", "minimum": 1, "maximum": 99,
                                "description": "Marked board placement only. Requires drop_y_percent.",
                            },
                            "drop_y_percent": {
                                "type": "number", "minimum": 1, "maximum": 99,
                                "description": "Marked board placement only. Requires drop_x_percent.",
                            },
                            "mark": {
                                "type": "integer",
                                "description": "Visual mark [N] from som.",
                            },
                            "x": {
                                "type": "number",
                                "description": "Horizontal position from left.",
                            },
                            "y": {
                                "type": "number",
                                "description": "Vertical position from top.",
                            },
                            "coord_space": {
                                "type": "string",
                                "enum": ["norm_1000", "image_px", "viewport_css"],
                                "description": "Required with x/y. Normalized 0..1000, screenshot pixels or viewport CSS pixels.",
                            },
                            "from_percent": {
                                "type": "number", "minimum": 0, "maximum": 100,
                                "description": "drag_slider start on a horizontal native range ref, left to right.",
                            },
                            "to_percent": {
                                "type": "number", "minimum": 0, "maximum": 100,
                                "description": "drag_slider end position on the same range. Never use on verification controls.",
                            },
                            "text": {
                                "type": "string",
                                "description": "Text to enter for 'type' or 'fill' actions.",
                            },
                            "control_move": {
                                "type": "string",
                                "enum": ["up", "down", "start", "end", "next", "previous", "first", "last", "close", "activate"],
                                "description": "Focused marked refs with text expect only. scroll_panel: up/down/start/end. menu_key: next/previous/first/last/close/activate.",
                            },
                            "button_focus": {
                                "type": "string", "enum": ["current", "element"], "default": "current",
                                "description": "activate_button: focus by ref (element) or require existing focus (current).",
                            },
                            "focus_mode": {
                                "type": "string", "enum": ["pointer", "element"], "default": "pointer",
                                "description": "element verifies direct field focus. Requires ref and text_mode=insert.",
                            },
                            "text_mode": {
                                "type": "string", "enum": ["keys", "insert"], "default": "keys",
                                "description": "insert for fast plain text, keys for per-key events.",
                            },
                            "clear": {
                                "type": "boolean",
                                "description": "Clear first. Defaults to true for fill, false for type.",
                            },
                            "press_enter": {
                                "type": "boolean",
                                "description": "Press Enter immediately after typing.",
                            },
                            "key": {
                                "type": "string",
                                "description": "Named or single printable ASCII key with optional modifiers, e.g. Enter, Shift+Tab, Control+a.",
                            },
                            "url": {
                                "type": "string",
                                "description": "Destination URL for 'navigate' or 'new_tab'.",
                            },
                            "direction": {
                                "type": "string",
                                "enum": ["down", "up", "left", "right"],
                                "description": "Scroll direction for 'scroll' action.",
                            },
                            "amount": {
                                "type": "integer",
                                "description": "Scroll distance in CSS pixels (default 480).",
                            },
                            "delta_x": {
                                "type": "integer", "minimum": -20000, "maximum": 20000,
                                "description": "Horizontal CSS px. With either delta, the other defaults to 0.",
                            },
                            "delta_y": {
                                "type": "integer", "minimum": -20000, "maximum": 20000,
                                "description": "Vertical CSS px, positive down.",
                            },
                            "wheel_steps": {
                                "type": "integer", "minimum": 1, "maximum": 3, "default": 1,
                                "description": "scroll only: split the same distance for pages that need multiple wheel events.",
                            },
                            "dialog_id": {
                                "type": "string", "pattern": "^[0-9a-f]{12}$",
                                "description": "dismiss_dialog: observed JS dialog ID. Cancels, never accepts.",
                            },
                            "expect_timeout_ms": {
                                "type": "integer", "minimum": 0, "maximum": 8000,
                                "description": "Retry only reads. Default 0 (one check), wait_until requires >0 and defaults to 2000.",
                            },
                            "expect": {
                                "type": "object",
                                "additionalProperties": False,
                                "description": "Optional check after this action, before the next. Stop rather than replay on mismatch.",
                                "properties": {
                                    "origin": {"type": "string", "description": "Exact HTTP(S) origin, including nonstandard port."},
                                    "title_contains": {"type": "string", "description": "Case-insensitive title substring."},
                                    "accessible_text_contains": {
                                        "type": "string", "description": "One label, case-insensitive. Excludes accessible_text_equals."
                                    },
                                    "accessible_text_equals": {
                                        "type": "string", "description": "One trimmed, case-sensitive label. Prefer for counters."
                                    },
                                    "fail_if_accessible_text_equals": {
                                        "type": "string", "description": "Exact failure label overrides success. Requires a positive text condition."
                                    },
                                },
                            },
                            "tab_index": {
                                "type": "integer",
                                "description": "1-based tab index for 'switch_tab'.",
                            },
                            "ms": {
                                "type": "integer",
                                "description": "Wait duration in milliseconds (50..5000) for 'wait' action.",
                            },
                            "from_x": {"type": "number", "description": "drag_xy: start x with from_y, to_x, to_y and coord_space."},
                            "from_y": {"type": "number"},
                            "to_x": {"type": "number"},
                            "to_y": {"type": "number"},
                            "steps": {"type": "integer", "minimum": 2, "maximum": 30, "description": "drag_xy: interpolated move steps."},
                            "count": {
                                "type": "integer", "minimum": 1, "maximum": 100,
                                "description": "repeat: iteration count (expanded batch max 60 steps).",
                            },
                            "actions": {
                                "type": "array",
                                "description": "repeat: ordered sub-actions; session-changing actions like navigate are not allowed.",
                                "items": {"type": "object"},
                            },
                            "stop_on": {
                                "type": "object", "additionalProperties": False,
                                "description": "repeat: after each iteration stop early when expect matches.",
                                "properties": {
                                    "expect": {"type": "object"},
                                    "expect_timeout_ms": {"type": "integer", "minimum": 0, "maximum": 8000},
                                },
                            },
                        },
                        "required": ["type"],
                    },
                },
                "settle": {
                    "type": "string", "enum": ["each", "end"], "default": "each",
                    "description": "end defers settle for non-navigating press/scroll/type steps to batch end or before a step needing fresh page state.",
                },
                "crop": {
                    "anyOf": [
                        {
                            "type": "object",
                            "properties": {"x": {"type": "number"}, "y": {"type": "number"},
                                           "w": {"type": "number"}, "h": {"type": "number"}},
                            "required": ["x", "y", "w", "h"],
                        },
                        {"type": "string", "enum": ["canvas"]},
                    ],
                    "description": "Optional viewport CSS-px region {x,y,w,h} cropped from the post-action som/raw image, or 'canvas' to crop to the largest detected canvas after the action.",
                },
                "zoom": {
                    "type": "number", "minimum": 1, "maximum": 5,
                    "description": "Upscale factor for the cropped post-action image; auto (up to 3x) when crop is set.",
                },
                "grid": {
                    "anyOf": [{"type": "boolean"}, {"type": "number", "minimum": 10, "maximum": 200}],
                    "description": "Optional viewport-CSS coordinate grid drawn over the crop/zoom image (true = 25 CSS px step, or a step in CSS px 10-200): lines and edge labels show viewport CSS x/y so click/drag coordinates can be read straight off one image.",
                },
                "enhance": {
                    "type": "string",
                    "description": "Optional image enhancement for crop/montage/zoom: contrast, gray, edges, sharp, invert, vivid (saturation boost for tinted translucent shapes), anomaly (local high-pass for faint ghost outlines) or '+'-joined (e.g. 'sharp' for blurry tiles).",
                },
                "montage": {
                    "anyOf": [
                        {"type": "string"},
                        {
                            "type": "object",
                            "properties": {
                                "boxes": {
                                    "type": "array",
                                    "items": {
                                        "anyOf": [
                                            {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4},
                                            {"type": "object", "properties": {"x": {"type": "number"}, "y": {"type": "number"}, "w": {"type": "number"}, "h": {"type": "number"}}, "required": ["x", "y", "w", "h"]},
                                        ],
                                    },
                                },
                                "space": {"type": "string", "enum": ["viewport_css", "image_px"], "default": "viewport_css"},
                                "cols": {"type": "integer", "minimum": 1, "maximum": 8},
                                "cell": {"type": "integer", "minimum": 120, "maximum": 480, "default": 280},
                                "tighten": {"type": "boolean", "default": True,
                                            "description": "boxes mode: shrink each box to its foreground content for tighter, centred cells (false keeps the exact box)."},
                                "grid": {"type": "string"},
                                "detect": {"type": "string", "enum": ["piles"],
                                           "description": "Local CV candidate detection inside the canvas (region: crop, else largest canvas): 'piles' finds the 7 isometric block piles of the 'Select the FOUR shapes that match' puzzle, names the 4 matching piles, and returns one labeled tile per pile with [MONTAGE] click centers; optional cols/cell/tighten."},
                            },
                        },
                    ],
                    "description": "Post-action image becomes one enlarged labeled tile montage ('auto', 'ROWSxCOLS', {'boxes': [[x,y,w,h], ...], 'space': 'viewport_css'|'image_px'} or {'detect': 'piles'}); implies som observation.",
                },
                "post_wait_ms": {
                    "type": "integer", "minimum": 0, "maximum": 5000, "default": 0,
                    "description": "Optional bounded wait before the post-action observation, e.g. 1200 after a checkbox opens a challenge iframe.",
                },
                "full_ax": {
                    "type": "boolean", "default": False,
                    "description": "Add bounded page text to compact/som/raw after acting. Does not change receipt or none.",
                },
                "include_timing": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include batch phase timings and per-step action or checkpoint durations. Settle is a subset of execution.",
                },
                "observe_after": {
                    "type": "string",
                    "enum": ["receipt", "compact", "som", "raw", "none"],
                    "default": "receipt",
                    "description": "Receipt (default) reports execution and compliance without image or fresh refs; use compact/som/raw for a fresh observation.",
                },
            },
            "required": ["env_id", "actions"],
        },
    },
    {
        "name": "fp_verify_readonly",
        "description": (
            "Perform an independent hardware-enforced read-only verification snapshot of env_id. "
            "Automatically acquires a short-lived readonly lease and releases it immediately after "
            "capturing the status header, @eN table, and [N] visual screenshot. Safely aborts if "
            "the workspace is currently in human handoff mode."
        ),
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "env_id": {
                    "type": "string",
                    "description": "Target workspace ID to inspect (e.g. 'env-01').",
                },
                "mode": {
                    "type": "string",
                    "enum": ["som", "compact", "raw"],
                    "default": "som",
                    "description": "Verification snapshot mode (default 'som').",
                },
                "full_ax": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include visible accessibility text summary.",
                },
            },
            "required": ["env_id"],
        },
    },
    {
        "name": "fp_request_handoff",
        "description": (
            "Pause automated operations on env_id and request human assistance on the shared remote "
            "desktop (e.g. for login expiry, 2FA, human verification, or high-impact confirmation). "
            "Tell the user in chat first. Call this only when the user explicitly chooses to take over, "
            "before they open the workspace to use it. It locks automated access without opening a window. "
            "Use fp_wait_handoff to wait later without creating another request."
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "env_id": {
                    "type": "string",
                    "description": "Target workspace ID requiring human assistance.",
                },
                "reason": {
                    "type": "string",
                    "enum": [
                        "login_expired",
                        "2fa_required",
                        "captcha_challenge",
                        "high_risk_confirm",
                        "manual_assist",
                    ],
                    "default": "manual_assist",
                    "description": "Standardized reason category for human handoff.",
                },
                "message": {
                    "type": "string",
                    "description": "Concise note shown on the workspace badge / operator console (up to 80 chars).",
                },
                "wait_for_resume": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, long-polls the gateway (zero LLM token cost) until the operator completes handoff or wait_timeout_sec elapses.",
                },
                "wait_timeout_sec": {
                    "type": "integer",
                    "default": 25,
                    "description": "Maximum seconds to wait when wait_for_resume is true (1..300).",
                },
            },
            "required": ["env_id", "reason"],
        },
    },
    {
        "name": "fp_wait_handoff",
        "description": (
            "Check or wait for an existing handoff sequence without opening windows, triggering "
            "another handoff, or reading page content. If resolved, observe the fresh page before "
            "issuing any new actions; never replay an interrupted batch."
        ),
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "env_id": {"type": "string", "description": "Workspace ID."},
                "seq": {"type": "integer", "minimum": 1, "description": "Sequence returned by fp_request_handoff."},
                "timeout_sec": {
                    "type": "integer", "minimum": 1, "maximum": 300, "default": 25,
                    "description": "How long to wait before returning pending. Call again with the same sequence.",
                },
            },
            "required": ["env_id", "seq"],
        },
    },
    {
        "name": "fp_release_env",
        "description": (
            "Release the exclusive workspace lease held for env_id and close its local CDP session "
            "when the assigned task is complete."
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "env_id": {
                    "type": "string",
                    "description": "Target workspace ID whose lease should be released.",
                },
            },
            "required": ["env_id"],
        },
    },
]


# ---------------------------------------------------------------------------
# MCP JSON-RPC Server Implementation (Dual Framing: Line-JSON & Content-Length)
# ---------------------------------------------------------------------------

class DualFramingStdioServer:
    def __init__(self) -> None:
        self.core = BrowserHarnessCore()
        self._write_lock = asyncio.Lock()
        self._active_tasks: set[asyncio.Task] = set()
        self._shutdown_ev = asyncio.Event()

    async def _send_payload(self, obj: dict[str, Any], use_content_length: bool) -> None:
        raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        async with self._write_lock:
            out = sys.stdout.buffer
            if use_content_length:
                header = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
                out.write(header)
                out.write(raw)
            else:
                out.write(raw + b"\n")
            out.flush()

    @staticmethod
    def _build_content_blocks(text: str, img_bytes: bytes | None = None) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = [{"type": "text", "text": text}]
        if img_bytes:
            blocks.append({
                "type": "image",
                "data": base64.b64encode(img_bytes).decode("ascii"),
                "mimeType": "image/png",
            })
        return blocks

    async def _dispatch_tool_call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            if name == "fp_list_envs":
                raw_tag = args.get("tag") if args.get("tag") is not None else args.get("tags")
                norm_tags = normalize_tags(raw_tag)
                tag_arg = ",".join(norm_tags) if norm_tags else None
                res = await self.core.list_envs(tag=tag_arg)
                return {
                    "content": self._build_content_blocks(json.dumps(res, ensure_ascii=False, indent=2)),
                    "isError": False,
                }

            if name == "fp_claim_env":
                req_id = str(args["request_id"]).strip() if args.get("request_id") else None
                clean_eid = _validate_mcp_env_id(args.get("env_id"), allow_auto=True)
                raw_tags = args.get("tags") if args.get("tags") is not None else args.get("tag")
                tags_arg = normalize_tags(raw_tags) or None
                res = await self.core.claim_env(
                    clean_eid or None,
                    owner=args.get("owner"),
                    purpose=str(args.get("purpose") or ""),
                    ttl_sec=int(args.get("ttl_sec") or 120),
                    mode="exclusive",
                    request_id=req_id,
                    tags=tags_arg,
                    tab_resume=args.get("tab_resume"),
                )
                return {
                    "content": self._build_content_blocks(json.dumps(res, ensure_ascii=False, indent=2)),
                    "isError": False,
                }

            if name == "fp_observe":
                env_id = _validate_mcp_env_id(args.get("env_id"), allow_auto=False)
                extra = _crop_zoom_kwargs(args)
                if args.get("montage") is not None:
                    extra["montage"] = args["montage"] if isinstance(args["montage"], dict) else str(args["montage"])
                text, img, _ = await self.core.observe(
                    env_id,
                    mode=str(args.get("mode") or "compact"),
                    full_ax=bool(args.get("full_ax", False)),
                    max_elements=int(args.get("max_elements") or 80),
                    **extra,
                )
                return {
                    "content": self._build_content_blocks(text, img),
                    "isError": False,
                }

            if name == "fp_act":
                env_id = _validate_mcp_env_id(args.get("env_id"), allow_auto=False)
                actions = args.get("actions")
                if not isinstance(actions, list):
                    raise HarnessError("Parameter 'actions' must be a list.", "BAD_REQUEST", 400)
                extra = {"settle": str(args["settle"])} if args.get("settle") else {}
                extra.update(_crop_zoom_kwargs(args))
                if args.get("montage") is not None:
                    extra["montage"] = args["montage"] if isinstance(args["montage"], dict) else str(args["montage"])
                if args.get("post_wait_ms"):
                    extra["post_wait_ms"] = int(args["post_wait_ms"])
                text, img, _ = await self.core.act(
                    env_id,
                    actions,
                    observe_after=str(args.get("observe_after") or "receipt"),
                    include_timing=args.get("include_timing") is True,
                    full_ax=args.get("full_ax") is True,
                    **extra,
                )
                return {
                    "content": self._build_content_blocks(text, img),
                    "isError": False,
                }

            if name == "fp_verify_readonly":
                env_id = _validate_mcp_env_id(args.get("env_id"), allow_auto=False)
                req_id = str(args["request_id"]).strip() if args.get("request_id") else None
                text, img, _ = await self.core.verify_readonly(
                    env_id,
                    mode=str(args.get("mode") or "som"),
                    full_ax=bool(args.get("full_ax", False)),
                    max_elements=int(args.get("max_elements") or 80),
                    request_id=req_id,
                )
                return {
                    "content": self._build_content_blocks(text, img),
                    "isError": False,
                }

            if name == "fp_request_handoff":
                env_id = _validate_mcp_env_id(args.get("env_id"), allow_auto=False)
                res = await self.core.request_handoff(
                    env_id,
                    reason=str(args.get("reason") or "manual_assist"),
                    message=str(args.get("message") or ""),
                    wait_for_resume=bool(args.get("wait_for_resume", False)),
                    wait_timeout_sec=int(args.get("wait_timeout_sec") or 25),
                )
                prof = res.get("profile") if isinstance(res.get("profile"), dict) else {}
                h_obj = res.get("handoff") if isinstance(res.get("handoff"), dict) else {}
                summary = (
                    f"[HANDOFF_REQUESTED: env={env_id} ({prof.get('name', env_id)}) | "
                    f"seq={h_obj.get('seq', 0)} | status={res.get('wait_resume', {}).get('state', 'pending')} | "
                    f"reason={h_obj.get('reason', args.get('reason'))} | "
                    f"notice={h_obj.get('notice_channel', 'console')} | "
                    f"queue_pos={res.get('queue_position', 1)} | "
                    f"focused={res.get('focused', False)}]\n"
                    + json.dumps(res, ensure_ascii=False, indent=2)
                )
                return {
                    "content": self._build_content_blocks(summary),
                    "isError": False,
                }

            if name == "fp_wait_handoff":
                env_id = _validate_mcp_env_id(args.get("env_id"), allow_auto=False)
                res = await self.core.wait_handoff(
                    env_id, seq=args.get("seq"), timeout_sec=int(args.get("timeout_sec") or 25)
                )
                return {"content": self._build_content_blocks(json.dumps(res, ensure_ascii=False)), "isError": False}

            if name == "fp_release_env":
                env_id = _validate_mcp_env_id(args.get("env_id"), allow_auto=False)
                res = await self.core.release_env(env_id)
                return {
                    "content": self._build_content_blocks(json.dumps(res, ensure_ascii=False)),
                    "isError": False,
                }

            return {
                "content": self._build_content_blocks(f"Unknown tool: {name}"),
                "isError": True,
            }

        except HarnessError as he:
            gw = self.core._gw
            err_payload = {
                "ok": False,
                "error_code": he.error_code,
                "status": he.status,
                "error": redact_secrets(he.message, gw),
            }
            if he.details:
                err_payload["details"] = sanitize_public_dict(he.details, gw)
            return {
                "content": self._build_content_blocks(json.dumps(err_payload, ensure_ascii=False)),
                "isError": True,
            }
        except Exception as exc:
            gw = self.core._gw
            err_payload = {
                "ok": False,
                "error_code": "INTERNAL_ERROR",
                "error": redact_secrets(exc, gw),
            }
            return {
                "content": self._build_content_blocks(json.dumps(err_payload, ensure_ascii=False)),
                "isError": True,
            }

    async def _handle_rpc_message(self, msg: dict[str, Any], use_content_length: bool) -> None:
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        # Notifications (no id) require no response
        if "id" not in msg:
            return

        if method in ("initialize", "server/discover"):
            offered = str(params.get("protocolVersion") or "").strip()
            negotiated = offered if _DATE_VER_RE.fullmatch(offered) else DEFAULT_PROTOCOL_VERSION
            result = {
                "protocolVersion": negotiated,
                "capabilities": {
                    "tools": {"listChanged": False},
                },
                "serverInfo": {
                    "name": SERVER_NAME,
                    "version": SERVER_VERSION,
                },
            }
            await self._send_payload({"jsonrpc": "2.0", "id": req_id, "result": result}, use_content_length)
            return

        if method == "ping":
            await self._send_payload({"jsonrpc": "2.0", "id": req_id, "result": {}}, use_content_length)
            return

        if method == "tools/list":
            await self._send_payload(
                {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS_SPEC}},
                use_content_length,
            )
            return

        if method == "prompts/list":
            await self._send_payload(
                {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}},
                use_content_length,
            )
            return

        if method == "resources/list":
            await self._send_payload(
                {"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}},
                use_content_length,
            )
            return

        if method == "resources/templates/list":
            await self._send_payload(
                {"jsonrpc": "2.0", "id": req_id, "result": {"resourceTemplates": []}},
                use_content_length,
            )
            return

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            call_res = await self._dispatch_tool_call(tool_name, tool_args)
            await self._send_payload({"jsonrpc": "2.0", "id": req_id, "result": call_res}, use_content_length)
            return

        await self._send_payload(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            },
            use_content_length,
        )

    @staticmethod
    def _read_next_frame_sync(inp: Any = None) -> tuple[bytes | None, bool]:
        """
        Blocking read on sys.stdin.buffer executed in a daemon worker thread (cross-platform Windows & Linux).
        Supports both newline-delimited JSON and LSP Content-Length framing (arbitrary header order).
        """
        stream = inp if inp is not None else sys.stdin.buffer
        while True:
            line = stream.readline()
            if not line:
                return None, False  # EOF
            stripped = line.strip()
            if not stripped:
                continue

            # Only enter LSP header-block mode when the first non-empty line matches ^[A-Za-z][A-Za-z0-9-]*\s*:
            if _LSP_HEADER_LINE_RE.match(stripped):
                headers: dict[bytes, bytes] = {}
                cur_line = line
                eof_in_headers = False
                fallback_json_line: bytes | None = None
                while True:
                    cur_stripped = cur_line.strip()
                    if not cur_stripped:
                        break
                    if not _LSP_HEADER_LINE_RE.match(cur_stripped):
                        # Non-header line encountered without blank terminator (e.g. valid JSON after malformed line)
                        fallback_json_line = cur_stripped
                        break
                    k, v = cur_stripped.split(b":", 1)
                    headers[k.strip().lower()] = v.strip()
                    cur_line = stream.readline()
                    if not cur_line:
                        eof_in_headers = True
                        break

                if fallback_json_line is not None:
                    return fallback_json_line, False
                if eof_in_headers:
                    return None, True

                raw_clen = headers.get(b"content-length")
                if raw_clen is None or not raw_clen.isdigit():
                    continue
                clen = int(raw_clen)
                if clen <= 0:
                    continue
                if clen > _MAX_LSP_CONTENT_LENGTH:
                    return None, True

                chunks: list[bytes] = []
                remaining = clen
                while remaining > 0:
                    chunk = stream.read(remaining)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                if remaining > 0:
                    # Truncated EOF before full Content-Length body arrived
                    return None, True
                return b"".join(chunks), True

            # Newline-delimited JSON (or malformed line: passed straight to parser without swallowing next line)
            return stripped, False

    async def serve_forever(self) -> None:
        loop = asyncio.get_running_loop()
        frame_queue: asyncio.Queue[tuple[bytes | None, bool]] = asyncio.Queue()

        def _enqueue_frame(item: tuple[bytes | None, bool]) -> None:
            try:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(frame_queue.put_nowait, item)
            except RuntimeError:
                pass

        def _stdin_reader_worker() -> None:
            try:
                while not self._shutdown_ev.is_set():
                    frame = self._read_next_frame_sync()
                    _enqueue_frame(frame)
                    if frame[0] is None:
                        break
            except Exception:
                _enqueue_frame((None, False))

        def _request_shutdown() -> None:
            try:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(self._shutdown_ev.set)
            except RuntimeError:
                pass

        installed_loop_sigs: list[Any] = []
        prev_sig_handlers: dict[Any, Any] = {}
        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is None:
                continue
            try:
                loop.add_signal_handler(sig, self._shutdown_ev.set)
                installed_loop_sigs.append(sig)
            except (NotImplementedError, RuntimeError):
                try:
                    prev_handler = signal.getsignal(sig)

                    def _sync_sig_handler(_signum: int, _frame: Any) -> None:
                        _request_shutdown()

                    signal.signal(sig, _sync_sig_handler)
                    prev_sig_handlers[sig] = prev_handler
                except (ValueError, OSError, RuntimeError):
                    pass

        # Daemon thread ensures SIGINT/SIGTERM never hangs waiting on blocking stdin.readline()
        reader_thread = threading.Thread(
            target=_stdin_reader_worker,
            name="mcp-stdin-reader",
            daemon=True,
        )
        reader_thread.start()

        try:
            while not self._shutdown_ev.is_set():
                get_task = asyncio.create_task(frame_queue.get())
                wait_stop = asyncio.create_task(self._shutdown_ev.wait())
                done, pending = await asyncio.wait(
                    {get_task, wait_stop}, return_when=asyncio.FIRST_COMPLETED
                )
                for p in pending:
                    p.cancel()
                    try:
                        await p
                    except (asyncio.CancelledError, Exception):
                        pass
                if wait_stop in done and self._shutdown_ev.is_set():
                    break

                raw_bytes, is_cl = get_task.result()
                if raw_bytes is None:
                    break

                try:
                    decoded = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                except Exception as parse_err:
                    await self._send_payload(
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32700, "message": f"Parse error: {parse_err}"},
                        },
                        is_cl,
                    )
                    continue

                if isinstance(decoded, list):
                    for item in decoded:
                        if isinstance(item, dict):
                            t = asyncio.create_task(self._handle_rpc_message(item, is_cl))
                            self._active_tasks.add(t)
                            t.add_done_callback(self._active_tasks.discard)
                elif isinstance(decoded, dict):
                    t = asyncio.create_task(self._handle_rpc_message(decoded, is_cl))
                    self._active_tasks.add(t)
                    t.add_done_callback(self._active_tasks.discard)
        finally:
            self._shutdown_ev.set()
            for sig in installed_loop_sigs:
                try:
                    loop.remove_signal_handler(sig)
                except Exception:
                    pass
            for sig, prev_h in prev_sig_handlers.items():
                try:
                    signal.signal(sig, prev_h)
                except (ValueError, OSError, RuntimeError):
                    pass
            if self._active_tasks:
                await asyncio.gather(*list(self._active_tasks), return_exceptions=True)
            await self.core.shutdown()


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    server = DualFramingStdioServer()
    try:
        asyncio.run(server.serve_forever())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
