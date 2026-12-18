// ============================================
// Voyage — Tier 2 Activity / Automations
// ============================================
// Lightweight owner-scoped activity surface on top of routes/activity_routes.py:
//
//   GET  /api/activity/feed?limit=40&kind=all
//        → {items: [{kind: "task"|"job"|"notification", id, title, status,
//                    detail, timestamp}, ...]}  (newest first)
//   GET  /api/activity/summary
//        → {active_jobs, scheduled_tasks, enabled_tasks, recent_failures,
//           unread_notifications}
//   GET  /api/activity/tasks
//        → {tasks: [{id, name, task_type, schedule, cron, enabled, status,
//                    last_run_at, last_status, next_run}, ...]}
//   POST /api/activity/tasks/{task_id}/toggle
//        → {ok, id, enabled, status, next_run}
//
// A subtle "Activity" entry in the expanded Tools list (#lv-tool-activity-btn,
// after the Brain / All Library entries) plus an icon-rail button
// (#lv-rail-activity) open a modal with:
//
//   - A compact summary cards row (Active jobs, Enabled tasks, Recent
//     failures, Notifications).
//   - Two tabs: "Feed" (unified task runs / background jobs / notifications,
//     with All / Tasks / Jobs / Notifications filter chips) and "Automations"
//     (the caller's scheduled tasks with Enable / Disable toggles).
//   - Manual Refresh plus optional auto-refresh every 8s that runs ONLY
//     while the modal is open and stops immediately on close.
//
// Escape closes the modal. window.__lvOpenActivity is exposed for the command
// palette / keyboard shortcuts. All DOM is built with
// createElement/createElementNS/textContent — never innerHTML.

const STYLE_ID = 'lv-activity-style';
const OVERLAY_ID = 'lv-activity-overlay';
const RAIL_BTN_ID = 'lv-rail-activity';
const SIDEBAR_BTN_ID = 'lv-tool-activity-btn';
const SVG_NS = 'http://www.w3.org/2000/svg';
const AUTO_REFRESH_MS = 8000;
const FEED_LIMIT = 60;

const KIND_LABELS = { task: 'Task', job: 'Job', notification: 'Notif' };

let initialized = false;
let styleInjected = false;
let overlay = null;
let statusEl = null;
let isOpen = false;
let escapeHandler = null;
let lastFocused = null;

// View state
let activeTab = 'feed';         // 'feed' | 'automations'
let feedKind = 'all';           // 'all' | 'task' | 'job' | 'notification'
let summaryCache = null;
let feedCache = [];
let tasksCache = [];
let tabButtons = {};            // key → button element (active styling)
let panes = {};                 // key → pane element
let chipButtons = {};           // kind → chip button element
let autoTimer = null;           // interval handle (only alive while open)
let autoOn = true;              // auto-refresh preference
let busy = false;               // overlap guard for in-flight refreshes

// ── Small DOM / fetch helpers ──

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

function button(className, text) {
  const btn = el('button', className, text);
  btn.type = 'button';
  return btn;
}

function apiUrl(path) {
  return `${window.location.origin}${path}`;
}

/** fetch + JSON parse; throws Error(server "detail") on !ok. */
async function apiFetch(path, { method = 'GET', body = null } = {}) {
  const options = { method, headers: {} };
  if (body != null) {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  const res = await fetch(apiUrl(path), options);
  let data = null;
  try { data = await res.json(); } catch { /* empty/non-JSON body */ }
  if (!res.ok) {
    const detail = data && typeof data === 'object' ? data.detail : null;
    throw new Error(typeof detail === 'string' && detail ? detail : `Request failed (${res.status})`);
  }
  return data;
}

function setStatus(text, isError) {
  if (!statusEl) return;
  statusEl.textContent = text || '';
  statusEl.classList.toggle('lv-act-status-error', !!isError);
}

/** "HH:MM" today, otherwise "Mon D · HH:MM". Empty string on bad input. */
function formatStamp(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  const time = d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
  if (d.toDateString() === new Date().toDateString()) return time;
  return `${d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })} · ${time}`;
}

/** Visual tone for a status string: error-ish → red, in-flight → dim. */
function statusTone(status) {
  const s = String(status || '').toLowerCase();
  if (!s) return '';
  if (/error|fail|discarded/.test(s)) return 'lv-act-err';
  if (/running|pending|queued/.test(s)) return 'lv-act-dim';
  return '';
}

/** Run `fn`; retry a few times while its DOM anchor has not appeared yet. */
function withAnchorRetry(fn, tries = 6, delay = 300) {
  let left = tries;
  const attempt = () => {
    if (fn()) return;
    if (left-- > 0) setTimeout(attempt, delay);
  };
  attempt();
}

// ── Stylesheet (injected once) ──

function injectStyle() {
  if (styleInjected || document.getElementById(STYLE_ID)) {
    styleInjected = true;
    return;
  }
  const style = el('style');
  style.id = STYLE_ID;
  style.textContent = `
#${OVERLAY_ID} {
  position: fixed; inset: 0; z-index: 320;
  display: flex; align-items: center; justify-content: center;
  padding: 5vh 16px 16px;
  background: rgba(0, 0, 0, 0.55);
}
#${OVERLAY_ID}.hidden { display: none; }
.lv-act-modal {
  width: min(780px, 95vw); height: min(80vh, 660px);
  display: flex; flex-direction: column;
  background: var(--panel); color: var(--fg);
  border: 1px solid var(--border); border-radius: 14px;
  box-shadow: 0 18px 48px rgba(0, 0, 0, 0.45);
  overflow: hidden;
}
.lv-act-head {
  display: flex; align-items: center; gap: 8px;
  padding: 10px 16px; border-bottom: 1px solid var(--border);
}
.lv-act-title { font-weight: 600; letter-spacing: 0.01em; margin-right: auto; }
.lv-act-btn {
  padding: 5px 12px; font: inherit; font-size: 0.8rem;
  color: var(--fg); background: transparent;
  border: 1px solid var(--border); border-radius: 8px; cursor: pointer;
}
.lv-act-btn:hover { border-color: var(--fg); }
.lv-act-btn:disabled { opacity: 0.5; cursor: default; }
.lv-act-btn-ghost { border-color: transparent; opacity: 0.75; }
.lv-act-btn-off { opacity: 0.45; }
.lv-act-cards {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr));
  gap: 8px; padding: 10px 16px; border-bottom: 1px solid var(--border);
}
.lv-act-card {
  border: 1px solid var(--border); border-radius: 10px;
  padding: 8px 12px; background: var(--bg);
}
.lv-act-card-value { font-size: 1.15rem; font-weight: 600; line-height: 1.25; }
.lv-act-card-label {
  font-size: 0.68rem; opacity: 0.65; text-transform: uppercase;
  letter-spacing: 0.04em; margin-top: 2px;
}
.lv-act-card-bad .lv-act-card-value { color: var(--red); }
.lv-act-tabs { display: flex; gap: 4px; padding: 8px 16px 0; }
.lv-act-tab {
  padding: 6px 14px; font: inherit; font-size: 0.84rem;
  color: var(--fg); background: transparent;
  border: 1px solid transparent; border-bottom: none;
  border-radius: 8px 8px 0 0; cursor: pointer; opacity: 0.65;
}
.lv-act-tab:hover { opacity: 1; }
.lv-act-tab-active {
  opacity: 1; border-color: var(--border); background: var(--bg);
  margin-bottom: -1px; position: relative; z-index: 1;
}
.lv-act-body { flex: 1; min-height: 0; border-top: 1px solid var(--border); display: flex; }
.lv-act-pane { display: none; flex: 1; min-width: 0; flex-direction: column; }
.lv-act-pane-active { display: flex; }
.lv-act-chips { display: flex; flex-wrap: wrap; gap: 6px; padding: 10px 16px 0; }
.lv-act-chip {
  padding: 3px 12px; font: inherit; font-size: 0.76rem;
  color: var(--fg); background: transparent;
  border: 1px solid var(--border); border-radius: 999px; cursor: pointer;
  opacity: 0.7;
}
.lv-act-chip:hover { opacity: 1; }
.lv-act-chip-active { opacity: 1; border-color: var(--fg); }
.lv-act-feed { flex: 1; overflow-y: auto; padding: 8px 10px 12px; }
.lv-act-row {
  display: flex; gap: 10px; align-items: flex-start;
  padding: 8px 10px; border: 1px solid transparent; border-radius: 8px;
}
.lv-act-row:hover { border-color: var(--border); }
.lv-act-kind {
  flex-shrink: 0; margin-top: 1px;
  font-size: 0.62rem; font-weight: 600; letter-spacing: 0.05em;
  text-transform: uppercase; opacity: 0.8;
  padding: 2px 7px; border: 1px solid var(--border); border-radius: 999px;
}
.lv-act-main { flex: 1; min-width: 0; }
.lv-act-line1 { display: flex; gap: 8px; align-items: baseline; min-width: 0; }
.lv-act-item-title {
  font-size: 0.86rem; font-weight: 500; min-width: 0;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.lv-act-item-status { flex-shrink: 0; font-size: 0.7rem; opacity: 0.75; }
.lv-act-item-detail {
  font-size: 0.76rem; opacity: 0.7; margin-top: 2px;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
  overflow: hidden; overflow-wrap: anywhere;
}
.lv-act-time { flex-shrink: 0; font-size: 0.72rem; opacity: 0.6; margin-top: 2px; }
.lv-act-err { color: var(--red); opacity: 1; }
.lv-act-dim { opacity: 0.6; }
.lv-act-tasks { flex: 1; overflow-y: auto; padding: 10px 14px 14px; }
.lv-act-task-row {
  display: flex; align-items: center; gap: 10px;
  padding: 9px 12px; margin-bottom: 6px;
  border: 1px solid var(--border); border-radius: 10px; background: var(--bg);
}
.lv-act-task-row-off { opacity: 0.6; }
.lv-act-task-main { flex: 1; min-width: 0; }
.lv-act-task-name {
  font-size: 0.88rem; font-weight: 500;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.lv-act-task-meta { font-size: 0.73rem; opacity: 0.65; margin-top: 2px; overflow-wrap: anywhere; }
.lv-act-empty { padding: 22px 12px; text-align: center; opacity: 0.6; font-size: 0.85rem; }
.lv-act-status { min-height: 1.2em; padding: 6px 16px 10px; font-size: 0.8rem; opacity: 0.85; }
.lv-act-status-error { color: var(--red); opacity: 1; }
#${RAIL_BTN_ID}.lv-act-rail-dim { opacity: 0.7; }
`;
  document.head.appendChild(style);
  styleInjected = true;
}

// ── Activity icon (pulse line) ──

const ACTIVITY_PATHS = ['M22 12h-4l-3 9L9 3l-3 9H2'];

function makeActivityIcon(size = 16) {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('width', String(size));
  svg.setAttribute('height', String(size));
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '2');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  ACTIVITY_PATHS.forEach((d) => {
    const path = document.createElementNS(SVG_NS, 'path');
    path.setAttribute('d', d);
    svg.appendChild(path);
  });
  return svg;
}

// ── Rail button + Tools list entry ──

function addRailButton() {
  if (document.getElementById(RAIL_BTN_ID)) return;
  const btn = button('icon-rail-btn lv-act-rail-dim');
  btn.id = RAIL_BTN_ID;
  btn.title = 'Activity — jobs, tasks & notifications';
  btn.setAttribute('aria-label', 'Activity');
  btn.appendChild(makeActivityIcon());
  btn.addEventListener('click', () => openActivityModal());

  // Prefer sitting right after the Brain / Library / Projects entries.
  const rail = document.getElementById('icon-rail');
  const anchor = document.getElementById(RAIL_BTN_ID)
    || document.getElementById('lv-rail-brain')
    || document.getElementById('lv-rail-library')
    || document.getElementById('lv-rail-projects')
    || document.getElementById('rail-cookbook');
  if (anchor && anchor.parentNode === rail) {
    rail.insertBefore(btn, anchor.nextSibling);
    return;
  }
  if (rail) { rail.appendChild(btn); return; }
  // No rail on this page — the modal stays reachable via the window hook.
}

function addSidebarButton() {
  if (document.getElementById(SIDEBAR_BTN_ID)) return;
  // Insert next to the other Voyage tool entries when they exist.
  const brainBtn = document.getElementById('lv-tool-brain-btn');
  const libraryBtn = document.getElementById('lv-tool-library-btn');
  const projectsBtn = document.getElementById('lv-tool-projects-btn');
  const voyageAnchor = brainBtn || libraryBtn || projectsBtn;
  const anchor = voyageAnchor
    || document.getElementById('tool-archive-btn')
    || document.getElementById('tool-cookbook-btn')
    || document.getElementById('tool-compare-btn');
  if (!anchor || !anchor.parentNode) return;
  const item = el('div', 'list-item');
  item.id = SIDEBAR_BTN_ID;
  item.setAttribute('role', 'button');
  item.setAttribute('tabindex', '0');
  item.title = 'Activity — jobs, tasks & notifications';
  const icon = makeActivityIcon(14);
  icon.style.flexShrink = '0';
  icon.style.opacity = '0.5';
  item.appendChild(icon);
  item.appendChild(el('span', 'grow', 'Activity'));
  item.addEventListener('click', () => openActivityModal());
  item.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      openActivityModal();
    }
  });
  if (voyageAnchor) {
    anchor.parentNode.insertBefore(item, anchor.nextSibling);
  } else {
    anchor.parentNode.insertBefore(item, anchor);
  }
}

// ── Data loading ──

async function loadSummary() {
  const data = await apiFetch('/api/activity/summary');
  summaryCache = data && typeof data === 'object' ? data : {};
  renderSummary();
}

async function loadFeed() {
  const data = await apiFetch(`/api/activity/feed?limit=${FEED_LIMIT}&kind=${encodeURIComponent(feedKind)}`);
  feedCache = (data && data.items) || [];
  renderFeed();
}

async function loadTasks() {
  const data = await apiFetch('/api/activity/tasks');
  tasksCache = (data && data.tasks) || [];
  renderTasks();
}

/** Load summary plus whichever pane is currently visible. */
async function refreshActive() {
  if (busy) return;
  busy = true;
  try {
    await loadSummary();
    if (activeTab === 'feed') await loadFeed();
    else await loadTasks();
  } catch (err) {
    setStatus(err.message, true);
  } finally {
    busy = false;
  }
}

/** Manual refresh: everything, all three panes' worth of data. */
async function refreshAll() {
  if (busy) return;
  busy = true;
  setStatus('');
  try {
    const [summary, feed, tasks] = await Promise.all([
      apiFetch('/api/activity/summary'),
      apiFetch(`/api/activity/feed?limit=${FEED_LIMIT}&kind=${encodeURIComponent(feedKind)}`),
      apiFetch('/api/activity/tasks'),
    ]);
    summaryCache = summary && typeof summary === 'object' ? summary : {};
    feedCache = (feed && feed.items) || [];
    tasksCache = (tasks && tasks.tasks) || [];
    renderSummary();
    renderFeed();
    renderTasks();
  } catch (err) {
    setStatus(err.message, true);
  } finally {
    busy = false;
  }
}

// ── Auto-refresh (only while the modal is open) ──

function startAutoRefresh() {
  stopAutoRefresh();
  if (!autoOn || !isOpen) return;
  autoTimer = setInterval(() => {
    if (!isOpen) { stopAutoRefresh(); return; }  // belt & braces
    refreshActive();
  }, AUTO_REFRESH_MS);
}

function stopAutoRefresh() {
  if (autoTimer != null) {
    clearInterval(autoTimer);
    autoTimer = null;
  }
}

function renderAutoToggle(btn) {
  btn.setAttribute('aria-pressed', autoOn ? 'true' : 'false');
  btn.classList.toggle('lv-act-btn-off', !autoOn);
  btn.title = autoOn
    ? `Auto-refresh every ${AUTO_REFRESH_MS / 1000}s while open — click to turn off`
    : 'Auto-refresh off — click to turn on';
}

// ── Rendering ──

const SUMMARY_CARDS = [
  { key: 'active_jobs', label: 'Active jobs', bad: false },
  { key: 'enabled_tasks', label: 'Enabled tasks', bad: false },
  { key: 'recent_failures', label: 'Recent failures', bad: true },
  { key: 'unread_notifications', label: 'Notifications', bad: false },
];

function renderSummary() {
  const host = document.getElementById('lv-act-cards');
  if (!host) return;
  host.textContent = '';
  SUMMARY_CARDS.forEach(({ key, label, bad }) => {
    const raw = summaryCache ? summaryCache[key] : null;
    const value = typeof raw === 'number' ? raw : 0;
    const card = el('div', 'lv-act-card');
    if (bad && value > 0) card.classList.add('lv-act-card-bad');
    card.appendChild(el('div', 'lv-act-card-value', String(value)));
    card.appendChild(el('div', 'lv-act-card-label', label));
    host.appendChild(card);
  });
}

function renderFeed() {
  const list = document.getElementById('lv-act-feed-list');
  if (!list) return;
  list.textContent = '';
  if (!feedCache.length) {
    list.appendChild(el('div', 'lv-act-empty', 'Nothing here yet — task runs, background jobs and notifications will show up as they happen.'));
    return;
  }
  feedCache.forEach((item) => {
    const row = el('div', 'lv-act-row');

    const kind = el('span', 'lv-act-kind', KIND_LABELS[item.kind] || item.kind || '?');
    row.appendChild(kind);

    const main = el('div', 'lv-act-main');
    const line1 = el('div', 'lv-act-line1');
    line1.appendChild(el('span', 'lv-act-item-title', item.title || '(untitled)'));
    if (item.status) {
      const status = el('span', 'lv-act-item-status', item.status);
      const tone = statusTone(item.status);
      if (tone) status.classList.add(tone);
      line1.appendChild(status);
    }
    main.appendChild(line1);
    if (item.detail) {
      main.appendChild(el('div', 'lv-act-item-detail', item.detail));
    }
    row.appendChild(main);

    const stamp = formatStamp(item.timestamp);
    if (stamp) row.appendChild(el('span', 'lv-act-time', stamp));

    list.appendChild(row);
  });
}

function scheduleLabel(task) {
  if (task.cron) return `cron ${task.cron}`;
  return task.schedule || '—';
}

function taskMetaLine(task) {
  const parts = [task.task_type || 'llm', scheduleLabel(task)];
  if (task.last_run_at) {
    const when = formatStamp(task.last_run_at);
    parts.push(when ? `last ${when}${task.last_status ? ` (${task.last_status})` : ''}` : 'last run');
  } else {
    parts.push('never run');
  }
  if (!task.enabled && task.status) parts.push(task.status);
  return parts.join(' · ');
}

function renderTasks() {
  const list = document.getElementById('lv-act-task-list');
  if (!list) return;
  list.textContent = '';
  if (!tasksCache.length) {
    list.appendChild(el('div', 'lv-act-empty', 'No scheduled tasks yet — create one from the Tasks tool.'));
    return;
  }
  tasksCache.forEach((task) => {
    const row = el('div', 'lv-act-task-row');
    if (!task.enabled) row.classList.add('lv-act-task-row-off');

    const main = el('div', 'lv-act-task-main');
    main.appendChild(el('div', 'lv-act-task-name', task.name || 'Untitled task'));
    main.appendChild(el('div', 'lv-act-task-meta', taskMetaLine(task)));
    row.appendChild(main);

    const toggle = button('lv-act-btn', task.enabled ? 'Disable' : 'Enable');
    toggle.setAttribute('aria-pressed', task.enabled ? 'true' : 'false');
    toggle.title = task.enabled
      ? 'Pause this task — it will stop running on its schedule'
      : 'Enable this task and resume its schedule';
    toggle.addEventListener('click', () => toggleTask(task, toggle));
    row.appendChild(toggle);

    list.appendChild(row);
  });
}

async function toggleTask(task, btn) {
  btn.disabled = true;
  try {
    const data = await apiFetch(`/api/activity/tasks/${encodeURIComponent(task.id)}/toggle`, { method: 'POST' });
    task.enabled = !!(data && data.enabled);
    if (data && data.status) task.status = data.status;
    if (data && 'next_run' in data) task.next_run = data.next_run;
    setStatus(task.enabled ? 'Task enabled.' : 'Task paused.');
    renderTasks();
    loadSummary().catch(() => { /* summary is non-critical here */ });
  } catch (err) {
    setStatus(err.message, true);
  } finally {
    btn.disabled = false;
  }
}

// ── Tabs / filter chips ──

function switchTab(key) {
  activeTab = key;
  Object.entries(tabButtons).forEach(([tabKey, tab]) => {
    tab.classList.toggle('lv-act-tab-active', tabKey === key);
  });
  Object.entries(panes).forEach(([paneKey, pane]) => {
    pane.classList.toggle('lv-act-pane-active', paneKey === key);
  });
  setStatus('');
  refreshActive();
}

function setFeedKind(kind) {
  if (feedKind === kind) return;
  feedKind = kind;
  Object.entries(chipButtons).forEach(([chipKind, chip]) => {
    chip.classList.toggle('lv-act-chip-active', chipKind === kind);
  });
  setStatus('');
  if (busy) return;
  busy = true;
  loadFeed()
    .catch((err) => setStatus(err.message, true))
    .finally(() => { busy = false; });
}

// ── Modal construction ──

function buildModal() {
  if (overlay) return;
  overlay = el('div', 'hidden');
  overlay.id = OVERLAY_ID;
  overlay.setAttribute('role', 'dialog');
  overlay.setAttribute('aria-modal', 'true');
  overlay.setAttribute('aria-label', 'Activity');
  overlay.style.display = 'none'; // inline display carries the state (ID specificity)

  const modal = el('div', 'lv-act-modal');
  modal.tabIndex = -1;

  const head = el('div', 'lv-act-head');
  head.appendChild(el('span', 'lv-act-title', 'Activity'));

  const autoBtn = button('lv-act-btn', 'Auto 8s');
  autoBtn.id = 'lv-act-auto-btn';
  renderAutoToggle(autoBtn);
  autoBtn.addEventListener('click', () => {
    autoOn = !autoOn;
    renderAutoToggle(autoBtn);
    if (autoOn && isOpen) startAutoRefresh();
    else stopAutoRefresh();
  });
  head.appendChild(autoBtn);

  const refreshBtn = button('lv-act-btn', 'Refresh');
  refreshBtn.title = 'Reload summary, feed and automations now';
  refreshBtn.addEventListener('click', () => refreshAll());
  head.appendChild(refreshBtn);

  const closeBtn = button('lv-act-btn lv-act-btn-ghost', '✕');
  closeBtn.setAttribute('aria-label', 'Close activity');
  closeBtn.addEventListener('click', closeActivityModal);
  head.appendChild(closeBtn);

  const cards = el('div', 'lv-act-cards');
  cards.id = 'lv-act-cards';

  const tabs = el('div', 'lv-act-tabs');
  tabButtons = {};
  panes = {};
  [['feed', 'Feed'], ['automations', 'Automations']].forEach(([key, label]) => {
    const tab = button('lv-act-tab', label);
    tab.addEventListener('click', () => switchTab(key));
    tabButtons[key] = tab;
    tabs.appendChild(tab);
  });

  const body = el('div', 'lv-act-body');

  const feedPane = el('div', 'lv-act-pane');
  const chips = el('div', 'lv-act-chips');
  chipButtons = {};
  [['all', 'All'], ['task', 'Tasks'], ['job', 'Jobs'], ['notification', 'Notifications']].forEach(([kind, label]) => {
    const chip = button('lv-act-chip', label);
    if (kind === feedKind) chip.classList.add('lv-act-chip-active');
    chip.addEventListener('click', () => setFeedKind(kind));
    chipButtons[kind] = chip;
    chips.appendChild(chip);
  });
  feedPane.appendChild(chips);
  const feedList = el('div', 'lv-act-feed');
  feedList.id = 'lv-act-feed-list';
  feedPane.appendChild(feedList);
  panes.feed = feedPane;

  const tasksPane = el('div', 'lv-act-pane');
  const taskList = el('div', 'lv-act-tasks');
  taskList.id = 'lv-act-task-list';
  tasksPane.appendChild(taskList);
  panes.automations = tasksPane;

  body.appendChild(feedPane);
  body.appendChild(tasksPane);

  statusEl = el('div', 'lv-act-status');
  statusEl.setAttribute('role', 'status');

  modal.appendChild(head);
  modal.appendChild(cards);
  modal.appendChild(tabs);
  modal.appendChild(body);
  modal.appendChild(statusEl);
  overlay.appendChild(modal);
  document.body.appendChild(overlay);

  overlay.addEventListener('click', (event) => {
    if (event.target === overlay) closeActivityModal();
  });

  escapeHandler = (event) => {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      closeActivityModal();
    }
  };
}

// ── Open / close ──

function openActivityModal() {
  if (!overlay) buildModal();
  if (isOpen) return;
  isOpen = true;
  lastFocused = document.activeElement;
  overlay.classList.remove('hidden');
  overlay.style.display = '';
  document.addEventListener('keydown', escapeHandler, true);
  // Loads the summary + the visible pane; the other pane lazy-loads when its
  // tab is opened (switchTab → refreshActive).
  switchTab(activeTab);
  startAutoRefresh();
  const modal = overlay.querySelector('.lv-act-modal');
  if (modal) setTimeout(() => modal.focus(), 0);
}

function closeActivityModal() {
  if (!isOpen || !overlay) return;
  isOpen = false;
  stopAutoRefresh();      // stop immediately on close
  overlay.classList.add('hidden');
  overlay.style.display = 'none';
  document.removeEventListener('keydown', escapeHandler, true);
  if (lastFocused && typeof lastFocused.focus === 'function') {
    try { lastFocused.focus(); } catch { /* element went away */ }
  }
}

// ── Init ──

/**
 * Initialize the Activity module: inject styles and add the rail + tools-list
 * buttons. Idempotent per page load. The modal itself is built lazily on the
 * first open.
 */
export function initActivity() {
  if (initialized) return;
  initialized = true;
  injectStyle();
  withAnchorRetry(() => {
    addRailButton();
    return !!document.getElementById(RAIL_BTN_ID) || !document.getElementById('icon-rail');
  });
  withAnchorRetry(() => {
    addSidebarButton();
    return !!document.getElementById(SIDEBAR_BTN_ID);
  });
}

export { openActivityModal, closeActivityModal };

// Command palette / shortcut hook (available even before initActivity runs).
window.__lvOpenActivity = openActivityModal;

// Self-bootstrap: the module works both as a plain <script type="module"> and
// when imported by a Voyage boot file. initActivity() is idempotent, so a
// later explicit init call is a no-op.
function selfInit() {
  try {
    initActivity();
  } catch (err) {
    console.error('[voyage] activity failed to initialize', err);
  }
}
if (typeof document !== 'undefined') {
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', selfInit, { once: true });
  } else {
    selfInit();
  }
}

export default initActivity;