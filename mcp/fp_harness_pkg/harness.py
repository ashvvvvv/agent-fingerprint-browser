"""Main BrowserHarnessCore orchestrator: observe, verify_readonly, target resolution, and batch act."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import random
import re
import time
from typing import Any
import urllib.parse

from PIL import Image

from . import cdp_session
from . import config as cfg
from . import constants as const
from . import http_client
from . import input_dispatch as inp
from . import lease_mixin
from . import observation as obs
from . import som_renderer as som
from . import vision_mixin


class BrowserHarnessCore(vision_mixin.HarnessVisionMixin, lease_mixin.HarnessLeaseMixin):
    def __init__(self, default_owner: str | None = None) -> None:
        self._gw: const.GatewayEndpointConfig | None = None
        self._http = http_client.AsyncHTTPClient()
        self._leases: dict[tuple[str, str], const.LeaseRecord] = {}
        self._readonly_leases: dict[str, const.LeaseRecord] = {}
        self._sessions: dict[str, cdp_session.NativeCDPSession] = {}
        self._env_op_locks: dict[str, asyncio.Lock] = {}
        self._env_locks = self._env_op_locks
        self.default_owner = (
            default_owner
            or os.environ.get("FP_AGENT_OWNER")
            or f"agent-{os.getpid()}"
        )[:40]

    @staticmethod
    def _is_transient_page_failure(url: str, title: str, total_dom_nodes: int) -> str:
        u_low = (url or "").lower()
        if u_low.startswith("chrome-error://"):
            return "chrome_error_interstitial"
        for pat in const.TRANSIENT_HTTP_TITLE_PATTERNS:
            if pat.search(title or ""):
                return f"http_gateway_error_title:{title[:40]}"
        if u_low and not u_low.startswith(("about:", "chrome://", "data:")) and total_dom_nodes <= 3:
            return "empty_unready_document"
        return ""

    async def _capture_once_on_session(
        self,
        cdp: cdp_session.NativeCDPSession,
        *,
        lease: const.LeaseRecord,
        env_meta: dict[str, Any] | None,
        mode: str,
        full_ax: bool,
        max_elements: int,
    ) -> tuple[str, bytes | None, dict[str, Any]]:
        """Execute single-RTT C++ read-only pipeline + out-of-band Pillow SoM."""
        if not cdp.active_session_id or not cdp.active_target_id:
            await cdp.ensure_active_page()
        sid = cdp.active_session_id
        want_image = mode in ("som", "raw", "raw_image")

        coros: list[Any] = [
            cdp.send("Page.getLayoutMetrics", session_id=sid, timeout=10.0),
            cdp.send("Accessibility.getFullAXTree", session_id=sid, timeout=12.0),
            cdp.send(
                "DOMSnapshot.captureSnapshot",
                {
                    "computedStyles": ["display", "visibility", "opacity", "pointer-events", "cursor"],
                    "includePaintOrder": True,
                    "includeDOMRects": True,
                },
                session_id=sid,
                timeout=12.0,
            ),
            cdp.refresh_tab_list(),
        ]
        if want_image:
            coros.append(
                cdp.send(
                    "Page.captureScreenshot",
                    {"format": "png", "captureBeyondViewport": False, "optimizeForSpeed": True},
                    session_id=sid,
                    timeout=15.0,
                )
            )

        results = await asyncio.gather(*coros)
        metrics_res = results[0]
        ax_res = results[1]
        snap_res = results[2]
        tabs_list, active_tab_idx = results[3]
        shot_res = results[4] if want_image else {}

        raw_png: bytes | None = None
        raw_png_w = 0
        raw_png_h = 0
        if want_image and shot_res.get("data"):
            raw_png = base64.b64decode(shot_res["data"])
            try:
                with Image.open(io.BytesIO(raw_png)) as _dim_im:
                    raw_png_w, raw_png_h = _dim_im.size
            except Exception:
                raw_png_w, raw_png_h = 0, 0

        css_vp = metrics_res.get("cssVisualViewport") or metrics_res.get("cssLayoutViewport") or {}
        cw = int(round(float(css_vp.get("clientWidth") or 1280)))
        ch = int(round(float(css_vp.get("clientHeight") or 860)))
        page_x = float(css_vp.get("pageX") or 0.0)
        page_y = float(css_vp.get("pageY") or 0.0)
        dpr = inp._derive_dpr(metrics_res, cw=cw, ch=ch, raw_png_w=raw_png_w, raw_png_h=raw_png_h)
        if cw > 0 and ch > 0:
            cdp.css_w, cdp.css_h, cdp.dpr = cw, ch, dpr

        ax_by_backend, ax_texts = obs._parse_ax_map(ax_res)
        raw_refs, parent_map, total_dom_nodes = obs._extract_candidates_from_snapshot(
            snap_res,
            ax_by_backend,
            css_w=cdp.css_w,
            css_h=cdp.css_h,
            page_scroll_x=page_x,
            page_scroll_y=page_y,
            dpr=cdp.dpr,
            layout_metrics=metrics_res,
        )

        refs = await obs.cull_occluded_refs(
            cdp,
            raw_refs,
            parent_map,
            max_candidates=max_elements,
            page_scroll_x=page_x,
            page_scroll_y=page_y,
        )

        cur_sigs = {r.signature() for r in refs}
        if cdp._prev_url_for_delta and cdp._prev_url_for_delta == cdp.active_url and cdp._prev_signatures:
            added_sigs = cur_sigs - cdp._prev_signatures
            removed_cnt = len(cdp._prev_signatures - cur_sigs)
            added_cnt = len(added_sigs)
            for r in refs:
                if r.signature() in added_sigs:
                    r.is_new = True
        else:
            added_cnt = len(refs)
            removed_cnt = 0
        cdp._prev_url_for_delta = cdp.active_url
        cdp._prev_signatures = cur_sigs

        cdp.ref_table = {r.index: r for r in refs}

        img_bytes: bytes | None = None
        if raw_png is not None:
            cdp.shot_css_w, cdp.shot_css_h = inp.compute_shot_css_size(
                raw_png_w, raw_png_h, cdp.css_w, cdp.css_h, cdp.dpr
            )
            img_bytes, sent_w, sent_h = await asyncio.to_thread(som.render_out_of_band_som_png,
                raw_png,
                refs,
                css_w=cdp.css_w,
                css_h=cdp.css_h,
                dpr=cdp.dpr,
                annotate=(mode == "som"),
            )
            cdp.sent_img_w = sent_w
            cdp.sent_img_h = sent_h
        else:
            if not (0.0 <= (cdp.shot_css_w - float(cdp.css_w)) <= 28.0):
                cdp.shot_css_w = float(cdp.css_w)
            if not (0.0 <= (cdp.shot_css_h - float(cdp.css_h)) <= 28.0):
                cdp.shot_css_h = float(cdp.css_h)

        gate_status, gate_reason = obs.detect_passive_compliance_gate(
            cdp.active_url, cdp.active_title, ax_texts, refs
        )
        cdp.last_compliance_gate = gate_status
        cdp.last_compliance_reason = gate_reason
        cdp.last_ax_texts = list(ax_texts[:160])
        cdp._last_compliance_url = self._url_without_hash(cdp.active_url)

        env_name = str((env_meta or {}).get("name") or lease.env_id)
        ttl_rem = max(0, int(round(lease.expires_mono - time.monotonic())))
        mode_label = "readonly" if lease.mode == "readonly" else "read_write"
        handoff_st = str(((env_meta or {}).get("handoff") or {}).get("state") or "none")

        follow_note = f" (auto-followed from #{cdp.auto_followed_from})" if cdp.auto_followed_from else ""
        tab_total = max(1, len(tabs_list))
        img_dim_str = f"{cdp.sent_img_w}x{cdp.sent_img_h}" if want_image else "none"
        gate_str = f"{gate_status} (reason={gate_reason})" if gate_reason else gate_status

        hud_lines = [
            f"[ENV: {lease.env_id} ({env_name}) | LEASE: {lease.owner} (ttl {ttl_rem}s) | MODE: {mode_label} | HANDOFF: {handoff_st}]",
            f"[TAB: {active_tab_idx}/{tab_total}*{follow_note} | TITLE: {cdp.active_title[:70] or '(untitled)'} | URL: {cdp.active_url[:140]}]",
            f"[VIEWPORT: css={cdp.css_w}x{cdp.css_h} dpr={cdp.dpr} | IMAGE: {img_dim_str} | COORD_HINT: ref=@eN, norm_1000, or image_px]",
            f"[DELTA: +{added_cnt} added, -{removed_cnt} removed (showing {len(refs)} interactive refs) | DIALOGS: {len(cdp.open_dialogs)}]",
            f"[COMPLIANCE_GATE: {gate_str}]",
        ]

        body_lines: list[str] = []
        if gate_status == "handoff_required":
            body_lines.append(
                f"NOTICE: Passive compliance gate detected '{gate_reason}'. Do NOT click or attempt to solve/bypass "
                f"verification challenges. Call fp_request_handoff(env_id='{lease.env_id}', reason='{gate_reason}') "
                "to hand control to the human operator."
            )
        if cdp.open_dialogs:
            for dg in cdp.open_dialogs[-2:]:
                body_lines.append(f"DIALOG ({dg['type']}): {dg['message']}")

        new_refs = [r for r in refs if r.is_new]
        if new_refs and len(new_refs) < len(refs):
            body_lines.append("--- Newly Revealed Interactive Elements ---")
            for r in new_refs[:15]:
                body_lines.append(self._format_ref_line(r, prefix="+ [NEW] "))
            body_lines.append("--- Interactive Elements (@eN == [N]) ---")
        else:
            body_lines.append("--- Interactive Elements (@eN == [N]) ---")

        for r in refs:
            body_lines.append(self._format_ref_line(r))

        if not refs:
            body_lines.append("(no interactive elements in current viewport)")

        if full_ax and ax_texts:
            body_lines.append("--- Visible Text Summary ---")
            seen_t: set[str] = set()
            for t in ax_texts:
                if t not in seen_t:
                    seen_t.add(t)
                    body_lines.append(f"  {t}")
                    if len(seen_t) >= 40:
                        break

        meta = {
            "url": cdp.active_url,
            "title": cdp.active_title,
            "total_dom_nodes": total_dom_nodes,
            "refs_count": len(refs),
            "compliance_gate": gate_status,
            "compliance_reason": gate_reason,
            "css_viewport": {"width": cdp.css_w, "height": cdp.css_h, "dpr": cdp.dpr},
            "image_size": {"width": cdp.sent_img_w, "height": cdp.sent_img_h} if want_image else None,
        }
        return "\n".join(hud_lines + body_lines), img_bytes, meta

    @staticmethod
    def _format_ref_line(r: const.InteractiveRef, prefix: str = "") -> str:
        x, y, w, h = r.bbox_css
        lbl = f' "{r.name}"' if r.name else ""
        val = f' val="{r.value}"' if r.value else ""
        st = f" [{','.join(r.states)}]" if r.states else ""
        return f"{prefix}@e{r.index} [{r.role}]{lbl}{val}{st} ({int(round(x))},{int(round(y))} {int(round(w))}x{int(round(h))})"

    async def _observe_unlocked(
        self,
        env_id: str,
        *,
        mode: str = "compact",
        full_ax: bool = False,
        max_elements: int = 80,
        max_retries: int = 3,
    ) -> tuple[str, bytes | None, dict[str, Any]]:
        """Internal unlocked observe; caller MUST hold self._op_lock_for(env_id)."""
        eff_mode = str(mode or "compact").strip().lower()
        if eff_mode not in ("compact", "som", "raw", "raw_image"):
            eff_mode = "compact"

        gw = self._get_gw()
        retries_used = 0
        last_err: Exception | None = None
        total_attempts = max(1, int(max_retries) + 1)

        for attempt in range(total_attempts):
            try:
                cdp, lease = await self._get_exclusive_session(env_id)
                st, pdata = await self._http.request_json(
                    "GET", f"{gw.http_base}/profiles/{urllib.parse.quote(env_id, safe='')}", gw=gw, retries=1
                )
                env_meta = pdata.get("profile") if st == 200 and isinstance(pdata, dict) else None

                text, img_bytes, meta = await self._capture_once_on_session(
                    cdp,
                    lease=lease,
                    env_meta=env_meta,
                    mode=eff_mode,
                    full_ax=full_ax,
                    max_elements=max(10, min(150, int(max_elements))),
                )
                transient_reason = self._is_transient_page_failure(
                    meta["url"], meta["title"], meta["total_dom_nodes"]
                )
                if transient_reason and attempt + 1 < total_attempts:
                    retries_used += 1
                    delay = const.BACKOFF_DELAYS[min(attempt, len(const.BACKOFF_DELAYS) - 1)]
                    await asyncio.sleep(delay)
                    if transient_reason.startswith(("chrome_error", "http_gateway_error")):
                        try:
                            await cdp.send("Page.reload", session_id=cdp.active_session_id, timeout=10.0)
                            await cdp.micro_settle(base_wait_ms=250, max_settle_ms=2500)
                        except Exception:
                            pass
                    continue

                meta["retries_used"] = retries_used
                if retries_used > 0:
                    text += f"\n[RETRY_RECOVERY: recovered_or_completed_after={retries_used}_retries]"
                return text, img_bytes, meta

            except const.HarnessError as he:
                if he.error_code == "ENV_HANDOFF_PENDING":
                    broken = self._sessions.pop(env_id, None)
                    if broken is not None:
                        await broken.close()
                    rec = self._leases.get((env_id, "exclusive"))
                    if rec is not None:
                        rec.paused_by_handoff = True
                    raise
                if he.error_code == "LEASE_EXPIRED":
                    broken = self._sessions.pop(env_id, None)
                    if broken is not None:
                        await broken.close()
                    self._leases.pop((env_id, "exclusive"), None)
                    last_err = he
                elif he.status == 403 or he.error_code == "FORBIDDEN":
                    broken = self._sessions.pop(env_id, None)
                    if broken is not None:
                        await broken.close()
                    self._leases.pop((env_id, "exclusive"), None)
                    raise
                elif he.status in (400, 404, 409, 423) or he.error_code in (
                    "ENV_LOCKED",
                    "CONFLICT",
                ):
                    raise
                else:
                    last_err = he
            except (TimeoutError, asyncio.TimeoutError, ConnectionError, OSError) as net_exc:
                last_err = net_exc

            broken = self._sessions.pop(env_id, None)
            if broken is not None:
                await broken.close()
            if attempt + 1 < total_attempts:
                retries_used += 1
                delay = const.BACKOFF_DELAYS[min(attempt, len(const.BACKOFF_DELAYS) - 1)]
                await asyncio.sleep(delay)

        raise const.HarnessError(
            f"Workspace '{env_id}' observe failed after {retries_used} transient retries: "
            f"{cfg.redact_secrets(last_err, gw)}",
            error_code="TRANSIENT_EXHAUSTED",
        )

    async def observe(
        self,
        env_id: str,
        *,
        mode: str = "raw",
        full_ax: bool = False,
        max_elements: int = 80,
        max_retries: int = 3,
    ) -> tuple[str, bytes | None, dict[str, Any]]:
        clean_eid = cfg._validate_env_id(env_id, allow_auto=False)
        async with self._op_lock_for(clean_eid):
            return await self._observe_unlocked(
                clean_eid,
                mode=mode,
                full_ax=full_ax,
                max_elements=max_elements,
                max_retries=max_retries,
            )

    async def verify_readonly(
        self,
        env_id: str,
        *,
        mode: str = "som",
        full_ax: bool = False,
        max_elements: int = 80,
        request_id: str | None = None,
    ) -> tuple[str, bytes | None, dict[str, Any]]:
        """Independent Verifier read-only inspection via an isolated ephemeral readonly lease."""
        clean_eid = cfg._validate_env_id(env_id, allow_auto=False)
        eff_mode = str(mode or "som").strip().lower()
        if eff_mode not in ("som", "compact", "raw", "raw_image"):
            eff_mode = "som"

        gw = self._get_gw()
        ro_lease, claim_data = await self._claim_ephemeral_readonly(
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
                        cdp = await self._connect_cdp_for_lease(ro_lease)
                    env_meta = claim_data.get("profile") if isinstance(claim_data.get("profile"), dict) else None
                    text, img_bytes, meta = await self._capture_once_on_session(
                        cdp,
                        lease=ro_lease,
                        env_meta=env_meta,
                        mode=eff_mode,
                        full_ax=full_ax,
                        max_elements=max(10, min(150, int(max_elements))),
                    )
                    transient_reason = self._is_transient_page_failure(
                        meta["url"], meta["title"], meta["total_dom_nodes"]
                    )
                    if transient_reason and attempt < 3:
                        retries_used += 1
                        await asyncio.sleep(const.BACKOFF_DELAYS[min(attempt, len(const.BACKOFF_DELAYS) - 1)])
                        continue
                    meta["retries_used"] = retries_used
                    return text, img_bytes, meta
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
            self._readonly_leases.pop(ro_lease.lease_id, None)
            if cdp is not None:
                try:
                    await cdp.close()
                except Exception:
                    pass
            try:
                await self._http.request_json(
                    "POST",
                    f"{gw.http_base}/profiles/{urllib.parse.quote(claimed_eid, safe='')}/release",
                    json_body={"lease_id": ro_lease.lease_id},
                    headers={"X-Lease-Id": ro_lease.lease_id},
                    gw=gw,
                    retries=1,
                )
            except Exception:
                pass

    async def _resolve_action_target(
        self,
        cdp: cdp_session.NativeCDPSession,
        act: dict[str, Any],
    ) -> tuple[int | float, int | float, const.InteractiveRef | None]:
        for bad_key in ("coord", "coords", "point", "position", "xy"):
            if bad_key in act:
                raise const.CoordValidationError(
                    f"Unnamed coordinate array '{bad_key}' is not accepted. Pass explicit named fields "
                    "'x', 'y', and 'coord_space' ('norm_1000' | 'image_px' | 'viewport_css')."
                )

        ref_raw = act.get("ref")
        mark_raw = act.get("mark")
        idx: int | None = None
        if ref_raw is not None and str(ref_raw).strip() != "":
            s = str(ref_raw).strip()
            m = re.match(r"^@?e?(\d+)$", s, re.I)
            if not m:
                raise const.CoordValidationError(f"Invalid ref format {ref_raw!r}; expected '@eN' (e.g. '@e5').")
            idx = int(m.group(1))
        elif mark_raw is not None and str(mark_raw).strip() != "":
            try:
                idx = int(mark_raw)
            except (TypeError, ValueError):
                raise const.CoordValidationError(f"Invalid mark={mark_raw!r}; expected integer N matching [N].") from None

        if idx is not None:
            entry = cdp.ref_table.get(idx)
            if entry is None:
                raise const.StaleRefError(f"@e{idx}")

            sid = cdp.active_session_id
            try:
                await cdp.send(
                    "DOM.scrollIntoViewIfNeeded",
                    {"backendNodeId": entry.backend_node_id},
                    session_id=sid,
                    timeout=4.0,
                )
            except const.HarnessError as he:
                if he.error_code != "CDP_ERROR":
                    raise
                msg_low = (he.message or "").lower()
                if (
                    "no node with given id" in msg_low
                    or "detached" in msg_low
                    or "layout object" in msg_low
                ):
                    raise const.StaleRefError(f"@e{idx}") from None

            live_box: tuple[float, float, float, float] | None = None
            try:
                qres = await cdp.send(
                    "DOM.getContentQuads",
                    {"backendNodeId": entry.backend_node_id},
                    session_id=sid,
                    timeout=4.0,
                )
                quads = qres.get("quads") if isinstance(qres.get("quads"), list) else []
                if not quads:
                    raise const.StaleRefError(f"@e{idx}")
                for raw_q in quads:
                    if isinstance(raw_q, list) and len(raw_q) >= 8:
                        q = [float(v) for v in raw_q[:8]]
                        xs = q[0::2]
                        ys = q[1::2]
                        min_x, max_x = min(xs), max(xs)
                        min_y, max_y = min(ys), max(ys)
                        if (max_x - min_x) >= 2.0 and (max_y - min_y) >= 2.0:
                            live_box = (min_x, min_y, max_x - min_x, max_y - min_y)
                            break
                if live_box is None:
                    raise const.StaleRefError(f"@e{idx}")
            except const.StaleRefError:
                raise
            except const.HarnessError as he:
                msg_low = (he.message or "").lower()
                if (
                    he.error_code == "CDP_ERROR"
                    or "no node with given id" in msg_low
                    or "could not compute content quads" in msg_low
                    or "detached" in msg_low
                    or "layout object" in msg_low
                ):
                    raise const.StaleRefError(f"@e{idx}") from None
                raise

            bx, by, bw, bh = live_box
            vis_x1 = max(0.0, bx)
            vis_y1 = max(0.0, by)
            vis_x2 = min(float(cdp.css_w), bx + bw)
            vis_y2 = min(float(cdp.css_h), by + bh)
            vis_w = vis_x2 - vis_x1
            vis_h = vis_y2 - vis_y1
            if vis_w < 2.0 or vis_h < 2.0:
                raise const.StaleRefError(f"@e{idx}")

            cx = vis_x1 + vis_w / 2.0
            cy = vis_y1 + vis_h / 2.0
            max_jx = min(vis_w * 0.15, 5.0)
            max_jy = min(vis_h * 0.15, 5.0)
            jx = max(-max_jx, min(max_jx, random.gauss(0.0, max(0.3, min(vis_w * 0.06, 2.2)))))
            jy = max(-max_jy, min(max_jy, random.gauss(0.0, max(0.3, min(vis_h * 0.06, 2.2)))))
            qx = inp.quantize_coord(cx + jx, cdp.css_w, cdp.dpr)
            qy = inp.quantize_coord(cy + jy, cdp.css_h, cdp.dpr)
            return qx, qy, entry

        if "x" in act or "y" in act:
            if "x" not in act or "y" not in act:
                raise const.CoordValidationError("Both 'x' and 'y' must be provided together with 'coord_space'.")
            qx, qy = inp.convert_tier3_coords(
                act["x"],
                act["y"],
                act.get("coord_space", ""),
                css_w=cdp.css_w,
                css_h=cdp.css_h,
                sent_img_w=cdp.sent_img_w,
                sent_img_h=cdp.sent_img_h,
                dpr=cdp.dpr,
                shot_css_w=cdp.shot_css_w,
                shot_css_h=cdp.shot_css_h,
            )
            return qx, qy, None

        raise const.CoordValidationError(
            "Target missing: specify ref='@eN', mark=N, or explicit (x, y, coord_space)."
        )

    async def _navigate_with_retry(
        self,
        cdp: cdp_session.NativeCDPSession,
        url: str,
        *,
        max_retries: int = 3,
    ) -> dict[str, Any]:
        sid = cdp.active_session_id
        retries_used = 0
        last_err = ""
        total_attempts = max(1, int(max_retries) + 1)

        for attempt in range(total_attempts):
            try:
                res = await cdp.send("Page.navigate", {"url": url}, session_id=sid, timeout=20.0)
                err_txt = str(res.get("errorText") or "")
                if err_txt:
                    is_transient = any(tok in err_txt.upper() for tok in const.TRANSIENT_NET_ERROR_SUBSTRINGS)
                    last_err = err_txt
                    if is_transient and attempt + 1 < total_attempts:
                        retries_used += 1
                        await asyncio.sleep(const.BACKOFF_DELAYS[min(attempt, len(const.BACKOFF_DELAYS) - 1)])
                        continue
                    raise const.HarnessError(f"Navigation to {url} failed: {err_txt}", error_code="NAVIGATION_ERROR")

                await cdp.micro_settle(base_wait_ms=220, max_settle_ms=2500)
                _, _ = await cdp.refresh_tab_list()
                if any(p.search(cdp.active_title or "") for p in const.TRANSIENT_HTTP_TITLE_PATTERNS) and attempt + 1 < total_attempts:
                    retries_used += 1
                    await asyncio.sleep(const.BACKOFF_DELAYS[min(attempt, len(const.BACKOFF_DELAYS) - 1)])
                    continue
                return {"navigated": url, "retries_used": retries_used}
            except (TimeoutError, asyncio.TimeoutError) as te:
                last_err = str(te)
                if attempt + 1 < total_attempts:
                    retries_used += 1
                    await asyncio.sleep(const.BACKOFF_DELAYS[min(attempt, len(const.BACKOFF_DELAYS) - 1)])
                    continue
                raise const.HarnessError(
                    f"Navigation to {url} timed out after {retries_used} retries: {last_err}",
                    error_code="NAVIGATION_TIMEOUT",
                ) from None
        raise const.HarnessError(f"Navigation failed after {retries_used} retries: {last_err}", error_code="NAVIGATION_ERROR")

    @staticmethod
    def _step_depends_on_page_coords_or_refs(step: dict[str, Any]) -> bool:
        kind = str(step.get("type") or step.get("action") or "").strip().lower()
        if kind in ("click", "double_click", "right_click", "hover", "type", "fill", "scroll", "drag", "mouse_down", "mouse_up"):
            return True
        return any(k in step for k in ("ref", "mark", "x", "y"))

    @staticmethod
    def _url_without_hash(u: str) -> str:
        return (u or "").split("#", 1)[0]

    async def act(
        self,
        env_id: str,
        actions: list[dict[str, Any]],
        *,
        observe_after: str = "raw",
        max_retries: int = 3,
    ) -> tuple[str, bytes | None, dict[str, Any]]:
        clean_eid = cfg._validate_env_id(env_id, allow_auto=False)
        if not isinstance(actions, list) or not actions:
            raise const.HarnessError("'actions' must be a non-empty list of action objects.", "BAD_REQUEST", 400)

        obs_mode = str(observe_after or "compact").strip().lower()
        if obs_mode not in ("compact", "som", "raw", "none"):
            obs_mode = "compact"

        step_results: list[dict[str, Any]] = []
        stopped_at_step: int | None = None
        stopped_reason: str | None = None
        current_step_index: int | None = None
        current_action_kind: str | None = None

        def uncertain_action_error(cause: BaseException) -> const.HarnessError:
            failed_at = current_step_index if current_step_index is not None else -1
            action_name = current_action_kind or "session_setup"
            action_completed = any(item.get("step") == current_step_index for item in step_results)
            return const.HarnessError(
                f"Action batch did not complete at step {failed_at} ({action_name}); "
                "the browser may have applied the action before the connection failed. "
                "Call fp_observe to inspect the current page before retrying.",
                error_code="ACTION_OUTCOME_UNKNOWN",
                status=503,
                details={
                    "failed_step": current_step_index,
                    "action_type": current_action_kind,
                    "failed_phase": "post_action_sync" if action_completed else "action_execution",
                    "action_completed": action_completed,
                    "completed_steps": len(step_results),
                    "completed_step_indices": [int(item["step"]) for item in step_results if "step" in item],
                    "completed_action_types": [str(item.get("type") or "") for item in step_results],
                    "total_steps": len(actions),
                    "recovery": "observe_before_retry",
                    "original_error_code": getattr(cause, "error_code", None),
                    "original_status": getattr(cause, "status", None),
                    "cause": cfg.redact_secrets(str(cause)[:240], self._gw),
                },
            )

        async with self._op_lock_for(clean_eid):
            cdp: cdp_session.NativeCDPSession | None = None
            try:
                cdp, _ = await self._get_exclusive_session(clean_eid)
                if not cdp.active_session_id or not cdp.active_target_id:
                    await cdp.ensure_active_page()

                for idx, step in enumerate(actions):
                    if not isinstance(step, dict):
                        raise const.HarnessError(f"Action at index {idx} must be an object.", "BAD_REQUEST", 400)
                    kind = str(step.get("type") or step.get("action") or "").strip().lower()
                    if not kind:
                        raise const.HarnessError(f"Action at index {idx} missing 'type'.", "BAD_REQUEST", 400)
                    current_step_index = idx
                    current_action_kind = kind

                    pre_tid = cdp.active_target_id
                    pre_url = self._url_without_hash(cdp.active_url)
                    pre_loader = cdp.active_loader_id
                    cdp._action_window_until_mono = time.monotonic() + 0.90

                    if kind == "navigate":
                        nav_url = str(step.get("url") or "").strip()
                        if not nav_url:
                            raise const.HarnessError("navigate action requires 'url'.", "BAD_REQUEST", 400)
                        nav_info = await self._navigate_with_retry(cdp, nav_url, max_retries=max_retries)
                        step_results.append({"step": idx, "type": "navigate", **nav_info})
                        cdp.clear_compliance_state()

                    elif kind in ("click", "double_click", "right_click", "hover"):
                        qx, qy, _ = await self._resolve_action_target(cdp, step)
                        await inp.dispatch_mouse_click_sequence(
                            cdp,
                            qx,
                            qy,
                            button="right" if kind == "right_click" else "left",
                            click_count=2 if kind == "double_click" else 1,
                            hover_only=(kind == "hover"),
                        )
                        await cdp.micro_settle(
                            base_wait_ms=80 if kind == "hover" else 160,
                            max_settle_ms=int(step.get("max_settle_ms") or 2500),
                        )
                        step_results.append({"step": idx, "type": kind, "x": qx, "y": qy})

                    elif kind == "drag":
                        start_ep = step.get("from")
                        end_ep = step.get("to")
                        if not isinstance(start_ep, dict) or not isinstance(end_ep, dict):
                            raise const.HarnessError(
                                "drag action requires 'from' and 'to' endpoint objects.", "BAD_REQUEST", 400
                            )
                        duration_ms = int(step.get("duration_ms") or 600)
                        sx, sy, _ = await self._resolve_action_target(cdp, start_ep)
                        ex, ey, _ = await self._resolve_action_target(cdp, end_ep)
                        raw_wps = step.get("waypoints")
                        waypoints: list[tuple[float, float]] = []
                        if isinstance(raw_wps, list):
                            for w_i, wp in enumerate(raw_wps):
                                if not isinstance(wp, dict):
                                    raise const.HarnessError(
                                        f"drag waypoint at index {w_i} must be an object.", "BAD_REQUEST", 400
                                    )
                                wx, wy, _ = await self._resolve_action_target(cdp, wp)
                                waypoints.append((float(wx), float(wy)))
                        await inp.dispatch_mouse_drag(
                            cdp, (sx, sy), (ex, ey), duration_ms=duration_ms, waypoints=waypoints or None
                        )
                        await cdp.micro_settle(
                            base_wait_ms=160,
                            max_settle_ms=int(step.get("max_settle_ms") or 2500),
                        )
                        step_results.append({
                            "step": idx,
                            "type": "drag",
                            "from": {"x": sx, "y": sy},
                            "to": {"x": ex, "y": ey},
                            "waypoints": [{"x": w[0], "y": w[1]} for w in waypoints],
                            "duration_ms": duration_ms,
                        })

                    elif kind in ("mouse_down", "mouse_up"):
                        qx, qy, _ = await self._resolve_action_target(cdp, step)
                        if kind == "mouse_down":
                            await inp.dispatch_mouse_down(cdp, qx, qy)
                        else:
                            await inp.dispatch_mouse_up(cdp, qx, qy)
                        await cdp.micro_settle(
                            base_wait_ms=120,
                            max_settle_ms=int(step.get("max_settle_ms") or 2500),
                        )
                        step_results.append({"step": idx, "type": kind, "x": qx, "y": qy})

                    elif kind in ("type", "fill"):
                        txt = str(step.get("text") if step.get("text") is not None else (step.get("value") or ""))
                        has_target = any(k in step for k in ("ref", "mark", "x", "y"))
                        bnid: int | None = None
                        qx_used: int | float | None = None
                        qy_used: int | float | None = None
                        if has_target:
                            qx_used, qy_used, ref_entry = await self._resolve_action_target(cdp, step)
                            bnid = ref_entry.backend_node_id if ref_entry else None
                            await inp.dispatch_mouse_click_sequence(cdp, qx_used, qy_used, button="left", click_count=1)
                            await asyncio.sleep(0.03)
                        clear_flag = bool(step.get("clear", kind == "fill"))
                        await inp.dispatch_text_input(cdp, txt, backend_node_id=bnid, clear_first=clear_flag)
                        if step.get("press_enter") or step.get("submit"):
                            await asyncio.sleep(0.03)
                            await inp.dispatch_key_chord(cdp, "Enter")
                            await cdp.micro_settle(base_wait_ms=160, max_settle_ms=2500)
                        else:
                            await cdp.micro_settle(base_wait_ms=80, max_settle_ms=1500)
                        step_results.append({
                            "step": idx,
                            "type": kind,
                            "chars": len(txt),
                            **({"x": qx_used, "y": qy_used} if qx_used is not None else {}),
                        })

                    elif kind == "press":
                        key_name = str(step.get("key") or "").strip()
                        if not key_name:
                            raise const.HarnessError("press action requires 'key' (e.g. 'Enter', 'Tab', 'Escape').", "BAD_REQUEST", 400)
                        await inp.dispatch_key_chord(cdp, key_name)
                        await cdp.micro_settle(
                            base_wait_ms=150 if key_name.lower() in ("enter", "return") else 80,
                            max_settle_ms=2500,
                        )
                        step_results.append({"step": idx, "type": "press", "key": key_name})

                    elif kind == "scroll":
                        has_target = any(k in step for k in ("ref", "mark", "x", "y"))
                        if has_target:
                            qx, qy, _ = await self._resolve_action_target(cdp, step)
                        else:
                            qx = inp.quantize_coord(cdp.css_w / 2.0, cdp.css_w, cdp.dpr)
                            qy = inp.quantize_coord(cdp.css_h / 2.0, cdp.css_h, cdp.dpr)
                        direction = str(step.get("direction") or "down").lower()
                        amount = int(step.get("amount") or 480)
                        dx = int(step.get("delta_x") or (amount if direction == "right" else (-amount if direction == "left" else 0)))
                        dy = int(step.get("delta_y") or (amount if direction == "down" else (-amount if direction == "up" else 0)))
                        ticks = 3
                        for t_i in range(ticks):
                            step_dx = int(round(dx / float(ticks))) if t_i < ticks - 1 else (dx - int(round(dx / float(ticks))) * (ticks - 1))
                            step_dy = int(round(dy / float(ticks))) if t_i < ticks - 1 else (dy - int(round(dy / float(ticks))) * (ticks - 1))
                            await cdp.send(
                                "Input.dispatchMouseEvent",
                                {
                                    "type": "mouseWheel",
                                    "x": qx,
                                    "y": qy,
                                    "deltaX": step_dx,
                                    "deltaY": step_dy,
                                    "pointerType": "mouse",
                                },
                                session_id=cdp.active_session_id,
                            )
                            await asyncio.sleep(0.025)
                        await cdp.micro_settle(base_wait_ms=100, max_settle_ms=1500)
                        step_results.append({"step": idx, "type": "scroll", "delta_x": dx, "delta_y": dy})

                    elif kind == "reload":
                        await cdp.send("Page.reload", session_id=cdp.active_session_id, timeout=12.0)
                        await cdp.micro_settle(base_wait_ms=220, max_settle_ms=2500)
                        cdp.clear_compliance_state()
                        step_results.append({"step": idx, "type": "reload"})

                    elif kind in ("back", "forward"):
                        hist = await cdp.send("Page.getNavigationHistory", session_id=cdp.active_session_id, timeout=5.0)
                        cur_i = int(hist.get("currentIndex") or 0)
                        entries = hist.get("entries") if isinstance(hist.get("entries"), list) else []
                        next_i = cur_i - 1 if kind == "back" else cur_i + 1
                        if 0 <= next_i < len(entries) and isinstance(entries[next_i], dict):
                            await cdp.send(
                                "Page.navigateToHistoryEntry",
                                {"entryId": int(entries[next_i]["id"])},
                                session_id=cdp.active_session_id,
                                timeout=10.0,
                            )
                            await cdp.micro_settle(base_wait_ms=200, max_settle_ms=2500)
                            cdp.clear_compliance_state()
                            step_results.append({"step": idx, "type": kind, "moved": True})
                        else:
                            step_results.append({"step": idx, "type": kind, "moved": False})

                    elif kind == "switch_tab":
                        tabs, _ = await cdp.refresh_tab_list()
                        target_id = str(step.get("target_id") or "").strip()
                        tab_idx = step.get("tab_index")
                        if not target_id and tab_idx is not None:
                            ti = int(tab_idx)
                            if 1 <= ti <= len(tabs):
                                target_id = str(tabs[ti - 1].get("targetId") or "")
                        if not target_id or target_id not in cdp.known_pages:
                            raise const.HarnessError(f"Tab target not found (total tabs={len(tabs)}).", "BAD_REQUEST", 400)
                        await cdp.attach_page(target_id)
                        step_results.append({"step": idx, "type": "switch_tab", "tab_count": len(tabs)})

                    elif kind in ("close_popup", "back_or_close_popup"):
                        cur_tid = cdp.active_target_id
                        if cur_tid in cdp.agent_opened_targets and cdp.opener_stack:
                            parent_tid = cdp.opener_stack.pop()
                            cdp.agent_opened_targets.discard(cur_tid)
                            await cdp.send("Target.closeTarget", {"targetId": cur_tid}, timeout=5.0)
                            await cdp.refresh_tab_list()
                            attached_parent = False
                            if parent_tid in cdp.known_pages:
                                try:
                                    await cdp.attach_page(parent_tid)
                                    attached_parent = True
                                except const.HarnessError:
                                    attached_parent = False
                            if not attached_parent:
                                await cdp.ensure_active_page()
                            step_results.append({"step": idx, "type": kind, "closed_popup": True})
                        else:
                            hist = await cdp.send("Page.getNavigationHistory", session_id=cdp.active_session_id, timeout=5.0)
                            cur_i = int(hist.get("currentIndex") or 0)
                            entries = hist.get("entries") if isinstance(hist.get("entries"), list) else []
                            if cur_i > 0 and cur_i - 1 < len(entries):
                                await cdp.send(
                                    "Page.navigateToHistoryEntry",
                                    {"entryId": int(entries[cur_i - 1]["id"])},
                                    session_id=cdp.active_session_id,
                                )
                                await cdp.micro_settle(base_wait_ms=180, max_settle_ms=2500)
                                cdp.clear_compliance_state()
                                step_results.append({"step": idx, "type": kind, "closed_popup": False, "navigated_back": True})
                            else:
                                step_results.append({"step": idx, "type": kind, "closed_popup": False, "navigated_back": False})

                    elif kind == "new_tab":
                        new_u = str(step.get("url") or "about:blank").strip()
                        _, prev_idx = await cdp.refresh_tab_list()
                        created = await cdp.send("Target.createTarget", {"url": new_u}, timeout=10.0)
                        ntid = str(created.get("targetId") or "")
                        if ntid:
                            if cdp.active_target_id:
                                cdp.opener_stack.append(cdp.active_target_id)
                            cdp.agent_opened_targets.add(ntid)
                            cdp.known_pages[ntid] = {"targetId": ntid, "type": "page", "url": new_u, "title": ""}
                            await cdp.attach_page(ntid, auto_followed_from_idx=prev_idx)
                            await cdp.micro_settle(base_wait_ms=220, max_settle_ms=2500)
                        step_results.append({"step": idx, "type": "new_tab", "url": new_u})

                    elif kind == "wait":
                        ms = max(50, min(5000, int(step.get("ms") or 500)))
                        await asyncio.sleep(ms / 1000.0)
                        step_results.append({"step": idx, "type": "wait", "ms": ms})

                    else:
                        raise const.HarnessError(
                            f"Unsupported action type '{kind}'. Supported: click, double_click, right_click, hover, "
                            "drag, mouse_down, mouse_up, type, fill, press, scroll, navigate, reload, back, forward, "
                            "switch_tab, back_or_close_popup, new_tab, wait.",
                            "BAD_REQUEST",
                            400,
                        )

                    if idx + 1 < len(actions) and kind != "navigate":
                        await cdp.refresh_tab_list()
                        if (
                            not cdp.active_target_id
                            or not cdp.active_session_id
                            or cdp.active_target_id not in cdp.known_pages
                        ):
                            await cdp.ensure_active_page()
                        post_url = self._url_without_hash(cdp.active_url)
                        nav_changed = (
                            cdp.active_target_id != pre_tid
                            or (pre_url and post_url and post_url != pre_url)
                            or (pre_loader and cdp.active_loader_id and cdp.active_loader_id != pre_loader)
                        )
                        if cdp.open_dialogs:
                            stopped_at_step = idx
                            stopped_reason = "js_dialog_opened"
                            break
                        if nav_changed and any(self._step_depends_on_page_coords_or_refs(s) for s in actions[idx + 1 :]):
                            stopped_at_step = idx
                            stopped_reason = "navigation_or_popup"
                            break

                    current_step_index = None
                    current_action_kind = None

                summary_obj: dict[str, Any] = {
                    "executed_steps": len(step_results),
                    "total_steps": len(actions),
                    "steps": step_results,
                }
                if stopped_at_step is not None:
                    summary_obj["stopped_at_step"] = stopped_at_step
                    summary_obj["reason"] = stopped_reason

                summary_line = f"[BATCH_ACT: executed={len(step_results)}/{len(actions)}"
                if stopped_at_step is not None:
                    summary_line += f" | stopped_at_step={stopped_at_step} reason={stopped_reason}"
                summary_line += f" | steps={json.dumps(step_results, ensure_ascii=False)}]"

                if obs_mode == "none":
                    return summary_line, None, summary_obj

                obs_text, obs_img, obs_meta = await self._observe_unlocked(
                    clean_eid,
                    mode=obs_mode,
                    max_retries=max_retries,
                )
                obs_meta["batch"] = summary_obj
                return f"{obs_text}\n{summary_line}", obs_img, obs_meta

            except const.HarnessError as he:
                if he.error_code == "ENV_HANDOFF_PENDING":
                    broken = self._sessions.pop(clean_eid, None)
                    await self._close_session_quietly(broken)
                    rec = self._leases.get((clean_eid, "exclusive"))
                    if rec is not None:
                        rec.paused_by_handoff = True
                elif he.error_code in ("LEASE_EXPIRED", "FORBIDDEN") or he.status == 403:
                    broken = self._sessions.pop(clean_eid, None)
                    await self._close_session_quietly(broken)
                    self._leases.pop((clean_eid, "exclusive"), None)
                if current_step_index is not None and (he.status >= 500 or he.error_code in (
                    "CDP_ERROR",
                    "NAVIGATION_ERROR",
                    "TRANSIENT_EXHAUSTED",
                )):
                    raise uncertain_action_error(he) from he
                raise
            except (ConnectionError, TimeoutError, asyncio.TimeoutError, OSError) as exc:
                broken = self._sessions.pop(clean_eid, None)
                await self._close_session_quietly(broken)
                if current_step_index is not None:
                    raise uncertain_action_error(exc) from exc
                raise
            finally:
                if cdp is not None:
                    await inp.release_mouse_button_safely(cdp)
