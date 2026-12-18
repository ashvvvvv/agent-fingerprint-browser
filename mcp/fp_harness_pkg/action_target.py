"""Resolve reference/mark/coordinate targets without dispatching input."""

from __future__ import annotations

import random
import re
from typing import Any

from . import cdp_session
from . import constants as const
from . import input_dispatch as inp


_UNNAMED_COORDS = ("coord", "coords", "point", "position", "xy")
TARGET_FIELDS = frozenset(("ref", "mark", "x", "y", "coord_space", *_UNNAMED_COORDS))


def parse_reference(act: dict[str, Any]) -> int | None:
    """Parse reference syntax without touching page state."""
    for bad_key in _UNNAMED_COORDS:
        if bad_key in act:
            raise const.CoordValidationError(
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
            raise const.CoordValidationError(f"Invalid ref format {ref_raw!r}; expected '@eN' (e.g. '@e5').")
        try:
            idx = int(m.group(1))
        except ValueError:
            raise const.CoordValidationError("Reference index is too long.") from None
    elif mark_raw is not None and str(mark_raw).strip() != "":
        try:
            idx = int(mark_raw)
        except (TypeError, ValueError, OverflowError):
            raise const.CoordValidationError("Invalid mark; expected an integer matching [N].") from None
        if isinstance(mark_raw, bool) or isinstance(mark_raw, float) and not mark_raw.is_integer():
            raise const.CoordValidationError("Invalid mark; expected an integer matching [N].")
    if idx is not None and idx < 1:
        raise const.CoordValidationError("Reference and mark indices start at 1.")
    return idx


def _can_batch(cdp: Any) -> bool:
    """True only for a real transport (mocked sessions keep sequential sends)."""
    overrides = getattr(cdp, "__dict__", {})
    socket = getattr(cdp, "_ws", None)
    return (callable(getattr(type(cdp), "send_batch", None)) and callable(getattr(socket, "send", None))
            and "send" not in overrides and "send_batch" not in overrides)


def _raise_if_stale_scroll(he: const.HarnessError, idx: int) -> None:
    if he.error_code != "CDP_ERROR":
        raise he
    msg_low = (he.message or "").lower()
    if "no node with given id" in msg_low or "detached" in msg_low or "layout object" in msg_low:
        raise const.StaleRefError(f"@e{idx}") from None


def _raise_quads_error(he: const.HarnessError, idx: int) -> None:
    msg_low = (he.message or "").lower()
    if (
        he.error_code == "CDP_ERROR"
        or "no node with given id" in msg_low
        or "could not compute content quads" in msg_low
        or "detached" in msg_low
        or "layout object" in msg_low
    ):
        raise const.StaleRefError(f"@e{idx}") from None
    raise he


async def _get_quads(cdp: cdp_session.NativeCDPSession, params: dict[str, Any], sid: str | None, idx: int) -> dict[str, Any]:
    try:
        return await cdp.send("DOM.getContentQuads", params, session_id=sid, timeout=4.0)
    except const.HarnessError as he:
        _raise_quads_error(he, idx)
        return {}


async def resolve(
    cdp: cdp_session.NativeCDPSession,
    act: dict[str, Any],
) -> tuple[int | float | None, int | float | None, const.InteractiveRef | None]:
    idx = parse_reference(act)
    if idx is not None:
        entry = cdp.ref_table.get(idx)
        if entry is None:
            raise const.StaleRefError(f"@e{idx}")
        sid = cdp.active_session_id
        scroll_params = {"backendNodeId": entry.backend_node_id}
        quad_params = {"backendNodeId": entry.backend_node_id}
        # A wheel event over a partially visible panel must not first move the root.
        is_scroll = str(act.get("type") or act.get("action")).strip().lower() == "scroll"
        element_focus = act.get("focus_mode") == "element"

        if element_focus:
            if is_scroll:
                return None, None, entry
            try:
                await cdp.send("DOM.scrollIntoViewIfNeeded", scroll_params, session_id=sid, timeout=4.0)
                return None, None, entry  # DOM focus must be verified; it never uses a pointer point.
            except const.HarnessError as he:
                if he.error_code != "CDP_ERROR":
                    raise
                msg_low = (he.message or "").lower()
                if "no node with given id" in msg_low or "detached" in msg_low or "layout object" in msg_low:
                    raise const.StaleRefError(f"@e{idx}") from None
                # Non-stale scroll failure: fall through and validate the node via quads.
            qres = await _get_quads(cdp, quad_params, sid, idx)
        elif is_scroll:
            qres = await _get_quads(cdp, quad_params, sid, idx)
        elif _can_batch(cdp):
            # Scroll and quad read travel in one round trip; Chromium runs the
            # frames in order, and a scroll failure is tolerated (quads decide).
            res: list[dict[str, Any]] = []
            try:
                res = await cdp.send_batch([
                    ("DOM.scrollIntoViewIfNeeded", scroll_params, sid, True),
                    ("DOM.getContentQuads", quad_params, sid),
                ])
            except const.HarnessError as he:
                _raise_quads_error(he, idx)
            qres = res[1]
        else:
            try:
                await cdp.send("DOM.scrollIntoViewIfNeeded", scroll_params, session_id=sid, timeout=4.0)
            except const.HarnessError as he:
                _raise_if_stale_scroll(he, idx)
            qres = await _get_quads(cdp, quad_params, sid, idx)

        live_box: tuple[float, float, float, float] | None = None
        quads = qres.get("quads") if isinstance(qres.get("quads"), list) else []
        if not quads:
            raise const.StaleRefError(f"@e{idx}")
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
            raise const.StaleRefError(f"@e{idx}")

        bx, by, bw, bh = live_box
        vis_x1 = max(0.0, bx)
        vis_y1 = max(0.0, by)
        vis_x2 = min(float(cdp.css_w), bx + bw)
        vis_y2 = min(float(cdp.css_h), by + bh)
        vis_w = vis_x2 - vis_x1
        vis_h = vis_y2 - vis_y1
        if vis_w < 2.0 or vis_h < 2.0:
            raise const.StaleRefError(f"@e{idx}")

        cx = vis_x1 + (min(14.0, vis_w / 2) if entry.tag == "SUMMARY" else vis_w / 2)
        cy = vis_y1 + vis_h / 2.0
        max_jx = min(vis_w * 0.15, 5.0)
        max_jy = min(vis_h * 0.15, 5.0)
        jx = max(-max_jx, min(max_jx, random.gauss(0.0, max(0.3, min(vis_w * 0.06, 2.2)))))
        jy = max(-max_jy, min(max_jy, random.gauss(0.0, max(0.3, min(vis_h * 0.06, 2.2)))))
        qx = inp.quantize_coord(cx + jx, cdp.css_w, cdp.dpr)
        qy = inp.quantize_coord(cy + jy, cdp.css_h, cdp.dpr)
        return qx, qy, entry

    if "x" in act or "y" in act:
        if "x" not in act or "y" not in act:
            raise const.CoordValidationError("Both 'x' and 'y' must be provided together with 'coord_space'.")
        qx, qy = inp.convert_tier3_coords(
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
            img_crop_css=getattr(cdp, "img_crop_css", None),
            img_is_montage=bool(getattr(cdp, "img_is_montage", False)),
        )
        return qx, qy, None

    raise const.CoordValidationError(
        "Target missing: specify ref='@eN', mark=N, or explicit (x, y, coord_space)."
    )
