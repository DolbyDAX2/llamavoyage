// ============================================
// Voyage — Tier 2 projects manager
// ============================================
// Owner-scoped project CRUD + chat binding on top of routes/project_routes.py:
//
//   GET    /api/projects                        → {projects: [...]}
//   POST   /api/projects                        → create {name, description, cwd, instructions}
//   GET    /api/projects/{id}                   → project + {sessions: [...]}
//   PUT    /api/projects/{id}                   → update (same body as create)
//   DELETE /api/projects/{id}                   → delete project (sessions survive)
//   POST   /api/projects/{id}/sessions          → link  {session_id}
//   DELETE /api/projects/{id}/sessions/{sid}    → unlink
//
// A subtle icon-rail button (next to the Cookbook) opens a modal that lists
// projects, shows a detail view with linked sessions, and offers a
// create/edit form. window.__lvOpenProjects is exposed for the command
// palette / keyboard shortcuts. All DOM is built with
// createElement/textContent — never innerHTML with untrusted strings.

const STYLE_ID = 'lv-projects-style';
const OVERLAY_ID = 'lv-projects-overlay';
const RAIL_BTN_ID = 'lv-rail-projects';
const SIDEBAR_BTN_ID = 'lv-tool-projects-btn';
const SVG_NS = 'http://www.w3.org/2000/svg';
const SNIPPET_LEN = 120;
const SESSION_ID_RE = /^[A-Za-z0-9_-]{1,128}$/;
const NON_CHAT_HASH_RE = /^(document|note|image|email|event|task|skill|research)-/;

let initialized = false;
let styleInjected = false;
let overlay = null;
let bodyEl = null;
let statusEl = null;
let isOpen = false;
let escapeHandler = null;
let lastFocused = null;

// View state: 'list' | 'detail' | 'form'
let view = 'list';
let detailProject = null;   // last GET /api/projects/{id} payload
let editingProject = null;  // null = create mode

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

function snippet(text, max = SNIPPET_LEN) {
  return String(text == null ? '' : text).replace(/\s+/g, ' ').trim().slice(0, max);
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
  statusEl.classList.toggle('lv-projects-status-error', !!isError);
}

// ── Active session resolution (mirrors chat.js/sessions.js conventions) ──

async function importSessionsModule() {
  try {
    return await import('../sessions.js');
  } catch {
    return null; // module not present on this page — degrade gracefully
  }
}

async function resolveSessionId() {
  const cur = window.currentSession;
  if (typeof cur === 'string' && cur) return cur;
  if (cur && typeof cur === 'object' && cur.id) return String(cur.id);

  const mod = await importSessionsModule();
  if (mod && typeof mod.getCurrentSessionId === 'function') {
    const id = mod.getCurrentSessionId();
    if (id) return String(id);
  }

  const row = document.querySelector(
    '.list-item.active-session[data-session-id], .session-item.active[data-session-id]',
  );
  if (row && row.dataset.sessionId) return row.dataset.sessionId;

  try {
    const q = new URLSearchParams(window.location.search).get('session');
    if (q && SESSION_ID_RE.test(q)) return q;
    const hash = String(window.location.hash || '').replace(/^#/, '').trim();
    if (hash && !NON_CHAT_HASH_RE.test(hash) && SESSION_ID_RE.test(hash)) return hash;
  } catch { /* ignore */ }
  return '';
}

async function openSession(id) {
  if (!id) return;
  if (typeof window.switchSession === 'function') {
    window.switchSession(id);
    return;
  }
  const mod = await importSessionsModule();
  if (mod && typeof mod.selectSession === 'function') {
    await mod.selectSession(id, { keepSidebar: true });
    return;
  }
  window.location.href = `/?session=${encodeURIComponent(id)}`;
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
.lv-projects-modal {
  width: min(640px, 94vw); max-height: min(80vh, 760px);
  display: flex; flex-direction: column;
  background: var(--panel); color: var(--fg);
  border: 1px solid var(--border); border-radius: 14px;
  box-shadow: 0 18px 48px rgba(0, 0, 0, 0.45);
  overflow: hidden;
}
.lv-projects-head {
  display: flex; align-items: center; justify-content: space-between;
  padding: 12px 16px; border-bottom: 1px solid var(--border);
}
.lv-projects-title { font-weight: 600; letter-spacing: 0.01em; }
.lv-projects-body { padding: 12px 16px 16px; overflow-y: auto; }
.lv-projects-toolbar { display: flex; gap: 8px; align-items: center; margin-bottom: 10px; }
.lv-projects-btn {
  padding: 5px 12px; font: inherit; font-size: 0.82rem;
  color: var(--fg); background: transparent;
  border: 1px solid var(--border); border-radius: 8px; cursor: pointer;
}
.lv-projects-btn:hover { border-color: var(--fg); }
.lv-projects-btn-primary { border-color: var(--fg); }
.lv-projects-btn-danger { color: var(--red); border-color: color-mix(in srgb, var(--red) 45%, var(--border)); }
.lv-projects-btn-danger:hover { border-color: var(--red); }
.lv-projects-btn-ghost { border-color: transparent; opacity: 0.75; }
.lv-projects-row {
  border: 1px solid var(--border); border-radius: 10px;
  padding: 10px 12px; margin-bottom: 8px; cursor: pointer;
}
.lv-projects-row:hover { border-color: var(--fg); }
.lv-projects-row-name { font-weight: 600; margin-bottom: 2px; }
.lv-projects-row-desc { font-size: 0.82rem; opacity: 0.75; margin-bottom: 6px; word-break: break-word; }
.lv-projects-row-meta { display: flex; align-items: center; gap: 8px; font-size: 0.75rem; opacity: 0.7; }
.lv-projects-badge {
  padding: 1px 8px; border: 1px solid var(--border); border-radius: 999px;
  font-size: 0.72rem;
}
.lv-projects-detail-line { margin: 4px 0; font-size: 0.85rem; word-break: break-word; }
.lv-projects-detail-label { opacity: 0.6; font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.04em; margin-top: 10px; }
.lv-projects-session-row {
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
  border: 1px solid var(--border); border-radius: 10px;
  padding: 8px 10px; margin-bottom: 6px; cursor: pointer;
}
.lv-projects-session-row:hover { border-color: var(--fg); }
.lv-projects-session-main { min-width: 0; }
.lv-projects-session-name { font-size: 0.85rem; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.lv-projects-session-meta { font-size: 0.72rem; opacity: 0.6; }
.lv-projects-field { margin-bottom: 10px; }
.lv-projects-field label { display: block; font-size: 0.75rem; opacity: 0.7; margin-bottom: 4px; }
.lv-projects-input, .lv-projects-textarea {
  width: 100%; box-sizing: border-box;
  padding: 8px 10px; font: inherit; font-size: 0.88rem;
  color: var(--fg); background: var(--bg);
  border: 1px solid var(--border); border-radius: 8px; outline: none;
}
.lv-projects-input:focus, .lv-projects-textarea:focus { border-color: var(--fg); }
.lv-projects-textarea { resize: vertical; min-height: 56px; }
.lv-projects-status { min-height: 1.2em; margin-top: 8px; font-size: 0.8rem; opacity: 0.85; }
.lv-projects-status-error { color: var(--red); opacity: 1; }
.lv-projects-empty { padding: 18px 0; text-align: center; opacity: 0.6; font-size: 0.85rem; }
#${RAIL_BTN_ID}.lv-projects-rail-dim { opacity: 0.7; }
`;
  document.head.appendChild(style);
  styleInjected = true;
}

// ── Rail button ──

function makeRailIcon() {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('width', '16');
  svg.setAttribute('height', '16');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '2');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  const path = document.createElementNS(SVG_NS, 'path');
  path.setAttribute('d', 'M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z');
  svg.appendChild(path);
  return svg;
}

function addRailButton() {
  if (document.getElementById(RAIL_BTN_ID)) return;
  const btn = button('icon-rail-btn lv-projects-rail-dim');
  btn.id = RAIL_BTN_ID;
  btn.title = 'Projects';
  btn.setAttribute('aria-label', 'Projects');
  btn.appendChild(makeRailIcon());
  btn.addEventListener('click', () => openProjectsModal());

  // Prefer sitting right after the Cookbook; otherwise anywhere in the rail.
  const cookbook = document.getElementById('rail-cookbook');
  if (cookbook && cookbook.parentNode) {
    cookbook.parentNode.insertBefore(btn, cookbook.nextSibling);
    return;
  }
  const rail = document.getElementById('icon-rail');
  if (rail) { rail.appendChild(btn); return; }
  // No rail on this page — the modal stays reachable via window.__lvOpenProjects.
}

// ── Modal construction ──

function buildModal() {
  if (overlay) return;
  overlay = el('div', 'hidden');
  overlay.id = OVERLAY_ID;
  overlay.setAttribute('role', 'dialog');
  overlay.setAttribute('aria-modal', 'true');
  overlay.setAttribute('aria-label', 'Projects');
  overlay.style.display = 'none'; // inline display carries the state (ID specificity)

  const modal = el('div', 'lv-projects-modal');
  modal.tabIndex = -1;

  const head = el('div', 'lv-projects-head');
  head.appendChild(el('span', 'lv-projects-title', 'Projects'));
  const closeBtn = button('lv-projects-btn lv-projects-btn-ghost', '✕');
  closeBtn.setAttribute('aria-label', 'Close projects');
  closeBtn.addEventListener('click', closeProjectsModal);
  head.appendChild(closeBtn);

  bodyEl = el('div', 'lv-projects-body');
  statusEl = el('div', 'lv-projects-status');
  statusEl.setAttribute('role', 'status');

  modal.appendChild(head);
  modal.appendChild(bodyEl);
  modal.appendChild(statusEl);
  overlay.appendChild(modal);
  document.body.appendChild(overlay);

  overlay.addEventListener('click', (event) => {
    if (event.target === overlay) closeProjectsModal();
  });

  escapeHandler = (event) => {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      closeProjectsModal();
    }
  };
}

// ── Views ──

function renderList(projects) {
  bodyEl.textContent = '';

  const toolbar = el('div', 'lv-projects-toolbar');
  const newBtn = button('lv-projects-btn lv-projects-btn-primary', '+ New project');
  newBtn.addEventListener('click', () => showForm(null));
  toolbar.appendChild(newBtn);
  bodyEl.appendChild(toolbar);

  if (!projects.length) {
    bodyEl.appendChild(el('div', 'lv-projects-empty', 'No projects yet — create one to group your chats.'));
    return;
  }

  projects.forEach((project) => {
    const row = el('div', 'lv-projects-row');
    row.appendChild(el('div', 'lv-projects-row-name', project.name || 'Untitled'));
    const desc = snippet(project.description);
    if (desc) row.appendChild(el('div', 'lv-projects-row-desc', desc));

    const meta = el('div', 'lv-projects-row-meta');
    meta.appendChild(el('span', 'lv-projects-badge', `${project.session_count || 0} session${project.session_count === 1 ? '' : 's'}`));
    const delBtn = confirmButton('lv-projects-btn lv-projects-btn-danger', 'Delete', 'Confirm?', async (btn) => {
      btn.disabled = true;
      try {
        await apiFetch(`/api/projects/${encodeURIComponent(project.id)}`, { method: 'DELETE' });
        setStatus('');
        await refreshList();
      } catch (err) {
        btn.disabled = false;
        setStatus(err.message, true);
      }
    });
    delBtn.addEventListener('click', (event) => event.stopPropagation());
    meta.appendChild(delBtn);
    row.appendChild(meta);

    row.addEventListener('click', () => showDetail(project.id));
    bodyEl.appendChild(row);
  });
}

function renderDetail(project) {
  bodyEl.textContent = '';

  const toolbar = el('div', 'lv-projects-toolbar');
  const backBtn = button('lv-projects-btn lv-projects-btn-ghost', '← Projects');
  backBtn.addEventListener('click', () => { view = 'list'; refreshList(); });
  toolbar.appendChild(backBtn);
  const editBtn = button('lv-projects-btn', 'Edit');
  editBtn.addEventListener('click', () => showForm(project));
  toolbar.appendChild(editBtn);
  bodyEl.appendChild(toolbar);

  bodyEl.appendChild(el('div', 'lv-projects-row-name', project.name || 'Untitled'));
  if (project.description) {
    bodyEl.appendChild(el('div', 'lv-projects-detail-label', 'Description'));
    bodyEl.appendChild(el('div', 'lv-projects-detail-line', project.description));
  }
  if (project.cwd) {
    bodyEl.appendChild(el('div', 'lv-projects-detail-label', 'Working directory'));
    bodyEl.appendChild(el('div', 'lv-projects-detail-line', project.cwd));
  }
  if (project.instructions) {
    bodyEl.appendChild(el('div', 'lv-projects-detail-label', 'Instructions'));
    bodyEl.appendChild(el('div', 'lv-projects-detail-line', project.instructions));
  }

  bodyEl.appendChild(el('div', 'lv-projects-detail-label', `Linked sessions (${(project.sessions || []).length})`));

  const linkBtn = button('lv-projects-btn', 'Link current chat');
  linkBtn.addEventListener('click', async () => {
    linkBtn.disabled = true;
    try {
      const sid = await resolveSessionId();
      if (!sid) {
        setStatus('No saved chat to link — send a message first.', true);
        return;
      }
      await apiFetch(`/api/projects/${encodeURIComponent(project.id)}/sessions`, {
        method: 'POST',
        body: { session_id: sid },
      });
      setStatus('Chat linked.');
      await showDetail(project.id);
    } catch (err) {
      setStatus(err.message, true);
    } finally {
      linkBtn.disabled = false;
    }
  });
  bodyEl.appendChild(linkBtn);

  const sessions = project.sessions || [];
  if (!sessions.length) {
    bodyEl.appendChild(el('div', 'lv-projects-session-meta', 'No sessions linked yet.'));
  }
  sessions.forEach((s) => {
    const row = el('div', 'lv-projects-session-row');
    const main = el('div', 'lv-projects-session-main');
    main.appendChild(el('div', 'lv-projects-session-name', s.name || 'Untitled chat'));
    main.appendChild(el('div', 'lv-projects-session-meta',
      [s.model, `${s.message_count || 0} msgs`].filter(Boolean).join(' · ')));
    row.appendChild(main);

    const unlinkBtn = button('lv-projects-btn lv-projects-btn-danger', 'Unlink');
    unlinkBtn.addEventListener('click', async (event) => {
      event.stopPropagation();
      unlinkBtn.disabled = true;
      try {
        await apiFetch(`/api/projects/${encodeURIComponent(project.id)}/sessions/${encodeURIComponent(s.id)}`, { method: 'DELETE' });
        setStatus('Chat unlinked.');
        await showDetail(project.id);
      } catch (err) {
        unlinkBtn.disabled = false;
        setStatus(err.message, true);
      }
    });
    row.appendChild(unlinkBtn);

    row.addEventListener('click', () => { openSession(s.id); });
    bodyEl.appendChild(row);
  });
}

function renderForm(project) {
  bodyEl.textContent = '';
  const isEdit = !!project;

  const field = (labelText, input, placeholder) => {
    const wrap = el('div', 'lv-projects-field');
    const label = el('label', null, labelText);
    input.placeholder = placeholder || '';
    wrap.appendChild(label);
    wrap.appendChild(input);
    return wrap;
  };

  const nameInput = el('input', 'lv-projects-input');
  nameInput.type = 'text';
  nameInput.maxLength = 120;
  nameInput.value = isEdit ? (project.name || '') : '';
  const nameField = field('Name', nameInput, 'Project name');

  const descInput = el('textarea', 'lv-projects-textarea');
  descInput.value = isEdit ? (project.description || '') : '';
  const descField = field('Description', descInput, 'What is this project about?');

  const cwdInput = el('input', 'lv-projects-input');
  cwdInput.type = 'text';
  cwdInput.value = isEdit ? (project.cwd || '') : '';
  const cwdField = field('Working directory (optional)', cwdInput, '/path/to/project');

  const instrInput = el('textarea', 'lv-projects-textarea');
  instrInput.value = isEdit ? (project.instructions || '') : '';
  const instrField = field('Instructions (optional)', instrInput, 'Standing guidance for chats in this project');

  const toolbar = el('div', 'lv-projects-toolbar');
  const saveBtn = button('lv-projects-btn lv-projects-btn-primary', isEdit ? 'Save changes' : 'Create project');
  const cancelBtn = button('lv-projects-btn lv-projects-btn-ghost', 'Cancel');
  cancelBtn.addEventListener('click', () => {
    if (isEdit) showDetail(project.id);
    else { view = 'list'; refreshList(); }
  });
  saveBtn.addEventListener('click', async () => {
    const name = nameInput.value.trim();
    if (!name) { setStatus('Project name must not be empty.', true); nameInput.focus(); return; }
    saveBtn.disabled = true;
    const body = {
      name,
      description: descInput.value,
      cwd: cwdInput.value.trim(),
      instructions: instrInput.value,
    };
    try {
      if (isEdit) {
        await apiFetch(`/api/projects/${encodeURIComponent(project.id)}`, { method: 'PUT', body });
        setStatus('Project updated.');
        await showDetail(project.id);
      } else {
        await apiFetch('/api/projects', { method: 'POST', body });
        setStatus('Project created.');
        view = 'list';
        await refreshList();
      }
    } catch (err) {
      saveBtn.disabled = false;
      setStatus(err.message, true);
    }
  });
  toolbar.appendChild(saveBtn);
  toolbar.appendChild(cancelBtn);

  [nameField, descField, cwdField, instrField].forEach((fieldWrap) => {
    bodyEl.appendChild(fieldWrap);
  });
  bodyEl.appendChild(toolbar);
  setTimeout(() => nameInput.focus(), 0);
}

// ── Data loading / view switching ──

async function refreshList() {
  view = 'list';
  setStatus('');
  try {
    const data = await apiFetch('/api/projects');
    renderList((data && data.projects) || []);
  } catch (err) {
    bodyEl.textContent = '';
    bodyEl.appendChild(el('div', 'lv-projects-empty', 'Could not load projects.'));
    setStatus(err.message, true);
  }
}

async function showDetail(projectId) {
  view = 'detail';
  setStatus('');
  try {
    const data = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}`);
    detailProject = data;
    renderDetail(data);
  } catch (err) {
    setStatus(err.message, true);
    view = 'list';
    await refreshList();
  }
}

function showForm(project) {
  view = 'form';
  editingProject = project || null;
  setStatus('');
  renderForm(editingProject);
}

// ── Open / close ──

function openProjectsModal() {
  if (!overlay) buildModal();
  if (isOpen) return;
  isOpen = true;
  lastFocused = document.activeElement;
  overlay.classList.remove('hidden');
  overlay.style.display = '';
  document.addEventListener('keydown', escapeHandler, true);
  view = 'list';
  detailProject = null;
  refreshList();
  const modal = overlay.querySelector('.lv-projects-modal');
  if (modal) setTimeout(() => modal.focus(), 0);
}

function closeProjectsModal() {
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
 * Initialize the projects manager: inject styles and add the rail button.
 * Idempotent per page load.
 */
function addSidebarButton() {
  if (document.getElementById(SIDEBAR_BTN_ID)) return;
  const anchor = document.getElementById('tool-cookbook-btn') || document.getElementById('tool-compare-btn');
  if (!anchor || !anchor.parentNode) return;
  const item = el('div', 'list-item');
  item.id = SIDEBAR_BTN_ID;
  item.setAttribute('role', 'button');
  item.setAttribute('tabindex', '0');
  item.title = 'Projects';
  const icon = makeRailIcon();
  icon.setAttribute('width', '14');
  icon.setAttribute('height', '14');
  icon.style.flexShrink = '0';
  icon.style.opacity = '0.5';
  item.appendChild(icon);
  item.appendChild(el('span', 'grow', 'Projects'));
  item.addEventListener('click', () => openProjectsModal());
  item.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      openProjectsModal();
    }
  });
  anchor.parentNode.insertBefore(item, anchor);
}

export function initProjects() {
  if (initialized) return;
  initialized = true;
  injectStyle();
  addRailButton();
  addSidebarButton();
}

export { openProjectsModal, closeProjectsModal };

// Command palette / shortcut hook (available even before initProjects runs).
window.__lvOpenProjects = openProjectsModal;
window.voyageProjects = { open: openProjectsModal, close: closeProjectsModal };

export default initProjects;