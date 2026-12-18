"""DPR/coordinate quantization and native CDP mouse, keyboard chord, and text input dispatch."""

from __future__ import annotations

import asyncio
import math
import random
from typing import Any

from . import cdp_session
from . import constants as const


def quantize_coord(val: float, limit: int, dpr: float) -> int | float:
    upper = max(1.0, float(limit) - 1.0)
    clamped = max(1.0, min(upper, float(val)))
    d = float(dpr) if dpr and dpr > 0 else 1.0
    snapped = round(clamped * d) / d
    if abs(d - 1.0) < 1e-6 or abs(snapped - round(snapped)) < 1e-6:
        return int(round(snapped))
    return round(snapped, 4)


def compute_shot_css_size(
    raw_w: int,
    raw_h: int,
    css_w: int,
    css_h: int,
    dpr: float,
) -> tuple[float, float]:
    """Derive the CSS pixel span covered by the full screenshot surface (including classic scrollbars)."""
    d = float(dpr) if dpr and dpr > 0.0 else 1.0
    est_w = (raw_w / d) if raw_w > 0 else float(css_w)
    est_h = (raw_h / d) if raw_h > 0 else float(css_h)
    shot_css_w = est_w if (css_w > 0 and 0.0 <= (est_w - float(css_w)) <= 28.0) else float(css_w)
    shot_css_h = est_h if (css_h > 0 and 0.0 <= (est_h - float(css_h)) <= 28.0) else float(css_h)
    return shot_css_w, shot_css_h


def _derive_dpr(
    metrics_res: dict[str, Any],
    *,
    cw: int,
    ch: int,
    raw_png_w: int = 0,
    raw_png_h: int = 0,
) -> float:
    """Derive effective device pixel ratio / page zoom accurately in Blink."""
    vis_vp = metrics_res.get("visualViewport") if isinstance(metrics_res.get("visualViewport"), dict) else {}
    css_vp = (
        metrics_res.get("cssVisualViewport")
        or metrics_res.get("cssLayoutViewport")
        or {}
    )
    if not isinstance(css_vp, dict):
        css_vp = {}

    dpr: float = 0.0
    zoom_raw = vis_vp.get("zoom")
    if zoom_raw is None:
        zoom_raw = css_vp.get("zoom")
    try:
        zoom_val = float(zoom_raw) if zoom_raw is not None else 0.0
    except (TypeError, ValueError):
        zoom_val = 0.0
    if zoom_val > 0.0 and abs(zoom_val - 1.0) > 1e-3:
        dpr = round(zoom_val, 4)

    content_sz = metrics_res.get("contentSize") if isinstance(metrics_res.get("contentSize"), dict) else {}
    css_content_sz = metrics_res.get("cssContentSize") if isinstance(metrics_res.get("cssContentSize"), dict) else {}
    c_w = float(content_sz.get("width") or 0.0)
    cc_w = float(css_content_sz.get("width") or 0.0)
    c_h = float(content_sz.get("height") or 0.0)
    cc_h = float(css_content_sz.get("height") or 0.0)
    metrics_ratio = 0.0
    if c_w > 0.0 and cc_w > 0.0:
        metrics_ratio = c_w / cc_w
    elif c_h > 0.0 and cc_h > 0.0:
        metrics_ratio = c_h / cc_h

    if dpr <= 0.0 and metrics_ratio > 0.0 and abs(metrics_ratio - 1.0) > 0.02:
        dpr = round(metrics_ratio, 2)

    if raw_png_w > 0 and raw_png_h > 0 and cw > 0 and ch > 0:
        if dpr <= 0.0:
            if not (-2.0 <= (raw_png_w - cw) <= 28.0 and -2.0 <= (raw_png_h - ch) <= 28.0):
                matched_std = 0.0
                for std_d in (1.0, 1.25, 1.5, 1.75, 2.0, 2.25, 2.5, 3.0):
                    sdx = (raw_png_w / std_d) - cw
                    sdy = (raw_png_h / std_d) - ch
                    if -2.0 <= sdx <= 28.0 and -2.0 <= sdy <= 28.0:
                        matched_std = std_d
                        break
                if matched_std > 0.0:
                    dpr = matched_std
                else:
                    dpr = round(min(raw_png_w / float(cw), raw_png_h / float(ch)), 2)
        elif raw_png_w > cw * dpr * 1.15 and raw_png_h > ch * dpr * 1.15:
            matched_std = 0.0
            for std_d in (1.5, 1.75, 2.0, 2.25, 2.5, 3.0, 3.5, 4.0):
                sdx = (raw_png_w / std_d) - cw
                sdy = (raw_png_h / std_d) - ch
                if -2.0 <= sdx <= 28.0 and -2.0 <= sdy <= 28.0:
                    matched_std = std_d
                    break
            dpr = matched_std if matched_std > 0.0 else round(min(raw_png_w / float(cw), raw_png_h / float(ch)), 2)

    if dpr <= 0.0:
        vw = float(vis_vp.get("clientWidth") or cw)
        if cw > 0 and vw > 0 and abs((vw / cw) - 1.0) > 1e-3:
            dpr = round(vw / cw, 2)
        else:
            dpr = 1.0

    return round(dpr, 4) if dpr > 0.0 else 1.0


def convert_tier3_coords(
    x: float,
    y: float,
    coord_space: str,
    *,
    css_w: int,
    css_h: int,
    sent_img_w: int,
    sent_img_h: int,
    dpr: float,
    shot_css_w: float | None = None,
    shot_css_h: float | None = None,
    img_crop_css: tuple[float, float, float, float] | None = None,
    img_is_montage: bool = False,
) -> tuple[int | float, int | float]:
    cs = str(coord_space or "").strip().lower()
    if cs not in const.VALID_COORD_SPACES:
        raise const.CoordValidationError(
            f"Missing or invalid coord_space={coord_space!r}. When using (x, y) coordinates, you MUST explicitly "
            f"specify coord_space as one of: 'norm_1000', 'image_px', or 'viewport_css' (auto-guessing is disabled). "
            f"Current viewport_css={css_w}x{css_h}, image_px={sent_img_w}x{sent_img_h}."
        )
    try:
        fx = float(x)
        fy = float(y)
    except (TypeError, ValueError):
        raise const.CoordValidationError(f"Coordinates x={x!r}, y={y!r} must be numeric values.") from None

    if not (math.isfinite(fx) and math.isfinite(fy)):
        raise const.CoordValidationError("Coordinates x, y must be finite numbers.")

    eff_shot_w = float(shot_css_w) if shot_css_w and shot_css_w > 0.0 else float(css_w)
    eff_shot_h = float(shot_css_h) if shot_css_h and shot_css_h > 0.0 else float(css_h)

    if cs == "norm_1000":
        if not (0.0 <= fx <= 1000.0 and 0.0 <= fy <= 1000.0):
            raise const.CoordValidationError(f"norm_1000 coordinates ({fx}, {fy}) must be within [0, 1000].")
        raw_x = (fx / 1000.0) * eff_shot_w
        raw_y = (fy / 1000.0) * eff_shot_h
    elif cs == "image_px":
        if img_is_montage:
            raise const.CoordValidationError(
                "The last image was a tile montage; click with viewport_css centers from [MONTAGE]."
            )
        iw = max(1, sent_img_w)
        ih = max(1, sent_img_h)
        if not (0.0 <= fx <= iw + 2 and 0.0 <= fy <= ih + 2):
            raise const.CoordValidationError(
                f"image_px coordinates ({fx}, {fy}) exceed last screenshot dimensions ({iw}x{ih})."
            )
        if img_crop_css:
            cx, cy, cw, ch = [float(v) for v in img_crop_css]
            raw_x = cx + (fx / float(iw)) * cw
            raw_y = cy + (fy / float(ih)) * ch
        else:
            raw_x = fx * (eff_shot_w / float(iw))
            raw_y = fy * (eff_shot_h / float(ih))
    else:  # viewport_css
        if not (0.0 <= fx <= css_w + 2 and 0.0 <= fy <= css_h + 2):
            raise const.CoordValidationError(
                f"viewport_css coordinates ({fx}, {fy}) exceed CSS viewport dimensions ({css_w}x{css_h})."
            )
        raw_x = fx
        raw_y = fy

    return quantize_coord(raw_x, css_w, dpr), quantize_coord(raw_y, css_h, dpr)


_SPECIAL_KEYS: dict[str, tuple[str, str, int, str]] = {
    "enter": ("Enter", "Enter", 13, "\r"),
    "return": ("Enter", "Enter", 13, "\r"),
    "tab": ("Tab", "Tab", 9, ""),
    "escape": ("Escape", "Escape", 27, ""),
    "esc": ("Escape", "Escape", 27, ""),
    "backspace": ("Backspace", "Backspace", 8, ""),
    "delete": ("Delete", "Delete", 46, ""),
    "space": (" ", "Space", 32, " "),
    "arrowup": ("ArrowUp", "ArrowUp", 38, ""),
    "up": ("ArrowUp", "ArrowUp", 38, ""),
    "arrowdown": ("ArrowDown", "ArrowDown", 40, ""),
    "down": ("ArrowDown", "ArrowDown", 40, ""),
    "arrowleft": ("ArrowLeft", "ArrowLeft", 37, ""),
    "left": ("ArrowLeft", "ArrowLeft", 37, ""),
    "arrowright": ("ArrowRight", "ArrowRight", 39, ""),
    "right": ("ArrowRight", "ArrowRight", 39, ""),
    "home": ("Home", "Home", 36, ""),
    "end": ("End", "End", 35, ""),
    "pageup": ("PageUp", "PageUp", 33, ""),
    "pagedown": ("PageDown", "PageDown", 34, ""),
}

_SHIFTED_PUNCT: dict[str, tuple[str, int]] = {
    "!": ("Digit1", 49), "@": ("Digit2", 50), "#": ("Digit3", 51), "$": ("Digit4", 52),
    "%": ("Digit5", 53), "^": ("Digit6", 54), "&": ("Digit7", 55), "*": ("Digit8", 56),
    "(": ("Digit9", 57), ")": ("Digit0", 48), "_": ("Minus", 189), "+": ("Equal", 187),
    "{": ("BracketLeft", 219), "}": ("BracketRight", 221), "|": ("Backslash", 220),
    ":": ("Semicolon", 186), '"': ("Quote", 222), "<": ("Comma", 188), ">": ("Period", 190),
    "?": ("Slash", 191), "~": ("Backquote", 192),
}

_UNSHIFTED_PUNCT: dict[str, tuple[str, int]] = {
    "-": ("Minus", 189), "=": ("Equal", 187), "[": ("BracketLeft", 219), "]": ("BracketRight", 221),
    "\\": ("Backslash", 220), ";": ("Semicolon", 186), "'": ("Quote", 222), ",": ("Comma", 188),
    ".": ("Period", 190), "/": ("Slash", 191), "`": ("Backquote", 192), " ": ("Space", 32),
}


def _char_key_spec(ch: str) -> tuple[str, str, int, int]:
    """Return (key, code, windowsVirtualKeyCode, modifiers) for an ASCII character."""
    if "a" <= ch <= "z":
        vk = ord(ch.upper())
        return ch, f"Key{ch.upper()}", vk, 0
    if "A" <= ch <= "Z":
        vk = ord(ch)
        return ch, f"Key{ch}", vk, 8  # Shift=8
    if "0" <= ch <= "9":
        vk = ord(ch)
        return ch, f"Digit{ch}", vk, 0
    if ch in _SHIFTED_PUNCT:
        code, vk = _SHIFTED_PUNCT[ch]
        return ch, code, vk, 8
    if ch in _UNSHIFTED_PUNCT:
        code, vk = _UNSHIFTED_PUNCT[ch]
        return ch, code, vk, 0
    return ch, "", ord(ch), 0


MOUSE_CLICKS = {
    "click": ("left", 1), "double_click": ("left", 2), "triple_click": ("left", 3),
    "right_click": ("right", 1), "middle_click": ("middle", 1),
}
_MOUSE_MODIFIERS = {"Alt": 1, "Control": 2, "Meta": 4, "Shift": 8}


def mouse_modifiers(step):
    keys = step.get("modifiers", [])
    if (not isinstance(keys, list) or len(keys) > 4
            or any(not isinstance(key, str) or key not in _MOUSE_MODIFIERS for key in keys)
            or len(set(keys)) != len(keys)):
        raise const.HarnessError("Use unique mouse modifiers: Alt, Control, Meta, Shift.", "BAD_REQUEST", 400)
    return sum(_MOUSE_MODIFIERS[key] for key in keys)


def validate_mouse_action(kind, step):
    if "modifiers" in step:
        if kind not in MOUSE_CLICKS:
            raise const.HarnessError("Mouse modifiers require a click action.", "BAD_REQUEST", 400)
        mouse_modifiers(step)
    if "wheel_steps" in step:
        if kind != "scroll":
            raise const.HarnessError("wheel_steps is only valid for scroll.", "BAD_REQUEST", 400)
        wheel_steps = step["wheel_steps"]
        if type(wheel_steps) is not int or not 1 <= wheel_steps <= 3:
            raise const.HarnessError("wheel_steps must be an integer in 1..3.", "BAD_REQUEST", 400)
    if kind == "scroll":
        for key in ("delta_x", "delta_y"):
            if key in step and (type(step[key]) is not int or abs(step[key]) > 20000):
                raise const.HarnessError("Scroll deltas must be integer CSS pixels in -20000..20000.", "BAD_REQUEST", 400)


async def dispatch_scroll(cdp, x, y, step):
    direction = str(step.get("direction") or "down").lower()
    amount = int(step.get("amount") or 480)
    exact = "delta_x" in step or "delta_y" in step
    dx = step.get("delta_x", 0) if exact else amount * (int(direction == "right") - int(direction == "left"))
    dy = step.get("delta_y", 0) if exact else amount * (int(direction == "down") - int(direction == "up"))
    wheel_steps = step.get("wheel_steps", 1)
    last_x = last_y = 0
    for tick in range(1, wheel_steps + 1):
        if tick == wheel_steps:
            next_x, next_y = dx, dy
        else:
            next_x, next_y = round(dx * tick / wheel_steps), round(dy * tick / wheel_steps)
        if (next_x, next_y) != (last_x, last_y):
            await cdp.send("Input.dispatchMouseEvent", {
                "type": "mouseWheel", "x": x, "y": y, "pointerType": "mouse",
                "deltaX": next_x - last_x, "deltaY": next_y - last_y,
            }, session_id=cdp.active_session_id)
            if (next_x, next_y) != (dx, dy):
                await asyncio.sleep(0.025)
        last_x, last_y = next_x, next_y
    return dx, dy


async def verify_pointer_receiver(cdp, ref, qx, qy, *, identity, completed):
    """Match the live Blink hit with the requested node or its DOM descendant."""
    def blocked():
        return const.HarnessError(
            "Cannot confirm this point still reaches the referenced control. Observe before retrying.",
            "POINTER_TARGET_BLOCKED", 409, {"completed_clicks": completed},
        )

    def guard():
        if cdp.open_dialogs:
            raise const.HarnessError("A page dialog has paused input; observe before continuing.", "PAGE_DIALOG_INPUT", 409)
        if not identity[0] or identity != _pointer_identity(cdp):
            raise blocked()

    async def read(method, params=None):
        guard()
        try:
            result = await cdp.send(method, params or {}, session_id=identity[0], timeout=4.0)
        except const.HarnessError as exc:
            guard()
            if exc.error_code != "CDP_ERROR":
                raise
            raise blocked() from None
        guard()
        return result

    async def metrics():
        vp = (await read("Page.getLayoutMetrics")).get("cssVisualViewport") or {}
        sx, sy = vp.get("pageX"), vp.get("pageY")
        if (any(not isinstance(v, (int, float)) or not math.isfinite(v) for v in (sx, sy))
                or vp.get("scale", 1) != 1):
            raise blocked()
        return sx, sy

    async def hit_at(x, y, *, speculative=False):
        try:
            return (await read("DOM.getNodeForLocation", {"x": x, "y": y})).get("backendNodeId")
        except const.HarnessError as exc:
            guard()
            if speculative and exc.error_code == "POINTER_TARGET_BLOCKED":
                return None  # An outdated coordinate need not hit anything.
            raise

    # CDP uses document integers for hits and viewport CSS for input. A hint
    # only starts the probe early; changed metrics require a fresh exact hit.
    hint = cdp.pointer_viewport_hint if identity[2] else None
    guessed = None
    if hint is not None and hint[0] == identity:
        gx, gy = hint[1]
        point = round(qx + gx), round(qy + gy)
        tasks = [asyncio.create_task(metrics()), asyncio.create_task(hit_at(*point, speculative=True))]
        try:
            offset, guessed = await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        guard()
        if offset != hint[1]:
            guessed = None
    else:
        offset = await metrics()

    cdp.pointer_viewport_hint = (identity, offset) if identity[2] else None
    sx, sy = offset
    x, y = round(qx + sx), round(qy + sy)
    px, py = x - sx, y - sy
    if not (0 <= px < cdp.css_w and 0 <= py < cdp.css_h):
        raise blocked()
    hit = guessed if guessed is not None else await hit_at(x, y)
    if hit == ref.backend_node_id:
        return px, py
    if not isinstance(hit, int) or hit <= 0:
        raise blocked()

    # Do not accept ancestors (which could be the page behind a disappeared
    # control) or unrelated overlays. Fetch a bounded live subtree on mismatch.
    root = (await read("DOM.describeNode", {"backendNodeId": ref.backend_node_id, "depth": 4})).get("node")
    if not root or root.get("backendNodeId") != ref.backend_node_id:
        raise blocked()
    pending = list(root.get("children") or [])
    while pending:
        node = pending.pop()
        if node.get("backendNodeId") == hit:
            # A second read keeps a change during the subtree lookup from approving a different receiver.
            again = (await read("DOM.getNodeForLocation", {"x": x, "y": y})).get("backendNodeId")
            if again == hit:
                return px, py
            break
        pending.extend(node.get("children") or [])
    raise blocked()


def _pointer_identity(cdp):
    return cdp.active_session_id, cdp.active_target_id, cdp.active_loader_id, cdp.active_url


async def dispatch_mouse_drag(
    cdp: cdp_session.NativeCDPSession,
    x1: int | float,
    y1: int | float,
    x2: int | float,
    y2: int | float,
    *,
    steps: int = 12,
    button: str = "left",
) -> None:
    """Press at (x1,y1), move in interpolated steps to (x2,y2), release: one pipelined drag."""
    btn = button if button in ("left", "right", "middle") else "left"
    btn_mask = {"left": 1, "right": 2, "middle": 4}[btn]
    steps = max(2, min(30, int(steps)))
    events: list[tuple[str, dict[str, Any]]] = [
        ("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x1, "y": y1, "button": "none",
                                      "buttons": 0, "pointerType": "mouse"}),
        ("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x1, "y": y1, "button": btn,
                                      "buttons": btn_mask, "clickCount": 1, "pointerType": "mouse"}),
    ]
    for i in range(1, steps + 1):
        frac = i / float(steps)
        ix = quantize_coord(float(x1) + (float(x2) - float(x1)) * frac, cdp.css_w, cdp.dpr)
        iy = quantize_coord(float(y1) + (float(y2) - float(y1)) * frac, cdp.css_h, cdp.dpr)
        events.append(("Input.dispatchMouseEvent", {
            "type": "mouseMoved", "x": ix, "y": iy, "button": btn, "buttons": btn_mask, "pointerType": "mouse",
        }))
    events.append(("Input.dispatchMouseEvent", {
        "type": "mouseReleased", "x": x2, "y": y2, "button": btn, "buttons": 0,
        "clickCount": 1, "pointerType": "mouse",
    }))
    await _send_events(cdp, events)
    cdp.last_mouse_xy = (x2, y2)


async def dispatch_mouse_click_sequence(
    cdp: cdp_session.NativeCDPSession,
    qx: int | float,
    qy: int | float,
    *,
    button: str = "left",
    click_count: int = 1,
    hover_only: bool = False,
    modifiers: int = 0,
    target_ref: const.InteractiveRef | None = None,
) -> None:
    guarded = target_ref is not None and not target_ref.in_subframe and target_ref.frame_offset == (0.0, 0.0)
    identity = _pointer_identity(cdp) if guarded else None
    sx, sy = cdp.last_mouse_xy
    # A referenced activation targets one control, not a cursor route.
    # Skip intermediate hover events, but always deliver the destination move
    # before checking the actual receiver. Keep explicit hover/coordinate paths.
    steps = 1 if guarded and not hover_only else 3
    moves: list[tuple[str, dict[str, Any]]] = []
    for i in range(1, steps + 1):
        frac = i / float(steps)
        ix = quantize_coord(float(sx) + (float(qx) - float(sx)) * frac, cdp.css_w, cdp.dpr)
        iy = quantize_coord(float(sy) + (float(qy) - float(sy)) * frac, cdp.css_h, cdp.dpr)
        moves.append((
            "Input.dispatchMouseEvent",
            {
                "type": "mouseMoved",
                "x": ix,
                "y": iy,
                "button": "none",
                "buttons": 0,
                "pointerType": "mouse",
                **({"modifiers": modifiers} if modifiers else {}),
            },
        ))
    await _send_events(cdp, moves)

    cdp.last_mouse_xy = (qx, qy)
    if hover_only:
        return

    btn = button if button in ("left", "right", "middle") else "left"
    btn_mask = {"left": 1, "right": 2, "middle": 4}[btn]

    for c_idx in range(1, click_count + 1):
        px, py = (await verify_pointer_receiver(cdp, target_ref, qx, qy, identity=identity, completed=c_idx-1)
                  if guarded else (qx, qy))
        await _send_events(cdp, [
            (
                "Input.dispatchMouseEvent",
                {
                    "type": "mousePressed",
                    "x": px,
                    "y": py,
                    "button": btn,
                    "buttons": btn_mask,
                    "clickCount": c_idx,
                    "pointerType": "mouse",
                    **({"modifiers": modifiers} if modifiers else {}),
                },
            ),
            (
                "Input.dispatchMouseEvent",
                {
                    "type": "mouseReleased",
                    "x": px,
                    "y": py,
                    "button": btn,
                    "buttons": 0,
                    "clickCount": c_idx,
                    "pointerType": "mouse",
                    **({"modifiers": modifiers} if modifiers else {}),
                },
            ),
        ])
        if c_idx < click_count:
            await asyncio.sleep(random.uniform(0.035, 0.065))


_CHORD_MODIFIERS = {
    alias: modifier
    for aliases, modifier in (
        (("ctrl", "control"), (2, "Control", "ControlLeft", 17)),
        (("alt",), (1, "Alt", "AltLeft", 18)),
        (("meta", "cmd", "command", "super"), (4, "Meta", "MetaLeft", 91)),
        (("shift",), (8, "Shift", "ShiftLeft", 16)),
    )
    for alias in aliases
}


def validate_key_chord(key_spec, *, action_index=None):
    """Parse the entire chord before sending any modifier-down events."""
    def invalid():
        return const.HarnessError(
            "Unsupported key or malformed chord. Use a named key (e.g. Enter, Tab, Escape) "
            "or a printable ASCII key, optionally with unique modifiers. Use type or fill for text.",
            "BAD_REQUEST", 400, {"action_index": action_index} if action_index is not None else None,
        )

    if not isinstance(key_spec, str) or not key_spec.strip() or len(key_spec) > 80:
        raise invalid()
    raw = key_spec.strip()
    parts = [raw] if raw == "+" else [part.strip() for part in raw.split("+")]
    main_part = parts[-1]
    if main_part.lower() not in _SPECIAL_KEYS and not (len(main_part) == 1 and 32 <= ord(main_part) < 127):
        raise invalid()
    mods = 0
    mod_downs = []
    for part in parts[:-1]:
        info = _CHORD_MODIFIERS.get(part.lower())
        if not info or mods & info[0]:
            raise invalid()
        flag, name, code, vk = info
        mods |= flag
        mod_downs.append((name, code, vk))
    return main_part, mods, mod_downs


async def _send_events(
    cdp: cdp_session.NativeCDPSession,
    events: list[tuple[str, dict[str, Any]]],
    *,
    tolerate_first: bool = False,
) -> None:
    """Write ordered input events in one round trip when the real transport supports it.

    `tolerate_first` marks the leading event as best-effort (used for DOM.focus):
    a CDP error on it is ignored so the remaining input events still go out.
    """
    if not events:
        return
    sid = cdp.active_session_id
    overrides = getattr(cdp, "__dict__", {})
    socket = getattr(cdp, "_ws", None)
    if (callable(getattr(type(cdp), "send_batch", None)) and callable(getattr(socket, "send", None))
            and "send" not in overrides and "send_batch" not in overrides):
        commands = [
            (method, params, sid, True) if (tolerate_first and i == 0) else (method, params, sid)
            for i, (method, params) in enumerate(events)
        ]
        await cdp.send_batch(commands)
        return
    for i, (method, params) in enumerate(events):
        if tolerate_first and i == 0:
            try:
                await cdp.send(method, params, session_id=sid, timeout=4.0)
            except Exception:
                pass
        else:
            await cdp.send(method, params, session_id=sid)


def _key_chord_events(key_spec: str) -> list[tuple[str, dict[str, Any]]]:
    main_part, mods, mod_downs = validate_key_chord(key_spec)
    events: list[tuple[str, dict[str, Any]]] = []
    for mk, mcode, mvk in mod_downs:
        events.append((
            "Input.dispatchKeyEvent",
            {"type": "rawKeyDown", "key": mk, "code": mcode, "windowsVirtualKeyCode": mvk, "modifiers": mods},
        ))

    low = main_part.lower()
    if low in _SPECIAL_KEYS:
        k, code, vk, txt = _SPECIAL_KEYS[low]
        down_params: dict[str, Any] = {
            "type": "keyDown" if txt else "rawKeyDown",
            "key": k,
            "code": code,
            "windowsVirtualKeyCode": vk,
            "nativeVirtualKeyCode": vk,
            "modifiers": mods,
        }
        if txt and not (mods & 6):
            down_params["text"] = txt
            down_params["unmodifiedText"] = txt
        events.append(("Input.dispatchKeyEvent", down_params))
        events.append((
            "Input.dispatchKeyEvent",
            {"type": "keyUp", "key": k, "code": code, "windowsVirtualKeyCode": vk, "modifiers": mods},
        ))
    else:  # single printable ASCII key, as validated above
        k, code, vk, ch_mod = _char_key_spec(main_part)
        eff_mods = mods | (ch_mod if not mods else 0)
        down_params = {
            "type": "keyDown" if not (eff_mods & 6) else "rawKeyDown",
            "key": k.lower() if (eff_mods & 2) else k,
            "code": code,
            "windowsVirtualKeyCode": vk,
            "nativeVirtualKeyCode": vk,
            "modifiers": eff_mods,
        }
        if not (eff_mods & 6):
            down_params["text"] = k
            down_params["unmodifiedText"] = k
        events.append(("Input.dispatchKeyEvent", down_params))
        events.append((
            "Input.dispatchKeyEvent",
            {"type": "keyUp", "key": down_params["key"], "code": code, "windowsVirtualKeyCode": vk, "modifiers": eff_mods},
        ))

    for mk, mcode, mvk in reversed(mod_downs):
        events.append((
            "Input.dispatchKeyEvent",
            {"type": "keyUp", "key": mk, "code": mcode, "windowsVirtualKeyCode": mvk, "modifiers": 0},
        ))
    return events


async def dispatch_key_chord(cdp: cdp_session.NativeCDPSession, key_spec: str) -> None:
    await _send_events(cdp, _key_chord_events(key_spec))


async def prepare_text_target(cdp, step, resolve_target):
    """Use the ordinary target resolver even when pointer dispatch is unnecessary."""
    if not any(k in step for k in ("ref", "mark", "x", "y")):
        return None, None, None, None
    element_focus = step.get("focus_mode") == "element"
    document = _pointer_identity(cdp) if element_focus else None
    x, y, ref = await resolve_target(cdp, step)
    if element_focus:
        if _pointer_identity(cdp) != document:
            raise const.HarnessError("The page changed while preparing field focus; no text was sent.",
                                     "FIELD_FOCUS_UNSAFE", 409)
        verify = await focus_verified_text_field(cdp, ref)
        return None, None, None, verify
    await dispatch_mouse_click_sequence(cdp, x, y, button="left", click_count=1, target_ref=ref)
    await asyncio.sleep(0.03)
    return x, y, ref.backend_node_id if ref else None, None


async def focus_verified_text_field(cdp: cdp_session.NativeCDPSession, ref: const.InteractiveRef | None):
    if (
        ref is None or not ref.backend_node_id or ref.in_subframe or
        ref.tag.lower() not in ("input", "textarea") or ref.role.lower() not in ("textbox", "searchbox") or
        any(flag in ref.states for flag in ("disabled", "readonly"))
    ):
        raise const.HarnessError("Element focus needs an editable top-level text field reference.", "FIELD_FOCUS_UNSAFE", 400)

    def identity():
        return cdp.active_session_id, cdp.active_target_id, cdp.active_loader_id, cdp.active_url

    initial = identity()
    sid = initial[0]
    params = {"backendNodeId": ref.backend_node_id}

    def unsafe(phase):
        may_have_edited = phase in ("insert", "submit")
        return const.HarnessError(
            f"Could not verify the intended text field before {phase}; remaining input stopped. "
            "Observe before retrying.", "FIELD_FOCUS_UNSAFE", 409,
            {"phase": phase, "field_may_have_changed": may_have_edited},
        )

    def guard(phase):
        if cdp.open_dialogs:
            raise const.HarnessError("A page dialog has paused input; observe before continuing.", "PAGE_DIALOG_INPUT", 409)
        if not sid or not initial[1] or identity() != initial:
            raise unsafe(phase)

    async def verify(phase):
        guard(phase)
        try:
            ax = await cdp.send(
                "Accessibility.getPartialAXTree", {**params, "fetchRelatives": False}, session_id=sid, timeout=4.0,
            )
        except const.HarnessError as exc:
            guard(phase)
            if exc.error_code != "CDP_ERROR":
                raise
            raise unsafe(phase) from None
        guard(phase)
        nodes = ax.get("nodes")
        for node in nodes if isinstance(nodes, list) else []:
            if not isinstance(node, dict) or node.get("ignored") or node.get("backendDOMNodeId") != ref.backend_node_id:
                continue
            if (node.get("role") or {}).get("value", "").lower() not in ("textbox", "searchbox"):
                continue
            props = {p.get("name"): (p.get("value") or {}).get("value") for p in (node.get("properties") or [])
                     if isinstance(p, dict)}
            if props.get("focused") is True and not props.get("disabled") and not props.get("readonly"):
                return
        raise unsafe(phase)

    guard("editing")
    await cdp.send("DOM.focus", params, session_id=sid, timeout=4.0)
    await verify("editing")
    return verify


async def dispatch_text_input(
    cdp: cdp_session.NativeCDPSession,
    text: str,
    *,
    backend_node_id: int | None = None,
    clear_first: bool = False,
    text_mode: str = "keys",
    verify_focus=None,
) -> None:
    sid = cdp.active_session_id
    pending: list[tuple[str, dict[str, Any]]] = []
    focus_pending = bool(backend_node_id)
    if focus_pending:
        # DOM.focus is best-effort (the pointer click normally focused the field);
        # it rides at the head of the input batch to save a round trip.
        pending.append(("DOM.focus", {"backendNodeId": backend_node_id}))

    if clear_first:
        if verify_focus:
            if pending:
                await _send_events(cdp, pending, tolerate_first=True)
                pending, focus_pending = [], False
            await dispatch_key_chord(cdp, "Control+a")
            await asyncio.sleep(0.02)
            await verify_focus("clear")
            await dispatch_key_chord(cdp, "Backspace")
            await asyncio.sleep(0.02)
            if verify_focus and text:
                await verify_focus("insert")
        else:
            # Pointer-focused fields have no per-keystroke verification; select-all,
            # clear and the replacement text can travel in one round trip.
            pending.extend(_key_chord_events("Control+a"))
            pending.extend(_key_chord_events("Backspace"))

    if not text:
        await _send_events(cdp, pending, tolerate_first=focus_pending)
        return

    is_ascii_printable = all((32 <= ord(c) < 127) or c in ("\n", "\t") for c in text)
    if text_mode != "insert" and is_ascii_printable and len(text) <= 60:
        events = pending
        for ch in text:
            if ch == "\n":
                events.extend(_key_chord_events("Enter"))
            elif ch == "\t":
                events.extend(_key_chord_events("Tab"))
            else:
                k, code, vk, mods = _char_key_spec(ch)
                if mods & 8:
                    events.append((
                        "Input.dispatchKeyEvent",
                        {"type": "rawKeyDown", "key": "Shift", "code": "ShiftLeft", "windowsVirtualKeyCode": 16, "modifiers": 8},
                    ))
                events.append((
                    "Input.dispatchKeyEvent",
                    {
                        "type": "keyDown",
                        "key": k,
                        "code": code,
                        "windowsVirtualKeyCode": vk,
                        "nativeVirtualKeyCode": vk,
                        "modifiers": mods,
                        "text": ch,
                        "unmodifiedText": ch.lower() if "A" <= ch <= "Z" else ch,
                    },
                ))
                events.append((
                    "Input.dispatchKeyEvent",
                    {
                        "type": "keyUp",
                        "key": k,
                        "code": code,
                        "windowsVirtualKeyCode": vk,
                        "modifiers": mods,
                    },
                ))
                if mods & 8:
                    events.append((
                        "Input.dispatchKeyEvent",
                        {"type": "keyUp", "key": "Shift", "code": "ShiftLeft", "windowsVirtualKeyCode": 16, "modifiers": 0},
                    ))
        await _send_events(cdp, events, tolerate_first=focus_pending)
    elif pending:
        pending.append(("Input.insertText", {"text": text}))
        await _send_events(cdp, pending, tolerate_first=focus_pending)
    else:
        await cdp.send("Input.insertText", {"text": text}, session_id=sid)
