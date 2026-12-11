const PLATFORM_OPTIONS = [
  { value: 'windows', label: 'Windows', sub: '桌面端' },
  { value: 'macos', label: 'macOS', sub: 'Apple' },
  { value: 'linux', label: 'Linux', sub: '桌面端' }
];

const DPR_BASE_OPTIONS = [
  { value: '1', sub: '标准桌面 (100%)' },
  { value: '1.25', sub: '笔记本默认 (125%)' },
  { value: '1.5', sub: '高分缩放 (150%)' }
];

const MEDIA_MODE_OPTIONS = [
  { value: 'fake', label: '模拟桌面三件套 (推荐)', sub: '无物理声卡容器下返回标准外设列表，仍需弹窗授权' },
  { value: 'none', label: '禁用媒体外设', sub: '不启用模拟设备并默认拒绝摄像头与麦克风访问' },
  { value: 'real', label: '透传物理外设', sub: '不添加模拟参数，直通容器挂载的真实硬件设备' }
];

const WINSIZE_OPTIONS = [
  { value: 'maximized', sub: '最大化 · 填满桌面' },
  { value: '1440x900', sub: '窗口化 · 16:10 宽屏' },
  { value: '1366x768', sub: '窗口化 · 经典笔记本' },
  { value: '1280x800', sub: '窗口化 · 紧凑 16:10' },
  { value: '1280x720', sub: '窗口化 · 720p' },
  { value: '1600x900', sub: '窗口化 · 大屏窗口' }
];

const LANG_OPTIONS = [
  { value: 'en-US', sub: '英语 · 美国' },
  { value: 'en-GB', sub: '英语 · 英国' },
  { value: 'zh-CN', sub: '简体中文' },
  { value: 'zh-TW', sub: '繁体中文 · 台湾' },
  { value: 'zh-HK', sub: '繁体中文 · 香港' },
  { value: 'ja-JP', sub: '日语 · 日本' },
  { value: 'ko-KR', sub: '韩语 · 韩国' },
  { value: 'de-DE', sub: '德语 · 德国' },
  { value: 'fr-FR', sub: '法语 · 法国' },
  { value: 'es-ES', sub: '西班牙语 · 西班牙' },
  { value: 'pt-BR', sub: '葡萄牙语 · 巴西' },
  { value: 'ru-RU', sub: '俄语 · 俄罗斯' }
];

const TZ_OPTIONS = [
  { value: 'UTC', sub: '协调世界时 · UTC+0' },
  { value: 'America/New_York', sub: '纽约 · UTC-5' },
  { value: 'America/Chicago', sub: '芝加哥 · UTC-6' },
  { value: 'America/Los_Angeles', sub: '洛杉矶 · UTC-8' },
  { value: 'America/Sao_Paulo', sub: '圣保罗 · UTC-3' },
  { value: 'Europe/London', sub: '伦敦 · UTC+0' },
  { value: 'Europe/Madrid', sub: '马德里 · UTC+1' },
  { value: 'Europe/Paris', sub: '巴黎 · UTC+1' },
  { value: 'Europe/Berlin', sub: '柏林 · UTC+1' },
  { value: 'Europe/Amsterdam', sub: '阿姆斯特丹 · UTC+1' },
  { value: 'Asia/Shanghai', sub: '上海 / 北京 · UTC+8' },
  { value: 'Asia/Hong_Kong', sub: '香港 · UTC+8' },
  { value: 'Asia/Taipei', sub: '台北 · UTC+8' },
  { value: 'Asia/Singapore', sub: '新加坡 · UTC+8' },
  { value: 'Asia/Tokyo', sub: '东京 · UTC+9' },
  { value: 'Asia/Seoul', sub: '首尔 · UTC+9' },
  { value: 'Australia/Sydney', sub: '悉尼 · UTC+10' }
];

let popState = { kind: null, items: [], hlIdx: -1 };
let routeOptions = [];

const SWATCH_FALLBACK = [
  { key: 'blue', hex: '#2563EB', label: '蓝' },
  { key: 'emerald', hex: '#059669', label: '绿' },
  { key: 'amber', hex: '#D97706', label: '琥珀' },
  { key: 'violet', hex: '#7C3AED', label: '紫' },
  { key: 'rose', hex: '#E11D48', label: '玫红' },
  { key: 'cyan', hex: '#0891B2', label: '青' },
  { key: 'indigo', hex: '#4F46E5', label: '靛蓝' },
  { key: 'teal', hex: '#0D9488', label: '松石' }
];

const ENDPOINTS = [
  { m: 'GET', p: '/profiles', d: '列出所有已授权环境（含 tags 标签、可用态、活动标签页摘要、租约与挂起状态，支持 ?tag= 筛选）' },
  { m: 'POST', p: '/profiles/claim', d: '池化原子申领空闲已授权环境（支持按 tags 标签筛选）并返回租约 Capability URL' },
  { m: 'GET', p: '/profiles/<env_id>', d: '查询单个已授权环境详情、标签、视口尺寸及打开的标签页列表 tabs[]' },
  { m: 'POST', p: '/profiles/<env_id>/claim', d: '指定环境申领独占或只读巡检租约（另有 /renew、/release）' },
  { m: 'CDP', p: '/l/<lease_id>/p/<env_id>/json/version', d: '绑定租约直连指定环境 CDP（防并发互踩，支持只读巡检沙箱）' },
  { m: 'CDP', p: '/p/<env_id>/json/version', d: '按环境 ID 独立直连 CDP（单客户端兼容，空闲态自动放行）' },
  { m: 'POST', p: '/profiles/<env_id>/handoff', d: '挂起当前环境并冻结 CDP；提醒但不自动抢焦点' },
  { m: 'GET', p: '/profiles/<env_id>/wait-resume', d: '长轮询等待人工在管理员 Web 控制台完成接管恢复（resume 仅限管理员控制台触发）' },
  { m: 'POST', p: '/profiles/<env_id>/start', d: '启动指定已授权环境（另有 /stop、/restart、/focus、/activate）' }
];

let state = {
  profiles: [],
  palette: SWATCH_FALLBACK,
  agent_active_id: null,
  public_gateway_url: '',
  desktop_screen: { width: 1920, height: 1080, taskbar_height: 40 }
};
let curView = 'envs';
let statusFilter = 'all';
let tagFilters = [];
let tagMatchMode = 'and';
let editingId = null;
let editingTags = [];
let proxyDirty = false;
let pickedColor = 'blue';
let menuTargetId = null;
let csrfToken = '';
let isAuthed = false;
let pollTimer = null;
let handoffPollBusy = false;
let handoffInboxSignature = "";
let handoffPendingCount = 0;
let authEpoch = 0;

function esc(v) {
  return String(v == null ? '' : v)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

let toastTimer = null;
function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('show'), 2400);
}

function syncPageTitle() {
  if (!isAuthed) {
    document.title = '登录 · 指纹控制台';
    return;
  }
  const title = (curView === 'api') ? '指纹控制台 · 网关接口' : '指纹控制台';
  document.title = (handoffPendingCount ? '(' + handoffPendingCount + ' 待接管) ' : '') + title;
}

function toggleLoginPw() {
  const inp = document.getElementById('loginPwInput');
  const btn = document.getElementById('btnTogglePw');
  if (!inp || !btn) return;
  const show = inp.type === 'password';
  inp.type = show ? 'text' : 'password';
  btn.title = show ? '隐藏密码' : '显示密码';
  btn.setAttribute('aria-label', btn.title);
  btn.innerHTML = show
    ? '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><path d="M2 2l12 12"/><path d="M6.4 6.5a2 2 0 0 0 2.8 2.8"/><path d="M4.2 4.6C2.6 5.6 1.5 8 1.5 8s2.4 4 6.5 4c1.3 0 2.4-.4 3.4-1"/><path d="M9.9 4.3A7 7 0 0 1 14.5 8s-.9 1.6-2.4 2.7"/></svg>'
    : '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><path d="M1.5 8s2.4-4 6.5-4 6.5 4 6.5 4-2.4 4-6.5 4-6.5-4-6.5-4z"/><circle cx="8" cy="8" r="1.8"/></svg>';
}

function enterLoginView(errMsg = '') {
  isAuthed = false;
  authEpoch += 1;
  handoffInboxSignature = '';
  handoffPendingCount = 0;
  const inbox = document.getElementById('handoffInbox');
  if (inbox) inbox.hidden = true;
  csrfToken = '';
  state.profiles = [];
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
  closeRowMenu();
  closeEditor();
  document.getElementById('tbody').innerHTML = '';
  document.getElementById('appShell').style.display = 'none';
  document.getElementById('loginGate').style.display = 'flex';
  document.getElementById('loginErr').textContent = errMsg || '';
  const hasNext = Boolean(getSafeNextUrl());
  const btn = document.getElementById('btnLoginSubmit');
  if (btn) btn.textContent = hasNext ? '登录并进入远程桌面' : '登录控制台';
  syncPageTitle();
  setTimeout(() => {
    const inp = document.getElementById('loginPwInput');
    if (inp) inp.focus();
  }, 40);
}

function enterAppShell(newCsrf) {
  isAuthed = true;
  if (newCsrf) csrfToken = newCsrf;
  document.getElementById('loginErr').textContent = '';
  document.getElementById('loginGate').style.display = 'none';
  document.getElementById('appShell').style.display = 'flex';
  syncPageTitle();
  if (!pollTimer) {
    void pollHandoffInbox();
    pollTimer = setInterval(() => {
      if (isAuthed) void pollHandoffInbox();
      if (isAuthed && !editingId && !menuTargetId) loadProfiles();
    }, 4000);
  }
}

async function api(path, opts = {}) {
  const clean = path.replace(/^\//, '');
  const method = String(opts.method || 'GET').toUpperCase();
  const headers = Object.assign({ 'Content-Type': 'application/json' }, opts.headers || {});
  if (csrfToken && (method === 'POST' || method === 'PATCH' || method === 'PUT' || method === 'DELETE')) {
    headers['X-CSRF-Token'] = csrfToken;
  }
  const res = await fetch('./' + clean, Object.assign({ credentials: 'same-origin' }, opts, { method, headers }));
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && clean !== 'api/auth/login') {
    enterLoginView('登录会话已失效，请重新登录');
    throw new Error(data.error || '请先登录');
  }
  if (!res.ok) throw new Error(data.error || ('请求失败 (' + res.status + ')'));
  return data;
}

function getSafeNextUrl() {
  try {
    const params = new URLSearchParams(window.location.search || '');
    const raw = (params.get('next') || '').trim();
    if (!raw || raw.length > 1024) return null;
    if (!raw.startsWith('/') || raw.startsWith('//')) return null;
    if (raw.includes('\\') || /[\x00-\x1f\x7f]/.test(raw)) return null;
    const lower = raw.toLowerCase();
    if (lower.includes('%0d') || lower.includes('%0a') || lower.includes('%5c')) return null;
    const parsed = new URL(raw, window.location.origin);
    if (parsed.origin !== window.location.origin) return null;
    const p = parsed.pathname || '/';
    if (p === '/panel' || p.startsWith('/panel/')) return null;
    if (p === window.location.pathname && !parsed.search && !parsed.hash) return null;
    return parsed.pathname + parsed.search + parsed.hash;
  } catch (_) {
    return null;
  }
}

async function submitLogin(ev) {
  ev.preventDefault();
  const pwInput = document.getElementById('loginPwInput');
  const errEl = document.getElementById('loginErr');
  const btn = document.getElementById('btnLoginSubmit');
  const pw = pwInput.value;
  if (!pw) return;
  const nextUrl = getSafeNextUrl();
  const prevLabel = btn.textContent;
  btn.disabled = true;
  btn.textContent = nextUrl ? '正在进入远程桌面…' : '正在验证…';
  errEl.textContent = '';
  let navigating = false;
  try {
    const r = await api('api/auth/login', {
      method: 'POST',
      body: JSON.stringify({ password: pw })
    });
    pwInput.value = '';
    if (nextUrl) {
      navigating = true;
      window.location.replace(nextUrl);
      return;
    }
    enterAppShell(r.csrf_token || '');
    await loadProfiles();
  } catch (e) {
    errEl.textContent = e.message || '管理员登录失败';
  } finally {
    if (!navigating) {
      btn.disabled = false;
      btn.textContent = prevLabel;
    }
  }
}

async function doLogout() {
  try {
    await api('api/auth/logout', { method: 'POST', body: '{}' });
  } catch (_) {}
  enterLoginView('');
  toast('已安全退出');
}

function applyProfilesPayload(data) {
  if (!data || typeof data !== 'object') return;
  state.profiles = data.profiles || [];
  if (Array.isArray(data.palette) && data.palette.length) state.palette = data.palette;
  if (data.desktop_screen && data.desktop_screen.width && data.desktop_screen.height) {
    state.desktop_screen = data.desktop_screen;
  }
  state.agent_active_id = data.agent_active_id || null;
  if (data.public_gateway_url) state.public_gateway_url = data.public_gateway_url;
  render();
}

const FP_BOOT = __FP_BOOT_JSON__;

async function bootstrapAuth() {
  if (FP_BOOT && FP_BOOT.authenticated === true) {
    const nextUrl = getSafeNextUrl();
    if (nextUrl) {
      window.location.replace(nextUrl);
      return;
    }
    enterAppShell(FP_BOOT.csrf_token || '');
    if (FP_BOOT.initial_data) {
      applyProfilesPayload(FP_BOOT.initial_data);
    } else {
      await loadProfiles();
    }
    return;
  }
  if (FP_BOOT && FP_BOOT.authenticated === false) {
    enterLoginView('');
    return;
  }
  try {
    const res = await fetch('./api/auth/session', {
      method: 'GET',
      credentials: 'same-origin',
      headers: { 'Accept': 'application/json' }
    });
    if (res.ok) {
      const data = await res.json().catch(() => ({}));
      if (data && data.authenticated) {
        const nextUrl = getSafeNextUrl();
        if (nextUrl) {
          window.location.replace(nextUrl);
          return;
        }
        enterAppShell(data.csrf_token || '');
        await loadProfiles();
        return;
      }
    }
  } catch (_) {}
  enterLoginView('');
}

async function pollHandoffInbox() {
  if (!isAuthed || handoffPollBusy) return;
  handoffPollBusy = true;
  const epoch = authEpoch;
  try {
    const data = await api('api/handoffs');
    if (!isAuthed || epoch !== authEpoch) return;
    const items = Array.isArray(data.items) ? data.items : [];
    const signature = JSON.stringify([data.total, items]);
    if (signature === handoffInboxSignature) return;
    handoffInboxSignature = signature;
    handoffPendingCount = Number(data.total) || items.length;
    syncPageTitle();
    const inbox = document.getElementById('handoffInbox');
    const status = document.getElementById('handoffInboxStatus');
    const list = document.getElementById('handoffInboxItems');
    if (!inbox || !status || !list) return;
    inbox.hidden = !items.length;
    status.textContent = items.length ? '待人工接管：' + (data.total || items.length) + ' 个工作区' : '';
    list.replaceChildren();
    for (const item of items) {
      const row = document.createElement('div');
      row.className = 'handoff-inbox-actions';
      const open = document.createElement('button');
      open.type = 'button';
      open.className = 'btn btn-sm';
      open.textContent = '打开 ' + item.env_id + ' · ' + (item.reason_label || '待处理');
      open.addEventListener('click', () => doAct(item.env_id, 'focus'));
      row.append(open);
      if (item.handoff_id) {
        const done = document.createElement('button');
        done.type = 'button';
        done.className = 'btn btn-sm btn-primary';
        done.textContent = '完成接管';
        done.setAttribute('aria-label', '完成 ' + item.env_id + ' 的人工接管');
        done.addEventListener('click', async () => {
          done.disabled = true;
          try { await doAct(item.env_id, 'resume', item.handoff_id); }
          finally { done.disabled = false; }
        });
        row.append(done);
      }
      list.append(row);
    }
  } catch {
    // The existing profile list remains a fallback during rollout or a
    // transient connection failure. Don't interrupt the active editor.
  } finally {
    handoffPollBusy = false;
  }
}

async function loadProfiles(manual = false) {
  try {
    const data = await api('api/profiles', { method: 'GET', headers: {} });
    applyProfilesPayload(data);
    if (manual) toast('列表已刷新');
  } catch (e) {
    toast(e.message);
  }
}

function switchView(v) {
  curView = (v === 'api') ? 'api' : 'envs';
  document.querySelectorAll('.nav-item[data-view]').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.view === curView);
  });
  const isApi = (curView === 'api');
  document.getElementById('tableView').style.display = isApi ? 'none' : 'block';
  document.getElementById('filterBar').style.display = isApi ? 'none' : 'flex';
  document.getElementById('apiView').classList.toggle('active', isApi);
  document.getElementById('searchBoxWrap').style.display = isApi ? 'none' : 'inline-flex';
  syncPageTitle();
  render();
}

function setStatusFilter(f) {
  statusFilter = (f === 'running' || f === 'agent') ? f : 'all';
  document.querySelectorAll('.seg-tab[data-status]').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.status === statusFilter);
  });
  render();
}

function toggleTagFilter(tag) {
  const clean = String(tag || '').trim();
  if (!clean) {
    tagFilters = [];
    tagMatchMode = 'and';
  } else {
    const low = clean.toLowerCase();
    const idx = tagFilters.findIndex(t => t.toLowerCase() === low);
    if (idx >= 0) {
      tagFilters.splice(idx, 1);
    } else {
      tagFilters.push(clean);
    }
  }
  render();
}

function toggleTagMatchMode() {
  tagMatchMode = (tagMatchMode === 'or') ? 'and' : 'or';
  render();
}

function clearAllFilters() {
  statusFilter = 'all';
  tagFilters = [];
  tagMatchMode = 'and';
  const qi = document.getElementById('qInput');
  if (qi) qi.value = '';
  document.querySelectorAll('.seg-tab[data-status]').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.status === 'all');
  });
  render();
}

function collectAllTags(profiles) {
  const counts = new Map();
  const labels = new Map();
  (profiles || []).forEach(p => {
    (Array.isArray(p.tags) ? p.tags : []).forEach(t => {
      const clean = String(t || '').trim();
      if (!clean) return;
      const k = clean.toLowerCase();
      if (!labels.has(k)) labels.set(k, clean);
      counts.set(k, (counts.get(k) || 0) + 1);
    });
  });
  return Array.from(labels.entries()).map(([k, label]) => ({
    key: k,
    label,
    count: counts.get(k) || 0
  }));
}

function platLabel(p) {
  if (p === 'windows') return 'Windows';
  if (p === 'macos') return 'macOS';
  if (p === 'linux') return 'Linux';
  return p || '-';
}

function render() {
  const all = state.profiles;
  const runCnt = all.filter(p => p.running).length;
  const authList = all.filter(p => p.agent_enabled);

  const sbAll = document.getElementById('sbCntAll');
  if (sbAll) sbAll.textContent = all.length;
  document.getElementById('cntAll').textContent = all.length;
  document.getElementById('cntRun').textContent = runCnt;
  document.getElementById('cntAgent').textContent = authList.length;
  document.getElementById('sbDefaultRoute').textContent = state.agent_active_id || '未设置';

  if (curView === 'api') {
    document.getElementById('viewTitle').textContent = '网关接口';
    document.getElementById('viewMeta').textContent = '受控 CDP 协议兼容层';
    renderApiView(authList);
    return;
  }

  document.getElementById('viewTitle').textContent = '浏览环境';

  // Render dynamic multi-select tag filter pills in right-pane filter bar
  const allTagItems = collectAllTags(all);
  const validTagKeys = new Set(allTagItems.map(it => it.key));
  tagFilters = tagFilters.filter(t => validTagKeys.has(t.toLowerCase()));
  const activeTagSet = new Set(tagFilters.map(t => t.toLowerCase()));
  const tagStrip = document.getElementById('tagFilterStrip');
  if (tagStrip) {
    if (!allTagItems.length) {
      tagStrip.innerHTML = '';
    } else {
      const modeBtn = (tagFilters.length >= 2)
        ? '<button type="button" class="tag-mode-btn" onclick="toggleTagMatchMode()" ' +
          'title="点击切换多选匹配方式：全部满足（交集） / 任一满足（并集）">' +
          (tagMatchMode === 'or' ? '任一满足' : '全部满足') + '</button>'
        : '';
      const pills = allTagItems.map(it => {
        const isAct = activeTagSet.has(it.key);
        return (
          '<button type="button" class="tag-filter-btn' + (isAct ? ' active' : '') + '" ' +
          'aria-pressed="' + (isAct ? 'true' : 'false') + '" ' +
          'data-tag="' + esc(it.label) + '" ' +
          'onclick="toggleTagFilter(this.dataset.tag)">' +
            '<span>#' + esc(it.label) + '</span>' +
            '<span class="tag-filter-cnt">' + it.count + '</span>' +
          '</button>'
        );
      }).join('');
      const clrBtn = tagFilters.length
        ? '<button type="button" class="tag-clear-btn" onclick="toggleTagFilter(\'\')">' +
          (tagFilters.length > 1 ? ('清除 (' + tagFilters.length + ')') : '清除') + '</button>'
        : '';
      tagStrip.innerHTML = '<span class="tag-filter-lbl">标签</span>' + modeBtn + pills + clrBtn;
    }
  }

  const q = (document.getElementById('qInput').value || '').trim().toLowerCase();
  const rows = all.filter(p => {
    if (statusFilter === 'running' && !p.running) return false;
    if (statusFilter === 'agent' && !p.agent_enabled) return false;
    const pTags = Array.isArray(p.tags) ? p.tags : [];
    if (activeTagSet.size) {
      const pTagSet = new Set(pTags.map(t => String(t).toLowerCase()));
      if (tagMatchMode === 'or') {
        let hit = false;
        for (const k of activeTagSet) {
          if (pTagSet.has(k)) { hit = true; break; }
        }
        if (!hit) return false;
      } else {
        for (const k of activeTagSet) {
          if (!pTagSet.has(k)) return false;
        }
      }
    }
    if (!q) return true;
    const hay = [p.id, p.name, pTags.join(' '), p.platform, p.lang, p.timezone, p.proxy_masked].join(' ').toLowerCase();
    return hay.includes(q);
  });

  const hasFilter = Boolean(statusFilter !== 'all' || tagFilters.length || q);
  const metaParts = [all.length + ' 个环境', runCnt + ' 个运行中'];
  if (hasFilter) {
    metaParts.push('当前显示 ' + rows.length + ' 个');
  }
  document.getElementById('viewMeta').textContent = metaParts.join(' · ');

  const tbody = document.getElementById('tbody');
  if (!rows.length) {
    const resetHtml = hasFilter
      ? ' <button type="button" class="btn btn-sm" style="margin-left:8px" onclick="clearAllFilters()">清空筛选</button>'
      : '';
    tbody.innerHTML = '<tr class="empty-row"><td colspan="6">没有符合当前筛选条件的浏览器环境' + resetHtml + '</td></tr>';
    return;
  }

  tbody.innerHTML = rows.map(p => {
    const pTags = Array.isArray(p.tags) ? p.tags : [];
    const rowTagHtml = pTags.length
      ? '<span class="row-tags">' + pTags.map(t => {
          const isAct = activeTagSet.has(String(t).toLowerCase());
          return '<button type="button" class="row-tag' + (isAct ? ' active' : '') + '" data-tag="' + esc(t) + '" onclick="event.stopPropagation();toggleTagFilter(this.dataset.tag)" title="点击添加/取消标签 #' + esc(t) + ' 筛选（支持多选）">#' + esc(t) + '</button>';
        }).join('') + '</span>'
      : '';

    const tags = [];
    if (p.protected) tags.push('<span class="tag-plain">主目录</span>');
    if (p.auto_start) tags.push('<span class="tag-plain">自启</span>');
    if (p.proxy_apply_status === 'relay_error') {
      tags.push('<span class="tag-plain tag-danger" title="' + esc(p.proxy_error || '代理中继进程异常退出') + '">代理进程异常</span>');
    } else if (p.needs_restart || p.proxy_apply_status === 'pending_restart') {
      tags.push('<span class="tag-plain tag-warn">配置待重启生效</span>');
    }
    if (p.handoff && p.handoff.state === 'pending') {
      const hLbl = p.handoff.reason_label ? ('待人工 · ' + p.handoff.reason_label) : '待人工处理';
      tags.push('<span class="tag-plain tag-danger" title="' + esc(p.handoff.message || hLbl) + '">' + esc(hLbl) + '</span>');
    } else if (p.availability === 'leased' && p.lease) {
      tags.push('<span class="tag-plain tag-lease" title="独占租约: ' + esc(p.lease.owner) + '">AI · ' + esc(p.lease.owner) + '</span>');
    } else if (p.availability === 'verifying') {
      tags.push('<span class="tag-plain tag-lease">巡检中</span>');
    } else if (p.availability === 'busy_implicit') {
      tags.push('<span class="tag-plain tag-lease" title="单客户端无租约直连活跃会话">AI · 直连</span>');
    }

    const statusHtml = p.running
      ? '<span class="status-wrap"><span class="dot dot-on"></span><span class="st-on">运行中</span><span class="st-tabs mono">' + (p.tabs_count || 0) + ' 页</span></span>'
      : '<span class="status-wrap"><span class="dot dot-off"></span><span class="st-off">已停止</span></span>';

    let proxyHtml = '<div class="cell-secondary" style="margin-top:0">本机直连</div>';
    if (p.proxy_apply_status === 'relay_error') {
      const dispPx = p.applied_proxy_masked || p.proxy_masked || '本地中继';
      proxyHtml = '<div class="cell-primary mono" title="' + esc(dispPx) + '">' + esc(dispPx) + '</div><div class="cell-secondary" style="color:var(--danger)">代理进程异常</div>';
    } else if (p.proxy_apply_status === 'pending_restart') {
      if (p.has_proxy) {
        proxyHtml = '<div class="cell-primary mono" title="' + esc(p.proxy_masked) + '">' + esc(p.proxy_masked) + '</div><div class="cell-secondary" style="color:var(--amber)">配置待重启生效</div>';
      } else {
        proxyHtml = '<div class="cell-primary">待切回本机直连</div><div class="cell-secondary" style="color:var(--amber)">原代理维持中 · 待重启生效</div>';
      }
    } else if (p.proxy_apply_status === 'applied') {
      proxyHtml = '<div class="cell-primary mono" title="' + esc(p.proxy_masked) + '">' + esc(p.proxy_masked) + '</div><div class="cell-secondary" style="color:#047857">代理已生效</div>';
    } else if (p.has_proxy) {
      proxyHtml = '<div class="cell-primary mono" title="' + esc(p.proxy_masked) + '">' + esc(p.proxy_masked) + '</div><div class="cell-secondary">已配置 · 启动后生效</div>';
    }

    const poolOk = p.pool_eligible !== false;
    const isDef = p.agent_enabled && poolOk && (p.id === state.agent_active_id);
    const modeBadge = p.agent_enabled
      ? '<button type="button" class="pool-pill' + (poolOk ? '' : ' explicit-only') + '" ' +
        'title="' + (poolOk ? '当前允许自动派号；点击切换为“仅点名使用”以保护重要大号' : '当前已保护（仅点名使用，自动派号会跳过）；点击恢复加入自动池') + '" ' +
        'onclick="togglePoolMode(\'' + esc(p.id) + '\', ' + (poolOk ? 'false' : 'true') + ')">' +
        (poolOk ? (isDef ? '自动池·默认' : '自动池') : '仅点名') +
        '</button>'
      : '';
    const permHtml =
      '<div class="perm-wrap">' +
        '<label class="switch" title="切换 Agent 控制权限">' +
          '<input type="checkbox" ' + (p.agent_enabled ? 'checked' : '') + ' onchange="togglePerm(\'' + esc(p.id) + '\', this.checked)">' +
          '<span class="switch-track"></span>' +
        '</label>' +
        modeBadge +
      '</div>';

    const resumeBtn = (p.handoff && p.handoff.state === 'pending')
      ? '<button class="btn btn-sm btn-primary" data-handoff-id="' + esc(p.handoff.handoff_id || '') + '" onclick="doAct(\'' + esc(p.id) + '\', \'resume\', this.dataset.handoffId)">完成接管</button>'
      : '';
    const actBtns = resumeBtn + (p.running
      ? '<button class="btn btn-sm" onclick="doAct(\'' + esc(p.id) + '\', \'focus\')">置顶</button>' +
        '<button class="btn btn-sm btn-danger-hover" onclick="doAct(\'' + esc(p.id) + '\', \'stop\')">停止</button>'
      : '<button class="btn btn-sm" onclick="doAct(\'' + esc(p.id) + '\', \'start\')">启动</button>');

    const dispMetaParts = [];
    if (p.dpr && Math.abs(Number(p.dpr) - 1) > 0.001) dispMetaParts.push(String(p.dpr) + 'x');
    if (p.window_size && p.window_size !== 'maximized') {
      const effWs = p.effective_window_size || p.window_size;
      dispMetaParts.push(p.window_clamped ? (effWs + ' (已适配)') : effWs);
    }
    if (p.media_device_mode && p.media_device_mode !== 'fake') {
      dispMetaParts.push(p.media_device_mode === 'none' ? '禁外设' : '真外设');
    }
    if (p.canvas_noise === true) {
      dispMetaParts.push('Canvas噪点');
    }
    const dispMetaSuffix = dispMetaParts.length ? (' · ' + dispMetaParts.join(' · ')) : '';

    return (
      '<tr>' +
        '<td>' +
          '<div class="env-cell">' +
            '<span class="color-bar" style="background:' + esc(p.color_hex || '#2563EB') + '"></span>' +
            '<div class="env-main">' +
              '<div class="env-title-row">' +
                '<button type="button" class="env-name-btn" onclick="openEditor(\'' + esc(p.id) + '\')">' + esc(p.name) + '</button>' +
                tags.join('') +
              '</div>' +
              '<div class="env-sub-row"><span class="env-id-txt mono">' + esc(p.id) + '</span>' + rowTagHtml + '</div>' +
            '</div>' +
          '</div>' +
        '</td>' +
        '<td>' + statusHtml + '</td>' +
        '<td>' +
          '<div class="cell-primary">' + esc(platLabel(p.platform)) + ' · <span class="mono">' + esc(p.lang) + esc(dispMetaSuffix) + '</span></div>' +
          '<div class="cell-secondary mono">' + esc(p.seed) + ' · ' + esc(p.timezone) + '</div>' +
        '</td>' +
        '<td>' + proxyHtml + '</td>' +
        '<td>' + permHtml + '</td>' +
        '<td>' +
          '<div class="row-actions">' +
            actBtns +
            '<button type="button" class="btn-icon" onclick="openRowMenu(event, \'' + esc(p.id) + '\')" title="更多操作">···</button>' +
          '</div>' +
        '</td>' +
      '</tr>'
    );
  }).join('');
}

function renderApiView(authList) {
  document.getElementById('apiAuthCnt').textContent = authList.length + ' / ' + state.profiles.length;
  document.getElementById('apiDefTarget').textContent = state.agent_active_id || '无';
  if (state.public_gateway_url) document.getElementById('apiPubUrl').textContent = state.public_gateway_url;

  const sel = document.getElementById('defRouteSelect');
  const btn = document.getElementById('defRouteBtn');
  const lbl = document.getElementById('defRouteLabel');
  const poolAuthList = authList.filter(p => p.pool_eligible !== false);
  if (!poolAuthList.length) {
    routeOptions = [];
    sel.value = '';
    btn.disabled = true;
    lbl.textContent = authList.length ? '当前无自动池环境（均为仅点名）' : '当前无已授权环境';
  } else {
    routeOptions = poolAuthList.map(p => ({
      value: p.id,
      label: p.name + ' (' + p.id + ')',
      sub: p.running ? '运行中' : '已停止'
    }));
    btn.disabled = false;
    const picked = poolAuthList.find(p => p.id === state.agent_active_id) || poolAuthList[0];
    setDefRouteValue(picked.id);
  }

  document.getElementById('epTbody').innerHTML = ENDPOINTS.map(ep =>
    '<tr>' +
      '<td><span class="mth">' + esc(ep.m) + '</span></td>' +
      '<td class="mono">' + esc(ep.p) + '</td>' +
      '<td style="color:var(--fg-2)">' + esc(ep.d) + '</td>' +
      '<td style="text-align:right"><button class="btn btn-sm" onclick="copyText(\'' + esc(ep.p) + '\')">复制</button></td>' +
    '</tr>'
  ).join('');
}

async function copyText(txt) {
  try {
    await navigator.clipboard.writeText(txt);
    toast('已复制: ' + txt);
  } catch (_) {
    toast(txt);
  }
}

async function saveDefaultRoute() {
  const val = document.getElementById('defRouteSelect').value;
  if (!val) return;
  await doAct(val, 'activate');
}

async function togglePerm(id, enabled) {
  try {
    await api('api/profiles/' + encodeURIComponent(id), {
      method: 'PATCH',
      body: JSON.stringify({ agent_enabled: enabled })
    });
    toast(enabled ? ('已开启 ' + id + ' 的 Agent 权限') : ('已关闭 ' + id + ' 的 Agent 权限'));
    await loadProfiles();
  } catch (e) {
    toast(e.message);
    await loadProfiles();
  }
}

async function togglePoolMode(id, poolEligible) {
  closeRowMenu();
  try {
    await api('api/profiles/' + encodeURIComponent(id), {
      method: 'PATCH',
      body: JSON.stringify({ pool_eligible: Boolean(poolEligible) })
    });
    toast(poolEligible ? ('已允许 ' + id + ' 加入自动派号池') : ('已将 ' + id + ' 设为“仅点名使用”（自动派号将跳过）'));
    await loadProfiles();
  } catch (e) {
    toast(e.message);
    await loadProfiles();
  }
}

function syncPoolRowState() {
  const agEl = document.getElementById('fAgent');
  const rowEl = document.getElementById('poolToggleRow');
  if (rowEl && agEl) {
    rowEl.style.opacity = agEl.checked ? '1' : '0.5';
  }
}

async function doAct(id, action, occurrence = "") {
  closeRowMenu();
  const tips = {
    start: '正在启动 ' + id + '...',
    stop: '正在停止 ' + id + '...',
    restart: '正在重启 ' + id + '...',
    focus: '已打开 ' + id + ' 窗口',
    activate: '已将 ' + id + ' 设为默认路由',
    resume: '已完成接管并恢复 ' + id,
    'force-release': '已释放 ' + id + ' 的租约锁',
    'open-check': '已在 ' + id + ' 中打开自检页'
  };
  try {
    if (action === 'resume' && !occurrence) {
      toast('请刷新并确认当前接管请求后重试');
      return;
    }
    const body = action === 'resume' ? JSON.stringify({ handoff_id: occurrence }) : '{}';
    const result = await api('api/profiles/' + encodeURIComponent(id) + '/' + action, { method: 'POST', body });
    if (action === 'focus' && result.ok === false) {
      toast('当前无法打开该窗口，请确认工作区仍在运行');
    } else if (tips[action]) {
      toast(tips[action]);
    }
    if (action === 'resume' || action === 'focus') void pollHandoffInbox();
    await loadProfiles();
  } catch (e) {
    toast(e.message);
    if (action === 'resume') void pollHandoffInbox();
  }
}

async function removeEnv(id) {
  closeRowMenu();
  const p = state.profiles.find(x => x.id === id);
  if (!p) return;
  if (!confirm('确认永久删除环境“' + p.name + ' (' + id + ')”及其独立缓存与 Cookie 目录？')) return;
  try {
    await api('api/profiles/' + encodeURIComponent(id), { method: 'DELETE' });
    toast('已删除 ' + id);
    await loadProfiles();
  } catch (e) {
    toast(e.message);
  }
}

/* Context Menu */
function openRowMenu(ev, id) {
  ev.stopPropagation();
  const p = state.profiles.find(x => x.id === id);
  if (!p) return;
  menuTargetId = id;
  const menu = document.getElementById('ctxMenu');

  const items = [];
  items.push('<button class="ctx-item" onclick="closeRowMenu();openEditor(\'' + esc(id) + '\')"><span>编辑配置</span></button>');
  items.push('<button class="ctx-item" onclick="doAct(\'' + esc(id) + '\', \'open-check\')"><span>打开指纹自检页</span></button>');
  if (p.handoff && p.handoff.state === 'pending') {
    items.push('<button class="ctx-item" data-handoff-id="' + esc(p.handoff.handoff_id || '') + '" onclick="doAct(\'' + esc(id) + '\', \'resume\', this.dataset.handoffId)"><span>完成人工接管</span></button>');
  }
  if (p.lease || p.availability === 'verifying' || p.availability === 'busy_implicit') {
    items.push('<button class="ctx-item" onclick="doAct(\'' + esc(id) + '\', \'force-release\')"><span>强制释放租约</span></button>');
  }
  if (p.running) {
    items.push('<button class="ctx-item" onclick="doAct(\'' + esc(id) + '\', \'restart\')"><span>重启浏览器进程</span></button>');
  }
  if (p.agent_enabled) {
    const curPool = p.pool_eligible !== false;
    items.push(
      '<button class="ctx-item" onclick="togglePoolMode(\'' + esc(id) + '\', ' + (curPool ? 'false' : 'true') + ')">' +
      '<span>' + (curPool ? '设为仅点名使用' : '恢复加入自动派号池') + '</span></button>'
    );
    if (curPool && p.id !== state.agent_active_id) {
      items.push('<button class="ctx-item" onclick="doAct(\'' + esc(id) + '\', \'activate\')"><span>设为默认网关路由</span></button>');
    }
  }
  if (!p.protected) {
    items.push('<div class="ctx-sep"></div>');
    items.push('<button class="ctx-item danger" onclick="removeEnv(\'' + esc(id) + '\')"><span>删除环境</span></button>');
  }
  menu.innerHTML = items.join('');
  menu.classList.add('open');

  const rect = ev.currentTarget.getBoundingClientRect();
  const mw = 172;
  const mh = menu.offsetHeight || 150;
  let left = rect.right - mw;
  let top = rect.bottom + 4;
  if (left < 8) left = 8;
  if (top + mh > window.innerHeight - 8) top = rect.top - mh - 4;
  menu.style.left = left + 'px';
  menu.style.top = top + 'px';
}

function closeRowMenu() {
  document.getElementById('ctxMenu').classList.remove('open');
  menuTargetId = null;
}

/* Custom Select & Searchable Combobox Popover */
const CHK_SVG = '<svg class="fp-pop-chk" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polyline points="3.5,8.5 6.5,11.5 12.5,4.8"/></svg>';

function setPlatformValue(val) {
  const clean = PLATFORM_OPTIONS.some(o => o.value === val) ? val : 'windows';
  document.getElementById('fPlatform').value = clean;
  const opt = PLATFORM_OPTIONS.find(o => o.value === clean);
  document.getElementById('fPlatformLabel').textContent = opt ? opt.label : clean;
}

function getDprOptions() {
  const ds = state.desktop_screen || { width: 1920, height: 1080, taskbar_height: 40 };
  const bw = Number(ds.width) || 1920;
  const bh = Number(ds.height) || 1080;
  return DPR_BASE_OPTIONS.map(o => {
    const d = Number(o.value);
    const sw = Math.round(bw / d);
    const sh = Math.round(bh / d);
    return { value: o.value, label: Number(d).toFixed(d === 1 ? 1 : (d === 1.5 ? 1 : 2)) + 'x · ' + sw + '×' + sh, sub: o.sub };
  });
}

function updateDisplayHint() {
  const hint = document.getElementById('displayHint');
  if (!hint) return;
  const ds = state.desktop_screen || { width: 1920, height: 1080, taskbar_height: 40 };
  const bw = Number(ds.width) || 1920;
  const bh = Number(ds.height) || 1080;
  const tbh = Number(ds.taskbar_height != null ? ds.taskbar_height : 40);
  const dpr = Number(document.getElementById('fDpr').value || '1') || 1;
  const scrW = Math.round(bw / dpr);
  const scrH = Math.round(bh / dpr);
  const workW = Math.round(bw / dpr);
  const workH = Math.round(Math.max(480, bh - tbh) / dpr);
  const rawWs = (document.getElementById('fWinSize').value || '').trim().toLowerCase();
  const m = rawWs.match(/^(\d{3,4})\s*[x,*]\s*(\d{3,4})$/);
  if (m) {
    const rw = Number(m[1]), rh = Number(m[2]);
    const ew = Math.min(rw, workW), eh = Math.min(rh, workH);
    if (ew !== rw || eh !== rh) {
      hint.textContent = '屏幕 ' + scrW + '×' + scrH + ' (可用 ' + workW + '×' + workH + ')：请求窗口 ' + rw + '×' + rh + ' 超出可用区，实际将以 ' + ew + '×' + eh + ' 启动';
      hint.style.color = 'var(--amber)';
      return;
    }
    hint.textContent = '屏幕 ' + scrW + '×' + scrH + ' (可用 ' + workW + '×' + workH + ') · 实际窗口 ' + ew + '×' + eh + '（原生缩放，0 JS 钩子）';
    hint.style.color = '';
    return;
  }
  hint.textContent = '屏幕 ' + scrW + '×' + scrH + ' (可用 ' + workW + '×' + workH + ') · 最大化满屏启动（原生缩放，0 JS 钩子）';
  hint.style.color = '';
}

function setDprValue(val) {
  const num = Number(val);
  const opts = getDprOptions();
  const opt = opts.find(o => Math.abs(Number(o.value) - num) < 0.001) || opts[0];
  document.getElementById('fDpr').value = opt.value;
  document.getElementById('fDprLabel').textContent = opt.label;
  updateDisplayHint();
}

function setMediaModeValue(val) {
  const opt = MEDIA_MODE_OPTIONS.find(o => o.value === val) || MEDIA_MODE_OPTIONS[0];
  document.getElementById('fMediaMode').value = opt.value;
  document.getElementById('fMediaModeLabel').textContent = opt.label;
}

function setDefRouteValue(val) {
  const opt = routeOptions.find(o => o.value === val) || routeOptions[0];
  document.getElementById('defRouteSelect').value = opt ? opt.value : '';
  document.getElementById('defRouteLabel').textContent = opt ? opt.label : '当前无已授权环境';
}

function getPopAnchor(kind) {
  if (kind === 'lang') return document.getElementById('comboLang');
  if (kind === 'tz') return document.getElementById('comboTz');
  if (kind === 'winsize') return document.getElementById('comboWinSize');
  if (kind === 'platform') return document.getElementById('fPlatformBtn');
  if (kind === 'dpr') return document.getElementById('fDprBtn');
  if (kind === 'media') return document.getElementById('fMediaModeBtn');
  if (kind === 'route') return document.getElementById('defRouteBtn');
  return null;
}

function closePopMenu() {
  const menu = document.getElementById('fpPopMenu');
  if (menu) menu.classList.remove('open');
  ['comboLang', 'comboTz', 'comboWinSize', 'fPlatformBtn', 'fDprBtn', 'fMediaModeBtn', 'defRouteBtn'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.classList.remove('open');
  });
  popState = { kind: null, items: [], hlIdx: -1 };
}

function positionPopMenu(anchor, minW, alignRight) {
  const menu = document.getElementById('fpPopMenu');
  const rect = anchor.getBoundingClientRect();
  const w = Math.min(Math.max(rect.width, minW || 0), window.innerWidth - 16);
  menu.style.width = w + 'px';
  menu.classList.add('open');

  const mh = Math.min(menu.offsetHeight || 240, 244);
  const spaceBelow = window.innerHeight - rect.bottom - 10;
  const spaceAbove = rect.top - 10;
  let top = (spaceBelow >= mh || spaceBelow >= spaceAbove)
    ? (rect.bottom + 5)
    : Math.max(8, rect.top - mh - 5);
  let left = alignRight ? (rect.right - w) : rect.left;
  if (left + w > window.innerWidth - 8) left = window.innerWidth - w - 8;
  if (left < 8) left = 8;
  menu.style.left = left + 'px';
  menu.style.top = top + 'px';
}

function renderPopMenu(kind, items, currentVal, monoVal, minW, alignRight) {
  const anchor = getPopAnchor(kind);
  if (!anchor) return;
  closeRowMenu();
  ['comboLang', 'comboTz', 'comboWinSize', 'fPlatformBtn', 'fDprBtn', 'fMediaModeBtn', 'defRouteBtn'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.classList.toggle('open', el === anchor);
  });

  const curLower = String(currentVal || '').trim().toLowerCase();
  let selIdx = items.findIndex(it => String(it.value).toLowerCase() === curLower);
  popState = { kind, items, hlIdx: selIdx >= 0 ? selIdx : (items.length ? 0 : -1) };

  const menu = document.getElementById('fpPopMenu');
  if (!items.length) {
    menu.innerHTML = '<div class="fp-pop-empty">无匹配预设，可直接输入自定义值</div>';
  } else {
    menu.innerHTML = '<div class="fp-pop-list">' + items.map((it, idx) => {
      const isSel = String(it.value).toLowerCase() === curLower;
      const cls = 'fp-pop-item' + (isSel ? ' selected' : '') + (idx === popState.hlIdx ? ' hl' : '');
      const valText = it.label || it.value;
      return (
        '<button type="button" class="' + cls + '" data-idx="' + idx + '" ' +
        'onmousedown="event.preventDefault()" ' +
        'onmouseenter="setPopHighlight(' + idx + ')" ' +
        'onclick="selectPopItem(' + idx + ')">' +
          '<span class="fp-pop-main">' +
            '<span class="fp-pop-val' + (monoVal ? ' mono' : '') + '">' + esc(valText) + '</span>' +
            (it.sub ? '<span class="fp-pop-sub">' + esc(it.sub) + '</span>' : '') +
          '</span>' +
          CHK_SVG +
        '</button>'
      );
    }).join('') + '</div>';
  }

  positionPopMenu(anchor, minW, alignRight);
  if (selIdx >= 0) {
    const selBtn = menu.querySelector('.fp-pop-item[data-idx="' + selIdx + '"]');
    if (selBtn) selBtn.scrollIntoView({ block: 'nearest' });
  }
}

function setPopHighlight(idx) {
  popState.hlIdx = idx;
  const menu = document.getElementById('fpPopMenu');
  if (!menu) return;
  menu.querySelectorAll('.fp-pop-item').forEach((el, i) => {
    el.classList.toggle('hl', i === idx);
  });
}

function selectPopItem(idx) {
  const it = popState.items[idx];
  const kind = popState.kind;
  if (!it || !kind) return;
  if (kind === 'lang') {
    document.getElementById('fLang').value = it.value;
  } else if (kind === 'tz') {
    document.getElementById('fTz').value = it.value;
  } else if (kind === 'winsize') {
    document.getElementById('fWinSize').value = it.value;
    updateDisplayHint();
  } else if (kind === 'platform') {
    setPlatformValue(it.value);
  } else if (kind === 'dpr') {
    setDprValue(it.value);
  } else if (kind === 'media') {
    setMediaModeValue(it.value);
  } else if (kind === 'route') {
    setDefRouteValue(it.value);
  }
  closePopMenu();
}

function openComboMenu(kind, filterMode) {
  const inputId = kind === 'lang' ? 'fLang' : (kind === 'tz' ? 'fTz' : 'fWinSize');
  const input = document.getElementById(inputId);
  const src = kind === 'lang' ? LANG_OPTIONS : (kind === 'tz' ? TZ_OPTIONS : WINSIZE_OPTIONS);
  const cur = (input.value || '').trim();
  const q = filterMode ? cur.toLowerCase() : '';
  let list = src;
  if (q) {
    list = src.filter(o =>
      o.value.toLowerCase().includes(q) || (o.sub && o.sub.toLowerCase().includes(q))
    );
    if (cur && !src.some(o => o.value.toLowerCase() === q)) {
      list = list.concat([{ value: cur, label: cur, sub: '使用自定义值' }]);
    }
  }
  const minW = (kind === 'tz') ? 276 : (kind === 'winsize' ? 236 : 228);
  renderPopMenu(kind, list, cur, true, minW, kind === 'tz' || kind === 'winsize');
}

function toggleComboMenu(ev, kind) {
  ev.stopPropagation();
  if (popState.kind === kind) {
    closePopMenu();
    return;
  }
  const inputId = kind === 'lang' ? 'fLang' : (kind === 'tz' ? 'fTz' : 'fWinSize');
  const input = document.getElementById(inputId);
  input.focus();
  openComboMenu(kind, false);
}

function toggleSelectMenu(ev, kind) {
  ev.stopPropagation();
  if (popState.kind === kind) {
    closePopMenu();
    return;
  }
  if (kind === 'platform') {
    const cur = document.getElementById('fPlatform').value || 'windows';
    renderPopMenu('platform', PLATFORM_OPTIONS, cur, false, 190, false);
  } else if (kind === 'dpr') {
    const cur = document.getElementById('fDpr').value || '1';
    renderPopMenu('dpr', getDprOptions(), cur, false, 232, false);
  } else if (kind === 'media') {
    const cur = document.getElementById('fMediaMode').value || 'fake';
    renderPopMenu('media', MEDIA_MODE_OPTIONS, cur, false, 310, false);
  } else if (kind === 'route') {
    if (!routeOptions.length) return;
    const cur = document.getElementById('defRouteSelect').value || '';
    renderPopMenu('route', routeOptions, cur, false, 268, false);
  }
}

function handlePopKeydown(ev) {
  if (!popState.kind) {
    if (ev.key === 'ArrowDown') {
      const id = ev.target && ev.target.id;
      if (id === 'fLang') { ev.preventDefault(); openComboMenu('lang', false); }
      else if (id === 'fTz') { ev.preventDefault(); openComboMenu('tz', false); }
      else if (id === 'fWinSize') { ev.preventDefault(); openComboMenu('winsize', false); }
    }
    return;
  }
  if (ev.key === 'ArrowDown') {
    ev.preventDefault();
    if (!popState.items.length) return;
    const next = (popState.hlIdx + 1) % popState.items.length;
    setPopHighlight(next);
    const el = document.querySelector('#fpPopMenu .fp-pop-item[data-idx="' + next + '"]');
    if (el) el.scrollIntoView({ block: 'nearest' });
  } else if (ev.key === 'ArrowUp') {
    ev.preventDefault();
    if (!popState.items.length) return;
    const prev = (popState.hlIdx <= 0 ? popState.items.length - 1 : popState.hlIdx - 1);
    setPopHighlight(prev);
    const el = document.querySelector('#fpPopMenu .fp-pop-item[data-idx="' + prev + '"]');
    if (el) el.scrollIntoView({ block: 'nearest' });
  } else if (ev.key === 'Enter') {
    if (popState.hlIdx >= 0 && popState.items[popState.hlIdx]) {
      ev.preventDefault();
      selectPopItem(popState.hlIdx);
    }
  } else if (ev.key === 'Escape') {
    ev.preventDefault();
    ev.stopPropagation();
    closePopMenu();
  } else if (ev.key === 'Tab') {
    closePopMenu();
  }
}

/* Drawer Editor */
function renderSwatches() {
  const wrap = document.getElementById('swatchWrap');
  wrap.innerHTML = state.palette.map(c =>
    '<button type="button" class="swatch' + (c.key === pickedColor ? ' active' : '') + '" ' +
    'style="background:' + esc(c.hex) + '" title="' + esc(c.label) + '" ' +
    'onclick="selectSwatch(\'' + esc(c.key) + '\')"></button>'
  ).join('');
}

function selectSwatch(k) {
  pickedColor = k;
  renderSwatches();
}

function rollSeed() {
  document.getElementById('fSeed').value = Math.floor(100000000 + Math.random() * 899999999);
}

/* Drawer Tag Chip Editor */
function normalizeTagText(raw) {
  return String(raw || '').trim().replace(/^#+/, '').trim().slice(0, 24);
}

function renderEditorTags() {
  const chipsEl = document.getElementById('tagChips');
  if (chipsEl) {
    chipsEl.innerHTML = editingTags.map((t, i) =>
      '<span class="tag-chip">' +
        '<span class="tag-chip-txt">#' + esc(t) + '</span>' +
        '<button type="button" class="tag-chip-x" onclick="event.stopPropagation();removeEditorTag(' + i + ')" title="移除标签" aria-label="移除标签">×</button>' +
      '</span>'
    ).join('');
  }
  const suggestEl = document.getElementById('tagSuggest');
  if (suggestEl) {
    const curSet = new Set(editingTags.map(t => t.toLowerCase()));
    const avail = collectAllTags(state.profiles).filter(it => !curSet.has(it.key)).slice(0, 8);
    if (!avail.length) {
      suggestEl.innerHTML = '';
    } else {
      suggestEl.innerHTML = '<span class="tag-suggest-lbl">常用标签:</span>' + avail.map(it =>
        '<button type="button" class="tag-suggest-btn" data-tag="' + esc(it.label) + '" onclick="addEditorTag(this.dataset.tag)">+ #' + esc(it.label) + '</button>'
      ).join('');
    }
  }
}

function addEditorTag(raw) {
  const parts = String(raw || '').split(/[,，\n]+/);
  let added = false;
  for (const part of parts) {
    const clean = normalizeTagText(part);
    if (!clean) continue;
    if (editingTags.some(t => t.toLowerCase() === clean.toLowerCase())) continue;
    if (editingTags.length >= 12) {
      toast('单个环境最多设置 12 个标签');
      break;
    }
    editingTags.push(clean);
    added = true;
  }
  if (added) renderEditorTags();
  return added;
}

function removeEditorTag(idx) {
  editingTags.splice(idx, 1);
  renderEditorTags();
}

function commitPendingTagInput() {
  const inp = document.getElementById('fTagInput');
  if (!inp) return;
  const val = inp.value;
  if (val && val.trim()) {
    addEditorTag(val);
    inp.value = '';
  }
}

function handleTagInputKeydown(ev) {
  const inp = ev.target;
  if (ev.key === 'Enter' || ev.key === ',' || ev.key === '，') {
    ev.preventDefault();
    if (inp.value && inp.value.trim()) {
      addEditorTag(inp.value);
      inp.value = '';
    }
  } else if (ev.key === 'Backspace' && !inp.value && editingTags.length) {
    editingTags.pop();
    renderEditorTags();
  }
}

function openEditor(id) {
  closePopMenu();
  editingId = id;
  proxyDirty = false;
  const fb = document.getElementById('proxyFeedback');
  fb.className = 'proxy-feedback';
  fb.textContent = '';

  const fId = document.getElementById('fId');
  const tagInp = document.getElementById('fTagInput');
  if (tagInp) tagInp.value = '';
  if (!id) {
    document.getElementById('drawerTitle').textContent = '新建环境';
    const idx = state.profiles.length + 1;
    document.getElementById('fName').value = '工作区 ' + String(idx).padStart(2, '0');
    fId.value = '';
    fId.disabled = false;
    pickedColor = state.palette[(idx - 1) % state.palette.length].key;
    editingTags = [];
    setPlatformValue('windows');
    rollSeed();
    document.getElementById('fLang').value = 'en-US';
    document.getElementById('fTz').value = 'UTC';
    document.getElementById('fWinSize').value = 'maximized';
    setDprValue(1);
    setMediaModeValue('fake');
    const cnElNew = document.getElementById('fCanvasNoise');
    if (cnElNew) cnElNew.checked = Boolean(state.default_canvas_noise);
    document.getElementById('fProxy').value = '';
    document.getElementById('fAgent').checked = false;
    const peNew = document.getElementById('fPoolEligible');
    if (peNew) peNew.checked = true;
    document.getElementById('fAutoStart').checked = false;
  } else {
    const p = state.profiles.find(x => x.id === id);
    if (!p) return;
    document.getElementById('drawerTitle').textContent = '编辑环境 · ' + p.id;
    document.getElementById('fName').value = p.name || '';
    fId.value = p.id;
    fId.disabled = true;
    pickedColor = p.color || 'blue';
    editingTags = Array.isArray(p.tags) ? p.tags.slice() : [];
    setPlatformValue(p.platform || 'windows');
    document.getElementById('fSeed').value = p.seed;
    document.getElementById('fLang').value = p.lang || 'en-US';
    document.getElementById('fTz').value = p.timezone || 'UTC';
    document.getElementById('fWinSize').value = p.window_size || 'maximized';
    setDprValue(p.dpr || 1);
    setMediaModeValue(p.media_device_mode || 'fake');
    const cnElEdit = document.getElementById('fCanvasNoise');
    if (cnElEdit) cnElEdit.checked = Boolean(p.canvas_noise);
    document.getElementById('fProxy').value = p.proxy_masked || '';
    document.getElementById('fAgent').checked = !!p.agent_enabled;
    const peEdit = document.getElementById('fPoolEligible');
    if (peEdit) peEdit.checked = p.pool_eligible !== false;
    document.getElementById('fAutoStart').checked = !!p.auto_start;
  }
  syncPoolRowState();
  renderSwatches();
  renderEditorTags();
  document.getElementById('drawerBackdrop').classList.add('open');
  document.getElementById('drawer').classList.add('open');
  setTimeout(() => document.getElementById('fName').focus(), 60);
}

function closeEditor() {
  closePopMenu();
  document.getElementById('drawerBackdrop').classList.remove('open');
  document.getElementById('drawer').classList.remove('open');
  editingId = null;
  editingTags = [];
  proxyDirty = false;
}

async function checkProxy() {
  const raw = document.getElementById('fProxy').value.trim();
  const fb = document.getElementById('proxyFeedback');
  const btn = document.getElementById('btnProxyTest');
  if (!raw) {
    fb.className = 'proxy-feedback show';
    fb.textContent = '未填写代理，将使用宿主机网络直连。';
    return;
  }
  btn.disabled = true;
  fb.className = 'proxy-feedback show';
  fb.textContent = '正在检测代理连通性...';
  try {
    const reqBody = editingId ? (proxyDirty ? { env_id: editingId, proxy: raw } : { env_id: editingId }) : { proxy: raw };
    const r = await api('api/test-proxy', { method: 'POST', body: JSON.stringify(reqBody) });
    if (r.ok) {
      fb.className = 'proxy-feedback show ok';
      fb.textContent = '连通正常 · 出口 ' + (r.exit_ip || r.exit_info || '已响应') + ' (' + r.latency_ms + ' ms)';
    } else {
      fb.className = 'proxy-feedback show err';
      fb.textContent = '连接失败：' + (r.error || '未知错误');
    }
  } catch (e) {
    fb.className = 'proxy-feedback show err';
    fb.textContent = '检测出错：' + e.message;
  } finally {
    btn.disabled = false;
  }
}

async function submitEditor(ev) {
  ev.preventDefault();
  commitPendingTagInput();
  const payload = {
    name: document.getElementById('fName').value.trim(),
    color: pickedColor,
    platform: document.getElementById('fPlatform').value,
    seed: Number(document.getElementById('fSeed').value),
    lang: document.getElementById('fLang').value.trim(),
    timezone: document.getElementById('fTz').value.trim(),
    dpr: Number(document.getElementById('fDpr').value || '1'),
    window_size: document.getElementById('fWinSize').value.trim() || 'maximized',
    media_device_mode: document.getElementById('fMediaMode').value || 'fake',
    canvas_noise: Boolean(document.getElementById('fCanvasNoise') && document.getElementById('fCanvasNoise').checked),
    tags: editingTags.slice(),
    agent_enabled: document.getElementById('fAgent').checked,
    pool_eligible: document.getElementById('fPoolEligible') ? document.getElementById('fPoolEligible').checked : true,
    auto_start: document.getElementById('fAutoStart').checked
  };
  if (!editingId || proxyDirty) {
    payload.proxy = document.getElementById('fProxy').value.trim();
  }
  const btn = document.getElementById('btnSaveEnv');
  btn.disabled = true;
  try {
    if (!editingId) {
      const cid = document.getElementById('fId').value.trim();
      if (cid) payload.id = cid;
      await api('api/profiles', { method: 'POST', body: JSON.stringify(payload) });
      toast('环境已创建');
    } else {
      await api('api/profiles/' + encodeURIComponent(editingId), { method: 'PATCH', body: JSON.stringify(payload) });
      toast('配置已保存');
    }
    closeEditor();
    await loadProfiles();
  } catch (e) {
    toast(e.message);
  } finally {
    btn.disabled = false;
  }
}

/* Global Listeners & Keyboard Shortcuts */
document.addEventListener('click', ev => {
  closeRowMenu();
  if (!ev.target || !ev.target.closest('.fp-combo, .fp-select-btn, .fp-pop')) {
    closePopMenu();
  }
});
window.addEventListener('resize', () => closePopMenu());
const drawerBodyEl = document.querySelector('.drawer-body');
if (drawerBodyEl) {
  drawerBodyEl.addEventListener('scroll', () => closePopMenu(), { passive: true });
}
document.addEventListener('keydown', ev => {
  if (!isAuthed) return;
  if (popState.kind && (ev.key === 'ArrowDown' || ev.key === 'ArrowUp' || ev.key === 'Enter' || ev.key === 'Escape' || ev.key === 'Tab')) {
    handlePopKeydown(ev);
    return;
  }
  if (!popState.kind && ev.key === 'ArrowDown' && ev.target && (ev.target.id === 'fLang' || ev.target.id === 'fTz' || ev.target.id === 'fWinSize')) {
    handlePopKeydown(ev);
    return;
  }
  const tag = (ev.target && ev.target.tagName) || '';
  const inField = (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT');
  if (ev.key === 'Escape') {
    closeRowMenu();
    closeEditor();
    if (inField) ev.target.blur();
  } else if (ev.key === '/' && !inField && curView !== 'api') {
    ev.preventDefault();
    document.getElementById('qInput').focus();
  }
});

if (getSafeNextUrl()) {
  const initBtn = document.getElementById('btnLoginSubmit');
  if (initBtn) initBtn.textContent = '登录并进入远程桌面';
}
bootstrapAuth();