"""Declarative repeat macros and batch-level output helpers for fp_act."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from . import batch_validation, checkpoints
from . import constants as const

MAX_REPEAT_COUNT = 100
MAX_EXPANDED_STEPS = 60
MAX_REPEAT_DEPTH = 2
MAX_MACRO_MS = 30000
REPEAT_ALLOWED = frozenset({
    "click", "double_click", "triple_click", "middle_click", "right_click", "hover",
    "type", "fill", "press", "scroll", "set_checked", "move_select", "drag_to",
    "drag_slider", "drag_xy", "activate_button", "scroll_panel", "menu_key", "wait", "wait_until",
})


@dataclass
class MacroPlan:
    steps: list[dict[str, Any]]
    origins: list[dict[str, Any]] = field(default_factory=list)
    groups: list[dict[str, Any]] = field(default_factory=list)


def _bad(message: str, index: int | None = None) -> const.HarnessError:
    prefix = f"Action {index + 1}: " if index is not None else ""
    details = {"action_index": index} if index is not None else None
    return const.HarnessError(f"{prefix}{message}", "BAD_REQUEST", 400, details)


def _parse_stop_on(stop_on: Any, index: int | None) -> tuple[dict[str, str], int] | None:
    if stop_on is None:
        return None
    if not isinstance(stop_on, dict) or set(stop_on) - {"expect", "expect_timeout_ms"} or "expect" not in stop_on:
        raise _bad("'stop_on' requires 'expect' and optional 'expect_timeout_ms'.", index)
    timeout = stop_on.get("expect_timeout_ms", 0)
    if type(timeout) is not int or not 0 <= timeout <= 8000:
        raise _bad("'stop_on.expect_timeout_ms' must be an integer 0–8000.", index)
    spec = stop_on["expect"]
    if not checkpoints._valid_expectation(spec):
        raise _bad("Invalid 'stop_on.expect' checkpoint; use the same fields as 'expect'.", index)
    return {key: val.strip() for key, val in spec.items()}, timeout


def _measure(items: list[Any], depth: int) -> int:
    total = 0
    for pos, step in enumerate(items):
        if not isinstance(step, dict):
            raise _bad("must be an object.", pos)
        kind = str(step.get("type") or step.get("action") or "").strip().lower()
        if kind != "repeat":
            total += 1
            continue
        if depth >= MAX_REPEAT_DEPTH:
            raise _bad(f"repeat nesting exceeds depth {MAX_REPEAT_DEPTH}.", pos)
        count = step.get("count")
        if type(count) is not int or not 1 <= count <= MAX_REPEAT_COUNT:
            raise _bad(f"'repeat' requires an integer count of 1–{MAX_REPEAT_COUNT}.", pos)
        extra = set(step) - {"type", "action", "count", "actions", "stop_on"}
        if extra:
            raise _bad(f"'repeat' does not accept fields: {sorted(extra)}.", pos)
        sub = step.get("actions")
        if not isinstance(sub, list) or not sub:
            raise _bad("'repeat' requires a non-empty 'actions' list.", pos)
        _parse_stop_on(step.get("stop_on"), pos)
        total += count * _measure(sub, depth + 1)
    return total


def expand(actions: list[Any], *, max_steps: int = MAX_EXPANDED_STEPS) -> MacroPlan:
    """Flatten `repeat` actions into concrete steps with parallel origin metadata.

    Batches without a top-level repeat pass through untouched so existing
    validation messages and limits stay identical.
    """
    if not any(isinstance(s, dict) and str(s.get("type") or s.get("action") or "").strip().lower() == "repeat"
               for s in actions):
        return MacroPlan(steps=list(actions), origins=[{} for _ in actions])
    limit = max(1, min(100, int(max_steps)))
    total = _measure(actions, 0)
    if total > limit:
        raise _bad(f"batch expands to {total} steps; the limit is {limit}.")
    steps: list[dict[str, Any]] = []
    origins: list[dict[str, Any]] = []
    groups: list[dict[str, Any]] = []

    def emit(items: list[Any], depth: int, chain: tuple[int, ...]) -> None:
        for pos, step in enumerate(items):
            kind = str(step.get("type") or step.get("action") or "").strip().lower()
            if kind != "repeat":
                if depth > 0:
                    leaf = batch_validation.action_kind(step, pos)
                    if leaf not in REPEAT_ALLOWED:
                        raise _bad(f"'{leaf}' is not allowed inside repeat.", pos)
                steps.append(step)
                origins.append({"g": chain} if chain else {})
                continue
            gid = len(groups)
            count = int(step["count"])
            stop_on = _parse_stop_on(step.get("stop_on"), pos)
            groups.append({"id": gid, "count": count, "depth": depth + 1,
                           "stop_on": stop_on[0] if stop_on else None})
            sub = step["actions"]
            before = len(steps)
            emit(sub, depth + 1, chain + (gid,))
            template = list(zip(steps[before:], origins[before:]))
            del steps[before:], origins[before:]
            for _ in range(count):
                for j, (leaf_step, leaf_origin) in enumerate(template):
                    origin = {"g": leaf_origin.get("g", ()), "ends": leaf_origin.get("ends", ()),
                              "stops": leaf_origin.get("stops", ())}
                    if j == len(template) - 1:
                        origin["ends"] = origin["ends"] + (gid,)
                        if stop_on is not None:
                            origin["stops"] = origin["stops"] + (
                                {"group": gid, "expect": stop_on[0], "timeout_ms": stop_on[1]},)
                    steps.append(leaf_step)
                    origins.append(origin)

    emit(actions, 0, ())
    return MacroPlan(steps=steps, origins=origins, groups=groups)


def compact_steps(step_results: list[dict[str, Any]], *, keep: int = 20, max_chars: int = 6000) -> tuple[list[dict[str, Any]], int]:
    """Trim long step summaries: keep the leading entries plus type counts."""
    shown = list(step_results[:keep])
    while shown and len(json.dumps(shown, ensure_ascii=False)) > max_chars:
        shown.pop()
    return shown, len(step_results) - len(shown)


def type_counts(step_results: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in step_results:
        key = str(item.get("type") or "?")
        counts[key] = counts.get(key, 0) + 1
    return counts


def steps_suffix(step_results: list[dict[str, Any]], summary_obj: dict[str, Any]) -> str:
    """Bounded `[BATCH_ACT]` tail: repeat groups, kept steps and omitted counts."""
    shown, omitted = compact_steps(step_results)
    head = ""
    if summary_obj.get("repeat"):
        head = f" | repeat={json.dumps(summary_obj['repeat'], separators=(',', ':'))}"
    if not omitted:
        return f"{head} | steps={json.dumps(shown, ensure_ascii=False)}]"
    summary_obj["steps_omitted"] = omitted
    summary_obj["step_type_counts"] = type_counts(step_results)
    counts = json.dumps(summary_obj["step_type_counts"], separators=(',', ':'))
    return f"{head} | steps={json.dumps(shown, ensure_ascii=False)} | steps_omitted={omitted} step_type_counts={counts}]"


async def after_step(cdp: Any, origin: dict[str, Any], idx: int,
                     group_state: dict[int, dict[str, Any]]) -> tuple[int, str] | None:
    """Evaluate repeat stop_on and count completed iterations after a step."""
    stops = origin.get("stops") or ()
    if stops:
        matched, code = False, ""
        for spec in stops:
            check = await checkpoints.wait_for_page(
                cdp, spec["expect"], refresh=True, timeout_ms=int(spec.get("timeout_ms") or 0))
            if not check.code:
                matched = True
                break
            if check.code != "checkpoint_mismatch":
                code = check.code
                break
        if matched or code:
            if matched:
                for gid in origin.get("ends", ()):
                    group_state[gid]["done"] += 1
            return idx, "repeat_stop_matched" if matched else code
    for gid in origin.get("ends", ()):
        group_state[gid]["done"] += 1
    return None


def finalize_repeat(group_state: dict[int, dict[str, Any]], origins: list[dict[str, Any]],
                    stopped_at_step: int | None, stopped_reason: str | None) -> list[dict[str, Any]]:
    """Attach the stopping reason to the repeat group that was interrupted."""
    if stopped_at_step is not None and stopped_at_step < len(origins):
        for gid in origins[stopped_at_step].get("g", ()):
            state = group_state.get(gid)
            if state and not state["stop"]:
                state["stop"] = "stop_on_matched" if stopped_reason == "repeat_stop_matched" else str(stopped_reason)
    out = []
    for gid, state in group_state.items():
        item: dict[str, Any] = {"group": gid, "iterations": state["done"], "count": state["count"]}
        if state["stop"]:
            item["stop"] = state["stop"]
        out.append(item)
    return out


def merge_ax_text(ax_texts: list[str], *, max_items: int = 80, max_chars: int = 3000) -> str:
    """Deduplicate accessible text and join it into one bounded line."""
    parts: list[str] = []
    seen: set[str] = set()
    size = 0
    for text in ax_texts:
        piece = str(text).strip()
        if not piece or piece in seen:
            continue
        seen.add(piece)
        if len(seen) > max_items or size + len(piece) > max_chars:
            break
        parts.append(piece)
        size += len(piece) + 3
    return "  " + " · ".join(parts) if parts else ""
