"""DOMSnapshot & Accessibility tree extraction and Blink occlusion culling."""

from __future__ import annotations

import asyncio
import base64
import io
import math
import re
from typing import Any, Awaitable, Callable

from PIL import Image

from . import cdp_session
from . import constants as const
from . import input_dispatch as inp
from . import som_renderer as som


SNAPSHOT_OPTIONS = {
    "computedStyles": ["display", "visibility", "opacity", "pointer-events", "cursor", "overflow-x", "overflow-y"],
    "includeDOMRects": True,
}


async def capture_read_bundle(
    cdp: cdp_session.NativeCDPSession,
    sid: str,
    *,
    want_image: bool,
    load_profile_meta: Callable[[], Awaitable[dict[str, Any] | None]] | None = None,
    timeout_scale: float = 1.0,
) -> list[Any]:
    """Collect fresh read-only CDP data and optional HTTP metadata together.

    `timeout_scale` < 1 shortens per-read timeouts for a fast first attempt so a
    stalled read fails quickly and the retry can run with full timeouts.
    """
    scale = max(0.25, float(timeout_scale))

    def _t(base: float) -> float:
        return max(2.5, base * scale)

    coros: list[Any] = [
        cdp.send("Page.getLayoutMetrics", session_id=sid, timeout=_t(10.0)),
        cdp.send("Accessibility.getFullAXTree", session_id=sid, timeout=_t(12.0)),
        cdp.send(
            "DOMSnapshot.captureSnapshot",
            SNAPSHOT_OPTIONS,
            session_id=sid,
            timeout=_t(12.0),
        ),
        cdp.refresh_tab_list(),
    ]
    if want_image:
        coros.append(
            cdp.send(
                "Page.captureScreenshot",
                {"format": "png", "captureBeyondViewport": False},
                session_id=sid,
                timeout=_t(15.0),
            )
        )

    if load_profile_meta is not None:
        coros.append(load_profile_meta())
    return await gather_reads(*coros)


async def refresh_blank_canvas(
    cdp: cdp_session.NativeCDPSession,
    sid: str,
    raw_png: bytes,
    raw_w: int,
    raw_h: int,
    crop_css: tuple[float, float, float, float],
    *,
    css_w: int,
    css_h: int,
    dpr: float,
    attempts: int = 2,
    delay: float = 0.6,
) -> tuple[bytes, int, int, str]:
    """Re-capture the screenshot briefly when a canvas crop is blank or a gray skeleton."""
    if not som.canvas_crop_unready(raw_png, crop_css, css_w, css_h, dpr):
        return raw_png, raw_w, raw_h, ""
    for i in range(max(1, int(attempts))):
        await asyncio.sleep(delay)
        try:
            shot = await cdp.send(
                "Page.captureScreenshot",
                {"format": "png", "captureBeyondViewport": False},
                session_id=sid,
                timeout=8.0,
            )
            data = shot.get("data") if isinstance(shot, dict) else None
            if not data:
                continue
            png = base64.b64decode(data)
            with Image.open(io.BytesIO(png)) as im:
                w, h = im.size
            if not som.canvas_crop_unready(png, crop_css, css_w, css_h, dpr):
                return png, w, h, f"recovered_after_{round((i + 1) * delay, 1):g}s"
            raw_png, raw_w, raw_h = png, w, h
        except Exception:
            continue
    return raw_png, raw_w, raw_h, f"still_blank_after_{round(attempts * delay, 1):g}s"


def format_ref_line(r: const.InteractiveRef, prefix: str = "") -> str:
    x, y, w, h = r.bbox_css
    lbl = f' "{r.name}"' if r.name else ""
    val = f' val="{r.value}"' if r.value else ""
    st = f" [{','.join(r.states)}]" if r.states else ""
    return f"{prefix}@e{r.index} [{r.role}]{lbl}{val}{st} ({int(round(x))},{int(round(y))} {int(round(w))}x{int(round(h))})"


_REF_ACTION_KINDS = ("drag_slider", "drag_to", "set_checked", "move_select", "activate_button", "scroll_panel", "menu_key")


def step_depends_on_page_coords_or_refs(step: dict[str, Any]) -> bool:
    kind = str(step.get("type") or step.get("action") or "").strip().lower()
    if kind in inp.MOUSE_CLICKS or kind in ("hover", "type", "fill", "scroll", *_REF_ACTION_KINDS):
        return True
    return any(k in step for k in ("ref", "mark", "x", "y"))


def url_without_hash(u: str) -> str:
    return (u or "").split("#", 1)[0]


async def gather_reads(*coros: Awaitable[Any]) -> list[Any]:
    """Cancel and drain sibling reads before releasing the workspace lock."""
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
    """Return (backendNodeId -> ax_info, visible_text_snippets)."""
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


def live_messages(ax_res: dict[str, Any]) -> list[str]:
    """Small readback of page statuses, even beyond the general AX summary limit."""
    nodes = ax_res.get("nodes") or []
    by_id = {n["nodeId"]: n for n in nodes if isinstance(n, dict) and n.get("nodeId")}
    messages = []
    for root in by_id.values():
        if root.get("ignored"):
            continue
        if ((root.get("role") or {}).get("value") not in ("status", "alert")
                and not any(p.get("name") == "live" and (p.get("value") or {}).get("value") in ("polite", "assertive")
                            for p in root.get("properties") or [] if isinstance(p, dict))):
            continue
        # Collect static text in document order. Do not copy form values or
        # an entire page wrapped in an aria-live container into the HUD.
        parts = []
        pending = [root]
        for _ in range(32):
            if not pending:
                break
            n = pending.pop()
            # Ignored structural nodes can still have exposed descendants.
            if (n.get("role") or {}).get("value") == "StaticText" and not n.get("ignored"):
                text = " ".join(str((n.get("name") or {}).get("value") or "").split())
                if text:
                    parts.append(text[:160])
            else:
                children = n.get("childIds") or []
                if len(children) + len(pending) > 32:
                    parts.clear()
                    break
                pending.extend(by_id[k] for k in reversed(children) if k in by_id)
        if parts and not pending:
            label = " ".join(str((root.get("name") or {}).get("value") or "").split())[:45]
            text = " ".join(parts)[:160]
            if label and not text.startswith(label):
                text = f"{label} {text}"[:160]
            if text not in messages:
                messages.append(text)
                if len(messages) == 5:
                    break
    return messages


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


def _panel_state(layout, row, strings, styles, scale):
    # Blink reports the current offset and total extent in scrollRects.
    # clientRects contains the border offset and the visible inner size.
    axes = [axis for axis in (0, 1) if len(styles) > 5 + axis
            and _s_get(strings, styles[5 + axis]) in ("auto", "scroll", "overlay")]
    if not axes:
        return []
    scrolls, clients = layout.get("scrollRects"), layout.get("clientRects")
    if not all(isinstance(rows, list) and row < len(rows) and isinstance(rows[row], list)
               and len(rows[row]) == 4 for rows in (scrolls, clients)):
        return []
    scroll, client = scrolls[row], clients[row]
    states = []
    for i in axes:
        pos, size, visible = scroll[i], scroll[i + 2], client[i + 2]
        if not all(type(v) in (int, float) and math.isfinite(v) for v in (pos, size, visible)):
            continue
        if visible > 0 and size > visible:
            states.append(f"scroll-{'xy'[i]}={round(pos / scale)}/{round((size - visible) / scale)}")
    return states


def _is_sortable_row(tag, attrs, cursor, parent_tag, parent_cursor):
    # Restrict unmarked drags to grabbable list rows. If the list container
    # itself has a grab cursor, the row may only be inheriting it; fail closed.
    return (tag == "LI" and parent_tag in ("OL", "UL") and cursor == "grab"
            and parent_cursor is not None and parent_cursor != "grab"
            and attrs.get("role", "listitem").lower() == "listitem"
            and attrs.get("aria-disabled", "").lower() != "true"
            and attrs.get("draggable", "").lower() != "true"
            and not {"disabled", "inert", "contenteditable", "data-fp-drag-source", "data-fp-drop-target"} & attrs.keys())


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
    canvas_out: list[dict[str, Any]] | None = None,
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
        cursor_by_node = {
            n_idx: _s_get(strings, l_styles[l_i][4]).lower()
            for l_i, n_idx in enumerate(l_node_indices)
            if isinstance(n_idx, int) and 0 <= n_idx < len(node_names)
            and l_i < len(l_styles) and isinstance(l_styles[l_i], list)
            and len(l_styles[l_i]) > 4
        }

        node_inline_text: dict[int, list[str]] = {}
        row_text: dict[int, list[str]] = {}
        # A row outside its scroll container may overlap a sibling panel in
        # document coordinates. Do not publish it or spend a hit test on it.
        panel_clips: dict[int, tuple[float, float, float, float]] = {}
        for l_i, n_idx in enumerate(l_node_indices):
            if not isinstance(n_idx, int) or n_idx < 0 or n_idx >= len(node_names):
                continue
            t_str = _s_get(strings, l_texts[l_i] if l_i < len(l_texts) else -1).strip()
            if t_str and n_idx < len(parent_indices):
                p_idx = parent_indices[n_idx]
                if isinstance(p_idx, int) and p_idx >= 0:
                    node_inline_text.setdefault(p_idx, []).append(t_str)
                    for _ in range(4):
                        if not isinstance(p_idx, int) or not 0 <= p_idx < len(node_names):
                            break
                        ancestor_tag = _s_get(strings, node_names[p_idx]).upper()
                        if ancestor_tag in ("BUTTON", "A", "INPUT", "SELECT", "TEXTAREA"):
                            break
                        if ancestor_tag == "LI":
                            parts = row_text.setdefault(p_idx, [])
                            if len(parts) < 4:
                                parts.append(t_str[:90])
                            break
                        p_idx = parent_indices[p_idx] if p_idx < len(parent_indices) else -1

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

            parent = parent_indices[n_idx] if n_idx < len(parent_indices) else -1
            limits = panel_clips.get(parent)
            if limits:
                panel_clips[n_idx] = limits
            x1, y1, x2, y2 = limits or (clip_x1, clip_y1, clip_x2, clip_y2)
            ix1, iy1 = max(x1, vx), max(y1, vy)
            ix2, iy2 = min(x2, vx + bw), min(y2, vy + bh)
            hints = _panel_state(layout, l_i, strings, styles_row, snap_scale)
            if hints and n_idx < len(node_names) and _s_get(strings, node_names[n_idx]).upper() not in ("HTML", "BODY", "#DOCUMENT"):
                panel_clips[n_idx] = (ix1, iy1, ix2, iy2)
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
            if tag == "CANVAS" and canvas_out is not None and len(canvas_out) < 8:
                canvas_out.append({
                    "x": round(vx, 1), "y": round(vy, 1), "w": round(bw, 1), "h": round(bh, 1),
                    "visible": [round(ix1, 1), round(iy1, 1), round(iw, 1), round(ih, 1)],
                    "in_subframe": doc_idx > 0,
                })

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
            if hints or (ax_role == "region" and "data-fp-scroll-panel" in attr_map and "tabindex" in attr_map):
                eff_role = eff_role or (ax_role if ax_role in ("group", "radiogroup", "list", "tree", "grid") else "region")
            if tag == "SUMMARY":
                eff_role = "button"
            sortable = False
            if not doc_idx:
                for marker, hint in (("data-fp-drag-source", "drag-source"), ("data-fp-drop-target", "drop-target"),
                                     ("data-fp-scroll-panel", "scroll_panel"), ("data-fp-menu-item", "menu_key")):
                    if marker in attr_map:
                        hints.append(hint)
                if tag == "LI" and n_idx < len(parent_indices):
                    if isinstance(parent, int) and 0 <= parent < len(node_names):
                        sortable = _is_sortable_row(
                            tag, attr_map, cursor, _s_get(strings, node_names[parent]).upper(),
                            cursor_by_node.get(parent),
                        )
                        if sortable:
                            eff_role = "listitem"

            is_interactive = (
                bool(eff_role) or bool(hints)
                or tag in const.INTERACTIVE_HTML_TAGS
                or cursor == "pointer"
                or n_idx in clickable_set
                or "onclick" in attr_map
                or attr_map.get("contenteditable", "").lower() in ("true", "plaintext-only", "")
                and "contenteditable" in attr_map
            )
            if not is_interactive:
                continue
            if not eff_role and not hints and tag in ("DIV", "MAIN", "SECTION", "FORM") and (iw * ih) > (css_w * css_h * 0.65):
                continue

            eff_role_explicit = bool(eff_role)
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
                or (" ".join(row_text.get(n_idx, ())) if sortable else "")
                or " ".join(node_inline_text.get(n_idx, ()))
                or attr_map.get("name", "")
                or attr_map.get("id", "")
            )
            label = re.sub(r"\s+", " ", label).strip()[:90]
            val = (ax["value"] if ax else "") or (attr_map.get("value", "") if tag == "INPUT" and attr_map.get("type", "").lower() != "password" else "")
            val = re.sub(r"\s+", " ", val).strip()[:60]
            states = list(ax["states"]) if ax else []

            states.extend(hints)
            if attr_map.get("aria-current", "false").lower() not in ("", "false"):
                states.append("current")
            # A full-width summary is often overlapped in its blank middle.
            # Probe and activate its disclosure control near the leading edge.
            center_x = ix1 + (min(14.0, iw / 2) if tag == "SUMMARY" else iw / 2)
            raw_items.append({
                "sortable": sortable,
                # A child that merely inherits cursor:pointer is not a new button.
                "decorative": not eff_role_explicit and not hints and tag not in const.INTERACTIVE_HTML_TAGS
                              and not {"onclick", "contenteditable", "tabindex"} & attr_map.keys()
                              and n_idx not in clickable_set,
                "bnid": bnid,
                "role": eff_role,
                "tag": tag,
                "name": label,
                "value": val,
                "states": states,
                "bbox": (round(ix1, 1), round(iy1, 1), round(iw, 1), round(ih, 1)),
                "center": (round(center_x, 1), round(iy1 + ih / 2.0, 1)),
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
    wrapped_controls = {parent_backend_map.get(it["bnid"]) for it in deduped
                        if it["tag"] in ("INPUT", "TEXTAREA", "SELECT") and it["name"]}
    for it in deduped:
        if it["tag"] == "LABEL" and not it["name"] and it["bnid"] in wrapped_controls:
            continue
        anc = parent_backend_map.get(it["bnid"])
        drop = False
        depth = 0
        while anc and depth < 4:
            if anc in bnid_to_item:
                p_it = bnid_to_item[anc]
                if it["decorative"] and p_it["role"] in const.INTERACTIVE_AX_ROLES and not p_it["decorative"]:
                    drop = True
                    break
                if p_it["tag"] in ("BUTTON", "A", "LABEL", "SUMMARY") and it["tag"] not in ("INPUT", "SELECT", "TEXTAREA"):
                    if it["decorative"]:
                        drop = True
                        break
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

    sort_groups: dict[int, list] = {}
    for it in filtered:
        parent = parent_backend_map.get(it["bnid"])
        if it["sortable"] and it["name"] and parent and "disabled" not in it["states"]:
            sort_groups.setdefault(parent, []).append(it)
    for number, group in enumerate(sort_groups.values(), start=1):
        if len(group) >= 2:
            for it in group:
                it["states"].append(f"sort-group={number}")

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
                sort_parent_id=parent_backend_map.get(it["bnid"]) if it["sortable"] else None,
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
    tail: int = 5,
    truncation: dict[str, Any] | None = None,
    page_scroll_x: float = 0.0,
    page_scroll_y: float = 0.0,
) -> list[const.InteractiveRef]:
    """Zero-JS C++ Blink hit-test occlusion culling via DOM.getNodeForLocation.

    When more candidates exist than `max_candidates`, keep the leading
    `max_candidates - tail` refs plus the last `tail` refs so offscreen tail
    controls stay reachable; `truncation` (if given) reports what was omitted.
    """
    if not refs:
        if truncation is not None:
            truncation.update({"total": 0, "kept": 0, "omitted": 0})
        return []
    n = len(refs)
    truncated = n > max_candidates
    tail = max(0, min(tail, max_candidates - 1)) if truncated else 0
    head = max_candidates - tail
    if truncated:
        head_probe_end = min(n, head + 30)
        tail_start = max(0, n - (tail + 10))
        tail_indices = [i for i in range(tail_start, n) if i >= head_probe_end] if tail else []
        indices = list(range(head_probe_end)) + tail_indices
    else:
        head_probe_end, tail_start = min(n, max_candidates + 25), n
        indices = list(range(head_probe_end))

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

    probe_refs = [refs[i] for i in indices]
    keep_flags = await asyncio.gather(*(_probe(r) for r in probe_refs))
    flags = dict(zip(indices, keep_flags))
    kept: list[const.InteractiveRef] = []
    if truncated:
        for i in range(head_probe_end):
            if flags.get(i):
                kept.append(refs[i])
                if len(kept) >= head:
                    break
        tail_kept = [refs[i] for i in range(tail_start, n) if flags.get(i)][-tail:] if tail else []
        kept.extend(tail_kept)
    else:
        for i in indices:
            if flags.get(i):
                kept.append(refs[i])
                if len(kept) >= max_candidates:
                    break
        tail_kept = []

    if truncation is not None:
        truncation.update({
            "total": n, "kept": len(kept),
            "omitted": n - len(kept) if truncated else 0,
            "tail_kept": len(tail_kept),
        })

    for new_idx, r in enumerate(kept, start=1):
        r.index = new_idx
    return kept


def build_action_receipt(cdp: cdp_session.NativeCDPSession, ax_texts: list[str],
                         raw_refs: list[const.InteractiveRef], total_dom_nodes: int | None,
                         *, root_scroll: tuple[int | float, int | float] | None = None,
                         ) -> tuple[str, None, dict]:
    # Don't build or publish a coordinate table. A later interaction needing refs must observe.
    cdp.ref_table = {}
    cdp._prev_signatures = set()
    cdp._prev_url_for_delta = ""
    status = ""
    if cdp.open_dialogs:
        status = "A dialog is open; observe before continuing."
    position = None
    if not cdp.open_dialogs and root_scroll is not None:
        x, y = root_scroll
        status = f"[ROOT_SCROLL: x={x} y={y} CSS px]"
        position = {"x": x, "y": y}
    return status, None, {
        **({"root_scroll_css": position} if root_scroll is not None else {}),
        "url": cdp.active_url,
        "title": cdp.active_title,
        "total_dom_nodes": total_dom_nodes,
        "refs_count": 0,
        "observation_mode": "receipt",
    }
