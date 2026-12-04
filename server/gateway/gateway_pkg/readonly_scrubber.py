"""Read-only CDP WebSocket allowlist enforcement, inflight ID tracking, and DOM/DOMSnapshot scrubbing."""

from __future__ import annotations

from collections import OrderedDict
import json

from . import config as cfg


def _check_readonly_cdp_payload(payload: object, depth: int = 0) -> tuple[bool, str]:
    if depth > cfg._MAX_TARGET_MSG_DEPTH:
        return False, "Maximum Target.sendMessageToTarget nesting depth exceeded in readonly lease"
    if not isinstance(payload, dict):
        return False, "Invalid JSON-RPC message in readonly lease"
    method = str(payload.get("method") or "")
    raw_params = payload.get("params")
    if raw_params is not None and not isinstance(raw_params, dict):
        return False, "Invalid CDP params in readonly lease"
    params = raw_params if isinstance(raw_params, dict) else {}
    if method == "Target.setAutoAttach":
        if params.get("waitForDebuggerOnStart"):
            return False, "Target.setAutoAttach(waitForDebuggerOnStart=true) is forbidden in readonly lease"
        return True, ""
    if method in ("DOM.getDocument", "DOM.describeNode"):
        if params.get("pierce"):
            return False, f"{method}(pierce=true) is forbidden in readonly lease"
        return True, ""
    if method == "DOM.getNodeForLocation":
        if params.get("includeUserAgentShadowDOM"):
            return False, "DOM.getNodeForLocation(includeUserAgentShadowDOM=true) is forbidden in readonly lease"
        return True, ""
    if method == "Target.sendMessageToTarget":
        raw_inner = params.get("message")
        if not isinstance(raw_inner, str):
            return False, "Invalid Target.sendMessageToTarget payload"
        try:
            inner = json.loads(raw_inner)
        except Exception:
            return False, "Malformed inner JSON in Target.sendMessageToTarget"
        return _check_readonly_cdp_payload(inner, depth=depth + 1)
    if method not in cfg.READONLY_WS_ALLOWED_METHODS:
        return False, f"Method '{method}' is forbidden in readonly lease"
    return True, ""


def _extract_readonly_inflight_keys(
    payload: object,
    default_sid: str = "",
    depth: int = 0,
) -> tuple[bool, list[tuple[str, int | str]], str]:
    if depth > cfg._MAX_TARGET_MSG_DEPTH:
        return False, [], "Maximum Target.sendMessageToTarget nesting depth exceeded"
    if not isinstance(payload, dict):
        return False, [], "Invalid JSON-RPC message in readonly lease"
    keys: list[tuple[str, int | str]] = []
    sid = str(payload.get("sessionId") or default_sid or "")
    ns_sid = sid if depth == 0 else f"msg:{depth}:{sid}"
    if "id" in payload and payload["id"] is not None:
        req_id = payload["id"]
        if not isinstance(req_id, (int, str)) or isinstance(req_id, bool):
            return False, [], "Invalid JSON-RPC request id in readonly lease"
        keys.append((ns_sid, req_id))
    method = str(payload.get("method") or "")
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
    if method == "Target.sendMessageToTarget":
        raw_inner = params.get("message")
        if not isinstance(raw_inner, str):
            return False, [], "Invalid Target.sendMessageToTarget payload"
        try:
            inner = json.loads(raw_inner)
        except Exception:
            return False, [], "Malformed inner JSON in Target.sendMessageToTarget"
        inner_sid = str(params.get("sessionId") or params.get("targetId") or sid or "")
        ok_in, inner_keys, err_in = _extract_readonly_inflight_keys(
            inner,
            default_sid=inner_sid,
            depth=depth + 1,
        )
        if not ok_in:
            return False, [], err_in
        keys.extend(inner_keys)
    return True, keys, ""


def _pop_fastpath_inflight_ids(raw_str: str, inflight_ids: OrderedDict[tuple[str, int | str], float]) -> None:
    if not inflight_ids:
        return
    if len(raw_str) <= 1024:
        window = raw_str
    else:
        window = raw_str[:512] + " " + raw_str[-512:]
    if '"result"' not in window and '"error"' not in window:
        return
    id_matches = cfg._READONLY_FAST_ID_RE.findall(window)
    if not id_matches:
        return
    sid_candidates: list[str] = [""]
    for raw_sid in cfg._READONLY_FAST_SID_RE.findall(window):
        try:
            decoded_sid = json.loads(f'"{raw_sid}"')
        except Exception:
            decoded_sid = raw_sid
        if decoded_sid not in sid_candidates:
            sid_candidates.append(decoded_sid)
    for raw_id in id_matches:
        try:
            parsed_id: int | str = json.loads(raw_id)
        except Exception:
            continue
        if isinstance(parsed_id, bool) or not isinstance(parsed_id, (int, str)):
            continue
        for sid_cand in sid_candidates:
            key = (sid_cand, parsed_id)
            if key in inflight_ids:
                inflight_ids.pop(key, None)


def _scrub_dom_snapshot_result(result: dict) -> bool:
    docs = result.get("documents")
    strings = result.get("strings")
    if not isinstance(docs, list) or not isinstance(strings, list):
        return False

    str_len = len(strings)
    empty_idx = -1
    for idx, val in enumerate(strings):
        if val == "":
            empty_idx = idx
            break

    def _get_str(idx: object) -> str:
        if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < str_len:
            val = strings[idx]
            if isinstance(val, str):
                return val
        return ""

    def _ensure_empty_idx() -> int:
        nonlocal empty_idx, str_len
        if empty_idx == -1:
            empty_idx = len(strings)
            strings.append("")
            str_len = len(strings)
        return empty_idx

    replaced_str_indices: set[int] = set()
    changed = False

    for doc in docs:
        if not isinstance(doc, dict):
            continue
        nodes = doc.get("nodes")
        if not isinstance(nodes, dict):
            continue
        node_names = nodes.get("nodeName")
        attrs_list = nodes.get("attributes")
        if not isinstance(node_names, list):
            continue

        sensitive_nodes: set[int] = set()
        for i, name_idx in enumerate(node_names):
            if _get_str(name_idx).lower() != "input":
                continue
            attrs = attrs_list[i] if (isinstance(attrs_list, list) and i < len(attrs_list)) else None
            if not isinstance(attrs, list):
                continue
            is_sensitive = False
            for j in range(0, len(attrs) - 1, 2):
                if _get_str(attrs[j]).lower() == "type":
                    t_val = _get_str(attrs[j + 1]).strip().lower()
                    if t_val in ("password", "hidden"):
                        is_sensitive = True
                        break
            if not is_sensitive:
                continue
            sensitive_nodes.add(i)
            for j in range(0, len(attrs) - 1, 2):
                if _get_str(attrs[j]).lower() == "value":
                    old_idx = attrs[j + 1]
                    if isinstance(old_idx, int) and not isinstance(old_idx, bool) and 0 <= old_idx < str_len:
                        e_idx = _ensure_empty_idx()
                        if old_idx != e_idx:
                            replaced_str_indices.add(old_idx)
                            attrs[j + 1] = e_idx
                            changed = True

        if not sensitive_nodes:
            continue

        # Also catch any UA shadow descendants of sensitive <input> via parentIndex
        sensitive_tree = set(sensitive_nodes)
        parent_indices = nodes.get("parentIndex")
        if isinstance(parent_indices, list):
            for i in range(len(parent_indices)):
                if i in sensitive_tree:
                    continue
                cur = parent_indices[i]
                steps = 0
                while isinstance(cur, int) and not isinstance(cur, bool) and 0 <= cur < len(parent_indices) and steps < 64:
                    if cur in sensitive_tree:
                        sensitive_tree.add(i)
                        break
                    nxt = parent_indices[cur]
                    if nxt == cur:
                        break
                    cur = nxt
                    steps += 1

        node_values = nodes.get("nodeValue")
        if isinstance(node_values, list):
            for ni in sensitive_tree:
                if ni < len(node_values):
                    old_idx = node_values[ni]
                    if isinstance(old_idx, int) and not isinstance(old_idx, bool) and 0 <= old_idx < str_len:
                        e_idx = _ensure_empty_idx()
                        if old_idx != e_idx:
                            replaced_str_indices.add(old_idx)
                            node_values[ni] = e_idx
                            changed = True

        for rare_field in ("inputValue", "textValue"):
            rare = nodes.get(rare_field)
            if not isinstance(rare, dict):
                continue
            r_indices = rare.get("index")
            r_values = rare.get("value")
            if not isinstance(r_indices, list) or not isinstance(r_values, list):
                continue
            for k in range(min(len(r_indices), len(r_values))):
                if r_indices[k] in sensitive_tree:
                    old_idx = r_values[k]
                    if isinstance(old_idx, int) and not isinstance(old_idx, bool) and 0 <= old_idx < str_len:
                        e_idx = _ensure_empty_idx()
                        if old_idx != e_idx:
                            replaced_str_indices.add(old_idx)
                            r_values[k] = e_idx
                            changed = True

        layout = doc.get("layout")
        if isinstance(layout, dict):
            l_nodes = layout.get("nodeIndex")
            l_text = layout.get("text")
            if isinstance(l_nodes, list) and isinstance(l_text, list):
                for k in range(min(len(l_nodes), len(l_text))):
                    if l_nodes[k] in sensitive_tree:
                        old_idx = l_text[k]
                        if isinstance(old_idx, int) and not isinstance(old_idx, bool) and 0 <= old_idx < str_len:
                            e_idx = _ensure_empty_idx()
                            if old_idx != e_idx:
                                replaced_str_indices.add(old_idx)
                                l_text[k] = e_idx
                                changed = True

    if replaced_str_indices:
        # Single O(N+S) pass scanning ONLY valid StringIndex fields (never backendNodeId/bounds)
        still_referenced: set[int] = set()

        def _mark(val: object) -> None:
            if isinstance(val, int) and not isinstance(val, bool) and val in replaced_str_indices:
                still_referenced.add(val)

        for doc in docs:
            if not isinstance(doc, dict):
                continue
            for doc_field in (
                "documentURL",
                "title",
                "baseURL",
                "contentLanguage",
                "encodingName",
                "publicId",
                "systemId",
                "frameId",
            ):
                _mark(doc.get(doc_field))

            nodes = doc.get("nodes")
            if isinstance(nodes, dict):
                for list_field in ("nodeName", "nodeValue"):
                    arr = nodes.get(list_field)
                    if isinstance(arr, list):
                        for item in arr:
                            _mark(item)
                attrs_list = nodes.get("attributes")
                if isinstance(attrs_list, list):
                    for attrs in attrs_list:
                        if isinstance(attrs, list):
                            for item in attrs:
                                _mark(item)
                for rare_field in (
                    "inputValue",
                    "textValue",
                    "currentSourceURL",
                    "originURL",
                    "shadowRootType",
                    "pseudoType",
                    "pseudoIdentifier",
                ):
                    rare = nodes.get(rare_field)
                    if isinstance(rare, dict):
                        vals = rare.get("value")
                        if isinstance(vals, list):
                            for item in vals:
                                _mark(item)

            layout = doc.get("layout")
            if isinstance(layout, dict):
                l_styles = layout.get("styles")
                if isinstance(l_styles, list):
                    for style_row in l_styles:
                        if isinstance(style_row, list):
                            for item in style_row:
                                _mark(item)
                for layout_list_field in ("text", "blendedBackgroundColors"):
                    arr = layout.get(layout_list_field)
                    if isinstance(arr, list):
                        for item in arr:
                            _mark(item)

        for old_idx in replaced_str_indices:
            if old_idx not in still_referenced and 0 <= old_idx < len(strings):
                if strings[old_idx] != "":
                    strings[old_idx] = ""
                    changed = True

    return changed


def _scrub_dom_node(
    node: dict,
    sid: str,
    sensitive_nodes: set[tuple[str, int]],
    depth: int = 0,
) -> bool:
    if not isinstance(node, dict) or depth > 256:
        return False
    changed = False
    nname = str(node.get("nodeName") or node.get("localName") or "").lower()
    nid = node.get("nodeId")
    nid_is_int = isinstance(nid, int) and not isinstance(nid, bool)

    if nname == "input" or (nid_is_int and (sid, nid) in sensitive_nodes):
        attrs = node.get("attributes")
        is_sensitive = nid_is_int and (sid, nid) in sensitive_nodes
        if nname == "input" and isinstance(attrs, list):
            for j in range(0, len(attrs) - 1, 2):
                if isinstance(attrs[j], str) and attrs[j].lower() == "type":
                    t_val = str(attrs[j + 1] or "").strip().lower()
                    if t_val in ("password", "hidden"):
                        is_sensitive = True
                        break
        if is_sensitive:
            if nid_is_int and len(sensitive_nodes) < cfg._READONLY_MAX_SENSITIVE_NODES:
                sensitive_nodes.add((sid, nid))
            if isinstance(attrs, list):
                for j in range(0, len(attrs) - 1, 2):
                    if isinstance(attrs[j], str) and attrs[j].lower() == "value":
                        if attrs[j + 1] != "":
                            attrs[j + 1] = ""
                            changed = True
            if "shadowRoots" in node:
                node.pop("shadowRoots", None)
                changed = True
            if isinstance(node.get("nodeValue"), str) and node["nodeValue"] != "":
                node["nodeValue"] = ""
                changed = True

    for single_key in ("contentDocument", "templateContent", "importedDocument"):
        child = node.get(single_key)
        if isinstance(child, dict):
            if _scrub_dom_node(child, sid, sensitive_nodes, depth + 1):
                changed = True

    for list_key in ("children", "shadowRoots", "pseudoElements"):
        items = node.get(list_key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    if _scrub_dom_node(item, sid, sensitive_nodes, depth + 1):
                        changed = True

    return changed


def _scrub_readonly_message(
    data: dict,
    sensitive_nodes: set[tuple[str, int]],
    completed_ids: list[tuple[str, int | str]],
    *,
    outer_sid: str = "",
    depth: int = 0,
) -> bool:
    if not isinstance(data, dict) or depth > cfg._MAX_TARGET_MSG_DEPTH:
        return False

    sid = str(data.get("sessionId") or outer_sid or "")
    ns_sid = sid if depth == 0 else f"msg:{depth}:{sid}"
    req_id = data.get("id")
    if (
        isinstance(req_id, (int, str))
        and not isinstance(req_id, bool)
        and ("result" in data or "error" in data)
    ):
        completed_ids.append((ns_sid, req_id))
        if depth > 0:
            completed_ids.append((sid, req_id))

    changed = False
    method = data.get("method")
    params = data.get("params")

    if method == "Target.receivedMessageFromTarget" and isinstance(params, dict):
        raw_inner = params.get("message")
        if isinstance(raw_inner, str):
            if depth >= cfg._MAX_TARGET_MSG_DEPTH:
                params["message"] = "{}"
                return True
            inner_sid = str(params.get("sessionId") or params.get("targetId") or sid or "")
            try:
                inner_obj = json.loads(raw_inner)
            except Exception:
                inner_obj = None
            if isinstance(inner_obj, dict):
                before_len = len(completed_ids)
                inner_changed = _scrub_readonly_message(
                    inner_obj,
                    sensitive_nodes,
                    completed_ids,
                    outer_sid=inner_sid,
                    depth=depth + 1,
                )
                # Also pop by targetId if both sessionId and targetId were present
                alt_tid = str(params.get("targetId") or "")
                if alt_tid and alt_tid != inner_sid and len(completed_ids) > before_len:
                    inner_id = inner_obj.get("id")
                    if isinstance(inner_id, (int, str)) and not isinstance(inner_id, bool):
                        completed_ids.append((f"msg:{depth + 1}:{alt_tid}", inner_id))
                if inner_changed:
                    params["message"] = json.dumps(inner_obj, ensure_ascii=False, separators=(",", ":"))
                    changed = True

    if method == "DOM.attributeModified" and isinstance(params, dict):
        attr_name = str(params.get("name") or "").lower()
        nid = params.get("nodeId")
        nid_is_int = isinstance(nid, int) and not isinstance(nid, bool)
        if attr_name == "type":
            t_val = str(params.get("value") or "").strip().lower()
            if nid_is_int:
                if t_val in ("password", "hidden"):
                    if len(sensitive_nodes) < cfg._READONLY_MAX_SENSITIVE_NODES:
                        sensitive_nodes.add((sid, nid))
                else:
                    sensitive_nodes.discard((sid, nid))
        elif attr_name == "value":
            if params.get("value") != "":
                params["value"] = ""
                changed = True

    result = data.get("result")
    if isinstance(result, dict):
        if "documents" in result and "strings" in result:
            if _scrub_dom_snapshot_result(result):
                changed = True
        if isinstance(result.get("root"), dict):
            if _scrub_dom_node(result["root"], sid, sensitive_nodes):
                changed = True
        if isinstance(result.get("node"), dict):
            if _scrub_dom_node(result["node"], sid, sensitive_nodes):
                changed = True
        if isinstance(result.get("nodes"), list):
            for item in result["nodes"]:
                if isinstance(item, dict):
                    if _scrub_dom_node(item, sid, sensitive_nodes):
                        changed = True

    if isinstance(params, dict):
        if isinstance(params.get("root"), dict):
            if _scrub_dom_node(params["root"], sid, sensitive_nodes):
                changed = True
        if isinstance(params.get("node"), dict):
            if _scrub_dom_node(params["node"], sid, sensitive_nodes):
                changed = True
        if isinstance(params.get("nodes"), list):
            for item in params["nodes"]:
                if isinstance(item, dict):
                    if _scrub_dom_node(item, sid, sensitive_nodes):
                        changed = True

    return changed


def _scrub_readonly_frame_sync(
    raw_str: str,
    sensitive_nodes: set[tuple[str, int]],
) -> tuple[str, list[tuple[str, int | str]]]:
    completed_ids: list[tuple[str, int | str]] = []
    try:
        data = json.loads(raw_str)
    except Exception:
        return raw_str, completed_ids
    if not isinstance(data, dict):
        return raw_str, completed_ids
    changed = _scrub_readonly_message(data, sensitive_nodes, completed_ids)
    if not changed:
        return raw_str, completed_ids
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")), completed_ids
