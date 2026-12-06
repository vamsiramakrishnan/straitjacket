import '@fontsource/jetbrains-mono/latin-400.css';
import '@fontsource/jetbrains-mono/latin-500.css';
import '@fontsource/jetbrains-mono/latin-600.css';
import '@fontsource/jetbrains-mono/latin-700.css';
import Lenis from 'lenis';
import { Stage3D } from './scene/Stage3D.js';
import {
  APP_VERSION,
  EVIDENCE_FATES,
  DIGEST_SPECIMEN_LINES,
  FOUR_GATES,
  ANCHOR_SCENARIOS,
  HARNESSES,
  ACP_ROUTES,
  MEASURED_RECEIPTS,
} from './data/straitjacketData.js';

const THEME_STORAGE_KEY = 'straitjacket-theme';

/* --------------------------------------------------------------------------
 * 1. SCREEN-READER POLITE ANNOUNCER
 * -------------------------------------------------------------------------- */
const srAnnouncerEl = document.getElementById('sr-announcer');
let lastAnnouncement = '';

function announce(message) {
  if (!srAnnouncerEl || !message) return;
  let next = message;
  if (next === lastAnnouncement) {
    next += '\u00A0';
  }
  lastAnnouncement = next;
  srAnnouncerEl.textContent = '';
  requestAnimationFrame(() => {
    if (srAnnouncerEl) {
      srAnnouncerEl.textContent = next;
    }
  });
}

/* --------------------------------------------------------------------------
 * 2. THEME STATE (DEFAULT LIGHT ULM PAPER, PERSISTED DARK ATELIER GRAPHITE)
 * -------------------------------------------------------------------------- */
const themeToggleBtn = document.getElementById('theme-toggle');

function readStoredTheme() {
  try {
    return localStorage.getItem(THEME_STORAGE_KEY) === 'dark' ? 'dark' : 'light';
  } catch {
    return 'light';
  }
}

function writeStoredTheme(theme) {
  try {
    localStorage.setItem(THEME_STORAGE_KEY, theme);
  } catch {
    // Storage blocked: keep runtime theme active without throwing
  }
}

let currentTheme = readStoredTheme();
let stage = null;

function applyTheme(nextTheme, { persist = true, silent = false } = {}) {
  currentTheme = nextTheme === 'dark' ? 'dark' : 'light';
  document.documentElement.setAttribute('data-theme', currentTheme);
  if (themeToggleBtn) {
    themeToggleBtn.textContent = currentTheme === 'dark' ? 'Ulm Light' : 'Atelier Dark';
    themeToggleBtn.setAttribute('aria-pressed', String(currentTheme === 'dark'));
  }
  if (persist) {
    writeStoredTheme(currentTheme);
  }
  if (stage) {
    stage.setTheme(currentTheme);
  }
  if (!silent) {
    announce(`Switched to ${currentTheme === 'dark' ? 'Atelier Dark' : 'Ulm Light'} theme`);
  }
}

applyTheme(currentTheme, { persist: false, silent: true });

if (themeToggleBtn) {
  themeToggleBtn.addEventListener('click', () => {
    applyTheme(currentTheme === 'dark' ? 'light' : 'dark');
  });
}

window.addEventListener('storage', (event) => {
  if (event.key === THEME_STORAGE_KEY) {
    applyTheme(event.newValue === 'dark' ? 'dark' : 'light', {
      persist: false,
      silent: true,
    });
  }
});

/* --------------------------------------------------------------------------
 * 3. REDUCED MOTION + WCAG 2.2.2 PAUSE / RESUME 3D + LENIS SMOOTH SCROLL
 * -------------------------------------------------------------------------- */
const reducedMotionQuery = window.matchMedia('(prefers-reduced-motion: reduce)');
const motionToggleBtn = document.getElementById('motion-toggle');
const hudStatusEl = document.getElementById('hud-status');
const hudStatusTextEl = hudStatusEl?.querySelector('.status-text') || null;
const hudStatusSquareEl = hudStatusEl?.querySelector('.status-square') || null;

let isReducedMotion = reducedMotionQuery.matches;
let userMotionPaused = isReducedMotion;
let lenis = null;
let lenisRafId = 0;
let webglUnavailable = false;

function isMotionPaused() {
  return isReducedMotion || userMotionPaused;
}

function syncMotionUI() {
  const paused = isMotionPaused();
  if (motionToggleBtn) {
    // WCAG 2.2.2: toggling label text between Pause 3D / Resume 3D — no aria-pressed
    motionToggleBtn.textContent = paused ? 'Resume 3D' : 'Pause 3D';
    motionToggleBtn.hidden = webglUnavailable;
  }
  if (hudStatusTextEl && !webglUnavailable) {
    hudStatusTextEl.textContent = paused ? '3D PAUSED' : 'ORTHO 3D';
  }
  if (hudStatusSquareEl && !webglUnavailable) {
    hudStatusSquareEl.style.backgroundColor = paused
      ? 'var(--accent-orange)'
      : 'var(--accent-olive)';
  }
}

function startLenis() {
  if (lenis || isMotionPaused()) return;
  lenis = new Lenis({
    lerp: 0.085,
    smoothWheel: true,
    wheelMultiplier: 0.95,
  });
  lenis.on('scroll', () => syncScrollState({ forceStage: true }));

  const tick = (time) => {
    if (!lenis) return;
    lenis.raf(time);
    lenisRafId = requestAnimationFrame(tick);
  };
  lenisRafId = requestAnimationFrame(tick);
}

function stopLenis() {
  if (lenisRafId) {
    cancelAnimationFrame(lenisRafId);
    lenisRafId = 0;
  }
  if (lenis) {
    lenis.destroy();
    lenis = null;
  }
}

function applyMotionState({ announceChange = false } = {}) {
  const paused = isMotionPaused();
  if (paused) {
    stopLenis();
  } else {
    startLenis();
  }
  if (stage) {
    stage.setMotionPaused(paused);
  }
  syncMotionUI();
  if (announceChange) {
    announce(paused ? '3D motion paused' : '3D motion resumed');
  }
}

if (motionToggleBtn) {
  motionToggleBtn.addEventListener('click', () => {
    if (isReducedMotion && userMotionPaused) {
      // Allow explicit opt-in if user intentionally clicks Resume 3D
      isReducedMotion = false;
      userMotionPaused = false;
    } else {
      userMotionPaused = !userMotionPaused;
    }
    applyMotionState({ announceChange: true });
  });
}

reducedMotionQuery.addEventListener('change', (e) => {
  isReducedMotion = e.matches;
  if (e.matches) {
    userMotionPaused = true;
  }
  applyMotionState({ announceChange: false });
});

/* --------------------------------------------------------------------------
 * 4. PURE PROCEDURAL THREE.JS STAGE INITIALIZATION + WEBGL FALLBACK
 * -------------------------------------------------------------------------- */
const canvas = document.getElementById('stage');
const fallbackEl = document.getElementById('webgl-fallback');
const hudTokensEl = document.getElementById('hud-tokens');
const railFillEl = document.getElementById('rail-fill');

function activateWebGLFallback() {
  webglUnavailable = true;
  if (canvas) canvas.hidden = true;
  if (fallbackEl) fallbackEl.hidden = false;
  if (hudStatusTextEl) hudStatusTextEl.textContent = '2D FALLBACK';
  if (hudStatusSquareEl) hudStatusSquareEl.style.backgroundColor = 'var(--accent-cobalt)';
  if (motionToggleBtn) motionToggleBtn.hidden = true;
  window.__renderReady = true;
}

try {
  stage = new Stage3D(canvas, {
    theme: currentTheme,
    motionPaused: isMotionPaused(),
    version: APP_VERSION,
    onWebGLFallback: activateWebGLFallback,
  });
} catch {
  stage = null;
  activateWebGLFallback();
}

applyMotionState({ announceChange: false });

/* --------------------------------------------------------------------------
 * 5. SCROLLSPY, PROGRESS RAIL & JUMP NAVIGATION
 * -------------------------------------------------------------------------- */
const chapters = Array.from(document.querySelectorAll('.chapter'));
const navLinks = Array.from(document.querySelectorAll('.hud-nav .nav-chapter'));
const railBtns = Array.from(document.querySelectorAll('.rail-btn'));

function getScrollProgress() {
  const maxScroll = Math.max(document.documentElement.scrollHeight - window.innerHeight, 1);
  return Math.min(Math.max(window.scrollY / maxScroll, 0), 1);
}

function syncChapterStops() {
  if (!stage || chapters.length !== 6) return;
  const maxScroll = Math.max(document.documentElement.scrollHeight - window.innerHeight, 1);
  const stops = chapters.map((sec, idx) => {
    if (idx === 0) return 0;
    if (idx === chapters.length - 1) return 1;
    return Math.min(Math.max(sec.offsetTop / maxScroll, 0.04), 0.96);
  });
  for (let i = 1; i < stops.length - 1; i++) {
    stops[i] = Math.max(stops[i], stops[i - 1] + 0.02);
  }
  stage.setChapterStops(stops);
}

let activeChapterIdx = 0;

function setActiveChapterUI(idx) {
  if (idx === activeChapterIdx && navLinks.some((a) => a.classList.contains('is-active'))) {
    // Keep rail buttons in sync on initial pass
  }
  activeChapterIdx = idx;

  navLinks.forEach((a) => {
    const active = Number(a.dataset.chapter) === idx;
    a.classList.toggle('is-active', active);
    if (active) {
      a.setAttribute('aria-current', 'location');
    } else {
      a.removeAttribute('aria-current');
    }
  });

  railBtns.forEach((b) => {
    const active = Number(b.dataset.chapter) === idx;
    b.classList.toggle('is-active', active);
    if (active) {
      b.setAttribute('aria-current', 'location');
    } else {
      b.removeAttribute('aria-current');
    }
  });
}

function updateActiveChapterFromViewport() {
  if (chapters.length === 0) return;
  const probeY = window.innerHeight * 0.45;
  let found = 0;

  for (let i = 0; i < chapters.length; i++) {
    const rect = chapters[i].getBoundingClientRect();
    if (rect.top <= probeY) {
      found = Number(chapters[i].dataset.chapter ?? i);
    }
  }
  setActiveChapterUI(found);
}

let lastScrollY = window.scrollY;

function syncScrollState({ forceStage = true } = {}) {
  const curY = window.scrollY;
  const p = getScrollProgress();
  if (stage && (forceStage || curY !== lastScrollY)) {
    stage.setScrollProgress(p);
  }
  lastScrollY = curY;
  if (railFillEl) {
    railFillEl.style.height = `${(p * 100).toFixed(2)}%`;
  }
  updateActiveChapterFromViewport();
}

window.addEventListener('scroll', () => syncScrollState({ forceStage: true }), { passive: true });
window.addEventListener(
  'resize',
  () => {
    syncChapterStops();
    syncScrollState({ forceStage: false });
  },
  { passive: true }
);
window.addEventListener('load', () => {
  syncChapterStops();
  syncScrollState({ forceStage: false });
});

document.querySelectorAll('[data-jump]').forEach((el) => {
  el.addEventListener('click', (e) => {
    const sel = el.getAttribute('data-jump');
    const dest = sel ? document.querySelector(sel) : null;
    if (!dest) return;
    e.preventDefault();

    if (lenis && !isMotionPaused()) {
      lenis.scrollTo(dest, { offset: 0, duration: 0.95 });
    } else {
      dest.scrollIntoView({
        behavior: isMotionPaused() ? 'auto' : 'smooth',
        block: 'start',
      });
    }

    if (sel === '#hero') {
      const heroTitle = document.getElementById('hero-title');
      heroTitle?.focus({ preventScroll: true });
    }
  });
});

/* --------------------------------------------------------------------------
 * 6. WAI-ARIA KEYBOARD-ACCESSIBLE TABLIST HELPER
 * -------------------------------------------------------------------------- */
function setupTablist(container, items, { renderTab, onSelect, initialIndex = 0 }) {
  if (!container || !Array.isArray(items) || items.length === 0) return;

  container.setAttribute('role', 'tablist');
  container.textContent = '';

  const tabs = items.map((item, idx) => {
    const btn = renderTab(item, idx);
    btn.type = 'button';
    btn.setAttribute('role', 'tab');
    btn.setAttribute('aria-selected', String(idx === initialIndex));
    btn.tabIndex = idx === initialIndex ? 0 : -1;
    btn.addEventListener('click', () => activate(idx, { moveFocus: false }));
    container.appendChild(btn);
    return btn;
  });

  function activate(idx, { moveFocus = false } = {}) {
    const clamped = ((idx % tabs.length) + tabs.length) % tabs.length;
    tabs.forEach((btn, i) => {
      const active = i === clamped;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-selected', String(active));
      btn.tabIndex = active ? 0 : -1;
    });
    if (moveFocus) {
      tabs[clamped].focus();
    }
    onSelect(items[clamped], clamped);
  }

  container.addEventListener('keydown', (e) => {
    const currentIdx = tabs.indexOf(document.activeElement);
    if (currentIdx === -1) return;

    let nextIdx = null;
    if (e.key === 'ArrowRight' || e.key === 'ArrowDown') {
      nextIdx = (currentIdx + 1) % tabs.length;
    } else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') {
      nextIdx = (currentIdx - 1 + tabs.length) % tabs.length;
    } else if (e.key === 'Home') {
      nextIdx = 0;
    } else if (e.key === 'End') {
      nextIdx = tabs.length - 1;
    }

    if (nextIdx !== null) {
      e.preventDefault();
      activate(nextIdx, { moveFocus: true });
    }
  });

  activate(initialIndex, { moveFocus: false });
}

/* --------------------------------------------------------------------------
 * 7. STATIC RECEIPT & HARNESS POPULATION
 * -------------------------------------------------------------------------- */
const heroHarnessIcons = document.getElementById('hero-harness-icons');
if (heroHarnessIcons) {
  HARNESSES.forEach((h) => {
    const chip = document.createElement('span');
    chip.className = 'harness-chip';

    const img = document.createElement('img');
    img.src = h.icon;
    img.alt = '';
    img.width = 16;
    img.height = 16;
    if (h.mono) img.className = 'icon-mono';

    const label = document.createElement('span');
    label.textContent = h.name;

    chip.append(img, label);
    heroHarnessIcons.appendChild(chip);
  });
}

const digestSpecimenEl = document.getElementById('digest-specimen');
if (digestSpecimenEl) {
  digestSpecimenEl.textContent = '';
  DIGEST_SPECIMEN_LINES.forEach((line, idx) => {
    const span = document.createElement('span');
    span.className = line.cls || 'tok-base';
    span.textContent = line.text;
    digestSpecimenEl.appendChild(span);
    if (idx < DIGEST_SPECIMEN_LINES.length - 1) {
      digestSpecimenEl.appendChild(document.createTextNode('\n'));
    }
  });
}

const receiptsGrid = document.getElementById('receipts-grid');
if (receiptsGrid) {
  receiptsGrid.textContent = '';
  MEASURED_RECEIPTS.forEach((r) => {
    const card = document.createElement('article');
    card.className = 'receipt-card';

    const workload = document.createElement('div');
    workload.className = 'rc-workload';
    workload.textContent = r.workload;

    const metric = document.createElement('div');
    metric.className = 'rc-metric';
    metric.dataset.tone = r.tone;
    metric.textContent = r.metric;

    const detail = document.createElement('p');
    detail.className = 'rc-detail';
    detail.textContent = r.detail;

    const source = document.createElement('div');
    source.className = 'rc-source';
    source.textContent = r.receipt;

    card.append(workload, metric, detail, source);
    receiptsGrid.appendChild(card);
  });
}

/* --------------------------------------------------------------------------
 * 8. CHAPTER 1: EVIDENCE FATES TABLIST
 * -------------------------------------------------------------------------- */
const fatesSwitcher = document.getElementById('fates-switcher');
const fateTokensEl = document.getElementById('fate-tokens');
const fateBadgeEl = document.getElementById('fate-badge');
const fateReductionEl = document.getElementById('fate-reduction');
const fateMeterEl = document.getElementById('fate-meter');
const fateNeedleEl = document.getElementById('fate-needle');
const fateAddressEl = document.getElementById('fate-address');
const fateSummaryEl = document.getElementById('fate-summary');

setupTablist(fatesSwitcher, EVIDENCE_FATES, {
  initialIndex: 0,
  renderTab: (fate) => {
    const btn = document.createElement('button');
    btn.className = 'seg-btn';
    btn.dataset.id = fate.id;
    btn.dataset.tone = fate.tone;
    btn.textContent = fate.label;
    return btn;
  },
  onSelect: (fate) => {
    const tokStr = fate.tokens.toLocaleString('en-US');
    const isRed = fate.tone === 'red';

    if (fateTokensEl) {
      fateTokensEl.textContent = tokStr;
      fateTokensEl.style.color = isRed ? 'var(--accent-crimson)' : 'var(--accent-cobalt)';
    }
    if (hudTokensEl) {
      hudTokensEl.textContent = `${tokStr} / 302,628 TOK`;
      hudTokensEl.style.color = isRed ? 'var(--accent-crimson)' : 'var(--ink)';
    }
    if (fateBadgeEl) {
      fateBadgeEl.textContent = fate.tag;
      fateBadgeEl.dataset.tone = fate.tone;
    }
    if (fateReductionEl) {
      fateReductionEl.textContent = fate.reduction;
    }
    if (fateMeterEl) {
      fateMeterEl.style.width = `${Math.max(fate.barPct, 1.2)}%`;
      fateMeterEl.style.backgroundColor = isRed
        ? 'var(--accent-crimson)'
        : 'var(--accent-cobalt)';
    }
    if (fateNeedleEl) {
      fateNeedleEl.textContent = fate.quietNeedle;
      fateNeedleEl.style.color = fate.quietNeedle.includes('LOST')
        ? 'var(--accent-crimson)'
        : 'var(--accent-olive)';
    }
    if (fateAddressEl) {
      fateAddressEl.textContent = fate.address;
    }
    if (fateSummaryEl) {
      fateSummaryEl.textContent = fate.summary;
    }

    stage?.setFateMode(fate.modeIndex);
  },
});

/* --------------------------------------------------------------------------
 * 9. CHAPTER 2: FOUR GATES TABLIST
 * -------------------------------------------------------------------------- */
const gateSelector = document.getElementById('gate-selector');
const gateQuestionEl = document.getElementById('gate-question');
const gateDescEl = document.getElementById('gate-desc');
const gateCmdEl = document.getElementById('gate-cmd');
const gateCmdBtn = document.getElementById('gate-cmd-btn');

setupTablist(gateSelector, FOUR_GATES, {
  initialIndex: 0,
  renderTab: (gate) => {
    const btn = document.createElement('button');
    btn.className = 'gate-btn';
    btn.dataset.id = gate.id;

    const numSpan = document.createElement('span');
    numSpan.className = 'g-num';
    numSpan.textContent = `GATE ${gate.num}`;

    const nameSpan = document.createElement('span');
    nameSpan.className = 'g-name';
    nameSpan.textContent = gate.name;

    btn.append(numSpan, nameSpan);
    return btn;
  },
  onSelect: (gate, idx) => {
    if (gateQuestionEl) {
      gateQuestionEl.textContent = `Gate ${gate.num} (${gate.name}) — ${gate.question}`;
    }
    if (gateDescEl) {
      gateDescEl.textContent = gate.detail;
    }
    if (gateCmdEl) {
      gateCmdEl.textContent = gate.command;
    }
    if (gateCmdBtn) {
      gateCmdBtn.dataset.copy = gate.command;
    }
    stage?.setActiveGate(idx);
  },
});

/* --------------------------------------------------------------------------
 * 10. CHAPTER 3: CONTENT ANCHOR DRIFT TABLIST
 * -------------------------------------------------------------------------- */
const anchorSwitcher = document.getElementById('anchor-switcher');
const anchorStatusEl = document.getElementById('anchor-status');
const anchorDiffEl = document.getElementById('anchor-diff');
const anchorVerdictEl = document.getElementById('anchor-verdict');
const amAnchoredWrong = document.getElementById('am-anchored-wrong');
const amRelocated = document.getElementById('am-relocated');
const amRefused = document.getElementById('am-refused');
const amUnanchored = document.getElementById('am-unanchored');

setupTablist(anchorSwitcher, ANCHOR_SCENARIOS, {
  initialIndex: 0,
  renderTab: (sc) => {
    const btn = document.createElement('button');
    btn.className = 'seg-btn';
    btn.dataset.id = sc.id;
    btn.dataset.tone = sc.tone;
    btn.textContent = sc.label;
    return btn;
  },
  onSelect: (sc, idx) => {
    if (anchorStatusEl) {
      anchorStatusEl.textContent = sc.status;
      anchorStatusEl.dataset.tone = sc.tone;
    }
    if (anchorVerdictEl) {
      anchorVerdictEl.textContent = sc.verdict;
    }
    if (amAnchoredWrong) amAnchoredWrong.textContent = String(sc.anchoredWrong);
    if (amRelocated) amRelocated.textContent = String(sc.relocated);
    if (amRefused) amRefused.textContent = String(sc.refused);
    if (amUnanchored) amUnanchored.textContent = String(sc.unanchoredWrong);

    if (anchorDiffEl) {
      anchorDiffEl.textContent = '';
      sc.afterLines.forEach((line) => {
        const row = document.createElement('div');
        row.className = 'diff-line';
        if (line.highlight) row.classList.add('is-highlight');
        else if (line.inserted) row.classList.add('is-inserted');
        else if (line.rewritten) row.classList.add('is-rewritten');

        const ln = document.createElement('span');
        ln.className = 'diff-ln';
        ln.textContent = `L${line.n}`;

        const code = document.createElement('span');
        code.textContent = line.code;

        row.append(ln, code);
        anchorDiffEl.appendChild(row);
      });
    }

    stage?.setAnchorScenario(idx, sc.shiftOffset, Boolean(sc.isRefused));
  },
});

/* --------------------------------------------------------------------------
 * 11. CHAPTER 4: ACP ROUTING TABLIST & HARNESS BAYS
 * -------------------------------------------------------------------------- */
const routeSwitcher = document.getElementById('route-switcher');
const routeCmdEl = document.getElementById('route-cmd');
const routeStepsEl = document.getElementById('route-steps');
const harnessBayList = document.getElementById('harness-bay-list');

if (harnessBayList) {
  harnessBayList.textContent = '';
  HARNESSES.forEach((h) => {
    const pill = document.createElement('span');
    pill.className = 'bay-pill';
    pill.dataset.bay = String(h.bay);

    const img = document.createElement('img');
    img.src = h.icon;
    img.alt = '';
    img.width = 15;
    img.height = 15;
    if (h.mono) img.className = 'icon-mono';

    const label = document.createElement('span');
    label.textContent = `${h.bayNum} · ${h.name}`;

    pill.append(img, label);
    harnessBayList.appendChild(pill);
  });
}

setupTablist(routeSwitcher, ACP_ROUTES, {
  initialIndex: 0,
  renderTab: (route) => {
    const btn = document.createElement('button');
    btn.className = 'seg-btn';
    btn.dataset.id = route.id;
    btn.textContent = route.label;
    return btn;
  },
  onSelect: (route) => {
    if (routeCmdEl) {
      routeCmdEl.textContent = `$ ${route.cmd}`;
    }
    if (routeStepsEl) {
      routeStepsEl.textContent = '';
      route.steps.forEach((s) => {
        const li = document.createElement('li');
        li.className = 'route-step';

        const st = document.createElement('span');
        st.className = 'rs-stage';
        st.textContent = s.stage;

        const meta = document.createElement('div');
        meta.className = 'rs-meta';

        const top = document.createElement('div');
        top.className = 'rs-top';

        const strong = document.createElement('strong');
        strong.textContent = s.harness;

        const tier = document.createElement('span');
        tier.className = 'rs-tier';
        tier.textContent = s.tier;

        top.append(strong, tier);

        const handoff = document.createElement('span');
        handoff.className = 'rs-handoff';
        handoff.textContent = `checkpoint → ${s.handoff}`;

        meta.append(top, handoff);
        li.append(st, meta);
        routeStepsEl.appendChild(li);
      });
    }

    if (harnessBayList) {
      harnessBayList.querySelectorAll('.bay-pill').forEach((pill) => {
        const bay = Number(pill.dataset.bay);
        pill.classList.toggle('is-active', route.activeBays.includes(bay));
      });
    }

    stage?.setActiveBays(route.activeBays);
  },
});

/* --------------------------------------------------------------------------
 * 12. CLIPBOARD COPY FEEDBACK + ACCESSIBLE LIVE REGION
 * -------------------------------------------------------------------------- */
const copyTimers = new WeakMap();

function legacyCopyText(text) {
  const previousFocus = document.activeElement;
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.setAttribute('readonly', '');
  ta.style.cssText = 'position:fixed;inset-block-start:0;opacity:0;pointer-events:none';
  document.body.appendChild(ta);
  ta.select();
  try {
    return document.execCommand('copy');
  } finally {
    ta.remove();
    previousFocus?.focus?.({ preventScroll: true });
  }
}

document.querySelectorAll('[data-copy]').forEach((btn) => {
  btn.addEventListener('click', async () => {
    const text = btn.dataset.copy;
    if (!text) return;

    let copied = false;
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
        copied = true;
      } else {
        copied = legacyCopyText(text);
      }
    } catch {
      copied = legacyCopyText(text);
    }

    clearTimeout(copyTimers.get(btn));
    const tag = btn.querySelector('.copy-tag');
    btn.classList.toggle('is-copied', copied);
    if (tag) tag.textContent = copied ? 'COPIED' : 'RETRY';

    announce(copied ? `Copied command: ${text}` : 'Copy failed; select command manually');

    copyTimers.set(
      btn,
      setTimeout(() => {
        btn.classList.remove('is-copied');
        if (tag) tag.textContent = 'COPY';
      }, 1600)
    );
  });
});

/* --------------------------------------------------------------------------
 * 13. INITIAL LAYOUT SYNC
 * -------------------------------------------------------------------------- */
syncChapterStops();
syncScrollState();
