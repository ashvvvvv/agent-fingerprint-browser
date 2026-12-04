import UI from "./app/ui.js";

const origConnect = UI.connect;
const origDisconnect = UI.disconnect;
const origCancelReconnect = UI.cancelReconnect;
const origCredentials = UI.credentials;
const origConnectFinished = UI.connectFinished;
const origDisconnectFinished = UI.disconnectFinished;
const origSecurityFailed = UI.securityFailed;
const origUpdateDesktopName = UI.updateDesktopName;
const origUpdateVisualState = UI.updateVisualState;
const origShowStatus = UI.showStatus;

const FP_BRAND_TITLE = "指纹桌面";
const MAX_AUTO_CONNECT_ATTEMPTS = 5;
const HANDSHAKE_STALL_MS = 12000;
const OVERALL_CONNECT_TIMEOUT_MS = 24000;
const SSO_FETCH_TIMEOUT_MS = 5000;

try {
    if (localStorage.getItem("resize") === "remote") {
        localStorage.setItem("resize", "scale");
    }
    localStorage.removeItem("password");
    localStorage.removeItem("noVNC_setting_password");
    localStorage.removeItem("noVNC_setting_resize");
    localStorage.removeItem("noVNC_setting_clip");
} catch (_) {}

const FP_DESKTOP_MARK_SVG =
    '<svg viewBox="0 0 32 32" fill="none" xmlns="http://www.w3.org/2000/svg">' +
    '<path d="M8.5 21.5V15a7.5 7.5 0 0 1 15 0v1.8" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"/>' +
    '<path d="M12.2 22.8V15.2a3.8 3.8 0 0 1 7.6 0v4.2" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"/>' +
    '<path d="M16 15.6v6.8" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"/>' +
    '</svg>';

const FP_PANEL_ICON_SVG =
    '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" xmlns="http://www.w3.org/2000/svg">' +
    '<rect x="3" y="3" width="5.5" height="5.5" rx="1.2"/>' +
    '<rect x="11.5" y="3" width="5.5" height="5.5" rx="1.2"/>' +
    '<rect x="3" y="11.5" width="5.5" height="5.5" rx="1.2"/>' +
    '<rect x="11.5" y="11.5" width="5.5" height="5.5" rx="1.2"/>' +
    '</svg>';

const abandonedRfbs = new WeakSet();
let ssoAttemptedRfb = null;
let ssoFailedOnce = false;
let prefetchedCredRfb = null;
let prefetchedCredPromise = null;
let currentVisualState = "connecting";
let lastFaviconDot = "";
let settingTitle = false;

let autoConnectAttempt = 0;
let userDisconnected = false;
let watchdogTimer = null;
let overallTimer = null;
let watchdogForceTimer = null;
let retryTimer = null;
let watchdogAbortingRfb = null;
let customTransitionMsg = "";

function clearConnectTimers() {
    if (watchdogTimer !== null) {
        clearTimeout(watchdogTimer);
        watchdogTimer = null;
    }
    if (overallTimer !== null) {
        clearTimeout(overallTimer);
        overallTimer = null;
    }
    if (watchdogForceTimer !== null) {
        clearTimeout(watchdogForceTimer);
        watchdogForceTimer = null;
    }
    if (retryTimer !== null) {
        clearTimeout(retryTimer);
        retryTimer = null;
    }
    if (UI.reconnectCallback !== null && UI.reconnectCallback !== undefined) {
        clearTimeout(UI.reconnectCallback);
        UI.reconnectCallback = null;
    }
}

function buildNextUrl() {
    try {
        const params = new URLSearchParams(window.location.search || "");
        if (params.get("resize") === "remote") {
            params.set("resize", "scale");
        }
        const qs = params.toString();
        return window.location.pathname + (qs ? ("?" + qs) : "");
    } catch (_) {
        const rawSearch = String(window.location.search || "").replace(/([?&])resize=remote(?=&|$)/g, "$1resize=scale");
        return window.location.pathname + rawSearch;
    }
}

function redirectToPanelLogin(msg) {
    clearConnectTimers();
    customTransitionMsg = msg || "登录会话已过期，正在跳转登录…";
    origUpdateVisualState.call(UI, "reconnecting");
    localizeTransitionText("reconnecting");
    syncTabIdentity("reconnecting");
    const nextUrl = encodeURIComponent(buildNextUrl());
    window.location.replace("/panel/?next=" + nextUrl);
}

function getSocketState(rfb) {
    try {
        if (rfb && rfb._sock) {
            if (typeof rfb._sock.readyState === "string") {
                return rfb._sock.readyState;
            }
            if (rfb._sock._websocket && typeof rfb._sock._websocket.readyState === "number") {
                const rs = rfb._sock._websocket.readyState;
                if (rs === 0) return "connecting";
                if (rs === 1) return "open";
                if (rs === 2) return "closing";
                return "closed";
            }
        }
    } catch (_) {}
    return "unknown";
}

function buildFaviconDataUri(dotColor) {
    const svg =
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">' +
        '<rect x="1" y="1" width="30" height="30" rx="8" fill="#18181b"/>' +
        '<rect x="1.5" y="1.5" width="29" height="29" rx="7.5" fill="none" stroke="#3f3f46" stroke-width="1"/>' +
        '<path d="M8.5 21.5V15a7.5 7.5 0 0 1 15 0v1.2" fill="none" stroke="#ffffff" stroke-width="2.4" stroke-linecap="round"/>' +
        '<path d="M12.2 22.8V15.2a3.8 3.8 0 0 1 7.6 0v3.2" fill="none" stroke="#ffffff" stroke-width="2.4" stroke-linecap="round"/>' +
        '<path d="M16 15.6v6.8" fill="none" stroke="#ffffff" stroke-width="2.4" stroke-linecap="round"/>' +
        '<circle cx="24.5" cy="24.5" r="4.8" fill="' + dotColor + '" stroke="#18181b" stroke-width="2"/>' +
        '</svg>';
    return "data:image/svg+xml," + encodeURIComponent(svg);
}

function desiredTitleForState(state) {
    if (state === "connected") {
        return FP_BRAND_TITLE;
    }
    if (state === "disconnected") {
        return "已断开 · " + FP_BRAND_TITLE;
    }
    return "连接中 · " + FP_BRAND_TITLE;
}

function desiredDotForState(state) {
    if (state === "connected") {
        return "#10b981";
    }
    if (state === "disconnected") {
        return "#71717a";
    }
    return "#f59e0b";
}

function syncTabIdentity(state) {
    if (state) {
        currentVisualState = state;
    }
    const targetTitle = desiredTitleForState(currentVisualState);
    if (document.title !== targetTitle) {
        settingTitle = true;
        try {
            document.title = targetTitle;
        } finally {
            settingTitle = false;
        }
    }
    const dot = desiredDotForState(currentVisualState);
    if (dot !== lastFaviconDot) {
        lastFaviconDot = dot;
        let link = document.getElementById("fpFavicon") || document.querySelector('link[rel="icon"]');
        if (!link) {
            link = document.createElement("link");
            link.id = "fpFavicon";
            link.rel = "icon";
            link.type = "image/svg+xml";
            document.head.appendChild(link);
        }
        link.type = "image/svg+xml";
        link.href = buildFaviconDataUri(dot);
    }
}

function localizeTransitionText(state) {
    const el = document.getElementById("noVNC_transition_text");
    if (!el) return;
    if (customTransitionMsg && (state === "connecting" || state === "reconnecting")) {
        el.textContent = customTransitionMsg;
    } else if (state === "connecting" || state === "loading") {
        el.textContent = "正在连接远程桌面…";
    } else if (state === "reconnecting") {
        el.textContent = "正在重新连接远程桌面…";
    } else if (state === "disconnecting") {
        el.textContent = "正在断开连接…";
    }
    const cancelBtn = document.getElementById("noVNC_cancel_reconnect_button");
    if (cancelBtn) {
        cancelBtn.value = "取消重连";
    }
}

function formatStatusText(raw) {
    const txt = String(raw || "").trim();
    if (!txt) return "";
    const low = txt.toLowerCase();
    if (low.includes("connected (encrypted)") || txt.includes("已加密")) {
        return "已连接 · " + FP_BRAND_TITLE + "（已加密）";
    }
    if (low.includes("connected (unencrypted)") || txt.includes("未加密")) {
        return "已连接 · " + FP_BRAND_TITLE;
    }
    if (txt.includes("已连接")) {
        return "已连接 · " + FP_BRAND_TITLE;
    }
    if (low === "disconnected" || txt === "已断开连接" || txt === "已断开") {
        return "远程桌面已断开";
    }
    if (low.includes("failed to connect") || txt.includes("连接服务器失败") || txt.includes("无法连接到服务器")) {
        return "无法连接到远程桌面，请点击重新连接";
    }
    if (low.includes("credentials are required") || txt.includes("需要凭据") || txt.includes("需要认证")) {
        return "需要验证远程桌面凭据";
    }
    return txt;
}

function enhanceNoVncDom() {
    const barLogo = document.querySelector("#noVNC_control_bar .noVNC_logo");
    if (barLogo && !barLogo.dataset.fpBranded) {
        barLogo.dataset.fpBranded = "1";
        barLogo.title = "指纹浏览器远程桌面";
        barLogo.innerHTML = FP_DESKTOP_MARK_SVG;
    }

    const scrollBox = document.querySelector("#noVNC_control_bar > .noVNC_scroll");
    if (scrollBox && !document.getElementById("fp_panel_btn")) {
        const panelLink = document.createElement("a");
        panelLink.id = "fp_panel_btn";
        panelLink.className = "noVNC_button fp-dock-link";
        panelLink.href = "/panel/";
        panelLink.target = "_blank";
        panelLink.rel = "noopener";
        panelLink.title = "打开工作区控制台 (/panel/)";
        panelLink.setAttribute("aria-label", "打开工作区控制台");
        panelLink.innerHTML = FP_PANEL_ICON_SVG;
        panelLink.addEventListener("click", () => {
            try { UI.closeControlbar(); } catch (_) {}
        });
        const hr = scrollBox.querySelector("hr");
        if (hr && hr.nextSibling) {
            scrollBox.insertBefore(panelLink, hr.nextSibling);
        } else {
            scrollBox.appendChild(panelLink);
        }
    }

    const connectCard = document.querySelector("#noVNC_connect_dlg > div");
    if (connectCard && !connectCard.dataset.fpBranded) {
        connectCard.dataset.fpBranded = "1";
        const head = document.createElement("header");
        head.className = "fp-connect-head";
        head.innerHTML =
            '<span class="fp-connect-badge">' + FP_DESKTOP_MARK_SVG + '</span>' +
            '<h2 class="fp-connect-title">指纹浏览器远程桌面</h2>' +
            '<p class="fp-connect-sub">桌面会话当前未连接，点击下方按钮即可重新接入</p>';
        connectCard.insertBefore(head, connectCard.firstChild);

        const connectBtn = document.getElementById("noVNC_connect_button");
        if (connectBtn) {
            connectBtn.textContent = "重新连接桌面";
        }

        const panelAnchor = document.createElement("a");
        panelAnchor.className = "fp-connect-panel-link";
        panelAnchor.href = "/panel/";
        panelAnchor.textContent = "前往工作区控制台 →";
        connectCard.appendChild(panelAnchor);
    }

    const titleEl = document.querySelector("title");
    if (titleEl && !titleEl.dataset.fpObserved) {
        titleEl.dataset.fpObserved = "1";
        const observer = new MutationObserver(() => {
            if (!settingTitle) {
                syncTabIdentity();
            }
        });
        observer.observe(titleEl, { childList: true, characterData: true, subtree: true });
    }

    syncTabIdentity(currentVisualState);
    localizeTransitionText(currentVisualState);
}

if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", enhanceNoVncDom, { once: true });
} else {
    enhanceNoVncDom();
}

function clearPrefetchedCreds(rfb) {
    if (!rfb || rfb === prefetchedCredRfb) {
        prefetchedCredRfb = null;
        prefetchedCredPromise = null;
    }
}

function clearSsoRfbCreds(rfb) {
    clearPrefetchedCreds(rfb);
    try {
        if (rfb && typeof rfb === "object" && "_rfbCredentials" in rfb) {
            rfb._rfbCredentials = {};
        }
    } catch (_) {}
    if (rfb && rfb === ssoAttemptedRfb) {
        UI.reconnectPassword = null;
    }
}

async function isAdminSessionExpired() {
    let ctrl = null;
    let t = null;
    try {
        if (typeof AbortController !== "undefined") {
            ctrl = new AbortController();
            t = setTimeout(() => { try { ctrl.abort(); } catch (_) {} }, 3500);
        }
        const res = await fetch("/panel/api/auth/session", {
            method: "GET",
            credentials: "same-origin",
            cache: "no-store",
            headers: { "Accept": "application/json" },
            signal: ctrl ? ctrl.signal : undefined
        });
        return res.status === 401;
    } catch (_) {
        return false;
    } finally {
        if (t !== null) clearTimeout(t);
    }
}

async function fetchSsoVncPassword() {
    let ctrl = null;
    let timer = null;
    try {
        if (typeof AbortController !== "undefined") {
            ctrl = new AbortController();
            timer = setTimeout(() => { try { ctrl.abort(); } catch (_) {} }, SSO_FETCH_TIMEOUT_MS);
        }
        const signal = ctrl ? ctrl.signal : undefined;
        const sessRes = await fetch("/panel/api/auth/session", {
            method: "GET",
            credentials: "same-origin",
            cache: "no-store",
            headers: { "Accept": "application/json" },
            signal
        });
        if (sessRes.status === 401) {
            return { password: null, status: 401, permanent: true };
        }
        if (!sessRes.ok) {
            return { password: null, status: sessRes.status, permanent: false };
        }
        const sessData = await sessRes.json().catch(() => null);
        const csrf = sessData && typeof sessData.csrf_token === "string"
            ? sessData.csrf_token
            : "";
        if (!csrf) {
            return { password: null, status: sessRes.status, permanent: false };
        }
        const credRes = await fetch("/panel/api/auth/vnc-credential", {
            method: "POST",
            credentials: "same-origin",
            cache: "no-store",
            headers: {
                "Accept": "application/json",
                "Content-Type": "application/json",
                "X-CSRF-Token": csrf
            },
            body: "{}",
            signal
        });
        if (credRes.status === 401) {
            return { password: null, status: 401, permanent: true };
        }
        if (credRes.status === 404) {
            return { password: null, status: 404, permanent: true };
        }
        if (!credRes.ok) {
            return { password: null, status: credRes.status, permanent: false };
        }
        const credData = await credRes.json().catch(() => null);
        if (credData && credData.ok && typeof credData.password === "string" && credData.password.length > 0) {
            return { password: credData.password, status: 200, permanent: false };
        }
        return { password: null, status: credRes.status, permanent: false };
    } catch (_) {
        return { password: null, status: 0, permanent: false };
    } finally {
        if (timer !== null) clearTimeout(timer);
    }
}

function scheduleAutoRetry(delayMs, msg) {
    clearConnectTimers();
    customTransitionMsg = msg;
    origUpdateVisualState.call(UI, "reconnecting");
    localizeTransitionText("reconnecting");
    syncTabIdentity("reconnecting");
    retryTimer = setTimeout(() => {
        retryTimer = null;
        if (userDisconnected || UI.connected) return;
        const idx = autoConnectAttempt + 1;
        customTransitionMsg = "正在重试连接远程桌面（" + idx + "/" + MAX_AUTO_CONNECT_ATTEMPTS + "）…";
        UI.connect(null, UI.reconnectPassword);
    }, delayMs);
}

function handleAutoRetryAfterFailure(wasTimeout) {
    clearConnectTimers();
    if (userDisconnected) {
        customTransitionMsg = "";
        origDisconnectFinished.call(UI, { detail: { clean: true } });
        syncTabIdentity("disconnected");
        return;
    }
    const allowRetry = UI.getSetting("reconnect", false) === true && !ssoFailedOnce;
    autoConnectAttempt += 1;
    if (allowRetry && autoConnectAttempt < MAX_AUTO_CONNECT_ATTEMPTS) {
        const nextIdx = autoConnectAttempt + 1;
        const msg = wasTimeout
            ? "连接握手超时，正在自动重试（" + nextIdx + "/" + MAX_AUTO_CONNECT_ATTEMPTS + "）…"
            : "连接异常中断，正在自动重试（" + nextIdx + "/" + MAX_AUTO_CONNECT_ATTEMPTS + "）…";
        scheduleAutoRetry(wasTimeout ? 280 : 600, msg);
        return;
    }
    customTransitionMsg = "";
    UI.connected = false;
    UI.rfb = undefined;
    const prevInhibit = UI.inhibitReconnect;
    UI.inhibitReconnect = true;
    origDisconnectFinished.call(UI, { detail: { clean: false } });
    UI.inhibitReconnect = prevInhibit;
    UI.showStatus(
        wasTimeout ? "连接握手多次超时，请检查代理链路或点击重新连接" : "无法连接到远程桌面，请点击重新连接",
        "error"
    );
    syncTabIdentity("disconnected");
}

function abortStalledConnect(activeRfb) {
    if (UI.rfb !== activeRfb || UI.connected || userDisconnected || abandonedRfbs.has(activeRfb)) {
        return;
    }
    clearConnectTimers();
    clearPrefetchedCreds(activeRfb);
    watchdogAbortingRfb = activeRfb;
    try {
        activeRfb.disconnect();
    } catch (_) {}
    if (watchdogAbortingRfb === activeRfb) {
        watchdogForceTimer = setTimeout(() => {
            watchdogForceTimer = null;
            if (watchdogAbortingRfb === activeRfb) {
                watchdogAbortingRfb = null;
                abandonedRfbs.add(activeRfb);
                if (UI.rfb === activeRfb) {
                    UI.rfb = undefined;
                }
                handleAutoRetryAfterFailure(true);
            }
        }, 350);
    }
}

UI.connect = function fpSsoConnect(event, password) {
    if (typeof UI.rfb !== "undefined") {
        return;
    }
    clearConnectTimers();
    clearPrefetchedCreds();
    if (event) {
        autoConnectAttempt = 0;
        ssoFailedOnce = false;
        customTransitionMsg = "";
    }
    userDisconnected = false;
    try {
        if (typeof UI.getSetting === "function" && UI.getSetting("resize") === "remote") {
            if (typeof UI.updateSetting === "function") {
                UI.updateSetting("resize", "scale");
            } else {
                const resizeEl = document.getElementById("noVNC_setting_resize");
                if (resizeEl) resizeEl.value = "scale";
            }
            try {
                localStorage.setItem("resize", "scale");
                localStorage.removeItem("noVNC_setting_resize");
            } catch (_) {}
        }
        if (window.location && typeof window.location.search === "string" && /([?&])resize=remote(?=&|$)/.test(window.location.search)) {
            if (window.history && typeof window.history.replaceState === "function") {
                window.history.replaceState(null, "", buildNextUrl());
            }
        }
    } catch (_) {}
    const res = origConnect.call(UI, event, password);
    const activeRfb = UI.rfb;
    if (activeRfb) {
        if (!password && !ssoFailedOnce) {
            prefetchedCredRfb = activeRfb;
            prefetchedCredPromise = fetchSsoVncPassword().catch(() => ({ password: null, status: 0, permanent: false }));
        } else {
            clearPrefetchedCreds();
        }
        watchdogTimer = setTimeout(() => {
            watchdogTimer = null;
            if (UI.rfb !== activeRfb || UI.connected || userDisconnected || abandonedRfbs.has(activeRfb)) {
                return;
            }
            const sockState = getSocketState(activeRfb);
            if (sockState === "connecting" || sockState === "closing" || sockState === "closed" || sockState === "unknown") {
                abortStalledConnect(activeRfb);
            } else if (sockState === "open") {
                overallTimer = setTimeout(() => {
                    overallTimer = null;
                    abortStalledConnect(activeRfb);
                }, Math.max(2000, OVERALL_CONNECT_TIMEOUT_MS - HANDSHAKE_STALL_MS));
            } else {
                abortStalledConnect(activeRfb);
            }
        }, HANDSHAKE_STALL_MS);
    }
    return res;
};

UI.disconnect = function fpSsoDisconnect() {
    userDisconnected = true;
    if (watchdogAbortingRfb && watchdogAbortingRfb !== UI.rfb) {
        abandonedRfbs.add(watchdogAbortingRfb);
    }
    watchdogAbortingRfb = null;
    clearConnectTimers();
    clearPrefetchedCreds();
    customTransitionMsg = "";
    return origDisconnect.call(UI);
};

UI.cancelReconnect = function fpSsoCancelReconnect() {
    userDisconnected = true;
    if (watchdogAbortingRfb && watchdogAbortingRfb !== UI.rfb) {
        abandonedRfbs.add(watchdogAbortingRfb);
    }
    watchdogAbortingRfb = null;
    clearConnectTimers();
    clearPrefetchedCreds();
    customTransitionMsg = "";
    return origCancelReconnect.call(UI);
};

UI.updateDesktopName = function fpUpdateDesktopName(e) {
    UI.desktopName = FP_BRAND_TITLE;
    if (typeof origUpdateDesktopName === "function") {
        // Skip appending container hostname / "- noVNC" to document.title
    }
    syncTabIdentity();
};

UI.updateVisualState = function fpUpdateVisualState(state) {
    const res = origUpdateVisualState.call(UI, state);
    localizeTransitionText(state);
    syncTabIdentity(state);
    return res;
};

UI.showStatus = function fpShowStatus(text, statusType, time) {
    const cleanText = formatStatusText(text);
    const effectiveType = (cleanText === "远程桌面已断开" && (!statusType || statusType === "normal")) ? "warn" : statusType;
    const effectiveTime = (time === undefined && (!effectiveType || effectiveType === "normal" || cleanText === "远程桌面已断开")) ? 2200 : time;
    return origShowStatus.call(UI, cleanText, effectiveType, effectiveTime);
};

UI.credentials = async function fpSsoCredentials(e) {
    const evTarget = (e && e.target) ? e.target : null;
    if (evTarget && (abandonedRfbs.has(evTarget) || (UI.rfb && evTarget !== UI.rfb))) {
        return;
    }
    const activeRfb = UI.rfb;
    if (!activeRfb || userDisconnected || abandonedRfbs.has(activeRfb) || activeRfb === watchdogAbortingRfb) {
        return;
    }
    const types = (e && e.detail && Array.isArray(e.detail.types)) ? e.detail.types : [];
    const wantsPasswordOnly = types.includes("password") && !types.includes("username");

    if (!wantsPasswordOnly || ssoFailedOnce || ssoAttemptedRfb === activeRfb) {
        clearConnectTimers();
        clearPrefetchedCreds(activeRfb);
        return origCredentials.call(UI, e);
    }

    ssoAttemptedRfb = activeRfb;
    const inflight = (prefetchedCredRfb === activeRfb) ? prefetchedCredPromise : null;
    clearPrefetchedCreds(activeRfb);
    let res = inflight ? await inflight : null;
    if (userDisconnected || UI.rfb !== activeRfb || abandonedRfbs.has(activeRfb) || activeRfb === watchdogAbortingRfb) {
        return;
    }
    if ((!res || !res.password) && !(res && res.permanent)) {
        res = await fetchSsoVncPassword();
        if (userDisconnected || UI.rfb !== activeRfb || abandonedRfbs.has(activeRfb) || activeRfb === watchdogAbortingRfb) {
            return;
        }
    }
    if (res && res.status === 401) {
        abandonedRfbs.add(activeRfb);
        clearConnectTimers();
        clearSsoRfbCreds(activeRfb);
        UI.connected = false;
        UI.rfb = undefined;
        try {
            activeRfb.disconnect();
        } catch (_) {}
        redirectToPanelLogin("登录会话已过期，正在跳转登录…");
        return;
    }
    let pw = (res && typeof res.password === "string" && res.password.length > 0) ? res.password : null;
    if (pw) {
        try {
            activeRfb.sendCredentials({ password: pw });
            UI.reconnectPassword = null;
        } catch (_) {
            pw = null;
            if (!userDisconnected && UI.rfb === activeRfb && !abandonedRfbs.has(activeRfb)) {
                clearConnectTimers();
                return origCredentials.call(UI, e);
            }
            return;
        }
        pw = null;
        return;
    }
    pw = null;
    if (!userDisconnected && UI.rfb === activeRfb && !abandonedRfbs.has(activeRfb)) {
        clearConnectTimers();
        return origCredentials.call(UI, e);
    }
};

UI.connectFinished = function fpSsoConnectFinished(e) {
    const evTarget = (e && e.target) ? e.target : null;
    if (evTarget && (abandonedRfbs.has(evTarget) || (UI.rfb && evTarget !== UI.rfb))) {
        return;
    }
    if (watchdogAbortingRfb && (evTarget === watchdogAbortingRfb || UI.rfb === watchdogAbortingRfb)) {
        return;
    }
    clearConnectTimers();
    autoConnectAttempt = 0;
    watchdogAbortingRfb = null;
    customTransitionMsg = "";
    ssoFailedOnce = false;
    UI.desktopName = FP_BRAND_TITLE;
    clearSsoRfbCreds(UI.rfb);
    const res = origConnectFinished.call(UI, e);
    syncTabIdentity("connected");
    return res;
};

UI.securityFailed = function fpSsoSecurityFailed(e) {
    const evTarget = (e && e.target) ? e.target : null;
    if (evTarget && (abandonedRfbs.has(evTarget) || (UI.rfb && evTarget !== UI.rfb))) {
        return;
    }
    if (watchdogAbortingRfb && (evTarget === watchdogAbortingRfb || UI.rfb === watchdogAbortingRfb)) {
        return;
    }
    clearConnectTimers();
    if (UI.rfb && UI.rfb === ssoAttemptedRfb) {
        ssoFailedOnce = true;
    }
    clearSsoRfbCreds(UI.rfb);
    return origSecurityFailed.call(UI, e);
};

UI.disconnectFinished = function fpSsoDisconnectFinished(e) {
    const evTarget = (e && e.target) ? e.target : null;
    if (evTarget && (abandonedRfbs.has(evTarget) || (UI.rfb && evTarget !== UI.rfb))) {
        return;
    }
    const activeRfb = UI.rfb;
    const wasConnected = UI.connected;
    const isWatchdogAbort = Boolean(watchdogAbortingRfb && (evTarget === watchdogAbortingRfb || activeRfb === watchdogAbortingRfb));
    if (watchdogForceTimer !== null) {
        clearTimeout(watchdogForceTimer);
        watchdogForceTimer = null;
    }
    clearConnectTimers();
    clearSsoRfbCreds(activeRfb);

    if (isWatchdogAbort) {
        const abortedRfb = watchdogAbortingRfb;
        watchdogAbortingRfb = null;
        if (abortedRfb) {
            abandonedRfbs.add(abortedRfb);
        }
        UI.connected = false;
        UI.rfb = undefined;
        handleAutoRetryAfterFailure(true);
        return;
    }

    if (!wasConnected && !userDisconnected && e && e.detail && e.detail.clean === false) {
        UI.connected = false;
        UI.rfb = undefined;
        isAdminSessionExpired().then((expired) => {
            if (userDisconnected || UI.connected || UI.rfb) {
                return;
            }
            if (expired) {
                redirectToPanelLogin("登录会话已过期，正在跳转登录…");
                return;
            }
            handleAutoRetryAfterFailure(false);
        });
        return;
    }

    customTransitionMsg = "";
    const res = origDisconnectFinished.call(UI, e);
    syncTabIdentity(UI.connected ? "connected" : (UI.reconnectCallback ? "reconnecting" : "disconnected"));

    if (wasConnected && !userDisconnected) {
        isAdminSessionExpired().then((expired) => {
            if (!expired || userDisconnected || UI.connected) {
                return;
            }
            redirectToPanelLogin("登录会话已注销，正在跳转登录…");
        });
    }
    return res;
};
