"""Precision capture, registered motion composites and read-only measurement."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import time
from typing import Any

from PIL import Image

from . import cdp_session
from . import config as cfg
from . import constants as const
from . import input_dispatch as inp
from . import observation as obs
from . import som_renderer as som
from . import vision as vision_lib
from . import frame_stream


class HarnessVisionMixin:
    # ------------------------------------------------------------------
    # Precision vision, burst capture and read-only measurement
    # ------------------------------------------------------------------

    DEFAULT_TOKEN_FIELDS: tuple[str, ...] = (
        "h-captcha-response",
        "g-recaptcha-response",
        "cf-turnstile-response",
    )

    # Same two-image method as the archived 2026-12-08 local motion study.
    DEFAULT_COMPOSITES: tuple[str, ...] = vision_lib.DEFAULT_COMPOSITES

    async def _capture_full_frame(
        self, cdp: cdp_session.NativeCDPSession
    ) -> tuple[bytes, int, int, dict[str, Any]]:
        """Capture the full viewport and refresh the image_px coordinate space.

        The returned PNG uses observe()'s full-frame image_px space. Coordinates
        from a derived crop must restore its offset and scale before fp_act.
        """
        sid = cdp.active_session_id
        metrics, shot = await asyncio.gather(
            cdp.send("Page.getLayoutMetrics", session_id=sid, timeout=10.0),
            cdp.send("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False, "optimizeForSpeed": True},
                     session_id=sid, timeout=15.0),
        )
        css_vp = metrics.get("cssVisualViewport") or metrics.get("cssLayoutViewport") or {}
        cw = int(round(float(css_vp.get("clientWidth") or 1280)))
        ch = int(round(float(css_vp.get("clientHeight") or 860)))
        raw_png = base64.b64decode(shot["data"])
        with Image.open(io.BytesIO(raw_png)) as im:
            raw_w, raw_h = im.size
        dpr = inp._derive_dpr(metrics, cw=cw, ch=ch, raw_png_w=raw_w, raw_png_h=raw_h)
        cdp.css_w, cdp.css_h, cdp.dpr = cw, ch, dpr
        cdp.shot_css_w, cdp.shot_css_h = inp.compute_shot_css_size(raw_w, raw_h, cw, ch, dpr)
        sent_png, sent_w, sent_h = await asyncio.to_thread(som.render_out_of_band_som_png,
            raw_png, [], css_w=cw, css_h=ch, dpr=dpr, annotate=False
        )
        cdp.sent_img_w, cdp.sent_img_h = sent_w, sent_h
        return sent_png, sent_w, sent_h, metrics

    async def _measure_selector_boxes(
        self, cdp: cdp_session.NativeCDPSession, selectors: list[str],
        *, iframe_contains: str | None = None,
    ) -> list[dict[str, Any]]:
        """Measure main-document elements matching CSS selectors (read-only DOM domain only)."""
        sid = cdp.active_session_id
        doc = await cdp.send("DOM.getDocument", {"depth": 0}, session_id=sid, timeout=10.0)
        root_id = ((doc.get("root") or {}).get("nodeId"))
        if not root_id:
            return []

        out: list[dict[str, Any]] = []
        for sel in selectors:
            try:
                res = await cdp.send(
                    "DOM.querySelectorAll",
                    {"nodeId": root_id, "selector": sel},
                    session_id=sid,
                    timeout=10.0,
                )
            except Exception as exc:
                out.append({"selector": sel, "error": str(exc)[:160]})
                continue

            node_ids = [n for n in (res.get("nodeIds") or []) if isinstance(n, int) and n > 0]
            for i, nid in enumerate(node_ids[:20]):
                entry: dict[str, Any] = {"selector": sel, "index": i}
                try:
                    box = await cdp.send("DOM.getBoxModel", {"nodeId": nid}, session_id=sid, timeout=8.0)
                    model = box.get("model") or {}
                    quad = model.get("border") or model.get("content")
                    if isinstance(quad, list) and len(quad) >= 8:
                        xs = [float(quad[k]) for k in range(0, len(quad), 2)]
                        ys = [float(quad[k]) for k in range(1, len(quad), 2)]
                        entry["rect_css"] = [
                            round(min(xs), 1),
                            round(min(ys), 1),
                            round(max(xs) - min(xs), 1),
                            round(max(ys) - min(ys), 1),
                        ]
                    else:
                        entry["rect_css"] = None
                except Exception:
                    entry["rect_css"] = None
                try:
                    desc = await cdp.send("DOM.describeNode", {"nodeId": nid}, session_id=sid, timeout=8.0)
                    node = desc.get("node") or {}
                    entry["tag"] = str(node.get("nodeName") or "").lower()
                    attrs = node.get("attributes") or []
                    attr_map: dict[str, str] = {}
                    for k in range(0, len(attrs) - 1, 2):
                        attr_map[str(attrs[k]).lower()] = str(attrs[k + 1])
                    # Match complete attributes before truncating display data.
                    if iframe_contains and iframe_contains.lower() not in (
                        attr_map.get("src", "") + " " + attr_map.get("title", "")
                    ).lower():
                        continue
                    entry["attributes"] = {
                        key: (val[:200] if key in ("src", "href") else val[:120])
                        for key, val in attr_map.items()
                        if key in ("src", "title", "name", "id", "class", "type", "value", "href", "role", "aria-label")
                    }
                except Exception:
                    if iframe_contains:
                        continue
                out.append(entry)
        return out

    async def _read_input_values(
        self, cdp: cdp_session.NativeCDPSession, names: list[str]
    ) -> dict[str, str]:
        """Read current input/textarea values by field name via DOMSnapshot (no JS evaluation)."""
        sid = cdp.active_session_id
        snap = await cdp.send(
            "DOMSnapshot.captureSnapshot",
            {"computedStyles": [], "includePaintOrder": False, "includeDOMRects": False},
            session_id=sid,
            timeout=12.0,
        )
        strings = snap.get("strings") if isinstance(snap.get("strings"), list) else []
        docs = snap.get("documents") if isinstance(snap.get("documents"), list) else []
        wanted = {n.lower() for n in names}
        found: dict[str, str] = {}

        for doc in docs:
            if not isinstance(doc, dict):
                continue
            nodes = doc.get("nodes") if isinstance(doc.get("nodes"), dict) else {}
            node_names = nodes.get("nodeName") if isinstance(nodes.get("nodeName"), list) else []
            attrs_list = nodes.get("attributes") if isinstance(nodes.get("attributes"), list) else []
            raw_vals = nodes.get("inputValue")
            vals: list[Any] = []
            if isinstance(raw_vals, list):
                vals = raw_vals
            elif isinstance(raw_vals, dict):
                idx = raw_vals.get("index") if isinstance(raw_vals.get("index"), list) else []
                val = raw_vals.get("value") if isinstance(raw_vals.get("value"), list) else []
                vals = [None] * ((max(idx) + 1) if idx else 0)
                for i, v in zip(idx, val):
                    if isinstance(i, int) and 0 <= i < len(vals):
                        vals[i] = v

            for i, tag_idx in enumerate(node_names):
                tag = obs._s_get(strings, tag_idx).upper()
                if tag not in ("INPUT", "TEXTAREA"):
                    continue
                pairs = attrs_list[i] if i < len(attrs_list) and isinstance(attrs_list[i], list) else []
                attr_map: dict[str, str] = {}
                for k in range(0, len(pairs) - 1, 2):
                    attr_map[obs._s_get(strings, pairs[k]).lower()] = obs._s_get(strings, pairs[k + 1])
                name = attr_map.get("name", "").lower()
                if name not in wanted:
                    continue
                raw_v = vals[i] if i < len(vals) else None
                if isinstance(raw_v, int):
                    found[name] = obs._s_get(strings, raw_v)
                elif raw_v is None:
                    found[name] = ""
                else:
                    found[name] = str(raw_v)
        return found

    async def _resolve_region(
        self,
        cdp: cdp_session.NativeCDPSession,
        *,
        region: dict[str, Any] | None,
        selector: str | None,
        iframe_contains: str | None,
        sent_w: int,
        sent_h: int,
    ) -> tuple[tuple[int, int, int, int] | None, dict[str, Any]]:
        """Resolve a region in image_px (full-frame) space."""
        scale_x = sent_w / cdp.shot_css_w if cdp.shot_css_w > 0 else 1.0
        scale_y = sent_h / cdp.shot_css_h if cdp.shot_css_h > 0 else 1.0

        if region:
            x = float(region.get("x") or 0)
            y = float(region.get("y") or 0)
            w = float(region.get("w") or region.get("width") or 0)
            h = float(region.get("h") or region.get("height") or 0)
            if w <= 0 or h <= 0:
                raise const.HarnessError("region requires positive 'w' and 'h'.", "BAD_REQUEST", 400)
            return (int(round(x)), int(round(y)), int(round(w)), int(round(h))), {"source": "region"}

        if selector or iframe_contains:
            boxes = await self._measure_selector_boxes(
                cdp, [selector] if selector else ["iframe"], iframe_contains=iframe_contains,
            )
            if not iframe_contains:
                boxes = [b for b in boxes if b.get("rect_css")]
            if not boxes:
                raise const.HarnessError(
                    f"No element matched for region resolution (selector={selector!r}, "
                    f"iframe_contains={iframe_contains!r}).",
                    "BAD_REQUEST",
                    400,
                )
            rect = boxes[0].get("rect_css")
            if not rect:
                raise const.HarnessError("Matched element has no measurable box.", "BAD_REQUEST", 400)
            if rect[2] <= 0 or rect[3] <= 0 or rect[0] >= cdp.css_w or rect[1] >= cdp.css_h or \
                    rect[0] + rect[2] <= 0 or rect[1] + rect[3] <= 0:
                raise const.HarnessError(
                    f"Matched element is outside the viewport (rect_css={rect}); it is probably hidden. "
                    "Pass an explicit 'region' or wait until the element is visible.",
                    "BAD_REQUEST",
                    400,
                )
            return (
                (
                    int(round(rect[0] * scale_x)),
                    int(round(rect[1] * scale_y)),
                    int(round(rect[2] * scale_x)),
                    int(round(rect[3] * scale_y)),
                ),
                {"source": "selector" if selector else "iframe_contains", "matched": boxes[0]},
            )

        return None, {"source": "full_frame"}

    async def vision(
        self,
        env_id: str,
        *,
        region: dict[str, Any] | None = None,
        selector: str | None = None,
        iframe_contains: str | None = None,
        zoom: float = 1.0,
        grid_step: int = 0,
        max_dim: int = vision_lib.DEFAULT_MAX_DIM,
    ) -> tuple[str, bytes | None, dict[str, Any]]:
        """Precision screenshot: crop + zoom + absolute-coordinate grid for accurate read-off."""
        clean_eid = cfg._validate_env_id(env_id, allow_auto=False)
        async with self._op_lock_for(clean_eid):
            cdp, _ = await self._get_exclusive_session(clean_eid)
            if not cdp.active_session_id or not cdp.active_target_id:
                await cdp.ensure_active_page()

            sent_png, sent_w, sent_h, _ = await self._capture_full_frame(cdp)
            frame = vision_lib.decode_png(sent_png)
            reg, res_info = await self._resolve_region(
                cdp,
                region=region,
                selector=selector,
                iframe_contains=iframe_contains,
                sent_w=sent_w,
                sent_h=sent_h,
            )

            step = int(grid_step or 0)
            if step <= 0:
                span = max(reg[2], reg[3]) if reg else max(sent_w, sent_h)
                step = vision_lib.auto_grid_step(span)

            img, info = vision_lib.render_region(frame, region=reg, zoom=zoom, grid_step=step, max_dim=max_dim)
            png = vision_lib.encode_png(img)

            scale_x = sent_w / cdp.shot_css_w if cdp.shot_css_w > 0 else 1.0
            scale_y = sent_h / cdp.shot_css_h if cdp.shot_css_h > 0 else 1.0
            lines = [
                f"[VISION: env={clean_eid} | server_time={time.time():.3f}]",
                f"[FULL_FRAME_IMAGE_PX: {sent_w}x{sent_h} | CSS_VIEWPORT: {cdp.css_w}x{cdp.css_h} dpr={cdp.dpr} | "
                f"image_px->viewport_css scale: x={scale_x:.4f} y={scale_y:.4f}]",
                f"[REGION_IMAGE_PX: {info['region_px']} (source={res_info.get('source')}) | ZOOM: {info['zoom']} | "
                f"GRID_STEP: {info['grid_step']} image_px | OUTPUT: {info['output_size'][0]}x{info['output_size'][1]}"
                f"{' (capped)' if info['output_capped'] else ''}]",
                "[COORDINATE_CONTRACT: grid labels are absolute image_px coordinates of the full frame; pass them to "
                "fp_act with coord_space='image_px'. Never reuse coordinates from an older capture.]",
            ]
            if res_info.get("matched"):
                lines.append(f"[MATCHED_ELEMENT: {json.dumps(res_info['matched'], ensure_ascii=False)}]")

            meta = {
                "full_frame_image_px": [sent_w, sent_h],
                "css_viewport": [cdp.css_w, cdp.css_h],
                "dpr": cdp.dpr,
                "image_px_to_css_scale": [round(scale_x, 5), round(scale_y, 5)],
                "region_px": info["region_px"],
                "zoom": info["zoom"],
                "grid_step": info["grid_step"],
                "output_size": info["output_size"],
                "region_source": res_info.get("source"),
            }
            return "\n".join(lines), png, meta

    async def frames(
        self,
        env_id: str,
        *,
        composites: list[str] | None = None,
        region: dict[str, Any] | None = None,
        selector: str | None = None,
        iframe_contains: str | None = None,
        count: int = 16,
        interval_ms: int | None = None,
        fps: float | None = None,
        backend: str = "auto",
        grid: dict[str, Any] | None = None,
        max_dim: int = vision_lib.DEFAULT_MAX_DIM,
        reference_index: int | None = None,
    ) -> tuple[str, list[tuple[str, bytes]], dict[str, Any]]:
        """Burst-capture a region and build time-compressed composites for animated content."""
        clean_eid = cfg._validate_env_id(env_id, allow_auto=False)
        styles = [str(s).strip().lower() for s in (composites or list(self.DEFAULT_COMPOSITES)) if str(s).strip()]
        if not styles:
            raise const.HarnessError(
                f"'composites' must list at least one style. Supported: {list(vision_lib.COMPOSITE_STYLES)}",
                "BAD_REQUEST",
                400,
            )
        unknown = [s for s in styles if s not in vision_lib.COMPOSITE_STYLES]
        if unknown:
            raise const.HarnessError(
                f"Unknown composite style(s) {unknown}. Supported: {list(vision_lib.COMPOSITE_STYLES)}",
                "BAD_REQUEST",
                400,
            )
        n_frames = max(2, min(120, int(count or 16)))
        if reference_index is not None and (type(reference_index) is not int or not 0 <= reference_index < n_frames):
            raise const.HarnessError("reference_index must be within the captured frames.", "BAD_REQUEST", 400)
        if fps is not None and (not math.isfinite(float(fps)) or not 2 <= float(fps) <= 60):
            raise const.HarnessError("fps must be between 2 and 60.", "BAD_REQUEST", 400)
        if fps is not None and interval_ms is not None:
            raise const.HarnessError("Use fps or interval_ms, not both.", "BAD_REQUEST", 400)
        gap_ms = (1000.0 / float(fps)) if fps is not None else (
            float(max(17, min(500, int(interval_ms)))) if interval_ms is not None else 1000.0 / 30
        )
        if backend not in ("auto", "server", "client"):
            raise const.HarnessError("backend must be auto, server or client.", "BAD_REQUEST", 400)

        grid_rc: tuple[int, int] | None = None
        if grid:
            rows = int(grid.get("rows") or 0)
            cols = int(grid.get("cols") or 0)
            if rows < 1 or cols < 1 or rows * cols > 400:
                raise const.HarnessError("grid requires positive rows/cols with at most 400 cells.", "BAD_REQUEST", 400)
            grid_rc = (rows, cols)

        async with self._op_lock_for(clean_eid):
            cdp, lease = await self._get_exclusive_session(clean_eid)
            if not cdp.active_session_id or not cdp.active_target_id:
                await cdp.ensure_active_page()
            sid = cdp.active_session_id

            if backend != "client" and lease is not None:
                remote = await self._server_frames(cdp, lease, {
                    "composites": styles, "region": region, "selector": selector,
                    "iframe_contains": iframe_contains, "count": n_frames,
                    "fps": fps, "interval_ms": interval_ms, "grid": grid,
                    "max_dim": max_dim, "reference_index": reference_index,
                }, required=(backend == "server"))
                if remote is not None:
                    return remote

            started = time.monotonic()
            sent_png, sent_w, sent_h, metrics = await self._capture_full_frame(cdp)
            reg, res_info = await self._resolve_region(
                cdp,
                region=region,
                selector=selector,
                iframe_contains=iframe_contains,
                sent_w=sent_w,
                sent_h=sent_h,
            )

            scale_x = sent_w / cdp.shot_css_w if cdp.shot_css_w > 0 else 1.0
            scale_y = sent_h / cdp.shot_css_h if cdp.shot_css_h > 0 else 1.0
            css_vp = metrics.get("cssVisualViewport") or metrics.get("cssLayoutViewport") or {}
            page_x = float(css_vp.get("pageX") or 0.0)
            page_y = float(css_vp.get("pageY") or 0.0)

            full_frame = vision_lib.decode_png(sent_png)
            first_frame, region_info = vision_lib.render_region(full_frame, region=reg, max_dim=0)
            if first_frame.width * first_frame.height * n_frames > 80_000_000:
                raise const.HarnessError("Capture exceeds 80 million sample pixels; crop the region or reduce count.", "BAD_REQUEST", 400)
            if reg is not None:
                reg = tuple(region_info["region_px"])
            clip: dict[str, Any] | None = None
            region_css: list[float] | None = None
            if reg is not None:
                region_css = [
                    round(reg[0] / scale_x, 1),
                    round(reg[1] / scale_y, 1),
                    round(reg[2] / scale_x, 1),
                    round(reg[3] / scale_y, 1),
                ]
                clip = {
                    "x": region_css[0] + page_x,
                    "y": region_css[1] + page_y,
                    "width": max(1.0, region_css[2]),
                    "height": max(1.0, region_css[3]),
                    "scale": 1.0,
                }

            # The geometry screenshot isn't a sample: selector measurement may
            # take time, so begin the timed burst only after resolving the crop.
            params: dict[str, Any] = {"format": "png", "captureBeyondViewport": False, "optimizeForSpeed": True}
            if clip is not None:
                params["clip"] = clip
            captured, capture_times, capture_method = await frame_stream.capture_burst(
                cdp, sid, params, n_frames, gap_ms, first_frame.size,
                (sent_w, sent_h), reg, prefer_stream=getattr(self, "_prefer_frame_stream", False),
            )

            frames_imgs = [im for _, im in captured]
            stamps = [round(t, 6) for t, _ in captured]
            span_ms = int(round((capture_times[-1] - capture_times[0]) * 1000.0))
            actual_fps = round((len(stamps) - 1) * 1000 / span_ms, 2) if span_ms > 0 else 0.0

            capture_done = time.monotonic()
            built, stats = await asyncio.to_thread(vision_lib.render_composites,
                frames_imgs, styles, grid=grid_rc, max_dim=max_dim, reference_index=reference_index
            )
            images: list[tuple[str, bytes]] = await asyncio.to_thread(lambda: [
                (f"composite={style} | {vision_lib.STYLE_DESCRIPTIONS.get(style, '')}", vision_lib.encode_png(im))
                for style, im in built
            ])
            rx, ry, rw, rh = reg or (0, 0, sent_w, sent_h)
            output_to_image = {
                "offset": [rx, ry],
                "scale": [rw / built[0][1].width, rh / built[0][1].height],
            }

            lines = [
                f"[FRAMES: env={clean_eid} | captured={len(frames_imgs)} | interval_ms={gap_ms:.2f} | span_ms={span_ms} | "
                f"server_time={stamps[-1] if stamps else 0:.3f}]",
                f"[CAPTURE: backend=client | method={capture_method} | requested_fps={1000 / gap_ms:.2f} | actual_fps={actual_fps}]",
                f"[FULL_FRAME_IMAGE_PX: {sent_w}x{sent_h} | CSS_VIEWPORT: {cdp.css_w}x{cdp.css_h} dpr={cdp.dpr}]",
                f"[REGION_IMAGE_PX: {list(reg) if reg else 'full_frame'} (source={res_info.get('source')}) | "
                f"REGION_VIEWPORT_CSS: {region_css if region_css else 'full_frame'}]",
                f"[CHANGE_RATIO_PER_PAIR: {stats['pair_change_ratio']} | PEAK: {stats['peak_change_ratio']} | "
                f"VERDICT: {stats['verdict']}]",
                f"[COMPOSITES: {', '.join(styles)}]",
                (f"[OUTPUT_PIXEL_TO_IMAGE_PX: x={rx}+output_x*{output_to_image['scale'][0]:.6f}; "
                 f"y={ry}+output_y*{output_to_image['scale'][1]:.6f}; fp_act image_px uses full-frame coordinates.]"),
                "[MOTION_METHOD: " + json.dumps(stats["composition"], ensure_ascii=False) + "]",
                ("[COORDINATES: default images share the reference camera pose; contours do not encode time order or direction.]"
                 if stats["composition"] else
                 "[COORDINATES: legacy styles use the captured camera positions; interpret each style separately.]"),
            ]

            cell_stats: dict[str, Any] | None = None
            if grid_rc is not None:
                cell_stats = await asyncio.to_thread(vision_lib.cell_motion_stats, frames_imgs, rows=grid_rc[0], cols=grid_rc[1])
                lines.append(f"[CELL_MOTION rows={grid_rc[0]} cols={grid_rc[1]}: " + " ".join(
                    f"{c['cell']}={c['energy']}" for c in cell_stats["cells"]
                ) + "]")
                lines.append(f"[STATIC_CELLS: {', '.join(cell_stats['static_cells']) or '(none)'}]")
                if region_css is not None:
                    centers = []
                    for r in range(grid_rc[0]):
                        for c in range(grid_rc[1]):
                            cx = region_css[0] + region_css[2] * (c + 0.5) / grid_rc[1]
                            cy = region_css[1] + region_css[3] * (r + 0.5) / grid_rc[0]
                            centers.append(f"r{r + 1}c{c + 1}=({cx:.0f},{cy:.0f})")
                    lines.append("[CELL_CENTERS_VIEWPORT_CSS: " + " ".join(centers) + "]")

            meta = {
                "captured": len(frames_imgs),
                "interval_ms": gap_ms,
                "span_ms": span_ms,
                "timestamps": stamps,
                "stats": stats,
                "region_px": list(reg) if reg else None,
                "region_css": region_css,
                "composites": styles,
                "reference_index": stats["composition"].get("reference_index"),
                "output_size": [built[0][1].width, built[0][1].height],
                "output_to_image_px": output_to_image,
                "cell_motion": cell_stats,
                "backend": "client",
                "capture_method": capture_method,
                "requested_fps": round(1000 / gap_ms, 2),
                "actual_fps": actual_fps,
                "max_gap_ms": round(max(b - a for a, b in zip(capture_times, capture_times[1:])) * 1000, 2),
                "capture_ms": round((capture_done - started) * 1000),
                "processing_ms": round((time.monotonic() - capture_done) * 1000),
                "full_frame_image_px": [sent_w, sent_h],
                "css_viewport": [cdp.css_w, cdp.css_h],
                "shot_css_size": [cdp.shot_css_w, cdp.shot_css_h],
                "dpr": cdp.dpr,
            }
            return "\n".join(lines), images, meta

    async def _server_frames(self, cdp, lease, options, *, required=False):
        """One authenticated request; keep the active target and image/CSS mapping."""
        gw = self._get_gw()
        started = time.monotonic()
        status, data = await self._http.request_json(
            "POST", f"{lease.leased_http_base}/frames",
            json_body={"target_id": cdp.active_target_id, **options},
            headers={"X-Lease-Id": lease.lease_id}, timeout=90, gw=gw, retries=0,
        )
        if status in (404, 405, 501):
            if required:
                raise const.HarnessError("Gateway does not support server frame capture; upgrade it first.", "CAPTURE_UNAVAILABLE", status)
            return None
        if status >= 400:
            self._raise_gateway_http_error(status, data, lease.env_id)
        meta = data["meta"]
        cdp.css_w, cdp.css_h = meta["css_viewport"]
        cdp.shot_css_w, cdp.shot_css_h = meta["shot_css_size"]
        cdp.sent_img_w, cdp.sent_img_h = meta["full_frame_image_px"]
        cdp.dpr = meta["dpr"]
        meta["roundtrip_ms"] = round((time.monotonic() - started) * 1000)
        text = data["text"] + f"\n[ROUNDTRIP_MS: {meta['roundtrip_ms']}]"
        return text, [(im["caption"], base64.b64decode(im["data"])) for im in data["images"]], meta

    async def probe(
        self,
        env_id: str,
        *,
        selectors: list[str] | None = None,
        token_fields: list[str] | None = None,
    ) -> tuple[str, None, dict[str, Any]]:
        """Read-only measurement: viewport, iframes, selector boxes and response-field values."""
        clean_eid = cfg._validate_env_id(env_id, allow_auto=False)
        names = [str(n) for n in (token_fields or self.DEFAULT_TOKEN_FIELDS) if str(n).strip()]
        sel_list = ["iframe"] + [str(s) for s in (selectors or []) if str(s).strip()]

        async with self._op_lock_for(clean_eid):
            cdp, _ = await self._get_exclusive_session(clean_eid)
            if not cdp.active_session_id or not cdp.active_target_id:
                await cdp.ensure_active_page()

            sent_png, sent_w, sent_h, metrics = await self._capture_full_frame(cdp)
            scale_x = sent_w / cdp.shot_css_w if cdp.shot_css_w > 0 else 1.0
            scale_y = sent_h / cdp.shot_css_h if cdp.shot_css_h > 0 else 1.0
            css_vp = metrics.get("cssVisualViewport") or metrics.get("cssLayoutViewport") or {}

            boxes = await self._measure_selector_boxes(cdp, sel_list)
            iframes = [b for b in boxes if b.get("selector") == "iframe"]
            others = [b for b in boxes if b.get("selector") != "iframe"]
            values = await self._read_input_values(cdp, names) if names else {}

            payload = {
                "env_id": clean_eid,
                "server_time": round(time.time(), 3),
                "url": cdp.active_url,
                "title": cdp.active_title,
                "css_viewport": {"width": cdp.css_w, "height": cdp.css_h, "dpr": cdp.dpr},
                "page_scroll_css": {"x": float(css_vp.get("pageX") or 0.0), "y": float(css_vp.get("pageY") or 0.0)},
                "full_frame_image_px": {"width": sent_w, "height": sent_h},
                "image_px_to_css_scale": {"x": round(scale_x, 5), "y": round(scale_y, 5)},
                "iframes": iframes,
                "selector_boxes": others,
                "response_fields": {
                    name: {"length": len(values.get(name.lower(), "")), "present": name.lower() in values}
                    for name in names
                },
            }
            text = "[PROBE]\n" + json.dumps(payload, ensure_ascii=False, indent=2)
            return text, None, payload
