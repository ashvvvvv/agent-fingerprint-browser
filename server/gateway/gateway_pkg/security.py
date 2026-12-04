"""SSRF/navigation URL checks, token verification, and lease/write-intent helpers."""

from __future__ import annotations

import ipaddress
import json
import secrets
import urllib.parse

from aiohttp import web

from . import config as cfg


def _parse_ipv4_lenient(host: str) -> ipaddress.IPv4Address | None:
    if not host or any(c not in "0123456789abcdefABCDEFxX." for c in host):
        return None
    parts = host.split(".")
    if not (1 <= len(parts) <= 4) or any(not p for p in parts):
        return None
    nums: list[int] = []
    for p in parts:
        try:
            if p.startswith(("0x", "0X")):
                val = int(p, 16)
            elif len(p) > 1 and p.startswith("0"):
                val = int(p, 8)
            else:
                val = int(p, 10)
        except ValueError:
            return None
        if val < 0:
            return None
        nums.append(val)
    if len(nums) == 1:
        if nums[0] > 0xFFFFFFFF:
            return None
        addr_int = nums[0]
    elif len(nums) == 2:
        if nums[0] > 0xFF or nums[1] > 0xFFFFFF:
            return None
        addr_int = (nums[0] << 24) | nums[1]
    elif len(nums) == 3:
        if nums[0] > 0xFF or nums[1] > 0xFF or nums[2] > 0xFFFF:
            return None
        addr_int = (nums[0] << 24) | (nums[1] << 16) | nums[2]
    else:
        if any(n > 0xFF for n in nums):
            return None
        addr_int = (nums[0] << 24) | (nums[1] << 16) | (nums[2] << 8) | nums[3]
    return ipaddress.IPv4Address(addr_int)


def _is_loopback_or_unspecified_host(host: str | None) -> bool:
    if not host:
        return False
    h = host.strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if "%" in h:
        h = h.split("%", 1)[0]
    h_nodot = h.rstrip(".")
    if not h_nodot:
        return False
    if h_nodot == "localhost" or h_nodot.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(h_nodot)
    except ValueError:
        ip = _parse_ipv4_lenient(h_nodot)
    if ip is None:
        return False
    if ip.is_loopback or ip.is_unspecified:
        return True
    if isinstance(ip, ipaddress.IPv4Address) and ip in cfg._IPV4_ZERO_NET:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        mapped = ip.ipv4_mapped
        if mapped.is_loopback or mapped.is_unspecified or mapped in cfg._IPV4_ZERO_NET:
            return True
    return False


def _check_navigation_url(raw_url: str) -> tuple[bool, str]:
    if not isinstance(raw_url, str):
        return False, "Invalid URL type"
    # Strip ASCII control characters & whitespace (WHATWG URL parser strips \t\r\n and leading/trailing C0)
    cleaned = "".join(ch for ch in raw_url if ord(ch) >= 0x20 and ord(ch) != 0x7F).strip()
    if not cleaned:
        return True, ""

    wrapped = False
    cur = cleaned
    for _ in range(8):
        low = cur.lower()
        if low.startswith("view-source:"):
            wrapped = True
            cur = cur[len("view-source:") :].strip()
            continue
        if low.startswith("blob:"):
            wrapped = True
            cur = cur[len("blob:") :].strip()
            continue
        break
    else:
        return False, "Nested URL wrapper scheme is forbidden"

    if not cur:
        return True, ""

    low_cur = cur.lower()
    if low_cur.startswith("file:") or low_cur.startswith("filesystem:"):
        scheme_name = "filesystem" if low_cur.startswith("filesystem:") else "file"
        return False, f"URL scheme '{scheme_name}' is forbidden"

    # Normalize backslashes for network schemes where Chromium treats '\' as '/'
    colon_idx = cur.find(":")
    if colon_idx > 0:
        cand_scheme = cur[:colon_idx].lower()
        if cand_scheme in ("http", "https", "ws", "wss", "ftp"):
            rest_after = cur[colon_idx + 1 :].replace("\\", "/")
            if not rest_after.startswith("//"):
                rest_after = "//" + rest_after.lstrip("/")
            cur = f"{cand_scheme}:{rest_after}"
        elif cand_scheme == "localhost":
            return False, "Loopback navigation target is forbidden"
    elif cur.startswith("\\\\"):
        cur = "//" + cur[2:].replace("\\", "/")

    try:
        parts = urllib.parse.urlsplit(cur)
    except ValueError:
        return False, "Malformed URL is forbidden"

    scheme = (parts.scheme or "").lower()
    if scheme in ("file", "filesystem"):
        return False, f"URL scheme '{scheme}' is forbidden"

    # Handle schemeless host:port (e.g. "127.0.0.1:19201/json/list") that Chrome may auto-prefix with http://
    if not scheme and not parts.netloc:
        try:
            probe = urllib.parse.urlsplit("http://" + cur.replace("\\", "/"))
            if _is_loopback_or_unspecified_host(probe.hostname):
                return False, "Loopback navigation target is forbidden"
        except ValueError:
            return False, "Malformed URL is forbidden"
        return True, ""

    try:
        host = parts.hostname
        port = parts.port
    except ValueError:
        return False, "Malformed URL port is forbidden"

    if _is_loopback_or_unspecified_host(host):
        # Sole explicit loopback exception: http://127.0.0.1:9300/fp-check (with optional query)
        if (
            not wrapped
            and scheme == "http"
            and (host or "").lower() == "127.0.0.1"
            and port == 9300
            and parts.path == "/fp-check"
            and not parts.username
            and not parts.password
        ):
            return True, ""
        return False, "Loopback navigation target is forbidden"

    return True, ""


def _check_cdp_ws_navigation_url(payload: object, depth: int = 0) -> tuple[bool, str]:
    if depth > cfg._MAX_TARGET_MSG_DEPTH:
        return False, "Maximum Target.sendMessageToTarget nesting depth exceeded"
    if not isinstance(payload, dict):
        return True, ""
    method = str(payload.get("method") or "")
    raw_params = payload.get("params")
    params = raw_params if isinstance(raw_params, dict) else {}
    if method in ("Page.navigate", "Target.createTarget"):
        target_url = params.get("url")
        if target_url is not None:
            if not isinstance(target_url, str):
                return False, "Invalid URL parameter"
            return _check_navigation_url(target_url)
        return True, ""
    if method == "Target.sendMessageToTarget":
        raw_inner = params.get("message")
        if isinstance(raw_inner, str):
            try:
                inner = json.loads(raw_inner)
            except Exception:
                return False, "Malformed inner JSON in Target.sendMessageToTarget"
            return _check_cdp_ws_navigation_url(inner, depth=depth + 1)
    return True, ""


def check_token(request: web.Request) -> None:
    expected_token = cfg._expected_cdp_token_for_request(request)
    tok = (request.match_info.get("token", "") if hasattr(request, "match_info") else "").strip()
    matched = bool(expected_token and tok and secrets.compare_digest(tok, expected_token))
    if not matched:
        raise web.HTTPForbidden(
            text=json.dumps({"ok": False, "error": "Forbidden", "error_code": "FORBIDDEN"}, ensure_ascii=False),
            content_type="application/json",
        )


def is_cdp_http_write_request(method: str, rest_path: str) -> bool:
    clean_rest = (rest_path or "").strip("/")
    if not clean_rest:
        clean_rest = "json/version"
    return method.upper() != "GET" or clean_rest not in cfg.READONLY_HTTP_JSON_PATHS


def extract_lease_id(request: web.Request, body_dict: dict | None = None) -> str:
    lid = (
        request.match_info.get("lease_id")
        or request.headers.get("X-Lease-Id")
        or request.query.get("lease")
        or request.query.get("lease_id")
        or (body_dict.get("lease_id") if isinstance(body_dict, dict) else "")
        or ""
    )
    return str(lid).strip()
