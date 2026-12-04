"""X11 ctypes bridge and xdotool/xprop helpers for window focus, geometry, and handoff sync."""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import subprocess
import time

from . import config as cfg


class _X11ClientMessageData(ctypes.Union):
    _fields_ = [
        ("b", ctypes.c_char * 20),
        ("s", ctypes.c_short * 10),
        ("l", ctypes.c_long * 5),
    ]


class _X11ClientMessageEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("message_type", ctypes.c_ulong),
        ("format", ctypes.c_int),
        ("data", _X11ClientMessageData),
    ]


class _X11Event(ctypes.Union):
    _fields_ = [
        ("type", ctypes.c_int),
        ("xclient", _X11ClientMessageEvent),
        ("pad", ctypes.c_long * 24),
    ]


_X11_ERR_HANDLER_TYPE = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
_X11_IGNORE_ERR = _X11_ERR_HANDLER_TYPE(lambda _dpy, _err: 0)
_X11_HANDLE = None


def _get_x11_lib():
    global _X11_HANDLE
    if _X11_HANDLE is not None:
        return _X11_HANDLE
    lib = ctypes.CDLL("libX11.so.6")
    lib.XSetErrorHandler.argtypes = [_X11_ERR_HANDLER_TYPE]
    lib.XSetErrorHandler.restype = ctypes.c_void_p
    lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
    lib.XOpenDisplay.restype = ctypes.c_void_p
    lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
    lib.XCloseDisplay.restype = ctypes.c_int
    lib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    lib.XDefaultRootWindow.restype = ctypes.c_ulong
    lib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    lib.XInternAtom.restype = ctypes.c_ulong
    lib.XChangeProperty.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong,
        ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
    ]
    lib.XChangeProperty.restype = ctypes.c_int
    lib.XGetWindowProperty.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_long, ctypes.c_long,
        ctypes.c_int, ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    lib.XGetWindowProperty.restype = ctypes.c_int
    lib.XFree.argtypes = [ctypes.c_void_p]
    lib.XFree.restype = ctypes.c_int
    lib.XSendEvent.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_long, ctypes.POINTER(_X11Event)]
    lib.XSendEvent.restype = ctypes.c_int
    lib.XRaiseWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    lib.XRaiseWindow.restype = ctypes.c_int
    lib.XSetInputFocus.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    lib.XSetInputFocus.restype = ctypes.c_int
    lib.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.XSync.restype = ctypes.c_int
    lib.XSetErrorHandler(_X11_IGNORE_ERR)
    _X11_HANDLE = lib
    return lib


def _x11_get_ulongs(lib, dpy, wid: int, atom: int, req_type: int) -> list[int]:
    actual_type = ctypes.c_ulong()
    actual_fmt = ctypes.c_int()
    nitems = ctypes.c_ulong()
    bytes_after = ctypes.c_ulong()
    data = ctypes.c_void_p()
    rc = lib.XGetWindowProperty(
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
        lib.XFree(data)


def _x11_get_bytes(lib, dpy, wid: int, atom: int, req_type: int) -> bytes:
    actual_type = ctypes.c_ulong()
    actual_fmt = ctypes.c_int()
    nitems = ctypes.c_ulong()
    bytes_after = ctypes.c_ulong()
    data = ctypes.c_void_p()
    rc = lib.XGetWindowProperty(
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
        lib.XFree(data)


def _query_x11_screen_size() -> tuple[int, int] | None:
    if os.name == "nt" or not Path("/tmp/.X11-unix").exists():
        return None
    try:
        lib = _get_x11_lib()
        dpy = lib.XOpenDisplay(os.environ.get("DISPLAY", ":99").encode("ascii"))
        if not dpy:
            return None
        try:
            lib.XDefaultScreen.argtypes = [ctypes.c_void_p]
            lib.XDefaultScreen.restype = ctypes.c_int
            lib.XDisplayWidth.argtypes = [ctypes.c_void_p, ctypes.c_int]
            lib.XDisplayWidth.restype = ctypes.c_int
            lib.XDisplayHeight.argtypes = [ctypes.c_void_p, ctypes.c_int]
            lib.XDisplayHeight.restype = ctypes.c_int
            scr = lib.XDefaultScreen(dpy)
            w = int(lib.XDisplayWidth(dpy, scr))
            h = int(lib.XDisplayHeight(dpy, scr))
            if 640 <= w <= 7680 and 480 <= h <= 4320:
                return w, h
        finally:
            lib.XCloseDisplay(dpy)
    except Exception:
        return None
    return None


def _x11_sync_handoff_sync(
    head_eid: str | None,
    profiles_meta: list[dict],
    focus_head: bool,
    *,
    wm_classes: tuple[bytes, ...] | None = None,
) -> bool:
    eff_wm_classes = tuple(c.lower() for c in wm_classes) if wm_classes else (b"chromium-browser", b"chrome")
    lib = _get_x11_lib()
    dpy = lib.XOpenDisplay(os.environ.get("DISPLAY", ":99").encode("ascii"))
    if not dpy:
        return False
    try:
        root = lib.XDefaultRootWindow(dpy)
        atom_client_list = lib.XInternAtom(dpy, b"_NET_CLIENT_LIST", 0)
        atom_active_win = lib.XInternAtom(dpy, b"_NET_ACTIVE_WINDOW", 0)
        atom_wm_pid = lib.XInternAtom(dpy, b"_NET_WM_PID", 0)
        atom_wm_state = lib.XInternAtom(dpy, b"_NET_WM_STATE", 0)
        atom_above = lib.XInternAtom(dpy, b"_NET_WM_STATE_ABOVE", 0)
        atom_fp_head = lib.XInternAtom(dpy, b"_FP_HANDOFF_HEAD", 0)

        XA_ATOM = 4
        XA_CARDINAL = 6
        XA_STRING = 31
        XA_WINDOW = 33
        XA_WM_CLASS = 67
        EWMH_MASK = (1 << 20) | (1 << 19)

        head_marker = (head_eid or "-").encode("utf-8")
        lib.XChangeProperty(dpy, root, atom_fp_head, XA_STRING, 8, 0, head_marker, len(head_marker))

        clients = _x11_get_ulongs(lib, dpy, root, atom_client_list, XA_WINDOW)
        head_wids: list[int] = []
        expected_above: list[tuple[int, bool]] = []

        def _send_above(wid: int, add: bool) -> None:
            ev = _X11Event()
            ev.xclient.type = 33
            ev.xclient.serial = 0
            ev.xclient.send_event = 1
            ev.xclient.display = dpy
            ev.xclient.window = wid
            ev.xclient.message_type = atom_wm_state
            ev.xclient.format = 32
            ev.xclient.data.l[0] = 1 if add else 0
            ev.xclient.data.l[1] = atom_above
            ev.xclient.data.l[2] = 0
            ev.xclient.data.l[3] = 2
            ev.xclient.data.l[4] = 0
            lib.XSendEvent(dpy, root, 0, EWMH_MASK, ctypes.byref(ev))

        def _send_activate(wid: int) -> None:
            ev = _X11Event()
            ev.xclient.type = 33
            ev.xclient.serial = 0
            ev.xclient.send_event = 1
            ev.xclient.display = dpy
            ev.xclient.window = wid
            ev.xclient.message_type = atom_active_win
            ev.xclient.format = 32
            ev.xclient.data.l[0] = 2
            ev.xclient.data.l[1] = 0
            ev.xclient.data.l[2] = 0
            ev.xclient.data.l[3] = 0
            ev.xclient.data.l[4] = 0
            lib.XSendEvent(dpy, root, 0, EWMH_MASK, ctypes.byref(ev))
            lib.XRaiseWindow(dpy, wid)
            lib.XSetInputFocus(dpy, wid, 2, 0)

        for wid in clients:
            wm_class = _x11_get_bytes(lib, dpy, wid, XA_WM_CLASS, 0)
            wm_low = wm_class.lower()
            if b"fp-manager-ui" in wm_class:
                states = _x11_get_ulongs(lib, dpy, wid, atom_wm_state, XA_ATOM)
                if atom_above not in states:
                    _send_above(wid, True)
                continue

            matched_id = None
            for pm in profiles_meta:
                udir = pm.get("user_data_dir") or ""
                if udir and f"({udir})".encode("utf-8") in wm_class:
                    matched_id = pm["id"]
                    break
            if matched_id is None:
                pids = _x11_get_ulongs(lib, dpy, wid, atom_wm_pid, XA_CARDINAL)
                if pids:
                    wpid = pids[0]
                    for pm in profiles_meta:
                        if pm.get("pid") and pm["pid"] == wpid:
                            matched_id = pm["id"]
                            break

            is_browser = (matched_id is not None) or any(cls_tok in wm_low for cls_tok in eff_wm_classes)
            if not is_browser:
                continue

            want_above = bool(head_eid and matched_id == head_eid)
            states = _x11_get_ulongs(lib, dpy, wid, atom_wm_state, XA_ATOM)
            has_above = atom_above in states
            if want_above != has_above:
                _send_above(wid, want_above)
            expected_above.append((wid, want_above))
            if want_above:
                head_wids.append(wid)

        if focus_head and head_wids:
            _send_activate(head_wids[-1])

        lib.XSync(dpy, 0)

        for _ in range(16):
            all_ok = True
            for wid, want in expected_above:
                states = _x11_get_ulongs(lib, dpy, wid, atom_wm_state, XA_ATOM)
                if (atom_above in states) != want:
                    all_ok = False
                    break
            if all_ok and focus_head and head_wids:
                act = _x11_get_ulongs(lib, dpy, root, atom_active_win, XA_WINDOW)
                if not act or act[0] not in head_wids:
                    all_ok = False
            if all_ok:
                break
            time.sleep(0.01)

        return bool(head_wids) if head_eid else True
    finally:
        lib.XCloseDisplay(dpy)


def focus_pid_window_sync(pid: int, eff_retry: float) -> bool:
    """Locate the visible X11 window for a child PID and raise/activate it."""
    deadline = time.monotonic() + max(0.0, eff_retry)
    wids: list[str] = []
    x11_env = cfg._scrubbed_child_env({"DISPLAY": ":99"})
    while True:
        res = subprocess.run(
            ["xdotool", "search", "--onlyvisible", "--pid", str(pid)],
            capture_output=True,
            text=True,
            env=x11_env,
            timeout=3,
        )
        wids = [w.strip() for w in res.stdout.splitlines() if w.strip()]
        if wids or time.monotonic() >= deadline:
            break
        time.sleep(0.15)
    if not wids:
        return False
    target_wid = wids[-1]
    subprocess.run(
        ["xdotool", "windowraise", target_wid],
        capture_output=True,
        env=x11_env,
        timeout=3,
    )
    subprocess.run(
        ["xdotool", "windowactivate", "--sync", target_wid],
        capture_output=True,
        env=x11_env,
        timeout=3,
    )
    return True


def is_panel_window_active_sync() -> bool:
    """Check whether the built-in admin panel window is currently active on X11."""
    try:
        x11_env = cfg._scrubbed_child_env({"DISPLAY": ":99"})
        aw = subprocess.run(
            ["xdotool", "getactivewindow"],
            capture_output=True,
            text=True,
            env=x11_env,
            timeout=2,
        ).stdout.strip()
        if not aw:
            return False
        xp = subprocess.run(
            ["xprop", "-id", aw, "WM_CLASS"],
            capture_output=True,
            text=True,
            env=x11_env,
            timeout=2,
        ).stdout
        return "fp-manager-ui" in xp
    except Exception:
        return False
