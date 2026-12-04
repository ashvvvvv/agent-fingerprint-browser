#!/usr/bin/env python3
"""Idempotent patcher for upstream noVNC vnc.html (UTF-8 charset, favicon, UI CSS, modulepreload, SSO JS)."""

from __future__ import annotations

from pathlib import Path
import re
import sys

ASSET_VER = "215"


def patch_vnc_html_text(txt: str, novnc_root: Path | None = None) -> str:
    """Apply idempotent Fingerprint Browser branding, UTF-8 charset, preload, and SSO patches to vnc.html."""
    # 0. Ensure UTF-8 charset is the very first tag inside <head> (websockify serves
    #    text/html without a charset header, and upstream noVNC vnc.html omits
    #    <meta charset="utf-8">, causing Chinese <title> to flash as mojibake).
    txt = re.sub(r'<html\s+lang="en"', '<html lang="zh-CN"', txt, count=1, flags=re.I)
    txt = re.sub(r"[ \t]*<meta\s+charset=[^>]*>\r?\n?", "", txt, flags=re.I)
    txt = re.sub(r"(<head[^>]*>)", '\\1\n    <meta charset="utf-8">', txt, count=1, flags=re.I)

    # 1. Replace default title and theme-color
    txt = re.sub(r"<title>.*?</title>", "<title>指纹桌面</title>", txt, count=1, flags=re.S)
    txt = re.sub(
        r'<meta\s+name="theme-color"[^>]*>',
        '<meta name="theme-color" content="#18181b">',
        txt,
        count=1,
        flags=re.I,
    )

    # 2. Strip legacy noVNC icon links & inject crisp brand SVG favicon
    txt = re.sub(
        r'[ \t]*<link\s+[^>]*href="app/images/icons/novnc[^"]*"[^>]*>\r?\n?',
        "",
        txt,
        flags=re.I,
    )
    txt = re.sub(
        r'[ \t]*<link\s+[^>]*id="fpFavicon"[^>]*>\r?\n?',
        "",
        txt,
        flags=re.I,
    )
    favicon_tag = f'    <link id="fpFavicon" rel="icon" type="image/svg+xml" href="fp-favicon.svg?v={ASSET_VER}">\n'
    txt = txt.replace("<title>指纹桌面</title>", "<title>指纹桌面</title>\n" + favicon_tag.rstrip("\n"), 1)

    # 3. Inject modern UI stylesheet right after input.css
    txt = re.sub(r'[ \t]*<link\s+[^>]*href="fp-ui\.css[^"]*"[^>]*>\r?\n?', "", txt, flags=re.I)
    css_needle = '<link rel="stylesheet" href="app/styles/input.css">'
    css_tag = f'    <link rel="stylesheet" href="fp-ui.css?v={ASSET_VER}">'
    if css_needle in txt:
        txt = txt.replace(css_needle, css_needle + "\n" + css_tag, 1)
    elif "</head>" in txt:
        txt = txt.replace("</head>", css_tag + "\n</head>", 1)

    # 4. Inject idempotent modulepreload hints for core noVNC ES entry modules AFTER title & stylesheets
    txt = re.sub(
        r'[ \t]*<link\s+[^>]*data-fp-preload="1"[^>]*>\r?\n?',
        "",
        txt,
        flags=re.I,
    )
    preload_tags: list[str] = []
    if novnc_root is not None:
        for rel_path in (
            "app/ui.js",
            "app/webutil.js",
            "app/localization.js",
            "core/rfb.js",
            "core/util/logging.js",
        ):
            if (novnc_root / rel_path).is_file():
                preload_tags.append(
                    f'    <link rel="modulepreload" data-fp-preload="1" href="{rel_path}">'
                )
    if preload_tags:
        preload_block = "\n".join(preload_tags)
        if css_tag in txt:
            txt = txt.replace(css_tag, css_tag + "\n" + preload_block, 1)
        elif "</head>" in txt:
            txt = txt.replace("</head>", preload_block + "\n</head>", 1)

    # 5. Inject fp-sso.js module with version cache-buster
    txt = re.sub(r'[ \t]*<script\s+[^>]*src="fp-sso\.js[^"]*"[^>]*></script>\r?\n?', "", txt, flags=re.I)
    js_needle = 'src="app/error-handler.js"></script>'
    js_tag = f'    <script type="module" src="fp-sso.js?v={ASSET_VER}"></script>'
    if js_needle in txt:
        txt = txt.replace(js_needle, js_needle + "\n" + js_tag, 1)
    elif "</head>" in txt:
        txt = txt.replace("</head>", js_tag + "\n</head>", 1)

    return txt


def patch_vnc_html_file(path: Path = Path("/usr/share/novnc/vnc.html")) -> bool:
    if not path.is_file():
        return False
    original = path.read_text(encoding="utf-8")
    patched = patch_vnc_html_text(original, novnc_root=path.parent)
    if patched != original:
        path.write_text(patched, encoding="utf-8")
    return True


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    target = Path(args[0]) if args else Path("/usr/share/novnc/vnc.html")
    patch_vnc_html_file(target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
