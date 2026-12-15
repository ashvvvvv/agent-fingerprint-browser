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


async def resolve(
    cdp: cdp_session.NativeCDPSession,
    act: dict[str, Any],
) -> tuple[int | float | None, int | float | None, const.InteractiveRef | None]:
    idx = parse_reference(act)
    if idx is not None:
        entry = cdp.ref_table.get(idx)
        if entry is None:
            raise const.StaleRefError(f"@e{idx}")
        lbl_low = (entry.name or "").lower()
        if any(
            w in lbl_low
            for w in ("verify you are human", "i'm not a robot", "i am human", "确认您是真人", "进行人机身份验证")
        ):
            raise const.HarnessError(
                "Compliance gate blocked automated interaction with a human verification widget. "
                "Stop and tell the user in chat. Offer a manual handoff; do not retry the widget.",
                error_code="COMPLIANCE_GATE_BLOCKED",
                status=400,
            )

        sid = cdp.active_session_id
        try:
            # A wheel event over a partially visible panel must not first move the root.
            if str(act.get("type") or act.get("action")).strip().lower() != "scroll":
                await cdp.send(
                    "DOM.scrollIntoViewIfNeeded",
                    {"backendNodeId": entry.backend_node_id},
                    session_id=sid,
                    timeout=4.0,
                )
            if act.get("focus_mode") == "element":
                return None, None, entry  # DOM focus must be verified; it never uses a pointer point.
        except const.HarnessError as he:
            if he.error_code != "CDP_ERROR":
                raise
            msg_low = (he.message or "").lower()
            if (
                "no node with given id" in msg_low
                or "detached" in msg_low
                or "layout object" in msg_low
            ):
                raise const.StaleRefError(f"@e{idx}") from None

        live_box: tuple[float, float, float, float] | None = None
        try:
            qres = await cdp.send(
                "DOM.getContentQuads",
                {"backendNodeId": entry.backend_node_id},
                session_id=sid,
                timeout=4.0,
            )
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
        except const.StaleRefError:
            raise
        except const.HarnessError as he:
            msg_low = (he.message or "").lower()
            if (
                he.error_code == "CDP_ERROR"
                or "no node with given id" in msg_low
                or "could not compute content quads" in msg_low
                or "detached" in msg_low
                or "layout object" in msg_low
            ):
                raise const.StaleRefError(f"@e{idx}") from None
            raise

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
        )
        return qx, qy, None

    raise const.CoordValidationError(
        "Target missing: specify ref='@eN', mark=N, or explicit (x, y, coord_space)."
    )
