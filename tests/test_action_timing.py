from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import asyncio
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
from fp_harness_pkg import harness


def test_timing_is_opt_in_and_counts_phases(monkeypatch):
    core = harness.BrowserHarnessCore()
    cdp = SimpleNamespace(
        active_session_id="session", active_target_id="target", active_loader_id="document",
        active_url="https://example.test", active_title="Test", _last_compliance_url="",
        last_ax_texts=[], ref_table={}, last_compliance_gate="clear",
        micro_settle=AsyncMock(return_value=False),
    )
    core._get_exclusive_session = AsyncMock(return_value=(cdp, None))
    core._resolve_action_target = AsyncMock(return_value=(10, 10, None))
    core._observe_unlocked = AsyncMock(return_value=("view", None, {}))
    monkeypatch.setattr(harness.inp, "dispatch_mouse_click_sequence", AsyncMock())
    ticks = iter(i * 1_000_000 for i in [0, 1, 3, 5, 9, 12, 20])
    # Patch the module binding, not asyncio's shared time module.
    monkeypatch.setattr(harness, "time", SimpleNamespace(
        perf_counter_ns=lambda: next(ticks), monotonic=lambda: 0,
    ))
    actions = [{"type": "click", "x": 10, "y": 10, "coord_space": "viewport_css"}]
    plain, _, plain_meta = asyncio.run(core.act("env-01", actions))
    assert "TIMING" not in plain and "timing" not in plain_meta["batch"]
    text, _, meta = asyncio.run(core.act("env-01", actions, include_timing=True))
    assert "[TIMING:" in text
    assert meta["batch"]["timing"] == {
        "queue_ms": 1.0, "session_ms": 2.0, "execution_ms": 9.0,
        "settle_ms": 4.0, "observation_ms": 8.0, "total_ms": 20.0,
    }
