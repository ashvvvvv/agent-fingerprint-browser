---
name: remote-shared-browser
description: Coordinate, pin, and operate isolated multi-workspace Apostate fingerprint browsers shared with the human operator via Hermes native browser_exec, fp_workspaces, and fp_handoff.
---

# Remote Shared Fingerprint Browser (`fp-browser` Native Provider)

Hermes's native **`browser_exec`** (plus `browser_dialog`, `browser_cdp`, and `browser_vault`) is backed directly by your self-hosted multi-workspace **Apostate 155** fingerprint browser cluster (`browser.cloud_provider: fp-browser`). Each workspace (`env-01`, `env-02`, ...) has an isolated profile directory, cookies/storage, fingerprint seed, optional `sing-box`/`Xray` proxy, and a color-coded window on the shared Web noVNC / RDP remote desktop.

## 1. Tool Surface & Workspace Selection Rules

| Tool | Role |
| :--- | :--- |
| `browser_exec` | Primary browser engine: run Python/JS automation, read full DOM/tables/markdown, handle downloads/uploads, and capture screenshots over an exclusive leased workspace. |
| `fp_workspaces` | Inspect workspaces (`action="list"`), pin a specific workspace or tag group before `browser_exec` (`action="pin"`, `env_id` or `tags`), clear pins (`action="unpin"`), or inspect active session mapping (`action="status"`). |
| `fp_handoff` | Pause automated access (`423 ENV_HANDOFF_PENDING`), focus the color-coded browser window on Web noVNC / RDP, and hand over to the human operator (`reason`: `captcha`, `two_factor`, `login`, `payment_confirm`, `manual_assist`). |
| `browser_vault` | Zero-knowledge credential / 2FA fill on the active workspace without exposing secrets in prompts. |

### Auto-Pool vs. Explicit-Only (`pool_eligible`) Protection
- **General scraping / unpinned research**: Calling `browser_exec` directly automatically claims a free workspace with `pool_eligible: true` ("自动池") and releases its lease when the session closes.
- **Specific accounts & protected VIP workspaces (`pool_eligible: false` / "仅点名使用")**: Workspaces marked `pool_eligible: false` in the Web Console are server-protected and skipped by automatic pool claims. Whenever the user asks to operate a specific account, store, social profile, or workspace:
  1. Call `fp_workspaces(action="list")` to check `id`, `name`, `tags`, `pool_eligible`, `active_tab`, and `availability`.
  2. Call `fp_workspaces(action="pin", env_id="env-XX")` (or pass `session_name="..."` matching `browser_exec(..., session="...")` for parallel multi-account work).
  3. Run `browser_exec` on that pinned workspace.

## 2. Shared-Desktop Safety & Compliance Rules

1. **Preserve user tabs & session state**: Never clear cookies/localStorage or close tabs opened by the human operator prior to your task.
2. **CAPTCHA, 2FA, Login Expiry & High-Impact Actions**:
   - Never attempt to solve, click through, wait out, or bypass CAPTCHAs, Turnstile, anti-bot challenges, or 2FA prompts, and always pause before payments or irreversible account/security changes.
   - Immediately call `fp_handoff(reason=..., message=...)` and tell the user which workspace (`env_id`) is waiting on Web noVNC / RDP. Resume only after the user clicks **"完成接管"** (or `wait_for_resume=True` resolves).
3. **Parallel multi-account isolation**: For concurrent tasks across multiple accounts, use distinct named sessions (`fp_workspaces(action="pin", session_name="acc1", env_id="env-01")` + `browser_exec(..., session="acc1")`) so each session holds its own isolated lease.
