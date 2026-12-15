"""Document-scoped CDP state across navigation, target changes and tab refreshes."""
import asyncio

import pytest

from test_checked_batches import fixture_page
from fp_harness_pkg.constants import InteractiveRef


@pytest.fixture
def page():
    page = fixture_page("Receipt")
    del page.refresh_tab_list  # Exercise the real method while keeping send mocked.
    page._session_to_target[page.active_session_id] = page.active_target_id
    page._target_to_session[page.active_target_id] = page.active_session_id
    ref = InteractiveRef(1, 21, "button", "BUTTON", "Print", "", (10, 10, 20, 20), (20, 20))
    page.ref_table[ref.index] = ref
    page._prev_signatures.add(ref.signature())
    page._prev_url_for_delta = page.active_url
    identity = (page.active_session_id, page.active_target_id, page.active_loader_id, page.active_url)
    page.pointer_viewport_hint = (identity, (10, 20))
    return page


def _cached_state(page):
    return (page.ref_table.copy(), page._prev_signatures.copy(),
            page._prev_url_for_delta, page.pointer_viewport_hint)


def _assert_invalidated(page):
    assert page.ref_table == {}
    assert page._prev_signatures == set()
    assert page._prev_url_for_delta == ""
    assert page.pointer_viewport_hint is None


@pytest.mark.parametrize("same_url", [True, False], ids=["reload", "navigate"])
def test_top_level_navigation_invalidates_document(page, same_url):
    url = page.active_url if same_url else "https://example.test/orders"
    page._handle_event({
        "method": "Page.frameNavigated", "sessionId": page.active_session_id,
        "params": {"frame": {"id": "main", "url": url, "loaderId": "next-loader"}},
    })
    assert page.active_url == url
    assert page.active_loader_id == "next-loader"
    _assert_invalidated(page)


@pytest.mark.parametrize("event", [
    {"method": "Page.frameNavigated", "sessionId": "session",
     "params": {"frame": {"parentId": "main", "url": "about:blank", "loaderId": "child-loader"}}},
    {"method": "Page.frameNavigated", "sessionId": "child-session",
     "params": {"frame": {"url": "about:blank", "loaderId": "child-loader"}}},
    {"method": "Target.detachedFromTarget", "params": {"sessionId": "child-session"}},
    {"method": "Target.targetDestroyed", "params": {"targetId": "child"}},
], ids=["subframe", "child-session", "child-detached", "child-destroyed"])
def test_child_events_preserve_top_level_document(page, event):
    page._handle_event({
        "method": "Target.attachedToTarget",
        "params": {"sessionId": "child-session", "targetInfo": {"targetId": "child", "type": "iframe"}},
    })
    before = _cached_state(page)
    url = page.active_url
    page._handle_event(event)
    assert (page.active_target_id, page.active_session_id) == ("tab", "session")
    assert (page.active_url, page.active_loader_id) == (url, "loader")
    assert _cached_state(page) == before


@pytest.mark.parametrize("method, params", [
    ("Target.targetDestroyed", {"targetId": "tab"}),
    ("Target.detachedFromTarget", {"sessionId": "session"}),
])
def test_losing_active_target_invalidates_document(page, method, params):
    page._handle_event({"method": method, "params": params})
    assert page.active_target_id == page.active_session_id == ""
    assert page.active_url == page.active_title == page.active_loader_id == ""
    _assert_invalidated(page)


def test_refresh_detects_a_closed_target_without_destroy_event(page):
    page.send.return_value = {"targetInfos": [{"type": "page", "targetId": "other"}]}
    asyncio.run(page.refresh_tab_list())
    assert list(page.known_pages) == ["other"]
    assert page.active_target_id == page.active_session_id == ""
    assert page.active_url == page.active_title == page.active_loader_id == ""
    _assert_invalidated(page)


def test_attach_same_url_tab_drops_previous_loader_and_document(page):
    page.known_pages["other"] = {"type": "page", "targetId": "other", "url": page.active_url}

    async def send(method, *args, **kwargs):
        if method == "Target.attachToTarget":
            return {"sessionId": "new-session"}
        if method == "Page.getFrameTree":
            raise TimeoutError("frame tree unavailable")
        return {}

    page.send.side_effect = send
    asyncio.run(page.attach_page("other"))
    assert (page.active_target_id, page.active_session_id) == ("other", "new-session")
    assert page.active_loader_id == ""
    _assert_invalidated(page)


def test_refresh_propagates_transport_failure_with_cached_tabs(page):
    assert page.known_pages
    page.send.side_effect = ConnectionError("transport closed")
    with pytest.raises(ConnectionError, match="transport closed"):
        asyncio.run(page.refresh_tab_list())


def _update_metadata(page, source, **fields):
    info = {"type": "page", "targetId": page.active_target_id, **fields}
    if source == "event":
        page._handle_event({"method": "Target.targetInfoChanged", "params": {"targetInfo": info}})
    else:
        tabs = [{"type": "page", "targetId": "other", "url": "about:blank"}, info]
        page.send.return_value = {"targetInfos": tabs}
        assert asyncio.run(page.refresh_tab_list()) == (tabs, 2)


@pytest.mark.parametrize("source", ["event", "refresh"])
@pytest.mark.parametrize("fragment", ["", "#details"], ids=["title-only", "fragment"])
def test_empty_title_clears_title_but_preserves_document(page, source, fragment):
    before = _cached_state(page)
    url = page.active_url + fragment
    _update_metadata(page, source, url=url, title="")
    assert page.active_title == ""
    assert page.active_url == url
    assert _cached_state(page) == before


@pytest.mark.parametrize("source", ["event", "refresh"])
def test_url_change_invalidates_document_and_omitted_title_is_preserved(page, source):
    title = page.active_title
    url = "https://example.test/receipt?id=2"
    _update_metadata(page, source, url=url)
    assert page.active_url == url
    assert page.active_title == title
    _assert_invalidated(page)
