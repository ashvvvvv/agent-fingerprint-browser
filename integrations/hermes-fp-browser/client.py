"""Zero-dependency HTTP & CDP discovery client for fp-gateway."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import ssl
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

try:
    import yaml as _yaml  # type: ignore[import-not-found]
except ImportError:
    _yaml = None

ENV_ID_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,31}\Z")
HANDOFF_REASONS = frozenset({
    "captcha",
    "2fa",
    "login_required",
    "payment_confirm",
    "risk_control",
    "anti_bot",
    "manual_assist",
    "other",
})

try:
    from agent.secret_scope import (  # type: ignore[import-not-found]
        current_secret_scope as _hermes_current_secret_scope,
        get_secret as _hermes_get_secret,
        serves_routed_profile as _hermes_serves_routed_profile,
    )
except ImportError:  # Standalone / unit-test execution outside Hermes Agent
    _hermes_current_secret_scope = None
    _hermes_get_secret = None
    _hermes_serves_routed_profile = None


def read_scoped_env(key: str, default: str = "") -> str:
    """Read configuration from Hermes profile-scoped secrets first, falling back to os.environ."""
    if _hermes_serves_routed_profile is not None and _hermes_current_secret_scope is not None:
        try:
            if _hermes_serves_routed_profile():
                scope = _hermes_current_secret_scope() or {}
                val = scope.get(key)
                return str(val).strip() if val is not None else default
        except Exception:
            pass
    if _hermes_get_secret is not None:
        try:
            val = _hermes_get_secret(key, default)
            if val is not None and str(val).strip():
                return str(val).strip()
        except Exception:
            pass
    return str(os.environ.get(key, default) or "").strip()


def normalize_tags(raw: Any) -> list[str]:
    """Normalize comma/newline-separated string or sequence of tags."""
    if raw is None:
        return []
    items = raw if isinstance(raw, (list, tuple, set)) else [raw]
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        for part in re.split(r"[,，\n]+", str(item or "")):
            clean = part.strip().lstrip("#").strip()
            if clean and clean not in seen:
                seen.add(clean)
                out.append(clean)
    return out


def validate_env_id(raw: Any, *, allow_empty: bool = False) -> str:
    text = str(raw or "").strip()
    if not text or text.lower() == "auto":
        if allow_empty:
            return ""
        raise ValueError("Workspace 'env_id' is required (e.g. 'env-01').")
    if "\r" in text or "\n" in text or not ENV_ID_RE.fullmatch(text):
        raise ValueError(f"Invalid workspace env_id format: {text!r}")
    return text


@dataclass(frozen=True)
class GatewayConfig:
    http_base: str
    ws_base: str
    origin_http: str
    origin_ws: str
    token: str
    verify_ssl: bool = True
    default_env_id: str = ""
    default_tags: tuple[str, ...] = ()
    lease_ttl_sec: int = 180


def redact_secrets(text: Any, cfg: GatewayConfig | None = None) -> str:
    """Scrub gateway bearer path tokens and URL credentials from logs and error messages."""
    out = str(text or "")
    if cfg is not None and cfg.token and len(cfg.token) >= 4:
        out = out.replace(cfg.token, "***")
        q_tok = urllib.parse.quote(cfg.token, safe="")
        if q_tok != cfg.token:
            out = out.replace(q_tok, "***")
    out = re.sub(r"((?:https?|wss?)://)([^/\s:@]+:[^/\s@]+@)", r"\1***@", out)
    out = re.sub(
        r"((?:https?|wss?)://[^/\s\"']+/)([^/\s\"'?#]+)(?=/(?:l|p|profiles|health|json|devtools)(?:/|$|\?))",
        r"\1***",
        out,
    )
    return out


def _load_fallback_plugin_settings(plugin_dir: Path | None = None) -> dict[str, Any]:
    """Read resilient local fallback settings from plugin config.json or ~/.hermes/config.yaml."""
    merged: dict[str, Any] = {}

    # 1) ~/.hermes/config.yaml -> plugins.entries.fp-browser.settings (or .config)
    if _yaml is not None:
        candidates: list[Path] = []
        hermes_home = os.environ.get("HERMES_HOME", "").strip()
        if hermes_home:
            candidates.append(Path(hermes_home).expanduser() / "config.yaml")
        candidates.append(Path.home() / ".hermes" / "config.yaml")
        for ypath in candidates:
            try:
                if ypath.is_file():
                    doc = _yaml.safe_load(ypath.read_text(encoding="utf-8", errors="replace"))
                    entries = ((doc or {}).get("plugins") or {}).get("entries") if isinstance(doc, dict) else None
                    entry = entries.get("fp-browser") if isinstance(entries, dict) else None
                    if isinstance(entry, dict):
                        for sec_key in ("config", "settings"):
                            sub = entry.get(sec_key)
                            if isinstance(sub, dict):
                                merged.update(sub)
                        break
            except Exception:
                continue

    # 2) Plugin-local config.json (highest fallback priority when .env is absent/reset)
    pdir = plugin_dir or Path(__file__).resolve().parent
    local_json = pdir / "config.json"
    try:
        if local_json.is_file():
            jdoc = json.loads(local_json.read_text(encoding="utf-8", errors="replace"))
            if isinstance(jdoc, dict):
                merged.update(jdoc)
    except Exception:
        pass

    return merged


def load_gateway_config_or_none(
    env_reader: Callable[[str, str], str] = read_scoped_env,
    *,
    plugin_dir: Path | None = None,
) -> GatewayConfig | None:
    """Parse FP_BROWSER_CDP_URL from .env, falling back to plugin config.json or ~/.hermes/config.yaml."""
    fb = _load_fallback_plugin_settings(plugin_dir=plugin_dir)

    def _pick(env_key: str, *fb_keys: str, default: str = "") -> str:
        val = env_reader(env_key, "").strip()
        if val:
            return val
        for fk in fb_keys:
            fval = fb.get(fk)
            if fval is not None:
                if isinstance(fval, (list, tuple)):
                    joined = ",".join(str(x).strip() for x in fval if str(x).strip())
                    if joined:
                        return joined
                elif isinstance(fval, bool):
                    return "true" if fval else "false"
                else:
                    sval = str(fval).strip()
                    if sval:
                        return sval
        return default

    raw_url = (
        _pick("FP_BROWSER_CDP_URL", "cdp_url", "gateway_url", "FP_BROWSER_CDP_URL")
        or _pick("FP_CDP_GATEWAY_URL", "FP_CDP_GATEWAY_URL")
    ).strip().rstrip("/")
    explicit_tok = _pick("FP_BROWSER_TOKEN", "token", "FP_BROWSER_TOKEN").strip()
    if not raw_url:
        return None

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
        return None

    sp_h = urllib.parse.urlsplit(http_base)
    sp_w = urllib.parse.urlsplit(ws_base)
    if not sp_h.netloc:
        return None
    origin_http = f"{sp_h.scheme}://{sp_h.netloc}"
    origin_ws = f"{sp_w.scheme}://{sp_w.netloc}"

    # Strip accidental trailing /p/<env_id> or /json/version if user pasted a deeper endpoint
    path_parts = [p for p in sp_h.path.split("/") if p]
    extracted_env = ""
    if len(path_parts) >= 3 and path_parts[-2] == "p" and ENV_ID_RE.fullmatch(path_parts[-1]):
        extracted_env = path_parts[-1]
        path_parts = path_parts[:-2]
    elif len(path_parts) >= 2 and path_parts[-2] == "json":
        path_parts = path_parts[:-2]

    if explicit_tok and not path_parts:
        path_parts = [explicit_tok]
    token = path_parts[0] if path_parts else explicit_tok
    if not token:
        return None

    clean_prefix = "/" + "/".join(path_parts)
    http_root = f"{origin_http}{clean_prefix}"
    ws_root = f"{origin_ws}{clean_prefix}"

    verify_raw = _pick("FP_BROWSER_VERIFY_SSL", "verify_ssl", "FP_BROWSER_VERIFY_SSL", default="true").lower()
    verify_ssl = verify_raw not in ("0", "false", "no", "off")

    cfg_env_id = _pick("FP_BROWSER_ENV_ID", "env_id", "FP_BROWSER_ENV_ID") or extracted_env
    if cfg_env_id:
        try:
            cfg_env_id = validate_env_id(cfg_env_id, allow_empty=True)
        except ValueError:
            cfg_env_id = ""
    cfg_tags = tuple(normalize_tags(_pick("FP_BROWSER_TAGS", "tags", "FP_BROWSER_TAGS")))

    raw_ttl = _pick("FP_BROWSER_LEASE_TTL", "lease_ttl_sec", "FP_BROWSER_LEASE_TTL", default="180")
    try:
        ttl_sec = max(30, min(int(raw_ttl), 3600))
    except ValueError:
        ttl_sec = 180

    return GatewayConfig(
        http_base=http_root,
        ws_base=ws_root,
        origin_http=origin_http,
        origin_ws=origin_ws,
        token=token,
        verify_ssl=verify_ssl,
        default_env_id=cfg_env_id,
        default_tags=cfg_tags,
        lease_ttl_sec=ttl_sec,
    )


class FpGatewayError(RuntimeError):
    """Structured error raised on fp-gateway HTTP or discovery failures (always secret-redacted)."""

    def __init__(self, message: str, *, status: int = 0, error_code: str = "", details: dict[str, Any] | None = None):
        super().__init__(message)
        self.status = status
        self.error_code = error_code
        self.details = dict(details or {})


class FpGatewayClient:
    """Synchronous stdlib HTTP/JSON client for fp-gateway lease, discovery, and handoff APIs."""

    def __init__(self, cfg: GatewayConfig) -> None:
        self.cfg = cfg
        if cfg.verify_ssl:
            self._ssl_ctx: ssl.SSLContext | None = ssl.create_default_context()
        else:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            self._ssl_ctx = ctx
        # Bypass ambient HTTP(S)_PROXY for loopback gateways so local Docker setups never route via external proxies
        host_low = (urllib.parse.urlsplit(cfg.origin_http).hostname or "").lower()
        handlers: list[urllib.request.BaseHandler] = []
        if host_low in ("127.0.0.1", "localhost", "::1"):
            handlers.append(urllib.request.ProxyHandler({}))
        if self._ssl_ctx is not None:
            handlers.append(urllib.request.HTTPSHandler(context=self._ssl_ctx))
        self._opener = urllib.request.build_opener(*handlers)

    def _request_json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        url = f"{self.cfg.http_base}{path}"
        body_bytes = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif method.upper() in ("POST", "PUT", "PATCH"):
            body_bytes = b"{}"
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method.upper())
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                status = int(getattr(resp, "status", 200))
        except urllib.error.HTTPError as he:
            status = int(he.code)
            try:
                raw = he.read().decode("utf-8", errors="replace")
            except Exception:
                raw = ""
            parsed_err: dict[str, Any] = {}
            try:
                cand = json.loads(raw) if raw else {}
                if isinstance(cand, dict):
                    parsed_err = cand
            except Exception:
                pass
            msg = redact_secrets(parsed_err.get("error") or raw or f"HTTP {status}", self.cfg)
            code = str(parsed_err.get("error_code") or "")
            raise FpGatewayError(msg, status=status, error_code=code, details=parsed_err) from None
        except Exception as exc:
            raise FpGatewayError(
                f"fp-gateway connection failed: {redact_secrets(exc, self.cfg)}",
                error_code="GATEWAY_UNREACHABLE",
            ) from None

        try:
            data = json.loads(raw) if raw else {}
        except Exception:
            raise FpGatewayError(
                f"Invalid JSON from fp-gateway (HTTP {status}): {redact_secrets(raw[:200], self.cfg)}",
                status=status,
                error_code="INVALID_JSON",
            ) from None
        return data if isinstance(data, dict) else {"items": data}

    def list_profiles(self, *, tag: str = "", timeout: float = 15.0) -> list[dict[str, Any]]:
        qs = f"?tag={urllib.parse.quote(tag.strip(), safe='')}" if tag and tag.strip() else ""
        res = self._request_json("GET", f"/profiles{qs}", timeout=timeout)
        profs = res.get("profiles")
        return [p for p in profs if isinstance(p, dict)] if isinstance(profs, list) else []

    def claim_workspace(
        self,
        *,
        env_id: str = "",
        tags: list[str] | tuple[str, ...] = (),
        owner: str = "hermes-agent",
        purpose: str = "hermes browser_exec session",
        ttl_sec: int | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        eff_ttl = int(ttl_sec or self.cfg.lease_ttl_sec)
        clean_eid = validate_env_id(env_id, allow_empty=True)
        norm_tags = normalize_tags(tags)
        body: dict[str, Any] = {
            "owner": str(owner or "hermes-agent")[:64],
            "mode": "exclusive",
            "ttl_sec": eff_ttl,
            "purpose": str(purpose or "hermes browser_exec session")[:160],
            "auto_start": True,
        }
        if clean_eid:
            path = f"/profiles/{urllib.parse.quote(clean_eid, safe='')}/claim"
        else:
            if norm_tags:
                body["tags"] = norm_tags
            path = "/profiles/claim"
        return self._request_json("POST", path, body, timeout=timeout)

    def resolve_browser_ws_url(
        self,
        env_id: str,
        lease_id: str,
        *,
        fallback_ws_url: str = "",
        timeout: float = 15.0,
    ) -> str:
        """Resolve concrete /devtools/browser/<uuid> WebSocket URL bound to this gateway's public host/scheme."""
        q_eid = urllib.parse.quote(validate_env_id(env_id), safe="")
        q_lid = urllib.parse.quote(lease_id.strip(), safe="")
        leased_ws_prefix = f"{self.cfg.ws_base}/l/{q_lid}/p/{q_eid}"
        ver = self._request_json("GET", f"/l/{q_lid}/p/{q_eid}/json/version", timeout=timeout)
        raw_ws = str(ver.get("webSocketDebuggerUrl") or fallback_ws_url or "").strip()
        if not raw_ws:
            raise FpGatewayError(
                f"Workspace '{env_id}' /json/version did not return webSocketDebuggerUrl.",
                error_code="CDP_DISCOVERY_FAILED",
            )
        idx = raw_ws.find("/devtools/")
        if idx != -1:
            tail = raw_ws[idx:]
            return f"{leased_ws_prefix}{tail}"
        # Normalize origin if gateway lacked PUBLIC_WS_BASE behind a reverse proxy
        parsed = urllib.parse.urlsplit(raw_ws)
        sp_cfg = urllib.parse.urlsplit(self.cfg.origin_ws)
        return urllib.parse.urlunsplit((sp_cfg.scheme, sp_cfg.netloc, parsed.path, parsed.query, ""))

    def renew_lease(self, env_id: str, lease_id: str, *, ttl_sec: int | None = None, timeout: float = 8.0) -> dict[str, Any]:
        q_eid = urllib.parse.quote(validate_env_id(env_id), safe="")
        return self._request_json(
            "POST",
            f"/profiles/{q_eid}/renew",
            {"lease_id": lease_id, "ttl_sec": int(ttl_sec or self.cfg.lease_ttl_sec)},
            timeout=timeout,
        )

    def release_lease(self, env_id: str, lease_id: str, *, timeout: float = 8.0) -> bool:
        q_eid = urllib.parse.quote(validate_env_id(env_id), safe="")
        res = self._request_json(
            "POST",
            f"/profiles/{q_eid}/release",
            {"lease_id": lease_id},
            timeout=timeout,
        )
        return bool(res.get("ok", True))

    def request_handoff(
        self,
        env_id: str,
        lease_id: str,
        *,
        reason: str = "manual_assist",
        message: str = "",
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        q_eid = urllib.parse.quote(validate_env_id(env_id), safe="")
        clean_reason = reason.strip().lower() if isinstance(reason, str) else "manual_assist"
        if clean_reason not in HANDOFF_REASONS:
            clean_reason = "other"
        return self._request_json(
            "POST",
            f"/profiles/{q_eid}/handoff",
            {
                "lease_id": lease_id,
                "reason": clean_reason,
                "message": str(message or "").strip()[:500],
            },
            timeout=timeout,
        )

    def wait_for_handoff_resume(
        self,
        env_id: str,
        *,
        since_seq: int = 0,
        timeout_sec: float = 180.0,
    ) -> dict[str, Any]:
        import time as _time

        q_eid = urllib.parse.quote(validate_env_id(env_id), safe="")
        deadline = _time.monotonic() + max(1.0, min(float(timeout_sec), 300.0))
        last_res: dict[str, Any] = {}
        while True:
            rem = deadline - _time.monotonic()
            if rem <= 0:
                break
            slice_s = max(1, min(25, int(rem + 0.999)))
            qs = urllib.parse.urlencode({"seq": int(since_seq), "timeout": slice_s})
            last_res = self._request_json(
                "GET",
                f"/profiles/{q_eid}/wait-resume?{qs}",
                timeout=float(slice_s) + 8.0,
            )
            if bool(last_res.get("resolved") or last_res.get("resumed")):
                return last_res
        return last_res
