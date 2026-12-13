"""Measure verified form workflows through MCP on a disposable loopback stack."""
import argparse
import asyncio
import os
from pathlib import Path
import sys

from test_workspace_controls_chromium import real_chromium_gateway

ROOT = Path(__file__).resolve().parents[1]


async def benchmark(samples):
    async with real_chromium_gateway() as (env, run_process):
        for scenario in ("form", "keyboard-form", "direct-keyboard-form"):
            job = await run_process(
                sys.executable, str(ROOT / "scripts" / "mcp_local.py"),
                "--gateway-port", str(env.gw_port), "--benchmark-env", "env-01",
                "--scenario", scenario, "--samples", str(samples), "--mode", "none",
                env={**os.environ, "CDP_TOKEN": env.cdp_token},
            )
            try:
                status = await asyncio.wait_for(job.wait(), timeout=120)
                if status:
                    raise RuntimeError(f"{scenario} benchmark exited with {status}")
            finally:
                if job.returncode is None:
                    job.terminate()
                    try:
                        await asyncio.wait_for(job.wait(), timeout=5)
                    except asyncio.TimeoutError:
                        job.kill()
                        await job.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=30)
    args = parser.parse_args()
    if not os.environ.get("FP_TEST_CHROME"):
        parser.error("Set FP_TEST_CHROME to a Chrome for Testing executable.")
    if not 1 <= args.samples <= 100:
        parser.error("--samples must be between 1 and 100.")
    asyncio.run(benchmark(args.samples))
