// ============================================
// Voyage — Tier 2 voice loop
// ============================================
// Hands-free conversational turns:
//
//   arm loop → speak → stop the turn with the dual-purpose send button →
//   transcript is submitted → the reply is spoken back → next turn arms.
//
// Hooks:
//   • window.voiceRecorderModule (falls back to the shared ES module import —
//     app.js imports the same URL, so both resolve to one instance)
//   • 'voyage:stt-complete' CustomEvent dispatched by js/voiceRecorder.js
//     once a transcription lands in the composer
//   • window.aiTTSManager for speaking replies back
//
// UI: .lv-voice-loop-btn injected before .send-btn in .chat-input-right,
// plus a .lv-voice-loop-pill status chip in .chat-input-top (both styled in
// custom-theme.css v1.1.0). Shortcuts: Alt+V toggles, Escape (capture phase)
// stops immediately.

import defaultVoiceRecorder from '../voiceRecorder.js';

const LOOP_BTN_CLASS = 'lv-voice-loop-btn';
const LOOP_PILL_CLASS = 'lv-voice-loop-pill';
const SVG_NS = 'http://www.w3.org/2000/svg';
const REPLY_WAIT_TIMEOUT_MS = 10 * 60 * 1000; // hard cap so a stuck stream can't wedge the loop
const AUDIO_WAIT_TIMEOUT_MS = 20000;

let active = false;
let turnBusy = false; // a turn is in flight (submitted; awaiting reply/TTS)
let waitToken = 0;    // invalidates stale reply-wait chains on stop()

// ── Shared helpers ──

function getRecorder() {
  return window.voiceRecorderModule || defaultVoiceRecorder || null;
}

function toast(message) {
  try {
    if (window.uiModule && typeof window.uiModule.showToast === 'function') {
      window.uiModule.showToast(message);
    }
  } catch { /* non-fatal */ }
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

// ── UI ──

function buildLoopIcon() {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('width', '16');
  svg.setAttribute('height', '16');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '1.8');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  svg.setAttribute('aria-hidden', 'true');
  svg.setAttribute('focusable', 'false');

  const add = (tag, attrs) => {
    const node = document.createElementNS(SVG_NS, tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
    svg.appendChild(node);
    return node;
  };

  // Headset: band + two ear cups + a small loop arc underneath.
  add('path', { d: 'M4 14.5V12a8 8 0 0 1 16 0v2.5' });
  add('rect', { x: '2.6', y: '13', width: '4.4', height: '6.8', rx: '2.2' });
  add('rect', { x: '17', y: '13', width: '4.4', height: '6.8', rx: '2.2' });
  add('path', { d: 'M9.6 21.6a2.9 2.9 0 0 0 4.8 0' });
  return svg;
}

function injectUi() {
  const rightBar = document.querySelector('.chat-input-right');
  if (rightBar && !rightBar.querySelector('.' + LOOP_BTN_CLASS)) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = LOOP_BTN_CLASS;
    btn.title = 'Voice Loop (Alt+V)';
    btn.setAttribute('aria-label', 'Voice Loop (Alt+V)');
    btn.setAttribute('aria-pressed', 'false');
    btn.appendChild(buildLoopIcon());
    btn.addEventListener('click', () => toggle());

    const sendBtn = rightBar.querySelector('.send-btn');
    if (sendBtn && sendBtn.parentNode === rightBar) {
      rightBar.insertBefore(btn, sendBtn);
    } else {
      rightBar.appendChild(btn);
    }
  }

  const topBar = document.querySelector('.chat-input-top');
  if (topBar && !topBar.querySelector('.' + LOOP_PILL_CLASS)) {
    const pill = document.createElement('span');
    pill.className = LOOP_PILL_CLASS;
    pill.textContent = 'Voice loop active';
    pill.setAttribute('role', 'status');
    // The theme rule sets display:inline-flex, which would beat the UA
    // [hidden] rule — drive visibility through the inline style instead.
    pill.style.display = 'none';
    topBar.appendChild(pill);
  }
}

function updateUi() {
  const btn = document.querySelector('.' + LOOP_BTN_CLASS);
  if (btn) {
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    btn.title = active ? 'Voice Loop: on (Alt+V or Esc to stop)' : 'Voice Loop (Alt+V)';
  }
  const pill = document.querySelector('.' + LOOP_PILL_CLASS);
  if (pill) pill.style.display = active ? 'inline-flex' : 'none';
}

/** Hand the dual-purpose send button back to its normal state. */
function resetSendBtn() {
  const sendBtn = document.querySelector('.chat-input-right .send-btn');
  if (!sendBtn) return;
  if (typeof window._updateSendBtnIcon === 'function') {
    try { window._updateSendBtnIcon(); return; } catch { /* fall through */ }
  }
  if (sendBtn.dataset.mode === 'recording') {
    sendBtn.classList.remove('recording');
    delete sendBtn.dataset.mode;
  }
}

// ── Turn lifecycle ──

function startTurn() {
  const recorder = getRecorder();
  if (!recorder || !active) return;
  if (typeof recorder.getIsRecording === 'function' && recorder.getIsRecording()) return;

  // Mirror app.js' mic flow so the send button reads as "stop recording"
  // (its click handler then stops this turn).
  const sendBtn = document.querySelector('.chat-input-right .send-btn');
  if (sendBtn) {
    sendBtn.dataset.mode = 'recording';
    sendBtn.classList.add('recording');
    sendBtn.title = 'Stop recording';
  }

  recorder.startRecording(
    // onFileCreated: the recorder could not produce a transcript.
    () => {
      const provider = recorder._sttProvider;
      if (!provider || provider === 'disabled') {
        toast('Voice loop stopped: no STT provider configured.');
        stop();
        return;
      }
      // Transient no-speech turn — re-arm shortly if the loop is still on.
      if (active && !turnBusy) {
        setTimeout(() => { if (active && !turnBusy) startTurn(); }, 900);
      }
    },
    (message) => toast(message),
    (message) => {
      try {
        if (window.uiModule && typeof window.uiModule.showError === 'function') {
          window.uiModule.showError(message);
        }
      } catch { /* non-fatal */ }
    },
  );
}

export function start() {
  if (active) return;
  const recorder = getRecorder();
  if (!recorder) {
    toast('Voice loop unavailable: recorder module missing.');
    return;
  }
  try {
    if (typeof recorder.refreshSttProvider === 'function') recorder.refreshSttProvider();
  } catch { /* stale provider state is handled below */ }

  const provider = recorder._sttProvider;
  if (!provider || provider === 'disabled') {
    toast('Voice loop needs an STT provider — enable one in Settings.');
    return;
  }

  active = true;
  turnBusy = false;
  waitToken += 1;
  updateUi();
  startTurn();
}

export function stop() {
  if (!active) return;
  active = false;
  turnBusy = false;
  waitToken += 1; // any in-flight reply wait becomes stale
  const recorder = getRecorder();
  try {
    if (recorder && typeof recorder.getIsRecording === 'function' && recorder.getIsRecording()) {
      recorder.stopRecording();
    }
  } catch { /* recorder already gone */ }
  try {
    if (window.aiTTSManager && typeof window.aiTTSManager.stop === 'function') {
      window.aiTTSManager.stop();
    }
  } catch { /* non-fatal */ }
  resetSendBtn();
  updateUi();
}

export function toggle() {
  if (active) stop(); else start();
}

export function isActive() {
  return active;
}

// ── Reply wait + speak-back ──

/** Wait until tts.currentAudio exists (server TTS assigns it post-synthesis). */
function waitForAudioElement(tts) {
  return new Promise((resolve) => {
    const started = Date.now();
    const tick = () => {
      if (tts.currentAudio) { resolve(tts.currentAudio); return; }
      if (!active || Date.now() - started > AUDIO_WAIT_TIMEOUT_MS) { resolve(null); return; }
      setTimeout(tick, 120);
    };
    tick();
  });
}

async function speakReply(text) {
  const tts = window.aiTTSManager;
  if (!tts || typeof tts.play !== 'function') return;

  // Streaming TTS may already be voicing this reply — don't restart it.
  let playPromise = null;
  if (!tts.isPlaying) {
    try {
      playPromise = tts.play(text);
    } catch {
      return;
    }
  }

  if (tts.useBrowserTTS) {
    if (playPromise && typeof playPromise.then === 'function') {
      await playPromise.catch(() => { /* TTS failure must not wedge the loop */ });
    }
    return;
  }

  if (playPromise && typeof playPromise.catch === 'function') {
    playPromise.catch(() => { /* TTS failure must not wedge the loop */ });
  }

  // Server TTS: await the audio element's ended/error so the next turn does
  // not talk over the reply.
  const audio = await waitForAudioElement(tts);
  if (!audio || audio.ended) return;
  await new Promise((resolve) => {
    const done = () => {
      audio.removeEventListener('ended', done);
      audio.removeEventListener('error', done);
      resolve();
    };
    audio.addEventListener('ended', done);
    audio.addEventListener('error', done);
  });
}

async function waitForReplyAndSpeak() {
  const token = ++waitToken;
  const history = document.getElementById('chat-history');
  const prior = new Set(history ? Array.from(history.querySelectorAll('.msg-ai')) : []);
  const deadline = Date.now() + REPLY_WAIT_TIMEOUT_MS;
  let target = null;

  while (Date.now() < deadline) {
    if (!active || token !== waitToken) { turnBusy = false; return; }
    if (history) {
      target = Array.from(history.querySelectorAll('.msg-ai')).find((msg) =>
        !prior.has(msg) &&
        !msg.classList.contains('streaming') &&
        ((msg.querySelector('.body') && msg.querySelector('.body').textContent) || '').trim().length > 0
      );
      if (target) break;
    }
    await sleep(300);
  }

  if (!target || !active || token !== waitToken) { turnBusy = false; return; }

  const body = target.querySelector('.body');
  const replyText = ((body ? body.textContent : target.textContent) || '').trim();
  turnBusy = false;

  if (replyText) await speakReply(replyText);

  if (active && token === waitToken) startTurn();
}

// ── Events ──

function handleSttComplete(event) {
  if (!active || turnBusy) return;
  const text = ((event.detail && event.detail.text) || '').trim();
  if (!text) return;

  turnBusy = true;
  resetSendBtn();

  const form = document.getElementById('chat-form');
  if (!form) { turnBusy = false; return; }
  try {
    if (typeof form.requestSubmit === 'function') {
      form.requestSubmit();
    } else {
      form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    }
  } catch (err) {
    console.error('[voyage] voice loop submit failed', err);
    turnBusy = false;
    return;
  }
  waitForReplyAndSpeak();
}

function handleGlobalKeydown(event) {
  if (!event.altKey || event.ctrlKey || event.metaKey) return;
  const key = (event.key || '').toLowerCase();
  if (key === 'v' || event.code === 'KeyV') {
    event.preventDefault();
    toggle();
  }
}

function handleCaptureKeydown(event) {
  // Escape while the loop is armed kills it immediately — capture phase so
  // no overlay/modal Escape cascade sees it first.
  if (active && event.key === 'Escape') {
    event.preventDefault();
    event.stopPropagation();
    stop();
  }
}

/**
 * Initialize the voice loop and expose window.voyageVoiceLoop.
 * Idempotent per page load.
 */
export function initVoiceLoop() {
  injectUi();
  window.voyageVoiceLoop = { toggle, start, stop, isActive };

  window.addEventListener('voyage:stt-complete', handleSttComplete);
  document.addEventListener('keydown', handleGlobalKeydown);
  document.addEventListener('keydown', handleCaptureKeydown, true);
}

export default initVoiceLoop;