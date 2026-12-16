// ============================================
// Voyage — Tier 2 theme bridge
// ============================================
// Mirrors the active Voyage recipe onto <html> so custom-theme.css v1.1.0
// can switch between its three recipes:
//
//   html[data-voyage-scheme="dark"|"light"]  — canvas lightness recipe
//   html[data-voyage-custom="brand"|"preset"] — brand vs. user-preset
//
// The scheme is derived from the computed --bg lightness (HSL L >= 50 →
// light), the custom mode from the persisted theme name in localStorage
// ('odysseus-theme', safe-JSON-parsed for .name). Writes are change-guarded
// because a MutationObserver on <html style> re-runs the derivation — an
// unconditional write would loop.

const LS_THEME_KEY = 'odysseus-theme';

/**
 * Parse a CSS color token into [r, g, b] (0-255).
 * Supports #rrggbb, #rgb and rgb()/rgba() (with or without spaces).
 * Returns null for anything unparseable.
 */
function parseColorToRgb(raw) {
  if (!raw) return null;
  const value = String(raw).trim().toLowerCase();

  const hex = value.match(/^#([0-9a-f]{3}|[0-9a-f]{6})$/);
  if (hex) {
    let digits = hex[1];
    if (digits.length === 3) {
      digits = digits[0] + digits[0] + digits[1] + digits[1] + digits[2] + digits[2];
    }
    const num = parseInt(digits, 16);
    return [(num >> 16) & 255, (num >> 8) & 255, num & 255];
  }

  const rgb = value.match(/^rgba?\(\s*([\d.]+)(?:%?)\s*[,\s]\s*([\d.]+)(?:%?)\s*[,\s]\s*([\d.]+)(?:%?)/);
  if (rgb) {
    const clamp = (n) => Math.max(0, Math.min(255, Math.round(parseFloat(n))));
    return [clamp(rgb[1]), clamp(rgb[2]), clamp(rgb[3])];
  }

  return null;
}

/** HSL-style lightness (max+min)/2 as a 0-100 percentage. */
function lightnessPercent(rgb) {
  const max = Math.max(rgb[0], rgb[1], rgb[2]);
  const min = Math.min(rgb[0], rgb[1], rgb[2]);
  return ((max + min) / 2 / 255) * 100;
}

/** Read the persisted theme name from localStorage (never throws). */
function readThemeName() {
  try {
    const raw = localStorage.getItem(LS_THEME_KEY);
    if (!raw) return '';
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed.name === 'string' ? parsed.name : '';
  } catch {
    return '';
  }
}

/** Build the LlamaVoyage SVG favicon data-URI tinted with the active accent. */
function buildVoyageFaviconHref(accent, eyeCutout) {
  const svg =
    `<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'>` +
    `<path d='M10.5 21.5L10.5 15C10.5 11 12.6 9 15.8 9L21.2 9C23.9 9 25.2 10.4 25.2 12.2C25.2 14 23.8 15.2 21.2 15.2L17.2 15.2L17.2 21.5Q13.8 22.3 10.5 21.5Z' fill='${accent}'/>` +
    `<path d='M12.6 10.2C12.2 6.8 12.9 4.7 14 4.7C14.9 4.7 15.4 6.7 15.2 9.4Z' fill='${accent}' opacity='0.62'/>` +
    `<path d='M15.6 9.4C15.6 6 16.4 3.9 17.5 3.9C18.5 3.9 18.8 6.1 18.4 9.2Z' fill='${accent}'/>` +
    `<circle cx='21.2' cy='11.8' r='1.1' fill='${eyeCutout}'/>` +
    `<path d='M24.4 4.2L25.1 6.1L27 6.8L25.1 7.5L24.4 9.4L23.7 7.5L21.8 6.8L23.7 6.1Z' fill='${accent}' opacity='0.85'/>` +
    `<path d='M5.5 26.2Q11.5 23.6 16.5 26.2T26.5 25.6' fill='none' stroke='${accent}' stroke-width='2.2' stroke-linecap='round'/>` +
    `</svg>`;
  return 'data:image/svg+xml,' + encodeURIComponent(svg);
}

/**
 * Keep the browser tab favicon on the LlamaVoyage llama+wave mark when on
 * the main chat route (theme.js overwrites it with the boat SVG).
 */
function syncVoyageFavicon(root) {
  const link = document.querySelector("link[rel='icon']");
  if (!link) return;
  const href = link.getAttribute('href') || '';
  const isDefaultRoute = window.location.pathname === '/' || window.location.pathname === '';
  const hasBoatSvg = href.includes('M16%204L16%2022L6%2022Z') || href.includes('M16 4L16 22L6 22Z');
  if (!isDefaultRoute && !hasBoatSvg) return;

  const cs = getComputedStyle(root);
  const accent = (cs.getPropertyValue('--red') || '').trim() || '#7c5cf6';
  const bg = (cs.getPropertyValue('--bg') || '').trim() || '#0d0e15';
  const target = buildVoyageFaviconHref(accent, bg);
  if (href !== target) link.setAttribute('href', target);
}

/**
 * Initialize the theme bridge. Idempotent per page load.
 */
export function initThemeBridge() {
  const root = document.documentElement;
  if (!root) return;

  const apply = () => {
    const bgRgb = parseColorToRgb(getComputedStyle(root).getPropertyValue('--bg'));
    const scheme = bgRgb && lightnessPercent(bgRgb) >= 50 ? 'light' : 'dark';
    const name = readThemeName();
    const custom = (!name || name === 'voyage' || name === 'dark' || name === 'light') ? 'brand' : 'preset';

    // Only mutate when the value actually changes — the style observer below
    // re-runs apply(), so blind writes would create an observer loop.
    if (root.dataset.voyageScheme !== scheme) root.dataset.voyageScheme = scheme;
    if (root.dataset.voyageCustom !== custom) root.dataset.voyageCustom = custom;
    if (root.style.colorScheme !== scheme) root.style.colorScheme = scheme;
    syncVoyageFavicon(root);
  };

  apply();

  // theme.js applies the active recipe as INLINE styles on <html> (even on
  // first run), so watch inline-style churn and re-derive from it.
  const styleObserver = new MutationObserver(() => apply());
  styleObserver.observe(root, { attributes: true, attributeFilter: ['style'] });

  const iconLink = document.querySelector("link[rel='icon']");
  if (iconLink) {
    const iconObserver = new MutationObserver(() => syncVoyageFavicon(root));
    iconObserver.observe(iconLink, { attributes: true, attributeFilter: ['href'] });
  }

  // Theme changes made in another tab.
  window.addEventListener('storage', (event) => {
    if (!event.key || event.key === LS_THEME_KEY) apply();
  });
}

export default initThemeBridge;