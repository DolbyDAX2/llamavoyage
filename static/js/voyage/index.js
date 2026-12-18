// ============================================
// Voyage — Tier 2 entry point
// ============================================
// Boots every Voyage enhancement module once the DOM is ready. Each init is
// individually guarded: a missing hook or a throwing module never breaks the
// rest of the app (or upstream boot).

import { initThemeBridge } from './themeBridge.js?v=1.1.2';
import { initRailIndicator } from './railIndicator.js?v=1.1.0';
import { initCommandPalette } from './commandPalette.js?v=1.2.3';
import { initReplyEnhancer } from './replyEnhancer.js?v=1.1.0';
import { initVoiceLoop } from './voiceLoop.js?v=1.1.7';
import { initPolish } from './polish.js?v=1.1.3';
import { initProjects } from './projects.js?v=1.0.2';
import { initSideThreads } from './sideThreads.js?v=1.0.0';
import { initUnifiedSearch } from './unifiedSearch.js?v=1.0.0';
import { initSourceControl } from './sourceControl.js?v=1.0.0';
import { initUnifiedLibrary } from './unifiedLibrary.js?v=1.0.0';
import { initBrain } from './brain.js?v=1.0.0';
import { initActivity } from './activity.js?v=1.0.0';

const MODULES = [
  ['themeBridge', initThemeBridge],
  ['railIndicator', initRailIndicator],
  ['commandPalette', initCommandPalette],
  ['replyEnhancer', initReplyEnhancer],
  ['voiceLoop', initVoiceLoop],
  ['polish', initPolish],
  ['projects', initProjects],
  ['sideThreads', initSideThreads],
  ['unifiedSearch', initUnifiedSearch],
  ['sourceControl', initSourceControl],
  ['unifiedLibrary', initUnifiedLibrary],
  ['brain', initBrain],
  ['activity', initActivity],
];

function initAll() {
  for (const [name, init] of MODULES) {
    try {
      init();
    } catch (err) {
      console.error(`[voyage] ${name} failed to initialize`, err);
    }
  }
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initAll, { once: true });
} else {
  initAll();
}