// ============================================
// Voyage — Tier 2 sidebar rail indicator
// ============================================
// A 10px violet node (.lv-rail-indicator, styled in custom-theme.css) that
// rides the sidebar spine and springs to the active list item. The node is
// appended inside .sidebar-inner and moved with an inline transform — the
// spring transition and breathing ring are pure CSS.
//
// Contract: NEVER alters, reorders or removes existing .list-item DOM nodes.
// Only the indicator element is created/touched by this module.

const INDICATOR_CLASS = 'lv-rail-indicator';
const NODE_SIZE = 10; // px — matches .lv-rail-indicator height in the theme

function getSidebarInner() {
  return document.querySelector('.sidebar .sidebar-inner');
}

/** Active view: a tool section item (.active) or the current chat session. */
function getActiveItem() {
  const inner = getSidebarInner();
  if (inner) {
    const activeTool = inner.querySelector('.list-item.active');
    if (activeTool) return activeTool;
  }
  return document.querySelector('#sessions-section .list-item.active-session');
}

function railIsCollapsed() {
  const root = document.documentElement;
  return root.classList.contains('ody-sidebar-mini') || root.classList.contains('ody-sidebar-off');
}

function ensureIndicator(inner) {
  let indicator = inner.querySelector('.' + INDICATOR_CLASS);
  if (!indicator) {
    indicator = document.createElement('div');
    indicator.className = INDICATOR_CLASS;
    indicator.setAttribute('aria-hidden', 'true');
    inner.appendChild(indicator);
  }
  return indicator;
}

/**
 * Initialize the rail indicator. Idempotent per page load.
 */
export function initRailIndicator() {
  const inner = getSidebarInner();
  if (!inner) return;

  const indicator = ensureIndicator(inner);

  const update = () => {
    const active = getActiveItem();
    const hidden = railIsCollapsed() || !inner.offsetParent || !active || !active.offsetParent;

    if (hidden) {
      indicator.style.opacity = '0';
      return;
    }

    const rect = active.getBoundingClientRect();
    const innerRect = inner.getBoundingClientRect();
    const y = rect.top - innerRect.top + inner.scrollTop + (rect.height - NODE_SIZE) / 2;
    indicator.style.transform = `translateY(${y}px)`;
    indicator.style.opacity = '1';
  };

  // Class/childList churn inside the rail: .active moves between tool items,
  // .active-session jumps between chats, sessions re-render.
  const domObserver = new MutationObserver(() => update());
  domObserver.observe(inner, {
    attributes: true,
    attributeFilter: ['class'],
    childList: true,
    subtree: true,
  });

  // Geometry changes: sidebar drag-resize, section collapse, font settle.
  if (typeof ResizeObserver !== 'undefined') {
    const resizeObserver = new ResizeObserver(() => update());
    resizeObserver.observe(inner);
  }
  inner.addEventListener('scroll', update, { passive: true });

  // Sidebar mini/off flips live on <html>.
  const rootObserver = new MutationObserver(() => update());
  rootObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['class'] });

  // Clicks switch the active view — settle one frame after upstream handlers.
  document.addEventListener('click', () => {
    requestAnimationFrame(update);
  }, true);

  update();
}

export default initRailIndicator;