"""Compare default and three-step MCP wheel calls on an offline Chromium page."""
import argparse
import asyncio
import base64
import json
import math
import os
from pathlib import Path
import re
import statistics
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = b"""<!doctype html><meta charset=utf-8><title>MCP wheel benchmark</title>
<style>
body { margin: 0; height: calc(100vh + 1200px) }
section { position: fixed; top: 24px; left: 24px; width: 320px; height: 400px; overflow-y: auto }
section div { height: 1600px }
</style>
<section role="region" aria-label="Wheel panel"><div>Scrollable content</div></section>"""
ROOT_POINT = {"coord_space": "viewport_css", "x": 600, "y": 240}
DELTA = 120
WARMUP_PAIRS = 2


def compact_state(text):
    root = re.search(r"(?m)^\[ROOT_SCROLL: x=0(?:\.0+)? y=(\d+)(?:\.0+)? CSS px\]$", text)
    panel = re.search(r'''(?m)^(@e\d+) \[region\] ["']Wheel panel["'] '''
                      r"\[(?:\w+,)*scroll-y=(\d+)/1200(?:,\w+)*\]", text)
    if "| TITLE: MCP wheel benchmark |" not in text or not root or not panel:
        raise RuntimeError(f"Missing fixture or unexpected compact scroll state: {text[:800]}")
    return {"root": int(root[1]), "region": int(panel[2])}, panel[1]


def percentiles(values):
    return {"p50_ms": round(statistics.median(values), 2),
            "p95_ms": round(sorted(values)[math.ceil(0.95 * len(values)) - 1], 2)}


async def measure(tool, samples):
    expected, ref = compact_state(await tool("fp_observe", mode="compact"))
    if any(expected.values()):
        raise RuntimeError(f"Expected a fresh page at zero, got {expected}")

    async def scroll(target, dy, steps):
        nonlocal ref
        point = ROOT_POINT if target == "root" else {"ref": ref}
        action = {"type": "scroll", **point, "delta_y": dy}
        if steps == 3:
            action["wheel_steps"] = 3
        start = time.perf_counter()
        await tool("fp_act", actions=[action], observe_after="none")
        elapsed_ms = (time.perf_counter() - start) * 1000

        # Allow compositor lag outside the timer. Retry reads only, never the wheel.
        expected[target] += dy
        other = "region" if target == "root" else "root"
        deadline = time.monotonic() + 1.0
        while True:
            actual, ref = compact_state(await tool("fp_observe", mode="compact"))
            if actual == expected:
                return elapsed_ms
            if actual[other] != expected[other] or time.monotonic() >= deadline:
                raise RuntimeError(f"{target} dy={dy} steps={steps}: expected {expected}, got {actual}")
            await asyncio.sleep(0.025)

    # Start both scrollers below the top so clamping cannot hide excess upward motion.
    for target in expected:
        await scroll(target, 60, 1)
    report = {
        "timing": "one fp_act stdio round trip including settle, observe_after=none, excluding fp_observe",
        "samples_per_variant": samples, "warmup_pairs_per_target": WARMUP_PAIRS, "delta_y_css_px": DELTA,
    }
    for target in expected:
        times = {1: [], 3: []}
        for i in range(-WARMUP_PAIRS, samples):
            # AB then BA: each pair goes down and back from the same baseline.
            order = (1, 3) if i % 2 == 0 else (3, 1)
            for steps, dy in zip(order, (DELTA, -DELTA)):
                ms = await scroll(target, dy, steps)
                if i >= 0:
                    times[steps].append(ms)
        report[target] = {"default": percentiles(times[1]), "wheel_steps=3": percentiles(times[3])}
    return report


async def run(proc, samples):
    seq = 0

    async def rpc(method, params):
        nonlocal seq
        seq += 1
        request = {"jsonrpc": "2.0", "id": seq, "method": method, "params": params}
        proc.stdin.write(json.dumps(request).encode() + b"\n")
        await proc.stdin.drain()
        line = await asyncio.wait_for(proc.stdout.readline(), 30)
        if not line:
            raise RuntimeError(f"MCP exited during {method}")
        reply = json.loads(line)
        if reply.get("id") != seq or "error" in reply or "result" not in reply:
            raise RuntimeError(f"Invalid MCP reply for {method}: {reply.get('error')}")
        return reply["result"]

    async def tool(name, **kwargs):
        result = await rpc("tools/call", {"name": name, "arguments": {"env_id": "env-01", **kwargs}})
        text = "\n".join(item["text"] for item in result["content"] if item["type"] == "text")
        if result.get("isError"):
            raise RuntimeError(f"{name} failed: {text[:400]}")
        if name == "fp_act" and ("[BATCH_ACT: executed=1/1 |" not in text or "stopped_at_step=" in text):
            raise RuntimeError(f"Incomplete action: {text[:400]}")
        return text

    await rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                             "clientInfo": {"name": "wheel-benchmark", "version": "1"}})
    proc.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
    await tool("fp_claim_env", owner="wheel-benchmark", ttl_sec=90)
    try:
        url = "data:text/html;base64," + base64.b64encode(FIXTURE).decode()
        await tool("fp_act", actions=[{"type": "new_tab", "url": url}], observe_after="none")
        try:
            return await measure(tool, samples)
        finally:
            closed = await tool("fp_act", actions=[{"type": "close_popup"}], observe_after="none")
            if not re.search(r'"closed_popup":\s*true', closed):
                raise RuntimeError("Fixture tab closure not confirmed")
    finally:
        if not json.loads(await tool("fp_release_env")).get("released"):
            raise RuntimeError("Lease release not confirmed")


async def benchmark(samples):
    from test_workspace_controls_chromium import real_chromium_gateway

    async with real_chromium_gateway() as (env, real_exec):
        proc = await real_exec(
            sys.executable, str(ROOT / "scripts" / "mcp_local.py"), "--gateway-port", str(env.gw_port),
            env={**os.environ, "CDP_TOKEN": env.cdp_token},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        )
        try:
            return await run(proc, samples)
        finally:
            proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), 10)
            except asyncio.TimeoutError:
                if proc.returncode is None:
                    proc.kill()
                await proc.wait()
                raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=30, help="Timed calls per target and variant (default 30)")
    args = parser.parse_args()
    if not 1 <= args.samples <= 100:
        parser.error("--samples must be between 1 and 100.")
    if not os.environ.get("FP_TEST_CHROME"):
        parser.error("Set FP_TEST_CHROME to a Chrome for Testing executable.")
    print(json.dumps(asyncio.run(benchmark(args.samples)), indent=2))
