"""Independent read-only verification via an isolated ephemeral readonly lease."""

from __future__ import annotations

import asyncio
import urllib.parse
from typing import Any

from . import cdp_session
from . import config as cfg
from . import constants as const


async def run(
    core: Any,
    env_id: str,
    *,
    mode: str = "som",
    full_ax: bool = False,
    max_elements: int = 80,
    request_id: str | None = None,
) -> tuple[str, bytes | None, dict[str, Any]]:
    clean_eid = cfg._validate_env_id(env_id, allow_auto=False)
    eff_mode = str(mode or "som").strip().lower()
    if eff_mode not in ("som", "compact", "raw", "raw_image"):
        eff_mode = "som"

    gw = core._get_gw()
    ro_lease, claim_data = await core._claim_ephemeral_readonly(
        clean_eid,
        owner="verifier",
        purpose="readonly_verify",
        ttl_sec=60,
        request_id=request_id,
    )
    claimed_eid = ro_lease.env_id

    cdp: cdp_session.NativeCDPSession | None = None
    try:
        retries_used = 0
        last_err: Exception | None = None
        for attempt in range(4):
            try:
                if cdp is None or not cdp.is_open:
                    cdp = await core._connect_cdp_for_lease(ro_lease)
                env_meta = claim_data.get("profile") if isinstance(claim_data.get("profile"), dict) else None
                binding = (cdp.active_session_id, cdp.active_target_id)
                text, img_bytes, meta = await core._capture_once_on_session(
                    cdp,
                    lease=ro_lease,
                    env_meta=env_meta,
                    mode=eff_mode,
                    full_ax=full_ax,
                    max_elements=max(10, min(150, int(max_elements))),
                )
                transient_reason = core._is_transient_page_failure(
                    meta["url"], meta["title"], meta["total_dom_nodes"]
                )
                if transient_reason and attempt < 3:
                    retries_used += 1
                    await asyncio.sleep(const.BACKOFF_DELAYS[min(attempt, len(const.BACKOFF_DELAYS) - 1)])
                    continue
                meta["retries_used"] = retries_used
                return text, img_bytes, meta
            except const.DocumentChanged:
                if attempt >= 3 or not await core._can_reread_document(cdp, binding, attempt):
                    raise
                retries_used += 1
                continue
            except const.HarnessError as he:
                if he.status in (403, 409, 423) or he.error_code in (
                    "FORBIDDEN",
                    "ENV_HANDOFF_PENDING",
                    "ENV_LOCKED",
                    "READONLY_RESTRICTED",
                    "LEASE_EXPIRED",
                ):
                    raise
                last_err = he
            except (TimeoutError, asyncio.TimeoutError, ConnectionError, OSError) as exc:
                last_err = exc
            if cdp is not None:
                await cdp.close()
                cdp = None
            if attempt < 3:
                retries_used += 1
                await asyncio.sleep(const.BACKOFF_DELAYS[min(attempt, len(const.BACKOFF_DELAYS) - 1)])
        raise const.HarnessError(
            f"Readonly verification failed after {retries_used} retries: {cfg.redact_secrets(last_err, gw)}",
            error_code="VERIFY_FAILED",
        )
    finally:
        core._readonly_leases.pop(ro_lease.lease_id, None)
        if cdp is not None:
            try:
                await cdp.close()
            except Exception:
                pass
        try:
            await core._http.request_json(
                "POST",
                f"{gw.http_base}/profiles/{urllib.parse.quote(claimed_eid, safe='')}/release",
                json_body={"lease_id": ro_lease.lease_id},
                headers={"X-Lease-Id": ro_lease.lease_id},
                gw=gw,
                retries=1,
            )
        except Exception:
            pass
