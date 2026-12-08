#!/usr/bin/env python3
"""Modular architecture, acyclic DAGs, static assets, facade reload, and Apostate 155 / pluggable Chromium engine tests."""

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
GATEWAY_DIR = SERVER_DIR / "gateway"
GW_PKG_DIR = GATEWAY_DIR / "gateway_pkg"
MCP_DIR = REPO_ROOT / "mcp"
FPH_PKG_DIR = MCP_DIR / "fp_harness_pkg"
TESTS_DIR = REPO_ROOT / "tests"

for _p in (str(SERVER_DIR), str(GATEWAY_DIR), str(MCP_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _assert_package_acyclic_dag(
    pkg_dir: Path,
    parent_dir: Path,
    pkg_name: str,
    facade_mod_name: str,
    *,
    min_modules: int,
    allowed_external_imports: set[str],
) -> None:
    """Verify standalone submodule imports, strict acyclic intra-package DAG, and topological SUBMODULES order."""
    py_files = sorted(p for p in pkg_dir.glob("*.py"))
    mod_names = [p.stem for p in py_files if p.stem != "__init__"]
    assert len(mod_names) >= min_modules, f"{pkg_name} expected >= {min_modules} modules, got {len(mod_names)}"

    # 1) Fresh subprocess importing each submodule directly without importing the facade module
    probe_script = (
        "import importlib, sys\n"
        f"sys.path.insert(0, {str(parent_dir)!r})\n"
        f"for name in {mod_names!r}:\n"
        f"    mod = importlib.import_module(f'{pkg_name}.{{name}}')\n"
        "    assert mod is not None\n"
        f"assert {facade_mod_name!r} not in sys.modules\n"
        "print('STANDALONE_DAG_IMPORTS_OK')\n"
    )
    proc = subprocess.run([sys.executable, "-c", probe_script], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, f"{pkg_name} standalone import failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
    assert "STANDALONE_DAG_IMPORTS_OK" in proc.stdout

    # 2) AST acyclic dependency graph & allowed external dependency check
    edges: dict[str, set[str]] = {name: set() for name in mod_names}
    stdlib_names = set(sys.stdlib_module_names)
    allowed_tops = stdlib_names | {pkg_name} | allowed_external_imports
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
                    assert top in allowed_tops, f"Unexpected import {top!r} in {pkg_name}/{path.name}"
                    if top == pkg_name and cur_name != "__init__":
                        parts = node.module.split(".")
                        if len(parts) >= 2 and parts[1] in edges:
                            edges[cur_name].add(parts[1])
                        for alias in node.names:
                            if alias.name in edges:
                                edges[cur_name].add(alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    assert top in allowed_tops, f"Unexpected import {top!r} in {pkg_name}/{path.name}"
                    if top == pkg_name and cur_name != "__init__":
                        parts = alias.name.split(".")
                        if len(parts) >= 2 and parts[1] in edges:
                            edges[cur_name].add(parts[1])

    visiting: set[str] = set()
    visited: set[str] = set()

    def _dfs(u: str) -> None:
        visiting.add(u)
        for v in edges[u]:
            assert v not in visiting, f"Circular import detected in {pkg_name}: {u} -> {v}"
            if v not in visited:
                _dfs(v)
        visiting.remove(u)
        visited.add(u)

    for m in mod_names:
        if m not in visited:
            _dfs(m)

    # 3) Verify SUBMODULES covers every submodule in valid topological order (deps before dependents)
    pkg_mod = importlib.import_module(pkg_name)
    sub_names = [m.__name__.rsplit(".", 1)[-1] for m in pkg_mod.SUBMODULES]
    assert set(sub_names) == set(mod_names)
    pos = {name: i for i, name in enumerate(sub_names)}
    for u, deps in edges.items():
        for dep in deps:
            assert pos[dep] < pos[u], f"{pkg_name}.SUBMODULES order invalid for reload: {u} depends on {dep}"


def test_modular_submodules_standalone_import_and_acyclic_dag() -> None:
    """Verify fp_manager_pkg, gateway_pkg, and fp_harness_pkg each import standalone with strict acyclic DAGs."""
    _assert_package_acyclic_dag(
        PKG_DIR,
        SERVER_DIR,
        "fp_manager_pkg",
        "fp_manager",
        min_modules=12,
        allowed_external_imports=set(),
    )
    _assert_package_acyclic_dag(
        GW_PKG_DIR,
        GATEWAY_DIR,
        "gateway_pkg",
        "app",
        min_modules=6,
        allowed_external_imports={"aiohttp", "fp_harness_pkg"},
    )
    _assert_package_acyclic_dag(
        FPH_PKG_DIR,
        MCP_DIR,
        "fp_harness_pkg",
        "fp_harness_core",
        min_modules=9,
        allowed_external_imports={"PIL", "aiohttp", "websockets", "yaml", "numpy", "cv2"},
    )


def test_file_size_guardrails() -> None:
    """Ensure facade files stay thin, entrypoint.sh stays compact, and no submodule regrows into a monolith."""
    for facade_path, max_lines in (
        (SERVER_DIR / "fp_manager.py", 230),
        (GATEWAY_DIR / "app.py", 180),
        (MCP_DIR / "fp_harness_core.py", 160),
        (SERVER_DIR / "entrypoint.sh", 350),
    ):
        cnt = len(facade_path.read_text(encoding="utf-8").splitlines())
        assert cnt <= max_lines, f"{facade_path.relative_to(REPO_ROOT)} grew too large: {cnt} lines (limit {max_lines})"

    for pkg_dir, limit in (
        (PKG_DIR, 1400),
        (GW_PKG_DIR, 600),
        (FPH_PKG_DIR, 1050),
    ):
        for py_file in sorted(pkg_dir.glob("*.py")):
            line_cnt = len(py_file.read_text(encoding="utf-8").splitlines())
            assert line_cnt <= limit, f"{py_file.relative_to(REPO_ROOT)} exceeds {limit}-line guardrail: {line_cnt} lines"


def test_static_frontend_novnc_and_desktop_assets() -> None:
    """Verify static frontend, noVNC, and desktop assets are cleanly split on disk, syntax-valid, and XSS-safe."""
    static_dir = PKG_DIR / "static"
    for fname in ("console.html", "console.css", "console.js", "fp_check.html", "favicon.svg"):
        fpath = static_dir / fname
        assert fpath.is_file(), f"Missing static asset: {fpath}"
        assert fpath.stat().st_size > 0

    novnc_dir = SERVER_DIR / "novnc_assets"
    for fname in ("fp-favicon.svg", "index.html", "defaults.json", "fp-ui.css", "fp-sso.js", "patch_vnc_html.py"):
        fpath = novnc_dir / fname
        assert fpath.is_file(), f"Missing noVNC asset: {fpath}"
        assert fpath.stat().st_size > 0

    desktop_dir = SERVER_DIR / "desktop_assets"
    for fname in ("xrdp_gfx.toml", "xrdp.ini", "openbox_themerc", "openbox_menu.xml", "openbox_rc.xml", "tint2rc"):
        fpath = desktop_dir / fname
        assert fpath.is_file(), f"Missing desktop asset: {fpath}"
        assert fpath.stat().st_size > 0

    fp_check_txt = (static_dir / "fp_check.html").read_text(encoding="utf-8")
    assert ".innerHTML" not in fp_check_txt
    assert "WebGPU 适配器" in fp_check_txt
    assert "toDataURL === toBlob" in fp_check_txt

    import fp_manager_pkg.ui_assets as ui_assets

    css_txt = (static_dir / "console.css").read_text(encoding="utf-8")
    js_txt = (static_dir / "console.js").read_text(encoding="utf-8")
    assert css_txt in ui_assets.WEB_UI_HTML
    assert js_txt in ui_assets.WEB_UI_HTML
    assert "__FP_CONSOLE_CSS__" not in ui_assets.WEB_UI_HTML
    assert "__FP_CONSOLE_JS__" not in ui_assets.WEB_UI_HTML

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
        for js_file in (static_dir / "console.js", novnc_dir / "fp-sso.js"):
            proc = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True, timeout=10)
            assert proc.returncode == 0, f"{js_file.name} syntax check failed:\n{proc.stderr}"


def test_apostate_155_default_engine_and_seed_noise_guarantees() -> None:
    """Verify ApostateChromiumEngine defaults, flags, noise/proxy toggles, seed low-12-bit anti-collision, and decor token isolation."""
    from test_security_and_concurrency import ClusterTestEnv, PROXY_A
    from fp_manager_pkg.browser_engine import (
        AdryfishChromiumEngine,
        ApostateChromiumEngine,
        get_browser_engine,
    )

    assert isinstance(get_browser_engine(), ApostateChromiumEngine)
    assert get_browser_engine("apostate").engine_id == "apostate-chromium"
    assert isinstance(get_browser_engine("adryfish"), AdryfishChromiumEngine)
    assert isinstance(get_browser_engine("adryfish-chromium"), AdryfishChromiumEngine)

    # Single-tag locale stays single tag (authentic Chrome fallback list); multi-tag stays explicit list
    assert ApostateChromiumEngine.build_locale_switch_value("de-DE") == "de-DE"
    assert ApostateChromiumEngine.build_locale_switch_value("zh-CN,en-US") == "zh-CN,en-US"

    async def _run() -> None:
        async with ClusterTestEnv() as env:
            assert env.mgr.engine.engine_id == "apostate-chromium"
            jar = aiohttp.CookieJar(unsafe=True)
            async with aiohttp.ClientSession(cookie_jar=jar) as admin_sess:
                csrf = await env.admin_login(admin_sess)
                hdr = {"X-CSRF-Token": csrf}

                # 1) Direct profile on default Apostate 155 engine
                async with admin_sess.post(
                    f"{env.mgr_base}/api/profiles",
                    json={
                        "name": "Apostate Direct",
                        "platform": "linux",
                        "lang": "en-US",
                        "timezone": "Europe/Madrid",
                        "dpr": 1.25,
                        "window_size": "1440x900",
                        "start_now": True,
                    },
                    headers=hdr,
                ) as resp:
                    assert resp.status == 201, await resp.text()
                    prof = (await resp.json())["profile"]
                    cdp_port = int(prof["cdp_port"])
                    seed_a = int(prof["seed"])

                inst = env.chromes[cdp_port]
                assert f"--fingerprint={seed_a}" in inst.cmd_args
                assert "--fingerprint-platform=linux" in inst.cmd_args
                assert "--fingerprint-locale=en-US" in inst.cmd_args
                assert "--fingerprint-timezone=Europe/Madrid" in inst.cmd_args
                assert "--disable-component-update" in inst.cmd_args
                assert "--fingerprint-noise" not in inst.cmd_args
                assert prof.get("canvas_noise") is False

                # Verify prepare_profile_dir removes stale user_data_dir/WidevineCdm without touching user cookies
                wv_test_dir = Path(prof["user_data_dir"]) / "WidevineCdm"
                wv_test_dir.mkdir(parents=True, exist_ok=True)
                (wv_test_dir / "manifest.json").write_text("{}", encoding="utf-8")
                cookies_marker = Path(prof["user_data_dir"]) / "Default" / "Cookies"
                cookies_marker.parent.mkdir(parents=True, exist_ok=True)
                cookies_marker.write_text("keep", encoding="utf-8")
                env.mgr.engine.prepare_profile_dir(Path(prof["user_data_dir"]), prof)
                assert not wv_test_dir.exists()
                assert cookies_marker.read_text(encoding="utf-8") == "keep"
                assert "--fingerprint-screen-width=1536" in inst.cmd_args
                assert "--fingerprint-screen-height=864" in inst.cmd_args
                assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" in inst.cmd_args
                assert "--fingerprint-webrtc-udp=block" not in inst.cmd_args
                assert not any(a.startswith("--disable-spoofing=") for a in inst.cmd_args)
                assert not any(a.startswith("--fingerprint-brand=") for a in inst.cmd_args)
                assert not any(a.startswith("--fingerprint-memory=") for a in inst.cmd_args)
                assert not any(a.startswith("--lang=") for a in inst.cmd_args)
                assert inst.spawned_env.get("GOOGLE_API_KEY") == "no"
                assert inst.spawned_env.get("GOOGLE_DEFAULT_CLIENT_ID") == "no"
                assert inst.spawned_env.get("GOOGLE_DEFAULT_CLIENT_SECRET") == "no"
                assert "FONTCONFIG_FILE" not in inst.spawned_env

                # 2) Proxied profile adds --fingerprint-webrtc-udp=block and respects FP_APOSTATE_NOISE=true
                with mock.patch.dict(os.environ, {"FP_APOSTATE_NOISE": "true"}):
                    async with admin_sess.post(
                        f"{env.mgr_base}/api/profiles",
                        json={
                            "name": "Apostate Proxied",
                            "platform": "windows",
                            "lang": "zh-CN,en-US",
                            "timezone": "America/New_York",
                            "proxy": PROXY_A,
                            "start_now": True,
                        },
                        headers=hdr,
                    ) as resp_p:
                        assert resp_p.status == 201, await resp_p.text()
                        prof_p = (await resp_p.json())["profile"]
                        cdp_port_p = int(prof_p["cdp_port"])
                        seed_b = int(prof_p["seed"])

                inst_p = env.chromes[cdp_port_p]
                assert "--fingerprint-locale=zh-CN,en-US" in inst_p.cmd_args
                assert "--fingerprint-webrtc-udp=block" in inst_p.cmd_args
                assert "--fingerprint-noise" in inst_p.cmd_args
                assert prof_p.get("canvas_noise") is True
                assert (seed_a & 0xFFF) != (seed_b & 0xFFF)

                # 2b) Per-workspace canvas_noise override beats global FP_APOSTATE_NOISE and triggers drift detection
                async with admin_sess.post(
                    f"{env.mgr_base}/api/profiles",
                    json={
                        "name": "Apostate Noise Opt-In",
                        "platform": "windows",
                        "lang": "en-US",
                        "timezone": "UTC",
                        "canvas_noise": True,
                        "start_now": True,
                    },
                    headers=hdr,
                ) as resp_cn:
                    assert resp_cn.status == 201, await resp_cn.text()
                    prof_cn = (await resp_cn.json())["profile"]
                    eid_cn = prof_cn["id"]
                    port_cn = int(prof_cn["cdp_port"])
                assert prof_cn.get("canvas_noise") is True
                assert "--fingerprint-noise" in env.chromes[port_cn].cmd_args

                # Invalid canvas_noise rejected with 400
                async with admin_sess.patch(
                    f"{env.mgr_base}/api/profiles/{eid_cn}",
                    json={"canvas_noise": "maybe"},
                    headers=hdr,
                ) as resp_bad:
                    assert resp_bad.status == 400

                # Toggle canvas_noise OFF without apply_immediately -> marks needs_restart=True
                async with admin_sess.patch(
                    f"{env.mgr_base}/api/profiles/{eid_cn}",
                    json={"canvas_noise": False},
                    headers=hdr,
                ) as resp_drift:
                    assert resp_drift.status == 200, await resp_drift.text()
                    d_prof = (await resp_drift.json())["profile"]
                    assert d_prof.get("canvas_noise") is False
                    assert d_prof.get("needs_restart") is True

                # Apply immediately with global FP_APOSTATE_NOISE=true -> explicit workspace False still disables --fingerprint-noise
                with mock.patch.dict(os.environ, {"FP_APOSTATE_NOISE": "true"}):
                    async with admin_sess.patch(
                        f"{env.mgr_base}/api/profiles/{eid_cn}",
                        json={"canvas_noise": False, "apply_immediately": True},
                        headers=hdr,
                    ) as resp_apply:
                        assert resp_apply.status == 200, await resp_apply.text()
                        a_prof = (await resp_apply.json())["profile"]
                        assert a_prof.get("canvas_noise") is False
                        assert a_prof.get("needs_restart") is False
                assert "--fingerprint-noise" not in env.chromes[port_cn].cmd_args

                # Verify Web UI static assets include fCanvasNoise toggle
                assert "fCanvasNoise" in (PKG_DIR / "static" / "console.html").read_text(encoding="utf-8")
                assert "canvas_noise" in (PKG_DIR / "static" / "console.js").read_text(encoding="utf-8")

                # 3) Admin serialize_profiles exposes browser_engine and default_canvas_noise=False while /api/health stays minimal
                async with admin_sess.get(f"{env.mgr_base}/api/profiles") as r_list:
                    assert r_list.status == 200
                    list_body = await r_list.json()
                    assert list_body.get("browser_engine") == "apostate-chromium"
                    assert list_body.get("default_canvas_noise") is False
                async with admin_sess.get(f"{env.mgr_base}/api/health") as r_h:
                    h_data = await r_h.json()
                    assert h_data == {"ok": True, "status": "healthy"}

                # 4) Distinct low-12-bit seeds across auto-generated workspaces (neutralizes Apostate Issue #7)
                orig_profiles_len = len(env.mgr.state["profiles"])
                try:
                    low12_set = {int(p["seed"]) & 0xFFF for p in env.mgr.state["profiles"]}
                    for _ in range(12):
                        s_next = env.mgr._generate_distinct_seed()
                        assert (s_next & 0xFFF) not in low12_set
                        low12_set.add(s_next & 0xFFF)
                        env.mgr.state["profiles"].append({"id": f"sim-{len(low12_set)}", "seed": s_next})
                finally:
                    del env.mgr.state["profiles"][orig_profiles_len:]

                # 5) Issue #5: run_decor_loop omits MANAGER_INTERNAL_TOKEN from fp_decor env when INTERNAL_TOKEN_FILE exists
                decor_captured_env: dict[str, str] = {}
                fake_decor = env.tmp_dir / "fake_decor.py"
                fake_decor.write_text("pass\n", encoding="utf-8")
                token_file = Path(env.fp_manager.INTERNAL_TOKEN_FILE)
                token_file.write_text(env.internal_token, encoding="utf-8")

                class _FakeDecorProc:
                    returncode = 0
                    async def wait(self) -> int:
                        env.mgr.shutting_down = True
                        return 0

                async def _fake_exec(*cmd, **kwargs):
                    decor_captured_env.update(kwargs.get("env") or {})
                    return _FakeDecorProc()

                orig_shut = env.mgr.shutting_down
                try:
                    with mock.patch.object(env.fp_manager, "DECOR_BIN", str(fake_decor)), mock.patch(
                        "asyncio.create_subprocess_exec", side_effect=_fake_exec
                    ):
                        await env.mgr.run_decor_loop()
                finally:
                    env.mgr.shutting_down = orig_shut

                assert "MANAGER_INTERNAL_TOKEN" not in decor_captured_env
                assert decor_captured_env.get("FP_INTERNAL_TOKEN_FILE") == str(token_file)

    asyncio.run(_run())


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
                assert inst.cmd_args.index("--custom-fp-seed=123456789") < inst.cmd_args.index("about:blank")
                kernel_cfg = json.loads((user_data_dir / "fp-kernel.json").read_text(encoding="utf-8"))
                assert kernel_cfg == {"engine": "standalone-chromium-kernel-test", "seed": 123456789, "kernel_v": 2}

                async with admin_sess.patch(
                    f"{env.mgr_base}/api/profiles/{eid}",
                    json={"notes": "rev-2"},
                    headers={"X-CSRF-Token": csrf},
                ) as r_patch:
                    assert r_patch.status == 200
                    assert (await r_patch.json())["profile"]["needs_restart"] is True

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
    """Verify Dockerfiles copy modular packages/assets & SHA256 verify Apostate, and all 3 facades propagate reloads & patches."""
    dockerfile_txt = (SERVER_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY fp_manager.py /usr/local/bin/fp_manager.py" in dockerfile_txt
    assert "COPY fp_manager_pkg /usr/local/bin/fp_manager_pkg" in dockerfile_txt
    assert "COPY novnc_assets /opt/fp-assets/novnc" in dockerfile_txt
    assert "COPY desktop_assets /opt/fp-assets/desktop" in dockerfile_txt
    assert "apostate-155.0.8059.31-linux-x64.tar.zst" in dockerfile_txt
    assert "sha256sum -c -" in dockerfile_txt
    assert "rm -rf fp.archive /opt/fp-chromium/WidevineCdm" in dockerfile_txt
    assert "useradd -m -s /bin/sh fpbrowser" in dockerfile_txt
    assert "Xray-linux-64.zip" in dockerfile_txt
    assert "/usr/local/bin/xray version" in dockerfile_txt

    gw_dockerfile_txt = (GATEWAY_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY server/gateway/app.py /app/app.py" in gw_dockerfile_txt
    assert "COPY server/gateway/gateway_pkg /app/gateway_pkg" in gw_dockerfile_txt
    assert "COPY mcp/fp_harness_pkg /app/mcp/fp_harness_pkg" in gw_dockerfile_txt

    # 1) fp_manager facade reload & monkeypatch propagation
    import fp_manager
    import fp_manager_pkg
    from fp_manager_pkg import config as pkg_cfg, x11_bridge as pkg_x11, auth as pkg_auth

    reloaded = importlib.reload(fp_manager)
    assert reloaded is fp_manager
    assert fp_manager.FingerprintManager is fp_manager_pkg.FingerprintManager
    assert fp_manager.ApostateChromiumEngine is fp_manager_pkg.ApostateChromiumEngine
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

    # 2) gateway app facade reload & monkeypatch propagation
    import app as gw_app
    import gateway_pkg
    from gateway_pkg import config as gw_cfg

    assert importlib.reload(gw_app) is gw_app
    assert gw_app.create_app is gateway_pkg.create_app
    with mock.patch.object(gw_app, "INTERNAL_TOKEN_FILE", fake_tok_path):
        assert gw_cfg.INTERNAL_TOKEN_FILE == fake_tok_path

    # 3) fp_harness_core facade reload & monkeypatch propagation
    import fp_harness_core as fph
    import fp_harness_pkg
    from fp_harness_pkg import constants as fph_const

    assert importlib.reload(fph) is fph
    assert fph.BrowserHarnessCore is fp_harness_pkg.BrowserHarnessCore
    with mock.patch.object(fph, "BACKOFF_DELAYS", (0.01, 0.02)):
        assert fph_const.BACKOFF_DELAYS == (0.01, 0.02)


def test_xray_auto_fallback_for_vless_encryption_and_xhttp() -> None:
    """Verify VLESS post-quantum encryption/xhttp auto-routes to Xray-core while keeping sing-box default & cross-engine hot-switch rollback."""
    import socket as _socket
    from test_security_and_concurrency import FakeAsyncProcess
    import fp_manager as fm

    # 1) Standard VLESS+TLS (encryption=none, non-Reality) stays on sing-box
    vless_std = (
        "vless://11111111-2222-3333-4444-555555555555@std.example.test:443"
        "?encryption=none&security=tls&sni=www.example.com&fp=chrome&type=tcp&flow=xtls-rprx-vision"
    )
    p_std = fm.parse_proxy_url(vless_std)
    assert p_std["relay_engine"] == "sing-box"
    assert isinstance(p_std["outbound"], dict)
    eng_std, cfg_std = fm.build_relay_config(20250, vless_std)
    assert eng_std == "sing-box"
    assert cfg_std["inbounds"][0]["listen_port"] == 20250

    # 1b) VLESS+Reality (encryption=none) auto-routes to xray (reference Reality client for X25519MLKEM768/minClientVer)
    # while keeping backward-compatible sing-box outbound dict populated
    vless_reality = (
        "vless://11111111-2222-3333-4444-555555555555@reality.example.test:443"
        "?encryption=none&security=reality&pbk=AbCdEf123456&sid=abcd1234&sni=www.example.com&fp=chrome&type=tcp&flow=xtls-rprx-vision"
    )
    p_real = fm.parse_proxy_url(vless_reality)
    assert p_real["relay_engine"] == "xray"
    assert isinstance(p_real["outbound"], dict)
    assert isinstance(p_real["xray_outbound"], dict)
    eng_real, cfg_real = fm.build_relay_config(20253, vless_reality)
    assert eng_real == "xray"
    assert cfg_real["inbounds"][0]["port"] == 20253
    assert cfg_real["outbounds"][0]["streamSettings"]["security"] == "reality"

    # 2) VLESS with mlkem768x25519plus encryption auto-routes to xray and preserves exact '+' / '=' / spiderX / serverName
    vless_mlkem = (
        "vless://22222222-3333-4444-5555-666666666666@tx-native.example.test:443"
        "?mode=multi&security=reality&encryption=mlkem768x25519plus.native.0rtt.Key+Val=="
        "&type=tcp&flow=xtls-rprx-vision&pbk=PubKey+123=&sid=01ab23cd&sni=dentistry.ucla.edu&spx=%2F&fp=chrome#US-Native-v4"
    )
    p_mlkem = fm.parse_proxy_url(vless_mlkem)
    assert p_mlkem["relay_engine"] == "xray"
    assert p_mlkem["outbound"] is None
    assert fm.mask_proxy_url(vless_mlkem) == "vless://***@tx-native.example.test:443"
    with pytest.raises(ValueError):
        fm.build_singbox_config(20251, vless_mlkem)

    eng_x, cfg_x = fm.build_relay_config(20251, vless_mlkem)
    assert eng_x == "xray"
    assert cfg_x["inbounds"][0] == {
        "tag": "http-in",
        "listen": "127.0.0.1",
        "port": 20251,
        "protocol": "http",
        "settings": {},
    }
    x_out = cfg_x["outbounds"][0]
    assert x_out["protocol"] == "vless"
    vnext = x_out["settings"]["vnext"][0]
    assert vnext["address"] == "tx-native.example.test" and vnext["port"] == 443
    assert vnext["users"][0] == {
        "id": "22222222-3333-4444-5555-666666666666",
        "encryption": "mlkem768x25519plus.native.0rtt.Key+Val==",
        "flow": "xtls-rprx-vision",
    }
    assert x_out["streamSettings"]["network"] == "tcp"
    assert x_out["streamSettings"]["security"] == "reality"
    assert x_out["streamSettings"]["realitySettings"] == {
        "publicKey": "PubKey+123=",
        "shortId": "01ab23cd",
        "fingerprint": "chrome",
        "serverName": "dentistry.ucla.edu",
        "spiderX": "/",
    }

    # 3) VLESS xhttp transport auto-routes to xray and validates extra JSON
    vless_xhttp = (
        "vless://33333333-4444-5555-6666-777777777777@xh.example.test:443"
        "?security=tls&sni=xh.example.test&type=xhttp&path=%2Fxh&mode=auto&extra=%7B%22noGRPCHeader%22%3Atrue%7D"
    )
    eng_xh, cfg_xh = fm.build_relay_config(20252, vless_xhttp)
    assert eng_xh == "xray"
    xh_ss = cfg_xh["outbounds"][0]["streamSettings"]
    assert xh_ss["network"] == "xhttp"
    assert xh_ss["xhttpSettings"] == {"path": "/xh", "mode": "auto", "extra": {"noGRPCHeader": True}}

    with pytest.raises(ValueError):
        fm.parse_proxy_url("vless://33333333-4444-5555-6666-777777777777@xh.example.test:443?type=xhttp&extra=not-json")

    # 4) SingBoxRelay dispatches XRAY_BIN vs SINGBOX_BIN and supports cross-engine hot-switch + rollback
    vless_mlkem_fail = (
        "vless://44444444-5555-6666-7777-888888888888@fail-xray.example.test:443"
        "?security=reality&encryption=mlkem768x25519plus.native.0rtt.BadKey&pbk=Pbk123&sid=1122&sni=example.com"
    )
    socks_std = "socks5://user:pass@sb.example.test:1080"

    async def _run() -> None:
        with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = int(s.getsockname()[1])

        calls: list[tuple[str, list[str]]] = []
        listeners: dict[int, asyncio.AbstractServer] = {}

        async def _fake_exec(program, *args, **kwargs):
            prog_s = str(program)
            str_args = [str(a) for a in args]
            calls.append((prog_s, str_args))
            if prog_s == "/fake/xray":
                if str_args[:2] == ["run", "-test"]:
                    data = json.loads(Path(str_args[3]).read_text(encoding="utf-8"))
                    addr = data["outbounds"][0]["settings"]["vnext"][0]["address"]
                    if "bad-check" in addr:
                        return FakeAsyncProcess(initial_returncode=1, stderr_bytes=b"failed to parse xray config")
                    return FakeAsyncProcess(initial_returncode=0)
                if str_args[:2] == ["run", "-c"]:
                    data = json.loads(Path(str_args[2]).read_text(encoding="utf-8"))
                    addr = data["outbounds"][0]["settings"]["vnext"][0]["address"]
                    lport = int(data["inbounds"][0]["port"])
                    if "fail-xray" in addr:
                        return FakeAsyncProcess(initial_returncode=1, stderr_bytes=b"xray dial failed")
                    srv = await asyncio.start_server(lambda _r, w: w.close(), "127.0.0.1", lport)
                    listeners[lport] = srv
                    async def _stop():
                        listeners.pop(lport, None)
                        srv.close()
                        await srv.wait_closed()
                    return FakeAsyncProcess(on_stop=_stop)
            if prog_s == "/fake/sing-box":
                if str_args[:2] == ["check", "-c"]:
                    return FakeAsyncProcess(initial_returncode=0)
                if str_args[:2] == ["run", "-c"]:
                    data = json.loads(Path(str_args[2]).read_text(encoding="utf-8"))
                    lport = int(data["inbounds"][0]["listen_port"])
                    srv = await asyncio.start_server(lambda _r, w: w.close(), "127.0.0.1", lport)
                    listeners[lport] = srv
                    async def _stop():
                        listeners.pop(lport, None)
                        srv.close()
                        await srv.wait_closed()
                    return FakeAsyncProcess(on_stop=_stop)
            raise AssertionError(f"Unexpected exec: {prog_s} {str_args}")

        with mock.patch.object(fm, "SINGBOX_BIN", "/fake/sing-box"), mock.patch.object(
            fm, "XRAY_BIN", "/fake/xray"
        ), mock.patch("asyncio.create_subprocess_exec", side_effect=_fake_exec):
            # Validation routes to xray run -test -c
            await fm.SingBoxRelay.validate_proxy_config(vless_mlkem)
            assert calls[-1][0] == "/fake/xray" and calls[-1][1][:3] == ["run", "-test", "-c"]

            # Start on sing-box, hot-switch to xray, fail-switch to broken xray -> rolls back to xray, then switch back to sing-box
            relay = fm.SingBoxRelay(port, socks_std)
            try:
                await relay.start()
                assert relay.is_alive() and relay.relay_engine == "sing-box"

                await relay.switch_upstream_with_rollback(vless_mlkem, socks_std)
                assert relay.is_alive() and relay.relay_engine == "xray"
                assert relay.proxy_url == vless_mlkem

                with pytest.raises(ValueError, match="自动回滚"):
                    await relay.switch_upstream_with_rollback(vless_mlkem_fail, vless_mlkem)
                assert relay.is_alive() and relay.relay_engine == "xray"
                assert relay.proxy_url == vless_mlkem

                await relay.switch_upstream_with_rollback(socks_std, vless_mlkem)
                assert relay.is_alive() and relay.relay_engine == "sing-box"
                assert relay.proxy_url == socks_std
            finally:
                await relay.stop()
                for srv in list(listeners.values()):
                    srv.close()

    asyncio.run(_run())


def test_scheme_a_compose_bridge_and_cdp_bind_addr_invariants() -> None:
    """Scheme A Req 4: server/compose.yaml fp-net bridge invariants & FP_CDP_BIND_ADDR default/reload/facade contract."""
    import re
    import yaml

    # 1) Strict structural verification of server/compose.yaml
    compose_path = SERVER_DIR / "compose.yaml"
    compose_raw = compose_path.read_text(encoding="utf-8")
    assert "\r" not in compose_raw, "server/compose.yaml must use pure LF line endings"
    assert "network_mode" not in compose_raw
    assert "service:fp-browser" not in compose_raw

    compose_doc = yaml.safe_load(compose_raw)
    assert isinstance(compose_doc, dict)

    networks = compose_doc.get("networks") or {}
    assert "fp-net" in networks, f"Missing dedicated fp-net network: {networks}"
    assert networks["fp-net"].get("driver") == "bridge"
    assert networks["fp-net"].get("name") == "fp-net"

    services = compose_doc.get("services") or {}
    assert set(services.keys()) == {"fp-browser", "fp-gateway"}
    browser_svc = services["fp-browser"]
    gateway_svc = services["fp-gateway"]

    assert "network_mode" not in browser_svc
    assert "network_mode" not in gateway_svc
    assert "fp-net" in (browser_svc.get("networks") or [])
    assert "fp-net" in (gateway_svc.get("networks") or [])

    browser_ports = [str(p) for p in (browser_svc.get("ports") or [])]
    gateway_ports = [str(p) for p in (gateway_svc.get("ports") or [])]
    assert not any("9224" in p for p in browser_ports), f"9224 must NOT be mapped on fp-browser: {browser_ports}"
    assert any(
        p.startswith("127.0.0.1:") and p.endswith(":9224") for p in gateway_ports
    ), f"Expected 127.0.0.1:...:9224 mapped on fp-gateway, got {gateway_ports}"

    # Verify ports 19201..19299 are NEVER published or exposed anywhere in compose.yaml
    port_num_re = re.compile(r"\b(192[0-9]{2})\b")
    for svc_name, svc_def in services.items():
        for field in ("ports", "expose"):
            for entry in (svc_def.get(field) or []):
                for m in port_num_re.findall(str(entry)):
                    pnum = int(m)
                    assert not (19201 <= pnum <= 19299), (
                        f"CDP port {pnum} must NEVER be published/exposed in {svc_name}.{field}: {entry}"
                    )

    browser_env = browser_svc.get("environment") or {}
    gateway_env = gateway_svc.get("environment") or {}
    assert browser_env.get("FP_CDP_BIND_ADDR") == "${FP_CDP_BIND_ADDR:-0.0.0.0}"
    assert gateway_env.get("MANAGER_BASE") == "http://fp-browser:9300"
    assert gateway_env.get("CDP_UPSTREAM_HOST") == "fp-browser"
    assert gateway_env.get("CDP_UPSTREAM") == "http://fp-browser:19201"

    assert (gateway_svc.get("depends_on") or {}).get("fp-browser", {}).get("condition") == "service_healthy"
    assert browser_svc.get("init") is True
    assert browser_svc.get("stop_grace_period") == "25s"
    assert (browser_svc.get("ulimits") or {}).get("core") == 0
    assert (gateway_svc.get("ulimits") or {}).get("core") == 0
    gw_hc_test = " ".join(str(x) for x in ((gateway_svc.get("healthcheck") or {}).get("test") or []))
    assert "urllib.request.urlopen('http://127.0.0.1:9224/' + os.environ['CDP_TOKEN'] + '/health', timeout=3)" in gw_hc_test

    # 2) FP_CDP_BIND_ADDR normalization, default, reload_from_env(), browser_engine.py, and fp_manager facade sync
    import fp_manager
    from fp_manager_pkg import browser_engine as pkg_engine, config as pkg_cfg

    assert pkg_cfg.normalize_cdp_bind_addr(None) == "127.0.0.1"
    assert pkg_cfg.normalize_cdp_bind_addr("") == "127.0.0.1"
    assert pkg_cfg.normalize_cdp_bind_addr("   \t ") == "127.0.0.1"
    assert pkg_cfg.normalize_cdp_bind_addr(" 0.0.0.0 ") == "0.0.0.0"
    assert pkg_cfg.normalize_cdp_bind_addr("::") == "::"
    assert pkg_cfg.normalize_cdp_bind_addr("[::]") == "::"
    assert pkg_cfg.normalize_cdp_bind_addr("[::1]") == "::1"
    assert pkg_cfg.normalize_cdp_bind_addr("0:0:0:0:0:0:0:1") == "::1"
    assert pkg_cfg.normalize_cdp_bind_addr("[fd00::0002]") == "fd00::2"
    for bad_addr in (
        "0.0.0.0 --no-sandbox",
        "127.0.0.1\nfoo",
        "127.0.0.1\r",
        "-bad-flag",
        "127.0.0.1\x00",
        "not-an-ip!!!",
        "http://0.0.0.0",
        "999.999.999.999",
        "[127.0.0.1]",
        "fe80::1%eth0",
    ):
        with pytest.raises(ValueError):
            pkg_cfg.normalize_cdp_bind_addr(bad_addr)

    # server/Dockerfile EXPOSE must no longer advertise gateway port 9224
    srv_df = (SERVER_DIR / "Dockerfile").read_text(encoding="utf-8")
    expose_lines = [ln.strip() for ln in srv_df.splitlines() if ln.strip().upper().startswith("EXPOSE ")]
    assert expose_lines and all("9224" not in ln for ln in expose_lines), f"Stale 9224 in Dockerfile EXPOSE: {expose_lines}"

    sample_prof = {"cdp_port": 19201, "user_data_dir": "/tmp/fp-test-bind"}
    sample_geom = {"win_rect": (1280, 800, 0, 0)}
    engine = pkg_engine.ApostateChromiumEngine()

    saved_env = os.environ.get("FP_CDP_BIND_ADDR")
    try:
        # Unset -> defaults strictly to 127.0.0.1 across config, facade, and Chromium launch args
        os.environ.pop("FP_CDP_BIND_ADDR", None)
        fp_manager.reload_from_env()
        assert pkg_cfg.FP_CDP_BIND_ADDR == "127.0.0.1"
        assert fp_manager.FP_CDP_BIND_ADDR == "127.0.0.1"
        args_default = engine.build_common_chromium_args(
            sample_prof,
            eff_dpr=1.0,
            eff_media_mode="fake",
            disp_geom=sample_geom,
            relay_port=None,
        )
        assert "--remote-debugging-address=127.0.0.1" in args_default
        assert "--remote-allow-origins=*" not in args_default

        # FP_CDP_BIND_ADDR=0.0.0.0 -> honored via reload_from_env() and synced on fp_manager facade,
        # while Chromium ALWAYS stays on --remote-debugging-address=127.0.0.1 (Apostate 155 ignores it
        # and keeping older Chromium on 127.0.0.1 avoids EADDRINUSE with CdpBridgeForwarder & 127.0.0.2 exposure)
        with mock.patch.dict(os.environ, {"FP_CDP_BIND_ADDR": "0.0.0.0"}, clear=False):
            fp_manager.reload_from_env()
            assert pkg_cfg.FP_CDP_BIND_ADDR == "0.0.0.0"
            assert fp_manager.FP_CDP_BIND_ADDR == "0.0.0.0"
            args_all = engine.build_common_chromium_args(
                sample_prof,
                eff_dpr=1.0,
                eff_media_mode="fake",
                disp_geom=sample_geom,
                relay_port=None,
            )
            assert "--remote-debugging-address=127.0.0.1" in args_all
            assert "--remote-debugging-address=0.0.0.0" not in args_all
            assert "--remote-allow-origins=*" not in args_all

        # Explicit bridge IP also keeps Chromium on 127.0.0.1 and drives CdpBridgeForwarder
        with mock.patch.dict(os.environ, {"FP_CDP_BIND_ADDR": "172.19.0.2"}, clear=False):
            fp_manager.reload_from_env()
            assert pkg_cfg.FP_CDP_BIND_ADDR == "172.19.0.2"
            assert fp_manager.FP_CDP_BIND_ADDR == "172.19.0.2"
            args_ip = engine.build_common_chromium_args(
                sample_prof,
                eff_dpr=1.0,
                eff_media_mode="fake",
                disp_geom=sample_geom,
                relay_port=None,
            )
            assert "--remote-debugging-address=127.0.0.1" in args_ip
            assert "--remote-debugging-address=172.19.0.2" not in args_ip
            assert fp_manager.discover_bridge_bind_ips() == ["172.19.0.2"]

        # Facade exports & mock.patch.object propagation for FP_CDP_BIND_ADDR & gateway CDP_UPSTREAM_HOST
        assert fp_manager.CdpBridgeForwarder is pkg_engine.CdpBridgeForwarder
        assert fp_manager.discover_bridge_bind_ips is pkg_engine.discover_bridge_bind_ips

        fp_manager.reload_from_env()
        with mock.patch.object(fp_manager, "FP_CDP_BIND_ADDR", "0.0.0.0"):
            assert pkg_cfg.FP_CDP_BIND_ADDR == "0.0.0.0"
        assert pkg_cfg.FP_CDP_BIND_ADDR == "127.0.0.1"

        import app as gw_app
        from gateway_pkg import config as gw_cfg

        with mock.patch.object(gw_app, "CDP_UPSTREAM_HOST", "fp-browser"):
            assert gw_cfg.CDP_UPSTREAM_HOST == "fp-browser"

        # 2b) discover_bridge_bind_ips unit invariants (loopback no-op, explicit IP, 0.0.0.0 / :: filtering & fallback)
        import socket as _sock

        for loopback_val in ("127.0.0.1", "127.0.0.2", "::1", "[::1]", "::ffff:127.0.0.1"):
            assert pkg_engine.discover_bridge_bind_ips(loopback_val) == [], f"Loopback {loopback_val} must yield []"

        assert pkg_engine.discover_bridge_bind_ips("172.19.0.2") == ["172.19.0.2"]
        assert pkg_engine.discover_bridge_bind_ips("::ffff:172.19.0.2") == ["172.19.0.2"]
        assert pkg_engine.discover_bridge_bind_ips("[fd00::0002]") == ["fd00::2"]

        mixed_gai = [
            (_sock.AF_INET, _sock.SOCK_STREAM, 6, "", ("127.0.0.1", 0)),
            (_sock.AF_INET, _sock.SOCK_STREAM, 6, "", ("0.0.0.0", 0)),
            (_sock.AF_INET, _sock.SOCK_STREAM, 6, "", ("169.254.1.2", 0)),
            (_sock.AF_INET, _sock.SOCK_STREAM, 6, "", ("224.0.0.1", 0)),
            (_sock.AF_INET, _sock.SOCK_STREAM, 6, "", ("240.0.0.1", 0)),
            (_sock.AF_INET, _sock.SOCK_STREAM, 6, "", ("172.19.0.2", 0)),
            (_sock.AF_INET, _sock.SOCK_STREAM, 6, "", ("172.19.0.2", 0)),
            (_sock.AF_INET6, _sock.SOCK_STREAM, 6, "", ("::1", 0, 0, 0)),
            (_sock.AF_INET6, _sock.SOCK_STREAM, 6, "", ("fe80::1%eth0", 0, 0, 0)),
            (_sock.AF_INET6, _sock.SOCK_STREAM, 6, "", ("ff02::1", 0, 0, 0)),
            (_sock.AF_INET6, _sock.SOCK_STREAM, 6, "", ("::ffff:172.19.0.9", 0, 0, 0)),
            (_sock.AF_INET6, _sock.SOCK_STREAM, 6, "", ("fd00::2", 0, 0, 0)),
        ]
        fake_hostname_empty = mock.MagicMock(returncode=0, stdout="")
        with mock.patch("socket.getaddrinfo", return_value=mixed_gai), mock.patch(
            "subprocess.run", return_value=fake_hostname_empty
        ):
            assert pkg_engine.discover_bridge_bind_ips("0.0.0.0") == ["172.19.0.2", "172.19.0.9"]
            assert pkg_engine.discover_bridge_bind_ips("::") == ["172.19.0.2", "172.19.0.9", "fd00::2"]

        # hostname -I fallback when getaddrinfo fails (e.g. missing container /etc/hosts entry)
        fake_hostname_i = mock.MagicMock(returncode=0, stdout="127.0.0.1 172.19.0.5 fe80::1 fd00::5 172.19.0.5\n")
        with mock.patch("socket.getaddrinfo", side_effect=OSError("no gai")), mock.patch(
            "subprocess.run", return_value=fake_hostname_i
        ):
            assert pkg_engine.discover_bridge_bind_ips("0.0.0.0") == ["172.19.0.5"]
            assert pkg_engine.discover_bridge_bind_ips("::") == ["172.19.0.5", "fd00::5"]
    finally:
        if saved_env is None:
            os.environ.pop("FP_CDP_BIND_ADDR", None)
        else:
            os.environ["FP_CDP_BIND_ADDR"] = saved_env
        fp_manager.reload_from_env()

    # 3) File-size guardrails still respected after Scheme A + CdpBridgeForwarder changes
    assert len((SERVER_DIR / "fp_manager.py").read_text(encoding="utf-8").splitlines()) <= 230
    assert len((GATEWAY_DIR / "app.py").read_text(encoding="utf-8").splitlines()) <= 180
    assert len((SERVER_DIR / "entrypoint.sh").read_text(encoding="utf-8").splitlines()) <= 350
    assert len((SERVER_DIR / "fp_manager_pkg" / "browser_engine.py").read_text(encoding="utf-8").splitlines()) <= 1400
    assert len((SERVER_DIR / "fp_manager_pkg" / "manager.py").read_text(encoding="utf-8").splitlines()) <= 1400
