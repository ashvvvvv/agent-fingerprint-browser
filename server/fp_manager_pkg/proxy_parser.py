"""Proxy URI parser, masking, and sing-box configuration builder."""

from __future__ import annotations

import base64
import ipaddress
import json
import re
import urllib.parse

ALLOWED_PROXY_SCHEMES = {
    "http",
    "https",
    "socks4",
    "socks4a",
    "socks5",
    "socks5h",
    "ss",
    "vless",
    "vmess",
    "trojan",
    "hysteria2",
    "hy2",
    "tuic",
}
ALWAYS_MASK_SCHEMES = {
    "ss",
    "vless",
    "vmess",
    "trojan",
    "hysteria2",
    "hy2",
    "tuic",
}
SS_SUPPORTED_METHODS = {
    "2022-blake3-aes-128-gcm": 16,
    "2022-blake3-aes-256-gcm": 32,
    "2022-blake3-chacha20-poly1305": 32,
    "aes-128-gcm": 0,
    "aes-192-gcm": 0,
    "aes-256-gcm": 0,
    "chacha20-ietf-poly1305": 0,
    "xchacha20-ietf-poly1305": 0,
    "none": 0,
    "aes-128-ctr": 0,
    "aes-192-ctr": 0,
    "aes-256-ctr": 0,
    "aes-128-cfb": 0,
    "aes-192-cfb": 0,
    "aes-256-cfb": 0,
    "rc4-md5": 0,
    "chacha20-ietf": 0,
    "xchacha20": 0,
}
SCHEME_PREFIX_RE = re.compile(r"\A([a-zA-Z][a-zA-Z0-9+.-]{0,15})://")


def _b64_decode_bytes(raw: str) -> bytes:
    s = (raw or "").strip()
    if not s:
        raise ValueError("Base64 内容为空")
    if "%" in s:
        s = urllib.parse.unquote(s)
    s = re.sub(r"\s+", "", s)
    s = s.replace("-", "+").replace("_", "/")
    s = s.rstrip("=")
    if not s or not re.fullmatch(r"[A-Za-z0-9+/]+", s):
        raise ValueError("无效的 Base64 编码")
    pad = (4 - (len(s) % 4)) % 4
    if pad == 3:
        raise ValueError("无效的 Base64 长度")
    return base64.b64decode((s + ("=" * pad)).encode("ascii"))


def _b64_decode_str(raw: str) -> str:
    return _b64_decode_bytes(raw).decode("utf-8")


def _parse_host_port(hostport: str, default_port: int | None = None) -> tuple[str, int]:
    hp = (hostport or "").strip().rstrip("/")
    if not hp:
        raise ValueError("代理主机名无效")
    host = ""
    port: int | None = None
    if hp.startswith("["):
        end = hp.find("]")
        if end == -1:
            raise ValueError("IPv6 地址缺少闭合括号")
        host = hp[1:end].strip()
        try:
            ipaddress.ip_address(host)
        except ValueError as exc:
            raise ValueError("括号内的 IP 地址格式无效") from exc
        rest = hp[end + 1 :].strip()
        if rest:
            if not rest.startswith(":") or not rest[1:].isdigit():
                raise ValueError("代理端口格式无效")
            port = int(rest[1:])
    else:
        if ":" in hp:
            h_part, p_part = hp.rsplit(":", 1)
            if ":" in h_part:
                raise ValueError("IPv6 地址必须使用方括号包裹，例如 [::1]:443")
            if not p_part.isdigit():
                raise ValueError("代理端口格式无效")
            host = h_part.strip()
            port = int(p_part)
        else:
            host = hp.strip()
        if ":" in host:
            raise ValueError("IPv6 地址必须使用方括号包裹，例如 [::1]:443")

    if not host or any(c in host for c in (" ", "\t", "\r", "\n", "/", "?", "#", "@")):
        raise ValueError("代理主机名无效")
    if port is None:
        if default_port is None:
            raise ValueError("缺少代理端口")
        port = default_port
    if not (1 <= port <= 65535):
        raise ValueError("代理端口超出范围")
    return host, port


def _parse_query_exact(qs: str) -> dict[str, list[str]]:
    """Parse URL query string without converting '+' to space."""
    out: dict[str, list[str]] = {}
    if not qs:
        return out
    for seg in qs.split("&"):
        if not seg:
            continue
        k_raw, eq, v_raw = seg.partition("=")
        k = urllib.parse.unquote(k_raw)
        v = urllib.parse.unquote(v_raw) if eq else ""
        out.setdefault(k, []).append(v)
    return out


def _qfirst(qmap: dict[str, list[str]], *keys: str, default: str = "") -> str:
    for k in keys:
        vals = qmap.get(k)
        if vals and vals[0] != "":
            return vals[0]
    return default


def _qbool(qmap: dict[str, list[str]], *keys: str, default: bool = False) -> bool:
    val = _qfirst(qmap, *keys, default="").strip().lower()
    if not val:
        return default
    return val in ("1", "true", "yes", "on")


def _build_tls_config(
    *,
    enabled: bool,
    host: str,
    sni: str = "",
    insecure: bool = False,
    alpn: str = "",
    fp: str = "",
    reality_pbk: str = "",
    reality_sid: str = "",
) -> dict | None:
    if not enabled and not reality_pbk:
        return None
    tls: dict = {"enabled": True}
    server_name = sni.strip()
    if not server_name:
        try:
            ipaddress.ip_address(host.strip("[]"))
        except ValueError:
            server_name = host
    if server_name:
        tls["server_name"] = server_name
    if insecure:
        tls["insecure"] = True
    if alpn.strip():
        alpn_list = [x.strip() for x in alpn.split(",") if x.strip()]
        if alpn_list:
            tls["alpn"] = alpn_list
    if reality_pbk.strip():
        use_fp = fp.strip() or "chrome"
        tls["utls"] = {"enabled": True, "fingerprint": use_fp}
        tls["reality"] = {
            "enabled": True,
            "public_key": reality_pbk.strip(),
            "short_id": reality_sid.strip(),
        }
    elif fp.strip():
        tls["utls"] = {"enabled": True, "fingerprint": fp.strip()}
    return tls


def _build_v2ray_transport(
    net: str,
    *,
    path: str = "",
    req_host: str = "",
    service_name: str = "",
    header_type: str = "",
) -> dict | None:
    t = (net or "tcp").strip().lower()
    if t in ("", "tcp", "raw", "none"):
        if header_type.strip().lower() == "http":
            tr: dict = {"type": "http"}
            if path.strip():
                tr["path"] = path.strip()
            if req_host.strip():
                tr["host"] = [x.strip() for x in req_host.split(",") if x.strip()]
            return tr
        return None
    if t in ("ws", "websocket"):
        ws_path = path.strip() or "/"
        early_data = 0
        if "?" in ws_path:
            base_path, _, raw_q = ws_path.partition("?")
            kept_segs: list[str] = []
            for seg in raw_q.split("&"):
                k_raw, eq, v_raw = seg.partition("=")
                if eq and urllib.parse.unquote(k_raw) == "ed":
                    v_unq = urllib.parse.unquote(v_raw)
                    if v_unq.isdigit():
                        early_data = int(v_unq)
                        continue
                kept_segs.append(seg)
            base_path = base_path or "/"
            ws_path = f"{base_path}?{'&'.join(kept_segs)}" if kept_segs else base_path
        tr = {"type": "ws", "path": ws_path}
        if req_host.strip():
            tr["headers"] = {"Host": req_host.strip()}
        if early_data > 0:
            tr["max_early_data"] = early_data
            tr["early_data_header_name"] = "Sec-WebSocket-Protocol"
        return tr
    if t == "grpc":
        tr = {"type": "grpc"}
        sn = (service_name or path).strip().lstrip("/")
        if sn:
            tr["service_name"] = sn
        return tr
    if t in ("h2", "http"):
        tr = {"type": "http", "path": path.strip() or "/"}
        if req_host.strip():
            tr["host"] = [x.strip() for x in req_host.split(",") if x.strip()]
        return tr
    if t == "httpupgrade":
        tr = {"type": "httpupgrade", "path": path.strip() or "/"}
        if req_host.strip():
            tr["host"] = req_host.strip()
        return tr
    if t == "quic":
        return {"type": "quic"}
    raise ValueError(f"不支持的传输层类型 '{t}'")


def _validate_ss_method_and_key(method: str, password: str) -> tuple[str, str]:
    m = method.strip().lower()
    if m == "chacha20-poly1305":
        m = "chacha20-ietf-poly1305"
    if m not in SS_SUPPORTED_METHODS:
        raise ValueError(f"不支持的 Shadowsocks 加密方式 '{method}'")
    if m != "none" and not password:
        raise ValueError("Shadowsocks 密码不能为空")
    req_key_len = SS_SUPPORTED_METHODS[m]
    if req_key_len > 0:
        for part in password.split(":"):
            try:
                raw_k = base64.b64decode(part.strip(), validate=True)
            except Exception as exc:
                raise ValueError(f"Shadowsocks 2022 密钥必须为有效 Base64 ({m})") from exc
            if len(raw_k) != req_key_len:
                raise ValueError(f"Shadowsocks 2022 密钥长度错误: 需要 {req_key_len} 字节，实际 {len(raw_k)} 字节")
    return m, password


def _parse_shadowsocks(scheme: str, main_part: str) -> dict:
    auth_part, _, query_str = main_part.partition("?")
    auth_raw = auth_part.strip()
    qmap = _parse_query_exact(query_str)
    if "@" not in auth_raw:
        try:
            decoded = _b64_decode_str(auth_raw)
        except ValueError:
            if auth_raw.endswith("/"):
                decoded = _b64_decode_str(auth_raw.rstrip("/"))
            else:
                raise
        if "@" not in decoded or ":" not in decoded:
            raise ValueError("无效的 ss:// Base64 节点链接")
        userinfo, hostport = decoded.rsplit("@", 1)
        method_raw, password = userinfo.split(":", 1)
    else:
        auth_clean = auth_raw.rstrip("/")
        raw_userinfo, hostport = auth_clean.rsplit("@", 1)
        unquoted_u = urllib.parse.unquote(raw_userinfo)
        if ":" in unquoted_u:
            method_raw, password = unquoted_u.split(":", 1)
        else:
            decoded_u = _b64_decode_str(raw_userinfo)
            if ":" not in decoded_u:
                raise ValueError("ss:// 用户信息缺少加密方式与密码分隔符")
            method_raw, password = decoded_u.split(":", 1)

    host, port = _parse_host_port(hostport)
    method, password = _validate_ss_method_and_key(method_raw, password)
    outbound: dict = {
        "type": "shadowsocks",
        "tag": "proxy",
        "server": host,
        "server_port": port,
        "method": method,
        "password": password,
    }
    plugin_raw = _qfirst(qmap, "plugin")
    if plugin_raw:
        p_name, p_opts = plugin_raw.split(";", 1) if ";" in plugin_raw else (plugin_raw, "")
        p_name = p_name.strip()
        if p_name == "simple-obfs":
            p_name = "obfs-local"
        if p_name:
            outbound["plugin"] = p_name
            if p_opts:
                outbound["plugin_opts"] = p_opts
    if _qbool(qmap, "uot", "udp-over-tcp"):
        outbound["udp_over_tcp"] = True
    return {
        "scheme": scheme,
        "host": host,
        "port": port,
        "has_auth": True,
        "outbound": outbound,
    }


def _parse_vmess_json(scheme: str, decoded: str) -> dict:
    try:
        j = json.loads(decoded)
    except Exception as exc:
        raise ValueError("无效的 vmess:// JSON 配置") from exc
    if not isinstance(j, dict):
        raise ValueError("无效的 vmess:// JSON 对象")
    host_raw = str(j.get("add") or "").strip()
    port_raw = str(j.get("port") or "").strip()
    if not port_raw.isdigit():
        raise ValueError("vmess:// 端口无效")
    hp_expr = f"[{host_raw}]:{port_raw}" if (":" in host_raw and not host_raw.startswith("[")) else f"{host_raw}:{port_raw}"
    host, port = _parse_host_port(hp_expr)
    uuid = str(j.get("id") or "").strip()
    if not uuid:
        raise ValueError("vmess:// 缺少 UUID (id)")
    aid_raw = str(j.get("aid") if j.get("aid") is not None else (j.get("alterId") or "0")).strip()
    aid = int(aid_raw) if aid_raw.isdigit() else 0
    scy = str(j.get("scy") or j.get("security") or "auto").strip().lower() or "auto"
    net = str(j.get("net") or "tcp").strip().lower()
    header_type = str(j.get("type") or "none").strip().lower()
    req_host = str(j.get("host") or "").strip()
    path = str(j.get("path") or "").strip()
    service_name = str(j.get("serviceName") or "").strip()
    tls_val = str(j.get("tls") or "").strip().lower()
    tls_enabled = tls_val in ("tls", "1", "true", "yes")
    sni = str(j.get("sni") or req_host or "").strip()
    alpn_raw = j.get("alpn")
    if isinstance(alpn_raw, (list, tuple)):
        alpn = ",".join(str(x).strip() for x in alpn_raw if str(x).strip())
    else:
        alpn = str(alpn_raw or "").strip()
    fp = str(j.get("fp") or "").strip()
    insecure = str(j.get("allowInsecure") or j.get("insecure") or "").strip().lower() in ("1", "true", "yes")

    outbound: dict = {
        "type": "vmess",
        "tag": "proxy",
        "server": host,
        "server_port": port,
        "uuid": uuid,
        "security": scy,
        "alter_id": aid,
    }
    tls_cfg = _build_tls_config(enabled=tls_enabled, host=host, sni=sni, insecure=insecure, alpn=alpn, fp=fp)
    if tls_cfg:
        outbound["tls"] = tls_cfg
    tr_cfg = _build_v2ray_transport(net, path=path, req_host=req_host, service_name=service_name, header_type=header_type)
    if tr_cfg:
        outbound["transport"] = tr_cfg
    return {
        "scheme": scheme,
        "host": host,
        "port": port,
        "has_auth": True,
        "outbound": outbound,
    }


def _parse_vmess(scheme: str, main_part: str) -> dict:
    auth_part, _has_q, query_str = main_part.partition("?")
    auth_raw = auth_part.strip()
    qmap = _parse_query_exact(query_str)
    if "@" not in auth_raw:
        try:
            decoded = _b64_decode_str(auth_raw)
        except ValueError:
            if auth_raw.endswith("/"):
                decoded = _b64_decode_str(auth_raw.rstrip("/"))
            else:
                raise
        if decoded.lstrip().startswith("{"):
            return _parse_vmess_json(scheme, decoded)
        if "@" in decoded:
            auth_clean = decoded.strip().rstrip("/")
        else:
            raise ValueError("无效的 vmess:// 链接格式")
    else:
        auth_clean = auth_raw.rstrip("/")

    raw_userinfo, hostport = auth_clean.rsplit("@", 1)
    host, port = _parse_host_port(hostport)
    u_unq = urllib.parse.unquote(raw_userinfo)
    if ":" in u_unq:
        scy, uuid = u_unq.split(":", 1)
    else:
        uuid = u_unq
        scy = _qfirst(qmap, "encryption", "scy", "security_cipher", default="auto")
    if scy in ("none", "tls", "reality"):
        scy = "auto"
    uuid = uuid.strip()
    if not uuid:
        raise ValueError("vmess:// 缺少 UUID")
    aid_str = _qfirst(qmap, "alterId", "aid", default="0")
    aid = int(aid_str) if aid_str.isdigit() else 0
    net = _qfirst(qmap, "type", "net", "obfs", default="tcp").lower()
    if net == "websocket":
        net = "ws"
    req_host = _qfirst(qmap, "host", "obfsParam", default="")
    path = _qfirst(qmap, "path", default="")
    service_name = _qfirst(qmap, "serviceName", "service_name", default="")
    sec = _qfirst(qmap, "security", default="").lower()
    tls_enabled = (sec == "tls") or _qbool(qmap, "tls")
    sni = _qfirst(qmap, "sni", "peer", default=req_host)
    alpn = _qfirst(qmap, "alpn", default="")
    fp = _qfirst(qmap, "fp", default="")
    insecure = _qbool(qmap, "insecure", "allowInsecure", "allow_insecure", "skip-cert-verify")

    outbound: dict = {
        "type": "vmess",
        "tag": "proxy",
        "server": host,
        "server_port": port,
        "uuid": uuid,
        "security": scy or "auto",
        "alter_id": aid,
    }
    tls_cfg = _build_tls_config(enabled=tls_enabled, host=host, sni=sni, insecure=insecure, alpn=alpn, fp=fp)
    if tls_cfg:
        outbound["tls"] = tls_cfg
    tr_cfg = _build_v2ray_transport(net, path=path, req_host=req_host, service_name=service_name)
    if tr_cfg:
        outbound["transport"] = tr_cfg
    return {
        "scheme": scheme,
        "host": host,
        "port": port,
        "has_auth": True,
        "outbound": outbound,
    }


def _build_xray_vless_outbound(
    *,
    host: str,
    port: int,
    uuid: str,
    encryption: str,
    flow: str,
    net: str,
    header_type: str,
    req_host: str,
    path: str,
    service_name: str,
    mode: str,
    extra: str,
    sec: str,
    pbk: str,
    sid: str,
    spx: str,
    pqv: str,
    sni: str,
    alpn: str,
    fp: str,
    insecure: bool,
) -> dict:
    """Build an Xray-core VLESS outbound (used for Xray-only features like VLESS encryption or xhttp)."""
    user: dict = {
        "id": uuid,
        "encryption": encryption or "none",
    }
    if flow:
        user["flow"] = flow

    t = (net or "tcp").strip().lower()
    stream: dict = {}
    if t in ("", "tcp", "raw", "none"):
        stream["network"] = "tcp"
        if header_type.strip().lower() == "http":
            req_cfg: dict = {}
            if path.strip():
                req_cfg["path"] = [path.strip()]
            if req_host.strip():
                req_cfg["headers"] = {"Host": [x.strip() for x in req_host.split(",") if x.strip()]}
            tcp_hdr: dict = {"type": "http"}
            if req_cfg:
                tcp_hdr["request"] = req_cfg
            stream["tcpSettings"] = {"header": tcp_hdr}
    elif t in ("ws", "websocket"):
        stream["network"] = "ws"
        ws_cfg: dict = {"path": path.strip() or "/"}
        if req_host.strip():
            ws_cfg["host"] = req_host.strip()
        stream["wsSettings"] = ws_cfg
    elif t == "grpc":
        stream["network"] = "grpc"
        grpc_cfg: dict = {}
        sn = (service_name or path).strip().lstrip("/")
        if sn:
            grpc_cfg["serviceName"] = sn
        if mode.strip().lower() == "multi":
            grpc_cfg["multiMode"] = True
        stream["grpcSettings"] = grpc_cfg
    elif t == "httpupgrade":
        stream["network"] = "httpupgrade"
        hu_cfg: dict = {"path": path.strip() or "/"}
        if req_host.strip():
            hu_cfg["host"] = req_host.strip()
        stream["httpupgradeSettings"] = hu_cfg
    elif t in ("xhttp", "splithttp"):
        stream["network"] = "xhttp"
        xh_cfg: dict = {"path": path.strip() or "/"}
        if req_host.strip():
            xh_cfg["host"] = req_host.strip()
        if mode.strip():
            xh_cfg["mode"] = mode.strip()
        if extra.strip():
            try:
                extra_obj = json.loads(extra)
            except Exception as exc:
                raise ValueError("vless:// xhttp extra 参数不是有效 JSON") from exc
            if not isinstance(extra_obj, dict):
                raise ValueError("vless:// xhttp extra 参数必须为 JSON 对象")
            xh_cfg["extra"] = extra_obj
        stream["xhttpSettings"] = xh_cfg
    else:
        raise ValueError(f"Xray VLESS 不支持的传输层类型 '{t}'")

    server_name = sni.strip()
    if not server_name:
        try:
            ipaddress.ip_address(host.strip("[]"))
        except ValueError:
            server_name = host

    if sec == "reality" or pbk:
        stream["security"] = "reality"
        r_cfg: dict = {
            "publicKey": pbk,
            "shortId": sid,
            "fingerprint": fp.strip() or "chrome",
        }
        if server_name:
            r_cfg["serverName"] = server_name
        if spx:
            r_cfg["spiderX"] = spx
        if pqv:
            r_cfg["mldsa65Verify"] = pqv
        stream["realitySettings"] = r_cfg
    elif sec == "tls":
        stream["security"] = "tls"
        t_cfg: dict = {}
        if server_name:
            t_cfg["serverName"] = server_name
        if insecure:
            t_cfg["allowInsecure"] = True
        if alpn.strip():
            alpn_list = [x.strip() for x in alpn.split(",") if x.strip()]
            if alpn_list:
                t_cfg["alpn"] = alpn_list
        if fp.strip():
            t_cfg["fingerprint"] = fp.strip()
        stream["tlsSettings"] = t_cfg
    else:
        stream["security"] = "none"

    return {
        "tag": "proxy",
        "protocol": "vless",
        "settings": {
            "vnext": [
                {
                    "address": host,
                    "port": port,
                    "users": [user],
                }
            ]
        },
        "streamSettings": stream,
    }


def _parse_vless(scheme: str, main_part: str) -> dict:
    auth_part, _, query_str = main_part.partition("?")
    auth_clean = auth_part.strip().rstrip("/")
    if "@" not in auth_clean:
        raise ValueError("vless:// 缺少 UUID@host:port")
    raw_userinfo, hostport = auth_clean.rsplit("@", 1)
    uuid = urllib.parse.unquote(raw_userinfo).strip()
    if not uuid:
        raise ValueError("vless:// UUID 不能为空")
    host, port = _parse_host_port(hostport, default_port=443)
    qmap = _parse_query_exact(query_str)

    encryption = _qfirst(qmap, "encryption", default="none").strip() or "none"
    flow = _qfirst(qmap, "flow").strip()
    net = _qfirst(qmap, "type", "net", default="tcp")
    header_type = _qfirst(qmap, "headerType", default="")
    req_host = _qfirst(qmap, "host", default="")
    path = _qfirst(qmap, "path", default="")
    service_name = _qfirst(qmap, "serviceName", "service_name", default="")
    mode = _qfirst(qmap, "mode", default="")
    extra = _qfirst(qmap, "extra", default="")
    sec = _qfirst(qmap, "security", default="none").strip().lower()
    pbk = _qfirst(qmap, "pbk", "publicKey", default="").strip()
    sid = _qfirst(qmap, "sid", "shortId", default="").strip()
    spx = _qfirst(qmap, "spx", "spiderX", default="").strip()
    pqv = _qfirst(qmap, "pqv", "mldsa65Verify", default="").strip()
    if sec == "reality" and not pbk:
        raise ValueError("vless:// Reality 模式缺少 pbk 公钥参数")
    tls_enabled = sec in ("tls", "reality") or bool(pbk)
    sni = _qfirst(qmap, "sni", "peer", "servername", default=req_host)
    alpn = _qfirst(qmap, "alpn", default="")
    fp = _qfirst(qmap, "fp", default="")
    insecure = _qbool(qmap, "insecure", "allowInsecure", "allow_insecure", "skip-cert-verify")

    xray_only = (encryption.lower() != "none") or (net.strip().lower() in ("xhttp", "splithttp")) or bool(pqv)
    is_reality = (sec == "reality") or bool(pbk)
    if xray_only or is_reality:
        xray_outbound = _build_xray_vless_outbound(
            host=host,
            port=port,
            uuid=uuid,
            encryption=encryption,
            flow=flow,
            net=net,
            header_type=header_type,
            req_host=req_host,
            path=path,
            service_name=service_name,
            mode=mode,
            extra=extra,
            sec=sec,
            pbk=pbk,
            sid=sid,
            spx=spx,
            pqv=pqv,
            sni=sni,
            alpn=alpn,
            fp=fp,
            insecure=insecure,
        )
        compat_outbound: dict | None = None
        if not xray_only:
            compat_outbound = {
                "type": "vless",
                "tag": "proxy",
                "server": host,
                "server_port": port,
                "uuid": uuid,
                "packet_encoding": _qfirst(qmap, "packetEncoding", "packet_encoding", default="xudp") or "xudp",
            }
            if flow:
                compat_outbound["flow"] = flow
            tls_cfg = _build_tls_config(
                enabled=tls_enabled,
                host=host,
                sni=sni,
                insecure=insecure,
                alpn=alpn,
                fp=fp,
                reality_pbk=pbk if is_reality else "",
                reality_sid=sid,
            )
            if tls_cfg:
                compat_outbound["tls"] = tls_cfg
            tr_cfg = _build_v2ray_transport(net, path=path, req_host=req_host, service_name=service_name, header_type=header_type)
            if tr_cfg:
                compat_outbound["transport"] = tr_cfg
        return {
            "scheme": scheme,
            "host": host,
            "port": port,
            "has_auth": True,
            "relay_engine": "xray",
            "outbound": compat_outbound,
            "xray_outbound": xray_outbound,
        }

    outbound: dict = {
        "type": "vless",
        "tag": "proxy",
        "server": host,
        "server_port": port,
        "uuid": uuid,
        "packet_encoding": _qfirst(qmap, "packetEncoding", "packet_encoding", default="xudp") or "xudp",
    }
    if flow:
        outbound["flow"] = flow
    tls_cfg = _build_tls_config(
        enabled=tls_enabled,
        host=host,
        sni=sni,
        insecure=insecure,
        alpn=alpn,
        fp=fp,
        reality_pbk=pbk if (sec == "reality" or pbk) else "",
        reality_sid=sid,
    )
    if tls_cfg:
        outbound["tls"] = tls_cfg
    tr_cfg = _build_v2ray_transport(net, path=path, req_host=req_host, service_name=service_name, header_type=header_type)
    if tr_cfg:
        outbound["transport"] = tr_cfg
    return {
        "scheme": scheme,
        "host": host,
        "port": port,
        "has_auth": True,
        "relay_engine": "sing-box",
        "outbound": outbound,
    }


def _parse_trojan(scheme: str, main_part: str) -> dict:
    auth_part, _, query_str = main_part.partition("?")
    auth_clean = auth_part.strip().rstrip("/")
    if "@" not in auth_clean:
        raise ValueError("trojan:// 缺少 password@host:port")
    raw_userinfo, hostport = auth_clean.rsplit("@", 1)
    password = urllib.parse.unquote(raw_userinfo)
    if not password:
        raise ValueError("trojan:// 密码不能为空")
    host, port = _parse_host_port(hostport, default_port=443)
    qmap = _parse_query_exact(query_str)

    net = _qfirst(qmap, "type", "net", default="tcp")
    req_host = _qfirst(qmap, "host", default="")
    path = _qfirst(qmap, "path", default="")
    service_name = _qfirst(qmap, "serviceName", "service_name", default="")
    sec = _qfirst(qmap, "security", default="tls").strip().lower()
    pbk = _qfirst(qmap, "pbk", default="").strip()
    sid = _qfirst(qmap, "sid", default="").strip()
    tls_enabled = sec != "none"
    sni = _qfirst(qmap, "sni", "peer", default=req_host)
    alpn = _qfirst(qmap, "alpn", default="")
    fp = _qfirst(qmap, "fp", default="")
    insecure = _qbool(qmap, "insecure", "allowInsecure", "allow_insecure", "skip-cert-verify")

    outbound: dict = {
        "type": "trojan",
        "tag": "proxy",
        "server": host,
        "server_port": port,
        "password": password,
    }
    tls_cfg = _build_tls_config(
        enabled=tls_enabled,
        host=host,
        sni=sni,
        insecure=insecure,
        alpn=alpn,
        fp=fp,
        reality_pbk=pbk if sec == "reality" else "",
        reality_sid=sid,
    )
    if tls_cfg:
        outbound["tls"] = tls_cfg
    tr_cfg = _build_v2ray_transport(net, path=path, req_host=req_host, service_name=service_name)
    if tr_cfg:
        outbound["transport"] = tr_cfg
    return {
        "scheme": scheme,
        "host": host,
        "port": port,
        "has_auth": True,
        "outbound": outbound,
    }


def _parse_hysteria2(scheme: str, main_part: str) -> dict:
    auth_part, _, query_str = main_part.partition("?")
    auth_clean = auth_part.strip().rstrip("/")
    if "@" in auth_clean:
        raw_userinfo, hostport = auth_clean.rsplit("@", 1)
        password = urllib.parse.unquote(raw_userinfo)
    else:
        password = ""
        hostport = auth_clean
    host, port = _parse_host_port(hostport, default_port=443)
    qmap = _parse_query_exact(query_str)
    if not password:
        password = _qfirst(qmap, "auth", "password")
    if not password:
        raise ValueError(f"{scheme}:// 缺少认证密码")

    sni = _qfirst(qmap, "sni", "peer", default="")
    alpn = _qfirst(qmap, "alpn", default="")
    insecure = _qbool(qmap, "insecure", "allowInsecure", "allow_insecure", "skip-cert-verify")
    obfs_type = _qfirst(qmap, "obfs", default="").strip().lower()
    obfs_pw = _qfirst(qmap, "obfs-password", "obfs_password", default="")
    up_mbps = _qfirst(qmap, "upmbps", "up_mbps", default="")
    down_mbps = _qfirst(qmap, "downmbps", "down_mbps", default="")

    outbound: dict = {
        "type": "hysteria2",
        "tag": "proxy",
        "server": host,
        "server_port": port,
        "password": password,
        "tls": _build_tls_config(enabled=True, host=host, sni=sni, insecure=insecure, alpn=alpn),
    }
    if obfs_type == "salamander":
        outbound["obfs"] = {"type": "salamander", "password": obfs_pw}
    elif obfs_type and obfs_type != "none":
        raise ValueError(f"不支持的 Hysteria2 混淆类型 '{obfs_type}'")
    if up_mbps.isdigit() and int(up_mbps) > 0:
        outbound["up_mbps"] = int(up_mbps)
    if down_mbps.isdigit() and int(down_mbps) > 0:
        outbound["down_mbps"] = int(down_mbps)
    return {
        "scheme": scheme,
        "host": host,
        "port": port,
        "has_auth": True,
        "outbound": outbound,
    }


def _parse_tuic(scheme: str, main_part: str) -> dict:
    auth_part, _, query_str = main_part.partition("?")
    auth_clean = auth_part.strip().rstrip("/")
    if "@" not in auth_clean:
        raise ValueError("tuic:// 缺少 uuid:password@host:port")
    raw_userinfo, hostport = auth_clean.rsplit("@", 1)
    u_unq = urllib.parse.unquote(raw_userinfo)
    if ":" in u_unq:
        uuid, password = u_unq.split(":", 1)
    else:
        uuid, password = u_unq, ""
    if not uuid:
        raise ValueError("tuic:// UUID 不能为空")
    host, port = _parse_host_port(hostport, default_port=443)
    qmap = _parse_query_exact(query_str)
    if not password:
        password = _qfirst(qmap, "password", default="")

    sni = _qfirst(qmap, "sni", "peer", default="")
    alpn = _qfirst(qmap, "alpn", default="")
    insecure = _qbool(qmap, "insecure", "allowInsecure", "allow_insecure", "skip-cert-verify")
    cc = _qfirst(qmap, "congestion_control", "cc", default="bbr")
    udp_mode = _qfirst(qmap, "udp_relay_mode", default="native")

    outbound = {
        "type": "tuic",
        "tag": "proxy",
        "server": host,
        "server_port": port,
        "uuid": uuid,
        "password": password,
        "congestion_control": cc,
        "udp_relay_mode": udp_mode,
        "tls": _build_tls_config(enabled=True, host=host, sni=sni, insecure=insecure, alpn=alpn),
    }
    return {
        "scheme": scheme,
        "host": host,
        "port": port,
        "has_auth": True,
        "outbound": outbound,
    }


def _parse_http_or_socks(scheme: str, main_part: str) -> dict:
    auth_part, _, query_str = main_part.partition("?")
    auth_clean = auth_part.strip().rstrip("/")
    username: str | None = None
    password_opt: str | None = None
    if "@" in auth_clean:
        raw_userinfo, hostport = auth_clean.rsplit("@", 1)
        if ":" in raw_userinfo:
            u_raw, p_raw = raw_userinfo.split(":", 1)
            username = urllib.parse.unquote(u_raw)
            password_opt = urllib.parse.unquote(p_raw)
        else:
            username = urllib.parse.unquote(raw_userinfo)
    else:
        hostport = auth_clean

    def_port = 443 if scheme == "https" else (8080 if scheme == "http" else 1080)
    host, port = _parse_host_port(hostport, default_port=def_port)
    qmap = _parse_query_exact(query_str)
    has_auth = bool(username is not None or password_opt is not None)

    if scheme in ("socks4", "socks4a", "socks5", "socks5h"):
        ver = "4a" if scheme in ("socks4", "socks4a") else "5"
        outbound: dict = {
            "type": "socks",
            "tag": "proxy",
            "server": host,
            "server_port": port,
            "version": ver,
        }
        if username:
            outbound["username"] = username
        if ver == "5" and password_opt is not None:
            outbound["password"] = password_opt
    else:
        outbound = {
            "type": "http",
            "tag": "proxy",
            "server": host,
            "server_port": port,
        }
        if username is not None:
            outbound["username"] = username
        if password_opt is not None:
            outbound["password"] = password_opt
        if scheme == "https":
            sni = _qfirst(qmap, "sni", "peer", default="")
            insecure = _qbool(qmap, "insecure", "allowInsecure", "allow_insecure", "skip-cert-verify")
            outbound["tls"] = _build_tls_config(enabled=True, host=host, sni=sni, insecure=insecure)

    return {
        "scheme": scheme,
        "host": host,
        "port": port,
        "has_auth": has_auth,
        "outbound": outbound,
    }


def parse_proxy_url(proxy_url: str) -> dict:
    raw_url = (proxy_url or "").strip()
    if not raw_url:
        raise ValueError("代理地址不能为空")
    if "://***" in raw_url:
        raise ValueError("请输入完整的代理节点链接，不能提交脱敏占位符")
    m = SCHEME_PREFIX_RE.match(raw_url)
    if not m:
        raise ValueError("代理地址缺少协议前缀 (例如 ss://, vless://, socks5://)")
    scheme = m.group(1).lower()
    if scheme not in ALLOWED_PROXY_SCHEMES:
        raise ValueError(
            f"不支持的代理协议 '{scheme}'，支持 http / https / socks4 / socks5 / ss / vless / vmess / trojan / hy2 / tuic"
        )

    after_scheme = raw_url[m.end() :]
    main_part, _, _fragment = after_scheme.partition("#")
    if not main_part:
        raise ValueError("代理地址内容为空")

    if scheme == "ss":
        return _parse_shadowsocks(scheme, main_part)
    if scheme == "vmess":
        return _parse_vmess(scheme, main_part)
    if scheme == "vless":
        return _parse_vless(scheme, main_part)
    if scheme == "trojan":
        return _parse_trojan(scheme, main_part)
    if scheme in ("hysteria2", "hy2"):
        return _parse_hysteria2(scheme, main_part)
    if scheme == "tuic":
        return _parse_tuic(scheme, main_part)
    return _parse_http_or_socks(scheme, main_part)


def mask_proxy_url(proxy_url: str) -> str:
    raw = (proxy_url or "").strip()
    if not raw:
        return ""
    try:
        cfg = parse_proxy_url(raw)
        scheme = cfg["scheme"]
        host = cfg["host"]
        port = cfg["port"]
        host_fmt = f"[{host}]" if (":" in host and not host.startswith("[")) else host
        if scheme in ALWAYS_MASK_SCHEMES or cfg.get("has_auth"):
            return f"{scheme}://***@{host_fmt}:{port}"
        return f"{scheme}://{host_fmt}:{port}"
    except Exception:
        m = SCHEME_PREFIX_RE.match(raw)
        if m:
            return f"{m.group(1).lower()}://***"
        return "***"


def build_singbox_config(listen_port: int, proxy_url: str) -> dict:
    cfg = parse_proxy_url(proxy_url)
    if not isinstance(cfg.get("outbound"), dict):
        raise ValueError("该节点需要 Xray-core 引擎支持（如 VLESS encryption/xhttp），请使用 build_xray_config 或 build_relay_config")
    return {
        "log": {"level": "error"},
        "dns": {
            "servers": [
                {"type": "local", "tag": "dns-bootstrap"},
            ]
        },
        "inbounds": [
            {
                "type": "http",
                "tag": "http-in",
                "listen": "127.0.0.1",
                "listen_port": int(listen_port),
            }
        ],
        "outbounds": [
            cfg["outbound"],
        ],
        "route": {
            "final": "proxy",
            "default_domain_resolver": "dns-bootstrap",
        },
    }


def build_xray_config(listen_port: int, proxy_url: str) -> dict:
    cfg = parse_proxy_url(proxy_url)
    xray_out = cfg.get("xray_outbound")
    if not isinstance(xray_out, dict):
        raise ValueError(f"代理协议 '{cfg.get('scheme', '')}' 默认由 sing-box 处理，无需 Xray 配置")
    return {
        "log": {"loglevel": "error"},
        "inbounds": [
            {
                "tag": "http-in",
                "listen": "127.0.0.1",
                "port": int(listen_port),
                "protocol": "http",
                "settings": {},
            }
        ],
        "outbounds": [
            xray_out,
        ],
    }


def build_relay_config(listen_port: int, proxy_url: str) -> tuple[str, dict]:
    cfg = parse_proxy_url(proxy_url)
    engine = str(cfg.get("relay_engine") or "sing-box")
    if engine == "xray":
        return "xray", build_xray_config(listen_port, proxy_url)
    return "sing-box", build_singbox_config(listen_port, proxy_url)
