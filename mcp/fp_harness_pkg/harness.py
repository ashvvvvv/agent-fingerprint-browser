"""Main BrowserHarnessCore orchestrator: observe, verify_readonly, target resolution, and batch act."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import time
from typing import Any, Awaitable, Callable
import urllib.parse

from PIL import Image

from . import cdp_session
from . import action_target, batch_validation, checkpoints, macro
from . import config as cfg
from . import constants as const
from . import http_client
from . import input_dispatch as inp
from . import lease_mixin, readonly_verify
from . import observation as obs
from . import som_renderer as som
from . import tiles
from . import slider, dragdrop, dialogs, choice, scoped_keys


_REF_ACTIONS = {"drag_slider": (slider.validate, slider.drag_slider), "drag_to": (dragdrop.validate, dragdrop.drag_to),
                "set_checked": (choice.validate, choice.set_checked),
                "move_select": (choice.validate_move_select, choice.move_select),
                "activate_button": (choice.validate_activate_button, choice.activate_button),
                "scroll_panel": (scoped_keys.validate, scoped_keys.press),
                "menu_key": (scoped_keys.validate, scoped_keys.press)}


_DocumentChanged = const.DocumentChanged


class BrowserHarnessCore(lease_mixin.HarnessLeaseMixin):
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
    def _is_transient_page_failure(url: str, title: str, total_dom_nodes: int | None) -> str:
        u_low = (url or "").lower()
        if u_low.startswith("chrome-error://"):
            return "chrome_error_interstitial"
        for pat in const.TRANSIENT_HTTP_TITLE_PATTERNS:
            if pat.search(title or ""):
                return f"http_gateway_error_title:{title[:40]}"
        if (total_dom_nodes is not None and total_dom_nodes <= 3
                and u_low and not u_low.startswith(("about:", "chrome://", "data:"))):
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
        load_profile_meta: Callable[[], Awaitable[dict[str, Any] | None]] | None = None,
        crop: tuple[float, float, float, float] | str | None = None,
        zoom: float | None = None,
        montage: Any = None,
        enhance: str | None = None,
        grid: float | None = None,
        timeout_scale: float = 1.0,
    ) -> tuple[str, bytes | None, dict[str, Any]]:
        """Overlap independent observation reads; build the view after all finish."""
        if not cdp.active_session_id or not cdp.active_target_id:
            await cdp.ensure_active_page()
        sid = cdp.active_session_id
        want_image = mode in ("som", "raw", "raw_image")

        def page_identity():
            return cdp.active_session_id, cdp.active_target_id, getattr(cdp, "active_loader_id", None), cdp.active_url

        observed_page = page_identity()

        def require_same_page():
            if observed_page != page_identity():
                cdp.invalidate_page_refs()
                raise _DocumentChanged(
                    "The active document changed during observation. Observe again for fresh references.",
                    "OBSERVATION_PAGE_CHANGED", 409, {"next_action": "observe_fresh_page"},
                )

        if mode == "scroll_receipt":
            # Pure wheel batches need an offset and live gate signals, never a
            # new coordinate table. Treat missing evidence as a full-read case.
            metrics, ax, _ = await obs.gather_reads(
                cdp.send("Page.getLayoutMetrics", session_id=sid, timeout=10.0),
                cdp.send("Accessibility.getFullAXTree", session_id=sid, timeout=12.0),
                cdp.refresh_tab_list(),
            )
            require_same_page()
            offset = obs.root_scroll_offset(metrics)
            if offset is not None and isinstance(ax.get("nodes"), list) and len(ax["nodes"]) > 3:
                labels, _, _ = checkpoints.inspect_labels(ax, {})
                if labels:
                    return obs.build_action_receipt(cdp, labels, [], None, root_scroll=offset)
            mode = "receipt"

        results = await obs.capture_read_bundle(
            cdp, sid, want_image=want_image, load_profile_meta=load_profile_meta, timeout_scale=timeout_scale,
        )
        require_same_page()
        if load_profile_meta is not None:
            env_meta = results.pop()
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
        canvases: list[dict[str, Any]] = []
        raw_refs, parent_map, total_dom_nodes = obs._extract_candidates_from_snapshot(
            snap_res,
            ax_by_backend,
            css_w=cdp.css_w,
            css_h=cdp.css_h,
            page_scroll_x=page_x,
            page_scroll_y=page_y,
            dpr=cdp.dpr,
            layout_metrics=metrics_res,
            canvas_out=canvases,
        )

        if mode == "receipt":
            return obs.build_action_receipt(cdp, ax_texts, raw_refs, total_dom_nodes)

        truncation: dict[str, Any] = {}
        refs = await obs.cull_occluded_refs(
            cdp,
            raw_refs,
            parent_map,
            max_candidates=max_elements,
            truncation=truncation,
            page_scroll_x=page_x,
            page_scroll_y=page_y,
        )

        require_same_page()
        # A hint can overlap two independent pointer reads. Input dispatch
        # always rechecks fresh metrics and discards a mismatched prediction.
        if observed_page[2] and "cssVisualViewport" in metrics_res:
            cdp.pointer_viewport_hint = (observed_page, (page_x, page_y))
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
        montage_info: dict[str, Any] | None = None
        canvas_wait = ""
        if raw_png is not None:
            resolved_crop = som.resolve_crop(crop, canvases)
            if isinstance(crop, str) and resolved_crop is not None:
                raw_png, raw_png_w, raw_png_h, canvas_wait = await obs.refresh_blank_canvas(
                    cdp, sid, raw_png, raw_png_w, raw_png_h, resolved_crop,
                    css_w=cdp.css_w, css_h=cdp.css_h, dpr=cdp.dpr,
                )
            if montage is not None:
                img_bytes, montage_info = tiles.render_montage_for_session(
                    cdp, raw_png, raw_png_w, raw_png_h, canvases, crop=resolved_crop, spec=montage, enhance=enhance)
            else:
                img_bytes = som.render_observation_for_session(
                    cdp, raw_png, raw_png_w, raw_png_h, refs, annotate=(mode == "som"),
                    crop=resolved_crop, zoom=zoom, enhance=enhance, grid=grid,
                )
        else:
            if not (0.0 <= (cdp.shot_css_w - float(cdp.css_w)) <= 28.0):
                cdp.shot_css_w = float(cdp.css_w)
            if not (0.0 <= (cdp.shot_css_h - float(cdp.css_h)) <= 28.0):
                cdp.shot_css_h = float(cdp.css_h)
            cdp.img_crop_css, cdp.img_zoom, cdp.img_is_montage, cdp.img_enhance, cdp.img_grid = None, 1.0, False, None, None

        env_name = str((env_meta or {}).get("name") or lease.env_id)
        ttl_rem = max(0, int(round(lease.expires_mono - time.monotonic())))
        mode_label = "readonly" if lease.mode == "readonly" else "read_write"
        handoff_st = str(((env_meta or {}).get("handoff") or {}).get("state") or "none")

        follow_note = f" (auto-followed from #{cdp.auto_followed_from})" if cdp.auto_followed_from else ""
        tab_total = max(1, len(tabs_list))
        img_dim_str = f"{cdp.sent_img_w}x{cdp.sent_img_h}{som.crop_hud(cdp)}" if want_image else "none"

        hud_lines = [
            f"[ENV: {lease.env_id} ({env_name}) | LEASE: {lease.owner} (ttl {ttl_rem}s) | MODE: {mode_label} | HANDOFF: {handoff_st}]",
            f"[TAB: {active_tab_idx}/{tab_total}*{follow_note} | TITLE: {cdp.active_title[:70] or '(untitled)'} | URL: {cdp.active_url[:140]}]",
            f"[VIEWPORT: css={cdp.css_w}x{cdp.css_h} dpr={cdp.dpr} | IMAGE: {img_dim_str} | COORD_HINT: ref=@eN, norm_1000, or image_px]",
            f"[DELTA: +{added_cnt} added, -{removed_cnt} removed (showing {len(refs)} interactive refs) | DIALOGS: {len(cdp.open_dialogs)}]",
        ]

        if canvases:
            cv = canvases[0]
            more = f" (+{len(canvases) - 1} more)" if len(canvases) > 1 else ""
            hud_lines.append(
                f"[CANVAS: x={cv['x']:.0f} y={cv['y']:.0f} w={cv['w']:.0f} h={cv['h']:.0f}"
                f"{' iframe' if cv['in_subframe'] else ''}{more}]"
            )
        if montage_info:
            hud_lines.append(tiles.montage_hud(montage_info))
        if canvas_wait:
            hud_lines.append(f"[RENDER_WAIT: canvas {canvas_wait}]")
        focus_ref = root_scroll = None
        if mode == "compact" and not cdp.open_dialogs:
            focus_ref = obs.keyboard_focus_ref(ax_by_backend, refs)
            root_scroll = obs.root_scroll_offset(metrics_res)
            hud_lines.append(f"[KEYBOARD_FOCUS: {focus_ref or 'unavailable'}]")
            position = f"x={root_scroll[0]} y={root_scroll[1]} CSS px" if root_scroll is not None else "unavailable"
            hud_lines.append(f"[ROOT_SCROLL: {position}]")

        body_lines: list[str] = []
        if cdp.open_dialogs:
            for dg in cdp.open_dialogs[-2:]:
                body_lines.append(f"DIALOG ({dg['type']}): {dg['message']}")

        if not cdp.open_dialogs:
            body_lines.extend(f"[PAGE_STATUS] {text}" for text in obs.live_messages(ax_res))
        mark_new = 0 < sum(r.is_new for r in refs) < len(refs)
        body_lines.append("--- Interactive Elements (@eN == [N]) ---")
        for r in refs:
            body_lines.append(obs.format_ref_line(r, prefix="+ [NEW] " if mark_new and r.is_new else ""))

        if not refs:
            body_lines.append("(no interactive elements in current viewport)")
        if truncation.get("omitted"):
            body_lines.append(f"[... {truncation['omitted']} more interactive elements omitted; scroll or narrow the view to reach them]")

        if full_ax and ax_texts:
            body_lines.append("--- Accessible Text Summary (may include offscreen text) ---")
            if merged := macro.merge_ax_text(ax_texts):
                body_lines.append(merged)

        meta = {
            "url": cdp.active_url,
            "title": cdp.active_title,
            "total_dom_nodes": total_dom_nodes,
            "refs_count": len(refs),
            "css_viewport": {"width": cdp.css_w, "height": cdp.css_h, "dpr": cdp.dpr},
            "image_size": {"width": cdp.sent_img_w, "height": cdp.sent_img_h} if want_image else None,
        }
        if truncation.get("omitted"):
            meta["truncated"] = {"omitted": truncation["omitted"], "candidates_total": truncation["total"]}
        if want_image and getattr(cdp, "img_crop_css", None):
            cx, cy, cw, ch = cdp.img_crop_css
            meta["image_crop"] = {"x": round(cx, 1), "y": round(cy, 1), "w": round(cw, 1), "h": round(ch, 1),
                                  "zoom": cdp.img_zoom, "image_size": {"width": cdp.sent_img_w, "height": cdp.sent_img_h}}
        if canvases:
            meta["canvases"] = canvases
        if montage_info:
            meta["montage"] = montage_info
        if canvas_wait:
            meta["render_wait"] = canvas_wait
        if mode == "compact":
            meta["keyboard_focus_ref"] = focus_ref
            meta["root_scroll_css"] = None if root_scroll is None else {"x": root_scroll[0], "y": root_scroll[1]}
        return "\n".join(hud_lines + body_lines), img_bytes, meta

    @staticmethod
    async def _can_reread_document(cdp, binding, attempt: int) -> bool:
        """Limit retries to the same live tab. Never reattach or replay an action here."""
        sid, tid = binding
        if not sid or not tid:
            return False
        await asyncio.sleep(0.08 * 2 ** min(attempt, 2))
        return (cdp.is_open and cdp.active_session_id == sid and cdp.active_target_id == tid
                and tid in cdp.known_pages)

    async def _observe_unlocked(
        self,
        env_id: str,
        *,
        mode: str = "compact",
        full_ax: bool = False,
        max_elements: int = 80,
        max_retries: int = 3,
        action_session: tuple[cdp_session.NativeCDPSession, const.LeaseRecord] | None = None,
        crop: tuple[float, float, float, float] | str | None = None,
        zoom: float | None = None,
        montage: Any = None,
        enhance: str | None = None,
        grid: float | None = None,
    ) -> tuple[str, bytes | None, dict[str, Any]]:
        """Observe under the workspace lock, retrying reads only, within a single budget."""
        eff_mode = str(mode or "compact").strip().lower()
        if eff_mode not in ("compact", "som", "raw", "raw_image", "receipt", "scroll_receipt"):
            eff_mode = "compact"
        if (montage is not None or crop is not None or zoom is not None or enhance is not None or grid is not None) and eff_mode not in (
            "som", "raw", "raw_image"
        ):
            eff_mode = "som"

        gw = self._get_gw()
        retries_used = 0
        last_err: Exception | None = None
        total_attempts = max(1, int(max_retries) + 1)

        for attempt in range(total_attempts):
            try:
                if action_session is not None and action_session[0].is_open:
                    cdp, lease = action_session
                else:
                    cdp, lease = await self._get_exclusive_session(env_id)
                action_session = None
                if getattr(cdp, "open_dialogs", None):
                    return dialogs.receipt(cdp)
                # A receipt gets its gate signals from a fresh page read and does
                # not publish profile metadata. Authorization stays at the gateway.
                async def load_profile_meta() -> dict[str, Any] | None:
                    try:
                        st, pdata = await self._http.request_json(
                            "GET", f"{gw.http_base}/profiles/{urllib.parse.quote(env_id, safe='')}",
                            gw=gw, retries=0, timeout=4.0,
                        )
                    except Exception:
                        return None
                    val = pdata.get("profile") if st == 200 and isinstance(pdata, dict) else None
                    return val if isinstance(val, dict) else None

                capture_options = {} if eff_mode in ("receipt", "scroll_receipt") else {"load_profile_meta": load_profile_meta}
                if crop is not None or zoom is not None:
                    capture_options.update(crop=crop, zoom=zoom)
                if montage is not None:
                    capture_options["montage"] = montage
                if enhance is not None:
                    capture_options["enhance"] = enhance
                if grid is not None:
                    capture_options["grid"] = grid
                capture_options["timeout_scale"] = 0.5 if attempt == 0 else 1.0
                binding = (getattr(cdp, "active_session_id", None), getattr(cdp, "active_target_id", None))
                try:
                    text, img_bytes, meta = await self._capture_once_on_session(
                        cdp, lease=lease, env_meta=None, mode=eff_mode, full_ax=full_ax,
                        max_elements=max(10, min(150, int(max_elements))), **capture_options,
                    )
                except _DocumentChanged:
                    if attempt + 1 >= total_attempts or not await self._can_reread_document(cdp, binding, attempt):
                        raise
                    if eff_mode == "scroll_receipt":
                        eff_mode = "receipt"
                    action_session = (cdp, lease)
                    retries_used += 1
                    continue
                if bookmark := self._tab_resume(cdp):
                    meta["tab_resume"] = bookmark
                    text += f"\n[TAB_RESUME: {bookmark}]"
                transient_reason = self._is_transient_page_failure(
                    meta["url"], meta["title"], meta["total_dom_nodes"]
                )
                if transient_reason and attempt + 1 < total_attempts:
                    retries_used += 1
                    delay = const.BACKOFF_DELAYS[min(attempt, len(const.BACKOFF_DELAYS) - 1)]
                    await asyncio.sleep(delay)
                    # Observation retries must never reload a submitted document.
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
        mode: str = "compact",
        full_ax: bool = False,
        max_elements: int = 80,
        max_retries: int = 3,
        crop: tuple[float, float, float, float] | str | None = None,
        zoom: float | None = None,
        montage: Any = None,
        enhance: str | None = None,
        grid: float | None = None,
    ) -> tuple[str, bytes | None, dict[str, Any]]:
        clean_eid = cfg._validate_env_id(env_id, allow_auto=False)
        async with self._op_lock_for(clean_eid):
            return await self._observe_unlocked(
                clean_eid, mode=mode, full_ax=full_ax, max_elements=max_elements, max_retries=max_retries,
                crop=crop, zoom=zoom, montage=montage, enhance=enhance, grid=grid,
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
        return await readonly_verify.run(
            self, env_id, mode=mode, full_ax=full_ax, max_elements=max_elements, request_id=request_id,
        )

    async def _resolve_action_target(
        self,
        cdp: cdp_session.NativeCDPSession,
        act: dict[str, Any],
    ) -> tuple[int | float | None, int | float | None, const.InteractiveRef | None]:
        return await action_target.resolve(cdp, act)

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
                mark = cdp.settle_mark() if hasattr(cdp, "settle_mark") else None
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

                await cdp.micro_settle(base_wait_ms=220, max_settle_ms=2500, nav_mark=mark)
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

    _step_depends_on_page_coords_or_refs = staticmethod(obs.step_depends_on_page_coords_or_refs)
    _url_without_hash = staticmethod(obs.url_without_hash)

    async def act(
        self,
        env_id: str,
        actions: list[dict[str, Any]],
        *,
        observe_after: str = "receipt",
        max_retries: int = 3,
        include_timing: bool = False,
        full_ax: bool = False,
        settle: str = "each",
        crop: tuple[float, float, float, float] | str | None = None,
        zoom: float | None = None,
        montage: Any = None,
        enhance: str | None = None,
        grid: float | None = None,
        post_wait_ms: int = 0,
    ) -> tuple[str, bytes | None, dict[str, Any]]:
        clean_eid = cfg._validate_env_id(env_id, allow_auto=False)
        if not isinstance(actions, list) or not actions:
            raise const.HarnessError("'actions' must be a non-empty list of action objects.", "BAD_REQUEST", 400)
        macro_plan = macro.expand(actions)
        actions, origins = macro_plan.steps, macro_plan.origins
        settle_mode = "end" if str(settle or "each").strip().lower() == "end" else "each"

        kinds = [batch_validation.action_kind(step, i) for i, step in enumerate(actions)]
        for i, (kind, step) in enumerate(zip(kinds, actions)):
            inp.validate_mouse_action(kind, step)
            if kind == "press":
                inp.validate_key_chord(step["key"], action_index=i)
            if kind == "dismiss_dialog":
                dialogs.validate(step)
            if handler := _REF_ACTIONS.get(kind):
                handler[0](step)
        expected = checkpoints.collect_checkpoints(actions)
        obs_mode = str(observe_after or "receipt").strip().lower()
        if obs_mode not in ("receipt", "compact", "som", "raw", "none"):
            obs_mode = "compact"

        step_results: list[dict[str, Any]] = []
        active_step: int | None = None
        stopped_at_step: int | None = None
        stopped_reason: str | None = None

        clock = time.perf_counter_ns
        call_start = clock() if include_timing else 0
        settle_ns = 0

        async with self._op_lock_for(clean_eid):
            session_start = clock() if include_timing else 0
            try:
                cdp, action_lease = await self._get_exclusive_session(clean_eid)
                if not cdp.active_session_id or not cdp.active_target_id:
                    await cdp.ensure_active_page()

                execution_start = clock() if include_timing else 0

                async def timed_settle(**kwargs: Any) -> bool:
                    nonlocal settle_ns
                    if not include_timing:
                        return await cdp.micro_settle(**kwargs)
                    started = clock()
                    try:
                        return await cdp.micro_settle(**kwargs)
                    finally:
                        settle_ns += clock() - started

                def settle_mark() -> Any:
                    return getattr(cdp, "settle_mark", lambda: None)()

                deferred_pending = False
                deferred_mark: Any = None
                step_deferred = False
                macro_deadline: float | None = None
                group_state = {g["id"]: {"count": g["count"], "done": 0, "stop": ""} for g in macro_plan.groups}

                async def maybe_settle(defer: bool, **kw: Any) -> None:
                    nonlocal deferred_pending, deferred_mark, step_deferred
                    if defer and settle_mode == "end":
                        if not deferred_pending:
                            deferred_pending, deferred_mark = True, kw.get("nav_mark")
                        step_deferred = True
                    else:
                        await timed_settle(**kw)

                async def flush_deferred(only_if_nav: bool) -> None:
                    nonlocal deferred_pending
                    if not deferred_pending:
                        return
                    mark_d, deferred_pending = deferred_mark, False
                    nav_fn = getattr(cdp, "_nav_started_since", None)
                    if not only_if_nav:
                        await timed_settle(base_wait_ms=120, max_settle_ms=1500, nav_window_ms=140, nav_mark=mark_d)
                    elif cdp.open_dialogs or not callable(nav_fn) or nav_fn(mark_d):
                        await timed_settle(base_wait_ms=150, max_settle_ms=2500, nav_mark=mark_d)

                failed_step: dict[str, Any] | None = None
                try:
                    for idx, (kind, step) in enumerate(zip(kinds, actions)):
                        origin = origins[idx] if idx < len(origins) else {}
                        in_repeat = bool(origin.get("g"))
                        if in_repeat and macro_deadline is None:
                            macro_deadline = time.monotonic() + macro.MAX_MACRO_MS / 1000.0
                        if in_repeat and time.monotonic() > macro_deadline:
                            stopped_at_step, stopped_reason = idx, "macro_time_limit"
                            break
                        step_deferred = False
                        if getattr(cdp, "open_dialogs", None) and kind != "dismiss_dialog":
                            stopped_at_step, stopped_reason = idx, "js_dialog_opened"
                            break
                        needs_fresh = (kind in inp.MOUSE_CLICKS or kind in ("hover", "type", "fill", *_REF_ACTIONS)
                                       or any(k in step for k in ("ref", "mark", "x", "y")))
                        if deferred_pending and needs_fresh:
                            prev_id = (cdp.active_target_id, self._url_without_hash(cdp.active_url), cdp.active_loader_id)
                            await flush_deferred(False)
                            if (cdp.active_target_id != prev_id[0] or (prev_id[1] and self._url_without_hash(cdp.active_url) != prev_id[1])
                                    or (prev_id[2] and cdp.active_loader_id != prev_id[2])):
                                stopped_at_step, stopped_reason = idx - 1, "navigation_or_popup"
                                break
                        active_step = idx
                        step_start = clock() if include_timing else 0
                        pre_tid = cdp.active_target_id
                        pre_url = self._url_without_hash(cdp.active_url)
                        pre_loader = cdp.active_loader_id
                        if kind != "wait_until":
                            cdp._action_window_until_mono = time.monotonic() + 0.90

                        if kind == "navigate":
                            nav_url = str(step.get("url") or "").strip()
                            nav_info = await self._navigate_with_retry(cdp, nav_url, max_retries=max_retries)
                            step_results.append({"step": idx, "type": "navigate", **nav_info})

                        elif kind in inp.MOUSE_CLICKS or kind == "hover":
                            qx, qy, ref = await self._resolve_action_target(cdp, step)
                            button, count = inp.MOUSE_CLICKS.get(kind, ("left", 1))
                            options = {"modifiers": inp.mouse_modifiers(step)} if "modifiers" in step else {}
                            if ref is not None and kind != "hover":
                                options["target_ref"] = ref
                            mark = settle_mark()
                            await inp.dispatch_mouse_click_sequence(
                                cdp, qx, qy, button=button, click_count=count, hover_only=(kind == "hover"), **options,
                            )
                            await timed_settle(
                                base_wait_ms=80 if kind == "hover" else 160, max_settle_ms=int(step.get("max_settle_ms") or 2500),
                                nav_window_ms=100 if kind == "hover" else 160, nav_mark=mark)
                            step_results.append({"step": idx, "type": kind, "x": qx, "y": qy})

                        elif kind in _REF_ACTIONS:
                            mark = settle_mark()
                            await _REF_ACTIONS[kind][1](cdp, step)
                            await timed_settle(base_wait_ms=80, max_settle_ms=1500, nav_window_ms=120, nav_mark=mark)
                            step_results.append({"step": idx, "type": kind, "ref": step["ref"], **({"checked": step["checked"]} if kind == "set_checked" else {})})

                        elif kind in ("type", "fill"):
                            txt = str(step.get("text") if step.get("text") is not None else (step.get("value") or ""))
                            mark = settle_mark()
                            qx_used, qy_used, bnid, verify_focus = await inp.prepare_text_target(cdp, step, self._resolve_action_target)
                            clear_flag = bool(step.get("clear", kind == "fill"))
                            await inp.dispatch_text_input(
                                cdp, txt, backend_node_id=bnid, clear_first=clear_flag,
                                text_mode=step.get("text_mode", "keys"), verify_focus=verify_focus,
                            )
                            if step.get("press_enter") or step.get("submit"):
                                await asyncio.sleep(0.03)
                                if verify_focus:
                                    await verify_focus("submit")
                                enter_mark = settle_mark()
                                await inp.dispatch_key_chord(cdp, "Enter")
                                await timed_settle(base_wait_ms=160, max_settle_ms=2500, nav_mark=enter_mark)
                            else:
                                await maybe_settle(True, base_wait_ms=80, max_settle_ms=1500, nav_window_ms=120, nav_mark=mark)
                            step_results.append({
                                "step": idx,
                                "type": kind,
                                "chars": len(txt),
                                **({"x": qx_used, "y": qy_used} if qx_used is not None else {}),
                            })

                        elif kind == "press":
                            key_name = str(step.get("key") or "").strip()
                            mark = settle_mark()
                            await inp.dispatch_key_chord(cdp, key_name)
                            navigates = key_name.lower() in ("enter", "return", "space")
                            await maybe_settle(
                                not navigates, base_wait_ms=150 if navigates else 80, max_settle_ms=2500 if navigates else 450,
                                network_wait=navigates, nav_window_ms=0 if navigates else 100, nav_mark=mark)
                            step_results.append({"step": idx, "type": "press", "key": key_name})

                        elif kind == "scroll":
                            has_target = any(k in step for k in ("ref", "mark", "x", "y"))
                            if has_target:
                                qx, qy, _ = await self._resolve_action_target(cdp, step)
                            else:
                                qx = inp.quantize_coord(cdp.css_w / 2.0, cdp.css_w, cdp.dpr)
                                qy = inp.quantize_coord(cdp.css_h / 2.0, cdp.css_h, cdp.dpr)
                            mark = settle_mark()
                            dx, dy = await inp.dispatch_scroll(cdp, qx, qy, step)
                            await maybe_settle(True, base_wait_ms=100, max_settle_ms=600, network_wait=False,
                                               nav_window_ms=100, nav_mark=mark)
                            step_results.append({"step": idx, "type": "scroll", "delta_x": dx, "delta_y": dy})

                        elif kind == "drag_xy":
                            cs = str(step.get("coord_space") or "").strip().lower()
                            conv = dict(css_w=cdp.css_w, css_h=cdp.css_h, sent_img_w=cdp.sent_img_w, sent_img_h=cdp.sent_img_h,
                                        dpr=cdp.dpr, shot_css_w=cdp.shot_css_w, shot_css_h=cdp.shot_css_h,
                                        img_crop_css=getattr(cdp, "img_crop_css", None),
                                        img_is_montage=bool(getattr(cdp, "img_is_montage", False)))
                            x1, y1 = inp.convert_tier3_coords(step["from_x"], step["from_y"], cs, **conv)
                            x2, y2 = inp.convert_tier3_coords(step["to_x"], step["to_y"], cs, **conv)
                            mark = settle_mark()
                            await inp.dispatch_mouse_drag(cdp, x1, y1, x2, y2, steps=int(step.get("steps") or 12))
                            await timed_settle(base_wait_ms=120, max_settle_ms=1500, nav_window_ms=140, nav_mark=mark)
                            step_results.append({"step": idx, "type": "drag_xy", "from": [x1, y1], "to": [x2, y2]})

                        elif kind == "reload":
                            mark = settle_mark()
                            await cdp.send("Page.reload", session_id=cdp.active_session_id, timeout=12.0)
                            await timed_settle(base_wait_ms=220, max_settle_ms=2500, nav_mark=mark)
                            step_results.append({"step": idx, "type": "reload"})

                        elif kind in ("back", "forward"):
                            hist = await cdp.send("Page.getNavigationHistory", session_id=cdp.active_session_id, timeout=5.0)
                            cur_i = int(hist.get("currentIndex") or 0)
                            entries = hist.get("entries") if isinstance(hist.get("entries"), list) else []
                            next_i = cur_i - 1 if kind == "back" else cur_i + 1
                            if 0 <= next_i < len(entries) and isinstance(entries[next_i], dict):
                                mark = settle_mark()
                                await cdp.send(
                                    "Page.navigateToHistoryEntry",
                                    {"entryId": int(entries[next_i]["id"])},
                                    session_id=cdp.active_session_id,
                                    timeout=10.0,
                                )
                                await timed_settle(base_wait_ms=200, max_settle_ms=2500, nav_mark=mark)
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
                            elif kind == "close_popup":
                                # Never interpret a strict close request as Back.
                                step_results.append({"step": idx, "type": kind, "closed_popup": False})
                            else:
                                hist = await cdp.send("Page.getNavigationHistory", session_id=cdp.active_session_id, timeout=5.0)
                                cur_i = int(hist.get("currentIndex") or 0)
                                entries = hist.get("entries") if isinstance(hist.get("entries"), list) else []
                                if cur_i > 0 and cur_i - 1 < len(entries):
                                    mark = settle_mark()
                                    await cdp.send(
                                        "Page.navigateToHistoryEntry",
                                        {"entryId": int(entries[cur_i - 1]["id"])},
                                        session_id=cdp.active_session_id,
                                    )
                                    await timed_settle(base_wait_ms=180, max_settle_ms=2500, nav_mark=mark)
                                    step_results.append({"step": idx, "type": kind, "closed_popup": False, "navigated_back": True})
                                else:
                                    step_results.append({"step": idx, "type": kind, "closed_popup": False, "navigated_back": False})

                        elif kind == "new_tab":
                            new_u = str(step.get("url") or "about:blank").strip()
                            _, prev_idx = await cdp.refresh_tab_list()
                            mark = settle_mark()
                            created = await cdp.send("Target.createTarget", {"url": new_u}, timeout=10.0)
                            ntid = str(created.get("targetId") or "")
                            if ntid:
                                if cdp.active_target_id:
                                    cdp.opener_stack.append(cdp.active_target_id)
                                cdp.agent_opened_targets.add(ntid)
                                cdp.known_pages[ntid] = {"targetId": ntid, "type": "page", "url": new_u, "title": ""}
                                await cdp.attach_page(ntid, auto_followed_from_idx=prev_idx)
                                await timed_settle(base_wait_ms=220, max_settle_ms=2500, nav_mark=mark)
                            step_results.append({"step": idx, "type": "new_tab", "url": new_u})

                        elif kind == "dismiss_dialog":
                            await dialogs.dismiss(cdp, step)
                            step_results.append({"step": idx, "type": kind, "dismissed": True})

                        elif kind == "wait_until":
                            step_results.append({"step": idx, "type": kind})

                        elif kind == "wait":
                            ms = max(50, min(5000, int(step.get("ms") or 500)))
                            await asyncio.sleep(ms / 1000.0)
                            step_results.append({"step": idx, "type": "wait", "ms": ms})

                        else:
                            raise AssertionError(f"Validated action is not implemented: {kind}")

                        if include_timing:
                            step_results[-1]["action_ms"] = round((clock() - step_start) / 1e6, 3)
                        if step_deferred:
                            nav_fn = getattr(cdp, "_nav_started_since", None)
                            if cdp.open_dialogs or not callable(nav_fn) or nav_fn(deferred_mark):
                                await flush_deferred(True)
                        if idx + 1 < len(actions) and kind not in ("navigate", "wait_until"):
                            later_needs_page = any(self._step_depends_on_page_coords_or_refs(s) for s in actions[idx + 1:])
                            key_l = str(step.get("key") or "").strip().lower()
                            # Non-navigating keys feeding more key presses cannot need a
                            # tab-list round trip; navigation and dialogs are event-driven.
                            passive_keys = kind == "press" and key_l not in ("enter", "return", "space") and not later_needs_page
                            if not (passive_keys or step_deferred):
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
                            if nav_changed and (later_needs_page or in_repeat):
                                stopped_at_step = idx
                                stopped_reason = "navigation_or_popup"
                                break

                        if idx in expected:
                            check_start = clock() if include_timing else 0
                            check = await checkpoints.wait_for_page(
                                cdp, expected[idx], refresh=idx + 1 == len(actions) or kind in ("navigate", "wait_until"),
                                timeout_ms=step.get("expect_timeout_ms", const.DEFAULT_WAIT_UNTIL_MS if kind == "wait_until" else 0),
                            )
                            step_results[-1]["checkpoint"] = {"ok": not check.code, "unmatched": check.unmatched}
                            if include_timing:
                                step_results[-1]["checkpoint"]["reads"] = check.reads
                                step_results[-1]["checkpoint_ms"] = round((clock() - check_start) / 1e6, 3)
                            if check.code:
                                stopped_at_step = idx
                                stopped_reason = check.code
                                break

                        if origin.get("g"):
                            if stop := await macro.after_step(cdp, origin, idx, group_state):
                                stopped_at_step, stopped_reason = stop
                                break

                except const.HarnessError as stale_he:
                    if stale_he.error_code != "STALE_REF" or not step_results:
                        raise
                    fail_idx = active_step if active_step is not None else len(step_results) - 1
                    stopped_at_step, stopped_reason = fail_idx, "stale_ref"
                    failed_step = {
                        "step": fail_idx, "type": kinds[fail_idx] if fail_idx < len(kinds) else "?",
                        "error": "STALE_REF", "message": str(stale_he.message)[:200],
                    }

                if deferred_pending:
                    await flush_deferred(False)
                active_step = None
                executed_steps = len(step_results)
                summary_obj: dict[str, Any] = {
                    "executed_steps": executed_steps,
                    "total_steps": len(actions),
                    "steps": step_results,
                }
                if stopped_at_step is not None:
                    summary_obj["stopped_at_step"] = stopped_at_step
                    summary_obj["reason"] = stopped_reason
                if failed_step is not None:
                    summary_obj["failed_step"] = failed_step

                if stopped_reason and (stopped_reason.startswith("checkpoint_") or stopped_reason == "stale_ref"):
                    summary_obj["next_action"] = "observe_before_retry"
                if group_state:
                    summary_obj["repeat"] = macro.finalize_repeat(group_state, origins, stopped_at_step, stopped_reason)

                summary_line = f"[BATCH_ACT: executed={executed_steps}/{len(actions)}"
                if stopped_at_step is not None:
                    summary_line += f" | stopped_at_step={stopped_at_step} reason={stopped_reason}"
                if "next_action" in summary_obj:
                    summary_line += f" | next_action={summary_obj['next_action']}"
                if failed_step is not None:
                    summary_line += f" | failed_step={json.dumps(failed_step, ensure_ascii=False)}"
                summary_line += macro.steps_suffix(step_results, summary_obj)

                if post_wait_ms:
                    await asyncio.sleep(max(0, min(5000, int(post_wait_ms))) / 1000.0)
                if obs_mode == "receipt" and (montage is not None or crop is not None or zoom is not None or enhance is not None or grid is not None):
                    obs_mode = "som"
                observation_start = clock() if include_timing else 0
                obs_text, obs_img, obs_meta = "", None, {}
                if obs_mode != "none":
                    bookmark = self._tab_resume(cdp)
                    if (obs_mode == "receipt" and not stopped_reason and not expected
                            and all(kind == "scroll" for kind in kinds)):
                        obs_mode = "scroll_receipt"
                    try:
                        obs_text, obs_img, obs_meta = await self._observe_unlocked(
                            clean_eid, mode=obs_mode, max_retries=max_retries, action_session=(cdp, action_lease),
                            full_ax=full_ax, crop=crop, zoom=zoom, montage=montage, enhance=enhance, grid=grid,
                        )
                    except const.HarnessError as exc:
                        if exc.error_code not in ("TRANSIENT_EXHAUSTED", "OBSERVATION_PAGE_CHANGED"):
                            raise
                        # Preserve evidence of completed work without copying page URLs or inputs.
                        details = {
                            "executed_steps": executed_steps,
                            "total_steps": len(actions),
                            "observation_error": exc.error_code,
                            "verified_steps": [s["step"] for s in step_results if s.get("checkpoint", {}).get("ok")],
                            "next_action": summary_obj.get("next_action", "observe_before_retry"),
                        }
                        if bookmark:
                            details["tab_resume"] = bookmark
                        if stopped_at_step is not None:
                            details.update(stopped_at_step=stopped_at_step, reason=stopped_reason)
                        raise const.HarnessError(
                            "Post-action observation failed. Do not replay this batch. "
                            "Check the completed steps and obtain a fresh observation before continuing.",
                            "POST_ACTION_OBSERVATION_FAILED", 503, details,
                        ) from None
                if include_timing:
                    end = clock()
                    timing = {
                        "queue_ms": round((session_start - call_start) / 1e6, 3),
                        "session_ms": round((execution_start - session_start) / 1e6, 3),
                        "execution_ms": round((observation_start - execution_start) / 1e6, 3),
                        "settle_ms": round(settle_ns / 1e6, 3),
                        "observation_ms": round((end - observation_start) / 1e6, 3) if obs_mode != "none" else 0.0,
                        "total_ms": round((end - call_start) / 1e6, 3),
                    }
                    summary_obj["timing"] = timing
                    summary_line += f"\n[TIMING: {json.dumps(timing, separators=(',', ':'))}]"
                if obs_mode == "none":
                    return summary_line, None, summary_obj
                obs_meta["batch"] = summary_obj
                return f"{obs_text}\n{summary_line}", obs_img, obs_meta

            except const.HarnessError as he:
                if he.error_code == "PAGE_DIALOG_INPUT":
                    text, _, meta = dialogs.receipt(cdp) if cdp.open_dialogs else ("", None, {})
                    meta["batch"] = {"executed_steps": len(step_results), "total_steps": len(actions),
                                     "steps": step_results, "stopped_at_step": idx, "reason": "js_dialog_opened"}
                    return text + f"[BATCH_ACT: executed={len(step_results)}/{len(actions)} | stopped_at_step={idx} reason=js_dialog_opened]", None, meta
                if he.error_code == "ENV_HANDOFF_PENDING":
                    broken = self._sessions.pop(clean_eid, None)
                    if broken is not None:
                        await broken.close()
                    rec = self._leases.get((clean_eid, "exclusive"))
                    if rec is not None:
                        rec.paused_by_handoff = True
                elif he.error_code in ("LEASE_EXPIRED", "FORBIDDEN") or he.status == 403:
                    broken = self._sessions.pop(clean_eid, None)
                    if broken is not None:
                        await broken.close()
                    self._leases.pop((clean_eid, "exclusive"), None)
                raise
            except (ConnectionError, TimeoutError, asyncio.TimeoutError, OSError):
                broken = self._sessions.pop(clean_eid, None)
                if broken is not None:
                    await broken.close()
                if active_step is not None and (kinds[active_step] not in ("wait", "wait_until") or step_results):
                    raise const.HarnessError(
                        "The browser connection was interrupted during a batch. Some effects may already be visible. "
                        "Observe the page to verify the result before deciding what to do; do not replay this batch.",
                        "ACTION_OUTCOME_UNKNOWN", 503,
                        {"action_index": active_step,
                         "steps_before_interruption": active_step,
                         "next_action": "observe_before_retry"},
                    ) from None
                raise
