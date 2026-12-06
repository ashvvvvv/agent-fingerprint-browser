#!/usr/bin/env python3
"""
Regression tests for server-enforced `pool_eligible` ("允许自动派号" vs "仅点名使用")
account protection, Web UI toggle wiring, and MCP optional env/tag defaults.
"""

from __future__ import annotations

import os
from pathlib import Path
import sys
from unittest import mock

import aiohttp

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = REPO_ROOT / "server"
GATEWAY_DIR = SERVER_DIR / "gateway"
MCP_DIR = REPO_ROOT / "mcp"
TESTS_DIR = REPO_ROOT / "tests"

for _p in (str(SERVER_DIR), str(GATEWAY_DIR), str(MCP_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from test_security_and_concurrency import ClusterTestEnv, _async_test  # noqa: E402


def test_web_ui_pool_eligible_controls_and_xss_safety() -> None:
    """Verify console UI includes pool_eligible controls and renders safely without XSS."""
    import fp_manager_pkg.ui_assets as ui_assets

    rendered = ui_assets.render_web_ui(
        {"csrf_token": "csrf_test_123"},
        initial_data={
            "agent_active_id": "env-02",
            "profiles": [
                {"id": "env-01", "name": "VIP </script><img src=x>", "agent_enabled": True, "pool_eligible": False},
                {"id": "env-02", "name": "Scraper Pool", "agent_enabled": True, "pool_eligible": True},
            ],
        },
    )
    assert 'id="fPoolEligible"' in rendered
    assert "togglePoolMode(" in rendered
    assert "允许加入自动派号池" in rendered
    assert "</script><img src=x>" not in rendered


@_async_test
async def test_pool_eligible_protects_vip_account_across_all_paths() -> None:
    """Ensure setting env-01 to pool_eligible=False blocks ALL unpinned/pool grabs while allowing explicit env-01."""
    async with ClusterTestEnv() as env:
        # Enable env-02 as an auto-pool scraper workspace
        await env.mgr.update_profile("env-02", {"agent_enabled": True, "pool_eligible": True, "tags": ["scraper", "us"]})

        async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as admin_sess:
            csrf = await env.admin_login(admin_sess)
            hdrs = {"X-CSRF-Token": csrf}

            # Toggle env-01 to "仅点名使用" (pool_eligible=False) via real Web UI PATCH API
            async with admin_sess.patch(
                f"{env.mgr_base}/api/profiles/env-01",
                json={"pool_eligible": False},
                headers=hdrs,
            ) as r_patch:
                assert r_patch.status == 200, await r_patch.text()
                patched = (await r_patch.json())["profile"]
                assert patched["agent_enabled"] is True
                assert patched["pool_eligible"] is False

            # Default unpinned route MUST automatically move off env-01 onto env-02
            assert env.mgr.state["agent_active_id"] == "env-02"

        # 1) Gateway /profiles lists both workspaces with accurate pool_eligible flags,
        #    and an Agent attempting to force-activate explicit-only env-01 as default route is rejected (403)!
        async with aiohttp.ClientSession() as agent_sess:
            async with agent_sess.post(f"{env.gw_cdp_base}/profiles/env-01/activate", json={}) as r_act_bad:
                assert r_act_bad.status == 403
            async with agent_sess.get(f"{env.gw_cdp_base}/profiles") as r_list:
                assert r_list.status == 200
                profs_by_id = {p["id"]: p for p in (await r_list.json())["profiles"]}
                assert profs_by_id["env-01"]["pool_eligible"] is False
                assert profs_by_id["env-02"]["pool_eligible"] is True

        # 2) Unpinned MCP claim_env() skips env-01 and claims env-02!
        h1 = env.new_harness(owner="worker-auto-1")
        h2 = env.new_harness(owner="worker-auto-2")
        h_vip = env.new_harness(owner="worker-explicit-vip")
        try:
            c1 = await h1.claim_env(None, purpose="auto scrape")
            assert c1["env_id"] == "env-02"

            # 3) While env-02 is busy, a second unpinned claim MUST fail (409) and NEVER grab VIP env-01!
            try:
                await h2.claim_env(None, purpose="second auto scrape")
                raise AssertionError("Expected 409 NO_FREE_ENV when only explicit-only env-01 is free")
            except env.harness_mod.HarnessError as he:
                assert he.status == 409

            # 4) Even passing tags that env-01 has to /profiles/claim (without env_id) MUST NOT auto-grab env-01!
            await env.mgr.update_profile("env-01", {"tags": ["vip"]})
            try:
                await h2.claim_env(None, tags=["vip"], purpose="tag pool attempt on explicit-only")
                raise AssertionError("Expected explicit-only env-01 to refuse unpinned pool claim even with tag")
            except env.harness_mod.HarnessError as he:
                assert he.status == 403

            # 5) Explicitly naming env-01 ("点名使用") succeeds cleanly!
            c_vip = await h_vip.claim_env("env-01", purpose="explicit VIP check")
            assert c_vip["env_id"] == "env-01"
            obs_txt, _, _ = await h_vip.observe("env-01", mode="compact")
            assert "env-01" in obs_txt
            await h_vip.release_env("env-01")
            await h1.release_env("env-02")

            # 6) If ALL authorized workspaces are set to pool_eligible=False, both unpinned claim and root CDP fail 403
            await env.mgr.update_profile("env-02", {"pool_eligible": False})
            assert env.mgr.state["agent_active_id"] == ""
            async with aiohttp.ClientSession() as agent_sess:
                async with agent_sess.post(f"{env.gw_cdp_base}/profiles/claim", json={"owner": "w"}) as r_pool_none:
                    assert r_pool_none.status == 403
                async with agent_sess.get(f"{env.gw_cdp_base}/json/version") as r_root_none:
                    assert r_root_none.status == 403
                # Explicit /p/env-01/json/version still works!
                async with agent_sess.get(f"{env.gw_cdp_base}/p/env-01/json/version") as r_exp_ok:
                    assert r_exp_ok.status == 200
        finally:
            await h1.shutdown()
            await h2.shutdown()
            await h_vip.shutdown()

        # 7) Verify persistence on disk across state reload
        reloaded_mgr = env.fp_manager.FingerprintManager()
        reloaded_mgr.load_or_init_state()
        p1_disk = reloaded_mgr.find_profile("env-01")
        assert p1_disk is not None and p1_disk["pool_eligible"] is False


@_async_test
async def test_mcp_url_pinned_suffix_normalization_and_env_tag_defaults() -> None:
    """Verify MCP strips trailing /p/<env_id> from FP_BROWSER_CDP_URL and honors optional FP_BROWSER_TAGS."""
    async with ClusterTestEnv() as env:
        await env.mgr.update_profile("env-02", {"agent_enabled": True, "pool_eligible": True, "tags": ["scraper", "jp"]})

        # 1) FP_BROWSER_TAGS default routes unpinned claim_env() to matching tagged pool workspace
        with mock.patch.dict(os.environ, {"FP_BROWSER_TAGS": "jp"}, clear=False):
            h_tag = env.new_harness(owner="tag-default-worker")
            try:
                claimed = await h_tag.claim_env()
                assert claimed["env_id"] == "env-02"
                await h_tag.release_env("env-02")
            finally:
                await h_tag.shutdown()

        # 2) FP_BROWSER_CDP_URL ending in /p/env-01 normalizes http_base cleanly and sets default_env_id=env-01
        with mock.patch.dict(os.environ, {"FP_BROWSER_CDP_URL": f"{env.gw_cdp_base}/p/env-01"}, clear=False):
            gw_cfg = env.harness_mod.load_gateway_config()
            assert gw_cfg.http_base == env.gw_cdp_base
            assert gw_cfg.default_env_id == "env-01"
            h_pin = env.new_harness(owner="url-pin-worker")
            try:
                claimed_pin = await h_pin.claim_env()
                assert claimed_pin["env_id"] == "env-01"
                await h_pin.release_env("env-01")
            finally:
                await h_pin.shutdown()
