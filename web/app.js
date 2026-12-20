/* ==========================================================================
   AgentLoom · 任务控制台 — application controller
   Zero build, zero external deps. Talks to the real /api/v1 control plane.
   `?mock=1` is an explicit offline visual-regression mode only.
   ========================================================================== */
(function () {
  'use strict';

  const G = window.LoomGraph;
  const esc = G.escapeHtml;
  const API = '/api/v1';

  // ── URL / token ──────────────────────────────────────────────────────────
  const params = new URLSearchParams(location.search);
  const MOCK = params.get('mock') === '1';
  const URL_RUN = params.get('run') || '';
  let TOKEN = '';
  try {
    TOKEN = params.get('token') || window.localStorage.getItem('agentloom_token') || window.localStorage.getItem('loom_token') || '';
  } catch (e) { TOKEN = params.get('token') || ''; }

  // ── Small utilities ──────────────────────────────────────────────────────
  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const has = (obj, key) => obj != null && Object.prototype.hasOwnProperty.call(obj, key);
  const TERMINAL = { completed: 1, failed: 1, cancelled: 1 };
  const isTerminal = (status) => !!TERMINAL[status];
  const ACTIVE_RUN = { queued: 1, running: 1, paused: 1, blocked: 1 };

  function hashStr(str) {
    let h = 5381;
    str = String(str == null ? '' : str);
    for (let i = 0; i < str.length; i++) h = ((h << 5) + h + str.charCodeAt(i)) | 0;
    return (h >>> 0).toString(36);
  }

  function fmtNum(n) {
    if (n == null || isNaN(Number(n))) return '—';
    return Number(n).toLocaleString('en-US');
  }

  function fmtCompact(n) {
    if (n == null || isNaN(Number(n))) return '—';
    n = Number(n);
    if (n < 1000) return String(Math.round(n));
    if (n < 10000) return (n / 1000).toFixed(1).replace(/\.0$/, '') + 'k';
    if (n < 1000000) return Math.round(n / 1000) + 'k';
    return (n / 1000000).toFixed(1).replace(/\.0$/, '') + 'M';
  }

  function fmtBytes(n) {
    if (n == null || isNaN(Number(n))) return '—';
    n = Number(n);
    if (n < 1024) return n + ' B';
    if (n < 1024 * 1024) return (n / 1024).toFixed(n < 10240 ? 1 : 0) + ' KB';
    return (n / 1024 / 1024).toFixed(1) + ' MB';
  }

  function fmtElapsed(ms) {
    ms = Math.max(0, Number(ms) || 0);
    if (ms < 1000) return (ms / 1000).toFixed(2) + 's';
    const total = Math.floor(ms / 1000);
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    const pad = (x) => String(x).padStart(2, '0');
    return pad(h) + ':' + pad(m) + ':' + pad(s);
  }

  function parseIso(value) {
    if (!value) return NaN;
    const t = Date.parse(value);
    return isNaN(t) ? NaN : t;
  }

  function fmtLocalTime(iso, withSeconds) {
    const t = parseIso(iso);
    if (isNaN(t)) return '—';
    const d = new Date(t);
    const pad = (x) => String(x).padStart(2, '0');
    return pad(d.getHours()) + ':' + pad(d.getMinutes()) + (withSeconds ? ':' + pad(d.getSeconds()) : '');
  }

  function fmtDateTime(iso) {
    const t = parseIso(iso);
    if (isNaN(t)) return '—';
    const d = new Date(t);
    const pad = (x) => String(x).padStart(2, '0');
    return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
  }

  function fmtRelative(iso) {
    const t = parseIso(iso);
    if (isNaN(t)) return '—';
    const diff = Math.max(0, clockNow() - t);
    const s = Math.floor(diff / 1000);
    if (s < 8) return '刚刚';
    if (s < 60) return s + ' 秒前';
    const m = Math.floor(s / 60);
    if (m < 60) return m + ' 分钟前';
    const h = Math.floor(m / 60);
    if (h < 24) return h + ' 小时前';
    const d = Math.floor(h / 24);
    if (d < 7) return d + ' 天前';
    return fmtDateTime(iso).slice(5, 16);
  }

  function shorten(id, max) {
    id = String(id == null ? '' : id);
    max = max || 14;
    if (id.length <= max) return id;
    return id.slice(0, max) + '…';
  }

  function errText(err) {
    if (!err) return '未知错误';
    if (err.name === 'ApiError' || err.code) {
      let out = err.message || '请求失败';
      if (err.code && err.code !== 'HTTP_ERROR' && !out.includes(err.code)) out += ' · ' + err.code;
      return out;
    }
    return err.message || String(err);
  }

  function cloneJson(v) { try { return JSON.parse(JSON.stringify(v)); } catch (e) { return v; } }

  function copyText(text, okMessage) {
    const done = () => toast(okMessage || '已复制到剪贴板', 'success', { ttl: 2200 });
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done).catch(() => fallbackCopy(text, done));
    } else fallbackCopy(text, done);
  }
  function fallbackCopy(text, done) {
    try {
      const ta = document.createElement('textarea');
      ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0'; ta.style.left = '-999px';
      document.body.appendChild(ta); ta.select();
      const ok = document.execCommand('copy');
      document.body.removeChild(ta);
      if (ok) done(); else toast('复制失败，请手动选择文本复制', 'error');
    } catch (e) { toast('复制失败，请手动选择文本复制', 'error'); }
  }

  // ── Icons (inline SVG, 24 viewBox) ──────────────────────────────────────
  const I = {
    plus: '<path d="M12 5v14M5 12h14"/>',
    close: '<path d="M6 6l12 12M18 6L6 18"/>',
    copy: '<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V5a2 2 0 0 1 2-2h10"/>',
    check: '<path d="M20 6L9 17l-5-5"/>',
    checkCircle: '<circle cx="12" cy="12" r="9"/><path d="M8 12.4l2.6 2.5 5.2-5.3"/>',
    alert: '<path d="M12 3.5l9.2 16H2.8z"/><path d="M12 9.5v4.6M12 17.2v.4"/>',
    alertCircle: '<circle cx="12" cy="12" r="9"/><path d="M12 7.5v5.4M12 16.3v.4"/>',
    info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5.4M12 7.6v.4"/>',
    chevronRight: '<path d="M9 5l7 7-7 7"/>',
    chevronDown: '<path d="M5 9l7 7 7-7"/>',
    arrowUpRight: '<path d="M7 17L17 7M8 7h9v9"/>',
    external: '<path d="M14 4h6v6M20 4l-9 9"/><path d="M18 13v5a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h5"/>',
    refresh: '<path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/>',
    lock: '<rect x="4.5" y="10" width="15" height="10.5" rx="2.2"/><path d="M8 10V7.5a4 4 0 0 1 8 0V10"/>',
    hand: '<path d="M8 12V5.6a1.6 1.6 0 0 1 3.2 0V11M11.2 11V4.6a1.6 1.6 0 0 1 3.2 0V11M14.4 11V5.8a1.6 1.6 0 0 1 3.2 0V14c0 4-2.6 6.8-6.2 6.8-2.4 0-3.9-1.2-5.2-3.2L3.6 14a1.7 1.7 0 0 1 2.6-2.1L8 13.4"/>',
    loop: '<path d="M17 2l3 3-3 3"/><path d="M4 11V9a4 4 0 0 1 4-4h12"/><path d="M7 22l-3-3 3-3"/><path d="M20 13v2a4 4 0 0 1-4 4H4"/>',
    gauge: '<path d="M4 16a9 9 0 1 1 16 0"/><path d="M12 13l3.5-3.5"/><circle cx="12" cy="14" r="1.6"/>',
    flag: '<path d="M5 21V4"/><path d="M5 4.8h12.2l-2.2 4 2.2 4H5"/>',
    clock: '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 1.8"/>',
    shield: '<path d="M12 3l8 3v6c0 4.5-3.4 7.7-8 9-4.6-1.3-8-4.5-8-9V6z"/><path d="M8.5 12.2l2.4 2.3 4.6-4.8"/>',
    send: '<path d="M3 11l18-7-7 18-2.5-8.5z"/><path d="M11.5 13.5L21 4"/>',
    book: '<path d="M4 5.5A2.5 2.5 0 0 1 6.5 3H20v15H6.5A2.5 2.5 0 0 0 4 20.5z"/><path d="M4 20.5A2.5 2.5 0 0 1 6.5 18H20v3H6.5A2.5 2.5 0 0 1 4 20.5z"/>',
    doc: '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5M9 13h6M9 17h4"/>',
    terminal: '<path d="M4 6l5 5-5 5M12 17h8"/>',
    arrowDown: '<path d="M12 5v14M6 13l6 6 6-6"/>',
    layers: '<path d="M12 3l9 5-9 5-9-5z"/><path d="M3 13l9 5 9-5"/>',
    spark: '<path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9z"/>',
    play: '<path d="M7 4.8v14.4a1 1 0 0 0 1.5.86l12-7.2a1 1 0 0 0 0-1.72l-12-7.2A1 1 0 0 0 7 4.8z"/>',
    pause: '<rect x="6" y="5" width="4" height="14" rx="1"/><rect x="14" y="5" width="4" height="14" rx="1"/>',
    xCircle: '<circle cx="12" cy="12" r="9"/><path d="M9 9l6 6M15 9l-6 6"/>',
    restart: '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/>',
    cpu: '<rect x="7" y="7" width="10" height="10" rx="2"/><path d="M9 3v4M15 3v4M9 17v4M15 17v4M3 9h4M3 15h4M17 9h4M17 15h4"/>'
  };
  function svg(name, size, cls) {
    size = size || 14;
    return '<svg class="' + (cls || '') + '" viewBox="0 0 24 24" width="' + size + '" height="' + size + '" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + (I[name] || '') + '</svg>';
  }

  // ── App state ────────────────────────────────────────────────────────────
  const state = {
    mock: MOCK,
    runs: [],
    runsById: new Map(),
    runFilter: 'all',
    runListLoaded: false,
    runListError: null,
    runListSig: '',
    selectedRunId: null,
    userNodeByRun: new Map(),
    snapshot: null,
    snapshots: new Map(),
    loadGen: 0,
    loadingRun: false,
    runError: null,
    meta: null,
    capabilities: null,
    metaError: '',
    workflows: [],
    workflowCache: new Map(),        // name -> {name, version, spec}
    // events
    events: [],
    eventBySeq: new Map(),
    lastSeq: 0,
    eventOrder: 'desc',
    sideTab: 'events',
    seenEventSeqs: new Set(),
    initialMaxSeq: 0,
    // detail panels
    ledgerFilter: 'all',
    attemptCollapsed: new Set(),
    attemptExpanded: new Set(),
    sideSig: '',
    graphSig: '',
    inspectorSig: '',
    ledgerSig: '',
    blockerSig: '',
    resultSig: '',
    headerSig: '',
    eventsSig: '',
    artifactsSig: '',
    // drafts & interaction
    gateSelection: {},
    gateDrafts: {},
    gateErrors: {},
    retryDrafts: {},
    retryErrors: {},
    steerDrafts: {},
    steerInterrupt: {},
    steerErrors: {},
    steerError: '',
    busy: null,
    busyBlocker: null,
    // modal
    modal: null,
    artifact: { id: null, loading: false, error: '', data: null, fallbackTitle: '' },
    artifactCache: new Map(),
    nr: null,
    tokenDraft: '',
    tokenError: '',
    // graph view
    zoom: { scale: 1, tx: 0, ty: 0, fit: 1, touched: false, layout: null, runId: null, dragging: false },
    graphPan: null,
    // stream
    es: null,
    esRun: null,
    conn: { state: 'connecting', label: '连接中…' },
    reconnect: { attempt: 0, timer: null },
    refreshTimer: null,
    refreshPending: false,
    refreshInFlight: false,
    refreshQueued: false,
    lastSnapshotAt: 0,
    // timers
    tickTimer: null,
    pollTimer: null,
    listTimer: null,
    // clock
    clock: { offset: 0, mockBase: null, mockLoadedAt: 0 },
    ready: false,
    initialized: false,
    lastStatusToast: null,
    hoveredGraph: false
  };

  function clockNow() {
    if (MOCK && state.clock.mockBase != null) return state.clock.mockBase + (Date.now() - state.clock.mockLoadedAt);
    return Date.now() + state.clock.offset;
  }

  function syncClock(snap) {
    if (!snap || !snap.server_time) return;
    const t = parseIso(snap.server_time);
    if (isNaN(t)) return;
    if (MOCK) {
      if (state.clock.mockBase == null) { state.clock.mockBase = t; state.clock.mockLoadedAt = Date.now(); }
    } else {
      state.clock.offset = t - Date.now();
    }
  }

  // ── API layer ────────────────────────────────────────────────────────────
  class ApiError extends Error {
    constructor(code, message, status, details) {
      super(message || '请求失败');
      this.name = 'ApiError';
      this.code = code || 'ERROR';
      this.status = status || 0;
      this.details = details;
    }
  }

  async function api(path, opts) {
    opts = opts || {};
    const method = (opts.method || 'GET').toUpperCase();
    if (MOCK) {
      if (!window.LoomMock) throw new ApiError('MOCK_UNAVAILABLE', 'mock 数据模块未加载');
      try {
        return await window.LoomMock.request(method, path, opts.body);
      } catch (err) {
        throw new ApiError(err.code || 'MOCK_ERROR', err.message || String(err), err.status || 0, err.details);
      }
    }
    const headers = { 'Accept': 'application/json' };
    if (opts.body !== undefined) headers['Content-Type'] = 'application/json';
    if (TOKEN) headers['Authorization'] = 'Bearer ' + TOKEN;
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), opts.timeout || 20000);
    let res;
    try {
      res = await fetch(API + path, {
        method,
        headers,
        body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
        signal: ctrl.signal,
        cache: 'no-store'
      });
    } catch (err) {
      clearTimeout(timer);
      if (err && err.name === 'AbortError') throw new ApiError('TIMEOUT', '请求超时，控制面未在限定时间内响应', 0);
      throw new ApiError('NETWORK', '无法连接控制面，请确认 AgentLoom 服务正在运行', 0);
    }
    clearTimeout(timer);
    let text = '';
    try { text = await res.text(); } catch (e) { text = ''; }
    let data = null;
    if (text) { try { data = JSON.parse(text); } catch (e) { data = null; } }
    if (!res.ok) {
      const e = (data && data.error) || {};
      let msg = e.message || '';
      if (!msg) msg = '控制面返回 HTTP ' + res.status;
      if (res.status === 401 && !e.code) msg = '需要访问令牌（HTTP 401）。请通过 ?token= 或访问令牌入口提供令牌。';
      throw new ApiError(e.code || ('HTTP_' + res.status), msg, res.status, e.details);
    }
    if (data == null && text) throw new ApiError('BAD_RESPONSE', '控制面返回了无法解析的响应', res.status);
    return data;
  }

  // ── Toasts ───────────────────────────────────────────────────────────────
  let toastSeq = 0;
  function toast(html, type, opts) {
    opts = opts || {};
    type = type || 'info';
    const root = $('#toastRoot');
    if (!root) return;
    const el = document.createElement('div');
    el.className = 'toast toast--' + type;
    el.setAttribute('role', type === 'error' ? 'alert' : 'status');
    const iconName = type === 'success' ? 'checkCircle' : (type === 'error' ? 'alertCircle' : (type === 'amber' ? 'alert' : 'info'));
    el.innerHTML = '<span class="toast__icon">' + svg(iconName, 15) + '</span>' +
      '<div class="toast__msg">' + html + '</div>' +
      '<button type="button" class="toast__close" data-toast-close aria-label="关闭提示">' + svg('close', 12) + '</button>';
    root.appendChild(el);
    while (root.children.length > 4) root.removeChild(root.firstElementChild);
    const ttl = opts.ttl != null ? opts.ttl : (type === 'error' ? 7000 : 4000);
    el._timer = setTimeout(() => dismissToast(el), ttl);
  }
  function dismissToast(el) {
    if (!el || !el.parentNode) return;
    if (el._timer) clearTimeout(el._timer);
    el.classList.add('is-leaving');
    setTimeout(() => { if (el.parentNode) el.parentNode.removeChild(el); }, 230);
  }
  function toastError(prefix, err) {
    toast('<b>' + esc(prefix) + '</b> ' + esc(errText(err)), 'error');
  }

  // ── Connection badge ─────────────────────────────────────────────────────
  const CONN_LABEL = {
    connecting: '连接事件流…',
    live: '实时 · SSE',
    polling: '轮询兜底 · 1.5s',
    reconnecting: '重连中 · 轮询兜底',
    ended: '已结束 · 快照固定',
    mock: '离线快照 · MOCK'
  };
  function setConn(st, label) {
    state.conn.state = st;
    state.conn.label = label || CONN_LABEL[st] || st;
    const badge = $('#connBadge');
    if (badge) {
      badge.dataset.state = st;
      const t = $('#connText');
      if (t) t.textContent = state.conn.label;
    }
    if (document.body) document.body.dataset.connection = st;
    const svc = $('#railService');
    if (svc) {
      const offline = st === 'reconnecting' || st === 'polling' || st === 'connecting';
      svc.classList.toggle('is-offline', offline);
    }
  }

  function renderRailService() {
    const sub = $('#railServiceSub');
    if (!sub) return;
    if (MOCK) { sub.textContent = 'mock_snapshot.json · 离线视觉回归'; return; }
    const parts = [];
    if (state.meta) {
      const ver = state.meta.version || state.meta.framework_version || '';
      if (ver) parts.push('v' + String(ver).replace(/^v/, ''));
      if (state.meta.framework && !/agentloom/i.test(state.meta.framework)) parts.push(state.meta.framework);
    }
    if (state.capabilities) {
      const sk = state.capabilities.skills || state.capabilities.skill_catalog || [];
      if (Array.isArray(sk)) parts.push(sk.length + ' skills');
      const tools = countTools(state.capabilities);
      if (tools) parts.push(tools + ' tools');
    }
    if (!parts.length) parts.push('127.0.0.1 · AgentLoom');
    sub.textContent = parts.join(' · ');
    sub.title = state.meta ? '控制面已连接' : '控制面';
  }

  function countTools(caps) {
    if (!caps) return 0;
    let n = 0;
    const servers = caps.mcp_servers || caps.servers || caps.mcp || [];
    if (Array.isArray(servers)) {
      servers.forEach((s) => { n += (s.tools && s.tools.length) || 0; });
    } else if (servers && typeof servers === 'object') {
      Object.values(servers).forEach((s) => { n += (s && s.tools && s.tools.length) || 0; });
    }
    return n;
  }

  // ── Modal infrastructure ─────────────────────────────────────────────────
  let lastFocusBeforeModal = null;

  function openModal(modalState) {
    lastFocusBeforeModal = document.activeElement;
    state.modal = modalState;
    const app = $('#app');
    if (app) app.inert = true;
    const root = $('#modalRoot');
    root.hidden = false;
    renderModal(true);
  }

  function closeModal(force) {
    if (!state.modal) return;
    if (!force && state.nr && state.nr.pending) return;
    state.modal = null;
    state.tokenError = '';
    const root = $('#modalRoot');
    root.hidden = true;
    root.innerHTML = '';
    const app = $('#app');
    if (app) app.inert = false;
    if (lastFocusBeforeModal && lastFocusBeforeModal.focus) { try { lastFocusBeforeModal.focus({ preventScroll: true }); } catch (e) {} }
    lastFocusBeforeModal = null;
  }

  function modalRootClick(e) {
    if (e.target === $('#modalRoot')) { closeModal(); return; }
    const t = e.target.closest('[data-modal-close]');
    if (t) { closeModal(); return; }
    // New run modal interactions
    if (state.modal && state.modal.type === 'newrun') { handleNewRunClick(e); return; }
    if (state.modal && state.modal.type === 'confirm-cancel') {
      if (e.target.closest('[data-confirm-cancel]')) { confirmCancel(); return; }
      return;
    }
    if (state.modal && state.modal.type === 'artifact') {
      if (e.target.closest('[data-artifact-retry]')) { openArtifact(state.modal.id, true); return; }
      if (e.target.closest('[data-artifact-copy]')) {
        const d = state.artifact.data;
        if (d) copyText(d.content || '', '已复制工件正文');
        return;
      }
      return;
    }
    if (state.modal && state.modal.type === 'token') {
      if (e.target.closest('[data-token-save]')) { saveToken(); return; }
      return;
    }
  }

  function modalRootInput(e) {
    if (!state.modal) return;
    if (state.modal.type === 'newrun') {
      const t = e.target;
      if (t.dataset && t.dataset.nrField) {
        if (!state.nr) return;
        state.nr.values[t.dataset.nrField] = t.value;
        if (state.nr.errors && state.nr.errors[t.dataset.nrField]) {
          delete state.nr.errors[t.dataset.nrField];
          const field = t.closest('.field');
          if (field) {
            field.classList.remove('has-error');
            const errEl = field.querySelector('.field__error');
            if (errEl) errEl.remove();
          }
        }
      } else if (t.dataset && t.dataset.nrTitle !== undefined) {
        if (state.nr) state.nr.title = t.value;
      }
    } else if (state.modal.type === 'token') {
      state.tokenDraft = e.target.value;
      state.tokenError = '';
    }
  }

  function modalRootKeydown(e) {
    if (!state.modal) return;
    if (e.key === 'Escape') { e.preventDefault(); closeModal(); return; }
    if (state.modal.type === 'newrun' && e.key === 'Enter' && !e.shiftKey && e.target.tagName === 'INPUT' && e.target.type !== 'checkbox') {
      e.preventDefault();
      const form = e.target.closest('.nr');
      if (form) submitNewRunFromModal(false);
    }
    if (state.modal.type === 'token' && e.key === 'Enter') { e.preventDefault(); saveToken(); }
  }

  // ══════════════════════════════════════════════════════════════════════════
  //  DATA LOADING & STREAMING
  // ══════════════════════════════════════════════════════════════════════════

  async function loadMetaAndCaps() {
    if (MOCK) return; // mock meta loaded by LoomMock.init
    const jobs = [
      api('/meta').then((m) => { state.meta = m; state.metaError = ''; }).catch((e) => { state.metaError = errText(e); }),
      api('/capabilities').then((c) => { state.capabilities = c; }).catch(() => {})
    ];
    await Promise.all(jobs);
    renderTopbarMeta();
    renderRailService();
  }

  function renderTopbarMeta() {
    const ctx = $('#topbarCtx');
    const ver = $('#topbarVersion');
    if (!ctx) return;
    if (MOCK) {
      ctx.textContent = '离线视觉回归数据';
      if (ver) { ver.hidden = false; ver.textContent = 'MOCK'; }
      return;
    }
    const m = state.meta || {};
    const framework = m.framework || 'AgentLoom';
    const version = m.version || m.framework_version || '';
    ctx.textContent = (state.selectedRunId ? '运行控制面' : '工作流控制面') + ' · ' + framework + (state.metaError ? ' · 部分元数据不可用' : '');
    if (ver) {
      if (version) { ver.hidden = false; ver.textContent = 'v' + String(version).replace(/^v/, ''); }
      else ver.hidden = true;
    }
  }

  async function loadRuns(opts) {
    opts = opts || {};
    try {
      const data = await api('/runs?limit=50');
      const serverRuns = Array.isArray(data && data.runs) ? data.runs : [];
      // Prefer our fresh selected snapshot if the list response is slightly behind.
      const merged = serverRuns.map((r) => {
        if (state.selectedRunId && r.id === state.selectedRunId && state.snapshot && state.snapshot.run && state.snapshot.run.id === r.id) {
          const sum = runSummaryFromSnapshot(state.snapshot);
          if ((parseIso(sum.updated_at) || 0) >= (parseIso(r.updated_at) || 0)) return sum;
        }
        return r;
      });
      state.runs = merged;
      state.runsById = new Map(merged.map((r) => [r.id, r]));
      state.runListLoaded = true;
      state.runListError = null;
      renderRail();
      updateSuggestions();
      return true;
    } catch (err) {
      state.runListError = err;
      if (!state.runListLoaded) {
        state.runListLoaded = true;
        state.runs = [];
      }
      renderRail();
      updateRailServiceOnError();
      if (opts.initial) {
        const unauth = err && err.status === 401;
        showState('error', {
          title: unauth ? '需要访问令牌' : '无法连接任务控制面',
          text: unauth
            ? '控制面已启用访问令牌校验。请提供令牌后重试（可通过 URL ?token= 或 localStorage.agentloom_token 保持）。'
            : '运行列表加载失败。请确认 AgentLoom 服务已启动，然后重试。',
          err: err,
          actions: [{ id: 'retry-init', label: '重试连接', primary: true }, { id: 'token', label: '输入访问令牌' }, { id: 'new-run', label: '新建运行' }]
        });
      }
      return false;
    }
  }

  function updateRailServiceOnError() {
    const svc = $('#railService');
    if (svc) svc.classList.add('is-offline');
    const sub = $('#railServiceSub');
    if (sub && !state.runs.length) sub.textContent = '控制面连接失败 · 等待重试';
  }

  function updateSuggestions() {
    // Keep selected run in the list if possible; also used for "latest".
    const el = $('#railService');
    if (el && state.runListError) el.classList.add('is-offline');
  }

  async function loadWorkflowIndex() {
    try {
      const data = await api('/workflows');
      state.workflows = Array.isArray(data && data.workflows) ? data.workflows : [];
    } catch (err) {
      state.workflows = [];
    }
  }

  async function ensureWorkflowSpec(name, version) {
    const key = name + '@' + (version == null ? 'latest' : version);
    if (state.workflowCache.has(key)) return state.workflowCache.get(key);
    try {
      const q = version != null ? '?version=' + encodeURIComponent(version) : '';
      const wf = await api('/workflows/' + encodeURIComponent(name) + q);
      state.workflowCache.set(key, wf);
      if (wf && wf.spec && wf.spec.version != null) state.workflowCache.set(name + '@' + wf.spec.version, wf);
      return wf;
    } catch (e) { return null; }
  }

  // ── Snapshot helpers ─────────────────────────────────────────────────────
  function isOpenBlocker(b) { return b && (b.status === 'open' || b.status == null); }
  function openBlockers(snap) { return ((snap && snap.blockers) || []).filter(isOpenBlocker); }
  function nodeSpecOf(snap, id) {
    const nodes = (snap && snap.workflow && snap.workflow.nodes) || [];
    return nodes.find((n) => n.id === id) || null;
  }
  function nodeStateOf(snap, id) { return (snap && snap.nodes && snap.nodes[id]) || {}; }

  function runSummaryFromSnapshot(snap) {
    const run = snap.run || {};
    const blockers = openBlockers(snap).map((b) => ({ id: b.id, kind: b.kind, title: b.title }));
    const current = [];
    (snap.workflow && snap.workflow.nodes || []).forEach((n) => {
      const st = (snap.nodes || {})[n.id] || {};
      if (st.status === 'running' || st.status === 'waiting') current.push(n.id);
    });
    let summary = '';
    if (run.result && run.result.summary) summary = run.result.summary;
    else if (run.error && run.error.message) summary = run.error.message;
    return {
      id: run.id, workflow: run.workflow, workflow_version: run.workflow_version,
      title: run.title || (snap.workflow && snap.workflow.title) || run.workflow,
      status: run.status, created_at: run.created_at, updated_at: run.updated_at,
      started_at: run.started_at, ended_at: run.ended_at,
      usage: run.usage || {}, open_blockers: blockers, current_nodes: current,
      summary: summary, inputs: run.inputs || {}
    };
  }

  function upsertRunFromSnapshot(snap) {
    const sum = runSummaryFromSnapshot(snap);
    const i = state.runs.findIndex((r) => r.id === sum.id);
    if (i >= 0) state.runs[i] = sum;
    else state.runs.unshift(sum);
    state.runs.sort((a, b) => (parseIso(b.updated_at) || 0) - (parseIso(a.updated_at) || 0));
    state.runsById = new Map(state.runs.map((r) => [r.id, r]));
  }

  function nodeLabel(snap, nodeId) {
    const spec = nodeSpecOf(snap, nodeId);
    return (spec && spec.title) || nodeId;
  }
  function nodeLabelFromList(run, nodeId) {
    const snap = state.snapshots.get(run.id);
    if (snap) return nodeLabel(snap, nodeId);
    return nodeId;
  }

  // ── Event ingestion ──────────────────────────────────────────────────────
  function ingestEventRaw(ev) {
    if (!ev || ev.seq == null) return false;
    const seq = Number(ev.seq);
    if (!isFinite(seq)) return false;
    state.eventBySeq.set(seq, ev);
    if (seq > state.lastSeq) state.lastSeq = seq;
    return true;
  }

  function rebuildEventsArray() {
    state.events = Array.from(state.eventBySeq.values()).sort((a, b) => (a.seq || 0) - (b.seq || 0));
  }

  function eventCat(type) {
    const t = String(type || '');
    const p = t.split('.')[0];
    if (['run', 'node', 'attempt', 'blocker', 'claim', 'guidance', 'decision', 'artifact', 'capability'].indexOf(p) >= 0) return p;
    if (/error|fail|timeout/i.test(t)) return 'error';
    return 'run';
  }

  // ── Snapshot application & rendering orchestration ───────────────────────
  function applySnapshot(snap, opts) {
    opts = opts || {};
    if (!snap || !snap.run || !snap.run.id) return;
    const runId = snap.run.id;
    if (state.selectedRunId && runId !== state.selectedRunId) return; // stale
    const prevStatus = state.snapshot && state.snapshot.run && state.snapshot.run.id === runId ? state.snapshot.run.status : null;

    syncClock(snap);
    state.snapshot = snap;
    state.snapshots.set(runId, snap);
    state.runError = null;
    state.loadingRun = false;
    state.lastSnapshotAt = Date.now();

    if (opts.resetEvents) {
      state.eventBySeq = new Map();
      state.lastSeq = 0;
    }
    const runEvents = Array.isArray(snap.events) ? snap.events : [];
    runEvents.forEach(ingestEventRaw);
    rebuildEventsArray();
    if (opts.initial) {
      state.initialMaxSeq = state.lastSeq;
      state.seenEventSeqs = new Set(Array.from(state.eventBySeq.keys()));
    } else {
      // mark events arriving after initial load for subtle "new" affordance
      state.events.forEach((e) => { if ((e.seq || 0) > state.initialMaxSeq) state.seenEventSeqs.add(e.seq); });
    }

    upsertRunFromSnapshot(snap);
    renderRail();
    showContent();
    renderAll(snap);

    // Terminal transition toast (not on initial selection)
    const curStatus = snap.run.status;
    if (prevStatus && prevStatus !== curStatus && isTerminal(curStatus) && !isTerminal(prevStatus)) {
      if (curStatus === 'completed') toast('<b>运行已完成</b> ' + esc(shorten(snap.run.title || snap.run.id, 26)), 'success');
      else if (curStatus === 'failed') toast('<b>运行失败</b> ' + esc(snap.run.error && snap.run.error.message ? snap.run.error.message : '执行出错'), 'error');
      else if (curStatus === 'cancelled') toast('<b>运行已取消</b> 在途步骤已收尾，证据与事件保留', 'info');
    }

    afterSnapshotStream(snap);
    updateDocumentAttrs(snap);
    document.body.dataset.ready = '1';
    state.ready = true;
  }

  function renderAll(snap) {
    renderHeader(snap);
    renderResult(snap);
    renderBlocker(snap);
    renderGraph(snap);
    renderInspector(snap);
    renderLedger(snap);
    renderSide(snap);
    syncSteer(snap);
    syncSideTabs();
  }

  function resetRenderCaches() {
    state.headerSig = ''; state.resultSig = ''; state.blockerSig = '';
    state.graphSig = ''; state.inspectorSig = ''; state.ledgerSig = '';
    state.sideSig = ''; state.eventsSig = ''; state.artifactsSig = '';
  }

  function updateDocumentAttrs(snap) {
    const body = document.body;
    if (snap && snap.run) {
      body.dataset.run = snap.run.id;
      body.dataset.status = snap.run.status || '';
      body.dataset.connection = state.conn.state;
    }
    if (MOCK) body.dataset.mock = '1';
  }

  function showContent() {
    const screen = $('#stateScreen');
    const content = $('#mainContent');
    if (screen) screen.hidden = true;
    if (content) content.hidden = false;
  }

  // ── Run selection ────────────────────────────────────────────────────────
  async function selectRun(runId, opts) {
    opts = opts || {};
    if (!runId) return;
    if (state.selectedRunId === runId && state.snapshot && state.snapshot.run && state.snapshot.run.id === runId && !opts.force) {
      scheduleRefresh(0);
      return;
    }
    const gen = ++state.loadGen;
    closeStream();
    clearReconnect();
    state.selectedRunId = runId;
    state.snapshot = null;
    state.runError = null;
    state.loadingRun = true;
    state.busy = null; state.busyBlocker = null;
    state.eventBySeq = new Map();
    state.events = [];
    state.lastSeq = 0;
    state.initialMaxSeq = 0;
    state.ledgerFilter = 'all';
    state.steerError = '';
    state.attemptCollapsed = new Set();
    state.attemptExpanded = new Set();
    state.zoom = { scale: 1, tx: 0, ty: 0, fit: 1, touched: false, layout: null, runId: null, dragging: false };
    state.graphPan = null;
    resetRenderCaches();
    syncUrl(runId);
    updateDocumentAttrs({ run: { id: runId, status: 'loading' }, events: [] });
    document.body.dataset.ready = '0';
    renderRail();
    renderTopbarMeta();
    restoreSteerForRun(runId);
    showState('loading', { runId: runId });
    try {
      const [snap, evResp] = await Promise.all([
        api('/runs/' + encodeURIComponent(runId)),
        api('/runs/' + encodeURIComponent(runId) + '/events?after_seq=0&limit=1000').catch(() => null)
      ]);
      if (gen !== state.loadGen) return;
      if (!snap || !snap.run || !snap.run.id) throw new ApiError('BAD_SNAPSHOT', '服务返回了无法识别的运行快照');
      if (snap.run.id !== runId) throw new ApiError('BAD_SNAPSHOT', '运行快照 ID 与请求不一致');
      if (evResp && Array.isArray(evResp.events)) {
        state.eventBySeq = new Map();
        evResp.events.forEach(ingestEventRaw);
        rebuildEventsArray();
      }
      applySnapshot(snap, { initial: true });
      if (state.snapshot && isTerminal(state.snapshot.run.status)) {
        loadRuns({ quiet: true });
      }
    } catch (err) {
      if (gen !== state.loadGen) return;
      state.loadingRun = false;
      state.runError = err;
      if (err && err.status === 404) {
        showState('notfound', { runId: runId });
      } else if (err && err.status === 401) {
        showState('error', {
          title: '需要访问令牌',
          text: '控制面已启用访问令牌校验。请提供令牌后重试（可通过 URL ?token= 或 localStorage.agentloom_token 保持）。',
          err: err,
          actions: [{ id: 'token', label: '输入访问令牌', primary: true }, { id: 'retry-run', label: '重试' }, { id: 'latest', label: '查看最新运行' }]
        });
      } else {
        showState('error', {
          title: '无法载入运行快照',
          text: '读取运行 ' + shorten(runId, 22) + ' 失败。' + (err && err.status ? '' : '控制面可能暂时不可用。'),
          err: err,
          actions: [{ id: 'retry-run', label: '重试载入', primary: true }, { id: 'latest', label: '查看最新运行' }, { id: 'new-run', label: '新建运行' }]
        });
      }
      updateDocumentAttrs({ run: { id: runId, status: 'error' }, events: [] });
      document.body.dataset.ready = '0';
    }
  }

  function syncUrl(runId) {
    try {
      const q = new URLSearchParams(location.search);
      if (runId) q.set('run', runId);
      if (MOCK) q.set('mock', '1');
      q.delete('token');
      const qs = q.toString();
      history.replaceState(null, '', location.pathname + (qs ? '?' + qs : ''));
    } catch (e) { /* ignore */ }
  }

  // ── Snapshot refresh throttle ────────────────────────────────────────────
  function scheduleRefresh(delay) {
    if (MOCK) return;
    if (state.refreshTimer) return;
    state.refreshTimer = setTimeout(() => {
      state.refreshTimer = null;
      refreshSnapshot('scheduled');
    }, delay == null ? 200 : delay);
  }

  async function refreshSnapshot(reason) {
    if (MOCK) return;
    const runId = state.selectedRunId;
    if (!runId) return;
    if (state.refreshInFlight) { state.refreshQueued = true; return; }
    if (state.snapshot && state.snapshot.run && isTerminal(state.snapshot.run.status)) return;
    state.refreshInFlight = true;
    try {
      const snap = await api('/runs/' + encodeURIComponent(runId));
      if (state.selectedRunId !== runId || !snap || !snap.run) return;
      applySnapshot(snap);
    } catch (err) {
      if (state.selectedRunId !== runId) return;
      if (state.snapshot && isTerminal(state.snapshot.run.status)) return;
      if (err && err.status === 404) return;
      // Keep the UI usable; surface the degraded connection state.
      if (state.conn.state === 'live' || state.conn.state === 'ended') {
        setConn('polling', '轮询兜底 · 1.5s');
      }
    } finally {
      state.refreshInFlight = false;
      if (state.refreshQueued) { state.refreshQueued = false; scheduleRefresh(80); }
    }
  }
  // ── SSE ──────────────────────────────────────────────────────────────────
  function closeStream() {
    if (state.es) {
      try { state.es.close(); } catch (e) {}
    }
    state.es = null;
    state.esRun = null;
  }

  function clearReconnect() {
    if (state.reconnect.timer) clearTimeout(state.reconnect.timer);
    state.reconnect.timer = null;
    state.reconnect.attempt = 0;
  }

  function afterSnapshotStream(snap) {
    if (MOCK) { setConn('mock'); return; }
    const run = snap && snap.run;
    if (!run) return;
    if (isTerminal(run.status)) {
      closeStream();
      clearReconnect();
      setConn('ended');
      return;
    }
    const es = state.es;
    if (es && state.esRun === run.id && es.readyState !== 2) {
      // EventSource still alive (OPEN=1 or CONNECTING=0). A successful snapshot poll after a
      // transient outage means data is flowing again: reflect live instead of staying on fallback.
      if (state.conn.state !== 'live' && es.readyState === 1) setConn('live');
      return;
    }
    if (es) closeStream();
    if (state.reconnect.timer) { clearTimeout(state.reconnect.timer); state.reconnect.timer = null; }
    connectStream(run.id);
  }

  function connectStream(runId) {
    if (MOCK || !runId || state.selectedRunId !== runId) return;
    closeStream();
    const q = new URLSearchParams();
    if (state.lastSeq > 0) q.set('after_seq', String(state.lastSeq));
    if (TOKEN) q.set('token', TOKEN);
    const url = API + '/runs/' + encodeURIComponent(runId) + '/stream' + (q.toString() ? '?' + q.toString() : '');
    let es;
    try {
      es = new EventSource(url);
    } catch (e) {
      onStreamDown(runId);
      return;
    }
    state.es = es;
    state.esRun = runId;
    if (state.conn.state !== 'live') {
      setConn(state.reconnect.attempt > 0 ? 'reconnecting' : 'connecting');
    }
    es.onopen = function () {
      if (state.es !== es || state.selectedRunId !== runId) return;
      state.reconnect.attempt = 0;
      setConn('live');
      // safety: reconcile any event missed between connect and stream open
      scheduleRefresh(140);
    };
    es.addEventListener('snapshot', function (ev) {
      if (state.es !== es || state.selectedRunId !== runId) return;
      try {
        const snap = JSON.parse(ev.data);
        if (snap && snap.run && snap.run.id === runId) applySnapshot(snap);
      } catch (e) { /* ignore malformed frame */ }
    });
    es.addEventListener('update', function (ev) {
      if (state.es !== es || state.selectedRunId !== runId) return;
      try {
        const item = JSON.parse(ev.data);
        if (item && item.seq != null) {
          ingestEventRaw(item);
          rebuildEventsArray();
          renderSide(state.snapshot);
          scheduleRefresh(180);
        }
      } catch (e) { /* ignore malformed frame */ }
    });
    es.onerror = function () {
      if (state.es !== es || state.selectedRunId !== runId) return;
      onStreamDown(runId);
    };
  }

  function onStreamDown(runId) {
    if (state.selectedRunId !== runId) return;
    closeStream();
    if (state.snapshot && state.snapshot.run && isTerminal(state.snapshot.run.status)) {
      clearReconnect();
      setConn('ended');
      return;
    }
    state.reconnect.attempt += 1;
    const attempt = state.reconnect.attempt;
    setConn(attempt <= 1 ? 'polling' : 'reconnecting');
    const delay = Math.min(6500, 800 * Math.pow(1.6, attempt - 1) + Math.random() * 250);
    if (state.reconnect.timer) clearTimeout(state.reconnect.timer);
    state.reconnect.timer = setTimeout(() => {
      state.reconnect.timer = null;
      if (state.selectedRunId !== runId) return;
      if (state.snapshot && isTerminal(state.snapshot.run.status)) { setConn('ended'); return; }
      setConn('reconnecting');
      connectStream(runId);
    }, delay);
  }

  // ── Polling ──────────────────────────────────────────────────────────────
  function pollTick() {
    if (MOCK || document.hidden || !state.selectedRunId) return;
    if (state.refreshInFlight) return;
    if (state.snapshot && isTerminal(state.snapshot.run.status)) return;
    const live = state.conn.state === 'live' && state.es && state.es.readyState === 1;
    const now = Date.now();
    if (live && now - state.lastSnapshotAt < 6000) return;
    refreshSnapshot('poll');
  }

  function startTimers() {
    if (state.tickTimer) clearInterval(state.tickTimer);
    state.tickTimer = setInterval(tickElapsed, 250);
    if (!MOCK) {
      if (state.pollTimer) clearInterval(state.pollTimer);
      state.pollTimer = setInterval(pollTick, 1500);
      if (state.listTimer) clearInterval(state.listTimer);
      state.listTimer = setInterval(() => { if (!document.hidden) loadRuns({ quiet: true }); }, 4000);
    } else {
      if (state.listTimer) clearInterval(state.listTimer);
      state.listTimer = setInterval(() => { /* mock state is local */ }, 10000);
    }
  }

  // ══════════════════════════════════════════════════════════════════════════
  //  STATE SCREENS
  // ══════════════════════════════════════════════════════════════════════════
  function showState(kind, opts) {
    opts = opts || {};
    const screen = $('#stateScreen');
    const content = $('#mainContent');
    if (!screen || !content) return;
    content.hidden = true;
    screen.hidden = false;
    const inner = $('#stateScreenInner');
    let html = '';
    if (kind === 'loading') {
      html = '<div class="spinner" style="width:20px;height:20px" aria-hidden="true"></div>' +
        '<div class="state-title">' + esc(opts.title || '正在载入任务控制台…') + '</div>' +
        '<div class="state-text">' + (opts.runId ? '正在读取运行 <span class="mono">' + esc(shorten(opts.runId, 24)) + '</span> 的快照、证据账本与事件日志' : '正在连接控制面并读取运行列表') + '</div>' +
        '<div class="state-skel" aria-hidden="true">' +
          '<div class="row"><div class="skeleton" style="height:74px;flex:1"></div></div>' +
          '<div class="row"><div class="skeleton" style="height:28px;flex:1"></div></div>' +
          '<div class="row"><div class="skeleton" style="height:168px;flex:1"></div></div>' +
        '</div>';
    } else if (kind === 'empty') {
      html = '<div class="state-ico">' + svg('layers', 24) + '</div>' +
        '<div class="state-title">还没有运行记录</div>' +
        '<div class="state-text">控制面已就绪，但还没有任何工作流运行。选择一个模板、填写输入，即可启动第一条可观测、可干预的运行。</div>' +
        '<div class="state-actions"><button type="button" class="btn btn--primary" data-state-action="new-run">' + svg('plus', 14) + '新建运行</button>' +
        '<button type="button" class="btn" data-state-action="refresh">' + svg('refresh', 13) + '刷新列表</button></div>' +
        '<div class="state-hint">也可以用 <code>python scripts/run_demo.py</code> 生成示例运行。</div>';
    } else if (kind === 'notfound') {
      html = '<div class="state-ico state-ico--amber">' + svg('alertCircle', 24) + '</div>' +
        '<div class="state-title">找不到这次运行</div>' +
        '<div class="state-text">运行 <span class="mono">' + esc(opts.runId || '') + '</span> 不在当前控制面的记录中。它可能已被清理，或链接指向了另一个服务实例。</div>' +
        '<div class="state-actions"><button type="button" class="btn btn--primary" data-state-action="latest">查看最新运行</button>' +
        '<button type="button" class="btn" data-state-action="new-run">新建运行</button></div>';
    } else if (kind === 'error') {
      const err = opts.err;
      const actions = opts.actions || [{ id: 'retry-init', label: '重试', primary: true }];
      const code = err ? errText(err) : '';
      html = '<div class="state-ico state-ico--error">' + svg('alertCircle', 24) + '</div>' +
        '<div class="state-title">' + esc(opts.title || '载入失败') + '</div>' +
        '<div class="state-text">' + esc(opts.text || '读取控制面数据时发生错误。') + '</div>' +
        (code ? '<div class="state-code">' + esc(code) + (err && err.details ? '\n' + esc(typeof err.details === 'string' ? err.details : JSON.stringify(err.details)) : '') + '</div>' : '') +
        '<div class="state-actions">' + actions.map((a, i) => '<button type="button" class="btn ' + (a.primary ? 'btn--primary' : '') + '" data-state-action="' + esc(a.id) + '">' + esc(a.label) + '</button>').join('') + '</div>' +
        '<div class="state-hint">控制面默认监听 <span class="mono">127.0.0.1:8765</span>；请确认 <span class="mono">python -m agentloom serve --config agentloom.yaml</span> 正在运行。</div>';
    }
    inner.innerHTML = html;
  }

  function handleStateAction(action) {
    if (action === 'retry-init') {
      state.runListLoaded = false;
      state.runListError = null;
      bootLoad();
    } else if (action === 'refresh') {
      loadRuns({ quiet: true }).then((ok) => { if (ok && state.runs.length) selectRun(state.selectedRunId || state.runs[0].id, { force: true }); });
    } else if (action === 'token') {
      openTokenModal();
    } else if (action === 'new-run') {
      openNewRun();
    } else if (action === 'latest') {
      if (state.runs.length) {
        state.userNodeByRun.delete(state.runs[0].id);
        selectRun(state.runs[0].id, { force: true });
      } else {
        showState('empty');
      }
    } else if (action === 'retry-run') {
      selectRun(state.selectedRunId || URL_RUN, { force: true });
    }
  }

  // ══════════════════════════════════════════════════════════════════════════
  //  RUN LIST (left rail)
  // ══════════════════════════════════════════════════════════════════════════
  function runStatusInfo(run) {
    const st = run.status || 'queued';
    const bl = (run.open_blockers || [])[0];
    if (st === 'blocked') {
      if (bl && bl.kind === 'human_gate') return { cls: 'waiting', label: '等待人工' };
      return { cls: 'blocked', label: '已阻塞' };
    }
    const map = {
      running: { cls: 'running', label: '运行中' },
      queued: { cls: 'queued', label: '排队中' },
      paused: { cls: 'paused', label: '已暂停' },
      completed: { cls: 'completed', label: '已完成' },
      failed: { cls: 'failed', label: '失败' },
      cancelled: { cls: 'cancelled', label: '已取消' }
    };
    return map[st] || { cls: 'queued', label: st };
  }

  function headerStatusInfo(run) {
    const info = runStatusInfo(run);
    const bl = (run.open_blockers || [])[0];
    if (run.status === 'blocked' && bl && bl.kind === 'human_gate') return { cls: 'blocked', label: '等待人工决策' };
    if (run.status === 'running' && run.pause_requested) return { cls: 'running', label: '正在暂停' };
    if (run.status === 'running' && run.cancel_requested) return { cls: 'running', label: '正在取消' };
    return { cls: info.cls === 'waiting' ? 'blocked' : info.cls, label: info.label };
  }

  function runCardChip(run) {
    const st = run.status || 'queued';
    const bl = (run.open_blockers || [])[0];
    if (st === 'blocked') return bl ? { cls: 'wait', icon: 'lock', text: '阻塞 · ' + bl.title } : { cls: 'wait', icon: 'lock', text: '已阻塞 · 等待处理' };
    if (st === 'running') {
      if (run.pause_requested) return { cls: 'run', icon: 'pause', text: '正在暂停 · 等待在途收尾' };
      const cur = (run.current_nodes || []).map((id) => nodeLabelFromList(run, id)).filter(Boolean);
      return { cls: 'run', icon: 'play', text: cur.length ? '当前 · ' + cur.join(' / ') : '运行中' };
    }
    if (st === 'queued') return { cls: 'run', icon: 'clock', text: '排队中 · 等待调度' };
    if (st === 'paused') return { cls: '', icon: 'pause', text: '已暂停 · 等待恢复' };
    if (st === 'completed') {
      const s = String(run.summary || '').trim();
      return { cls: 'ok', icon: 'checkCircle', text: s || '运行已完成' };
    }
    if (st === 'failed') {
      const s = String(run.summary || '').trim();
      return { cls: 'fail', icon: 'alert', text: s || '运行失败' };
    }
    if (st === 'cancelled') return { cls: '', icon: 'xCircle', text: String(run.summary || '运行已取消') };
    return null;
  }

  function runCardHtml(run, active) {
    const info = runStatusInfo(run);
    const chip = runCardChip(run);
    const title = run.title || run.workflow || '未命名运行';
    const tip = [run.id, '工作流 ' + run.workflow, '创建 ' + fmtDateTime(run.created_at), '更新 ' + fmtDateTime(run.updated_at)].join(' · ');
    const chipCls = chip && chip.cls ? ' runcard__chip--' + chip.cls : '';
    return '<button type="button" class="runcard' + (active ? ' is-active' : '') + '" data-run-id="' + esc(run.id) + '" title="' + esc(tip) + '" aria-current="' + (active ? 'true' : 'false') + '">' +
      '<div class="runcard__top"><span class="runcard__status s-' + info.cls + '"><i aria-hidden="true"></i>' + esc(info.label) + '</span>' +
        '<span class="runcard__time" title="' + esc(fmtDateTime(run.updated_at)) + '">' + esc(fmtRelative(run.updated_at)) + '</span></div>' +
      '<div class="runcard__title">' + esc(title) + '</div>' +
      '<div class="runcard__meta">' + esc(run.workflow || '—') + '<span class="dot-sep">·</span>' + esc(shorten(run.id, 13)) + '</div>' +
      (chip ? '<div class="runcard__foot"><span class="runcard__chip' + chipCls + '">' + svg(chip.icon, 10) + '<span>' + esc(chip.text) + '</span></span></div>' : '') +
    '</button>';
  }

  function railSkeletonHtml() {
    let html = '';
    for (let i = 0; i < 4; i++) {
      html += '<div class="runcard runcard--skel" aria-hidden="true">' +
        '<div class="skeleton" style="height:9px;width:38%"></div>' +
        '<div class="skeleton" style="height:13px;width:86%;margin-top:8px"></div>' +
        '<div class="skeleton" style="height:9px;width:60%;margin-top:7px"></div>' +
        '<div class="skeleton" style="height:16px;width:52%;margin-top:8px"></div>' +
      '</div>';
    }
    return html;
  }

  function renderRail() {
    const listEl = $('#runList');
    if (!listEl) return;
    const all = state.runs || [];
    const counts = {
      all: all.length,
      active: all.filter((r) => r.status === 'queued' || r.status === 'running' || r.status === 'paused').length,
      blocked: all.filter((r) => r.status === 'blocked').length,
      ended: all.filter((r) => isTerminal(r.status)).length
    };
    const labels = { all: '全部', active: '活跃', blocked: '阻塞', ended: '已结束' };
    $$('#runFilters .rf').forEach((btn) => {
      const f = btn.dataset.filter;
      const on = f === state.runFilter;
      btn.classList.toggle('is-active', on);
      btn.setAttribute('aria-selected', on ? 'true' : 'false');
      btn.innerHTML = labels[f] + ' <span class="rf__n">' + (counts[f] || 0) + '</span>';
    });
    const cn = $('#runCount');
    if (cn) cn.textContent = String(all.length);

    const filter = state.runFilter;
    const filtered = all.filter((r) => {
      if (filter === 'active') return r.status === 'queued' || r.status === 'running' || r.status === 'paused';
      if (filter === 'blocked') return r.status === 'blocked';
      if (filter === 'ended') return isTerminal(r.status);
      return true;
    });

    let html = '';
    if (!state.runListLoaded) {
      html = railSkeletonHtml();
    } else if (state.runListError && !all.length) {
      html = '<div class="rail-empty"><div class="rail-empty__ico">' + svg('alertCircle', 18) + '</div>' +
        '无法读取运行列表<br><span class="muted">' + esc(errText(state.runListError)) + '</span><br>' +
        '<button type="button" class="btn btn--sm" data-rail-action="refresh">' + svg('refresh', 12) + '重试</button></div>';
    } else if (!filtered.length) {
      if (!all.length) {
        html = '<div class="rail-empty"><div class="rail-empty__ico">' + svg('layers', 18) + '</div>' +
          '还没有运行记录<br><span class="muted">从模板启动第一条工作流</span><br>' +
          '<button type="button" class="btn btn--sm btn--teal" data-rail-action="new-run">' + svg('plus', 12) + '新建运行</button></div>';
      } else {
        html = '<div class="rail-empty">该筛选下没有运行<br><span class="muted">切换上方筛选查看其他记录</span></div>';
      }
    } else {
      html = filtered.map((r) => runCardHtml(r, r.id === state.selectedRunId)).join('');
    }

    const sig = hashStr(JSON.stringify({
      all: all.map((r) => [r.id, r.status, r.title, r.updated_at, r.workflow, r.open_blockers, r.current_nodes, r.summary, r.pause_requested]),
      f: filter, s: state.selectedRunId, e: state.runListError ? errText(state.runListError) : '', l: state.runListLoaded
    }) + '|' + Math.floor(clockNow() / 20000));
    if (sig === state.runListSig) return;
    state.runListSig = sig;
    const prevTop = listEl.scrollTop;
    listEl.innerHTML = html;
    listEl.scrollTop = prevTop;
  }

  // ══════════════════════════════════════════════════════════════════════════
  //  RUN HEADER
  // ══════════════════════════════════════════════════════════════════════════
  function numVal(v) {
    if (v === null || v === undefined || v === '') return null;
    const n = Number(v);
    return isFinite(n) ? n : null;
  }

  function computeElapsed(snap) {
    const run = (snap && snap.run) || {};
    const usage = run.usage || {};
    if (!run.started_at && (run.status === 'queued' || run.status === 'blocked' && !run.started_at)) return Number(usage.wall_ms) || 0;
    const start = parseIso(run.started_at || run.created_at);
    let end;
    if (run.ended_at) end = parseIso(run.ended_at);
    else if (isTerminal(run.status)) end = parseIso(run.updated_at);
    else end = clockNow();
    let ms = 0;
    if (!isNaN(start) && !isNaN(end)) ms = Math.max(0, end - start);
    const wall = numVal(usage.wall_ms);
    if (wall != null) ms = Math.max(ms, wall);
    return ms;
  }

  function elapsedSubText(snap) {
    const run = (snap && snap.run) || {};
    const usage = run.usage || {};
    const st = run.status;
    const hasAW = usage.active_ms != null || usage.waiting_ms != null;
    if (st === 'queued' && !run.started_at) return '排队中 · 尚未开始';
    if (hasAW) return '活跃 ' + G.formatDuration(usage.active_ms || 0) + ' · 等待 ' + G.formatDuration(usage.waiting_ms || 0);
    if (isTerminal(st)) return run.ended_at ? '结束于 ' + fmtLocalTime(run.ended_at, true) : '';
    if (st === 'blocked') return '含等待人工决策时间';
    if (st === 'paused') return '已暂停 · 墙钟继续计时';
    return '墙钟计时中';
  }

  function updateElapsed(snap) {
    const el = $('#elapsedValue');
    if (!el || !snap || !snap.run) return;
    const text = fmtElapsed(computeElapsed(snap));
    if (el.textContent !== text) el.textContent = text;
    const lim = $('#elapsedLimit');
    if (lim) {
      const maxS = numVal((snap.workflow && snap.workflow.policy && snap.workflow.policy.max_wall_seconds));
      lim.textContent = maxS ? '上限 ' + Math.floor(maxS / 60) + ':' + String(Math.floor(maxS % 60)).padStart(2, '0') : '';
    }
    const sub = $('#elapsedSub');
    if (sub) {
      const t = elapsedSubText(snap);
      if (sub.textContent !== t) sub.textContent = t;
    }
    $$('[data-blk-wait]').forEach((w) => {
      const t = parseIso(w.dataset.blkWait);
      if (!isNaN(t)) {
        const s = '已等待 ' + G.formatDuration(Math.max(0, clockNow() - t));
        if (w.textContent !== s) w.textContent = s;
      }
    });
  }

  function tickElapsed() {
    if (!state.snapshot || !state.snapshot.run) return;
    updateElapsed(state.snapshot);
  }

  function renderBudgets(snap) {
    const el = $('#budgets');
    if (!el) return;
    const usage = (snap.run && snap.run.usage) || {};
    const policy = (snap.workflow && snap.workflow.policy) || {};
    const tokens = usage.tokens != null ? numVal(usage.tokens) : ((numVal(usage.input_tokens) || 0) + (numVal(usage.output_tokens) || 0));
    const defs = [
      { key: 'steps', label: '步骤', val: numVal(usage.steps) || 0, limit: numVal(policy.max_steps), fmt: (v) => String(v) },
      { key: 'agent_calls', label: 'Agent 调用', val: numVal(usage.agent_calls) || 0, limit: numVal(policy.max_agent_calls), fmt: (v) => String(v) },
      { key: 'tokens', label: 'Token', val: tokens || 0, limit: numVal(policy.max_tokens), fmt: fmtCompact }
    ];
    const html = defs.map((d) => {
      const hasLimit = d.limit != null && d.limit > 0;
      const ratio = hasLimit ? d.val / d.limit : 0;
      const pct = hasLimit ? Math.round(ratio * 100) : null;
      const level = hasLimit && ratio >= 1 ? 'over' : (hasLimit && ratio >= 0.8 ? 'warn' : 'ok');
      const width = hasLimit ? Math.max(ratio > 0 ? 1.5 : 0, Math.min(100, ratio * 100)) : 0;
      const title = d.label + '：' + fmtNum(d.val) + (hasLimit ? ' / ' + fmtNum(d.limit) + '（' + pct + '%）' : '（未设置上限）');
      return '<div class="meter" data-level="' + level + '" title="' + esc(title) + '">' +
        '<div class="meter__head"><span class="meter__label">' + esc(d.label) + '</span><span class="meter__val"><b>' + esc(d.fmt(d.val)) + '</b>' +
          (hasLimit ? ' / ' + esc(d.fmt(d.limit)) + ' <span class="meter__pct">' + pct + '%</span>' : ' <span class="meter__pct">无上限</span>') +
        '</span></div>' +
        '<div class="meter__track"><div class="meter__fill" style="width:' + width.toFixed(2) + '%"></div></div>' +
      '</div>';
    }).join('');
    if (el.dataset.sig !== html) { el.innerHTML = html; el.dataset.sig = html; }
  }

  function renderFacts(snap) {
    const el = $('#runFacts');
    if (!el) return;
    const specNodes = (snap.workflow && snap.workflow.nodes) || [];
    const ns = snap.nodes || {};
    let done = 0;
    specNodes.forEach((n) => {
      const st = (ns[n.id] || {}).status;
      if (st === 'done' || st === 'failed') done++;
    });
    const claims = snap.claims || [];
    const verified = claims.filter((c) => c.status === 'verified').length;
    const arts = snap.artifacts || [];
    const gd = snap.guidance || [];
    const parts = [
      '<span class="fact"><b>' + done + '/' + specNodes.length + '</b> 节点</span>',
      '<span class="fact' + (verified ? ' fact--ok' : '') + '"><b>' + verified + '</b> 已验证</span>',
      '<span class="fact"><b>' + claims.length + '</b> 证据</span>',
      '<span class="fact"><b>' + arts.length + '</b> 工件</span>'
    ];
    if (gd.length) parts.push('<span class="fact"><b>' + gd.length + '</b> 引导</span>');
    const html = parts.join('');
    if (el.dataset.sig !== html) { el.innerHTML = html; el.dataset.sig = html; }
  }

  function setBtn(el, visible, label, disabled) {
    if (!el) return;
    el.hidden = !visible;
    const s = el.querySelector('span');
    if (s && label != null && s.textContent !== label) s.textContent = label;
    el.disabled = !!disabled;
  }

  function syncControls(snap) {
    const run = (snap && snap.run) || {};
    const st = run.status || 'queued';
    const busy = state.busy;
    const pauseBtn = $('#pauseBtn');
    const resumeBtn = $('#resumeBtn');
    const cancelBtn = $('#cancelBtn');
    const rerunBtn = $('#rerunBtn');
    const pausing = !!(run.pause_requested || busy === 'pause');
    setBtn(pauseBtn, st === 'running' || st === 'queued', pausing ? '正在暂停…' : '暂停', !!busy || !!run.pause_requested);
    setBtn(resumeBtn, st === 'paused', busy === 'resume' ? '恢复中…' : '恢复运行', !!busy);
    setBtn(cancelBtn, !isTerminal(st), (run.cancel_requested || busy === 'cancel') ? '正在取消…' : '取消', !!busy || !!run.cancel_requested);
    setBtn(rerunBtn, isTerminal(st), '再次运行', !!busy);
  }

  function renderHeader(snap) {
    const run = snap.run || {};
    const wf = snap.workflow || {};
    const info = headerStatusInfo(run);
    const pill = $('#runStatusPill');
    if (pill) {
      pill.className = 'status-pill status-pill--' + info.cls;
      const wanted = '<i class="dot" aria-hidden="true"></i><span>' + esc(info.label) + '</span>';
      if (pill.dataset.sig !== wanted) { pill.innerHTML = wanted; pill.dataset.sig = wanted; }
    }
    const wfEl = $('#runWorkflow');
    if (wfEl) {
      const ver = run.workflow_version != null ? run.workflow_version : (wf.version != null ? wf.version : 1);
      const h = esc(run.workflow || wf.name || '—') + ' <span>v' + esc(String(ver)) + '</span>';
      if (wfEl.dataset.sig !== h) { wfEl.innerHTML = h; wfEl.dataset.sig = h; }
    }
    const idEl = $('#runIdText');
    if (idEl) idEl.textContent = run.id || '';
    const cEl = $('#runCreated');
    if (cEl) { cEl.textContent = '创建于 ' + fmtLocalTime(run.created_at, true); cEl.title = fmtDateTime(run.created_at); }
    const titleEl = $('#runTitle');
    if (titleEl) {
      const t = run.title || wf.title || run.workflow || '未命名运行';
      if (titleEl.textContent !== t) titleEl.textContent = t;
      titleEl.title = t;
    }
    const subEl = $('#runSub');
    if (subEl) {
      const parts = [];
      if (wf.description) parts.push(esc(wf.description));
      else if (wf.title) parts.push('<b>' + esc(wf.title) + '</b>');
      (wf.tags || []).forEach((t) => parts.push('<span class="tag">' + esc(String(t)) + '</span>'));
      if (!parts.length) parts.push('<b>' + esc(wf.name || run.workflow || '') + '</b> · ' + ((wf.nodes || []).length) + ' 个节点');
      const h = parts.join(' ');
      if (subEl.dataset.sig !== h) { subEl.innerHTML = h; subEl.dataset.sig = h; }
      subEl.title = wf.description || '';
    }
    const rh = $('#runHead');
    if (rh) rh.dataset.status = run.status || '';
    updateElapsed(snap);
    renderBudgets(snap);
    renderFacts(snap);
    syncControls(snap);
  }

  // ══════════════════════════════════════════════════════════════════════════
  //  RESULT LINE
  // ══════════════════════════════════════════════════════════════════════════
  function lastEndSummary(snap) {
    const specNodes = (snap.workflow && snap.workflow.nodes) || [];
    const ns = snap.nodes || {};
    let out = '';
    specNodes.forEach((n) => {
      if (n.type === 'end' && ns[n.id] && ns[n.id].last_summary) out = ns[n.id].last_summary;
    });
    return out;
  }

  function renderResult(snap) {
    const el = $('#resultLine');
    if (!el) return;
    const run = snap.run || {};
    if (!isTerminal(run.status)) { el.hidden = true; state.resultSig = ''; return; }
    let cls, icon, title, text, meta;
    if (run.status === 'completed') {
      cls = 'completed'; icon = 'checkCircle'; title = '运行完成';
      const r = run.result || {};
      text = r.summary || lastEndSummary(snap) || '工作流已完整执行并结算。';
      const verified = (r.verified_claims || (snap.claims || []).filter((c) => c.status === 'verified')).length;
      meta = 'verified ' + verified + ' · 工件 ' + (snap.artifacts || []).length + ' · 耗时 ' + G.formatDuration(computeElapsed(snap));
    } else if (run.status === 'failed') {
      cls = 'failed'; icon = 'alertCircle'; title = '运行失败';
      text = (run.error && run.error.message) || (run.result && run.result.summary) || lastEndSummary(snap) || '工作流以失败状态结束。';
      meta = '耗时 ' + G.formatDuration(computeElapsed(snap));
    } else {
      cls = 'cancelled'; icon = 'xCircle'; title = '运行已取消';
      text = run.cancel_reason ? ('取消原因：' + run.cancel_reason) : '运行被协作式取消，已产生的证据与工件保留在审计日志中。';
      meta = '耗时 ' + G.formatDuration(computeElapsed(snap));
    }
    const sig = hashStr([run.id, run.status, text, meta].join('|'));
    if (sig === state.resultSig && !el.hidden) return;
    state.resultSig = sig;
    el.className = 'resultline resultline--' + cls;
    el.innerHTML = '<span class="resultline__icon">' + svg(icon, 16) + '</span><b>' + esc(title) + '</b>' +
      '<span class="resultline__text">' + esc(text) + '</span><span class="resultline__meta">' + esc(meta) + '</span>';
    el.title = text;
    el.hidden = false;
  }

  // ══════════════════════════════════════════════════════════════════════════
  //  BLOCKER CARD
  // ══════════════════════════════════════════════════════════════════════════
  const BLOCKER_KIND_LABEL = {
    human_gate: '人工审批门', loop_limit_exceeded: '循环 / 访问上限', budget_exhausted: '预算耗尽',
    no_progress: '连续无进展', node_error: '节点执行失败', unhandled_outcome: '未匹配的 outcome',
    engine_restart: '引擎重启恢复'
  };
  const BLOCKER_ICON = {
    human_gate: 'hand', loop_limit_exceeded: 'loop', no_progress: 'loop', budget_exhausted: 'gauge',
    node_error: 'alert', unhandled_outcome: 'alert', engine_restart: 'restart'
  };
  const DETAIL_LABELS = {
    limit: '上限', used: '已用', max: '上限', current: '当前', steps: '步骤', visits: '访问',
    agent_calls: 'Agent 调用', tokens: 'Token', wall_seconds: '墙钟秒', reason: '原因', error: '错误',
    node: '节点', outcome: '结果', allowed: '允许值', last_outcome: '末次结果', key: '键', threshold: '阈值',
    budget: '预算项'
  };
  const BUDGET_LABELS = { steps: '步骤', visits: '访问次数', agent_calls: 'Agent 调用', tokens: 'Token', wall_seconds: '墙钟秒' };

  function blockerDetailChips(b) {
    const d = b && b.details;
    const out = [];
    const SKIP = { prompt: 1, decisions: 1, options: 1, message: 1, instructions: 1, node_id: 1, node: 1 };
    function pick(k, v, label) {
      if (v == null || typeof v === 'object') return;
      if (SKIP[k]) return;
      let sv = String(v);
      if (k === 'budget' && BUDGET_LABELS[sv]) sv = BUDGET_LABELS[sv];
      if (sv.length > 48) sv = sv.slice(0, 47) + '…';
      out.push('<span class="detail-chip">' + esc(label || DETAIL_LABELS[k] || k) + ' <b>' + esc(sv) + '</b></span>');
    }
    if (d && typeof d === 'object' && !Array.isArray(d)) {
      Object.keys(d).forEach((k) => {
        const v = d[k];
        if (v != null && typeof v !== 'object') pick(k, v);
        else if (v && typeof v === 'object' && !Array.isArray(v) && k !== 'options') {
          Object.keys(v).forEach((k2) => {
            const v2 = v[k2];
            if (v2 != null && typeof v2 !== 'object') pick(k2, v2, (DETAIL_LABELS[k] || k) + ' · ' + (DETAIL_LABELS[k2] || k2));
          });
        }
      });
    }
    return out.slice(0, 6).join('');
  }

  function gateOptionsFor(snap, b) {
    let opts = Array.isArray(b.options) && b.options.length ? b.options : null;
    if (!opts) {
      const spec = nodeSpecOf(snap, b.node_id);
      opts = (spec && Array.isArray(spec.decisions) && spec.decisions) || [];
    }
    return opts.map((o) => {
      if (typeof o === 'string') return { id: o, label: o, description: '' };
      return { id: o.id != null ? String(o.id) : '', label: o.label || o.id || '', description: o.description || '' };
    }).filter((o) => o.id);
  }

  function selectedGateDecision(snap, b, opts) {
    const chosen = state.gateSelection[b.id];
    if (chosen && opts.some((o) => o.id === chosen)) return chosen;
    return opts.length ? opts[0].id : '';
  }

  function isRiskDecision(id) {
    return /^(reject|deny|cancel|abort|rollback|rework|retry|退回|拒绝)/i.test(String(id || ''));
  }

  function renderBlocker(snap) {
    const slot = $('#blockerSlot');
    if (!slot) return;
    const open = openBlockers(snap);
    if (!open.length) {
      if (!slot.hidden) { slot.hidden = true; slot.innerHTML = ''; }
      state.blockerSig = '';
      return;
    }
    const sorted = open.slice().sort((a, b) => (a.kind === 'human_gate' ? 0 : 1) - (b.kind === 'human_gate' ? 0 : 1));
    const ctx = { snap: snap, open: sorted };
    const sigParts = {
      run: snap.run.id, status: snap.run.status, busy: state.busy, busyBlocker: state.busyBlocker,
      blockers: sorted.map((b) => [b.id, b.kind, b.title, b.message, b.node_id, b.created_at, b.details, b.options, b.status]),
      gatePrompt: sorted.filter((b) => b.kind === 'human_gate').map((b) => { const s = nodeSpecOf(snap, b.node_id); return s ? (s.prompt || '') : ''; }),
      gateSel: sorted.filter((b) => b.kind === 'human_gate').map((b) => selectedGateDecision(snap, b, gateOptionsFor(snap, b))),
      gateErr: state.gateErrors, retryErr: state.retryErrors
    };
    let html = '';
    const b = sorted[0];
    if (b.kind === 'human_gate') {
      const spec = nodeSpecOf(snap, b.node_id) || {};
      const opts = gateOptionsFor(snap, b);
      const sel = selectedGateDecision(snap, b, opts);
      const prompt = spec.prompt || b.message || '';
      let gateTitle = b.title || ('等待人工审批：' + (spec.title || b.node_id || ''));
      if (spec.title && gateTitle === '人工审批：' + spec.title) gateTitle = spec.title;
      const waiting = '<span class="blk-wait" data-blk-wait="' + esc(b.created_at || '') + '">已等待 ' + esc(G.formatDuration(Math.max(0, clockNow() - (parseIso(b.created_at) || clockNow())))) + '</span>';
      const busyMe = state.busy === 'decision' && state.busyBlocker === b.id;
      const err = state.gateErrors[b.id];
      html = '<div class="blocker blocker--gate" data-kind="human_gate" data-blocker-id="' + esc(b.id) + '">' +
        '<div class="blocker__main">' +
          '<div class="blocker__kicker"><span class="blk-ico">' + svg('hand', 13) + '</span> HUMAN GATE · 人工审批' +
            (b.node_id ? ' <span class="blk-node">' + esc(b.node_id) + '</span>' : '') + waiting + '</div>' +
          '<h2 class="blocker__title" title="' + esc(gateTitle) + '">' + esc(gateTitle) + '</h2>' +
          '<div class="blocker__prompt" tabindex="0" aria-label="人工审批提示">' + esc(prompt || '请审阅当前证据与结论，并选择下一步。') + '</div>' +
          (blockerDetailChips(b) ? '<div class="blocker__details">' + blockerDetailChips(b) + '</div>' : '') +
        '</div>' +
        '<div class="blocker__side">' +
          '<div class="gate-options" role="radiogroup" aria-label="审批决策">' +
            opts.map((o) => '<button type="button" class="gate-opt' + (o.id === sel ? ' is-selected' : '') + '" role="radio" aria-checked="' + (o.id === sel ? 'true' : 'false') + '" data-decision-opt="' + esc(o.id) + '" data-blocker-id="' + esc(b.id) + '" data-risk="' + (isRiskDecision(o.id) ? '1' : '0') + '"' + (state.busy ? ' disabled' : '') + '>' +
              '<span class="gate-opt__radio" aria-hidden="true"></span>' +
              '<span class="gate-opt__text"><span class="gate-opt__label">' + esc(o.label) + '</span>' +
              (o.description ? '<span class="gate-opt__desc">' + esc(o.description) + '</span>' : '') + '</span>' +
            '</button>').join('') +
          '</div>' +
          '<textarea class="gate-comment" data-gate-comment="' + esc(b.id) + '" rows="2" placeholder="审批意见（可选）：写入 decision.comment，并进入后续 Agent 上下文" aria-label="审批意见"' + (state.busy ? ' disabled' : '') + '>' + esc(state.gateDrafts[b.id] || '') + '</textarea>' +
          '<div class="gate-submit-row"><span class="hint">决策写入事件日志；gate 未决前不派发新节点</span>' +
            '<button type="button" class="btn btn--amber' + (busyMe ? ' btn--loading' : '') + '" data-gate-submit="' + esc(b.id) + '"' + (state.busy ? ' disabled' : '') + '>' + (busyMe ? '提交中…' : '提交决策') + '</button></div>' +
          (err ? '<div class="inline-error" role="alert">' + svg('alertCircle', 12) + '<span>' + esc(err) + '</span></div>' : '') +
        '</div>' +
        (sorted.length > 1 ? '<div class="blocker__extra"><span>另有 ' + (sorted.length - 1) + ' 个未决阻塞：</span>' + sorted.slice(1).map((x) => '<span class="detail-chip">' + esc(x.title || x.kind) + '</span>').join('') + '</div>' : '') +
      '</div>';
    } else {
      const kindLabel = BLOCKER_KIND_LABEL[b.kind] || b.kind || '阻塞';
      const busyMe = state.busy === 'retry' && state.busyBlocker === b.id;
      const err = state.retryErrors[b.id];
      const msg = b.message || '运行已暂停在新的步骤之前，需要补充引导或放宽预算后才能继续。';
      html = '<div class="blocker blocker--limit" data-kind="' + esc(b.kind || 'blocker') + '" data-blocker-id="' + esc(b.id) + '">' +
        '<div class="blocker__main">' +
          '<div class="blocker__kicker"><span class="blk-ico">' + svg(BLOCKER_ICON[b.kind] || 'alert', 13) + '</span> BLOCKER · ' + esc(kindLabel) +
            (b.node_id ? ' <span class="blk-node">' + esc(b.node_id) + '</span>' : '') + '</div>' +
          '<h2 class="blocker__title" title="' + esc(b.title || kindLabel) + '">' + esc(b.title || kindLabel) + '</h2>' +
          '<div class="blocker__message" tabindex="0">' + esc(msg) + '</div>' +
          (blockerDetailChips(b) ? '<div class="blocker__details">' + blockerDetailChips(b) + '</div>' : '') +
        '</div>' +
        '<div class="blocker__side">' +
          '<textarea class="retry-guidance" data-retry-guidance="' + esc(b.id) + '" rows="2" placeholder="补充引导（可选）：告诉后续 Agent 下一步怎么调整，会随重试进入上下文" aria-label="补充引导"' + (state.busy ? ' disabled' : '') + '>' + esc(state.retryDrafts[b.id] || '') + '</textarea>' +
          '<div class="retry-actions"><span class="extend-note" title="不传 extend 时控制面使用默认增量：steps+8, visits+2, agent_calls+4, tokens+50000, wall_seconds+120">' + svg('info', 11) + ' 重试默认放宽：步骤 <b>+8</b> · 访问 <b>+2</b> · Agent 调用 <b>+4</b> · Token <b>+50k</b> · 墙钟 <b>+120s</b></span>' +
            '<button type="button" class="btn btn--amber' + (busyMe ? ' btn--loading' : '') + '" data-retry-submit="' + esc(b.id) + '"' + (state.busy ? ' disabled' : '') + '>' + (busyMe ? '重试中…' : '补充引导并重试') + '</button></div>' +
          (err ? '<div class="inline-error" role="alert">' + svg('alertCircle', 12) + '<span>' + esc(err) + '</span></div>' : '') +
        '</div>' +
        (sorted.length > 1 ? '<div class="blocker__extra"><span>另有 ' + (sorted.length - 1) + ' 个未决阻塞：</span>' + sorted.slice(1).map((x) => '<span class="detail-chip">' + esc(x.title || x.kind) + '</span>').join('') + '</div>' : '') +
      '</div>';
    }
    const sig = hashStr(JSON.stringify(sigParts));
    if (sig === state.blockerSig && !slot.hidden) return;
    state.blockerSig = sig;
    slot.innerHTML = html;
    slot.hidden = false;
  }

  // ══════════════════════════════════════════════════════════════════════════
  //  STEER
  // ══════════════════════════════════════════════════════════════════════════
  function restoreSteerForRun(runId) {
    const input = $('#steerInput');
    const cb = $('#steerInterrupt');
    if (input) input.value = state.steerDrafts[runId] || '';
    if (cb) cb.checked = !!state.steerInterrupt[runId];
    state.steerError = '';
  }

  function syncSteer(snap) {
    const input = $('#steerInput');
    if (!input) return;
    const run = snap && snap.run;
    const st = run ? run.status : null;
    const enabled = !!run && !isTerminal(st);
    const running = st === 'running' || st === 'queued';
    const cb = $('#steerInterrupt');
    const send = $('#steerSendBtn');
    const wrap = $('#steerInterruptWrap');
    input.disabled = !enabled;
    input.placeholder = !run ? '选择运行后可发送引导…'
      : isTerminal(st) ? '运行已结束，引导输入已停用'
      : st === 'paused' ? '运行已暂停 · 引导会进入恢复后的后续上下文…'
      : st === 'blocked' ? '补充引导（可选）· 将进入重试 / 恢复后的后续上下文…'
      : '向后续上下文注入引导，例如：优先核对 UART ISR 的标志清除顺序…';
    if (cb) {
      cb.disabled = !enabled || !running;
      if (wrap) {
        wrap.classList.toggle('is-disabled', cb.disabled);
        wrap.title = !enabled ? '运行已结束，无法发送引导'
          : running ? '取消当前在途步骤，并携带新引导以同一 token 重跑（不消耗重试额度）'
          : '当前无在途步骤；暂停 / 阻塞时引导按排队处理，恢复后进入后续上下文';
      }
    }
    if (send) {
      send.disabled = !enabled || state.busy === 'steer';
      const lab = send.querySelector('span');
      if (lab) lab.textContent = state.busy === 'steer' ? '发送中…' : '发送引导';
    }
    const field = input.closest('.steerbar__field');
    if (field) field.classList.toggle('is-disabled', !enabled);
    const chip = $('#guidanceChip');
    if (chip) {
      const gd = (snap && snap.guidance) || [];
      if (gd.length) {
        chip.hidden = false;
        chip.textContent = '已注入 ' + gd.length + ' 条';
        chip.title = gd.map((g) => '[' + (g.author || 'developer') + '] ' + (g.message || '')).join('\n');
      } else {
        chip.hidden = true;
      }
    }
    const errEl = $('#steerError');
    if (errEl) {
      if (state.steerError) { errEl.hidden = false; errEl.textContent = state.steerError; }
      else { errEl.hidden = true; errEl.textContent = ''; }
    }
  }

  function setSteerError(msg) {
    state.steerError = msg || '';
    syncSteer(state.snapshot);
  }

  // ══════════════════════════════════════════════════════════════════════════
  //  GRAPH (layout via graph.js; pan / zoom / fit managed here)
  // ══════════════════════════════════════════════════════════════════════════
  let graphResizeObserver = null;

  function defaultSelectedNode(snap) {
    const specNodes = (snap.workflow && snap.workflow.nodes) || [];
    const ns = snap.nodes || {};
    const open = openBlockers(snap);
    const blkNode = open.find((b) => b.node_id && nodeSpecOf(snap, b.node_id));
    if (blkNode) return blkNode.node_id;
    const active = specNodes.find((n) => ['running', 'waiting'].indexOf((ns[n.id] || {}).status) >= 0);
    if (active) return active.id;
    const failed = specNodes.find((n) => (ns[n.id] || {}).status === 'failed');
    if (failed) return failed.id;
    let best = null, bestT = -1;
    specNodes.forEach((n) => {
      const st = ns[n.id] || {};
      if (n.type !== 'end' && st.ended_at) {
        const t = parseIso(st.ended_at) || 0;
        if (t >= bestT) { bestT = t; best = n.id; }
      }
    });
    if (best) return best;
    const withAttempts = specNodes.find((n) => ((ns[n.id] || {}).attempts || []).length);
    if (withAttempts) return withAttempts.id;
    return specNodes.length ? specNodes[0].id : null;
  }

  function getSelectedNodeId(snap) {
    const specNodes = (snap.workflow && snap.workflow.nodes) || [];
    const ids = new Set(specNodes.map((n) => n.id));
    const user = state.userNodeByRun.get(snap.run.id);
    if (user && ids.has(user)) return user;
    return defaultSelectedNode(snap);
  }

  function hideGraphHint() {
    const h = $('#graphHint');
    if (h) h.classList.add('is-hidden');
  }

  function applyGraphTransform() {
    const z = state.zoom;
    const world = $('#graphWorld');
    if (!world) return;
    world.style.transform = 'translate(' + z.tx.toFixed(2) + 'px,' + z.ty.toFixed(2) + 'px) scale(' + z.scale.toFixed(4) + ')';
    const pct = $('#zoomFitBtn');
    if (pct) pct.textContent = Math.round(z.scale * 100) + '%';
    if (z.layout) {
      world.style.width = z.layout.width + 'px';
      world.style.height = z.layout.height + 'px';
    }
  }

  function fitGraph() {
    const canvas = $('#graphCanvas');
    const z = state.zoom;
    const layout = z.layout;
    if (!canvas || !layout) return;
    const cw = canvas.clientWidth;
    if (!cw) return;
    const availW = Math.max(120, cw - 8);
    let scale = Math.min(1.06, Math.max(0.42, availW / Math.max(1, layout.width)));
    z.fit = scale;
    if (!z.touched) z.scale = scale;
    const targetH = Math.max(234, Math.min(334, Math.round(layout.height * z.scale + 14)));
    canvas.style.height = targetH + 'px';
    z.tx = (cw - layout.width * z.scale) / 2;
    z.ty = (targetH - layout.height * z.scale) / 2 + 1;
    z.touched = false;
    z.lastW = cw;
    applyGraphTransform();
    const hint = $('#graphHint');
    if (hint) hint.classList.remove('is-hidden');
    document.body.dataset.graphReady = '1';
  }

  function zoomBy(factor, cx, cy) {
    const z = state.zoom;
    const canvas = $('#graphCanvas');
    if (!canvas || !z.layout) return;
    const old = z.scale;
    const next = Math.max(0.42, Math.min(2.0, old * factor));
    if (Math.abs(next - old) < 1e-4) return;
    const px = cx == null ? canvas.clientWidth / 2 : cx;
    const py = cy == null ? canvas.clientHeight / 2 : cy;
    z.tx = px - (px - z.tx) * (next / old);
    z.ty = py - (py - z.ty) * (next / old);
    z.scale = next;
    z.touched = true;
    applyGraphTransform();
    hideGraphHint();
  }

  function flashNode(nodeId) {
    const el = $('.gnode[data-node-id="' + (window.CSS && CSS.escape ? CSS.escape(nodeId) : nodeId) + '"]');
    if (!el) return;
    el.classList.remove('is-pulse');
    void el.offsetWidth;
    el.classList.add('is-pulse');
    setTimeout(() => { try { el.classList.remove('is-pulse'); } catch (e) {} }, 950);
  }

  function locateNode(nodeId) {
    const z = state.zoom;
    const canvas = $('#graphCanvas');
    const layout = z.layout;
    if (!canvas || !layout || !layout.nodes[nodeId]) return;
    const node = layout.nodes[nodeId];
    const gp = $('#graphPanel');
    if (gp && gp.getBoundingClientRect) {
      const r = gp.getBoundingClientRect();
      if (r.top < 54 || r.bottom > window.innerHeight) {
        try { gp.scrollIntoView({ block: 'nearest', behavior: 'smooth' }); } catch (e) {}
      }
    }
    const scale = Math.max(z.scale, 0.92);
    z.scale = scale;
    z.touched = true;
    z.tx = canvas.clientWidth / 2 - (node.x + G.NODE_W / 2) * scale;
    z.ty = canvas.clientHeight / 2 - (node.y + G.NODE_H / 2) * scale;
    applyGraphTransform();
    hideGraphHint();
    flashNode(nodeId);
  }

  function renderGraph(snap, opts) {
    opts = opts || {};
    const canvas = $('#graphCanvas');
    const edges = $('#graphEdges');
    const nodesEl = $('#graphNodes');
    const statsEl = $('#graphStats');
    if (!canvas || !edges || !nodesEl) return;
    const layout = G.computeLayout(snap);
    const isNewRun = !state.zoom.layout || state.zoom.runId !== snap.run.id;
    state.zoom.layout = layout;
    state.zoom.runId = snap.run.id;
    const selected = getSelectedNodeId(snap);
    const markup = G.graphMarkup(layout, snap, selected);
    if (state._edgesHtml !== markup.edges) {
      edges.setAttribute('width', layout.width);
      edges.setAttribute('height', layout.height);
      edges.setAttribute('viewBox', '0 0 ' + layout.width + ' ' + layout.height);
      edges.innerHTML = markup.edges;
      state._edgesHtml = markup.edges;
    }
    if (state._nodesHtml !== markup.nodes) {
      nodesEl.innerHTML = markup.nodes;
      state._nodesHtml = markup.nodes;
    }
    if (statsEl) {
      const st = markup.stats;
      let h = '<span class="st">' + st.nodes + ' 节点</span><span class="st">' + st.edges + ' 边</span>';
      if (st.loops) h += '<span class="st st--loop">' + st.loops + ' 回边</span>';
      if (st.forks) h += '<span class="st">' + st.forks + ' 分支</span>';
      if (statsEl.dataset.sig !== h) { statsEl.innerHTML = h; statsEl.dataset.sig = h; }
    }
    if (isNewRun || opts.fit) {
      state.zoom.touched = false;
      document.body.dataset.graphReady = '0';
      requestAnimationFrame(() => {
        if (state.selectedRunId === snap.run.id) fitGraph();
      });
    } else {
      applyGraphTransform();
      document.body.dataset.graphReady = '1';
    }
  }

  // ══════════════════════════════════════════════════════════════════════════
  //  INSPECTOR (selected node: instructions, skills, attempts, manifest)
  // ══════════════════════════════════════════════════════════════════════════
  const SECTION_NAME_MAP = {
    system: '系统提示词', system_prompt: '系统提示词', systemPrompt: '系统提示词',
    user: '用户提示词', user_prompt: '用户提示词', instructions: '节点指令', node_instructions: '节点指令',
    role: '角色设定', rules: '规则', protocol: '输出协议', goal: '目标',
    facts_verified: '已验证事实', facts_supported: '待验证声明', facts_hypotheses: '假设',
    facts_assumptions: '前提', facts_rejected: '已拒绝声明', conflicts: '冲突',
    skills_loaded: '技能正文', skills_catalog: '技能目录', output_schema: '输出 Schema',
    facts: '事实与证据', claims: '事实与证据', evidence: '事实与证据',
    artifacts: '工件预览', artifact_previews: '工件预览', previews: '工件预览',
    skills: '技能正文', skill_catalog: '技能目录', catalog: '技能目录', tools: '工具说明', tool_catalog: '工具说明',
    guidance: '人工引导', guidance_section: '人工引导', open_questions: '开放问题',
    state: '运行态', inputs: '输入', rules: '规则', rules_section: '规则', history: '历史摘要',
    branch_results: '分支结果', human_decisions: '人工决策', last_error: '上次错误',
    header: '头部', footer: '尾部', output: '输出协议', output_protocol: '输出协议', schema: '输出 Schema',
    task: '任务', objective: '目标', context: '上下文'
  };
  const MANIFEST_COLORS = ['#4cc9bb', '#5f95dc', '#d8a04f', '#6fb3d3', '#8b9fb7', '#67b98b', '#c8835d', '#a5b55f'];

  function prettySectionName(name) {
    const s = String(name || '');
    if (SECTION_NAME_MAP[s]) return SECTION_NAME_MAP[s];
    if (/[\u4e00-\u9fff]/.test(s)) return s;
    return s.replace(/[_-]+/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
  }

  function factsSummary(f) {
    if (f == null) return '';
    if (typeof f === 'string' || typeof f === 'number') return String(f);
    if (Array.isArray(f)) return f.length + ' 项';
    if (typeof f === 'object') {
      const map = {
        verified: '已验证', supported: '待验证', supported_unverified: '待验证', hypothesis: '假设',
        hypotheses: '假设', assumptions: '前提', assumption: '前提', rejected: '已拒绝', unsupported: '无依据',
        conflicts: '冲突', total: '合计', open_questions: '开放问题', guidance: '引导'
      };
      const parts = [];
      Object.keys(f).forEach((k) => {
        const v = f[k];
        if (v == null) return;
        if (typeof v === 'number' && v === 0) return;
        if (Array.isArray(v) && !v.length) return;
        if (typeof v === 'object') parts.push((map[k] || k) + ' ' + (Array.isArray(v) ? v.length : JSON.stringify(v)));
        else parts.push((map[k] || k) + ' ' + v);
      });
      return parts.join(' · ') || '无';
    }
    return String(f);
  }

  function normalizeManifest(m, snap, attempt) {
    if (!m || typeof m !== 'object') return null;
    const policy = (snap.workflow && snap.workflow.policy) || {};
    const toNum = (v) => { const n = Number(v); return isFinite(n) ? n : null; };
    let budget = toNum(m.context_budget_tokens != null ? m.context_budget_tokens : (m.budget_tokens != null ? m.budget_tokens : (m.budget != null ? m.budget : policy.context_budget_tokens)));
    if (budget == null) budget = 0;
    const sections = [];
    function addSec(name, tokens, extra) {
      extra = extra || {};
      const tr = !!(extra.trimmed || extra.included === false || extra.included === 'false');
      sections.push({ name: String(name || 'section'), tokens: toNum(tokens) || 0, trimmed: tr, note: extra.note || extra.detail || '' });
    }
    const raw = m.sections;
    if (Array.isArray(raw)) {
      raw.forEach((s, i) => {
        if (typeof s === 'string') { addSec(s, 0); return; }
        if (!s || typeof s !== 'object') return;
        const name = s.name != null ? s.name : (s.label != null ? s.label : (s.section != null ? s.section : (s.id != null ? s.id : (s.title != null ? s.title : 'section ' + (i + 1)))));
        let tokens = 0;
        const cand = [s.tokens, s.token_estimate, s.estimated_tokens, s.token_count, s.tokens_est, s.count, s.value];
        for (let k = 0; k < cand.length; k++) { if (cand[k] != null && isFinite(Number(cand[k]))) { tokens = Number(cand[k]); break; } }
        addSec(name, tokens, s);
      });
    } else if (raw && typeof raw === 'object') {
      Object.keys(raw).forEach((k) => {
        const s = raw[k];
        if (typeof s === 'number') addSec(k, s);
        else if (s && typeof s === 'object') addSec(s.name || k, s.tokens != null ? s.tokens : (s.token_estimate != null ? s.token_estimate : (s.estimated_tokens != null ? s.estimated_tokens : s.token_count)), s);
      });
    }
    let usedRaw = null;
    const usedCands = [m.total_tokens, m.used_tokens, m.token_total, m.tokens_used, m.estimated_tokens, m.used];
    for (let i = 0; i < usedCands.length; i++) { if (usedCands[i] != null && isFinite(Number(usedCands[i]))) { usedRaw = Number(usedCands[i]); break; } }
    if (usedRaw == null && m.estimated_tokens && typeof m.estimated_tokens === 'object' && m.estimated_tokens.total != null) {
      usedRaw = toNum(m.estimated_tokens.total);
    }
    let used = usedRaw != null ? usedRaw : sections.reduce((a, s) => a + (s.tokens || 0), 0);
    if (!used && attempt && attempt.usage && attempt.usage.input_tokens != null) used = Number(attempt.usage.input_tokens) || 0;
    if (!budget && used) budget = 0;

    const extras = [];
    const skills = m.skills_loaded != null ? m.skills_loaded : (m.loaded_skills != null ? m.loaded_skills : (m.skills != null ? m.skills : (m.loaded != null ? m.loaded : null)));
    if (skills != null) {
      let arr = skills;
      if (arr && typeof arr === 'object' && !Array.isArray(arr)) arr = arr.name || arr.id || JSON.stringify(arr);
      if (Array.isArray(arr)) arr = arr.map((x) => (x && typeof x === 'object') ? (x.name || x.id || '') : String(x)).filter(Boolean);
      const sv = Array.isArray(arr) ? arr.join('、') : String(arr || '');
      extras.push({ label: '技能', value: sv || '无' });
    }
    const tools = m.tools != null ? m.tools : (m.tools_injected != null ? m.tools_injected : (m.injected_tools != null ? m.injected_tools : (m.tool_ids != null ? m.tool_ids : null)));
    if (tools != null) {
      let arr = tools;
      if (arr && typeof arr === 'object' && !Array.isArray(arr)) arr = arr.capability_id || arr.name || arr.id || JSON.stringify(arr);
      if (Array.isArray(arr)) arr = arr.map((x) => (x && typeof x === 'object') ? (x.capability_id || x.name || x.id || '') : String(x)).filter(Boolean);
      const tv = Array.isArray(arr) ? arr.join('、') : String(arr || '');
      extras.push({ label: '工具', value: tv || '无' });
    }
    const facts = m.facts != null ? m.facts : (m.fact_counts != null ? m.fact_counts : (m.fact_summary != null ? m.fact_summary : null));
    if (facts != null) extras.push({ label: '事实', value: factsSummary(facts) });
    const gd = m.guidance_ids != null ? m.guidance_ids : (m.guidance != null ? m.guidance : null);
    if (gd != null && (!Array.isArray(gd) || gd.length)) extras.push({ label: '引导', value: Array.isArray(gd) ? gd.join('、') : String(gd) });
    const decisionIds = m.human_decisions != null ? m.human_decisions : (m.decisions != null ? m.decisions : null);
    if (decisionIds != null) extras.push({ label: '人工决策', value: Array.isArray(decisionIds) ? decisionIds.map((x) => (x && typeof x === 'object') ? (x.decision || '') : String(x)).join('、') : String(decisionIds) });

    let trimmed = [];
    const tr = m.trimmed;
    if (Array.isArray(tr)) {
      trimmed = tr.map((x) => (typeof x === 'string') ? x : (x && typeof x === 'object' ? (x.name || x.section || x.label || JSON.stringify(x)) : String(x)));
    } else if (tr && typeof tr === 'object') {
      trimmed = Object.keys(tr).filter((k) => tr[k]).map((k) => prettySectionName(k));
    } else if (tr === true) {
      trimmed = ['存在被裁剪内容'];
    }
    sections.forEach((s) => { if (s.trimmed && trimmed.indexOf(s.name) < 0) trimmed.push(s.name); });

    return { budget, used, sections, extras, trimmed };
  }

  function manifestHtml(mf) {
    const denom = mf.budget > 0 ? mf.budget : Math.max(mf.used || 0, 1);
    let bar = '';
    const indexed = mf.sections.map((s, i) => ({ s: s, i: i }));
    indexed.forEach((item) => {
      const s = item.s;
      if (!(s.tokens > 0)) return;
      const pct = Math.max(1, Math.min(100, (s.tokens / denom) * 100));
      bar += '<span class="mseg" style="width:' + pct.toFixed(2) + '%;background:' + MANIFEST_COLORS[item.i % MANIFEST_COLORS.length] + '"></span>';
    });
    if (!bar) bar = '<span class="mseg" style="width:100%;background:#1b2c3d"></span>';
    const usedPct = mf.budget > 0 ? Math.round((mf.used / mf.budget) * 100) : null;
    function rowHtml(item) {
      const s = item.s;
      return '<div class="mrow' + (s.trimmed ? ' mrow--trim' : '') + '" title="' + esc(s.name + ' · ' + fmtNum(s.tokens) + ' tokens' + (s.trimmed ? '（已裁剪）' : '')) + '">' +
        '<span class="mrow__name"><span class="mrow__dot" style="background:' + MANIFEST_COLORS[item.i % MANIFEST_COLORS.length] + '"></span>' + esc(prettySectionName(s.name)) + '</span>' +
        '<span class="mrow__tok">' + (s.tokens > 0 ? fmtNum(s.tokens) : '—') + '</span></div>';
    }
    const withTokens = indexed.filter((x) => x.s.tokens > 0);
    const sorted = withTokens.slice().sort((a, b) => b.s.tokens - a.s.tokens);
    const top = sorted.slice(0, 8);
    const rest = sorted.slice(8);
    let rows = top.map(rowHtml).join('');
    if (rest.length) {
      rows += '<details class="manifest__more"><summary>其余 ' + rest.length + ' 个分区 · ' + fmtNum(rest.reduce((a, x) => a + x.s.tokens, 0)) + ' tok</summary><div class="manifest__rows">' + rest.map(rowHtml).join('') + '</div></details>';
    }
    let extras = '';
    if (mf.extras && mf.extras.length) {
      extras = '<div class="manifest__extra">' + mf.extras.map((e) => '<span class="mk"><b>' + esc(e.label) + '</b> ' + esc(e.value) + '</span>').join('') + '</div>';
    }
    let trim = '';
    if (mf.trimmed && mf.trimmed.length) {
      trim = '<div class="manifest__trim">' + svg('alert', 10) + '<span>已裁剪：' + esc(mf.trimmed.join('、')) + '</span></div>';
    }
    const note = (!mf.sections.length) ? '<div class="manifest__none">服务未返回分区分项，仅记录 token 总量。</div>' : '';
    return '<div class="manifest">' +
      '<div class="manifest__head"><span class="manifest__title">' + svg('layers', 11) + ' 上下文构成</span>' +
        '<span class="manifest__used"><b>' + fmtNum(mf.used) + '</b>' + (mf.budget > 0 ? ' / ' + fmtNum(mf.budget) : '') + ' tok' + (usedPct != null ? ' · ' + usedPct + '%' : '') + '</span></div>' +
      '<div class="manifest__bar" role="img" aria-label="上下文 token 构成">' + bar + '</div>' +
      (rows ? '<div class="manifest__rows">' + rows + '</div>' : '') + extras + trim + note +
    '</div>';
  }

  function attemptKey(nodeId, att, i) {
    return nodeId + '::' + (att && att.id ? att.id : ('idx-' + (i + 1)));
  }

  function isAttemptOpen(nodeId, att, i, total) {
    const key = attemptKey(nodeId, att, i);
    if (state.attemptCollapsed.has(key)) return false;
    if (i === total - 1) return true;
    return state.attemptExpanded.has(key);
  }

  const ATTEMPT_STATUS_LABEL = {
    running: 'running', completed: 'completed', failed: 'failed', timed_out: 'timed_out',
    cancelled: 'cancelled', interrupted: 'interrupted'
  };

  function attemptCardHtml(nodeId, att, i, total, snap) {
    const key = attemptKey(nodeId, att, i);
    const open = isAttemptOpen(nodeId, att, i, total);
    const status = att.status || 'completed';
    const idx = att.index != null ? att.index : (i + 1);
    const dur = att.duration_ms != null ? G.formatDuration(att.duration_ms) : (status === 'running' ? '进行中' : '—');
    let html = '<div class="attempt' + (open ? ' is-open' : '') + '" data-attempt-node="' + esc(nodeId) + '" data-attempt-key="' + esc(key) + '">' +
      '<button type="button" class="attempt__row" data-attempt-toggle="' + esc(key) + '" aria-expanded="' + (open ? 'true' : 'false') + '" title="展开 / 收起本次尝试">' +
        '<span class="attempt__idx">#' + esc(String(idx)) + '</span>' +
        '<span class="mini-status mini-status--' + esc(status) + '">' + esc(ATTEMPT_STATUS_LABEL[status] || status) + '</span>' +
        (att.outcome != null && att.outcome !== '' ? '<span class="attempt__outcome" title="outcome">' + esc(String(att.outcome)) + '</span>' : '') +
        '<span class="attempt__dur">' + esc(dur) + '</span>' +
        '<span class="attempt__chev">' + svg('chevronRight', 11) + '</span>' +
      '</button>';
    if (!open) return html + '</div>';

    let body = '';
    if (att.summary) body += '<div class="attempt__summary">' + esc(att.summary) + '</div>';
    else if (!att.error && status !== 'running') body += '<div class="attempt__summary attempt__summary--empty">（本次尝试没有 summary）</div>';
    if (att.error) {
      const ec = att.error.code || (att.error.error && att.error.error.code) || 'ERROR';
      const em = att.error.message || JSON.stringify(att.error);
      body += '<div class="attempt__error"><b>' + esc(String(ec)) + '</b>' + esc(String(em)) + '</div>';
    }
    const kv = [];
    if (att.usage && (att.usage.input_tokens != null || att.usage.output_tokens != null)) {
      kv.push('<span>输入 <b>' + fmtNum(att.usage.input_tokens || 0) + '</b></span>');
      kv.push('<span>输出 <b>' + fmtNum(att.usage.output_tokens || 0) + '</b></span>');
      if (att.usage.tokens != null) kv.push('<span>合计 <b>' + fmtNum(att.usage.tokens) + '</b></span>');
    }
    if (att.started_at) kv.push('<span>开始 <b>' + esc(fmtLocalTime(att.started_at, true)) + '</b></span>');
    if (att.ended_at) kv.push('<span>结束 <b>' + esc(fmtLocalTime(att.ended_at, true)) + '</b></span>');
    if (Array.isArray(att.tool_calls) && att.tool_calls.length) kv.push('<span>工具调用 <b>' + att.tool_calls.length + '</b></span>');
    if (Array.isArray(att.claims) && att.claims.length) kv.push('<span>claims <b>' + att.claims.length + '</b></span>');
    if (kv.length) body += '<div class="attempt__kv">' + kv.join('') + '</div>';
    if (Array.isArray(att.tool_calls) && att.tool_calls.length) {
      body += '<div class="attempt__tools">' + att.tool_calls.map((tc) => {
        const ok = tc.ok !== false && tc.ok !== undefined ? tc.ok : true;
        const cap = tc.capability || tc.name || tc.capability_id || 'tool';
        const t = (tc.summary ? ' · ' + tc.summary : '');
        return '<span class="chip chip--mono ' + (ok ? '' : 'chip--red') + '" title="' + esc(tc.summary || '') + '">' + svg(ok ? 'check' : 'alert', 9) + ' ' + esc(String(cap)) + (tc.duration_ms != null ? ' · ' + esc(G.formatDuration(tc.duration_ms)) : '') + '</span>';
      }).join('') + '</div>';
    }
    const mf = normalizeManifest(att.context_manifest, snap, att);
    if (mf) body += manifestHtml(mf);
    else if (att.context_manifest == null) {
      const ntype = (nodeSpecOf(snap, nodeId) || {}).type;
      body += '<div class="manifest__none">' + (ntype === 'tool' ? 'Tool 节点不构建 LLM 上下文，本次尝试未记录 manifest。' : '本次尝试未记录 Context manifest。') + '</div>';
    }
    html += '<div class="attempt__body">' + body + '</div></div>';
    return html;
  }

  function renderInspector(snap) {
    const body = $('#inspectorBody');
    const metaEl = $('#inspectorMeta');
    const locateBtn = $('#inspectorLocateBtn');
    if (!body || !snap) return;
    const sel = getSelectedNodeId(snap);
    const specNodes = (snap.workflow && snap.workflow.nodes) || [];
    const spec = specNodes.find((n) => n.id === sel) || null;
    if (locateBtn) locateBtn.hidden = !spec;
    if (metaEl) metaEl.textContent = spec ? (spec.id + ' · ' + (spec.type || 'agent')) : '';
    if (!spec) {
      if (state.inspectorSig !== 'none') {
        state.inspectorSig = 'none';
        state._inspSelected = null;
        body.innerHTML = '<div class="insp-empty"><div class="insp-empty__ico">' + svg('cpu', 26) + '</div>点击工作流图中的任意节点<br>查看指令、尝试记录与上下文构成</div>';
      }
      return;
    }
    const ns = (snap.nodes && snap.nodes[spec.id]) || {};
    const attempts = Array.isArray(ns.attempts) ? ns.attempts : [];
    const attSig = attempts.map((a, i) => [a.id, a.index, a.status, a.duration_ms, a.outcome, a.summary,
      a.error || null, a.usage || null, a.tool_calls || null, a.claims || null, a.verdicts || null,
      a.started_at, a.ended_at, a.context_manifest || null]);
    const sig = hashStr(JSON.stringify({
      run: snap.run.id, sid: spec.id, st: ns.status, visits: ns.visits, dur: ns.duration_ms, out: ns.last_outcome,
      spec: spec, att: attSig,
      col: Array.from(state.attemptCollapsed), exp: Array.from(state.attemptExpanded),
      term: snap.run.status, ctx: (snap.workflow && snap.workflow.policy && snap.workflow.policy.context_budget_tokens)
    }));
    if (sig === state.inspectorSig) return;
    const changedNode = state._inspSelected !== spec.id;
    state.inspectorSig = sig;
    state._inspSelected = spec.id;

    const type = spec.type || 'agent';
    const typeLabel = (G.TYPE_META[type] || { label: type }).label;
    const nodeStatus = ns.status || 'pending';
    const statusText = nodeStatus === 'pending' ? (isTerminal(snap.run.status) ? '未到达' : '待执行') : ({ running: '运行中', waiting: '等待人工', done: '已完成', failed: '失败' }[nodeStatus] || nodeStatus);
    const statusChip = { done: 'chip--green', running: 'chip--teal', waiting: 'chip--amber', failed: 'chip--red', pending: 'chip--muted' }[nodeStatus] || 'chip--muted';
    const subParts = [];
    if (spec.role) subParts.push('<span>角色 <code>' + esc(spec.role) + '</code></span>');
    subParts.push('<span>访问 <b class="mono">' + (ns.visits != null ? ns.visits : 0) + '</b> 次</span>');
    subParts.push('<span>耗时 <b class="mono">' + (ns.duration_ms != null ? G.formatDuration(ns.duration_ms) : '—') + '</b></span>');
    if (ns.last_outcome != null && ns.last_outcome !== '') subParts.push('<span>outcome <span class="insp-outcome' + (nodeStatus === 'failed' ? ' insp-outcome--fail' : '') + '">' + esc(String(ns.last_outcome)) + '</span></span>');

    let html = '<div class="insp-head">' +
      '<div class="insp-head__chips"><span class="typetag typetag--' + esc(type) + '">' + esc(type) + '</span>' +
        '<span class="chip ' + statusChip + '">' + esc(statusText) + '</span>' +
        (spec.verify_claims ? '<span class="chip chip--teal">独立验证</span>' : '') +
        '<span class="insp-head__id">#' + esc(spec.id) + '</span></div>' +
      '<div class="insp-head__title">' + esc(spec.title || spec.id) + '</div>' +
      '<div class="insp-head__sub">' + subParts.join('<span class="kvdot">·</span>') + '</div>' +
    '</div>';

    // Extra structural facts for non-agent nodes
    let extra = '';
    if (type === 'fork') {
      extra = '并行分支：' + (spec.branches || []).map((b) => '<code>' + esc(b) + '</code>').join('、') +
        (spec.join ? ' → 汇合 <code>' + esc(spec.join) + '</code>' : '') + '；分支最多并行执行，全部抵达汇合点后继续。';
    } else if (type === 'join') {
      extra = '汇合节点：等待各并行分支到达后继续后续节点。';
    } else if (type === 'human_gate') {
      extra = '人工审批门：到达后运行进入 <code>blocked</code>，等待人工决策；gate 未决前不派发新节点。决策：' +
        (spec.decisions || []).map((d) => '<code>' + esc(d.id) + '</code> ' + esc(d.label || '')).join(' / ');
    } else if (type === 'end') {
      extra = '结束节点：到达后结算运行（<code>' + esc(spec.status || 'completed') + '</code>）' +
        (spec.summary ? '；摘要模板：' + esc(String(spec.summary)) : '') + '。';
    } else {
      const bits = [];
      if (spec.verify_claims) bits.push('可提交 <code>claim_verdicts</code>（独立验证者）');
      if (spec.max_attempts != null) bits.push('max_attempts=<code>' + esc(String(spec.max_attempts)) + '</code>');
      if (spec.timeout_s != null) bits.push('timeout=<code>' + esc(String(spec.timeout_s)) + 's</code>');
      if (spec.output_schema) bits.push('受 output_schema 约束');
      if (spec.max_visits != null) bits.push('max_visits=<code>' + esc(String(spec.max_visits)) + '</code>');
      if (bits.length) extra = bits.join(' · ');
    }
    if (extra) html += '<div class="insp-extra">' + extra + '</div>';

    // Instructions
    if (spec.instructions || type === 'agent' || type === 'tool') {
      html += '<div class="insp-section"><div class="sec-title">节点指令 <span class="count">INSTRUCTIONS</span>' +
        '<span class="sec-title__tools">' + (spec.instructions ? '<button type="button" class="linkbtn" data-copy-instructions title="复制节点指令">' + svg('copy', 10) + '复制</button>' : '') + '</span></div>' +
        '<pre class="instructions" tabindex="0">' + esc(spec.instructions || '') + '</pre></div>';
    }

    // Skills & capabilities
    const skills = Array.isArray(spec.skills) ? spec.skills : [];
    const caps = Array.isArray(spec.capabilities) ? spec.capabilities : [];
    html += '<div class="insp-grid">' +
      '<div class="insp-row"><span class="insp-row__label">Skills</span><div class="chips">' +
        (skills.length ? skills.map((s) => '<span class="chip chip--teal">' + (String(s) === '*' ? '全部 Skills' : esc(String(s))) + '</span>').join('') : '<span class="chip chip--muted">未声明</span>') +
      '</div></div>' +
      '<div class="insp-row"><span class="insp-row__label">Capabilities</span><div class="chips">' +
        (caps.length ? caps.map((c) => '<span class="chip chip--mono">' + svg('terminal', 9) + ' ' + esc(String(c)) + '</span>').join('') : '<span class="chip chip--muted">未授权工具</span>') +
      '</div></div>' +
    '</div>';

    // Attempts
    html += '<div class="insp-section"><div class="sec-title">尝试记录 <span class="count">' + attempts.length + '</span>' +
      '<span class="sec-title__tools"><span class="muted" style="font-size:9px">点击展开 / 收起</span></span></div>';
    if (!attempts.length) {
      html += '<div class="insp-empty" style="min-height:0;padding:14px 8px">' +
        (type === 'fork' || type === 'join' ? '编排节点不产生 Agent 尝试。' : (isTerminal(snap.run.status) ? '该节点尚未执行（未到达）。' : '该节点尚未执行；首次尝试后会记录状态、摘要与上下文构成。')) + '</div>';
    } else {
      html += '<div class="attempts">' + attempts.map((a, i) => attemptCardHtml(spec.id, a, i, attempts.length, snap)).join('') + '</div>';
    }
    html += '</div>';

    const prevTop = body.scrollTop;
    body.innerHTML = html;
    body.scrollTop = changedNode ? 0 : prevTop;
  }

  // ══════════════════════════════════════════════════════════════════════════
  //  EVIDENCE LEDGER
  // ══════════════════════════════════════════════════════════════════════════
  const CLAIM_STATUS_LABEL = { verified: '已验证', supported: '待验证', hypothesis: '假设', assumption: '前提', rejected: '已拒绝', unsupported: '无依据' };
  const CLAIM_STATUS_CHIP = { verified: 'chip--verified', supported: 'chip--supported', hypothesis: 'chip--hypothesis', assumption: 'chip--assumption', rejected: 'chip--rejected', unsupported: 'chip--unsupported' };
  const LEDGER_GROUPS = [
    { key: 'verified', title: '已验证事实', raw: 'verified', hint: '可进入事实区' },
    { key: 'supported', title: '待独立验证', raw: 'supported', hint: '尚不可作事实' },
    { key: 'hypothesis', title: '假设与前提', raw: 'hypothesis / assumption', hint: '未验证' },
    { key: 'rejected', title: '已拒绝 / 无依据', raw: 'rejected / unsupported', hint: '不进入事实区' }
  ];
  const EVIDENCE_STATE_LABEL = { grounded: '已核验', quote_not_found: '引文未命中', artifact_missing: '工件缺失', unchecked: '未核验' };

  function claimBucket(c) {
    const st = c.status || 'unsupported';
    if (st === 'verified') return 'verified';
    if (st === 'supported') return 'supported';
    if (st === 'hypothesis' || st === 'assumption') return 'hypothesis';
    return 'rejected';
  }

  function claimConflicts(c, all) {
    const out = Array.isArray(c.conflicts_with) ? c.conflicts_with.slice() : [];
    if (!out.length) {
      (all || []).forEach((o) => {
        if (o && o.id !== c.id && Array.isArray(o.conflicts_with) && o.conflicts_with.indexOf(c.id) >= 0) out.push(o.id);
      });
    }
    return out.filter((x, i) => x && x !== c.id && out.indexOf(x) === i);
  }

  function claimCardHtml(c, all) {
    const st = c.status || 'unsupported';
    const bucket = claimBucket(c);
    const conflicts = claimConflicts(c, all);
    const evs = Array.isArray(c.evidence) ? c.evidence : [];
    const evItems = [];
    evs.forEach((ev) => {
      if (!ev || typeof ev !== 'object') return;
      const sk = ev.state || 'unchecked';
      const skLabel = EVIDENCE_STATE_LABEL[sk] || sk;
      const skCls = sk === 'grounded' ? 'grounded' : ((sk === 'quote_not_found' || sk === 'artifact_missing') ? 'bad' : 'warn');
      const loc = ev.locator ? '<span class="ev__loc" title="定位">' + esc(ev.locator) + '</span>' : '<span class="ev__loc">（未给定位）</span>';
      const quote = ev.quote ? '<div class="ev__quote">' + esc(ev.quote) + '</div>' : '';
      let art = '';
      if (ev.artifact_id) {
        art = '<button type="button" class="artifact-link" data-artifact="' + esc(ev.artifact_id) + '" title="预览工件 ' + esc(ev.artifact_id) + '">' + svg('doc', 10) + esc(shorten(ev.artifact_id, 16)) + ' ' + svg('arrowUpRight', 9) + '</button>';
      } else {
        art = '<span class="ev__missing">缺少 artifact_id</span>';
      }
      evItems.push('<div class="ev' + (skCls === 'bad' ? ' ev--bad' : (skCls === 'warn' ? ' ev--warn' : '')) + '">' +
        '<div class="ev__head">' + loc + '<span class="ev__state ev__state--' + skCls + '" title="evidence.state = ' + esc(String(sk)) + '">' + esc(skLabel) + '</span></div>' +
        quote + '<div class="ev__foot">' + art + '</div></div>');
    });
    let evHtml = evItems.slice(0, 2).join('');
    if (evItems.length > 2) {
      evHtml += '<details class="ev-more"><summary>展开其余 ' + (evItems.length - 2) + ' 条证据</summary><div class="evidence">' + evItems.slice(2).join('') + '</div></details>';
    }
    if (!evHtml) evHtml = '<div class="ev ev--warn"><div class="ev__head"><span class="ev__loc">（没有 evidence 项）</span></div></div>';

    const verdicts = Array.isArray(c.verdicts) ? c.verdicts : [];
    const lastV = verdicts.length ? verdicts[verdicts.length - 1] : null;
    let who = c.verified_by || (lastV && (lastV.by_node || lastV.verified_by || lastV.verifier_node || lastV.by || lastV.author_node || lastV.node_id)) || '';
    if (who && typeof who === 'object') who = who.name || who.node_id || who.id || '';
    const note = c.verification_note || (lastV && (lastV.reason || lastV.note)) || '';
    let noteHtml = '';
    if (note || who) {
      const label = bucket === 'verified' ? '验证意见' : (bucket === 'rejected' ? '否决意见' : '备注');
      noteHtml = '<div class="claim__note' + (bucket === 'rejected' ? ' claim__note--rejected' : '') + '">' +
        '<b>' + label + '</b>' + (who ? ' <span class="vwho">· ' + esc(String(who)) + '</span>' : '') +
        (note ? ' · ' + esc(String(note)) : '') + '</div>';
    }

    let conflictHtml = '';
    if (conflicts.length) {
      const links = conflicts.map((id) => '<button type="button" class="conflict-link" data-claim-jump="' + esc(id) + '" title="跳到冲突声明">' + esc(shorten(id, 16)) + '</button>').join('、');
      conflictHtml = '<div class="claim__conflict">' + svg('alert', 11) + '<span>冲突 · 与 ' + links + ' 针对' + (c.key ? '同一 key <code>' + esc(String(c.key)) + '</code>' : '同一议题') + ' 提出不同主张</span></div>';
    }

    const stLabel = CLAIM_STATUS_LABEL[st] || st;
    const stChip = CLAIM_STATUS_CHIP[st] || 'chip--unsupported';
    return '<article class="claim claim--' + bucket + '" id="claim-' + esc(c.id || '') + '" data-claim-id="' + esc(c.id || '') + '">' +
      '<div class="claim__top">' +
        '<span class="chip ' + stChip + '" title="claim.status = ' + esc(String(st)) + '">' + esc(stLabel) + '</span>' +
        '<span class="claim__kind">' + esc(String(c.kind || 'finding')) + '</span>' +
        (c.key ? '<span class="claim__key" title="冲突检测 key">' + esc(String(c.key)) + '</span>' : '') +
        '<button type="button" class="claim__author" data-node-jump="' + esc(c.author_node || '') + '" title="在图中定位提出该声明的节点">' + svg('arrowUpRight', 9) + esc(c.author_node || '—') + '</button>' +
        (c.confidence != null ? '<span class="claim__conf" title="模型自报置信度（不参与验证）">conf ' + Math.round(Number(c.confidence) * 100) + '%</span>' : '') +
      '</div>' +
      '<p class="claim__text' + (bucket === 'rejected' ? ' claim__text--rejected' : '') + '">' + esc(c.text || '') + '</p>' +
      '<div class="evidence">' + evHtml + '</div>' + noteHtml + conflictHtml +
    '</article>';
  }

  function renderLedger(snap, force) {
    const body = $('#ledgerBody');
    const metaEl = $('#ledgerMeta');
    if (!body || !snap) return;
    const claims = Array.isArray(snap.claims) ? snap.claims : [];
    const counts = { all: claims.length, verified: 0, supported: 0, hypothesis: 0, rejected: 0, conflict: 0 };
    claims.forEach((c) => {
      counts[claimBucket(c)] += 1;
      if (claimConflicts(c, claims).length) counts.conflict += 1;
    });
    if (state.ledgerFilter === 'conflict' && !counts.conflict) state.ledgerFilter = 'all';
    if (state.ledgerFilter !== 'all' && counts[state.ledgerFilter] == null) state.ledgerFilter = 'all';
    const filter = state.ledgerFilter;
    let html = '';
    if (!claims.length) {
      html = '<div class="ledger-empty"><div class="ledger-empty__ico">' + svg('shield', 26) + '</div><b>证据账本为空</b><br>Agent 声明 <span class="mono">finding</span> 时必须附上 artifact_id 与原文 quote；引文命中后进入待验证区，再由独立验证者提升为 verified。</div>';
      if (metaEl) metaEl.textContent = '暂无声明';
    } else {
      const filters = [
        { k: 'all', label: '全部', dot: '' },
        { k: 'verified', label: '已验证', dot: 'verified' },
        { k: 'supported', label: '待验证', dot: 'supported' },
        { k: 'hypothesis', label: '假设', dot: 'hypothesis' },
        { k: 'rejected', label: '已拒绝', dot: 'rejected' }
      ];
      if (counts.conflict) filters.push({ k: 'conflict', label: '冲突', dot: 'conflict' });
      html += '<div class="ledger-filters" role="group" aria-label="筛选证据声明">' + filters.map((f) =>
        '<button type="button" class="lf' + (filter === f.k ? ' is-active' : '') + '" data-ledger-filter="' + f.k + '" aria-pressed="' + (filter === f.k ? 'true' : 'false') + '">' +
          (f.dot ? '<span class="lf__dot lf__dot--' + f.dot + '"></span>' : '') + f.label + ' <span class="lf__n">' + (counts[f.k] || 0) + '</span></button>'
      ).join('') + '</div>';

      function groupHtml(key, title, raw, hint, list) {
        if (!list.length) return '';
        return '<div class="lgroup lgroup--' + key + '"><div class="lgroup__head"><span class="lgroup__bar"></span>' + esc(title) +
          ' <span class="lgroup__raw">' + esc(raw) + '</span><span class="lgroup__hint">' + esc(hint) + '</span></div>' +
          list.map((c) => claimCardHtml(c, claims)).join('') + '</div>';
      }
      if (filter === 'all') {
        LEDGER_GROUPS.forEach((g) => { html += groupHtml(g.key, g.title, g.raw, g.hint, claims.filter((c) => claimBucket(c) === g.key)); });
      } else if (filter === 'conflict') {
        html += groupHtml('conflict', '冲突声明', 'conflicts_with', '同一 key 的不同主张需由验证者裁决', claims.filter((c) => claimConflicts(c, claims).length));
      } else {
        const g = LEDGER_GROUPS.find((x) => x.key === filter);
        html += groupHtml(g.key, g.title, g.raw, g.hint, claims.filter((c) => claimBucket(c) === g.key));
      }
      html += '<div class="ledger-note">引擎复核规则：quote 需按空白归一化后在工件正文中命中；finding 至少一条 grounded 证据才为 supported；仅 verified 进入事实区。</div>';
      if (metaEl) metaEl.textContent = claims.length + ' 条声明 · ' + counts.verified + ' 已验证' + (counts.conflict ? ' · ' + counts.conflict + ' 冲突' : '');
    }
    const sig = hashStr(JSON.stringify({ r: snap.run.id, c: claims, f: filter }));
    if (!force && sig === state.ledgerSig) return;
    state.ledgerSig = sig;
    const prev = body.scrollTop;
    body.innerHTML = html;
    if (force) body.scrollTop = 0; else body.scrollTop = prev;
  }

  function focusClaim(claimId) {
    const snap = state.snapshot;
    const body = $('#ledgerBody');
    if (!snap || !body || !claimId) return;
    const find = () => {
      const nodes = body.querySelectorAll('[data-claim-id]');
      for (let i = 0; i < nodes.length; i++) if (nodes[i].dataset.claimId === claimId) return nodes[i];
      return null;
    };
    let el = find();
    if (!el) {
      state.ledgerFilter = 'all';
      renderLedger(snap, true);
      el = find();
    }
    if (!el) return;
    try { el.scrollIntoView({ block: 'center', behavior: 'smooth' }); } catch (e) { try { el.scrollIntoView(); } catch (e2) {} }
    el.classList.remove('is-flash'); void el.offsetWidth; el.classList.add('is-flash');
    setTimeout(() => { try { el.classList.remove('is-flash'); } catch (e) {} }, 1500);
  }

  // ══════════════════════════════════════════════════════════════════════════
  //  SIDE PANEL: EVENTS + ARTIFACTS
  // ══════════════════════════════════════════════════════════════════════════
  function syncSideTabs() {
    const snap = state.snapshot;
    const ec = $('#eventCount');
    const ac = $('#artifactCount');
    if (ec) ec.textContent = String(state.events.length);
    if (ac) ac.textContent = String(((snap && snap.artifacts) || []).length);
    $$('#sidePanel .sidetab').forEach((btn) => {
      const on = btn.dataset.sidetab === state.sideTab;
      btn.classList.toggle('is-active', on);
      btn.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    const eo = $('#eventOrderBtn');
    const eb = $('#eventBottomBtn');
    if (eo) {
      eo.hidden = state.sideTab !== 'events';
      eo.title = state.eventOrder === 'desc' ? '当前：最新在前 · 点击切换为时间正序' : '当前：时间正序 · 点击切换为最新在前';
    }
    if (eb) eb.hidden = state.sideTab !== 'events';
  }

  function eventsHtml(list, latestSeq) {
    if (!list.length) {
      return '<div class="side-empty"><div class="side-empty__ico">' + svg('terminal', 22) + '</div>事件流为空<br><span>运行产生的事件会实时出现在这里。</span></div>';
    }
    return list.map((ev) => {
      const type = ev.type || 'event';
      const cat = eventCat(type);
      return '<div class="event' + (ev.seq === latestSeq ? ' event--latest' : '') + '" data-cat="' + cat + '">' +
        '<span class="event__time">' + esc(fmtLocalTime(ev.ts, true)) + '</span>' +
        '<span class="event__rail"><span class="event__dot"></span></span>' +
        '<div class="event__main"><div class="event__msg">' + esc(ev.message || type) + '</div>' +
          '<div class="event__type"><span>' + esc(type) + '</span><span class="event__seq">#' + esc(String(ev.seq != null ? ev.seq : '—')) + '</span></div></div>' +
      '</div>';
    }).join('');
  }

  function artifactsHtml(arts) {
    if (!arts.length) {
      return '<div class="side-empty"><div class="side-empty__ico">' + svg('doc', 22) + '</div>尚无工件<br><span>Agent 产出与工具结果落盘后会列入这里，可点击预览正文。</span></div>';
    }
    return '<div class="artifacts-wrap">' + arts.map((a) => {
      const kind = String(a.kind || 'file');
      const kindCls = ['source', 'log', 'note', 'test', 'report'].indexOf(kind) >= 0 ? ' kind-tag--' + kind : '';
      return '<button type="button" class="art" data-artifact="' + esc(a.id) + '" title="预览工件 ' + esc(a.title || a.id) + '">' +
        '<div class="art__top"><span class="kind-tag' + kindCls + '">' + esc(kind) + '</span><span class="art__open">' + svg('arrowUpRight', 11) + '</span></div>' +
        '<div class="art__title">' + esc(a.title || a.id) + '</div>' +
        '<div class="art__meta">' + esc(fmtBytes(a.size)) + '<span class="sep">·</span>' + esc(a.origin_node || '—') + '<span class="sep">·</span>' + esc(shorten(a.id, 14)) + '</div>' +
      '</button>';
    }).join('') + '</div>';
  }

  function renderSide(snap, force) {
    const body = $('#sideBody');
    if (!body || !snap) return;
    syncSideTabs();
    if (state.sideTab === 'artifacts') {
      const arts = (snap.artifacts || []).slice().sort((a, b) => (parseIso(b.created_at) || 0) - (parseIso(a.created_at) || 0));
      const html = artifactsHtml(arts);
      if (!force && html === state.artifactsSig) return;
      state.artifactsSig = html;
      state._sideRun = snap.run.id;
      state._sideTab = 'artifacts';
      const prev = body.scrollTop;
      body.innerHTML = html;
      body.scrollTop = prev;
      return;
    }
    const asc = state.events.slice().sort((a, b) => (a.seq || 0) - (b.seq || 0));
    const list = state.eventOrder === 'desc' ? asc.slice().reverse() : asc;
    const latestSeq = asc.length ? asc[asc.length - 1].seq : null;
    const html = eventsHtml(list, latestSeq);
    if (!force && html === state.eventsSig) return;
    state.eventsSig = html;
    const firstRender = state._sideRun !== snap.run.id || state._sideTab !== 'events';
    const atTop = body.scrollTop <= 6;
    const atBottom = body.scrollTop + body.clientHeight >= body.scrollHeight - 8;
    const prevTop = body.scrollTop;
    body.innerHTML = html;
    state._sideRun = snap.run.id;
    state._sideTab = 'events';
    if (state.eventOrder === 'desc') body.scrollTop = (firstRender || atTop) ? 0 : prevTop;
    else body.scrollTop = (firstRender || atBottom) ? body.scrollHeight : prevTop;
  }

  // ══════════════════════════════════════════════════════════════════════════
  //  MODAL MARKUP
  // ══════════════════════════════════════════════════════════════════════════
  function renderModal(focus) {
    const root = $('#modalRoot');
    if (!root) return;
    if (!state.modal) { root.hidden = true; root.innerHTML = ''; return; }
    let html = '';
    if (state.modal.type === 'newrun') html = buildNewRunModal();
    else if (state.modal.type === 'artifact') html = buildArtifactModal();
    else if (state.modal.type === 'confirm-cancel') html = buildCancelModal();
    else if (state.modal.type === 'token') html = buildTokenModal();
    root.hidden = false;
    root.innerHTML = html;
    if (focus) {
      const target = root.querySelector('[data-autofocus]') || root.querySelector('.modal input:not([disabled]), .modal textarea:not([disabled]), .modal select:not([disabled])') || root.querySelector('.modal button');
      if (target) { try { target.focus({ preventScroll: true }); } catch (e) { try { target.focus(); } catch (e2) {} } }
    }
  }

  function selectedWorkflowSummary(name) {
    const list = (state.nr && state.nr.workflows) || [];
    return list.find((w) => w.name === name) || null;
  }

  function inputHintHtml(def, type) {
    const bits = [];
    if (Array.isArray(def.enum)) bits.push('可选值：' + def.enum.map(String).join(' / '));
    if (def.default !== undefined && def.default !== null && def.default !== '') {
      let ds = typeof def.default === 'string' ? def.default : JSON.stringify(def.default);
      if (ds.length > 36) bits.push('已预填默认值');
      else bits.push('默认值 ' + ds);
    }
    if (!bits.length) return '';
    return '<div class="field__foot">' + bits.map((b) => '<span>' + esc(b) + '</span>').join('<span class="sep">·</span>') + '</div>';
  }

  function buildInputField(nr, key, def, idx, isFirst) {
    def = def || {};
    const type = def.type || 'string';
    const req = def.required === true;
    const disabled = !!nr.pending;
    const val = nr.values && nr.values[key] != null ? nr.values[key] : '';
    const err = nr.errors && nr.errors[key];
    const wide = /(report|text|body|desc|prompt|message)/i.test(key) || String(def.default || '').length > 70 || String(val).length > 70;
    let control = '';
    const attrs = 'data-nr-field="' + esc(key) + '"' + (isFirst ? ' data-autofocus' : '') + (disabled ? ' disabled' : '');
    if (Array.isArray(def.enum) && def.enum.length) {
      const hasBlank = !req && !def.enum.map(String).some((x) => x === String(val));
      control = '<select ' + attrs + '>' + (hasBlank ? '<option value="">（不设置）</option>' : '') +
        def.enum.map((o) => '<option value="' + esc(String(o)) + '"' + (String(o) === String(val) ? ' selected' : '') + '>' + esc(String(o)) + '</option>').join('') + '</select>';
    } else if (type === 'boolean') {
      control = '<select ' + attrs + '>' + (req ? '' : '<option value="">（不设置）</option>') +
        '<option value="true"' + (String(val) === 'true' ? ' selected' : '') + '>true</option>' +
        '<option value="false"' + (String(val) === 'false' ? ' selected' : '') + '>false</option></select>';
    } else if (type === 'integer' || type === 'number') {
      control = '<input type="number" ' + attrs + ' value="' + esc(String(val)) + '" step="' + (type === 'integer' ? '1' : 'any') + '" placeholder="' + esc(req ? '必填，请输入数字' : '可选') + '" inputmode="decimal">';
    } else if (type === 'object' || type === 'array') {
      control = '<textarea ' + attrs + ' rows="3" spellcheck="false" placeholder="' + (type === 'object' ? '{ }' : '[ ]') + '">' + esc(String(val)) + '</textarea>';
    } else if (wide) {
      control = '<textarea ' + attrs + ' rows="3" spellcheck="false" placeholder="' + esc(req ? '必填' : '可选') + '">' + esc(String(val)) + '</textarea>';
    } else {
      control = '<input type="text" ' + attrs + ' value="' + esc(String(val)) + '" autocomplete="off" spellcheck="false" placeholder="' + esc(req ? '必填' : '可选') + '">';
    }
    return '<div class="field' + (err ? ' has-error' : '') + '" data-field="' + esc(key) + '">' +
      '<div class="field__label"><span class="field__key">' + esc(key) + '</span>' + (req ? '<span class="req">必填</span>' : '') +
        '<span class="field__type">' + esc(type) + '</span></div>' +
      (def.description ? '<div class="field__desc">' + esc(def.description) + '</div>' : '') +
      '<div class="field__control">' + control + '</div>' +
      (err ? '<div class="field__error">' + svg('alertCircle', 11) + '<span>' + esc(err) + '</span></div>' : '') +
      inputHintHtml(def, type) +
    '</div>';
  }

  function buildNewRunModal() {
    const nr = state.nr;
    if (!nr) return '';
    const wfs = nr.workflows || [];
    let left = '';
    if (nr.workflowsLoading) {
      left = '<div class="nr__skeleton" aria-hidden="true"><div class="skeleton" style="width:56%"></div>' +
        '<div class="skeleton" style="width:92%;height:34px"></div><div class="skeleton" style="width:92%;height:34px"></div>' +
        '<div class="skeleton" style="width:92%;height:34px"></div><div class="skeleton" style="width:74%"></div></div>';
    } else if (nr.workflowsError) {
      left = '<div class="nr__empty"><div class="nr__empty-ico">' + svg('alertCircle', 24) + '</div>无法读取工作流模板<br><span class="muted">' + esc(nr.workflowsError) + '</span><br>' +
        '<button type="button" class="btn btn--sm" data-newrun-retry-wf style="margin-top:9px">' + svg('refresh', 12) + '重试</button></div>';
    } else if (!wfs.length) {
      left = '<div class="nr__empty"><div class="nr__empty-ico">' + svg('layers', 24) + '</div>还没有可用工作流<br><span class="muted">在工作流目录添加 *.workflow.yaml 后重启服务。</span></div>';
    } else {
      left = '<div class="nr__lefthead"><span>工作流模板</span><span class="count">' + wfs.length + '</span></div>' +
        wfs.map((w) => {
          const active = nr.selected === w.name;
          const ver = w.latest != null ? w.latest : (w.version != null ? w.version : 1);
          return '<button type="button" class="wfitem' + (active ? ' is-active' : '') + '" data-wf-select="' + esc(w.name) + '" aria-pressed="' + (active ? 'true' : 'false') + '">' +
            '<div class="wfitem__title">' + esc(w.title || w.name) + '</div>' +
            '<div class="wfitem__name">' + esc(w.name) + ' · v' + esc(String(ver)) + '</div>' +
            ((w.tags || []).length ? '<div class="wfitem__tags">' + (w.tags || []).slice(0, 4).map((t) => '<span class="wftag">' + esc(String(t)) + '</span>').join('') + '</div>' : '') +
          '</button>';
        }).join('');
    }

    let right = '';
    const spec = nr.spec;
    if (nr.specLoading) {
      right = '<div class="nr__skeleton" aria-hidden="true" style="padding-top:8px"><div class="skeleton" style="width:46%;height:18px"></div>' +
        '<div class="skeleton" style="width:88%"></div><div class="skeleton" style="width:72%"></div>' +
        '<div class="skeleton" style="width:20%;height:22px"></div><div class="skeleton" style="width:100%;height:68px"></div>' +
        '<div class="skeleton" style="width:20%;height:22px"></div><div class="skeleton" style="width:100%;height:44px"></div></div>';
    } else if (nr.specError) {
      right = '<div class="nr__empty"><div class="nr__empty-ico">' + svg('alertCircle', 26) + '</div>读取工作流定义失败<br><span class="muted">' + esc(nr.specError) + '</span><br>' +
        '<button type="button" class="btn btn--sm" data-newrun-retry-spec style="margin-top:9px">' + svg('refresh', 12) + '重试</button></div>';
    } else if (!spec) {
      right = '<div class="nr__empty" style="padding-top:60px"><div class="nr__empty-ico">' + svg('layers', 26) + '</div>从左侧选择一个工作流模板<br><span class="muted">这里会显示它的输入定义与预算策略。</span></div>';
    } else {
      const inputsDef = spec.inputs || {};
      const inputKeys = Object.keys(inputsDef);
      const wfSum = selectedWorkflowSummary(nr.selected) || {};
      const policy = spec.policy || {};
      const metaChips = [];
      if (spec.entry) metaChips.push('入口 ' + spec.entry);
      metaChips.push(((spec.nodes || []).length) + ' 节点');
      if (policy.max_steps != null) metaChips.push('max_steps ' + policy.max_steps);
      if (policy.max_agent_calls != null) metaChips.push('max_agent_calls ' + policy.max_agent_calls);
      if (policy.max_tokens != null) metaChips.push('max_tokens ' + fmtCompact(policy.max_tokens));
      if (policy.max_parallel != null) metaChips.push('max_parallel ' + policy.max_parallel);
      if (policy.max_visits_per_node != null) metaChips.push('max_visits ' + policy.max_visits_per_node);
      if (spec.verify_claims) metaChips.push('verify_claims');
      const fields = inputKeys.map((k, i) => buildInputField(nr, k, inputsDef[k] || {}, i, i === 0)).join('');
      const loading = !!nr.pending;
      right = '<div class="nr__wfhead">' +
          '<div class="nr__wftitle">' + esc(wfSum.title || spec.title || nr.selected || '工作流') +
            '<span class="nr__wfver">' + esc(nr.selected || '') + ' @ v' + esc(String(nr.version != null ? nr.version : (spec.version != null ? spec.version : 1))) + '</span></div>' +
          (spec.description || wfSum.description ? '<div class="nr__wfdesc">' + esc(spec.description || wfSum.description) + '</div>' : '') +
          '<div class="nr__wfmeta">' + metaChips.map((m) => '<span class="wftag">' + esc(m) + '</span>').join('') + '</div>' +
        '</div>' +
        (nr.error ? '<div class="modal__error" role="alert">' + svg('alertCircle', 13) + '<div>' + esc(nr.error) + '</div></div>' : '') +
        '<div class="nr__section-label">运行标题 <span class="muted" style="font-weight:400;letter-spacing:0;font-size:9px">可选 · 留空则使用工作流标题</span></div>' +
        '<div class="field field--title"' + (inputKeys.length ? '' : ' data-empty-inputs="1"') + '>' +
          '<div class="field__control"><input type="text" data-nr-title value="' + esc(nr.title || '') + '" placeholder="' + esc(wfSum.title || spec.title || '默认使用工作流标题') + '" maxlength="140" autocomplete="off"' + (loading ? ' disabled' : '') + (inputKeys.length ? '' : ' data-autofocus') + '></div>' +
        '</div>' +
        '<div class="nr__section-label">输入参数 <span class="count">' + inputKeys.length + '</span>' +
          (inputKeys.length ? '<span class="muted" style="font-weight:400;letter-spacing:0;font-size:9px">带 <span class="req">必填</span> 的字段会由控制面校验</span>' : '') + '</div>' +
        (inputKeys.length ? '<div class="nr__inputs">' + fields + '</div>' :
          '<div class="nr__empty" style="padding:18px 8px">该工作流没有声明 inputs，可直接启动。</div>') +
        '<div class="nr__sample">' + svg('spark', 13) + '<span><b>用示例数据启动</b>：使用字段默认值；缺少必填项时填入示例文本并直接提交，适合快速验证演示工作流。</span></div>';
    }

    const loading = !!(nr.pending);
    const canSubmit = !!spec && !nr.specLoading && !loading;
    return '<div class="modal modal--newrun" role="dialog" aria-modal="true" aria-labelledby="nrTitle">' +
      '<div class="modal__head">' +
        '<div class="modal__head-main"><div class="modal__eyebrow">NEW RUN</div><div class="modal__title" id="nrTitle">新建运行</div>' +
          '<div class="modal__sub">选择工作流模板并填写输入参数。启动后会立即选中新运行，接入实时事件流与证据账本。</div></div>' +
        '<button type="button" class="iconbtn" data-modal-close aria-label="关闭新建运行" title="关闭">' + svg('close', 16) + '</button>' +
      '</div>' +
      '<div class="modal__body modal__body--flush"><div class="nr">' +
        '<div class="nr__left">' + left + '</div>' +
        '<div class="nr__right">' + right + '</div>' +
      '</div></div>' +
      '<div class="modal__foot">' +
        '<div class="foot-left">' + svg('info', 12) + '<span>输入会校验必填 / 类型 / 枚举；启动后自动选中新运行。</span></div>' +
        '<button type="button" class="btn" data-modal-close' + (loading ? ' disabled' : '') + '>取消</button>' +
        '<button type="button" class="btn btn--teal' + (nr.pending === 'sample' ? ' btn--loading' : '') + '" data-newrun-sample' + (canSubmit ? '' : ' disabled') + '>' + svg('spark', 13) + (nr.pending === 'sample' ? '启动示例中…' : '用示例数据启动') + '</button>' +
        '<button type="button" class="btn btn--primary' + (nr.pending === 'form' ? ' btn--loading' : '') + '" data-newrun-submit' + (canSubmit ? '' : ' disabled') + '>' + svg('play', 13) + (nr.pending === 'form' ? '启动中…' : '启动运行') + '</button>' +
      '</div>' +
    '</div>';
  }

  function buildCancelModal() {
    const m = state.modal || {};
    const snap = state.snapshot;
    const run = (snap && snap.run) || {};
    return '<div class="modal modal--sm" role="alertdialog" aria-modal="true" aria-labelledby="cancelTitle">' +
      '<div class="modal__head"><div class="modal__head-main"><div class="modal__eyebrow">CANCEL RUN</div><div class="modal__title" id="cancelTitle">取消这次运行？</div></div>' +
        '<button type="button" class="iconbtn" data-modal-close aria-label="关闭" title="关闭">' + svg('close', 16) + '</button></div>' +
      '<div class="modal__body">' +
        '<div class="confirm">' +
          '<div class="confirm__ico">' + svg('alertCircle', 20) + '</div>' +
          '<div><div class="confirm__title">' + esc(run.title || run.id || '当前运行') + '</div>' +
            '<div class="confirm__text">将向运行 <span class="mono">' + esc(shorten(run.id || '', 24)) + '</span> 发送取消请求：在途 Agent / Tool 尝试会被协作式取消，待执行节点不再派发；已落盘的工件、证据与事件仍保留在审计日志中。</div>' +
            '<div class="confirm__hint">取消后运行进入终态 <span class="mono">cancelled</span>，之后不能再恢复、steer 或决策。</div></div>' +
        '</div>' +
        (m.error ? '<div class="inline-error confirm__error" role="alert">' + svg('alertCircle', 12) + '<span>' + esc(m.error) + '</span></div>' : '') +
      '</div>' +
      '<div class="modal__foot"><button type="button" class="btn" data-modal-close data-autofocus' + (m.pending ? ' disabled' : '') + '>继续运行</button>' +
        '<button type="button" class="btn btn--danger' + (m.pending ? ' btn--loading' : '') + '" data-confirm-cancel' + (m.pending ? ' disabled' : '') + '>' + (m.pending ? '正在取消…' : '确认取消') + '</button></div>' +
    '</div>';
  }

  function buildTokenModal() {
    return '<div class="modal modal--sm" role="dialog" aria-modal="true" aria-labelledby="tokenTitle">' +
      '<div class="modal__head"><div class="modal__head-main"><div class="modal__eyebrow">ACCESS TOKEN</div><div class="modal__title" id="tokenTitle">访问令牌</div>' +
        '<div class="modal__sub">控制面启用鉴权时，API 与 SSE 都需要携带令牌。令牌只保存在当前浏览器 localStorage，并随请求发送。</div></div>' +
        '<button type="button" class="iconbtn" data-modal-close aria-label="关闭" title="关闭">' + svg('close', 16) + '</button></div>' +
      '<div class="modal__body">' +
        (state.tokenError ? '<div class="modal__error">' + svg('alertCircle', 13) + '<div>' + esc(state.tokenError) + '</div></div>' : '') +
        '<div class="token-field"><input type="text" data-token-input value="' + esc(state.tokenDraft || '') + '" placeholder="粘贴 Bearer Token / X-AgentLoom-Token" autocomplete="off" spellcheck="false" data-autofocus aria-label="访问令牌"></div>' +
        '<div class="state-hint" style="text-align:left;margin-top:8px">令牌会写入 <span class="mono">localStorage.agentloom_token</span>，并附加到 API 的 Authorization 头与 SSE 的 <span class="mono">?token=</span>。也可直接访问 <span class="mono">/?token=&lt;TOKEN&gt;</span>。</div>' +
      '</div>' +
      '<div class="modal__foot"><button type="button" class="btn" data-modal-close>取消</button><button type="button" class="btn btn--primary" data-token-save>保存并重试</button></div>' +
    '</div>';
  }

  function buildArtifactModal() {
    const m = state.modal || {};
    const a = state.artifact || {};
    const d = a.data;
    const title = (d && d.title) || a.fallbackTitle || m.id || '工件预览';
    let body = '';
    if (a.loading) {
      body = '<div class="artm__state"><div class="spinner" style="width:20px;height:20px"></div><div>正在读取工件正文…</div><div class="mono" style="font-size:9.5px;color:#5b7086">' + esc(m.id || '') + '</div></div>';
    } else if (a.error) {
      body = '<div class="artm__state"><div class="state-ico state-ico--error" style="width:44px;height:44px;border-radius:12px">' + svg('alertCircle', 20) + '</div>' +
        '<div style="color:#ffb4b4;max-width:440px;word-break:break-word">无法读取工件：' + esc(a.error) + '</div>' +
        '<button type="button" class="btn btn--sm" data-artifact-retry>' + svg('refresh', 12) + '重试</button></div>';
    } else if (d) {
      const kind = String(d.kind || 'file');
      const isMd = /markdown/i.test(d.media_type || '') || /\.md$/i.test(d.title || '');
      let content;
      if (typeof d.content !== 'string') content = '<pre class="artm__pre">' + esc(d.content == null ? '' : JSON.stringify(d.content, null, 2)) + '</pre>';
      else content = isMd ? safeMarkdown(d.content) : '<pre class="artm__pre">' + esc(d.content) + '</pre>';
      body = '<div class="artm__meta">' +
          '<span class="chip chip--teal">' + svg('doc', 10) + ' ' + esc(kind) + '</span>' +
          '<span class="chip chip--mono">' + esc(d.media_type || 'text/plain') + '</span>' +
          '<span class="chip chip--mono">' + esc(fmtBytes(d.size)) + '</span>' +
          (d.origin_node ? '<span class="chip">来源 <b class="mono" style="font-weight:500">' + esc(d.origin_node) + '</b></span>' : '') +
          (d.created_at ? '<span class="chip chip--muted">' + esc(fmtDateTime(d.created_at)) + '</span>' : '') +
        '</div>' +
        '<div class="artm__content">' + content + '</div>';
    }
    return '<div class="modal modal--artifact" role="dialog" aria-modal="true" aria-labelledby="artTitle">' +
      '<div class="modal__head">' +
        '<div class="modal__head-main"><div class="modal__eyebrow">ARTIFACT · 工件预览</div><div class="modal__title" id="artTitle">' + esc(title) + '</div>' +
          '<div class="modal__sub mono">' + esc(m.id || '') + (d && d.kind ? ' · ' + esc(d.kind) : '') + (d && d.origin_node ? ' · 来自 ' + esc(d.origin_node) : '') + '</div></div>' +
        '<button type="button" class="iconbtn" data-modal-close aria-label="关闭工件预览" title="关闭">' + svg('close', 16) + '</button>' +
      '</div>' +
      '<div class="modal__body modal__body--artifact">' + body + '</div>' +
      '<div class="modal__foot">' +
        '<div class="artm__foot-info" title="' + esc(d && d.sha256 ? 'sha256 ' + d.sha256 : '') + '">' +
          (d ? 'sha256 ' + esc(shorten(d.sha256 || '—', 24)) + ' · ' + esc(String(d.encoding || 'utf-8')) + ' · ' + esc(d.id || m.id || '') : esc(m.id || '')) +
        '</div>' +
        '<button type="button" class="btn" data-modal-close' + (a.loading ? ' data-autofocus' : '') + '>关闭</button>' +
        (d ? '<button type="button" class="btn btn--teal" data-artifact-copy>' + svg('copy', 12) + '复制正文</button>' : '') +
      '</div>' +
    '</div>';
  }

  function safeMarkdown(md) {
    try {
      let text = String(md || '').replace(/\r\n?/g, '\n');
      const blocks = [];
      text = text.replace(/```([a-zA-Z0-9_+-]*)\n?([\s\S]*?)```/g, function (m, lang, code) {
        blocks.push('<pre><code>' + esc(String(code).replace(/\n$/, '')) + '</code></pre>');
        return '\u0000BLOCK' + (blocks.length - 1) + '\u0000';
      });
      function inline(s) {
        let t = esc(s);
        t = t.replace(/`([^`]+)`/g, '<code>$1</code>');
        t = t.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
        t = t.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, function (m, label, url) {
          return /^(https?:|#|\/|\.)/i.test(url) ? '<a href="' + url.replace(/"/g, '&quot;') + '" target="_blank" rel="noopener noreferrer">' + label + '</a>' : label;
        });
        return t;
      }
      const lines = text.split('\n');
      let out = '';
      let i = 0;
      while (i < lines.length) {
        const line = lines[i];
        const blk = line.match(/^\u0000BLOCK(\d+)\u0000$/);
        if (blk) { out += blocks[Number(blk[1])]; i++; continue; }
        if (!line.trim()) { i++; continue; }
        const h = line.match(/^(#{1,4})\s+(.*)$/);
        if (h) { const lvl = Math.min(4, h[1].length); out += '<h' + lvl + '>' + inline(h[2]) + '</h' + lvl + '>'; i++; continue; }
        if (/^\s*([-*_])(?:\s*\1){2,}\s*$/.test(line)) { out += '<hr>'; i++; continue; }
        if (/^\s*>\s?/.test(line)) {
          const buf = [];
          while (i < lines.length && /^\s*>\s?/.test(lines[i])) { buf.push(inline(lines[i].replace(/^\s*>\s?/, ''))); i++; }
          out += '<blockquote>' + buf.join('<br>') + '</blockquote>';
          continue;
        }
        if (/^\s*[-*+]\s+/.test(line)) {
          const buf = [];
          while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) { buf.push('<li>' + inline(lines[i].replace(/^\s*[-*+]\s+/, '')) + '</li>'); i++; }
          out += '<ul>' + buf.join('') + '</ul>';
          continue;
        }
        if (/^\s*\d+[.)]\s+/.test(line)) {
          const buf = [];
          while (i < lines.length && /^\s*\d+[.)]\s+/.test(lines[i])) { buf.push('<li>' + inline(lines[i].replace(/^\s*\d+[.)]\s+/, '')) + '</li>'); i++; }
          out += '<ol>' + buf.join('') + '</ol>';
          continue;
        }
        const buf = [];
        while (i < lines.length && lines[i].trim() && !/^(#{1,4})\s+/.test(lines[i]) &&
          !/^\s*([-*_])(?:\s*\1){2,}\s*$/.test(lines[i]) && !/^\s*>\s?/.test(lines[i]) &&
          !/^\s*[-*+]\s+/.test(lines[i]) && !/^\s*\d+[.)]\s+/.test(lines[i]) && !/^\u0000BLOCK\d+\u0000$/.test(lines[i])) {
          buf.push(inline(lines[i])); i++;
        }
        if (buf.length) out += '<p>' + buf.join('<br>') + '</p>'; else i++;
      }
      return '<div class="md">' + out + '</div>';
    } catch (e) {
      return '<pre class="artm__pre">' + esc(String(md || '')) + '</pre>';
    }
  }

  // ══════════════════════════════════════════════════════════════════════════
  //  NEW RUN FLOW
  // ══════════════════════════════════════════════════════════════════════════
  const SAMPLE_BUG_REPORT = 'USART1 在 2 Mbaud 连续收包时偶发丢字节，FIFO 溢出标志 ORE 置位。请结合固件源码与现场日志定位根因，并给出带证据的结论。';

  function valueToForm(v, def) {
    const type = (def && def.type) || 'string';
    if (v === undefined || v === null || v === '') return '';
    if (type === 'object' || type === 'array') return typeof v === 'string' ? v : JSON.stringify(v, null, 2);
    if (type === 'boolean') return v === true || v === 'true' ? 'true' : (v === false || v === 'false' ? 'false' : '');
    return String(v);
  }

  function initialFormValues(spec, prefill) {
    const inputs = spec.inputs || {};
    const pre = (prefill && prefill.inputs) || {};
    const vals = {};
    Object.keys(inputs).forEach((key) => {
      const d = inputs[key] || {};
      let v;
      if (has(pre, key)) v = pre[key];
      else if (has(d, 'default')) v = d.default;
      else if (Array.isArray(d.enum) && d.enum.length) v = d.enum[0];
      else if (d.type === 'boolean') v = d.required === true ? true : '';
      else if (d.type === 'object') v = d.required === true ? {} : '';
      else if (d.type === 'array') v = d.required === true ? [] : '';
      else v = '';
      vals[key] = valueToForm(v, d);
    });
    return vals;
  }

  function openNewRun(prefill) {
    if (state.modal) closeModal(true);
    state.nr = {
      workflows: null, workflowsLoading: true, workflowsError: '',
      selected: null, version: null, versionPrefill: null, spec: null, specLoading: false, specError: '',
      values: {}, errors: {}, title: (prefill && prefill.title) || '',
      error: '', pending: null, prefill: prefill || null, seq: 0, inputKeys: []
    };
    openModal({ type: 'newrun' });
    loadWorkflowsForModal(prefill || null);
  }

  async function loadWorkflowsForModal(prefill) {
    const nr = state.nr;
    if (!nr) return;
    nr.workflowsLoading = true;
    nr.workflowsError = '';
    nr.workflows = null;
    renderModal(false);
    try {
      const data = await api('/workflows');
      if (state.nr !== nr) return;
      nr.workflows = Array.isArray(data && data.workflows) ? data.workflows : [];
      state.workflows = nr.workflows;
    } catch (err) {
      if (state.nr !== nr) return;
      nr.workflows = null;
      nr.workflowsLoading = false;
      nr.workflowsError = errText(err);
      renderModal(false);
      return;
    }
    if (state.nr !== nr) return;
    nr.workflowsLoading = false;
    const list = nr.workflows || [];
    if (!list.length) { nr.selected = null; renderModal(false); return; }
    const target = (prefill && prefill.workflow) || nr.selected;
    const wf = list.find((w) => w.name === target) || list[0];
    nr.selected = wf.name;
    await selectWorkflowInModal(wf.name, prefill && prefill.workflow === wf.name ? prefill : null);
  }

  async function selectWorkflowInModal(name, prefill) {
    const nr = state.nr;
    if (!nr) return;
    const list = nr.workflows || [];
    if (!list.some((w) => w.name === name)) return;
    nr.selected = name;
    nr.spec = null;
    nr.specError = '';
    nr.specLoading = true;
    nr.errors = {};
    nr.error = '';
    nr.version = null;
    nr.versionPrefill = prefill && prefill.version != null ? prefill.version : null;
    nr.prefill = prefill || null;
    nr.seq = (nr.seq || 0) + 1;
    const seq = nr.seq;
    renderModal(false);
    try {
      const q = nr.versionPrefill != null ? '?version=' + encodeURIComponent(nr.versionPrefill) : '';
      const wf = await api('/workflows/' + encodeURIComponent(name) + q);
      if (state.nr !== nr || nr.seq !== seq || nr.selected !== name) return;
      const spec = (wf && wf.spec) || null;
      if (!spec) throw new ApiError('BAD_RESPONSE', '工作流响应缺少 spec');
      nr.spec = spec;
      nr.version = wf.version != null ? wf.version : (spec.version != null ? spec.version : null);
      nr.specLoading = false;
      nr.values = initialFormValues(spec, prefill);
      nr.inputKeys = Object.keys(spec.inputs || {});
      renderModal(true);
    } catch (err) {
      if (state.nr !== nr || nr.seq !== seq) return;
      nr.specLoading = false;
      nr.specError = errText(err);
      renderModal(false);
    }
  }

  function sampleValueFor(def) {
    def = def || {};
    if (has(def, 'default')) return def.default;
    if (Array.isArray(def.enum) && def.enum.length) return def.enum[0];
    if (def.type === 'boolean') return true;
    if (def.type === 'integer' || def.type === 'number') return 1;
    if (def.type === 'object') return {};
    if (def.type === 'array') return [];
    return SAMPLE_BUG_REPORT;
  }

  function validateInputs(defs, values) {
    const inputs = {};
    const errors = {};
    Object.keys(defs || {}).forEach((key) => {
      const d = defs[key] || {};
      const type = d.type || 'string';
      const raw = values ? values[key] : '';
      const empty = raw === undefined || raw === null || String(raw).trim() === '';
      if (empty) {
        if (d.required === true) errors[key] = '必填项：请输入或选择值';
        return;
      }
      let v;
      if (Array.isArray(d.enum) && d.enum.length) {
        const idx = d.enum.map(String).indexOf(String(raw));
        if (idx < 0) { errors[key] = '必须是可选值之一：' + d.enum.map(String).join(' / '); return; }
        v = d.enum[idx];
      } else if (type === 'integer') {
        if (!/^-?\d+$/.test(String(raw).trim())) { errors[key] = '请输入整数'; return; }
        v = parseInt(String(raw).trim(), 10);
      } else if (type === 'number') {
        const n = Number(raw);
        if (!isFinite(n)) { errors[key] = '请输入有效数字'; return; }
        v = n;
      } else if (type === 'boolean') {
        if (raw !== 'true' && raw !== 'false' && raw !== true && raw !== false) { errors[key] = '请选择 true 或 false'; return; }
        v = raw === true || raw === 'true';
      } else if (type === 'object' || type === 'array') {
        let parsed;
        try { parsed = JSON.parse(String(raw)); } catch (e) { errors[key] = 'JSON 解析失败：' + e.message; return; }
        if (type === 'array' && !Array.isArray(parsed)) { errors[key] = '需要一个 JSON 数组，例如 [1, 2]'; return; }
        if (type === 'object' && (Array.isArray(parsed) || parsed === null || typeof parsed !== 'object')) { errors[key] = '需要一个 JSON 对象，例如 {"k": "v"}'; return; }
        v = parsed;
      } else {
        v = String(raw);
      }
      inputs[key] = v;
    });
    return { inputs, errors };
  }

  function findNrField(key) {
    const els = $$('#modalRoot [data-nr-field]');
    for (let i = 0; i < els.length; i++) if (els[i].dataset.nrField === key) return els[i];
    return null;
  }

  async function submitNewRunFromModal(useSample) {
    const nr = state.nr;
    if (!nr || nr.pending || nr.specLoading || !nr.spec) return;
    const spec = nr.spec;
    const defs = spec.inputs || {};
    const keys = Object.keys(defs);
    let values = Object.assign({}, nr.values);
    if (useSample) {
      keys.forEach((k) => { values[k] = valueToForm(sampleValueFor(defs[k] || {}), defs[k] || {}); });
      nr.values = Object.assign({}, values);
      nr.title = nr.title || '';
    }
    const checked = validateInputs(defs, values);
    if (Object.keys(checked.errors).length) {
      nr.errors = checked.errors;
      nr.error = '';
      nr.pending = null;
      renderModal(false);
      const firstKey = keys.find((k) => checked.errors[k]);
      const el = firstKey ? findNrField(firstKey) : null;
      if (el) {
        try { el.focus({ preventScroll: true }); } catch (e) { try { el.focus(); } catch (e2) {} }
        const field = el.closest('.field');
        if (field && field.scrollIntoView) { try { field.scrollIntoView({ block: 'center', behavior: 'smooth' }); } catch (e) {} }
      }
      return;
    }
    nr.errors = {};
    nr.error = '';
    nr.pending = useSample ? 'sample' : 'form';
    renderModal(false);
    const body = { workflow: nr.selected, inputs: checked.inputs };
    if (nr.version != null) body.version = nr.version;
    const title = String(nr.title || '').trim();
    if (title) body.metadata = { title };
    try {
      const snap = await api('/runs', { method: 'POST', body });
      if (!snap || !snap.run || !snap.run.id) throw new ApiError('BAD_RESPONSE', '启动运行成功但未返回运行快照');
      const newId = snap.run.id;
      state.nr = null;
      closeModal(true);
      state.runFilter = 'all';
      state.snapshots.set(newId, snap);
      toast('<b>已启动运行</b> ' + esc(shorten(newId, 24)), 'success');
      await loadRuns({ quiet: true });
      state.userNodeByRun.delete(newId);
      await selectRun(newId);
    } catch (err) {
      if (state.nr === nr) {
        nr.pending = null;
        nr.error = '启动运行失败：' + errText(err) + (err && err.details ? ' · ' + (typeof err.details === 'string' ? err.details : JSON.stringify(err.details)) : '');
        renderModal(false);
        const eb = $('#modalRoot .modal__error');
        if (eb && eb.scrollIntoView) { try { eb.scrollIntoView({ block: 'nearest', behavior: 'smooth' }); } catch (e) {} }
      }
      toast('<b>启动运行失败</b> ' + esc(errText(err)), 'error');
    }
  }

  function handleNewRunClick(e) {
    const nr = state.nr;
    if (!nr) return;
    if (e.target.closest('[data-newrun-retry-wf]')) { loadWorkflowsForModal(nr.prefill); return; }
    if (e.target.closest('[data-newrun-retry-spec]')) { selectWorkflowInModal(nr.selected, nr.prefill); return; }
    const wfBtn = e.target.closest('[data-wf-select]');
    if (wfBtn) {
      if (nr.pending) return;
      const name = wfBtn.dataset.wfSelect;
      if (name !== nr.selected) selectWorkflowInModal(name, null);
      return;
    }
    if (e.target.closest('[data-newrun-submit]')) { submitNewRunFromModal(false); return; }
    if (e.target.closest('[data-newrun-sample]')) { submitNewRunFromModal(true); return; }
  }

  // ══════════════════════════════════════════════════════════════════════════
  //  ARTIFACT / CANCEL / TOKEN ACTIONS
  // ══════════════════════════════════════════════════════════════════════════
  function openArtifact(id, force, fallbackTitle) {
    if (!id) return;
    const cached = !force && state.artifactCache.get(id);
    state.artifact = { id: id, loading: !cached, error: '', data: cached || null, fallbackTitle: fallbackTitle || '' };
    if (!state.modal || state.modal.type !== 'artifact' || state.modal.id !== id) {
      openModal({ type: 'artifact', id: id });
    } else {
      renderModal(false);
    }
    if (cached) return;
    api('/artifacts/' + encodeURIComponent(id)).then((data) => {
      if (!data) throw new ApiError('BAD_RESPONSE', '工件响应为空');
      state.artifactCache.set(id, data);
      if (state.modal && state.modal.type === 'artifact' && state.modal.id === id) {
        state.artifact = { id: id, loading: false, error: '', data: data, fallbackTitle: fallbackTitle || '' };
        renderModal(false);
      }
    }).catch((err) => {
      if (state.modal && state.modal.type === 'artifact' && state.modal.id === id) {
        state.artifact = { id: id, loading: false, error: errText(err), data: null, fallbackTitle: fallbackTitle || '' };
        renderModal(false);
      }
    });
  }

  function openCancelModal() {
    const snap = state.snapshot;
    if (!snap || !snap.run || isTerminal(snap.run.status) || state.busy) return;
    if (snap.run.cancel_requested) { toast('取消请求已发送，正在等待在途步骤收尾', 'info'); return; }
    openModal({ type: 'confirm-cancel', error: '', pending: false });
  }

  async function confirmCancel() {
    const m = state.modal;
    if (!m || m.type !== 'confirm-cancel' || m.pending) return;
    const runId = state.selectedRunId;
    if (!runId) return;
    m.pending = true;
    m.error = '';
    renderModal(false);
    try {
      const snap = await api('/runs/' + encodeURIComponent(runId) + '/cancel', { method: 'POST', body: { reason: 'developer cancelled from console' } });
      closeModal(true);
      toast('<b>已请求取消运行</b> 在途步骤将协作式收尾，证据与事件保留', 'info');
      if (snap && snap.run && snap.run.id === state.selectedRunId) applySnapshot(snap);
      scheduleRefresh(250);
      loadRuns({ quiet: true });
    } catch (err) {
      if (state.modal && state.modal.type === 'confirm-cancel') {
        state.modal.pending = false;
        state.modal.error = '取消失败：' + errText(err);
        renderModal(false);
      }
      toastError('取消失败：', err);
    }
  }

  function openTokenModal() {
    state.tokenDraft = TOKEN || '';
    state.tokenError = '';
    openModal({ type: 'token' });
  }

  function saveToken() {
    TOKEN = String(state.tokenDraft || '').trim();
    try {
      if (TOKEN) localStorage.setItem('agentloom_token', TOKEN);
      else localStorage.removeItem('agentloom_token');
    } catch (e) { /* storage unavailable */ }
    closeModal(true);
    toast(TOKEN ? '访问令牌已保存到本地，并用于后续 API / SSE 请求' : '已清除本地访问令牌', 'success');
    bootLoad();
  }

  // ══════════════════════════════════════════════════════════════════════════
  //  ACTIONS
  // ══════════════════════════════════════════════════════════════════════════
  function selectNode(nodeId, opts) {
    const snap = state.snapshot;
    if (!snap || !nodeSpecOf(snap, nodeId)) return;
    state.userNodeByRun.set(snap.run.id, nodeId);
    const hadFocus = document.activeElement && document.activeElement.classList && document.activeElement.classList.contains('gnode');
    renderGraph(snap);
    renderInspector(snap);
    if (hadFocus) {
      const nu = $$('#graphNodes .gnode').find((x) => x.dataset.nodeId === nodeId);
      if (nu) { try { nu.focus({ preventScroll: true }); } catch (e) {} }
    }
    if (opts && opts.reveal) {
      const insp = $('#inspector');
      if (insp && insp.getBoundingClientRect) {
        const r = insp.getBoundingClientRect();
        if (r.bottom > window.innerHeight - 4 || r.top < 0) { try { insp.scrollIntoView({ block: 'nearest', behavior: 'smooth' }); } catch (e) {} }
      }
    }
  }

  function toggleAttempt(nodeId, key) {
    const snap = state.snapshot;
    if (!snap) return;
    const ns = (snap.nodes && snap.nodes[nodeId]) || {};
    const attempts = Array.isArray(ns.attempts) ? ns.attempts : [];
    let idx = -1;
    for (let i = 0; i < attempts.length; i++) if (attemptKey(nodeId, attempts[i], i) === key) { idx = i; break; }
    if (idx < 0) return;
    const isLatest = idx === attempts.length - 1;
    const open = isAttemptOpen(nodeId, attempts[idx], idx, attempts.length);
    if (open) {
      state.attemptCollapsed.add(key);
      state.attemptExpanded.delete(key);
    } else {
      state.attemptCollapsed.delete(key);
      if (isLatest) state.attemptCollapsed.delete(key); else state.attemptExpanded.add(key);
    }
    renderInspector(snap);
  }

  async function doControl(action) {
    if (state.busy) return;
    const snap = state.snapshot;
    const run = snap && snap.run;
    if (!run) return;
    const runId = run.id;
    if (action === 'pause' && !(run.status === 'running' || run.status === 'queued')) return;
    if (action === 'resume' && run.status !== 'paused') return;
    state.busy = action;
    state.busyBlocker = null;
    syncControls(snap);
    syncSteer(snap);
    try {
      const body = action === 'pause' ? { reason: 'developer paused from console' } : {};
      const res = await api('/runs/' + encodeURIComponent(runId) + '/' + action, { method: 'POST', body: body });
      if (state.selectedRunId === runId && res && res.run) {
        applySnapshot(res);
        scheduleRefresh(180);
      }
      loadRuns({ quiet: true });
      toast(action === 'pause'
        ? '<b>已请求暂停</b> 在途步骤收尾后运行进入 <span class="mono">paused</span>'
        : '<b>已恢复运行</b> 调度继续派发后续节点', 'success');
    } catch (err) {
      toastError(action === 'pause' ? '暂停失败：' : '恢复失败：', err);
    } finally {
      if (state.busy === action) state.busy = null;
      if (state.snapshot) {
        syncControls(state.snapshot);
        syncSteer(state.snapshot);
        renderBlocker(state.snapshot);
      }
    }
  }

  async function doSteer() {
    if (state.busy) return;
    const snap = state.snapshot;
    const run = snap && snap.run;
    const runId = state.selectedRunId;
    if (!run || isTerminal(run.status)) return;
    const input = $('#steerInput');
    const cb = $('#steerInterrupt');
    const message = (input ? input.value : '').trim();
    if (!message) {
      setSteerError('请输入引导内容后再发送');
      if (input) input.focus();
      return;
    }
    state.busy = 'steer';
    setSteerError('');
    syncSteer(snap);
    syncControls(snap);
    const interrupt = !!(cb && cb.checked && (run.status === 'running' || run.status === 'queued'));
    try {
      const res = await api('/runs/' + encodeURIComponent(runId) + '/steer', {
        method: 'POST',
        body: { message: message, author: 'developer', interrupt: interrupt }
      });
      if (state.selectedRunId === runId) {
        state.steerDrafts[runId] = '';
        if (input) input.value = '';
        state.steerInterrupt[runId] = false;
        if (cb) cb.checked = false;
        if (res && res.run) applySnapshot(res);
        scheduleRefresh(280);
        toast(interrupt
          ? '<b>已中断当前步骤</b> 引导已入队，将以同一 token 重跑当前节点'
          : '<b>引导已发送</b> 将进入后续 Agent 的 ContextPacket', 'success');
      }
    } catch (err) {
      setSteerError('发送失败：' + errText(err) + '（草稿已保留，可修改后重试）');
      toastError('发送引导失败：', err);
    } finally {
      if (state.busy === 'steer') state.busy = null;
      if (state.snapshot && state.selectedRunId === runId) {
        syncSteer(state.snapshot);
        syncControls(state.snapshot);
        renderBlocker(state.snapshot);
      }
    }
  }

  async function doDecision(blockerId) {
    if (state.busy) return;
    const snap = state.snapshot;
    const run = snap && snap.run;
    if (!run) return;
    const b = openBlockers(snap).find((x) => x.id === blockerId);
    if (!b) return;
    const opts = gateOptionsFor(snap, b);
    const decision = selectedGateDecision(snap, b, opts);
    if (!decision) {
      state.gateErrors[blockerId] = '请选择一个决策选项';
      renderBlocker(snap);
      return;
    }
    const comment = String(state.gateDrafts[blockerId] || '').trim();
    state.busy = 'decision';
    state.busyBlocker = blockerId;
    delete state.gateErrors[blockerId];
    renderBlocker(snap);
    syncControls(snap);
    syncSteer(snap);
    try {
      const body = { blocker_id: blockerId, decision: decision };
      if (comment) body.comment = comment;
      const res = await api('/runs/' + encodeURIComponent(run.id) + '/decisions', { method: 'POST', body: body });
      delete state.gateDrafts[blockerId];
      delete state.gateSelection[blockerId];
      if (state.selectedRunId === run.id && res && res.run) {
        applySnapshot(res);
        scheduleRefresh(280);
      }
      const lbl = (opts.find((o) => o.id === decision) || {}).label || decision;
      toast('<b>已提交决策</b> ' + esc(lbl) + (comment ? ' · 意见已写入后续上下文' : ''), 'success');
      loadRuns({ quiet: true });
    } catch (err) {
      state.gateErrors[blockerId] = '提交失败：' + errText(err) + '（已保留意见草稿）';
      toastError('提交决策失败：', err);
    } finally {
      if (state.busy === 'decision') { state.busy = null; state.busyBlocker = null; }
      if (state.snapshot) {
        renderBlocker(state.snapshot);
        syncControls(state.snapshot);
        syncSteer(state.snapshot);
      }
    }
  }

  async function doRetry(blockerId) {
    if (state.busy) return;
    const snap = state.snapshot;
    const run = snap && snap.run;
    if (!run) return;
    const b = openBlockers(snap).find((x) => x.id === blockerId);
    if (!b) return;
    const guidance = String(state.retryDrafts[blockerId] || '').trim();
    state.busy = 'retry';
    state.busyBlocker = blockerId;
    delete state.retryErrors[blockerId];
    renderBlocker(snap);
    syncControls(snap);
    syncSteer(snap);
    try {
      const body = { blocker_id: blockerId };
      if (guidance) body.guidance = guidance;
      const res = await api('/runs/' + encodeURIComponent(run.id) + '/retry', { method: 'POST', body: body });
      delete state.retryDrafts[blockerId];
      if (state.selectedRunId === run.id && res && res.run) {
        applySnapshot(res);
        scheduleRefresh(280);
      }
      toast('<b>已重试</b> 预算按默认增量放宽' + (guidance ? '，引导已加入后续上下文' : ''), 'success');
      loadRuns({ quiet: true });
    } catch (err) {
      state.retryErrors[blockerId] = '重试失败：' + errText(err) + '（已保留引导草稿）';
      toastError('重试失败：', err);
    } finally {
      if (state.busy === 'retry') { state.busy = null; state.busyBlocker = null; }
      if (state.snapshot) {
        renderBlocker(state.snapshot);
        syncControls(state.snapshot);
        syncSteer(state.snapshot);
      }
    }
  }

  // ══════════════════════════════════════════════════════════════════════════
  //  EVENT BINDINGS
  // ══════════════════════════════════════════════════════════════════════════
  function bindGraphEvents() {
    const canvas = $('#graphCanvas');
    if (!canvas) return;
    canvas.addEventListener('click', (e) => {
      const nodeEl = e.target.closest('.gnode[data-node-id]');
      if (!nodeEl) return;
      selectNode(nodeEl.dataset.nodeId, { reveal: true });
    });
    canvas.addEventListener('pointerdown', (e) => {
      if (e.button !== 0) return;
      if (e.target.closest('.gnode')) return;
      state.graphPan = { id: e.pointerId, x: e.clientX, y: e.clientY, tx: state.zoom.tx, ty: state.zoom.ty, moved: false };
      canvas.classList.add('is-panning');
      try { canvas.setPointerCapture(e.pointerId); } catch (err) {}
      try { canvas.focus({ preventScroll: true }); } catch (err) {}
    });
    canvas.addEventListener('pointermove', (e) => {
      const p = state.graphPan;
      if (!p || p.id !== e.pointerId) return;
      const dx = e.clientX - p.x;
      const dy = e.clientY - p.y;
      if (Math.abs(dx) + Math.abs(dy) > 3) p.moved = true;
      if (!p.moved) return;
      state.zoom.tx = p.tx + dx;
      state.zoom.ty = p.ty + dy;
      state.zoom.touched = true;
      applyGraphTransform();
      hideGraphHint();
      e.preventDefault();
    });
    function endPan(e) {
      const p = state.graphPan;
      if (!p || (e && p.id !== e.pointerId)) return;
      state.graphPan = null;
      canvas.classList.remove('is-panning');
      if (e) { try { canvas.releasePointerCapture(e.pointerId); } catch (err) {} }
    }
    canvas.addEventListener('pointerup', endPan);
    canvas.addEventListener('pointercancel', endPan);
    canvas.addEventListener('wheel', (e) => {
      if (!state.zoom.layout) return;
      e.preventDefault();
      const rect = canvas.getBoundingClientRect();
      let factor = Math.pow(1.0015, -e.deltaY);
      factor = Math.max(0.72, Math.min(1.35, factor));
      zoomBy(factor, e.clientX - rect.left, e.clientY - rect.top);
    }, { passive: false });
    canvas.addEventListener('dblclick', (e) => {
      if (e.target.closest('.gnode')) return;
      const rect = canvas.getBoundingClientRect();
      zoomBy(1.28, e.clientX - rect.left, e.clientY - rect.top);
    });
    canvas.addEventListener('keydown', (e) => {
      const z = state.zoom;
      if (!z.layout) return;
      if (e.key === '+' || e.key === '=') { e.preventDefault(); zoomBy(1.16); }
      else if (e.key === '-' || e.key === '_') { e.preventDefault(); zoomBy(1 / 1.16); }
      else if (e.key === '0') { e.preventDefault(); z.touched = false; fitGraph(); }
      else if (e.key === 'ArrowLeft') { e.preventDefault(); z.tx += 40; z.touched = true; applyGraphTransform(); hideGraphHint(); }
      else if (e.key === 'ArrowRight') { e.preventDefault(); z.tx -= 40; z.touched = true; applyGraphTransform(); hideGraphHint(); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); z.ty += 32; z.touched = true; applyGraphTransform(); hideGraphHint(); }
      else if (e.key === 'ArrowDown') { e.preventDefault(); z.ty -= 32; z.touched = true; applyGraphTransform(); hideGraphHint(); }
    });
    const zi = $('#zoomInBtn');
    const zo = $('#zoomOutBtn');
    const zf = $('#zoomFitBtn');
    if (zi) zi.addEventListener('click', () => zoomBy(1.18));
    if (zo) zo.addEventListener('click', () => zoomBy(1 / 1.18));
    if (zf) zf.addEventListener('click', () => { state.zoom.touched = false; fitGraph(); });
    if (window.ResizeObserver && !graphResizeObserver) {
      graphResizeObserver = new ResizeObserver(() => {
        if (!state.zoom.layout) return;
        const cw = canvas.clientWidth;
        if (!cw || cw === state.zoom.lastW) return;
        if (!state.zoom.touched) fitGraph();
        else { state.zoom.lastW = cw; applyGraphTransform(); }
      });
      graphResizeObserver.observe(canvas);
    }
  }

  function bindEvents() {
    // topbar
    const newBtn = $('#newRunBtn');
    if (newBtn) newBtn.addEventListener('click', () => openNewRun());
    const idBtn = $('#runIdBtn');
    if (idBtn) idBtn.addEventListener('click', () => { if (state.snapshot && state.snapshot.run) copyText(state.snapshot.run.id, '已复制运行 ID'); });

    // rail
    const filt = $('#runFilters');
    if (filt) filt.addEventListener('click', (e) => {
      const b = e.target.closest('[data-filter]');
      if (!b) return;
      state.runFilter = b.dataset.filter;
      renderRail();
    });
    const refBtn = $('#refreshRunsBtn');
    if (refBtn) refBtn.addEventListener('click', async () => {
      refBtn.disabled = true;
      const ok = await loadRuns({ quiet: true });
      refBtn.disabled = false;
      if (ok) {
        if (state.selectedRunId) scheduleRefresh(0);
        toast('运行列表已刷新', 'success', { ttl: 1800 });
      } else {
        toastError('刷新运行列表失败：', state.runListError);
      }
    });
    const runList = $('#runList');
    if (runList) runList.addEventListener('click', (e) => {
      const ra = e.target.closest('[data-rail-action]');
      if (ra) {
        if (ra.dataset.railAction === 'refresh') { state.runListLoaded = false; state.runListError = null; renderRail(); loadRuns({ initial: true }); }
        else if (ra.dataset.railAction === 'new-run') openNewRun();
        return;
      }
      const card = e.target.closest('.runcard[data-run-id]');
      if (card && card.dataset.runId !== state.selectedRunId) selectRun(card.dataset.runId);
    });

    // run controls
    const pauseBtn = $('#pauseBtn'); if (pauseBtn) pauseBtn.addEventListener('click', () => doControl('pause'));
    const resumeBtn = $('#resumeBtn'); if (resumeBtn) resumeBtn.addEventListener('click', () => doControl('resume'));
    const cancelBtn = $('#cancelBtn'); if (cancelBtn) cancelBtn.addEventListener('click', openCancelModal);
    const rerunBtn = $('#rerunBtn');
    if (rerunBtn) rerunBtn.addEventListener('click', () => {
      const snap = state.snapshot;
      if (!snap || !snap.run) return;
      const run = snap.run;
      openNewRun({ workflow: run.workflow, version: run.workflow_version, title: run.title || '', inputs: run.inputs || {} });
    });

    bindGraphEvents();

    // inspector
    const locateBtn = $('#inspectorLocateBtn');
    if (locateBtn) locateBtn.addEventListener('click', () => {
      const snap = state.snapshot;
      if (!snap) return;
      const id = getSelectedNodeId(snap);
      if (id) locateNode(id);
    });
    const inspBody = $('#inspectorBody');
    if (inspBody) inspBody.addEventListener('click', (e) => {
      const copyBtn = e.target.closest('[data-copy-instructions]');
      if (copyBtn) {
        const snap = state.snapshot;
        if (!snap) return;
        const spec = nodeSpecOf(snap, getSelectedNodeId(snap));
        if (spec && spec.instructions) copyText(spec.instructions, '已复制节点指令');
        return;
      }
      const art = e.target.closest('[data-artifact]');
      if (art) { openArtifact(art.dataset.artifact); return; }
      const nj = e.target.closest('[data-node-jump]');
      if (nj) { selectNode(nj.dataset.nodeJump, { reveal: true }); return; }
      const attBtn = e.target.closest('[data-attempt-toggle]');
      if (attBtn) {
        const root = attBtn.closest('[data-attempt-key]');
        if (root) toggleAttempt(root.dataset.attemptNode, root.dataset.attemptKey);
      }
    });

    // ledger
    const ledgerBody = $('#ledgerBody');
    if (ledgerBody) ledgerBody.addEventListener('click', (e) => {
      const f = e.target.closest('[data-ledger-filter]');
      if (f) {
        state.ledgerFilter = f.dataset.ledgerFilter;
        const b = $('#ledgerBody');
        if (b) b.scrollTop = 0;
        renderLedger(state.snapshot, true);
        return;
      }
      const art = e.target.closest('[data-artifact]');
      if (art) { openArtifact(art.dataset.artifact); return; }
      const nj = e.target.closest('[data-node-jump]');
      if (nj) { selectNode(nj.dataset.nodeJump, { reveal: true }); return; }
      const cj = e.target.closest('[data-claim-jump]');
      if (cj) { focusClaim(cj.dataset.claimJump); return; }
    });

    // blocker
    const blockerSlot = $('#blockerSlot');
    if (blockerSlot) {
      blockerSlot.addEventListener('click', (e) => {
        const opt = e.target.closest('[data-decision-opt]');
        if (opt) {
          if (state.busy) return;
          const bid = opt.dataset.blockerId;
          state.gateSelection[bid] = opt.dataset.decisionOpt;
          delete state.gateErrors[bid];
          renderBlocker(state.snapshot);
          return;
        }
        const gs = e.target.closest('[data-gate-submit]');
        if (gs) { doDecision(gs.dataset.gateSubmit); return; }
        const rs = e.target.closest('[data-retry-submit]');
        if (rs) { doRetry(rs.dataset.retrySubmit); return; }
        const nj = e.target.closest('[data-node-jump]');
        if (nj) { selectNode(nj.dataset.nodeJump, { reveal: true }); return; }
      });
      blockerSlot.addEventListener('input', (e) => {
        const gc = e.target.closest('[data-gate-comment]');
        if (gc) { state.gateDrafts[gc.dataset.gateComment] = gc.value; return; }
        const rg = e.target.closest('[data-retry-guidance]');
        if (rg) { state.retryDrafts[rg.dataset.retryGuidance] = rg.value; return; }
      });
      blockerSlot.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
          const gc = e.target.closest('[data-gate-comment]');
          if (gc) { e.preventDefault(); doDecision(gc.dataset.gateComment); return; }
          const rg = e.target.closest('[data-retry-guidance]');
          if (rg) { e.preventDefault(); doRetry(rg.dataset.retryGuidance); }
        }
      });
    }

    // side panel
    $$('#sidePanel .sidetab').forEach((btn) => btn.addEventListener('click', () => {
      if (btn.dataset.sidetab === state.sideTab) return;
      state.sideTab = btn.dataset.sidetab === 'artifacts' ? 'artifacts' : 'events';
      syncSideTabs();
      renderSide(state.snapshot, true);
    }));
    const eoBtn = $('#eventOrderBtn');
    if (eoBtn) eoBtn.addEventListener('click', () => {
      state.eventOrder = state.eventOrder === 'desc' ? 'asc' : 'desc';
      renderSide(state.snapshot, true);
      const sb = $('#sideBody');
      if (sb) sb.scrollTop = state.eventOrder === 'asc' ? sb.scrollHeight : 0;
      syncSideTabs();
    });
    const ebBtn = $('#eventBottomBtn');
    if (ebBtn) ebBtn.addEventListener('click', () => {
      const sb = $('#sideBody');
      if (!sb) return;
      sb.scrollTop = state.eventOrder === 'asc' ? sb.scrollHeight : 0;
    });
    const sideBody = $('#sideBody');
    if (sideBody) sideBody.addEventListener('click', (e) => {
      const art = e.target.closest('[data-artifact]');
      if (art) openArtifact(art.dataset.artifact);
    });

    // steer
    const steerInput = $('#steerInput');
    if (steerInput) {
      steerInput.addEventListener('input', () => {
        if (state.selectedRunId) state.steerDrafts[state.selectedRunId] = steerInput.value;
        if (state.steerError) setSteerError('');
      });
      steerInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); doSteer(); }
      });
    }
    const steerCb = $('#steerInterrupt');
    if (steerCb) steerCb.addEventListener('change', () => {
      if (state.selectedRunId) state.steerInterrupt[state.selectedRunId] = steerCb.checked;
    });
    const steerSend = $('#steerSendBtn');
    if (steerSend) steerSend.addEventListener('click', doSteer);

    // state screen actions
    const ssInner = $('#stateScreenInner');
    if (ssInner) ssInner.addEventListener('click', (e) => {
      const b = e.target.closest('[data-state-action]');
      if (b) handleStateAction(b.dataset.stateAction);
    });

    // modal
    const modalRoot = $('#modalRoot');
    if (modalRoot) {
      modalRoot.addEventListener('click', modalRootClick);
      modalRoot.addEventListener('input', modalRootInput);
      modalRoot.addEventListener('change', modalRootInput);
      modalRoot.addEventListener('keydown', modalRootKeydown);
    }

    // toasts
    const toastRoot = $('#toastRoot');
    if (toastRoot) toastRoot.addEventListener('click', (e) => {
      const c = e.target.closest('[data-toast-close]');
      if (c) { const t = c.closest('.toast'); dismissToast(t); }
    });

    // global keyboard: Esc closes modal when focus is outside the dialog
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && state.modal) { e.preventDefault(); closeModal(); }
    });

    window.addEventListener('popstate', () => {
      try {
        const q = new URLSearchParams(location.search);
        const rid = q.get('run');
        if (rid && rid !== state.selectedRunId) selectRun(rid);
      } catch (e) {}
    });
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) return;
      if (state.selectedRunId) scheduleRefresh(0);
      if (!MOCK) loadRuns({ quiet: true });
    });
  }

  // ══════════════════════════════════════════════════════════════════════════
  //  BOOT
  // ══════════════════════════════════════════════════════════════════════════
  let bootSeq = 0;

  async function bootLoad() {
    const seq = ++bootSeq;
    if (MOCK) {
      if (!window.LoomMock) {
        showState('error', { title: '无法启用 mock 模式', text: '未加载 assets/mock.js。', actions: [{ id: 'retry-init', label: '重试', primary: true }] });
        return;
      }
      try {
        await window.LoomMock.init();
        const data = window.LoomMock.data || {};
        state.clock.mockBase = parseIso(data.clock_base || '') || Date.now();
        state.clock.mockLoadedAt = Date.now();
        state.meta = data.meta || null;
        state.capabilities = data.capabilities || null;
        setConn('mock');
      } catch (err) {
        showState('error', { title: '无法载入 mock 快照', text: '读取 web/mock_snapshot.json 失败。请确认文件存在且为合法 JSON。', err: err, actions: [{ id: 'retry-init', label: '重试', primary: true }] });
        return;
      }
      const mb = $('#mockBadge');
      if (mb) mb.hidden = false;
      document.body.dataset.mock = '1';
      renderTopbarMeta();
      renderRailService();
    } else {
      setConn('connecting');
      const mb = $('#mockBadge');
      if (mb) mb.hidden = true;
      delete document.body.dataset.mock;
      showState('loading', { title: '正在连接任务控制台…' });
      state.runListLoaded = false;
      state.runListError = null;
      state.runListSig = '';
      state.runs = [];
      renderRail();
      renderRailService();
      await loadMetaAndCaps();
    }
    if (seq !== bootSeq) return;
    const ok = await loadRuns({ initial: true });
    if (seq !== bootSeq) return;
    if (!ok) return;
    if (!state.runs.length) {
      if (URL_RUN) { await selectRun(URL_RUN); return; }
      state.snapshot = null;
      state.selectedRunId = null;
      showState('empty');
      document.body.dataset.ready = '0';
      return;
    }
    const target = URL_RUN || state.selectedRunId || state.runs[0].id;
    await selectRun(target);
  }

  function init() {
    if (state.initialized) return;
    state.initialized = true;
    bindEvents();
    startTimers();
    bootLoad();
  }

  window.__loom = {
    state: state,
    selectRun: selectRun,
    selectNode: selectNode,
    openArtifact: openArtifact,
    openNewRun: openNewRun,
    refresh: () => refreshSnapshot('debug'),
    doControl: doControl,
    doSteer: doSteer,
    doDecision: doDecision,
    doRetry: doRetry,
    toast: toast,
    rerender: function () { if (state.snapshot) { resetRenderCaches(); renderAll(state.snapshot); } }
  };

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
