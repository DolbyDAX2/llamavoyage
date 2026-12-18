// ============================================
// Voyage — Tier 2 source control (git) panel
// ============================================
// Admin-only git UI on top of routes/git_routes.py:
//
//   GET  /api/git/repos                          → {repos: [{path, name, branch, dirty}]}
//   GET  /api/git/status?repo=…                  → {repo, branch, ahead, behind, staged, unstaged, untracked}
//   GET  /api/git/diff?repo=…&path=…&staged=…    → {diff}
//   GET  /api/git/log?repo=…&limit=20            → {commits: [{hash, short, author, date, subject}]}
//   POST /api/git/stage                          → {repo, paths}
//   POST /api/git/unstage                        → {repo, paths}
//   POST /api/git/commit                         → {repo, message}
//   POST /api/git/pull                           → {repo}
//   POST /api/git/push                           → {repo}
//
// A subtle sidebar Tools entry (#lv-tool-git-btn) and an icon-rail button
// (#lv-rail-git) open a modal with a repo picker, refresh/pull/push, branch +
// ahead/behind badge, staged/unstaged/untracked lists (stage/unstage toggle,
// click-to-view diff), a commit box, and a recent-commits tab.
// window.__lvOpenSourceControl is exposed for the command palette.
// All DOM is built with createElement/textContent — never innerHTML.

const STYLE_ID = 'lv-git-style';
const OVERLAY_ID = 'lv-git-overlay';
const RAIL_BTN_ID = 'lv-rail-git';
const SIDEBAR_BTN_ID = 'lv-tool-git-btn';
const SVG_NS = 'http://www.w3.org/2000/svg';
const HISTORY_LIMIT = 30;

let initialized = false;
let styleInjected = false;
let overlay = null;
let bodyEl = null;
let statusEl = null;
let isOpen = false;
let escapeHandler = null;
let lastFocused = null;

// ── Panel state ──
let repos = [];            // [{path, name, branch, dirty}]
let selectedRepo = '';     // absolute repo path
let statusData = null;     // last /api/git/status payload
let activeTab = 'changes'; // 'changes' | 'history'
let openDiffKey = '';      // '1:path' / '0:path' currently expanded
let busy = false;

// Cached modal nodes (built once)
let repoSelect = null;
let refreshBtn = null;
let pullBtn = null;
let pushBtn = null;
let branchBadge = null;
let syncBadge = null;
let changesTabBtn = null;
let historyTabBtn = null;

// ── Small DOM / fetch helpers (mirrors projects.js conventions) ──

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

function setStatus(text, isError) {
  if (!statusEl) return;
  statusEl.textContent = text || '';
  statusEl.classList.toggle('lv-git-status-error', !!isError);
}

function setBusy(next) {
  busy = !!next;
  const disabled = busy || !selectedRepo;
  [refreshBtn, pullBtn, pushBtn].forEach((btn) => { if (btn) btn.disabled = disabled; });
}

// ── Git branch icon (lucide "git-branch" style) ──

function makeGitIcon(size) {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('width', String(size || 16));
  svg.setAttribute('height', String(size || 16));
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '2');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  const line = document.createElementNS(SVG_NS, 'line');
  line.setAttribute('x1', '6'); line.setAttribute('y1', '3');
  line.setAttribute('x2', '6'); line.setAttribute('y2', '15');
  svg.appendChild(line);
  const c1 = document.createElementNS(SVG_NS, 'circle');
  c1.setAttribute('cx', '18'); c1.setAttribute('cy', '6'); c1.setAttribute('r', '3');
  svg.appendChild(c1);
  const c2 = document.createElementNS(SVG_NS, 'circle');
  c2.setAttribute('cx', '6'); c2.setAttribute('cy', '18'); c2.setAttribute('r', '3');
  svg.appendChild(c2);
  const path = document.createElementNS(SVG_NS, 'path');
  path.setAttribute('d', 'M18 9a9 9 0 0 1-9 9');
  svg.appendChild(path);
  return svg;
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
.lv-git-modal {
  width: min(720px, 94vw); max-height: min(82vh, 820px);
  display: flex; flex-direction: column;
  background: var(--panel); color: var(--fg);
  border: 1px solid var(--border); border-radius: 14px;
  box-shadow: 0 18px 48px rgba(0, 0, 0, 0.45);
  overflow: hidden;
}
.lv-git-head {
  display: flex; align-items: center; justify-content: space-between;
  padding: 12px 16px; border-bottom: 1px solid var(--border);
}
.lv-git-title { font-weight: 600; letter-spacing: 0.01em; }
.lv-git-toolbar {
  display: flex; gap: 8px; align-items: center;
  padding: 10px 16px 0;
}
.lv-git-select {
  flex: 1; min-width: 0;
  padding: 6px 8px; font: inherit; font-size: 0.85rem;
  color: var(--fg); background: var(--bg);
  border: 1px solid var(--border); border-radius: 8px; outline: none;
}
.lv-git-select:focus { border-color: var(--fg); }
.lv-git-btn {
  padding: 5px 12px; font: inherit; font-size: 0.82rem;
  color: var(--fg); background: transparent;
  border: 1px solid var(--border); border-radius: 8px; cursor: pointer;
  white-space: nowrap;
}
.lv-git-btn:hover:not(:disabled) { border-color: var(--fg); }
.lv-git-btn:disabled { opacity: 0.45; cursor: default; }
.lv-git-btn-primary { border-color: var(--fg); }
.lv-git-btn-ghost { border-color: transparent; opacity: 0.75; }
.lv-git-branchrow {
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  padding: 10px 16px 0; font-size: 0.8rem;
}
.lv-git-badge {
  padding: 1px 8px; border: 1px solid var(--border); border-radius: 999px;
  font-size: 0.74rem;
}
.lv-git-badge-sync { opacity: 0.85; }
.lv-git-badge-dirty { color: var(--red); border-color: color-mix(in srgb, var(--red) 45%, var(--border)); }
.lv-git-tabs { display: flex; gap: 6px; padding: 10px 16px 0; }
.lv-git-tab {
  padding: 5px 12px; font: inherit; font-size: 0.82rem; cursor: pointer;
  color: var(--fg); background: transparent;
  border: 1px solid transparent; border-radius: 8px; opacity: 0.7;
}
.lv-git-tab:hover { opacity: 1; }
.lv-git-tab-active { border-color: var(--border); opacity: 1; background: var(--bg); }
.lv-git-body { padding: 10px 16px 14px; overflow-y: auto; }
.lv-git-section-label {
  opacity: 0.6; font-size: 0.72rem; text-transform: uppercase;
  letter-spacing: 0.04em; margin: 10px 0 4px;
}
.lv-git-file-row {
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
  border: 1px solid var(--border); border-radius: 8px;
  padding: 5px 10px; margin-bottom: 5px; cursor: pointer;
  font-size: 0.84rem;
}
.lv-git-file-row:hover { border-color: var(--fg); }
.lv-git-file-path { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; direction: rtl; text-align: left; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.8rem; }
.lv-git-file-actions { flex-shrink: 0; display: flex; gap: 6px; }
.lv-git-mini-btn {
  padding: 2px 9px; font: inherit; font-size: 0.74rem; cursor: pointer;
  color: var(--fg); background: transparent;
  border: 1px solid var(--border); border-radius: 6px;
}
.lv-git-mini-btn:hover:not(:disabled) { border-color: var(--fg); }
.lv-git-mini-btn:disabled { opacity: 0.45; cursor: default; }
.lv-git-diff {
  margin: 6px 0 10px; padding: 10px 12px;
  background: var(--bg); border: 1px solid var(--border); border-radius: 8px;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 0.76rem; line-height: 1.45;
  white-space: pre; overflow: auto; max-height: 280px;
}
.lv-git-commit-row { display: flex; gap: 8px; margin-top: 12px; }
.lv-git-commit-input {
  flex: 1; min-width: 0;
  padding: 8px 10px; font: inherit; font-size: 0.86rem;
  color: var(--fg); background: var(--bg);
  border: 1px solid var(--border); border-radius: 8px; outline: none;
}
.lv-git-commit-input:focus { border-color: var(--fg); }
.lv-git-commit-row .lv-git-btn { flex-shrink: 0; }
.lv-git-commit-row-commit { flex-shrink: 0; }
.lv-git-commit-hint { font-size: 0.74rem; opacity: 0.6; margin-top: 6px; }
.lv-git-log-row {
  display: flex; align-items: baseline; gap: 10px;
  border: 1px solid var(--border); border-radius: 8px;
  padding: 7px 10px; margin-bottom: 6px;
}
.lv-git-log-hash {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 0.76rem; opacity: 0.75; flex-shrink: 0;
}
.lv-git-log-main { min-width: 0; }
.lv-git-log-subject { font-size: 0.85rem; word-break: break-word; }
.lv-git-log-meta { font-size: 0.72rem; opacity: 0.6; }
.lv-git-status { min-height: 1.2em; margin-top: 8px; font-size: 0.8rem; opacity: 0.85; padding: 0 16px 12px; }
.lv-git-status-error { color: var(--red); opacity: 1; }
.lv-git-empty { padding: 18px 0; text-align: center; opacity: 0.6; font-size: 0.85rem; }
#${RAIL_BTN_ID}.lv-git-rail-dim { opacity: 0.7; }
`;
  document.head.appendChild(style);
  styleInjected = true;
}

// ── Rail + sidebar entry points ──

function addRailButton() {
  if (document.getElementById(RAIL_BTN_ID)) return;
  const btn = button('icon-rail-btn lv-git-rail-dim');
  btn.id = RAIL_BTN_ID;
  btn.title = 'Source Control';
  btn.setAttribute('aria-label', 'Source Control');
  btn.appendChild(makeGitIcon(16));
  btn.addEventListener('click', () => openSourceControlModal());

  // Prefer sitting right after the Cookbook; otherwise anywhere in the rail.
  const cookbook = document.getElementById('rail-cookbook');
  if (cookbook && cookbook.parentNode) {
    cookbook.parentNode.insertBefore(btn, cookbook.nextSibling);
    return;
  }
  const rail = document.getElementById('icon-rail');
  if (rail) { rail.appendChild(btn); return; }
  // No rail on this page — the modal stays reachable via window.__lvOpenSourceControl.
}

function addSidebarButton() {
  if (document.getElementById(SIDEBAR_BTN_ID)) return;
  // Prefer right after Projects, else right before Cookbook in the Tools list.
  const projectsBtn = document.getElementById('lv-tool-projects-btn');
  const cookbookBtn = document.getElementById('tool-cookbook-btn');
  const anchor = projectsBtn || cookbookBtn;
  if (!anchor || !anchor.parentNode) return;

  const item = el('div', 'list-item');
  item.id = SIDEBAR_BTN_ID;
  item.setAttribute('role', 'button');
  item.setAttribute('tabindex', '0');
  item.title = 'Source Control';
  const icon = makeGitIcon(14);
  icon.style.flexShrink = '0';
  icon.style.opacity = '0.5';
  item.appendChild(icon);
  item.appendChild(el('span', 'grow', 'Source Control'));
  item.addEventListener('click', () => openSourceControlModal());
  item.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      openSourceControlModal();
    }
  });

  if (projectsBtn && projectsBtn.parentNode) {
    projectsBtn.parentNode.insertBefore(item, projectsBtn.nextSibling);
  } else if (cookbookBtn && cookbookBtn.parentNode) {
    cookbookBtn.parentNode.insertBefore(item, cookbookBtn);
  }
}

// ── Modal construction ──

function buildModal() {
  if (overlay) return;
  overlay = el('div', 'hidden');
  overlay.id = OVERLAY_ID;
  overlay.setAttribute('role', 'dialog');
  overlay.setAttribute('aria-modal', 'true');
  overlay.setAttribute('aria-label', 'Source Control');
  overlay.style.display = 'none'; // inline display carries the state (ID specificity)

  const modal = el('div', 'lv-git-modal');
  modal.tabIndex = -1;

  const head = el('div', 'lv-git-head');
  head.appendChild(el('span', 'lv-git-title', 'Source Control'));
  const closeBtn = button('lv-git-btn lv-git-btn-ghost', '✕');
  closeBtn.setAttribute('aria-label', 'Close source control');
  closeBtn.addEventListener('click', closeSourceControlModal);
  head.appendChild(closeBtn);

  // Toolbar: repo picker + refresh / pull / push
  const toolbar = el('div', 'lv-git-toolbar');
  repoSelect = el('select', 'lv-git-select');
  repoSelect.setAttribute('aria-label', 'Repository');
  repoSelect.addEventListener('change', () => {
    selectedRepo = repoSelect.value || '';
    openDiffKey = '';
    statusData = null;
    loadStatus();
  });
  toolbar.appendChild(repoSelect);

  refreshBtn = button('lv-git-btn', '↻ Refresh');
  refreshBtn.title = 'Reload repo list and status';
  refreshBtn.addEventListener('click', () => { loadRepos(); });
  toolbar.appendChild(refreshBtn);

  pullBtn = button('lv-git-btn', 'Pull');
  pullBtn.title = 'git pull --ff-only';
  pullBtn.addEventListener('click', () => runRemote('pull'));
  toolbar.appendChild(pullBtn);

  pushBtn = button('lv-git-btn', 'Push');
  pushBtn.title = 'git push';
  pushBtn.addEventListener('click', () => runRemote('push'));
  toolbar.appendChild(pushBtn);

  // Branch + ahead/behind badges
  const branchRow = el('div', 'lv-git-branchrow');
  branchBadge = el('span', 'lv-git-badge', '');
  syncBadge = el('span', 'lv-git-badge lv-git-badge-sync', '');
  syncBadge.style.display = 'none';
  branchRow.appendChild(branchBadge);
  branchRow.appendChild(syncBadge);

  // Tabs
  const tabs = el('div', 'lv-git-tabs');
  changesTabBtn = button('lv-git-tab lv-git-tab-active', 'Changes');
  changesTabBtn.addEventListener('click', () => switchTab('changes'));
  historyTabBtn = button('lv-git-tab', 'History');
  historyTabBtn.addEventListener('click', () => switchTab('history'));
  tabs.appendChild(changesTabBtn);
  tabs.appendChild(historyTabBtn);

  bodyEl = el('div', 'lv-git-body');
  statusEl = el('div', 'lv-git-status');
  statusEl.setAttribute('role', 'status');

  modal.appendChild(head);
  modal.appendChild(toolbar);
  modal.appendChild(branchRow);
  modal.appendChild(tabs);
  modal.appendChild(bodyEl);
  modal.appendChild(statusEl);
  overlay.appendChild(modal);
  document.body.appendChild(overlay);

  overlay.addEventListener('click', (event) => {
    if (event.target === overlay) closeSourceControlModal();
  });

  escapeHandler = (event) => {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      closeSourceControlModal();
    }
  };
}

// ── Rendering ──

function renderRepoSelect() {
  repoSelect.textContent = '';
  if (!repos.length) {
    const opt = el('option', null, 'No repositories found');
    opt.value = '';
    repoSelect.appendChild(opt);
    repoSelect.disabled = true;
    return;
  }
  repoSelect.disabled = false;
  repos.forEach((repo) => {
    const label = [repo.name, repo.branch || 'no branch'].join(' · ') + (repo.dirty ? ' •' : '');
    const opt = el('option', null, label);
    opt.value = repo.path;
    opt.title = repo.path;
    repoSelect.appendChild(opt);
  });
  if (selectedRepo && repos.some((r) => r.path === selectedRepo)) {
    repoSelect.value = selectedRepo;
  } else {
    selectedRepo = repos[0].path;
    repoSelect.value = selectedRepo;
  }
}

function renderBranchRow() {
  if (!statusData) {
    branchBadge.textContent = '';
    syncBadge.style.display = 'none';
    return;
  }
  branchBadge.textContent = statusData.branch || 'detached HEAD';
  const parts = [];
  if (statusData.ahead > 0) parts.push(`↑${statusData.ahead}`);
  if (statusData.behind > 0) parts.push(`↓${statusData.behind}`);
  if (parts.length) {
    syncBadge.textContent = parts.join(' ');
    syncBadge.style.display = '';
  } else {
    syncBadge.style.display = 'none';
  }
}

function fileRow(path, actionLabel, onAction, onOpen) {
  const row = el('div', 'lv-git-file-row');
  row.appendChild(el('div', 'lv-git-file-path', path));
  const actions = el('div', 'lv-git-file-actions');
  const actBtn = button('lv-git-mini-btn', actionLabel);
  actBtn.addEventListener('click', (event) => {
    event.stopPropagation();
    onAction(actBtn);
  });
  actions.appendChild(actBtn);
  row.appendChild(actions);
  row.addEventListener('click', () => onOpen(row));
  return row;
}

function emptyMessage(text) {
  return el('div', 'lv-git-empty', text);
}

async function toggleDiff(path, staged, row) {
  const key = `${staged ? '1' : '0'}:${path}`;
  const existing = bodyEl.querySelector('.lv-git-diff');
  if (openDiffKey === key) {
    openDiffKey = '';
    if (existing) existing.remove();
    return;
  }
  if (existing) existing.remove();
  openDiffKey = key;
  const panel = el('div', 'lv-git-diff', 'Loading diff…');
  // Insert right after the clicked file row (fallback: end of the body).
  if (row && row.parentNode) row.parentNode.insertBefore(panel, row.nextSibling);
  else bodyEl.appendChild(panel);
  try {
    const params = new URLSearchParams({ repo: selectedRepo, path });
    if (staged) params.set('staged', 'true');
    const data = await apiFetch(`/api/git/diff?${params.toString()}`);
    if (openDiffKey !== key) return; // user collapsed/moved on while loading
    panel.textContent = (data && data.diff) ? data.diff : '(no diff output — untracked files have no diff yet)';
    panel.scrollTop = panel.scrollHeight;
  } catch (err) {
    if (openDiffKey !== key) return;
    panel.textContent = `Diff failed: ${err.message}`;
  }
}

function renderChanges() {
  bodyEl.textContent = '';
  if (!selectedRepo) {
    bodyEl.appendChild(emptyMessage('No repository selected.'));
    return;
  }
  if (!statusData) {
    bodyEl.appendChild(emptyMessage('Loading status…'));
    return;
  }

  const staged = statusData.staged || [];
  const unstaged = statusData.unstaged || [];
  const untracked = statusData.untracked || [];

  if (!staged.length && !unstaged.length && !untracked.length) {
    bodyEl.appendChild(emptyMessage('Working tree clean — nothing to commit.'));
  }

  if (staged.length) {
    bodyEl.appendChild(el('div', 'lv-git-section-label', `Staged (${staged.length})`));
    staged.forEach((path) => {
      bodyEl.appendChild(fileRow(path, 'Unstage', async (btn) => {
        btn.disabled = true;
        try {
          await apiFetch('/api/git/unstage', { method: 'POST', body: { repo: selectedRepo, paths: [path] } });
          setStatus('');
          await loadStatus();
        } catch (err) {
          btn.disabled = false;
          setStatus(err.message, true);
        }
      }, (row) => toggleDiff(path, true, row)));
    });
  }

  if (unstaged.length) {
    bodyEl.appendChild(el('div', 'lv-git-section-label', `Unstaged (${unstaged.length})`));
    unstaged.forEach((path) => {
      bodyEl.appendChild(fileRow(path, 'Stage', async (btn) => {
        btn.disabled = true;
        try {
          await apiFetch('/api/git/stage', { method: 'POST', body: { repo: selectedRepo, paths: [path] } });
          setStatus('');
          await loadStatus();
        } catch (err) {
          btn.disabled = false;
          setStatus(err.message, true);
        }
      }, (row) => toggleDiff(path, false, row)));
    });
  }

  if (untracked.length) {
    bodyEl.appendChild(el('div', 'lv-git-section-label', `Untracked (${untracked.length})`));
    untracked.forEach((path) => {
      bodyEl.appendChild(fileRow(path, 'Stage', async (btn) => {
        btn.disabled = true;
        try {
          await apiFetch('/api/git/stage', { method: 'POST', body: { repo: selectedRepo, paths: [path] } });
          setStatus('');
          await loadStatus();
        } catch (err) {
          btn.disabled = false;
          setStatus(err.message, true);
        }
      }, (row) => toggleDiff(path, false, row)));
    });
  }

  // Commit box (always available; the server rejects empty messages/nothing staged)
  const commitRow = el('div', 'lv-git-commit-row');
  const commitInput = el('input', 'lv-git-commit-input');
  commitInput.type = 'text';
  commitInput.placeholder = staged.length ? 'Commit message…' : 'Stage files first, then write a message';
  commitInput.setAttribute('aria-label', 'Commit message');
  const commitBtn = button('lv-git-btn lv-git-btn-primary lv-git-commit-row-commit', 'Commit');
  const doCommit = async () => {
    const message = commitInput.value.trim();
    if (!message) { setStatus('Commit message must not be empty.', true); commitInput.focus(); return; }
    commitBtn.disabled = true;
    setStatus('Committing…');
    try {
      await apiFetch('/api/git/commit', { method: 'POST', body: { repo: selectedRepo, message } });
      commitInput.value = '';
      setStatus('Committed.');
      await Promise.all([loadStatus(), loadRepos()]);
    } catch (err) {
      setStatus(err.message, true);
    } finally {
      commitBtn.disabled = false;
    }
  };
  commitBtn.addEventListener('click', doCommit);
  commitInput.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') { event.preventDefault(); doCommit(); }
  });
  commitRow.appendChild(commitInput);
  commitRow.appendChild(commitBtn);
  bodyEl.appendChild(commitRow);
  if (!staged.length) {
    bodyEl.appendChild(el('div', 'lv-git-commit-hint', 'Nothing is staged — use the Stage buttons above first.'));
  }
}

async function renderHistory() {
  bodyEl.textContent = '';
  if (!selectedRepo) {
    bodyEl.appendChild(emptyMessage('No repository selected.'));
    return;
  }
  bodyEl.appendChild(emptyMessage('Loading commits…'));
  try {
    const params = new URLSearchParams({ repo: selectedRepo, limit: String(HISTORY_LIMIT) });
    const data = await apiFetch(`/api/git/log?${params.toString()}`);
    const commits = (data && data.commits) || [];
    bodyEl.textContent = '';
    if (!commits.length) {
      bodyEl.appendChild(emptyMessage('No commits yet.'));
      return;
    }
    commits.forEach((commit) => {
      const row = el('div', 'lv-git-log-row');
      row.appendChild(el('span', 'lv-git-log-hash', commit.short || commit.hash.slice(0, 7)));
      const main = el('div', 'lv-git-log-main');
      main.appendChild(el('div', 'lv-git-log-subject', commit.subject || '(no subject)'));
      const dateText = (commit.date || '').replace('T', ' ').slice(0, 16);
      main.appendChild(el('div', 'lv-git-log-meta', [commit.author, dateText].filter(Boolean).join(' · ')));
      row.appendChild(main);
      bodyEl.appendChild(row);
    });
  } catch (err) {
    bodyEl.textContent = '';
    bodyEl.appendChild(emptyMessage('Could not load commit history.'));
    setStatus(err.message, true);
  }
}

function switchTab(tab) {
  activeTab = tab;
  changesTabBtn.classList.toggle('lv-git-tab-active', tab === 'changes');
  historyTabBtn.classList.toggle('lv-git-tab-active', tab === 'history');
  setStatus('');
  if (tab === 'history') renderHistory();
  else renderChanges();
}

// ── Data loading ──

async function loadStatus() {
  renderBranchRow();
  if (!selectedRepo) {
    statusData = null;
    renderBranchRow();
    if (activeTab === 'history') renderHistory(); else renderChanges();
    return;
  }
  try {
    const params = new URLSearchParams({ repo: selectedRepo });
    statusData = await apiFetch(`/api/git/status?${params.toString()}`);
    setStatus('');
  } catch (err) {
    statusData = null;
    setStatus(err.message, true);
  }
  renderBranchRow();
  if (activeTab === 'history') renderHistory(); else renderChanges();
}

async function loadRepos() {
  setBusy(true);
  setStatus('Scanning for repositories…');
  try {
    const data = await apiFetch('/api/git/repos');
    repos = (data && data.repos) || [];
    renderRepoSelect();
    await loadStatus();
    if (!repos.length) setStatus('No git repositories found in the allowed roots.', true);
  } catch (err) {
    setStatus(err.message, true);
  } finally {
    setBusy(false);
  }
}

async function runRemote(action) {
  if (!selectedRepo || busy) return;
  setBusy(true);
  setStatus(`${action === 'pull' ? 'Pulling' : 'Pushing'}…`);
  try {
    await apiFetch(`/api/git/${action}`, { method: 'POST', body: { repo: selectedRepo } });
    setStatus(action === 'pull' ? 'Pulled.' : 'Pushed.');
    await Promise.all([loadStatus(), loadRepos()]);
  } catch (err) {
    setStatus(err.message, true);
  } finally {
    setBusy(false);
  }
}

// ── Open / close ──

function openSourceControlModal() {
  if (!overlay) buildModal();
  if (isOpen) return;
  isOpen = true;
  lastFocused = document.activeElement;
  overlay.classList.remove('hidden');
  overlay.style.display = '';
  document.addEventListener('keydown', escapeHandler, true);
  activeTab = 'changes';
  openDiffKey = '';
  changesTabBtn.classList.add('lv-git-tab-active');
  historyTabBtn.classList.remove('lv-git-tab-active');
  loadRepos();
  const modal = overlay.querySelector('.lv-git-modal');
  if (modal) setTimeout(() => modal.focus(), 0);
}

function closeSourceControlModal() {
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
 * Initialize the source control panel: inject styles, add the rail button
 * and the sidebar Tools entry. Idempotent per page load.
 */
export function initSourceControl() {
  if (initialized) return;
  initialized = true;
  injectStyle();
  addRailButton();
  addSidebarButton();
}

export { openSourceControlModal, closeSourceControlModal };

// Command palette / shortcut hook (available even before initSourceControl runs).
window.__lvOpenSourceControl = openSourceControlModal;
window.voyageSourceControl = { open: openSourceControlModal, close: closeSourceControlModal };

export default initSourceControl;