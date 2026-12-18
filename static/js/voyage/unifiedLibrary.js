// ============================================
// Voyage — Tier 2 unified library ("All Library")
// ============================================
// One owner-scoped browse surface across every content kind on top of
// routes/library_routes.py:
//
//   GET    /api/library?kind=&q=&archived=&limit=  → {items: [...], counts: {...}}
//   POST   /api/library/archive                    → {kind:"chat", id, archived}
//   DELETE /api/library/{kind}/{item_id}           → {ok: true}
//
// A subtle "All Library" entry in the expanded Tools list (#lv-tool-library-btn)
// plus an icon-rail button (#lv-rail-library) open a modal with filter tabs
// (live count badges), search, a "Show archived" toggle and per-item actions:
//
//   - Open:    chat → selectSession(id, { keepSidebar: true }) from
//              ../sessions.js; project → window.__lvOpenProjects?.();
//              document/note/gallery → click the existing rail/tool button.
//   - Archive/Unarchive: chats only (the API answers 400 for other kinds).
//   - Delete:  two-step (Delete → Confirm?), chat/document/note/project.
//
// window.__lvOpenUnifiedLibrary is exposed for the command palette /
// keyboard shortcuts. All DOM is built with createElement/textContent —
// never innerHTML.

const STYLE_ID = 'lv-library-style';
const OVERLAY_ID = 'lv-library-overlay';
const RAIL_BTN_ID = 'lv-rail-library';
const SIDEBAR_BTN_ID = 'lv-tool-library-btn';
const SVG_NS = 'http://www.w3.org/2000/svg';
const PAGE_LIMIT = 100; // server clamps to 1–100
const SEARCH_DEBOUNCE_MS = 250;

// Tab order mirrors the API counts keys; 'all' is a virtual tab.
const TABS = [
  { key: 'all', label: 'All' },
  { key: 'chat', label: 'Chats' },
  { key: 'document', label: 'Documents' },
  { key: 'note', label: 'Notes' },
  { key: 'image', label: 'Gallery' },
  { key: 'project', label: 'Projects' },
];

// Kinds the DELETE endpoint accepts (image deletion lives in the gallery UI).
const DELETABLE_KINDS = new Set(['chat', 'document', 'note', 'project']);

const KIND_LABELS = {
  chat: 'Chat',
  document: 'Doc',
  note: 'Note',
  image: 'Image',
  project: 'Project',
};

let initialized = false;
let styleInjected = false;
let overlay = null;
let bodyEl = null;
let statusEl = null;
let tabsEl = null;
let searchInput = null;
let archivedToggle = null;
let isOpen = false;
let escapeHandler = null;
let lastFocused = null;
let searchTimer = null;
let loadSeq = 0; // guards against out-of-order responses

// View state (sent to the API on every load).
const state = { kind: 'all', q: '', archived: false };
let lastData = { items: [], counts: {} };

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

/** fetch + JSON parse; throws Error(message from server "detail") on !ok. */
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

/** Two-step destructive button: first click arms ("Confirm?"), second runs. */
function confirmButton(className, label, confirmLabel, onConfirm) {
  const btn = button(className, label);
  let armed = false;
  let timer = null;
  btn.addEventListener('click', () => {
    if (!armed) {
      armed = true;
      btn.textContent = confirmLabel;
      btn.classList.add('lv-lib-btn-armed');
      timer = setTimeout(() => {
        armed = false;
        btn.textContent = label;
        btn.classList.remove('lv-lib-btn-armed');
      }, 3000);
      return;
    }
    clearTimeout(timer);
    onConfirm(btn);
  });
  return btn;
}

function setStatus(text, isError) {
  if (!statusEl) return;
  statusEl.textContent = text || '';
  statusEl.classList.toggle('lv-lib-status-error', !!isError);
}

function formatDate(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  const date = d.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
  const time = d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
  return `${date} · ${time}`;
}

// Click the first visible node from a selector list; fall back to the first
// existing node (e.g. a rail button hidden on narrow viewports).
function isVisible(node) {
  if (!node) return false;
  const style = window.getComputedStyle(node);
  if (style.display === 'none' || style.visibility === 'hidden') return false;
  const rect = node.getBoundingClientRect();
  return rect.width > 0 || rect.height > 0;
}

function clickFirst(selectorList) {
  for (const selector of selectorList) {
    const node = document.querySelector(selector);
    if (node && isVisible(node)) { node.click(); return; }
  }
  for (const selector of selectorList) {
    const node = document.querySelector(selector);
    if (node) { node.click(); return; }
  }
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
  padding: 6vh 16px 16px;
  background: rgba(0, 0, 0, 0.55);
}
#${OVERLAY_ID}.hidden { display: none; }
.lv-lib-modal {
  width: min(720px, 94vw); max-height: min(82vh, 820px);
  display: flex; flex-direction: column;
  background: var(--panel); color: var(--fg);
  border: 1px solid var(--border); border-radius: 14px;
  box-shadow: 0 18px 48px rgba(0, 0, 0, 0.45);
  overflow: hidden;
}
.lv-lib-head {
  display: flex; align-items: center; justify-content: space-between;
  padding: 12px 16px; border-bottom: 1px solid var(--border);
}
.lv-lib-title { font-weight: 600; letter-spacing: 0.01em; }
.lv-lib-body { padding: 12px 16px 4px; display: flex; flex-direction: column; min-height: 0; }
.lv-lib-toolbar { display: flex; gap: 8px; align-items: center; margin-bottom: 10px; }
.lv-lib-search {
  flex: 1; min-width: 0;
  padding: 7px 10px; font: inherit; font-size: 0.88rem;
  color: var(--fg); background: var(--bg);
  border: 1px solid var(--border); border-radius: 8px; outline: none;
}
.lv-lib-search:focus { border-color: var(--fg); }
.lv-lib-archived-toggle {
  display: flex; align-items: center; gap: 6px;
  font-size: 0.8rem; opacity: 0.85; cursor: pointer; white-space: nowrap;
}
.lv-lib-tabs { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; }
.lv-lib-tab {
  display: inline-flex; align-items: center; gap: 6px;
  padding: 4px 10px; font: inherit; font-size: 0.8rem;
  color: var(--fg); background: transparent;
  border: 1px solid var(--border); border-radius: 999px; cursor: pointer;
}
.lv-lib-tab:hover { border-color: var(--fg); }
.lv-lib-tab-active { border-color: var(--fg); background: color-mix(in srgb, var(--fg) 8%, transparent); }
.lv-lib-tab-count {
  min-width: 1.4em; text-align: center;
  padding: 0 5px; font-size: 0.72rem;
  border: 1px solid var(--border); border-radius: 999px; opacity: 0.8;
}
.lv-lib-list { overflow-y: auto; min-height: 0; flex: 1; padding-bottom: 8px; }
.lv-lib-row {
  border: 1px solid var(--border); border-radius: 10px;
  padding: 10px 12px; margin-bottom: 8px;
}
.lv-lib-row:hover { border-color: color-mix(in srgb, var(--fg) 45%, var(--border)); }
.lv-lib-row-top { display: flex; align-items: center; gap: 8px; min-width: 0; }
.lv-lib-kind-badge {
  flex-shrink: 0;
  padding: 1px 8px; border: 1px solid var(--border); border-radius: 999px;
  font-size: 0.7rem; text-transform: uppercase; letter-spacing: 0.04em; opacity: 0.85;
}
.lv-lib-row-title {
  flex: 1; min-width: 0; font-weight: 600; font-size: 0.9rem;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.lv-lib-row-date { flex-shrink: 0; font-size: 0.72rem; opacity: 0.6; white-space: nowrap; }
.lv-lib-row-subtitle {
  margin: 3px 0 0 0; font-size: 0.8rem; opacity: 0.7;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.lv-lib-row-actions { display: flex; justify-content: flex-end; gap: 6px; margin-top: 8px; }
.lv-lib-btn {
  padding: 4px 10px; font: inherit; font-size: 0.78rem;
  color: var(--fg); background: transparent;
  border: 1px solid var(--border); border-radius: 8px; cursor: pointer;
}
.lv-lib-btn:hover { border-color: var(--fg); }
.lv-lib-btn-primary { border-color: color-mix(in srgb, var(--fg) 60%, var(--border)); }
.lv-lib-btn-danger { color: var(--red); border-color: color-mix(in srgb, var(--red) 45%, var(--border)); }
.lv-lib-btn-danger:hover { border-color: var(--red); }
.lv-lib-btn-armed { border-color: var(--red); color: var(--red); }
.lv-lib-btn:disabled { opacity: 0.5; cursor: default; }
.lv-lib-status { min-height: 1.2em; padding: 0 16px 10px; font-size: 0.8rem; opacity: 0.85; }
.lv-lib-status-error { color: var(--red); opacity: 1; }
.lv-lib-empty { padding: 22px 0; text-align: center; opacity: 0.6; font-size: 0.85rem; }
#${RAIL_BTN_ID}.lv-lib-rail-dim { opacity: 0.7; }
`;
  document.head.appendChild(style);
  styleInjected = true;
}

// ── Buttons (rail + tools list) ──

function makeLibraryIcon(size = 16) {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('width', String(size));
  svg.setAttribute('height', String(size));
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '2');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  // Stacked books / library shelf.
  const path1 = document.createElementNS(SVG_NS, 'path');
  path1.setAttribute('d', 'M4 19.5A2.5 2.5 0 0 1 6.5 17H20');
  const path2 = document.createElementNS(SVG_NS, 'path');
  path2.setAttribute('d', 'M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z');
  svg.appendChild(path1);
  svg.appendChild(path2);
  return svg;
}

function addRailButton() {
  if (document.getElementById(RAIL_BTN_ID)) return;
  const btn = button('icon-rail-btn lv-lib-rail-dim');
  btn.id = RAIL_BTN_ID;
  btn.title = 'All Library';
  btn.setAttribute('aria-label', 'All Library');
  btn.appendChild(makeLibraryIcon());
  btn.addEventListener('click', () => openUnifiedLibrary());

  // Prefer sitting right after the projects entry, then the Cookbook;
  // otherwise anywhere in the rail.
  const anchor = document.getElementById(RAIL_BTN_ID)
    || document.getElementById('lv-rail-projects')
    || document.getElementById('rail-cookbook');
  const rail = document.getElementById('icon-rail');
  if (anchor && anchor.parentNode === rail) {
    rail.insertBefore(btn, anchor.nextSibling);
    return;
  }
  if (rail) { rail.appendChild(btn); return; }
  // No rail on this page — the modal stays reachable via window hook.
}

function addSidebarButton() {
  if (document.getElementById(SIDEBAR_BTN_ID)) return;
  // Insert next to the other Voyage tool entries when they exist.
  const projectsBtn = document.getElementById('lv-tool-projects-btn');
  const anchor = projectsBtn
    || document.getElementById('tool-archive-btn')
    || document.getElementById('tool-cookbook-btn')
    || document.getElementById('tool-compare-btn');
  if (!anchor || !anchor.parentNode) return;
  const item = el('div', 'list-item');
  item.id = SIDEBAR_BTN_ID;
  item.setAttribute('role', 'button');
  item.setAttribute('tabindex', '0');
  item.title = 'All Library — chats, documents, notes, gallery & projects';
  const icon = makeLibraryIcon(14);
  icon.style.flexShrink = '0';
  icon.style.opacity = '0.5';
  item.appendChild(icon);
  item.appendChild(el('span', 'grow', 'All Library'));
  item.addEventListener('click', () => openUnifiedLibrary());
  item.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      openUnifiedLibrary();
    }
  });
  if (projectsBtn) {
    anchor.parentNode.insertBefore(item, projectsBtn.nextSibling);
  } else {
    anchor.parentNode.insertBefore(item, anchor);
  }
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

// ── Modal construction ──

function buildModal() {
  if (overlay) return;
  overlay = el('div', 'hidden');
  overlay.id = OVERLAY_ID;
  overlay.setAttribute('role', 'dialog');
  overlay.setAttribute('aria-modal', 'true');
  overlay.setAttribute('aria-label', 'All Library');
  overlay.style.display = 'none'; // inline display carries the state (ID specificity)

  const modal = el('div', 'lv-lib-modal');
  modal.tabIndex = -1;

  const head = el('div', 'lv-lib-head');
  head.appendChild(el('span', 'lv-lib-title', 'All Library'));
  const closeBtn = button('lv-lib-btn', '✕');
  closeBtn.setAttribute('aria-label', 'Close All Library');
  closeBtn.addEventListener('click', closeUnifiedLibrary);
  head.appendChild(closeBtn);

  const body = el('div', 'lv-lib-body');

  const toolbar = el('div', 'lv-lib-toolbar');
  searchInput = el('input', 'lv-lib-search');
  searchInput.type = 'search';
  searchInput.placeholder = 'Search titles…';
  searchInput.setAttribute('aria-label', 'Search library');
  searchInput.addEventListener('input', () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.q = searchInput.value.trim();
      load();
    }, SEARCH_DEBOUNCE_MS);
  });
  toolbar.appendChild(searchInput);

  const toggleLabel = el('label', 'lv-lib-archived-toggle');
  archivedToggle = el('input');
  archivedToggle.type = 'checkbox';
  archivedToggle.addEventListener('change', () => {
    state.archived = !!archivedToggle.checked;
    load();
  });
  toggleLabel.appendChild(archivedToggle);
  toggleLabel.appendChild(el('span', null, 'Show archived'));
  toolbar.appendChild(toggleLabel);

  tabsEl = el('div', 'lv-lib-tabs');
  tabsEl.setAttribute('role', 'tablist');
  for (const tab of TABS) {
    const tabBtn = button('lv-lib-tab', tab.label);
    tabBtn.dataset.kind = tab.key;
    tabBtn.setAttribute('role', 'tab');
    const count = el('span', 'lv-lib-tab-count', '0');
    tabBtn.appendChild(count);
    tabBtn.addEventListener('click', () => {
      if (state.kind === tab.key) return;
      state.kind = tab.key;
      load();
    });
    tabsEl.appendChild(tabBtn);
  }

  bodyEl = el('div', 'lv-lib-list');
  bodyEl.setAttribute('role', 'tabpanel');

  body.appendChild(toolbar);
  body.appendChild(tabsEl);
  body.appendChild(bodyEl);

  statusEl = el('div', 'lv-lib-status');
  statusEl.setAttribute('role', 'status');

  modal.appendChild(head);
  modal.appendChild(body);
  modal.appendChild(statusEl);
  overlay.appendChild(modal);
  document.body.appendChild(overlay);

  overlay.addEventListener('click', (event) => {
    if (event.target === overlay) closeUnifiedLibrary();
  });

  escapeHandler = (event) => {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      closeUnifiedLibrary();
    }
  };
}

// ── Rendering ──

function renderTabs(counts) {
  if (!tabsEl) return;
  const total = TABS.reduce((sum, t) => sum + (Number(counts && counts[t.key]) || 0), 0);
  for (const tabBtn of tabsEl.children) {
    const key = tabBtn.dataset.kind;
    const active = key === state.kind;
    tabBtn.classList.toggle('lv-lib-tab-active', active);
    tabBtn.setAttribute('aria-selected', active ? 'true' : 'false');
    const countEl = tabBtn.querySelector('.lv-lib-tab-count');
    if (countEl) countEl.textContent = String(key === 'all' ? total : (Number(counts && counts[key]) || 0));
  }
}

function openItemAction(item) {
  const kind = item.kind;
  closeUnifiedLibrary();
  if (kind === 'chat') {
    void openChatSession(item.id);
    return;
  }
  if (kind === 'project') {
    if (typeof window.__lvOpenProjects === 'function') window.__lvOpenProjects();
    return;
  }
  if (kind === 'document') { clickFirst(['#rail-documents', '#tool-documents-btn']); return; }
  if (kind === 'note') { clickFirst(['#rail-notes', '#tool-notes-btn']); return; }
  if (kind === 'image') { clickFirst(['#rail-gallery', '#tool-gallery-btn']); return; }
}

async function openChatSession(id) {
  if (!id) return;
  if (typeof window.switchSession === 'function') {
    window.switchSession(id);
    return;
  }
  try {
    const mod = await import('../sessions.js');
    if (mod && typeof mod.selectSession === 'function') {
      await mod.selectSession(id, { keepSidebar: true });
      return;
    }
  } catch { /* module not present on this page — degrade gracefully */ }
  window.location.href = `/?session=${encodeURIComponent(id)}`;
}

async function toggleArchive(item, btn) {
  if (item.kind !== 'chat') return;
  btn.disabled = true;
  try {
    await apiFetch('/api/library/archive', {
      method: 'POST',
      body: { kind: 'chat', id: item.id, archived: !item.archived },
    });
    setStatus('');
    await load();
  } catch (err) {
    btn.disabled = false;
    setStatus(err.message, true);
  }
}

async function deleteItem(item, btn) {
  btn.disabled = true;
  try {
    await apiFetch(`/api/library/${encodeURIComponent(item.kind)}/${encodeURIComponent(item.id)}`, {
      method: 'DELETE',
    });
    setStatus('');
    await load();
  } catch (err) {
    btn.disabled = false;
    setStatus(err.message, true);
  }
}

function renderRow(item) {
  const row = el('div', 'lv-lib-row');

  const top = el('div', 'lv-lib-row-top');
  top.appendChild(el('span', 'lv-lib-kind-badge', KIND_LABELS[item.kind] || item.kind));
  const title = el('span', 'lv-lib-row-title', item.title || '(untitled)');
  title.title = item.title || '';
  top.appendChild(title);
  const dateText = formatDate(item.updated_at);
  if (dateText) top.appendChild(el('span', 'lv-lib-row-date', dateText));
  row.appendChild(top);

  if (item.subtitle) {
    const sub = el('div', 'lv-lib-row-subtitle', item.subtitle);
    sub.title = item.subtitle;
    row.appendChild(sub);
  }

  const actions = el('div', 'lv-lib-row-actions');
  const openBtn = button('lv-lib-btn lv-lib-btn-primary', 'Open');
  openBtn.addEventListener('click', () => openItemAction(item));
  actions.appendChild(openBtn);

  if (item.kind === 'chat') {
    const archiveBtn = button('lv-lib-btn', item.archived ? 'Unarchive' : 'Archive');
    archiveBtn.addEventListener('click', () => toggleArchive(item, archiveBtn));
    actions.appendChild(archiveBtn);
  }

  if (DELETABLE_KINDS.has(item.kind)) {
    const delBtn = confirmButton('lv-lib-btn lv-lib-btn-danger', 'Delete', 'Confirm?', (btn) => {
      void deleteItem(item, btn);
    });
    actions.appendChild(delBtn);
  }

  row.appendChild(actions);
  return row;
}

function renderItems(data) {
  lastData = data;
  renderTabs(data.counts);
  bodyEl.textContent = '';
  const items = Array.isArray(data.items) ? data.items : [];
  if (!items.length) {
    const empty = el('div', 'lv-lib-empty',
      state.q ? 'No matches — try a different search.' : 'Nothing here yet.');
    bodyEl.appendChild(empty);
    return;
  }
  for (const item of items) {
    bodyEl.appendChild(renderRow(item));
  }
}

// ── Data loading ──

async function load() {
  const seq = ++loadSeq;
  setStatus('');
  const params = new URLSearchParams({
    kind: state.kind,
    q: state.q,
    archived: state.archived ? 'true' : 'false',
    limit: String(PAGE_LIMIT),
  });
  try {
    const data = await apiFetch(`/api/library?${params.toString()}`);
    if (seq !== loadSeq || !isOpen) return; // stale response
    renderItems(data);
  } catch (err) {
    if (seq !== loadSeq || !isOpen) return;
    bodyEl.textContent = '';
    bodyEl.appendChild(el('div', 'lv-lib-empty', 'Could not load the library.'));
    setStatus(err.message, true);
  }
}

// ── Open / close ──

export function openUnifiedLibrary() {
  if (!overlay) buildModal();
  if (isOpen) return;
  isOpen = true;
  lastFocused = document.activeElement;
  overlay.classList.remove('hidden');
  overlay.style.display = '';
  document.addEventListener('keydown', escapeHandler, true);
  if (searchInput) searchInput.value = state.q;
  if (archivedToggle) archivedToggle.checked = state.archived;
  load();
  const modal = overlay.querySelector('.lv-lib-modal');
  if (modal) setTimeout(() => modal.focus(), 0);
}

export function closeUnifiedLibrary() {
  if (!isOpen || !overlay) return;
  isOpen = false;
  clearTimeout(searchTimer);
  overlay.classList.add('hidden');
  overlay.style.display = 'none';
  document.removeEventListener('keydown', escapeHandler, true);
  if (lastFocused && typeof lastFocused.focus === 'function') {
    try { lastFocused.focus(); } catch { /* element went away */ }
  }
}

// ── Init ──

/**
 * Initialize the unified library: inject styles and add the rail + tools-list
 * buttons. Idempotent per page load. The modal itself is built lazily on the
 * first open.
 */
export function initUnifiedLibrary() {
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

export default initUnifiedLibrary;

// Command palette / shortcut hook (available even before initUnifiedLibrary runs).
window.__lvOpenUnifiedLibrary = openUnifiedLibrary;
window.voyageLibrary = { open: openUnifiedLibrary, close: closeUnifiedLibrary };
