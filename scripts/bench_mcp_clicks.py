#!/usr/bin/env python3
"""Measure a disposable, offline button or form fixture through the real MCP stdio entrypoint."""
import argparse
import asyncio
import base64
import json
import math
from pathlib import Path
import re
import secrets
import statistics
import sys
import time

FIXTURE = b"""<!doctype html><meta charset=utf-8><title>MCP click benchmark</title>
<style>body{margin:0}button{position:absolute;top:24px;left:24px;width:210px;height:80px}</style>
<button id=b>MCP fixture count 0</button>
<script>let n=0;b.onclick=()=>b.textContent='MCP fixture count '+(++n)+' done';</script>"""
ENTRYPOINT = Path(__file__).resolve().parents[1] / "mcp" / "fp_browser_mcp.py"


def workflow_phases(result: str, expected_steps: int, *, checkpoint: bool, is_form: bool, keyboard: bool = False, direct: bool = False) -> dict:
    match = re.search(r"(?m)^\[BATCH_ACT:[^\n]*? \| steps=(\[.*\])\]$", result)
    if not match:
        raise RuntimeError("benchmark batch phase timings were not returned")
    steps = json.loads(match[1])
    if len(steps) != expected_steps:
        raise RuntimeError("benchmark batch has unexpected steps")
    if keyboard:
        expected_types = ["type", "activate_button"] if direct else ["type", "press", "activate_button"]
        if [step.get("type") for step in steps] != expected_types:
            raise RuntimeError("keyboard benchmark returned unexpected action types")
    try:
        activation = "keyboard_activate_ms" if keyboard else "click_action_ms"
        times = {activation: steps[-1]["action_ms"]}
        if keyboard and not direct:
            times["tab_action_ms"] = steps[1]["action_ms"]
        if is_form:
            times["text_action_ms"] = steps[0]["action_ms"]
        if checkpoint:
            times["checkpoint_ms"] = steps[-1]["checkpoint_ms"]
    except KeyError:
        raise RuntimeError("benchmark batch is missing phase timings") from None
    if any(type(n) not in (int, float) or not math.isfinite(n) or n < 0 for n in times.values()):
        raise RuntimeError("benchmark batch has invalid phase timings")
    return times


def form_actions(field_ref: str, save_ref: str, value: str, *, keyboard: bool, direct: bool = False) -> list[dict]:
    actions = [{"type": "type", "ref": field_ref, "text": value, "text_mode": "insert", "focus_mode": "element"}]
    if keyboard and not direct:
        actions.append({"type": "press", "key": "Tab"})
    activate = {"type": "activate_button" if keyboard else "click", "ref": save_ref}
    if keyboard and direct:
        activate["button_focus"] = "element"
    actions.append(activate)
    return actions


def verify_form_result(observation: str, title: str, expected: str, *, keyboard: bool) -> None:
    lines = [line.strip() for line in observation.splitlines() if not line.startswith("[TAB:")]
    if title not in observation or expected not in lines:
        raise RuntimeError("final form identity, value or counter not confirmed")
    if keyboard and "MCP form pointer downs 0" not in lines:
        raise RuntimeError("keyboard benchmark did not confirm zero pointer presses")


async def bench(env_id: str, samples: int, mode: str, *, checkpoint: bool = False, scenario: str = 'click') -> dict:
    if scenario not in ("click", "form", "keyboard-form", "direct-keyboard-form"):
        raise ValueError("Unknown benchmark scenario")
    direct = scenario == "direct-keyboard-form"
    keyboard = direct or scenario == "keyboard-form"
    is_form = scenario != "click"
    checkpoint = checkpoint or is_form
    title = f"MCP form benchmark {secrets.token_hex(5)}"
    fixture = ((ENTRYPOINT.parents[1] / "tests" / "fixtures" / "bench_form.html").read_bytes()
               .replace(b"__BENCH_TITLE__", title.encode())) if is_form else FIXTURE

    process = await asyncio.create_subprocess_exec(
        sys.executable, "-u", str(ENTRYPOINT),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    seq = 0

    async def rpc(method: str, params=None, *, notification=False):
        nonlocal seq
        seq += 1
        msg = {"jsonrpc": "2.0", "method": method}
        if not notification:
            msg["id"] = seq
        if params is not None:
            msg["params"] = params
        process.stdin.write(json.dumps(msg).encode() + b"\n")
        await process.stdin.drain()
        if notification:
            return {}
        while True:
            line = await asyncio.wait_for(process.stdout.readline(), 45)
            if not line:
                raise RuntimeError(f"MCP exited during {method}")
            result = json.loads(line)
            if result.get("id") == seq:
                if not isinstance(result.get("result"), dict):
                    raise RuntimeError(f"invalid MCP result from {method}")
                return result["result"]

    async def tool(name: str, **args) -> str:
        result = await rpc("tools/call", {"name": name, "arguments": {"env_id": env_id, **args}})
        if result.get("isError"):
            raise RuntimeError(f"{name} returned a tool error")
        return "\n".join(b.get("text", "") for b in result.get("content", []) if b.get("type") == "text")

    def verify_count(text: str, count: int):
        if not re.search(r"(?m)^(?!.*data:).*MCP fixture count " + str(count) + r"(?!\d)", text):
            raise RuntimeError("fixture identity or expected click count not confirmed")

    claimed = False
    fixture_confirmed = False
    fixture_closed = False
    released = False
    timings = []
    try:
        try:
            await rpc("initialize", {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "mcp-click-benchmark", "version": "1"},
            })
            await rpc("notifications/initialized", notification=True)
            await tool("fp_claim_env", owner="mcp-click-benchmark", ttl_sec=90)
            claimed = True
            html_url = "data:text/html;base64," + base64.b64encode(fixture).decode()
            start = time.monotonic()
            await tool("fp_act", actions=[{"type": "new_tab", "url": html_url}], observe_after="none")
            fixture_open_ms = (time.monotonic() - start) * 1000
            initial = await tool("fp_observe", mode="compact", max_elements=10, full_ax=is_form)
            if is_form:
                fixture_confirmed = title in initial
                if not fixture_confirmed or "MCP form count 0 ready" not in initial:
                    raise RuntimeError("form fixture identity not confirmed")
            else:
                verify_count(initial, 0)
                fixture_confirmed = True
            click = {"type": "click", "x": 100, "y": 55, "coord_space": "viewport_css"}
            for i in range(samples + 2):
                start = time.monotonic()
                initial_observe_ms = 0.0
                expected = f"MCP fixture count {i + 1} done"
                actions = [click]
                if is_form:
                    observed = await tool("fp_observe", mode="compact", max_elements=10)
                    initial_observe_ms = (time.monotonic() - start) * 1000
                    field = re.search(r'(@e\d+) \[textbox\] "Benchmark text"', observed)
                    save = re.search(r'(@e\d+) \[button\] "Benchmark save"', observed)
                    if title not in observed or not field or not save:
                        raise RuntimeError("missing observed form controls")
                    value = f"entry-{i + 1}"
                    expected = f"MCP form count {i + 1} saved {value} done"
                    actions = form_actions(field[1], save[1], value, keyboard=keyboard, direct=direct)
                if checkpoint:
                    actions[-1] = {**actions[-1], "expect": {"accessible_text_contains": expected}}
                result = await tool("fp_act", actions=actions, include_timing=True, observe_after=mode)
                wall_ms = (time.monotonic() - start) * 1000
                match = re.search(r"\[TIMING: (\{.*\})\]", result)
                if (f"[BATCH_ACT: executed={len(actions)}/{len(actions)}" not in result
                        or "stopped_at_step=" in result or not match):
                    raise RuntimeError("timed workflow completion was not confirmed")
                phases = workflow_phases(result, len(actions), checkpoint=checkpoint, is_form=is_form, keyboard=keyboard, direct=direct)
                if i >= 2:
                    timings.append({**json.loads(match[1]), **phases,
                                    "initial_observe_ms": initial_observe_ms, "wall_ms": wall_ms})
            final = await tool("fp_observe", mode="compact", max_elements=10, full_ax=True)
            if is_form:
                verify_form_result(final, title, expected, keyboard=keyboard)
            else:
                verify_count(final, samples + 2)
        finally:
            try:
                if fixture_confirmed and keyboard:
                    current = await tool("fp_observe", mode="compact", max_elements=10)
                    fixture_confirmed = title in current
                if fixture_confirmed:
                    result = await tool("fp_act", actions=[{"type": "back_or_close_popup"}], observe_after="none")
                    fixture_closed = bool(re.search(r'"closed_popup":\s*true', result))
            finally:
                if claimed:
                    released = bool(json.loads(await tool("fp_release_env")).get("released"))
    finally:
        if process.returncode is None:
            process.terminate()
            await process.wait()
    if not fixture_closed or not released:
        raise RuntimeError("fixture or lease cleanup was not confirmed")
    wall = sorted(sample["wall_ms"] for sample in timings)
    return {
        "scenario": scenario, "mode": mode, "checkpoint": checkpoint, "fixture_open_ms": round(fixture_open_ms, 1), "warmup": 2, "samples": len(timings),
        "wall_p95_ms": round(wall[math.ceil(0.95 * len(wall)) - 1], 1),
        "median_ms": {key: round(statistics.median(x[key] for x in timings), 1) for key in timings[0]},
        **({"saves_verified": samples + 2, "pointer_presses": 0} if keyboard else {"clicks_verified": samples + 2}),
        "fixture_closed": fixture_closed, "lease_released": released,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-id", required=True, help="Explicit disposable test workspace; never use a real account.")
    parser.add_argument("--samples", type=int, default=30)
    parser.add_argument("--mode", choices=("receipt", "compact", "none"), default="receipt")
    parser.add_argument("--checkpoint", action="store_true", help="Verify the updated counter after every click.")
    parser.add_argument("--scenario", choices=("click", "form", "keyboard-form", "direct-keyboard-form"), default="click")
    args = parser.parse_args()
    if args.mode == "none" and not args.checkpoint and args.scenario == "click":
        parser.error("--mode none requires --checkpoint to verify each click.")
    if not 1 <= args.samples <= 100:
        parser.error("--samples must be between 1 and 100")
    try:
        print(json.dumps(asyncio.run(bench(args.env_id, args.samples, args.mode, checkpoint=args.checkpoint, scenario=args.scenario)), indent=2))
    except RuntimeError as err:
        raise SystemExit(str(err)) from None
    except (TimeoutError, OSError, ValueError):
        raise SystemExit("Benchmark failed; check the workspace and MCP connection.") from None


if __name__ == "__main__":
    main()
