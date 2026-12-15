#!/usr/bin/env python3
"""Launch MCP or its benchmark next to the existing host-loopback gateway."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def _launch(command: list[str], env: dict[str, str]) -> None:
    if os.name == "nt":
        # Windows execve can crash. Pass the client's pipes directly to the child.
        status = subprocess.run(
            command, env=env, stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr,
        ).returncode
        # SystemExit needs a signed C int, including for Windows exception codes.
        raise SystemExit(status if status < 0x80000000 else status - 0x100000000)
    os.execve(command[0], command, env)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway-port", type=int, default=9224, help="Local published port of fp-gateway.")
    parser.add_argument("--benchmark-env", help="Run the benchmark on an explicitly selected disposable workspace.")
    parser.add_argument("--samples", type=int, default=30)
    parser.add_argument("--mode", choices=("receipt", "compact", "none"), default="receipt")
    parser.add_argument("--checkpoint", action="store_true", help="Verify each benchmark click.")
    parser.add_argument("--scenario", choices=("click", "form", "keyboard-form", "direct-keyboard-form"), default="click")
    args = parser.parse_args()
    if (args.checkpoint or args.scenario != "click") and not args.benchmark_env:
        parser.error("--checkpoint and form scenarios require --benchmark-env.")
    if not 1 <= args.gateway_port <= 65535:
        parser.error("--gateway-port must be between 1 and 65535")
    token = os.environ.get("CDP_TOKEN", "")
    if not re.fullmatch(r"[A-Za-z0-9._~-]+", token) or token in (".", ".."):
        parser.error("Set the existing gateway's CDP_TOKEN in the process environment.")
    env = dict(os.environ, FP_BROWSER_PROXY_MODE="direct",
               FP_BROWSER_CDP_URL=f"http://127.0.0.1:{args.gateway_port}/{token}")
    env.pop("CDP_TOKEN", None)
    if args.benchmark_env:
        argv = [str(ROOT / "scripts/bench_mcp_clicks.py"), "--env-id", args.benchmark_env,
                "--samples", str(args.samples), "--mode", args.mode, "--scenario", args.scenario]
        if args.checkpoint:
            argv.append("--checkpoint")
    else:
        argv = [str(ROOT / "mcp/fp_browser_mcp.py")]
    _launch([sys.executable, *argv], env)


if __name__ == "__main__":
    main()
