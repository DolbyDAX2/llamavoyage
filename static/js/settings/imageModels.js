// Image-model settings panel.
// Extracted verbatim from static/js/settings.js. Behaviour is unchanged: the
// functions moved, their bodies did not. settings.js imports them and calls
// them from the same places, so load order and init sequence are untouched.

import { byId as el } from './dom.js';
import { saveImagePreferences as _postSettings, readImagePreferences } from './imagePreferences.js';
import { modelCaps } from '../editor/ai-models.js';
import { sortModelIds } from '../modelSort.js';
let preferencesListener = null;

export async function initImageSettings({ restricted = () => false } = {}) {
  const modelSel = el('set-imgModelSelect');
  const editModelSel = el('set-imgEditModelSelect');
  const qualSel = el('set-imgQualitySelect');
  const fallbackSel = el('set-imgFallbackSelect');
  const fallbackListEl = el('set-imgFallbackList');
  const cfCredsRow = el('set-imgCfCredsRow');
  const cfAccountInput = el('set-cfAccountIdInput');
  const cfTokenInput = el('set-cfApiTokenInput');
  const msg = el('set-imgSettingsMsg');
  const enabledToggle = el('set-imgEnabledToggle');
  const configWrap = modelSel ? modelSel.closest('div[style*="flex-direction"]') : null;
  try {
    // The endpoint pool is admin-only; a restricted caller's card is locked.
    const isRestricted = typeof restricted === 'function' ? await restricted() : false;
    let endpoints = [];
    if (!isRestricted) {
      const res = await fetch('/api/model-endpoints', { credentials: 'same-origin' });
      if (res.ok) {
        endpoints = await res.json();
      } else if (res.status !== 401 && res.status !== 403) {
        console.warn('[settings] unexpected response from /api/model-endpoints: HTTP ' + res.status);
      }
    }
    const imageChoices = []; // { value, label, modelId }
    const editChoices = [];
    const seenValues = new Set();
    const seenEditValues = new Set();
    (Array.isArray(endpoints) ? endpoints : []).forEach(endpoint => {
      if (!endpoint.is_enabled || !endpoint.online) return;
      const epName = endpoint.name || endpoint.id || 'Endpoint';
      (Array.isArray(endpoint.models) ? endpoint.models : []).forEach(modelId => {
        if (!modelId) return;
        const mid = String(modelId);
        const caps = modelCaps(mid, epName, endpoint.model_type);
        const val = endpoint.id ? `endpoint:${endpoint.id}::${mid}` : mid;
        const label = endpoint.id ? `${mid} (${epName})` : mid;
        if (caps.gen && !seenValues.has(val)) {
          seenValues.add(val);
          imageChoices.push({ value: val, label, modelId: mid });
        }
        if (caps.inpaint && !seenEditValues.has(val)) {
          seenEditValues.add(val);
          editChoices.push({ value: val, label, modelId: mid });
        }
      });
    });
    const freeBuiltins = [
      ['pollinations:flux', 'Pollinations (Free, no key) — flux'],
      ['pollinations:turbo', 'Pollinations (Free, no key) — turbo'],
      ['cloudflare:@cf/black-forest-labs/flux-1-schnell', 'Cloudflare Workers AI — FLUX.1 Schnell'],
      ['cloudflare:@cf/stabilityai/stable-diffusion-xl-base-1.0', 'Cloudflare Workers AI — SDXL Base'],
    ];
    modelSel.length = 1;
    if (fallbackSel) fallbackSel.length = 1;
    freeBuiltins.forEach(([val, label]) => {
      const opt = document.createElement('option');
      opt.value = val;
      opt.textContent = label;
      modelSel.appendChild(opt);
      if (fallbackSel) fallbackSel.appendChild(opt.cloneNode(true));
    });
    imageChoices.sort((a, b) => a.label.localeCompare(b.label)).forEach(ch => {
      const opt = document.createElement('option');
      opt.value = ch.value;
      opt.textContent = ch.label;
      modelSel.appendChild(opt);
      if (fallbackSel) fallbackSel.appendChild(opt.cloneNode(true));
    });
    if (editModelSel) {
      editModelSel.length = 1;
      editChoices.sort((a, b) => a.label.localeCompare(b.label)).forEach(ch => {
        const option = document.createElement('option');
        option.value = ch.value;
        option.textContent = ch.label;
        editModelSel.appendChild(option);
      });
    }
  } catch (e) { console.warn('Failed to load models for image settings', e); }
  function _selectCompat(selectEl, rawValue) {
    if (!selectEl) return;
    const val = rawValue || '';
    selectEl.value = val;
    if (val && selectEl.value !== val) {
      const suffix = '::' + val;
      const match = Array.from(selectEl.options).find(o => o.value.endsWith(suffix));
      if (match) selectEl.value = match.value;
    }
  }

  function _labelForValue(val) {
    if (!modelSel) return val;
    const opt = Array.from(modelSel.options).find(o => o.value === val);
    return opt ? opt.textContent : val;
  }

  let fallbacks = [];
  function renderFallbacks() {
    if (!fallbackListEl) return;
    fallbackListEl.innerHTML = '';
    if (!fallbacks.length) {
      const empty = document.createElement('span');
      empty.style.cssText = 'font-size:11px;opacity:0.45;';
      empty.textContent = 'No fallbacks configured';
      fallbackListEl.appendChild(empty);
      return;
    }
    fallbacks.forEach((val, idx) => {
      const row = document.createElement('div');
      row.style.cssText = 'display:flex;align-items:center;gap:6px;font-size:12px;padding:4px 8px;border-radius:6px;background:color-mix(in srgb, var(--fg) 5%, transparent);';
      const badge = document.createElement('span');
      badge.style.cssText = 'opacity:0.5;font-size:11px;';
      badge.textContent = `${idx + 1}.`;
      const lbl = document.createElement('span');
      lbl.style.cssText = 'flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;';
      lbl.textContent = _labelForValue(val);
      const rm = document.createElement('button');
      rm.type = 'button';
      rm.className = 'admin-btn-sm';
      rm.textContent = '×';
      rm.title = 'Remove fallback';
      rm.style.cssText = 'padding:1px 7px;font-size:12px;';
      rm.addEventListener('click', () => {
        fallbacks.splice(idx, 1);
        renderFallbacks();
        saveModelPreferences();
      });
      row.append(badge, lbl, rm);
      fallbackListEl.appendChild(row);
    });
  }

  let currentEnabled = enabledToggle ? enabledToggle.checked : false;
  try {
    const settings = await readImagePreferences();
    if (modelSel && 'image_model' in settings) _selectCompat(modelSel, settings.image_model);
    if (editModelSel && 'image_edit_model' in settings) _selectCompat(editModelSel, settings.image_edit_model);
    if (qualSel && 'image_quality' in settings) qualSel.value = settings.image_quality || 'medium';
    if (Array.isArray(settings.image_model_fallbacks)) fallbacks = settings.image_model_fallbacks.filter(Boolean);
    renderFallbacks();
    if (cfAccountInput && 'cf_account_id' in settings) cfAccountInput.value = settings.cf_account_id || '';
    if (cfTokenInput && 'cf_api_token' in settings && settings.cf_api_token) cfTokenInput.placeholder = '•••••••• (saved)';
    if (enabledToggle) {
      enabledToggle.checked = settings.image_gen_enabled === true;
      currentEnabled = enabledToggle.checked;
    }
  } catch (e) { console.warn('Failed to load settings', e); }

  function syncImgDisabled() {
    var off = enabledToggle && !enabledToggle.checked;
    var card = enabledToggle ? enabledToggle.closest('.admin-card') : null;
    if (card) card.style.opacity = off ? '0.45' : '';
    if (configWrap) configWrap.style.pointerEvents = off ? 'none' : '';
  }
  function syncCfCredsVisibility() {
    if (!cfCredsRow || !modelSel) return;
    const primaryCf = (modelSel.value || '').startsWith('cloudflare');
    const fallbackCf = fallbacks.some(v => String(v || '').startsWith('cloudflare'));
    cfCredsRow.style.display = (primaryCf || fallbackCf) ? 'flex' : 'none';
  }
  syncCfCredsVisibility();
  syncImgDisabled();

  function checkIsAdmin() {
    return typeof window !== 'undefined' && !!(window._canManageSettings ?? window._isAdmin);
  }

  function applyAdminToggleState() {
    if (!enabledToggle) return;
    const admin = checkIsAdmin();
    if (!admin) {
      enabledToggle.disabled = true;
      const adminTitle = 'Admin access is required to change image generation availability.';
      enabledToggle.title = adminTitle;
      if (enabledToggle.parentElement) enabledToggle.parentElement.title = adminTitle;
    } else {
      enabledToggle.disabled = false;
      const adminTitle = 'Enable or disable image generation globally';
      enabledToggle.title = adminTitle;
      if (enabledToggle.parentElement) enabledToggle.parentElement.title = adminTitle;
    }
  }
  applyAdminToggleState();

  async function saveModelPreferences() {
    syncCfCredsVisibility();
    try {
      const payload = {
        image_model: modelSel ? modelSel.value : '',
        image_edit_model: editModelSel?.value || '',
        image_quality: qualSel ? qualSel.value : 'medium',
        image_model_fallbacks: fallbacks.slice(),
      };
      if (cfAccountInput && checkIsAdmin()) payload.cf_account_id = cfAccountInput.value.trim();
      if (cfTokenInput && checkIsAdmin() && cfTokenInput.value.trim()) payload.cf_api_token = cfTokenInput.value.trim();
      const res = await _postSettings(payload);
      if (!res.ok) throw new Error(await res.text().catch(() => `HTTP ${res.status}`));
      msg.textContent = 'Saved'; msg.style.color = 'var(--fg)'; setTimeout(() => { msg.textContent = ''; }, 2000);
    } catch (e) {
      if (e.globalSaved) {
        msg.textContent = 'Policy saved, but failed to clear preferences: ' + (e.message || 'cleanup error');
        msg.style.color = 'var(--red)';
      } else {
        msg.textContent = e.status === 403 ? 'Admin access is required to change these settings.' : 'Failed to save';
        msg.style.color = 'var(--red)';
      }
    }
  }

  async function saveToggle() {
    if (!checkIsAdmin()) {
      if (enabledToggle) enabledToggle.checked = currentEnabled;
      syncImgDisabled();
      msg.textContent = 'Admin access is required to change these settings.';
      msg.style.color = 'var(--red)';
      return;
    }
    const targetState = enabledToggle ? enabledToggle.checked : false;
    try {
      const res = await _postSettings({ image_gen_enabled: targetState });
      if (!res.ok) throw new Error(await res.text().catch(() => `HTTP ${res.status}`));
      if (enabledToggle) currentEnabled = enabledToggle.checked;
      msg.textContent = 'Saved'; msg.style.color = 'var(--fg)'; setTimeout(() => { msg.textContent = ''; }, 2000);
    } catch (e) {
      if (e.globalSaved) {
        currentEnabled = targetState;
        try {
          const authSettings = await readImagePreferences();
          if (typeof authSettings.image_gen_enabled === 'boolean') {
            currentEnabled = authSettings.image_gen_enabled;
          }
        } catch (_) {}
        if (enabledToggle) enabledToggle.checked = currentEnabled;
        syncImgDisabled();
        msg.textContent = 'Policy saved, but failed to clear preferences: ' + (e.message || 'cleanup error');
        msg.style.color = 'var(--red)';
      } else {
        try {
          const authSettings = await readImagePreferences();
          if (typeof authSettings.image_gen_enabled === 'boolean') {
            currentEnabled = authSettings.image_gen_enabled;
          }
        } catch (_) {}
        if (enabledToggle) enabledToggle.checked = currentEnabled;
        syncImgDisabled();
        msg.textContent = e.status === 403 ? 'Admin access is required to change these settings.' : 'Failed to save';
        msg.style.color = 'var(--red)';
      }
    }
  }

  if (modelSel) modelSel.addEventListener('change', saveModelPreferences);
  if (editModelSel) editModelSel.addEventListener('change', saveModelPreferences);
  if (qualSel) qualSel.addEventListener('change', saveModelPreferences);
  if (fallbackSel) {
    fallbackSel.addEventListener('change', () => {
      const picked = fallbackSel.value;
      fallbackSel.value = '';
      if (!picked || fallbacks.includes(picked)) return;
      fallbacks.push(picked);
      renderFallbacks();
      saveModelPreferences();
    });
  }
  if (cfAccountInput) cfAccountInput.addEventListener('change', saveModelPreferences);
  if (cfTokenInput) cfTokenInput.addEventListener('change', saveModelPreferences);
  if (enabledToggle) {
    enabledToggle.addEventListener('change', async function() {
      if (!checkIsAdmin()) {
        enabledToggle.checked = currentEnabled;
        syncImgDisabled();
        msg.textContent = 'Admin access is required to change these settings.';
        msg.style.color = 'var(--red)';
        return;
      }
      syncImgDisabled();
      await saveToggle();
    });
  }

  if (preferencesListener) window.removeEventListener('image-preferences-changed', preferencesListener);
  preferencesListener = event => {
    if ('image_model' in event.detail && modelSel) modelSel.value = event.detail.image_model || '';
    if (editModelSel && 'image_edit_model' in event.detail) editModelSel.value = event.detail.image_edit_model || '';
    if ('image_gen_enabled' in event.detail && enabledToggle) {
      enabledToggle.checked = event.detail.image_gen_enabled === true;
      currentEnabled = enabledToggle.checked;
      syncImgDisabled();
    }
  };
  window.addEventListener('image-preferences-changed', preferencesListener);
}
