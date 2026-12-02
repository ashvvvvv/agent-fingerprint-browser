#!/usr/bin/env python3
"""
fp_harness_core.py — Native lightweight CDP workspace execution core.

Design invariants:
1. Pure native CDP WebSocket (`websockets` / optional `aiohttp`), zero high-level browser
   automation wrappers, strictly restricted to C++ native Browser/Target/Page/DOM/DOMSnapshot/
   Accessibility/Input/Network domains, zero DOM mutation during observation or annotation.
2. Out-of-band Pillow Set-of-Marks (`[N]` === `@eN`) composited strictly on PNG bytes in Python.
3. Explicit 3-tier targeting (`ref="@eN"`, `mark=N`, or named `x, y` + required `coord_space`:
   `norm_1000` | `image_px` | `viewport_css`) with DPR integer pixel-grid quantization and
   native mouse/key state-machine dispatch.
4. Transient network/proxy jitter exponential backoff retry (up to 3 retries: 1.2s -> 2.5s -> 4.0s).
   Never auto-triggers `/handoff` from `fp_observe` or `fp_act`; strictly respects human-in-the-loop
   compliance boundaries on verification challenges, 2FA, and login prompts.
5. Transparent in-memory Capability Lease management (exclusive `(env_id, "exclusive") -> lease_id`
   plus isolated per-lease `lease_id -> LeaseRecord` tracking for concurrent `verify_readonly`),
   idempotent claim retries (`Idempotency-Key` / `request_id`), and per-workspace async operation
   locks (`_env_op_locks[env_id]`), reading the gateway base URL from `FP_BROWSER_CDP_URL` /
   `BROWSER_CDP_URL` or `~/.hermes/config.yaml` (`browser.cdp_url`) without exposing secrets.
"""

from __future__ import annotations

import asyncio
import base64
import http.client
import io
import json
import math
import os
import random
import re
import secrets
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

try:
    import websockets
    import websockets.exceptions as ws_exc
except ImportError as _ws_imp_err:  # pragma: no cover
    websockets = None  # type: ignore[assignment]
    ws_exc = None  # type: ignore[assignment]

try:
    import aiohttp  # type: ignore[import-not-found]
except ImportError:
    aiohttp = None  # type: ignore[assignment]

try:
    import yaml  # type: ignore[import-not-found]
except ImportError:
    yaml = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Constants & Allowlists
# ---------------------------------------------------------------------------

BACKOFF_DELAYS: tuple[float, ...] = (1.2, 2.5, 4.0)

TRANSIENT_NET_ERROR_SUBSTRINGS: tuple[str, ...] = (
    "ERR_TIMED_OUT",
    "ERR_CONNECTION_TIMED_OUT",
    "ERR_CONNECTION_RESET",
    "ERR_CONNECTION_CLOSED",
    "ERR_CONNECTION_REFUSED",
    "ERR_CONNECTION_ABORTED",
    "ERR_NETWORK_CHANGED",
    "ERR_NETWORK_IO_SUSPENDED",
    "ERR_INTERNET_DISCONNECTED",
    "ERR_NAME_NOT_RESOLVED",
    "ERR_DNS_",
    "ERR_PROXY_",
    "ERR_TUNNEL_CONNECTION_FAILED",
    "ERR_SOCKS_CONNECTION_FAILED",
    "ERR_SSL_PROTOCOL_ERROR",
    "ERR_SSL_CLOSED",
    "ERR_EMPTY_RESPONSE",
    "ERR_HTTP2_PING_FAILED",
    "ERR_HTTP2_PROTOCOL_ERROR",
)

TRANSIENT_HTTP_TITLE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(502|503|504)\b.*\b(bad gateway|service unavailable|gateway time-?out)\b", re.I),
    re.compile(r"^(502 bad gateway|503 service temporarily unavailable|504 gateway time-out)$", re.I),
)

INTERACTIVE_AX_ROLES: frozenset[str] = frozenset({
    "button",
    "link",
    "textbox",
    "searchbox",
    "combobox",
    "listbox",
    "checkbox",
    "radio",
    "switch",
    "tab",
    "menuitem",
    "menuitemcheckbox",
    "menuitemradio",
    "option",
    "slider",
    "spinbutton",
    "treeitem",
})

INTERACTIVE_HTML_TAGS: frozenset[str] = frozenset({
    "A",
    "BUTTON",
    "INPUT",
    "TEXTAREA",
    "SELECT",
    "SUMMARY",
    "OPTION",
})

VALID_COORD_SPACES: frozenset[str] = frozenset({"norm_1000", "image_px", "viewport_css"})

VALID_HANDOFF_REASONS: frozenset[str] = frozenset({
    "login_expired",
    "2fa_required",
    "captcha_challenge",
    "high_risk_confirm",
    "manual_assist",
})

# Client-side mirror of gateway READONLY_WS_ALLOWED_METHODS for defense in depth
READONLY_WS_ALLOWED_METHODS: frozenset[str] = frozenset({
    "Browser.getVersion",
    "Browser.getWindowForTarget",
    "Browser.getWindowBounds",
    "Target.getTargets",
    "Target.getTargetInfo",
    "Target.attachToTarget",
    "Target.detachFromTarget",
    "Target.setAutoAttach",
    "Target.setDiscoverTargets",
    "Page.enable",
    "Page.disable",
    "Page.getLayoutMetrics",
    "Page.captureScreenshot",
    "Page.getFrameTree",
    "DOM.enable",
    "DOM.disable",
    "DOM.getDocument",
    "DOM.describeNode",
    "DOM.getBoxModel",
    "DOM.getContentQuads",
    "DOM.getNodeForLocation",
    "DOM.getFrameOwner",
    "DOMSnapshot.enable",
    "DOMSnapshot.disable",
    "DOMSnapshot.captureSnapshot",
    "Accessibility.enable",
    "Accessibility.disable",
    "Accessibility.getFullAXTree",
    "Accessibility.getPartialAXTree",
    "Accessibility.getRootAXNode",
})

# Color palette for out-of-band Pillow Set-of-Marks (RGB tuples)
COLOR_BUTTON = (220, 38, 38)    # #DC2626
COLOR_INPUT = (5, 150, 105)     # #059669
COLOR_LINK = (37, 99, 235)      # #2563EB

ENV_ID_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,31}\Z")
_TAG_SPLIT_RE = re.compile(r"[,，\n]+")
_LEASE_ID_RE = re.compile(r"\bls_[0-9a-fA-F]{12,48}\b")
_GATEWAY_URL_TOKEN_RE = re.compile(
    r"((?:https?|wss?)://[^/\s\"']+/)([A-Za-z0-9_.~%-]+)(/(?:profiles|l|p|devtools|json)(?:/|\?|$|[\s\"'#):,;]))"
)
_BARE_SINGLE_SEG_TOKEN_RE = re.compile(
    r"((?:https?|wss?)://[^/\s\"']+/)([A-Za-z0-9_.~%-]{16,})(/?(?=[\s\"'?#):,;]|$))"
)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class HarnessError(Exception):
    def __init__(self, message: str, error_code: str = "HARNESS_ERROR", status: int = 0, details: dict | None = None):
        super().__init__(message)
        self.message = message
        self.error_code = error_code
        self.status = status
        self.details = details or {}


class StaleRefError(HarnessError):
    def __init__(self, ref_label: str):
        super().__init__(
            f"Reference {ref_label} is no longer attached or visible in the current document. "
            "Call fp_observe first to obtain fresh @eN references.",
            error_code="STALE_REF",
        )


class CoordValidationError(HarnessError):
    def __init__(self, message: str):
        super().__init__(message, error_code="INVALID_COORDINATES", status=400)


# ---------------------------------------------------------------------------
# Configuration & Secret Redaction
# ---------------------------------------------------------------------------

@dataclass
class GatewayEndpointConfig:
    http_base: str          # e.g. https://cdp.example.com/<TOKEN>
    ws_base: str            # e.g. wss://cdp.example.com/<TOKEN>
    origin_http: str        # e.g. https://cdp.example.com
    origin_ws: str          # e.g. wss://cdp.example.com
    token: str              # extracted path token (may be empty on local dev)


def _extract_cdp_url_from_yaml_text(raw_text: str) -> str:
    if yaml is not None:
        try:
            parsed = yaml.safe_load(raw_text)
            if isinstance(parsed, dict):
                b_cfg = parsed.get("browser")
                if isinstance(b_cfg, dict) and b_cfg.get("cdp_url"):
                    return str(b_cfg["cdp_url"]).strip()
        except Exception:
            pass
    in_browser = False
    browser_indent = -1
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if re.match(r"^browser\s*:", stripped):
            in_browser = True
            browser_indent = indent
            continue
        if in_browser:
            if indent <= browser_indent:
                in_browser = False
                continue
            m = re.match(r"^cdp_url\s*:\s*(.+)$", stripped)
            if m:
                val = m.group(1).strip()
                if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                    val = val[1:-1]
                return val.strip()
    return ""


def load_gateway_config() -> GatewayEndpointConfig:
    raw_url = (
        os.environ.get("FP_BROWSER_CDP_URL")
        or os.environ.get("BROWSER_CDP_URL")
        or os.environ.get("FP_CDP_GATEWAY_URL")
        or ""
    ).strip()

    if not raw_url:
        candidates: list[Path] = []
        hermes_home = os.environ.get("HERMES_HOME", "").strip()
        if hermes_home:
            candidates.append(Path(hermes_home).expanduser() / "config.yaml")
        candidates.append(Path.home() / ".hermes" / "config.yaml")
        for cfg_path in candidates:
            try:
                if cfg_path.is_file():
                    raw_url = _extract_cdp_url_from_yaml_text(cfg_path.read_text(encoding="utf-8", errors="replace"))
                    if raw_url:
                        break
            except OSError:
                continue

    if not raw_url:
        raise HarnessError(
            "Gateway endpoint is not configured. Set FP_BROWSER_CDP_URL (or BROWSER_CDP_URL), "
            "or configure browser.cdp_url in ~/.hermes/config.yaml.",
            error_code="CONFIG_MISSING",
        )

    raw_url = raw_url.rstrip("/")
    if raw_url.startswith("wss://"):
        http_base = "https://" + raw_url[6:]
        ws_base = raw_url
    elif raw_url.startswith("ws://"):
        http_base = "http://" + raw_url[5:]
        ws_base = raw_url
    elif raw_url.startswith("https://"):
        http_base = raw_url
        ws_base = "wss://" + raw_url[8:]
    elif raw_url.startswith("http://"):
        http_base = raw_url
        ws_base = "ws://" + raw_url[7:]
    else:
        raise HarnessError("Invalid browser.cdp_url scheme in configuration.", error_code="CONFIG_INVALID")

    sp_h = urllib.parse.urlsplit(http_base)
    sp_w = urllib.parse.urlsplit(ws_base)
    origin_http = f"{sp_h.scheme}://{sp_h.netloc}"
    origin_ws = f"{sp_w.scheme}://{sp_w.netloc}"
    path_parts = [p for p in sp_h.path.split("/") if p]
    token = path_parts[0] if path_parts else ""
    return GatewayEndpointConfig(
        http_base=http_base,
        ws_base=ws_base,
        origin_http=origin_http,
        origin_ws=origin_ws,
        token=token,
    )


def _validate_env_id(env_id: Any, *, allow_auto: bool = False) -> str:
    if env_id is None:
        if allow_auto:
            return ""
        raise HarnessError("Parameter 'env_id' is required.", "BAD_REQUEST", 400)
    raw = str(env_id)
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


def normalize_tags(raw: Any) -> list[str]:
    """Normalize string or list of tags: split on [,，\\n]+, strip whitespace & leading '#'."""
    if raw is None:
        return []
    items = raw if isinstance(raw, (list, tuple, set)) else [raw]
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if item is None:
            continue
        for piece in _TAG_SPLIT_RE.split(str(item)):
            cleaned = piece.strip().lstrip("#").strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                out.append(cleaned)
    return out


def redact_secrets(text: Any, gw: GatewayEndpointConfig | None = None) -> str:
    s = str(text or "")
    if not s:
        return s
    if gw and gw.token:
        tok_variants = {
            t
            for t in (
                gw.token,
                urllib.parse.quote(gw.token, safe=""),
                urllib.parse.unquote(gw.token),
            )
            if t
        }
        sorted_toks = sorted(tok_variants, key=len, reverse=True)
        # Exact origin + first path segment replacement catches even short (<4) gateway tokens
        if sorted_toks:
            tok_alt = "|".join(re.escape(t) for t in sorted_toks)
            for origin in {gw.origin_http, gw.origin_ws}:
                if origin:
                    s = re.sub(
                        re.escape(origin) + r"/(?:" + tok_alt + r")(?=/|\?|#|$|[\s\"'):,;])",
                        lambda _m, _o=origin: f"{_o}/***",
                        s,
                    )
        # Plain/encoded/decoded token replacement everywhere when len >= 4
        for tok in sorted_toks:
            if len(tok) >= 4:
                s = s.replace(tok, "***")
    s = _LEASE_ID_RE.sub("ls_***", s)
    s = _GATEWAY_URL_TOKEN_RE.sub(r"\1***\3", s)
    if gw is None:
        s = _BARE_SINGLE_SEG_TOKEN_RE.sub(r"\1***\3", s)
    return s


def sanitize_public_dict(data: Any, gw: GatewayEndpointConfig | None = None) -> Any:
    """Strip token-bearing URLs and raw lease IDs before returning data to LLM."""
    if isinstance(data, dict):
        out = {}
        for k, v in data.items():
            if k in ("lease_id", "leased_cdp_url", "leased_ws_url", "pinned_cdp_url", "default_cdp_url", "pool_claim_url", "actions"):
                continue
            out[k] = sanitize_public_dict(v, gw)
        return out
    if isinstance(data, list):
        return [sanitize_public_dict(x, gw) for x in data]
    if isinstance(data, str):
        return redact_secrets(data, gw)
    return data


# ---------------------------------------------------------------------------
# Async HTTP Client (aiohttp preferred, stdlib urllib fallback)
# ---------------------------------------------------------------------------

class AsyncHTTPClient:
    def __init__(self) -> None:
        self._aio_session: Any = None
        self._ssl_ctx = ssl.create_default_context()

    async def _ensure_aio(self) -> Any:
        if aiohttp is None:
            return None
        if self._aio_session is None or self._aio_session.closed:
            self._aio_session = aiohttp.ClientSession()
        return self._aio_session

    async def close(self) -> None:
        if self._aio_session is not None and not self._aio_session.closed:
            await self._aio_session.close()
        self._aio_session = None

    async def request_json(
        self,
        method: str,
        url: str,
        *,
        json_body: dict | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 25.0,
        gw: GatewayEndpointConfig | None = None,
        retries: int = 2,
    ) -> tuple[int, dict]:
        req_headers = {"Accept": "application/json"}
        if headers:
            req_headers.update(headers)
        raw_bytes: bytes | None = None
        if json_body is not None:
            raw_bytes = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            req_headers["Content-Type"] = "application/json"

        last_exc: Exception | None = None
        max_attempts = max(1, retries + 1)
        for attempt in range(max_attempts):
            try:
                status, text = await self._do_once(method, url, raw_bytes, req_headers, timeout)
                if status in (502, 503, 504) and attempt + 1 < max_attempts:
                    delay = BACKOFF_DELAYS[min(attempt, len(BACKOFF_DELAYS) - 1)]
                    await asyncio.sleep(delay)
                    continue
                try:
                    parsed = json.loads(text) if text else {}
                except Exception:
                    parsed = {"ok": status < 400, "raw": redact_secrets(text[:400], gw)}
                return status, parsed if isinstance(parsed, dict) else {"data": parsed}
            except (TimeoutError, asyncio.TimeoutError, ConnectionError, OSError) as exc:
                last_exc = exc
                if attempt + 1 < max_attempts:
                    delay = BACKOFF_DELAYS[min(attempt, len(BACKOFF_DELAYS) - 1)]
                    await asyncio.sleep(delay)
                    continue
                break
        raise HarnessError(
            f"Gateway HTTP request failed after {max_attempts} attempts: {redact_secrets(last_exc, gw)}",
            error_code="GATEWAY_UNREACHABLE",
            status=503,
        )

    async def _do_once(
        self,
        method: str,
        url: str,
        body: bytes | None,
        headers: dict[str, str],
        timeout: float,
    ) -> tuple[int, str]:
        sess = await self._ensure_aio()
        if sess is not None:
            try:
                async with sess.request(
                    method,
                    url,
                    data=body,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=timeout),
                ) as resp:
                    return resp.status, await resp.text(errors="replace")
            except aiohttp.ClientError as exc:
                raise ConnectionError(str(exc)) from exc

        def _sync_req() -> tuple[int, str]:
            req = urllib.request.Request(url, data=body, headers=headers, method=method.upper())
            try:
                with urllib.request.urlopen(req, timeout=timeout, context=self._ssl_ctx) as r:
                    return int(r.status), r.read().decode("utf-8", errors="replace")
            except urllib.error.HTTPError as he:
                err_body = he.read().decode("utf-8", errors="replace") if he.fp else ""
                return int(he.code), err_body
            except urllib.error.URLError as ue:
                raise ConnectionError(str(ue.reason)) from ue
            except http.client.HTTPException as hce:
                raise ConnectionError(str(hce)) from hce

        return await asyncio.to_thread(_sync_req)


# ---------------------------------------------------------------------------
# Lease Record & Target Ref Models
# ---------------------------------------------------------------------------

@dataclass
class LeaseRecord:
    env_id: str
    mode: str                 # "exclusive" | "readonly"
    lease_id: str
    owner: str
    ttl_sec: int
    leased_http_base: str     # always includes token: https://<host>/<tok>/l/<lid>/p/<eid>
    leased_ws_base: str       # always includes token: wss://<host>/<tok>/l/<lid>/p/<eid>
    expires_mono: float
    paused_by_handoff: bool = False


@dataclass
class InteractiveRef:
    index: int                # 1-based N: @eN and [N]
    backend_node_id: int
    role: str
    tag: str
    name: str
    value: str
    bbox_css: tuple[float, float, float, float]  # (x, y, w, h) in top-level CSS viewport
    center_css: tuple[float, float]
    states: list[str] = field(default_factory=list)
    is_new: bool = False
    frame_offset: tuple[float, float] = (0.0, 0.0)
    in_subframe: bool = False

    def signature(self) -> tuple[str, str, str]:
        return (self.role, self.tag, self.name[:60])


class NativeCDPSession:
    """Persistent lightweight CDP browser+target multiplexed WebSocket client."""

    _ALLOWED_DOMAINS = frozenset({
        "Browser", "Target", "Page", "DOM", "DOMSnapshot", "Accessibility", "Input", "Network",
    })

    def __init__(
        self,
        env_id: str,
        ws_url: str,
        mode: str,
        gw: GatewayEndpointConfig,
    ) -> None:
        self.env_id = env_id
        self.ws_url = ws_url
        self.mode = mode  # "exclusive" | "readonly"
        self.gw = gw

        self._ws: Any = None
        self._reader_task: asyncio.Task | None = None
        self._next_id: int = 1
        self._pending: dict[int, asyncio.Future] = {}
        self._closed_code: int | None = None
        self._closed_reason: str = ""

        # Active page target tracking
        self.active_target_id: str = ""
        self.active_session_id: str = ""
        self.active_url: str = ""
        self.active_title: str = ""
        self.active_loader_id: str = ""
        self.auto_followed_from: int | None = None
        self.opener_stack: list[str] = []
        self.agent_opened_targets: set[str] = set()
        self.known_pages: dict[str, dict[str, Any]] = {}
        self._session_to_target: dict[str, str] = {}
        self._target_to_session: dict[str, str] = {}

        # Event-driven micro-settle counters
        self.inflight_requests: set[str] = set()
        self.last_net_activity_mono: float = 0.0
        self.last_nav_mono: float = 0.0
        self.last_load_fired_mono: float = 0.0
        self.new_popup_queue: list[str] = []
        self.open_dialogs: list[dict[str, str]] = []
        self._action_window_until_mono: float = 0.0

        # Viewport, image scale & ref state
        self.css_w: int = 1280
        self.css_h: int = 860
        self.dpr: float = 1.0
        self.shot_css_w: float = 1280.0
        self.shot_css_h: float = 860.0
        self.sent_img_w: int = 1280
        self.sent_img_h: int = 860
        self.last_mouse_xy: tuple[int | float, int | float] = (640, 430)
        self.ref_table: dict[int, InteractiveRef] = {}
        self._prev_url_for_delta: str = ""
        self._prev_signatures: set[tuple[str, str, str]] = set()

        # Persisted passive compliance gate / AX text signal (cleared on URL change/navigation)
        self.last_compliance_gate: str = "clear"
        self.last_compliance_reason: str = ""
        self.last_ax_texts: list[str] = []
        self._last_compliance_url: str = ""

    def clear_compliance_state(self) -> None:
        self.last_compliance_gate = "clear"
        self.last_compliance_reason = ""
        self.last_ax_texts = []
        self._last_compliance_url = ""

    @property
    def is_open(self) -> bool:
        if self._ws is None:
            return False
        # websockets 15 ClientConnection uses .state; legacy uses .closed
        state = getattr(self._ws, "state", None)
        if state is not None:
            return getattr(state, "name", str(state)) == "OPEN"
        closed = getattr(self._ws, "closed", None)
        if isinstance(closed, bool):
            return not closed
        return self._reader_task is not None and not self._reader_task.done()

    async def connect(self, timeout: float = 15.0) -> None:
        if websockets is None:
            raise HarnessError("Python 'websockets' package is required.", error_code="DEPENDENCY_MISSING")
        ssl_ctx = ssl.create_default_context() if self.ws_url.startswith("wss://") else None
        try:
            self._ws = await asyncio.wait_for(
                websockets.connect(
                    self.ws_url,
                    ssl=ssl_ctx,
                    max_size=None,
                    ping_interval=20.0,
                    ping_timeout=20.0,
                    open_timeout=timeout,
                ),
                timeout=timeout + 2.0,
            )
        except Exception as exc:
            msg = redact_secrets(exc, self.gw)
            resp = getattr(exc, "response", None)
            status_code = getattr(resp, "status_code", None)
            if status_code is None:
                status_code = getattr(exc, "status_code", None)

            body_data: dict[str, Any] = {}
            raw_body = getattr(resp, "body", None)
            if raw_body:
                try:
                    body_text = (
                        raw_body.decode("utf-8", errors="replace")
                        if isinstance(raw_body, (bytes, bytearray))
                        else str(raw_body)
                    )
                    parsed = json.loads(body_text)
                    if isinstance(parsed, dict):
                        body_data = parsed
                except Exception:
                    pass

            err_code = str(body_data.get("error_code") or "").strip()
            err_msg = redact_secrets(body_data.get("error") or "", self.gw) if body_data.get("error") else ""
            clean_details = sanitize_public_dict(body_data, self.gw) if body_data else None

            if status_code is None:
                m_st = re.search(r"\bHTTP\s+(400|403|404|409|423)\b", msg)
                if m_st:
                    status_code = int(m_st.group(1))
                elif "403" in msg:
                    status_code = 403
                elif "423" in msg:
                    status_code = 423
                elif "409" in msg:
                    status_code = 409

            if status_code == 403:
                raise HarnessError(
                    err_msg or f"Workspace '{self.env_id}' access denied (403 Forbidden).",
                    err_code or "FORBIDDEN",
                    403,
                    clean_details,
                ) from None
            if status_code == 423:
                raise HarnessError(
                    err_msg or f"Workspace '{self.env_id}' is locked or awaiting human handoff (423).",
                    err_code or "ENV_LOCKED",
                    423,
                    clean_details,
                ) from None
            if status_code == 409:
                raise HarnessError(
                    err_msg or f"Workspace '{self.env_id}' lease conflict (409).",
                    err_code or "LEASE_CONFLICT",
                    409,
                    clean_details,
                ) from None
            if isinstance(status_code, int) and status_code >= 400:
                default_code = (
                    "BAD_REQUEST"
                    if status_code == 400
                    else ("NOT_FOUND" if status_code == 404 else f"HTTP_{status_code}")
                )
                raise HarnessError(
                    err_msg or f"CDP WebSocket handshake rejected (HTTP {status_code}): {msg}",
                    err_code or default_code,
                    status_code,
                    clean_details,
                ) from None
            raise ConnectionError(f"CDP WebSocket connect failed: {msg}") from None

        self._reader_task = asyncio.create_task(self._reader_loop())
        await self._bootstrap_targets()

    async def close(self) -> None:
        ws = self._ws
        self._ws = None
        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, Exception):
                pass
            self._reader_task = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(ConnectionError("CDP session closed"))
        self._pending.clear()

    async def _reader_loop(self) -> None:
        try:
            async for raw_msg in self._ws:
                if isinstance(raw_msg, bytes):
                    raw_msg = raw_msg.decode("utf-8", errors="replace")
                try:
                    pkt = json.loads(raw_msg)
                except Exception:
                    continue
                if not isinstance(pkt, dict):
                    continue
                msg_id = pkt.get("id")
                if msg_id is not None:
                    fut = self._pending.pop(int(msg_id), None)
                    if fut is not None and not fut.done():
                        fut.set_result(pkt)
                else:
                    self._handle_event(pkt)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            code: int | None = None
            reason = ""
            rcvd = getattr(exc, "rcvd", None)
            if rcvd is not None:
                code = getattr(rcvd, "code", None)
                reason = getattr(rcvd, "reason", "") or ""
            else:
                if not (ws_exc is not None and isinstance(exc, getattr(ws_exc, "ConnectionClosed", ()))):
                    code = getattr(exc, "code", None)
                    reason = getattr(exc, "reason", "") or ""
            if code is None and getattr(self._ws, "close_code", None) is not None:
                code = self._ws.close_code
                reason = getattr(self._ws, "close_reason", "") or reason
            if not reason:
                reason = str(exc)
            self._closed_code = int(code) if isinstance(code, int) else None
            self._closed_reason = redact_secrets(reason, self.gw)
        finally:
            if self._ws is not None and getattr(self._ws, "close_code", None) is not None:
                if self._closed_code is None:
                    self._closed_code = self._ws.close_code
                if not self._closed_reason:
                    self._closed_reason = redact_secrets(getattr(self._ws, "close_reason", ""), self.gw)
            err = self._build_disconnect_error()
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(err)
            self._pending.clear()

    def _build_disconnect_error(self) -> Exception:
        if self._closed_code == 4423 or "HANDOFF" in self._closed_reason.upper():
            return HarnessError(
                f"Workspace '{self.env_id}' entered human handoff; automated access is paused (4423).",
                error_code="ENV_HANDOFF_PENDING",
                status=423,
            )
        if self._closed_code == 4403 or "FORBIDDEN" in self._closed_reason.upper():
            return HarnessError(
                f"Workspace '{self.env_id}' authorization was revoked (4403).",
                error_code="FORBIDDEN",
                status=403,
            )
        if self._closed_code == 4409 or "LEASE_EXPIRED" in self._closed_reason.upper():
            return HarnessError(
                f"Workspace '{self.env_id}' lease expired (4409).",
                error_code="LEASE_EXPIRED",
                status=409,
            )
        return ConnectionError(f"CDP WebSocket closed (code={self._closed_code}, reason={self._closed_reason})")

    def _handle_event(self, pkt: dict[str, Any]) -> None:
        method = str(pkt.get("method") or "")
        params = pkt.get("params") if isinstance(pkt.get("params"), dict) else {}
        sid = str(pkt.get("sessionId") or "")
        now = time.monotonic()

        if method in ("Target.targetCreated", "Target.targetInfoChanged"):
            tinfo = params.get("targetInfo")
            if isinstance(tinfo, dict):
                tid = str(tinfo.get("targetId") or "")
                ttype = str(tinfo.get("type") or "")
                url = str(tinfo.get("url") or "")
                if tid and ttype == "page" and not url.startswith("devtools://"):
                    is_new = tid not in self.known_pages
                    self.known_pages[tid] = tinfo
                    if tid == self.active_target_id:
                        prev_u_base = (self.active_url or "").split("#", 1)[0]
                        next_u = url or self.active_url
                        next_u_base = (next_u or "").split("#", 1)[0]
                        self.active_url = next_u
                        self.active_title = str(tinfo.get("title") or self.active_title)
                        if prev_u_base and next_u_base and next_u_base != prev_u_base:
                            self.clear_compliance_state()
                    if method == "Target.targetCreated" and is_new and self.active_target_id:
                        opener = str(tinfo.get("openerId") or "")
                        in_window = now <= self._action_window_until_mono
                        if opener == self.active_target_id or (in_window and not url.startswith("chrome://newtab")):
                            if tid not in self.new_popup_queue:
                                self.new_popup_queue.append(tid)
                                self.agent_opened_targets.add(tid)

        elif method == "Target.targetDestroyed":
            tid = str(params.get("targetId") or "")
            self.known_pages.pop(tid, None)
            self.agent_opened_targets.discard(tid)
            old_sid = self._target_to_session.pop(tid, "")
            if old_sid:
                self._session_to_target.pop(old_sid, None)
            if tid and tid == self.active_target_id:
                self.active_target_id = ""
                if not old_sid or old_sid == self.active_session_id:
                    self.active_session_id = ""
                self.active_url = ""
                self.active_title = ""
                self.active_loader_id = ""
                self.inflight_requests.clear()
                self.open_dialogs.clear()
                self.clear_compliance_state()

        elif method == "Target.attachedToTarget":
            asid = str(params.get("sessionId") or "")
            tinfo = params.get("targetInfo") if isinstance(params.get("targetInfo"), dict) else {}
            tid = str(tinfo.get("targetId") or "")
            if asid and tid:
                self._session_to_target[asid] = tid
                self._target_to_session[tid] = asid

        elif method == "Target.detachedFromTarget":
            dsid = str(params.get("sessionId") or "")
            tid = self._session_to_target.pop(dsid, "")
            if tid and self._target_to_session.get(tid) == dsid:
                self._target_to_session.pop(tid, None)
            # Only clear active page handles if the detached session is the active top-level page session (ignore OOPIF child detach)
            if dsid and dsid == self.active_session_id:
                self.active_session_id = ""
                if not tid or tid == self.active_target_id:
                    self.active_target_id = ""
                self.inflight_requests.clear()
                self.open_dialogs.clear()
                self.clear_compliance_state()

        elif sid and sid == self.active_session_id:
            if method == "Network.requestWillBeSent":
                rtype = str(params.get("type") or "")
                if rtype in ("Document", "XHR", "Fetch"):
                    rid = str(params.get("requestId") or "")
                    if rid:
                        self.inflight_requests.add(rid)
                        self.last_net_activity_mono = now
            elif method in ("Network.loadingFinished", "Network.loadingFailed"):
                rid = str(params.get("requestId") or "")
                if rid in self.inflight_requests:
                    self.inflight_requests.discard(rid)
                    self.last_net_activity_mono = now
            elif method == "Page.frameScheduledNavigation":
                self.last_nav_mono = now
            elif method == "Page.frameNavigated":
                frame = params.get("frame") if isinstance(params.get("frame"), dict) else {}
                if not frame.get("parentId"):
                    self.active_url = str(frame.get("url") or self.active_url)
                    self.active_loader_id = str(frame.get("loaderId") or self.active_loader_id)
                    self.last_nav_mono = now
                    self.clear_compliance_state()
            elif method == "Page.loadEventFired":
                self.last_load_fired_mono = now
            elif method == "Page.javascriptDialogOpening":
                self.open_dialogs.append({
                    "type": str(params.get("type") or "alert"),
                    "message": str(params.get("message") or "")[:200],
                })

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        # Strict client-side positive allowlist: never allow V8 runtime/debugger, script injection, or focus-steal!
        domain = method.split(".", 1)[0]
        if (
            domain not in self._ALLOWED_DOMAINS
            or "ScriptToEvaluate" in method
            or method == "Target.activateTarget"
            or method == "DOM.setOuterHTML"
        ):
            raise HarnessError(f"CDP method '{method}' is prohibited by harness integrity policy.", "FORBIDDEN_CDP_METHOD")

        if self.mode == "readonly":
            if method not in READONLY_WS_ALLOWED_METHODS:
                raise HarnessError(f"CDP method '{method}' is not permitted in readonly mode.", "READONLY_RESTRICTED")
            if method == "Target.setAutoAttach" and (params or {}).get("waitForDebuggerOnStart"):
                raise HarnessError("waitForDebuggerOnStart=True is forbidden.", "READONLY_RESTRICTED")

        if not self.is_open:
            raise self._build_disconnect_error()

        req_id = self._next_id
        self._next_id += 1
        pkt: dict[str, Any] = {"id": req_id, "method": method}
        if params:
            pkt["params"] = params
        if session_id:
            pkt["sessionId"] = session_id

        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending[req_id] = fut
        try:
            await self._ws.send(json.dumps(pkt, ensure_ascii=False))
            resp = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            self._pending.pop(req_id, None)
            raise TimeoutError(f"CDP command '{method}' timed out after {timeout:.1f}s") from None
        except Exception:
            self._pending.pop(req_id, None)
            raise

        if "error" in resp:
            err_obj = resp["error"] if isinstance(resp["error"], dict) else {"message": str(resp["error"])}
            code = int(err_obj.get("code") or -32000)
            msg = str(err_obj.get("message") or "CDP Error")
            raise HarnessError(f"CDP {method} error ({code}): {msg}", error_code="CDP_ERROR", details={"cdp_code": code})
        res = resp.get("result")
        return res if isinstance(res, dict) else {}

    async def _bootstrap_targets(self) -> None:
        if self.mode == "exclusive":
            try:
                await self.send("Target.setDiscoverTargets", {"discover": True}, timeout=5.0)
            except Exception:
                pass
        res = await self.send("Target.getTargets", timeout=8.0)
        infos = res.get("targetInfos") if isinstance(res.get("targetInfos"), list) else []
        pages: list[dict[str, Any]] = []
        for t in infos:
            if not isinstance(t, dict):
                continue
            tid = str(t.get("targetId") or "")
            ttype = str(t.get("type") or "")
            url = str(t.get("url") or "")
            if tid and ttype == "page" and not url.startswith("devtools://") and "127.0.0.1:9300" not in url:
                self.known_pages[tid] = t
                pages.append(t)
        if not pages:
            # Fallback: allow any page target
            for t in infos:
                if isinstance(t, dict) and t.get("type") == "page" and t.get("targetId"):
                    tid = str(t["targetId"])
                    self.known_pages[tid] = t
                    pages.append(t)
        if not pages:
            if self.mode == "exclusive":
                created = await self.send("Target.createTarget", {"url": "about:blank"}, timeout=8.0)
                new_tid = str(created.get("targetId") or "")
                if new_tid:
                    self.known_pages[new_tid] = {"targetId": new_tid, "type": "page", "url": "about:blank", "title": ""}
                    await self.attach_page(new_tid)
                    return
            raise HarnessError(f"No inspectable page targets found in workspace '{self.env_id}'.", "NO_PAGE_TARGET")

        # Pick first attached/active non-blank page, or first page
        chosen = pages[0]
        for p in pages:
            u = str(p.get("url") or "")
            if u and u not in ("about:blank", "chrome://newtab/"):
                chosen = p
                break
        await self.attach_page(str(chosen["targetId"]))

    async def attach_page(self, target_id: str, *, auto_followed_from_idx: int | None = None) -> None:
        """Switch active CDP sessionId to target_id WITHOUT calling Target.activateTarget."""
        prev_sid = self.active_session_id
        att = await self.send(
            "Target.attachToTarget",
            {"targetId": target_id, "flatten": True},
            timeout=8.0,
        )
        sid = str(att.get("sessionId") or "")
        if not sid:
            raise HarnessError(f"Failed to attach to page target {target_id}.", "ATTACH_FAILED")

        self.active_target_id = target_id
        self.active_session_id = sid
        self._target_to_session[target_id] = sid
        self._session_to_target[sid] = target_id
        self.auto_followed_from = auto_followed_from_idx
        self.inflight_requests.clear()
        self.open_dialogs.clear()
        self.clear_compliance_state()
        self.shot_css_w = float(self.css_w)
        self.shot_css_h = float(self.css_h)

        # Detach previous session ONLY after updating active_session_id and only when prev_sid != sid
        if prev_sid and prev_sid != sid:
            old_tid = self._session_to_target.pop(prev_sid, "")
            if old_tid and self._target_to_session.get(old_tid) == prev_sid:
                self._target_to_session.pop(old_tid, None)
            try:
                await self.send("Target.detachFromTarget", {"sessionId": prev_sid}, timeout=3.0)
            except Exception:
                pass

        tinfo = self.known_pages.get(target_id) or {}
        self.active_url = str(tinfo.get("url") or "")
        self.active_title = str(tinfo.get("title") or "")

        # Enable read-safe C++ domains on the page session
        init_tasks = [
            self.send("Page.enable", session_id=sid, timeout=6.0),
            self.send("DOM.enable", session_id=sid, timeout=6.0),
            self.send(
                "Target.setAutoAttach",
                {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True},
                session_id=sid,
                timeout=6.0,
            ),
        ]
        if self.mode == "exclusive":
            init_tasks.append(self.send("Network.enable", {"maxPostDataSize": 0}, session_id=sid, timeout=6.0))
        await asyncio.gather(*init_tasks, return_exceptions=True)

        # Fetch current frame tree for accurate URL + loaderId
        try:
            ft = await self.send("Page.getFrameTree", session_id=sid, timeout=5.0)
            frame = (ft.get("frameTree") or {}).get("frame") or {}
            if frame.get("url"):
                self.active_url = str(frame["url"])
            if frame.get("id"):
                self.active_loader_id = str(frame.get("loaderId") or "")
        except Exception:
            pass

    async def refresh_tab_list(self) -> tuple[list[dict[str, Any]], int]:
        try:
            res = await self.send("Target.getTargets", timeout=5.0)
            infos = res.get("targetInfos") if isinstance(res.get("targetInfos"), list) else []
            fresh_pages: dict[str, dict[str, Any]] = {}
            ordered: list[dict[str, Any]] = []
            for t in infos:
                if not isinstance(t, dict):
                    continue
                tid = str(t.get("targetId") or "")
                ttype = str(t.get("type") or "")
                url = str(t.get("url") or "")
                if tid and ttype == "page" and not url.startswith("devtools://"):
                    fresh_pages[tid] = t
                    ordered.append(t)
            self.known_pages = fresh_pages
            active_idx = 1
            for idx, p in enumerate(ordered, start=1):
                if p.get("targetId") == self.active_target_id:
                    active_idx = idx
                    self.active_url = str(p.get("url") or self.active_url)
                    self.active_title = str(p.get("title") or self.active_title)
                    break
            return ordered, active_idx
        except Exception:
            pages = list(self.known_pages.values())
            return pages, 1

    async def ensure_active_page(self) -> None:
        """Ensure active_target_id and active_session_id refer to a live page target."""
        tabs, _ = await self.refresh_tab_list()
        if (
            self.active_target_id
            and self.active_session_id
            and self.active_target_id in self.known_pages
        ):
            return
        usable = [
            p
            for p in tabs
            if p.get("targetId")
            and not str(p.get("url") or "").startswith("devtools://")
            and "127.0.0.1:9300" not in str(p.get("url") or "")
        ]
        if not usable:
            usable = [p for p in tabs if p.get("targetId")]
        if usable:
            chosen = usable[0]
            for p in usable:
                u = str(p.get("url") or "")
                if u and u not in ("about:blank", "chrome://newtab/"):
                    chosen = p
                    break
            await self.attach_page(str(chosen["targetId"]))
            return
        if self.mode == "exclusive":
            created = await self.send("Target.createTarget", {"url": "about:blank"}, timeout=8.0)
            new_tid = str(created.get("targetId") or "")
            if new_tid:
                self.known_pages[new_tid] = {"targetId": new_tid, "type": "page", "url": "about:blank", "title": ""}
                await self.attach_page(new_tid)
                return
        raise HarnessError(f"No inspectable page targets found in workspace '{self.env_id}'.", "NO_PAGE_TARGET")

    async def check_and_follow_popup(self) -> bool:
        """If a click/Enter spawned a new page target, follow its sessionId without stealing X11 focus."""
        while self.new_popup_queue:
            new_tid = self.new_popup_queue.pop(0)
            if new_tid in self.known_pages and new_tid != self.active_target_id:
                _, prev_idx = await self.refresh_tab_list()
                if self.active_target_id:
                    self.opener_stack.append(self.active_target_id)
                await self.attach_page(new_tid, auto_followed_from_idx=prev_idx)
                return True
        return False

    async def micro_settle(self, *, base_wait_ms: int = 100, max_settle_ms: int = 2500) -> bool:
        """
        Event-driven micro-settle (80~2500ms):
        1. Fixed initial observation window (`base_wait_ms`, minimum 80ms).
        2. Auto-follows new target="_blank" / window.open tabs (sessionId only, zero X11 focus steal).
        3. If network XHR/Fetch/Document requests or frame navigations started, waits until
           inflight_requests == 0 holds quiet for 150ms, up to `max_settle_ms`.
        Returns True if a popup tab was auto-followed.
        """
        start = time.monotonic()
        deadline = start + (max(80, min(5000, max_settle_ms)) / 1000.0)
        init_wait = max(0.080, min(0.500, base_wait_ms / 1000.0))
        await asyncio.sleep(init_wait)

        followed = await self.check_and_follow_popup()
        if followed:
            # Give newly opened tab a brief window to start navigation & render
            await asyncio.sleep(0.18)

        had_activity = (
            bool(self.inflight_requests)
            or self.last_nav_mono >= start - 0.05
            or self.last_net_activity_mono >= start - 0.05
            or followed
        )
        if not had_activity:
            return followed

        quiet_since: float | None = None
        while time.monotonic() < deadline:
            if await self.check_and_follow_popup():
                followed = True
                quiet_since = None
            if self.open_dialogs:
                break
            now = time.monotonic()
            nav_recent = (now - self.last_nav_mono) < 0.22 and self.last_load_fired_mono < self.last_nav_mono
            if not self.inflight_requests and not nav_recent:
                if quiet_since is None:
                    quiet_since = now
                elif (now - quiet_since) >= 0.15:
                    break
            else:
                quiet_since = None
            await asyncio.sleep(0.05)

        return followed


# ---------------------------------------------------------------------------
# Coordinate Quantization, Key & Mouse Dispatch Helpers
# ---------------------------------------------------------------------------

def quantize_coord(val: float, limit: int, dpr: float) -> int | float:
    upper = max(1.0, float(limit) - 1.0)
    clamped = max(1.0, min(upper, float(val)))
    d = float(dpr) if dpr and dpr > 0 else 1.0
    snapped = round(clamped * d) / d
    if abs(d - 1.0) < 1e-6 or abs(snapped - round(snapped)) < 1e-6:
        return int(round(snapped))
    return round(snapped, 4)


def compute_shot_css_size(
    raw_w: int,
    raw_h: int,
    css_w: int,
    css_h: int,
    dpr: float,
) -> tuple[float, float]:
    """
    Derive the CSS pixel span covered by the full screenshot surface (including classic scrollbars).
    When 0 <= raw / dpr - css <= 28 (works even with dual scrollbars), return raw / dpr so SoM,
    image_px, and norm_1000 all map cleanly without right/bottom scrollbar drift.
    """
    d = float(dpr) if dpr and dpr > 0.0 else 1.0
    est_w = (raw_w / d) if raw_w > 0 else float(css_w)
    est_h = (raw_h / d) if raw_h > 0 else float(css_h)
    shot_css_w = est_w if (css_w > 0 and 0.0 <= (est_w - float(css_w)) <= 28.0) else float(css_w)
    shot_css_h = est_h if (css_h > 0 and 0.0 <= (est_h - float(css_h)) <= 28.0) else float(css_h)
    return shot_css_w, shot_css_h


def _derive_dpr(
    metrics_res: dict[str, Any],
    *,
    cw: int,
    ch: int,
    raw_png_w: int = 0,
    raw_png_h: int = 0,
) -> float:
    """
    Derive effective device pixel ratio / page zoom accurately in Blink.
    Avoids visualViewport.clientWidth / cssVisualViewport.clientWidth (which is always 1.0 in Blink):
    prefers visualViewport.zoom (> 0 and != 1.0), combined with contentSize/cssContentSize and
    raw screenshot pixel ratios, falling back to vw/cw or 1.0.
    """
    vis_vp = metrics_res.get("visualViewport") if isinstance(metrics_res.get("visualViewport"), dict) else {}
    css_vp = (
        metrics_res.get("cssVisualViewport")
        or metrics_res.get("cssLayoutViewport")
        or {}
    )
    if not isinstance(css_vp, dict):
        css_vp = {}

    dpr: float = 0.0
    zoom_raw = vis_vp.get("zoom")
    if zoom_raw is None:
        zoom_raw = css_vp.get("zoom")
    try:
        zoom_val = float(zoom_raw) if zoom_raw is not None else 0.0
    except (TypeError, ValueError):
        zoom_val = 0.0
    if zoom_val > 0.0 and abs(zoom_val - 1.0) > 1e-3:
        dpr = round(zoom_val, 4)

    content_sz = metrics_res.get("contentSize") if isinstance(metrics_res.get("contentSize"), dict) else {}
    css_content_sz = metrics_res.get("cssContentSize") if isinstance(metrics_res.get("cssContentSize"), dict) else {}
    c_w = float(content_sz.get("width") or 0.0)
    cc_w = float(css_content_sz.get("width") or 0.0)
    c_h = float(content_sz.get("height") or 0.0)
    cc_h = float(css_content_sz.get("height") or 0.0)
    metrics_ratio = 0.0
    if c_w > 0.0 and cc_w > 0.0:
        metrics_ratio = c_w / cc_w
    elif c_h > 0.0 and cc_h > 0.0:
        metrics_ratio = c_h / cc_h

    if dpr <= 0.0 and metrics_ratio > 0.0 and abs(metrics_ratio - 1.0) > 0.02:
        dpr = round(metrics_ratio, 2)

    if raw_png_w > 0 and raw_png_h > 0 and cw > 0 and ch > 0:
        if dpr <= 0.0:
            if not (-2.0 <= (raw_png_w - cw) <= 28.0 and -2.0 <= (raw_png_h - ch) <= 28.0):
                matched_std = 0.0
                for std_d in (1.0, 1.25, 1.5, 1.75, 2.0, 2.25, 2.5, 3.0):
                    sdx = (raw_png_w / std_d) - cw
                    sdy = (raw_png_h / std_d) - ch
                    if -2.0 <= sdx <= 28.0 and -2.0 <= sdy <= 28.0:
                        matched_std = std_d
                        break
                if matched_std > 0.0:
                    dpr = matched_std
                else:
                    dpr = round(min(raw_png_w / float(cw), raw_png_h / float(ch)), 2)
        elif raw_png_w > cw * dpr * 1.15 and raw_png_h > ch * dpr * 1.15:
            # Handle combined browser zoom + Retina deviceScaleFactor (e.g. zoom=1.25 & DSF=2 -> 2.5)
            matched_std = 0.0
            for std_d in (1.5, 1.75, 2.0, 2.25, 2.5, 3.0, 3.5, 4.0):
                sdx = (raw_png_w / std_d) - cw
                sdy = (raw_png_h / std_d) - ch
                if -2.0 <= sdx <= 28.0 and -2.0 <= sdy <= 28.0:
                    matched_std = std_d
                    break
            dpr = matched_std if matched_std > 0.0 else round(min(raw_png_w / float(cw), raw_png_h / float(ch)), 2)

    if dpr <= 0.0:
        vw = float(vis_vp.get("clientWidth") or cw)
        if cw > 0 and vw > 0 and abs((vw / cw) - 1.0) > 1e-3:
            dpr = round(vw / cw, 2)
        else:
            dpr = 1.0

    return round(dpr, 4) if dpr > 0.0 else 1.0


def convert_tier3_coords(
    x: float,
    y: float,
    coord_space: str,
    *,
    css_w: int,
    css_h: int,
    sent_img_w: int,
    sent_img_h: int,
    dpr: float,
    shot_css_w: float | None = None,
    shot_css_h: float | None = None,
) -> tuple[int | float, int | float]:
    cs = str(coord_space or "").strip().lower()
    if cs not in VALID_COORD_SPACES:
        raise CoordValidationError(
            f"Missing or invalid coord_space={coord_space!r}. When using (x, y) coordinates, you MUST explicitly "
            f"specify coord_space as one of: 'norm_1000', 'image_px', or 'viewport_css' (auto-guessing is disabled). "
            f"Current viewport_css={css_w}x{css_h}, image_px={sent_img_w}x{sent_img_h}."
        )
    try:
        fx = float(x)
        fy = float(y)
    except (TypeError, ValueError):
        raise CoordValidationError(f"Coordinates x={x!r}, y={y!r} must be numeric values.") from None

    if not (math.isfinite(fx) and math.isfinite(fy)):
        raise CoordValidationError("Coordinates x, y must be finite numbers.")

    eff_shot_w = float(shot_css_w) if shot_css_w and shot_css_w > 0.0 else float(css_w)
    eff_shot_h = float(shot_css_h) if shot_css_h and shot_css_h > 0.0 else float(css_h)

    if cs == "norm_1000":
        if not (0.0 <= fx <= 1000.0 and 0.0 <= fy <= 1000.0):
            raise CoordValidationError(f"norm_1000 coordinates ({fx}, {fy}) must be within [0, 1000].")
        raw_x = (fx / 1000.0) * eff_shot_w
        raw_y = (fy / 1000.0) * eff_shot_h
    elif cs == "image_px":
        iw = max(1, sent_img_w)
        ih = max(1, sent_img_h)
        if not (0.0 <= fx <= iw + 2 and 0.0 <= fy <= ih + 2):
            raise CoordValidationError(
                f"image_px coordinates ({fx}, {fy}) exceed last screenshot dimensions ({iw}x{ih})."
            )
        raw_x = fx * (eff_shot_w / float(iw))
        raw_y = fy * (eff_shot_h / float(ih))
    else:  # viewport_css
        if not (0.0 <= fx <= css_w + 2 and 0.0 <= fy <= css_h + 2):
            raise CoordValidationError(
                f"viewport_css coordinates ({fx}, {fy}) exceed CSS viewport dimensions ({css_w}x{css_h})."
            )
        raw_x = fx
        raw_y = fy

    return quantize_coord(raw_x, css_w, dpr), quantize_coord(raw_y, css_h, dpr)


_SPECIAL_KEYS: dict[str, tuple[str, str, int, str]] = {
    "enter": ("Enter", "Enter", 13, "\r"),
    "return": ("Enter", "Enter", 13, "\r"),
    "tab": ("Tab", "Tab", 9, ""),
    "escape": ("Escape", "Escape", 27, ""),
    "esc": ("Escape", "Escape", 27, ""),
    "backspace": ("Backspace", "Backspace", 8, ""),
    "delete": ("Delete", "Delete", 46, ""),
    "space": (" ", "Space", 32, " "),
    "arrowup": ("ArrowUp", "ArrowUp", 38, ""),
    "up": ("ArrowUp", "ArrowUp", 38, ""),
    "arrowdown": ("ArrowDown", "ArrowDown", 40, ""),
    "down": ("ArrowDown", "ArrowDown", 40, ""),
    "arrowleft": ("ArrowLeft", "ArrowLeft", 37, ""),
    "left": ("ArrowLeft", "ArrowLeft", 37, ""),
    "arrowright": ("ArrowRight", "ArrowRight", 39, ""),
    "right": ("ArrowRight", "ArrowRight", 39, ""),
    "home": ("Home", "Home", 36, ""),
    "end": ("End", "End", 35, ""),
    "pageup": ("PageUp", "PageUp", 33, ""),
    "pagedown": ("PageDown", "PageDown", 34, ""),
}

_SHIFTED_PUNCT: dict[str, tuple[str, int]] = {
    "!": ("Digit1", 49), "@": ("Digit2", 50), "#": ("Digit3", 51), "$": ("Digit4", 52),
    "%": ("Digit5", 53), "^": ("Digit6", 54), "&": ("Digit7", 55), "*": ("Digit8", 56),
    "(": ("Digit9", 57), ")": ("Digit0", 48), "_": ("Minus", 189), "+": ("Equal", 187),
    "{": ("BracketLeft", 219), "}": ("BracketRight", 221), "|": ("Backslash", 220),
    ":": ("Semicolon", 186), '"': ("Quote", 222), "<": ("Comma", 188), ">": ("Period", 190),
    "?": ("Slash", 191), "~": ("Backquote", 192),
}

_UNSHIFTED_PUNCT: dict[str, tuple[str, int]] = {
    "-": ("Minus", 189), "=": ("Equal", 187), "[": ("BracketLeft", 219), "]": ("BracketRight", 221),
    "\\": ("Backslash", 220), ";": ("Semicolon", 186), "'": ("Quote", 222), ",": ("Comma", 188),
    ".": ("Period", 190), "/": ("Slash", 191), "`": ("Backquote", 192), " ": ("Space", 32),
}


def _char_key_spec(ch: str) -> tuple[str, str, int, int]:
    """Return (key, code, windowsVirtualKeyCode, modifiers) for an ASCII character."""
    if "a" <= ch <= "z":
        vk = ord(ch.upper())
        return ch, f"Key{ch.upper()}", vk, 0
    if "A" <= ch <= "Z":
        vk = ord(ch)
        return ch, f"Key{ch}", vk, 8  # Shift=8
    if "0" <= ch <= "9":
        vk = ord(ch)
        return ch, f"Digit{ch}", vk, 0
    if ch in _SHIFTED_PUNCT:
        code, vk = _SHIFTED_PUNCT[ch]
        return ch, code, vk, 8
    if ch in _UNSHIFTED_PUNCT:
        code, vk = _UNSHIFTED_PUNCT[ch]
        return ch, code, vk, 0
    return ch, "", ord(ch), 0


async def dispatch_mouse_click_sequence(
    cdp: NativeCDPSession,
    qx: int | float,
    qy: int | float,
    *,
    button: str = "left",
    click_count: int = 1,
    hover_only: bool = False,
) -> None:
    sid = cdp.active_session_id
    sx, sy = cdp.last_mouse_xy
    steps = 3
    for i in range(1, steps + 1):
        frac = i / float(steps)
        ix = quantize_coord(float(sx) + (float(qx) - float(sx)) * frac, cdp.css_w, cdp.dpr)
        iy = quantize_coord(float(sy) + (float(qy) - float(sy)) * frac, cdp.css_h, cdp.dpr)
        await cdp.send(
            "Input.dispatchMouseEvent",
            {
                "type": "mouseMoved",
                "x": ix,
                "y": iy,
                "button": "none",
                "buttons": 0,
                "pointerType": "mouse",
            },
            session_id=sid,
        )
        if i < steps:
            await asyncio.sleep(random.uniform(0.004, 0.009))

    cdp.last_mouse_xy = (qx, qy)
    if hover_only:
        return

    btn = button if button in ("left", "right", "middle") else "left"
    btn_mask = {"left": 1, "right": 2, "middle": 4}[btn]

    for c_idx in range(1, click_count + 1):
        await cdp.send(
            "Input.dispatchMouseEvent",
            {
                "type": "mousePressed",
                "x": qx,
                "y": qy,
                "button": btn,
                "buttons": btn_mask,
                "clickCount": c_idx,
                "pointerType": "mouse",
            },
            session_id=sid,
        )
        await asyncio.sleep(random.uniform(0.010, 0.022))
        await cdp.send(
            "Input.dispatchMouseEvent",
            {
                "type": "mouseReleased",
                "x": qx,
                "y": qy,
                "button": btn,
                "buttons": 0,
                "clickCount": c_idx,
                "pointerType": "mouse",
            },
            session_id=sid,
        )
        if c_idx < click_count:
            await asyncio.sleep(random.uniform(0.035, 0.065))


async def dispatch_key_chord(cdp: NativeCDPSession, key_spec: str) -> None:
    sid = cdp.active_session_id
    parts = [p.strip() for p in str(key_spec).split("+") if p.strip()]
    if not parts:
        return
    mods = 0
    mod_downs: list[tuple[str, str, int]] = []
    main_part = parts[-1]
    for m in parts[:-1]:
        ml = m.lower()
        if ml in ("ctrl", "control"):
            mods |= 2
            mod_downs.append(("Control", "ControlLeft", 17))
        elif ml == "alt":
            mods |= 1
            mod_downs.append(("Alt", "AltLeft", 18))
        elif ml in ("meta", "cmd", "command", "super"):
            mods |= 4
            mod_downs.append(("Meta", "MetaLeft", 91))
        elif ml == "shift":
            mods |= 8
            mod_downs.append(("Shift", "ShiftLeft", 16))

    for mk, mcode, mvk in mod_downs:
        await cdp.send(
            "Input.dispatchKeyEvent",
            {"type": "rawKeyDown", "key": mk, "code": mcode, "windowsVirtualKeyCode": mvk, "modifiers": mods},
            session_id=sid,
        )

    low = main_part.lower()
    if low in _SPECIAL_KEYS:
        k, code, vk, txt = _SPECIAL_KEYS[low]
        down_params: dict[str, Any] = {
            "type": "keyDown" if txt else "rawKeyDown",
            "key": k,
            "code": code,
            "windowsVirtualKeyCode": vk,
            "nativeVirtualKeyCode": vk,
            "modifiers": mods,
        }
        if txt and not (mods & 6):
            down_params["text"] = txt
            down_params["unmodifiedText"] = txt
        await cdp.send("Input.dispatchKeyEvent", down_params, session_id=sid)
        await asyncio.sleep(random.uniform(0.012, 0.025))
        await cdp.send(
            "Input.dispatchKeyEvent",
            {"type": "keyUp", "key": k, "code": code, "windowsVirtualKeyCode": vk, "modifiers": mods},
            session_id=sid,
        )
    elif len(main_part) == 1 and ord(main_part) < 128:
        k, code, vk, ch_mod = _char_key_spec(main_part)
        eff_mods = mods | (ch_mod if not mods else 0)
        down_params = {
            "type": "keyDown" if not (eff_mods & 6) else "rawKeyDown",
            "key": k.lower() if (eff_mods & 2) else k,
            "code": code,
            "windowsVirtualKeyCode": vk,
            "nativeVirtualKeyCode": vk,
            "modifiers": eff_mods,
        }
        if not (eff_mods & 6):
            down_params["text"] = k
            down_params["unmodifiedText"] = k
        await cdp.send("Input.dispatchKeyEvent", down_params, session_id=sid)
        await asyncio.sleep(random.uniform(0.012, 0.025))
        await cdp.send(
            "Input.dispatchKeyEvent",
            {"type": "keyUp", "key": down_params["key"], "code": code, "windowsVirtualKeyCode": vk, "modifiers": eff_mods},
            session_id=sid,
        )
    else:
        await cdp.send("Input.insertText", {"text": main_part}, session_id=sid)

    for mk, mcode, mvk in reversed(mod_downs):
        await cdp.send(
            "Input.dispatchKeyEvent",
            {"type": "keyUp", "key": mk, "code": mcode, "windowsVirtualKeyCode": mvk, "modifiers": 0},
            session_id=sid,
        )


async def dispatch_text_input(
    cdp: NativeCDPSession,
    text: str,
    *,
    backend_node_id: int | None = None,
    clear_first: bool = False,
) -> None:
    sid = cdp.active_session_id
    if backend_node_id:
        try:
            await cdp.send("DOM.focus", {"backendNodeId": backend_node_id}, session_id=sid, timeout=4.0)
        except Exception:
            pass

    if clear_first:
        await dispatch_key_chord(cdp, "Control+a")
        await asyncio.sleep(0.02)
        await dispatch_key_chord(cdp, "Backspace")
        await asyncio.sleep(0.02)

    if not text:
        return

    is_ascii_printable = all((32 <= ord(c) < 127) or c in ("\n", "\t") for c in text)
    if is_ascii_printable and len(text) <= 60:
        for ch in text:
            if ch == "\n":
                await dispatch_key_chord(cdp, "Enter")
            elif ch == "\t":
                await dispatch_key_chord(cdp, "Tab")
            else:
                k, code, vk, mods = _char_key_spec(ch)
                if mods & 8:
                    await cdp.send(
                        "Input.dispatchKeyEvent",
                        {"type": "rawKeyDown", "key": "Shift", "code": "ShiftLeft", "windowsVirtualKeyCode": 16, "modifiers": 8},
                        session_id=sid,
                    )
                await cdp.send(
                    "Input.dispatchKeyEvent",
                    {
                        "type": "keyDown",
                        "key": k,
                        "code": code,
                        "windowsVirtualKeyCode": vk,
                        "nativeVirtualKeyCode": vk,
                        "modifiers": mods,
                        "text": ch,
                        "unmodifiedText": ch.lower() if "A" <= ch <= "Z" else ch,
                    },
                    session_id=sid,
                )
                await asyncio.sleep(random.uniform(0.008, 0.016))
                await cdp.send(
                    "Input.dispatchKeyEvent",
                    {
                        "type": "keyUp",
                        "key": k,
                        "code": code,
                        "windowsVirtualKeyCode": vk,
                        "modifiers": mods,
                    },
                    session_id=sid,
                )
                if mods & 8:
                    await cdp.send(
                        "Input.dispatchKeyEvent",
                        {"type": "keyUp", "key": "Shift", "code": "ShiftLeft", "windowsVirtualKeyCode": 16, "modifiers": 0},
                        session_id=sid,
                    )
            await asyncio.sleep(random.uniform(0.018, 0.045))
    else:
        # Non-ASCII CJK/Emoji or long >60-char body paragraph fallback
        await cdp.send("Input.insertText", {"text": text}, session_id=sid)


# ---------------------------------------------------------------------------
# DOMSnapshot + Accessibility Tree + Passive Compliance + Pillow SoM
# ---------------------------------------------------------------------------

def _s_get(strings: list[str], idx: Any) -> str:
    if isinstance(idx, int) and 0 <= idx < len(strings):
        return strings[idx]
    return ""


def _parse_ax_map(ax_res: dict[str, Any]) -> tuple[dict[int, dict[str, Any]], list[str]]:
    """Return (backendNodeId -> ax_info, visible_text_snippets_for_compliance)."""
    nodes = ax_res.get("nodes") if isinstance(ax_res.get("nodes"), list) else []
    by_backend: dict[int, dict[str, Any]] = {}
    text_samples: list[str] = []

    for n in nodes:
        if not isinstance(n, dict) or n.get("ignored"):
            continue
        role_v = (n.get("role") or {}).get("value")
        role = str(role_v or "").strip().lower()
        name = str((n.get("name") or {}).get("value") or "").strip()
        val = str((n.get("value") or {}).get("value") or "").strip()
        if name and len(text_samples) < 160:
            text_samples.append(name[:120])

        states: list[str] = []
        props = n.get("properties") if isinstance(n.get("properties"), list) else []
        disabled = False
        for p in props:
            if not isinstance(p, dict):
                continue
            pname = str(p.get("name") or "")
            pval = (p.get("value") or {}).get("value")
            if pname == "disabled" and pval is True:
                disabled = True
                states.append("disabled")
            elif pname == "checked" and pval in (True, "true", "mixed"):
                states.append("checked" if pval != "mixed" else "mixed")
            elif pname == "expanded" and isinstance(pval, bool):
                states.append("expanded" if pval else "collapsed")
            elif pname == "focused" and pval is True:
                states.append("focused")
            elif pname == "required" and pval is True:
                states.append("required")

        bnid = n.get("backendDOMNodeId")
        if isinstance(bnid, int) and bnid > 0:
            prev = by_backend.get(bnid)
            if prev is None or (role in INTERACTIVE_AX_ROLES and prev["role"] not in INTERACTIVE_AX_ROLES):
                by_backend[bnid] = {
                    "role": role,
                    "name": name,
                    "value": val,
                    "states": states,
                    "disabled": disabled,
                }
    return by_backend, text_samples


def _extract_candidates_from_snapshot(
    snap_res: dict[str, Any],
    ax_by_backend: dict[int, dict[str, Any]],
    *,
    css_w: int,
    css_h: int,
    page_scroll_x: float,
    page_scroll_y: float,
    dpr: float,
    layout_metrics: dict[str, Any] | None = None,
) -> tuple[list[InteractiveRef], dict[int, int], int]:
    """
    Extract visible interactive elements from DOMSnapshot + AXTree.
    Returns (sorted_candidates, parent_backend_map, total_dom_nodes).
    """
    strings = snap_res.get("strings") if isinstance(snap_res.get("strings"), list) else []
    docs = snap_res.get("documents") if isinstance(snap_res.get("documents"), list) else []
    if not docs:
        return [], {}, 0

    parent_backend_map: dict[int, int] = {}
    vp_clip = (0.0, 0.0, float(css_w), float(css_h))
    doc_offsets: dict[int, tuple[float, float]] = {0: (0.0, 0.0)}
    doc_clips: dict[int, tuple[float, float, float, float]] = {0: vp_clip}
    total_dom_nodes = 0
    raw_items: list[dict[str, Any]] = []

    # Pre-pass: determine if DOMSnapshot bounds are in physical (metrics_scale/DPR) or CSS pixels
    lm = layout_metrics if isinstance(layout_metrics, dict) else {}
    content_sz = lm.get("contentSize") if isinstance(lm.get("contentSize"), dict) else {}
    css_content_sz = lm.get("cssContentSize") if isinstance(lm.get("cssContentSize"), dict) else {}
    c_w = float(content_sz.get("width") or 0.0)
    cc_w = float(css_content_sz.get("width") or 0.0)
    c_h = float(content_sz.get("height") or 0.0)
    cc_h = float(css_content_sz.get("height") or 0.0)

    if c_w > 0.0 and cc_w > 0.0:
        metrics_scale = c_w / cc_w
    elif c_h > 0.0 and cc_h > 0.0:
        metrics_scale = c_h / cc_h
    else:
        metrics_scale = float(dpr) if dpr and dpr > 0.0 else 1.0

    css_cw = cc_w if cc_w > 0.0 else float(css_w)
    doc0 = docs[0] if isinstance(docs[0], dict) else {}
    doc0_cw = float(doc0.get("contentWidth") or 0.0)
    doc0_ch = float(doc0.get("contentHeight") or 0.0)
    snap_scale = 1.0
    if metrics_scale > 0.0 and abs(metrics_scale - 1.0) > 0.02:
        if doc0_cw > 0.0 and css_cw > 0.0:
            if abs(doc0_cw - css_cw * metrics_scale) < abs(doc0_cw - css_cw):
                snap_scale = metrics_scale
        elif doc0_ch > 0.0 and (cc_h > 0.0 or css_h > 0):
            ref_ch = cc_h if cc_h > 0.0 else float(css_h)
            if abs(doc0_ch - ref_ch * metrics_scale) < abs(doc0_ch - ref_ch):
                snap_scale = metrics_scale
    # Snap within 2% of dpr to eliminate Blink AdjustInt fractional rounding drift & reflow anomalies
    if dpr > 0.0 and abs(snap_scale - 1.0) > 0.02 and abs(snap_scale - dpr) / max(dpr, 1e-6) <= 0.02:
        snap_scale = float(dpr)

    for doc_idx, doc in enumerate(docs):
        if not isinstance(doc, dict):
            continue
        # Skip hidden / display:none / unseeded subdocuments (never default absent subdoc to (0, 0))
        if doc_idx > 0 and doc_idx not in doc_offsets:
            continue
        frame_ox, frame_oy = doc_offsets[doc_idx]
        clip_x1, clip_y1, clip_x2, clip_y2 = doc_clips.get(doc_idx, vp_clip)
        if (clip_x2 - clip_x1) < 6.0 or (clip_y2 - clip_y1) < 6.0:
            continue

        nodes = doc.get("nodes") if isinstance(doc.get("nodes"), dict) else {}
        layout = doc.get("layout") if isinstance(doc.get("layout"), dict) else {}

        parent_indices = nodes.get("parentIndex") if isinstance(nodes.get("parentIndex"), list) else []
        node_names = nodes.get("nodeName") if isinstance(nodes.get("nodeName"), list) else []
        backend_ids = nodes.get("backendNodeId") if isinstance(nodes.get("backendNodeId"), list) else []
        attrs_list = nodes.get("attributes") if isinstance(nodes.get("attributes"), list) else []
        clickable_rare = (nodes.get("isClickable") or {}).get("index") or []
        clickable_set = set(clickable_rare) if isinstance(clickable_rare, list) else set()

        content_doc_rare = nodes.get("contentDocumentIndex") if isinstance(nodes.get("contentDocumentIndex"), dict) else {}
        cd_indices = content_doc_rare.get("index") if isinstance(content_doc_rare.get("index"), list) else []
        cd_values = content_doc_rare.get("value") if isinstance(content_doc_rare.get("value"), list) else []
        iframe_node_to_subdoc = dict(zip(cd_indices, cd_values))

        total_dom_nodes += len(backend_ids)

        for n_i, bnid in enumerate(backend_ids):
            if isinstance(bnid, int) and bnid > 0 and n_i < len(parent_indices):
                p_i = parent_indices[n_i]
                if isinstance(p_i, int) and 0 <= p_i < len(backend_ids):
                    p_bnid = backend_ids[p_i]
                    if isinstance(p_bnid, int) and p_bnid > 0:
                        parent_backend_map[bnid] = p_bnid

        raw_sx = doc.get("scrollOffsetX")
        raw_sy = doc.get("scrollOffsetY")
        if raw_sx is not None:
            scroll_x = float(raw_sx) / snap_scale
        else:
            scroll_x = float(page_scroll_x) if doc_idx == 0 else 0.0
        if raw_sy is not None:
            scroll_y = float(raw_sy) / snap_scale
        else:
            scroll_y = float(page_scroll_y) if doc_idx == 0 else 0.0

        l_node_indices = layout.get("nodeIndex") if isinstance(layout.get("nodeIndex"), list) else []
        l_bounds = layout.get("bounds") if isinstance(layout.get("bounds"), list) else []
        l_styles = layout.get("styles") if isinstance(layout.get("styles"), list) else []
        l_texts = layout.get("text") if isinstance(layout.get("text"), list) else []

        # Collect inline text per parent element for fallback label extraction
        node_inline_text: dict[int, list[str]] = {}
        for l_i, n_idx in enumerate(l_node_indices):
            if not isinstance(n_idx, int) or n_idx < 0 or n_idx >= len(node_names):
                continue
            t_str = _s_get(strings, l_texts[l_i] if l_i < len(l_texts) else -1).strip()
            if t_str and n_idx < len(parent_indices):
                p_idx = parent_indices[n_idx]
                if isinstance(p_idx, int) and p_idx >= 0:
                    node_inline_text.setdefault(p_idx, []).append(t_str)

        for l_i, n_idx in enumerate(l_node_indices):
            if not isinstance(n_idx, int) or n_idx < 0 or n_idx >= len(backend_ids):
                continue
            if l_i >= len(l_bounds) or not isinstance(l_bounds[l_i], list) or len(l_bounds[l_i]) < 4:
                continue

            bx, by, bw, bh = [float(v) / snap_scale for v in l_bounds[l_i][:4]]
            vx = frame_ox + (bx - scroll_x)
            vy = frame_oy + (by - scroll_y)

            styles_row = l_styles[l_i] if l_i < len(l_styles) and isinstance(l_styles[l_i], list) else []
            display = _s_get(strings, styles_row[0] if len(styles_row) > 0 else -1).lower()
            visibility = _s_get(strings, styles_row[1] if len(styles_row) > 1 else -1).lower()
            opacity_s = _s_get(strings, styles_row[2] if len(styles_row) > 2 else -1).strip()
            pointer_ev = _s_get(strings, styles_row[3] if len(styles_row) > 3 else -1).lower()
            cursor = _s_get(strings, styles_row[4] if len(styles_row) > 4 else -1).lower()

            if display == "none" or visibility in ("hidden", "collapse") or pointer_ev == "none":
                continue
            try:
                if opacity_s and float(opacity_s) <= 0.01:
                    continue
            except ValueError:
                pass

            # Clip element box against enclosing document/iframe clip rect (intersected with viewport)
            ix1 = max(clip_x1, vx)
            iy1 = max(clip_y1, vy)
            ix2 = min(clip_x2, vx + bw)
            iy2 = min(clip_y2, vy + bh)
            iw = ix2 - ix1
            ih = iy2 - iy1

            # Seed child iframe origin & clip ONLY after host iframe visibility & non-zero size checks
            if n_idx in iframe_node_to_subdoc:
                sub_idx = iframe_node_to_subdoc[n_idx]
                if isinstance(sub_idx, int) and sub_idx > 0 and bw > 0.0 and bh > 0.0 and iw >= 6.0 and ih >= 6.0:
                    doc_offsets[sub_idx] = (vx, vy)
                    doc_clips[sub_idx] = (ix1, iy1, ix2, iy2)

            if iw < 6.0 or ih < 6.0:
                continue

            bnid = backend_ids[n_idx]
            if not isinstance(bnid, int) or bnid <= 0:
                continue

            tag = _s_get(strings, node_names[n_idx] if n_idx < len(node_names) else -1).upper()
            if not tag or tag.startswith("#") or tag in ("HTML", "BODY", "HEAD", "SCRIPT", "STYLE", "NOSCRIPT"):
                continue

            # Parse DOM attributes for fallback role/label/type
            attr_pairs = attrs_list[n_idx] if n_idx < len(attrs_list) and isinstance(attrs_list[n_idx], list) else []
            attr_map: dict[str, str] = {}
            for ai in range(0, len(attr_pairs) - 1, 2):
                ak = _s_get(strings, attr_pairs[ai]).lower()
                av = _s_get(strings, attr_pairs[ai + 1])
                if ak:
                    attr_map[ak] = av

            if tag == "INPUT" and attr_map.get("type", "").lower() == "hidden":
                continue

            ax = ax_by_backend.get(bnid)
            ax_role = ax["role"] if ax else ""
            dom_role = attr_map.get("role", "").lower()
            eff_role = ax_role if ax_role in INTERACTIVE_AX_ROLES else (dom_role if dom_role in INTERACTIVE_AX_ROLES else "")

            is_interactive = (
                bool(eff_role)
                or tag in INTERACTIVE_HTML_TAGS
                or cursor == "pointer"
                or n_idx in clickable_set
                or "onclick" in attr_map
                or attr_map.get("contenteditable", "").lower() in ("true", "plaintext-only", "")
                and "contenteditable" in attr_map
            )
            if not is_interactive:
                continue
            # Filter giant full-page clickable container divs unless explicitly semantic
            if not eff_role and tag in ("DIV", "MAIN", "SECTION", "FORM") and (iw * ih) > (css_w * css_h * 0.65):
                continue

            if not eff_role:
                if tag == "A":
                    eff_role = "link"
                elif tag == "BUTTON" or (tag == "INPUT" and attr_map.get("type", "").lower() in ("submit", "button", "reset")):
                    eff_role = "button"
                elif tag == "SELECT":
                    eff_role = "combobox"
                elif tag in ("INPUT", "TEXTAREA") or "contenteditable" in attr_map:
                    itype = attr_map.get("type", "text").lower()
                    if itype == "checkbox":
                        eff_role = "checkbox"
                    elif itype == "radio":
                        eff_role = "radio"
                    elif itype == "search":
                        eff_role = "searchbox"
                    else:
                        eff_role = "textbox"
                else:
                    eff_role = ax_role or "button"

            label = (
                (ax["name"] if ax else "")
                or attr_map.get("aria-label", "")
                or attr_map.get("placeholder", "")
                or attr_map.get("title", "")
                or attr_map.get("alt", "")
                or " ".join(node_inline_text.get(n_idx, ()))
                or attr_map.get("name", "")
                or attr_map.get("id", "")
            )
            label = re.sub(r"\s+", " ", label).strip()[:90]
            val = (ax["value"] if ax else "") or (attr_map.get("value", "") if tag == "INPUT" and attr_map.get("type", "").lower() != "password" else "")
            val = re.sub(r"\s+", " ", val).strip()[:60]
            states = list(ax["states"]) if ax else []

            raw_items.append({
                "bnid": bnid,
                "role": eff_role,
                "tag": tag,
                "name": label,
                "value": val,
                "states": states,
                "bbox": (round(ix1, 1), round(iy1, 1), round(iw, 1), round(ih, 1)),
                "center": (round(ix1 + iw / 2.0, 1), round(iy1 + ih / 2.0, 1)),
                "frame_offset": (frame_ox, frame_oy),
                "in_subframe": doc_idx > 0,
            })

    # Deduplicate same backendNodeId or tight wrapper child/parent duplicates
    deduped: list[dict[str, Any]] = []
    seen_bnids: set[int] = set()
    for item in raw_items:
        bnid = item["bnid"]
        if bnid in seen_bnids:
            continue
        seen_bnids.add(bnid)
        deduped.append(item)

    filtered: list[dict[str, Any]] = []
    bnid_to_item = {it["bnid"]: it for it in deduped}
    for it in deduped:
        # If an ancestor is also in deduped with nearly identical bbox and stronger semantic tag/role, skip inner span/div
        anc = parent_backend_map.get(it["bnid"])
        drop = False
        depth = 0
        while anc and depth < 4:
            if anc in bnid_to_item:
                p_it = bnid_to_item[anc]
                if p_it["tag"] in ("BUTTON", "A", "LABEL") and it["tag"] not in ("INPUT", "SELECT", "TEXTAREA"):
                    bx1, by1, bw1, bh1 = it["bbox"]
                    bx2, by2, bw2, bh2 = p_it["bbox"]
                    if abs(bx1 - bx2) < 12 and abs(by1 - by2) < 12 and abs(bw1 - bw2) < 24 and abs(bh1 - bh2) < 24:
                        drop = True
                        if not p_it["name"] and it["name"]:
                            p_it["name"] = it["name"]
                        break
            anc = parent_backend_map.get(anc)
            depth += 1
        if not drop:
            filtered.append(it)

    # Reading-order sort: 12px horizontal row bands, then left-to-right
    filtered.sort(key=lambda x: (int(round(x["bbox"][1] / 12.0)), x["bbox"][0]))

    refs: list[InteractiveRef] = []
    for idx, it in enumerate(filtered, start=1):
        refs.append(
            InteractiveRef(
                index=idx,
                backend_node_id=it["bnid"],
                role=it["role"],
                tag=it["tag"],
                name=it["name"],
                value=it["value"],
                bbox_css=it["bbox"],
                center_css=it["center"],
                states=it["states"],
                frame_offset=it["frame_offset"],
                in_subframe=it["in_subframe"],
            )
        )
    return refs, parent_backend_map, total_dom_nodes


def _is_related_in_dom(a_bnid: int, b_bnid: int, parent_map: dict[int, int]) -> bool:
    if a_bnid == b_bnid:
        return True
    cur = a_bnid
    seen: set[int] = {cur}
    for _ in range(64):
        cur = parent_map.get(cur, 0)
        if not cur or cur in seen:
            break
        if cur == b_bnid:
            return True
        seen.add(cur)
    cur = b_bnid
    seen = {cur}
    for _ in range(64):
        cur = parent_map.get(cur, 0)
        if not cur or cur in seen:
            break
        if cur == a_bnid:
            return True
        seen.add(cur)
    return False


async def cull_occluded_refs(
    cdp: NativeCDPSession,
    refs: list[InteractiveRef],
    parent_map: dict[int, int],
    *,
    max_candidates: int = 80,
    page_scroll_x: float = 0.0,
    page_scroll_y: float = 0.0,
) -> list[InteractiveRef]:
    """
    Zero-JS C++ Blink hit-test occlusion culling via DOM.getNodeForLocation.
    Eliminates elements covered behind modal dialogs/backdrops without firing any DOM mouse events.
    """
    if not refs:
        return []
    subset = refs[: max_candidates + 25]

    async def _probe(r: InteractiveRef) -> bool:
        # Skip hit-testing sub-frame elements where top-level DOM.getNodeForLocation returns the <iframe> owner
        if r.in_subframe or r.frame_offset != (0.0, 0.0):
            return True
        vx = max(1.0, min(max(1.0, cdp.css_w - 1.0), r.center_css[0]))
        vy = max(1.0, min(max(1.0, cdp.css_h - 1.0), r.center_css[1]))
        cx = int(round(vx + float(page_scroll_x)))
        cy = int(round(vy + float(page_scroll_y)))
        try:
            res = await cdp.send(
                "DOM.getNodeForLocation",
                {"x": cx, "y": cy, "includeUserAgentShadowDOM": False},
                session_id=cdp.active_session_id,
                timeout=3.0,
            )
            hit_bnid = int(res.get("backendNodeId") or 0)
            if hit_bnid <= 0 or hit_bnid not in parent_map and hit_bnid != r.backend_node_id:
                return True
            return _is_related_in_dom(hit_bnid, r.backend_node_id, parent_map)
        except Exception:
            return True

    keep_flags = await asyncio.gather(*(_probe(r) for r in subset))
    kept: list[InteractiveRef] = []
    for r, ok in zip(subset, keep_flags):
        if ok:
            kept.append(r)
            if len(kept) >= max_candidates:
                break

    for new_idx, r in enumerate(kept, start=1):
        r.index = new_idx
    return kept


def detect_passive_compliance_gate(
    url: str,
    title: str,
    ax_texts: list[str],
    refs: list[InteractiveRef],
) -> tuple[str, str]:
    """
    Passive read-only compliance check. NEVER interacts with challenges; only surfaces status in HUD.
    Returns (gate_status, reason_key). gate_status is 'clear' or 'handoff_required'.
    """
    u_low = (url or "").lower()
    t_low = (title or "").lower()
    joined = " | ".join(ax_texts[:80]).lower()

    # 1. Explicit anti-bot / human verification challenge interstitials or widgets
    if (
        "challenges.cloudflare.com" in u_low
        or "/cdn-cgi/challenge-platform" in u_low
        or t_low in ("just a moment...", "attention required! | cloudflare", "请稍候…", "安全验证")
        or "verify you are human" in joined
        or "确认您是真人" in joined
        or "完成下方验证" in joined
        or "press and hold to confirm you are" in joined
        or ("recaptcha" in joined and ("i'm not a robot" in joined or "进行人机身份验证" in joined))
        or ("hcaptcha" in joined and ("i am human" in joined or "我是人类" in joined))
        or ("拖动滑块" in joined and ("验证" in joined or "拼图" in joined) and len(refs) <= 12)
    ):
        return "handoff_required", "captcha_challenge"

    # 2. Two-factor authentication / OTP prompts
    if (
        any(p in u_low for p in ("/two-factor", "/2fa", "/mfa", "/otp-verify"))
        or any(
            kw in joined
            for kw in (
                "two-factor authentication",
                "two-step verification",
                "authenticator code",
                "enter the 6-digit code",
                "两步验证",
                "二次验证",
                "请输入动态口令",
                "输入短信验证码",
            )
        )
    ):
        return "handoff_required", "2fa_required"

    # 3. Session expired prompts
    if any(kw in joined for kw in ("session expired", "your session has expired", "登录已过期", "登录状态已失效")):
        return "handoff_required", "login_expired"

    return "clear", ""


def _load_som_font(size: int = 11) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    font_candidates = (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "C:/Windows/Fonts/arialbd.ttf",
        "C:/Windows/Fonts/segoeui.ttf",
    )
    for fp in font_candidates:
        if os.path.isfile(fp):
            try:
                return ImageFont.truetype(fp, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _rect_overlap_ratio(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = float((ix2 - ix1) * (iy2 - iy1))
    area_a = max(1.0, float((ax2 - ax1) * (ay2 - ay1)))
    return inter / area_a


def render_out_of_band_som_png(
    raw_png: bytes,
    refs: list[InteractiveRef],
    *,
    css_w: int,
    css_h: int,
    dpr: float = 1.0,
    annotate: bool = True,
    max_dim: int = 1344,
) -> tuple[bytes, int, int]:
    """
    Composite Set-of-Marks `[N]` strictly on local decoded PNG pixels (ZERO DOM injection!).
    Uses role-colored 1.5px outlines and 4-corner collision-avoiding `[N]` tags.
    Returns (out_png_bytes, sent_img_w, sent_img_h).
    """
    with Image.open(io.BytesIO(raw_png)) as src_im:
        base = src_im.convert("RGBA")

    raw_w, raw_h = base.size
    if annotate and refs and css_w > 0 and css_h > 0:
        shot_css_w, shot_css_h = compute_shot_css_size(raw_w, raw_h, css_w, css_h, dpr)
        sx = raw_w / float(shot_css_w)
        sy = raw_h / float(shot_css_h)
        overlay = Image.new("RGBA", (raw_w, raw_h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        font = _load_som_font(size=max(10, int(round(11 * min(sx, sy)))))

        placed_tags: list[tuple[int, int, int, int]] = []
        elem_boxes: list[tuple[int, int, int, int]] = []
        for r in refs:
            rx, ry, rw, rh = r.bbox_css
            elem_boxes.append((
                int(round(rx * sx)),
                int(round(ry * sy)),
                int(round((rx + rw) * sx)),
                int(round((ry + rh) * sy)),
            ))

        for idx_pos, r in enumerate(refs):
            bx1, by1, bx2, by2 = elem_boxes[idx_pos]
            bx1 = max(0, min(raw_w - 2, bx1))
            by1 = max(0, min(raw_h - 2, by1))
            bx2 = max(bx1 + 2, min(raw_w - 1, bx2))
            by2 = max(by1 + 2, min(raw_h - 1, by2))

            if r.role in ("textbox", "searchbox", "combobox", "listbox", "slider", "spinbutton"):
                rgb = COLOR_INPUT
            elif r.role in ("link", "tab", "option", "treeitem"):
                rgb = COLOR_LINK
            else:
                rgb = COLOR_BUTTON

            # Subtle translucent fill + crisp 2px border
            draw.rectangle([bx1, by1, bx2, by2], fill=(*rgb, 18), outline=(*rgb, 215), width=2)

            label_txt = f"{r.index}"
            try:
                tb = draw.textbbox((0, 0), label_txt, font=font)
                tw = (tb[2] - tb[0]) + 8
                th = (tb[3] - tb[1]) + 4
                tx_off = -tb[0] + 4
                ty_off = -tb[1] + 2
            except Exception:
                tw = len(label_txt) * 7 + 8
                th = 15
                tx_off, ty_off = 4, 2

            # 4-corner collision-avoiding candidate slots:
            # 1. top-left outside, 2. top-right outside, 3. bottom-left outside, 4. top-left inside
            candidates = [
                (bx1, by1 - th - 1),
                (bx2 - tw, by1 - th - 1),
                (bx1, by2 + 1),
                (bx1 + 1, by1 + 1),
            ]

            best_rect: tuple[int, int, int, int] | None = None
            best_penalty = 1e9
            for cx, cy in candidates:
                rx1 = max(1, min(raw_w - tw - 1, cx))
                ry1 = max(1, min(raw_h - th - 1, cy))
                cand_r = (rx1, ry1, rx1 + tw, ry1 + th)

                # Penalty if out-of-viewport clamped away from intended outside slot
                clamp_pen = 0.25 if (rx1 != cx or ry1 != cy) else 0.0
                max_tag_ov = max((_rect_overlap_ratio(cand_r, pt) for pt in placed_tags), default=0.0)
                if max_tag_ov <= 0.15 and clamp_pen == 0.0:
                    best_rect = cand_r
                    break
                pen = max_tag_ov + clamp_pen
                if pen < best_penalty:
                    best_penalty = pen
                    best_rect = cand_r

            assert best_rect is not None
            placed_tags.append(best_rect)
            tx1, ty1, tx2, ty2 = best_rect
            draw.rectangle([tx1 - 1, ty1 - 1, tx2 + 1, ty2 + 1], fill=(255, 255, 255, 235))
            draw.rectangle([tx1, ty1, tx2, ty2], fill=(*rgb, 242))
            draw.text((tx1 + tx_off, ty1 + ty_off), label_txt, fill=(255, 255, 255, 255), font=font)

        base = Image.alpha_composite(base, overlay)

    out_img = base.convert("RGB")
    sent_w, sent_h = out_img.size
    if max_dim and max(sent_w, sent_h) > max_dim:
        ratio = max_dim / float(max(sent_w, sent_h))
        sent_w = max(1, int(round(sent_w * ratio)))
        sent_h = max(1, int(round(sent_h * ratio)))
        resample = getattr(Image, "Resampling", Image).LANCZOS
        out_img = out_img.resize((sent_w, sent_h), resample=resample)

    buf = io.BytesIO()
    out_img.save(buf, format="PNG", optimize=True)
    return buf.getvalue(), sent_w, sent_h


# ---------------------------------------------------------------------------
# Main Harness Manager (Connection Pool, Capability Lease, Retries)
# ---------------------------------------------------------------------------

class BrowserHarnessCore:
    def __init__(self, default_owner: str | None = None) -> None:
        self._gw: GatewayEndpointConfig | None = None
        self._http = AsyncHTTPClient()
        self._leases: dict[tuple[str, str], LeaseRecord] = {}
        self._readonly_leases: dict[str, LeaseRecord] = {}  # active readonly leases keyed by unique lease_id
        self._sessions: dict[str, NativeCDPSession] = {}  # exclusive persistent sessions keyed by env_id
        self._env_op_locks: dict[str, asyncio.Lock] = {}  # per-env_id async mutex for rw/observe serialization
        self._env_locks = self._env_op_locks
        self.default_owner = (
            default_owner
            or os.environ.get("FP_AGENT_OWNER")
            or f"agent-{os.getpid()}"
        )[:40]

    def _get_gw(self) -> GatewayEndpointConfig:
        if self._gw is None:
            self._gw = load_gateway_config()
        return self._gw

    def _op_lock_for(self, env_id: str) -> asyncio.Lock:
        key = str(env_id or "").strip()
        lk = self._env_op_locks.get(key)
        if lk is None:
            lk = asyncio.Lock()
            self._env_op_locks[key] = lk
        return lk

    def _lock_for(self, env_id: str) -> asyncio.Lock:
        return self._op_lock_for(env_id)

    def _build_leased_bases(self, env_id: str, lease_id: str) -> tuple[str, str]:
        gw = self._get_gw()
        q_eid = urllib.parse.quote(env_id, safe="")
        q_lid = urllib.parse.quote(lease_id, safe="")
        return (
            f"{gw.http_base}/l/{q_lid}/p/{q_eid}",
            f"{gw.ws_base}/l/{q_lid}/p/{q_eid}",
        )

    def _normalize_ws_debugger_url(self, raw_ws: str, lease: LeaseRecord) -> str:
        """Always rewrite webSocketDebuggerUrl onto the client-configured lease.leased_ws_base."""
        sp = urllib.parse.urlsplit(raw_ws)
        path = sp.path or ""
        # Extract /devtools/browser/... suffix
        dev_idx = path.find("/devtools/")
        suffix = path[dev_idx:] if dev_idx >= 0 else path
        if suffix and not suffix.startswith("/"):
            suffix = "/" + suffix
        query = f"?{sp.query}" if sp.query else ""
        return f"{lease.leased_ws_base}{suffix}{query}"

    def _raise_gateway_http_error(self, status: int, data: dict, env_id: str = "") -> None:
        gw = self._get_gw()
        code = str(data.get("error_code") or "")
        err_msg = redact_secrets(data.get("error") or f"HTTP {status}", gw)
        if status == 403:
            raise HarnessError(err_msg, code or "FORBIDDEN", 403, sanitize_public_dict(data, gw))
        if status == 404:
            raise HarnessError(err_msg, code or "NOT_FOUND", 404, sanitize_public_dict(data, gw))
        if status == 409:
            raise HarnessError(err_msg, code or "CONFLICT", 409, sanitize_public_dict(data, gw))
        if status == 423:
            raise HarnessError(err_msg, code or "ENV_LOCKED", 423, sanitize_public_dict(data, gw))
        if status == 400:
            raise HarnessError(err_msg, code or "BAD_REQUEST", 400, sanitize_public_dict(data, gw))
        raise HarnessError(err_msg, code or f"HTTP_{status}", status, sanitize_public_dict(data, gw))

    # ------------------------- Public Tool Operations -------------------------

    async def list_envs(self, *, tag: str | list[str] | None = None) -> dict[str, Any]:
        gw = self._get_gw()
        url = f"{gw.http_base}/profiles"
        norm_tags = normalize_tags(tag)
        if norm_tags:
            url += "?" + urllib.parse.urlencode({"tag": ",".join(norm_tags)})
        status, data = await self._http.request_json("GET", url, gw=gw, retries=2)
        if status >= 400:
            self._raise_gateway_http_error(status, data)
        clean = sanitize_public_dict(data, gw)
        held = [
            {"env_id": eid, "mode": mode, "owner": rec.owner, "paused_by_handoff": rec.paused_by_handoff}
            for (eid, mode), rec in list(self._leases.items())
        ] + [
            {"env_id": rec.env_id, "mode": rec.mode, "owner": rec.owner, "paused_by_handoff": rec.paused_by_handoff}
            for rec in list(self._readonly_leases.values())
        ]
        clean["local_held_leases"] = held
        return clean

    async def _claim_lease_record(
        self,
        env_id: str | None = None,
        *,
        owner: str | None = None,
        purpose: str = "",
        ttl_sec: int = 120,
        mode: str = "exclusive",
        ephemeral: bool = False,
        request_id: str | None = None,
        tags: list[str] | str | None = None,
    ) -> tuple[LeaseRecord, dict[str, Any]]:
        gw = self._get_gw()
        eff_mode = "readonly" if mode == "readonly" else "exclusive"
        eff_owner = (owner or ("verifier" if eff_mode == "readonly" else self.default_owner)).strip()[:48]
        eff_ttl = max(30, min(1800, int(ttl_sec)))

        clean_eid = _validate_env_id(env_id, allow_auto=True)

        # Generate a fixed idempotency key ONCE before entering HTTP retry loop
        req_id = str(request_id or "").strip() or ("req_" + secrets.token_hex(12))

        payload: dict[str, Any] = {
            "owner": eff_owner,
            "role": "verifier" if eff_mode == "readonly" else "worker",
            "mode": eff_mode,
            "purpose": purpose[:80],
            "ttl_sec": eff_ttl,
            "request_id": req_id,
        }
        clean_tags = normalize_tags(tags)
        if clean_tags:
            payload["tags"] = clean_tags
        headers: dict[str, str] = {
            "Idempotency-Key": req_id,
        }
        sent_lease_id = ""
        if (
            not ephemeral
            and eff_mode == "exclusive"
            and clean_eid
            and (clean_eid, "exclusive") in self._leases
        ):
            existing = self._leases[(clean_eid, "exclusive")]
            if existing.owner == eff_owner:
                sent_lease_id = existing.lease_id
                payload["lease_id"] = sent_lease_id
                headers["X-Lease-Id"] = sent_lease_id

        url = (
            f"{gw.http_base}/profiles/{urllib.parse.quote(clean_eid, safe='')}/claim"
            if clean_eid
            else f"{gw.http_base}/profiles/claim"
        )
        status, data = await self._http.request_json(
            "POST", url, json_body=payload, headers=headers, timeout=28.0, gw=gw, retries=2
        )
        if status >= 400:
            err_code_resp = str(data.get("error_code") or "")
            if (
                not ephemeral
                and eff_mode == "exclusive"
                and clean_eid
                and sent_lease_id
                and status in (403, 409, 423)
            ):
                cur = self._leases.get((clean_eid, "exclusive"))
                if cur is not None and cur.lease_id == sent_lease_id:
                    if status == 423 and err_code_resp == "ENV_HANDOFF_PENDING":
                        cur.paused_by_handoff = True
                    else:
                        self._leases.pop((clean_eid, "exclusive"), None)
            self._raise_gateway_http_error(status, data, clean_eid)

        claimed_eid = str(data.get("env_id") or clean_eid)
        lid = str(data.get("lease_id") or "")
        if not claimed_eid or not lid:
            raise HarnessError("Gateway claim response missing env_id or lease_id.", "GATEWAY_PROTOCOL_ERROR")

        lh, lw = self._build_leased_bases(claimed_eid, lid)
        rem = float(data.get("expires_in_sec") or eff_ttl)
        rec = LeaseRecord(
            env_id=claimed_eid,
            mode=eff_mode,
            lease_id=lid,
            owner=str(data.get("owner") or eff_owner),
            ttl_sec=int(data.get("ttl_sec") or eff_ttl),
            leased_http_base=lh,
            leased_ws_base=lw,
            expires_mono=time.monotonic() + rem,
            paused_by_handoff=False,
        )
        if eff_mode == "readonly":
            self._readonly_leases[lid] = rec
        elif not ephemeral:
            self._leases[(claimed_eid, "exclusive")] = rec
        return rec, data

    async def _claim_ephemeral_readonly(
        self,
        env_id: str | None,
        *,
        owner: str = "verifier",
        purpose: str = "readonly_verify",
        ttl_sec: int = 60,
        request_id: str | None = None,
    ) -> tuple[LeaseRecord, dict[str, Any]]:
        gw = self._get_gw()
        rec, raw_data = await self._claim_lease_record(
            env_id,
            owner=owner,
            purpose=purpose,
            ttl_sec=ttl_sec,
            mode="readonly",
            ephemeral=True,
            request_id=request_id,
        )
        return rec, sanitize_public_dict(raw_data, gw)

    async def claim_env(
        self,
        env_id: str | None = None,
        *,
        owner: str | None = None,
        purpose: str = "",
        ttl_sec: int = 120,
        mode: str = "exclusive",
        ephemeral: bool = False,
        request_id: str | None = None,
        tags: list[str] | str | None = None,
    ) -> dict[str, Any]:
        gw = self._get_gw()
        clean_eid = _validate_env_id(env_id, allow_auto=True)
        if clean_eid:
            async with self._op_lock_for(clean_eid):
                _, raw_data = await self._claim_lease_record(
                    clean_eid,
                    owner=owner,
                    purpose=purpose,
                    ttl_sec=ttl_sec,
                    mode=mode,
                    ephemeral=ephemeral,
                    request_id=request_id,
                    tags=tags,
                )
        else:
            _, raw_data = await self._claim_lease_record(
                None,
                owner=owner,
                purpose=purpose,
                ttl_sec=ttl_sec,
                mode=mode,
                ephemeral=ephemeral,
                request_id=request_id,
                tags=tags,
            )
        return sanitize_public_dict(raw_data, gw)

    async def _ensure_exclusive_lease(self, env_id: str) -> LeaseRecord:
        gw = self._get_gw()
        rec = self._leases.get((env_id, "exclusive"))
        now = time.monotonic()
        if rec is not None:
            if rec.paused_by_handoff:
                # Probe profile status to see if human already resumed it!
                st, pdata = await self._http.request_json(
                    "GET", f"{gw.http_base}/profiles/{urllib.parse.quote(env_id, safe='')}", gw=gw, retries=1
                )
                if st == 200:
                    prof = pdata.get("profile") or {}
                    h_st = ((prof.get("handoff") or {}).get("state") or "none")
                    if h_st == "pending":
                        raise HarnessError(
                            f"Workspace '{env_id}' is still awaiting human completion on the remote desktop. "
                            "Ask the user to finish and click '完成接管', or use wait_for_resume.",
                            error_code="ENV_HANDOFF_PENDING",
                            status=423,
                        )
                    rec.paused_by_handoff = False
            if (rec.expires_mono - now) > 65.0:
                return rec
            # Renew existing lease
            st, rdata = await self._http.request_json(
                "POST",
                f"{gw.http_base}/profiles/{urllib.parse.quote(env_id, safe='')}/renew",
                json_body={"ttl_sec": rec.ttl_sec},
                headers={"X-Lease-Id": rec.lease_id},
                gw=gw,
                retries=1,
            )
            if st == 200:
                if rdata.get("paused_by_handoff"):
                    rec.paused_by_handoff = True
                    raise HarnessError(
                        f"Workspace '{env_id}' is currently paused for human handoff.",
                        error_code="ENV_HANDOFF_PENDING",
                        status=423,
                    )
                rec.expires_mono = time.monotonic() + float(rdata.get("expires_in_sec") or rec.ttl_sec)
                return rec
            if st == 423 and str(rdata.get("error_code") or "") == "ENV_HANDOFF_PENDING":
                rec.paused_by_handoff = True
                old_s = self._sessions.pop(env_id, None)
                if old_s:
                    await old_s.close()
                raise HarnessError(
                    redact_secrets(
                        rdata.get("error") or f"Workspace '{env_id}' is currently paused for human handoff.",
                        gw,
                    ),
                    error_code="ENV_HANDOFF_PENDING",
                    status=423,
                )
            # Expired or lost: drop local record & session and re-claim below
            self._leases.pop((env_id, "exclusive"), None)
            old_s = self._sessions.pop(env_id, None)
            if old_s:
                await old_s.close()

        fresh_rec, _ = await self._claim_lease_record(env_id, mode="exclusive")
        return fresh_rec

    async def _connect_cdp_for_lease(self, lease: LeaseRecord) -> NativeCDPSession:
        gw = self._get_gw()
        st, vdata = await self._http.request_json(
            "GET",
            f"{lease.leased_http_base}/json/version",
            timeout=15.0,
            gw=gw,
            retries=2,
        )
        if st >= 400:
            self._raise_gateway_http_error(st, vdata, lease.env_id)
        raw_ws = str(vdata.get("webSocketDebuggerUrl") or "")
        if not raw_ws:
            raise HarnessError("Browser /json/version did not return webSocketDebuggerUrl.", "CDP_NOT_READY")
        ws_url = self._normalize_ws_debugger_url(raw_ws, lease)
        cdp = NativeCDPSession(lease.env_id, ws_url, lease.mode, gw)
        await cdp.connect(timeout=15.0)
        return cdp

    async def _get_exclusive_session(self, env_id: str) -> tuple[NativeCDPSession, LeaseRecord]:
        lease = await self._ensure_exclusive_lease(env_id)
        sess = self._sessions.get(env_id)
        if sess is not None and sess.is_open:
            try:
                await sess.send("Browser.getVersion", timeout=2.5)
                return sess, lease
            except HarnessError as he:
                await sess.close()
                self._sessions.pop(env_id, None)
                if he.error_code == "LEASE_EXPIRED":
                    self._leases.pop((env_id, "exclusive"), None)
                    lease = await self._ensure_exclusive_lease(env_id)
                elif he.error_code == "ENV_HANDOFF_PENDING":
                    rec = self._leases.get((env_id, "exclusive"))
                    if rec is not None:
                        rec.paused_by_handoff = True
                    raise
                elif he.status == 403 or he.error_code == "FORBIDDEN":
                    self._leases.pop((env_id, "exclusive"), None)
                    raise
                elif he.status == 423 or he.error_code == "ENV_LOCKED":
                    raise
            except Exception:
                await sess.close()
                self._sessions.pop(env_id, None)
        elif sess is not None:
            await sess.close()
            self._sessions.pop(env_id, None)

        try:
            sess = await self._connect_cdp_for_lease(lease)
        except HarnessError as he:
            if he.error_code == "LEASE_EXPIRED" or he.status == 409:
                self._leases.pop((env_id, "exclusive"), None)
                lease = await self._ensure_exclusive_lease(env_id)
                sess = await self._connect_cdp_for_lease(lease)
            elif he.error_code == "ENV_HANDOFF_PENDING":
                rec = self._leases.get((env_id, "exclusive"))
                if rec is not None:
                    rec.paused_by_handoff = True
                raise
            elif he.status == 403 or he.error_code == "FORBIDDEN":
                self._leases.pop((env_id, "exclusive"), None)
                raise
            else:
                raise
        self._sessions[env_id] = sess
        return sess, lease

    async def release_env(self, env_id: str) -> dict[str, Any]:
        clean_eid = _validate_env_id(env_id, allow_auto=False)
        gw = self._get_gw()
        async with self._op_lock_for(clean_eid):
            sess = self._sessions.pop(clean_eid, None)
            if sess is not None:
                await sess.close()
            rec = self._leases.pop((clean_eid, "exclusive"), None)
            if rec is None:
                return {"ok": True, "env_id": clean_eid, "released": False, "note": "No active local lease held."}
            status, data = await self._http.request_json(
                "POST",
                f"{gw.http_base}/profiles/{urllib.parse.quote(clean_eid, safe='')}/release",
                json_body={"lease_id": rec.lease_id},
                headers={"X-Lease-Id": rec.lease_id},
                gw=gw,
                retries=1,
            )
            if status >= 400 and status not in (404, 409):
                self._raise_gateway_http_error(status, data, clean_eid)
            return {"ok": True, "env_id": clean_eid, "released": True}

    async def request_handoff(
        self,
        env_id: str,
        *,
        reason: str = "manual_assist",
        message: str = "",
        wait_for_resume: bool = False,
        wait_timeout_sec: int = 25,
    ) -> dict[str, Any]:
        clean_eid = _validate_env_id(env_id, allow_auto=False)
        gw = self._get_gw()
        r_key = str(reason or "manual_assist").strip().lower()
        if r_key not in VALID_HANDOFF_REASONS:
            r_key = "manual_assist"

        async with self._op_lock_for(clean_eid):
            sess = self._sessions.pop(clean_eid, None)
            if sess is not None:
                await sess.close()

            rec = self._leases.get((clean_eid, "exclusive"))
            headers: dict[str, str] = {}
            payload: dict[str, Any] = {
                "reason": r_key,
                "lease_action": "pause",
                "focus": True,
                "owner": rec.owner if rec else self.default_owner,
            }
            if message:
                payload["message"] = str(message).strip()[:80]
            if rec:
                headers["X-Lease-Id"] = rec.lease_id
                payload["lease_id"] = rec.lease_id

            status, data = await self._http.request_json(
                "POST",
                f"{gw.http_base}/profiles/{urllib.parse.quote(clean_eid, safe='')}/handoff",
                json_body=payload,
                headers=headers,
                gw=gw,
                retries=2,
            )
            if status >= 400:
                self._raise_gateway_http_error(status, data, clean_eid)

            if rec:
                rec.paused_by_handoff = True
            h_obj = data.get("handoff") if isinstance(data.get("handoff"), dict) else {}
            seq = int(h_obj.get("seq") or 0)

        out = sanitize_public_dict(data, gw)
        if wait_for_resume:
            deadline = time.monotonic() + max(1, min(300, int(wait_timeout_sec)))
            resolved = False
            while time.monotonic() < deadline:
                chunk_wait = max(1, min(25, int(round(deadline - time.monotonic()))))
                qs = urllib.parse.urlencode({"seq": str(seq), "timeout": str(chunk_wait)})
                wst, wdata = await self._http.request_json(
                    "GET",
                    f"{gw.http_base}/profiles/{urllib.parse.quote(clean_eid, safe='')}/wait-resume?{qs}",
                    timeout=chunk_wait + 8.0,
                    gw=gw,
                    retries=1,
                )
                if wst >= 400:
                    self._raise_gateway_http_error(wst, wdata, clean_eid)
                if wdata.get("resolved"):
                    resolved = True
                    if rec:
                        rec.paused_by_handoff = False
                        rec.expires_mono = time.monotonic() + max(rec.ttl_sec, 90)
                    out["wait_resume"] = sanitize_public_dict(wdata, gw)
                    break
            out["resumed"] = resolved
        return out

    # ------------------------- Single-RTT Observe & Transient Retry -------------------------

    @staticmethod
    def _is_transient_page_failure(url: str, title: str, total_dom_nodes: int) -> str:
        u_low = (url or "").lower()
        if u_low.startswith("chrome-error://"):
            return "chrome_error_interstitial"
        for pat in TRANSIENT_HTTP_TITLE_PATTERNS:
            if pat.search(title or ""):
                return f"http_gateway_error_title:{title[:40]}"
        if u_low and not u_low.startswith(("about:", "chrome://", "data:")) and total_dom_nodes <= 3:
            return "empty_unready_document"
        return ""

    async def _capture_once_on_session(
        self,
        cdp: NativeCDPSession,
        *,
        lease: LeaseRecord,
        env_meta: dict[str, Any] | None,
        mode: str,
        full_ax: bool,
        max_elements: int,
    ) -> tuple[str, bytes | None, dict[str, Any]]:
        """Execute single-RTT C++ read-only pipeline + out-of-band Pillow SoM."""
        if not cdp.active_session_id or not cdp.active_target_id:
            await cdp.ensure_active_page()
        sid = cdp.active_session_id
        want_image = mode in ("som", "raw", "raw_image")

        coros: list[Any] = [
            cdp.send("Page.getLayoutMetrics", session_id=sid, timeout=10.0),
            cdp.send("Accessibility.getFullAXTree", session_id=sid, timeout=12.0),
            cdp.send(
                "DOMSnapshot.captureSnapshot",
                {
                    "computedStyles": ["display", "visibility", "opacity", "pointer-events", "cursor"],
                    "includePaintOrder": True,
                    "includeDOMRects": True,
                },
                session_id=sid,
                timeout=12.0,
            ),
            cdp.refresh_tab_list(),
        ]
        if want_image:
            coros.append(
                cdp.send(
                    "Page.captureScreenshot",
                    {"format": "png", "captureBeyondViewport": False},
                    session_id=sid,
                    timeout=15.0,
                )
            )

        results = await asyncio.gather(*coros)
        metrics_res = results[0]
        ax_res = results[1]
        snap_res = results[2]
        tabs_list, active_tab_idx = results[3]
        shot_res = results[4] if want_image else {}

        raw_png: bytes | None = None
        raw_png_w = 0
        raw_png_h = 0
        if want_image and shot_res.get("data"):
            raw_png = base64.b64decode(shot_res["data"])
            try:
                with Image.open(io.BytesIO(raw_png)) as _dim_im:
                    raw_png_w, raw_png_h = _dim_im.size
            except Exception:
                raw_png_w, raw_png_h = 0, 0

        css_vp = metrics_res.get("cssVisualViewport") or metrics_res.get("cssLayoutViewport") or {}
        cw = int(round(float(css_vp.get("clientWidth") or 1280)))
        ch = int(round(float(css_vp.get("clientHeight") or 860)))
        page_x = float(css_vp.get("pageX") or 0.0)
        page_y = float(css_vp.get("pageY") or 0.0)
        dpr = _derive_dpr(metrics_res, cw=cw, ch=ch, raw_png_w=raw_png_w, raw_png_h=raw_png_h)
        if cw > 0 and ch > 0:
            cdp.css_w, cdp.css_h, cdp.dpr = cw, ch, dpr

        ax_by_backend, ax_texts = _parse_ax_map(ax_res)
        raw_refs, parent_map, total_dom_nodes = _extract_candidates_from_snapshot(
            snap_res,
            ax_by_backend,
            css_w=cdp.css_w,
            css_h=cdp.css_h,
            page_scroll_x=page_x,
            page_scroll_y=page_y,
            dpr=cdp.dpr,
            layout_metrics=metrics_res,
        )

        refs = await cull_occluded_refs(
            cdp,
            raw_refs,
            parent_map,
            max_candidates=max_elements,
            page_scroll_x=page_x,
            page_scroll_y=page_y,
        )

        # Delta computation on same URL
        cur_sigs = {r.signature() for r in refs}
        if cdp._prev_url_for_delta and cdp._prev_url_for_delta == cdp.active_url and cdp._prev_signatures:
            added_sigs = cur_sigs - cdp._prev_signatures
            removed_cnt = len(cdp._prev_signatures - cur_sigs)
            added_cnt = len(added_sigs)
            for r in refs:
                if r.signature() in added_sigs:
                    r.is_new = True
        else:
            added_cnt = len(refs)
            removed_cnt = 0
        cdp._prev_url_for_delta = cdp.active_url
        cdp._prev_signatures = cur_sigs

        cdp.ref_table = {r.index: r for r in refs}

        img_bytes: bytes | None = None
        if raw_png is not None:
            cdp.shot_css_w, cdp.shot_css_h = compute_shot_css_size(
                raw_png_w, raw_png_h, cdp.css_w, cdp.css_h, cdp.dpr
            )
            img_bytes, sent_w, sent_h = render_out_of_band_som_png(
                raw_png,
                refs,
                css_w=cdp.css_w,
                css_h=cdp.css_h,
                dpr=cdp.dpr,
                annotate=(mode == "som"),
            )
            cdp.sent_img_w = sent_w
            cdp.sent_img_h = sent_h
        else:
            if not (0.0 <= (cdp.shot_css_w - float(cdp.css_w)) <= 28.0):
                cdp.shot_css_w = float(cdp.css_w)
            if not (0.0 <= (cdp.shot_css_h - float(cdp.css_h)) <= 28.0):
                cdp.shot_css_h = float(cdp.css_h)

        gate_status, gate_reason = detect_passive_compliance_gate(
            cdp.active_url, cdp.active_title, ax_texts, refs
        )
        cdp.last_compliance_gate = gate_status
        cdp.last_compliance_reason = gate_reason
        cdp.last_ax_texts = list(ax_texts[:160])
        cdp._last_compliance_url = self._url_without_hash(cdp.active_url)

        # Build 5-line ~90-Token HUD Header
        env_name = str((env_meta or {}).get("name") or lease.env_id)
        ttl_rem = max(0, int(round(lease.expires_mono - time.monotonic())))
        mode_label = "readonly" if lease.mode == "readonly" else "read_write"
        handoff_st = str(((env_meta or {}).get("handoff") or {}).get("state") or "none")

        follow_note = f" (auto-followed from #{cdp.auto_followed_from})" if cdp.auto_followed_from else ""
        tab_total = max(1, len(tabs_list))
        img_dim_str = f"{cdp.sent_img_w}x{cdp.sent_img_h}" if want_image else "none"
        gate_str = f"{gate_status} (reason={gate_reason})" if gate_reason else gate_status

        hud_lines = [
            f"[ENV: {lease.env_id} ({env_name}) | LEASE: {lease.owner} (ttl {ttl_rem}s) | MODE: {mode_label} | HANDOFF: {handoff_st}]",
            f"[TAB: {active_tab_idx}/{tab_total}*{follow_note} | TITLE: {cdp.active_title[:70] or '(untitled)'} | URL: {cdp.active_url[:140]}]",
            f"[VIEWPORT: css={cdp.css_w}x{cdp.css_h} dpr={cdp.dpr} | IMAGE: {img_dim_str} | COORD_HINT: ref=@eN, norm_1000, or image_px]",
            f"[DELTA: +{added_cnt} added, -{removed_cnt} removed (showing {len(refs)} interactive refs) | DIALOGS: {len(cdp.open_dialogs)}]",
            f"[COMPLIANCE_GATE: {gate_str}]",
        ]

        body_lines: list[str] = []
        if gate_status == "handoff_required":
            body_lines.append(
                f"NOTICE: Passive compliance gate detected '{gate_reason}'. Do NOT click or attempt to solve/bypass "
                f"verification challenges. Call fp_request_handoff(env_id='{lease.env_id}', reason='{gate_reason}') "
                "to hand control to the human operator."
            )
        if cdp.open_dialogs:
            for dg in cdp.open_dialogs[-2:]:
                body_lines.append(f"DIALOG ({dg['type']}): {dg['message']}")

        # Put + [NEW] items first on local UI updates if any, while keeping stable @eN numbers
        new_refs = [r for r in refs if r.is_new]
        if new_refs and len(new_refs) < len(refs):
            body_lines.append("--- Newly Revealed Interactive Elements ---")
            for r in new_refs[:15]:
                body_lines.append(self._format_ref_line(r, prefix="+ [NEW] "))
            body_lines.append("--- Interactive Elements (@eN == [N]) ---")
        else:
            body_lines.append("--- Interactive Elements (@eN == [N]) ---")

        for r in refs:
            body_lines.append(self._format_ref_line(r))

        if not refs:
            body_lines.append("(no interactive elements in current viewport)")

        if full_ax and ax_texts:
            body_lines.append("--- Visible Text Summary ---")
            seen_t: set[str] = set()
            for t in ax_texts:
                if t not in seen_t:
                    seen_t.add(t)
                    body_lines.append(f"  {t}")
                    if len(seen_t) >= 40:
                        break

        meta = {
            "url": cdp.active_url,
            "title": cdp.active_title,
            "total_dom_nodes": total_dom_nodes,
            "refs_count": len(refs),
            "compliance_gate": gate_status,
            "compliance_reason": gate_reason,
            "css_viewport": {"width": cdp.css_w, "height": cdp.css_h, "dpr": cdp.dpr},
            "image_size": {"width": cdp.sent_img_w, "height": cdp.sent_img_h} if want_image else None,
        }
        return "\n".join(hud_lines + body_lines), img_bytes, meta

    @staticmethod
    def _format_ref_line(r: InteractiveRef, prefix: str = "") -> str:
        x, y, w, h = r.bbox_css
        lbl = f' "{r.name}"' if r.name else ""
        val = f' val="{r.value}"' if r.value else ""
        st = f" [{','.join(r.states)}]" if r.states else ""
        return f"{prefix}@e{r.index} [{r.role}]{lbl}{val}{st} ({int(round(x))},{int(round(y))} {int(round(w))}x{int(round(h))})"

    async def _observe_unlocked(
        self,
        env_id: str,
        *,
        mode: str = "compact",
        full_ax: bool = False,
        max_elements: int = 80,
        max_retries: int = 3,
    ) -> tuple[str, bytes | None, dict[str, Any]]:
        """Internal unlocked observe; caller MUST hold self._op_lock_for(env_id)."""
        eff_mode = str(mode or "compact").strip().lower()
        if eff_mode not in ("compact", "som", "raw", "raw_image"):
            eff_mode = "compact"

        gw = self._get_gw()
        retries_used = 0
        last_err: Exception | None = None
        total_attempts = max(1, int(max_retries) + 1)

        for attempt in range(total_attempts):
            try:
                cdp, lease = await self._get_exclusive_session(env_id)
                st, pdata = await self._http.request_json(
                    "GET", f"{gw.http_base}/profiles/{urllib.parse.quote(env_id, safe='')}", gw=gw, retries=1
                )
                env_meta = pdata.get("profile") if st == 200 and isinstance(pdata, dict) else None

                text, img_bytes, meta = await self._capture_once_on_session(
                    cdp,
                    lease=lease,
                    env_meta=env_meta,
                    mode=eff_mode,
                    full_ax=full_ax,
                    max_elements=max(10, min(150, int(max_elements))),
                )
                transient_reason = self._is_transient_page_failure(
                    meta["url"], meta["title"], meta["total_dom_nodes"]
                )
                if transient_reason and attempt + 1 < total_attempts:
                    retries_used += 1
                    delay = BACKOFF_DELAYS[min(attempt, len(BACKOFF_DELAYS) - 1)]
                    await asyncio.sleep(delay)
                    if transient_reason.startswith(("chrome_error", "http_gateway_error")):
                        try:
                            await cdp.send("Page.reload", session_id=cdp.active_session_id, timeout=10.0)
                            await cdp.micro_settle(base_wait_ms=250, max_settle_ms=2500)
                        except Exception:
                            pass
                    continue

                meta["retries_used"] = retries_used
                if retries_used > 0:
                    text += f"\n[RETRY_RECOVERY: recovered_or_completed_after={retries_used}_retries]"
                return text, img_bytes, meta

            except HarnessError as he:
                if he.error_code == "ENV_HANDOFF_PENDING":
                    # CRITICAL: close & pop dead session, KEEP _leases and mark paused_by_handoff=True
                    broken = self._sessions.pop(env_id, None)
                    if broken is not None:
                        await broken.close()
                    rec = self._leases.get((env_id, "exclusive"))
                    if rec is not None:
                        rec.paused_by_handoff = True
                    raise
                if he.error_code == "LEASE_EXPIRED":
                    broken = self._sessions.pop(env_id, None)
                    if broken is not None:
                        await broken.close()
                    self._leases.pop((env_id, "exclusive"), None)
                    last_err = he
                elif he.status == 403 or he.error_code == "FORBIDDEN":
                    broken = self._sessions.pop(env_id, None)
                    if broken is not None:
                        await broken.close()
                    self._leases.pop((env_id, "exclusive"), None)
                    raise
                elif he.status in (400, 404, 409, 423) or he.error_code in (
                    "ENV_LOCKED",
                    "CONFLICT",
                ):
                    raise
                else:
                    last_err = he
            except (TimeoutError, asyncio.TimeoutError, ConnectionError, OSError) as net_exc:
                last_err = net_exc

            # Transient transport disconnect: drop broken WS only (KEEP _leases) and back off
            broken = self._sessions.pop(env_id, None)
            if broken is not None:
                await broken.close()
            if attempt + 1 < total_attempts:
                retries_used += 1
                delay = BACKOFF_DELAYS[min(attempt, len(BACKOFF_DELAYS) - 1)]
                await asyncio.sleep(delay)

        raise HarnessError(
            f"Workspace '{env_id}' observe failed after {retries_used} transient retries: "
            f"{redact_secrets(last_err, gw)}",
            error_code="TRANSIENT_EXHAUSTED",
        )

    async def observe(
        self,
        env_id: str,
        *,
        mode: str = "compact",
        full_ax: bool = False,
        max_elements: int = 80,
        max_retries: int = 3,
    ) -> tuple[str, bytes | None, dict[str, Any]]:
        clean_eid = _validate_env_id(env_id, allow_auto=False)
        async with self._op_lock_for(clean_eid):
            return await self._observe_unlocked(
                clean_eid,
                mode=mode,
                full_ax=full_ax,
                max_elements=max_elements,
                max_retries=max_retries,
            )

    async def verify_readonly(
        self,
        env_id: str,
        *,
        mode: str = "som",
        full_ax: bool = False,
        max_elements: int = 80,
        request_id: str | None = None,
    ) -> tuple[str, bytes | None, dict[str, Any]]:
        """
        P2 Independent Verifier Read-Only Inspection:
        Automatically acquires an isolated short-lived `mode="readonly"` (ttl=60s) gateway lease
        bound strictly to this invocation's local LeaseRecord, captures zero-DOM-injection state +
        out-of-band Pillow SoM screenshot on a dedicated local NativeCDPSession (never mutating any
        shared exclusive session or RefTable), and releases only its own lease_id in `finally`.
        Immediately respects `423 ENV_HANDOFF_PENDING` (zero screenshot leakage during human input).
        """
        clean_eid = _validate_env_id(env_id, allow_auto=False)
        eff_mode = str(mode or "som").strip().lower()
        if eff_mode not in ("som", "compact", "raw", "raw_image"):
            eff_mode = "som"

        gw = self._get_gw()
        ro_lease, claim_data = await self._claim_ephemeral_readonly(
            clean_eid,
            owner="verifier",
            purpose="readonly_verify",
            ttl_sec=60,
            request_id=request_id,
        )
        claimed_eid = ro_lease.env_id

        cdp: NativeCDPSession | None = None
        try:
            retries_used = 0
            last_err: Exception | None = None
            for attempt in range(4):
                try:
                    if cdp is None or not cdp.is_open:
                        cdp = await self._connect_cdp_for_lease(ro_lease)
                    env_meta = claim_data.get("profile") if isinstance(claim_data.get("profile"), dict) else None
                    text, img_bytes, meta = await self._capture_once_on_session(
                        cdp,
                        lease=ro_lease,
                        env_meta=env_meta,
                        mode=eff_mode,
                        full_ax=full_ax,
                        max_elements=max(10, min(150, int(max_elements))),
                    )
                    transient_reason = self._is_transient_page_failure(
                        meta["url"], meta["title"], meta["total_dom_nodes"]
                    )
                    if transient_reason and attempt < 3:
                        retries_used += 1
                        await asyncio.sleep(BACKOFF_DELAYS[min(attempt, len(BACKOFF_DELAYS) - 1)])
                        continue
                    meta["retries_used"] = retries_used
                    return text, img_bytes, meta
                except HarnessError as he:
                    if he.status in (403, 409, 423) or he.error_code in (
                        "FORBIDDEN",
                        "ENV_HANDOFF_PENDING",
                        "ENV_LOCKED",
                        "READONLY_RESTRICTED",
                        "LEASE_EXPIRED",
                    ):
                        raise
                    last_err = he
                except (TimeoutError, asyncio.TimeoutError, ConnectionError, OSError) as exc:
                    last_err = exc
                if cdp is not None:
                    await cdp.close()
                    cdp = None
                if attempt < 3:
                    retries_used += 1
                    await asyncio.sleep(BACKOFF_DELAYS[min(attempt, len(BACKOFF_DELAYS) - 1)])
            raise HarnessError(
                f"Readonly verification failed after {retries_used} retries: {redact_secrets(last_err, gw)}",
                error_code="VERIFY_FAILED",
            )
        finally:
            self._readonly_leases.pop(ro_lease.lease_id, None)
            if cdp is not None:
                try:
                    await cdp.close()
                except Exception:
                    pass
            try:
                await self._http.request_json(
                    "POST",
                    f"{gw.http_base}/profiles/{urllib.parse.quote(claimed_eid, safe='')}/release",
                    json_body={"lease_id": ro_lease.lease_id},
                    headers={"X-Lease-Id": ro_lease.lease_id},
                    gw=gw,
                    retries=1,
                )
            except Exception:
                pass

    # ------------------------- Batch Actions Execution Engine -------------------------

    async def _resolve_action_target(
        self,
        cdp: NativeCDPSession,
        act: dict[str, Any],
    ) -> tuple[int | float, int | float, InteractiveRef | None]:
        # Reject unnamed [a, b] arrays to prevent [y, x] confusion
        for bad_key in ("coord", "coords", "point", "position", "xy"):
            if bad_key in act:
                raise CoordValidationError(
                    f"Unnamed coordinate array '{bad_key}' is not accepted. Pass explicit named fields "
                    "'x', 'y', and 'coord_space' ('norm_1000' | 'image_px' | 'viewport_css')."
                )

        ref_raw = act.get("ref")
        mark_raw = act.get("mark")
        idx: int | None = None
        if ref_raw is not None and str(ref_raw).strip() != "":
            s = str(ref_raw).strip()
            m = re.match(r"^@?e?(\d+)$", s, re.I)
            if not m:
                raise CoordValidationError(f"Invalid ref format {ref_raw!r}; expected '@eN' (e.g. '@e5').")
            idx = int(m.group(1))
        elif mark_raw is not None and str(mark_raw).strip() != "":
            try:
                idx = int(mark_raw)
            except (TypeError, ValueError):
                raise CoordValidationError(f"Invalid mark={mark_raw!r}; expected integer N matching [N].") from None

        if idx is not None:
            entry = cdp.ref_table.get(idx)
            if entry is None:
                raise StaleRefError(f"@e{idx}")
            # Compliance check on the target label itself
            lbl_low = (entry.name or "").lower()
            if any(
                w in lbl_low
                for w in ("verify you are human", "i'm not a robot", "i am human", "确认您是真人", "进行人机身份验证")
            ):
                raise HarnessError(
                    "Compliance gate blocked automated interaction with a human verification widget. "
                    "Call fp_request_handoff to delegate verification to the human operator.",
                    error_code="COMPLIANCE_GATE_BLOCKED",
                    status=400,
                )

            sid = cdp.active_session_id
            try:
                await cdp.send(
                    "DOM.scrollIntoViewIfNeeded",
                    {"backendNodeId": entry.backend_node_id},
                    session_id=sid,
                    timeout=4.0,
                )
            except HarnessError as he:
                if he.error_code != "CDP_ERROR":
                    raise
                msg_low = (he.message or "").lower()
                if (
                    "no node with given id" in msg_low
                    or "detached" in msg_low
                    or "layout object" in msg_low
                ):
                    raise StaleRefError(f"@e{idx}") from None

            # Re-fetch live post-scroll quad in top-level CSS viewport coordinates
            # (DOM.getContentQuads already returns top-level viewport coordinates — do NOT add frame_offset!)
            live_box: tuple[float, float, float, float] | None = None
            try:
                qres = await cdp.send(
                    "DOM.getContentQuads",
                    {"backendNodeId": entry.backend_node_id},
                    session_id=sid,
                    timeout=4.0,
                )
                quads = qres.get("quads") if isinstance(qres.get("quads"), list) else []
                if not quads:
                    raise StaleRefError(f"@e{idx}")
                for raw_q in quads:
                    if isinstance(raw_q, list) and len(raw_q) >= 8:
                        q = [float(v) for v in raw_q[:8]]
                        xs = q[0::2]
                        ys = q[1::2]
                        min_x, max_x = min(xs), max(xs)
                        min_y, max_y = min(ys), max(ys)
                        if (max_x - min_x) >= 2.0 and (max_y - min_y) >= 2.0:
                            live_box = (min_x, min_y, max_x - min_x, max_y - min_y)
                            break
                if live_box is None:
                    raise StaleRefError(f"@e{idx}")
            except StaleRefError:
                raise
            except HarnessError as he:
                msg_low = (he.message or "").lower()
                if (
                    he.error_code == "CDP_ERROR"
                    or "no node with given id" in msg_low
                    or "could not compute content quads" in msg_low
                    or "detached" in msg_low
                    or "layout object" in msg_low
                ):
                    raise StaleRefError(f"@e{idx}") from None
                raise

            bx, by, bw, bh = live_box
            # Reject completely offscreen boxes outside (0, 0, css_w, css_h); never clamp -500 to x=1!
            vis_x1 = max(0.0, bx)
            vis_y1 = max(0.0, by)
            vis_x2 = min(float(cdp.css_w), bx + bw)
            vis_y2 = min(float(cdp.css_h), by + bh)
            vis_w = vis_x2 - vis_x1
            vis_h = vis_y2 - vis_y1
            if vis_w < 2.0 or vis_h < 2.0:
                raise StaleRefError(f"@e{idx}")

            cx = vis_x1 + vis_w / 2.0
            cy = vis_y1 + vis_h / 2.0
            max_jx = min(vis_w * 0.15, 5.0)
            max_jy = min(vis_h * 0.15, 5.0)
            jx = max(-max_jx, min(max_jx, random.gauss(0.0, max(0.3, min(vis_w * 0.06, 2.2)))))
            jy = max(-max_jy, min(max_jy, random.gauss(0.0, max(0.3, min(vis_h * 0.06, 2.2)))))
            qx = quantize_coord(cx + jx, cdp.css_w, cdp.dpr)
            qy = quantize_coord(cy + jy, cdp.css_h, cdp.dpr)
            return qx, qy, entry

        if "x" in act or "y" in act:
            if "x" not in act or "y" not in act:
                raise CoordValidationError("Both 'x' and 'y' must be provided together with 'coord_space'.")
            qx, qy = convert_tier3_coords(
                act["x"],
                act["y"],
                act.get("coord_space", ""),
                css_w=cdp.css_w,
                css_h=cdp.css_h,
                sent_img_w=cdp.sent_img_w,
                sent_img_h=cdp.sent_img_h,
                dpr=cdp.dpr,
                shot_css_w=cdp.shot_css_w,
                shot_css_h=cdp.shot_css_h,
            )
            return qx, qy, None

        raise CoordValidationError(
            "Target missing: specify ref='@eN', mark=N, or explicit (x, y, coord_space)."
        )

    async def _navigate_with_retry(
        self,
        cdp: NativeCDPSession,
        url: str,
        *,
        max_retries: int = 3,
    ) -> dict[str, Any]:
        sid = cdp.active_session_id
        retries_used = 0
        last_err = ""
        total_attempts = max(1, int(max_retries) + 1)

        for attempt in range(total_attempts):
            try:
                res = await cdp.send("Page.navigate", {"url": url}, session_id=sid, timeout=20.0)
                err_txt = str(res.get("errorText") or "")
                if err_txt:
                    is_transient = any(tok in err_txt.upper() for tok in TRANSIENT_NET_ERROR_SUBSTRINGS)
                    last_err = err_txt
                    if is_transient and attempt + 1 < total_attempts:
                        retries_used += 1
                        await asyncio.sleep(BACKOFF_DELAYS[min(attempt, len(BACKOFF_DELAYS) - 1)])
                        continue
                    raise HarnessError(f"Navigation to {url} failed: {err_txt}", error_code="NAVIGATION_ERROR")

                await cdp.micro_settle(base_wait_ms=220, max_settle_ms=2500)
                _, _ = await cdp.refresh_tab_list()
                if any(p.search(cdp.active_title or "") for p in TRANSIENT_HTTP_TITLE_PATTERNS) and attempt + 1 < total_attempts:
                    retries_used += 1
                    await asyncio.sleep(BACKOFF_DELAYS[min(attempt, len(BACKOFF_DELAYS) - 1)])
                    continue
                return {"navigated": url, "retries_used": retries_used}
            except (TimeoutError, asyncio.TimeoutError) as te:
                last_err = str(te)
                if attempt + 1 < total_attempts:
                    retries_used += 1
                    await asyncio.sleep(BACKOFF_DELAYS[min(attempt, len(BACKOFF_DELAYS) - 1)])
                    continue
                raise HarnessError(
                    f"Navigation to {url} timed out after {retries_used} retries: {last_err}",
                    error_code="NAVIGATION_TIMEOUT",
                ) from None
        raise HarnessError(f"Navigation failed after {retries_used} retries: {last_err}", error_code="NAVIGATION_ERROR")

    @staticmethod
    def _step_depends_on_page_coords_or_refs(step: dict[str, Any]) -> bool:
        kind = str(step.get("type") or step.get("action") or "").strip().lower()
        if kind in ("click", "double_click", "right_click", "hover", "type", "fill", "scroll"):
            return True
        return any(k in step for k in ("ref", "mark", "x", "y"))

    @staticmethod
    def _url_without_hash(u: str) -> str:
        return (u or "").split("#", 1)[0]

    async def act(
        self,
        env_id: str,
        actions: list[dict[str, Any]],
        *,
        observe_after: str = "compact",
        max_retries: int = 3,
    ) -> tuple[str, bytes | None, dict[str, Any]]:
        clean_eid = _validate_env_id(env_id, allow_auto=False)
        if not isinstance(actions, list) or not actions:
            raise HarnessError("'actions' must be a non-empty list of action objects.", "BAD_REQUEST", 400)

        obs_mode = str(observe_after or "compact").strip().lower()
        if obs_mode not in ("compact", "som", "raw", "none"):
            obs_mode = "compact"

        step_results: list[dict[str, Any]] = []
        stopped_at_step: int | None = None
        stopped_reason: str | None = None

        async with self._op_lock_for(clean_eid):
            try:
                cdp, _ = await self._get_exclusive_session(clean_eid)
                if not cdp.active_session_id or not cdp.active_target_id:
                    await cdp.ensure_active_page()

                # Compliance pre-check using persisted last observe() ax_texts / compliance gate signal
                cur_url_key = self._url_without_hash(cdp.active_url)
                if cdp._last_compliance_url and cur_url_key and cur_url_key != cdp._last_compliance_url:
                    cdp.clear_compliance_state()
                saved_ax = cdp.last_ax_texts if (not cur_url_key or cur_url_key == cdp._last_compliance_url) else []
                pre_gate, pre_reason = detect_passive_compliance_gate(
                    cdp.active_url, cdp.active_title, saved_ax, list(cdp.ref_table.values())
                )
                if (
                    pre_gate == "clear"
                    and cdp.last_compliance_gate == "handoff_required"
                    and (not cur_url_key or cur_url_key == cdp._last_compliance_url)
                ):
                    pre_gate, pre_reason = cdp.last_compliance_gate, cdp.last_compliance_reason

                for idx, step in enumerate(actions):
                    if not isinstance(step, dict):
                        raise HarnessError(f"Action at index {idx} must be an object.", "BAD_REQUEST", 400)
                    kind = str(step.get("type") or step.get("action") or "").strip().lower()
                    if not kind:
                        raise HarnessError(f"Action at index {idx} missing 'type'.", "BAD_REQUEST", 400)

                    if pre_gate == "handoff_required" and pre_reason == "captcha_challenge" and kind in (
                        "click", "double_click", "right_click", "type", "fill", "press"
                    ):
                        stopped_at_step = idx
                        stopped_reason = f"compliance_gate_blocked ({pre_reason})"
                        step_results.append({
                            "step": idx,
                            "type": kind,
                            "status": "blocked_by_compliance_gate",
                            "reason": pre_reason,
                        })
                        break

                    pre_tid = cdp.active_target_id
                    pre_url = self._url_without_hash(cdp.active_url)
                    pre_loader = cdp.active_loader_id
                    cdp._action_window_until_mono = time.monotonic() + 0.90

                    if kind == "navigate":
                        nav_url = str(step.get("url") or "").strip()
                        if not nav_url:
                            raise HarnessError("navigate action requires 'url'.", "BAD_REQUEST", 400)
                        nav_info = await self._navigate_with_retry(cdp, nav_url, max_retries=max_retries)
                        step_results.append({"step": idx, "type": "navigate", **nav_info})
                        cdp.clear_compliance_state()
                        pre_gate, pre_reason = "clear", ""

                    elif kind in ("click", "double_click", "right_click", "hover"):
                        qx, qy, _ = await self._resolve_action_target(cdp, step)
                        await dispatch_mouse_click_sequence(
                            cdp,
                            qx,
                            qy,
                            button="right" if kind == "right_click" else "left",
                            click_count=2 if kind == "double_click" else 1,
                            hover_only=(kind == "hover"),
                        )
                        await cdp.micro_settle(
                            base_wait_ms=80 if kind == "hover" else 160,
                            max_settle_ms=int(step.get("max_settle_ms") or 2500),
                        )
                        step_results.append({"step": idx, "type": kind, "x": qx, "y": qy})

                    elif kind in ("type", "fill"):
                        txt = str(step.get("text") if step.get("text") is not None else (step.get("value") or ""))
                        has_target = any(k in step for k in ("ref", "mark", "x", "y"))
                        bnid: int | None = None
                        qx_used: int | float | None = None
                        qy_used: int | float | None = None
                        if has_target:
                            qx_used, qy_used, ref_entry = await self._resolve_action_target(cdp, step)
                            bnid = ref_entry.backend_node_id if ref_entry else None
                            await dispatch_mouse_click_sequence(cdp, qx_used, qy_used, button="left", click_count=1)
                            await asyncio.sleep(0.03)
                        clear_flag = bool(step.get("clear", kind == "fill"))
                        await dispatch_text_input(cdp, txt, backend_node_id=bnid, clear_first=clear_flag)
                        if step.get("press_enter") or step.get("submit"):
                            await asyncio.sleep(0.03)
                            await dispatch_key_chord(cdp, "Enter")
                            await cdp.micro_settle(base_wait_ms=160, max_settle_ms=2500)
                        else:
                            await cdp.micro_settle(base_wait_ms=80, max_settle_ms=1500)
                        step_results.append({
                            "step": idx,
                            "type": kind,
                            "chars": len(txt),
                            **({"x": qx_used, "y": qy_used} if qx_used is not None else {}),
                        })

                    elif kind == "press":
                        key_name = str(step.get("key") or "").strip()
                        if not key_name:
                            raise HarnessError("press action requires 'key' (e.g. 'Enter', 'Tab', 'Escape').", "BAD_REQUEST", 400)
                        await dispatch_key_chord(cdp, key_name)
                        await cdp.micro_settle(
                            base_wait_ms=150 if key_name.lower() in ("enter", "return") else 80,
                            max_settle_ms=2500,
                        )
                        step_results.append({"step": idx, "type": "press", "key": key_name})

                    elif kind == "scroll":
                        has_target = any(k in step for k in ("ref", "mark", "x", "y"))
                        if has_target:
                            qx, qy, _ = await self._resolve_action_target(cdp, step)
                        else:
                            qx = quantize_coord(cdp.css_w / 2.0, cdp.css_w, cdp.dpr)
                            qy = quantize_coord(cdp.css_h / 2.0, cdp.css_h, cdp.dpr)
                        direction = str(step.get("direction") or "down").lower()
                        amount = int(step.get("amount") or 480)
                        dx = int(step.get("delta_x") or (amount if direction == "right" else (-amount if direction == "left" else 0)))
                        dy = int(step.get("delta_y") or (amount if direction == "down" else (-amount if direction == "up" else 0)))
                        ticks = 3
                        for t_i in range(ticks):
                            step_dx = int(round(dx / float(ticks))) if t_i < ticks - 1 else (dx - int(round(dx / float(ticks))) * (ticks - 1))
                            step_dy = int(round(dy / float(ticks))) if t_i < ticks - 1 else (dy - int(round(dy / float(ticks))) * (ticks - 1))
                            await cdp.send(
                                "Input.dispatchMouseEvent",
                                {
                                    "type": "mouseWheel",
                                    "x": qx,
                                    "y": qy,
                                    "deltaX": step_dx,
                                    "deltaY": step_dy,
                                    "pointerType": "mouse",
                                },
                                session_id=cdp.active_session_id,
                            )
                            await asyncio.sleep(0.025)
                        await cdp.micro_settle(base_wait_ms=100, max_settle_ms=1500)
                        step_results.append({"step": idx, "type": "scroll", "delta_x": dx, "delta_y": dy})

                    elif kind == "reload":
                        await cdp.send("Page.reload", session_id=cdp.active_session_id, timeout=12.0)
                        await cdp.micro_settle(base_wait_ms=220, max_settle_ms=2500)
                        cdp.clear_compliance_state()
                        pre_gate, pre_reason = "clear", ""
                        step_results.append({"step": idx, "type": "reload"})

                    elif kind in ("back", "forward"):
                        hist = await cdp.send("Page.getNavigationHistory", session_id=cdp.active_session_id, timeout=5.0)
                        cur_i = int(hist.get("currentIndex") or 0)
                        entries = hist.get("entries") if isinstance(hist.get("entries"), list) else []
                        next_i = cur_i - 1 if kind == "back" else cur_i + 1
                        if 0 <= next_i < len(entries) and isinstance(entries[next_i], dict):
                            await cdp.send(
                                "Page.navigateToHistoryEntry",
                                {"entryId": int(entries[next_i]["id"])},
                                session_id=cdp.active_session_id,
                                timeout=10.0,
                            )
                            await cdp.micro_settle(base_wait_ms=200, max_settle_ms=2500)
                            cdp.clear_compliance_state()
                            pre_gate, pre_reason = "clear", ""
                            step_results.append({"step": idx, "type": kind, "moved": True})
                        else:
                            step_results.append({"step": idx, "type": kind, "moved": False})

                    elif kind == "switch_tab":
                        tabs, _ = await cdp.refresh_tab_list()
                        target_id = str(step.get("target_id") or "").strip()
                        tab_idx = step.get("tab_index")
                        if not target_id and tab_idx is not None:
                            ti = int(tab_idx)
                            if 1 <= ti <= len(tabs):
                                target_id = str(tabs[ti - 1].get("targetId") or "")
                        if not target_id or target_id not in cdp.known_pages:
                            raise HarnessError(f"Tab target not found (total tabs={len(tabs)}).", "BAD_REQUEST", 400)
                        await cdp.attach_page(target_id)
                        pre_gate, pre_reason = "clear", ""
                        step_results.append({"step": idx, "type": "switch_tab", "tab_count": len(tabs)})

                    elif kind in ("close_popup", "back_or_close_popup"):
                        # Safety rule: NEVER close pre-existing user tabs; only close tabs opened by Agent
                        cur_tid = cdp.active_target_id
                        if cur_tid in cdp.agent_opened_targets and cdp.opener_stack:
                            parent_tid = cdp.opener_stack.pop()
                            cdp.agent_opened_targets.discard(cur_tid)
                            await cdp.send("Target.closeTarget", {"targetId": cur_tid}, timeout=5.0)
                            await cdp.refresh_tab_list()
                            attached_parent = False
                            if parent_tid in cdp.known_pages:
                                try:
                                    await cdp.attach_page(parent_tid)
                                    attached_parent = True
                                except HarnessError:
                                    attached_parent = False
                            if not attached_parent:
                                await cdp.ensure_active_page()
                            pre_gate, pre_reason = "clear", ""
                            step_results.append({"step": idx, "type": kind, "closed_popup": True})
                        else:
                            hist = await cdp.send("Page.getNavigationHistory", session_id=cdp.active_session_id, timeout=5.0)
                            cur_i = int(hist.get("currentIndex") or 0)
                            entries = hist.get("entries") if isinstance(hist.get("entries"), list) else []
                            if cur_i > 0 and cur_i - 1 < len(entries):
                                await cdp.send(
                                    "Page.navigateToHistoryEntry",
                                    {"entryId": int(entries[cur_i - 1]["id"])},
                                    session_id=cdp.active_session_id,
                                )
                                await cdp.micro_settle(base_wait_ms=180, max_settle_ms=2500)
                                cdp.clear_compliance_state()
                                pre_gate, pre_reason = "clear", ""
                                step_results.append({"step": idx, "type": kind, "closed_popup": False, "navigated_back": True})
                            else:
                                step_results.append({"step": idx, "type": kind, "closed_popup": False, "navigated_back": False})

                    elif kind == "new_tab":
                        new_u = str(step.get("url") or "about:blank").strip()
                        _, prev_idx = await cdp.refresh_tab_list()
                        created = await cdp.send("Target.createTarget", {"url": new_u}, timeout=10.0)
                        ntid = str(created.get("targetId") or "")
                        if ntid:
                            if cdp.active_target_id:
                                cdp.opener_stack.append(cdp.active_target_id)
                            cdp.agent_opened_targets.add(ntid)
                            cdp.known_pages[ntid] = {"targetId": ntid, "type": "page", "url": new_u, "title": ""}
                            await cdp.attach_page(ntid, auto_followed_from_idx=prev_idx)
                            await cdp.micro_settle(base_wait_ms=220, max_settle_ms=2500)
                            pre_gate, pre_reason = "clear", ""
                        step_results.append({"step": idx, "type": "new_tab", "url": new_u})

                    elif kind == "wait":
                        ms = max(50, min(5000, int(step.get("ms") or 500)))
                        await asyncio.sleep(ms / 1000.0)
                        step_results.append({"step": idx, "type": "wait", "ms": ms})

                    else:
                        raise HarnessError(
                            f"Unsupported action type '{kind}'. Supported: click, double_click, right_click, hover, "
                            "type, fill, press, scroll, navigate, reload, back, forward, switch_tab, "
                            "back_or_close_popup, new_tab, wait.",
                            "BAD_REQUEST",
                            400,
                        )

                    # Batch Circuit Breaker: check if navigation, popup auto-follow, tab close, or JS dialog occurred
                    if idx + 1 < len(actions) and kind != "navigate":
                        await cdp.refresh_tab_list()
                        if (
                            not cdp.active_target_id
                            or not cdp.active_session_id
                            or cdp.active_target_id not in cdp.known_pages
                        ):
                            await cdp.ensure_active_page()
                        post_url = self._url_without_hash(cdp.active_url)
                        nav_changed = (
                            cdp.active_target_id != pre_tid
                            or (pre_url and post_url and post_url != pre_url)
                            or (pre_loader and cdp.active_loader_id and cdp.active_loader_id != pre_loader)
                        )
                        if cdp.open_dialogs:
                            stopped_at_step = idx
                            stopped_reason = "js_dialog_opened"
                            break
                        if nav_changed and any(self._step_depends_on_page_coords_or_refs(s) for s in actions[idx + 1 :]):
                            stopped_at_step = idx
                            stopped_reason = "navigation_or_popup"
                            break

                summary_obj: dict[str, Any] = {
                    "executed_steps": len(step_results),
                    "total_steps": len(actions),
                    "steps": step_results,
                }
                if stopped_at_step is not None:
                    summary_obj["stopped_at_step"] = stopped_at_step
                    summary_obj["reason"] = stopped_reason

                summary_line = f"[BATCH_ACT: executed={len(step_results)}/{len(actions)}"
                if stopped_at_step is not None:
                    summary_line += f" | stopped_at_step={stopped_at_step} reason={stopped_reason}"
                summary_line += f" | steps={json.dumps(step_results, ensure_ascii=False)}]"

                if obs_mode == "none":
                    return summary_line, None, summary_obj

                # Keep post-action snapshot + RefTable refresh inside the same per-env op lock (no re-entrant deadlock)
                obs_text, obs_img, obs_meta = await self._observe_unlocked(
                    clean_eid,
                    mode=obs_mode,
                    max_retries=max_retries,
                )
                obs_meta["batch"] = summary_obj
                return f"{obs_text}\n{summary_line}", obs_img, obs_meta

            except HarnessError as he:
                # NEVER auto-replay a write action inside act()!
                if he.error_code == "ENV_HANDOFF_PENDING":
                    # CRITICAL: close & pop dead session, KEEP _leases and mark paused_by_handoff=True
                    broken = self._sessions.pop(clean_eid, None)
                    if broken is not None:
                        await broken.close()
                    rec = self._leases.get((clean_eid, "exclusive"))
                    if rec is not None:
                        rec.paused_by_handoff = True
                elif he.error_code in ("LEASE_EXPIRED", "FORBIDDEN") or he.status == 403:
                    broken = self._sessions.pop(clean_eid, None)
                    if broken is not None:
                        await broken.close()
                    self._leases.pop((clean_eid, "exclusive"), None)
                raise
            except (ConnectionError, TimeoutError, asyncio.TimeoutError, OSError):
                # Transient transport disconnect: drop dead session ONLY, KEEP _leases, NEVER auto-replay writes
                broken = self._sessions.pop(clean_eid, None)
                if broken is not None:
                    await broken.close()
                raise

    async def shutdown(self) -> None:
        gw = self._get_gw() if self._gw is not None else None
        for sess in list(self._sessions.values()):
            try:
                await sess.close()
            except Exception:
                pass
        self._sessions.clear()

        if gw is not None:
            all_active: list[LeaseRecord] = [
                rec for _, rec in list(self._leases.items()) if not rec.paused_by_handoff
            ] + [
                rec for rec in list(self._readonly_leases.values()) if not rec.paused_by_handoff
            ]
            for rec in all_active:
                try:
                    await self._http.request_json(
                        "POST",
                        f"{gw.http_base}/profiles/{urllib.parse.quote(rec.env_id, safe='')}/release",
                        json_body={"lease_id": rec.lease_id},
                        headers={"X-Lease-Id": rec.lease_id},
                        timeout=4.0,
                        gw=gw,
                        retries=0,
                    )
                except Exception:
                    pass
        self._leases.clear()
        self._readonly_leases.clear()
        await self._http.close()
