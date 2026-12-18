"""Static validation of batch actions before acquiring a workspace or sending input."""

import math

from . import action_target, constants as const

ACTION_TYPES = (
    "click", "fill", "press", "scroll", "navigate", "wait_until", "type", "hover",
    "set_checked", "move_select", "drag_to", "drag_slider", "activate_button", "scroll_panel", "menu_key",
    "double_click", "triple_click", "middle_click", "right_click",
    "back", "forward", "reload", "new_tab", "switch_tab", "close_popup", "back_or_close_popup", "wait", "dismiss_dialog",
    "repeat", "drag_xy",
)
_POINTER_TARGETS = {"click", "double_click", "triple_click", "middle_click", "right_click", "hover",
                    "type", "fill", "scroll"}
_INTEGER_FIELDS = {"wait": ("ms",), "scroll": ("amount",), "switch_tab": ("tab_index",)}


def action_kind(step, index):
    def bad(message):
        return const.HarnessError(f"Action {index + 1}: {message}", "BAD_REQUEST", 400,
                                 {"action_index": index})

    if not isinstance(step, dict):
        raise bad("must be an object.")
    value = step.get("type") or step.get("action")
    if not isinstance(value, str) or not value.strip():
        raise bad("missing or invalid 'type'.")
    kind = value.strip().lower()
    if kind not in ACTION_TYPES:
        raise bad("unsupported action type; check the fp_act schema.")
    if kind == "repeat":
        # Expanded and validated by fp_harness_pkg.macro before execution.
        return kind
    if kind == "drag_xy":
        try:
            pts = [float(step[f]) for f in ("from_x", "from_y", "to_x", "to_y")]
        except (KeyError, TypeError, ValueError, OverflowError):
            raise bad("drag_xy requires numeric from_x, from_y, to_x, to_y.") from None
        if not all(math.isfinite(v) for v in pts):
            raise bad("drag_xy coordinates must be finite numbers.")
        if str(step.get("coord_space") or "").strip().lower() not in const.VALID_COORD_SPACES:
            raise bad("drag_xy requires coord_space ('viewport_css', 'norm_1000' or 'image_px').")
        if "steps" in step and (type(step["steps"]) is not int or not 2 <= step["steps"] <= 30):
            raise bad("drag_xy 'steps' must be an integer 2..30.")
        return kind

    for field in ({"press": ("key",), "navigate": ("url",)}.get(kind) or ()):
        if not isinstance(step.get(field), str) or not step[field].strip():
            raise bad(f"{kind} requires a non-empty '{field}'.")

    if {"drop_x_percent", "drop_y_percent"} & step.keys() and kind != "drag_to":
        raise bad("drop percentages are only for drag_to.")

    if "control_move" in step and kind not in ("scroll_panel", "menu_key"):
        raise bad("control_move is only for scroll_panel and menu_key.")

    if "button_focus" in step and kind != "activate_button":
        raise bad("button_focus is only for activate_button.")

    if kind == "switch_tab" and not step.get("target_id") and step.get("tab_index") is None:
        raise bad("switch_tab requires 'target_id' or 'tab_index'.")
    if kind == "wait_until":
        timeout = step.get("expect_timeout_ms", const.DEFAULT_WAIT_UNTIL_MS)
        if ("expect" not in step or type(timeout) is not int or not 1 <= timeout <= 8000
                or set(step) - {"type", "action", "expect", "expect_timeout_ms"}):
            raise bad("wait_until requires 'expect', an optional timeout of 1–8000 ms, and no input fields.")

    integer_fields = _INTEGER_FIELDS.get(kind, ())
    if kind in _POINTER_TARGETS - {"type", "fill", "scroll"}:
        integer_fields += ("max_settle_ms",)
    for field in integer_fields:
        raw = step.get(field)
        if raw is not None:
            try:
                int(raw)  # Keep legacy integer-string/coercion behavior.
            except (TypeError, ValueError, OverflowError):
                raise bad(f"'{field}' must be an integer.") from None

    if kind in _POINTER_TARGETS:
        try:
            idx = action_target.parse_reference(step)
        except const.CoordValidationError as exc:
            raise bad(exc.message) from None
        if idx is None and ({"x", "y", "coord_space"} & step.keys()):
            try:
                valid = all(math.isfinite(float(step[axis])) for axis in ("x", "y"))
            except (KeyError, TypeError, ValueError, OverflowError):
                valid = False
            space = step.get("coord_space")
            if not valid or not isinstance(space, str) or space.strip().lower() not in const.VALID_COORD_SPACES:
                raise bad("coordinates require finite x, y and a valid coord_space.")
        elif idx is None and (kind not in ("type", "fill", "scroll") or action_target.TARGET_FIELDS & step.keys()):
            raise bad("target missing; pass a ref, mark, or named x, y and coord_space.")
    return kind
