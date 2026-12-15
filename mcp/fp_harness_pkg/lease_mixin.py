"""Capability lease lifecycle, exclusive session pooling, handoff, and shutdown mixin for BrowserHarnessCore."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import re
import secrets
import time
from typing import Any
import urllib.parse

from . import cdp_session
from . import config as cfg
from . import constants as const


def _handoff_seq(profile: dict | None) -> int | None:
    handoff = profile.get("handoff") if isinstance(profile, dict) else None
    if not isinstance(handoff, dict) or handoff.get("state") != "none":
        return None
    seq = handoff.get("seq")
    return seq if type(seq) is int and seq >= 0 else None


def _page_ids(cdp: cdp_session.NativeCDPSession) -> set[str]:
    return {
        tid for tid, page in cdp.known_pages.items()
        if (tid and isinstance(page, dict) and page.get("targetId") == tid
            and page.get("type") == "page"
            and not str(page.get("url") or "").startswith("devtools://")
            and "127.0.0.1:9300" not in str(page.get("url") or ""))
    }


def _live_openers(stack: list[str] | tuple[str, ...], pages: set[str]) -> list[str]:
    # A missing parent must not make a grandparent the immediate opener.
    live = []
    for tid in reversed(stack):
        if tid not in pages:
            break
        live.append(tid)
    return live[::-1]


@dataclass(frozen=True)
class _ReconnectTarget:
    browser: str
    active: str
    opened: frozenset[str]
    openers: tuple[str, ...]


@dataclass
class _ExclusiveLease(const.LeaseRecord):
    handoff_seq: int | None = None
    target: _ReconnectTarget | None = field(default=None, repr=False)


class _ExclusiveSession(cdp_session.NativeCDPSession):
    """Keep only tab identifiers when act/observe evicts the socket before lookup."""

    def __init__(self, lease: _ExclusiveLease, ws_url: str, gw: const.GatewayEndpointConfig) -> None:
        super().__init__(lease.env_id, ws_url, lease.mode, gw)
        self.lease = lease
        self.pooled = False
        suffix = ws_url.removeprefix(lease.leased_ws_base)
        self.browser = suffix if re.fullmatch(r"/devtools/browser/[A-Za-z0-9_-]+", suffix) else ""

    async def _bootstrap_targets(self) -> None:
        if self.lease.target is None:
            return await super()._bootstrap_targets()
        # On reconnect, enumerate only. Do not attach a default or create a blank tab.
        await self.send("Target.setDiscoverTargets", {"discover": True}, timeout=5.0)
        tabs, _ = await self.refresh_tab_list()
        if len(tabs) != len(self.known_pages):
            raise const.HarnessError("Ambiguous reconnect target list.", "GATEWAY_PROTOCOL_ERROR", 409)

    async def close(self) -> None:
        # The reader may not yet have processed an idle gateway close frame.
        if self._closed_code is None and getattr(self._ws, "close_code", None) is not None:
            self._closed_code = self._ws.close_code
            self._closed_reason = cfg.redact_secrets(getattr(self._ws, "close_reason", ""), self.gw)
        pooled, self.pooled = self.pooled, False
        await super().close()
        if (not pooled or self.lease.paused_by_handoff
                or isinstance(self._build_disconnect_error(), const.HarnessError)):
            return
        # Snapshot at eviction: close_popup relinquishes ownership before sending.
        pages = _page_ids(self)
        active = self.active_target_id if self.active_session_id and self.active_target_id in pages else ""
        self.lease.target = _ReconnectTarget(
            self.browser, active, frozenset(self.agent_opened_targets & pages),
            tuple(_live_openers(self.opener_stack, pages)),
        )


class HarnessLeaseMixin:
    def _get_gw(self) -> const.GatewayEndpointConfig:
        if self._gw is None:
            self._gw = cfg.load_gateway_config()
        return self._gw

    def _op_lock_for(self, env_id: str) -> asyncio.Lock:
        key = str(env_id or "").strip()
        lk = self._env_op_locks.get(key)
        if lk is None:
            lk = asyncio.Lock()
            self._env_op_locks[key] = lk
        return lk

    def _lock_for(self, env_id: str) -> asyncio.Lock:
        return self._op_lock_for(env_id)

    def _build_leased_bases(self, env_id: str, lease_id: str) -> tuple[str, str]:
        gw = self._get_gw()
        q_eid = urllib.parse.quote(env_id, safe="")
        q_lid = urllib.parse.quote(lease_id, safe="")
        return (
            f"{gw.http_base}/l/{q_lid}/p/{q_eid}",
            f"{gw.ws_base}/l/{q_lid}/p/{q_eid}",
        )

    def _normalize_ws_debugger_url(self, raw_ws: str, lease: const.LeaseRecord) -> str:
        """Always rewrite webSocketDebuggerUrl onto the client-configured lease.leased_ws_base."""
        sp = urllib.parse.urlsplit(raw_ws)
        path = sp.path or ""
        dev_idx = path.find("/devtools/")
        suffix = path[dev_idx:] if dev_idx >= 0 else path
        if suffix and not suffix.startswith("/"):
            suffix = "/" + suffix
        query = f"?{sp.query}" if sp.query else ""
        return f"{lease.leased_ws_base}{suffix}{query}"

    def _raise_gateway_http_error(self, status: int, data: dict, env_id: str = "") -> None:
        gw = self._get_gw()
        code = str(data.get("error_code") or "")
        err_msg = cfg.redact_secrets(data.get("error") or f"HTTP {status}", gw)
        if status == 403:
            raise const.HarnessError(err_msg, code or "FORBIDDEN", 403, cfg.sanitize_public_dict(data, gw))
        if status == 404:
            raise const.HarnessError(err_msg, code or "NOT_FOUND", 404, cfg.sanitize_public_dict(data, gw))
        if status == 409:
            raise const.HarnessError(err_msg, code or "CONFLICT", 409, cfg.sanitize_public_dict(data, gw))
        if status == 423:
            raise const.HarnessError(err_msg, code or "ENV_LOCKED", 423, cfg.sanitize_public_dict(data, gw))
        if status == 400:
            raise const.HarnessError(err_msg, code or "BAD_REQUEST", 400, cfg.sanitize_public_dict(data, gw))
        raise const.HarnessError(err_msg, code or f"HTTP_{status}", status, cfg.sanitize_public_dict(data, gw))

    async def list_envs(self, *, tag: str | list[str] | None = None) -> dict[str, Any]:
        gw = self._get_gw()
        url = f"{gw.http_base}/profiles"
        norm_tags = cfg.normalize_tags(tag)
        if norm_tags:
            url += "?" + urllib.parse.urlencode({"tag": ",".join(norm_tags)})
        status, data = await self._http.request_json("GET", url, gw=gw, retries=2)
        if status >= 400:
            self._raise_gateway_http_error(status, data)
        clean = cfg.sanitize_public_dict(data, gw)
        held = [
            {"env_id": eid, "mode": mode, "owner": rec.owner, "paused_by_handoff": rec.paused_by_handoff}
            for (eid, mode), rec in list(self._leases.items())
        ] + [
            {"env_id": rec.env_id, "mode": rec.mode, "owner": rec.owner, "paused_by_handoff": rec.paused_by_handoff}
            for rec in list(self._readonly_leases.values())
        ]
        clean["local_held_leases"] = held
        return clean

    async def _claim_lease_record(
        self,
        env_id: str | None = None,
        *,
        owner: str | None = None,
        purpose: str = "",
        ttl_sec: int = 120,
        mode: str = "exclusive",
        ephemeral: bool = False,
        request_id: str | None = None,
        tags: list[str] | str | None = None,
    ) -> tuple[const.LeaseRecord, dict[str, Any]]:
        gw = self._get_gw()
        eff_mode = "readonly" if mode == "readonly" else "exclusive"
        eff_owner = (owner or ("verifier" if eff_mode == "readonly" else self.default_owner)).strip()[:48]
        eff_ttl = max(30, min(1800, int(ttl_sec)))

        clean_eid = cfg._validate_env_id(env_id, allow_auto=True)
        req_id = str(request_id or "").strip() or ("req_" + secrets.token_hex(12))

        payload: dict[str, Any] = {
            "owner": eff_owner,
            "role": "verifier" if eff_mode == "readonly" else "worker",
            "mode": eff_mode,
            "purpose": purpose[:80],
            "ttl_sec": eff_ttl,
            "request_id": req_id,
        }
        clean_tags = cfg.normalize_tags(tags)
        if clean_tags:
            payload["tags"] = clean_tags
        headers: dict[str, str] = {
            "Idempotency-Key": req_id,
        }
        sent_lease_id = ""
        if (
            not ephemeral
            and eff_mode == "exclusive"
            and clean_eid
            and (clean_eid, "exclusive") in self._leases
        ):
            existing = self._leases[(clean_eid, "exclusive")]
            if existing.owner == eff_owner:
                sent_lease_id = existing.lease_id
                payload["lease_id"] = sent_lease_id
                headers["X-Lease-Id"] = sent_lease_id

        url = (
            f"{gw.http_base}/profiles/{urllib.parse.quote(clean_eid, safe='')}/claim"
            if clean_eid
            else f"{gw.http_base}/profiles/claim"
        )
        status, data = await self._http.request_json(
            "POST", url, json_body=payload, headers=headers, timeout=28.0, gw=gw, retries=2
        )
        if status >= 400:
            err_code_resp = str(data.get("error_code") or "")
            if (
                not ephemeral
                and eff_mode == "exclusive"
                and clean_eid
                and sent_lease_id
                and status in (403, 409, 423)
            ):
                cur = self._leases.get((clean_eid, "exclusive"))
                if cur is not None and cur.lease_id == sent_lease_id:
                    if status == 423 and err_code_resp == "ENV_HANDOFF_PENDING":
                        cur.paused_by_handoff = True
                    else:
                        self._leases.pop((clean_eid, "exclusive"), None)
            self._raise_gateway_http_error(status, data, clean_eid)

        claimed_eid = str(data.get("env_id") or clean_eid)
        lid = str(data.get("lease_id") or "")
        if not claimed_eid or not lid:
            raise const.HarnessError("Gateway claim response missing env_id or lease_id.", "GATEWAY_PROTOCOL_ERROR")

        lh, lw = self._build_leased_bases(claimed_eid, lid)
        rem = float(data.get("expires_in_sec") or eff_ttl)
        record_type = _ExclusiveLease if eff_mode == "exclusive" else const.LeaseRecord
        rec = record_type(
            env_id=claimed_eid,
            mode=eff_mode,
            lease_id=lid,
            owner=str(data.get("owner") or eff_owner),
            ttl_sec=int(data.get("ttl_sec") or eff_ttl),
            leased_http_base=lh,
            leased_ws_base=lw,
            expires_mono=time.monotonic() + rem,
            paused_by_handoff=False,
        )
        if eff_mode == "readonly":
            self._readonly_leases[lid] = rec
        elif isinstance(rec, _ExclusiveLease) and not ephemeral:
            rec.handoff_seq = _handoff_seq(data.get("profile"))
            old = self._leases.get((claimed_eid, "exclusive"))
            # Reclaiming with the same capability can be a renewal. Keep the
            # session binding only when the handoff generation also matches.
            if (isinstance(old, _ExclusiveLease) and old.lease_id == sent_lease_id == lid
                    and old.owner == rec.owner and not old.paused_by_handoff
                    and old.leased_ws_base == lw and old.handoff_seq is not None
                    and old.handoff_seq == rec.handoff_seq and old.expires_mono > time.monotonic()):
                old.ttl_sec, old.expires_mono = rec.ttl_sec, rec.expires_mono
                rec = old
            self._leases[(claimed_eid, "exclusive")] = rec
        return rec, data

    async def _claim_ephemeral_readonly(
        self,
        env_id: str | None,
        *,
        owner: str = "verifier",
        purpose: str = "readonly_verify",
        ttl_sec: int = 60,
        request_id: str | None = None,
    ) -> tuple[const.LeaseRecord, dict[str, Any]]:
        gw = self._get_gw()
        rec, raw_data = await self._claim_lease_record(
            env_id,
            owner=owner,
            purpose=purpose,
            ttl_sec=ttl_sec,
            mode="readonly",
            ephemeral=True,
            request_id=request_id,
        )
        return rec, cfg.sanitize_public_dict(raw_data, gw)

    async def claim_env(
        self,
        env_id: str | None = None,
        *,
        owner: str | None = None,
        purpose: str = "",
        ttl_sec: int = 120,
        mode: str = "exclusive",
        ephemeral: bool = False,
        request_id: str | None = None,
        tags: list[str] | str | None = None,
    ) -> dict[str, Any]:
        gw = self._get_gw()
        clean_eid = cfg._validate_env_id(env_id, allow_auto=True)
        eff_tags = tags
        if not clean_eid and not cfg.normalize_tags(tags):
            if gw.default_env_id:
                clean_eid = gw.default_env_id
            elif gw.default_tags:
                eff_tags = list(gw.default_tags)
        if clean_eid:
            async with self._op_lock_for(clean_eid):
                _, raw_data = await self._claim_lease_record(
                    clean_eid,
                    owner=owner,
                    purpose=purpose,
                    ttl_sec=ttl_sec,
                    mode=mode,
                    ephemeral=ephemeral,
                    request_id=request_id,
                    tags=eff_tags,
                )
        else:
            _, raw_data = await self._claim_lease_record(
                None,
                owner=owner,
                purpose=purpose,
                ttl_sec=ttl_sec,
                mode=mode,
                ephemeral=ephemeral,
                request_id=request_id,
                tags=eff_tags,
            )
        return cfg.sanitize_public_dict(raw_data, gw)

    async def _ensure_exclusive_lease(self, env_id: str) -> const.LeaseRecord:
        gw = self._get_gw()
        rec = self._leases.get((env_id, "exclusive"))
        now = time.monotonic()
        if rec is not None:
            if rec.paused_by_handoff:
                await self._discard_session(env_id)
                if isinstance(rec, _ExclusiveLease):
                    rec.target = None
                st, pdata = await self._http.request_json(
                    "GET", f"{gw.http_base}/profiles/{urllib.parse.quote(env_id, safe='')}", gw=gw, retries=1
                )
                if st != 200:
                    self._raise_gateway_http_error(st, pdata, env_id)
                seq = _handoff_seq(pdata.get("profile"))
                if seq is None:
                    raise const.HarnessError(
                        f"Workspace '{env_id}' is still awaiting human completion on the remote desktop. "
                        "Notify the user in chat. After they finish and click '完成接管', observe the page again.",
                        error_code="ENV_HANDOFF_PENDING",
                        status=423,
                    )
                if isinstance(rec, _ExclusiveLease):
                    rec.handoff_seq = seq
                rec.paused_by_handoff = False
            if (rec.expires_mono - now) > 65.0:
                return rec
            st, rdata = await self._http.request_json(
                "POST",
                f"{gw.http_base}/profiles/{urllib.parse.quote(env_id, safe='')}/renew",
                json_body={"ttl_sec": rec.ttl_sec},
                headers={"X-Lease-Id": rec.lease_id},
                gw=gw,
                retries=1,
            )
            if ((st == 200 and rdata.get("paused_by_handoff"))
                    or (st == 423 and rdata.get("error_code") == "ENV_HANDOFF_PENDING")):
                rec.paused_by_handoff = True
                await self._discard_session(env_id)
                raise const.HarnessError(
                    cfg.redact_secrets(rdata.get("error") or f"Workspace '{env_id}' paused for human handoff.", gw),
                    "ENV_HANDOFF_PENDING", 423,
                )
            if st == 200:
                rec.expires_mono = time.monotonic() + float(rdata.get("expires_in_sec") or rec.ttl_sec)
                if isinstance(rec, _ExclusiveLease):
                    if (rdata.get("lease_id") != rec.lease_id or rdata.get("env_id") != env_id
                            or rdata.get("mode", rec.mode) != rec.mode or rdata.get("owner", rec.owner) != rec.owner):
                        self._leases.pop((env_id, "exclusive"), None)
                        await self._discard_session(env_id)
                        raise const.HarnessError("Renewal changed the lease identity.", "GATEWAY_PROTOCOL_ERROR", 409)
                    seq = _handoff_seq(rdata.get("profile"))
                    if seq != rec.handoff_seq:
                        await self._discard_session(env_id)
                        rec.target = None
                        rec.handoff_seq = seq
                        raise self._target_changed()
                return rec
            self._leases.pop((env_id, "exclusive"), None)
            await self._discard_session(env_id)
            if st == 403 or rdata.get("error_code") != "LEASE_EXPIRED":
                self._raise_gateway_http_error(st, rdata, env_id)

        fresh_rec, _ = await self._claim_lease_record(env_id, mode="exclusive")
        return fresh_rec

    async def _discard_session(self, env_id: str) -> None:
        old = self._sessions.pop(env_id, None)
        if isinstance(old, _ExclusiveSession):
            old.pooled = False
        if old is not None:
            await old.close()

    @staticmethod
    def _target_changed() -> const.HarnessError:
        return const.HarnessError(
            "Could not confirm the previous tab after reconnect. Observe again before continuing.",
            "OBSERVATION_PAGE_CHANGED", 409, {"next_action": "observe_fresh_page"},
        )

    async def _restore_target(self, cdp: _ExclusiveSession, target: _ReconnectTarget) -> None:
        lease = cdp.lease
        eid = lease.env_id
        # A complete handoff can occur while offline without changing the lease ID.
        # Check its generation only on reconnect, after the leased WS handshake.
        gw = self._get_gw()
        qs = urllib.parse.urlencode({"seq": lease.handoff_seq, "timeout": "0.1", "view": "status"})
        status, data = await self._http.request_json(
            "GET", f"{gw.http_base}/profiles/{urllib.parse.quote(eid, safe='')}/wait-resume?{qs}",
            gw=gw, timeout=5.0, retries=0,
        )
        if status >= 400:
            self._raise_gateway_http_error(status, data, eid)
        handoff = data.get("handoff")
        if isinstance(handoff, dict) and handoff.get("state") == "pending":
            raise const.HarnessError("Workspace paused for human handoff.", "ENV_HANDOFF_PENDING", 423)
        seq = _handoff_seq(data)
        if status != 200 or data.get("ok") is not True or data.get("env_id") != eid or seq is None:
            raise const.HarnessError("Invalid reconnect handoff status.", "HANDOFF_STATUS_INVALID", 409)
        if (seq != lease.handoff_seq or data.get("stale") is not False or data.get("resolved") is not True
                or target.browser != cdp.browser or target.active not in _page_ids(cdp)):
            lease.target = None
            lease.handoff_seq = seq
            raise self._target_changed()
        if (self._leases.get((eid, "exclusive")) is not lease or lease.paused_by_handoff
                or lease.expires_mono <= time.monotonic()):
            raise self._target_changed()
        await cdp.attach_page(target.active)
        if not cdp.is_open:
            raise cdp._build_disconnect_error()
        pages = _page_ids(cdp)
        if (cdp.active_target_id != target.active or not cdp.active_session_id
                or target.active not in pages or lease.expires_mono <= time.monotonic()):
            lease.target = None
            raise self._target_changed()
        cdp.agent_opened_targets = pages.intersection(target.opened)
        cdp.opener_stack = _live_openers(target.openers, pages)
        cdp.new_popup_queue.clear()
        lease.target = None

    async def _connect_cdp_for_lease(self, lease: const.LeaseRecord) -> cdp_session.NativeCDPSession:
        gw = self._get_gw()
        st, vdata = await self._http.request_json(
            "GET",
            f"{lease.leased_http_base}/json/version",
            timeout=15.0,
            gw=gw,
            retries=2,
        )
        if st >= 400:
            self._raise_gateway_http_error(st, vdata, lease.env_id)
        raw_ws = str(vdata.get("webSocketDebuggerUrl") or "")
        if not raw_ws:
            raise const.HarnessError("Browser /json/version did not return webSocketDebuggerUrl.", "CDP_NOT_READY")
        ws_url = self._normalize_ws_debugger_url(raw_ws, lease)
        if isinstance(lease, _ExclusiveLease):
            cdp = _ExclusiveSession(lease, ws_url, gw)
            target = lease.target
            if target is not None and (not target.browser or not target.active or lease.handoff_seq is None):
                lease.target = None
                raise self._target_changed()
        else:
            cdp = cdp_session.NativeCDPSession(lease.env_id, ws_url, lease.mode, gw)
            target = None
        try:
            await cdp.connect(timeout=15.0)
            if target is not None:
                await self._restore_target(cdp, target)
            return cdp
        except BaseException:
            await cdp.close()
            raise

    async def _get_exclusive_session(self, env_id: str) -> tuple[cdp_session.NativeCDPSession, const.LeaseRecord]:
        key = (env_id, "exclusive")
        lease = await self._ensure_exclusive_lease(env_id)
        for attempt in range(2):
            try:
                sess = self._sessions.get(env_id)
                if sess is not None and getattr(sess, "lease", None) is not lease:
                    await self._discard_session(env_id)
                    sess = None
                if sess is not None:
                    if sess.is_open:
                        try:
                            await sess.send("Browser.getVersion", timeout=2.5)
                        except (OSError, asyncio.TimeoutError):
                            pass
                        else:
                            if self._leases.get(key) is not lease or lease.paused_by_handoff:
                                raise self._target_changed()
                            return sess, lease
                    self._sessions.pop(env_id, None)
                    await sess.close()
                    err = sess._build_disconnect_error()
                    if isinstance(err, const.HarnessError):
                        raise err
                sess = await self._connect_cdp_for_lease(lease)
                if self._leases.get(key) is not lease or lease.paused_by_handoff:
                    await sess.close()
                    raise self._target_changed()
                if isinstance(sess, _ExclusiveSession):
                    sess.pooled = True
                self._sessions[env_id] = sess
                return sess, lease
            except const.HarnessError as he:
                await self._discard_session(env_id)
                if self._leases.get(key) is not lease:
                    raise
                if he.status == 403 or he.error_code == "FORBIDDEN":
                    self._leases.pop(key, None)
                elif he.error_code == "ENV_HANDOFF_PENDING":
                    lease.paused_by_handoff = True
                elif he.error_code == "LEASE_EXPIRED":
                    self._leases.pop(key, None)
                    if not attempt:
                        lease = await self._ensure_exclusive_lease(env_id)
                        continue
                raise

    async def release_env(self, env_id: str) -> dict[str, Any]:
        clean_eid = cfg._validate_env_id(env_id, allow_auto=False)
        gw = self._get_gw()
        async with self._op_lock_for(clean_eid):
            await self._discard_session(clean_eid)
            rec = self._leases.pop((clean_eid, "exclusive"), None)
            if rec is None:
                return {"ok": True, "env_id": clean_eid, "released": False, "note": "No active local lease held."}
            status, data = await self._http.request_json(
                "POST",
                f"{gw.http_base}/profiles/{urllib.parse.quote(clean_eid, safe='')}/release",
                json_body={"lease_id": rec.lease_id},
                headers={"X-Lease-Id": rec.lease_id},
                gw=gw,
                retries=1,
            )
            if status >= 400 and status not in (404, 409):
                self._raise_gateway_http_error(status, data, clean_eid)
            return {"ok": True, "env_id": clean_eid, "released": True}

    async def request_handoff(
        self,
        env_id: str,
        *,
        reason: str = "manual_assist",
        message: str = "",
        wait_for_resume: bool = False,
        wait_timeout_sec: int = 25,
    ) -> dict[str, Any]:
        clean_eid = cfg._validate_env_id(env_id, allow_auto=False)
        gw = self._get_gw()
        r_key = str(reason or "manual_assist").strip().lower()
        if r_key not in const.VALID_HANDOFF_REASONS:
            r_key = "manual_assist"

        async with self._op_lock_for(clean_eid):
            await self._discard_session(clean_eid)
            rec = self._leases.get((clean_eid, "exclusive"))
            if isinstance(rec, _ExclusiveLease):
                rec.target = None
            headers: dict[str, str] = {}
            payload: dict[str, Any] = {
                "reason": r_key,
                "lease_action": "pause",
                "focus": False,
                "notice_channel": "chat",
                "owner": rec.owner if rec else self.default_owner,
            }
            if message:
                payload["message"] = str(message).strip()[:80]
            if rec:
                headers["X-Lease-Id"] = rec.lease_id
                payload["lease_id"] = rec.lease_id

            status, data = await self._http.request_json(
                "POST",
                f"{gw.http_base}/profiles/{urllib.parse.quote(clean_eid, safe='')}/handoff",
                json_body=payload,
                headers=headers,
                gw=gw,
                retries=2,
            )
            if status >= 400:
                self._raise_gateway_http_error(status, data, clean_eid)

            if rec:
                rec.paused_by_handoff = True
            h_obj = data.get("handoff") if isinstance(data.get("handoff"), dict) else {}
            seq = int(h_obj.get("seq") or 0)

        out = cfg.sanitize_public_dict(data, gw)
        if wait_for_resume and seq > 0:
            progress = await self.wait_handoff(clean_eid, seq=seq, timeout_sec=wait_timeout_sec)
            out["wait_resume"] = progress
            out["resumed"] = progress["resolved"]
        return out

    async def wait_handoff(self, env_id: str, *, seq: int, timeout_sec: int = 25) -> dict[str, Any]:
        """Wait for an existing occurrence without reissuing it or holding the workspace lock."""
        clean_eid = cfg._validate_env_id(env_id, allow_auto=False)
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
            raise const.HarnessError("seq must identify a positive handoff occurrence.", "BAD_REQUEST", 400)
        gw = self._get_gw()
        deadline = time.monotonic() + min(300, max(1, int(timeout_sec)))
        state = "pending"
        current_seq = seq
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            chunk = max(0.1, min(25.0, remaining))
            qs = urllib.parse.urlencode({"seq": seq, "timeout": f"{chunk:.2f}", "view": "status"})
            status, data = await self._http.request_json(
                "GET",
                f"{gw.http_base}/profiles/{urllib.parse.quote(clean_eid, safe='')}/wait-resume?{qs}",
                timeout=chunk + 8.0,
                gw=gw,
                retries=0,
            )
            if status >= 400:
                self._raise_gateway_http_error(status, data, clean_eid)
            h_obj = data.get("handoff") if isinstance(data.get("handoff"), dict) else {}
            observed = h_obj.get("seq")
            if not isinstance(observed, int) or isinstance(observed, bool):
                raise const.HarnessError("Gateway returned no handoff sequence.", "HANDOFF_STATUS_INVALID", 502)
            current_seq = observed
            if data.get("stale") or current_seq != seq:
                state = "stale"
                break
            if data.get("resolved") is True and h_obj.get("state") == "none":
                state = "resolved"
                break
        # The next operation must revalidate the existing lease via the gateway;
        # never mark a paused local lease as live solely from this long poll.
        return {
            "ok": True, "env_id": clean_eid, "seq": seq, "current_seq": current_seq,
            "state": state, "resolved": state == "resolved", "stale": state == "stale",
            "next_action": {
                "pending": "wait_handoff",
                "resolved": "observe_fresh_page",
                "stale": "check_current_handoff",
            }[state],
        }

    async def shutdown(self) -> None:
        gw = self._get_gw() if self._gw is not None else None
        for env_id in list(self._sessions):
            try:
                await self._discard_session(env_id)
            except Exception:
                pass
        self._sessions.clear()

        if gw is not None:
            all_active: list[const.LeaseRecord] = [
                rec for _, rec in list(self._leases.items()) if not rec.paused_by_handoff
            ] + [
                rec for rec in list(self._readonly_leases.values()) if not rec.paused_by_handoff
            ]
            for rec in all_active:
                try:
                    await self._http.request_json(
                        "POST",
                        f"{gw.http_base}/profiles/{urllib.parse.quote(rec.env_id, safe='')}/release",
                        json_body={"lease_id": rec.lease_id},
                        headers={"X-Lease-Id": rec.lease_id},
                        timeout=4.0,
                        gw=gw,
                        retries=0,
                    )
                except Exception:
                    pass
        self._leases.clear()
        self._readonly_leases.clear()
        await self._http.close()
