"""Exercise real lease, target and action paths with in-memory HTTP and CDP transports."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest

from fp_harness_pkg import cdp_session, constants, harness


EID = "env-01"
KEY = (EID, "exclusive")


def page(tid):
    # Identical URLs and titles must never decide which tab is restored.
    return {"type": "page", "targetId": tid, "url": "https://example.test/", "title": "Same"}


@pytest.fixture
def rig(monkeypatch):
    core = harness.BrowserHarnessCore(default_owner="worker")
    core._gw = constants.GatewayEndpointConfig("https://test", "wss://test", "https://test", "wss://test", "")
    r = SimpleNamespace(core=core, lid="lease-one", seq=0, state="none", browser="browser-one",
                        tabs=[page("first"), page("parent"), page("gone"), page("popup")],
                        http=[], commands=[], sessions=[], failures={})

    async def request(method, url, **kwargs):
        parts = urlsplit(url)
        route = parts.path.split("/")[-1]
        r.http.append((method, route))
        if route in r.failures:
            return r.failures[route]
        handoff = {"state": r.state, "seq": r.seq}
        if route in ("claim", "renew"):
            if route == "renew":
                assert kwargs["headers"]["X-Lease-Id"] == core._leases[KEY].lease_id
            return 200, {"env_id": EID, "lease_id": r.lid, "profile": {"id": EID, "handoff": handoff}}
        if route == "version":
            assert parts.path == f"/l/{r.lid}/p/{EID}/json/version"
            return 200, {"webSocketDebuggerUrl": f"ws://placeholder/devtools/browser/{r.browser}"}
        if route == "wait-resume":
            query = parse_qs(parts.query)
            assert query["view"] == ["status"] and kwargs["retries"] == 0
            seq = int(query["seq"][0])
            stale = seq > 0 and seq != r.seq
            return 200, {"ok": True, "env_id": EID, "handoff": handoff,
                         "resolved": r.state == "none" and not stale, "stale": stale}
        if route == EID:
            return 200, {"profile": {"id": EID, "handoff": handoff}}
        if route == "handoff":
            r.state = "pending"
            r.seq += 1
            return 200, {"handoff": {"state": r.state, "seq": r.seq}}
        if route == "release":
            return 200, {"ok": True}
        pytest.fail(f"Unexpected gateway route {route}")

    async def connect(self, timeout):
        self._ws = SimpleNamespace(closed=False, close=AsyncMock())
        r.sessions.append(self)
        await self._bootstrap_targets()

    async def send(self, method, params=None, **kwargs):
        r.commands.append((method, (params or {}).get("targetId")))
        if method in r.failures:
            raise r.failures[method]
        if method == "Target.getTargets":
            return {"targetInfos": r.tabs}
        if method == "Target.attachToTarget":
            return {"sessionId": f"sid-{len(r.sessions)}-{params['targetId']}"}
        if method == "Target.closeTarget":
            r.tabs = [tab for tab in r.tabs if tab["targetId"] != params["targetId"]]
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "main", "loaderId": f"loader-{len(r.sessions)}"}}}
        return {}

    core._http.request_json = request
    monkeypatch.setattr(cdp_session.NativeCDPSession, "connect", connect)
    monkeypatch.setattr(cdp_session.NativeCDPSession, "send", send)
    monkeypatch.setattr(constants, "BACKOFF_DELAYS", [0])
    return r


async def with_popup(r):
    cdp, lease = await r.core._get_exclusive_session(EID)
    assert cdp.active_target_id == "first"
    cdp.opener_stack.extend(["gone", "parent"])
    cdp.agent_opened_targets.update({"gone", "popup"})
    await cdp.attach_page("popup", auto_followed_from_idx=2)
    cdp.ref_table[1] = object()
    cdp._prev_signatures.add(("button", "previous", ""))
    cdp.open_dialogs.append({"id": "previous"})
    cdp.new_popup_queue.append("first")
    r.commands.clear()
    r.http.clear()
    return cdp, lease


def test_healthy_connection_keeps_original_probe_budget(rig):
    async def check():
        pair = await rig.core._get_exclusive_session(EID)
        assert rig.http == [("POST", "claim"), ("GET", "version")]
        rig.commands.clear()
        rig.http.clear()
        assert await rig.core._get_exclusive_session(EID) == pair
        assert rig.commands == [("Browser.getVersion", None)] and not rig.http

    asyncio.run(check())


def test_recent_reply_skips_liveness_probe_but_still_checks_handoff(rig):
    async def check():
        cdp, lease = await rig.core._get_exclusive_session(EID)
        rig.commands.clear()
        rig.http.clear()
        cdp._reader_task = asyncio.get_running_loop().create_future()
        cdp._last_reply_mono = time.monotonic()
        assert cdp.recently_responsive
        assert await rig.core._get_exclusive_session(EID) == (cdp, lease)
        assert rig.commands == [] and rig.http == []
        lease.paused_by_handoff = True
        rig.core._ensure_exclusive_lease = AsyncMock(return_value=lease)
        with pytest.raises(constants.HarnessError) as error:
            await rig.core._get_exclusive_session(EID)
        assert error.value.error_code == "OBSERVATION_PAGE_CHANGED" and not cdp.is_open

    asyncio.run(check())


def test_stale_reply_restores_liveness_probe(rig):
    async def check():
        cdp, _ = await rig.core._get_exclusive_session(EID)
        rig.commands.clear()
        cdp._reader_task = asyncio.get_running_loop().create_future()
        cdp._last_reply_mono = time.monotonic() - 5.5
        assert not cdp.recently_responsive
        await rig.core._get_exclusive_session(EID)
        assert rig.commands == [("Browser.getVersion", None)]

    asyncio.run(check())


@pytest.mark.parametrize("loss", ["idle", "timeout", "evicted", "renew"])
def test_exact_target_and_only_surviving_owned_popup(rig, loss):
    async def check():
        old, lease = await with_popup(rig)
        if loss == "evicted":
            await rig.core._sessions.pop(EID).close()
        elif loss == "timeout":
            old.send = AsyncMock(side_effect=TimeoutError("probe timed out"))
        else:
            old._ws.closed = True
            if loss == "renew":
                lease.expires_mono = time.monotonic() + 20
        rig.tabs = [page("unrelated"), page("parent"), page("first"), page("popup")]
        rig.tabs[-1]["url"] += "receipt"
        fresh, renewed = await rig.core._get_exclusive_session(EID)
        assert renewed is lease and fresh is not old and not old.is_open
        assert fresh.active_target_id == "popup" and fresh.active_url.endswith("/receipt")
        assert fresh.active_session_id != old.active_session_id and fresh.active_loader_id == "loader-2"
        assert fresh.agent_opened_targets == {"popup"} and fresh.opener_stack == ["parent"]
        assert not fresh.new_popup_queue and not fresh.open_dialogs and not fresh.auto_followed_from
        assert not fresh.ref_table and not fresh._prev_signatures
        assert rig.http == ([("POST", "renew")] if loss == "renew" else []) + [
            ("GET", "version"), ("GET", "wait-resume")]
        assert [cmd for cmd in rig.commands if cmd[0].startswith("Target.")] == [
            ("Target.setDiscoverTargets", None), ("Target.getTargets", None),
            ("Target.attachToTarget", "popup"), ("Target.setAutoAttach", None)]
        with pytest.raises(constants.StaleRefError):
            await rig.core.act(EID, [{"type": "click", "ref": "@e1"}], observe_after="none")
        await rig.core.act(EID, [{"type": "close_popup"}], observe_after="none")
        assert ("Target.closeTarget", "popup") in rig.commands and fresh.active_target_id == "parent"

    asyncio.run(check())


@pytest.mark.parametrize("change", ["target", "empty", "browser", "handoff", "bad_seq", "duplicate"])
def test_unconfirmed_tab_stops_before_input_or_default_attach(rig, change):
    async def check():
        old, _ = await with_popup(rig)
        old._ws.closed = True
        if change == "target":
            rig.tabs[-1] = page("replacement")
        elif change == "empty":
            rig.tabs.clear()
        elif change == "browser":
            rig.browser = "browser-two"
        elif change == "handoff":
            rig.seq += 1  # Started AND completed offline, same lease, same target IDs.
        elif change == "duplicate":
            rig.tabs.append(page("popup"))
        else:
            rig.seq = False
        with pytest.raises(constants.HarnessError) as error:
            await rig.core.act(EID, [{"type": "press", "key": "Enter"}], observe_after="none")
        assert error.value.status == 409
        assert rig.commands == [("Target.setDiscoverTargets", None), ("Target.getTargets", None)]
        assert not rig.sessions[-1].is_open and not rig.core._sessions
        assert ("POST", "claim") not in rig.http

    asyncio.run(check())


@pytest.mark.parametrize("site", ["Browser.getVersion", "Target.getTargets", "Target.attachToTarget"])
@pytest.mark.parametrize("code,status", [("CDP_ERROR", 0), ("OBSERVATION_PAGE_CHANGED", 409),
                                         ("FORBIDDEN", 403), ("ENV_HANDOFF_PENDING", 423)])
def test_page_and_permission_errors_are_not_retried_as_disconnects(rig, site, code, status):
    async def check():
        old, lease = await with_popup(rig)
        old._ws.closed = site != "Browser.getVersion"
        fault = constants.HarnessError("fixture", code, status)
        rig.failures[site] = fault
        with pytest.raises(constants.HarnessError) as error:
            await rig.core._get_exclusive_session(EID)
        assert error.value is fault and not rig.core._sessions
        assert not rig.sessions[-1].is_open
        assert [name for name, _ in rig.commands].count(site) == 1
        assert ("POST", "claim") not in rig.http
        assert (KEY in rig.core._leases) == (status != 403)
        assert lease.paused_by_handoff == (status == 423)

    asyncio.run(check())


@pytest.mark.parametrize("reason", ["release", "reclaim", "expired", "handoff", "idle_handoff", "pending"])
def test_new_lease_or_handoff_starts_without_prior_ownership(rig, reason):
    async def check():
        old, lease = await with_popup(rig)
        if reason == "release":
            await rig.core.release_env(EID)
        elif reason == "reclaim":
            rig.lid = "lease-two"
            await rig.core.claim_env(EID)
        elif reason == "expired":
            old._ws.closed = True
            old._closed_code = 4409
            rig.lid = "lease-two"
        else:
            if reason == "handoff":
                await rig.core.request_handoff(EID)
            else:
                rig.seq += 1
                rig.state = "pending"
                old._ws.closed = True
                if reason == "idle_handoff":
                    old._closed_code = 4423
            with pytest.raises(constants.HarnessError) as error:
                await rig.core._get_exclusive_session(EID)
            assert error.value.error_code == "ENV_HANDOFF_PENDING" and lease.paused_by_handoff
            assert not rig.core._sessions
            rig.state = "none"
        fresh, current = await rig.core._get_exclusive_session(EID)
        assert (current is lease) == (reason in {"handoff", "idle_handoff", "pending"})
        assert not old.is_open and fresh.active_target_id == "first"
        assert not fresh.agent_opened_targets and not fresh.opener_stack and not fresh.ref_table
        assert ("Target.attachToTarget", "popup") not in rig.commands

    asyncio.run(check())


@pytest.mark.parametrize("site", ["idle", "renew", "version", "wait-resume", "resume"])
def test_revocation_never_reclaims_or_attaches(rig, site):
    async def check():
        old, lease = await with_popup(rig)
        old._ws.closed = True
        if site == "idle":
            old._closed_code = 4403
        else:
            if site == "renew":
                lease.expires_mono = time.monotonic() + 1
            if site == "resume":
                lease.paused_by_handoff = True
            rig.failures[EID if site == "resume" else site] = (403, {"error_code": "FORBIDDEN"})
        with pytest.raises(constants.HarnessError) as error:
            await rig.core.observe(EID, mode="receipt")
        assert error.value.status == 403 and KEY not in rig.core._leases
        assert not rig.core._sessions and not rig.sessions[-1].is_open
        assert ("POST", "claim") not in rig.http
        assert all(name != "Target.attachToTarget" for name, _ in rig.commands)

    asyncio.run(check())


def test_lost_input_ack_only_recovers_on_next_observation(rig):
    async def check():
        old, _ = await with_popup(rig)
        old.open_dialogs.clear()
        old.ref_table.clear()
        rig.failures["Input.dispatchKeyEvent"] = ConnectionError("lost ack")
        with pytest.raises(constants.HarnessError) as error:
            await rig.core.act(EID, [{"type": "press", "key": "Enter"}, {"type": "reload"}])
        assert error.value.error_code == "ACTION_OUTCOME_UNKNOWN"
        assert len(rig.sessions) == 1 and not rig.core._sessions and not old.is_open
        rig.core._capture_once_on_session = AsyncMock(return_value=(
            "receipt", None, {"url": old.active_url, "title": "Updated", "total_dom_nodes": 9},
        ))
        await rig.core.observe(EID, mode="receipt")
        recovered = rig.core._capture_once_on_session.await_args.args[0]
        assert recovered is not old and recovered.active_target_id == "popup"
        assert rig.commands.count(("Input.dispatchKeyEvent", None)) == 1
        assert ("Page.reload", None) not in rig.commands

    asyncio.run(check())


def test_interrupted_close_does_not_restore_relinquished_ownership(rig):
    async def check():
        old, _ = await with_popup(rig)
        old.open_dialogs.clear()
        old.ref_table.clear()
        rig.failures["Target.closeTarget"] = ConnectionError("close outcome unknown")
        with pytest.raises(constants.HarnessError) as error:
            await rig.core.act(EID, [{"type": "close_popup"}], observe_after="none")
        assert error.value.error_code == "ACTION_OUTCOME_UNKNOWN"
        fresh, _ = await rig.core._get_exclusive_session(EID)
        assert fresh.active_target_id == "popup" and "popup" not in fresh.agent_opened_targets
        assert fresh.opener_stack == ["gone"]
        assert rig.commands.count(("Target.closeTarget", "popup")) == 1

    asyncio.run(check())


def test_missing_parent_does_not_promote_grandparent(rig):
    async def check():
        old, _ = await with_popup(rig)
        old._ws.closed = True
        rig.tabs = [page("first"), page("gone"), page("popup")]
        fresh, _ = await rig.core._get_exclusive_session(EID)
        assert fresh.active_target_id == "popup" and not fresh.opener_stack
        await rig.core.act(EID, [{"type": "close_popup"}], observe_after="none")
        assert ("Target.closeTarget", "popup") not in rig.commands

    asyncio.run(check())


@pytest.mark.parametrize("change", ["lease_id", "mode", "handoff"])
def test_renewal_cannot_rebind_old_target(rig, change):
    async def check():
        old, lease = await with_popup(rig)
        lease.expires_mono = time.monotonic() + 10
        if change == "handoff":
            rig.seq += 1
        else:
            rig.failures["renew"] = (200, {"env_id": EID, "lease_id": rig.lid, change: "other"})
        with pytest.raises(constants.HarnessError) as error:
            await rig.core._get_exclusive_session(EID)
        assert error.value.status == 409 and rig.http == [("POST", "renew")]
        assert not old.is_open and not rig.core._sessions and not rig.commands

    asyncio.run(check())


def test_target_lost_during_attach_is_not_published(rig, monkeypatch):
    async def check():
        old, _ = await with_popup(rig)
        old._ws.closed = True
        attach = cdp_session.NativeCDPSession.attach_page

        async def lose_tab(self, target_id, **kwargs):
            await attach(self, target_id, **kwargs)
            self._handle_event({"method": "Target.targetDestroyed", "params": {"targetId": target_id}})

        monkeypatch.setattr(cdp_session.NativeCDPSession, "attach_page", lose_tab)
        with pytest.raises(constants.HarnessError) as error:
            await rig.core._get_exclusive_session(EID)
        assert error.value.error_code == "OBSERVATION_PAGE_CHANGED"
        assert not rig.core._sessions and not rig.sessions[-1].is_open
        assert not rig.sessions[-1].agent_opened_targets
        assert rig.commands.count(("Target.attachToTarget", "popup")) == 1

    asyncio.run(check())
