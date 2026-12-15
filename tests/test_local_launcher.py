"""Exercise the launcher without starting a gateway or running a real benchmark."""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import Mock

import pytest

LAUNCHER = Path(__file__).resolve().parents[1] / "scripts/mcp_local.py"


@pytest.fixture
def launcher():
    spec = importlib.util.spec_from_file_location("local_launcher", LAUNCHER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # Keep platform overrides and process mocks local to this module.
    module.os = Mock()
    module.subprocess = Mock()
    return module


def test_posix_replaces_launcher(launcher):
    launcher.os.name = "posix"
    command = [sys.executable, "/some path/mcp.py"]
    env = {"FP_BROWSER_PROXY_MODE": "direct"}
    launcher._launch(command, env)
    launcher.os.execve.assert_called_once_with(sys.executable, command, env)
    launcher.subprocess.run.assert_not_called()


def test_windows_preserves_exception_status(launcher):
    launcher.os.name = "nt"
    launcher.subprocess.run.return_value.returncode = 0xC0000005
    command = [sys.executable, "mcp.py"]
    env = {"FP_BROWSER_PROXY_MODE": "direct"}
    with pytest.raises(SystemExit) as exc:
        launcher._launch(command, env)
    assert exc.value.code == -1073741819  # signed 0xC0000005
    launcher.subprocess.run.assert_called_once_with(
        command, env=env, stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr,
    )
    launcher.os.execve.assert_not_called()


@pytest.mark.parametrize("target, flags, expected_args, status", [
    ("mcp/fp_browser_mcp.py", [], [], 0),
    ("scripts/bench_mcp_clicks.py",
     ["--benchmark-env", "测试 & sample", "--scenario", "direct-keyboard-form",
      "--mode", "none", "--samples", "5", "--checkpoint"],
     ["--env-id", "测试 & sample", "--samples", "5", "--mode", "none",
      "--scenario", "direct-keyboard-form", "--checkpoint"], 37),
])
def test_launcher_with_offline_child(tmp_path, target, flags, expected_args, status):
    root = tmp_path / "本地 MCP & benchmark"
    script = root / "scripts/mcp_local.py"
    script.parent.mkdir(parents=True)
    shutil.copyfile(LAUNCHER, script)
    child = root / target
    child.parent.mkdir(exist_ok=True)
    child.write_text(f"""\
import os, sys
assert sys.argv[1:] == {expected_args!r}
assert 'CDP_TOKEN' not in os.environ
assert os.environ['FP_BROWSER_PROXY_MODE'] == 'direct'
assert os.environ['FP_BROWSER_CDP_URL'] == 'http://127.0.0.1:12345/offline-token'
sys.stdout.buffer.write(sys.stdin.buffer.read())
sys.stderr.buffer.write(b'diagnostic')
raise SystemExit({status})
""", encoding="utf-8")
    data = b"stdio\r\n\x00\xff\n"
    result = subprocess.run(
        [sys.executable, str(script), "--gateway-port", "12345", *flags], cwd=tmp_path,
        env=dict(os.environ, CDP_TOKEN="offline-token", FP_BROWSER_PROXY_MODE="env",
                 FP_BROWSER_CDP_URL="http://invalid.test"),
        input=data, capture_output=True, timeout=10,
    )
    assert result.returncode == status, result.stderr
    assert result.stdout == data
    assert result.stderr == b"diagnostic"
