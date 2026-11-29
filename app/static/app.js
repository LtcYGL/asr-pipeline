'use strict';

/* =====================================================================
   ASR Pipeline · Dashboard / Review / Settings
   原生 JS，无构建、无外部依赖；所有请求 /api/*
   ===================================================================== */

/* ---------- 基础工具 ---------- */
const $ = (sel, root) => (root || document).querySelector(sel);
const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
const ESC_MAP = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
const esc = (v) => String(v == null ? '' : v).replace(/[&<>"']/g, (c) => ESC_MAP[c]);
const clamp = (v, a, b) => Math.min(b, Math.max(a, v));
const pad2 = (n) => String(n).padStart(2, '0');

function fmtClock(sec) {
  const s = Number(sec);
  if (!isFinite(s) || s < 0) return '--:--';
  const t = Math.floor(s);
  const h = Math.floor(t / 3600), m = Math.floor((t % 3600) / 60), ss = t % 60;
  return (h ? h + ':' + pad2(m) : pad2(m)) + ':' + pad2(ss);
}

function fmtDur(v) {
  const s = Number(v);
  if (!isFinite(s) || s <= 0) return '—';
  if (s < 60) return Math.round(s) + 's';
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = Math.round(s % 60);
  if (h) return h + 'h' + pad2(m) + 'm';
  return m + 'm' + pad2(sec) + 's';
}

function tsMs(v) {
  if (v == null || v === '') return 0;
  if (typeof v === 'number') return v < 1e12 ? v * 1000 : v;
  const d = new Date(v);
  const m = d.getTime();
  return isNaN(m) ? 0 : m;
}

function fmtDT(v) {
  if (v == null || v === '') return '—';
  const ms = tsMs(v);
  if (!ms) return String(v);
  const d = new Date(ms);
  return pad2(d.getMonth() + 1) + '-' + pad2(d.getDate()) + ' ' + pad2(d.getHours()) + ':' + pad2(d.getMinutes());
}

function fmtTime(ts) {
  const ms = ts == null ? Date.now() : tsMs(ts);
  const d = new Date(ms || Date.now());
  return pad2(d.getHours()) + ':' + pad2(d.getMinutes()) + ':' + pad2(d.getSeconds());
}

const LANGS = { zh: '中文', en: '英文', ja: '日文', ko: '韩文', ru: '俄文', yue: '粤语', fr: '法文', de: '德文', es: '西语' };
function langLabel(l) {
  if (!l) return '—';
  const k = String(l).toLowerCase().split(/[-_]/)[0];
  return LANGS[k] || String(l);
}

const STATUS = {
  queued: ['排队', 'gray'],
  downloading: ['下载中', 'blue'],
  extracting: ['提取音频', 'blue'],
  segmenting: ['切片中', 'blue'],
  transcribing: ['转写中', 'blue'],
  merging: ['合并中', 'blue'],
  polishing: ['润色中', 'blue'],
  ready: ['就绪', 'green'],
  failed: ['失败', 'red'],
  archived: ['已归档', 'gray']
};
function statusOf(s) { return STATUS[s] || [s || '未知', 'gray']; }
/* 任务状态：ASR 出稿后还有说话人分离在跑时不能算「就绪」——一切动作完成后才显示就绪 */
function taskPhase(t) {
  if (t && t.status === 'ready' && (t.diar_state === 'running' || t.diar_state === 'queued')) return ['分离中', 'blue'];
  return statusOf(t && t.status);
}

const STATUS_ORDER = ['queued', 'downloading', 'extracting', 'segmenting', 'transcribing', 'merging', 'polishing', 'ready'];
function statusIndex(s) {
  if (s === 'archived') return STATUS_ORDER.length - 1;
  const i = STATUS_ORDER.indexOf(s);
  return i < 0 ? 0 : i;
}

const CHUNK_STATE = { pending: '待处理', processing: '处理中', done: '完成', failed: '失败' };
function chunkTone(s) {
  if (s === 'done') return 'green';
  if (s === 'failed') return 'red';
  if (s === 'processing') return 'blue';
  return 'gray';
}

function speakerLabel(s) {
  if (s == null || s === '') return '—';
  const t = String(s).trim();
  const cn = t.match(/^说话人\s*(\d+)$/);
  if (cn) return '说话人' + Number(cn[1]);
  const k = t.match(/^spk[_-]?(\d+)$/i);
  if (k) return '说话人' + Number(k[1]);
  const m = t.match(/^speaker[_-]?(\d+)$/i);
  if (m) return '说话人' + (Number(m[1]) + 1);
  if (/^\d+$/.test(t)) return '说话人' + (Number(t) + 1);
  return t.length > 14 ? t.slice(0, 14) : t;
}

/* 规范说话人标签：空 / 未知 返回空串，其余统一成「说话人N」 */
function spkLabel(s) {
  if (s == null || s === '' || s === '?') return '';
  const v = speakerLabel(s);
  return v === '—' ? '' : v;
}

const SPK_COLORS = ['#a78bfa', '#34d399', '#fbbf24', '#f472b6', '#60a5fa', '#fb923c', '#2dd4bf', '#e879f9',
                    '#facc15', '#4ade80', '#f87171', '#38bdf8'];
function spkColor(s) {
  const t = String(s == null ? '' : s);
  // 说话人N 按编号取色：编号相邻颜色就相邻，不会像哈希那样撞成同一个颜色
  const m = t.match(/(\d+)/);
  if (m) return SPK_COLORS[(parseInt(m[1], 10) - 1) % SPK_COLORS.length];
  if (!t || t === '?') return '#64748b';
  let h = 0;
  for (let i = 0; i < t.length; i++) h = (h * 31 + t.charCodeAt(i)) >>> 0;
  return SPK_COLORS[h % SPK_COLORS.length];
}

function progressOf(t) {
  if (!t) return 0;
  if (t.status === 'ready' || t.status === 'archived') return 100;
  const p = Number(t.progress);
  if (isFinite(p) && p > 0) return clamp(p <= 1 ? p * 100 : p, 0, 100);
  const n = Number(t.n_chunks) || 0;
  const d = (Number(t.n_done) || 0) + (Number(t.n_failed) || 0);
  if (n > 0) return clamp((d / n) * 100, 0, 100);
  return 0;
}

/* 秒数 -> mm:ss / h:mm:ss */
function fmtSpan(sec) {
  const s = Math.max(0, Math.floor(Number(sec) || 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  return (h ? h + ':' + pad2(m) : pad2(m)) + ':' + pad2(s % 60);
}

/* 处理耗时：started_at -> (finished_at || now)；没有 started_at 时回落创建时间 */
function elapsedOf(t) {
  if (!t) return '—';
  const start = tsMs(t.started_at) || tsMs(t.created_at);
  if (!start) return '—';
  const end = tsMs(t.finished_at);
  return fmtSpan(((end && end >= start ? end : Date.now()) - start) / 1000);
}

/* 耗时列的悬浮说明：创建 / 开始 / 完成与总时长 */
function elapsedTip(t) {
  if (!t) return '处理耗时';
  const c = tsMs(t.created_at), s = tsMs(t.started_at), f = tsMs(t.finished_at);
  const bits = [];
  if (c) bits.push('创建 ' + fmtTime(c));
  if (s) bits.push('开始 ' + fmtTime(s));
  if (f) bits.push('完成 ' + fmtTime(f));
  if (c && f && f > c) bits.push('总时长 ' + fmtSpan((f - c) / 1000));
  return bits.join(' · ') || '处理耗时';
}

function mb(v) {
  const n = Number(v) || 0;
  return n >= 1024 ? (n / 1024).toFixed(1) + ' GB' : Math.round(n) + ' MB';
}

/* 利用率 0-100 -> 青 -> 橙 -> 红 */
function utilColor(u) {
  const t = clamp(Number(u) || 0, 0, 100) / 100;
  const mix = (a, b, k) => Math.round(a + (b - a) * k);
  let c;
  if (t < 0.5) {
    const k = t / 0.5;
    c = [mix(125, 245, k), mix(211, 158, k), mix(252, 11, k)];
  } else {
    const k = (t - 0.5) / 0.5;
    c = [mix(245, 239, k), mix(158, 68, k), mix(11, 68, k)];
  }
  return 'rgb(' + c[0] + ',' + c[1] + ',' + c[2] + ')';
}

function toneCls(pct) {
  const p = Number(pct) || 0;
  if (p >= 88) return 'fill-high';
  if (p >= 65) return 'fill-warn';
  return 'fill-ok';
}

/* ---------- 平台字幕归一化与逐词 diff ---------- */
/* 只去标点、保留空白作词边界：否则英文整段粘成一个 token，差异恒 100% */
const PUNCT_RE = /[，。、！？；：,.!?;:"'“”‘’（）()【】\[\]《》〈〉<>…—–\-_~@#$%^&*+=|\\/{}·]/g;

function normCmp(s) {
  let t = String(s == null ? '' : s).trim();
  try { t = t.normalize('NFKC'); } catch (e) { /* 老浏览器无 normalize */ }
  return t.toLowerCase().replace(PUNCT_RE, ' ').replace(/\s+/g, ' ').trim();
}

function tokensOf(s) {
  return s.match(/[a-z0-9]+|[\u3400-\u9fff]/g) || [];
}

/* LCS 逐词比较，返回两侧带标记的 token 序列 */
function diffTokens(a, b) {
  const la = a.length, lb = b.length;
  const m = [];
  for (let i = 0; i <= la; i++) m.push(new Int32Array(lb + 1));
  for (let i = la - 1; i >= 0; i--) {
    for (let j = lb - 1; j >= 0; j--) {
      m[i][j] = a[i] === b[j] ? m[i + 1][j + 1] + 1 : Math.max(m[i + 1][j], m[i][j + 1]);
    }
  }
  const del = [], ins = [];
  let i = 0, j = 0, nd = 0, ni = 0;
  while (i < la && j < lb) {
    if (a[i] === b[j]) {
      const same = { t: '=', v: a[i] };
      del.push(same); ins.push(same); i++; j++;
    } else if (m[i + 1][j] >= m[i][j + 1]) {
      del.push({ t: '-', v: a[i] }); i++; nd++;
    } else {
      ins.push({ t: '+', v: b[j] }); j++; ni++;
    }
  }
  while (i < la) { del.push({ t: '-', v: a[i] }); i++; nd++; }
  while (j < lb) { ins.push({ t: '+', v: b[j] }); j++; ni++; }
  /* 分母取两侧总和：差异率恒 <= 100%，不会因长短悬殊出现 140% */
  const denom = la + lb || 1;
  return { ratio: (nd + ni) / denom, del: del, ins: ins };
}

function tokHTML(list) {
  return list.map((x) => {
    const v = esc(x.v);
    const sp = /^[a-z0-9]+$/.test(x.v) ? ' ' : '';
    if (x.t === '-') return '<s class="d-del">' + v + '</s>' + sp;
    if (x.t === '+') return '<ins class="d-ins">' + v + '</ins>' + sp;
    return '<span>' + v + '</span>' + sp;
  }).join('');
}

function autoSubCues(v) {
  if (!v) return [];
  if (Array.isArray(v)) return v;
  if (typeof v === 'string') {
    const s = v.trim();
    if (!s) return [];
    if (s.charAt(0) === '[' || s.charAt(0) === '{') {
      try {
        const j = JSON.parse(s);
        if (Array.isArray(j)) return j;
        if (j && Array.isArray(j.cues)) return j.cues;
      } catch (e) { /* 非 JSON 字幕 */ }
    }
  }
  return [];
}

function autoSubText(c) {
  if (!c || c.auto_sub == null || c.auto_sub === '') return '';
  const cues = autoSubCues(c.auto_sub);
  if (!cues.length) {
    if (typeof c.auto_sub === 'string') return c.auto_sub.trim();
    return '';
  }
  const off = Number(c.offset) || 0;
  const dur = Number(c.duration) || 0;
  let use = cues;
  if (dur > 0) {
    const fil = cues.filter((s) => {
      if (typeof s === 'string') return true;
      const a = Number(s.start), b = Number(s.end);
      if (!isFinite(a) || !isFinite(b)) return true;
      return b > off - 0.2 && a < off + dur + 0.2;
    });
    if (fil.length) use = fil;
  }
  return use.map((s) => (typeof s === 'string' ? s : (s.text || ''))).join(' ').trim();
}

/* ---------- HTTP ---------- */
async function api(path, opt) {
  const o = opt || {};
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), o.timeout || 20000);
  try {
    const res = await fetch(path, {
      method: o.method || 'GET',
      headers: o.body ? { 'Content-Type': 'application/json' } : undefined,
      body: o.body ? JSON.stringify(o.body) : undefined,
      signal: ctrl.signal
    });
    if (!res.ok) {
      let msg = res.status + ' ' + (res.statusText || '');
      try {
        const j = await res.json();
        if (j && j.error) msg = j.error;
      } catch (e) { /* 非 JSON 错误体 */ }
      const err = new Error(msg);
      err.status = res.status;
      throw err;
    }
    if (res.status === 204) return null;
    const ct = res.headers.get('content-type') || '';
    if (ct.indexOf('application/json') >= 0) return res.json();
    return res.text();
  } catch (e) {
    if (e.name === 'AbortError') throw new Error('请求超时');
    throw e;
  } finally {
    clearTimeout(timer);
  }
}

/* ---------- Toast / 弹窗 ---------- */
function toast(msg, type, ms) {
  const host = $('#toasts');
  if (!host) return;
  const el = document.createElement('div');
  el.className = 'toast toast-' + (type || 'info');
  el.textContent = String(msg);
  host.appendChild(el);
  while (host.childElementCount > 5) host.firstElementChild.remove();
  setTimeout(() => {
    el.classList.add('out');
    setTimeout(() => el.remove(), 220);
  }, ms || 3600);
}

function confirmModal(opts) {
  const o = opts || {};
  return new Promise((resolve) => {
    const m = $('#modal');
    if (!m) { resolve(false); return; }
    m.hidden = false;
    m.innerHTML =
      '<div class="modal-box" role="dialog" aria-modal="true">' +
        '<div class="modal-t">' + esc(o.title || '确认') + '</div>' +
        '<div class="modal-b">' + esc(o.body || '') + '</div>' +
        '<div class="modal-actions">' +
          '<button class="btn" data-no>取消</button>' +
          '<button class="btn ' + (o.danger ? 'danger' : 'primary') + '" data-yes>' + esc(o.confirmText || '确认') + '</button>' +
        '</div>' +
      '</div>';
    const done = (v) => {
      m.hidden = true;
      m.innerHTML = '';
      document.removeEventListener('keydown', onKey);
      resolve(v);
    };
    const onKey = (e) => {
      if (e.key === 'Escape') done(false);
      if (e.key !== 'Enter') return;
      const act = document.activeElement;
      if (act === m.querySelector('[data-yes]')) { e.preventDefault(); done(true); return; }
      if (act === m.querySelector('[data-no]')) { e.preventDefault(); done(false); }
    };
    document.addEventListener('keydown', onKey);
    m.querySelector('[data-no]').addEventListener('click', () => done(false));
    m.querySelector('[data-yes]').addEventListener('click', () => done(true));
    m.onclick = (e) => { if (e.target === m) done(false); };
    m.querySelector('[data-no]').focus();
  });
}

function menuModal(opts) {
  const o = opts || {};
  return new Promise((resolve) => {
    const m = $('#modal');
    if (!m) { resolve(null); return; }
    const items = (o.options || []).map((it, i) =>
      '<button class="menu-item' + (it.danger ? ' danger-text' : '') + '" data-mi="' + i + '">' + esc(it.label) + '</button>'
    ).join('');
    m.hidden = false;
    m.innerHTML =
      '<div class="modal-box" role="dialog" aria-modal="true">' +
        '<div class="modal-t">' + esc(o.title || '请选择') + '</div>' +
        (o.body ? '<div class="modal-b">' + esc(o.body) + '</div>' : '') +
        '<div class="menu-list">' + items + '</div>' +
        '<div class="modal-actions"><button class="btn" data-no>取消</button></div>' +
      '</div>';
    const done = (v) => {
      m.hidden = true;
      m.innerHTML = '';
      document.removeEventListener('keydown', onKey);
      resolve(v);
    };
    const onKey = (e) => { if (e.key === 'Escape') done(null); };
    document.addEventListener('keydown', onKey);
    m.querySelectorAll('[data-mi]').forEach((b) => {
      b.addEventListener('click', () => done(o.options[Number(b.dataset.mi)].value));
    });
    m.querySelector('[data-no]').addEventListener('click', () => done(null));
    m.onclick = (e) => { if (e.target === m) done(null); };
  });
}

/* ---------- 全局状态 ---------- */
const state = {
  tasks: [],
  tasksAt: 0,
  system: null,
  lastTick: 0,
  conn: false,
  view: '',
  es: null,
  settings: null,
  reviewLastId: ''
};
let viewGen = 0;
let currentView = { name: '', onTick: null, destroy: null };
let monTimer = null;
let reconnectTimer = null;

const TITLES = { dashboard: '任务台', review: '校对台', settings: '设置' };

/* ---------- 连接状态 / SSE ---------- */
function setConn(ok, label) {
  state.conn = !!ok;
  const pill = $('#connPill');
  if (pill) {
    pill.classList.toggle('on', !!ok);
    const t = pill.querySelector('span');
    if (t) t.textContent = label || (ok ? '实时已连接' : '连接中断 · 重连中');
  }
  const dot = $('#railConn');
  if (dot) dot.classList.toggle('on', !!ok);
}

function updateTickLabel() {
  const el = $('#lastTick');
  if (el) el.textContent = state.lastTick ? '更新 ' + fmtTime(state.lastTick) : '等待实时数据';
}

function applyTick(data) {
  if (!data) return;
  state.lastTick = Date.now();
  if (!state.conn) setConn(true);
  updateTickLabel();
  if (data.system) { state.system = data.system; updateSystemUI(); }
  const list = Array.isArray(data.tasks) ? data.tasks : [];
  const byId = new Map(state.tasks.map((t) => [t.id, t]));
  for (const u of list) {
    const t = byId.get(u.id);
    if (t) Object.assign(t, u);
  }
  if (currentView.onTick) {
    try { currentView.onTick(data, list); } catch (e) { console.error(e); }
  }
}

function initSSE() {
  if (!('EventSource' in window)) { setConn(false, '浏览器不支持 SSE'); return; }
  if (state.es) { try { state.es.close(); } catch (e) { /* ignore */ } }
  const es = new EventSource('/api/events');
  state.es = es;
  es.addEventListener('open', () => setConn(true));
  es.addEventListener('error', () => {
    setConn(false, '连接中断 · 重连中');
    if (es.readyState === 2) {
      clearTimeout(reconnectTimer);
      reconnectTimer = setTimeout(initSSE, 3000);
    }
  });
  es.addEventListener('tick', (ev) => {
    let data = null;
    try { data = JSON.parse(ev.data); } catch (e) { return; }
    applyTick(data);
  });
  es.onmessage = (ev) => {
    if (!ev.data) return;
    let data = null;
    try { data = JSON.parse(ev.data); } catch (e) { return; }
    applyTick(data);
  };
}

setInterval(() => {
  if (!state.lastTick) return;
  if (Date.now() - state.lastTick > 4200) {
    if (state.conn) setConn(false, '连接中断 · 重连中');
    if (state.es && state.es.readyState === 2) {
      clearTimeout(reconnectTimer);
      reconnectTimer = setTimeout(initSSE, 3000);
    }
  }
}, 1200);

/* ---------- 路由 ---------- */
function parseRoute() {
  let h = location.hash || '#/';
  if (h === '#' || h === '') h = '#/';
  const raw = h.slice(1).replace(/^\/+/, '');
  const qi = raw.indexOf('?');
  const path = qi >= 0 ? raw.slice(0, qi) : raw;
  const query = new URLSearchParams(qi >= 0 ? raw.slice(qi + 1) : '');
  const seg = path.split('/').filter(Boolean);
  if (!seg.length) return { name: 'dashboard', id: '', query: query };
  if (seg[0] === 'review') return { name: 'review', id: seg[1] ? decodeURIComponent(seg[1]) : '', query: query };
  if (seg[0] === 'settings') return { name: 'settings', id: '', query: query };
  return { name: 'dashboard', id: '', query: query, bad: true };
}

function setActiveNav(name) {
  $$('.rail-btn[data-nav]').forEach((a) => a.classList.toggle('active', a.dataset.nav === name));
}

async function ensureTasks(force) {
  if (!force && state.tasks.length) return state.tasks;
  const d = await api('/api/tasks?limit=100');
  state.tasks = Array.isArray(d.tasks) ? d.tasks : [];
  state.tasksAt = Date.now();
  return state.tasks;
}

function route() {
  const r = parseRoute();
  if (r.bad) { history.replaceState(null, '', '#/'); r.name = 'dashboard'; r.id = ''; }
  if (currentView.destroy) { try { currentView.destroy(); } catch (e) { /* ignore */ } }
  currentView = { name: r.name, onTick: null, destroy: null };
  state.view = r.name;
  setActiveNav(r.name);
  const title = $('#viewTitle');
  if (title) title.textContent = TITLES[r.name] || '任务台';
  const root = $('#view');
  if (!root) return;
  root.className = 'view view-' + r.name;
  root.innerHTML = '';
  root.scrollTop = 0;
  window.scrollTo(0, 0);
  closeMonitor();

  if (r.name === 'review' && r.id) {
    /* 校对台：任务台照常加载，其上覆盖全屏抽屉（深链 #/review/{id} 直接可用） */
    root.className = 'view view-dashboard';
    viewDashboard(root, { name: 'dashboard', id: '', query: r.query });
    const dash = { onTick: currentView.onTick, destroy: currentView.destroy };
    const drawer = openReviewDrawer(r.id, r);
    currentView.name = 'review';
    currentView.onTick = (data, list) => {
      if (dash.onTick) { try { dash.onTick(data, list); } catch (e) { console.error(e); } }
      if (drawer && drawer.onTick) { try { drawer.onTick(data, list); } catch (e) { console.error(e); } }
    };
    currentView.destroy = () => {
      if (drawer && drawer.destroy) { try { drawer.destroy(); } catch (e) { /* ignore */ } }
      if (dash.destroy) { try { dash.destroy(); } catch (e) { /* ignore */ } }
    };
    return;
  }
  if (r.name === 'review') viewReviewPicker(root);
  else if (r.name === 'settings') viewSettings(root, r);
  else viewDashboard(root, r);
}

function initNav() {
  document.addEventListener('click', async (ev) => {
    const a = ev.target.closest('a[data-nav]');
    if (!a) return;
    if (a.dataset.nav !== 'review') return;
    ev.preventDefault();
    let id = state.reviewLastId;
    if (!id) {
      const tasks = state.tasks.length ? state.tasks : await ensureTasks(true).catch(() => []);
      const t = (tasks || []).find((x) => x.status !== 'archived') || (tasks || [])[0];
      if (t) id = t.id;
    }
    if (id) location.hash = '#/review/' + encodeURIComponent(id);
    else location.hash = '#/review/';
  });
}

/* ---------- 资源条 ---------- */
function resbarHTML() {
  return '' +
    '<div class="rb-cpu"><div class="rb-lbl">CPU <b class="mono" data-rb="cpuV">--</b></div>' +
      '<div class="rb-cores" data-rb="cores"></div></div>' +
    '<div class="rb-item"><div class="rb-lbl">GPU</div>' +
      '<div class="rb-bar"><i data-rb="gpuFill"></i></div><div class="rb-v mono" data-rb="gpuV">—</div></div>' +
    '<div class="rb-item"><div class="rb-lbl">内存</div>' +
      '<div class="rb-bar"><i data-rb="memFill"></i></div><div class="rb-v mono" data-rb="memV">—</div></div>' +
    '<div class="rb-queues">' +
      '<span class="rb-q"><em>Whisper</em><b class="mono" data-q="cpu_pending">0</b></span>' +
      '<span class="rb-q"><em>GPU</em><b class="mono" data-q="gpu_pending">0</b></span>' +
      '<span class="rb-q"><em>媒体</em><b class="mono" data-q="media_pending">0</b></span>' +
      '<span class="rb-q"><em>分离</em><b class="mono" data-q="diar_pending">0</b></span>' +
    '</div>' +
    '<div class="rb-workers" data-rb="workers">' +
      '<span class="rb-w" data-wbox="whisper"><em>Whisper</em><b class="mono" data-w="whisper">—</b></span>' +
      '<span class="rb-w" data-wbox="cpu" hidden><em>CPU</em><b class="mono" data-w="cpu">—</b></span>' +
      '<span class="rb-w" data-wbox="gpu"><em>GPU</em><b class="mono" data-w="gpu">—</b></span>' +
      '<span class="rb-w" data-wbox="media"><em>媒体</em><b class="mono" data-w="media">—</b></span>' +
      '<span class="rb-w" data-wbox="diar"><em>分离</em><b class="mono" data-w="diar">—</b></span>' +
    '</div>' +
    '<span class="rb-ts mono" data-rb="ts">--:--:--</span>' +
    '<span class="rb-open">监控 ⤢</span>';
}

function paintCores(host, cores, big) {
  if (!host) return;
  const n = cores.length;
  if (host.dataset.n !== String(n) || host.dataset.big !== (big ? '1' : '0')) {
    host.dataset.n = String(n);
    host.dataset.big = big ? '1' : '0';
    let h = '';
    for (let i = 0; i < n; i++) h += '<span class="rbc"><i></i></span>';
    host.innerHTML = h || '<span class="hint">无核心数据</span>';
  }
  Array.from(host.children).forEach((el, i) => {
    if (!el.firstElementChild) return;
    const u = clamp(Number(cores[i]) || 0, 0, 100);
    el.firstElementChild.style.height = u.toFixed(0) + '%';
    el.firstElementChild.style.background = utilColor(u);
    el.title = 'Core ' + i + ' · ' + Math.round(u) + '%';
  });
}

function poolStat(sys, key) {
  const w = (sys && sys.workers) || {};
  const s = sys || {};
  const total = s[key + '_total'] != null ? s[key + '_total'] : w[key + '_total'];
  const alive = s[key + '_alive'] != null ? s[key + '_alive'] : w[key + '_alive'];
  if (total == null && alive == null) return null;
  return { total: Number(total) || 0, alive: Number(alive) || 0 };
}

function gpuMem(gpu) {
  const total = gpu && (gpu.total_mb != null ? gpu.total_mb : gpu.mem_total);
  const used = gpu && (gpu.used_mb != null ? gpu.used_mb : gpu.mem_used);
  return { total: Number(total) || 0, used: Number(used) || 0 };
}

function memPercent(mem) {
  if (!mem) return 0;
  if (mem.percent != null) return clamp(Number(mem.percent) || 0, 0, 100);
  const total = Number(mem.total) || 0;
  const used = Number(mem.used) || 0;
  return total ? clamp((used / total) * 100, 0, 100) : 0;
}

function sysCores(sys) {
  const cpu = (sys && sys.cpu) || {};
  if (Array.isArray(sys && sys.per_core)) return sys.per_core;
  return Array.isArray(cpu.per_core) ? cpu.per_core : [];
}

function sysCpuPct(sys, cores) {
  const cpu = (sys && sys.cpu) || {};
  if (cpu.overall != null) return clamp(Number(cpu.overall) || 0, 0, 100);
  if (cores.length) return clamp(cores.reduce((a, b) => a + (Number(b) || 0), 0) / cores.length, 0, 100);
  return 0;
}

function paintResbar(sys) {
  const root = $('#resbar');
  if (!root || !sys) return;
  const cpu = sys.cpu || {};
  const cores = sysCores(sys);
  const n = Number(cpu.n) || cores.length;
  paintCores($('[data-rb="cores"]', root), cores, false);
  const setT = (sel, v) => { const el = $(sel, root); if (el) el.textContent = v; };
  setT('[data-rb="cpuV"]', n ? Math.round(sysCpuPct(sys, cores)) + '%' : '--');

  const gpu = sys.gpu;
  const gpuFill = $('[data-rb="gpuFill"]', root);
  if (gpu) {
    const gm = gpuMem(gpu);
    const pct = gm.total ? clamp((gm.used / gm.total) * 100, 0, 100) : 0;
    if (gpuFill) { gpuFill.style.width = pct.toFixed(1) + '%'; gpuFill.style.background = toneFill(pct); }
    setT('[data-rb="gpuV"]', Math.round(Number(gpu.util) || 0) + '% · ' + mb(gm.used));
    const it = root.querySelector('[data-rb="gpuV"]');
    if (it) it.title = (gpu.name || 'GPU') + ' · 显存 ' + mb(gm.used) + ' / ' + mb(gm.total) + ' · ' + (gpu.temp != null ? Math.round(gpu.temp) + '°C' : '—');
  } else {
    if (gpuFill) { gpuFill.style.width = '0%'; }
    setT('[data-rb="gpuV"]', '无 GPU');
  }

  const mem = sys.mem || {};
  const mp = memPercent(mem);
  const memFill = $('[data-rb="memFill"]', root);
  if (memFill) { memFill.style.width = mp.toFixed(1) + '%'; memFill.style.background = toneFill(mp); }
  setT('[data-rb="memV"]', mp.toFixed(0) + '%');

  const q = sys.queues || {};
  ['cpu_pending', 'gpu_pending', 'media_pending', 'diar_pending'].forEach((k) => {
    const el = root.querySelector('[data-q="' + k + '"]');
    if (el) el.textContent = String(Number(q[k]) || 0);
  });

  ['whisper', 'cpu', 'gpu', 'media', 'diar'].forEach((k) => {
    const el = root.querySelector('[data-w="' + k + '"]');
    const box = root.querySelector('[data-wbox="' + k + '"]');
    const st = poolStat(sys, k);
    if (el) el.textContent = st ? st.alive + '/' + st.total : '—';
    if (!box) return;
    /* 旧 CPU 池：总量为 0 时隐藏；Whisper 兜底池：无数据或为 0 时隐藏 */
    if (k === 'cpu') box.hidden = !st || st.total <= 0;
    else if (k === 'whisper') box.hidden = !st || st.total <= 0;
  });
  setT('[data-rb="ts"]', fmtTime(sys.ts ? tsMs(sys.ts) : Date.now()));
  root.classList.toggle('stale', !!state.lastTick && Date.now() - state.lastTick > 4200);
}

function toneFill(pct) {
  if (pct >= 88) return 'linear-gradient(90deg,#ef4444,#f97316)';
  if (pct >= 65) return 'linear-gradient(90deg,#f59e0b,#fbbf24)';
  return 'linear-gradient(90deg,#0ea5e9,#22d3ee)';
}

/* ---------- 全屏监控浮层 ---------- */
function openMonitor() {
  const ov = $('#monitorOverlay');
  if (!ov) return;
  ov.hidden = false;
  document.body.classList.add('mon-on');
  const qkeys = [
    ['cpu_pending', 'CPU 队列'], ['gpu_pending', 'GPU 队列'],
    ['media_pending', '媒体队列'], ['diar_pending', '分离队列'],
    ['chunks_processing', '处理中 chunk'], ['chunks_failed', '失败 chunk']
  ];
  ov.innerHTML =
    '<div class="mon-box" role="dialog" aria-modal="true">' +
      '<div class="mon-head"><div class="mon-title">系统监控 <span class="mon-sub mono" data-m="ts">--</span></div>' +
        '<div class="mon-actions"><span class="hint">Esc 关闭</span><button class="btn tiny" data-mon-close>关闭</button></div></div>' +
      '<div class="mon-body">' +
        '<div class="mon-card span2"><div class="mc-hd"><span class="panel-title">CPU 核心</span><span class="mc-v mono" data-m="cpuV">--</span></div>' +
          '<div class="mon-cores" data-m="cores"></div></div>' +
        '<div class="mon-card"><div class="mc-hd"><span class="panel-title">GPU</span><span class="mc-v mono" data-m="gpuV">--</span></div>' +
          '<div data-m="gpuBody"><span class="hint">加载中…</span></div></div>' +
        '<div class="mon-card"><div class="mc-hd"><span class="panel-title">内存</span><span class="mc-v mono" data-m="memV">--</span></div>' +
          '<div class="bar"><i class="bar-fill" data-m="memFill"></i></div><div class="mc-sub mono" data-m="memSub">--</div></div>' +
        '<div class="mon-card"><div class="mc-hd"><span class="panel-title">磁盘</span><span class="mc-v mono" data-m="diskV">--</span></div>' +
          '<div class="bar"><i class="bar-fill" data-m="diskFill"></i></div><div class="mc-sub mono" data-m="diskSub">--</div></div>' +
        '<div class="mon-card"><div class="mc-hd"><span class="panel-title">共享内存</span><span class="mc-v mono" data-m="shmV">--</span></div>' +
          '<div class="mc-sub">/dev/shm 多进程缓冲</div></div>' +
        '<div class="mon-card span2"><div class="mc-hd"><span class="panel-title">队列深度</span></div>' +
          '<div class="q-grid">' + qkeys.map((k) => '<div class="q"><div class="q-l">' + k[1] + '</div><div class="q-v mono" data-mq="' + k[0] + '">0</div></div>').join('') + '</div></div>' +
        '<div class="mon-card span2"><div class="mc-hd"><span class="panel-title">Worker 存活</span><span class="mc-v mono" data-m="master">--</span></div>' +
          '<div class="wk-grid">' +
            ['cpu', 'gpu', 'whisper', 'media', 'diar'].map((k) => '<div class="wk-row"><span class="wk-l">' + k.toUpperCase() + '</span><b class="mono wk-v" data-mw="' + k + '">—</b></div>').join('') +
          '</div></div>' +
      '</div>' +
    '</div>';
  ov.querySelector('[data-mon-close]').addEventListener('click', closeMonitor);
  ov.onclick = (ev) => { if (ev.target === ov) closeMonitor(); };
  paintMonitor();
  if (!state.system) {
    api('/api/system').then((s) => { state.system = s; paintMonitor(); }).catch(() => {});
  }
  clearInterval(monTimer);
  monTimer = setInterval(async () => {
    if (ov.hidden) return;
    try { const s = await api('/api/system'); state.system = s; paintMonitor(); } catch (e) { /* 静默重试 */ }
  }, 2000);
}

function closeMonitor() {
  const ov = $('#monitorOverlay');
  if (!ov) return;
  ov.hidden = true;
  ov.innerHTML = '';
  document.body.classList.remove('mon-on');
  clearInterval(monTimer);
  monTimer = null;
}

function paintMonitor() {
  const ov = $('#monitorOverlay');
  if (!ov || ov.hidden || !state.system) return;
  const sys = state.system;
  const cpu = sys.cpu || {};
  const cores = sysCores(sys);
  const setT = (sel, v) => { const el = $(sel, ov); if (el) el.textContent = v; };
  const setW = (sel, pct, color) => { const el = $(sel, ov); if (el) { el.style.width = clamp(pct, 0, 100).toFixed(1) + '%'; if (color) el.style.background = color; } };

  setT('[data-m="ts"]', fmtTime(sys.ts ? tsMs(sys.ts) : Date.now()));
  setT('[data-m="cpuV"]', (Number(cpu.n) || cores.length) + ' 核 · ' + Math.round(sysCpuPct(sys, cores)) + '%');
  paintCores($('[data-m="cores"]', ov), cores, true);

  const gpu = sys.gpu;
  const gb = $('[data-m="gpuBody"]', ov);
  if (gb) {
    if (!gpu) {
      gb.innerHTML = '<div class="empty small"><div class="empty-t">未检测到 GPU</div><div class="empty-d">该机器可能仅用 CPU 转写</div></div>';
      setT('[data-m="gpuV"]', '—');
    } else {
      const gm = gpuMem(gpu);
      const total = gm.total, used = gm.used;
      const vram = total ? clamp((used / total) * 100, 0, 100) : 0;
      const util = clamp(Number(gpu.util) || 0, 0, 100);
      gb.innerHTML = '<div class="mc-kpi"><b class="mono">' + Math.round(util) + '%</b><span>利用率</span></div>' +
        '<div class="bar"><i class="bar-fill" style="width:' + util.toFixed(1) + '%;background:' + toneFill(util) + '"></i></div>' +
        '<div class="mc-sub">显存 <b class="mono">' + mb(used) + ' / ' + mb(total) + '</b> · ' + Math.round(vram) + '%</div>' +
        '<div class="bar thin"><i class="bar-fill" style="width:' + vram.toFixed(1) + '%;background:' + toneFill(vram) + '"></i></div>' +
        '<div class="mc-sub">温度 <b class="mono">' + (gpu.temp != null ? Math.round(Number(gpu.temp)) + ' °C' : '—') + '</b></div>';
      setT('[data-m="gpuV"]', gpu.name || 'GPU');
    }
  }

  const mem = sys.mem || {};
  const mp = memPercent(mem);
  setT('[data-m="memV"]', Math.round(mp) + '%');
  setW('[data-m="memFill"]', mp, toneFill(mp));
  const mTotal = Number(mem.total) || 0;
  const mUsed = Number(mem.used) || 0;
  const bytesMode = mem.percent == null && mTotal > 1048576;
  setT('[data-m="memSub"]', bytesMode
    ? (mb(mUsed / 1048576) + ' / ' + mb(mTotal / 1048576))
    : (mb(mUsed) + ' / ' + mb(mTotal)));

  const disk = sys.disk || {};
  const free = Number(disk.free_gb) || 0, dtot = Number(disk.total_gb) || 0;
  const dp = dtot ? clamp((1 - free / dtot) * 100, 0, 100) : 0;
  setT('[data-m="diskV"]', free.toFixed(1) + ' GB 可用');
  setW('[data-m="diskFill"]', dp, toneFill(dp));
  setT('[data-m="diskSub"]', '共 ' + dtot.toFixed(1) + ' GB · 已用 ' + dp.toFixed(0) + '%');

  setT('[data-m="shmV"]', (Number(sys.shm_mb) || 0).toFixed(1) + ' MB');

  const q = sys.queues || {};
  ['cpu_pending', 'gpu_pending', 'media_pending', 'diar_pending', 'chunks_processing', 'chunks_failed'].forEach((k) => {
    const el = ov.querySelector('[data-mq="' + k + '"]');
    if (el) el.textContent = String(Number(q[k]) || 0);
  });

  ['cpu', 'gpu', 'whisper', 'media', 'diar'].forEach((k) => {
    const el = ov.querySelector('[data-mw="' + k + '"]');
    const st = poolStat(sys, k);
    if (el) el.textContent = st ? st.alive + ' / ' + st.total : '—';
  });
  setT('[data-m="master"]', sys.master ? (sys.master.alive ? 'master 在线' : 'master 离线') : '—');
}

function updateSystemUI() {
  paintResbar(state.system);
  const ov = $('#monitorOverlay');
  if (ov && !ov.hidden) paintMonitor();
}

/* =====================================================================
   Dashboard
   ===================================================================== */
const TL_LABELS = ['排队', '下载', '提取', '切片', '转写', '合并', '润色', '就绪'];

function chunkCell(t) {
  const done = Number(t.n_done) || 0;
  const total = Number(t.n_chunks) || 0;
  const fail = Number(t.n_failed) || 0;
  return done + '/' + total + (fail ? ' · ' + fail + ' 失败' : '');
}

/* 后端 heat_states 的状态码 -> 样式类 / 文案 */
const HEAT_CLS = { p: 'h-p', r: 'h-r', b: 'h-b', d: 'h-d', f: 'h-f' };
const HEAT_TIP = { p: '待处理', r: '重试排队', b: '处理中', d: '完成', f: '失败' };

/* 任务台每行的迷你热力条：chunk 一切完就出现，按各片状态上色 */
function diarLabel(s) {
  if (s == null || s === '') return '—';
  const k = String(s).toLowerCase();
  if (k === 'done' || k === 'ready' || k === 'ok') return '已完成';
  if (k === 'running' || k === 'processing' || k === 'transcribing') return '进行中';
  if (k === 'failed' || k === 'error') return '失败';
  if (k === 'none' || k === 'skip' || k === 'skipped') return '未启用';
  return String(s);
}

function timelineHTML(t) {
  const failed = t.status === 'failed';
  const cur = failed ? -1 : statusIndex(t.status);
  const steps = STATUS_ORDER.map((s, i) => {
    let cls = 'future';
    if (!failed) cls = i < cur ? 'done' : (i === cur ? 'cur' : 'future');
    return '<span class="tl-step ' + cls + '"><i></i>' + TL_LABELS[i] + '</span>';
  }).join('');
  return '<div class="timeline">' + steps + (failed ? '<span class="tl-step bad"><i></i>失败</span>' : '') + '</div>';
}

function asrTierLabel(t) {
  const tier = (t && t.opts && t.opts.asr) || 'auto';
  return { auto: '自动', fast: '快 · CPU', accurate: '准 · GPU' }[tier] || tier;
}

function metaHTML(t, usage) {
  const rows = [
    ['平台', t.platform || '—'],
    ['UP 主', t.uploader || '—'],
    ['时长', fmtDur(t.duration)],
    ['语言', langLabel(t.lang) + (t.lang_conf != null ? ' · ' + Number(t.lang_conf).toFixed(2) : '')],
    ['引擎', asrTierLabel(t)],
    ['Chunks', chunkCell(t)],
    ['创建', fmtDT(t.created_at)],
    ['完成', fmtDT(t.finished_at)],
    ['说话人', diarLabel(t.diar_state)]
  ];
  let h = '<div class="meta-grid">' + rows.map((r) =>
    '<div class="meta-cell"><span>' + esc(r[0]) + '</span><b title="' + esc(r[1]) + '">' + esc(r[1]) + '</b></div>'
  ).join('') + '</div>';
  if (usage) {
    const bits = [];
    if (usage.llm_tokens != null) bits.push('LLM ' + usage.llm_tokens + ' tokens');
    if (usage.llm_requests != null) bits.push(usage.llm_requests + ' 次请求');
    if (usage.asr_remote_sec != null) bits.push('远端 ASR ' + fmtDur(usage.asr_remote_sec));
    if (usage.fallbacks != null) bits.push('回退 ' + usage.fallbacks);
    if (bits.length) h += '<div class="usage-line mono">' + esc(bits.join(' · ')) + '</div>';
  }
  return h;
}

function heatmapHTML(chunks) {
  if (!chunks || !chunks.length) {
    return '<div class="hm-empty hint">暂无 chunk（任务尚未分段，或该任务没有切片）</div>';
  }
  const spkSeen = [];
  const cells = chunks.map((c) => {
    const st = c.state || 'pending';
    const spk = (st === 'done' && c.speaker) ? String(c.speaker) : '';
    if (spk && spkSeen.indexOf(spk) < 0) spkSeen.push(spk);
    const ttl = '#' + c.idx + ' · ' + fmtClock(c.offset) + ' · ' + (Number(c.duration) || 0).toFixed(2) + 's' +
      (spk ? ' · ' + spk : '') + (c.engine ? ' · ' + c.engine : '') + (c.error ? ' · ' + c.error : '');
    return '<span class="nb st-' + esc(st) + (spk ? ' has-spk' : '') + '" data-idx="' + c.idx + '"' +
      (spk ? ' style="--spk:' + spkColor(spk) + '"' : '') + ' title="' + esc(ttl) + '"></span>';
  }).join('');
  const legend = spkSeen.length ? '<div class="hm-spk">' + spkSeen.map((s) =>
    '<span class="hm-spk-i" style="--spk:' + spkColor(s) + '"><i></i>' + esc(speakerLabel(s)) + '</span>').join('') +
    '</div>' : '';
  return '<div class="hm-grid">' + cells + '</div>' + legend;
}

function detailHTML(t, chunks, usage, qid) {
  return '<div class="dt-actions">' +
      '<span class="dt-hd">导出</span>' +
      '<a class="btn tiny" href="/api/tasks/' + qid + '/export?fmt=md" download>MD</a>' +
      '<a class="btn tiny" href="/api/tasks/' + qid + '/export?fmt=json" download>JSON</a>' +
      '<a class="btn tiny" href="/api/tasks/' + qid + '/export?fmt=srt" download>SRT</a>' +
      '<a class="btn tiny" href="/api/tasks/' + qid + '/export?fmt=polish" download>润色版</a>' +
      '<span class="dt-sep"></span>' +
      '<button class="btn tiny ' + (t.review_done ? 'ghost' : 'primary') + '" data-review' + (t.review_done ? ' disabled' : '') + '>' +
        (t.review_done ? '已验收' : '验收完成') + '</button>' +
    '</div>' +
    '<div class="dt-cols">' +
      '<div class="dt-heat"><div class="dt-sub-hd">Chunk 热力图 <span class="legend">' +
        '<span><i class="sw st-pending"></i>待</span><span><i class="sw st-retry"></i>重试</span>' +
        '<span><i class="sw st-processing"></i>处理中</span><span><i class="sw st-done"></i>完成（方块颜色=说话人）</span>' +
        '<span><i class="sw st-failed"></i>失败</span></span></div>' +
        '<div data-dpart="heat">' + heatmapHTML(chunks) + '</div></div>' +
      '<div class="dt-meta"><div class="dt-sub-hd">元信息 / 阶段</div><div data-dpart="meta">' + metaHTML(t, usage) + timelineHTML(t) + '</div></div>' +
    '</div>';
}

function viewDashboard(root, r) {
  const gen = ++viewGen;
  const rows = new Map();
  const expanded = new Set();
  /* 详情缓存：全量重渲染后展开行直接复用上次拉到的段落，不再周期性重拉 */
  const detailCache = new Map();
  let lastFull = 0;

  root.innerHTML =
    '<section class="dash">' +
      '<div id="resbar" class="resbar" role="button" tabindex="0" title="点击查看完整监控（Esc 关闭）">' + resbarHTML() + '</div>' +
      '<div class="panel submit-panel">' +
        '<div class="panel-hd"><span class="panel-title">批量投递</span><span class="hint">每行一个视频 / 音频链接，粘贴完整地址栏即可</span></div>' +
        '<div class="submit-body">' +
          '<textarea id="urls" class="ta" rows="4" spellcheck="false" placeholder="https://www.bilibili.com/video/BV...&#10;https://youtu.be/..."></textarea>' +
          '<div class="submit-side">' +
            '<label class="field"><span>翻译目标</span><select id="optTranslate" class="sel">' +
              '<option value="">不翻译</option><option value="zh">中文</option><option value="en">英文</option></select></label>' +
            '<label class="field"><span>识别引擎</span><select id="optAsr" class="sel">' +
              '<option value="auto">自动（按空闲调度）</option>' +
              '<option value="fast">快（CPU turbo）</option>' +
              '<option value="accurate">准（GPU large-v3）</option></select></label>' +
            '<label class="check"><input id="optDiarize" type="checkbox" checked><span>说话人分离</span></label>' +
            '<label class="check"><input id="optLlm" type="checkbox" checked><span>LLM 润色</span></label>' +
            '<button id="submitBtn" class="btn primary">提交任务</button>' +
            '<div id="submitHint" class="hint mono">0 行</div>' +
          '</div>' +
        '</div>' +
      '</div>' +
      '<div class="panel tasks-panel">' +
        '<div class="panel-hd"><span class="panel-title">任务列表</span><span id="dashStats" class="hd-stats"></span>' +
          '<button id="reloadBtn" class="btn tiny ghost">刷新</button></div>' +
        '<div class="table-wrap" id="taskWrap"><table class="grid-table">' +
          '<thead><tr><th>标题 / UP 主</th><th>平台</th><th class="r">时长</th><th>语言</th>' +
          '<th class="w-prog">进度</th><th>状态</th><th class="r">耗时</th><th class="r">操作</th></tr></thead>' +
          '<tbody id="taskBody">' + skelRows(5) + '</tbody></table></div>' +
      '</div>' +
    '</section>';

  const body = $('#taskBody');
  const wrap = $('#taskWrap');
  const ta = $('#urls');
  const hint = $('#submitHint');

  $('#resbar').addEventListener('click', openMonitor);
  $('#resbar').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openMonitor(); }
  });

  function updateCount() {
    const n = ta.value.split('\n').map((s) => s.trim()).filter(Boolean).length;
    hint.textContent = n + ' 行';
  }
  ta.addEventListener('input', updateCount);

  function skelRows(n) {
    let h = '';
    for (let i = 0; i < n; i++) h += '<tr class="sk-row"><td colspan="8"><div class="sk" style="width:' + (45 + i * 7) + '%"></div></td></tr>';
    return h;
  }

  function updateStats() {
    const el = $('#dashStats');
    if (!el) return;
    const total = state.tasks.length;
    const active = state.tasks.filter((t) => ['ready', 'failed', 'archived'].indexOf(t.status) < 0).length;
    const ready = state.tasks.filter((t) => taskPhase(t)[0] === '就绪').length;
    const failed = state.tasks.filter((t) => t.status === 'failed').length;
    el.innerHTML = '共 <b class="mono">' + total + '</b> · 进行中 <b class="mono">' + active +
      '</b> · 就绪 <b class="mono ok">' + ready + '</b> · 失败 <b class="mono fail">' + failed + '</b>';
  }

  function rowHTML(t) {
    const s = taskPhase(t);
    const p = progressOf(t);
    const sub = [t.uploader || '', t.id ? '#' + String(t.id).slice(0, 8) : ''].filter(Boolean).join(' · ');
    const isOpen = expanded.has(t.id);
    return '<tr class="task-row' + (isOpen ? ' open' : '') + '" data-id="' + esc(t.id) + '">' +
      '<td class="td-title"><div class="t-title" title="' + esc(t.title || t.url || '') + '">' + esc(t.title || t.url || '未命名任务') + '</div>' +
        '<div class="t-sub">' + esc(sub || '—') + '</div></td>' +
      '<td class="dim">' + esc(t.platform || '—') + '</td>' +
      '<td class="r mono">' + fmtDur(t.duration) + '</td>' +
      '<td class="dim">' + esc(langLabel(t.lang)) + '</td>' +
      '<td class="td-prog"><div class="prog"><div class="prog-track"><div class="prog-fill fill-' + s[1] + '" data-f="bar" style="width:' + p.toFixed(1) + '%"></div></div>' +
        '<span class="pv mono" data-f="pct">' + Math.round(p) + '%</span></div>' +
        '<div class="pchunks mono" data-f="chunks">' + chunkCell(t) + '</div></td>' +
      '<td><span class="pill pill-' + s[1] + '" data-f="status">' + esc(s[0]) + '</span></td>' +
      '<td class="r mono dim" data-f="elapsed" title="' + esc(elapsedTip(t)) + '">' + elapsedOf(t) + '</td>' +
      '<td class="r td-ops"><button class="btn tiny ghost" data-act="toggle">' + (isOpen ? '收起' : '详情') + '</button>' +
        '<button class="btn tiny ghost" data-act="review">校对</button>' +
        '<button class="btn tiny ghost danger-text" data-act="del">删除</button></td>' +
      '</tr>' +
      '<tr class="detail-row" data-detail="' + esc(t.id) + '" hidden><td colspan="8"><div class="tdetail"></div></td></tr>';
  }

  function renderRows() {
    rows.forEach((e) => clearTimeout(e.timer));
    rows.clear();
    if (!state.tasks.length) {
      body.innerHTML = '<tr><td colspan="8"><div class="empty"><div class="empty-t">还没有任务</div>' +
        '<div class="empty-d">在上方粘贴视频链接，点击「提交任务」开始。</div></div></td></tr>';
      updateStats();
      return;
    }
    body.innerHTML = state.tasks.map(rowHTML).join('');
    $$('tr.task-row', body).forEach((tr) => {
      const id = tr.dataset.id;
      const t = state.tasks.find((x) => String(x.id) === id);
      if (!t) return;
      const cached = detailCache.get(id);
      const entry = { tr: tr, detail: tr.nextElementSibling, task: t, open: false,
        chunks: cached ? cached.chunks : null, usage: cached ? cached.usage : null, timer: null };
      if (cached) { entry.sig = cached.sig; entry.lastSig = cached.lastSig; }
      rows.set(id, entry);
    });
    Array.from(detailCache.keys()).forEach((id) => { if (!rows.has(id) && !expanded.has(id)) detailCache.delete(id); });
    Array.from(expanded).forEach((id) => {
      const e = rows.get(id);
      if (e) openEntry(e);
    });
    updateStats();
  }

  function rememberDetail(entry) {
    detailCache.set(String(entry.task.id), { chunks: entry.chunks || [], usage: entry.usage, sig: entry.sig, lastSig: entry.lastSig });
  }

  function detailBox(entry) {
    return entry.detail.querySelector('.tdetail');
  }

  function openEntry(entry) {
    entry.open = true;
    entry.tr.classList.add('open');
    entry.detail.hidden = false;
    expanded.add(entry.task.id);
    const btn = entry.tr.querySelector('[data-act="toggle"]');
    if (btn) btn.textContent = '收起';
    if (entry.chunks) renderDetail(entry);
    else loadDetail(entry);
  }

  function closeEntry(entry) {
    entry.open = false;
    entry.tr.classList.remove('open');
    entry.detail.hidden = true;
    expanded.delete(entry.task.id);
    const btn = entry.tr.querySelector('[data-act="toggle"]');
    if (btn) btn.textContent = '详情';
    hideTip();
  }

  function loadDetail(entry) {
    const box = detailBox(entry);
    if (!box) return;
    box.innerHTML = '<div class="dt-loading"><div class="sk" style="width:30%;height:13px"></div>' +
      '<div class="hm-grid">' + Array.from({ length: 24 }).map(() => '<div class="nb sk-b"></div>').join('') + '</div></div>';
    api('/api/tasks/' + encodeURIComponent(entry.task.id)).then((d) => {
      if (!entry.open || rows.get(entry.task.id) !== entry) return;
      entry.task = Object.assign(entry.task, d.task || {});
      entry.chunks = Array.isArray(d.chunks) ? d.chunks : [];
      entry.usage = d.usage || null;
      entry.sig = entry.chunks.map((c) => c.idx + ':' + c.state).join('|');
      rememberDetail(entry);
      renderDetail(entry);
      patchRow(entry, entry.task);
    }).catch((e) => {
      const b = detailBox(entry);
      if (b) b.innerHTML = '<div class="dt-err">详情加载失败：' + esc(e.message) +
        ' <button class="btn tiny" data-rd>重试</button></div>';
    });
  }

  function renderDetail(entry) {
    const box = detailBox(entry);
    if (!box) return;
    const qid = encodeURIComponent(entry.task.id);
    box.innerHTML = detailHTML(entry.task, entry.chunks, entry.usage, qid);
  }

  function updateDetailMeta(entry) {
    const meta = entry.detail.querySelector('[data-dpart="meta"]');
    if (meta) meta.innerHTML = metaHTML(entry.task, entry.usage) + timelineHTML(entry.task);
  }

  function refreshDetail(entry) {
    if (!entry.open || entry.fetching) return;
    entry.fetching = true;
    api('/api/tasks/' + encodeURIComponent(entry.task.id)).then((d) => {
      entry.fetching = false;
      if (!entry.open || rows.get(entry.task.id) !== entry) return;
      const fresh = Array.isArray(d.chunks) ? d.chunks : [];
      const sig = fresh.map((c) => c.idx + ':' + c.state).join('|');
      entry.task = Object.assign(entry.task, d.task || {});
      if (sig !== entry.sig || fresh.length !== (entry.chunks || []).length) {
        entry.sig = sig;
        entry.chunks = fresh;
        renderDetail(entry);
      } else {
        entry.chunks = fresh;
        updateDetailMeta(entry);
      }
      rememberDetail(entry);
      patchRow(entry, entry.task);
    }).catch(() => { entry.fetching = false; });
  }

  function patchRow(entry, upd) {
    Object.assign(entry.task, upd || {});
    const t = entry.task;
    const p = progressOf(t);
    const s = taskPhase(t);
    const tr = entry.tr;
    const bar = tr.querySelector('[data-f="bar"]');
    if (bar) { bar.style.width = p.toFixed(1) + '%'; bar.className = 'prog-fill fill-' + s[1]; }
    const pct = tr.querySelector('[data-f="pct"]');
    if (pct) pct.textContent = Math.round(p) + '%';
    const st = tr.querySelector('[data-f="status"]');
    if (st) { st.className = 'pill pill-' + s[1]; st.textContent = s[0]; }
    const ch = tr.querySelector('[data-f="chunks"]');
    if (ch) ch.textContent = chunkCell(t);
    const el = tr.querySelector('[data-f="elapsed"]');
    if (el) { el.textContent = elapsedOf(t); el.title = elapsedTip(t); }
    if (entry.open) updateDetailMeta(entry);
  }

  async function loadTasks(silent) {
    if (!silent) body.innerHTML = skelRows(5);
    try {
      const d = await api('/api/tasks?limit=100');
      if (gen !== viewGen) return;
      state.tasks = Array.isArray(d.tasks) ? d.tasks : [];
      state.tasksAt = Date.now();
      renderRows();
    } catch (e) {
      if (gen !== viewGen || silent) return;
      body.innerHTML = '<tr><td colspan="8"><div class="empty"><div class="empty-t">任务加载失败</div>' +
        '<div class="empty-d">' + esc(e.message) + '</div><button class="btn tiny" data-reload>重试</button></div></td></tr>';
      const btn = $('[data-reload]', body);
      if (btn) btn.addEventListener('click', () => loadTasks(false));
    }
  }

  async function reviewTask(id) {
    const entry = rows.get(id);
    const t = entry ? entry.task : state.tasks.find((x) => String(x.id) === String(id));
    const ok = await confirmModal({
      title: '验收完成',
      body: '确认「' + ((t && (t.title || t.url)) || id) + '」已校对完成？验收后任务归档并删除媒体文件，不可恢复。',
      confirmText: '确认验收'
    });
    if (!ok) return;
    try {
      await api('/api/tasks/' + encodeURIComponent(id) + '/review', { method: 'POST', body: {} });
      toast('已验收并归档', 'ok');
      await loadTasks(true);
    } catch (e) {
      toast('验收失败：' + e.message, 'err', 6000);
    }
  }

  async function removeTask(id) {
    const t = state.tasks.find((x) => String(x.id) === String(id));
    const ok = await confirmModal({
      title: '删除任务',
      body: '确认删除「' + ((t && (t.title || t.url)) || id) + '」？媒体与文稿将一并移除，不可恢复。',
      confirmText: '删除',
      danger: true
    });
    if (!ok) return;
    try {
      await api('/api/tasks/' + encodeURIComponent(id), { method: 'DELETE' });
      toast('已删除任务', 'ok');
      expanded.delete(id);
      const entry = rows.get(id);
      if (entry) { entry.tr.remove(); entry.detail.remove(); rows.delete(id); }
      state.tasks = state.tasks.filter((x) => String(x.id) !== String(id));
      if (!state.tasks.length) renderRows(); else updateStats();
    } catch (e) {
      toast('删除失败：' + e.message, 'err');
    }
  }

  function showTip(html, x, y) {
    const tip = $('#tip');
    if (!tip) return;
    tip.hidden = false;
    tip.innerHTML = html;
    const w = tip.offsetWidth, h = tip.offsetHeight;
    let left = x + 14, top = y + 14;
    if (left + w > window.innerWidth - 8) left = x - w - 14;
    if (top + h > window.innerHeight - 8) top = y - h - 14;
    tip.style.left = Math.max(8, left) + 'px';
    tip.style.top = Math.max(8, top) + 'px';
  }

  function hideTip() {
    const tip = $('#tip');
    if (tip) { tip.hidden = true; tip.innerHTML = ''; }
  }

  function tipFor(entry, idx) {
    const c = (entry.chunks || []).find((x) => String(x.idx) === String(idx));
    if (!c) return '';
    const st = c.state || 'pending';
    return '<div class="tip-hd"><span class="mono">#' + c.idx + '</span>' +
      '<span class="pill pill-' + chunkTone(st) + ' tiny-pill">' + esc(CHUNK_STATE[st] || st) + '</span></div>' +
      '<div class="tip-row"><span>offset</span><b class="mono">' + fmtClock(c.offset) + '</b></div>' +
      '<div class="tip-row"><span>时长</span><b class="mono">' + (Number(c.duration) || 0).toFixed(2) + 's</b></div>' +
      '<div class="tip-row"><span>engine</span><b class="mono">' + esc(c.engine || '—') + '</b></div>' +
      '<div class="tip-row"><span>model</span><b class="mono">' + esc(c.model || '—') + '</b></div>' +
      (c.lang ? '<div class="tip-row"><span>lang</span><b class="mono">' + esc(langLabel(c.lang)) + '</b></div>' : '') +
      (c.error ? '<div class="tip-err">' + esc(c.error) + '</div>' : '');
  }

  body.addEventListener('click', (ev) => {
    const act = ev.target.closest('button[data-act]');
    if (act) {
      const tr = ev.target.closest('tr.task-row');
      const id = tr && tr.dataset.id;
      const entry = id && rows.get(id);
      if (!entry) return;
      if (act.dataset.act === 'toggle') { entry.open ? closeEntry(entry) : openEntry(entry); return; }
      if (act.dataset.act === 'review') { location.hash = '#/review/' + encodeURIComponent(id); return; }
      if (act.dataset.act === 'del') { removeTask(id); return; }
    }
    if (ev.target.closest('[data-rd]')) {
      const tr = ev.target.closest('tr.task-row');
      const entry = tr && rows.get(tr.dataset.id);
      if (entry) { entry.chunks = null; loadDetail(entry); }
      return;
    }
    const rv = ev.target.closest('[data-review]');
    if (rv) {
      const tr = ev.target.closest('tr.task-row');
      if (tr) reviewTask(tr.dataset.id);
      return;
    }
    const nb = ev.target.closest('.nb');
    if (nb) {
      const tr = ev.target.closest('tr.task-row');
      if (tr) location.hash = '#/review/' + encodeURIComponent(tr.dataset.id) + '?c=' + nb.dataset.idx;
      return;
    }
    const tr = ev.target.closest('tr.task-row');
    if (tr && !ev.target.closest('button, a, input, select, textarea')) {
      const entry = rows.get(tr.dataset.id);
      if (entry) entry.open ? closeEntry(entry) : openEntry(entry);
    }
  });

  body.addEventListener('mousemove', (ev) => {
    const nb = ev.target.closest('.nb');
    if (!nb) { hideTip(); return; }
    const tr = ev.target.closest('tr.task-row');
    const entry = tr && rows.get(tr.dataset.id);
    if (!entry || !entry.chunks) return;
    showTip(tipFor(entry, nb.dataset.idx), ev.clientX, ev.clientY);
  });
  body.addEventListener('mouseleave', hideTip);
  wrap.addEventListener('scroll', hideTip, true);
  window.addEventListener('scroll', hideTip, true);

  $('#reloadBtn').addEventListener('click', () => loadTasks(false));

  $('#submitBtn').addEventListener('click', async () => {
    const urls = ta.value.split('\n').map((s) => s.trim()).filter(Boolean);
    if (!urls.length) { toast('请先粘贴至少一个链接', 'warn'); ta.focus(); return; }
    const btn = $('#submitBtn');
    btn.disabled = true;
    btn.textContent = '提交中…';
    try {
      const d = await api('/api/tasks', {
        method: 'POST',
        body: {
          urls: urls,
          options: {
            translate: $('#optTranslate').value || null,
            asr: ($('#optAsr') && $('#optAsr').value) || 'auto',
            diarize: $('#optDiarize').checked,
            llm: $('#optLlm').checked
          }
        }
      });
      const created = (d && d.created) || [];
      const skipped = (d && d.skipped) || [];
      let msg = '已创建 ' + (created.length || urls.length) + ' 个任务';
      if (skipped.length) msg += '，跳过 ' + skipped.length + ' 个';
      toast(msg, 'ok');
      ta.value = '';
      updateCount();
      await loadTasks(true);
      const first = created[0] || (state.tasks[0] && state.tasks[0].id);
      if (first) {
        const entry = rows.get(first);
        if (entry && !entry.open) openEntry(entry);
      }
    } catch (e) {
      toast('提交失败：' + e.message, 'err', 7000);
    } finally {
      btn.disabled = false;
      btn.textContent = '提交任务';
    }
  });

  currentView.onTick = (data, list) => {
    if (gen !== viewGen) return;
    paintResbar(data.system || state.system);
    let unknown = false;
    const seen = [];
    for (const u of list) {
      const entry = rows.get(u.id);
      if (!entry) { unknown = true; continue; }
      patchRow(entry, u);
      seen.push(entry);
    }
    updateStats();
    for (const entry of seen) {
      if (!entry.open || !entry.chunks) continue;
      const sig = [entry.task.status, entry.task.n_done, entry.task.n_failed, entry.task.n_chunks].join('|');
      if (entry.lastSig !== sig) {
        entry.lastSig = sig;
        rememberDetail(entry);
        clearTimeout(entry.timer);
        entry.timer = setTimeout(() => refreshDetail(entry), 700);
      }
    }
    if (unknown && Date.now() - lastFull > 1500) {
      lastFull = Date.now();
      loadTasks(true);
    }
  };

  currentView.destroy = () => {
    hideTip();
    window.removeEventListener('scroll', hideTip, true);
    rows.forEach((e) => clearTimeout(e.timer));
    closeMonitor();
  };

  updateCount();
  loadTasks(false);
}

/* =====================================================================
   Review
   ===================================================================== */
function fmtSec(s) {
  const v = Number(s);
  if (!isFinite(v) || v < 0) return '--:--';
  const m = Math.floor(v / 60);
  const sec = v - m * 60;
  return pad2(m) + ':' + (sec < 10 ? '0' : '') + sec.toFixed(1);
}

const RV_ICONS = {
  play: '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><path fill="currentColor" d="M8 5v14l11-7z"/></svg>',
  pause: '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><path fill="currentColor" d="M7 5h4v14H7zM13 5h4v14h-4z"/></svg>',
  prev: '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><path fill="currentColor" d="M6 6h2v12H6zm3.5 6 8.5 6V6z"/></svg>',
  next: '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><path fill="currentColor" d="M16 6h2v12h-2zM6 18l8.5-6L6 6z"/></svg>',
  loop: '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><path fill="currentColor" d="M7 7h10v3l4-4-4-4v3H5v6h2zm10 10H7v-3l-4 4 4 4v-3h12v-6h-2z"/></svg>'
};

function firstSpeakerIn(diar, start, end) {
  for (let i = 0; i < diar.length; i++) {
    const s = diar[i];
    if (Number(s.end) > start && Number(s.start) < end) return s.speaker;
  }
  return '';
}

function viewReviewPicker(root) {
  root.innerHTML = '<section class="picker"><div class="panel"><div class="panel-hd">' +
    '<span class="panel-title">选择任务校对</span><a class="btn tiny ghost" href="#/">返回任务台</a></div>' +
    '<div id="pickList" class="pick-list"><div class="sk" style="width:50%"></div></div></div></section>';
  const host = $('#pickList');
  ensureTasks(true).then((tasks) => {
    if (!host) return;
    if (!tasks || !tasks.length) {
      host.innerHTML = '<div class="empty"><div class="empty-t">还没有任务</div><div class="empty-d">先在任务台提交一个链接。</div>' +
        '<a class="btn tiny" href="#/">去投递</a></div>';
      return;
    }
    const sorted = tasks.slice().sort((a, b) => (a.status === 'archived' ? 1 : 0) - (b.status === 'archived' ? 1 : 0));
    host.innerHTML = sorted.map((t) => {
      const s = statusOf(t.status);
      return '<a class="pick-item" href="#/review/' + encodeURIComponent(t.id) + '">' +
        '<div class="pick-main"><div class="t-title">' + esc(t.title || t.url || t.id) + '</div>' +
        '<div class="t-sub">' + esc([t.platform || '', t.uploader || '', fmtDur(t.duration)].filter(Boolean).join(' · ')) + '</div></div>' +
        '<div class="pick-side"><span class="pill pill-' + s[1] + '">' + esc(s[0]) + '</span>' +
        '<span class="mono dim">' + (Number(t.n_done) || 0) + '/' + (Number(t.n_chunks) || 0) + '</span></div></a>';
    }).join('');
  }).catch((e) => {
    if (host) host.innerHTML = '<div class="empty"><div class="empty-t">任务加载失败</div><div class="empty-d">' + esc(e.message) + '</div></div>';
    toast('任务加载失败：' + e.message, 'err');
  });
}

function openReviewDrawer(id, r) {
  const gen = viewGen;
  const qid = encodeURIComponent(id);
  state.reviewLastId = id;

  const wrap = document.createElement('div');
  wrap.className = 'rv-drawer';
  wrap.innerHTML =
    '<div class="rv-scrim" data-rv-close></div>' +
    '<div class="rv-panel" role="dialog" aria-modal="true" aria-label="校对台">' +
      '<div class="rv-bar">' +
        '<span class="rv-bar-t">校对台</span>' +
        '<span class="hint mono">#' + esc(id) + '</span>' +
        '<span class="ch-grow"></span>' +
        '<span class="hint">空格播放/暂停 · ←/→ 换段 · Esc 关闭</span>' +
        '<span class="rv-retry"><button class="btn tiny ghost" data-rvretry="all" title="重跑整条流水线">全流程</button>' +
          '<button class="btn tiny ghost" data-rvretry="llm" title="只重跑润色">仅 LLM</button>' +
          '<button class="btn tiny ghost" data-rvretry="diar" title="只重跑说话人分离">仅说话人</button></span>' +
        '<button class="btn tiny ghost" data-rv-close>关闭</button>' +
      '</div>' +
      '<div class="rv-body"><section class="review">' +
        '<div class="rv-left">' +
          '<div class="panel rv-head" id="rvHead"><div id="rvHeadMain"><div class="sk" style="width:40%;height:16px"></div>' +
            '<div class="sk" style="width:65%;height:11px;margin-top:8px"></div></div>' +
            '<div class="rv-playbar">' +
              '<div class="rv-wave-wrap"><canvas id="rvWave" class="rv-wave" height="90"></canvas>' +
                '<div id="rvWaveHint" class="rv-wave-hint" hidden></div></div>' +
              '<div class="rv-ctl">' +
                '<button class="btn icon-btn" id="rvPrev" title="上一段（←）">' + RV_ICONS.prev + '</button>' +
                '<button class="btn icon-btn play" id="rvPlay" title="播放 / 暂停（空格）">' + RV_ICONS.play + '</button>' +
                '<button class="btn icon-btn" id="rvNext" title="下一段（→）">' + RV_ICONS.next + '</button>' +
                '<button class="btn icon-btn" id="rvLoop" title="循环本段">' + RV_ICONS.loop + '</button>' +
                '<select class="sel tiny-sel" id="rvRate" title="倍速">' +
                  '<option value="0.8">0.8×</option><option value="1" selected>1.0×</option>' +
                  '<option value="1.2">1.2×</option><option value="1.5">1.5×</option></select>' +
                '<a class="btn tiny ghost" href="/api/tasks/' + qid + '/audio" download title="下载整段音频">音频</a>' +
                '<span class="ch-grow"></span>' +
                '<span class="mono rv-play-t" id="rvCur">00:00</span>' +
                '<span class="dim">/</span><span class="mono dim" id="rvTotal">--:--</span>' +
                '<span class="rv-range-t" id="rvRange">未选择段落</span>' +
              '</div>' +
              '<audio id="rvAudio" preload="metadata" src="/api/tasks/' + qid + '/audio"></audio>' +
            '</div></div>' +
          '<div class="rv-list" id="rvList"><div class="panel chunk sk-chunk"><div class="sk" style="width:30%"></div>' +
            '<div class="sk" style="width:92%;margin-top:10px"></div><div class="sk" style="width:80%;margin-top:6px"></div></div></div>' +
        '</div>' +
        '<aside class="rv-side">' +
          '<div class="panel rv-accept" id="rvAccept"><div class="sk" style="width:40%"></div></div>' +
          '<div class="panel rv-polish" id="rvPolish">' +
            '<div class="panel-hd"><span class="panel-title">润色结果</span><span class="ch-grow"></span>' +
              '<button class="btn xs ghost" id="rvPolToggle">收起</button>' +
              '<button class="btn xs ghost" id="rvPolCopy" disabled>复制</button>' +
              '<button class="btn xs ghost" id="rvPolDl" disabled>下载 .md</button></div>' +
            '<div class="rv-pol-body" id="rvPolBody"><div class="hint">加载中…</div></div>' +
          '</div>' +
          '<div class="hint rv-tip">点击波形跳转 · 编辑后失焦自动保存 · 发言人 chip：悬停高亮、点击只播该区间</div>' +
        '</aside>' +
      '</section></div>' +
    '</div>';
  document.body.appendChild(wrap);
  document.body.classList.add('rv-on');

  function closeDrawer() { location.hash = '#/'; }

  async function retryFromDrawer(stage, btn, id) {
    const label = stage === 'llm' ? '仅 LLM' : stage === 'diar' ? '仅说话人' : '全流程';
    const ok = await confirmModal({
      title: '重跑：' + label,
      body: stage === 'llm'
        ? '用现有转写文本重新润色（不重新识别）。'
        : stage === 'diar'
          ? '用现有音频重跑说话人分离，文本不动。'
          : '整条流水线从下载开始重跑，已有片段会被覆盖。',
      confirmText: '重跑', danger: stage === 'all'
    });
    if (!ok) return;
    setBtnBusy(btn, true, '提交中…');
    try {
      await api('/api/tasks/' + encodeURIComponent(id) + '/retry', { method: 'POST', body: { stage: stage } });
      toast('已提交重跑：' + label, 'ok');
      await refreshChunks();
    } catch (e) {
      toast('重跑失败：' + e.message, 'err', 6000);
    } finally { setBtnBusy(btn, false); }
  }

  wrap.addEventListener('click', (ev) => {
    const rb = ev.target.closest('[data-rvretry]');
    if (rb) { ev.preventDefault(); retryFromDrawer(rb.dataset.rvretry, rb, id); return; }
    if (ev.target.closest('[data-rv-close]')) { ev.preventDefault(); closeDrawer(); }
  });

  const onEsc = (ev) => {
    if (ev.key !== 'Escape') return;
    const m = $('#modal');
    if (m && !m.hidden) return;
    if (document.querySelector('.pd-wrap')) return;
    closeDrawer();
  };

  const scroller = wrap.querySelector('.rv-body');
  if (scroller) {
    scroller.addEventListener('scroll', () => {
      if (renderTo >= chunks.length) return;
      if (scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 700) appendBatch();
    }, { passive: true });
  }
  wrap.addEventListener('click', (ev) => {
    if (ev.target.closest('#rvMoreBtn')) { ev.preventDefault(); appendBatch(); }
  });
  document.addEventListener('keydown', onEsc);

  const audio = $('#rvAudio');
  const canvas = $('#rvWave');
  const list = $('#rvList');
  const head = $('#rvHead');
  const headMain = $('#rvHeadMain');
  const accept = $('#rvAccept');
  const rangeEl = $('#rvRange');
  let task = null;
  let chunks = [];
  let usableDiar = [];
  let wf = null;
  let selIdx = -1;
  let bound = null;
  let loop = false;
  let saving = 0;
  let lastSig = '';
  let chunksTimer = null;
  let waveBg = null;
  const diffs = new Map();
  const byIdx = new Map();
  const RENDER_BATCH = 40;
  let renderTo = 0;
  let sents = [];
  const sentByChunk = new Map();
  let allSpeakers = [];
  const polBody = $('#rvPolBody');
  let polishText = null;
  let polishLoaded = false;
  let polishBusy = false;
  let polishRetryAt = 0;
  let ro = null;
  let hoverRange = null;

  /* —— 润色结果（只读，来自 export?fmt=polish 纯文本） —— */
  function polishMsg(msg) {
    if (polBody) polBody.innerHTML = '<div class="hint">' + esc(msg) + '</div>';
  }

  async function loadPolish() {
    if (polishLoaded || polishBusy || !polBody) return;
    // 导出接口在 LLM 未完成时会一直 4xx/空：退避 15s，避免每次渲染都打一遍
    if (Date.now() < polishRetryAt) { polishMsg('未生成（LLM 关闭或尚未完成），稍后自动重试'); return; }
    polishBusy = true;
    try {
      const res = await fetch('/api/tasks/' + qid + '/export?fmt=polish');
      if (!res.ok) throw new Error(res.status + ' ' + (res.statusText || ''));
      const text = await res.text();
      if (gen !== viewGen) return;
      if (!text || !text.trim()) {
        polishRetryAt = Date.now() + 15000;
        polishMsg('未生成（LLM 关闭或尚未完成），稍后自动重试');
        return;
      }
      polishLoaded = true;
      polishText = text;
      polBody.innerHTML = '';
      const pre = document.createElement('pre');
      pre.className = 'rv-pol-pre';
      pre.textContent = text;
      polBody.appendChild(pre);
      const cp = $('#rvPolCopy'); if (cp) cp.disabled = false;
      const dl = $('#rvPolDl'); if (dl) dl.disabled = false;
    } catch (e) {
      if (gen !== viewGen) return;
      polishRetryAt = Date.now() + 15000;
      polishMsg('润色结果暂不可用，稍后自动重试');
    } finally {
      polishBusy = false;
    }
  }

  function togglePolish() {
    if (!polBody) return;
    const willOpen = polBody.hidden;
    polBody.hidden = !willOpen;
    const btn = $('#rvPolToggle');
    if (btn) btn.textContent = willOpen ? '收起' : '展开';
    if (willOpen) loadPolish();
  }

  async function copyPolish() {
    if (!polishText) return;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(polishText);
      } else {
        const ta = document.createElement('textarea');
        ta.value = polishText;
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        document.execCommand('copy');
        ta.remove();
      }
      toast('润色文本已复制', 'ok');
    } catch (e) {
      toast('复制失败：' + e.message, 'err');
    }
  }

  function downloadPolish() {
    if (!polishText) return;
    const blob = new Blob([polishText], { type: 'text/markdown;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = (task && task.id ? task.id : 'task') + '-polish.md';
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 2000);
  }

  async function retryChunk(idx, btn) {
    if (!isFinite(idx)) return;
    if (btn) setBtnBusy(btn, true, '…');
    try {
      await api('/api/tasks/' + qid + '/retry', { method: 'POST', body: { chunk_idx: idx } });
      toast('已重新排队第 ' + (Number(idx) + 1) + ' 段', 'ok');
      lastSig = '';
      clearTimeout(chunksTimer);
      chunksTimer = setTimeout(refreshChunks, 1500);
    } catch (e) {
      toast('重跑失败：' + e.message, 'err', 7000);
    } finally {
      if (btn) setBtnBusy(btn, false);
    }
  }

  const polToggleBtn = $('#rvPolToggle');
  if (polToggleBtn) polToggleBtn.addEventListener('click', togglePolish);
  const polCopyBtn = $('#rvPolCopy');
  if (polCopyBtn) polCopyBtn.addEventListener('click', copyPolish);
  const polDlBtn = $('#rvPolDl');
  if (polDlBtn) polDlBtn.addEventListener('click', downloadPolish);

  function notes() { return usableDiar; }

  function diffsFor(c) {
    const cues = autoSubText(c);
    const text = c.text || c.text_preview || '';
    if (!cues || !text) return null;
    const a = tokensOf(normCmp(text));
    const b = tokensOf(normCmp(cues));
    if (!a.length && !b.length) return null;
    return { cues: cues, asr: a, sub: b, d: diffTokens(a, b) };
  }

  function diffDot(c, idx) {
    const dd = diffs.get(idx);
    if (!dd) return '';
    const pct = dd.d.ratio * 100;
    const cls = pct < 10 ? 'ok' : pct < 30 ? 'warn' : 'bad';
    return '<button class="diff-dot diff-' + cls + '" data-diff="' + idx + '" title="与平台字幕差异 ' +
      pct.toFixed(1) + '%（点击展开）" aria-label="平台字幕差异"></button>';
  }

  function diarChips(c) {
    if (!usableDiar.length) return '';
    const off = Number(c.offset) || 0;
    const dur = Number(c.duration) || 0;
    const end = off + dur;
    const raw = usableDiar
      .filter((s) => Number(s.end) > off + 0.01 && Number(s.start) < end - 0.01)
      .map((s) => ({
        speaker: s.speaker,
        start: Math.max(off, Number(s.start) || 0),
        end: Math.min(end, Number(s.end) || 0),
      }))
      .filter((s) => s.end - s.start >= 0.05)
      .sort((a, b) => a.start - b.start || b.end - a.end);
    if (!raw.length) return '';
    // 1) 同一说话人的相邻小节（间隔 <1.2s 的段间静音）合并成一条；2) 丢掉 <2.5s 的碎片
    const segs = [];
    raw.forEach((s) => {
      const last = segs[segs.length - 1];
      if (last && last.speaker === s.speaker && s.start - last.end < 1.2) { last.end = Math.max(last.end, s.end); return; }
      if (last && s.start <= last.end) { last.end = Math.max(last.end, s.end); return; }
      segs.push({ speaker: s.speaker, start: s.start, end: s.end });
    });
    const kept = segs.filter((s) => s.end - s.start >= 2.5);
    const show = kept.length ? kept : segs;
    if (!show.length) return '';
    if (show.length === 1 && show[0].end - show[0].start >= dur * 0.9) {
      return '<div class="ch-diar"><span class="cd-lbl">发言人小节</span>' +
        '<span class="seg-chip" style="--spk:' + spkColor(show[0].speaker) + '">' +
        esc(speakerLabel(show[0].speaker)) + '<span class="mono">全程</span></span></div>';
    }
    const head = show.slice(0, 8).map((s) => {
      const col = spkColor(s.speaker);
      return '<button class="seg-chip" data-sseg="' + s.start + '|' + s.end + '" style="--spk:' + col + '">' +
        '<span class="mono">' + fmtSec(s.start) + '</span>' + esc(speakerLabel(s.speaker)) + '</button>';
    }).join('');
    const more = show.length > 8 ? '<span class="seg-more dim xs-note">+' + (show.length - 8) + '</span>' : '';
    return '<div class="ch-diar"><span class="cd-lbl">发言人小节</span>' + head + more + '</div>';
  }

  /* —— 句子层：chunk 卡片里逐句渲染（句级时间 + 说话人） —— */
  function rebuildSents() {
    sentByChunk.clear();
    sents.forEach((s) => {
      const k = Number(s.chunk);
      if (!sentByChunk.has(k)) sentByChunk.set(k, []);
      sentByChunk.get(k).push(s);
    });
    const set = new Set();
    sents.forEach((s) => { const l = spkLabel(s.speaker); if (l) set.add(l); });
    chunks.forEach((c) => {
      const l = spkLabel(c.speaker); if (l) set.add(l);
    });
    allSpeakers = [...set].sort((a, b) => {
      const na = Number((String(a).match(/\d+/) || [0])[0]);
      const nb = Number((String(b).match(/\d+/) || [0])[0]);
      return na - nb;
    });
  }

  function sentHTML(s) {
    const spk = spkLabel(s.speaker);
    const amb = !!s.ambiguous || !spk;
    const col = spk ? spkColor(spk) : '#f59e0b';
    const title = s.candidates && s.candidates.length > 1
      ? ' title="' + esc('说话人不确定：' + s.candidates.map((c) => speakerLabel(c.speaker) + ' ' + Math.round((c.share || 0) * 100) + '%').join(' / ')) + '"'
      : '';
    return '<div class="sent-row' + (amb ? ' amb' : '') + '" data-si="' + s.i + '" data-ss="' + s.start + '|' + s.end + '">' +
      '<button class="spk-chip sm" data-si="' + s.i + '" style="--spk:' + col + '"' + title + '>' +
        esc(spk ? speakerLabel(spk) : (s.candidates && s.candidates[0] ? speakerLabel(s.candidates[0].speaker) + '?' : '?')) + '</button>' +
      (s.overlap ? '<span class="sent-tag" title="句内跨越两个紧邻的不同说话人，可能是插话/抢话">抢话</span>' : '') +
      '<span class="sent-txt" contenteditable="true" spellcheck="false" data-si="' + s.i + '"' +
        ' data-orig="' + esc(s.text || '') + '">' + esc(s.text || '') + '</span>' +
      '<span class="sent-ts mono">' + fmtSec(s.start) + '</span>' +
    '</div>';
  }

  function rerenderChunk(idx) {
    const c = byIdx.get(Number(idx));
    const el = $('.chunk[data-idx="' + idx + '"]', list);
    if (!c || !el) return;
    const fresh = document.createElement('div');
    fresh.innerHTML = chunkHTML(c);
    const newEl = fresh.firstElementChild;
    if (!newEl) return;
    newEl.classList.toggle('current', Number(idx) === selIdx);
    el.replaceWith(newEl);
  }

  async function patchSentence(i, body) {
    const d = await api('/api/tasks/' + qid + '/sentences/' + i, { method: 'PATCH', body: body });
    const hit = sents.find((s) => Number(s.i) === Number(i));
    if (hit && d && d.sentence) Object.assign(hit, d.sentence);
    rebuildSents();
  }

  async function saveSentence(el) {
    const i = Number(el.dataset.si);
    const hit = sents.find((s) => Number(s.i) === i);
    if (!hit) return;
    const text = String(el.innerText || '').replace(/\u00a0/g, ' ').replace(/\n+$/, '');
    const orig = String(hit.text || '');
    if (text === orig.replace(/\n+$/, '')) return;
    try {
      await patchSentence(i, { text: text });
      hit.text = text;
      const box = el.closest('.chunk');
      if (box) { box.classList.add('saved'); setTimeout(() => box.classList.remove('saved'), 1200); }
    } catch (e) {
      toast('句子 #' + i + ' 保存失败：' + e.message, 'err', 7000);
    }
  }

  function openSpeakerPicker(chip) {
    const i = Number(chip.dataset.si);
    const cur = spkLabel((sents.find((s) => Number(s.i) === i) || {}).speaker);
    const opts = allSpeakers.length ? allSpeakers.slice() : ['说话人1', '说话人2'];
    for (let n = 1; n <= 6; n += 1) { const l = '说话人' + n; if (opts.indexOf(l) < 0) opts.push(l); }
    const sel = document.createElement('select');
    sel.className = 'sel tiny-sel spk-pick';
    sel.innerHTML = '<option value="">?</option>' + opts.map((o) =>
      '<option value="' + esc(o) + '"' + (o === cur ? ' selected' : '') + '>' + esc(o) + '</option>').join('');
    chip.replaceWith(sel);
    sel.focus();
    let closed = false;
    const finish = async (commit) => {
      if (closed) return;
      closed = true;
      const val = sel.value;
      const box = sel.closest('.chunk');
      if (commit && val !== cur) {
        try {
          await patchSentence(i, { speaker: val });
        } catch (e) { toast('说话人保存失败：' + e.message, 'err', 6000); }
      }
      const idx = box ? Number(box.dataset.idx) : Number((sents.find((s) => Number(s.i) === i) || {}).chunk);
      rerenderChunk(idx);
    };
    sel.addEventListener('change', () => finish(true));
    sel.addEventListener('blur', () => finish(false));
    sel.addEventListener('keydown', (ev) => { if (ev.key === 'Escape') { ev.preventDefault(); finish(false); } });
  }

  function chunkHTML(c) {
    const off = Number(c.offset) || 0;
    const dur = Number(c.duration) || 0;
    const idx = Number(c.idx);
    const ss = sentByChunk.get(idx) || [];
    const spks = new Set(ss.map((x) => x.speaker || '?'));
    const multi = ss.length > 0 && spks.size > 1;
    const spk = ss.length
      ? (spks.size === 1 ? [...spks][0] : '')
      : (c.speaker || firstSpeakerIn(usableDiar, off, off + dur));
    const st = c.state || 'pending';
    const text = c.text != null ? c.text : (c.text_preview || '');
    const conf = c.confidence != null ? '<span class="ch-conf mono" title="置信度">' + Number(c.confidence).toFixed(2) + '</span>' : '';
    return '<article class="panel chunk ch-' + esc(st) + '" data-idx="' + idx + '" data-off="' + off + '" data-dur="' + dur + '">' +
      '<div class="ch-hd">' +
        '<button class="ch-play" data-play="' + idx + '" title="播放本段">' + RV_ICONS.play + '</button>' +
        '<span class="ch-ts mono" title="offset ' + off.toFixed(2) + 's">' + fmtSec(off) + '</span>' +
        (spk && spk !== '?' ? '<span class="spk-chip" style="--spk:' + spkColor(spk) + '">' + esc(speakerLabel(spk)) + '</span>' : '') +
        (multi ? '<span class="spk-multi dim">多说话人</span>' : '') +
        '<span class="pill pill-' + chunkTone(st) + ' tiny-pill">' + esc(CHUNK_STATE[st] || st) + '</span>' +
        (c.engine ? '<span class="ch-eng mono" title="' + esc((c.model || c.engine)) + '">' + esc(c.engine) + '</span>' : '') +
        (c.attempts > 1 ? '<span class="ch-att mono" title="重试次数">×' + c.attempts + '</span>' : '') +
        conf +
        '<span class="ch-grow"></span>' +
        '<span class="ch-save mono" hidden>已保存</span>' +
        diffDot(c, idx) +
        '<button class="btn xs ghost ch-retry" data-retry="' + idx + '" title="重新排队本段">↻ 重跑</button>' +
      '</div>' +
      (ss.length
        ? '<div class="ch-sents">' + ss.map(sentHTML).join('') + '</div>'
        : '<div class="ch-text" contenteditable="true" spellcheck="false" data-idx="' + idx + '" data-orig="' + esc(text) + '">' +
          (text ? esc(text).replace(/\n/g, '<br>') : '') + '</div>' + diarChips(c)) +
      (c.error ? '<div class="ch-err">' + esc(c.error) + '</div>' : '') +
      '<div class="ch-diff" hidden></div>' +
      '</article>';
  }

  function rvMoreHTML() {
    const rest = chunks.length - renderTo;
    if (rest <= 0) return '';
    return '<div class="rv-more" id="rvMore"><button class="btn tiny ghost" id="rvMoreBtn">加载更多（还有 ' + rest + ' 段）</button></div>';
  }

  function appendBatch(n) {
    if (renderTo >= chunks.length) return;
    const end = Math.min(chunks.length, renderTo + (n || RENDER_BATCH));
    const html = chunks.slice(renderTo, end).map(chunkHTML).join('');
    const m = $('#rvMore');
    if (m) m.insertAdjacentHTML('beforebegin', html); else list.insertAdjacentHTML('beforeend', html);
    renderTo = end;
    const box = $('#rvMore');
    if (box) {
      if (renderTo >= chunks.length) box.remove();
      else { const b = $('#rvMoreBtn'); if (b) b.textContent = '加载更多（还有 ' + (chunks.length - renderTo) + ' 段）'; }
    }
  }

  function rebuildDiffs() {
    diffs.clear();
    chunks.forEach((c) => {
      const dd = diffsFor(c);
      if (dd) diffs.set(Number(c.idx), dd);
    });
  }

  function renderAll() {
    byIdx.clear();
    chunks.forEach((c) => byIdx.set(Number(c.idx), c));
    rebuildDiffs();
    if (!chunks.length) {
      list.innerHTML = '<div class="panel empty"><div class="empty-t">没有可校对的段落</div>' +
        '<div class="empty-d">任务可能仍在切片，或录制的音频无人声。</div>' +
        '<button class="btn tiny" id="rvReload">重新加载</button></div>';
      const rb = $('#rvReload');
      if (rb) rb.addEventListener('click', () => loadReviewChunks(true));
    } else {
      renderTo = Math.min(chunks.length, RENDER_BATCH);
      list.innerHTML = chunks.slice(0, renderTo).map(chunkHTML).join('') + rvMoreHTML();
    }
    paintHeader();
    paintAccept();
    updateRangeLabel();
    loadPolish();
  }

  function paintHeader() {
    if (!task) return;
    const s = taskPhase(task);
    const p = progressOf(task);
    headMain.innerHTML =
      '<div class="rv-head-top">' +
        '<span class="badge">' + esc(task.platform || '未知平台') + '</span>' +
        '<span class="pill pill-' + s[1] + '">' + esc(s[0]) + '</span>' +
        '<span class="dim mono">#' + esc(task.id) + '</span>' +
        '<span class="ch-grow"></span>' +
        '<a class="btn tiny" href="/api/tasks/' + qid + '/export?fmt=md" download>MD</a>' +
        '<a class="btn tiny" href="/api/tasks/' + qid + '/export?fmt=json" download>JSON</a>' +
        '<a class="btn tiny" href="/api/tasks/' + qid + '/export?fmt=srt" download>SRT</a>' +
        '<a class="btn tiny" href="/api/tasks/' + qid + '/export?fmt=polish" download>润色</a>' +
      '</div>' +
      '<h1 class="rv-title" title="' + esc(task.url || '') + '">' + esc(task.title || task.url || task.id) + '</h1>' +
      '<div class="rv-meta">' +
        '<span>' + esc(task.uploader || '—') + '</span>' +
        '<span class="mono">' + fmtDur(task.duration) + '</span>' +
        '<span>' + esc(langLabel(task.lang)) + (task.lang_conf != null ? ' <em class="mono">' + Number(task.lang_conf).toFixed(2) + '</em>' : '') + '</span>' +
        '<span>说话人 <b class="dim">' + esc(diarLabel(task.diar_state)) + '</b></span>' +
        '<span class="mono">' + (Number(task.n_done) || 0) + '/' + (Number(task.n_chunks) || 0) + ' 段</span>' +
        '<span class="prog thin"><span class="prog-track"><span class="prog-fill fill-' + s[1] + '" style="width:' + p.toFixed(1) + '%"></span></span></span>' +
        (task.error ? '<span class="rv-err" title="' + esc(task.error) + '">' + esc(task.error) + '</span>' : '') +
      '</div>';
  }

  function openSpeakerMerge() {
    if (!task || !qid) return;
    const opts = allSpeakers.filter((x) => x && x !== '?');
    if (opts.length < 2) { toast('至少要有两个说话人身份才能合并', 'err'); return; }
    const box = document.createElement('div');
    box.className = 'spk-merge';
    const sel = (id) => '<select class="sel" id="' + id + '">' +
      opts.map((o) => '<option value="' + esc(o) + '">' + esc(o) + '</option>').join('') + '</select>';
    box.innerHTML = '<div class="spk-merge-box"><div class="panel-hd"><span class="panel-title">合并说话人身份</span></div>' +
      '<div class="spk-merge-body"><label>把 ' + sel('smFrom') + '</label>' +
      '<label>并入 ' + sel('smTo') + '</label>' +
      '<div class="hint">合并后视为同一人：句子、正文、SRT 与波形色带都会按新身份重排编号。</div></div>' +
      '<div class="spk-merge-ft"><button class="btn ghost" id="smCancel">取消</button>' +
      '<button class="btn primary" id="smOk">合并</button></div></div>';
    document.body.appendChild(box);
    const from = $('#smFrom', box);
    const to = $('#smTo', box);
    if (to.selectedIndex === 0) to.selectedIndex = 1;
    const close = () => box.remove();
    $('#smCancel', box).addEventListener('click', close);
    box.addEventListener('click', (e) => { if (e.target === box) close(); });
    $('#smOk', box).addEventListener('click', async () => {
      if (from.value === to.value) { toast('不能并入自己', 'err'); return; }
      const okBtn = $('#smOk', box);
      okBtn.disabled = true;
      okBtn.textContent = '合并中…';
      try {
        await api('/api/tasks/' + qid + '/speakers/merge', { method: 'POST', body: { from: from.value, to: to.value } });
        close();
        toast('已把 ' + from.value + ' 并入 ' + to.value, 'ok');
        await loadReviewChunks();
        paintAccept();
        try {
          wf = await api('/api/tasks/' + qid + '/waveform?points=1200');
          resizeCanvas();
          drawWave();
        } catch (e) { /* 波形刷新失败不影响合并结果 */ }
      } catch (e) {
        okBtn.disabled = false;
        okBtn.textContent = '合并';
        toast('合并失败：' + e.message, 'err', 7000);
      }
    });
  }

  function paintAccept() {
    if (!task) return;
    const s = taskPhase(task);
    const done = Number(task.n_done) || 0;
    const total = Number(task.n_chunks) || 0;
    accept.innerHTML = '<div class="panel-hd"><span class="panel-title">验收</span></div>' +
      '<div class="acc-rows">' +
        '<div><span>状态</span><b><span class="pill pill-' + s[1] + '">' + esc(s[0]) + '</span></b></div>' +
        '<div><span>段落</span><b class="mono">' + done + ' / ' + total + (task.n_failed ? ' · ' + task.n_failed + ' 失败' : '') + '</b></div>' +
        '<div><span>语言</span><b>' + esc(langLabel(task.lang)) + '</b></div>' +
        '<div><span>说话人</span><b>' + esc(diarLabel(task.diar_state)) +
          (allSpeakers.length > 1 ? ' <button class="btn tiny ghost" id="rvSpkMerge">合并身份</button>' : '') + '</b></div>' +
      '</div>' +
      (task.review_done
        ? '<button class="btn" disabled>已验收归档</button><div class="hint">媒体文件已删除，文稿保留。</div>'
        : '<button class="btn primary" id="rvAcceptBtn">验收完成（删除媒体）</button>' +
          '<div class="hint">验收后整段音频与 chunk 音频删除，任务归档，不可恢复。</div>');
    const btn = $('#rvAcceptBtn');
    if (btn) btn.addEventListener('click', acceptTask);
    const mbtn = $('#rvSpkMerge');
    if (mbtn) mbtn.addEventListener('click', openSpeakerMerge);
  }

  function updateRangeLabel() {
    if (selIdx < 0 || !bound) { rangeEl.textContent = '未选择段落'; return; }
    rangeEl.innerHTML = '<span class="mono">#' + selIdx + '</span> ' + fmtSec(bound.start) + ' – ' + fmtSec(bound.end) +
      (loop ? ' · <b class="ok">循环</b>' : '');
  }

  function setSelection(idx, opts) {
    const o = opts || {};
    const c = byIdx.get(Number(idx));
    if (!c) return;
    const off = Number(c.offset) || 0;
    selIdx = Number(idx);
    bound = { start: off, end: off + (Number(c.duration) || 0) };
    $$('.seg-chip.on', list).forEach((el) => el.classList.remove('on'));
    $$('.chunk', list).forEach((el) => el.classList.toggle('current', Number(el.dataset.idx) === selIdx));
    if (!o.noSeek && audio.readyState >= 1) {
      audio.currentTime = off;
    }
    updateRangeLabel();
    const cur = $('.chunk.current', list);
    if (cur && o.scroll !== false) cur.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
    drawWave();
  }

  function selChunk() { return byIdx.get(selIdx) || null; }

  function playPause() {
    if (!chunks.length) return;
    if (selIdx < 0) {
      const t = audio.currentTime || 0;
      const c = chunks.find((x) => (Number(x.offset) || 0) <= t && t < (Number(x.offset) || 0) + (Number(x.duration) || 0));
      setSelection(c ? c.idx : chunks[0].idx);
    }
    if (audio.paused) {
      if (!bound || audio.currentTime < bound.start || audio.currentTime >= bound.end - 0.02) {
        audio.currentTime = bound ? bound.start : 0;
      }
      const pr = audio.play();
      if (pr && pr.catch) pr.catch((e) => toast('播放失败：' + e.message, 'err'));
    } else {
      audio.pause();
    }
  }

  function step(dir) {
    if (!chunks.length) return;
    let next = selIdx < 0 ? 0 : selIdx + dir;
    next = clamp(next, 0, chunks.length - 1);
    const wasPlaying = !audio.paused;
    setSelection(chunks[next].idx);
    if (wasPlaying) {
      const pr = audio.play();
      if (pr && pr.catch) pr.catch(() => { /* ignore */ });
    }
  }

  function playSegment(start, end, chipEl) {
    if (!isFinite(start) || !isFinite(end) || end <= start) return;
    const c = chunks.find((x) => (Number(x.offset) || 0) <= start && start < (Number(x.offset) || 0) + (Number(x.duration) || 0));
    if (c) {
      selIdx = Number(c.idx);
      $$('.chunk', list).forEach((el) => el.classList.toggle('current', Number(el.dataset.idx) === selIdx));
      const cur = $('.chunk.current', list);
      if (cur) cur.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
    }
    bound = { start: start, end: end };
    $$('.seg-chip.on', list).forEach((el) => el.classList.remove('on'));
    if (chipEl) chipEl.classList.add('on');
    audio.currentTime = start;
    updateRangeLabel();
    drawWave();
    const pr = audio.play();
    if (pr && pr.catch) pr.catch((e) => toast('播放失败：' + e.message, 'err'));
  }

  function paintPlayIcon() {
    const b = $('#rvPlay');
    if (b) b.innerHTML = audio.paused ? RV_ICONS.play : RV_ICONS.pause;
  }

  /* —— 波形 —— */
  function resizeCanvas() {
    if (!canvas) return;
    const w = canvas.clientWidth || canvas.parentElement.clientWidth || 320;
    const h = 90;  // 74 波形 + 16 说话人色带
    const dpr = window.devicePixelRatio || 1;
    canvas.width = Math.max(1, Math.round(w * dpr));
    canvas.height = Math.round(h * dpr);
    canvas.style.height = h + 'px';
    const ctx = canvas.getContext('2d');
    if (ctx) ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    drawWave();
  }

  function speakerAt(t) {
    for (let i = 0; i < usableDiar.length; i++) {
      const s = usableDiar[i];
      if (t >= Number(s.start) && t < Number(s.end)) return s.speaker;
    }
    return '';
  }

  function drawWave() {
    if (!canvas) return;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    const W = canvas.clientWidth || canvas.parentElement.clientWidth || 320;
    const H = 90;
    const WAVE_H = 74;  // 波形区；下面 16px 是说话人色带
    ctx.clearRect(0, 0, W, H);
    const total = (wf && Number(wf.duration)) || Number(task && task.duration) || 0;
    const mid = WAVE_H / 2 - 3;
    ctx.fillStyle = '#0f1420';
    ctx.fillRect(0, 0, W, H);
    if (!wf || !Array.isArray(wf.peaks) || !wf.peaks.length || !total) {
      ctx.fillStyle = '#7c8ba1';
      ctx.font = '12px system-ui, sans-serif';
      ctx.textAlign = 'center';
      ctx.fillText(wf === null ? '波形加载中…' : '无波形数据（媒体可能已删除）', W / 2, H / 2 + 4);
      return;
    }
    if (selIdx >= 0 && bound) {
      const x1 = (bound.start / total) * W, x2 = (bound.end / total) * W;
      ctx.fillStyle = 'rgba(125,211,252,0.08)';
      ctx.fillRect(x1, 0, Math.max(1, x2 - x1), H);
    }
    const n = wf.peaks.length;
    /* 按画布像素列降采样取包络：上千个采样点直接连会竖成一排尖刺，看着像柱状图 */
    const cols = Math.max(8, Math.min(Math.round(W), n));
    const amp = new Float64Array(cols);
    for (let i = 0; i < n; i++) {
      const p = wf.peaks[i];
      const v = Array.isArray(p)
        ? Math.max(Math.abs(Number(p[0]) || 0), Math.abs(Number(p[1]) || 0))
        : Math.abs(Number(p) || 0);
      const ci = Math.min(cols - 1, Math.floor((i / n) * cols));
      if (v > amp[ci]) amp[ci] = v;
    }
    /* 3 点平滑两遍：削掉相邻列之间的锯齿，画出来是连贯的线而不是一排竖条 */
    for (let pass = 0; pass < 2; pass++) {
      let prev = amp[0];
      for (let i = 0; i < cols; i++) {
        const cur = amp[i];
        const nxt = amp[Math.min(cols - 1, i + 1)];
        amp[i] = prev * 0.25 + cur * 0.5 + nxt * 0.25;
        prev = cur;
      }
    }
    let peakAll = 0;
    for (let i = 0; i < cols; i++) if (amp[i] > peakAll) peakAll = amp[i];
    const norm = peakAll > 0 ? 1 / peakAll : 1;
    const top = mid - 1;
    const xOf = (i) => ((i + 0.5) / cols) * W;
    /* 静音门限 2%：没声音的地方压回中线，所以平时看到的就是一条线 */
    const yUp = (v) => {
      const a = Math.pow(Math.min(1, v * norm), 0.75);
      return a < 0.02 ? mid : mid - a * top;
    };
    /* 上下包络合成一条闭合路径：填充只留淡淡一层，主视觉是那条线 */
    ctx.beginPath();
    for (let i = 0; i < cols; i++) {
      const y = yUp(amp[i]);
      if (i === 0) ctx.moveTo(xOf(i), y); else ctx.lineTo(xOf(i), y);
    }
    for (let i = cols - 1; i >= 0; i--) {
      ctx.lineTo(xOf(i), mid + (mid - yUp(amp[i])));
    }
    ctx.closePath();
    /* 只描边、不填充：填充会把整段音频抹成一条色带，看着更像柱状图 */
    ctx.strokeStyle = 'rgba(125,211,252,0.95)';
    ctx.lineWidth = 1.2;
    ctx.lineJoin = 'round';
    ctx.stroke();
    ctx.fillStyle = 'rgba(125,211,252,0.55)';
    ctx.fillRect(0, mid, W, 1);
    if (hoverRange) {
      const hx1 = (hoverRange.start / total) * W;
      const hx2 = (hoverRange.end / total) * W;
      ctx.fillStyle = 'rgba(125,211,252,0.18)';
      ctx.fillRect(hx1, 0, Math.max(1, hx2 - hx1), H);
      ctx.strokeStyle = 'rgba(125,211,252,0.6)';
      ctx.lineWidth = 1;
      ctx.strokeRect(hx1 + 0.5, 0.5, Math.max(1, hx2 - hx1 - 1), H - 1);
    }
    if (Array.isArray(wf.chunks)) {
      ctx.strokeStyle = 'rgba(201,212,229,0.22)';
      ctx.lineWidth = 1;
      wf.chunks.forEach((c) => {
        const x = (Number(c.start) / total) * W;
        ctx.beginPath();
        ctx.moveTo(Math.round(x) + 0.5, 0);
        ctx.lineTo(Math.round(x) + 0.5, WAVE_H);
        ctx.stroke();
      });
    }
    /* 说话人色带：波形下方独立一条，色块 + 够宽时写名字，一眼看出谁在说 */
    const laneTop = WAVE_H;
    const laneH = H - WAVE_H;
    ctx.fillStyle = '#0b1020';
    ctx.fillRect(0, laneTop, W, laneH);
    const lanes = (Array.isArray(wf.spk_segs) && wf.spk_segs.length) ? wf.spk_segs
      : (Array.isArray(wf.speakers) && wf.speakers.length && typeof wf.speakers[0] === 'object' ? wf.speakers : null);
    if (lanes) {
      ctx.font = '10px system-ui, sans-serif';
      ctx.textBaseline = 'middle';
      lanes.forEach((s) => {
        const x1 = (Number(s.start) / total) * W;
        const x2 = (Number(s.end) / total) * W;
        const w = Math.max(1, x2 - x1 - 1);
        ctx.fillStyle = spkColor(s.speaker);
        ctx.fillRect(x1, laneTop + 2, w, laneH - 4);
        if (w > 30) {
          const label = speakerLabel(s.speaker);
          ctx.fillStyle = 'rgba(9,15,25,0.85)';
          ctx.save();
          ctx.beginPath();
          ctx.rect(x1 + 2, laneTop + 2, w - 3, laneH - 4);
          ctx.clip();
          ctx.fillText(label, x1 + 5, laneTop + laneH / 2);
          ctx.restore();
        }
      });
    } else {
      ctx.fillStyle = 'rgba(124,139,161,0.7)';
      ctx.font = '10px system-ui, sans-serif';
      ctx.textAlign = 'left';
      ctx.textBaseline = 'middle';
      ctx.fillText('暂无说话人数据', 6, laneTop + laneH / 2);
    }
    if (Array.isArray(wf.chunks) && selIdx >= 0) {
      const c = wf.chunks.find((x) => Number(x.idx) === selIdx);
      if (c) {
        ctx.strokeStyle = '#7dd3fc';
        ctx.lineWidth = 1.5;
        ctx.strokeRect((c.start / total) * W + 0.5, 1, Math.max(1, ((c.end - c.start) / total) * W), WAVE_H - 2);
      }
    }
    const cur = clamp(Number(audio.currentTime) || 0, 0, total);
    const px = (cur / total) * W;
    ctx.fillStyle = '#e6f6ff';
    ctx.fillRect(px, 0, 2, H);
    ctx.fillStyle = 'rgba(230,246,255,0.25)';
    ctx.fillRect(px - 2, 0, 6, H);
  }

  /* —— 音频 —— */
  audio.addEventListener('loadedmetadata', () => {
    if (task && !task.duration) task.duration = audio.duration;
    const tot = $('#rvTotal');
    if (tot) tot.textContent = fmtClock(Math.max(Number(wf && wf.duration) || 0, audio.duration || 0));
    drawWave();
  });
  audio.addEventListener('play', () => paintPlayIcon());
  audio.addEventListener('pause', () => paintPlayIcon());
  audio.addEventListener('error', () => {
    const hint = $('#rvWaveHint');
    if (hint) { hint.hidden = false; hint.textContent = '音频加载失败（媒体可能已删除或尚未转码完成）'; }
    toast('音频加载失败：媒体不存在或任务仍在处理', 'err', 5000);
  });
  audio.addEventListener('timeupdate', () => {
    const cur = $('#rvCur');
    if (cur) cur.textContent = fmtClock(audio.currentTime || 0);
    if (!bound) { drawWave(); return; }
    if (audio.currentTime >= bound.end - 0.03) {
      if (loop) {
        audio.currentTime = bound.start;
        const pr = audio.play();
        if (pr && pr.catch) pr.catch(() => { /* ignore */ });
      } else {
        audio.pause();
        audio.currentTime = bound.start;
      }
    }
    drawWave();
  });
  audio.addEventListener('seeked', drawWave);
  audio.addEventListener('ratechange', () => { const r = $('#rvRate'); if (r) r.value = String(audio.playbackRate); });

  canvas.addEventListener('click', (ev) => {
    const total = (wf && Number(wf.duration)) || Number(task && task.duration) || 0;
    if (!total) return;
    const rect = canvas.getBoundingClientRect();
    const x = clamp(ev.clientX - rect.left, 0, rect.width);
    const t = (x / rect.width) * total;
    const c = (wf && Array.isArray(wf.chunks) ? wf.chunks : []).find((k) => t >= k.start && t < k.end) ||
      chunks.find((k) => t >= (Number(k.offset) || 0) && t < (Number(k.offset) || 0) + (Number(k.duration) || 0));
    if (c) {
      const idx = Number(c.idx);
      if (idx !== selIdx) {
        selIdx = idx;
        const cc = byIdx.get(idx);
        bound = cc ? { start: Number(cc.offset) || 0, end: (Number(cc.offset) || 0) + (Number(cc.duration) || 0) } : { start: Number(c.start) || 0, end: Number(c.end) || 0 };
        $$('.chunk', list).forEach((el) => el.classList.toggle('current', Number(el.dataset.idx) === idx));
        const cel = $('.chunk.current', list);
        if (cel) cel.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
        updateRangeLabel();
      }
    }
    audio.currentTime = clamp(t, 0, total);
    drawWave();
  });

  /* —— 交互 —— */
  $('#rvPlay').addEventListener('click', playPause);
  $('#rvPrev').addEventListener('click', () => step(-1));
  $('#rvNext').addEventListener('click', () => step(1));
  $('#rvLoop').addEventListener('click', () => {
    loop = !loop;
    $('#rvLoop').classList.toggle('active', loop);
    updateRangeLabel();
  });
  $('#rvRate').addEventListener('change', () => {
    const v = Number($('#rvRate').value) || 1;
    audio.playbackRate = v;
  });

  function showDiff(idx, panel) {
    const dd = diffs.get(idx);
    if (!dd) { panel.hidden = true; return; }
    if (panel.dataset.built === '1') { panel.hidden = !panel.hidden; return; }
    panel.dataset.built = '1';
    panel.innerHTML =
      '<div class="diff-hd">差异 <b class="mono">' + (dd.d.ratio * 100).toFixed(1) + '%</b>' +
        '<span class="hint">去标点、忽略空白与全半角后逐词比较：英文按词、中文按字；分母 = 两侧词数之和</span></div>' +
      '<div class="diff-row"><span class="diff-lbl">ASR</span><div class="diff-text">' + tokHTML(dd.d.del) + '</div></div>' +
      '<div class="diff-row"><span class="diff-lbl">平台字幕</span><div class="diff-text">' + tokHTML(dd.d.ins) + '</div></div>';
    panel.hidden = false;
  }

  list.addEventListener('click', (ev) => {
    const retryBtn = ev.target.closest('[data-retry]');
    if (retryBtn) {
      retryChunk(Number(retryBtn.dataset.retry), retryBtn);
      return;
    }
    const dot = ev.target.closest('[data-diff]');
    if (dot) {
      const idx = Number(dot.dataset.diff);
      const chunkEl = dot.closest('.chunk');
      const panel = chunkEl && chunkEl.querySelector('.ch-diff');
      if (panel) showDiff(idx, panel);
      return;
    }
    const playBtn = ev.target.closest('[data-play]');
    if (playBtn) {
      const idx = Number(playBtn.dataset.play);
      const same = selIdx === idx;
      const wasPaused = audio.paused;
      setSelection(idx, { noSeek: same });
      if (same && !wasPaused) { audio.pause(); return; }
      if (bound && (audio.currentTime < bound.start || audio.currentTime >= bound.end - 0.02)) audio.currentTime = bound.start;
      const pr = audio.play();
      if (pr && pr.catch) pr.catch((e) => toast('播放失败：' + e.message, 'err'));
      return;
    }
    const schip = ev.target.closest('.spk-chip[data-si]');
    if (schip) { ev.preventDefault(); openSpeakerPicker(schip); return; }
    const srow = ev.target.closest('.sent-row');
    if (srow) {
      if (ev.target.closest('.sent-txt')) return; // 编辑文本时不跳播
      const bits = String(srow.dataset.ss || '').split('|');
      playSegment(Number(bits[0]), Number(bits[1]), srow);
      return;
    }
    const seg = ev.target.closest('[data-sseg]');
    if (seg) {
      const bits = seg.dataset.sseg.split('|');
      playSegment(Number(bits[0]), Number(bits[1]), seg);
      return;
    }
    const chunkEl = ev.target.closest('.chunk');
    if (chunkEl && !ev.target.closest('.ch-text, .ch-diff, button') && Number(chunkEl.dataset.idx) !== selIdx) {
      setSelection(Number(chunkEl.dataset.idx));
    }
  });

  list.addEventListener('mouseover', (ev) => {
    const seg = ev.target.closest('[data-sseg], .sent-row');
    if (!seg) return;
    const bits = String(seg.dataset.sseg || seg.dataset.ss || '').split('|');
    const a = Number(bits[0]);
    const b = Number(bits[1]);
    if (!isFinite(a) || !isFinite(b) || b <= a) return;
    hoverRange = { start: a, end: b };
    drawWave();
  });

  list.addEventListener('mouseout', (ev) => {
    const seg = ev.target.closest('[data-sseg], .sent-row');
    if (!seg) return;
    hoverRange = null;
    drawWave();
  });

  list.addEventListener('focusout', (ev) => {
    const stx = ev.target.closest('.sent-txt');
    if (stx) { saveSentence(stx); return; }
    const el = ev.target.closest('.ch-text');
    if (el) saveChunk(el);
  });

  list.addEventListener('paste', (ev) => {
    const el = ev.target.closest('.ch-text, .sent-txt');
    if (!el) return;
    ev.preventDefault();
    const text = (ev.clipboardData || window.clipboardData).getData('text/plain') || '';
    let ok = false;
    try { ok = document.execCommand('insertText', false, text); } catch (e) { ok = false; }
    if (!ok) {
      const sel = window.getSelection();
      if (sel && sel.rangeCount) {
        const rng = sel.getRangeAt(0);
        rng.deleteContents();
        rng.insertNode(document.createTextNode(text));
        rng.collapse(false);
      }
    }
  });

  list.addEventListener('keydown', (ev) => {
    const el = ev.target.closest('.ch-text, .sent-txt');
    if (!el) return;
    if (ev.key === 'Escape') { el.blur(); ev.preventDefault(); }
    if (ev.key === 'Enter' && (ev.ctrlKey || ev.metaKey)) { el.blur(); ev.preventDefault(); }
  });

  async function saveChunk(el) {
    if (!task) return;
    const idx = Number(el.dataset.idx);
    const c = byIdx.get(idx);
    if (!c) return;
    const text = String(el.innerText || '').replace(/\u00a0/g, ' ').replace(/\n+$/, '');
    const orig = String(c.text != null ? c.text : (c.text_preview || ''));
    if (text === orig.replace(/\n+$/, '')) return;
    const box = el.closest('.chunk');
    saving++;
    if (box) box.classList.add('saving');
    try {
      await api('/api/tasks/' + qid + '/chunks/' + idx, { method: 'PATCH', body: { text: text } });
      c.text = text;
      if (box) {
        box.classList.add('saved');
        const tag = box.querySelector('.ch-save');
        if (tag) { tag.hidden = false; setTimeout(() => { tag.hidden = true; box.classList.remove('saved'); }, 1600); }
      }
      const dd = diffsFor(c);
      if (dd) diffs.set(idx, dd); else diffs.delete(idx);
      const oldDot = box && box.querySelector('.diff-dot');
      if (oldDot) oldDot.outerHTML = diffDot(c, idx);
      const cur = chunkHTML(c);
      const fresh = document.createElement('div');
      fresh.innerHTML = cur;
      const newEl = fresh.firstElementChild;
      if (box && box.parentNode && !box.contains(document.activeElement)) {
        if (newEl) {
          newEl.classList.toggle('current', idx === selIdx);
          box.replaceWith(newEl);
        }
      }
    } catch (e) {
      toast('段落 #' + idx + ' 保存失败：' + e.message, 'err', 7000);
      if (box) {
        box.classList.add('unsaved');
        setTimeout(() => box.classList.remove('unsaved'), 3000);
      }
    } finally {
      saving--;
      if (box) box.classList.remove('saving');
    }
  }

  async function acceptTask() {
    if (!task) return;
    const ok = await confirmModal({
      title: '验收完成',
      body: '确认「' + (task.title || task.id) + '」已校对完成？验收后删除整段与 chunk 音频，任务归档，不可恢复。',
      confirmText: '确认验收'
    });
    if (!ok) return;
    try {
      await api('/api/tasks/' + qid + '/review', { method: 'POST', body: {} });
      toast('已验收并归档', 'ok');
      task.review_done = true;
      task.status = 'archived';
      paintHeader();
      paintAccept();
      audio.pause();
    } catch (e) {
      toast('验收失败：' + e.message, 'err', 7000);
    }
  }

  async function loadReviewChunks(showSkeleton) {
    if (showSkeleton && list) {
      list.innerHTML = '<div class="panel chunk"><div class="sk" style="width:30%"></div>' +
        '<div class="sk" style="width:92%;margin-top:10px"></div></div>';
    }
    try {
      const [d, dsen] = await Promise.all([
        api('/api/tasks/' + qid + '/chunks?full=1'),
        api('/api/tasks/' + qid + '/sentences?rebuild=1').catch(() => ({ sentences: null }))
      ]);
      if (gen !== viewGen) return;
      chunks = Array.isArray(d.chunks) ? d.chunks : [];
      if (dsen && Array.isArray(dsen.sentences)) { sents = dsen.sentences; rebuildSents(); }
      renderAll();
      if (wf) resizeCanvas();
    } catch (e) {
      if (gen !== viewGen) return;
      if (list) list.innerHTML = '<div class="panel empty"><div class="empty-t">段落加载失败</div>' +
        '<div class="empty-d">' + esc(e.message) + '</div>' +
        '<button class="btn tiny" id="rvReload">重试</button></div>';
      const rb = $('#rvReload');
      if (rb) rb.addEventListener('click', () => loadReviewChunks(true));
      toast('段落加载失败：' + e.message, 'err', 7000);
    }
  }

  async function refreshChunks() {
    if (saving > 0) { chunksTimer = setTimeout(refreshChunks, 1500); return; }
    try {
      const d = await api('/api/tasks/' + qid + '/chunks?full=1');
      if (gen !== viewGen || saving > 0) return;
      const fresh = Array.isArray(d.chunks) ? d.chunks : [];
      const active = document.activeElement;
      const editing = active && active.closest && active.closest('.ch-text');
      if (editing) { chunksTimer = setTimeout(refreshChunks, 1500); return; }
      if (!chunks.length) { chunks = fresh; renderAll(); return; }
      // 仅补丁式更新：文本变化且未聚焦、状态变化
      const added = [];
      fresh.forEach((fc) => {
        const idx = Number(fc.idx);
        const old = byIdx.get(idx);
        const el = $('.chunk[data-idx="' + idx + '"]', list);
        if (!old) { chunks.push(fc); added.push(fc); return; }
        Object.assign(old, fc);
        if (!el) return;
        const textEl = el.querySelector('.ch-text');
        const newText = fc.text != null ? fc.text : (fc.text_preview || '');
        if (textEl && textEl !== active && !el.classList.contains('saving') && textEl.dataset.orig !== newText) {
          textEl.dataset.orig = newText;
          textEl.innerHTML = newText ? esc(newText).replace(/\n/g, '<br>') : '';
        }
        const pill = el.querySelector('.ch-hd .pill');
        if (pill) {
          const st = fc.state || 'pending';
          pill.className = 'pill pill-' + chunkTone(st) + ' tiny-pill';
          pill.textContent = CHUNK_STATE[st] || st;
          el.className = 'panel chunk ch-' + st + (Number(idx) === selIdx ? ' current' : '');
        }
        const dd = diffsFor(fc);
        if (dd) diffs.set(idx, dd); else diffs.delete(idx);
        const dot = el.querySelector('.diff-dot');
        if (dot) dot.outerHTML = diffDot(fc, idx);
      });
      chunks.sort((a, b) => Number(a.idx) - Number(b.idx));
      byIdx.clear();
      chunks.forEach((c) => byIdx.set(Number(c.idx), c));
      /* 新段落此前只进数组不进 DOM，界面上永远看不到：这里按 idx 插到正确位置 */
      if (added.length) {
        added.sort((a, b) => Number(a.idx) - Number(b.idx));
        if (added.some((fc) => chunks.indexOf(fc) >= renderTo)) { renderAll(); drawWave(); return; }
        const moreBox = $('#rvMore');
        added.forEach((fc) => {
          const idx = Number(fc.idx);
          if ($('.chunk[data-idx="' + idx + '"]', list)) return;
          const holder = document.createElement('div');
          holder.innerHTML = chunkHTML(fc);
          const node = holder.firstElementChild;
          if (!node) return;
          node.classList.toggle('current', idx === selIdx);
          const next = $$('.chunk[data-idx]', list).find((e) => Number(e.dataset.idx) > idx);
          if (next) list.insertBefore(node, next);
          else if (moreBox && moreBox.parentNode === list) list.insertBefore(node, moreBox);
          else list.appendChild(node);
        });
        renderTo += added.length;
        if (moreBox && moreBox.parentNode === list) {
          const rest = chunks.length - renderTo;
          if (rest <= 0) moreBox.remove();
          else { const mb = $('#rvMoreBtn'); if (mb) mb.textContent = '加载更多（还有 ' + rest + ' 段）'; }
        }
      }
      drawWave();
    } catch (e) { /* 静默：下个 tick 再试 */ }
  }

  async function boot() {
    try {
      const meta = await api('/api/tasks/' + qid);
      if (gen !== viewGen) return;
      task = meta.task || null;
      if (!task) throw new Error('任务不存在');
      paintHeader();
      paintAccept();
      const [dch, ddi, dwf, dsen] = await Promise.all([
        api('/api/tasks/' + qid + '/chunks?full=1').catch((e) => ({ __err: e })),
        api('/api/tasks/' + qid + '/diar').catch(() => ({ segments: [] })),
        api('/api/tasks/' + qid + '/waveform?points=1200').catch(() => null),
        api('/api/tasks/' + qid + '/sentences').catch(() => ({ sentences: [] }))
      ]);
      if (gen !== viewGen) return;
      if (dch && Array.isArray(dch.chunks)) chunks = dch.chunks;
      else if (dch && dch.__err) toast('段落加载失败：' + dch.__err.message, 'err', 6000);
      usableDiar = (ddi && Array.isArray(ddi.segments)) ? ddi.segments : [];
      sents = (dsen && Array.isArray(dsen.sentences)) ? dsen.sentences : [];
      rebuildSents();
      wf = dwf;
      if (wf && wf.duration) task.duration = task.duration || wf.duration;
      const tot = $('#rvTotal');
      if (tot) tot.textContent = fmtClock(Number(task.duration) || 0);
      renderAll();
      if (chunks.length) {
        const want = r && r.query ? Number(r.query.get('c')) : NaN;
        setSelection(byIdx.has(want) ? want : Number(chunks[0].idx), { noSeek: true, scroll: false });
      }
      resizeCanvas();
      window.addEventListener('resize', resizeCanvas);
      ro = ('ResizeObserver' in window) ? new ResizeObserver(() => resizeCanvas()) : null;
      if (ro && canvas.parentElement) ro.observe(canvas.parentElement);
    } catch (e) {
      if (gen !== viewGen) return;
      list.innerHTML = '<div class="panel empty"><div class="empty-t">任务加载失败</div>' +
        '<div class="empty-d">' + esc(e.message) + '</div><a class="btn tiny" href="#/">返回任务台</a></div>';
      head.innerHTML = '<div class="empty"><div class="empty-t">无法打开任务</div><div class="empty-d">' + esc(e.message) + '</div></div>';
      accept.innerHTML = '';
      toast('任务加载失败：' + e.message, 'err', 7000);
    }
  }

  const onKey = (ev) => {
    const t = ev.target;
    if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
    if (ev.key === ' ' || ev.code === 'Space') { ev.preventDefault(); playPause(); return; }
    if (ev.key === 'ArrowLeft') { ev.preventDefault(); step(-1); return; }
    if (ev.key === 'ArrowRight') { ev.preventDefault(); step(1); return; }
  };
  document.addEventListener('keydown', onKey);

  const drawer = {
    onTick: (data, tickList) => {
      if (gen !== viewGen) return;
      const u = (tickList || []).find((x) => String(x.id) === String(id));
      if (!u) return;
      const had = task;
      task = Object.assign(task || {}, u);
      if (had) paintHeader();
      paintAccept();
      const sig = [u.status, u.n_done, u.n_failed, u.n_chunks].join('|');
      if (sig !== lastSig && chunks.length) {
        lastSig = sig;
        clearTimeout(chunksTimer);
        chunksTimer = setTimeout(refreshChunks, 1200);
      }
    },
    destroy: () => {
      audio.pause();
      clearTimeout(chunksTimer);
      document.removeEventListener('keydown', onKey);
      document.removeEventListener('keydown', onEsc);
      window.removeEventListener('resize', resizeCanvas);
      if (ro) { try { ro.disconnect(); } catch (e) { /* ignore */ } }
      const tip = $('#tip');
      if (tip) tip.hidden = true;
      closeMonitor();
      wrap.remove();
      document.body.classList.remove('rv-on');
    }
  };

  boot();
  return drawer;
}

/* =====================================================================
   Settings
   ===================================================================== */
function setBtnBusy(btn, busy, busyText) {
  if (!btn) return;
  if (busy) {
    if (!btn.dataset.label) btn.dataset.label = btn.textContent;
    btn.disabled = true;
    btn.textContent = busyText || '处理中…';
  } else {
    btn.disabled = false;
    if (btn.dataset.label) { btn.textContent = btn.dataset.label; delete btn.dataset.label; }
  }
}

function sField(label, inner, cls) {
  return '<label class="field ' + (cls || '') + '"><span>' + label + '</span>' + inner + '</label>';
}

function sNum(label, key, val, step, attrs) {
  return sField(label, '<input class="inp mono" type="number" data-f="' + key + '" value="' +
    esc(val == null ? '' : val) + '" step="' + (step || '1') + '" ' + (attrs || '') + '>');
}

// 抽屉里的数字字段用 data-e（与 okBtn 的 val() 读取器对齐），别用 sNum 的 data-f
function sNumE(label, key, val, step) {
  return sField(label, '<input class="inp mono" type="number" data-e="' + key + '" value="' +
    esc(val == null ? '' : val) + '" step="' + (step || '1') + '">');
}

function sCard(n, title, desc, body, save, note) {
  return '<section class="panel set-card" data-card="' + n + '">' +
    '<div class="sc-hd"><span class="sc-no mono">' + pad2(n) + '</span>' +
      '<div class="sc-tt"><div class="panel-title">' + title + '</div><div class="hint">' + desc + '</div></div>' +
      '<span class="ch-grow"></span>' +
      (save ? '<button class="btn primary tiny" data-save="' + n + '">保存</button>' : '') +
    '</div>' +
    '<div class="sc-body">' + body + '</div>' +
    (note ? '<div class="sc-note hint">' + note + '</div>' : '') +
  '</section>';
}

function viewSettings(root, r) {
  const gen = ++viewGen;
  root.innerHTML = '<section class="settings"><div class="set-head">' +
      '<div><div class="set-title">设置</div><div class="hint">修改按卡片保存，立即生效；运行时参数热调，无需重启</div></div>' +
      '<span class="ch-grow"></span><span class="hint mono" id="setTs"></span>' +
      '<button class="btn tiny ghost" id="setReload">重新加载</button></div>' +
    '<div id="setCards" class="set-cards"><div class="panel set-card"><div class="sk" style="width:30%"></div>' +
      '<div class="sk" style="width:70%;margin-top:12px"></div></div></div></section>';

  const host = $('#setCards');
  $('#setReload').addEventListener('click', () => load(false));
  let S = null;
  let providers = [];
  let plist = [];
  let asrKept = [];
  let settingsTouched = false;

  function detectedLine() {
    const d = S.detected || {};
    return '检测到 ' + (d.cores || '?') + ' 核 · ' + (d.mem_gb != null ? Number(d.mem_gb).toFixed(0) : '?') + ' GB 内存 · ' +
      (d.vram_mb != null ? mb(d.vram_mb) : '无 GPU');
  }

  function ckExpires(v) {
    const n = Number(v);
    if (!isFinite(n) || n <= 0) return '会话';
    const d = new Date(n * 1000);
    if (isNaN(d.getTime())) return '—';
    return d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate());
  }

  const CK_SITES = [
    { key: 'bilibili', label: 'Bilibili', doms: ['bilibili.com'] },
    { key: 'youtube', label: 'YouTube', doms: ['youtube.com', 'googlevideo.com', 'google.com'] }
  ];

  function ckSiteOf(domain) {
    const d = String(domain || '').toLowerCase().replace(/^\./, '');
    for (let i = 0; i < CK_SITES.length; i++) {
      const s = CK_SITES[i];
      for (let j = 0; j < s.doms.length; j++) {
        if (d === s.doms[j] || d.slice(-(s.doms[j].length + 1)) === '.' + s.doms[j]) return s;
      }
    }
    return null;
  }

  /* 站点级汇总：每个平台只留一条，不逐条列出 cookie */
  function ckSiteRow(site, list, ok) {
    let newest = 0;
    list.forEach((e) => { const n = Number(e.expires); if (isFinite(n) && n > newest) newest = n; });
    return '<div class="ck-site">' +
      '<b>' + esc(site.label) + '</b>' +
      '<span class="hint mono">' + list.length + ' 条' + (newest ? ' · 过期 ' + ckExpires(newest) : '') + '</span>' +
      '<span class="ch-grow"></span>' +
      (list.length ? (ok ? '<span class="ok">✓ 已登录</span>' : '<span class="dim">✗ 未登录</span>') : '<span class="dim">未导入</span>') +
      (list.length ? '<button class="btn xs ghost danger-text" data-cksite="' + site.key + '">清空本站</button>' : '') +
      '</div>';
  }

  function cookieCardBody() {
    const c = S.cookies || {};
    const sites = c.sites || {};
    const ents = Array.isArray(c.entries) ? c.entries : [];
    const count = c.count != null ? c.count : ents.length;
    const bOk = sites.bilibili === true;
    const yOk = sites.youtube === true;
    const groups = CK_SITES.map((s) => ({ site: s, list: ents.filter((e) => ckSiteOf(e.domain) === s) }));
    const others = ents.filter((e) => !ckSiteOf(e.domain));
    const table = '<div class="ck-sites">' +
      groups.map((g) => ckSiteRow(g.site, g.list, g.site.key === 'bilibili' ? bOk : yOk)).join('') +
      (others.length ? '<div class="ck-site"><b>其他站点</b><span class="hint mono">' + others.length +
        ' 条</span><span class="ch-grow"></span><span class="dim">未归类</span></div>' : '') +
      '</div>';
    return '<div class="set-row"><span class="hint">已存 <b class="mono">' + count + '</b> 条 · ' +
        'B 站 ' + (bOk ? '<span class="ok">✓ 已登录</span>' : '<span class="dim">✗ 未导入</span>') + ' · ' +
        'YouTube ' + (yOk ? '<span class="ok">✓ 已登录</span>' : '<span class="dim">✗ 未导入</span>') + '</span>' +
        '<span class="ch-grow"></span><span class="hint mono">' +
          (c.bytes != null ? c.bytes + ' B' : '') + (c.count != null ? ' · ' + c.count + ' 条' : '') + '</span></div>' +
      '<textarea class="ta mono" id="ckText" rows="4" spellcheck="false" placeholder="粘贴 DevTools Copy as cURL / Netscape cookies.txt / JSON / 裸 Cookie 头，自动识别格式"></textarea>' +
      '<div class="set-row ck-tools"><label class="field inline"><span>站点</span><select class="sel" id="ckSite">' +
          '<option value="bilibili">Bilibili</option><option value="youtube">YouTube</option></select></label>' +
        '<button class="btn primary tiny" id="ckImport">导入</button>' +
        '<button class="btn tiny ghost" id="ckVerify">校验</button>' +
        '<button class="btn tiny ghost danger-text" id="ckClear">清空全部</button></div>' +
      '<div class="ck-vout" id="ckVout">' +
        '<div class="ck-vrow"><span>Bilibili</span><b class="ck-val" id="ckValB">未校验</b></div>' +
        '<div class="ck-vrow"><span>YouTube</span><b class="ck-val" id="ckValY">未校验</b></div>' +
      '</div>' +
      '<div id="ckHost">' + table + '</div>';
  }

  const PROV_TPL = {
    ollama: { kind: 'llm', name: 'ollama-local', base_url: 'http://host.docker.internal:11434/v1', model: 'qwen3:8b', local: true, label: 'Ollama 本地' },
    openai: { kind: 'llm', name: 'openai', base_url: 'https://api.openai.com/v1', model: 'gpt-4o-mini', label: 'OpenAI 兼容' },
    anthropic: { kind: 'llm', name: 'anthropic', base_url: 'https://api.anthropic.com/v1', model: 'claude-sonnet-4-5', label: 'Anthropic' },
    gemini: { kind: 'llm', name: 'gemini', base_url: 'https://generativelanguage.googleapis.com/v1beta/openai', model: 'gemini-2.5-flash', label: 'Gemini' },
    deepseek: { kind: 'llm', name: 'deepseek', base_url: 'https://api.deepseek.com/v1', model: 'deepseek-chat', label: 'DeepSeek' },
    siliconflow_asr: { kind: 'asr', name: 'silicon flow ASR', base_url: 'https://api.siliconflow.cn/v1', label: 'SiliconFlow ASR' },
    asr: { kind: 'asr', name: 'ASR 供应商', base_url: '', label: 'ASR（OpenAI 兼容 /audio/transcriptions）' }
  };

  function provType(p) {
    if (/asr/i.test(String(p.kind || ''))) return { label: 'ASR 供应商', cls: 'orange' };
    const u = String(p.base_url || '').toLowerCase();
    if (p.local || /:11434(\/|$)/.test(u) || /ollama/.test(u)) return { label: 'Ollama 本地', cls: 'green' };
    if (/anthropic/.test(u)) return { label: 'Anthropic', cls: 'blue' };
    if (/generativelanguage|gemini/.test(u)) return { label: 'Gemini', cls: 'blue' };
    if (/deepseek/.test(u)) return { label: 'DeepSeek', cls: 'blue' };
    return { label: 'OpenAI 兼容', cls: 'gray' };
  }

  function provUsage(p) {
    const u = p.usage || {};
    const req = Number(u.requests) || 0;
    const tok = Number(u.tokens) || 0;
    return req + ' 次 / ' + tok + ' tok';
  }

  function provFootHTML() {
    let cloudR = 0, cloudT = 0, localR = 0, localT = 0;
    plist.forEach((p) => {
      const u = p.usage || {};
      const r = Number(u.requests) || 0;
      const t = Number(u.tokens) || 0;
      if (p.local) { localR += r; localT += t; } else { cloudR += r; cloudT += t; }
    });
    return '<div class="prov-foot mono">云端 ' + cloudR + ' 次 / ' + cloudT + ' tok · 本地 ' + localR + ' 次 / ' + localT + ' tok</div>';
  }

  function provModels(p) {
    const raw = Array.isArray(p.models) ? p.models : null;
    const list = raw && raw.length ? raw : (p.model ? [{ id: '', model: p.model, priority: Number(p.priority) || 100, enabled: true }] : []);
    return list.map((m) => {
      if (typeof m === 'string') return { id: '', model: m, priority: 100, enabled: true };
      return { id: (m && m.id) || '', model: (m && m.model) || '', priority: Number(m && m.priority) || 100, enabled: !(m && m.enabled === false) };
    });
  }

  function provActiveModels(p) {
    return provModels(p).filter((m) => m.enabled && m.model).sort((a, b) => a.priority - b.priority);
  }

  function provModelCell(p) {
    const ms = provModels(p);
    if (!ms.length) return '<span class="dim mono">未配置模型</span>';
    return '<div class="pm-cell">' + ms.map((m) =>
      '<span class="pill tiny-pill ' + (m.enabled ? 'blue' : 'gray') + '" title="优先级 ' + m.priority +
      (m.enabled ? '' : ' · 已停用') + '">' + esc(m.model || '未命名') + '</span>').join('') + '</div>';
  }

  function provTableHTML() {
    if (!plist.length) {
      return '<div class="empty small ck-empty"><div class="empty-t">还没有 LLM 通道</div>' +
        '<div class="empty-d">至少保留 1 个。本地 Ollama 或任意 OpenAI 兼容服务都行。</div></div>';
    }
    const rows = plist.map((p, i) => {
      const t = provType(p);
      const st = p.api_key_set
        ? '<span class="ok">已配置</span>'
        : '<span class="warn">未设置</span>';
      return '<tr class="prow" data-pi="' + i + '" title="点击编辑">' +
        '<td><span class="pill tiny-pill ' + t.cls + '">' + esc(t.label) + '</span></td>' +
        '<td class="td-title">' + esc(p.name || '未命名') +
          (p.id ? '<div class="hint mono">' + esc(String(p.id).slice(0, 12)) + '</div>' : '') + '</td>' +
        '<td>' + provModelCell(p) + '</td>' +
        '<td>' + st + (p.local ? ' <span class="pill tiny-pill green">本地</span>' : '') +
          (p.enabled === false ? ' <span class="pill tiny-pill gray">停用</span>' : '') + '</td>' +
        '<td class="mono nowrap">' + esc(provUsage(p)) + '</td>' +
        '<td class="nowrap"><button class="btn xs ghost" data-pup="' + i + '" title="上移">↑</button>' +
          '<button class="btn xs ghost" data-pdn="' + i + '" title="下移">↓</button>' +
          '<span class="mono"> ' + (p.priority != null ? p.priority : '—') + '</span></td>' +
        '<td class="r nowrap"><button class="btn xs ghost" data-padd="' + i + '" title="给该供应商加模型（无需重填 Key）">+ 模型</button>' +
          '<button class="btn xs ghost" data-ptest="' + i + '">测试</button>' +
          '<button class="btn xs ghost danger-text" data-pdel="' + i + '">删除</button></td>' +
      '</tr>';
    }).join('');
    return '<div class="table-wrap prov-wrap"><table class="grid-table prov-table">' +
      '<thead><tr><th>类型</th><th>名称</th><th>模型</th><th>状态</th><th>用量</th><th>优先级</th><th class="r"></th></tr></thead>' +
      '<tbody>' + rows + '</tbody></table>' + provFootHTML() + '</div>';
  }

  function renderProvTable() {
    const ph = $('#provHost');
    if (ph) ph.innerHTML = provTableHTML();
  }

  function nextPriority() {
    let mx = 0;
    plist.forEach((p) => { const n = Number(p.priority); if (isFinite(n) && n > mx) mx = n; });
    return mx + 10;
  }

  function addProvider(key) {
    const t = PROV_TPL[key];
    if (!t) return;
    plist.push({
      id: '', kind: t.kind || 'llm', name: t.name, base_url: t.base_url,
      models: [],
      local: !!t.local, api_key_set: false, rpm: 60, tpm: 90000, max_concurrency: 2,
      timeout_sec: 60, retries: 3, priority: nextPriority(), enabled: true, usage: {},
      _new: true
    });
    renderProvTable();
    openProvEditor(plist.length - 1);
  }

  async function delProvider(i) {
    const p = plist[i];
    if (!p) return;
    const ok = await confirmModal({
      title: '删除通道',
      body: '确认删除通道「' + (p.name || '未命名') + '」？删除后立即生效，无法撤销。',
      confirmText: '删除', danger: true
    });
    if (!ok) return;
    const backup = plist.slice();
    plist.splice(i, 1);
    renderProvTable();
    try {
      await api('/api/providers', { method: 'PUT', body: { providers: providerPayload() } });
      toast('已删除 ' + (p.name || '通道'), 'ok');
      load(true);
    } catch (e) {
      plist = backup;
      renderProvTable();
      toast('删除失败：' + e.message, 'err', 7000);
    }
  }

  async function moveProvider(i, dir) {
    const j = i + dir;
    if (j < 0 || j >= plist.length) return;
    const backup = plist.slice();
    const a = plist[i], b = plist[j];
    const pa = a.priority, pb = b.priority;
    a.priority = pb; b.priority = pa;
    plist[i] = b; plist[j] = a;
    renderProvTable();
    try {
      await api('/api/providers', { method: 'PUT', body: { providers: providerPayload() } });
      toast('已保存通道顺序', 'ok', 2600);
    } catch (e) {
      plist = backup;
      renderProvTable();
      toast('优先级保存失败：' + e.message, 'err', 7000);
    }
  }

  async function testProvider(i, btn) {
    const p = plist[i];
    if (!p) return;
    if (!p.id) { toast('请先保存该通道，再测试', 'warn'); return; }
    setBtnBusy(btn, true, '测试中…');
    try {
      const d = await api('/api/providers/' + encodeURIComponent(p.id) + '/test', { method: 'POST', body: {} });
      toast('测试成功' + (d && d.latency_ms != null ? '：' + d.latency_ms + ' ms' : '') +
        (d && d.detail ? ' · ' + d.detail : ''), 'ok', 6000);
    } catch (e) {
      toast('测试失败：' + e.message, 'err', 7000);
    } finally { setBtnBusy(btn, false); }
  }

  function openProvEditor(i) {
    const p = plist[i];
    if (!p) return;
    const savedModels = [];
    plist.forEach((pp) => provModels(pp).forEach((m) => {
      const v = String(m.model || '').trim();
      if (v && savedModels.indexOf(v) < 0) savedModels.push(v);
    }));
    Object.keys(PROV_TPL).forEach((k) => {
      const v = PROV_TPL[k].model;
      if (v && savedModels.indexOf(v) < 0) savedModels.push(v);
    });
    const wrap = document.createElement('div');
    wrap.className = 'pd-wrap';
    wrap.innerHTML =
      '<div class="pd-scrim" data-pd-close></div>' +
      '<div class="pd-panel" role="dialog" aria-label="编辑供应方">' +
        '<div class="pd-hd"><div class="ch-grow"><div class="panel-title">编辑供应方</div>' +
          '<div class="hint">' + esc(p.id || '新通道') + '</div></div>' +
          '<button class="btn tiny ghost" data-pd-close>关闭</button></div>' +
        '<div class="pd-body">' +
          sField('名称', '<input class="inp" data-e="name" value="' + esc(p.name || '') + '">') +
          sField('base_url', '<input class="inp mono" data-e="base_url" value="' + esc(p.base_url || '') + '" placeholder="https://api.openai.com/v1">') +
          sField('API Key', '<input class="inp mono" type="password" data-e="api_key" autocomplete="new-password" placeholder="' +
            (p.api_key_set ? '已设置 · 留空保留原值' : '留空保留原值') + '">') +
          '<div class="pm-block"><div class="pm-head"><span class="hint">模型（按优先级依次尝试；停用后跳过）</span>' +
            '<span class="ch-grow"></span>' +
            '<button class="btn tiny ghost" id="pdFetch">拉取模型</button>' +
            '<button class="btn tiny ghost" id="pdAdd">+ 添加模型</button></div>' +
            '<div class="pm-rows" id="pdModels"></div>' +
            '<span class="hint mono" id="pdMsg"></span></div>' +
          '<div class="set-grid pd-grid">' +
            sNumE('rpm', 'rpm', p.rpm, 1) +
            sNumE('tpm', 'tpm', p.tpm, 100) +
            sNumE('并发', 'max_concurrency', p.max_concurrency, 1) +
            sNumE('超时 s', 'timeout_sec', p.timeout_sec, 5) +
            sNumE('重试', 'retries', p.retries, 1) +
            sNumE('优先级', 'priority', p.priority, 5) +
          '</div>' +
          '<label class="check"><input type="checkbox" id="pdEnabled"' + (p.enabled !== false ? ' checked' : '') + '><span>启用该供应商</span></label>' +
        '</div>' +
        '<div class="pd-foot"><span class="ch-grow"></span>' +
          '<button class="btn tiny ghost" data-pd-close>取消</button>' +
          '<button class="btn primary tiny" id="pdOk">确定</button></div>' +
      '</div>';
    document.body.appendChild(wrap);
    const dl = document.createElement('datalist');
    dl.id = 'pmSavedModels';
    dl.innerHTML = savedModels.map((m) => '<option value="' + esc(m) + '"></option>').join('');
    wrap.appendChild(dl);

    const q = (sel) => wrap.querySelector(sel);
    const close = () => {
      document.removeEventListener('keydown', onEsc, true);
      wrap.remove();
      // 取消时丢弃「本次新加但没保存」的供应方，避免空行残留在列表里被顺手保存
      if (p._new && !p.id) {
        const k = plist.indexOf(p);
        if (k >= 0) { plist.splice(k, 1); renderProvTable(); }
      }
    };
    const onEsc = (ev) => { if (ev.key === 'Escape') { ev.stopPropagation(); close(); } };
    document.addEventListener('keydown', onEsc, true);
    wrap.addEventListener('click', (ev) => { if (ev.target.closest('[data-pd-close]')) close(); });

    let ms = provModels(p);
    const rowsHost = q('#pdModels');
    const priNext = () => {
      let mx = 0;
      ms.forEach((m) => { if (m.priority > mx) mx = m.priority; });
      return mx + 10;
    };

    function renderMs() {
      if (!rowsHost) return;
      if (!ms.length) {
        rowsHost.innerHTML = '<div class="hint">该供应方还没有模型：点「+ 添加模型」（可从已保存的模型里选），或「拉取模型」从服务端拉取。</div>';
        return;
      }
      rowsHost.innerHTML = ms.map((m, i) =>
        '<div class="pm-row" data-mi="' + i + '">' +
          '<label class="check pm-en" title="启用该模型"><input type="checkbox" data-pm="en"' + (m.enabled ? ' checked' : '') + '></label>' +
          '<input class="inp mono" data-pm="model" list="pmSavedModels" value="' + esc(m.model || '') + '" placeholder="模型名，可从已保存的里选">' +
          '<input class="inp mono pm-pri" type="number" min="1" step="5" data-pm="pri" value="' + m.priority + '" title="优先级（小的先用）">' +
          '<button class="btn xs ghost danger-text" data-pm="del" title="移除该模型">✕</button>' +
        '</div>').join('');
    }
    renderMs();

    if (rowsHost) {
      const sync = (ev) => {
        const t = ev.target;
        const key = t && t.dataset ? t.dataset.pm : '';
        const row = t && t.closest ? t.closest('.pm-row') : null;
        if (!key || !row) return;
        const m = ms[Number(row.dataset.mi)];
        if (!m) return;
        if (key === 'model') m.model = String(t.value).trim();
        else if (key === 'pri') m.priority = Number(t.value) || 100;
        else if (key === 'en') m.enabled = !!t.checked;
      };
      rowsHost.addEventListener('input', sync);
      rowsHost.addEventListener('change', sync);
      rowsHost.addEventListener('click', (ev) => {
        const b = ev.target.closest('[data-pm="del"]');
        if (!b) return;
        ms.splice(Number(b.closest('.pm-row').dataset.mi), 1);
        renderMs();
      });
    }

    const addBtn = q('#pdAdd');
    if (addBtn) {
      addBtn.addEventListener('click', () => {
        ms.push({ id: '', model: '', priority: priNext(), enabled: true });
        renderMs();
        const last = rowsHost && rowsHost.querySelector('.pm-row:last-child [data-pm="model"]');
        if (last) last.focus();
      });
    }

    const fetchBtn = q('#pdFetch');
    if (fetchBtn) {
      fetchBtn.addEventListener('click', async () => {
        const base = (q('[data-e="base_url"]') || {}).value || '';
        const keyVal = (q('[data-e="api_key"]') || {}).value || '';
        setBtnBusy(fetchBtn, true, '拉取中…');
        const msg = q('#pdMsg');
        try {
          const d = await api('/api/providers/models', { method: 'POST', body: { id: p.id || '', base_url: base.trim(), api_key: keyVal, kind: 'llm' } });
          const list = Array.isArray(d && d.models) ? d.models : [];
          if (!list.length) throw new Error((d && d.detail) || '未返回模型列表');
          const have = new Set(ms.map((m) => m.model));
          const rest = list.filter((m) => !have.has(String(m)));
          if (msg) msg.textContent = '已拉取 ' + list.length + ' 个模型' + (rest.length ? '，选一个加入' : '（已全部加入）');
          if (!rest.length) return;
          const sel = document.createElement('select');
          sel.className = 'sel tiny-sel pm-pick';
          sel.id = 'pdPick';
          sel.innerHTML = '<option value="">选择要加入的模型（' + rest.length + '）</option>' +
            rest.map((m) => '<option value="' + esc(m) + '">' + esc(m) + '</option>').join('');
          sel.addEventListener('change', () => {
            const v = sel.value;
            if (!v) return;
            ms.push({ id: '', model: v, priority: priNext(), enabled: true });
            renderMs();
            const opt = Array.from(sel.options).find((o) => o.value === v);
            if (opt) opt.remove();
            sel.value = '';
          });
          const prev = q('#pdPick');
          if (prev) prev.replaceWith(sel);
          else { const hd = q('.pm-head'); if (hd) hd.appendChild(sel); }
        } catch (e) {
          if (msg) msg.textContent = '拉取失败：' + e.message;
          toast('拉取模型失败：' + e.message, 'err', 7000);
        } finally { setBtnBusy(fetchBtn, false); }
      });
    }

    const okBtn = q('#pdOk');
    if (okBtn) {
      okBtn.addEventListener('click', () => {
        const val = (k) => { const el = q('[data-e="' + k + '"]'); return el ? String(el.value) : ''; };
        const name = val('name').trim();
        if (!name) { toast('名称不能为空', 'warn'); return; }
        const built = ms.map((m, i) => ({
          id: m.id || '',
          model: String(m.model || '').trim(),
          priority: Number(m.priority) || (100 + i * 10),
          enabled: !!m.enabled
        })).filter((m) => m.model);
        if (!built.length) { toast('至少添加一个模型', 'warn'); return; }
        p.name = name;
        p.base_url = val('base_url').trim();
        p.models = built;
        delete p.model;
        const key = val('api_key').trim();
        if (key) { p._api_key = key; p.api_key_set = true; }
        ['rpm', 'tpm', 'max_concurrency', 'timeout_sec', 'retries', 'priority'].forEach((k) => {
          const n = Number(val(k));
          p[k] = isFinite(n) ? n : 0;
        });
        const en = q('#pdEnabled');
        p.enabled = !!(en && en.checked);
        // 「确定」即落盘：以前只改本地 list，必须再点卡片「保存」，很容易丢配置
        setBtnBusy(okBtn, true, '保存中…');
        api('/api/providers', { method: 'PUT', body: { providers: providerPayload() } })
          .then(() => {
            p._new = false;
            toast('供应方与模型已保存', 'ok');
            close();
            renderProvTable();
            load(true);
          })
          .catch((e) => { toast('保存失败：' + e.message, 'err', 7000); setBtnBusy(okBtn, false); });
      });
    }
  }

  function render() {
    if (!host) return;
    const rt = S.runtime || {};
    const ch = S.chunk || {};
    const asr = S.asr || {};
    const models = asr.models || {};
    const llm = S.llm || {};
    const px = S.proxy || '';
    const auto = !!rt.auto;
    const engine = (asr.cpu_engine || 'whisper') === 'sensevoice' ? 'sensevoice' : 'whisper';
    host.innerHTML =
      sCard(1, '资源与调度', '各 worker 池数量、显存预留与队列水位',
        '<div class="set-row"><label class="check"><input type="checkbox" id="rtAuto"' + (auto ? ' checked' : '') + '>' +
          '<span>自动探测（按硬件推导各池大小，下方仅展示当前值）</span></label>' +
          '<span class="hint mono">' + esc(detectedLine()) + '</span></div>' +
        '<div class="set-grid" id="rtGrid">' +
          sNum('CPU worker（旧池）', 'cpu_workers', rt.cpu_workers, 1, auto ? 'disabled' : '') +
          sNum('CPU Whisper 池（whisper 兜底）', 'cpu_whisper_workers', rt.cpu_whisper_workers, 1, auto ? 'disabled' : '') +
          sNum('GPU worker', 'gpu_workers', rt.gpu_workers, 1, auto ? 'disabled' : '') +
          sNum('媒体 worker', 'media_workers', rt.media_workers, 1, auto ? 'disabled' : '') +
          sNum('说话人 worker', 'diar_workers', rt.diar_workers, 1, auto ? 'disabled' : '') +
          sNum('显存预留 MB', 'gpu_vram_reserve_mb', rt.gpu_vram_reserve_mb, 128, auto ? 'disabled' : '') +
          sNum('GPU 队列水位', 'gpu_queue_watermark', rt.gpu_queue_watermark, 1, auto ? 'disabled' : '') +
        '</div>', true, '热调：master 在下个 tick 增删 worker，无需重启。') +
      sCard(2, '切片', 'chunk 长度与 VAD 边界', '<div class="set-grid">' +
          sNum('最短 chunk (s)', 'min', ch.min, 0.5) + sNum('目标 chunk (s)', 'target', ch.target, 0.5) +
          sNum('最长 chunk (s)', 'max', ch.max, 0.5) + sNum('VAD 阈值', 'vad_threshold', ch.vad_threshold, 0.01) +
          sNum('最短静音 (s)', 'vad_min_silence', ch.vad_min_silence, 0.05) + sNum('最短语音 (s)', 'vad_min_speech', ch.vad_min_speech, 0.05) +
        '</div>', true, '对下一次切片任务生效。') +
      sCard(3, '识别引擎', 'GPU 模型与 CPU 兜底引擎', '<div class="set-grid asr-engines">' +
          sField('GPU 模型', '<select class="sel" id="asrModel">' +
            '<option value="turbo"' + (asr.gpu_model === 'turbo' ? ' selected' : '') + (models.turbo === false ? ' disabled' : '') + '>turbo（快速）</option>' +
            '<option value="large"' + (asr.gpu_model === 'large' ? ' selected' : '') + (models.large === false ? ' disabled' : '') + '>large（高精度）</option>' +
          '</select>') +
          sField('当前 CPU 模型', '<input class="inp mono" readonly value="' + esc(asr.cpu_model || '—') + '">') +
        '</div>' +
        '<div class="set-row" style="margin-top:12px"><span class="hint">CPU 引擎（GPU 排队时的兜底）</span></div>' +
        '<div class="ck-vout">' +
          '<label class="check" style="align-items:flex-start"><input type="radio" name="asrCpuEngine" value="whisper"' + (engine === 'whisper' ? ' checked' : '') + '>' +
            '<span><b>whisper</b>（默认 · 同族）<div class="hint">CPU 兜底 = 同一个 turbo 的 int8，RTF≈1.3，仅 GPU 排队时使用</div></span></label>' +
          '<label class="check" style="align-items:flex-start"><input type="radio" name="asrCpuEngine" value="sensevoice"' + (engine === 'sensevoice' ? ' checked' : '') + '>' +
            '<span><b>sensevoice</b>（中文加速 · 实验）<div class="hint">中文快 10 倍但英文弱、无时间戳</div></span></label>' +
        '</div>' +
        '<div class="hint warn" id="asrEngNote" hidden>切换 CPU 引擎会重启 CPU Whisper 池（当前任务不受影响，新任务生效）。</div>', true,
        '不可用模型已置灰；切换后会按需重启对应 worker 池。') +
      sCard(4, 'LLM / ASR 通道', '供应商 / 模型两级：Key 与限流在供应商上配，优先级在模型上配；Key 留空保留原值。ASR 供应商用于本地 ASR 失败时兜底（/v1/audio/transcriptions）',
        '<div class="set-row"><label class="check"><input type="checkbox" id="llmRemote"' + (llm.prefer_remote ? ' checked' : '') + '>' +
          '<span>优先使用远端供应商</span></label>' +
          '<span class="ch-grow"></span>' +
          '<span class="hint">Ollama ' + (llm.ollama_ok ? '<span class="dot ok"></span>可用' : '<span class="dot bad"></span>不可用') + '</span></div>' +
        '<div class="set-row" style="margin-top:6px"><span class="hint">Ollama 地址 <b class="mono">' + esc(llm.ollama_url || '—') + '</b>' +
          '（本机服务，同样是下面列表里的一个供应商，模型在行内配置）</span></div>' +
        '<div class="set-row" style="margin-top:14px">' +
          '<select class="sel xs" id="provTpl">' +
            '<option value="ollama">Ollama 本地</option>' +
            '<option value="openai">OpenAI 兼容</option>' +
            '<option value="anthropic">Anthropic</option>' +
            '<option value="gemini">Gemini</option>' +
            '<option value="deepseek">DeepSeek</option>' +
          '</select>' +
          '<button class="btn tiny ghost" id="provAdd">+ 添加供应方</button>' +
          '<span class="ch-grow"></span><span class="hint">点击表格行可编辑</span>' +
        '</div>' +
        '<div id="provHost">' + provTableHTML() + '</div>', true,
        '保存时整体提交 LLM 通道列表；列表不能为空。') +
      sCard(5, 'Cookie', '导入 B 站 / YouTube 登录态（yt-dlp 立即生效）', 
        cookieCardBody(), false,
        '校验会用已存 cookie 调 B 站 nav 接口，并试探 YouTube。') +
      sCard(6, '代理', '下载与远端请求使用的 HTTP 代理', '<div class="set-grid">' +
          sField('代理地址', '<input class="inp mono" id="pxInput" value="' + esc(px) + '" placeholder="http://127.0.0.1:7890">', 'wide') +
        '</div><div class="sc-actions"><button class="btn tiny ghost" id="pxTest">测试 B 站 / YouTube</button>' +
          '<span class="ch-grow"></span><span class="hint mono" id="pxResult"></span></div>', true,
        '代理测试同时请求 B 站与 YouTube，结果展示延迟。') +
      sCard(7, '数据', '只读信息', '<div class="set-grid stat-grid" id="dataGrid">' +
          '<div class="stat"><span>/data 占用</span><b class="mono">—</b></div>' +
          '<div class="stat"><span>磁盘可用</span><b class="mono" id="dtDisk">—</b></div>' +
          '<div class="stat"><span>已归档任务</span><b class="mono" id="dtArch">—</b></div>' +
          '<div class="stat wide"><span>导出目录</span><b class="mono">媒体完成后通过 API 导出</b></div>' +
        '</div>', false, '契约未提供 /data 占用与导出目录接口，仅展示可获取的信息。')
    ;
    bind();
  }

  function markEngineDirty() {
    const asr = S.asr || {};
    const gpu = ($('#asrModel') || {}).value || '';
    const el = document.querySelector('input[name="asrCpuEngine"]:checked');
    const eng = el ? el.value : 'whisper';
    const changed = (gpu && gpu !== (asr.gpu_model || gpu)) || eng !== (asr.cpu_engine || 'whisper');
    const note = $('#asrEngNote');
    if (note) note.hidden = !changed;
  }

  function bind() {
    const autoEl = $('#rtAuto');
    if (autoEl) {
      autoEl.addEventListener('change', () => {
        $$('#rtGrid input').forEach((el) => { el.disabled = autoEl.checked; });
      });
    }
    $$('[data-save]').forEach((b) => b.addEventListener('click', () => saveCard(Number(b.dataset.save), b)));

    const engSel = $('#asrModel');
    if (engSel) engSel.addEventListener('change', markEngineDirty);
    $$('input[name="asrCpuEngine"]').forEach((el) => el.addEventListener('change', markEngineDirty));

    const provHost = $('#provHost');
    if (provHost) {
      provHost.addEventListener('click', (ev) => {
        const del = ev.target.closest('[data-pdel]');
        if (del) { ev.stopPropagation(); delProvider(Number(del.dataset.pdel)); return; }
        const test = ev.target.closest('[data-ptest]');
        if (test) { ev.stopPropagation(); testProvider(Number(test.dataset.ptest), test); return; }
        const up = ev.target.closest('[data-pup]');
        if (up) { ev.stopPropagation(); moveProvider(Number(up.dataset.pup), -1); return; }
        const dn = ev.target.closest('[data-pdn]');
        if (dn) { ev.stopPropagation(); moveProvider(Number(dn.dataset.pdn), 1); return; }
        const addModel = ev.target.closest('[data-padd]');
        if (addModel) {
          ev.stopPropagation();
          openProvEditor(Number(addModel.dataset.padd));
          const blk = document.querySelector('#pdModels');
          if (blk) blk.scrollIntoView({ block: 'center' });
          return;
        }
        const row = ev.target.closest('tr.prow');
        if (row) { openProvEditor(Number(row.dataset.pi)); return; }
      });
    }
    const add = $('#provAdd');
    if (add) {
      add.addEventListener('click', () => {
        const sel = $('#provTpl');
        addProvider(sel ? sel.value : 'openai');
      });
    }

    const ckHost = $('#ckHost');
    if (ckHost) {
      ckHost.addEventListener('click', (ev) => {
        const siteBtn = ev.target.closest('[data-cksite]');
        if (siteBtn) { clearSiteCookies(siteBtn.dataset.cksite, siteBtn); return; }
        const b = ev.target.closest('[data-ckdel]');
        if (b) delCookie(b.dataset.domain, b.dataset.name, b);
      });
    }
    const ckImport = $('#ckImport');
    if (ckImport) ckImport.addEventListener('click', importCookies);
    const ckVerify = $('#ckVerify');
    if (ckVerify) ckVerify.addEventListener('click', verifyCookies);
    const ckClear = $('#ckClear');
    if (ckClear) ckClear.addEventListener('click', clearCookies);
    const pxTest = $('#pxTest');
    if (pxTest) pxTest.addEventListener('click', testProxy);
  }

  function providerPayload() {
    const list = [];
    plist.forEach((p, i) => {
      const o = {
        kind: p.kind || 'llm',
        name: p.name || ('通道 ' + (i + 1)),
        base_url: p.base_url || '',
        models: provModels(p).filter((m) => m.model),
        rpm: p.rpm, tpm: p.tpm, max_concurrency: p.max_concurrency,
        timeout_sec: p.timeout_sec, retries: p.retries, priority: p.priority,
        enabled: p.enabled !== false
      };
      if (p.id) o.id = p.id;
      if (p.local) o.local = true;
      if (p._api_key) o.api_key = p._api_key;
      if (!o.models || !o.models.length) o.enabled = false;
      list.push(o);
    });
    return list;
  }

  async function saveCard(n, btn) {
    if (n === 4 && !plist.filter((p) => (p.kind || 'llm') !== 'asr').length) {
      toast('至少保留 1 个 LLM 通道', 'err');
      return;
    }
    setBtnBusy(btn, true, '保存中…');
    try {
      if (n === 1) {
        const auto = !!($('#rtAuto') && $('#rtAuto').checked);
        const runtime = auto ? { auto: true } : { auto: false };
        if (!auto) {
          $$('#rtGrid input[data-f]').forEach((el) => {
            const v = Number(el.value);
            runtime[el.dataset.f] = isFinite(v) ? v : 0;
          });
        }
        const d = await api('/api/settings', { method: 'PUT', body: { runtime: runtime } });
        toast('资源与调度已保存' + (d && d.restart_workers && d.restart_workers.length ? '（重启：' + d.restart_workers.join('、') + '）' : ''), 'ok');
      } else if (n === 2) {
        const chunk = {};
        $$('[data-card="2"] input[data-f]').forEach((el) => {
          const v = Number(el.value);
          chunk[el.dataset.f] = isFinite(v) ? v : 0;
        });
        await api('/api/settings', { method: 'PUT', body: { chunk: chunk } });
        toast('切片参数已保存，下一次任务生效', 'ok');
      } else if (n === 3) {
        const gpuSel = $('#asrModel');
        const engEl = document.querySelector('input[name="asrCpuEngine"]:checked');
        const body = { gpu_model: gpuSel ? gpuSel.value : 'turbo' };
        if (engEl) body.cpu_engine = engEl.value;
        const d = await api('/api/settings', { method: 'PUT', body: { asr: body } });
        const restarted = d && d.restart_workers && d.restart_workers.length;
        toast('识别引擎已保存' + (restarted ? '，已重启 ' + d.restart_workers.join('、') : '') +
          (engEl && engEl.value === 'sensevoice' ? '（CPU 池切换为 SenseVoice）' : ''), 'ok', 6000);
      } else if (n === 4) {
        const payload = providerPayload();
        await api('/api/providers', { method: 'PUT', body: { providers: payload } });
        await api('/api/settings', {
          method: 'PUT',
          body: { llm: { prefer_remote: !!($('#llmRemote') && $('#llmRemote').checked) } }
        });
        toast('通道已保存', 'ok');
        await load(true);
      } else if (n === 6) {
        const proxy = ($('#pxInput') || {}).value || '';
        await api('/api/settings', { method: 'PUT', body: { proxy: proxy } });
        toast('代理已保存', 'ok');
        S.proxy = proxy;
      }
      settingsTouched = true;
      const ts = $('#setTs');
      if (ts) ts.textContent = '已保存 ' + fmtTime(Date.now());
    } catch (e) {
      toast('保存失败：' + e.message, 'err', 7000);
    } finally {
      setBtnBusy(btn, false);
    }
  }

  async function importCookies() {
    const ta = $('#ckText');
    const siteSel = $('#ckSite');
    const text = ta ? ta.value.trim() : '';
    if (!text) { toast('请先粘贴 Cookie 内容', 'warn'); return; }
    const site = siteSel ? siteSel.value : 'bilibili';
    const btn = $('#ckImport');
    setBtnBusy(btn, true, '导入中…');
    try {
      const d = await api('/api/cookies', { method: 'POST', body: { text: text, format: 'auto', site: site, mode: 'upsert' } });
      const bits = [];
      if (d.total != null) bits.push('共 ' + d.total + ' 条');
      if (d.added != null) bits.push('新增 ' + d.added);
      if (d.updated != null) bits.push('更新 ' + d.updated);
      if (d.format) bits.push('格式 ' + d.format);
      toast('Cookie 已导入' + (bits.length ? '：' + bits.join(' · ') : ''), 'ok', 6000);
      if (ta) ta.value = '';
      await load(true);
    } catch (e) {
      toast('Cookie 导入失败：' + e.message, 'err', 7000);
    } finally { setBtnBusy(btn, false); }
  }

  async function verifyCookies() {
    const btn = $('#ckVerify');
    setBtnBusy(btn, true, '校验中…');
    const bEl = $('#ckValB');
    const yEl = $('#ckValY');
    try {
      const d = await api('/api/cookies/verify', { method: 'POST', body: {} });
      const b = (d && d.bilibili) || {};
      const y = (d && d.youtube) || {};
      const bOk = b.ok === true;
      const yOk = y.ok === true;
      if (bEl) {
        bEl.className = 'ck-val ' + (bOk ? 'ok' : 'fail');
        bEl.textContent = bOk ? ('✓ ' + (b.user || '已登录')) : ('✗ ' + (b.message || '未登录'));
      }
      if (yEl) {
        yEl.className = 'ck-val ' + (yOk ? 'ok' : 'fail');
        yEl.textContent = yOk ? ('✓ ' + (y.message || '已登录')) : ('✗ ' + (y.message || '未导入'));
      }
      toast('B 站 ' + (bOk ? '✓' : '✗') + ' · YouTube ' + (yOk ? '✓' : '✗'), bOk ? 'ok' : 'warn', 7000);
    } catch (e) {
      if (bEl) { bEl.className = 'ck-val fail'; bEl.textContent = '✗ ' + e.message; }
      if (yEl) { yEl.className = 'ck-val fail'; yEl.textContent = '✗ 未校验'; }
      toast('Cookie 校验失败：' + e.message, 'err', 7000);
    } finally { setBtnBusy(btn, false); }
  }

  async function delCookie(domain, name, btn) {
    const ok = await confirmModal({ title: '删除 Cookie', body: '确认删除 ' + domain + ' / ' + name + ' ？', confirmText: '删除', danger: true });
    if (!ok) return;
    if (btn) setBtnBusy(btn, true, '…');
    try {
      await api('/api/cookies/' + encodeURIComponent(domain) + '/' + encodeURIComponent(name), { method: 'DELETE' });
      toast('已删除 ' + name, 'ok');
      await load(true);
    } catch (e) {
      toast('删除失败：' + e.message, 'err', 7000);
      if (btn) setBtnBusy(btn, false);
    }
  }

  async function clearCookies() {
    const ok = await confirmModal({ title: '清空 Cookie', body: '确认删除已保存的全部 Cookie？删除后需要重新导入登录态。', confirmText: '清空全部', danger: true });
    if (!ok) return;
    try {
      await api('/api/cookies', { method: 'DELETE' });
      toast('Cookie 已清空', 'ok');
      await load(true);
    } catch (e) {
      toast('清空失败：' + e.message, 'err');
    }
  }

  async function clearSiteCookies(site, btn) {
    const c = S.cookies || {};
    const ents = (Array.isArray(c.entries) ? c.entries : []).filter((e) => {
      const s = ckSiteOf(e.domain);
      return !!s && s.key === site;
    });
    if (!ents.length) return;
    const label = site === 'bilibili' ? 'Bilibili' : 'YouTube';
    const ok = await confirmModal({
      title: '清空 ' + label + ' Cookie',
      body: '确认删除 ' + label + ' 的 ' + ents.length + ' 条 Cookie？其他站点不受影响。',
      confirmText: '清空本站', danger: true
    });
    if (!ok) return;
    if (btn) setBtnBusy(btn, true, '…');
    let n = 0;
    for (const e of ents) {
      try {
        await api('/api/cookies/' + encodeURIComponent(e.domain || '') + '/' + encodeURIComponent(e.name || ''), { method: 'DELETE' });
        n++;
      } catch (err) { /* 单条失败继续，最后统一刷新 */ }
    }
    toast('已删除 ' + n + ' 条 ' + label + ' Cookie', n ? 'ok' : 'warn');
    await load(true);
  }

  async function testProxy() {
    const btn = $('#pxTest');
    const out = $('#pxResult');
    const proxy = ($('#pxInput') || {}).value || '';
    setBtnBusy(btn, true, '测试中…');
    try {
      const d = await api('/api/settings/test-proxy', { method: 'POST', body: { proxy: proxy } });
      // 后端同时给 {bilibili,youtube} 扁平对象和 tests[] 数组，两种都认
      const pick = (name) => {
        const flat = d[name] || {};
        const t = Array.isArray(d.tests) ? d.tests.find((x) => x && x.name === name) : null;
        return {
          ok: !!(flat.ok != null ? flat.ok : t && t.ok),
          ms: flat.ms != null ? flat.ms : t && t.ms,
          err: flat.error || (t && t.detail) || '',
        };
      };
      const b = pick('bilibili'), y = pick('youtube');
      if (!d.proxy) throw new Error('代理地址为空，请先填写并保存');
      const msg = 'B 站 ' + (b.ok ? '✓ ' + (b.ms != null ? b.ms + 'ms' : '') : '✗ ' + (b.err || '')) +
        ' · YouTube ' + (y.ok ? '✓ ' + (y.ms != null ? y.ms + 'ms' : '') : '✗ ' + (y.err || ''));
      if (out) out.textContent = msg;
      toast(msg, b.ok || y.ok ? 'ok' : 'err', 8000);
    } catch (e) {
      toast('代理测试失败：' + e.message, 'err', 7000);
    } finally { setBtnBusy(btn, false); }
  }

  async function fillDataCard() {
    const diskEl = $('#dtDisk');
    const archEl = $('#dtArch');
    try {
      const sys = state.system || await api('/api/system');
      if (sys && sys.disk) {
        const disk = sys.disk;
        if (diskEl) diskEl.textContent = (Number(disk.free_gb) || 0).toFixed(1) + ' / ' + (Number(disk.total_gb) || 0).toFixed(1) + ' GB';
      }
    } catch (e) { /* 忽略 */ }
    try {
      const tasks = await ensureTasks(true);
      if (archEl) archEl.textContent = String((tasks || []).filter((t) => t.status === 'archived').length);
    } catch (e) { /* 忽略 */ }
  }

  async function load(silent) {
    if (!silent) {
      host.innerHTML = '<div class="panel set-card"><div class="sk" style="width:30%"></div>' +
        '<div class="sk" style="width:70%;margin-top:12px"></div></div>';
    }
    try {
      const d = await api('/api/settings');
      if (gen !== viewGen) return;
      S = d || {};
      state.settings = S;
      providers = (Array.isArray(S.providers) ? S.providers : []).map((p) => Object.assign({}, p));
      plist = providers.slice();
      asrKept = [];
      render();
      const ts = $('#setTs');
      if (ts) ts.textContent = '数据时间 ' + fmtTime(Date.now());
      fillDataCard();
    } catch (e) {
      if (gen !== viewGen) return;
      host.innerHTML = '<div class="panel empty"><div class="empty-t">设置加载失败</div>' +
        '<div class="empty-d">' + esc(e.message) + '</div>' +
        '<button class="btn tiny" id="setRetry">重试</button></div>';
      const b = $('#setRetry');
      if (b) b.addEventListener('click', () => load(false));
      toast('设置加载失败：' + e.message, 'err', 7000);
    }
  }

  currentView.onTick = null;
  currentView.destroy = () => {};
  load(false);
}

/* =====================================================================
   Boot
   ===================================================================== */
function boot() {
  initNav();
  window.addEventListener('hashchange', route);
  document.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape') closeMonitor();
  });
  initSSE();
  if (!location.hash) history.replaceState(null, '', '#/');
  route();
}

boot();



