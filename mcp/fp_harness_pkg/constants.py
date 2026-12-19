"""Constants, allowlists, error types, and core dataclasses for fp_harness_pkg."""

from __future__ import annotations

from dataclasses import dataclass, field
import re

BACKOFF_DELAYS: tuple[float, ...] = (0.5, 1.0, 2.0)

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
    re.compile(r"^(502 bad gateway|503 service temporarily unavailable|504 gateway time-?out)$", re.I),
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

DEFAULT_WAIT_UNTIL_MS = 2000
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


class DocumentChanged(HarnessError):
    """Only a torn read within one live target can be retried in place."""


class CoordValidationError(HarnessError):
    def __init__(self, message: str):
        super().__init__(message, error_code="INVALID_COORDINATES", status=400)


@dataclass
class GatewayEndpointConfig:
    http_base: str          # e.g. https://cdp.example.com/<TOKEN>
    ws_base: str            # e.g. wss://cdp.example.com/<TOKEN>
    origin_http: str        # e.g. https://cdp.example.com
    origin_ws: str          # e.g. wss://cdp.example.com
    token: str              # extracted path token (may be empty on local dev)
    default_env_id: str = ""
    default_tags: tuple[str, ...] = ()
    use_env_proxy: bool = False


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
    sort_parent_id: int | None = None

    def signature(self) -> tuple[str, str, str]:
        return (self.role, self.tag, self.name[:60])
