"""Pure-Pillow puzzle detectors for montage={"detect": ...} candidate boxes.

Every detector works on a cropped screenshot region (PIL RGB image) and returns
[(x, y, w, h), ...] boxes in that image's own pixel coordinates plus a few
short HUD notes. No DOM access, no JS injection, no numpy.
"""

from __future__ import annotations

import itertools
import math
from typing import Any

from PIL import Image, ImageChops, ImageFilter

from . import constants as const

PUZZLE_KINDS = ("piles",)


def detect_puzzle(im: Image.Image, kind: str) -> tuple[list[tuple[int, int, int, int]], list[str]]:
    """Dispatch to the requested detector; returns (boxes, notes) in `im` pixel coordinates."""
    kind = str(kind or "").strip().lower()
    if kind == "piles":
        return detect_piles(im)
    raise const.HarnessError("montage.detect must be 'piles'.", "BAD_REQUEST", 400)


def _box(x: float, y: float, w: float, h: float, iw: int, ih: int) -> tuple[int, int, int, int]:
    x1 = max(0, min(iw - 1, int(round(x))))
    y1 = max(0, min(ih - 1, int(round(y))))
    x2 = max(x1 + 1, min(iw, int(round(x + w))))
    y2 = max(y1 + 1, min(ih, int(round(y + h))))
    return (x1, y1, x2 - x1, y2 - y1)


# ---------------------------------------------------------------------------
# piles: "Select the FOUR shapes that match" (7 isometric block piles)
# ---------------------------------------------------------------------------
# Reference scale: block top edge ~30 px, lattice step ~30-40 px at 1250x1175.
_REF_SCALE_DEN = 2425.0    # W+H of the reference crop (1250x1175)
_BG_BLUR_RADIUS = 32.0     # high-pass background radius
_SMOOTH_SIGMA = 4.0        # gaussian sigma for the bright-top score
_BRIGHT_THR = 158          # blob threshold on the smoothed score (128 = background)
_PEAK_THR = 170            # a blob must reach this peak score to count as a block top
_CELL_THR = 148            # cell is occupied if its mean score exceeds this
_MIN_BLOB_AREA = 70        # px^2
_MAX_BLOB_AREA = 2600      # px^2 (larger = page background / title bar)
_PILE_GAP = 24.0           # px, blobs closer than this (bbox gap) join one pile
_MIN_STEP = 18.0           # px, minimum candidate lattice step length
_MAX_STEP = 58.0           # px, maximum candidate lattice step length
_DIR_SLOPE = (0.35, 1.8)   # allowed dy/|dx| for lattice steps
_CELL_INSET = 0.30         # sample at +-inset and +-inset/3 along a and b (avoids the centre)
_UV = (-_CELL_INSET, -_CELL_INSET / 3.0, _CELL_INSET / 3.0, _CELL_INSET)


def _hp_center(ch: Image.Image, rad: float) -> Image.Image:
    """128 + (channel - gaussian_blur(channel)), as 'L' image."""
    blur = ch.filter(ImageFilter.GaussianBlur(rad))
    return ImageChops.subtract(ch, blur, scale=1.0, offset=128)


def _bright_score(im: Image.Image, rad: float = _BG_BLUR_RADIUS) -> Image.Image:
    """L image, 128 + sum_c (c - blur(c)) clipped to 0..255. Block tops >> 128."""
    r, g, b = im.convert("RGB").split()
    rr, gg, bb = _hp_center(r, rad), _hp_center(g, rad), _hp_center(b, rad)
    mean = Image.blend(Image.blend(rr, gg, 0.5), bb, 1.0 / 3.0)  # 128 + mean diff
    return mean.point(lambda v: max(0, min(255, int(round(128 + 3.0 * (v - 128))))))


def _cc_runs(mask_img: Image.Image, ox: int = 0, oy: int = 0) -> list[dict[str, Any]]:
    """8-connected components of a 0/255 'L' mask via run-length union-find."""
    w, h = mask_img.size
    data = mask_img.tobytes()
    runs: list[tuple[int, int, int]] = []
    row_runs: list[list[int]] = []
    for y in range(h):
        row = data[y * w:(y + 1) * w]
        rr: list[int] = []
        x = 0
        while True:
            s = row.find(255, x)
            if s < 0:
                break
            e = row.find(0, s)
            if e < 0:
                e = w
            rr.append(len(runs))
            runs.append((y, s, e - 1))
            x = e
        row_runs.append(rr)
    n = len(runs)
    parent = list(range(n))

    def find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    for y in range(1, h):
        prev, cur = row_runs[y - 1], row_runs[y]
        if not prev or not cur:
            continue
        i = j = 0
        while i < len(prev) and j < len(cur):
            _, ps, pe = runs[prev[i]]
            _, cs, ce = runs[cur[j]]
            if ps <= ce + 1 and cs <= pe + 1:
                ra, rb = find(prev[i]), find(cur[j])
                if ra != rb:
                    parent[max(ra, rb)] = min(ra, rb)
            if pe < ce:
                i += 1
            else:
                j += 1
    comps: dict[int, list[int]] = {}
    for idx in range(n):
        comps.setdefault(find(idx), []).append(idx)
    out = []
    for idxs in comps.values():
        area = 0
        sx = sy = 0.0
        x0 = y0 = 10 ** 9
        x1 = y1 = -1
        for idx in idxs:
            y, s, e = runs[idx]
            ln = e - s + 1
            area += ln
            sx += ln * (s + e) / 2.0
            sy += ln * y
            x0, x1 = min(x0, s), max(x1, e)
            y0, y1 = min(y0, y), max(y1, y)
        out.append({"area": area, "cx": ox + sx / area, "cy": oy + sy / area,
                    "x0": ox + x0, "y0": oy + y0, "x1": ox + x1, "y1": oy + y1})
    out.sort(key=lambda c: -c["area"])
    return out


def _bbox_gap(b1: dict[str, Any], b2: dict[str, Any]) -> float:
    dx = max(0, max(b1["x0"] - b2["x1"], b2["x0"] - b1["x1"]))
    dy = max(0, max(b1["y0"] - b2["y1"], b2["y0"] - b1["y1"]))
    return math.hypot(dx, dy)


def _median(vals: list[float]) -> float | None:
    s = sorted(vals)
    n = len(s)
    if n == 0:
        return None
    if n % 2:
        return s[n // 2]
    return 0.5 * (s[n // 2 - 1] + s[n // 2])


def _estimate_basis(blobs: list[dict[str, Any]], min_step: float, max_step: float, tol: float = 6.0):
    """Candidate lattice steps from blob-centre differences.

    Every pair difference with a valid direction/length is scored by how many other
    blob pairs repeat the same vector. Near-identical vectors are clustered; returns
    two lists (a-family: down-right, b-family: down-left) of (support, (dx, dy))
    sorted by support (desc) and length (asc).
    """

    def family(sign: int):
        cands = []
        for i in range(len(blobs)):
            for j in range(len(blobs)):
                if i == j:
                    continue
                dx = blobs[j]["cx"] - blobs[i]["cx"]
                dy = blobs[j]["cy"] - blobs[i]["cy"]
                d = math.hypot(dx, dy)
                if d < min_step or d > max_step or dy <= 0 or sign * dx <= 0:
                    continue
                slope = dy / abs(dx)
                if _DIR_SLOPE[0] <= slope <= _DIR_SLOPE[1]:
                    cands.append((dx, dy))
        scored = []
        for (vx, vy) in cands:
            sup = 0
            for k in range(len(blobs)):
                for l in range(len(blobs)):
                    if k == l:
                        continue
                    ex = blobs[l]["cx"] - blobs[k]["cx"] - vx
                    ey = blobs[l]["cy"] - blobs[k]["cy"] - vy
                    if ex * ex + ey * ey <= tol * tol:
                        sup += 1
                        break
            scored.append((sup, vx, vy))
        # cluster near-identical vectors (greedy by support)
        scored.sort(key=lambda t: (-t[0], math.hypot(t[1], t[2])))
        clusters: list[dict[str, Any]] = []
        for sup, vx, vy in scored:
            placed = False
            for cl in clusters:
                if abs(cl["vx"] - vx) <= 3.5 and abs(cl["vy"] - vy) <= 3.5:
                    cl["n"] += 1
                    cl["sx"] += vx
                    cl["sy"] += vy
                    cl["sup"] = max(cl["sup"], sup)
                    placed = True
                    break
            if not placed:
                clusters.append({"vx": vx, "vy": vy, "sx": vx, "sy": vy, "n": 1, "sup": sup})
        out = []
        for cl in clusters:
            v = (cl["sx"] / cl["n"], cl["sy"] / cl["n"])
            out.append((cl["sup"], v))
        out.sort(key=lambda t: (-t[0], math.hypot(*t[1])))
        return out

    return family(+1), family(-1)


class _Lattice:
    """Lattice sampling helpers over a flat byte buffer."""

    def __init__(self, smooth: Image.Image):
        self.W, self.H = smooth.size
        self.buf = smooth.tobytes()

    def at(self, x: float, y: float) -> int:
        xi = int(x + 0.5)
        yi = int(y + 0.5)
        if 0 <= xi < self.W and 0 <= yi < self.H:
            return self.buf[yi * self.W + xi]
        return 0

    def cell_mean(self, cx: float, cy: float, a, b) -> float:
        acc = 0
        n = len(_UV) * len(_UV)
        for u in _UV:
            x0 = cx + u * a[0]
            y0 = cy + u * a[1]
            for v in _UV:
                acc += self.at(x0 + v * b[0], y0 + v * b[1])
        return acc / float(n)

    def fit(self, base, a, b, bbox, occ_thr: float = _CELL_THR, ir=range(-6, 7)):
        """Grid-search the lattice origin around `base`; return O, cells, occ, obj."""
        x0, y0, x1, y1 = bbox
        pad = 0.55 * max(math.hypot(*a), math.hypot(*b)) + 4
        # candidate cells relative to base (fixed set, reused for every offset)
        rel = []
        for i in ir:
            for j in ir:
                cx = base[0] + i * a[0] + j * b[0]
                cy = base[1] + i * a[1] + j * b[1]
                if x0 - pad <= cx <= x1 + pad and y0 - pad <= cy <= y1 + pad:
                    rel.append((i, j, cx, cy))

        def objective(du: float, dv: float) -> float:
            s = 0.0
            ox = base[0] + du * a[0] + dv * b[0]
            oy = base[1] + du * a[1] + dv * b[1]
            for _i, _j, cx, cy in rel:
                m = self.cell_mean(cx + ox - base[0], cy + oy - base[1], a, b)
                if m > occ_thr:
                    s += (m - occ_thr) ** 2
            return s

        # coarse search on a 0.2-cell grid, then fine 0.1-cell search around the best
        best = None
        for iu in range(-2, 3):
            for iv in range(-2, 3):
                du, dv = iu * 0.2, iv * 0.2
                s = objective(du, dv)
                if best is None or s > best[0]:
                    best = (s, du, dv)
        _, bdu, bdv = best
        for iu in (-1, 0, 1):
            for iv in (-1, 0, 1):
                du, dv = bdu + iu * 0.1, bdv + iv * 0.1
                s = objective(du, dv)
                if s > best[0]:
                    best = (s, du, dv)
        s, du, dv = best
        ox = base[0] + du * a[0] + dv * b[0]
        oy = base[1] + du * a[1] + dv * b[1]
        cells = {}
        for i, j, cx, cy in rel:
            cells[(i, j)] = self.cell_mean(cx + ox - base[0], cy + oy - base[1], a, b)
        occ = {k for k, m in cells.items() if m > occ_thr}
        return (ox, oy), cells, occ, s


def _main_cluster(occ: set) -> set:
    """Largest 8-connected cluster of lattice cells."""
    main: set = set()
    seen: set = set()
    for c in occ:
        if c in seen:
            continue
        st = [c]
        seen.add(c)
        cl = []
        while st:
            u = st.pop()
            cl.append(u)
            for di in (-1, 0, 1):
                for dj in (-1, 0, 1):
                    v = (u[0] + di, u[1] + dj)
                    if v in occ and v not in seen:
                        seen.add(v)
                        st.append(v)
        if len(cl) > len(main):
            main = set(cl)
    return main


def _solve3(A, b):
    M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for c in range(3):
        p = max(range(c, 3), key=lambda r: abs(M[r][c]))
        if abs(M[p][c]) < 1e-9:
            return None
        M[c], M[p] = M[p], M[c]
        for r in range(3):
            if r != c:
                f = M[r][c] / M[c][c]
                for k in range(c, 4):
                    M[r][k] -= f * M[c][k]
    return [M[i][3] / M[i][i] for i in range(3)]


def _refine_lattice(lat: _Lattice, O, a, b, occ: set, bright_pts, iters: int = 3, inset: float = 0.40):
    """Least-squares refinement of (O, a, b) on per-cell bright-pixel centroids."""
    ox, oy = O
    ax, ay = a
    bx, by = b
    for _ in range(iters):
        det = ax * by - ay * bx
        if abs(det) < 1e-6:
            break
        acc: dict = {}
        for (x, y) in bright_pts:
            dx, dy = x - ox, y - oy
            u = (dx * by - dy * bx) / det
            v = (ax * dy - ay * dx) / det
            i, j = int(round(u)), int(round(v))
            if (i, j) in occ and abs(u - i) <= inset and abs(v - j) <= inset:
                w = max(1, lat.at(x, y) - 140)
                e = acc.setdefault((i, j), [0.0, 0.0, 0.0])
                e[0] += w
                e[1] += w * x
                e[2] += w * y
        rows = [(i, j, e[1] / e[0], e[2] / e[0]) for (i, j), e in acc.items() if e[0] > 0]
        if len(rows) < 3:
            break
        # normal equations for [1, i, j] -> (x, y)
        S = [[0.0] * 3 for _ in range(3)]
        rx = [0.0] * 3
        ry = [0.0] * 3
        for i, j, cx, cy in rows:
            f = (1.0, float(i), float(j))
            for p in range(3):
                rx[p] += f[p] * cx
                ry[p] += f[p] * cy
                for q in range(3):
                    S[p][q] += f[p] * f[q]
        for p in range(3):
            S[p][p] += 1e-6
        solx = _solve3(S, rx)
        soly = _solve3(S, ry)
        if solx is None or soly is None:
            break
        nox, nax, nbx = solx
        noy, nay, nby = soly
        # limit the step so that outliers cannot drag the lattice away
        if (abs(nax - ax) > 3.0 or abs(nay - ay) > 3.0 or abs(nbx - bx) > 3.0 or
                abs(nby - by) > 3.0 or abs(nox - ox) > 6.0 or abs(noy - oy) > 6.0):
            break
        ox, oy, ax, ay, bx, by = nox, noy, nax, nay, nbx, nby
    return (ox, oy), (ax, ay), (bx, by)


def _coverage(lat: _Lattice, O, a, b, cells_set: set, bright_pts, inset: float = 0.45) -> float:
    ax, ay = a
    bx, by = b
    ox, oy = O
    det = ax * by - ay * bx
    if abs(det) < 1e-6 or not cells_set:
        return 0.0
    centers = [(ox + i * ax + j * bx, oy + i * ay + j * by) for i, j in cells_set]
    cov = 0
    for (x, y) in bright_pts:
        for (cx, cy) in centers:
            dx, dy = x - cx, y - cy
            u = (dx * by - dy * bx) / det
            v = (ax * dy - ay * dx) / det
            if -inset <= u <= inset and -inset <= v <= inset:
                cov += 1
                break
    return cov / max(1, len(bright_pts))


def _canon(cells) -> tuple:
    """Canonical form of an occupancy set under the 4 yaw rotations."""
    if not cells:
        return ()

    def norm(cs):
        mi = min(i for i, j in cs)
        mj = min(j for i, j in cs)
        return tuple(sorted((i - mi, j - mj) for i, j in cs))

    best = None
    cur = list(cells)
    for _ in range(4):
        n = norm(cur)
        if best is None or n < best:
            best = n
        cur = [(-j, i) for i, j in cur]
    return best


def _key_str(key) -> str:
    if not key:
        return "-"
    rows: dict = {}
    for i, j in key:
        rows.setdefault(j, []).append(i)
    w = max(i for i, _ in key) + 1
    return "/".join("".join("#" if i in rows[j] else "." for i in range(w)) for j in sorted(rows))


def _piles_pass(im: Image.Image, scale: float):
    W, H = im.size
    score = _bright_score(im, _BG_BLUR_RADIUS * scale)
    smooth = score.filter(ImageFilter.GaussianBlur(_SMOOTH_SIGMA * scale))
    mask = smooth.point(lambda v: 255 if v >= _BRIGHT_THR else 0)
    comps = _cc_runs(mask)
    min_area = _MIN_BLOB_AREA * scale * scale
    max_area = _MAX_BLOB_AREA * scale * scale
    sbuf = smooth.tobytes()
    blobs = []
    for c in comps:
        if not (min_area <= c["area"] <= max_area):
            continue
        # weak blobs (peak barely above the blob threshold) are background clutter
        pk = 0
        for yy in range(c["y0"], c["y1"] + 1):
            row = sbuf[yy * W + c["x0"]:yy * W + c["x1"] + 1]
            m = max(row)
            if m > pk:
                pk = m
        if pk >= _PEAK_THR:
            blobs.append(c)
    # group blobs into piles
    n = len(blobs)
    parent = list(range(n))

    def find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    gap = _PILE_GAP * scale
    for i in range(n):
        for j in range(i + 1, n):
            if _bbox_gap(blobs[i], blobs[j]) <= gap:
                ra, rb = find(i), find(j)
                if ra != rb:
                    parent[max(ra, rb)] = min(ra, rb)
    groups: dict = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(blobs[i])

    lat = _Lattice(smooth)
    # --- phase 1: blob-diff basis for every group ---------------------------
    pre = []
    for g in groups.values():
        if len(g) < 2:
            continue
        tot = sum(bb["area"] for bb in g)
        cx = sum(bb["cx"] * bb["area"] for bb in g) / tot
        cy = sum(bb["cy"] * bb["area"] for bb in g) / tot
        ac, bc = _estimate_basis(g, _MIN_STEP * scale, _MAX_STEP * scale, 6.0 * scale)
        pre.append({"g": g, "cx": cx, "cy": cy, "ac": ac, "bc": bc, "area": tot})

    # --- phase 2: smooth perspective model  a(p), b(p) ~ linear in (cx, cy) --
    model = _fit_basis_model([{"cx": p["cx"], "cy": p["cy"], "a": p["ac"][0][1], "b": p["bc"][0][1]}
                              for p in pre if p["ac"] and p["bc"]])

    def predict(p):
        if not model:
            return None, None
        c0, c1, c2 = model
        x, y = p["cx"], p["cy"]
        a = (c0[0] + c1[0] * x + c2[0] * y, c0[1] + c1[1] * x + c2[1] * y)
        b = (c0[2] + c1[2] * x + c2[2] * y, c0[3] + c1[3] * x + c2[3] * y)
        if not _step_ok(a, scale) or not _step_ok(b, scale):
            return None, None
        return a, b

    # --- phase 3: fit lattice per group, keep best candidate basis ---------
    piles = []
    for p in pre:
        g = p["g"]
        x0 = int(max(0, min(b["x0"] for b in g) - 12 * scale))
        y0 = int(max(0, min(b["y0"] for b in g) - 12 * scale))
        x1 = int(min(W - 1, max(b["x1"] for b in g) + 12 * scale))
        y1 = int(min(H - 1, max(b["y1"] for b in g) + 12 * scale))
        bright_pts = [(x, y) for y in range(y0, y1 + 1) for x in range(x0, x1 + 1)
                      if lat.buf[y * W + x] >= _CELL_THR]
        pa, pb = predict(p)

        def order(cands, pred):
            def key(item):
                sup, v = item
                dp = math.hypot(v[0] - pred[0], v[1] - pred[1]) if pred else 0.0
                return (-sup, dp, math.hypot(*v))
            return [v for sup, v in sorted(cands, key=key)]

        alist = order(p["ac"], pa)[:3]
        blist = order(p["bc"], pb)[:3]
        if pa and pb:
            alist.append(pa)
            blist.append(pb)
        cands = []
        for ia, a in enumerate(alist):
            for ib, b in enumerate(blist):
                cands.append((ia + ib, a, b))
        cands.sort(key=lambda t: t[0])
        cands = [(a, b) for _, a, b in cands]
        bestp = None
        for ci, (a, b) in enumerate(cands):
            O, cells, occ, obj = lat.fit((g[0]["cx"], g[0]["cy"]), a, b, (x0, y0, x1, y1))
            main = _main_cluster(occ)
            cov = _coverage(lat, O, a, b, main, bright_pts)
            purity = (sum(cells[k] for k in main) / len(main)) if main else 0.0
            q = (1 if len(main) >= 3 else 0, cov, -len(main), purity)
            if len(main) >= 3:
                # try the least-squares refined lattice; keep it only if it scores better
                O2, a2, b2 = _refine_lattice(lat, O, a, b, main, bright_pts)
                if a2 != a or b2 != b:
                    O3, cells3, occ3, obj3 = lat.fit(O2, a2, b2, (x0, y0, x1, y1))
                    main3 = _main_cluster(occ3)
                    cov3 = _coverage(lat, O3, a2, b2, main3, bright_pts)
                    pur3 = (sum(cells3[k] for k in main3) / len(main3)) if main3 else 0.0
                    q3 = (1 if len(main3) >= 3 else 0, cov3, -len(main3), pur3)
                    if q3 > q:
                        O, cells, occ, main, cov, purity, q = O3, cells3, occ3, main3, cov3, pur3, q3
                        a, b = a2, b2
            cand = {"cx": p["cx"], "cy": p["cy"], "w": x1 - x0 + 1, "h": y1 - y0 + 1,
                    "nblobs": len(g), "a": a, "b": b, "O": O, "cells": cells,
                    "occ": main, "blocks": len(main), "key": _canon(main),
                    "cov": cov, "purity": purity, "area": p["area"], "q": q}
            if bestp is None or q > bestp["q"]:
                bestp = cand
            if cov >= 0.90 and len(main) >= 3:
                break
            if ci >= 4:
                break
        if bestp is not None:
            piles.append(bestp)
    valid = [p for p in piles if p["blocks"] >= 3 and p["cov"] >= 0.7]
    valid.sort(key=lambda p: -p["area"])
    valid = valid[:7]
    valid.sort(key=lambda p: (round(p["cy"] / (60.0 * scale)), p["cx"]))
    return valid


def _step_ok(v, scale: float) -> bool:
    d = math.hypot(v[0], v[1])
    if d < _MIN_STEP * scale or d > _MAX_STEP * scale:
        return False
    if v[1] <= 0 or abs(v[0]) < 1e-6:
        return False
    return _DIR_SLOPE[0] <= v[1] / abs(v[0]) <= _DIR_SLOPE[1]


def _fit_basis_model(items):
    """Least-squares linear model [ax, ay, bx, by] = c0 + c1*cx + c2*cy."""
    if len(items) < 4:
        return None
    S = [[0.0] * 3 for _ in range(3)]
    rhs = [[0.0] * 3 for _ in range(4)]
    for p in items:
        f = (1.0, p["cx"], p["cy"])
        vals = (p["a"][0], p["a"][1], p["b"][0], p["b"][1])
        for r in range(3):
            for c in range(3):
                S[r][c] += f[r] * f[c]
            for k in range(4):
                rhs[k][r] += f[r] * vals[k]
    c0, c1, c2 = [], [], []
    for k in range(4):
        sol = _solve3(S, rhs[k])
        if sol is None:
            return None
        c0.append(sol[0])
        c1.append(sol[1])
        c2.append(sol[2])
    return (c0, c1, c2)


def detect_shapes(im: Image.Image, scales=None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Detect the 7 piles of isometric blocks and choose the 4 matching ones.

    Returns (out, piles): out is {"piles": [{"cx","cy","w","h","blocks","key"}...],
    "match": [0-based indices of the 4 matching piles], "confidence": float}; piles
    carries the full per-pile lattice diagnostics.
    """
    im = im.convert("RGB")
    W, H = im.size
    s_guess = max(0.3, min(3.0, (W + H) / _REF_SCALE_DEN))
    if scales is None:
        scales = [s_guess, s_guess * 0.8, s_guess * 1.25, s_guess * 0.64, s_guess * 1.56]
    best = None
    for sc in scales:
        piles = _piles_pass(im, sc)
        good = [p for p in piles if p["cov"] >= 0.8 and p["blocks"] >= 3]
        q = (len(piles), len(good), sum(p["cov"] for p in good), sum(p["purity"] for p in good))
        if best is None or q > best[0]:
            best = (q, sc, piles)
        if len(good) >= 7:
            break
    _q, _sc, piles = best
    by_key: dict = {}
    for idx, p in enumerate(piles):
        by_key.setdefault(p["key"], []).append(idx)
    groups = sorted(by_key.values(), key=lambda v: -len(v))
    match: list[int] = []
    conf = 0.0
    for grp in groups:
        if len(grp) == 4:
            match = grp
            others = [len(g) for g in groups if g is not grp]
            conf = 0.9 if (others and max(others) == 1) else 0.65
            break
    if not match and groups:
        match = groups[0][:4]
        conf = 0.3
    out = {"piles": [{"cx": p["cx"], "cy": p["cy"], "w": p["w"], "h": p["h"],
                      "blocks": p["blocks"], "key": p["key"]} for p in piles],
           "match": match, "confidence": conf}
    return out, piles


def detect_piles(im: Image.Image) -> tuple[list[tuple[int, int, int, int]], list[str]]:
    """Isometric block piles; boxes for every pile, notes name the 4 matching piles."""
    out, _piles = detect_shapes(im)
    iw, ih = im.size
    boxes = []
    for p in out["piles"]:
        boxes.append(_box(p["cx"] - p["w"] / 2.0, p["cy"] - p["h"] / 2.0, p["w"], p["h"], iw, ih))
    if not out["piles"]:
        return [], ["piles: none detected"]
    match = [i + 1 for i in out["match"]]
    note = (f"piles={len(out['piles'])} match: "
            + " ".join(f"#{i}" for i in match)
            + f" conf={out['confidence']:.2f}")
    return boxes, [note]


__all__ = ["PUZZLE_KINDS", "detect_puzzle", "detect_shapes", "detect_piles"]
