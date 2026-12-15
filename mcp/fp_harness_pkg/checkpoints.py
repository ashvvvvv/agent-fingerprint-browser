"""Restrained read-only assertions for explicit, short action batches."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlsplit

from . import constants as const
from . import observation as obs

_TEXT_FIELDS = ("accessible_text_contains", "accessible_text_equals")
_FAILURE = "fail_if_accessible_text_equals"
_FIELDS = frozenset({"origin", "title_contains", *_TEXT_FIELDS, _FAILURE})


@dataclass(frozen=True)
class CheckpointResult:
    code: str | None = None
    gate_reason: str | None = None
    unmatched: tuple[str, ...] = ()
    reads: int = 1


def text_condition(spec: dict[str, str]) -> dict[str, str]:
    """Use the same positive text match for keyboard preflight and readback."""
    return {key: spec[key].strip() for key in _TEXT_FIELDS if key in spec}


def _origin(url: str, *, origin_only: bool = False) -> tuple[str, str, int] | None:
    try:
        p = urlsplit(url)
        if p.scheme not in ("http", "https") or not p.hostname or p.username is not None or p.password is not None:
            return None
        if origin_only and (p.path not in ("", "/") or p.query or p.fragment):
            return None
        port = p.port
        return p.scheme, p.hostname.lower(), port if port is not None else (443 if p.scheme == "https" else 80)
    except ValueError:
        return None


def _valid_expectation(spec: Any) -> bool:
    if not isinstance(spec, dict) or not spec or spec.keys() - _FIELDS:
        return False
    if any(not isinstance(v, str) or not v.strip() or len(v) > 240 for v in spec.values()):
        return False
    if "origin" in spec and _origin(spec["origin"].strip(), origin_only=True) is None:
        return False
    positive = text_condition(spec)
    if len(positive) > 1:
        return False
    if _FAILURE not in spec:
        return True
    # A stable origin/title alone would pass before an async result appeared.
    failure = spec[_FAILURE].strip()
    if "accessible_text_equals" in positive:
        return failure != positive["accessible_text_equals"]
    return "accessible_text_contains" in positive and failure.casefold() != positive["accessible_text_contains"].casefold()


def collect_checkpoints(actions: list[dict[str, Any]]) -> dict[int, dict[str, str]]:
    """Validate all checkpoint instructions before the batch can send input."""
    result = {}
    for i, step in enumerate(actions):
        if not isinstance(step, dict):
            continue
        kind = str(step.get("type") or step.get("action") or "").strip().lower()
        if "focus_mode" in step:
            focus = step["focus_mode"]
            if kind not in ("fill", "type") or focus not in ("pointer", "element") or (
                focus == "element" and (
                    step.get("text_mode") != "insert" or not step.get("ref") or
                    any(key in step for key in ("x", "y", "coord_space", "mark"))
                )
            ):
                raise const.HarnessError(
                    f"Invalid focus_mode at action {i + 1}; element requires a field ref and text_mode=insert.",
                    "BAD_REQUEST", 400,
                )
        if "text_mode" in step:
            inp = step.get("text") if step.get("text") is not None else (step.get("value") or "")
            mode = step["text_mode"]
            if kind not in ("type", "fill") or mode not in ("keys", "insert") or (
                mode == "insert" and any(ord(ch) < 32 or ord(ch) == 127 for ch in str(inp))
            ):
                raise const.HarnessError(
                    f"Invalid text_mode at action {i + 1}; insert is for printable text only.",
                    "BAD_REQUEST", 400,
                )
        if "expect_timeout_ms" in step:
            timeout = step["expect_timeout_ms"]
            if "expect" not in step or type(timeout) is not int or not 0 <= timeout <= 8000:
                raise const.HarnessError(
                    f"Invalid expect_timeout_ms at action {i + 1}; use 0–8000 ms with expect.", "BAD_REQUEST", 400,
                )
        if "expect" not in step:
            continue
        spec = step["expect"]
        if not _valid_expectation(spec):
            raise const.HarnessError(
                f"Invalid checkpoint at action {i + 1}. Use origin, title_contains and/or one of "
                "accessible_text_contains or accessible_text_equals. A failure label needs a distinct positive text condition.",
                "BAD_REQUEST", 400,
            )
        result[i] = {key: val.strip() for key, val in spec.items()}
    return result


def _inspect_labels(snapshot: dict, spec: dict[str, str]) -> tuple[list[str], bool, bool]:
    """Scan names once. Match beyond the summary without building a DOM index per poll."""
    contains = spec.get("accessible_text_contains", "").casefold()
    exact = spec.get("accessible_text_equals")
    failure = spec.get(_FAILURE)
    matched = not contains and exact is None
    failed = False
    labels = []
    nodes = snapshot.get("nodes")
    for node in nodes if isinstance(nodes, list) else ():
        if not isinstance(node, dict) or node.get("ignored"):
            continue
        name = node.get("name")
        value = name.get("value") if isinstance(name, dict) else None
        if not isinstance(value, str) or not (value := value.strip()):
            continue
        if len(labels) < 160:
            labels.append(value[:120])
        if value == failure:
            failed = True
        if not matched:
            matched = value == exact if exact is not None else contains in value.casefold()
        if len(labels) == 160 and (failed or (matched and failure is None)):
            break
    return labels, matched, failed


async def check_page(cdp, spec: dict[str, str], *, refresh: bool) -> CheckpointResult:
    def identity():
        return (cdp.active_session_id, cdp.active_target_id, cdp.active_loader_id, cdp.active_url)

    if cdp.open_dialogs:
        return CheckpointResult("js_dialog_opened")
    sid, target, loader, url = initial = identity()
    if not sid or not target or target not in cdp.known_pages:
        if refresh:
            await cdp.refresh_tab_list()
            return await check_page(cdp, spec, refresh=False)
        return CheckpointResult("checkpoint_no_active_page")

    # Read-only: request the tab metadata and AX tree in the same round trip.
    # Never match AX from one document against the URL/title of another.
    async def read_ax():
        return await cdp.send("Accessibility.getFullAXTree", session_id=sid, timeout=8.0)

    if refresh:
        tasks = [asyncio.create_task(read_ax()), asyncio.create_task(cdp.refresh_tab_list())]
        try:
            snapshot, _ = await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
    else:
        snapshot = await read_ax()

    if cdp.open_dialogs:
        return CheckpointResult("js_dialog_opened")
    if initial != identity() or target not in cdp.known_pages:
        return CheckpointResult("checkpoint_page_changed")
    labels, matched, failed = _inspect_labels(snapshot, spec)
    gate, reason = obs.detect_passive_compliance_gate(url, cdp.active_title, labels, [])
    if gate == "handoff_required":
        # Preserve the same local gate signal as a normal observation, even
        # when this batch requested no trailing snapshot.
        cdp.last_compliance_gate = gate
        cdp.last_compliance_reason = reason
        cdp.last_ax_texts = labels[:160]
        cdp._last_compliance_url = url.split("#", 1)[0]
        return CheckpointResult("compliance_gate_blocked", gate_reason=reason)
    missing = []
    if "origin" in spec and _origin(url) != _origin(spec["origin"], origin_only=True):
        missing.append("origin")
    if "title_contains" in spec and spec["title_contains"].casefold() not in cdp.active_title.casefold():
        missing.append("title_contains")
    if failed and "origin" not in missing:
        return CheckpointResult("checkpoint_failed", unmatched=tuple(missing))
    if not matched:
        missing.extend(key for key in _TEXT_FIELDS if key in spec)
    return CheckpointResult("checkpoint_mismatch" if missing else None, unmatched=tuple(missing))


async def wait_for_page(cdp, spec: dict[str, str], *, refresh: bool, timeout_ms: int = 0) -> CheckpointResult:
    """Retry only the observation, never the action that preceded it."""
    if timeout_ms == 0:
        return await check_page(cdp, spec, refresh=refresh)

    def identity():
        return cdp.active_session_id, cdp.active_target_id, cdp.active_loader_id, cdp.active_url

    initial = identity()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_ms / 1000
    unmatched: tuple[str, ...] = ()
    reads = 0
    while (remaining := deadline - loop.time()) > 0:
        if cdp.open_dialogs:
            return CheckpointResult("js_dialog_opened", reads=reads)
        if initial != identity():
            return CheckpointResult("checkpoint_page_changed", reads=reads)
        try:
            reads += 1
            result = await asyncio.wait_for(check_page(cdp, spec, refresh=refresh), timeout=remaining)
        except TimeoutError:
            break
        if initial != identity():
            return CheckpointResult("checkpoint_page_changed", reads=reads)
        if result.code != "checkpoint_mismatch" or "origin" in result.unmatched:
            return replace(result, reads=reads)
        unmatched = result.unmatched
        refresh = True  # detect changes between polls, not just during a poll
        # Catch quick saves earlier, then cap the rate for long waits.
        await asyncio.sleep(min(0.06 * reads, 0.18, max(0, deadline - loop.time())))
    return CheckpointResult("checkpoint_timeout", unmatched=unmatched, reads=reads)
