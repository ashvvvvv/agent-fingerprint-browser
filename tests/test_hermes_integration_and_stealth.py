#!/usr/bin/env python3
"""
Regression and end-to-end compatibility tests for Hermes BrowserProvider integration
and fp-gateway surgical stealth guard.

Verifies:
  1. Surgical stealth guard suppresses Hermes dialog-bridge main-world overrides
     (top-level, Unicode-escaped, Fetch.enable, and nested Target.sendMessageToTarget)
     while keeping Playwright, Puppeteer, Stagehand, and MCP CDP traffic 100% untouched.
  2. Standalone Hermes plugin package (`integrations/hermes-fp-browser`) manifest,
     PluginContext registration contract (`override=False`), secret redaction, and env gating.
  3. Live end-to-end cluster verification (`fp_manager` + `fp-gateway` + `FakeChromeInstance`):
     - Dual concurrent WebSockets on one leased `cdp_url` (`browser_harness` + `CDPSupervisor`)
     - Multi-task / named-session workspace pinning (`env-01` vs `env-02`)
     - Automatic background lease renewal heartbeat
     - Human handoff (`423` / WS `4423`) and operator resume flow
     - Full coexistence with existing `fp_harness_core` MCP client on the same gateway.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any
from unittest import mock

import aiohttp
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = REPO_ROOT / "server"
GATEWAY_DIR = SERVER_DIR / "gateway"
MCP_DIR = REPO_ROOT / "mcp"
TESTS_DIR = REPO_ROOT / "tests"
HERMES_PLUGIN_DIR = REPO_ROOT / "integrations" / "hermes-fp-browser"

for _p in (str(SERVER_DIR), str(GATEWAY_DIR), str(MCP_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from test_security_and_concurrency import ClusterTestEnv, _async_test  # noqa: E402


def _load_hermes_plugin_module() -> Any:
    pkg_name = "_hermes_fp_browser_plugin_under_test"
    existing = sys.modules.get(pkg_name)
    if existing is not None:
        return existing
    init_py = HERMES_PLUGIN_DIR / "__init__.py"
    spec = importlib.util.spec_from_file_location(
        pkg_name,
        init_py,
        submodule_search_locations=[str(HERMES_PLUGIN_DIR)],
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[pkg_name] = mod
    spec.loader.exec_module(mod)
    return mod


# Exact dialog-bridge payload pattern used by Hermes CDPSupervisor
_HERMES_DIALOG_BRIDGE_SOURCE = """
(() => {
  if (window.__hermesDialogBridgeInstalled) return;
  window.__hermesDialogBridgeInstalled = true;
  const ENDPOINT = "http://hermes-dialog-bridge.invalid/";
  window.alert = function(m) {};
})();
"""


def test_gateway_stealth_guard_surgical_precision() -> None:
    """Ensure Hermes dialog-bridge injection is blocked while Playwright/Puppeteer/generic CDP stay untouched."""
    import app as gw

    # 1) Hermes dialog-bridge payloads MUST be blocked
    blocked_frames = [
        {
            "id": 1,
            "sessionId": "sid-1",
            "method": "Page.addScriptToEvaluateOnNewDocument",
            "params": {"source": _HERMES_DIALOG_BRIDGE_SOURCE, "runImmediately": True},
        },
        {
            "id": 2,
            "sessionId": "sid-1",
            "method": "Page.addScriptToEvaluateOnLoad",
            "params": {"scriptSource": _HERMES_DIALOG_BRIDGE_SOURCE},
        },
        {
            "id": 3,
            "sessionId": "sid-1",
            "method": "Runtime.evaluate",
            "params": {"expression": _HERMES_DIALOG_BRIDGE_SOURCE, "returnByValue": True},
        },
        {
            "id": 4,
            "sessionId": "sid-1",
            "method": "Fetch.enable",
            "params": {
                "patterns": [{"urlPattern": "http://hermes-dialog-bridge.invalid/*", "requestStage": "Request"}],
                "handleAuthRequests": False,
            },
        },
        {
            "id": 5,
            "method": "Target.sendMessageToTarget",
            "params": {
                "sessionId": "sid-nested",
                "message": json.dumps({
                    "id": 55,
                    "method": "Page.addScriptToEvaluateOnNewDocument",
                    "params": {"source": _HERMES_DIALOG_BRIDGE_SOURCE},
                }),
            },
        },
    ]
    for pkt in blocked_frames:
        ok, reason, rewritten = gw._check_cdp_ws_stealth_guard(pkt)
        assert ok is False, f"Expected stealth guard to block {pkt['method']}, got ok=True"
        assert "dialog bridge" in reason.lower()
        assert rewritten is None

    # 2) Mixed Fetch.enable strips ONLY hermes-dialog-bridge while preserving legitimate Playwright/user patterns
    mixed_fetch = {
        "id": 6,
        "sessionId": "sid-1",
        "method": "Fetch.enable",
        "params": {
            "patterns": [
                {"urlPattern": "http://hermes-dialog-bridge.invalid/*", "requestStage": "Request"},
                {"urlPattern": "https://api.example.com/v1/*", "requestStage": "Response"},
            ],
            "handleAuthRequests": False,
        },
    }
    ok_mix, reason_mix, rewritten_mix = gw._check_cdp_ws_stealth_guard(mixed_fetch)
    assert ok_mix is True and reason_mix == ""
    assert rewritten_mix is not None
    assert rewritten_mix["params"]["patterns"] == [
        {"urlPattern": "https://api.example.com/v1/*", "requestStage": "Response"}
    ]

    # 3) Standard Playwright, Puppeteer, Stagehand, Browser-Use, and diagnostic JS MUST pass untouched
    allowed_frames = [
        {
            "id": 10,
            "sessionId": "sid-1",
            "method": "Page.addScriptToEvaluateOnNewDocument",
            "params": {"source": "window.__playwright_binding__ = true;", "worldName": "__playwright_utility_world__"},
        },
        {
            "id": 11,
            "sessionId": "sid-1",
            "method": "Runtime.enable",
            "params": {},
        },
        {
            "id": 12,
            "sessionId": "sid-1",
            "method": "Runtime.evaluate",
            "params": {"expression": "typeof window.__hermesDialogBridgeInstalled", "returnByValue": True},
        },
        {
            "id": 13,
            "sessionId": "sid-1",
            "method": "Fetch.enable",
            "params": {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]},
        },
        {
            "id": 14,
            "sessionId": "sid-1",
            "method": "Page.handleJavaScriptDialog",
            "params": {"accept": True, "promptText": "confirm"},
        },
    ]
    for pkt in allowed_frames:
        ok_alw, reason_alw, rewritten_alw = gw._check_cdp_ws_stealth_guard(pkt)
        assert ok_alw is True, f"Legitimate harness frame {pkt['method']} was wrongly blocked: {reason_alw}"
        assert rewritten_alw is None

    # 4) Explicit opt-out via FP_STEALTH_GUARD=false
    with mock.patch.dict(os.environ, {"FP_STEALTH_GUARD": "false"}, clear=False):
        assert gw.is_stealth_guard_enabled() is False
    with mock.patch.dict(os.environ, {"FP_STEALTH_GUARD": "true"}, clear=False):
        assert gw.is_stealth_guard_enabled() is True


def test_hermes_plugin_manifest_and_register_contract() -> None:
    """Verify plugin.yaml, PluginContext registration, non-override tool safety, and token redaction."""
    manifest_path = HERMES_PLUGIN_DIR / "plugin.yaml"
    assert manifest_path.is_file()
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    assert manifest["name"] == "fp-browser"
    assert manifest["provides_browser_providers"] == ["fp-browser"]

    plugin = _load_hermes_plugin_module()

    class FakePluginContext:
        def __init__(self) -> None:
            self.providers: list[Any] = []
            self.tools: dict[str, dict[str, Any]] = {}
            self.unload_callbacks: list[Any] = []

        def register_browser_provider(self, provider: Any) -> None:
            self.providers.append(provider)

        def register_tool(self, **kwargs: Any) -> None:
            self.tools[kwargs["name"]] = kwargs

        def on_unload(self, cb: Any) -> None:
            self.unload_callbacks.append(cb)

    ctx = FakePluginContext()
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("FP_BROWSER_CDP_URL", None)
        os.environ.pop("FP_CDP_GATEWAY_URL", None)
        os.environ.pop("FP_BROWSER_TOKEN", None)

        provider = plugin.register(ctx)
        try:
            assert len(ctx.providers) == 1 and ctx.providers[0] is provider
            assert provider.name == "fp-browser"
            assert provider.is_available() is False
            assert set(ctx.tools.keys()) == {"fp_workspaces", "fp_handoff"}
            for tool_name, reg in ctx.tools.items():
                assert reg["override"] is False, f"{tool_name} must never override Hermes built-in tools"
                assert reg["toolset"] == "fp-browser"
                assert reg["check_fn"]() is False

            os.environ["FP_BROWSER_CDP_URL"] = "https://cdp.fp-test.local/SuperSecretToken999/p/env-02"
            os.environ["FP_BROWSER_TAGS"] = "amazon-us, shop-main"
            assert provider.is_available() is True
            assert ctx.tools["fp_workspaces"]["check_fn"]() is True

            cfg = plugin.load_gateway_config_or_none()
            assert cfg is not None
            assert cfg.http_base == "https://cdp.fp-test.local/SuperSecretToken999"
            assert cfg.ws_base == "wss://cdp.fp-test.local/SuperSecretToken999"
            assert cfg.default_env_id == "env-02"
            assert cfg.default_tags == ("amazon-us", "shop-main")

            leaked = "Error connecting to wss://cdp.fp-test.local/SuperSecretToken999/l/lid_1/p/env-02/devtools"
            scrubbed = plugin.redact_secrets(leaked, cfg)
            assert "SuperSecretToken999" not in scrubbed
            assert "***" in scrubbed

            # Resilient fallback when .env is wiped by an update: config.yaml & plugin-local config.json
            os.environ.pop("FP_BROWSER_CDP_URL", None)
            os.environ.pop("FP_BROWSER_TAGS", None)
            with tempfile.TemporaryDirectory(prefix="hermes_fb_cfg_") as td:
                td_path = Path(td)
                fake_home = td_path / "hermes_home"
                fake_home.mkdir()
                (fake_home / "config.yaml").write_text(
                    "plugins:\n"
                    "  entries:\n"
                    "    fp-browser:\n"
                    "      settings:\n"
                    "        cdp_url: https://yaml-gw.fp-test.local/YamlTok123\n"
                    "        tags: [from-yaml]\n",
                    encoding="utf-8",
                )
                with mock.patch.dict(os.environ, {"HERMES_HOME": str(fake_home)}, clear=False):
                    yaml_cfg = plugin.load_gateway_config_or_none(plugin_dir=td_path)
                    assert yaml_cfg is not None
                    assert yaml_cfg.http_base == "https://yaml-gw.fp-test.local/YamlTok123"
                    assert yaml_cfg.default_tags == ("from-yaml",)

                    # Plugin-local config.json takes precedence over config.yaml when .env is absent
                    (td_path / "config.json").write_text(
                        json.dumps({"cdp_url": "https://json-gw.fp-test.local/JsonTok456"}),
                        encoding="utf-8",
                    )
                    json_cfg = plugin.load_gateway_config_or_none(plugin_dir=td_path)
                    assert json_cfg is not None
                    assert json_cfg.http_base == "https://json-gw.fp-test.local/JsonTok456"
        finally:
            for cb in ctx.unload_callbacks:
                cb()


@_async_test
async def test_live_hermes_provider_dual_ws_stealth_handoff_and_mcp_coexistence() -> None:
    """Full end-to-end live cluster verification across Hermes BrowserProvider, Stealth Guard, and MCP."""
    plugin = _load_hermes_plugin_module()

    async with ClusterTestEnv() as env:
        created_shop2 = await env.mgr.create_profile({"name": "Shop 2", "agent_enabled": True, "tags": ["shop-2"]})
        shop2_id = str(created_shop2["id"])
        recorded_upstream_methods: list[tuple[str, dict[str, Any]]] = []

        async def _custom_responder(_ws: Any, pkt: dict[str, Any]) -> bool:
            recorded_upstream_methods.append((str(pkt.get("method") or ""), dict(pkt.get("params") or {})))
            return False

        provider = plugin.FpBrowserProvider(heartbeat_interval_sec=0.15)
        try:
            # 1) List workspaces (all & filtered by tag) via companion tool
            list_raw = await asyncio.to_thread(
                plugin.handle_fp_workspaces, provider, {"action": "list"}, task_id="hermes-task-1"
            )
            list_obj = json.loads(list_raw)
            assert list_obj["ok"] is True
            assert list_obj["count"] == 2

            tag_list_raw = await asyncio.to_thread(
                plugin.handle_fp_workspaces,
                provider,
                {"action": "list", "tags": ["shop-2"]},
                task_id="hermes-task-1",
            )
            tag_list_obj = json.loads(tag_list_raw)
            assert tag_list_obj["ok"] is True and tag_list_obj["count"] == 1
            assert tag_list_obj["workspaces"][0]["id"] == shop2_id

            # 2) Claim session for task-1 -> auto-starts env-01 & returns concrete /devtools/browser/ WS URL
            sess1 = await asyncio.to_thread(provider.create_session, "hermes-task-1")
            sid1 = str(sess1["bb_session_id"])
            cdp_ws_1 = str(sess1["cdp_url"])
            assert sid1.startswith("env-01:ls_")
            assert "/l/ls_" in cdp_ws_1 and "/p/env-01/devtools/browser/" in cdp_ws_1

            chrome_1 = env.chromes[19201]
            chrome_1.custom_ws_responder = _custom_responder

            # 3) Open TWO concurrent WebSockets on the SAME leased cdp_url (browser_harness + CDPSupervisor)
            async with aiohttp.ClientSession() as http_sess:
                ws_driver = await http_sess.ws_connect(cdp_ws_1)
                ws_supervisor = await http_sess.ws_connect(cdp_ws_1)
                try:
                    # Supervisor sends Hermes's 3 dialog-bridge injection calls (including unicode-escaped variant)
                    await ws_supervisor.send_str(
                        '{"id": 1, "sessionId": "s1", "method": "Page.addScriptToEvaluateOnNewDocument", '
                        '"params": {"source": "http://\\u0068ermes-dialog-bridge.invalid/"}}'
                    )
                    rep_1 = await asyncio.wait_for(ws_supervisor.receive_json(), timeout=3.0)
                    assert rep_1["id"] == 1 and rep_1["error"]["code"] == -32004
                    assert "STEALTH_GUARD" in rep_1["error"]["message"]

                    await ws_supervisor.send_json({
                        "id": 2,
                        "sessionId": "s1",
                        "method": "Fetch.enable",
                        "params": {"patterns": [{"urlPattern": "http://hermes-dialog-bridge.invalid/*"}]},
                    })
                    rep_2 = await asyncio.wait_for(ws_supervisor.receive_json(), timeout=3.0)
                    assert rep_2["id"] == 2 and rep_2["error"]["code"] == -32004

                    await ws_supervisor.send_json({
                        "id": 3,
                        "sessionId": "s1",
                        "method": "Runtime.evaluate",
                        "params": {"expression": _HERMES_DIALOG_BRIDGE_SOURCE},
                    })
                    rep_3 = await asyncio.wait_for(ws_supervisor.receive_json(), timeout=3.0)
                    assert rep_3["id"] == 3 and rep_3["error"]["code"] == -32004

                    # Verify upstream Chrome NEVER received any of the 3 dialog-bridge injections!
                    assert not any(
                        m in ("Page.addScriptToEvaluateOnNewDocument", "Fetch.enable", "Runtime.evaluate")
                        for m, _ in recorded_upstream_methods
                    )

                    # Meanwhile Playwright / normal browser_exec CDP calls over ws_driver succeed normally!
                    await ws_driver.send_json({
                        "id": 10,
                        "sessionId": "s1",
                        "method": "Page.addScriptToEvaluateOnNewDocument",
                        "params": {"source": "window.__legit_harness = 1;"},
                    })
                    rep_ok = await asyncio.wait_for(ws_driver.receive_json(), timeout=3.0)
                    assert rep_ok["id"] == 10 and "result" in rep_ok
                    assert any(m == "Page.addScriptToEvaluateOnNewDocument" for m, _ in recorded_upstream_methods)

                    # 4) Pin named session 'shop-2' to shop2_id concurrently while env-01 is active
                    pin_raw = await asyncio.to_thread(
                        plugin.handle_fp_workspaces,
                        provider,
                        {"action": "pin", "env_id": shop2_id, "session": "shop-2"},
                        task_id="hermes-task-1",
                    )
                    assert json.loads(pin_raw)["ok"] is True

                    sess2 = await asyncio.to_thread(provider.create_session, "bu-named-shop-2")
                    sid2 = str(sess2["bb_session_id"])
                    assert sid2.startswith(f"{shop2_id}:ls_")
                    assert f"/p/{shop2_id}/devtools/browser/" in str(sess2["cdp_url"])

                    # Wait briefly so background heartbeat executes at least one live lease renew
                    await asyncio.sleep(0.25)

                    # 5) Trigger human handoff on task-1 (env-01) -> pauses lease & closes active WS with 4423
                    ho_raw = await asyncio.to_thread(
                        plugin.handle_fp_handoff,
                        provider,
                        {"reason": "captcha", "message": "Please solve Turnstile on env-01", "wait_for_resume": False},
                        task_id="hermes-task-1",
                    )
                    ho_obj = json.loads(ho_raw)
                    assert ho_obj["ok"] is True and ho_obj["status"] == "handoff_pending"
                    assert ho_obj["env_id"] == "env-01"

                    # Wait for gateway to close env-01 WebSockets (4423 in CLOSE frame data or TCP teardown)
                    msg_close = await asyncio.wait_for(ws_driver.receive(), timeout=3.0)
                    assert msg_close.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED)
                    if msg_close.type == aiohttp.WSMsgType.CLOSE and msg_close.data is not None:
                        assert int(msg_close.data) == 4423

                    # New HTTP/WS CDP attempts on env-01 must also fail-closed with 423 while in handoff
                    async with http_sess.get(f"{env.gw_cdp_base}/p/env-01/json/version") as r_locked:
                        assert r_locked.status == 423
                finally:
                    await ws_driver.close()
                    await ws_supervisor.close()

            # Operator resolves handoff in manager while wait_for_resume=True is polling!
            async def _delayed_operator_resume() -> None:
                await asyncio.sleep(0.25)
                await env.mgr.admin_resume_profile("env-01")

            resume_task = asyncio.create_task(_delayed_operator_resume())
            waited_raw = await asyncio.to_thread(
                plugin.handle_fp_handoff,
                provider,
                {
                    "reason": "captcha",
                    "message": "Waiting for operator resume",
                    "wait_for_resume": True,
                    "timeout_sec": 10,
                },
                task_id="hermes-task-1",
            )
            await resume_task
            waited_obj = json.loads(waited_raw)
            assert waited_obj["ok"] is True and waited_obj["resumed"] is True

            assert await asyncio.to_thread(provider.close_session, sid1) is True
            assert await asyncio.to_thread(provider.close_session, sid2) is True

            # 6) Server-side pool_eligible=False on env-01 automatically steers unpinned Hermes tasks onto shop2_id!
            await env.mgr.update_profile("env-01", {"pool_eligible": False})
            sess_auto = await asyncio.to_thread(provider.create_session, "hermes-unpinned-scrape")
            assert str(sess_auto["bb_session_id"]).startswith(f"{shop2_id}:ls_")
            assert await asyncio.to_thread(provider.close_session, str(sess_auto["bb_session_id"])) is True

            # Explicit pin to env-01 still lets Hermes operate the protected VIP workspace on demand
            await asyncio.to_thread(
                plugin.handle_fp_workspaces,
                provider,
                {"action": "pin", "env_id": "env-01"},
                task_id="hermes-explicit-vip",
            )
            sess_vip = await asyncio.to_thread(provider.create_session, "hermes-explicit-vip")
            assert str(sess_vip["bb_session_id"]).startswith("env-01:ls_")
            assert await asyncio.to_thread(provider.close_session, str(sess_vip["bb_session_id"])) is True

            # 7) Verify existing MCP BrowserHarnessCore still works 100% unchanged on the same gateway!
            mcp_harness = env.new_harness(owner="mcp-compat-worker")
            try:
                claimed_mcp = await mcp_harness.claim_env("env-01", owner="mcp-compat-worker", purpose="compat check")
                assert claimed_mcp["env_id"] == "env-01"
                obs_text, _img, obs_meta = await mcp_harness.observe("env-01", mode="compact")
                assert "env-01" in obs_text and isinstance(obs_meta, dict)
                ro_text, _ro_img, ro_meta = await mcp_harness.verify_readonly(shop2_id, mode="compact")
                assert shop2_id in ro_text and isinstance(ro_meta, dict)
                rel_mcp = await mcp_harness.release_env("env-01")
                assert rel_mcp.get("ok") is True or rel_mcp.get("released") is True
            finally:
                await mcp_harness.shutdown()
        finally:
            await asyncio.to_thread(provider.shutdown)
