// ============================================
// Voyage — Tier 2 Brain / Markdown vault
// ============================================
// Owner-scoped Obsidian-style Markdown vault on top of routes/brain_routes.py:
//
//   GET    /api/brain/notes         → {notes: [{slug, title, tags, links,
//                                        size, updated_at}, ...]}
//   GET    /api/brain/notes/{slug}  → {slug, title, content, tags, links,
//                                        backlinks, updated_at}
//   PUT    /api/brain/notes/{slug}  → body {content} (create or overwrite)
//   DELETE /api/brain/notes/{slug}
//   GET    /api/brain/graph         → {nodes: [{id, title, tags, degree}],
//                                        edges: [{source, target}]}
//   POST   /api/brain/sync-notes    → one-way export of DB Note rows
//
// A subtle "Brain" entry in the expanded Tools list (#lv-tool-brain-btn, next
// to All Library / Projects) plus an icon-rail button (#lv-rail-brain) open a
// two-tab modal:
//
//   - Notes tab: note list (+ New, Sync Notes) beside a Markdown editor with
//     Save / Delete (two-step), clickable [[wiki-link]] chips and a backlinks
//     footer. Clicking a link chip opens that note (creating a stub when it
//     does not exist yet — standard wiki behaviour).
//   - Graph tab: lightweight SVG circle layout of notes & [[wiki-link]] edges;
//     clicking a node jumps straight to that note.
//
// Escape closes the modal. window.__lvOpenBrain is exposed for the command
// palette / keyboard shortcuts. All DOM is built with
// createElement/createElementNS/textContent — never innerHTML.

const STYLE_ID = 'lv-brain-style';
const OVERLAY_ID = 'lv-brain-overlay';
const RAIL_BTN_ID = 'lv-rail-brain';
const SIDEBAR_BTN_ID = 'lv-tool-brain-btn';
const SVG_NS = 'http://www.w3.org/2000/svg';

let initialized = false;
let styleInjected = false;
let overlay = null;
let bodyEl = null;
let statusEl = null;
let isOpen = false;
let escapeHandler = null;
let lastFocused = null;

// View state
let activeTab = 'notes';        // 'notes' | 'graph'
let notesCache = [];            // GET /api/brain/notes payload
let currentSlug = '';           // note open in the editor ('' = none)
let currentNote = null;         // GET /api/brain/notes/{slug} payload
let graphCache = null;          // GET /api/brain/graph payload
let tabButtons = {};            // key → button element (active styling)
let panes = {};                 // key → pane element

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

/** Two-step destructive button: first click arms ("Confirm?"), second runs. */
function confirmButton(className, label, confirmLabel, onConfirm) {
  const btn = button(className, label);
  let armed = false;
  let timer = null;
  btn.addEventListener('click', () => {
    if (!armed) {
      armed = true;
      btn.textContent = confirmLabel;
      timer = setTimeout(() => { armed = false; btn.textContent = label; }, 3000);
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
  statusEl.classList.toggle('lv-brain-status-error', !!isError);
}

function newSlug() {
  return `note-${Date.now().toString(36)}${Math.floor(Math.random() * 1296).toString(36).padStart(2, '0')}`;
}

function formatDate(iso) {
  if (!iso) return '';
  try {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
  } catch { return ''; }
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
.lv-brain-modal {
  width: min(880px, 95vw); height: min(80vh, 680px);
  display: flex; flex-direction: column;
  background: var(--panel); color: var(--fg);
  border: 1px solid var(--border); border-radius: 14px;
  box-shadow: 0 18px 48px rgba(0, 0, 0, 0.45);
  overflow: hidden;
}
.lv-brain-head {
  display: flex; align-items: center; justify-content: space-between;
  padding: 10px 16px; border-bottom: 1px solid var(--border);
}
.lv-brain-title { font-weight: 600; letter-spacing: 0.01em; }
.lv-brain-tabs { display: flex; gap: 4px; padding: 8px 16px 0; }
.lv-brain-tab {
  padding: 6px 14px; font: inherit; font-size: 0.84rem;
  color: var(--fg); background: transparent;
  border: 1px solid transparent; border-bottom: none;
  border-radius: 8px 8px 0 0; cursor: pointer; opacity: 0.65;
}
.lv-brain-tab:hover { opacity: 1; }
.lv-brain-tab-active {
  opacity: 1; border-color: var(--border); background: var(--bg);
  margin-bottom: -1px; position: relative; z-index: 1;
}
.lv-brain-body { flex: 1; min-height: 0; border-top: 1px solid var(--border); }
.lv-brain-pane { display: none; height: 100%; }
.lv-brain-pane-active { display: flex; }
/* Notes tab: list | editor split */
.lv-brain-list-pane {
  width: 232px; flex-shrink: 0; display: flex; flex-direction: column;
  border-right: 1px solid var(--border); min-height: 0;
}
.lv-brain-list-tools {
  display: flex; gap: 6px; padding: 10px; border-bottom: 1px solid var(--border);
}
.lv-brain-list { flex: 1; overflow-y: auto; padding: 6px; }
.lv-brain-note-row {
  padding: 8px 10px; border: 1px solid transparent; border-radius: 8px;
  cursor: pointer; margin-bottom: 2px;
}
.lv-brain-note-row:hover { border-color: var(--border); }
.lv-brain-note-row-active { border-color: var(--fg); background: var(--bg); }
.lv-brain-note-row-title {
  font-size: 0.86rem; font-weight: 500;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.lv-brain-note-row-meta {
  display: flex; gap: 6px; align-items: center; margin-top: 3px;
  font-size: 0.72rem; opacity: 0.65;
}
.lv-brain-tag {
  padding: 0 6px; border: 1px solid var(--border); border-radius: 999px;
  font-size: 0.68rem; white-space: nowrap;
}
.lv-brain-editor-pane { flex: 1; display: flex; flex-direction: column; min-width: 0; min-height: 0; }
.lv-brain-editor {
  flex: 1; min-height: 0; width: 100%; box-sizing: border-box;
  padding: 12px 14px; resize: none; border: none; outline: none;
  color: var(--fg); background: var(--bg);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.86rem; line-height: 1.5;
}
.lv-brain-editor:disabled { opacity: 0.55; }
.lv-brain-editor-foot { border-top: 1px solid var(--border); padding: 8px 10px; }
.lv-brain-editor-toolbar { display: flex; gap: 6px; align-items: center; margin-bottom: 6px; }
.lv-brain-links { display: flex; flex-wrap: wrap; gap: 5px; align-items: center; }
.lv-brain-links-label { font-size: 0.72rem; opacity: 0.6; text-transform: uppercase; letter-spacing: 0.04em; }
.lv-brain-link-chip {
  padding: 2px 9px; font: inherit; font-size: 0.76rem;
  color: var(--fg); background: transparent;
  border: 1px solid var(--border); border-radius: 999px; cursor: pointer;
}
.lv-brain-link-chip:hover { border-color: var(--fg); }
.lv-brain-link-chip-missing { opacity: 0.55; border-style: dashed; }
.lv-brain-btn {
  padding: 5px 12px; font: inherit; font-size: 0.8rem;
  color: var(--fg); background: transparent;
  border: 1px solid var(--border); border-radius: 8px; cursor: pointer;
}
.lv-brain-btn:hover { border-color: var(--fg); }
.lv-brain-btn:disabled { opacity: 0.5; cursor: default; }
.lv-brain-btn-primary { border-color: color-mix(in srgb, var(--fg) 60%, var(--border)); }
.lv-brain-btn-danger { color: var(--red); border-color: color-mix(in srgb, var(--red) 45%, var(--border)); }
.lv-brain-btn-danger:hover { border-color: var(--red); }
.lv-brain-btn-ghost { border-color: transparent; opacity: 0.75; }
.lv-brain-status { min-height: 1.2em; padding: 6px 16px 10px; font-size: 0.8rem; opacity: 0.85; }
.lv-brain-status-error { color: var(--red); opacity: 1; }
.lv-brain-empty { padding: 22px 12px; text-align: center; opacity: 0.6; font-size: 0.85rem; }
/* Graph tab */
.lv-brain-graph-pane { align-items: center; justify-content: center; background: var(--bg); }
.lv-brain-graph-svg { width: 100%; height: 100%; display: block; }
.lv-brain-graph-node { cursor: pointer; }
.lv-brain-graph-node circle { fill: var(--panel); stroke: var(--fg); stroke-width: 1.5; }
.lv-brain-graph-node:hover circle { stroke-width: 3; }
.lv-brain-graph-node text { fill: var(--fg); font-size: 11px; }
.lv-brain-graph-edge { stroke: var(--border); stroke-width: 1.5; }
#${RAIL_BTN_ID}.lv-brain-rail-dim { opacity: 0.7; }
`;
  document.head.appendChild(style);
  styleInjected = true;
}

// ── Brain icon (rounded lobes, matches the Memory dock glyph) ──

const BRAIN_PATHS = [
  'M12 5a3 3 0 1 0-5.997.125 4 4 0 0 0-2.526 5.77 4 4 0 0 0 .556 6.588A4 4 0 1 0 12 18Z',
  'M12 5a3 3 0 1 1 5.997.125 4 4 0 0 1 2.526 5.77 4 4 0 0 1-.556 6.588A4 4 0 1 1 12 18Z',
  'M15 13a4.5 4.5 0 0 1-3-4 4.5 4.5 0 0 1-3 4',
];

function makeBrainIcon(size = 16) {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('width', String(size));
  svg.setAttribute('height', String(size));
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '2');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  BRAIN_PATHS.forEach((d) => {
    const path = document.createElementNS(SVG_NS, 'path');
    path.setAttribute('d', d);
    svg.appendChild(path);
  });
  return svg;
}

// ── Rail button + Tools list entry ──

function addRailButton() {
  if (document.getElementById(RAIL_BTN_ID)) return;
  const btn = button('icon-rail-btn lv-brain-rail-dim');
  btn.id = RAIL_BTN_ID;
  btn.title = 'Brain — Markdown notes vault';
  btn.setAttribute('aria-label', 'Brain');
  btn.appendChild(makeBrainIcon());
  btn.addEventListener('click', () => openBrainModal());

  // Prefer sitting right after the Library / Projects entries.
  const rail = document.getElementById('icon-rail');
  const anchor = document.getElementById(RAIL_BTN_ID)
    || document.getElementById('lv-rail-library')
    || document.getElementById('lv-rail-projects')
    || document.getElementById('rail-cookbook');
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
  const libraryBtn = document.getElementById('lv-tool-library-btn');
  const projectsBtn = document.getElementById('lv-tool-projects-btn');
  const anchor = libraryBtn || projectsBtn
    || document.getElementById('tool-archive-btn')
    || document.getElementById('tool-cookbook-btn')
    || document.getElementById('tool-compare-btn');
  if (!anchor || !anchor.parentNode) return;
  const item = el('div', 'list-item');
  item.id = SIDEBAR_BTN_ID;
  item.setAttribute('role', 'button');
  item.setAttribute('tabindex', '0');
  item.title = 'Brain — Markdown notes vault';
  const icon = makeBrainIcon(14);
  icon.style.flexShrink = '0';
  icon.style.opacity = '0.5';
  item.appendChild(icon);
  item.appendChild(el('span', 'grow', 'Brain'));
  item.addEventListener('click', () => openBrainModal());
  item.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      openBrainModal();
    }
  });
  if (libraryBtn || projectsBtn) {
    anchor.parentNode.insertBefore(item, anchor.nextSibling);
  } else {
    anchor.parentNode.insertBefore(item, anchor);
  }
}

// ── Modal construction ──

function buildModal() {
  if (overlay) return;
  overlay = el('div', 'hidden');
  overlay.id = OVERLAY_ID;
  overlay.setAttribute('role', 'dialog');
  overlay.setAttribute('aria-modal', 'true');
  overlay.setAttribute('aria-label', 'Brain');
  overlay.style.display = 'none'; // inline display carries the state (ID specificity)

  const modal = el('div', 'lv-brain-modal');
  modal.tabIndex = -1;

  const head = el('div', 'lv-brain-head');
  head.appendChild(el('span', 'lv-brain-title', 'Brain'));
  const closeBtn = button('lv-brain-btn lv-brain-btn-ghost', '✕');
  closeBtn.setAttribute('aria-label', 'Close brain');
  closeBtn.addEventListener('click', closeBrainModal);
  head.appendChild(closeBtn);

  const tabs = el('div', 'lv-brain-tabs');
  tabButtons = {};
  panes = {};
  [['notes', 'Notes'], ['graph', 'Graph']].forEach(([key, label]) => {
    const tab = button('lv-brain-tab', label);
    tab.addEventListener('click', () => switchTab(key));
    tabButtons[key] = tab;
    tabs.appendChild(tab);
  });

  bodyEl = el('div', 'lv-brain-body');

  const notesPane = el('div', 'lv-brain-pane');
  notesPane.appendChild(buildListPane());
  notesPane.appendChild(buildEditorPane());
  panes.notes = notesPane;

  const graphPane = el('div', 'lv-brain-pane lv-brain-graph-pane');
  panes.graph = graphPane;

  bodyEl.appendChild(notesPane);
  bodyEl.appendChild(graphPane);

  statusEl = el('div', 'lv-brain-status');
  statusEl.setAttribute('role', 'status');

  modal.appendChild(head);
  modal.appendChild(tabs);
  modal.appendChild(bodyEl);
  modal.appendChild(statusEl);
  overlay.appendChild(modal);
  document.body.appendChild(overlay);

  overlay.addEventListener('click', (event) => {
    if (event.target === overlay) closeBrainModal();
  });

  escapeHandler = (event) => {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      closeBrainModal();
    }
  };
}

function buildListPane() {
  const pane = el('div', 'lv-brain-list-pane');

  const tools = el('div', 'lv-brain-list-tools');
  const newBtn = button('lv-brain-btn lv-brain-btn-primary', '+ New');
  newBtn.title = 'Create a new note';
  newBtn.addEventListener('click', () => createNote());
  const syncBtn = button('lv-brain-btn', 'Sync Notes');
  syncBtn.title = 'Export your database notes into the vault (one-way)';
  syncBtn.addEventListener('click', async () => {
    syncBtn.disabled = true;
    setStatus('Syncing…');
    try {
      const data = await apiFetch('/api/brain/sync-notes', { method: 'POST' });
      setStatus(`Synced — exported ${data.exported}, skipped ${data.skipped}.`);
      await refreshNotes();
    } catch (err) {
      setStatus(err.message, true);
    } finally {
      syncBtn.disabled = false;
    }
  });
  tools.appendChild(newBtn);
  tools.appendChild(syncBtn);
  pane.appendChild(tools);

  const list = el('div', 'lv-brain-list');
  list.id = 'lv-brain-note-list';
  pane.appendChild(list);
  return pane;
}

function buildEditorPane() {
  const pane = el('div', 'lv-brain-editor-pane');

  const editor = el('textarea', 'lv-brain-editor');
  editor.id = 'lv-brain-editor';
  editor.placeholder = 'Markdown goes here. Link notes with [[note-slug]] and tag with #tags.';
  editor.spellcheck = false;
  pane.appendChild(editor);

  const foot = el('div', 'lv-brain-editor-foot');
  const toolbar = el('div', 'lv-brain-editor-toolbar');

  const saveBtn = button('lv-brain-btn lv-brain-btn-primary', 'Save');
  saveBtn.id = 'lv-brain-save-btn';
  saveBtn.addEventListener('click', () => saveCurrentNote());
  toolbar.appendChild(saveBtn);

  const delBtn = confirmButton('lv-brain-btn lv-brain-btn-danger', 'Delete', 'Confirm?', async (btn) => {
    if (!currentSlug) return;
    btn.disabled = true;
    try {
      await apiFetch(`/api/brain/notes/${encodeURIComponent(currentSlug)}`, { method: 'DELETE' });
      setStatus('Note deleted.');
      currentSlug = '';
      currentNote = null;
      await refreshNotes();
    } catch (err) {
      btn.disabled = false;
      setStatus(err.message, true);
    }
  });
  delBtn.id = 'lv-brain-delete-btn';
  toolbar.appendChild(delBtn);

  const meta = el('span', 'lv-brain-note-row-meta');
  meta.id = 'lv-brain-editor-meta';
  toolbar.appendChild(meta);
  foot.appendChild(toolbar);

  const links = el('div', 'lv-brain-links');
  links.id = 'lv-brain-links';
  foot.appendChild(links);
  pane.appendChild(foot);
  return pane;
}

// ── Notes rendering ──

function renderNoteList() {
  const list = document.getElementById('lv-brain-note-list');
  if (!list) return;
  list.textContent = '';
  if (!notesCache.length) {
    list.appendChild(el('div', 'lv-brain-empty', 'No notes yet — create one or sync from your database notes.'));
    return;
  }
  notesCache.forEach((note) => {
    const row = el('div', 'lv-brain-note-row');
    if (note.slug === currentSlug) row.classList.add('lv-brain-note-row-active');
    row.appendChild(el('div', 'lv-brain-note-row-title', note.title || note.slug));
    const meta = el('div', 'lv-brain-note-row-meta');
    (note.tags || []).slice(0, 3).forEach((tag) => {
      meta.appendChild(el('span', 'lv-brain-tag', `#${tag}`));
    });
    const date = formatDate(note.updated_at);
    if (date) meta.appendChild(el('span', null, date));
    if ((note.links || []).length) {
      meta.appendChild(el('span', null, `↔ ${note.links.length}`));
    }
    row.appendChild(meta);
    row.addEventListener('click', () => openNote(note.slug));
    list.appendChild(row);
  });
}

function renderEditorLinks() {
  const linksEl = document.getElementById('lv-brain-links');
  if (!linksEl) return;
  linksEl.textContent = '';
  if (!currentNote) return;

  const outLinks = currentNote.links || [];
  if (outLinks.length) {
    linksEl.appendChild(el('span', 'lv-brain-links-label', 'Links'));
    const known = new Set(notesCache.map((n) => n.slug));
    outLinks.forEach((target) => {
      const chip = button('lv-brain-link-chip', `[[${target}]]`);
      if (!known.has(target)) chip.classList.add('lv-brain-link-chip-missing');
      chip.title = known.has(target) ? 'Open note' : 'Create this note';
      chip.addEventListener('click', () => openNote(target, { allowCreate: true }));
      linksEl.appendChild(chip);
    });
  }

  const backlinks = currentNote.backlinks || [];
  if (backlinks.length) {
    linksEl.appendChild(el('span', 'lv-brain-links-label', 'Backlinks'));
    backlinks.forEach((source) => {
      const chip = button('lv-brain-link-chip', source);
      chip.title = 'Open note';
      chip.addEventListener('click', () => openNote(source));
      linksEl.appendChild(chip);
    });
  }
}

function renderEditorMeta() {
  const meta = document.getElementById('lv-brain-editor-meta');
  if (!meta) return;
  meta.textContent = '';
  if (!currentNote) return;
  const date = formatDate(currentNote.updated_at);
  if (date) meta.textContent = `Updated ${date}`;
}

async function refreshNotes() {
  setStatus('');
  try {
    const data = await apiFetch('/api/brain/notes');
    notesCache = (data && data.notes) || [];
  } catch (err) {
    notesCache = [];
    setStatus(err.message, true);
  }
  if (currentSlug && !notesCache.some((n) => n.slug === currentSlug)) {
    currentSlug = '';
    currentNote = null;
  }
  renderNoteList();
  renderEditorLinks();
  renderEditorMeta();
}

async function openNote(slug, { allowCreate = false } = {}) {
  if (!slug) return;
  setStatus('');
  try {
    const data = await apiFetch(`/api/brain/notes/${encodeURIComponent(slug)}`);
    currentSlug = data.slug;
    currentNote = data;
    const editor = document.getElementById('lv-brain-editor');
    if (editor) {
      editor.disabled = false;
      editor.value = data.content || '';
    }
    renderNoteList();
    renderEditorLinks();
    renderEditorMeta();
  } catch (err) {
    if (allowCreate && /404|not found/i.test(err.message || '')) {
      // Wiki behaviour: a link to a not-yet-existing note creates the stub.
      try {
        await apiFetch(`/api/brain/notes/${encodeURIComponent(slug)}`, {
          method: 'PUT', body: { content: '' },
        });
        setStatus(`Created "${slug}".`);
        await refreshNotes();
        await openNote(slug);
        return;
      } catch (createErr) {
        setStatus(createErr.message, true);
        return;
      }
    }
    setStatus(err.message, true);
  }
}

async function createNote() {
  const slug = newSlug();
  try {
    await apiFetch(`/api/brain/notes/${encodeURIComponent(slug)}`, {
      method: 'PUT', body: { content: '' },
    });
    setStatus('New note created — give it a # title and start writing.');
    await refreshNotes();
    await openNote(slug);
    const editor = document.getElementById('lv-brain-editor');
    if (editor) editor.focus();
  } catch (err) {
    setStatus(err.message, true);
  }
}

async function saveCurrentNote() {
  const editor = document.getElementById('lv-brain-editor');
  const saveBtn = document.getElementById('lv-brain-save-btn');
  if (!currentSlug || !editor) {
    setStatus('No note open — create or pick one first.', true);
    return;
  }
  if (saveBtn) saveBtn.disabled = true;
  try {
    const data = await apiFetch(`/api/brain/notes/${encodeURIComponent(currentSlug)}`, {
      method: 'PUT', body: { content: editor.value },
    });
    currentNote = data;
    setStatus('Saved.');
    await refreshNotes();
  } catch (err) {
    setStatus(err.message, true);
  } finally {
    if (saveBtn) saveBtn.disabled = false;
  }
}

// ── Graph tab ──

function renderGraph() {
  const pane = panes.graph;
  if (!pane) return;
  pane.textContent = '';

  const nodes = (graphCache && graphCache.nodes) || [];
  const edges = (graphCache && graphCache.edges) || [];
  if (!nodes.length) {
    pane.appendChild(el('div', 'lv-brain-empty', 'No notes to graph yet.'));
    return;
  }

  const width = 640;
  const height = 440;
  const cx = width / 2;
  const cy = height / 2;
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('class', 'lv-brain-graph-svg');
  svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
  svg.setAttribute('preserveAspectRatio', 'xMidYMid meet');

  // Circle layout; a lone node sits in the centre.
  const positions = new Map();
  const radius = nodes.length === 1 ? 0 : Math.min(185, Math.max(95, nodes.length * 17));
  nodes.forEach((node, idx) => {
    const angle = (2 * Math.PI * idx) / nodes.length - Math.PI / 2;
    positions.set(node.id, {
      x: cx + radius * Math.cos(angle),
      y: cy + radius * Math.sin(angle),
    });
  });

  edges.forEach((edge) => {
    const a = positions.get(edge.source);
    const b = positions.get(edge.target);
    if (!a || !b) return;
    const line = document.createElementNS(SVG_NS, 'line');
    line.setAttribute('class', 'lv-brain-graph-edge');
    line.setAttribute('x1', String(a.x));
    line.setAttribute('y1', String(a.y));
    line.setAttribute('x2', String(b.x));
    line.setAttribute('y2', String(b.y));
    svg.appendChild(line);
  });

  nodes.forEach((node) => {
    const pos = positions.get(node.id);
    if (!pos) return;
    const group = document.createElementNS(SVG_NS, 'g');
    group.setAttribute('class', 'lv-brain-graph-node');
    const r = 9 + Math.min(node.degree || 0, 6) * 1.6;
    const circle = document.createElementNS(SVG_NS, 'circle');
    circle.setAttribute('cx', String(pos.x));
    circle.setAttribute('cy', String(pos.y));
    circle.setAttribute('r', String(r));
    group.appendChild(circle);

    const title = document.createElementNS(SVG_NS, 'title');
    title.textContent = `${node.title || node.id}${node.tags && node.tags.length ? ` — #${node.tags.join(', #')}` : ''}`;
    group.appendChild(title);

    const label = document.createElementNS(SVG_NS, 'text');
    label.setAttribute('x', String(pos.x));
    label.setAttribute('y', String(pos.y + r + 13));
    label.setAttribute('text-anchor', 'middle');
    const text = String(node.title || node.id);
    label.textContent = text.length > 20 ? `${text.slice(0, 19)}…` : text;
    group.appendChild(label);

    group.addEventListener('click', () => {
      switchTab('notes');
      openNote(node.id);
    });
    svg.appendChild(group);
  });

  pane.appendChild(svg);
}

async function loadGraph() {
  try {
    graphCache = await apiFetch('/api/brain/graph');
    renderGraph();
  } catch (err) {
    setStatus(err.message, true);
    graphCache = null;
    renderGraph();
  }
}

// ── Tabs / open / close ──

function switchTab(key) {
  activeTab = key;
  Object.entries(tabButtons).forEach(([tabKey, tab]) => {
    tab.classList.toggle('lv-brain-tab-active', tabKey === key);
  });
  Object.entries(panes).forEach(([paneKey, pane]) => {
    pane.classList.toggle('lv-brain-pane-active', paneKey === key);
  });
  if (key === 'graph') loadGraph();
}

function openBrainModal() {
  if (!overlay) buildModal();
  if (isOpen) return;
  isOpen = true;
  lastFocused = document.activeElement;
  overlay.classList.remove('hidden');
  overlay.style.display = '';
  document.addEventListener('keydown', escapeHandler, true);
  switchTab('notes');
  refreshNotes();
  const modal = overlay.querySelector('.lv-brain-modal');
  if (modal) setTimeout(() => modal.focus(), 0);
}

function closeBrainModal() {
  if (!isOpen || !overlay) return;
  isOpen = false;
  overlay.classList.add('hidden');
  overlay.style.display = 'none';
  document.removeEventListener('keydown', escapeHandler, true);
  if (lastFocused && typeof lastFocused.focus === 'function') {
    try { lastFocused.focus(); } catch { /* element went away */ }
  }
}

// ── Init ──

/**
 * Initialize the Brain vault: inject styles and add the rail + tools-list
 * buttons. Idempotent per page load. The modal itself is built lazily on the
 * first open.
 */
export function initBrain() {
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

export { openBrainModal, closeBrainModal };

// Command palette / shortcut hook (available even before initBrain runs).
window.__lvOpenBrain = openBrainModal;
window.voyageBrain = { open: openBrainModal, close: closeBrainModal };

export default initBrain;