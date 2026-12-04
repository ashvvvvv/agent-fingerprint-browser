"""Static frontend asset loader and HTML rendering helpers for the admin console."""

from __future__ import annotations

import json
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent / "static"


def load_static_text(filename: str) -> str:
    return (STATIC_DIR / filename).read_text(encoding="utf-8")


def build_web_ui_html() -> str:
    template = load_static_text("console.html")
    console_css = load_static_text("console.css")
    console_js = load_static_text("console.js")
    return (
        template
        .replace("__FP_CONSOLE_CSS__", console_css, 1)
        .replace("__FP_CONSOLE_JS__", console_js, 1)
    )


CONSOLE_FAVICON_SVG = load_static_text("favicon.svg")
FP_CHECK_HTML = load_static_text("fp_check.html")
WEB_UI_HTML = build_web_ui_html()


def safe_inline_json(obj: object) -> str:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def render_web_ui(
    sess: dict | None,
    initial_data: dict | None = None,
    *,
    has_safe_next: bool = False,
    template_html: str | None = None,
) -> str:
    if sess is not None:
        title = "指纹控制台"
        login_style = "display:none"
        shell_style = "display:flex"
        login_btn = "登录控制台"
        boot_obj: dict = {
            "authenticated": True,
            "csrf_token": str(sess.get("csrf_token") or ""),
        }
        if initial_data is not None:
            boot_obj["initial_data"] = initial_data
    else:
        title = "登录 · 指纹控制台"
        login_style = "display:flex"
        shell_style = "display:none"
        login_btn = "登录并进入远程桌面" if has_safe_next else "登录控制台"
        boot_obj = {"authenticated": False}

    html_tpl = WEB_UI_HTML if template_html is None else template_html
    return (
        html_tpl
        .replace("__FP_TITLE__", title, 1)
        .replace("__FP_LOGIN_STYLE__", login_style, 1)
        .replace("__FP_LOGIN_BTN__", login_btn, 1)
        .replace("__FP_SHELL_STYLE__", shell_style, 1)
        .replace("__FP_BOOT_JSON__", safe_inline_json(boot_obj), 1)
    )
