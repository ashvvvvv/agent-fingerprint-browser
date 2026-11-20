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
from pathlib import Path
from typing import Any

# Ensure sibling import works regardless of working directory
_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from fp_harness_core import BrowserHarnessCore, HarnessError, redact_secrets  # noqa: E402

SERVER_NAME = "fp-browser-mcp"
SERVER_VERSION = "2.0.0"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
_DATE_VER_RE = re.compile(r"^202\d-\d{2}-\d{2}$")


# ---------------------------------------------------------------------------
# Tool Definitions (Provider-Safe JSON Schemas + Gentle Enterprise Wording)
# ---------------------------------------------------------------------------

TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "fp_list_envs",
        "description": (
            "List authorized remote browser workspaces, including workspace ID, display name, "
            "tags (user-defined labels for identifying workspace purpose or account group), "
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
            "(or omit env_id to claim any free authorized workspace from the pool, optionally "
            "filtered by tags). Automatically starts the browser process in the background if "
            "stopped without stealing desktop window focus."
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "env_id": {
                    "type": "string",
                    "description": "Target workspace ID (e.g. 'env-01', 'env-02'), or 'auto' to pick a free workspace.",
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
            "Capture a read-only workspace snapshot with a compact 5-line status header and "
            "interactive element table (@e1, @e2, ...). Use mode='compact' for fast text-only "
            "inspection, mode='som' to attach an out-of-band annotated screenshot with [N] visual "
            "boxes matching @eN, or mode='raw' for an unannotated screenshot. Automatically "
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
                    "description": "Observation mode: 'compact' (text refs only), 'som' (text + [N] visual marks), or 'raw' (text + clean image).",
                },
                "full_ax": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include additional visible page text summary from the accessibility tree.",
                },
                "max_elements": {
                    "type": "integer",
                    "default": 80,
                    "description": "Maximum number of visible interactive elements to index (10..150).",
                },
            },
            "required": ["env_id"],
        },
    },
    {
        "name": "fp_act",
        "description": (
            "Execute one or a batch of sequential workspace actions on env_id with automatic "
            "micro-settle waiting, popup tab session following, and navigation circuit breaking. "
            "Target elements via Tier 1 ref='@eN', Tier 2 mark=N, or Tier 3 explicit (x, y) with "
            "required coord_space ('norm_1000' | 'image_px' | 'viewport_css'). Never use this tool "
            "to interact with human verification challenges; call fp_request_handoff instead."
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
                    "description": "Ordered list of actions to execute. Stops early if an intermediate step triggers navigation or a dialog.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "enum": [
                                    "click",
                                    "double_click",
                                    "right_click",
                                    "hover",
                                    "type",
                                    "fill",
                                    "press",
                                    "scroll",
                                    "navigate",
                                    "reload",
                                    "back",
                                    "forward",
                                    "switch_tab",
                                    "back_or_close_popup",
                                    "new_tab",
                                    "wait",
                                ],
                                "description": "Action type to perform.",
                            },
                            "ref": {
                                "type": "string",
                                "description": "Tier 1 element reference from fp_observe (e.g. '@e5').",
                            },
                            "mark": {
                                "type": "integer",
                                "description": "Tier 2 integer visual tag number matching [N] in a mode='som' screenshot.",
                            },
                            "x": {
                                "type": "number",
                                "description": "Tier 3 horizontal coordinate from left edge (requires y and coord_space).",
                            },
                            "y": {
                                "type": "number",
                                "description": "Tier 3 vertical coordinate from top edge (requires x and coord_space).",
                            },
                            "coord_space": {
                                "type": "string",
                                "enum": ["norm_1000", "image_px", "viewport_css"],
                                "description": "Required coordinate space whenever x and y are used ('norm_1000' for 0..1000 normalized, 'image_px' for screenshot pixels, 'viewport_css' for CSS viewport pixels).",
                            },
                            "text": {
                                "type": "string",
                                "description": "Text to enter for 'type' or 'fill' actions.",
                            },
                            "clear": {
                                "type": "boolean",
                                "description": "Whether to clear existing field content before typing (default true for 'fill', false for 'type').",
                            },
                            "press_enter": {
                                "type": "boolean",
                                "description": "Press Enter immediately after typing.",
                            },
                            "key": {
                                "type": "string",
                                "description": "Key or chord for 'press' action (e.g. 'Enter', 'Tab', 'Escape', 'Control+a').",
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
                            "tab_index": {
                                "type": "integer",
                                "description": "1-based tab index for 'switch_tab'.",
                            },
                            "ms": {
                                "type": "integer",
                                "description": "Wait duration in milliseconds (50..5000) for 'wait' action.",
                            },
                        },
                        "required": ["type"],
                    },
                },
                "observe_after": {
                    "type": "string",
                    "enum": ["compact", "som", "raw", "none"],
                    "default": "compact",
                    "description": "Observation mode to automatically return after executing the batch.",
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
            "desktop (e.g. for login expiration, 2FA/OTP entry, human verification challenges, or "
            "high-impact confirmation). Highlights the workspace window border in red, displays a "
            "status badge, and optionally waits for the operator to click '完成接管'."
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
                tag_arg = str(args.get("tag") or "").strip() or None
                res = await self.core.list_envs(tag=tag_arg)
                return {
                    "content": self._build_content_blocks(json.dumps(res, ensure_ascii=False, indent=2)),
                    "isError": False,
                }

            if name == "fp_claim_env":
                req_id = str(args["request_id"]).strip() if args.get("request_id") else None
                raw_tags = args.get("tags")
                tags_arg = [str(t).strip() for t in raw_tags if str(t).strip()] if isinstance(raw_tags, list) else None
                res = await self.core.claim_env(
                    args.get("env_id"),
                    owner=args.get("owner"),
                    purpose=str(args.get("purpose") or ""),
                    ttl_sec=int(args.get("ttl_sec") or 120),
                    mode="exclusive",
                    request_id=req_id,
                    tags=tags_arg,
                )
                return {
                    "content": self._build_content_blocks(json.dumps(res, ensure_ascii=False, indent=2)),
                    "isError": False,
                }

            if name == "fp_observe":
                env_id = str(args.get("env_id") or "").strip()
                if not env_id:
                    raise HarnessError("Parameter 'env_id' is required.", "BAD_REQUEST", 400)
                text, img, _ = await self.core.observe(
                    env_id,
                    mode=str(args.get("mode") or "compact"),
                    full_ax=bool(args.get("full_ax", False)),
                    max_elements=int(args.get("max_elements") or 80),
                )
                return {
                    "content": self._build_content_blocks(text, img),
                    "isError": False,
                }

            if name == "fp_act":
                env_id = str(args.get("env_id") or "").strip()
                if not env_id:
                    raise HarnessError("Parameter 'env_id' is required.", "BAD_REQUEST", 400)
                actions = args.get("actions")
                if not isinstance(actions, list):
                    raise HarnessError("Parameter 'actions' must be a list.", "BAD_REQUEST", 400)
                text, img, _ = await self.core.act(
                    env_id,
                    actions,
                    observe_after=str(args.get("observe_after") or "compact"),
                )
                return {
                    "content": self._build_content_blocks(text, img),
                    "isError": False,
                }

            if name == "fp_verify_readonly":
                env_id = str(args.get("env_id") or "").strip()
                if not env_id:
                    raise HarnessError("Parameter 'env_id' is required.", "BAD_REQUEST", 400)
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
                env_id = str(args.get("env_id") or "").strip()
                if not env_id:
                    raise HarnessError("Parameter 'env_id' is required.", "BAD_REQUEST", 400)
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
                    f"border={prof.get('color', 'red')} (#DC2626 pending) | "
                    f"reason={h_obj.get('reason', args.get('reason'))} | "
                    f"queue_pos={res.get('queue_position', 1)} | "
                    f"focused={res.get('focused', False)}]\n"
                    + json.dumps(res, ensure_ascii=False, indent=2)
                )
                return {
                    "content": self._build_content_blocks(summary),
                    "isError": False,
                }

            if name == "fp_release_env":
                env_id = str(args.get("env_id") or "").strip()
                if not env_id:
                    raise HarnessError("Parameter 'env_id' is required.", "BAD_REQUEST", 400)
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
                err_payload["details"] = he.details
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
            negotiated = offered if _DATE_VER_RE.match(offered) else DEFAULT_PROTOCOL_VERSION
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
    def _read_next_frame_sync() -> tuple[bytes | None, bool]:
        """
        Blocking read on sys.stdin.buffer executed in worker thread (cross-platform Windows & Linux).
        Supports both newline-delimited JSON and LSP Content-Length framing seamlessly.
        """
        inp = sys.stdin.buffer
        while True:
            line = inp.readline()
            if not line:
                return None, False  # EOF
            stripped = line.strip()
            if not stripped:
                continue

            if stripped.lower().startswith(b"content-length:"):
                try:
                    clen = int(stripped.split(b":", 1)[1].strip())
                except ValueError:
                    continue
                # Consume remaining headers up to blank line
                while True:
                    hline = inp.readline()
                    if not hline or hline in (b"\r\n", b"\n"):
                        break
                body = b""
                while len(body) < clen:
                    chunk = inp.read(clen - len(body))
                    if not chunk:
                        break
                    body += chunk
                return body, True

            # Newline-delimited JSON
            return stripped, False

    async def serve_forever(self) -> None:
        loop = asyncio.get_running_loop()
        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    loop.add_signal_handler(sig, self._shutdown_ev.set)
                except (NotImplementedError, RuntimeError):
                    pass

        try:
            while not self._shutdown_ev.is_set():
                read_task = asyncio.create_task(asyncio.to_thread(self._read_next_frame_sync))
                wait_stop = asyncio.create_task(self._shutdown_ev.wait())
                done, pending = await asyncio.wait(
                    {read_task, wait_stop}, return_when=asyncio.FIRST_COMPLETED
                )
                for p in pending:
                    p.cancel()
                if wait_stop in done and self._shutdown_ev.is_set():
                    break

                raw_bytes, is_cl = read_task.result()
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
