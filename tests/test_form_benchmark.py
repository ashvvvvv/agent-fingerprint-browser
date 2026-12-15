import importlib.util
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("benchmark_launcher", ROOT / "scripts/mcp_local.py")
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)


@pytest.fixture
def launch(monkeypatch):
    monkeypatch.setenv("CDP_TOKEN", "test-token")
    launch = Mock()
    monkeypatch.setattr(launcher, "_launch", launch)
    return launch


def test_loopback_launcher_forwards_form_scenario_without_argv_secret(monkeypatch, launch):
    monkeypatch.setattr(sys, "argv", ["mcp_local", "--benchmark-env", "env-test",
                                     "--scenario", "form", "--samples", "8", "--mode", "none"])
    launcher.main()
    launch.assert_called_once()
    args, env = launch.call_args.args
    assert args[:4] == [sys.executable, str(ROOT / "scripts/bench_mcp_clicks.py"), "--env-id", "env-test"]
    assert args[-2:] == ["--scenario", "form"]
    assert args[args.index("--samples") + 1] == "8"
    assert all("test-token" not in a for a in args)
    assert env["FP_BROWSER_PROXY_MODE"] == "direct"
    assert env["FP_BROWSER_CDP_URL"] == "http://127.0.0.1:9224/test-token"
    assert "CDP_TOKEN" not in env


def test_form_flag_requires_explicit_disposable_workspace(monkeypatch, launch):
    monkeypatch.setattr(sys, "argv", ["mcp_local", "--scenario", "form"])
    with pytest.raises(SystemExit) as exc:
        launcher.main()
    assert exc.value.code == 2
    launch.assert_not_called()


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


def keyboard_benchmark():
    spec = importlib.util.spec_from_file_location("benchmark", ROOT / "scripts/bench_mcp_clicks.py")
    benchmark = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(benchmark)
    return benchmark


def test_keyboard_form_uses_no_mouse_action_and_reports_three_phases():
    benchmark = keyboard_benchmark()
    actions = benchmark.form_actions("@e5", "@e8", "sample", keyboard=True)
    assert [action["type"] for action in actions] == ["type", "press", "activate_button"]
    assert actions[0]["focus_mode"] == "element" and actions[0]["ref"] == "@e5"
    assert actions[1]["key"] == "Tab" and actions[2]["ref"] == "@e8"
    result = ('[BATCH_ACT: executed=3/3 | steps=[{"type":"type","action_ms":12},'
              '{"type":"press","action_ms":5},{"type":"activate_button","action_ms":25,"checkpoint_ms":9}]]')
    assert benchmark.workflow_phases(result, 3, checkpoint=True, is_form=True, keyboard=True) == {
        "text_action_ms": 12, "tab_action_ms": 5, "keyboard_activate_ms": 25, "checkpoint_ms": 9,
    }
    with pytest.raises(RuntimeError, match="action types"):
        benchmark.workflow_phases(result.replace("activate_button", "click"), 3, checkpoint=True,
                                  is_form=True, keyboard=True)


@pytest.mark.parametrize("line", ["  MCP form pointer downs 1", "[TAB: data:MCP form pointer downs 0]", ""])
def test_keyboard_form_requires_actual_zero_pointer_counter(line):
    benchmark = keyboard_benchmark()
    title = "Fixture 123"
    expected = "MCP form count 3 saved entry-3 done"
    with pytest.raises(RuntimeError, match="zero pointer"):
        benchmark.verify_form_result(f"[TAB: TITLE: {title}]\n  {expected}\n{line}", title, expected, keyboard=True)
    benchmark.verify_form_result(f"[TAB: TITLE: {title}]\n  {expected}\n  MCP form pointer downs 0",
                                 title, expected, keyboard=True)


def test_loopback_launcher_forwards_keyboard_form(monkeypatch, launch):
    monkeypatch.setattr(sys, "argv", ["mcp_local", "--benchmark-env", "env-test", "--scenario", "keyboard-form"])
    launcher.main()
    launch.assert_called_once()
    assert launch.call_args.args[0][-2:] == ["--scenario", "keyboard-form"]


def test_direct_keyboard_form_skips_tab_but_verifies_expected_button():
    benchmark = keyboard_benchmark()
    actions = benchmark.form_actions("@e5", "@e8", "sample", keyboard=True, direct=True)
    assert [action["type"] for action in actions] == ["type", "activate_button"]
    assert actions[-1]["button_focus"] == "element" and actions[-1]["ref"] == "@e8"
    result = ('[BATCH_ACT: executed=2/2 | steps=[{"type":"type","action_ms":12},'
              '{"type":"activate_button","action_ms":23,"checkpoint_ms":9}]]')
    assert benchmark.workflow_phases(result, 2, checkpoint=True, is_form=True, keyboard=True, direct=True) == {
        "text_action_ms": 12, "keyboard_activate_ms": 23, "checkpoint_ms": 9,
    }
