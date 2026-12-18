"""Coordinate drag action (drag_xy) for canvas/iframe drag challenges."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from fp_harness_pkg import constants, harness
from fp_harness_pkg import input_dispatch as inp
from test_checked_batches import fixture_page
from test_input_pipelining import live_session


def test_dispatch_mouse_drag_emits_press_moves_release_in_one_batch():
    async def run():
        session, sent = live_session([9])  # moved + pressed + 6 moves + released
        await inp.dispatch_mouse_drag(session, 100, 100, 200, 150, steps=6)
        types = [p["params"]["type"] for p in sent]
        assert types == ["mouseMoved", "mousePressed"] + ["mouseMoved"] * 6 + ["mouseReleased"]
        assert sent[0]["params"]["buttons"] == 0
        assert sent[1]["params"]["button"] == "left" and sent[1]["params"]["buttons"] == 1
        assert all(p["params"]["buttons"] == 1 and p["params"]["button"] == "left" for p in sent[2:8])
        assert sent[7]["params"]["x"] == 200 and sent[7]["params"]["y"] == 150
        assert sent[8]["params"]["buttons"] == 0 and sent[8]["params"]["x"] == 200
        assert session.last_mouse_xy == (200, 150)

    asyncio.run(run())


def test_act_drag_xy_converts_coords_and_settles(monkeypatch):
    page = fixture_page("Ready")
    core = harness.BrowserHarnessCore()
    core._get_exclusive_session = AsyncMock(return_value=(page, None))
    drag = AsyncMock()
    monkeypatch.setattr(inp, "dispatch_mouse_drag", drag)
    _, _, meta = asyncio.run(core.act("env-01", [{
        "type": "drag_xy", "from_x": 100, "from_y": 200, "to_x": 400, "to_y": 300,
        "coord_space": "viewport_css", "steps": 8,
    }], observe_after="none"))
    drag.assert_awaited_once()
    args, kwargs = drag.await_args
    assert args[1:5] == (100, 200, 400, 300) and kwargs == {"steps": 8}
    assert meta["steps"][0]["type"] == "drag_xy" and meta["steps"][0]["to"] == [400, 300]
    assert page.micro_settle.await_args.kwargs["nav_window_ms"] == 140


@pytest.mark.parametrize("bad", [
    {"type": "drag_xy", "from_x": 1, "from_y": 2, "to_x": 3, "coord_space": "viewport_css"},
    {"type": "drag_xy", "from_x": "a", "from_y": 2, "to_x": 3, "to_y": 4, "coord_space": "viewport_css"},
    {"type": "drag_xy", "from_x": 1, "from_y": 2, "to_x": 3, "to_y": 4, "coord_space": "guess"},
    {"type": "drag_xy", "from_x": 1, "from_y": 2, "to_x": 3, "to_y": 4, "coord_space": "viewport_css", "steps": 1},
])
def test_drag_xy_validation(bad):
    core = harness.BrowserHarnessCore()
    with pytest.raises(constants.HarnessError) as err:
        asyncio.run(core.act("env-01", [bad], observe_after="none"))
    assert err.value.error_code == "BAD_REQUEST"
