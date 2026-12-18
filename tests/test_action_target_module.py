"""The extracted resolver does not emit input or change the shared action contract."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from fp_harness_pkg import action_target, constants as const
from test_checked_batches import fixture_page


def test_coordinate_resolution_is_pure():
    page = fixture_page("form")
    page.css_w, page.css_h, page.dpr = 200, 200, 1
    assert asyncio.run(action_target.resolve(page, {
        "type":"click", "x":25, "y":35, "coord_space":"viewport_css",
    })) == (25, 35, None)
    page.send.assert_not_awaited()


@pytest.mark.parametrize("kind", ["click", "type"])
def test_verification_reference_resolves_like_any_other_element(kind):
    page = fixture_page("form")
    page.css_w, page.css_h, page.dpr = 200, 200, 1
    page.ref_table[1] = const.InteractiveRef(1,21,"textbox","input","Verify you are human","",(10,10,20,20),(20,20))
    page.send = AsyncMock(side_effect=[{}, {"quads": [[20,20,40,20,40,40,20,40]]}])
    step = {"type":kind,"ref":"@e1"}
    if kind == "type":
        step.update(focus_mode="element",text_mode="insert")
    qx, qy, ref = asyncio.run(action_target.resolve(page, step))
    assert ref is page.ref_table[1]
    if kind == "click":
        assert qx is not None and qy is not None
    else:
        assert qx is None and qy is None
    page.send.assert_awaited()
