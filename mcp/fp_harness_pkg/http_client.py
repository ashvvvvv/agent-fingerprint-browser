"""Async HTTP JSON client with transient exponential backoff (aiohttp preferred, urllib fallback)."""

from __future__ import annotations

import asyncio
import http.client
import json
import ssl
from typing import Any
import urllib.error
import urllib.request

try:
    import aiohttp  # type: ignore[import-not-found]
except ImportError:
    aiohttp = None  # type: ignore[assignment]

from . import config as cfg
from . import constants as const


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class AsyncHTTPClient:
    def __init__(self) -> None:
        self._aio_sessions: dict[bool, Any] = {}
        self._ssl_ctx = ssl.create_default_context()

    async def _ensure_aio(self, use_env_proxy: bool) -> Any:
        if aiohttp is None:
            return None
        sess = self._aio_sessions.get(use_env_proxy)
        if sess is None or sess.closed:
            sess = aiohttp.ClientSession(trust_env=use_env_proxy)
            self._aio_sessions[use_env_proxy] = sess
        return sess

    async def close(self) -> None:
        for sess in self._aio_sessions.values():
            if not sess.closed:
                await sess.close()
        self._aio_sessions.clear()

    async def request_json(
        self,
        method: str,
        url: str,
        *,
        json_body: dict | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 25.0,
        gw: const.GatewayEndpointConfig | None = None,
        retries: int = 2,
    ) -> tuple[int, dict]:
        req_headers = {"Accept": "application/json"}
        if headers:
            req_headers.update(headers)
        raw_bytes: bytes | None = None
        if json_body is not None:
            raw_bytes = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            req_headers["Content-Type"] = "application/json"

        last_exc: Exception | None = None
        max_attempts = max(1, retries + 1)
        for attempt in range(max_attempts):
            try:
                status, text = await self._do_once(
                    method, url, raw_bytes, req_headers, timeout, bool(gw and gw.use_env_proxy)
                )
                if 300 <= status < 400:
                    raise const.HarnessError("Unexpected gateway redirect; redirects are not followed.", "GATEWAY_REDIRECT", 502)
                if status in (502, 503, 504) and attempt + 1 < max_attempts:
                    delay = const.BACKOFF_DELAYS[min(attempt, len(const.BACKOFF_DELAYS) - 1)]
                    await asyncio.sleep(delay)
                    continue
                try:
                    parsed = json.loads(text) if text else {}
                except Exception:
                    parsed = {"ok": status < 400, "raw": cfg.redact_secrets(text[:400], gw)}
                return status, parsed if isinstance(parsed, dict) else {"data": parsed}
            except (TimeoutError, asyncio.TimeoutError, ConnectionError, OSError) as exc:
                last_exc = exc
                if attempt + 1 < max_attempts:
                    delay = const.BACKOFF_DELAYS[min(attempt, len(const.BACKOFF_DELAYS) - 1)]
                    await asyncio.sleep(delay)
                    continue
                break
        raise const.HarnessError(
            f"Gateway HTTP request failed after {max_attempts} attempts: {cfg.redact_secrets(last_exc, gw)}",
            error_code="GATEWAY_UNREACHABLE",
            status=503,
        )

    async def _do_once(
        self,
        method: str,
        url: str,
        body: bytes | None,
        headers: dict[str, str],
        timeout: float,
        use_env_proxy: bool,
    ) -> tuple[int, str]:
        sess = await self._ensure_aio(use_env_proxy)
        if sess is not None:
            try:
                async with sess.request(
                    method,
                    url,
                    data=body,
                    headers=headers,
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=timeout),
                ) as resp:
                    return resp.status, await resp.text(errors="replace")
            except aiohttp.ClientError as exc:
                raise ConnectionError(str(exc)) from exc

        def _sync_req() -> tuple[int, str]:
            req = urllib.request.Request(url, data=body, headers=headers, method=method.upper())
            try:
                proxy_handler = urllib.request.ProxyHandler() if use_env_proxy else urllib.request.ProxyHandler({})
                opener = urllib.request.build_opener(
                    proxy_handler, _NoRedirect(), urllib.request.HTTPSHandler(context=self._ssl_ctx)
                )
                with opener.open(req, timeout=timeout) as r:
                    return int(r.status), r.read().decode("utf-8", errors="replace")
            except urllib.error.HTTPError as he:
                err_body = he.read().decode("utf-8", errors="replace") if he.fp else ""
                return int(he.code), err_body
            except urllib.error.URLError as ue:
                raise ConnectionError(str(ue.reason)) from ue
            except http.client.HTTPException as hce:
                raise ConnectionError(str(hce)) from hce

        return await asyncio.to_thread(_sync_req)
