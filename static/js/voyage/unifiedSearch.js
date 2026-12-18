// ============================================
// Voyage — Unified Search (files · chats · notes · docs · projects)
// ============================================
// One glass search modal backed by GET /api/search/all. It takes over the
// sidebar/rail "Search" buttons and plain Ctrl/Cmd+K, which upstream
// (static/app.js + js/keyboard-shortcuts.js) wired to the conversation-only
// chat search (js/search-chat.js). The legacy in-chat search stays reachable
// through the small "Sohbet içi ara" button rendered in the Chats tab and
// next to the CHATS section header.
//
// Interception notes:
// - The capture click listener lives on `document`, NOT on the buttons
//   themselves: for listeners attached to the event target, the capture flag
//   is ignored and registration order decides — app.js binds its bubble
//   listeners during early init, so a same-element capture listener could
//   fire *after* it. A document-level capture listener always wins and
//   stopPropagation() keeps the event away from the button entirely.
// - The keydown capture listener lives on `window` (first node in the
//   capture chain) so keyboard-shortcuts.js' document-level bubble handler
//   never sees Ctrl+K while the unified modal owns it.
//
// Security: every piece of result text is built with createElement /
// createTextNode — never innerHTML — so server-provided titles and snippets
// cannot inject markup. Query highlighting splits text into <mark> nodes.

const STYLE_ID = 'lv-unified-search-style';
const OVERLAY_ID = 'lv-unified-search-overlay';
const INPUT_ID = 'lv-unified-search-input';

const TABS = [
  { key: 'all', label: 'All' },
  { key: 'files', label: 'Files' },
  { key: 'chats', label: 'Chats' },
  { key: 'notes', label: 'Notes' },
  { key: 'documents', label: 'Docs' },
  { key: 'projects', label: 'Projects' },
];

// Section render order + badge labels. Keys match /api/search/all result
// buckets and the backend's allowed `types` values.
const SECTIONS = [
  { key: 'files', label: 'FILES', badge: 'File' },
  { key: 'chats', label: 'CHATS', badge: 'Chat' },
  { key: 'notes', label: 'NOTES', badge: 'Note' },
  { key: 'documents', label: 'DOCS', badge: 'Doc' },
  { key: 'projects', label: 'PROJECTS', badge: 'Project' },
];

const DEBOUNCE_MS = 150;
const JUMP_ATTEMPTS = 12;
const JUMP_INTERVAL_MS = 150;
const JUMP_HIGHLIGHT_MS = 2200;

let overlay = null;
let dialog = null;
let inputEl = null;
let clearBtn = null;
let tabsEl = null;
let resultsEl = null;

let initialized = false;
let isOpen = false;
let activeTab = 'all';
let rows = [];            // selectable result rows, in render order
let activeIndex = -1;     // keyboard-highlighted row
let searchSeq = 0;        // invalidates stale in-flight fetches
let debounceTimer = null;
let legacyBypass = false; // set while re-dispatching clicks for the legacy search
let lastFocused = null;

// ── Small DOM helpers ──

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

function isVisible(node) {
  if (!node) return false;
  const style = window.getComputedStyle(node);
  if (style.display === 'none' || style.visibility === 'hidden') return false;
  const rect = node.getBoundingClientRect();
  return rect.width > 0 || rect.height > 0;
}

// Click the first visible node from a selector list; fall back to the first
// existing node (e.g. a rail button hidden on narrow viewports).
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

// Split `text` around case-insensitive occurrences of `query`, wrapping the
// matches in <mark> nodes. Built entirely from text nodes — no innerHTML.
function appendHighlighted(parent, text, query) {
  const q = (query || '').trim();
  if (!q) { parent.textContent = text; return; }
  const lower = text.toLowerCase();
  const ql = q.toLowerCase();
  let cursor = 0;
  let pos = lower.indexOf(ql);
  while (pos !== -1) {
    if (pos > cursor) parent.appendChild(document.createTextNode(text.slice(cursor, pos)));
    parent.appendChild(el('mark', null, text.slice(pos, pos + q.length)));
    cursor = pos + q.length;
    pos = lower.indexOf(ql, cursor);
  }
  if (cursor < text.length) parent.appendChild(document.createTextNode(text.slice(cursor)));
}

// ── Styles (injected once) ──

function ensureStyles() {
  if (document.getElementById(STYLE_ID)) return;
  const style = el('style');
  style.id = STYLE_ID;
  style.textContent = `
.lv-us-overlay {
  position: fixed;
  inset: 0;
  z-index: 10050;
  display: flex;
  align-items: flex-start;
  justify-content: center;
  padding: 10vh 14px 14px;
  background: color-mix(in srgb, var(--bg) 62%, transparent);
  backdrop-filter: blur(12px) saturate(1.1);
  -webkit-backdrop-filter: blur(12px) saturate(1.1);
}
.lv-us-overlay.lv-us-hidden { display: none; }

.lv-us-dialog {
  width: min(640px, 94vw);
  max-height: 72vh;
  display: flex;
  flex-direction: column;
  background: color-mix(in srgb, var(--panel) 92%, transparent);
  border: 1px solid var(--border);
  border-radius: 14px;
  box-shadow: 0 24px 70px rgba(0, 0, 0, 0.45);
  overflow: hidden;
}

.lv-us-input-row {
  display: flex;
  align-items: center;
  gap: 9px;
  padding: 13px 14px 11px;
  border-bottom: 1px solid var(--border);
}
.lv-us-input-icon { flex: none; color: color-mix(in srgb, var(--fg) 45%, transparent); }
.lv-us-input {
  flex: 1;
  min-width: 0;
  background: transparent;
  border: 0;
  outline: 0;
  color: var(--fg);
  font-size: 0.95rem;
  font-family: inherit;
}
.lv-us-input::placeholder { color: color-mix(in srgb, var(--fg) 38%, transparent); }
.lv-us-clear {
  flex: none;
  border: 0;
  background: transparent;
  color: color-mix(in srgb, var(--fg) 55%, transparent);
  font-size: 1.05rem;
  line-height: 1;
  padding: 2px 7px;
  border-radius: 6px;
  cursor: pointer;
}
.lv-us-clear:hover {
  color: var(--fg);
  background: color-mix(in srgb, var(--fg) 8%, transparent);
}

.lv-us-tabs {
  display: flex;
  gap: 6px;
  padding: 9px 12px;
  border-bottom: 1px solid var(--border);
  overflow-x: auto;
  scrollbar-width: none;
}
.lv-us-tabs::-webkit-scrollbar { display: none; }
.lv-us-tab {
  flex: none;
  border: 1px solid var(--border);
  background: transparent;
  color: color-mix(in srgb, var(--fg) 62%, transparent);
  font-size: 0.74rem;
  font-family: inherit;
  padding: 4px 11px;
  border-radius: 999px;
  cursor: pointer;
  transition: background 120ms ease, color 120ms ease, border-color 120ms ease;
}
.lv-us-tab:hover { color: var(--fg); }
.lv-us-tab-active {
  background: color-mix(in srgb, var(--red) 16%, transparent);
  border-color: color-mix(in srgb, var(--red) 45%, var(--border));
  color: var(--fg);
}

.lv-us-results { overflow-y: auto; padding: 6px 0 10px; }

.lv-us-section {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 14px 5px;
  color: color-mix(in srgb, var(--fg) 42%, transparent);
  font-size: 0.64rem;
  font-weight: 600;
  letter-spacing: 0.1em;
  text-transform: uppercase;
}

.lv-us-chats-bar { display: flex; justify-content: flex-end; padding: 4px 14px 2px; }

.lv-us-legacy-btn {
  border: 1px solid var(--border);
  background: transparent;
  color: color-mix(in srgb, var(--fg) 55%, transparent);
  font-size: 0.66rem;
  font-family: inherit;
  letter-spacing: 0;
  text-transform: none;
  padding: 3px 9px;
  border-radius: 999px;
  cursor: pointer;
  white-space: nowrap;
}
.lv-us-legacy-btn:hover {
  color: var(--fg);
  border-color: color-mix(in srgb, var(--red) 45%, var(--border));
}

.lv-us-row {
  display: block;
  width: 100%;
  text-align: left;
  padding: 7px 14px;
  cursor: pointer;
  border-left: 2px solid transparent;
}
.lv-us-row:hover { background: color-mix(in srgb, var(--fg) 5%, transparent); }
.lv-us-row-active {
  background: color-mix(in srgb, var(--red) 12%, transparent);
  border-left-color: var(--red);
}
.lv-us-row-main { display: flex; align-items: baseline; gap: 8px; min-width: 0; }
.lv-us-row-title {
  min-width: 0;
  font-weight: 600;
  font-size: 0.85rem;
  color: var(--fg);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.lv-us-row-meta {
  flex: none;
  font-size: 0.7rem;
  color: color-mix(in srgb, var(--fg) 45%, transparent);
  white-space: nowrap;
}
.lv-us-badge {
  margin-left: auto;
  flex: none;
  font-size: 0.62rem;
  letter-spacing: 0.04em;
  padding: 1px 7px;
  border-radius: 999px;
  border: 1px solid color-mix(in srgb, var(--red) 35%, var(--border));
  background: color-mix(in srgb, var(--red) 10%, transparent);
  color: color-mix(in srgb, var(--red) 75%, var(--fg));
}
.lv-us-row-snippet {
  margin-top: 2px;
  font-size: 0.75rem;
  line-height: 1.45;
  color: color-mix(in srgb, var(--fg) 55%, transparent);
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.lv-us-row-snippet mark {
  background: color-mix(in srgb, var(--red) 32%, transparent);
  color: var(--fg);
  border-radius: 3px;
  padding: 0 1px;
}
.lv-us-empty {
  padding: 26px 16px;
  text-align: center;
  font-size: 0.8rem;
  color: color-mix(in srgb, var(--fg) 40%, transparent);
}

/* Temporary pulse on the message a search hit jumped to. */
.lv-search-jump-highlight {
  border-radius: 10px;
  animation: lvSearchJumpPulse 2.2s ease-out;
}
@keyframes lvSearchJumpPulse {
  0% {
    box-shadow: 0 0 0 0 color-mix(in srgb, var(--red) 65%, transparent);
    background-color: color-mix(in srgb, var(--red) 14%, transparent);
  }
  70% { box-shadow: 0 0 0 10px transparent; }
  100% {
    box-shadow: 0 0 0 0 transparent;
    background-color: transparent;
  }
}`;
  document.head.appendChild(style);
}

// ── Modal construction ──

function makeSearchIcon() {
  const NS = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(NS, 'svg');
  svg.setAttribute('class', 'lv-us-input-icon');
  svg.setAttribute('width', '15');
  svg.setAttribute('height', '15');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '2.2');
  svg.setAttribute('stroke-linecap', 'round');
  const circle = document.createElementNS(NS, 'circle');
  circle.setAttribute('cx', '10');
  circle.setAttribute('cy', '10');
  circle.setAttribute('r', '7');
  const line = document.createElementNS(NS, 'line');
  line.setAttribute('x1', '21');
  line.setAttribute('y1', '21');
  line.setAttribute('x2', '16.65');
  line.setAttribute('y2', '16.65');
  svg.appendChild(circle);
  svg.appendChild(line);
  return svg;
}

// Small subtle button that hands off to the upstream conversation-only
// search. Rendered inside the Chats tab and next to the CHATS header.
function makeLegacySearchButton() {
  const btn = el('button', 'lv-us-legacy-btn', 'Sohbet içi ara');
  btn.type = 'button';
  btn.addEventListener('click', (e) => {
    e.preventDefault();
    e.stopPropagation();
    closeUnifiedSearch();
    openLegacyChatSearch();
  });
  return btn;
}

function ensureDom() {
  if (overlay) return;
  ensureStyles();

  overlay = el('div', 'lv-us-overlay lv-us-hidden');
  overlay.id = OVERLAY_ID;

  dialog = el('div', 'lv-us-dialog');
  dialog.setAttribute('role', 'dialog');
  dialog.setAttribute('aria-modal', 'true');
  dialog.setAttribute('aria-label', 'Unified search');

  const inputRow = el('div', 'lv-us-input-row');
  inputRow.appendChild(makeSearchIcon());
  inputEl = el('input', 'lv-us-input');
  inputEl.id = INPUT_ID;
  inputEl.type = 'text';
  inputEl.placeholder = 'Search files, chats, notes, docs, projects…';
  inputEl.autocomplete = 'off';
  inputEl.spellcheck = false;
  inputEl.addEventListener('input', () => {
    syncClearBtn();
    scheduleSearch();
  });
  inputRow.appendChild(inputEl);
  clearBtn = el('button', 'lv-us-clear', '×');
  clearBtn.type = 'button';
  clearBtn.setAttribute('aria-label', 'Clear search');
  clearBtn.style.display = 'none';
  clearBtn.addEventListener('click', () => {
    inputEl.value = '';
    syncClearBtn();
    inputEl.focus();
    runSearch();
  });
  inputRow.appendChild(clearBtn);
  dialog.appendChild(inputRow);

  tabsEl = el('div', 'lv-us-tabs');
  tabsEl.setAttribute('role', 'tablist');
  for (const tab of TABS) {
    const pill = el('button', 'lv-us-tab', tab.label);
    pill.type = 'button';
    pill.dataset.tab = tab.key;
    pill.setAttribute('role', 'tab');
    pill.addEventListener('click', () => {
      if (activeTab === tab.key) return;
      activeTab = tab.key;
      renderTabs();
      runSearch();
    });
    tabsEl.appendChild(pill);
  }
  dialog.appendChild(tabsEl);

  resultsEl = el('div', 'lv-us-results');
  resultsEl.setAttribute('role', 'listbox');
  dialog.appendChild(resultsEl);

  overlay.appendChild(dialog);
  // Backdrop click closes; clicks inside the dialog do not.
  overlay.addEventListener('click', (e) => {
    if (e.target === overlay) closeUnifiedSearch();
  });
  document.body.appendChild(overlay);
}

function syncClearBtn() {
  if (clearBtn && inputEl) {
    clearBtn.style.display = inputEl.value ? '' : 'none';
  }
}

function renderTabs() {
  if (!tabsEl) return;
  for (const pill of tabsEl.children) {
    const on = pill.dataset.tab === activeTab;
    pill.classList.toggle('lv-us-tab-active', on);
    pill.setAttribute('aria-selected', on ? 'true' : 'false');
  }
}

// ── Search + rendering ──

function scheduleSearch() {
  clearTimeout(debounceTimer);
  debounceTimer = setTimeout(runSearch, DEBOUNCE_MS);
}

async function runSearch() {
  if (!inputEl || !resultsEl) return;
  clearTimeout(debounceTimer);
  const query = (inputEl.value || '').trim();
  const seq = ++searchSeq;
  if (!query) {
    renderMessage('Type to search files, chats, notes, docs and projects.');
    return;
  }
  try {
    const limit = activeTab === 'all' ? 5 : 15;
    let url = '/api/search/all?q=' + encodeURIComponent(query) + '&limit=' + limit;
    if (activeTab !== 'all') url += '&types=' + encodeURIComponent(activeTab);
    const res = await fetch(url, { credentials: 'same-origin' });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const data = await res.json();
    if (seq !== searchSeq || !isOpen) return; // stale response or modal closed
    renderResults(data, query);
  } catch (_) {
    if (seq === searchSeq && isOpen) renderMessage('Search failed — please try again.');
  }
}

function renderMessage(text) {
  if (!resultsEl) return;
  resultsEl.textContent = '';
  rows = [];
  activeIndex = -1;
  resultsEl.appendChild(el('div', 'lv-us-empty', text));
}

function buildRow(hit, section, query) {
  const row = el('div', 'lv-us-row');
  row.setAttribute('role', 'option');
  row.setAttribute('aria-selected', 'false');

  const main = el('div', 'lv-us-row-main');
  main.appendChild(el('span', 'lv-us-row-title', hit.title || 'Untitled'));

  if (section.key === 'files') {
    main.appendChild(el('span', 'lv-us-row-meta', 'in: ' + (hit.session_title || 'chat')));
  } else if (section.key === 'chats') {
    const count = Number(hit.match_count) || 0;
    const kind = hit.match_kind || 'message';
    main.appendChild(el('span', 'lv-us-row-meta', count > 1 ? kind + ' · (' + count + ' matches)' : kind));
  }

  main.appendChild(el('span', 'lv-us-badge', section.badge));
  row.appendChild(main);

  const snippet = typeof hit.snippet === 'string' ? hit.snippet : '';
  if (snippet) {
    const sn = el('div', 'lv-us-row-snippet');
    appendHighlighted(sn, snippet, query);
    row.appendChild(sn);
  }

  row.addEventListener('click', () => activateHit(hit, query));
  rows.push(row);
  return row;
}

function renderResults(data, query) {
  if (!resultsEl) return;
  resultsEl.textContent = '';
  rows = [];
  activeIndex = -1;
  const grouped = (data && data.results) || {};

  // Inside the Chats tab the legacy hand-off stays reachable even before
  // (or without) any result arriving.
  if (activeTab === 'chats') {
    const bar = el('div', 'lv-us-chats-bar');
    bar.appendChild(makeLegacySearchButton());
    resultsEl.appendChild(bar);
  }

  let any = false;
  for (const section of SECTIONS) {
    const hits = Array.isArray(grouped[section.key]) ? grouped[section.key] : [];
    if (!hits.length) continue; // hide empty sections completely
    any = true;
    const header = el('div', 'lv-us-section');
    header.appendChild(el('span', 'lv-us-section-label', section.label));
    if (section.key === 'chats') header.appendChild(makeLegacySearchButton());
    resultsEl.appendChild(header);
    for (const hit of hits) resultsEl.appendChild(buildRow(hit, section, query));
  }
  if (!any) resultsEl.appendChild(el('div', 'lv-us-empty', 'No matches'));
}

// ── Keyboard navigation ──

function setActive(index) {
  if (activeIndex >= 0 && rows[activeIndex]) {
    rows[activeIndex].classList.remove('lv-us-row-active');
    rows[activeIndex].setAttribute('aria-selected', 'false');
  }
  activeIndex = index;
  const row = rows[activeIndex];
  if (!row) return;
  row.classList.add('lv-us-row-active');
  row.setAttribute('aria-selected', 'true');
  try { row.scrollIntoView({ block: 'nearest' }); } catch (_) { /* older browsers */ }
}

function moveActive(delta) {
  if (!rows.length) return;
  let next;
  if (activeIndex < 0) next = delta > 0 ? 0 : rows.length - 1;
  else next = Math.min(rows.length - 1, Math.max(0, activeIndex + delta));
  setActive(next);
}

// ── Hit activation ──

function activateHit(hit, query) {
  const type = hit && hit.type;
  closeUnifiedSearch();
  if (type === 'file' || type === 'chat') {
    void activateSessionHit(hit, query);
    return;
  }
  if (type === 'project') {
    if (typeof window.__lvOpenProjects === 'function') window.__lvOpenProjects();
    return;
  }
  if (type === 'note') { clickFirst(['#rail-notes', '#tool-notes-btn']); return; }
  if (type === 'document') { clickFirst(['#rail-documents', '#tool-documents-btn']); return; }
}

async function activateSessionHit(hit, query) {
  const sid = hit.session_id || hit.id;
  if (!sid) return;
  const messageId = hit.message_id != null ? String(hit.message_id) : '';
  // Fallback needle: attachment name for files, raw query for chats.
  const needle = String(
    hit.type === 'file' ? (hit.title || '') : (query || '')
  ).toLowerCase().trim();

  let mod = null;
  try { mod = await import('../sessions.js'); } catch (_) { mod = null; }
  if (mod && typeof mod.selectSession === 'function') {
    try {
      await mod.selectSession(sid, { keepSidebar: true });
    } catch (_) {
      window.location.href = '/?session=' + encodeURIComponent(sid);
      return;
    }
    scheduleJumpLoop(messageId, needle);
  } else {
    window.location.href = '/?session=' + encodeURIComponent(sid);
  }
}

// Bounded retry: session switches render asynchronously, so poll for the
// target message briefly before giving up quietly.
function scheduleJumpLoop(messageId, needle) {
  let attempts = 0;
  const timer = setInterval(() => {
    attempts += 1;
    const target = findJumpTarget(messageId, needle);
    if (target) {
      clearInterval(timer);
      pulseTarget(target);
      return;
    }
    if (attempts >= JUMP_ATTEMPTS) clearInterval(timer);
  }, JUMP_INTERVAL_MS);
}

function findJumpTarget(messageId, needle) {
  const hist = document.getElementById('chat-history');
  if (!hist) return null;
  if (messageId) {
    // Attribute values are DB ids (uuid/int); strip quotes/backslashes just
    // in case. data-db-id is what chat.js/chatRenderer.js actually set.
    const safe = messageId.replace(/["\\]/g, '');
    const target = hist.querySelector(
      '[data-msg-id="' + safe + '"], [data-message-id="' + safe + '"], [data-db-id="' + safe + '"]'
    );
    if (target) return target;
  }
  if (!needle) return null;
  const msgs = hist.querySelectorAll('.msg');
  for (let i = msgs.length - 1; i >= 0; i -= 1) {
    const text = (msgs[i].textContent || '').toLowerCase();
    if (text.includes(needle)) return msgs[i];
  }
  return null;
}

function pulseTarget(target) {
  try { target.scrollIntoView({ behavior: 'smooth', block: 'center' }); } catch (_) { /* noop */ }
  target.classList.add('lv-search-jump-highlight');
  setTimeout(() => target.classList.remove('lv-search-jump-highlight'), JUMP_HIGHLIGHT_MS);
}

// ── Legacy upstream chat search ──

// Opens the original conversation-only search (js/search-chat.js). Order:
// window.openSearchModal hook (if a future build defines one) → dynamic
// import of the already-loaded search-chat module → last-resort click
// re-dispatch on #sidebar-search-btn with our capture interception bypassed.
async function openLegacyChatSearch() {
  if (typeof window.openSearchModal === 'function') {
    try { window.openSearchModal(); return; } catch (_) { /* fall through */ }
  }
  try {
    const mod = await import('../search-chat.js');
    if (mod && typeof mod.openSearch === 'function') { mod.openSearch(); return; }
  } catch (_) { /* fall through */ }
  const btn = document.getElementById('sidebar-search-btn')
    || document.getElementById('rail-search-btn');
  if (!btn) return;
  legacyBypass = true;
  try { btn.click(); } finally { legacyBypass = false; }
}

// ── Trigger interception ──

function onGlobalClick(e) {
  if (legacyBypass) return; // deliberate hand-off to the upstream handler
  const t = e.target;
  if (!t || typeof t.closest !== 'function') return;
  if (!t.closest('#sidebar-search-btn, #rail-search-btn')) return;
  e.preventDefault();
  e.stopPropagation();
  openUnifiedSearch();
}

function onGlobalKeydown(e) {
  if (isOpen) {
    if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      closeUnifiedSearch();
    } else if (e.key === 'ArrowDown') {
      e.preventDefault();
      e.stopPropagation();
      moveActive(1);
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      e.stopPropagation();
      moveActive(-1);
    } else if (e.key === 'Enter' && activeIndex >= 0 && rows[activeIndex]) {
      e.preventDefault();
      e.stopPropagation();
      rows[activeIndex].click();
    }
    // Ctrl/Cmd+K while open is a deliberate no-op (modal already visible).
    return;
  }
  // Plain Ctrl+K / Cmd+K only — Shift+K (palette) and Alt+K stay untouched.
  if ((e.key === 'k' || e.key === 'K') && (e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey) {
    e.preventDefault();
    e.stopPropagation();
    openUnifiedSearch();
  }
}

// ── Public API ──

export function openUnifiedSearch(initialQuery = '') {
  ensureDom();
  const q = initialQuery || '';
  if (isOpen) {
    // Re-trigger while open: just re-seed the query and refresh.
    inputEl.value = q;
    syncClearBtn();
    inputEl.focus();
    runSearch();
    return;
  }
  lastFocused = document.activeElement;
  isOpen = true;
  activeTab = 'all';
  renderTabs();
  overlay.classList.remove('lv-us-hidden');
  inputEl.value = q;
  syncClearBtn();
  inputEl.focus();
  if (q) runSearch();
  else renderMessage('Type to search files, chats, notes, docs and projects.');
}

export function closeUnifiedSearch() {
  if (!isOpen || !overlay) return;
  isOpen = false;
  overlay.classList.add('lv-us-hidden');
  clearTimeout(debounceTimer);
  debounceTimer = null;
  searchSeq += 1; // invalidate in-flight fetches
  rows = [];
  activeIndex = -1;
  if (lastFocused && typeof lastFocused.focus === 'function') {
    try { lastFocused.focus(); } catch (_) { /* element went away */ }
  }
  lastFocused = null;
}

export function initUnifiedSearch() {
  if (initialized) return;
  initialized = true;
  // Capture phase on document/window so these run before app.js' bubble
  // click handlers and keyboard-shortcuts.js' bubble keydown handler.
  document.addEventListener('click', onGlobalClick, true);
  window.addEventListener('keydown', onGlobalKeydown, true);
}

window.__lvOpenUnifiedSearch = openUnifiedSearch;

export default initUnifiedSearch;
