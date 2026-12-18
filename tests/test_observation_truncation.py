"""Observation output trimming: head+tail ref truncation notice and merged full_ax text (P1-B)."""
import asyncio
from unittest.mock import AsyncMock

from fp_harness_pkg import constants, harness, observation
from test_checked_batches import fixture_page


def make_refs(n, *, in_subframe=True):
    return [
        constants.InteractiveRef(i, 100 + i, "button", "button", f"Btn {i}", "", (10, 10 * i, 40, 20), (30, 10 * i + 10),
                                 in_subframe=in_subframe)
        for i in range(1, n + 1)
    ]


def test_cull_keeps_head_and_tail_when_truncating():
    async def run():
        cdp = fixture_page("x")
        refs = make_refs(100)
        info = {}
        kept = await observation.cull_occluded_refs(cdp, refs, {}, max_candidates=20, tail=5, truncation=info)
        assert [r.backend_node_id for r in kept] == [101 + i for i in range(15)] + [196, 197, 198, 199, 200]
        assert [r.index for r in kept] == list(range(1, 21))
        assert info == {"total": 100, "kept": 20, "omitted": 80, "tail_kept": 5}

    asyncio.run(run())


def test_cull_does_not_truncate_when_under_limit():
    async def run():
        cdp = fixture_page("x")
        refs = make_refs(10)
        info = {}
        kept = await observation.cull_occluded_refs(cdp, refs, {}, max_candidates=20, truncation=info)
        assert [r.backend_node_id for r in kept] == [101 + i for i in range(10)]
        assert info["omitted"] == 0 and info["total"] == 10

    asyncio.run(run())


def _capture(core, page, *, full_ax=False, max_elements=10):
    lease = constants.LeaseRecord("env-01", "exclusive", "lease", "tester", 90, "", "", 0)
    return core._capture_once_on_session(
        page, lease=lease, env_meta=None, mode="compact", full_ax=full_ax, max_elements=max_elements,
    )


def test_observation_reports_truncated_refs_with_tail_kept(monkeypatch):
    core = harness.BrowserHarnessCore()
    page = fixture_page("Fixture")
    refs = make_refs(30, in_subframe=False)  # all probes treated as visible via default mock reply
    monkeypatch.setattr(observation, "_extract_candidates_from_snapshot", lambda *a, **k: (refs, {}, 40))
    text, _, meta = asyncio.run(_capture(core, page, max_elements=10))
    assert "[... 20 more interactive elements omitted; scroll or narrow the view to reach them]" in text
    assert "@e1 " in text and "@e10 " in text and "@e11 " not in text
    assert meta["truncated"] == {"omitted": 20, "candidates_total": 30}
    assert page.ref_table[10].backend_node_id == 130 and page.ref_table[1].backend_node_id == 101


def test_full_ax_text_is_merged_into_compact_lines(monkeypatch):
    core = harness.BrowserHarnessCore()
    page = fixture_page("Fixture")
    texts = ["Alpha", "Beta", "Alpha"] + [f"Item {i}" for i in range(60)]
    monkeypatch.setattr(observation, "_extract_candidates_from_snapshot", lambda *a, **k: ([], {}, 5))
    monkeypatch.setattr(observation, "_parse_ax_map", lambda ax: ({}, texts))
    text, _, _ = asyncio.run(_capture(core, page, full_ax=True))
    assert "--- Accessible Text Summary (may include offscreen text) ---" in text
    summary = text.split("--- Accessible Text Summary (may include offscreen text) ---\n", 1)[1].strip()
    lines = summary.splitlines()
    assert len(lines) == 1 and lines[0].startswith("Alpha · Beta · Item 0")
    assert lines[0].count("Alpha") == 1
    assert len(summary) <= 3200
