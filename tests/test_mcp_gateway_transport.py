"""Client transport and fast action-observation regressions."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
from fp_harness_pkg import cdp_session, config, constants, harness, http_client


def test_proxy_mode_is_explicit(monkeypatch):
    monkeypatch.setenv("FP_BROWSER_CDP_URL", "https://gateway.test/fixture-token")
    monkeypatch.delenv("FP_BROWSER_PROXY_MODE", raising=False)
    assert not config.load_gateway_config().use_env_proxy
    monkeypatch.setenv("FP_BROWSER_PROXY_MODE", "env")
    assert config.load_gateway_config().use_env_proxy
    monkeypatch.setenv("FP_BROWSER_PROXY_MODE", "invalid")
    with pytest.raises(constants.HarnessError) as err:
        config.load_gateway_config()
    assert err.value.error_code == "CONFIG_INVALID"


@pytest.mark.parametrize("use_aiohttp", [True, False])
def test_http_honors_proxy_and_no_proxy_without_following_redirects(monkeypatch, use_aiohttp):
    if not use_aiohttp:
        monkeypatch.setattr(http_client, "aiohttp", None)

    async def verify():
        seen = {"proxy": [], "target": []}

        async def serve(reader, writer, role):
            raw = await reader.readuntil(b"\r\n\r\n")
            path = raw.split(b"\r\n", 1)[0].split()[1]
            seen[role].append(path)
            if path.endswith(b"/redirect"):
                response = b"HTTP/1.1 302 Found\r\nLocation: /must-not-follow\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            else:
                response = b"HTTP/1.1 200 OK\r\nContent-Length: 11\r\nConnection: close\r\n\r\n{\"ok\":true}"
            writer.write(response)
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        proxy = await asyncio.start_server(lambda r, w: serve(r, w, "proxy"), "127.0.0.1", 0)
        target = await asyncio.start_server(lambda r, w: serve(r, w, "target"), "127.0.0.1", 0)
        url = f"http://127.0.0.1:{target.sockets[0].getsockname()[1]}"
        monkeypatch.setenv("FP_BROWSER_CDP_URL", url + "/fixture-token")
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy.sockets[0].getsockname()[1]}")
        monkeypatch.setenv("no_proxy", "")
        monkeypatch.setenv("NO_PROXY", "")
        client = http_client.AsyncHTTPClient()
        try:
            monkeypatch.setenv("FP_BROWSER_PROXY_MODE", "env")
            env = config.load_gateway_config()
            assert await client.request_json("GET", url + "/via-proxy", gw=env) == (200, {"ok": True})
            monkeypatch.setenv("FP_BROWSER_PROXY_MODE", "direct")
            direct = config.load_gateway_config()
            assert await client.request_json("GET", url + "/direct", gw=direct) == (200, {"ok": True})
            monkeypatch.setenv("no_proxy", "127.0.0.1")
            assert await client.request_json("GET", url + "/bypass", gw=env) == (200, {"ok": True})
            with pytest.raises(constants.HarnessError) as err:
                await client.request_json("GET", url + "/redirect", gw=env)
            assert err.value.error_code == "GATEWAY_REDIRECT"
            assert seen["proxy"] == [url.encode() + b"/via-proxy"]
            assert seen["target"] == [b"/direct", b"/bypass", b"/redirect"]
        finally:
            await client.close()
            proxy.close()
            target.close()
            await proxy.wait_closed()
            await target.wait_closed()

    asyncio.run(verify())


@pytest.mark.parametrize("env_proxy,expected", [(True, True), (False, None)])
def test_websocket_uses_the_same_proxy_mode(monkeypatch, env_proxy, expected):
    calls = []

    async def connect(*args, **kwargs):
        calls.append(kwargs["proxy"])
        raise OSError("fixture: do not connect")

    monkeypatch.setattr(cdp_session, "_GatewayConnect", connect)
    gw = constants.GatewayEndpointConfig(
        "https://test", "wss://test", "https://test", "wss://test", "", use_env_proxy=env_proxy
    )
    client = cdp_session.NativeCDPSession("env-01", "wss://test", "exclusive", gw)
    with pytest.raises(ConnectionError):
        asyncio.run(client.connect())
    assert calls == [expected]


def test_action_receipt_reuses_open_session_without_fetching_presentation_metadata():
    c = harness.BrowserHarnessCore()
    c._gw = SimpleNamespace(http_base="https://test")
    c._get_exclusive_session = AsyncMock(side_effect=AssertionError("duplicate session probe"))
    c._http.request_json = AsyncMock(side_effect=AssertionError("receipt does not need profile labels"))
    c._capture_once_on_session = AsyncMock(return_value=("fixture", None, {
        "url": "about:blank", "title": "test", "total_dom_nodes": 5,
    }))
    session = SimpleNamespace(is_open=True)
    lease = object()
    out = asyncio.run(c._observe_unlocked("env-01", mode="receipt", action_session=(session, lease)))
    assert out[0] == "fixture"
    c._capture_once_on_session.assert_awaited_once_with(
        session, lease=lease, env_meta=None, mode="receipt", full_ax=False, max_elements=80, timeout_scale=0.5
    )


def test_closed_action_session_falls_back_to_normal_lookup():
    c = harness.BrowserHarnessCore()
    c._gw = SimpleNamespace(http_base="https://test")
    old, new, lease = SimpleNamespace(is_open=False), object(), object()
    c._get_exclusive_session = AsyncMock(return_value=(new, lease))
    c._capture_once_on_session = AsyncMock(return_value=("fixture", None, {
        "url": "about:blank", "title": "test", "total_dom_nodes": 5,
    }))
    asyncio.run(c._observe_unlocked("env-01", mode="receipt", action_session=(old, object())))
    c._get_exclusive_session.assert_awaited_once_with("env-01")
    assert c._capture_once_on_session.await_args.args[0] is new


def test_recently_responsive_counts_only_successful_command_replies():
    async def run():
        gw = constants.GatewayEndpointConfig("https://x", "wss://x", "https://x", "wss://x", "")
        session = cdp_session.NativeCDPSession("env-01", "wss://x/test", "exclusive", gw)
        outcome = {"reply": {"result": {"ok": True}}}

        async def send(_):
            for fut in session._pending.values():
                if outcome["reply"] is not None:
                    fut.set_result(outcome["reply"])

        session._ws = SimpleNamespace(closed=False, send=send)
        session._reader_task = asyncio.get_running_loop().create_future()
        assert not session.recently_responsive
        await session.send("Browser.getVersion")
        assert session.recently_responsive
        session._pending[999] = asyncio.get_running_loop().create_future()
        assert not session.recently_responsive
        session._pending.pop(999).cancel()
        outcome["reply"] = {"error": {"code": -32000, "message": "nope"}}
        session._last_reply_mono = None
        with pytest.raises(constants.HarnessError) as err:
            await session.send("Browser.getVersion")
        assert err.value.error_code == "CDP_ERROR" and not session.recently_responsive
        outcome["reply"] = None
        with pytest.raises(TimeoutError):
            await session.send("Browser.getVersion", timeout=0.02)
        assert session._last_reply_mono is None and not session.recently_responsive

    asyncio.run(run())


def test_websocket_does_not_follow_redirect():
    async def verify():
        requests = []

        async def handler(reader, writer):
            request = await reader.readuntil(b"\r\n\r\n")
            requests.append(request.split(b"\r\n", 1)[0])
            writer.write(
                b"HTTP/1.1 302 Found\r\nLocation: /must-not-follow\r\n"
                b"Content-Length: 0\r\nConnection: close\r\n\r\n"
            )
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        async with await asyncio.start_server(handler, "127.0.0.1", 0) as listener:
            hp = f"127.0.0.1:{listener.sockets[0].getsockname()[1]}"
            http_base, ws_base = f"http://{hp}", f"ws://{hp}"
            gw = constants.GatewayEndpointConfig(
                http_base, ws_base, http_base, ws_base, "fixture-token"
            )
            session = cdp_session.NativeCDPSession(
                "env-01", ws_base + "/fixture-token/devtools/browser/mock", "exclusive", gw
            )
            with pytest.raises(ConnectionError):
                await session.connect(timeout=3)
            assert requests == [b"GET /fixture-token/devtools/browser/mock HTTP/1.1"]

    asyncio.run(verify())


def test_receipt_reconnects_for_observation_only_after_transient_disconnect(monkeypatch):
    core = harness.BrowserHarnessCore()
    core._gw = SimpleNamespace(http_base="https://test")
    old, new, lease = SimpleNamespace(is_open=True, close=AsyncMock()), object(), object()
    core._sessions["env-01"] = old
    core._get_exclusive_session = AsyncMock(return_value=(new, lease))
    core._capture_once_on_session = AsyncMock(side_effect=[
        ConnectionError("read interrupted"),
        ("new snapshot", None, {"url": "about:blank", "title": "test", "total_dom_nodes": 5}),
    ])
    monkeypatch.setattr(harness.const, "BACKOFF_DELAYS", [0])
    out = asyncio.run(core._observe_unlocked("env-01", mode="receipt", action_session=(old, lease)))
    assert out[2]["retries_used"] == 1
    assert [call.args[0] for call in core._capture_once_on_session.await_args_list] == [old, new]
    old.close.assert_awaited_once()


def test_metadata_request_overlaps_read_only_capture(monkeypatch):
    async def verify():
        core = harness.BrowserHarnessCore()
        gw = constants.GatewayEndpointConfig(
            "https://gateway", "wss://gateway", "https://gateway", "wss://gateway", ""
        )
        core._gw = gw
        cdp = cdp_session.NativeCDPSession("env-01", "wss://gateway", "exclusive", gw)
        cdp.active_target_id = "fixture-target"
        cdp.active_session_id = "fixture-session"
        cdp.active_url = "about:blank"
        cdp.refresh_tab_list = AsyncMock(return_value=([], 1))
        meta_started, capture_started = asyncio.Event(), asyncio.Event()

        async def send(*a, **k):
            capture_started.set()
            await meta_started.wait()
            return {}

        async def profile(*a, **k):
            meta_started.set()
            await capture_started.wait()
            return 200, {"profile": {"name": "Fixture workspace"}}

        cdp.send = send
        core._http.request_json = profile
        core._get_exclusive_session = AsyncMock(return_value=(cdp, SimpleNamespace(
            env_id="env-01", owner="tester", mode="exclusive", expires_mono=0,
        )))
        monkeypatch.setattr(harness.obs, "_extract_candidates_from_snapshot", lambda *a, **k: ([], {}, 5))
        response, image, _ = await asyncio.wait_for(
            core._observe_unlocked("env-01", mode="compact"), timeout=2
        )
        assert "Fixture workspace" in response
        assert image is None

    asyncio.run(verify())


@pytest.mark.parametrize(("close_code", "expected"), [
    (1006, None), (4423, "ENV_HANDOFF_PENDING"), (4403, "FORBIDDEN"), (4409, "LEASE_EXPIRED"),
])
def test_socket_closure_during_write_uses_same_transport_classification(close_code, expected):
    from websockets.exceptions import ConnectionClosedError
    from websockets.frames import Close
    from websockets.protocol import State

    def closed():
        return ConnectionClosedError(None if close_code == 1006 else Close(close_code, ""), None)

    async def run():
        gw = constants.GatewayEndpointConfig("https://x", "wss://x", "https://x", "wss://x", "")
        session = cdp_session.NativeCDPSession("env-01", "wss://x/test", "exclusive", gw)
        session.active_session_id = "tab"

        async def send(_):
            # Imitate a reader notification arriving as the write fails.
            for fut in session._pending.values():
                fut.set_exception(ConnectionError("reader saw socket close"))
            raise closed()

        session._ws = SimpleNamespace(state=State.OPEN, close_code=close_code, close_reason="", send=send)
        if expected is None:
            with pytest.raises(ConnectionError):
                await session.send("Input.dispatchKeyEvent", {"key":"Enter"}, session_id="tab")
        else:
            with pytest.raises(constants.HarnessError) as err:
                await session.send("Input.dispatchKeyEvent", {"key":"Enter"}, session_id="tab")
            assert err.value.error_code == expected
        assert not session._pending and not session._pending_page_input

    asyncio.run(run())
