"""Graphic-challenge solve loop: capture with a coordinate grid -> wait for an answer -> act -> verify.

Design rule: this loop never tries to understand the puzzle. It captures the
challenge, overlays an absolute-coordinate grid, and hands the picture to
whoever writes `answer_N.json`. No object detection, no shape classification, no
OCR -- those were tried and dropped, because a heuristic that has to be retuned
every time the platform ships a new puzzle is exactly the wrong shape for a system
whose whole premise is that puzzle types keep changing.

What the loop DOES own is everything that must be fast and deterministic:

  * capture + absolute image_px grid
  * answer validation, so a malformed answer cannot burn an attempt
  * drag verification: re-capture and confirm the grabbed region really changed
    before clicking submit. The submit button reads Skip until a drop is
    accepted, and clicking it while it still says Skip submits an empty answer
    and kills the whole challenge.
  * token polling: the token lands asynchronously after the iframe closes, so a
    single probe reads length=0 and looks like a failure even on success.

Per round it writes:

  round_N.jpg   challenge capture with an image_px grid
  round_N.json  frame size, coordinate contract, answer schema
  answer_N.json <-- written by the decision side

Usage:
    python solve_loop.py
    python solve_loop.py --env env-03 --work-dir D:/tmp/run1 --max-rounds 6
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import re
import tempfile
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "mcp"))

import cv2
import numpy as np
from PIL import Image, ImageFont

from fp_harness_core import BrowserHarnessCore
from fp_harness_pkg import constants as const

DEFAULT_ENV = os.environ.get("FP_ENV", "env-02")
OWNER = os.environ.get("FP_AGENT_OWNER", "agent-captcha-driver")
URL = os.environ.get("FP_CAPTCHA_URL", "https://accounts.hcaptcha.com/demo")

GRID_STEP = 25          # image_px between grid lines
ZOOM = 2.0
CONFIRM_THRESHOLD = 18.0
SETTLE_MS = 600
TOKEN_POLL_TRIES = 20
TOKEN_POLL_GAP = 0.5

# Every grid line carries its own index instead of a pixel value, so the decision
# side reports "column 12, row 8" rather than doing arithmetic on a ruler. The
# loop converts the indices back to image_px. Counting lines is far less error
# prone than reading a number and interpolating between two of them.

ANSWER_SCHEMA = {
    "actions": "fp_act actions run first (the drag, or the clicks for a pick puzzle). "
               "Points may be given as {\"col\": N, \"row\": M} (grid indices) or "
               "{\"x\": px, \"y\": px, \"coord_space\": \"image_px\"}",
    "confirm": "optional [x, y, w, h] in image_px covering the item you grabbed; "
               "the loop re-captures and only runs `then` if that region changed",
    "then": "optional fp_act actions run after confirm passes (the submit click)",
    "settle_ms": f"optional wait after actions, default {SETTLE_MS}",
}


# --------------------------------------------------------------------------- #
# harness plumbing
# --------------------------------------------------------------------------- #

def _cached_record(core, env, cache_file):
    try:
        cache = json.loads(cache_file.read_text(encoding="utf-8"))
        if cache.get("env_id") != env or not cache.get("lease_id"):
            return None
        lh, lw = core._build_leased_bases(env, cache["lease_id"])
        return const.LeaseRecord(
            env_id=env, mode="exclusive", lease_id=cache["lease_id"], owner=OWNER,
            ttl_sec=1800, leased_http_base=lh, leased_ws_base=lw, expires_mono=0.0,
        )
    except Exception:
        return None


async def get_core(env, cache_file):
    core = BrowserHarnessCore()
    rec = _cached_record(core, env, cache_file)
    if rec is not None:
        core._leases[(env, "exclusive")] = rec
        try:
            await core._get_exclusive_session(env)
            return core
        except Exception as e:
            print(f"REUSE_FAILED {str(e)[:160]}", flush=True)
            core._leases.pop((env, "exclusive"), None)
    await core.claim_env(env, owner=OWNER, purpose="captcha solve loop",
                         ttl_sec=1800, mode="exclusive")
    _, lease = await core._get_exclusive_session(env)
    cache_file.write_text(json.dumps({"env_id": env, "lease_id": lease.lease_id}),
                          encoding="utf-8")
    return core


def token_len(payload):
    return int(((payload.get("response_fields") or {})
                .get("h-captcha-response") or {}).get("length", 0))


def challenge_open(payload):
    return any(
        "frame=challenge" in str((f.get("attributes") or {}).get("src", ""))
        and (f.get("rect_css") or [0, -9999, 0, 0])[1] > -100
        for f in (payload.get("iframes") or [])
    )


async def await_token(core, env, tries=TOKEN_POLL_TRIES, gap=TOKEN_POLL_GAP):
    """Poll for the response token. Never declare defeat without polling."""
    for i in range(tries):
        _, _, p = await core.probe(env)
        tl = token_len(p)
        if tl > 20:
            print(f"TOKEN_FOUND len={tl} after {i * gap:.1f}s", flush=True)
            return tl
        await asyncio.sleep(gap)
    return 0


# --------------------------------------------------------------------------- #
# vision helpers
# --------------------------------------------------------------------------- #

def _to_image(img):
    if isinstance(img, (bytes, bytearray)):
        import io
        with Image.open(io.BytesIO(img)) as im:
            return im.convert("RGB")
    return img.convert("RGB")


def parse_region(text):
    m = re.search(r"REGION_IMAGE_PX: \[(\d+), (\d+), (\d+), (\d+)\]", text or "")
    origin = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
    zm = re.search(r"ZOOM: ([0-9.]+)", text or "")
    return origin, (float(zm.group(1)) if zm else 1.0)


def _font(size):
    for fp in ("C:/Windows/Fonts/arialbd.ttf", "C:/Windows/Fonts/segoeui.ttf"):
        try:
            return ImageFont.truetype(fp, size=size)
        except Exception:
            pass
    return ImageFont.load_default()


def draw_numbered_grid(img, origin, zoom, step=GRID_STEP):
    """Overlay a grid whose lines are indexed rather than labelled with pixels.

    Column indices run along the top edge, row indices down the left edge, both
    starting at 1. Line k sits at image_px origin + k*step, so a point is fully
    described by (col, row) and the loop can convert it back exactly.
    """
    from PIL import ImageDraw

    im = _to_image(img)
    cell = step * zoom  # image_px between two neighbouring lines
    # Pad to a whole number of cells and drop the outermost line, so the first and
    # last line sit exactly one cell from the edge. Without the pad the right and
    # bottom margins are just whatever the crop left over (26px against a 50px
    # left margin on a 487px card), which makes an exactly regular grid look
    # uneven at a glance.
    pw = int(math.ceil(im.width / cell) * cell)
    ph = int(math.ceil(im.height / cell) * cell)
    if (pw, ph) != im.size:
        canvas = Image.new("RGB", (pw, ph), (24, 24, 24))
        canvas.paste(im, (0, 0))
        im = canvas

    d = ImageDraw.Draw(im)
    # Labels sit on the top and left edges, outside the play area, so they can be
    # large and loud without hiding anything the decision side needs to read.
    f = _font(max(22, int(cell * 0.6)))
    w, h = im.size

    n_cols = int(w // cell) - 1
    n_rows = int(h // cell) - 1
    # One box size for every index, so the rail reads as a ruler instead of a row
    # of boxes that widen as the numbers gain a digit.
    box_h = f.size + 8
    box_w = int(d.textlength(str(max(n_cols, n_rows)), font=f)) + 10

    for c in range(1, n_cols + 1):
        px = int(round(c * cell))
        # The line starts below its own label instead of being overdrawn by it, so
        # the label never cuts a hole in the line.
        d.line([(px, box_h), (px, h)], fill=(255, 235, 59), width=1)
        tag = str(c)
        tw = d.textlength(tag, font=f)
        d.rectangle([px - box_w // 2, 0, px + box_w // 2, box_h], fill=(0, 0, 0))
        d.text((px - tw / 2, 1), tag, fill=(255, 240, 0), font=f)

    for r in range(1, n_rows + 1):
        py = int(round(r * cell))
        d.line([(box_w, py), (w, py)], fill=(255, 235, 59), width=1)
        tag = str(r)
        tw = d.textlength(tag, font=f)
        d.rectangle([0, py - box_h // 2, box_w, py + box_h // 2], fill=(0, 0, 0))
        d.text(((box_w - tw) / 2, py - f.size / 2 - 1), tag, fill=(255, 240, 0), font=f)

    return im, {"cols": n_cols, "rows": n_rows, "step": step, "origin": list(origin)}


def resolve_point(pt, grid):
    """Turn {"col": c, "row": r} into image_px, leave explicit x/y alone."""
    if not isinstance(pt, dict):
        return pt
    if "col" in pt or "row" in pt:
        col, row = pt.get("col"), pt.get("row")
        if not isinstance(col, (int, float)) or not isinstance(row, (int, float)):
            raise ValueError(f"col/row must be numeric: {pt!r}")
        if not (1 <= col <= grid["cols"] and 1 <= row <= grid["rows"]):
            raise ValueError(
                f"({col},{row}) outside grid {grid['cols']}x{grid['rows']}")
        return {
            "x": grid["origin"][0] + col * grid["step"],
            "y": grid["origin"][1] + row * grid["step"],
            "coord_space": "image_px",
        }
    return pt


def resolve_actions(actions, grid):
    """Resolve top-level click points and nested drag points through the grid."""
    out = []
    for a in actions:
        a = dict(a)
        if "col" in a or "row" in a:
            a.update(resolve_point(a, grid))
            a.pop("col", None)
            a.pop("row", None)
        for key in ("from", "to"):
            if a.get(key) is not None:
                a[key] = resolve_point(a[key], grid)
        if isinstance(a.get("waypoints"), list):
            a["waypoints"] = [resolve_point(p, grid) for p in a["waypoints"]]
        out.append(a)
    return out


async def confirm_changed(core, env, before_img, before_text, region):
    """True when `region` (image_px x,y,w,h) differs from this round's first frame.

    Returns None when the frame cannot be re-captured, so the caller can fall back
    to whether the challenge is still alive instead of assuming the drag failed.
    """
    try:
        _, after_img, _ = await core.vision(env, iframe_contains="frame=challenge",
                                            zoom=ZOOM, grid_step=0)
    except Exception as e:
        print(f"CONFIRM_VISION_FAILED {str(e)[:120]}", flush=True)
        return None

    b_o, b_z = parse_region(before_text)
    a = _to_image(after_img)
    b = _to_image(before_img)
    if a.size != b.size:
        b = b.resize(a.size)

    x, y, w, h = [int(round(v)) for v in region]
    box = (int((x - b_o[0]) * b_z), int((y - b_o[1]) * b_z),
           int((x - b_o[0] + w) * b_z), int((y - b_o[1] + h) * b_z))
    box = (max(0, box[0]), max(0, box[1]), min(a.width, box[2]), min(a.height, box[3]))
    if box[2] - box[0] < 4 or box[3] - box[1] < 4:
        print("CONFIRM_REGION_TOO_SMALL", flush=True)
        return False

    diff = float(np.abs(np.asarray(a.crop(box)).astype(np.int16)
                        - np.asarray(b.crop(box)).astype(np.int16)).mean())
    print(f"CONFIRM_DIFF {diff:.1f}", flush=True)
    return diff > CONFIRM_THRESHOLD


def validate_answer(ans, frame_w, frame_h):
    """Reject malformed answers before they can burn a challenge attempt."""
    if not isinstance(ans, dict):
        return "answer must be a JSON object"
    actions = ans.get("actions")
    if not isinstance(actions, list) or not actions:
        return "actions must be a non-empty list"
    for a in actions:
        if not isinstance(a, dict) or "type" not in a:
            return f"bad action entry: {a!r}"
        for key in ("from", "to"):
            pt = a.get(key)
            if pt is None:
                continue
            x, y = pt.get("x"), pt.get("y")
            if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
                return f"{key} needs numeric x/y"
            # skip the bounds check when the frame size could not be parsed
            if frame_w and frame_h and not (0 <= x <= frame_w and 0 <= y <= frame_h):
                return f"{key} ({x},{y}) outside frame {frame_w}x{frame_h}"
    then = ans.get("then")
    if then is not None and not isinstance(then, list):
        return "then must be a list"
    return None


def detect_submit_button(img, text):
    """Read the submit button's state from its colour.

    The submit button is grey while it says Skip (nothing accepted yet) and turns
    teal once it says Verify (the page is satisfied and ready to submit). That is
    plain UI state, so the loop reads it rather than leaving it to a visual guess
    -- otherwise it is easy to keep dragging pieces on a page that is already
    done, which throws the challenge away.

    Returns (state, centre_image_px).
    """
    origin, zoom = parse_region(text)
    im = _to_image(img)
    arr = np.asarray(im).astype(np.int16)
    h, w = arr.shape[:2]

    # The control always sits in the bottom-right corner of the card, but its exact
    # offset tracks the card size, so locate it by the one unambiguous cue instead
    # of a hardcoded box: the teal fill it switches to once the page is satisfied.
    # Only the bottom strip is searched, which keeps teal artwork in the puzzle
    # area (pipes, water) out of the decision.
    y0, x0 = int(h * 0.90), int(w * 0.70)
    strip = arr[y0:, x0:]
    if strip.size:
        r, g, b = strip[..., 0], strip[..., 1], strip[..., 2]
        mask = ((g - r > 35) & (b - r > 35) & (g > 80)).astype(np.uint8)
        n, _, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
        if n > 1:
            i = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
            bx, by, bw, bh, area = stats[i]
            # A filled button is a wide, flat rectangle; a stray line or speck of
            # artwork in the same strip is not.
            if (bw >= w * 0.10 and bh >= h * 0.025
                    and area >= w * h * 0.002):
                cx_ipx = int(origin[0] + (x0 + bx + bw / 2) / zoom)
                cy_ipx = int(origin[1] + (y0 + by + bh / 2) / zoom)
                return "verify", (cx_ipx, cy_ipx)

    # Still Skip. The centre is only reported for the payload; the loop never
    # clicks it in this state, because clicking Skip submits an empty answer.
    cx_ipx = int(origin[0] + (w * 0.84) / zoom)
    cy_ipx = int(origin[1] + (h * 0.95) / zoom)
    return "skip", (cx_ipx, cy_ipx)


def write_round(work, round_i, img, text):
    origin, zoom = parse_region(text)
    im, grid = draw_numbered_grid(img, origin, zoom, GRID_STEP)
    out = work / f"round_{round_i}.jpg"
    im.save(out, quality=90)

    fm = re.search(r"FULL_FRAME_IMAGE_PX: (\d+)x(\d+)", text or "")
    frame = [int(fm.group(1)), int(fm.group(2))] if fm else [0, 0]

    btn_state, btn_xy = detect_submit_button(img, text)

    if btn_state == "verify":
        hint = ("The submit button already reads Verify: this page is satisfied. "
                "Do NOT drag anything. Answer with a single click on the button.")
    else:
        hint = ("The submit button still reads Skip: place the piece first, then the "
                "loop will click submit only if the drag actually took effect.")

    payload = {
        "round": round_i,
        "image": str(out),
        "frame_image_px": frame,
        "grid": grid,
        "submit_button": {"state": btn_state, "center_image_px": list(btn_xy) if btn_xy else None},
        "hint": hint,
        "note": "Grid lines are INDEXED, not labelled with pixels. Column numbers run "
                "along the top, row numbers down the left, both starting at 1. "
                "Report a point as {\"col\": N, \"row\": M}; the loop converts it to "
                "image_px for you. Do not do pixel arithmetic.",
        "answer_file": str(work / f"answer_{round_i}.json"),
        "answer_schema": ANSWER_SCHEMA,
    }
    (work / f"round_{round_i}.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload, frame, grid


# --------------------------------------------------------------------------- #
# main loop
# --------------------------------------------------------------------------- #

async def run(env, work, max_rounds, wait_sec):
    cache_file = Path(tempfile.gettempdir()) / f"fp_lease_{env}.json"
    core = await get_core(env, cache_file)
    try:
        await core.act(env, [{"type": "navigate", "url": URL}], observe_after="none")
        await asyncio.sleep(2.5)
        _, _, p = await core.probe(env)
        box = next((f for f in (p.get("iframes") or [])
                    if "frame=checkbox" in str((f.get("attributes") or {}).get("src", ""))),
                   None)
        if not box or not box.get("rect_css"):
            print("NO_CHECKBOX", flush=True)
            return 1
        x, y, _, _ = box["rect_css"]
        await core.act(env, [{"type": "click", "x": x + 29, "y": y + 34,
                              "coord_space": "viewport_css"}], observe_after="none")
        print("CHECKBOX_CLICKED", flush=True)

        opened = False
        for _ in range(20):
            await asyncio.sleep(0.5)
            _, _, p2 = await core.probe(env)
            if token_len(p2) > 20:
                print("PASSED (silent)", flush=True)
                return 0
            if challenge_open(p2):
                opened = True
                break
        if not opened:
            print("NO_CHALLENGE", flush=True)
            return 1

        t0 = time.time()
        await asyncio.sleep(1.0)

        for round_i in range(1, max_rounds + 1):
            # Closure is decided by vision, not by iframe presence: right after a page
            # transition the iframe is briefly invisible, and treating that as
            # "closed" throws away the remaining pages.
            text = img = None
            for attempt in range(4):
                try:
                    text, img, _ = await core.vision(
                        env, iframe_contains="frame=challenge",
                        zoom=ZOOM, grid_step=GRID_STEP)
                    break
                except Exception as e:
                    print(f"VISION_RETRY {attempt} {str(e)[:120]}", flush=True)
                    _, _, pc = await core.probe(env)
                    if token_len(pc) > 20:
                        print("PASSED", flush=True)
                        return 0
                    if not challenge_open(pc):
                        if await await_token(core, env):
                            print("PASSED", flush=True)
                            return 0
                        _, _, pc2 = await core.probe(env)
                        if challenge_open(pc2):
                            await asyncio.sleep(0.5)
                            continue
                        print("CHALLENGE_CLOSED_NO_TOKEN", flush=True)
                        return 1
                    await asyncio.sleep(0.8)
            if img is None:
                print("VISION_GAVE_UP", flush=True)
                return 1

            payload, frame, grid = write_round(work, round_i, img, text)
            print(f"--- ROUND {round_i} (elapsed {int(time.time() - t0)}s) ---", flush=True)
            print(f"IMAGE {payload['image']}", flush=True)
            print(f"FRAME {frame[0]}x{frame[1]}", flush=True)
            print(f"GRID {grid['cols']}x{grid['rows']} step={grid['step']}", flush=True)
            print(f"WAITING_FOR_ANSWER {payload['answer_file']}", flush=True)

            ans_file = work / f"answer_{round_i}.json"
            if ans_file.exists():
                ans_file.unlink()
            deadline = time.time() + wait_sec
            ans = None
            while time.time() < deadline:
                if ans_file.exists():
                    try:
                        ans = json.loads(ans_file.read_text(encoding="utf-8"))
                        break
                    except Exception:
                        pass
                await asyncio.sleep(0.3)
            if ans is None:
                print("NO_ANSWER_TIMEOUT", flush=True)
                return 1

            # Convert grid indices to image_px FIRST, then validate: the validator
            # only understands x/y, and col/row answers are converted here.
            try:
                actions = resolve_actions(ans["actions"], grid)
                then = resolve_actions(ans["then"], grid) if ans.get("then") else None
            except ValueError as e:
                print(f"ANSWER_INVALID {e}", flush=True)
                return 1

            resolved = dict(ans)
            resolved["actions"] = actions
            if then is not None:
                resolved["then"] = then
            err = validate_answer(resolved, frame[0], frame[1])
            if err:
                print(f"ANSWER_INVALID {err}", flush=True)
                return 1

            # Two-stage execution: `actions` first, then optionally `then`. With
            # `confirm` set, `then` only fires when the region really changed.
            atext, _, _ = await core.act(env, actions, observe_after="none")
            print(atext, flush=True)
            await asyncio.sleep(float(ans.get("settle_ms", SETTLE_MS)) / 1000.0)

            if then:
                go = True
                if ans.get("confirm"):
                    res = await confirm_changed(core, env, img, text, ans["confirm"])
                    if res is None:
                        _, _, pc = await core.probe(env)
                        go = challenge_open(pc) or token_len(pc) > 20
                        print(f"CONFIRM_UNKNOWN -> {'OK' if go else 'CHALLENGE_GONE'}",
                              flush=True)
                    else:
                        go = res
                        print(f"CONFIRM {ans['confirm']} -> "
                              f"{'OK' if go else 'UNCHANGED'}", flush=True)
                if go:
                    ttext, _, _ = await core.act(env, then, observe_after="none")
                    print(ttext, flush=True)
                    await asyncio.sleep(0.6)
                else:
                    print("SKIPPED_THEN (confirm failed)", flush=True)

            # The submit click may already have finished the challenge and the token
            # lands asynchronously, so check here rather than burning another round.
            _, _, pafter = await core.probe(env)
            if not challenge_open(pafter):
                if await await_token(core, env):
                    print("PASSED", flush=True)
                    return 0
        print("ROUNDS_EXHAUSTED", flush=True)
        return 1
    finally:
        await core.shutdown()
        print("LEASE_RELEASED", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", default=DEFAULT_ENV)
    ap.add_argument("--work-dir",
                    default=str(Path(tempfile.gettempdir()) / "fp_captcha_run"))
    ap.add_argument("--max-rounds", type=int, default=8)
    ap.add_argument("--wait-sec", type=float, default=200.0)
    args = ap.parse_args()

    work = Path(args.work_dir)
    work.mkdir(parents=True, exist_ok=True)
    print(f"WORK_DIR {work}", flush=True)
    raise SystemExit(asyncio.run(run(args.env, work, args.max_rounds, args.wait_sec)))


if __name__ == "__main__":
    main()
