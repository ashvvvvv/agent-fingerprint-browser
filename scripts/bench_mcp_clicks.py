#!/usr/bin/env python3
"""Measure a disposable, offline button fixture through the real MCP stdio entrypoint."""
import argparse
import asyncio
import base64
import json
import math
from pathlib import Path
import re
import statistics
import sys
import time

FIXTURE = b"""<!doctype html><meta charset=utf-8><title>MCP click benchmark</title>
<style>body{margin:0}button{position:absolute;top:24px;left:24px;width:210px;height:80px}</style>
<button id=b>MCP fixture count 0</button>
<script>let n=0;b.onclick=()=>b.textContent='MCP fixture count '+(++n)+' done';</script>"""
ENTRYPOINT = Path(__file__).resolve().parents[1] / "mcp" / "fp_browser_mcp.py"


async def bench(env_id: str, samples: int, mode: str, *, checkpoint: bool = False) -> dict:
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
            html_url = "data:text/html;base64," + base64.b64encode(FIXTURE).decode()
            await tool("fp_act", actions=[{"type": "new_tab", "url": html_url}])
            verify_count(await tool("fp_observe", mode="compact", max_elements=10), 0)
            fixture_confirmed = True
            click = {"type": "click", "x": 100, "y": 55, "coord_space": "viewport_css"}
            for i in range(samples + 2):
                # Include the suffix so the assertion rejects e.g. 10 when expecting 1.
                action = {**click, "expect": {
                    "accessible_text_contains": f"MCP fixture count {i + 1} done",
                }} if checkpoint else click
                start = time.monotonic()
                result = await tool("fp_act", actions=[action], include_timing=True, observe_after=mode)
                wall_ms = (time.monotonic() - start) * 1000
                match = re.search(r"\[TIMING: (\{.*\})\]", result)
                if "[BATCH_ACT: executed=1/1" not in result or "stopped_at_step=" in result or not match:
                    raise RuntimeError("one completed, timed click was not confirmed")
                if i >= 2:
                    timings.append({**json.loads(match[1]), "wall_ms": wall_ms})
            verify_count(await tool("fp_observe", mode="compact", max_elements=10), samples + 2)
        finally:
            try:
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
        "mode": mode, "checkpoint": checkpoint, "warmup": 2, "samples": len(timings),
        "wall_p95_ms": round(wall[math.ceil(0.95 * len(wall)) - 1], 1),
        "median_ms": {key: round(statistics.median(x[key] for x in timings), 1) for key in timings[0]},
        "clicks_verified": samples + 2, "fixture_closed": fixture_closed, "lease_released": released,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-id", required=True, help="Explicit disposable test workspace; never use a real account.")
    parser.add_argument("--samples", type=int, default=30)
    parser.add_argument("--mode", choices=("receipt", "compact", "none"), default="receipt")
    parser.add_argument("--checkpoint", action="store_true", help="Verify the updated counter after every click.")
    args = parser.parse_args()
    if args.mode == "none" and not args.checkpoint:
        parser.error("--mode none requires --checkpoint to verify each click.")
    if not 1 <= args.samples <= 100:
        parser.error("--samples must be between 1 and 100")
    try:
        print(json.dumps(asyncio.run(bench(args.env_id, args.samples, args.mode, checkpoint=args.checkpoint)), indent=2))
    except RuntimeError as err:
        raise SystemExit(str(err)) from None
    except (TimeoutError, OSError, ValueError):
        raise SystemExit("Benchmark failed; check the workspace and MCP connection.") from None


if __name__ == "__main__":
    main()
