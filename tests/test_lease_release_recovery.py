from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MCP_DIR = REPO_ROOT / "mcp"
TESTS_DIR = REPO_ROOT / "tests"
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_security_and_concurrency import _async_test  # noqa: E402
from fp_harness_pkg import constants as const  # noqa: E402
from fp_harness_pkg import lease_mixin  # noqa: E402
from fp_harness_pkg import harness as harness_module  # noqa: E402
from fp_harness_pkg.lease_mixin import HarnessLeaseMixin  # noqa: E402


class _FakeHTTP:
    def __init__(self) -> None:
        self.fail = True
        self.calls: list[dict] = []

    async def request_json(self, method: str, url: str, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        if self.fail:
            raise const.HarnessError("simulated gateway timeout", "GATEWAY_UNREACHABLE", 503)
        return 200, {"ok": True}


class _FakeSession:
    def __init__(self) -> None:
        self.close_calls = 0
        self.fail_close = False

    async def close(self) -> None:
        self.close_calls += 1
        if self.fail_close:
            raise RuntimeError("simulated close failure")


class _Harness(HarnessLeaseMixin):
    def __init__(self) -> None:
        self._env_op_locks: dict[str, asyncio.Lock] = {}
        self._leases: dict[tuple[str, str], const.LeaseRecord] = {}
        self._sessions: dict[str, _FakeSession] = {}
        self._readonly_leases: dict[str, const.LeaseRecord] = {}
        self._http = _FakeHTTP()
        self._gw = const.GatewayEndpointConfig(
            http_base="https://gateway.example/token",
            ws_base="wss://gateway.example/token",
            origin_http="https://gateway.example",
            origin_ws="wss://gateway.example",
            token="token",
        )

    def _get_gw(self) -> const.GatewayEndpointConfig:
        return self._gw


@_async_test
async def test_release_timeout_preserves_lease_for_retry() -> None:
    harness = _Harness()
    lease = const.LeaseRecord(
        env_id="env-03",
        mode="exclusive",
        lease_id="ls_0123456789abcdef",
        owner="test-worker",
        ttl_sec=120,
        leased_http_base="https://gateway.example/token/l/lease/p/env-03",
        leased_ws_base="wss://gateway.example/token/l/lease/p/env-03",
        expires_mono=9999999999.0,
    )
    session = _FakeSession()
    session.fail_close = True
    harness._leases[("env-03", "exclusive")] = lease
    harness._sessions["env-03"] = session

    with pytest.raises(const.HarnessError, match="simulated gateway timeout"):
        await harness.release_env("env-03")

    assert harness._leases[("env-03", "exclusive")] is lease
    assert "env-03" not in harness._sessions
    assert session.close_calls == 1

    harness._http.fail = False
    result = await harness.release_env("env-03")

    assert result["released"] is True
    assert ("env-03", "exclusive") not in harness._leases
    assert len(harness._http.calls) == 2
    assert harness._http.calls[0]["json_body"]["lease_id"] == lease.lease_id


@_async_test
async def test_cdp_bootstrap_failure_closes_partial_session() -> None:
    harness = _Harness()
    lease = const.LeaseRecord(
        env_id="env-03",
        mode="exclusive",
        lease_id="ls_0123456789abcdef",
        owner="test-worker",
        ttl_sec=120,
        leased_http_base="https://gateway.example/token/l/lease/p/env-03",
        leased_ws_base="wss://gateway.example/token/l/lease/p/env-03",
        expires_mono=9999999999.0,
    )
    harness._http.request_json = AsyncMock(return_value=(200, {"webSocketDebuggerUrl": "ws://browser/devtools/browser/abc"}))

    class _PartialCDP:
        instance = None

        def __init__(self, *args, **kwargs) -> None:
            self.closed = False
            type(self).instance = self

        async def connect(self, timeout: float) -> None:
            raise TimeoutError("simulated CDP bootstrap timeout")

        async def close(self) -> None:
            self.closed = True
            raise RuntimeError("simulated close failure")

    with patch.object(lease_mixin.cdp_session, "NativeCDPSession", _PartialCDP):
        with pytest.raises(TimeoutError, match="simulated CDP bootstrap timeout"):
            await harness._connect_cdp_for_lease(lease)

    assert _PartialCDP.instance is not None
    assert _PartialCDP.instance.closed is True


@_async_test
async def test_action_timeout_reports_uncertain_step_and_requires_observe() -> None:
    # Facade reload tests recreate classes after collection; use live modules.
    core = harness_module.BrowserHarnessCore()
    cdp = type("FakeCDP", (), {})()
    cdp.active_session_id = "session-1"
    cdp.active_target_id = "target-1"
    cdp.active_url = "https://example.test/"
    cdp.active_loader_id = "loader-1"
    cdp.mouse_button_down = False
    cdp.open_dialogs = []
    cdp.known_pages = {"target-1": {"targetId": "target-1", "type": "page"}}

    async def fail_close() -> None:
        raise RuntimeError("simulated close failure")

    cdp.close = fail_close
    core._get_exclusive_session = AsyncMock(return_value=(cdp, None))
    core._resolve_action_target = AsyncMock(return_value=(12, 34, None))
    core._sessions["env-03"] = cdp

    with patch.object(
        harness_module.inp,
        "dispatch_mouse_click_sequence",
        new=AsyncMock(side_effect=TimeoutError("simulated reply timeout")),
    ):
        with pytest.raises(const.HarnessError) as exc_info:
            await core.act("env-03", [{"type": "click", "x": 12, "y": 34}], observe_after="none")

    assert exc_info.value.error_code == "ACTION_OUTCOME_UNKNOWN"
    assert exc_info.value.details == {
        "failed_step": 0,
        "action_type": "click",
        "failed_phase": "action_execution",
        "action_completed": False,
        "completed_steps": 0,
        "completed_step_indices": [],
        "completed_action_types": [],
        "total_steps": 1,
        "recovery": "observe_before_retry",
        "original_error_code": None,
        "original_status": None,
        "cause": "simulated reply timeout",
    }
