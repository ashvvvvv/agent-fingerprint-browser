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


@pytest.mark.parametrize("steps,expected", [
    ('[{"type":"type","action_ms":12},{"type":"click","action_ms":25,"checkpoint_ms":9}]',
     {"text_action_ms":12,"click_action_ms":25,"checkpoint_ms":9}),
    ('[{"type":"type","action_ms":12},{"type":"click","action_ms":25}]', None),
    ('[{"type":"type","action_ms":"no"},{"type":"click","action_ms":25,"checkpoint_ms":9}]', None),
])
def test_benchmark_reports_only_well_formed_phase_timings(steps, expected):
    spec = importlib.util.spec_from_file_location("benchmark", ROOT / "scripts/bench_mcp_clicks.py")
    benchmark = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(benchmark)
    result = f"[BATCH_ACT: executed=2/2 | steps={steps}]\n[TIMING: {{}}]"
    if expected is None:
        with pytest.raises(RuntimeError):
            benchmark.workflow_phases(result, 2, checkpoint=True, is_form=True)
    else:
        assert benchmark.workflow_phases(result, 2, checkpoint=True, is_form=True) == expected
