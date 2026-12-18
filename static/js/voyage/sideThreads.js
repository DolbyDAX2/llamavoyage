// ============================================
// Voyage — Tier 2 side threads
// ============================================
// Anchored side conversations for the active chat, on top of
// routes/side_thread_routes.py:
//
//   GET    /api/session/{sid}/side-threads               → {threads: [...]}
//   POST   /api/session/{sid}/side-threads               → create
//          {title?, anchor_text?, message_id?, question?} → thread + messages
//   GET    /api/session/{sid}/side-threads/{tid}         → thread + messages
//   DELETE /api/session/{sid}/side-threads/{tid}         → delete thread
//   POST   /api/session/{sid}/side-threads/{tid}/messages→ {content}
//          (server generates the assistant reply)        → {user_message, assistant_message}
//
// A MutationObserver on the chat history appends a subtle "Side thread"
// button to every completed assistant bubble (.msg.msg-ai). Clicking it opens
// a slide-over drawer (right edge) seeded with that reply's text snippet as
// anchor_text; the drawer lists, creates, continues and deletes threads.
// Escape closes the drawer. All DOM is built with createElement/textContent —
// never innerHTML with untrusted strings.

const STYLE_ID = 'lv-sidethreads-style';
const DRAWER_ID = 'lv-sidethreads-drawer';
const THREAD_ATTR = 'lvSideThread'; // dataset marker on enhanced messages
const ANCHOR_MAX = 2000;            // server-side cap
const SNIPPET_PREVIEW = 280;
const SESSION_ID_RE = /^[A-Za-z0-9_-]{1,128}$/;
const NON_CHAT_HASH_RE = /^(document|note|image|email|event|task|skill|research)-/;
const CONTAINER_SELECTORS = ['#chat-history', '#chat-messages', '#messages'];

let initialized = false;
let styleInjected = false;
let container = null;
let drawer = null;
let drawerBody = null;
let drawerStatus = null;
let isOpen = false;
let escapeHandler = null;
let sweepTimer = null;

// Drawer state
let anchor = null;      // { text, messageId } of the reply we anchored to
let activeSessionId = '';
let view = 'list';      // 'list' | 'thread'
let activeThreadId = '';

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

function snippet(text, max = SNIPPET_PREVIEW) {
  return String(text == null ? '' : text).replace(/\s+/g, ' ').trim().slice(0, max);
}

function apiUrl(path) {
  return `${window.location.origin}${path}`;
}

function sessionBase(sid) {
  return `/api/session/${encodeURIComponent(sid)}/side-threads`;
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
  if (!drawerStatus) return;
  drawerStatus.textContent = text || '';
  drawerStatus.classList.toggle('lv-st-status-error', !!isError);
}

function formatDate(value) {
  if (!value) return '';
  try {
    // Server writes naive-UTC ISO strings; append Z so the browser parses UTC.
    const iso = /Z|[+-]\d{2}:?\d{2}$/.test(value) ? value : `${value}Z`;
    return new Date(iso).toLocaleString();
  } catch {
    return String(value);
  }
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

// ── Stylesheet (injected once) ──

function injectStyle() {
  if (styleInjected || document.getElementById(STYLE_ID)) {
    styleInjected = true;
    return;
  }
  const style = el('style');
  style.id = STYLE_ID;
  style.textContent = `
.lv-side-thread-btn {
  margin-left: 8px; padding: 1px 9px;
  font: inherit; font-size: 0.72rem; line-height: 1.5;
  color: var(--fg); background: transparent;
  border: 1px solid var(--border); border-radius: 999px;
  cursor: pointer; opacity: 0.7; vertical-align: middle;
}
.lv-side-thread-btn:hover { opacity: 1; border-color: var(--fg); }
#${DRAWER_ID} {
  position: fixed; right: 0; top: 0; bottom: 0;
  width: min(400px, 92vw); z-index: 330;
  display: flex; flex-direction: column;
  background: var(--panel); color: var(--fg);
  border-left: 1px solid var(--border);
  box-shadow: -14px 0 36px rgba(0, 0, 0, 0.4);
  transform: translateX(105%);
  transition: transform 0.22s ease;
}
#${DRAWER_ID}.open { transform: translateX(0); }
.lv-st-head {
  display: flex; align-items: center; justify-content: space-between;
  padding: 12px 14px; border-bottom: 1px solid var(--border); flex: none;
}
.lv-st-title { font-weight: 600; }
.lv-st-body { flex: 1 1 auto; overflow-y: auto; padding: 12px 14px; }
.lv-st-status { min-height: 1.2em; padding: 0 14px 10px; font-size: 0.8rem; opacity: 0.85; flex: none; }
.lv-st-status-error { color: var(--red); opacity: 1; }
.lv-st-btn {
  padding: 5px 12px; font: inherit; font-size: 0.82rem;
  color: var(--fg); background: transparent;
  border: 1px solid var(--border); border-radius: 8px; cursor: pointer;
}
.lv-st-btn:hover { border-color: var(--fg); }
.lv-st-btn-primary { border-color: var(--fg); }
.lv-st-btn-danger { color: var(--red); border-color: color-mix(in srgb, var(--red) 45%, var(--border)); }
.lv-st-btn-danger:hover { border-color: var(--red); }
.lv-st-btn-ghost { border-color: transparent; opacity: 0.75; }
.lv-st-btn:disabled { opacity: 0.5; cursor: default; }
.lv-st-toolbar { display: flex; gap: 8px; align-items: center; margin-bottom: 10px; }
.lv-st-section-label {
  font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.05em;
  opacity: 0.6; margin: 12px 0 6px;
}
.lv-st-anchor {
  border: 1px solid var(--border); border-left: 3px solid var(--fg);
  border-radius: 8px; padding: 8px 10px; margin-bottom: 10px;
  font-size: 0.8rem; opacity: 0.85;
  white-space: pre-wrap; word-break: break-word;
  max-height: 120px; overflow-y: auto;
}
.lv-st-textarea {
  width: 100%; box-sizing: border-box;
  padding: 8px 10px; font: inherit; font-size: 0.86rem;
  color: var(--fg); background: var(--bg);
  border: 1px solid var(--border); border-radius: 8px; outline: none;
  resize: vertical; min-height: 52px;
}
.lv-st-textarea:focus { border-color: var(--fg); }
.lv-st-thread {
  border: 1px solid var(--border); border-radius: 10px;
  padding: 9px 11px; margin-bottom: 8px; cursor: pointer;
}
.lv-st-thread:hover { border-color: var(--fg); }
.lv-st-thread-title { font-size: 0.86rem; font-weight: 600; word-break: break-word; }
.lv-st-thread-meta { font-size: 0.72rem; opacity: 0.6; margin-top: 3px; }
.lv-st-empty { padding: 16px 0; text-align: center; opacity: 0.6; font-size: 0.85rem; }
.lv-st-msg {
  margin: 8px 0; padding: 8px 10px;
  border: 1px solid var(--border); border-radius: 10px; background: var(--bg);
  font-size: 0.84rem; white-space: pre-wrap; word-break: break-word;
}
.lv-st-msg-user { border-color: color-mix(in srgb, var(--fg) 30%, var(--border)); }
.lv-st-role {
  font-size: 0.68rem; text-transform: uppercase; letter-spacing: 0.05em;
  opacity: 0.55; margin-bottom: 4px;
}
.lv-st-pending { font-size: 0.8rem; opacity: 0.7; font-style: italic; margin: 8px 0; }
`;
  document.head.appendChild(style);
  styleInjected = true;
}

// ── Per-message button ──

function messageAnchorText(msg) {
  const body = msg.querySelector('.body');
  const raw = (body ? body.textContent : msg.textContent) || '';
  return raw.replace(/\s+/g, ' ').trim().slice(0, ANCHOR_MAX);
}

function addSideThreadButton(msg) {
  if (msg.dataset[THREAD_ATTR]) return;
  if (msg.classList.contains('streaming')) return;
  const footer = msg.querySelector('.msg-footer');
  if (!footer && !msg.querySelector('.body')) return; // not a rendered reply yet
  msg.dataset[THREAD_ATTR] = '1';

  const btn = button('lv-side-thread-btn', 'Side thread');
  btn.title = 'Open a side thread about this reply';
  btn.addEventListener('click', (event) => {
    event.stopPropagation();
    openDrawerForMessage(msg);
  });
  if (footer) footer.appendChild(btn);
  else msg.appendChild(btn);
}

function sweep() {
  if (!container) return;
  container.querySelectorAll('.msg.msg-ai').forEach((msg) => {
    try {
      addSideThreadButton(msg);
    } catch (err) {
      console.error('[voyage] side thread button failed', err);
    }
  });
}

const scheduleSweep = () => {
  if (sweepTimer) return;
  sweepTimer = setTimeout(() => {
    sweepTimer = null;
    sweep();
  }, 250);
};

// ── Drawer construction ──

function buildDrawer() {
  if (drawer) return;
  drawer = el('div');
  drawer.id = DRAWER_ID;
  drawer.setAttribute('role', 'complementary');
  drawer.setAttribute('aria-label', 'Side threads');

  const head = el('div', 'lv-st-head');
  head.appendChild(el('span', 'lv-st-title', 'Side threads'));
  const closeBtn = button('lv-st-btn lv-st-btn-ghost', '✕');
  closeBtn.setAttribute('aria-label', 'Close side threads');
  closeBtn.addEventListener('click', closeDrawer);
  head.appendChild(closeBtn);

  drawerBody = el('div', 'lv-st-body');
  drawerStatus = el('div', 'lv-st-status');
  drawerStatus.setAttribute('role', 'status');

  drawer.appendChild(head);
  drawer.appendChild(drawerBody);
  drawer.appendChild(drawerStatus);
  document.body.appendChild(drawer);

  escapeHandler = (event) => {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      closeDrawer();
    }
  };
}

// ── Views ──

function renderComposeSection() {
  const anchorCard = el('div', 'lv-st-anchor');
  anchorCard.textContent = anchor ? anchor.text : '';
  drawerBody.appendChild(el('div', 'lv-st-section-label', 'Anchored from reply'));
  drawerBody.appendChild(anchorCard);

  const questionInput = el('textarea', 'lv-st-textarea');
  questionInput.placeholder = 'First question (optional)…';
  drawerBody.appendChild(questionInput);

  const toolbar = el('div', 'lv-st-toolbar');
  const createBtn = button('lv-st-btn lv-st-btn-primary', 'Create side thread');
  createBtn.addEventListener('click', async () => {
    if (!activeSessionId) {
      setStatus('No active session — open a chat first.', true);
      return;
    }
    createBtn.disabled = true;
    try {
      const created = await apiFetch(sessionBase(activeSessionId), {
        method: 'POST',
        body: {
          anchor_text: anchor ? anchor.text : '',
          message_id: anchor ? (anchor.messageId || '') : '',
          question: questionInput.value.trim(),
        },
      });
      setStatus('');
      questionInput.value = '';
      const tid = created && created.id;
      if (tid) await openThreadView(tid);
      else await refreshThreadList();
    } catch (err) {
      setStatus(err.message, true);
    } finally {
      createBtn.disabled = false;
    }
  });
  toolbar.appendChild(createBtn);
  drawerBody.appendChild(toolbar);
}

function renderThreadCard(thread) {
  const card = el('div', 'lv-st-thread');
  card.appendChild(el('div', 'lv-st-thread-title', thread.title || snippet(thread.anchor_text, 60) || 'Side thread'));
  const meta = [`${thread.message_count || 0} msgs`, formatDate(thread.updated_at || thread.created_at)]
    .filter(Boolean).join(' · ');
  card.appendChild(el('div', 'lv-st-thread-meta', meta));

  const delBtn = confirmButton('lv-st-btn lv-st-btn-danger', 'Delete', 'Confirm?', async (btn) => {
    btn.disabled = true;
    try {
      await apiFetch(`${sessionBase(activeSessionId)}/${encodeURIComponent(thread.id)}`, { method: 'DELETE' });
      setStatus('Thread deleted.');
      await refreshThreadList();
    } catch (err) {
      btn.disabled = false;
      setStatus(err.message, true);
    }
  });
  delBtn.addEventListener('click', (event) => event.stopPropagation());
  card.appendChild(delBtn);

  card.addEventListener('click', () => openThreadView(thread.id));
  return card;
}

async function refreshThreadList() {
  view = 'list';
  drawerBody.textContent = '';
  setStatus('');

  renderComposeSection();

  drawerBody.appendChild(el('div', 'lv-st-section-label', 'Existing threads'));
  if (!activeSessionId) {
    drawerBody.appendChild(el('div', 'lv-st-empty', 'Open a chat to see its side threads.'));
    return;
  }
  try {
    const data = await apiFetch(sessionBase(activeSessionId));
    const threads = (data && data.threads) || [];
    if (!threads.length) {
      drawerBody.appendChild(el('div', 'lv-st-empty', 'No side threads yet for this chat.'));
      return;
    }
    threads.forEach((thread) => drawerBody.appendChild(renderThreadCard(thread)));
  } catch (err) {
    setStatus(err.message, true);
  }
}

function renderThreadMessages(messages) {
  (messages || []).forEach((m) => {
    const bubble = el('div', `lv-st-msg lv-st-msg-${m.role === 'assistant' ? 'assistant' : 'user'}`);
    bubble.appendChild(el('div', 'lv-st-role', m.role === 'assistant' ? 'Assistant' : 'You'));
    bubble.appendChild(el('div', null, m.content || ''));
    drawerBody.appendChild(bubble);
  });
}

async function renderThreadView(threadId) {
  view = 'thread';
  activeThreadId = threadId;
  drawerBody.textContent = '';
  setStatus('');

  const toolbar = el('div', 'lv-st-toolbar');
  const backBtn = button('lv-st-btn lv-st-btn-ghost', '← Threads');
  backBtn.addEventListener('click', refreshThreadList);
  toolbar.appendChild(backBtn);
  const delBtn = confirmButton('lv-st-btn lv-st-btn-danger', 'Delete', 'Confirm?', async (btn) => {
    btn.disabled = true;
    try {
      await apiFetch(`${sessionBase(activeSessionId)}/${encodeURIComponent(threadId)}`, { method: 'DELETE' });
      setStatus('Thread deleted.');
      await refreshThreadList();
    } catch (err) {
      btn.disabled = false;
      setStatus(err.message, true);
    }
  });
  toolbar.appendChild(delBtn);

  try {
    const thread = await apiFetch(`${sessionBase(activeSessionId)}/${encodeURIComponent(threadId)}`);
    drawerBody.appendChild(toolbar);
    drawerBody.appendChild(el('div', 'lv-st-thread-title', thread.title || 'Side thread'));
    if (thread.anchor_text) {
      const anchorCard = el('div', 'lv-st-anchor');
      anchorCard.textContent = snippet(thread.anchor_text);
      drawerBody.appendChild(anchorCard);
    }
    renderThreadMessages(thread.messages);

    const pending = el('div', 'lv-st-pending', 'Waiting for reply…');
    pending.style.display = 'none';
    drawerBody.appendChild(pending);

    const followUp = el('textarea', 'lv-st-textarea');
    followUp.placeholder = 'Ask a follow-up…';
    const toolbar2 = el('div', 'lv-st-toolbar');
    const sendBtn = button('lv-st-btn lv-st-btn-primary', 'Send');
    const doSend = async () => {
      const content = followUp.value.trim();
      if (!content) return;
      sendBtn.disabled = true;
      followUp.disabled = true;
      pending.style.display = '';
      try {
        await apiFetch(`${sessionBase(activeSessionId)}/${encodeURIComponent(threadId)}/messages`, {
          method: 'POST',
          body: { content },
        });
        setStatus('');
        // Re-render from the server: fresh message list + fresh composer.
        await renderThreadView(threadId);
      } catch (err) {
        setStatus(err.message, true);
        pending.style.display = 'none';
        sendBtn.disabled = false;
        followUp.disabled = false;
        followUp.focus();
      }
    };
    sendBtn.addEventListener('click', doSend);
    followUp.addEventListener('keydown', (event) => {
      if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) {
        event.preventDefault();
        doSend();
      }
    });
    toolbar2.appendChild(sendBtn);
    drawerBody.appendChild(followUp);
    drawerBody.appendChild(toolbar2);
  } catch (err) {
    drawerBody.appendChild(toolbar);
    setStatus(err.message, true);
  }
}

async function openThreadView(threadId) {
  if (!activeSessionId) {
    setStatus('No active session — open a chat first.', true);
    return;
  }
  await renderThreadView(threadId);
}

// ── Open / close ──

async function openDrawerForMessage(msg) {
  buildDrawer();
  anchor = {
    text: messageAnchorText(msg),
    messageId: (msg.dataset && msg.dataset.dbId) || '',
  };
  if (!isOpen) {
    isOpen = true;
    drawer.classList.add('open');
    document.addEventListener('keydown', escapeHandler, true);
  }
  setStatus('');
  activeSessionId = await resolveSessionId();
  await refreshThreadList();
}

function closeDrawer() {
  if (!isOpen || !drawer) return;
  isOpen = false;
  drawer.classList.remove('open');
  document.removeEventListener('keydown', escapeHandler, true);
}

// ── Init ──

/**
 * Initialize side threads: inject styles, wire the observer on the chat
 * history container and seed buttons for already-rendered replies.
 * Idempotent per page load.
 */
export function initSideThreads() {
  if (initialized) return;
  initialized = true;
  injectStyle();

  container = null;
  for (const selector of CONTAINER_SELECTORS) {
    const node = document.querySelector(selector);
    if (node) { container = node; break; }
  }
  if (!container) return; // chat UI not present — nothing to enhance

  const observer = new MutationObserver(scheduleSweep);
  observer.observe(container, {
    childList: true,
    subtree: true,
    attributes: true,
    attributeFilter: ['class'],
  });

  sweep();
}

export { openDrawerForMessage, closeDrawer };

window.voyageSideThreads = {
  open: openDrawerForMessage,
  close: closeDrawer,
};

export default initSideThreads;