"""A tab bookmark selects a live page, never a lease or popup capability."""
import asyncio
from dataclasses import replace
import re
from unittest.mock import AsyncMock

import pytest

from fp_harness_pkg import cdp_session, constants, harness
from test_reconnect_target import EID, KEY, page, rig, with_popup  # noqa: F401


async def restart(r):
    old, _ = await with_popup(r)
    bookmark = r.core._tab_resume(old)
    assert re.fullmatch(r"tab1_[0-9a-f]{32}", bookmark)
    await r.core.release_env(EID)
    await r.core.shutdown()
    r.lid = "lease-two"
    r.http.clear()
    fresh = harness.BrowserHarnessCore(default_owner="new-owner")
    fresh._gw = r.core._gw
    fresh._http.request_json = AsyncMock(wraps=r.core._http.request_json)
    return fresh, bookmark


def test_resume_exact_target_with_no_inherited_authority(rig):
    async def check():
        core, bookmark = await restart(rig)
        rig.tabs.insert(0, page("identical"))
        result = await core.claim_env(EID, tab_resume=bookmark)
        assert result["tab_resumed"] is True and result["tab_resume"] == bookmark
        assert "lease_id" not in result and bookmark not in str(core._http.request_json.await_args_list)
        assert [cmd for cmd in rig.commands if cmd[0] == "Target.attachToTarget"] == [("Target.attachToTarget", "popup")]
        cdp = core._sessions[EID]
        assert not (cdp.agent_opened_targets or cdp.opener_stack or cdp.new_popup_queue or cdp.ref_table)
        assert cdp.active_target_id == "popup" and not cdp.auto_followed_from
        cdp.known_pages["popup"].update(url="https://example.test/changed", title="Changed")
        assert core._tab_resume(cdp) == bookmark
        cdp._ws.closed = True
        fresh, _ = await core._get_exclusive_session(EID)
        assert fresh is not cdp and core._tab_resume(fresh) == bookmark
        _, _, batch = await core.act(EID, [{"type": "close_popup"}], observe_after="none")
        assert batch["steps"][0]["closed_popup"] is False
        forbidden = {"Target.closeTarget", "Target.activateTarget", "Target.createTarget"}
        assert not any(cmd in forbidden for cmd, _ in rig.commands)

    asyncio.run(check())


@pytest.mark.parametrize("kwargs", [
    {"env_id": None}, {"env_id": "auto"}, {"env_id": "", "tags": ["pool"]},
    {"mode": "readonly"}, {"ephemeral": True}, {"tab_resume": ""}, {"tab_resume": False},
    {"tab_resume": "tab1_" + "a" * 32 + "\n"}, {"tab_resume": "https://private.test/secret"},
])
def test_invalid_request_never_claims_even_with_default_workspace(rig, kwargs):
    rig.core._gw = replace(rig.core._gw, default_env_id=EID)
    with pytest.raises(constants.HarnessError) as error:
        asyncio.run(rig.core.claim_env(**{"env_id": EID, "tab_resume": "tab1_" + "a" * 32, **kwargs}))
    assert error.value.error_code == "BAD_REQUEST" and "private.test" not in str(error.value)
    assert not rig.http and not rig.commands


@pytest.mark.parametrize("change", ["closed", "empty", "duplicate", "internal", "gateway", "browser", "invalid_browser"])
def test_no_match_rolls_back_and_blocks_implicit_default(rig, change):
    async def check():
        core, bookmark = await restart(rig)
        if change == "closed":
            rig.tabs[-1] = page("replacement")
        elif change == "empty":
            rig.tabs.clear()
        elif change == "duplicate":
            rig.tabs.append(page("popup"))
        elif change == "internal":
            rig.tabs[-1]["url"] = "devtools://devtools/"
        elif change == "gateway":
            core._gw = constants.GatewayEndpointConfig("https://other", "wss://other", "https://other", "wss://other", "")
        else:
            rig.browser = "new-browser" if change == "browser" else "unexpected/path"
        with pytest.raises(constants.HarnessError) as error:
            await core.claim_env(EID, tab_resume=bookmark)
        assert error.value.error_code == "TAB_RESUME_NOT_FOUND" and error.value.status == 409
        assert rig.http[-1] == ("POST", "release")
        assert not core._sessions and not core._leases and not rig.sessions[-1].is_open
        with pytest.raises(constants.HarnessError, match="requested tab"):
            await core.act(EID, [{"type": "press", "key": "Enter"}], observe_after="none")
        enumeration = [("Target.setDiscoverTargets", None), ("Target.getTargets", None)]
        assert rig.commands == ([] if change == "invalid_browser" else enumeration)
        assert rig.http.count(("POST", "claim")) == 1
        rig.tabs = [page("default"), page("popup")]
        assert "tab_resumed" not in await core.claim_env(EID)
        fresh, _ = await core._get_exclusive_session(EID)
        assert fresh.active_target_id == "default"

    asyncio.run(check())


def test_failed_renewal_does_not_release_existing_lease_or_use_its_old_tab(rig):
    async def check():
        cdp, lease = await with_popup(rig)
        bookmark = rig.core._tab_resume(cdp)
        await cdp.attach_page("first")
        rig.tabs.pop()
        with pytest.raises(constants.HarnessError, match="requested tab"):
            await rig.core.claim_env(EID, tab_resume=bookmark)
        assert rig.core._leases[KEY] is lease and ("POST", "release") not in rig.http
        assert not cdp.is_open
        with pytest.raises(constants.HarnessError, match="requested tab"):
            await rig.core.observe(EID)
        rig.tabs.append(page("popup"))
        await rig.core.claim_env(EID, tab_resume=bookmark)
        restored = rig.core._sessions[EID]
        restored._handle_event({"method": "Target.targetDestroyed", "params": {"targetId": "popup"}})
        with pytest.raises(constants.HarnessError, match="requested tab"):
            await rig.core.act(EID, [{"type": "press", "key": "Enter"}], observe_after="none")
        assert not any(method.startswith("Input.") for method, _ in rig.commands)

    asyncio.run(check())


def test_scope_uses_workspace_and_origin_without_credentials_or_content(rig):
    async def check():
        cdp, _ = await with_popup(rig)
        bookmark = rig.core._tab_resume(cdp)
        cdp.gw = replace(cdp.gw, ws_base="wss://test/rotated", token="rotated")
        assert rig.core._tab_resume(cdp) == bookmark
        cdp.env_id = "env-02"
        assert rig.core._tab_resume(cdp) != bookmark
        cdp.browser = ""
        assert rig.core._tab_resume(cdp) is None
        assert rig.core._tab_resume(None) is None

    asyncio.run(check())


@pytest.mark.parametrize("stage", ["claim", "wait-resume", "attach", "disappeared"])
def test_refusal_or_lost_target_cannot_publish_a_session(rig, stage, monkeypatch):
    async def check():
        core, bookmark = await restart(rig)
        if stage == "attach":
            rig.failures["Target.attachToTarget"] = constants.HarnessError("Target lost", "CDP_ERROR")
            expected = "TAB_RESUME_NOT_FOUND"
        elif stage == "disappeared":
            attach = cdp_session.NativeCDPSession.attach_page

            async def lose_target(self, target_id):
                await attach(self, target_id)
                self._handle_event({"method": "Target.targetDestroyed", "params": {"targetId": target_id}})

            monkeypatch.setattr(cdp_session.NativeCDPSession, "attach_page", lose_target)
            expected = "TAB_RESUME_NOT_FOUND"
        else:
            expected = "FORBIDDEN" if stage == "claim" else "ENV_HANDOFF_PENDING"
            rig.failures[stage] = (403 if stage == "claim" else 423, {"error_code": expected})
        with pytest.raises(constants.HarnessError) as error:
            await core.claim_env(EID, tab_resume=bookmark)
        assert error.value.error_code == expected
        assert not core._sessions and not core._leases and not rig.sessions[-1].is_open
        assert rig.http.count(("POST", "release")) == int(stage != "claim")
        assert [tid for method, tid in rig.commands if method == "Target.attachToTarget"] == (
            ["popup"] if stage in ("attach", "disappeared") else []
        )

    asyncio.run(check())
