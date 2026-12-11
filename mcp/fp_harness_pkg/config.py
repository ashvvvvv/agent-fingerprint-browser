"""Gateway endpoint configuration loader, validation, tag normalization, and secret redaction."""

from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Any
import urllib.parse

try:
    import yaml  # type: ignore[import-not-found]
except ImportError:
    yaml = None  # type: ignore[assignment]

from . import constants as const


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


def load_gateway_config() -> const.GatewayEndpointConfig:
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
        raise const.HarnessError(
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
        raise const.HarnessError("Invalid browser.cdp_url scheme in configuration.", error_code="CONFIG_INVALID")

    sp_h = urllib.parse.urlsplit(http_base)
    sp_w = urllib.parse.urlsplit(ws_base)
    origin_http = f"{sp_h.scheme}://{sp_h.netloc}"
    origin_ws = f"{sp_w.scheme}://{sp_w.netloc}"
    path_parts = [p for p in sp_h.path.split("/") if p]
    extracted_env = ""
    if len(path_parts) >= 3 and path_parts[-2] == "p" and const.ENV_ID_RE.fullmatch(path_parts[-1]):
        extracted_env = path_parts[-1]
        path_parts = path_parts[:-2]
    elif len(path_parts) >= 2 and path_parts[-2] == "json":
        path_parts = path_parts[:-2]

    token = path_parts[0] if path_parts else ""
    clean_prefix = ("/" + "/".join(path_parts)) if path_parts else ""
    http_root = f"{origin_http}{clean_prefix}"
    ws_root = f"{origin_ws}{clean_prefix}"

    raw_def_env = os.environ.get("FP_BROWSER_ENV_ID", "").strip() or extracted_env
    def_env_id = raw_def_env if (raw_def_env and const.ENV_ID_RE.fullmatch(raw_def_env)) else ""
    def_tags = tuple(normalize_tags(os.environ.get("FP_BROWSER_TAGS", "")))

    proxy_mode = os.environ.get("FP_BROWSER_PROXY_MODE", "direct").strip().lower()
    if proxy_mode not in ("direct", "env"):
        raise const.HarnessError("FP_BROWSER_PROXY_MODE must be direct or env.", error_code="CONFIG_INVALID")

    return const.GatewayEndpointConfig(
        http_base=http_root,
        ws_base=ws_root,
        origin_http=origin_http,
        origin_ws=origin_ws,
        token=token,
        default_env_id=def_env_id,
        default_tags=def_tags,
        use_env_proxy=proxy_mode == "env",
    )


def _validate_env_id(env_id: Any, *, allow_auto: bool = False) -> str:
    if env_id is None:
        if allow_auto:
            return ""
        raise const.HarnessError("Parameter 'env_id' is required.", "BAD_REQUEST", 400)
    raw = str(env_id)
    if "\n" in raw or "\r" in raw:
        raise const.HarnessError("Invalid 'env_id' format.", "BAD_REQUEST", 400)
    clean = raw.strip()
    if not clean:
        if allow_auto:
            return ""
        raise const.HarnessError("Parameter 'env_id' is required.", "BAD_REQUEST", 400)
    if allow_auto and clean.lower() == "auto":
        return ""
    if not const.ENV_ID_RE.fullmatch(clean):
        raise const.HarnessError("Invalid 'env_id' format.", "BAD_REQUEST", 400)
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
        for piece in const._TAG_SPLIT_RE.split(str(item)):
            cleaned = piece.strip().lstrip("#").strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                out.append(cleaned)
    return out


def redact_secrets(text: Any, gw: const.GatewayEndpointConfig | None = None) -> str:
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
    s = const._LEASE_ID_RE.sub("ls_***", s)
    s = const._GATEWAY_URL_TOKEN_RE.sub(r"\1***\3", s)
    if gw is None:
        s = const._BARE_SINGLE_SEG_TOKEN_RE.sub(r"\1***\3", s)
    return s


def sanitize_public_dict(data: Any, gw: const.GatewayEndpointConfig | None = None) -> Any:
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
