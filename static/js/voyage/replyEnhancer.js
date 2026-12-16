// ============================================
// Voyage — Tier 2 reply enhancer
// ============================================
// Two upgrades for completed AI messages (.msg.msg-ai), both styled in
// custom-theme.css v1.1.0:
//
//  1. Reply cards — fenced JSON blocks (language-choices / -decision /
//     -entity, plus faustus- variants) become interactive .lv-reply-cards:
//     choice buttons stage their text into the composer (NEVER auto-send)
//     and entity summaries render as .lv-entity-card with validated links.
//  2. 3-level fold — long replies get a .lv-fold-pill (Full / Outline / Key)
//     in the .msg-footer driving msg.dataset.lvFold, which the CSS uses to
//     collapse paragraphs/code/lists.
//
// All DOM is built with createElement/textContent — never innerHTML.

const ENHANCED_ATTR = 'lvEnhanced'; // dataset.lvEnhanced
const FOLD_TEXT_LIMIT = 380;
const FOLD_BLOCK_LIMIT = 4;
const BLOCK_TAGS = new Set(['P', 'PRE', 'UL', 'OL', 'H1', 'H2', 'H3', 'H4']);
const LANG_CLASS_RE = /^language-/;
const KIND_ALIASES = new Set(['choices', 'decision', 'entity']);

// ── Helpers ──

function parseJsonSafe(text) {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

function makeButton(className, text) {
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = className;
  btn.textContent = text;
  return btn;
}

/** Toggle that hides the source <pre> until the user asks for it. */
function makeJsonToggle(pre) {
  const toggle = makeButton('lv-json-toggle', 'Show source');
  pre.style.display = 'none';
  toggle.addEventListener('click', () => {
    const hidden = pre.style.display === 'none';
    pre.style.display = hidden ? '' : 'none';
    toggle.textContent = hidden ? 'Hide source' : 'Show source';
  });
  return toggle;
}

function choiceText(option) {
  if (typeof option === 'string') return option.trim();
  if (option && typeof option === 'object') {
    const text = option.text ?? option.label ?? option.title ?? option.value;
    return typeof text === 'string' ? text.trim() : '';
  }
  return '';
}

/** Accepts a bare array or { prompt, options|choices }. */
function normalizeChoiceData(data) {
  if (Array.isArray(data)) {
    return { prompt: '', options: data.map(choiceText).filter(Boolean) };
  }
  if (data && typeof data === 'object') {
    const raw = Array.isArray(data.options) ? data.options
      : (Array.isArray(data.choices) ? data.choices : []);
    return {
      prompt: typeof data.prompt === 'string' ? data.prompt : '',
      options: raw.map(choiceText).filter(Boolean),
    };
  }
  return { prompt: '', options: [] };
}

/** Only http:/https: survive; anything else (javascript:, data:, …) is dropped. */
function safeHttpUrl(value) {
  if (typeof value !== 'string' || !value.trim()) return null;
  try {
    const url = new URL(value.trim(), window.location.href);
    return (url.protocol === 'http:' || url.protocol === 'https:') ? url.href : null;
  } catch {
    return null;
  }
}

// ── Reply cards ──

function renderChoices(pre, data) {
  const { prompt, options } = normalizeChoiceData(data);
  if (!options.length) return;

  const cards = document.createElement('div');
  cards.className = 'lv-reply-cards';
  if (prompt) {
    const promptEl = document.createElement('div');
    promptEl.textContent = prompt;
    cards.appendChild(promptEl);
  }

  const grid = document.createElement('div');
  grid.className = 'lv-choice-grid';
  options.forEach((option) => {
    const btn = makeButton('lv-choice-btn', option);
    // Never auto-send: stage the choice in the composer and hand control back.
    btn.addEventListener('click', () => {
      const composer = document.getElementById('message');
      if (!composer) return;
      const existing = composer.value.trim();
      composer.value = existing ? existing + ' ' + option : option;
      composer.dispatchEvent(new Event('input', { bubbles: true }));
      composer.focus();
    });
    grid.appendChild(btn);
  });
  cards.appendChild(grid);

  const parent = pre.parentNode;
  if (!parent) return;
  parent.insertBefore(cards, pre);
  parent.insertBefore(makeJsonToggle(pre), cards.nextSibling);
}

function renderEntity(pre, data) {
  if (!data || typeof data !== 'object') return;

  const card = document.createElement('div');
  card.className = 'lv-entity-card';

  const appendLine = (value, strong) => {
    if (value == null || value === '') return;
    const line = document.createElement('div');
    if (strong) {
      const strongEl = document.createElement('strong');
      strongEl.textContent = String(value);
      line.appendChild(strongEl);
    } else {
      line.textContent = String(value);
    }
    card.appendChild(line);
  };

  appendLine(data.title, true);
  appendLine(data.subtitle);
  appendLine(data.type);
  appendLine(data.summary);
  appendLine(data.description);

  const href = safeHttpUrl(data.url);
  if (href) {
    const link = document.createElement('a');
    link.href = href;
    link.textContent = href;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    card.appendChild(link);
  }

  const parent = pre.parentNode;
  if (!parent) return;
  parent.insertBefore(card, pre);
  parent.insertBefore(makeJsonToggle(pre), card.nextSibling);
}

// ── 3-level fold ──

function renderFold(msg) {
  const body = msg.querySelector('.body');
  const footer = msg.querySelector('.msg-footer');
  if (!body || !footer) return;
  if (footer.querySelector('.lv-fold-pill')) return; // already folded

  const text = (body.textContent || '').trim();
  let blockCount = 0;
  for (const child of body.children) {
    if (BLOCK_TAGS.has(child.tagName)) blockCount += 1;
  }
  if (text.length <= FOLD_TEXT_LIMIT && blockCount < FOLD_BLOCK_LIMIT) return;

  const lead = body.querySelector('p');
  if (lead) lead.classList.add('lv-fold-lead');

  const pill = document.createElement('span');
  pill.className = 'lv-fold-pill';

  const modes = [
    { value: 'full', label: 'Full' },
    { value: 'outline', label: 'Outline' },
    { value: 'key', label: 'Key' },
  ];
  modes.forEach((mode) => {
    const btn = makeButton('lv-fold-btn' + (mode.value === 'full' ? ' active' : ''), mode.label);
    btn.addEventListener('click', () => {
      if (mode.value === 'full') {
        delete msg.dataset.lvFold; // CSS only collapses on outline/key
      } else {
        msg.dataset.lvFold = mode.value;
      }
      pill.querySelectorAll('.lv-fold-btn').forEach((b) => b.classList.toggle('active', b === btn));
    });
    pill.appendChild(btn);
  });

  footer.appendChild(pill);
}

// ── Per-message enhancement ──

function enhanceMessage(msg) {
  if (msg.dataset[ENHANCED_ATTR]) return;
  if (msg.classList.contains('streaming')) return;
  if (!msg.querySelector('.msg-footer')) return;
  msg.dataset[ENHANCED_ATTR] = '1';

  // Reply cards from structured fenced blocks.
  msg.querySelectorAll('pre > code').forEach((code) => {
    const langClass = (code.className || '').split(/\s+/).find((c) => LANG_CLASS_RE.test(c));
    if (!langClass) return;
    const kind = langClass.replace(LANG_CLASS_RE, '').replace(/^faustus-/, '');
    if (!KIND_ALIASES.has(kind)) return;

    const pre = code.closest('pre');
    if (!pre || !pre.parentNode) return;
    const data = parseJsonSafe(code.textContent || '');
    if (data == null) return;

    if (kind === 'entity') renderEntity(pre, data);
    else renderChoices(pre, data);
  });

  renderFold(msg);
}

function sweep(history) {
  history.querySelectorAll('.msg.msg-ai').forEach((msg) => {
    try {
      enhanceMessage(msg);
    } catch (err) {
      console.error('[voyage] reply enhancer failed', err);
    }
  });
}

/**
 * Initialize the reply enhancer. Idempotent per page load.
 */
export function initReplyEnhancer() {
  const history = document.getElementById('chat-history');
  if (!history) return;

  // Batch mutations: streaming fires class churn constantly, so coalesce into
  // at most one sweep per ~200ms.
  let timer = null;
  const scheduleSweep = () => {
    if (timer) return;
    timer = setTimeout(() => {
      timer = null;
      sweep(history);
    }, 200);
  };

  const observer = new MutationObserver(scheduleSweep);
  observer.observe(history, {
    childList: true,
    subtree: true,
    attributes: true,
    attributeFilter: ['class'],
  });

  sweep(history);
}

export default initReplyEnhancer;