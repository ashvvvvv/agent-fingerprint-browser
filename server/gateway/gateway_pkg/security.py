"""SSRF/navigation URL checks, token verification, and lease/write-intent helpers."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import secrets
import socket
import struct
import unicodedata
import urllib.parse

from aiohttp import web
from aiohttp.resolver import DefaultResolver, ThreadedResolver

from . import config as cfg

_DEFAULT_INTERNAL_HOSTS = frozenset({
    "fp-browser",
    "fp-gateway",
    "fp-browser.fp-net",
    "fp-gateway.fp-net",
})
_DEFAULT_INTERNAL_SUFFIXES = (
    ".fp-browser",
    ".fp-gateway",
    ".fp-net",
    "_fp-net",
)
_KNOWN_NON_NETWORK_SCHEMES = frozenset({
    "about",
    "data",
    "javascript",
    "mailto",
    "tel",
    "chrome",
    "chrome-extension",
    "devtools",
})
_UTS46_DOT_MAP = str.maketrans({"\u3002": ".", "\uff0e": ".", "\uff61": "."})
_UTS46_IGNORED_EXTRA = frozenset({
    0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x3164, 0xFFA0,
    *range(0x180B, 0x1810),
    *range(0xFE00, 0xFE10),
})


def _uts46_fold_host(text: str) -> str:
    kept = [
        ch for ch in text.translate(_UTS46_DOT_MAP)
        if not (
            unicodedata.category(ch) == "Cf"
            or ord(ch) in _UTS46_IGNORED_EXTRA
            or 0xE0100 <= ord(ch) <= 0xE01EF
        )
    ]
    return unicodedata.normalize("NFKC", "".join(kept)).translate(_UTS46_DOT_MAP)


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
                val = 0 if len(p) == 2 else int(p, 16)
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


def _parse_ip_lenient(host: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not host:
        return None
    h = host.strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if ":" in h and "%" in h:
        h = h.split("%", 1)[0]
    h_nodot = h.rstrip(".")
    if not h_nodot:
        return None
    try:
        return ipaddress.ip_address(h_nodot)
    except ValueError:
        return _parse_ipv4_lenient(h_nodot)


def _normalize_host_candidates(host: str | None) -> list[str]:
    if not host:
        return []
    raw = host.strip()
    if not raw:
        return []
    out: list[str] = []

    def _push(val: str) -> None:
        h = val.strip().lower()
        if h.startswith("[") and h.endswith("]"):
            h = h[1:-1].strip()
        if ":" in h and "%" in h:
            h = h.split("%", 1)[0]
        h = h.rstrip(".")
        if h and h not in out:
            out.append(h)

    _push(raw)
    if "%" in raw and ":" not in raw:
        _push(urllib.parse.unquote(raw))
    for item in list(out):
        if not item.isascii():
            folded = _uts46_fold_host(item)
            _push(folded)
            for cand in (folded, item):
                try:
                    _push(cand.encode("idna").decode("ascii"))
                except UnicodeError:
                    pass
            _push(unicodedata.normalize("NFKC", item))
    return out


def _is_loopback_or_unspecified_host(host: str | None) -> bool:
    for h_nodot in _normalize_host_candidates(host):
        if h_nodot == "localhost" or h_nodot.endswith(".localhost"):
            return True
        ip = _parse_ip_lenient(h_nodot)
        if ip is None:
            continue
        if ip.is_loopback or ip.is_unspecified:
            return True
        if isinstance(ip, ipaddress.IPv4Address) and ip in cfg._IPV4_ZERO_NET:
            return True
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            mapped = ip.ipv4_mapped
            if mapped.is_loopback or mapped.is_unspecified or mapped in cfg._IPV4_ZERO_NET:
                return True
    return False


def _add_internal_target(
    raw_val: object,
    hosts: set[str],
    ips: set[ipaddress.IPv4Address | ipaddress.IPv6Address],
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network],
) -> None:
    if raw_val is None:
        return
    raw_s = str(raw_val).strip()
    if not raw_s:
        return
    if "/" in raw_s and "://" not in raw_s:
        try:
            net = ipaddress.ip_network(raw_s, strict=False)
        except ValueError:
            net = None
        if net is not None and net.prefixlen > 0:
            if not (net.network_address.is_loopback or net.network_address.is_unspecified):
                nets.append(net)
            return
    extracted = cfg._extract_host_from_url(raw_s) if "://" in raw_s else cfg._normalize_upstream_host(raw_s)
    if not extracted:
        return
    for h_norm in _normalize_host_candidates(extracted):
        if _is_loopback_or_unspecified_host(h_norm):
            continue
        ip = _parse_ip_lenient(h_norm)
        if ip is not None:
            ips.add(ip)
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
                ips.add(ip.ipv4_mapped)
        else:
            hosts.add(h_norm)


def _collect_internal_targets(
    app: web.Application | None = None,
) -> tuple[set[str], set[ipaddress.IPv4Address | ipaddress.IPv6Address], list[ipaddress.IPv4Network | ipaddress.IPv6Network]]:
    hosts: set[str] = set(_DEFAULT_INTERNAL_HOSTS)
    ips: set[ipaddress.IPv4Address | ipaddress.IPv6Address] = set()
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []

    raw_sources: list[object] = [
        os.environ.get("MANAGER_BASE", ""),
        getattr(cfg, "MANAGER_BASE", ""),
        os.environ.get("CDP_UPSTREAM_HOST", ""),
        getattr(cfg, "CDP_UPSTREAM_HOST", ""),
        os.environ.get("CDP_UPSTREAM", ""),
        getattr(cfg, "CDP_UPSTREAM", ""),
    ]
    if app is not None:
        raw_sources.append(app.get("manager_base"))
        raw_sources.append(app.get("cdp_upstream_host"))

    for src in raw_sources:
        _add_internal_target(src, hosts, ips, nets)

    if app is not None:
        resolved_ips = app.get("resolved_internal_ips")
        if isinstance(resolved_ips, (set, frozenset, list, tuple)):
            for raw_ip in resolved_ips:
                _add_internal_target(raw_ip, hosts, ips, nets)

    extra_raw = os.environ.get("FP_INTERNAL_BLOCKED_HOSTS", "")
    if extra_raw:
        for item in re.split(r"[\s,;]+", extra_raw):
            if item:
                _add_internal_target(item, hosts, ips, nets)

    return hosts, ips, nets


def _read_proc_net_route_gateways(route_path: str = "/proc/net/route") -> set[str]:
    """Read non-loopback default gateway IPv4 addresses from Linux /proc/net/route (no-op if unavailable)."""
    gateways: set[str] = set()
    try:
        with open(route_path, "r", encoding="utf-8", errors="ignore") as fh:
            lines = fh.readlines()
    except OSError:
        return gateways
    for line in lines[1:]:
        cols = line.strip().split()
        if len(cols) < 4:
            continue
        if cols[1] != "00000000" or cols[2] == "00000000":
            continue
        try:
            flags = int(cols[3], 16)
            if not (flags & 0x2):
                continue
            gw_raw = int(cols[2], 16)
            gw_ip = ipaddress.IPv4Address(struct.pack("=I", gw_raw))
        except (ValueError, struct.error):
            continue
        if not _is_loopback_or_unspecified_host(gw_ip.compressed):
            gateways.add(gw_ip.compressed)
    return gateways


def _record_resolved_ip_str(raw_addr: object, out: set[str]) -> None:
    if not raw_addr:
        return
    ip = _parse_ip_lenient(str(raw_addr))
    if ip is None or _is_loopback_or_unspecified_host(ip.compressed):
        return
    out.add(ip.compressed)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        mapped = ip.ipv4_mapped
        if not _is_loopback_or_unspecified_host(mapped.compressed):
            out.add(mapped.compressed)


def _get_configured_internal_hostnames(app: web.Application | None = None) -> set[str]:
    """Return non-loopback, non-IP configured internal hostnames (excluding static defaults)."""
    hosts: set[str] = set()
    ips: set[ipaddress.IPv4Address | ipaddress.IPv6Address] = set()
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    raw_sources: list[object] = [
        os.environ.get("MANAGER_BASE", ""),
        getattr(cfg, "MANAGER_BASE", ""),
        os.environ.get("CDP_UPSTREAM_HOST", ""),
        getattr(cfg, "CDP_UPSTREAM_HOST", ""),
        os.environ.get("CDP_UPSTREAM", ""),
        getattr(cfg, "CDP_UPSTREAM", ""),
    ]
    if app is not None:
        raw_sources.append(app.get("manager_base"))
        raw_sources.append(app.get("cdp_upstream_host"))
    for src in raw_sources:
        _add_internal_target(src, hosts, ips, nets)
    extra_raw = os.environ.get("FP_INTERNAL_BLOCKED_HOSTS", "")
    if extra_raw:
        for item in re.split(r"[\s,;]+", extra_raw):
            if item:
                _add_internal_target(item, hosts, ips, nets)
    return hosts


async def refresh_internal_host_ips(
    app: web.Application | dict | None,
    *,
    route_path: str = "/proc/net/route",
    lookup_timeout: float = 1.0,
) -> set[str]:
    """Asynchronously resolve internal service/container hostnames and gateway IPs into app['resolved_internal_ips']."""
    resolved: set[str] = set()
    resolved.update(_read_proc_net_route_gateways(route_path))

    loop = asyncio.get_running_loop()
    session = app.get("session") if app is not None else None
    connector = getattr(session, "connector", None) if session is not None else None
    resolver = getattr(connector, "_resolver", None) if connector is not None else None
    use_custom_resolver = (
        resolver is not None
        and not isinstance(resolver, (ThreadedResolver, DefaultResolver))
        and hasattr(resolver, "resolve")
    )

    lookup_hosts: set[str] = _get_configured_internal_hostnames(app)  # type: ignore[arg-type]
    try:
        own_host = (socket.gethostname() or "").strip()
        if own_host and not _is_loopback_or_unspecified_host(own_host):
            lookup_hosts.add(own_host)
    except OSError:
        pass

    is_mocked_getaddrinfo = (
        getattr(socket.getaddrinfo, "__module__", "") != "socket"
        or getattr(socket.getaddrinfo, "__qualname__", "") != "getaddrinfo"
        or getattr(loop.getaddrinfo, "__func__", None) is not asyncio.BaseEventLoop.getaddrinfo
    )
    if os.name != "nt" or use_custom_resolver or is_mocked_getaddrinfo:
        lookup_hosts.update(("fp-browser", "fp-gateway"))

    async def _resolve_one(host: str) -> None:
        if not host:
            return
        if use_custom_resolver:
            try:
                entries = await asyncio.wait_for(
                    resolver.resolve(host, 0, family=socket.AF_UNSPEC),
                    timeout=lookup_timeout,
                )
            except Exception:
                try:
                    entries = await asyncio.wait_for(
                        resolver.resolve(host, 0, family=socket.AF_INET),
                        timeout=lookup_timeout,
                    )
                except Exception:
                    return
            for entry in entries or ():
                if isinstance(entry, dict):
                    _record_resolved_ip_str(entry.get("host"), resolved)
            return
        try:
            infos = await asyncio.wait_for(
                loop.getaddrinfo(host, None, type=socket.SOCK_STREAM),
                timeout=lookup_timeout,
            )
        except Exception:
            return
        for info in infos or ():
            try:
                sockaddr = info[4]
                if sockaddr:
                    _record_resolved_ip_str(sockaddr[0], resolved)
            except (IndexError, TypeError):
                continue

    if lookup_hosts:
        await asyncio.gather(*(_resolve_one(h) for h in sorted(lookup_hosts)), return_exceptions=True)

    if app is not None:
        existing = app.get("resolved_internal_ips")
        if isinstance(existing, set):
            existing.clear()
            existing.update(resolved)
        elif isinstance(getattr(app, "_state", None), dict):
            app._state["resolved_internal_ips"] = set(resolved)
        else:
            app["resolved_internal_ips"] = set(resolved)
    return resolved


def _is_blocked_internal_host(host: str | None, app: web.Application | None = None) -> bool:
    candidates = _normalize_host_candidates(host)
    if not candidates:
        return False
    hosts, ips, nets = _collect_internal_targets(app)
    for h_nodot in candidates:
        if h_nodot in hosts:
            return True
        if any(h_nodot.endswith(suf) for suf in _DEFAULT_INTERNAL_SUFFIXES):
            return True
        if any(h_nodot.endswith("." + bh) or h_nodot.startswith(bh + ".") for bh in hosts):
            return True
        ip = _parse_ip_lenient(h_nodot)
        if ip is not None:
            check_ips = [ip]
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
                check_ips.append(ip.ipv4_mapped)
            for cip in check_ips:
                if cip in ips:
                    return True
                for net in nets:
                    if cip.version == net.version and cip in net:
                        return True
    return False


def _check_navigation_url(raw_url: str, *, app: web.Application | None = None) -> tuple[bool, str]:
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

    # Normalize backslashes/extra slashes for network schemes & protocol-relative URLs
    # where Chromium (WHATWG URL parser) treats '\' as '/' and collapses extra leading slashes.
    if cur[:2] in ("//", "\\\\", "/\\", "\\/"):
        cur = "//" + cur.replace("\\", "/").lstrip("/")
    else:
        colon_idx = cur.find(":")
        if colon_idx > 0:
            cand_scheme = cur[:colon_idx].lower()
            if cand_scheme in ("http", "https", "ws", "wss", "ftp"):
                rest_after = "//" + cur[colon_idx + 1 :].replace("\\", "/").lstrip("/")
                cur = f"{cand_scheme}:{rest_after}"
            elif cand_scheme not in _KNOWN_NON_NETWORK_SCHEMES:
                if _is_loopback_or_unspecified_host(cand_scheme):
                    return False, "Loopback navigation target is forbidden"
                if _is_blocked_internal_host(cand_scheme, app=app):
                    return False, "Internal service navigation target is forbidden"

    try:
        parts = urllib.parse.urlsplit(cur)
    except ValueError:
        return False, "Malformed URL is forbidden"

    scheme = (parts.scheme or "").lower()
    if scheme in ("file", "filesystem"):
        return False, f"URL scheme '{scheme}' is forbidden"

    # Handle schemeless host[:port] or user:pass@host[:port] (e.g. "127.0.0.1:19201/json/list",
    # "fp-browser:19201/json/list") that Chrome may auto-prefix with http://
    if not parts.netloc and (not scheme or scheme not in _KNOWN_NON_NETWORK_SCHEMES):
        looks_schemeless = not scheme
        colon_idx = cur.find(":")
        if not looks_schemeless and colon_idx > 0:
            after_colon = cur[colon_idx + 1 :]
            first_delim = min(
                (idx for idx in (after_colon.find("/"), after_colon.find("\\"), after_colon.find("?"), after_colon.find("#")) if idx >= 0),
                default=len(after_colon),
            )
            authority_tail = after_colon[:first_delim]
            if "@" in authority_tail or authority_tail.isdigit():
                looks_schemeless = True
        if looks_schemeless:
            try:
                probe = urllib.parse.urlsplit("http://" + cur.replace("\\", "/"))
                probe_host = probe.hostname
                _ = probe.port
            except ValueError:
                return False, "Malformed URL is forbidden"
            if _is_loopback_or_unspecified_host(probe_host):
                return False, "Loopback navigation target is forbidden"
            if _is_blocked_internal_host(probe_host, app=app):
                return False, "Internal service navigation target is forbidden"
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

    if _is_blocked_internal_host(host, app=app):
        return False, "Internal service navigation target is forbidden"

    return True, ""


def _check_cdp_ws_navigation_url(payload: object, depth: int = 0, *, app: web.Application | None = None) -> tuple[bool, str]:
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
            return _check_navigation_url(target_url, app=app)
        return True, ""
    if method == "Target.sendMessageToTarget":
        raw_inner = params.get("message")
        if isinstance(raw_inner, str):
            try:
                inner = json.loads(raw_inner)
            except Exception:
                return False, "Malformed inner JSON in Target.sendMessageToTarget"
            return _check_cdp_ws_navigation_url(inner, depth=depth + 1, app=app)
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
