// ============================================
// Voyage — Tier 2 command palette
// ============================================
// Glass command palette (.lv-palette-* in custom-theme.css), opened with
// Ctrl+Shift+K or Alt+K. Ctrl+K is deliberately NOT bound here — it stays
// reserved for the upstream conversation search (js/search-chat.js).
//
// Items are collected dynamically on every open: visible tool views, core
// actions, common slash commands and recent chats. All DOM is built with
// createElement/textContent — never innerHTML with untrusted strings.

const OVERLAY_ID = 'lv-palette-overlay';

const SLASH_COMMANDS = [
  '/compact', '/workspace', '/memory', '/skills', '/model', '/models',
  '/theme', '/settings', '/help', '/todo', '/note', '/research',
];

const MAX_SESSION_ITEMS = 12;

let overlay = null;
let paletteInput = null;
let list = null;
let items = [];
let selectedIndex = -1;
let isOpen = false;
let initialized = false;
let escapeHandler = null;
let lastFocused = null;

// ── Small DOM helpers ──

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

// ── Unified search rendering helpers ──

const UNIFIED_STYLE_ID = 'lv-palette-unified-style';

// One-shot <style> injection for the unified-search rows: divider header,
// two-line hit layout, muted snippet, and <mark> highlight. Colors derive
// from the theme's --fg / --red so light and dark presets both work.
function ensureUnifiedStyles() {
  if (document.getElementById(UNIFIED_STYLE_ID)) return;
  const style = el('style');
  style.id = UNIFIED_STYLE_ID;
  style.textContent = [
    '.lv-palette-section {',
    '  margin-top: 4px;',
    '  padding: 7px 12px 4px;',
    '  border-top: 1px solid var(--lv-glass-border);',
    '  color: color-mix(in srgb, var(--fg) 45%, transparent);',
    '  font-size: 0.66rem;',
    '  letter-spacing: 0.09em;',
    '  text-transform: uppercase;',
    '}',
    '.lv-palette-section:first-child { border-top: none; margin-top: 0; }',
    '.lv-palette-unified-row { flex-direction: column; align-items: stretch; gap: 2px; }',
    '.lv-palette-unified-head { display: flex; align-items: center; gap: 8px; min-width: 0; }',
    '.lv-palette-unified-title { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }',
    '.lv-palette-meta { flex-shrink: 0; font-size: 0.68rem; color: color-mix(in srgb, var(--fg) 50%, transparent); }',
    '.lv-palette-snippet {',
    '  min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;',
    '  font-size: 0.78rem;',
    '  color: color-mix(in srgb, var(--fg) 55%, transparent);',
    '}',
    '.lv-palette-snippet mark {',
    '  background: color-mix(in srgb, var(--red) 24%, transparent);',
    '  color: var(--fg);',
    '  border-radius: 3px;',
    '  padding: 0 1px;',
    '}',
  ].join('\n');
  document.head.appendChild(style);
}

// Fill `container` with `text`, wrapping every case-insensitive occurrence
// of `query` in <mark>. Built purely from text nodes — never innerHTML.
function fillMarkedSnippet(container, text, query) {
  const source = text || '';
  const needle = (query || '').trim();
  if (!needle || !source) { container.textContent = source; return; }
  const lowerSource = source.toLowerCase();
  const lowerNeedle = needle.toLowerCase();
  let idx = lowerSource.indexOf(lowerNeedle);
  if (idx < 0) { container.textContent = source; return; }
  let cursor = 0;
  while (idx >= 0) {
    if (idx > cursor) container.appendChild(document.createTextNode(source.slice(cursor, idx)));
    const mark = document.createElement('mark');
    mark.textContent = source.slice(idx, idx + needle.length);
    container.appendChild(mark);
    cursor = idx + needle.length;
    idx = lowerSource.indexOf(lowerNeedle, cursor);
  }
  if (cursor < source.length) container.appendChild(document.createTextNode(source.slice(cursor)));
}

function isVisible(node) {
  return !!(node && node.getClientRects().length);
}

function itemLabel(node) {
  return (node.textContent || '').replace(/\s+/g, ' ').trim();
}

function clickFirst(selectorList) {
  for (const selector of selectorList) {
    const node = document.querySelector(selector);
    if (node && isVisible(node)) { node.click(); return; }
  }
  // Fallback: first existing node even when off-screen (e.g. hidden rail).
  for (const selector of selectorList) {
    const node = document.querySelector(selector);
    if (node) { node.click(); return; }
  }
}

function insertIntoComposer(text) {
  const composer = document.getElementById('message');
  if (!composer) return;
  const existing = composer.value.trim();
  composer.value = existing ? existing + ' ' + text : text;
  composer.dispatchEvent(new Event('input', { bubbles: true }));
  composer.focus();
}

// ── Item collection (dynamic, every open) ──

function collectItems() {
  const collected = [];

  // Visible tool views — badge "Tool".
  document.querySelectorAll('#tools-section .list-item[id^="tool-"]').forEach((node) => {
    if (!isVisible(node)) return;
    const target = node;
    collected.push({
      label: itemLabel(target) || target.id,
      badge: 'Tool',
      run: () => target.click(),
    });
  });

  // Core actions.
  collected.push(
    { label: 'New Chat', run: () => clickFirst(['#sidebar-new-chat-btn', '#rail-new-session']) },
    { label: 'Projects', badge: 'Voyage', run: () => { if (window.__lvOpenProjects) window.__lvOpenProjects(); } },
    { label: 'Unified Search', badge: 'Ctrl+K', run: () => { if (window.__lvOpenUnifiedSearch) window.__lvOpenUnifiedSearch(); else clickFirst(['#sidebar-search-btn', '#rail-search-btn']); } },
    { label: 'Settings', run: () => clickFirst(['#rail-settings', '#user-bar-settings']) },
    { label: 'Toggle Sidebar', run: () => clickFirst(['#sidebar-toggle-btn', '#hamburger-btn']) },
    { label: 'Toggle Nobody Mode', run: () => clickFirst(['#incognito-btn']) },
    {
      label: 'Toggle Voice Loop',
      run: () => { if (window.voyageVoiceLoop) window.voyageVoiceLoop.toggle(); },
    },
  );

  // Common slash commands — insert into the composer, never auto-send.
  SLASH_COMMANDS.forEach((command) => {
    collected.push({ label: command, run: () => insertIntoComposer(command) });
  });

  // Recent chats (up to 12) — badge "Chat".
  document.querySelectorAll('#session-list .list-item').forEach((node, index) => {
    if (index >= MAX_SESSION_ITEMS) return;
    const target = node;
    collected.push({
      label: itemLabel(target) || 'Chat',
      badge: 'Chat',
      run: () => target.click(),
    });
  });

  return collected;
}

// ── Rendering / selection ──

function setSelected(index) {
  const rows = list.querySelectorAll('.lv-palette-item');
  rows.forEach((row, i) => {
    const active = i === index;
    row.classList.toggle('selected', active);
    row.setAttribute('aria-selected', active ? 'true' : 'false');
    if (active && row.scrollIntoView) row.scrollIntoView({ block: 'nearest' });
  });
  selectedIndex = index;
}

let unifiedSearchTimer = null;
let unifiedSearchSeq = 0;

function appendUnifiedItems(extraItems) {
  if (!isOpen || !extraItems.length) return;
  ensureUnifiedStyles();
  // Subtle divider header before the first unified hit; not selectable.
  if (!list.querySelector('.lv-palette-section')) {
    const header = el('div', 'lv-palette-section', 'Search results');
    header.setAttribute('aria-disabled', 'true');
    list.appendChild(header);
  }
  const baseIdx = items.length;
  extraItems.forEach((item, offset) => {
    items.push(item);
    // Two-line row: title + metadata + badge on line 1, snippet on line 2.
    const row = el('div', 'lv-palette-item lv-palette-unified-row');
    row.setAttribute('role', 'option');

    const head = el('div', 'lv-palette-unified-head');
    head.appendChild(el('span', 'lv-palette-unified-title', item.label));
    const meta = [];
    if (item.matchKind) meta.push(item.matchKind);
    if (item.matchCount > 1) meta.push('(' + item.matchCount + ' matches)');
    if (meta.length) head.appendChild(el('span', 'lv-palette-meta', meta.join(' ')));
    if (item.badge) head.appendChild(el('span', 'lv-palette-badge', item.badge));
    row.appendChild(head);

    if (item.snippet) {
      const snippet = el('div', 'lv-palette-snippet');
      fillMarkedSnippet(snippet, item.snippet, item.query);
      row.appendChild(snippet);
    }

    row.addEventListener('click', () => runItem(baseIdx + offset));
    list.appendChild(row);
  });
}

function scheduleUnifiedSearch(rawQuery) {
  if (unifiedSearchTimer) clearTimeout(unifiedSearchTimer);
  const query = (rawQuery || '').trim();
  if (query.length < 2) return;
  const seq = ++unifiedSearchSeq;
  unifiedSearchTimer = setTimeout(async () => {
    try {
      const res = await fetch('/api/search/all?limit=5&q=' + encodeURIComponent(query), { credentials: 'same-origin' });
      if (!res.ok || seq !== unifiedSearchSeq || !isOpen) return;
      const data = await res.json();
      const grouped = data.results || {};
      const extra = [];
      const pushHit = (hit, badge, run) => {
        extra.push({
          label: hit.title || badge,
          badge,
          run,
          unified: true,
          snippet: hit.snippet || '',
          matchKind: hit.match_kind || '',
          matchCount: Number(hit.match_count) || 0,
          query,
        });
      };
      for (const hit of (grouped.projects || [])) {
        pushHit(hit, 'Project', () => { if (window.__lvOpenProjects) window.__lvOpenProjects(); });
      }
      for (const hit of (grouped.chats || [])) {
        const sid = hit.session_id || hit.id;
        pushHit(hit, 'Chat', async () => {
          try {
            const mod = await import('../sessions.js');
            if (mod && typeof mod.selectSession === 'function') {
              await mod.selectSession(sid, { keepSidebar: true });
              return;
            }
          } catch (_) { /* fall back */ }
          window.location.href = '/?session=' + encodeURIComponent(sid);
        });
      }
      for (const hit of (grouped.notes || [])) {
        pushHit(hit, 'Note', () => clickFirst(['#rail-notes', '#tool-notes-btn']));
      }
      for (const hit of (grouped.documents || [])) {
        pushHit(hit, 'Doc', () => clickFirst(['#rail-documents', '#tool-documents-btn']));
      }
      appendUnifiedItems(extra);
    } catch (_) { /* ignore transient search errors */ }
  }, 180);
}

function render(filter) {
  list.textContent = '';
  const query = (filter || '').trim().toLowerCase();
  items = collectItems().filter((item) => !query || item.label.toLowerCase().includes(query));
  selectedIndex = items.length ? 0 : -1;

  if (!items.length) {
    const empty = el('div', 'lv-palette-item', 'No matches');
    empty.setAttribute('aria-disabled', 'true');
    empty.style.opacity = '0.5';
    empty.style.cursor = 'default';
    list.appendChild(empty);
    scheduleUnifiedSearch(filter);
    return;
  }

  items.forEach((item, index) => {
    const row = el('div', 'lv-palette-item');
    row.setAttribute('role', 'option');
    row.appendChild(el('span', null, item.label));
    if (item.badge) row.appendChild(el('span', 'lv-palette-badge', item.badge));
    row.addEventListener('click', () => runItem(index));
    list.appendChild(row);
  });
  setSelected(selectedIndex);
  scheduleUnifiedSearch(filter);
}

function runItem(index) {
  const item = items[index];
  if (!item) return;
  closePalette();
  // Let the overlay teardown settle before triggering the app action.
  setTimeout(() => {
    try { item.run(); } catch (err) { console.error('[voyage] palette action failed', err); }
  }, 0);
}

// ── Open / close ──

function openPalette() {
  if (isOpen || !overlay) return;
  isOpen = true;
  lastFocused = document.activeElement;
  overlay.classList.remove('hidden');
  overlay.style.display = ''; // inline display would beat the #id rule otherwise
  paletteInput.value = '';
  render('');
  document.addEventListener('keydown', escapeHandler, true);
  setTimeout(() => {
    paletteInput.focus();
    paletteInput.select();
  }, 0);
}

function closePalette() {
  if (!isOpen) return;
  isOpen = false;
  overlay.classList.add('hidden');
  overlay.style.display = 'none';
  document.removeEventListener('keydown', escapeHandler, true);
  if (lastFocused && typeof lastFocused.focus === 'function') {
    try { lastFocused.focus(); } catch { /* element went away */ }
  }
}

function togglePalette() {
  if (isOpen) closePalette(); else openPalette();
}

// ── Keyboard ──

function handleListKeydown(event) {
  if (event.key === 'ArrowDown') {
    event.preventDefault();
    if (items.length) setSelected((selectedIndex + 1) % items.length);
  } else if (event.key === 'ArrowUp') {
    event.preventDefault();
    if (items.length) setSelected((selectedIndex - 1 + items.length) % items.length);
  } else if (event.key === 'Enter') {
    event.preventDefault();
    if (selectedIndex >= 0) runItem(selectedIndex);
  }
}

function handleGlobalKeydown(event) {
  const key = (event.key || '').toLowerCase();
  const isK = key === 'k' || event.code === 'KeyK';
  if (!isK) return;

  const ctrlShiftK = (event.ctrlKey || event.metaKey) && event.shiftKey && !event.altKey;
  const altK = event.altKey && !event.ctrlKey && !event.metaKey;
  // Plain Ctrl+K is intentionally ignored — upstream conversation search owns it.
  if (ctrlShiftK || altK) {
    event.preventDefault();
    togglePalette();
  }
}

// ── Construction ──

function createPalette() {
  overlay = document.getElementById(OVERLAY_ID);
  if (!overlay) {
    overlay = el('div', 'hidden');
    overlay.id = OVERLAY_ID;
    overlay.setAttribute('role', 'dialog');
    overlay.setAttribute('aria-modal', 'true');
    overlay.setAttribute('aria-label', 'Command palette');
    // #lv-palette-overlay is an ID rule (display:flex) — the .hidden class
    // alone loses on specificity, so the inline display carries the state.
    overlay.style.display = 'none';

    const popup = el('div', 'lv-palette-popup');

    paletteInput = el('input', 'lv-palette-input');
    paletteInput.type = 'text';
    paletteInput.placeholder = 'Type a command or search…';
    paletteInput.setAttribute('autocomplete', 'off');
    paletteInput.setAttribute('spellcheck', 'false');
    paletteInput.setAttribute('aria-label', 'Command palette input');

    list = el('div', 'lv-palette-list');
    list.setAttribute('role', 'listbox');

    popup.appendChild(paletteInput);
    popup.appendChild(list);
    overlay.appendChild(popup);
    document.body.appendChild(overlay);
  } else {
    paletteInput = overlay.querySelector('.lv-palette-input');
    list = overlay.querySelector('.lv-palette-list');
  }

  paletteInput.addEventListener('input', () => render(paletteInput.value));
  paletteInput.addEventListener('keydown', handleListKeydown);

  // Backdrop click closes (popup clicks must not).
  overlay.addEventListener('click', (event) => {
    if (event.target === overlay) closePalette();
  });

  escapeHandler = (event) => {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation(); // keep the cascade below from seeing it
      closePalette();
    }
  };

  document.addEventListener('keydown', handleGlobalKeydown);
}

/**
 * Initialize the command palette and expose window.voyagePalette.
 * Idempotent per page load.
 */
export function initCommandPalette() {
  if (initialized) return;
  initialized = true;
  createPalette();
  window.voyagePalette = { open: openPalette, close: closePalette, toggle: togglePalette };
}

export default initCommandPalette;