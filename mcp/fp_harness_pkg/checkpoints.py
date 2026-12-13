"""Restrained read-only assertions for explicit, short action batches."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from . import constants as const
from . import observation as obs

_FIELDS = frozenset({"origin", "title_contains", "accessible_text_contains"})


@dataclass(frozen=True)
class CheckpointResult:
    code: str | None = None
    gate_reason: str | None = None
    unmatched: tuple[str, ...] = ()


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
        if not isinstance(spec, dict) or not spec or set(spec) - _FIELDS or any(
            not isinstance(v, str) or not v.strip() or len(v) > 240 for v in spec.values()
        ) or ("origin" in spec and _origin(spec["origin"], origin_only=True) is None):
            raise const.HarnessError(
                f"Invalid checkpoint at action {i + 1}; use origin, title_contains or accessible_text_contains.",
                "BAD_REQUEST", 400,
            )
        result[i] = {key: val.strip() for key, val in spec.items()}
    return result


def _contains_ax_name(snapshot: dict, expected: str) -> bool:
    """Check all exposed AX names, not the truncated observation summary."""
    needle = expected.casefold()
    nodes = snapshot.get("nodes")
    if not isinstance(nodes, list):
        return False
    for node in nodes:
        if not isinstance(node, dict) or node.get("ignored"):
            continue
        name = node.get("name")
        value = name.get("value") if isinstance(name, dict) else None
        if isinstance(value, str) and needle in value.casefold():
            return True
    return False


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
    _, labels = obs._parse_ax_map(snapshot)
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
    if "accessible_text_contains" in spec and not _contains_ax_name(snapshot, spec["accessible_text_contains"]):
        missing.append("accessible_text_contains")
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
    while (remaining := deadline - loop.time()) > 0:
        if cdp.open_dialogs:
            return CheckpointResult("js_dialog_opened")
        if initial != identity():
            return CheckpointResult("checkpoint_page_changed")
        try:
            result = await asyncio.wait_for(check_page(cdp, spec, refresh=refresh), timeout=remaining)
        except TimeoutError:
            break
        if initial != identity():
            return CheckpointResult("checkpoint_page_changed")
        if result.code != "checkpoint_mismatch" or "origin" in result.unmatched:
            return result
        unmatched = result.unmatched
        refresh = True  # detect changes between polls, not just during a poll
        await asyncio.sleep(min(0.18, max(0, deadline - loop.time())))
    return CheckpointResult("checkpoint_timeout", unmatched=unmatched)
