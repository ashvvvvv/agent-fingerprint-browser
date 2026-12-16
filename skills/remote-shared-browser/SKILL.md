---
name: remote-shared-browser
description: Coordinate, inspect, and operate isolated multi-workspace enterprise Chrome environments shared with the human operator via the fp_browser MCP toolset.
---

# Remote Shared Multi-Workspace Enterprise Browser (`fp_browser` v2)

The AI agent shares persistent, isolated Chrome workspaces (`env-01`, `env-02`, ...) with the human operator on a shared remote desktop (accessible via Web noVNC or RDP, with workspace configuration managed through the built-in multi-workspace console). Each workspace maintains its own isolated profile directory, cookies, storage, tags, OS font/locale profile, DPR/window geometry, timezone, and optional proxy configuration, visually distinguished on the shared desktop by a color-coded window border and top status capsule.

## Configuration

`fp_browser_mcp.py` resolves the controlled CDP gateway URL in the following order:
1. Environment variable `FP_BROWSER_CDP_URL` (preferred, e.g. `https://cdp.example.com/<CDP_TOKEN>`) or `BROWSER_CDP_URL`.
2. Fallback configuration key `browser.cdp_url` in `~/.hermes/config.yaml` (or `$HERMES_HOME/config.yaml`).

## 1. Preferred Toolset & Safety Rules

Always prefer the **`fp_browser` MCP tools** (registered in Hermes as `mcp__fp_browser__fp_*`, or `fp_*` in standard MCP clients) over generic browser tools when operating remote shared workspaces:

| MCP Tool Name | Hermes Tool Name | Purpose |
| :--- | :--- | :--- |
| `fp_list_envs` | `mcp__fp_browser__fp_list_envs` | List authorized workspaces, `tags`, `pool_eligible` (`true` = in auto-allocation pool; `false` = protected explicit-only account), border colors, running state, `availability`, active tab summary, lease status, and handoff state. Accepts optional `tag` filter (comma-separated for multi-tag AND matching). |
| `fp_claim_env` | `mcp__fp_browser__fp_claim_env` | Claim an exclusive workspace lease (`env_id` or `"auto"`, optionally filtered by `tags: [...]` when claiming from the auto-allocation pool; workspaces with `pool_eligible=false` are skipped by `"auto"` and require an explicit `env_id`) and start the workspace in the background without stealing desktop focus. Pass `tab_resume` with a `TAB_RESUME` bookmark and explicit `env_id` to reclaim that exact open tab after a restart. |
| `fp_observe` | `mcp__fp_browser__fp_observe` | Read-only workspace snapshot returning a 5-line HUD header, `@eN` interactive refs, and optional out-of-band `[N]` visual marks (`mode="som"`). |
| `fp_act` | `mcp__fp_browser__fp_act` | Execute single or batched native actions (`click`, `type`, `fill`, `press`, `scroll`, `drag_slider`, `drag_to`, `navigate`, `switch_tab`, `back_or_close_popup`) with automatic micro-settle and popup tab following. |
| `fp_verify_readonly` | `mcp__fp_browser__fp_verify_readonly` | Independent hardware-enforced read-only inspection (`mode="som"`), automatically acquiring and releasing a short-lived `readonly` lease. |
| `fp_request_handoff` | `mcp__fp_browser__fp_request_handoff` | After the operator chooses manual control in chat, pause the workspace without opening a window or adding a proactive console alert. Returns the occurrence sequence. |
| `fp_wait_handoff` | `mcp__fp_browser__fp_wait_handoff` | Wait for that exact sequence without opening a window, creating another request, or reading the page. |
| `fp_release_env` | `mcp__fp_browser__fp_release_env` | Release the exclusive workspace lease when your task finishes. |

### Prohibited Legacy Operations
1. **Never use DOM-injected visual annotation overlays (`browser_vision(..., annotate=True)`)**: DOM-injected overlays mutate live page nodes. Whenever visual layout or unlabeled controls need inspection, call `fp_observe(env_id=..., mode="som")`, which renders `[N]` boxes strictly out-of-band on PNG bytes in Python (`[N]` matches `@eN`).
2. **Never call `POST <CDP_URL>/profiles/<env_id>/activate` during concurrent or multi-workspace tasks**: Mutating the global default target causes concurrent workers (`delegate_task` or parallel subagents) to collide on the same window. Always pass `env_id` explicitly to `fp_*` tools; `fp_browser` isolates each workspace via per-environment Capability Leases in memory without exposing credentials.
3. **Preserve user tabs & session data**: Never clear cookies/storage or close tabs that the human operator opened prior to your task. Use `back_or_close_popup` to safely return from popup tabs opened during your task.

---

## 2. Three-Tier Targeting & Batch Execution

Every `fp_observe` response begins with a 5-line HUD header disclosing active tab, CSS viewport (`css=WxH`), screenshot resolution (`IMAGE: WxH`), delta changes (`+ [NEW]`), and `COMPLIANCE_GATE`:

1. **Tier 1 — Semantic Reference (`ref="@eN"`)**: Preferred for standard buttons, links, and form inputs listed in `fp_observe`. Automatically scrolls into view and verifies live geometry (`STALE_REF` prompts a clean re-observe instead of mis-clicking).
2. **Tier 2 — Out-of-Band Visual Tag (`mark=N`)**: Matches the `[N]` badge rendered by `fp_observe(mode="som")` (`mark=5` targets the exact same element as `ref="@e5"`).
3. **Tier 3 — Explicit Coordinates (`x`, `y`, `coord_space`)**: For canvas controls or unindexed icons, pass named numeric `x` (horizontal from left) and `y` (vertical from top) **together with a required `coord_space`**:
   - `"norm_1000"`: Normalized `0..1000` coordinates relative to the viewport.
   - `"image_px"`: Pixel coordinates measured on the most recent screenshot (`IMAGE: WxH`).
   - `"viewport_css"`: Direct CSS viewport pixel coordinates (`css=WxH`).
   *(Unnamed `[x, y]` arrays and `coord_space="auto"` are rejected to prevent coordinate-space ambiguity.)*

### Batching Sequential Steps
Combine predictable form or search flows into one `fp_act` call to minimize round trips:
```json
{
  "env_id": "env-01",
  "actions": [
    {"type": "fill", "ref": "@e3", "text": "quarterly report"},
    {"type": "click", "ref": "@e4"}
  ],
  "observe_after": "compact"
}
```
If an intermediate step triggers a top-level navigation, opens a new `target="_blank"` tab (automatically followed via CDP `sessionId` without stealing X11 window focus), or triggers a dialog, `fp_act` safely halts remaining steps (`stopped_at_step`) and returns the new page snapshot.

When the next steps already have safe targets, bundle them with an `expect` checkpoint
on the action whose result must be verified. Use `origin` or `title_contains` to check page identity.
For status messages or counters, prefer `accessible_text_equals` (case-sensitive, trimmed) over
`accessible_text_contains` (case-insensitive substring). Choose just one and use a result unique to
this action. With either positive text check, add `fail_if_accessible_text_equals` for a known
failure message. A matching failure stops the batch even if success is also visible.
For asynchronous results, `expect_timeout_ms` up to 8000 repeats reads without resending input.
If a checkpoint fails, observe the page before deciding how to continue. Never replay a batch
on `ACTION_OUTCOME_UNKNOWN` or `POST_ACTION_OBSERVATION_FAILED`. Inspect `executed_steps`,
`verified_steps` (zero-based indices), and the stop reason when available. On
`OBSERVATION_PAGE_CHANGED`, discard old references and observe again. Observation retries do not reload the page.

When a torn read hits a document change on the same live tab, the client re-reads in place with
backoff without replaying input; only a changed tab or connection surfaces `OBSERVATION_PAGE_CHANGED`.

Every observation ends with a stable tab bookmark `[TAB_RESUME: tab1_<32 hex>]` (also in
`meta.tab_resume`), and `POST_ACTION_OBSERVATION_FAILED.details.tab_resume` carries the same bookmark.
After the MCP process exits or restarts, call `fp_claim_env(env_id=..., tab_resume="tab1_...")` with
an explicit workspace ID to reclaim that exact tab (exclusive, non-ephemeral leases only). The bookmark
is derived from gateway origin, workspace, browser instance, and tab ID only — it contains no URL,
title, or gateway token. If the tab is missing, duplicated, or cannot be confirmed, the claim returns
`409 TAB_RESUME_NOT_FOUND`, releases the newly claimed lease, and never silently falls back to a default
tab. A resumed session never inherits `close_popup` rights. Omit `tab_resume` or call `fp_release_env`
to return to normal default-tab selection.

For ordinary text fields, `text_mode: "insert"` avoids per-key traffic; leave the default for
widgets whose behavior depends on key events. If a freshly observed top-level text field
does not require a pointer click, use `focus_mode: "element"` with its `ref` and
`text_mode: "insert"`. If focus cannot be verified, observe again instead of sending
text to the previously focused element.

### Scrolling, readback, and constrained list sorting

A `scroll` sends one wheel event by default. `wheel_steps` is scroll-only, accepts integers `1..3` (default `1`), and splits the same total delta across events for pages that need multiple wheel events; it does not repeat the full distance. Use a fresh named `ref` to direct the wheel to a local scroll area. When the browser reports a known range, the element state may include `[scroll-y=current/max]` in CSS pixels. `ROOT_SCROLL` is top-level only; a missing local state is not proof that a region cannot scroll. For a pure `scroll` batch with no `expect` and no interruption, the default `observe_after="receipt"` directly returns `[ROOT_SCROLL: x=... y=... CSS px]` (and `meta.root_scroll_css`) without a full DOM snapshot; it still reads the full accessibility tree for compliance gates and falls back to the full receipt when evidence is missing. Do not switch to `compact` just to read the scroll position.

`[PAGE_STATUS]` is a small readout of accessible `status`, `alert`, or live-region text (up to five messages, 160 characters each, only when no compliance gate or dialog is active), not general page content. `fp_observe(full_ax=true)` adds at most 40 unique accessible names and may include offscreen text; it is not the full DOM. For `fp_act`, the summary is returned only with `observe_after=compact`, `som`, or `raw`; the default `receipt` and `none` do not include it.

`drag_to` also supports a constrained reorder of two named, enabled `li` refs in the same observed `sort-group`: the rows must be in one top-level `ol` or `ul`, use `cursor: grab`, and the action must include a text `expect` describing the new order. For example, replace both refs with fresh observations before use:

```json
{"type":"drag_to","ref":"@e4","target_ref":"@e9","expect":{"accessible_text_equals":"Water room → Air room → Power room"}}
```

This is a center-to-center pointer drag for ordinary sortable rows, not arbitrary list or coordinate dragging; native `draggable`/HTML5 `DataTransfer`, cross-group, cross-frame/window, desktop, and unmarked arbitrary targets are unsupported. The existing marked-control path still requires an observable `data-fp-drag-source` and `data-fp-drop-target` on hit-testable endpoints in the same top-level page; those markers and the sortable-list path are not interchangeable.

---

## 3. Network Resilience & Human-in-the-Loop Compliance

1. **Transient Network / Proxy Jitter**:
   - `fp_observe` and `fp_act(navigate)` automatically retry transient proxy/connection errors (`ERR_TIMED_OUT`, `ERR_CONNECTION_*`, `ERR_PROXY_*`, HTTP `502/503/504`, or unready blank frames) up to 3 times with exponential backoff (`1.2s -> 2.5s -> 4.0s`).
   - Do **not** trigger human handoff on a single transient network hiccup; only request assistance if retries remain unsuccessful.
2. **Verification Challenges, 2FA, Login Expiry & High-Impact Actions**:
   - When the HUD header reports `[COMPLIANCE_GATE: handoff_required (reason=...)]` (such as a human verification challenge / CAPTCHA / Turnstile, 2FA/OTP prompt, or expired login session), **never** attempt to click, solve, wait out, or work around the challenge.
   - Likewise, pause before irreversible high-impact operations (payments, account/security changes, deletions).
   - First stop this workflow and tell the operator **in the current chat** which workspace and step need their help. Wait for them to choose manual control; do not open a window or create a handoff just to send the notice.
   - If they choose to take over, call `fp_request_handoff(env_id=..., reason=..., message=...)` before they interact with the workspace. Direct them to the workspace row in the management console. They can open that workspace via Web noVNC or RDP, finish the manual step, and then choose **完成接管**.
   - Save the returned `handoff.seq` and call `fp_wait_handoff(env_id=..., seq=...)` when ready to wait. If pending, repeat the wait with the same sequence, not the request. If stale, check the current occurrence instead of assuming it was resolved. After a confirmed resolution, run `fp_observe` again; never replay an interrupted batch or use its old references.
   - While a workspace is in `handoff_pending`, automated read/write and screenshot requests to that workspace return `423 ENV_HANDOFF_PENDING` to protect credential entry privacy and keyboard focus, while other workspaces (`env-02`, etc.) continue operating normally in the background.

---

## 4. Multi-Agent & Tag-Based Coordination Pattern

When operating across multiple accounts or workspaces concurrently:
1. **Tag-Aware Discovery**: Call `fp_list_envs()` (or `fp_list_envs(tag="...")` when the user specifies an account group/purpose tag) to inspect `tags`, `agent_enabled`, `active_tab`, and `availability == "free"`, then assign **one distinct `env_id` per worker subagent**.
2. **Worker Claim**: Call `fp_claim_env(env_id=..., owner=...)` — or `fp_claim_env(env_id="auto", tags=["..."], owner=...)` to atomically claim any free workspace matching required tags -> `fp_observe` / `fp_act` -> `fp_release_env(env_id=...)` when finished.
3. **Independent Verification**: Call `fp_verify_readonly(env_id=..., mode="som")` to capture an independent, non-intrusive read-only verification snapshot without disturbing desktop focus.
