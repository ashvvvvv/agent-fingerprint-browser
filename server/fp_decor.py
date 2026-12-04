#!/usr/bin/env python3
"""Lightweight X11 window decorator, EWMH layer locker & focus guard for fingerprint-browser."""

import ctypes
import json
import math
import os
from pathlib import Path
import select
import signal
import sys
import time
import urllib.error
import urllib.request

DISPLAY_NAME = os.environ.get("DISPLAY", ":99").encode("ascii")
MANAGER_API = os.environ.get("FP_MANAGER_API", "http://127.0.0.1:9300/api/internal/decor-state")
INTERNAL_TOKEN_FILE = Path(os.environ.get("FP_INTERNAL_TOKEN_FILE", "/run/fp-internal.token"))
POLL_INTERVAL = 0.4
FETCH_FAILURE_GRACE_SEC = 5.0
BORDER_PX = 3
ROOT_BG_RGB = 0xE2E8F0
_CACHED_INTERNAL_TOKEN = ""


def _resolve_internal_token() -> str:
    global _CACHED_INTERNAL_TOKEN
    env_tok = os.environ.get("MANAGER_INTERNAL_TOKEN", "").strip()
    if env_tok:
        return env_tok
    if _CACHED_INTERNAL_TOKEN:
        return _CACHED_INTERNAL_TOKEN
    try:
        if INTERNAL_TOKEN_FILE.is_file():
            tok = INTERNAL_TOKEN_FILE.read_text(encoding="utf-8").strip()
            if tok:
                _CACHED_INTERNAL_TOKEN = tok
                return tok
    except OSError:
        pass
    return ""

ANY_PROPERTY_TYPE = 0
XA_ATOM = 4
XA_CARDINAL = 6
XA_WINDOW = 33
XA_WM_CLASS = 67

SHAPE_BOUNDING = 0
SHAPE_INPUT = 2
SHAPE_SET = 0
UNSORTED = 0

PROPERTY_NOTIFY = 28
CLIENT_MESSAGE = 33
PROPERTY_CHANGE_MASK = 1 << 22
SUBSTRUCTURE_NOTIFY_MASK = 1 << 19
SUBSTRUCTURE_REDIRECT_MASK = 1 << 20
EWMH_ROOT_EVENT_MASK = SUBSTRUCTURE_REDIRECT_MASK | SUBSTRUCTURE_NOTIFY_MASK

NET_WM_STATE_REMOVE = 0
NET_WM_STATE_ADD = 1
REVERT_TO_PARENT = 2
CURRENT_TIME = 0


class XRectangle(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_short),
        ("y", ctypes.c_short),
        ("width", ctypes.c_ushort),
        ("height", ctypes.c_ushort),
    ]


class XClientMessageData(ctypes.Union):
    _fields_ = [
        ("b", ctypes.c_char * 20),
        ("s", ctypes.c_short * 10),
        ("l", ctypes.c_long * 5),
    ]


class XClientMessageEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("message_type", ctypes.c_ulong),
        ("format", ctypes.c_int),
        ("data", XClientMessageData),
    ]


class XPropertyEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("atom", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("state", ctypes.c_int),
    ]


class XEvent(ctypes.Union):
    _fields_ = [
        ("type", ctypes.c_int),
        ("xclient", XClientMessageEvent),
        ("xproperty", XPropertyEvent),
        ("pad", ctypes.c_long * 24),
    ]


libx11 = ctypes.CDLL("libX11.so.6")
libxext = ctypes.CDLL("libXext.so.6")
libxfixes = ctypes.CDLL("libXfixes.so.3")
libcairo = ctypes.CDLL("libcairo.so.2")
libpango = ctypes.CDLL("libpango-1.0.so.0")
libpangocairo = ctypes.CDLL("libpangocairo-1.0.so.0")
libgobject = ctypes.CDLL("libgobject-2.0.so.0")

XERRORHANDLER = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)


def _ignore_x_error(_dpy, _err):
    return 0


_X_ERR_CB = XERRORHANDLER(_ignore_x_error)

# --- X11 prototypes ---
libx11.XSetErrorHandler.argtypes = [XERRORHANDLER]
libx11.XSetErrorHandler.restype = ctypes.c_void_p
libx11.XOpenDisplay.argtypes = [ctypes.c_char_p]
libx11.XOpenDisplay.restype = ctypes.c_void_p
libx11.XConnectionNumber.argtypes = [ctypes.c_void_p]
libx11.XConnectionNumber.restype = ctypes.c_int
libx11.XDefaultScreen.argtypes = [ctypes.c_void_p]
libx11.XDefaultScreen.restype = ctypes.c_int
libx11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
libx11.XDefaultRootWindow.restype = ctypes.c_ulong
libx11.XDefaultVisual.argtypes = [ctypes.c_void_p, ctypes.c_int]
libx11.XDefaultVisual.restype = ctypes.c_void_p
libx11.XDefaultDepth.argtypes = [ctypes.c_void_p, ctypes.c_int]
libx11.XDefaultDepth.restype = ctypes.c_int
libx11.XSelectInput.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_long]
libx11.XSelectInput.restype = ctypes.c_int
libx11.XPending.argtypes = [ctypes.c_void_p]
libx11.XPending.restype = ctypes.c_int
libx11.XNextEvent.argtypes = [ctypes.c_void_p, ctypes.POINTER(XEvent)]
libx11.XNextEvent.restype = ctypes.c_int
libx11.XSendEvent.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_long, ctypes.POINTER(XEvent)]
libx11.XSendEvent.restype = ctypes.c_int
libx11.XSetInputFocus.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
libx11.XSetInputFocus.restype = ctypes.c_int
libx11.XRaiseWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
libx11.XRaiseWindow.restype = ctypes.c_int
libx11.XSetWindowBackground.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong]
libx11.XSetWindowBackground.restype = ctypes.c_int
libx11.XSetWindowBackgroundPixmap.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong]
libx11.XSetWindowBackgroundPixmap.restype = ctypes.c_int
libx11.XCreatePixmap.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint]
libx11.XCreatePixmap.restype = ctypes.c_ulong
libx11.XFreePixmap.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
libx11.XFreePixmap.restype = ctypes.c_int
libx11.XCreateSimpleWindow.argtypes = [
    ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
    ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.c_ulong, ctypes.c_ulong,
]
libx11.XCreateSimpleWindow.restype = ctypes.c_ulong
libx11.XDestroyWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
libx11.XDestroyWindow.restype = ctypes.c_int
libx11.XMoveResizeWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int, ctypes.c_uint, ctypes.c_uint]
libx11.XMoveResizeWindow.restype = ctypes.c_int
libx11.XMapRaised.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
libx11.XMapRaised.restype = ctypes.c_int
libx11.XClearWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
libx11.XClearWindow.restype = ctypes.c_int
libx11.XFlush.argtypes = [ctypes.c_void_p]
libx11.XFlush.restype = ctypes.c_int
libx11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
libx11.XInternAtom.restype = ctypes.c_ulong
libx11.XGetWindowProperty.argtypes = [
    ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_long, ctypes.c_long,
    ctypes.c_int, ctypes.c_ulong,
    ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int),
    ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
    ctypes.POINTER(ctypes.c_void_p),
]
libx11.XGetWindowProperty.restype = ctypes.c_int
libx11.XFree.argtypes = [ctypes.c_void_p]
libx11.XFree.restype = ctypes.c_int
libx11.XGetGeometry.argtypes = [
    ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
    ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
    ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint),
    ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint),
]
libx11.XGetGeometry.restype = ctypes.c_int

# --- Xext & Xfixes prototypes ---
libxext.XShapeCombineRectangles.argtypes = [
    ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    ctypes.POINTER(XRectangle), ctypes.c_int, ctypes.c_int, ctypes.c_int,
]
libxext.XShapeCombineRectangles.restype = ctypes.c_int
libxfixes.XFixesCreateRegion.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
libxfixes.XFixesCreateRegion.restype = ctypes.c_ulong
libxfixes.XFixesSetWindowShapeRegion.argtypes = [
    ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong,
]
libxfixes.XFixesSetWindowShapeRegion.restype = None
libxfixes.XFixesDestroyRegion.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
libxfixes.XFixesDestroyRegion.restype = None

# --- Cairo & Pango prototypes ---
libcairo.cairo_xlib_surface_create.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
libcairo.cairo_xlib_surface_create.restype = ctypes.c_void_p
libcairo.cairo_surface_flush.argtypes = [ctypes.c_void_p]
libcairo.cairo_surface_destroy.argtypes = [ctypes.c_void_p]
libcairo.cairo_create.argtypes = [ctypes.c_void_p]
libcairo.cairo_create.restype = ctypes.c_void_p
libcairo.cairo_destroy.argtypes = [ctypes.c_void_p]
libcairo.cairo_set_source_rgb.argtypes = [ctypes.c_void_p, ctypes.c_double, ctypes.c_double, ctypes.c_double]
libcairo.cairo_set_line_width.argtypes = [ctypes.c_void_p, ctypes.c_double]
libcairo.cairo_rectangle.argtypes = [ctypes.c_void_p, ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double]
libcairo.cairo_new_sub_path.argtypes = [ctypes.c_void_p]
libcairo.cairo_arc.argtypes = [ctypes.c_void_p, ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double]
libcairo.cairo_close_path.argtypes = [ctypes.c_void_p]
libcairo.cairo_fill.argtypes = [ctypes.c_void_p]
libcairo.cairo_stroke.argtypes = [ctypes.c_void_p]
libcairo.cairo_move_to.argtypes = [ctypes.c_void_p, ctypes.c_double, ctypes.c_double]

libpangocairo.pango_cairo_create_layout.argtypes = [ctypes.c_void_p]
libpangocairo.pango_cairo_create_layout.restype = ctypes.c_void_p
libpangocairo.pango_cairo_show_layout.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
libpango.pango_font_description_from_string.argtypes = [ctypes.c_char_p]
libpango.pango_font_description_from_string.restype = ctypes.c_void_p
libpango.pango_font_description_free.argtypes = [ctypes.c_void_p]
libpango.pango_layout_set_font_description.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
libpango.pango_layout_set_text.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
libpango.pango_layout_get_pixel_size.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)]
libgobject.g_object_unref.argtypes = [ctypes.c_void_p]


def parse_hex_rgb(hex_str: str) -> tuple[float, float, float]:
    s = hex_str.strip().lstrip("#")
    if len(s) != 6:
        s = "2563EB"
    return (int(s[0:2], 16) / 255.0, int(s[2:4], 16) / 255.0, int(s[4:6], 16) / 255.0)


def get_prop_ulongs(dpy, wid: int, atom: int, req_type: int) -> list[int]:
    actual_type = ctypes.c_ulong()
    actual_fmt = ctypes.c_int()
    nitems = ctypes.c_ulong()
    bytes_after = ctypes.c_ulong()
    data = ctypes.c_void_p()
    rc = libx11.XGetWindowProperty(
        dpy, wid, atom, 0, 1024, 0, req_type,
        ctypes.byref(actual_type), ctypes.byref(actual_fmt),
        ctypes.byref(nitems), ctypes.byref(bytes_after), ctypes.byref(data),
    )
    if rc != 0 or not data.value:
        return []
    try:
        if actual_fmt.value == 32 and nitems.value > 0:
            arr = ctypes.cast(data.value, ctypes.POINTER(ctypes.c_ulong))
            return [int(arr[i]) for i in range(nitems.value)]
        return []
    finally:
        libx11.XFree(data)


def get_prop_bytes(dpy, wid: int, atom: int, req_type: int) -> bytes:
    actual_type = ctypes.c_ulong()
    actual_fmt = ctypes.c_int()
    nitems = ctypes.c_ulong()
    bytes_after = ctypes.c_ulong()
    data = ctypes.c_void_p()
    rc = libx11.XGetWindowProperty(
        dpy, wid, atom, 0, 1024, 0, req_type,
        ctypes.byref(actual_type), ctypes.byref(actual_fmt),
        ctypes.byref(nitems), ctypes.byref(bytes_after), ctypes.byref(data),
    )
    if rc != 0 or not data.value:
        return b""
    try:
        if actual_fmt.value == 8 and nitems.value > 0:
            return ctypes.string_at(data.value, nitems.value)
        return b""
    finally:
        libx11.XFree(data)


def send_ewmh_state_above(dpy, root: int, wid: int, add: bool, atom_wm_state: int, atom_wm_state_above: int) -> None:
    ev = XEvent()
    ev.xclient.type = CLIENT_MESSAGE
    ev.xclient.serial = 0
    ev.xclient.send_event = 1
    ev.xclient.display = dpy
    ev.xclient.window = wid
    ev.xclient.message_type = atom_wm_state
    ev.xclient.format = 32
    ev.xclient.data.l[0] = NET_WM_STATE_ADD if add else NET_WM_STATE_REMOVE
    ev.xclient.data.l[1] = atom_wm_state_above
    ev.xclient.data.l[2] = 0
    ev.xclient.data.l[3] = 2
    ev.xclient.data.l[4] = 0
    libx11.XSendEvent(dpy, root, 0, EWMH_ROOT_EVENT_MASK, ctypes.byref(ev))


def send_ewmh_activate_and_focus(dpy, root: int, wid: int, atom_active_window: int) -> None:
    ev = XEvent()
    ev.xclient.type = CLIENT_MESSAGE
    ev.xclient.serial = 0
    ev.xclient.send_event = 1
    ev.xclient.display = dpy
    ev.xclient.window = wid
    ev.xclient.message_type = atom_active_window
    ev.xclient.format = 32
    ev.xclient.data.l[0] = 2
    ev.xclient.data.l[1] = CURRENT_TIME
    ev.xclient.data.l[2] = 0
    ev.xclient.data.l[3] = 0
    ev.xclient.data.l[4] = 0
    libx11.XSendEvent(dpy, root, 0, EWMH_ROOT_EVENT_MASK, ctypes.byref(ev))
    libx11.XRaiseWindow(dpy, wid)
    libx11.XSetInputFocus(dpy, wid, REVERT_TO_PARENT, CURRENT_TIME)


_LAST_WM_CLASSES: tuple[bytes, ...] = (b"chromium-browser", b"chrome")


def fetch_manager_snapshot() -> tuple[list[dict], str | None, bool]:
    global _LAST_WM_CLASSES
    try:
        tok = _resolve_internal_token()
        req = urllib.request.Request(
            MANAGER_API,
            headers={"X-Internal-Token": tok} if tok else {},
        )
        with urllib.request.urlopen(req, timeout=0.8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if not isinstance(data, dict):
                return [], None, False
            profs = data.get("profiles", [])
            if not isinstance(profs, list):
                return [], None, False
            raw_wm_classes = data.get("wm_classes")
            if isinstance(raw_wm_classes, list):
                parsed_wm = tuple(
                    str(c).strip().lower().encode("ascii", "ignore")
                    for c in raw_wm_classes
                    if str(c).strip()
                )
                if parsed_wm:
                    _LAST_WM_CLASSES = parsed_wm
            head_id = data.get("handoff_head_id")
            if not head_id:
                for p in profs:
                    if not isinstance(p, dict):
                        continue
                    h = p.get("handoff") if isinstance(p.get("handoff"), dict) else {}
                    if h.get("state") == "pending":
                        if h.get("is_queue_head") or not head_id:
                            head_id = p.get("id")
                            if h.get("is_queue_head"):
                                break
            return profs, (str(head_id).strip() if head_id else None), True
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            global _CACHED_INTERNAL_TOKEN
            _CACHED_INTERNAL_TOKEN = ""
        return [], None, False
    except Exception:
        return [], None, False


def apply_manager_snapshot(
    current_profiles: list[dict],
    current_head_eid: str | None,
    last_ok_mono: float | None,
    fetched_profiles: list[dict],
    fetched_head_eid: str | None,
    ok: bool,
    now_mono: float,
    grace_sec: float = FETCH_FAILURE_GRACE_SEC,
) -> tuple[list[dict], str | None, float | None]:
    if ok:
        return fetched_profiles, fetched_head_eid, now_mono
    if last_ok_mono is None or (now_mono - last_ok_mono) >= grace_sec:
        return [], None, last_ok_mono
    return current_profiles, current_head_eid, last_ok_mono


HANDOFF_BORDER_HEX = "#DC2626"


def format_badge_parts(prof: dict) -> tuple[str, str, str]:
    color_hex = prof.get("color_hex") or "#2563EB"
    eid = (prof.get("id") or "").strip()
    name = (prof.get("name") or "").strip()
    if len(name) > 14:
        name = name[:13] + "…"
    parts = [eid]
    if name and name.lower() != eid.lower():
        parts.append(name)

    handoff = prof.get("handoff") if isinstance(prof.get("handoff"), dict) else {}
    if handoff.get("state") == "pending":
        r_label = (handoff.get("reason_label") or "人工处理").strip()
        if len(r_label) > 8:
            r_label = r_label[:8]
        return HANDOFF_BORDER_HEX, " · ".join(parts), f"待人工 · {r_label}"

    avail = (prof.get("availability") or "").strip()
    lease = prof.get("lease") if isinstance(prof.get("lease"), dict) else None
    if avail == "leased" and lease:
        owner = (lease.get("owner") or "agent").strip()
        if len(owner) > 10:
            owner = owner[:9] + "…"
        return color_hex, " · ".join(parts), f"AI · {owner}"
    if avail == "verifying":
        return color_hex, " · ".join(parts), "巡检中"
    if avail == "busy_implicit":
        return color_hex, " · ".join(parts), "AI · 直连"

    if prof.get("agent_enabled"):
        parts.append("CDP")
    return color_hex, " · ".join(parts), ""


def _draw_rounded_rect(cr, x: float, y: float, w: float, h: float, rad: float) -> None:
    r = min(rad, w / 2.0, h / 2.0)
    libcairo.cairo_new_sub_path(cr)
    libcairo.cairo_arc(cr, x + w - r, y + r, r, -math.pi / 2.0, 0.0)
    libcairo.cairo_arc(cr, x + w - r, y + h - r, r, 0.0, math.pi / 2.0)
    libcairo.cairo_arc(cr, x + r, y + h - r, r, math.pi / 2.0, math.pi)
    libcairo.cairo_arc(cr, x + r, y + r, r, math.pi, 3.0 * math.pi / 2.0)
    libcairo.cairo_close_path(cr)


def render_overlay(
    dpy, visual, depth: int, child_wid: int, w: int, h: int,
    color_hex: str, main_label: str, ai_label: str,
) -> None:
    r, g, b = parse_hex_rgb(color_hex)
    pm = libx11.XCreatePixmap(dpy, child_wid, w, h, depth)
    if not pm:
        return
    surface = libcairo.cairo_xlib_surface_create(dpy, pm, visual, w, h)
    cr = libcairo.cairo_create(surface)

    layout_main = None
    layout_ai = None
    fd_main = None
    fd_ai = None
    try:
        layout_main = libpangocairo.pango_cairo_create_layout(cr)
        fd_main = libpango.pango_font_description_from_string(b"Noto Sans CJK SC Medium 8.5")
        libpango.pango_layout_set_font_description(layout_main, fd_main)
        libpango.pango_layout_set_text(layout_main, main_label.encode("utf-8"), -1)
        mw = ctypes.c_int()
        mh = ctypes.c_int()
        libpango.pango_layout_get_pixel_size(layout_main, ctypes.byref(mw), ctypes.byref(mh))

        aw = ctypes.c_int(0)
        ah = ctypes.c_int(0)
        chip_w = 0
        chip_h = 15
        gap = 0
        if ai_label:
            layout_ai = libpangocairo.pango_cairo_create_layout(cr)
            fd_ai = libpango.pango_font_description_from_string(b"Noto Sans CJK SC Bold 7.5")
            libpango.pango_layout_set_font_description(layout_ai, fd_ai)
            libpango.pango_layout_set_text(layout_ai, ai_label.encode("utf-8"), -1)
            libpango.pango_layout_get_pixel_size(layout_ai, ctypes.byref(aw), ctypes.byref(ah))
            chip_w = int(aw.value) + 12
            gap = 8

        pad_x = 12
        tag_h = 22
        raw_tag_w = pad_x + int(mw.value) + (gap + chip_w if ai_label else 0) + pad_x
        tag_w = max(78, min(w - 210, raw_tag_w))
        tag_x = max(56, w - 150 - tag_w)
        tag_y = 0

        # 1. Paint crisp 3px outer border around all 4 edges
        libcairo.cairo_set_source_rgb(cr, r, g, b)
        libcairo.cairo_rectangle(cr, 0.0, 0.0, float(w), float(BORDER_PX))
        libcairo.cairo_rectangle(cr, 0.0, float(h - BORDER_PX), float(w), float(BORDER_PX))
        libcairo.cairo_rectangle(cr, 0.0, float(BORDER_PX), float(BORDER_PX), float(max(1, h - 2 * BORDER_PX)))
        libcairo.cairo_rectangle(cr, float(w - BORDER_PX), float(BORDER_PX), float(BORDER_PX), float(max(1, h - 2 * BORDER_PX)))
        libcairo.cairo_fill(cr)

        # 2. Paint top-integrated solid workspace tag
        libcairo.cairo_set_source_rgb(cr, r, g, b)
        libcairo.cairo_rectangle(cr, float(tag_x), float(tag_y), float(tag_w), float(tag_h))
        libcairo.cairo_fill(cr)

        # Crisp white main workspace label
        libcairo.cairo_set_source_rgb(cr, 1.0, 1.0, 1.0)
        tx = float(tag_x + pad_x)
        ty = float(tag_y) + max(1.0, (float(tag_h) - float(mh.value)) / 2.0)
        libcairo.cairo_move_to(cr, tx, ty)
        libpangocairo.pango_cairo_show_layout(cr, layout_main)

        # Smooth anti-aliased inner AI badge when Agent permission is granted
        if ai_label and layout_ai is not None:
            cx = float(tag_x + tag_w - pad_x - chip_w)
            cy = float(tag_y) + (float(tag_h) - float(chip_h)) / 2.0
            _draw_rounded_rect(cr, cx, cy, float(chip_w), float(chip_h), 4.0)
            libcairo.cairo_set_source_rgb(cr, 0.98, 0.99, 1.0)
            libcairo.cairo_fill(cr)

            libcairo.cairo_set_source_rgb(cr, r, g, b)
            atx = cx + (float(chip_w) - float(aw.value)) / 2.0
            aty = cy + max(0.5, (float(chip_h) - float(ah.value)) / 2.0)
            libcairo.cairo_move_to(cr, atx, aty)
            libpangocairo.pango_cairo_show_layout(cr, layout_ai)

        libcairo.cairo_surface_flush(surface)

        # 3. Clip XShape bounding region to exact 3px frame + clean beveled top tag (zero stair-step curves)
        body_h = max(1, tag_h - BORDER_PX - 3)
        rects = [
            XRectangle(0, 0, w, BORDER_PX),
            XRectangle(0, max(0, h - BORDER_PX), w, BORDER_PX),
            XRectangle(0, BORDER_PX, BORDER_PX, max(1, h - 2 * BORDER_PX)),
            XRectangle(max(0, w - BORDER_PX), BORDER_PX, BORDER_PX, max(1, h - 2 * BORDER_PX)),
            XRectangle(tag_x, BORDER_PX, tag_w, body_h),
            XRectangle(tag_x + 1, tag_h - 3, max(1, tag_w - 2), 1),
            XRectangle(tag_x + 2, tag_h - 2, max(1, tag_w - 4), 1),
            XRectangle(tag_x + 3, tag_h - 1, max(1, tag_w - 6), 1),
        ]
        rect_arr = (XRectangle * len(rects))(*rects)
        libxext.XShapeCombineRectangles(
            dpy, child_wid, SHAPE_BOUNDING, 0, 0, rect_arr, len(rects), SHAPE_SET, UNSORTED,
        )
        libx11.XSetWindowBackgroundPixmap(dpy, child_wid, pm)
        libx11.XClearWindow(dpy, child_wid)
        libx11.XMapRaised(dpy, child_wid)
    finally:
        if fd_ai:
            libpango.pango_font_description_free(fd_ai)
        if fd_main:
            libpango.pango_font_description_free(fd_main)
        if layout_ai:
            libgobject.g_object_unref(layout_ai)
        if layout_main:
            libgobject.g_object_unref(layout_main)
        libcairo.cairo_destroy(cr)
        libcairo.cairo_surface_destroy(surface)
        libx11.XFreePixmap(dpy, pm)


class OverlayState:
    def __init__(self, child_wid: int):
        self.child_wid = child_wid
        self.last_sig = None
        self.was_above = False


def match_wid_to_profile(dpy, wid: int, wm_class: bytes, active_profs: list[dict], atom_wm_pid: int) -> dict | None:
    for prof in active_profs:
        udir = prof.get("user_data_dir", "")
        if udir and f"({udir})".encode("utf-8") in wm_class:
            return prof
    pids = get_prop_ulongs(dpy, wid, atom_wm_pid, XA_CARDINAL)
    if pids:
        wpid = pids[0]
        for prof in active_profs:
            if prof.get("pid") == wpid:
                return prof
    return None


def main() -> int:
    running = True

    def _stop(_sig, _frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    libx11.XSetErrorHandler(_X_ERR_CB)
    dpy = None
    for _ in range(20):
        dpy = libx11.XOpenDisplay(DISPLAY_NAME)
        if dpy:
            break
        time.sleep(0.25)
    if not dpy:
        print("[fp-decor] 无法连接 Xorg :99", file=sys.stderr, flush=True)
        return 1

    screen = libx11.XDefaultScreen(dpy)
    root = libx11.XDefaultRootWindow(dpy)
    visual = libx11.XDefaultVisual(dpy, screen)
    depth = libx11.XDefaultDepth(dpy, screen)
    xfd = libx11.XConnectionNumber(dpy)

    libx11.XSetWindowBackground(dpy, root, ROOT_BG_RGB)
    libx11.XClearWindow(dpy, root)

    atom_client_list = libx11.XInternAtom(dpy, b"_NET_CLIENT_LIST", 0)
    atom_client_stacking = libx11.XInternAtom(dpy, b"_NET_CLIENT_LIST_STACKING", 0)
    atom_active_window = libx11.XInternAtom(dpy, b"_NET_ACTIVE_WINDOW", 0)
    atom_wm_pid = libx11.XInternAtom(dpy, b"_NET_WM_PID", 0)
    atom_wm_state = libx11.XInternAtom(dpy, b"_NET_WM_STATE", 0)
    atom_wm_state_above = libx11.XInternAtom(dpy, b"_NET_WM_STATE_ABOVE", 0)
    atom_fp_handoff_head = libx11.XInternAtom(dpy, b"_FP_HANDOFF_HEAD", 0)
    empty_input_reg = libxfixes.XFixesCreateRegion(dpy, None, 0)

    libx11.XSelectInput(dpy, root, PROPERTY_CHANGE_MASK)
    libx11.XFlush(dpy)

    overlays: dict[int, OverlayState] = {}
    profiles: list[dict] = []
    api_head_eid: str | None = None
    last_fetch_mono = 0.0
    last_ok_fetch_mono: float | None = None
    tracked_head_eid: str | None = None
    head_wids: list[int] = []
    last_allowed_wid = 0
    last_allowed_is_panel = False
    refocus_ts: list[float] = []

    def refresh_manager_snapshot() -> bool:
        nonlocal profiles, api_head_eid, last_fetch_mono, last_ok_fetch_mono
        fetched_profs, fetched_head_eid, ok = fetch_manager_snapshot()
        now_m = time.monotonic()
        last_fetch_mono = now_m
        profiles, api_head_eid, last_ok_fetch_mono = apply_manager_snapshot(
            profiles,
            api_head_eid,
            last_ok_fetch_mono,
            fetched_profs,
            fetched_head_eid,
            ok,
            now_m,
        )
        return ok

    def current_effective_head_eid() -> str | None:
        raw = get_prop_bytes(dpy, root, atom_fp_handoff_head, ANY_PROPERTY_TYPE)
        if raw:
            s = raw.decode("utf-8", errors="ignore").strip()
            if s == "-":
                return None
            return s or None
        return api_head_eid

    def guard_handoff_focus(force_refresh_if_needed: bool = False) -> None:
        nonlocal tracked_head_eid, head_wids, last_allowed_wid, last_allowed_is_panel

        head_eid = current_effective_head_eid()
        refreshed = False
        if head_eid != tracked_head_eid:
            tracked_head_eid = head_eid
            last_allowed_wid = 0
            last_allowed_is_panel = False
            if head_eid and force_refresh_if_needed:
                refresh_manager_snapshot()
                refreshed = True
                head_eid = current_effective_head_eid()
                tracked_head_eid = head_eid

        if not head_eid:
            return

        active_profs = [p for p in profiles if p.get("running")]
        head_prof = next((p for p in active_profs if p.get("id") == head_eid), None)
        if head_prof is None and force_refresh_if_needed and not refreshed:
            refresh_manager_snapshot()
            head_eid = current_effective_head_eid()
            tracked_head_eid = head_eid
            if not head_eid:
                return
            active_profs = [p for p in profiles if p.get("running")]
            head_prof = next((p for p in active_profs if p.get("id") == head_eid), None)

        act_list = get_prop_ulongs(dpy, root, atom_active_window, XA_WINDOW)
        act_wid = act_list[0] if act_list else 0

        if act_wid:
            act_wm_class = get_prop_bytes(dpy, act_wid, XA_WM_CLASS, ANY_PROPERTY_TYPE)
            if b"fp-manager-ui" in act_wm_class:
                wm_states = get_prop_ulongs(dpy, act_wid, atom_wm_state, XA_ATOM)
                if atom_wm_state_above not in wm_states:
                    send_ewmh_state_above(dpy, root, act_wid, True, atom_wm_state, atom_wm_state_above)
                    libx11.XFlush(dpy)
                last_allowed_wid = act_wid
                last_allowed_is_panel = True
                return

            if head_prof is not None:
                matched = match_wid_to_profile(dpy, act_wid, act_wm_class, [head_prof], atom_wm_pid)
                if matched is not None:
                    wm_states = get_prop_ulongs(dpy, act_wid, atom_wm_state, XA_ATOM)
                    if atom_wm_state_above not in wm_states:
                        send_ewmh_state_above(dpy, root, act_wid, True, atom_wm_state, atom_wm_state_above)
                        libx11.XFlush(dpy)
                    if act_wid not in head_wids:
                        head_wids.append(act_wid)
                    last_allowed_wid = act_wid
                    last_allowed_is_panel = False
                    return

        clients = get_prop_ulongs(dpy, root, atom_client_list, XA_WINDOW)
        if not clients:
            return

        restore_wid = 0
        if last_allowed_is_panel and last_allowed_wid in clients:
            restore_wid = last_allowed_wid
        else:
            last_allowed_is_panel = False
            live_head_wids: list[int] = []
            if head_prof is not None:
                for cwid in clients:
                    c_wm_class = get_prop_bytes(dpy, cwid, XA_WM_CLASS, ANY_PROPERTY_TYPE)
                    if b"fp-manager-ui" in c_wm_class:
                        continue
                    if match_wid_to_profile(dpy, cwid, c_wm_class, [head_prof], atom_wm_pid) is not None:
                        live_head_wids.append(cwid)
            head_wids = live_head_wids
            if last_allowed_wid in live_head_wids:
                restore_wid = last_allowed_wid
            elif live_head_wids:
                restore_wid = live_head_wids[-1]

        if restore_wid and restore_wid != act_wid:
            now_m = time.monotonic()
            refocus_ts[:] = [t for t in refocus_ts if (now_m - t) < 0.25]
            if len(refocus_ts) < 15:
                wm_states = get_prop_ulongs(dpy, restore_wid, atom_wm_state, XA_ATOM)
                if atom_wm_state_above not in wm_states:
                    send_ewmh_state_above(dpy, root, restore_wid, True, atom_wm_state, atom_wm_state_above)
                send_ewmh_activate_and_focus(dpy, root, restore_wid, atom_active_window)
                libx11.XFlush(dpy)
                refocus_ts.append(now_m)

    ev = XEvent()
    need_full_sync = True
    force_fetch = True

    try:
        while running:
            while libx11.XPending(dpy) > 0:
                libx11.XNextEvent(dpy, ctypes.byref(ev))
                if ev.type == PROPERTY_NOTIFY and ev.xproperty.window == root:
                    patom = ev.xproperty.atom
                    if patom == atom_fp_handoff_head:
                        need_full_sync = True
                        force_fetch = True
                    elif patom == atom_active_window:
                        guard_handoff_focus(force_refresh_if_needed=True)
                    elif patom in (atom_client_list, atom_client_stacking):
                        need_full_sync = True

            now_mono = time.monotonic()
            if (now_mono - last_fetch_mono) >= POLL_INTERVAL:
                need_full_sync = True
                force_fetch = True

            if need_full_sync:
                need_full_sync = False
                if force_fetch:
                    force_fetch = False
                    refresh_manager_snapshot()

                head_eid = current_effective_head_eid()
                if head_eid != tracked_head_eid:
                    tracked_head_eid = head_eid
                    last_allowed_wid = 0
                    last_allowed_is_panel = False

                active_profs = [p for p in profiles if p.get("running")]
                clients = get_prop_ulongs(dpy, root, atom_client_list, XA_WINDOW)
                matched_wids: set[int] = set()
                new_head_wids: list[int] = []
                dirty_x11 = False

                for wid in clients:
                    wm_class = get_prop_bytes(dpy, wid, XA_WM_CLASS, ANY_PROPERTY_TYPE)
                    wm_class_low = wm_class.lower()

                    if b"fp-manager-ui" in wm_class:
                        wm_states = get_prop_ulongs(dpy, wid, atom_wm_state, XA_ATOM)
                        if atom_wm_state_above not in wm_states:
                            send_ewmh_state_above(dpy, root, wid, True, atom_wm_state, atom_wm_state_above)
                            dirty_x11 = True
                        continue

                    matched_prof = match_wid_to_profile(dpy, wid, wm_class, active_profs, atom_wm_pid)
                    is_browser_win = (matched_prof is not None) or any(
                        cls_tok in wm_class_low for cls_tok in _LAST_WM_CLASSES
                    )

                    if is_browser_win:
                        want_above = bool(head_eid and matched_prof is not None and matched_prof.get("id") == head_eid)
                        wm_states = get_prop_ulongs(dpy, wid, atom_wm_state, XA_ATOM)
                        has_above = atom_wm_state_above in wm_states
                        if want_above != has_above:
                            send_ewmh_state_above(dpy, root, wid, want_above, atom_wm_state, atom_wm_state_above)
                            dirty_x11 = True
                        if want_above:
                            new_head_wids.append(wid)

                    if matched_prof is None:
                        continue

                    r_ret = ctypes.c_ulong()
                    x_ret = ctypes.c_int()
                    y_ret = ctypes.c_int()
                    w_ret = ctypes.c_uint()
                    h_ret = ctypes.c_uint()
                    bw_ret = ctypes.c_uint()
                    d_ret = ctypes.c_uint()
                    if not libx11.XGetGeometry(
                        dpy, wid, ctypes.byref(r_ret), ctypes.byref(x_ret), ctypes.byref(y_ret),
                        ctypes.byref(w_ret), ctypes.byref(h_ret), ctypes.byref(bw_ret), ctypes.byref(d_ret),
                    ):
                        continue

                    w, h = int(w_ret.value), int(h_ret.value)
                    if w < 240 or h < 160:
                        continue

                    matched_wids.add(wid)
                    color_hex, main_label, ai_label = format_badge_parts(matched_prof)
                    sig = (w, h, color_hex, main_label, ai_label)

                    entry = overlays.get(wid)
                    if entry is None:
                        child = libx11.XCreateSimpleWindow(dpy, wid, 0, 0, w, h, 0, 0, int(color_hex.lstrip("#"), 16))
                        if not child:
                            continue
                        libxfixes.XFixesSetWindowShapeRegion(dpy, child, SHAPE_INPUT, 0, 0, empty_input_reg)
                        entry = OverlayState(child)
                        overlays[wid] = entry

                    is_head_win = bool(head_eid and matched_prof.get("id") == head_eid)
                    if entry.last_sig != sig:
                        libx11.XMoveResizeWindow(dpy, entry.child_wid, 0, 0, w, h)
                        render_overlay(
                            dpy, visual, int(d_ret.value or depth),
                            entry.child_wid, w, h, color_hex, main_label, ai_label,
                        )
                        entry.last_sig = sig
                        entry.was_above = is_head_win
                        dirty_x11 = True
                    elif entry.was_above != is_head_win:
                        libx11.XRaiseWindow(dpy, entry.child_wid)
                        entry.was_above = is_head_win
                        dirty_x11 = True

                head_wids = new_head_wids
                for gone_wid in list(overlays.keys()):
                    if gone_wid not in matched_wids:
                        gone_entry = overlays.pop(gone_wid, None)
                        if gone_entry is not None:
                            libx11.XDestroyWindow(dpy, gone_entry.child_wid)
                            dirty_x11 = True

                if dirty_x11:
                    libx11.XFlush(dpy)

                guard_handoff_focus(force_refresh_if_needed=False)

            if libx11.XPending(dpy) > 0:
                continue

            wait_sec = max(0.01, POLL_INTERVAL - (time.monotonic() - last_fetch_mono))
            try:
                select.select([xfd], [], [], wait_sec)
            except InterruptedError:
                pass
    finally:
        for entry in overlays.values():
            libx11.XDestroyWindow(dpy, entry.child_wid)
        libxfixes.XFixesDestroyRegion(dpy, empty_input_reg)
        libx11.XFlush(dpy)
    return 0


if __name__ == "__main__":
    sys.exit(main())
