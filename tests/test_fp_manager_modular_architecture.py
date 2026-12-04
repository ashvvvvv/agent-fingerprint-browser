#!/usr/bin/env python3
"""Modular architecture, acyclic DAG, static assets, facade reload, and pluggable Chromium engine tests."""

from __future__ import annotations

import ast
import asyncio
import importlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest import mock

import aiohttp
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = REPO_ROOT / "server"
PKG_DIR = SERVER_DIR / "fp_manager_pkg"
TESTS_DIR = REPO_ROOT / "tests"

for _p in (str(SERVER_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def test_modular_submodules_standalone_import_and_acyclic_dag() -> None:
    """Verify every submodule imports standalone without fp_manager and internal imports form a strict DAG."""
    py_files = sorted(p for p in PKG_DIR.glob("*.py"))
    mod_names = [p.stem for p in py_files if p.stem != "__init__"]
    assert len(mod_names) >= 12

    # 1) Fresh subprocess importing each submodule directly without importing fp_manager facade
    probe_script = (
        "import importlib, sys\n"
        f"sys.path.insert(0, {str(SERVER_DIR)!r})\n"
        f"for name in {mod_names!r}:\n"
        "    mod = importlib.import_module(f'fp_manager_pkg.{name}')\n"
        "    assert mod is not None\n"
        "assert 'fp_manager' not in sys.modules\n"
        "print('STANDALONE_DAG_IMPORTS_OK')\n"
    )
    proc = subprocess.run([sys.executable, "-c", probe_script], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, f"Standalone import failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
    assert "STANDALONE_DAG_IMPORTS_OK" in proc.stdout

    # 2) AST acyclic dependency graph (both relative & absolute intra-package) & stdlib-only check
    edges: dict[str, set[str]] = {name: set() for name in mod_names}
    stdlib_names = set(sys.stdlib_module_names)
    for path in py_files:
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(path))
        cur_name = path.stem
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level == 1:
                    if node.module:
                        target = node.module.split(".", 1)[0]
                        if target in edges and cur_name != "__init__":
                            edges[cur_name].add(target)
                    else:
                        for alias in node.names:
                            if alias.name in edges and cur_name != "__init__":
                                edges[cur_name].add(alias.name)
                elif node.level == 0 and node.module:
                    top = node.module.split(".", 1)[0]
                    assert top in stdlib_names or top == "fp_manager_pkg", (
                        f"Non-stdlib import {top!r} in {path.name}"
                    )
                    if top == "fp_manager_pkg" and cur_name != "__init__":
                        parts = node.module.split(".")
                        if len(parts) >= 2 and parts[1] in edges:
                            edges[cur_name].add(parts[1])
                        for alias in node.names:
                            if alias.name in edges:
                                edges[cur_name].add(alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    assert top in stdlib_names or top == "fp_manager_pkg", (
                        f"Non-stdlib import {top!r} in {path.name}"
                    )
                    if top == "fp_manager_pkg" and cur_name != "__init__":
                        parts = alias.name.split(".")
                        if len(parts) >= 2 and parts[1] in edges:
                            edges[cur_name].add(parts[1])

    # Topological cycle detection (DFS)
    visiting: set[str] = set()
    visited: set[str] = set()

    def _dfs(u: str) -> None:
        visiting.add(u)
        for v in edges[u]:
            assert v not in visiting, f"Circular import detected in fp_manager_pkg: {u} -> {v}"
            if v not in visited:
                _dfs(v)
        visiting.remove(u)
        visited.add(u)

    for m in mod_names:
        if m not in visited:
            _dfs(m)

    # 3) Verify SUBMODULES covers all modules in valid topological order (deps before dependents)
    import fp_manager_pkg

    sub_names = [m.__name__.rsplit(".", 1)[-1] for m in fp_manager_pkg.SUBMODULES]
    assert set(sub_names) == set(mod_names)
    pos = {name: i for i, name in enumerate(sub_names)}
    for u, deps in edges.items():
        for dep in deps:
            assert pos[dep] < pos[u], f"SUBMODULES order invalid for reload: {u} depends on {dep}"


def test_file_size_guardrails() -> None:
    """Ensure fp_manager.py remains a thin facade and no submodule grows into another monolith."""
    facade_lines = len((SERVER_DIR / "fp_manager.py").read_text(encoding="utf-8").splitlines())
    assert facade_lines <= 220, f"server/fp_manager.py grew too large: {facade_lines} lines"

    for py_file in sorted(PKG_DIR.glob("*.py")):
        line_cnt = len(py_file.read_text(encoding="utf-8").splitlines())
        assert line_cnt <= 1400, f"{py_file.name} exceeds 1400-line guardrail: {line_cnt} lines"


def test_static_frontend_assets_and_js_syntax() -> None:
    """Verify static frontend assets are cleanly split on disk, syntax-valid, XSS-safe, and assembled properly."""
    static_dir = PKG_DIR / "static"
    for fname in ("console.html", "console.css", "console.js", "fp_check.html", "favicon.svg"):
        fpath = static_dir / fname
        assert fpath.is_file(), f"Missing static asset: {fpath}"
        assert fpath.stat().st_size > 0

    fp_check_txt = (static_dir / "fp_check.html").read_text(encoding="utf-8")
    assert ".innerHTML" not in fp_check_txt

    import fp_manager_pkg.ui_assets as ui_assets

    css_txt = (static_dir / "console.css").read_text(encoding="utf-8")
    js_txt = (static_dir / "console.js").read_text(encoding="utf-8")
    assert css_txt in ui_assets.WEB_UI_HTML
    assert js_txt in ui_assets.WEB_UI_HTML
    assert "__FP_CONSOLE_CSS__" not in ui_assets.WEB_UI_HTML
    assert "__FP_CONSOLE_JS__" not in ui_assets.WEB_UI_HTML

    # Unauthenticated & authenticated render_web_ui substitution + inline JSON XSS escaping
    for rendered in (
        ui_assets.render_web_ui(None, has_safe_next=True),
        ui_assets.render_web_ui(
            {"csrf_token": "tok_123"},
            initial_data={"profiles": [{"id": "env-01", "name": "</script><img src=x>"}]},
        ),
    ):
        for token in (
            "__FP_TITLE__",
            "__FP_LOGIN_STYLE__",
            "__FP_LOGIN_BTN__",
            "__FP_SHELL_STYLE__",
            "__FP_BOOT_JSON__",
        ):
            assert token not in rendered, f"Unreplaced placeholder {token}"

    escaped = ui_assets.safe_inline_json({"x": "</script>&<>\u2028\u2029"})
    assert "</script>" not in escaped
    assert "\\u003c/script\\u003e\\u0026\\u003c\\u003e\\u2028\\u2029" in escaped

    node_bin = shutil.which("node")
    if node_bin:
        proc = subprocess.run([node_bin, "--check", str(static_dir / "console.js")], capture_output=True, text=True, timeout=10)
        assert proc.returncode == 0, f"console.js syntax check failed:\n{proc.stderr}"


def test_pluggable_chromium_engine_adapter_end_to_end() -> None:
    """Verify FingerprintManager delegates prep, flags, drift, WM_CLASS, and registry cleanly to BrowserEngineAdapter."""
    from test_security_and_concurrency import ClusterTestEnv
    from fp_manager_pkg.browser_engine import (
        BrowserEngineAdapter,
        BrowserLaunchSpec,
        get_browser_engine,
        register_browser_engine,
    )

    class StandaloneChromiumKernel(BrowserEngineAdapter):
        engine_id = "standalone-chromium-kernel-test"
        window_wm_classes = (b"custom-chromium-fork", b"chromium-browser")

        def prepare_profile_dir(self, user_data_dir: Path, prof: dict | None = None) -> None:
            super().prepare_profile_dir(user_data_dir, prof)
            if prof is not None:
                (user_data_dir / "fp-kernel.json").write_text(
                    json.dumps({"engine": self.engine_id, "seed": prof["seed"], "kernel_v": 2}),
                    encoding="utf-8",
                )

        def build_fingerprint_args(self, prof_snap: dict) -> list[str]:
            return [
                f"--custom-fp-seed={prof_snap['seed']}",
                f"--custom-fp-os={prof_snap['platform']}",
                f"--lang={prof_snap['lang']}",
            ]

        def build_launch_spec(self, prof_snap: dict, *, relay_port: int | None = None) -> BrowserLaunchSpec:
            spec = super().build_launch_spec(prof_snap, relay_port=relay_port)
            return BrowserLaunchSpec(
                binary=spec.binary,
                args=spec.args,
                env=spec.env,
                eff_dpr=spec.eff_dpr,
                eff_window_size=spec.eff_window_size,
                eff_media_mode=spec.eff_media_mode,
                runtime_metadata={"custom_kernel_rev": prof_snap.get("notes", "")},
            )

        def has_runtime_config_drifted(self, prof: dict, rt: object) -> bool:
            if super().has_runtime_config_drifted(prof, rt):
                return True
            meta = getattr(rt, "runtime_metadata", {}) or {}
            return str(prof.get("notes", "")) != str(meta.get("custom_kernel_rev", ""))

    # 1) Registry + FP_BROWSER_ENGINE selection + unknown engine fail-closed
    custom_adapter = StandaloneChromiumKernel()
    register_browser_engine(custom_adapter)
    with mock.patch.dict(os.environ, {"FP_BROWSER_ENGINE": custom_adapter.engine_id}):
        assert get_browser_engine() is custom_adapter
    with pytest.raises(ValueError):
        get_browser_engine("nonexistent-kernel-id")

    async def _run() -> None:
        async with ClusterTestEnv() as env:
            env.mgr.engine = custom_adapter
            jar = aiohttp.CookieJar(unsafe=True)
            async with aiohttp.ClientSession(cookie_jar=jar) as admin_sess:
                csrf = await env.admin_login(admin_sess)
                async with admin_sess.post(
                    f"{env.mgr_base}/api/profiles",
                    json={
                        "name": "Custom Kernel Test",
                        "seed": 123456789,
                        "platform": "windows",
                        "lang": "en-US",
                        "timezone": "UTC",
                        "notes": "rev-1",
                        "start_now": True,
                    },
                    headers={"X-CSRF-Token": csrf},
                ) as resp:
                    assert resp.status == 201, await resp.text()
                    prof = (await resp.json())["profile"]
                    eid = prof["id"]
                    cdp_port = int(prof["cdp_port"])
                    user_data_dir = Path(prof["user_data_dir"])
                    assert prof["needs_restart"] is False

                inst = env.chromes[cdp_port]
                assert "--custom-fp-seed=123456789" in inst.cmd_args
                assert "--custom-fp-os=windows" in inst.cmd_args
                # Fingerprint args injected BEFORE startup_url ("about:blank")
                assert inst.cmd_args.index("--custom-fp-seed=123456789") < inst.cmd_args.index("about:blank")
                kernel_cfg = json.loads((user_data_dir / "fp-kernel.json").read_text(encoding="utf-8"))
                assert kernel_cfg == {"engine": "standalone-chromium-kernel-test", "seed": 123456789, "kernel_v": 2}

                # Custom has_runtime_config_drifted detects metadata drift
                async with admin_sess.patch(
                    f"{env.mgr_base}/api/profiles/{eid}",
                    json={"notes": "rev-2"},
                    headers={"X-CSRF-Token": csrf},
                ) as r_patch:
                    assert r_patch.status == 200
                    assert (await r_patch.json())["profile"]["needs_restart"] is True

                # wm_classes propagated to X11 handoff bridge & decor state
                decor_state = await env.mgr.serialize_decor_state()
                assert decor_state["wm_classes"] == ["custom-chromium-fork", "chromium-browser"]

                env.fp_manager._x11_sync_handoff_sync.reset_mock()
                await env.mgr._sync_handoff_x11(focus_head=False)
                assert env.fp_manager._x11_sync_handoff_sync.call_args.kwargs["wm_classes"] == (
                    b"custom-chromium-fork",
                    b"chromium-browser",
                )

    asyncio.run(_run())


def test_dockerfile_and_facade_reload_monkeypatch_contract() -> None:
    """Verify Dockerfile copies fp_manager_pkg and facade reload/monkeypatch propagates cleanly."""
    dockerfile_txt = (SERVER_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY fp_manager.py /usr/local/bin/fp_manager.py" in dockerfile_txt
    assert "COPY fp_manager_pkg /usr/local/bin/fp_manager_pkg" in dockerfile_txt

    import fp_manager
    import fp_manager_pkg
    from fp_manager_pkg import config as pkg_cfg, x11_bridge as pkg_x11, auth as pkg_auth

    reloaded = importlib.reload(fp_manager)
    assert reloaded is fp_manager
    assert fp_manager.FingerprintManager is fp_manager_pkg.FingerprintManager
    assert fp_manager.AsyncHTTPServer is fp_manager_pkg.AsyncHTTPServer
    assert fp_manager.UnauthorizedError is fp_manager_pkg.UnauthorizedError

    fake_tok_path = Path("/tmp/custom-internal-test.token")
    with mock.patch.object(fp_manager, "INTERNAL_TOKEN_FILE", fake_tok_path):
        assert pkg_cfg.INTERNAL_TOKEN_FILE == fake_tok_path
        assert pkg_cfg.INTERNAL_TOKEN_PATH == fake_tok_path
        assert fp_manager.INTERNAL_TOKEN_PATH == fake_tok_path

    with mock.patch.object(fp_manager, "_x11_sync_handoff_sync", return_value="patched-ok"):
        assert pkg_x11._x11_sync_handoff_sync(None, [], False) == "patched-ok"

    fake_time = mock.MagicMock()
    fake_time.monotonic.return_value = 9876.5
    with mock.patch.object(fp_manager, "time", fake_time):
        assert pkg_auth.time.monotonic() == 9876.5
