"""The extracted resolver does not emit input or change the shared action contract."""
import asyncio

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
def test_verification_reference_stops_before_scroll_or_input(kind):
    page = fixture_page("form")
    page.ref_table[1] = const.InteractiveRef(1,21,"textbox","input","Verify you are human","",(10,10,20,20),(20,20))
    step = {"type":kind,"ref":"@e1"}
    if kind == "type":
        step.update(focus_mode="element",text_mode="insert")
    with pytest.raises(const.HarnessError) as err:
        asyncio.run(action_target.resolve(page, step))
    assert err.value.error_code == "COMPLIANCE_GATE_BLOCKED"
    page.send.assert_not_awaited()
