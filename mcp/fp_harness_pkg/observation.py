"""DOMSnapshot & Accessibility tree extraction, Blink occlusion culling, and passive compliance gate detection."""

from __future__ import annotations

import asyncio
import math
import re
from typing import Any, Awaitable, Callable

from . import cdp_session
from . import constants as const


async def capture_read_bundle(
    cdp: cdp_session.NativeCDPSession,
    sid: str,
    *,
    want_image: bool,
    load_profile_meta: Callable[[], Awaitable[dict[str, Any] | None]] | None = None,
) -> list[Any]:
    """Collect fresh read-only CDP data and optional HTTP metadata together."""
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

    if load_profile_meta is not None:
        coros.append(load_profile_meta())
    tasks = [asyncio.create_task(coro) for coro in coros]
    try:
        results = await asyncio.gather(*tasks)
    except BaseException:
        # Don't let an orphaned read mutate session metadata after this
        # attempt exits and a later attempt takes the workspace lock.
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    return results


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
            if prev is None or (role in const.INTERACTIVE_AX_ROLES and prev["role"] not in const.INTERACTIVE_AX_ROLES):
                by_backend[bnid] = {
                    "role": role,
                    "name": name,
                    "value": val,
                    "states": states,
                    "disabled": disabled,
                }
    return by_backend, text_samples


def root_scroll_offset(metrics: dict[str, Any]) -> tuple[int | float, int | float] | None:
    """Read the top-level layout viewport origin in CSS px, or report unknown."""
    layout = metrics.get("cssLayoutViewport")
    if not isinstance(layout, dict):
        return None
    x, y = layout.get("pageX"), layout.get("pageY")
    if any(type(n) not in (int, float) or (type(n) is float and not math.isfinite(n)) for n in (x, y)):
        return None
    return x, y


def keyboard_focus_ref(
    ax_by_backend: dict[int, dict[str, Any]], refs: list[const.InteractiveRef]
) -> str | None:
    """Return a fresh published ref only when the AX evidence is unambiguous."""
    focused_nodes = [
        bnid for bnid, info in ax_by_backend.items()
        if info["role"] not in ("rootwebarea", "webarea") and "focused" in info["states"]
    ]
    if len(focused_nodes) != 1:
        return None
    return next(
        (f"@e{r.index}" for r in refs
         if r.backend_node_id == focused_nodes[0] and not r.in_subframe),
        None,
    )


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
) -> tuple[list[const.InteractiveRef], dict[int, int], int]:
    """Extract visible interactive elements from DOMSnapshot + AXTree."""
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
    if dpr > 0.0 and abs(snap_scale - 1.0) > 0.02 and abs(snap_scale - dpr) / max(dpr, 1e-6) <= 0.02:
        snap_scale = float(dpr)

    for doc_idx, doc in enumerate(docs):
        if not isinstance(doc, dict):
            continue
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

            ix1 = max(clip_x1, vx)
            iy1 = max(clip_y1, vy)
            ix2 = min(clip_x2, vx + bw)
            iy2 = min(clip_y2, vy + bh)
            iw = ix2 - ix1
            ih = iy2 - iy1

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
            eff_role = ax_role if ax_role in const.INTERACTIVE_AX_ROLES else (dom_role if dom_role in const.INTERACTIVE_AX_ROLES else "")
            if ax_role == "region" and "data-fp-scroll-panel" in attr_map and "tabindex" in attr_map:
                eff_role = "region"

            is_interactive = (
                bool(eff_role)
                or tag in const.INTERACTIVE_HTML_TAGS
                or cursor == "pointer"
                or n_idx in clickable_set
                or "onclick" in attr_map
                or attr_map.get("contenteditable", "").lower() in ("true", "plaintext-only", "")
                and "contenteditable" in attr_map
            )
            if not is_interactive:
                continue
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

    filtered.sort(key=lambda x: (int(round(x["bbox"][1] / 12.0)), x["bbox"][0]))

    refs: list[const.InteractiveRef] = []
    for idx, it in enumerate(filtered, start=1):
        refs.append(
            const.InteractiveRef(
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
    cdp: cdp_session.NativeCDPSession,
    refs: list[const.InteractiveRef],
    parent_map: dict[int, int],
    *,
    max_candidates: int = 80,
    page_scroll_x: float = 0.0,
    page_scroll_y: float = 0.0,
) -> list[const.InteractiveRef]:
    """Zero-JS C++ Blink hit-test occlusion culling via DOM.getNodeForLocation."""
    if not refs:
        return []
    subset = refs[: max_candidates + 25]

    async def _probe(r: const.InteractiveRef) -> bool:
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
    kept: list[const.InteractiveRef] = []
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
    refs: list[const.InteractiveRef],
) -> tuple[str, str]:
    """Passive read-only compliance check. NEVER interacts with challenges; only surfaces status in HUD."""
    u_low = (url or "").lower()
    t_low = (title or "").lower()
    joined = " | ".join(ax_texts[:80]).lower()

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

    if any(kw in joined for kw in ("session expired", "your session has expired", "登录已过期", "登录状态已失效")):
        return "handoff_required", "login_expired"

    return "clear", ""


def build_action_receipt(cdp: cdp_session.NativeCDPSession, ax_texts: list[str],
                         raw_refs: list[const.InteractiveRef], total_dom_nodes: int
                         ) -> tuple[str, None, dict]:
    # Keep the same live policy inputs, but don't build or publish a
    # coordinate table. A later interaction needing refs must observe.
    gate, reason = detect_passive_compliance_gate(
        cdp.active_url, cdp.active_title, ax_texts, raw_refs
    )
    cdp.last_compliance_gate = gate
    cdp.last_compliance_reason = reason
    cdp.last_ax_texts = list(ax_texts[:160])
    cdp._last_compliance_url = cdp.active_url.split("#", 1)[0]
    cdp.ref_table = {}
    cdp._prev_signatures = set()
    cdp._prev_url_for_delta = ""
    label = f"{gate} (reason={reason})" if reason else gate
    status = f"[COMPLIANCE_GATE: {label}]"
    if gate == "handoff_required":
        status += (
            "\nHuman handoff required; stop and notify the user in chat. "
            "Only call fp_request_handoff if they choose to take over."
        )
    elif cdp.open_dialogs:
        status += "\nA dialog is open; observe before continuing."
    return status, None, {
        "url": cdp.active_url,
        "title": cdp.active_title,
        "total_dom_nodes": total_dom_nodes,
        "refs_count": 0,
        "compliance_gate": gate,
        "compliance_reason": reason,
        "observation_mode": "receipt",
    }
