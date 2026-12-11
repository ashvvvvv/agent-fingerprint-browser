import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("benchmark_launcher", ROOT / "scripts/mcp_local.py")
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)


def test_loopback_launcher_forwards_form_scenario_without_argv_secret(monkeypatch):
    monkeypatch.setenv("CDP_TOKEN", "test-token")
    monkeypatch.setattr(sys, "argv", ["mcp_local", "--benchmark-env", "env-test",
                                     "--scenario", "form", "--samples", "8", "--mode", "none"])
    calls = []
    monkeypatch.setattr(launcher.os, "execve", lambda exe, command, env: calls.append((exe, command, env)))
    launcher.main()
    _, args, env = calls[0]
    assert args[-2:] == ["--scenario", "form"]
    assert args[args.index("--samples") + 1] == "8"
    assert all("test-token" not in a for a in args)
    assert env["FP_BROWSER_PROXY_MODE"] == "direct"
    assert env["FP_BROWSER_CDP_URL"] == "http://127.0.0.1:9224/test-token"
    assert "CDP_TOKEN" not in env


def test_form_flag_requires_explicit_disposable_workspace(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["mcp_local", "--scenario", "form"])
    with pytest.raises(SystemExit) as exc:
        launcher.main()
    assert exc.value.code == 2
