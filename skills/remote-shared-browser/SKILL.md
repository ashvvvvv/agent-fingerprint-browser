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
| `fp_claim_env` | `mcp__fp_browser__fp_claim_env` | Claim an exclusive workspace lease (`env_id` or `"auto"`, optionally filtered by `tags: [...]` when claiming from the auto-allocation pool; workspaces with `pool_eligible=false` are skipped by `"auto"` and require an explicit `env_id`) and start the workspace in the background without stealing desktop focus. |
| `fp_observe` | `mcp__fp_browser__fp_observe` | Read-only workspace snapshot with a clean screenshot by default (raw), a 5-line HUD header, `@eN` interactive refs, and optional out-of-band `[N]` visual marks (`mode="som"`). |
| `fp_act` | `mcp__fp_browser__fp_act` | Execute single or batched native actions (`click`, `type`, `fill`, `press`, `scroll`, `drag` with optional `waypoints`, `mouse_down`, `mouse_up`, `navigate`, `switch_tab`, `back_or_close_popup`, `wait`) with automatic micro-settle and popup tab following. |
| `fp_vision` | `mcp__fp_browser__fp_vision` | Precision screenshot: crop a `region` / `selector` / `iframe_contains`, upscale (`zoom`), and overlay a labelled grid whose labels are absolute `image_px` coordinates. Also returns CSS viewport, DPR and the `image_px`→`viewport_css` scale. Use it whenever exact pixel targets matter. |
| `fp_frames` | `mcp__fp_browser__fp_frames` | Capture on the browser server by default (16 samples, target 30 FPS; count up to 120 and fps up to 60) and return `["reference","registered_sensitive_outline"]`: an untouched reference plus camera-aligned, low-contrast-sensitive original-color contours. Legacy styles remain explicit options. Optional `grid={rows,cols}` returns raw-frame change energy. Processing uses no model calls; returned images are model inputs. Contours do not encode direction, order or frequency. Read actual span_ms and refresh coordinates before acting. See docs/motion-compression.md. |
| `fp_probe` | `mcp__fp_browser__fp_probe` | Read-only measurement: URL/title, CSS viewport, DPR, page scroll, `image_px`→CSS scale, every iframe with its box, optional CSS selector boxes, and the current length of known verification response fields. No script evaluation. |
| `fp_verify_readonly` | `mcp__fp_browser__fp_verify_readonly` | Independent hardware-enforced read-only inspection (`mode="som"`), automatically acquiring and releasing a short-lived `readonly` lease. |
| `fp_request_handoff` | `mcp__fp_browser__fp_request_handoff` | Pause automation on `env_id`, focus its color-coded window (with a `#DC2626` pending border), and request human assistance on the remote desktop. |
| `fp_release_env` | `mcp__fp_browser__fp_release_env` | Release the exclusive workspace lease when your task finishes. |

### Prohibited Legacy Operations
1. **Never use DOM-injected visual annotation overlays (`browser_vision(..., annotate=True)`)**: DOM-injected overlays mutate live page nodes. Use the default clean raw screenshot or fp_vision for visual inspection; request marks only when mapping an ambiguous target to a ref. For marks, call `fp_observe(env_id=..., mode="som")`, which renders `[N]` boxes strictly out-of-band on PNG bytes in Python (`[N]` matches `@eN`).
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

### Avoid redundant capture

Use fp_observe once when semantic refs are needed; its default raw screenshot has no red boxes. Use fp_vision for a visual follow-up that does not need a fresh DOM/AX/ref table. Use som only when numbered marks help identify a target. Keep compact for text-only responses.

fp_act already returns the post-action state (default raw); do not immediately repeat the same observe. If the next call is fp_frames or fp_vision, set observe_after="none" so the next capture supplies the new state. Batch predictable actions, but stop and refresh stale refs after page changes. Use measured actual_fps/span_ms to assess dynamic sampling; a requested 60 FPS is best effort. Crop to the relevant region to preserve sampling speed and reduce processing.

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

---

## 3. Network Resilience & Human-in-the-Loop Compliance

1. **Transient Network / Proxy Jitter**:
   - `fp_observe` and `fp_act(navigate)` automatically retry transient proxy/connection errors (`ERR_TIMED_OUT`, `ERR_CONNECTION_*`, `ERR_PROXY_*`, HTTP `502/503/504`, or unready blank frames) up to 3 times with exponential backoff (`1.2s -> 2.5s -> 4.0s`).
   - Do **not** trigger human handoff on a single transient network hiccup; only request assistance if retries remain unsuccessful.
2. **2FA, Login Expiry & High-Impact Actions**:
   - Human verification challenges (CAPTCHA / Turnstile / reCAPTCHA / hCaptcha / slider puzzle) are **not** gated: interact with them directly using `fp_act` (click the checkbox, drag the slider with the `drag` action, or follow the on-page instructions), and use `fp_vision` / `fp_frames` / `fp_probe` to read coordinates, capture motion and verify the result. Do not call `fp_request_handoff` for CAPTCHA unless the operator explicitly asks you to.
   - Slider / drag gestures: use the `drag` action with `from` and `to` endpoints — either `{"ref": "@e3"}` / `{"mark": 3}`, or `{"x": 420, "y": 380, "coord_space": "viewport_css"}`. `duration_ms` defaults to 600. Observe again after the drag to verify the result.
   - Full captcha playbook (gap measurement, proportional drag mapping, randomized trajectories, Cloudflare Turnstile, hCaptcha, reCAPTCHA, and Chinese vendors): see [`skills/captcha-solving/SKILL.md`](../captcha-solving/SKILL.md).
   - When the HUD header reports `[COMPLIANCE_GATE: handoff_required (reason=...)]` with a `2fa_required` or `login_expired` reason, **never** attempt to guess credentials, click the challenge, or work around it.
   - Likewise, pause before irreversible high-impact operations (payments, account/security changes, deletions).
   - For 2FA / expired login / high-impact confirmation, immediately call `fp_request_handoff(env_id=..., reason=..., message=...)` and inform the user which workspace (`env_id` and window border color) is awaiting their action on the shared remote desktop (via Web noVNC or RDP). Once the user finishes and clicks **"完成接管"**, resume normal inspection.
   - While a workspace is in `handoff_pending`, automated read/write and screenshot requests to that workspace return `423 ENV_HANDOFF_PENDING` to protect credential entry privacy and keyboard focus, while other workspaces (`env-02`, etc.) continue operating normally in the background.

---

## 4. Multi-Agent & Tag-Based Coordination Pattern

When operating across multiple accounts or workspaces concurrently:
1. **Tag-Aware Discovery**: Call `fp_list_envs()` (or `fp_list_envs(tag="...")` when the user specifies an account group/purpose tag) to inspect `tags`, `agent_enabled`, `active_tab`, and `availability == "free"`, then assign **one distinct `env_id` per worker subagent**.
2. **Worker Claim**: Call `fp_claim_env(env_id=..., owner=...)` — or `fp_claim_env(env_id="auto", tags=["..."], owner=...)` to atomically claim any free workspace matching required tags -> `fp_observe` / `fp_act` -> `fp_release_env(env_id=...)` when finished.
3. **Independent Verification**: Call `fp_verify_readonly(env_id=..., mode="som")` to capture an independent, non-intrusive read-only verification snapshot without disturbing desktop focus.
