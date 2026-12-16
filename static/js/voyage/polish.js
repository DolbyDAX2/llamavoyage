// ============================================
// Voyage — Tier 2 ambient polish
// ============================================
// Three additive, idempotent DOM injections + one delegated listener. The
// styling itself lives in custom-theme.css (.lv-aurora-backdrop,
// .lv-welcome-watermark, .lv-spot-active); this module only creates the
// nodes and feeds the pointer spotlight.
//
// Contract:
//   • NEVER reorders or removes existing DOM — the aurora and the welcome
//     watermark are inserted as first children, guarded so a double init
//     (or a re-boot) is a no-op.
//   • The spotlight listener is delegated on document (session list items
//     come and go), passive, rAF-throttled, and skipped entirely under
//     prefers-reduced-motion or a coarse pointer. It NEVER targets .modal.
//   • Zero external dependencies; safe to load before/after app boot.

// Surfaces that receive the pointer sheen. Deliberately excludes .modal:
// the frosted wrapper must never pick up Voyage surfaces (see
// tests/test_voyage_version_and_modal.py).
const SPOT_SELECTOR = [
  '.chat-input-bar',
  '.admin-card',
  '.lv-choice-btn',
  '.lv-entity-card',
  '.sidebar .list-item',
  '.incognito-btn',
].join(', ');

// The LlamaVoyage silhouette, verbatim from index.html's .welcome-boat
// (viewBox 0 0 32 32). currentColor drives the fill/stroke (the theme sets
// color: var(--red)); the eye cutout stays --bg so it reads as a hole.
const WATERMARK_SVG =
  '<svg viewBox="0 0 32 32" aria-hidden="true" focusable="false">' +
  '<path d="M10.5 21.5L10.5 15C10.5 11 12.6 9 15.8 9L21.2 9C23.9 9 25.2 10.4 25.2 12.2C25.2 14 23.8 15.2 21.2 15.2L17.2 15.2L17.2 21.5Q13.8 22.3 10.5 21.5Z" fill="currentColor"/>' +
  '<path d="M12.6 10.2C12.2 6.8 12.9 4.7 14 4.7C14.9 4.7 15.4 6.7 15.2 9.4Z" fill="currentColor" opacity="0.62"/>' +
  '<path d="M15.6 9.4C15.6 6 16.4 3.9 17.5 3.9C18.5 3.9 18.8 6.1 18.4 9.2Z" fill="currentColor"/>' +
  '<circle cx="21.2" cy="11.8" r="1.1" fill="var(--bg)"/>' +
  '<path d="M24.4 4.2L25.1 6.1L27 6.8L25.1 7.5L24.4 9.4L23.7 7.5L21.8 6.8L23.7 6.1Z" fill="currentColor" opacity="0.85"/>' +
  '<path d="M5.5 26.2Q11.5 23.6 16.5 26.2T26.5 25.6" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/>' +
  '</svg>';

/** True when the user asked for less motion (or never answers). */
function prefersReducedMotion() {
  return typeof window.matchMedia === 'function' &&
    window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

/** True for touch-primary devices — the sheen would never settle. */
function hasCoarsePointer() {
  return typeof window.matchMedia === 'function' &&
    window.matchMedia('(pointer: coarse)').matches;
}

/** 2-blob ambient aurora as the first child of #chat-container. */
function ensureAurora(chatContainer) {
  if (chatContainer.querySelector('.lv-aurora-backdrop')) return;
  const backdrop = document.createElement('div');
  backdrop.className = 'lv-aurora-backdrop';
  backdrop.setAttribute('aria-hidden', 'true');
  backdrop.innerHTML = '<span></span><span></span>';
  chatContainer.insertBefore(backdrop, chatContainer.firstChild);
}

/** Focal LlamaVoyage watermark as the first child of #welcome-screen. */
function ensureWatermark(welcomeScreen) {
  if (welcomeScreen.querySelector('.lv-welcome-watermark')) return;
  const watermark = document.createElement('div');
  watermark.className = 'lv-welcome-watermark';
  watermark.setAttribute('aria-hidden', 'true');
  watermark.innerHTML = WATERMARK_SVG;
  welcomeScreen.insertBefore(watermark, welcomeScreen.firstChild);
}

/**
 * Delegated pointer spotlight. One document-level pointermove feeds a
 * rAF-throttled applier: the closest matching surface gets --lv-mx/--lv-my
 * (px relative to the element) and .lv-spot-active; everything else is
 * cleaned up on element switch, pointerleave (leaving the window) or blur.
 */
function initSpotlight() {
  if (prefersReducedMotion() || hasCoarsePointer()) return;

  let current = null;
  let pendingEvent = null;
  let rafScheduled = false;

  function setSpotVars(el, event) {
    const rect = el.getBoundingClientRect();
    el.style.setProperty('--lv-mx', `${event.clientX - rect.left}px`);
    el.style.setProperty('--lv-my', `${event.clientY - rect.top}px`);
  }

  function clearSpot() {
    if (current) {
      current.classList.remove('lv-spot-active');
      current = null;
    }
  }

  function apply() {
    rafScheduled = false;
    const event = pendingEvent;
    pendingEvent = null;
    if (!event) return;

    const target = event.target;
    if (!target || typeof target.closest !== 'function') {
      clearSpot();
      return;
    }
    // The selector list deliberately never contains .modal — the bare
    // frosted wrapper must not pick up Voyage surfaces. Admin cards that
    // happen to live inside a modal are fine (they are the card, not the
    // modal wrapper).
    const el = target.closest(SPOT_SELECTOR);
    if (current && !current.isConnected) {
      current = null; // session list re-rendered — drop the stale handle
    }
    if (el === current) {
      if (current) setSpotVars(current, event);
      return;
    }
    clearSpot();
    if (el) {
      current = el;
      setSpotVars(el, event);
      el.classList.add('lv-spot-active');
    }
  }

  document.addEventListener('pointermove', (event) => {
    pendingEvent = event;
    if (!rafScheduled) {
      rafScheduled = true;
      requestAnimationFrame(apply);
    }
  }, { passive: true });

  document.addEventListener('pointerleave', clearSpot);
  window.addEventListener('blur', clearSpot);
}

/**
 * Initialize the ambient polish layer. Idempotent per page load.
 */
export function initPolish() {
  const chatContainer = document.getElementById('chat-container');
  if (chatContainer) ensureAurora(chatContainer);

  const welcomeScreen = document.getElementById('welcome-screen');
  if (welcomeScreen) ensureWatermark(welcomeScreen);

  initSpotlight();
}

export default initPolish;