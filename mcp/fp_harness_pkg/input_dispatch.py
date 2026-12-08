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
        iw = max(1, sent_img_w)
        ih = max(1, sent_img_h)
        if not (0.0 <= fx <= iw + 2 and 0.0 <= fy <= ih + 2):
            raise const.CoordValidationError(
                f"image_px coordinates ({fx}, {fy}) exceed last screenshot dimensions ({iw}x{ih})."
            )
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


async def dispatch_mouse_click_sequence(
    cdp: cdp_session.NativeCDPSession,
    qx: int | float,
    qy: int | float,
    *,
    button: str = "left",
    click_count: int = 1,
    hover_only: bool = False,
) -> None:
    sid = cdp.active_session_id
    sx, sy = cdp.last_mouse_xy
    steps = 3
    for i in range(1, steps + 1):
        frac = i / float(steps)
        ix = quantize_coord(float(sx) + (float(qx) - float(sx)) * frac, cdp.css_w, cdp.dpr)
        iy = quantize_coord(float(sy) + (float(qy) - float(sy)) * frac, cdp.css_h, cdp.dpr)
        await cdp.send(
            "Input.dispatchMouseEvent",
            {
                "type": "mouseMoved",
                "x": ix,
                "y": iy,
                "button": "none",
                "buttons": 0,
                "pointerType": "mouse",
            },
            session_id=sid,
        )
        if i < steps:
            await asyncio.sleep(random.uniform(0.004, 0.009))

    cdp.last_mouse_xy = (qx, qy)
    if hover_only:
        return

    btn = button if button in ("left", "right", "middle") else "left"
    btn_mask = {"left": 1, "right": 2, "middle": 4}[btn]

    for c_idx in range(1, click_count + 1):
        await cdp.send(
            "Input.dispatchMouseEvent",
            {
                "type": "mousePressed",
                "x": qx,
                "y": qy,
                "button": btn,
                "buttons": btn_mask,
                "clickCount": c_idx,
                "pointerType": "mouse",
            },
            session_id=sid,
        )
        await asyncio.sleep(random.uniform(0.010, 0.022))
        await cdp.send(
            "Input.dispatchMouseEvent",
            {
                "type": "mouseReleased",
                "x": qx,
                "y": qy,
                "button": btn,
                "buttons": 0,
                "clickCount": c_idx,
                "pointerType": "mouse",
            },
            session_id=sid,
        )
        if c_idx < click_count:
            await asyncio.sleep(random.uniform(0.035, 0.065))


async def dispatch_key_chord(cdp: cdp_session.NativeCDPSession, key_spec: str) -> None:
    sid = cdp.active_session_id
    parts = [p.strip() for p in str(key_spec).split("+") if p.strip()]
    if not parts:
        return
    mods = 0
    mod_downs: list[tuple[str, str, int]] = []
    main_part = parts[-1]
    for m in parts[:-1]:
        ml = m.lower()
        if ml in ("ctrl", "control"):
            mods |= 2
            mod_downs.append(("Control", "ControlLeft", 17))
        elif ml == "alt":
            mods |= 1
            mod_downs.append(("Alt", "AltLeft", 18))
        elif ml in ("meta", "cmd", "command", "super"):
            mods |= 4
            mod_downs.append(("Meta", "MetaLeft", 91))
        elif ml == "shift":
            mods |= 8
            mod_downs.append(("Shift", "ShiftLeft", 16))

    for mk, mcode, mvk in mod_downs:
        await cdp.send(
            "Input.dispatchKeyEvent",
            {"type": "rawKeyDown", "key": mk, "code": mcode, "windowsVirtualKeyCode": mvk, "modifiers": mods},
            session_id=sid,
        )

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
        await cdp.send("Input.dispatchKeyEvent", down_params, session_id=sid)
        await asyncio.sleep(random.uniform(0.012, 0.025))
        await cdp.send(
            "Input.dispatchKeyEvent",
            {"type": "keyUp", "key": k, "code": code, "windowsVirtualKeyCode": vk, "modifiers": mods},
            session_id=sid,
        )
    elif len(main_part) == 1 and ord(main_part) < 128:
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
        await cdp.send("Input.dispatchKeyEvent", down_params, session_id=sid)
        await asyncio.sleep(random.uniform(0.012, 0.025))
        await cdp.send(
            "Input.dispatchKeyEvent",
            {"type": "keyUp", "key": down_params["key"], "code": code, "windowsVirtualKeyCode": vk, "modifiers": eff_mods},
            session_id=sid,
        )
    else:
        await cdp.send("Input.insertText", {"text": main_part}, session_id=sid)

    for mk, mcode, mvk in reversed(mod_downs):
        await cdp.send(
            "Input.dispatchKeyEvent",
            {"type": "keyUp", "key": mk, "code": mcode, "windowsVirtualKeyCode": mvk, "modifiers": 0},
            session_id=sid,
        )


async def dispatch_text_input(
    cdp: cdp_session.NativeCDPSession,
    text: str,
    *,
    backend_node_id: int | None = None,
    clear_first: bool = False,
) -> None:
    sid = cdp.active_session_id
    if backend_node_id:
        try:
            await cdp.send("DOM.focus", {"backendNodeId": backend_node_id}, session_id=sid, timeout=4.0)
        except Exception:
            pass

    if clear_first:
        await dispatch_key_chord(cdp, "Control+a")
        await asyncio.sleep(0.02)
        await dispatch_key_chord(cdp, "Backspace")
        await asyncio.sleep(0.02)

    if not text:
        return

    is_ascii_printable = all((32 <= ord(c) < 127) or c in ("\n", "\t") for c in text)
    if is_ascii_printable and len(text) <= 60:
        for ch in text:
            if ch == "\n":
                await dispatch_key_chord(cdp, "Enter")
            elif ch == "\t":
                await dispatch_key_chord(cdp, "Tab")
            else:
                k, code, vk, mods = _char_key_spec(ch)
                if mods & 8:
                    await cdp.send(
                        "Input.dispatchKeyEvent",
                        {"type": "rawKeyDown", "key": "Shift", "code": "ShiftLeft", "windowsVirtualKeyCode": 16, "modifiers": 8},
                        session_id=sid,
                    )
                await cdp.send(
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
                    session_id=sid,
                )
                await asyncio.sleep(random.uniform(0.008, 0.016))
                await cdp.send(
                    "Input.dispatchKeyEvent",
                    {
                        "type": "keyUp",
                        "key": k,
                        "code": code,
                        "windowsVirtualKeyCode": vk,
                        "modifiers": mods,
                    },
                    session_id=sid,
                )
                if mods & 8:
                    await cdp.send(
                        "Input.dispatchKeyEvent",
                        {"type": "keyUp", "key": "Shift", "code": "ShiftLeft", "windowsVirtualKeyCode": 16, "modifiers": 0},
                        session_id=sid,
                    )
            await asyncio.sleep(random.uniform(0.018, 0.045))
    else:
        await cdp.send("Input.insertText", {"text": text}, session_id=sid)


async def dispatch_mouse_drag(
    cdp: cdp_session.NativeCDPSession,
    start: tuple[int | float, int | float],
    end: tuple[int | float, int | float],
    *,
    duration_ms: int = 700,
    jitter_px: float = 0.9,
    overshoot_px: float = 3.0,
    humanize: bool = True,
    waypoints: list[tuple[int | float, int | float]] | None = None,
) -> None:
    """Dispatch a native left-button drag with a human-like trajectory.

    Optional `waypoints` are visited in order between `start` and `end`; the
    trajectory becomes a polyline traversed at a uniform arc-length rate.
    """
    sid = cdp.active_session_id
    sx, sy = start
    ex, ey = end
    anchors: list[tuple[float, float]] = [(float(sx), float(sy))]
    for wp in waypoints or []:
        anchors.append((float(wp[0]), float(wp[1])))
    anchors.append((float(ex), float(ey)))
    seg_lens = [math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(anchors, anchors[1:])]
    path_len = sum(seg_lens) or 1.0
    total_ms = max(120, int(duration_ms))
    last_x: int | float = sx
    last_y: int | float = sy

    def point_at(progress: float) -> tuple[float, float]:
        target = max(0.0, min(1.0, progress)) * path_len
        acc = 0.0
        for (a, b), seg in zip(zip(anchors, anchors[1:]), seg_lens):
            if seg <= 0.0:
                continue
            if target <= acc + seg:
                t = max(0.0, min(1.0, (target - acc) / seg))
                return a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t
            acc += seg
        return anchors[-1]

    async def move(x: float, y: float, buttons: int) -> None:
        nonlocal last_x, last_y
        qx = quantize_coord(x, cdp.css_w, cdp.dpr)
        qy = quantize_coord(y, cdp.css_h, cdp.dpr)
        await cdp.send(
            "Input.dispatchMouseEvent",
            {
                "type": "mouseMoved",
                "x": qx,
                "y": qy,
                "button": "left" if buttons else "none",
                "buttons": buttons,
                "pointerType": "mouse",
            },
            session_id=sid,
        )
        last_x, last_y = qx, qy
        cdp.last_mouse_xy = (qx, qy)

    try:
        if humanize:
            await move(sx - random.uniform(4.0, 10.0), sy + random.uniform(-3.0, 3.0), 0)
            await asyncio.sleep(random.uniform(0.05, 0.09))
        await move(sx, sy, 0)
        await asyncio.sleep(random.uniform(0.04, 0.08) if humanize else 0)
        await cdp.send(
            "Input.dispatchMouseEvent",
            {
                "type": "mousePressed",
                "x": sx,
                "y": sy,
                "button": "left",
                "buttons": 1,
                "clickCount": 1,
                "pointerType": "mouse",
            },
            session_id=sid,
        )
        cdp.mouse_button_down = True
        if humanize:
            await asyncio.sleep(random.uniform(0.08, 0.15))

        if humanize:
            total_ms = int(total_ms * random.uniform(0.85, 1.2))
            steps = max(16, min(80, int(total_ms / 18.0)))
            weights = [random.uniform(0.8, 1.2) for _ in range(steps)]
            scale = (total_ms * 0.80 / 1000.0) / sum(weights)
            profile = random.choice(("ease_in_out", "ease_out", "ease_in", "smoothstep"))
            power = random.uniform(1.6, 2.6)
            pause_idx = random.randint(max(4, steps // 5), max(5, steps - 5))
            pause_sec = random.uniform(0.03, 0.12)
        else:
            steps = max(2, min(60, int(math.ceil(total_ms / 30.0))))
            weights = [1.0] * steps
            scale = (total_ms / 1000.0) / steps

        prev_progress = 0.0
        for index in range(1, steps + 1):
            fraction = index / float(steps)
            if humanize:
                if profile == "ease_in_out":
                    base = 0.5 - 0.5 * math.cos(math.pi * fraction)
                elif profile == "ease_out":
                    base = 1.0 - (1.0 - fraction) ** power
                elif profile == "ease_in":
                    base = fraction ** power
                else:
                    base = fraction * fraction * (3.0 - 2.0 * fraction)
                progress = max(prev_progress, min(1.0, base + random.uniform(-0.006, 0.006)))
                prev_progress = progress
            else:
                progress = fraction
            x, y = point_at(progress)
            if humanize and jitter_px:
                y += math.sin(math.pi * progress) * random.uniform(-jitter_px, jitter_px)
            if index == steps:
                x, y = float(ex), float(ey)
            await move(x, y, 1)
            await asyncio.sleep(max(0.001, weights[index - 1] * scale))
            if humanize and index == pause_idx:
                await asyncio.sleep(pause_sec)

        if humanize and overshoot_px > 0 and random.random() < 0.8:
            overshoot_x = float(ex) + random.uniform(1.0, max(1.0, overshoot_px))
            over_steps = random.randint(2, 3)
            for step in range(1, over_steps + 1):
                await move(float(ex) + (overshoot_x - float(ex)) * step / over_steps, float(ey), 1)
                await asyncio.sleep(random.uniform(0.012, 0.025))
            await asyncio.sleep(random.uniform(0.05, 0.10))
            back_steps = random.randint(3, 5)
            for step in range(1, back_steps + 1):
                await move(overshoot_x + (float(ex) - overshoot_x) * step / back_steps, float(ey), 1)
                await asyncio.sleep(random.uniform(0.015, 0.030))
            await asyncio.sleep(random.uniform(0.02, 0.05))

        if last_x != quantize_coord(float(ex), cdp.css_w, cdp.dpr) or last_y != quantize_coord(float(ey), cdp.css_h, cdp.dpr):
            await move(float(ex), float(ey), 1)
    finally:
        try:
            await asyncio.shield(
                cdp.send(
                    "Input.dispatchMouseEvent",
                    {
                        "type": "mouseReleased",
                        "x": last_x,
                        "y": last_y,
                        "button": "left",
                        "buttons": 0,
                        "clickCount": 1,
                        "pointerType": "mouse",
                    },
                    session_id=sid,
                )
            )
        except Exception:
            pass
        cdp.mouse_button_down = False


async def dispatch_mouse_down(
    cdp: cdp_session.NativeCDPSession,
    x: int | float,
    y: int | float,
    *,
    humanize: bool = True,
) -> None:
    """Press and hold the left mouse button at (x, y) without releasing it."""
    sid = cdp.active_session_id
    qx = quantize_coord(x, cdp.css_w, cdp.dpr)
    qy = quantize_coord(y, cdp.css_h, cdp.dpr)
    if humanize:
        await cdp.send(
            "Input.dispatchMouseEvent",
            {
                "type": "mouseMoved",
                "x": qx,
                "y": qy,
                "button": "none",
                "buttons": 0,
                "pointerType": "mouse",
            },
            session_id=sid,
        )
        await asyncio.sleep(random.uniform(0.04, 0.09))
    await cdp.send(
        "Input.dispatchMouseEvent",
        {
            "type": "mousePressed",
            "x": qx,
            "y": qy,
            "button": "left",
            "buttons": 1,
            "clickCount": 1,
            "pointerType": "mouse",
        },
        session_id=sid,
    )
    cdp.last_mouse_xy = (qx, qy)
    cdp.mouse_button_down = True


async def dispatch_mouse_up(
    cdp: cdp_session.NativeCDPSession,
    x: int | float,
    y: int | float,
) -> None:
    """Release the left mouse button at (x, y)."""
    sid = cdp.active_session_id
    qx = quantize_coord(x, cdp.css_w, cdp.dpr)
    qy = quantize_coord(y, cdp.css_h, cdp.dpr)
    await cdp.send(
        "Input.dispatchMouseEvent",
        {
            "type": "mouseReleased",
            "x": qx,
            "y": qy,
            "button": "left",
            "buttons": 0,
            "clickCount": 1,
            "pointerType": "mouse",
        },
        session_id=sid,
    )
    cdp.last_mouse_xy = (qx, qy)
    cdp.mouse_button_down = False


async def release_mouse_button_safely(cdp: cdp_session.NativeCDPSession) -> None:
    """Best-effort release of a left button left pressed by an aborted action batch."""
    if not getattr(cdp, "mouse_button_down", False):
        return
    try:
        x, y = cdp.last_mouse_xy
        await asyncio.shield(
            cdp.send(
                "Input.dispatchMouseEvent",
                {
                    "type": "mouseReleased",
                    "x": x,
                    "y": y,
                    "button": "left",
                    "buttons": 0,
                    "clickCount": 1,
                    "pointerType": "mouse",
                },
                session_id=cdp.active_session_id,
            )
        )
    except Exception:
        pass
    cdp.mouse_button_down = False
