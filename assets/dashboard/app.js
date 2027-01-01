/**
 * Live Plan Dashboard Application Script
 * Local-only, zero dependencies. Legacy mode consumes SSE /events; service
 * mode polls committed public projections without persisting browser progress.
 */

(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.LivePlan = factory();
  }
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  const RENDERABLE_TASK_STATUSES = new Set(['planning', 'running', 'stopped', 'blocked', 'complete']);
  const RENDERABLE_MODES = new Set(['plan-only', 'first-step', 'complete-task']);
  const RENDERABLE_STEP_STATUSES = new Set(['pending', 'in-progress', 'blocked', 'complete', 'retired']);
  const VALID_TIMESTAMPS = new Set();
  const VALID_TIMESTAMPS_MAX = 512;

  function isObject(value) {
    return value !== null && typeof value === 'object' && !Array.isArray(value);
  }

  function isRenderableText(value) {
    return typeof value === 'string' && value.length <= 10000;
  }

  function isNonemptyText(value) {
    return typeof value === 'string' && value.length <= 10000 && value.trim().length > 0;
  }

  function isValidTimestamp(value) {
    if (!isRenderableText(value)) return false;
    if (VALID_TIMESTAMPS.has(value)) return true;
    if (!Number.isFinite(Date.parse(value))) return false;
    if (VALID_TIMESTAMPS.size >= VALID_TIMESTAMPS_MAX) {
      VALID_TIMESTAMPS.delete(VALID_TIMESTAMPS.values().next().value);
    }
    VALID_TIMESTAMPS.add(value);
    return true;
  }

  // Rendering safety only; canonical DAG and transition validation stays on the server.
  function renderablePlan(plan) {
    if (!isObject(plan) || !isNonemptyText(plan.taskId) || !isNonemptyText(plan.objective) ||
        !Number.isSafeInteger(plan.revision) || plan.revision < 1 ||
        !isValidTimestamp(plan.updatedAt) || !RENDERABLE_TASK_STATUSES.has(plan.status) ||
        !RENDERABLE_MODES.has(plan.executionMode) || !isNonemptyText(plan.changeSummary) ||
        !(plan.nextStepId === null || isNonemptyText(plan.nextStepId)) ||
        !Array.isArray(plan.steps) || plan.steps.length > 200 ||
        !Array.isArray(plan.history) || plan.history.length > 100) return false;
    const seenStepIds = new Set();
    for (let i = 0; i < plan.steps.length; i++) {
      const step = plan.steps[i];
      if (!isObject(step) || !isNonemptyText(step.id) || !isNonemptyText(step.title) ||
          !RENDERABLE_STEP_STATUSES.has(step.status) || !isRenderableText(step.check) ||
          !Array.isArray(step.dependsOn) || !Array.isArray(step.evidence) || step.evidence.length > 50 ||
          (step.summary != null && !isRenderableText(step.summary)) ||
          (step.details != null && !isRenderableText(step.details)) ||
          (step.status === 'retired' && !isNonemptyText(step.retiredReason))) return false;
      for (let j = 0; j < step.dependsOn.length; j++) {
        if (!isNonemptyText(step.dependsOn[j])) return false;
      }
      for (let j = 0; j < step.evidence.length; j++) {
        if (!isRenderableText(step.evidence[j])) return false;
      }
      if (seenStepIds.has(step.id)) return false;
      seenStepIds.add(step.id);
    }
    for (let i = 0; i < plan.history.length; i++) {
      const entry = plan.history[i];
      if (!isObject(entry) || !Number.isSafeInteger(entry.revision) || entry.revision < 1 ||
          !isValidTimestamp(entry.timestamp) || !isNonemptyText(entry.summary) ||
          (entry.authorizationNote !== undefined && !isNonemptyText(entry.authorizationNote)) ||
          (entry.recoveryNote !== undefined && !isNonemptyText(entry.recoveryNote))) return false;
    }
    return true;
  }

  // Bounded cache of previously validated raw payloads so identical SSE replays
  // short-circuit in O(1) without re-running JSON.parse or full plan validation.
  const validatedRawMeta = new Map();
  const VALIDATED_RAW_META_MAX = 4;

  function rememberValidatedRaw(rawText, plan) {
    if (typeof rawText !== 'string') return;
    if (validatedRawMeta.has(rawText)) {
      validatedRawMeta.delete(rawText);
    } else if (validatedRawMeta.size >= VALIDATED_RAW_META_MAX) {
      validatedRawMeta.delete(validatedRawMeta.keys().next().value);
    }
    validatedRawMeta.set(rawText, {
      schemaVersion: plan.schemaVersion,
      taskId: plan.taskId,
      generation: plan.generation,
      revision: plan.revision
    });
  }

  // Pure event/state decision helper for testing and runtime consistency management
  function evaluatePlanUpdate(rawText, currentState) {
    const existing = currentState && currentState.currentPlan;
    if (existing && typeof rawText === 'string' && rawText === currentState.lastRawText) {
      const meta = validatedRawMeta.get(currentState.lastRawText);
      if (meta && (
        (existing.schemaVersion === 1 && meta.schemaVersion === 1 && meta.taskId === existing.taskId && meta.revision === existing.revision) ||
        (existing.schemaVersion === 2 && meta.schemaVersion === 2 && meta.generation === existing.generation && meta.revision === existing.revision)
      )) {
        return { accept: false, plan: existing, rawText, clearAvailability: true, keepConsistency: true, reason: 'identical' };
      }
    }

    let plan;
    try {
      plan = JSON.parse(rawText);
    } catch (e) {
      return { accept: false, plan: null, rawText, availabilityError: true, reason: 'unparseable' };
    }

    if (!plan || typeof plan !== 'object') {
      return { accept: false, plan: null, rawText, availabilityError: true, reason: 'invalid_object' };
    }

    const isV1 = plan.schemaVersion === 1;
    const isV2 = plan.schemaVersion === 2;

    if (!isV1 && !isV2) {
      return { accept: false, plan: null, rawText, availabilityError: true, reason: 'unsupported_schema' };
    }

    const hasBasicFields = renderablePlan(plan);

    if (!hasBasicFields) {
      return { accept: false, plan: null, rawText, availabilityError: true, reason: 'invalid_fields' };
    }

    if (isV2) {
      if (typeof plan.generation !== 'string' || !plan.generation.trim() || typeof plan.scope !== 'object' || !plan.scope || Array.isArray(plan.scope) ||
          plan.scope.mode !== plan.executionMode || !Number.isSafeInteger(plan.scope.sinceRevision) ||
          plan.scope.sinceRevision < 1 || plan.scope.sinceRevision > plan.revision ||
          !Array.isArray(plan.scope.baseline) || !plan.scope.baseline.every(id => typeof id === 'string') ||
          !(plan.scope.claimed === null || typeof plan.scope.claimed === 'string')) {
        return { accept: false, plan: null, rawText, availabilityError: true, reason: 'invalid_v2_fields' };
      }
    }

    // Valid plan arrival clears availability error even if rejected for consistency
    if (!currentState || !currentState.currentPlan) {
      rememberValidatedRaw(rawText, plan);
      return { accept: true, plan, rawText, clearAvailability: true, clearConsistency: true, reason: 'initial' };
    }

    const curr = currentState.currentPlan;
    const currIsV1 = curr.schemaVersion === 1;
    const currIsV2 = curr.schemaVersion === 2;

    if (currIsV1) {
      if (isV2) {
        // v1 -> v2 migration accepts
        rememberValidatedRaw(rawText, plan);
        return { accept: true, plan, rawText, clearAvailability: true, clearConsistency: true, reason: 'migration_v1_to_v2' };
      }
      // Both v1
      if (plan.taskId !== curr.taskId) {
        rememberValidatedRaw(rawText, plan);
        return { accept: true, plan, rawText, clearAvailability: true, clearConsistency: true, reason: 'new_task' };
      }
      if (plan.revision > curr.revision) {
        rememberValidatedRaw(rawText, plan);
        return { accept: true, plan, rawText, clearAvailability: true, clearConsistency: true, reason: 'newer_revision' };
      }
      if (plan.revision === curr.revision) {
        if (rawText === currentState.lastRawText) {
          rememberValidatedRaw(rawText, plan);
          return { accept: false, plan, rawText, clearAvailability: true, keepConsistency: true, reason: 'identical' };
        }
        return { accept: false, plan, rawText, clearAvailability: true, consistencyWarning: true, reason: 'equal_key_changed_bytes' };
      }
      // Rollback
      return { accept: false, plan, rawText, clearAvailability: true, consistencyWarning: true, reason: 'rollback' };
    }

    if (currIsV2) {
      if (isV1) {
        // v1 arriving after v2 is rollback/conflict
        return { accept: false, plan, rawText, clearAvailability: true, consistencyWarning: true, reason: 'v1_rollback' };
      }
      // Both v2
      if (plan.generation !== curr.generation) {
        // Different generation = replacement
        rememberValidatedRaw(rawText, plan);
        return { accept: true, plan, rawText, clearAvailability: true, clearConsistency: true, reason: 'new_generation' };
      }
      // Same generation
      if (plan.revision > curr.revision) {
        rememberValidatedRaw(rawText, plan);
        return { accept: true, plan, rawText, clearAvailability: true, clearConsistency: true, reason: 'newer_revision' };
      }
      if (plan.revision === curr.revision) {
        if (rawText === currentState.lastRawText) {
          rememberValidatedRaw(rawText, plan);
          return { accept: false, plan, rawText, clearAvailability: true, keepConsistency: true, reason: 'identical' };
        }
        return { accept: false, plan, rawText, clearAvailability: true, consistencyWarning: true, reason: 'equal_key_changed_bytes' };
      }
      // Rollback
      return { accept: false, plan, rawText, clearAvailability: true, consistencyWarning: true, reason: 'rollback' };
    }

    return { accept: false, plan, rawText, clearAvailability: true, consistencyWarning: true, reason: 'unknown_state' };
  }

  // Service snapshots are renderer-compatible, even when multiple active attempts
  // prevent a strict legacy publication. Coordination may change at the same revision.
  function serviceSnapshot(view) {
    if (!view || !view.metadata || !view.coordination || !view.draft ||
        typeof view.plan_id !== 'string' || view.metadata.plan_id !== view.plan_id ||
        typeof view.metadata.epoch !== 'string' || typeof view.metadata.generation !== 'string' ||
        !Number.isSafeInteger(view.coordination.store_sequence) || view.coordination.store_sequence < 0 ||
        !renderablePlan(view.legacy_snapshot) || view.legacy_snapshot.schemaVersion !== 2 ||
        view.legacy_snapshot.taskId !== view.plan_id || view.legacy_snapshot.revision !== view.metadata.revision ||
        view.legacy_snapshot.generation !== view.metadata.generation || view.legacy_snapshot.status !== view.status ||
        view.legacy_snapshot.updatedAt !== view.published_at) {
      throw new Error('Invalid public plan projection');
    }
    return view.legacy_snapshot;
  }

  const CAVEMAN_STOP = new Set([
    'the', 'a', 'an', 'into', 'with', 'for', 'from', 'by', 'to', 'and', 'of', 'in',
    'on', 'at', 'is', 'are', 'be', 'been', 'this', 'that', 'its', 'their', 'current',
    'future', 'optional', 'authorized', 'remaining', 'work', 'system', 'initial'
  ]);
  const CAVEMAN_WITHOUT_RE = /\bwithout\b/gi;
  const CAVEMAN_SUBS = [
    [/\bwithout\b/gi, 'no'],
    [/\barchitecture\b/gi, 'arch'],
    [/\bconfiguration\b/gi, 'config'],
    [/\bcomputer vision\b/gi, 'CV'],
    [/\bcalibration\b/gi, 'calib'],
    [/\bcontinuation\b/gi, 'cont'],
    [/\bpersistence\b/gi, 'persist'],
    [/\bacceptance\b/gi, 'accept'],
    [/\bsynchronization\b/gi, 'sync'],
    [/\binspection\b/gi, 'inspect'],
    [/\bcontainer-specific\b/gi, 'container'],
    [/\bzero-downtime\b/gi, '0-downtime']
  ];
  const CAVEMAN_CACHE = new Map();
  const CAVEMAN_CACHE_MAX = 2000;

  function isCavemanSpace(code) {
    return (
      code === 32 ||
      (code >= 9 && code <= 13) ||
      (code >= 160 && (
        code === 160 ||
        code === 0x1680 ||
        (code >= 0x2000 && code <= 0x200a) ||
        code === 0x2028 ||
        code === 0x2029 ||
        code === 0x202f ||
        code === 0x205f ||
        code === 0x3000 ||
        code === 0xfeff
      ))
    );
  }

  function isCavemanWordChar(code) {
    return (
      (code >= 48 && code <= 57) ||
      (code >= 65 && code <= 90) ||
      (code >= 97 && code <= 122) ||
      code === 95
    );
  }

  function stripCavemanParens(text) {
    let openIdx = text.indexOf('(');
    if (openIdx === -1) return text;
    let closeIdx = text.indexOf(')', openIdx + 1);
    if (closeIdx === -1) return text;
    let out = '';
    let pos = 0;
    while (true) {
      let wsStart = openIdx;
      while (wsStart > pos && isCavemanSpace(text.charCodeAt(wsStart - 1))) {
        wsStart -= 1;
      }
      if (wsStart > pos) out += text.slice(pos, wsStart);
      pos = closeIdx + 1;
      openIdx = text.indexOf('(', pos);
      if (openIdx === -1) break;
      closeIdx = text.indexOf(')', openIdx + 1);
      if (closeIdx === -1) break;
    }
    return pos < text.length ? out + text.slice(pos) : out;
  }

  function stripTrailingDots(text) {
    let end = text.length;
    while (end > 0 && text.charCodeAt(end - 1) === 46) end -= 1;
    return end < text.length ? text.slice(0, end) : text;
  }

  function trimCavemanPunct(word) {
    let start = 0;
    let end = word.length;
    while (start < end) {
      const c = word.charCodeAt(start);
      if (c !== 44 && c !== 59 && c !== 58) break;
      start += 1;
    }
    while (end > start) {
      const c = word.charCodeAt(end - 1);
      if (c !== 44 && c !== 59 && c !== 58) break;
      end -= 1;
    }
    return start === 0 && end === word.length ? word : word.slice(start, end);
  }

  function replaceWithoutIng(text) {
    const len = text.length;
    let emitPos = 0;
    let searchPos = 0;
    let out = '';
    let changed = false;
    while (searchPos < len) {
      CAVEMAN_WITHOUT_RE.lastIndex = searchPos;
      const match = CAVEMAN_WITHOUT_RE.exec(text);
      if (!match) break;
      const matchStart = match.index;
      const matchEnd = matchStart + 7;
      let wsEnd = matchEnd;
      while (wsEnd < len && isCavemanSpace(text.charCodeAt(wsEnd))) wsEnd += 1;
      if (wsEnd === matchEnd) {
        searchPos = matchEnd;
        continue;
      }
      let wordEnd = wsEnd;
      while (wordEnd < len && isCavemanWordChar(text.charCodeAt(wordEnd))) wordEnd += 1;
      const wordLen = wordEnd - wsEnd;
      if (wordLen > 3) {
        const c1 = text.charCodeAt(wordEnd - 3) | 32;
        const c2 = text.charCodeAt(wordEnd - 2) | 32;
        const c3 = text.charCodeAt(wordEnd - 1) | 32;
        if (c1 === 105 && c2 === 110 && c3 === 103) {
          out += text.slice(emitPos, matchStart) + 'no-' + text.slice(wsEnd, wordEnd - 3);
          emitPos = wordEnd;
          searchPos = wordEnd;
          changed = true;
          continue;
        }
      }
      searchPos = wordLen === 7 ? wsEnd : wordEnd;
    }
    return changed ? out + text.slice(emitPos) : text;
  }

  function cavemanUltra(text, maxWords = 7) {
    if (!text || typeof text !== 'string') return '';
    const cacheKey = `${maxWords}\0${text}`;
    const cached = CAVEMAN_CACHE.get(cacheKey);
    if (cached !== undefined) return cached;
    let s = stripTrailingDots(stripCavemanParens(text).trim());
    s = replaceWithoutIng(s);
    for (let i = 0; i < CAVEMAN_SUBS.length; i++) {
      s = s.replace(CAVEMAN_SUBS[i][0], CAVEMAN_SUBS[i][1]);
    }
    const rawWords = s.split(/\s+/).map(trimCavemanPunct).filter(Boolean);
    const kept = [];
    const seen = new Set();
    for (const w of rawWords) {
      const lw = w.toLowerCase();
      if (CAVEMAN_STOP.has(lw)) continue;
      if (seen.has(lw) && lw.length > 3) continue;
      seen.add(lw);
      kept.push(w);
    }
    const list = kept.length ? kept : rawWords;
    const out = list.slice(0, maxWords).join(' ');
    const result = list.length > maxWords ? out + '…' : out;
    if (CAVEMAN_CACHE.size >= CAVEMAN_CACHE_MAX) {
      CAVEMAN_CACHE.delete(CAVEMAN_CACHE.keys().next().value);
    }
    CAVEMAN_CACHE.set(cacheKey, result);
    return result;
  }

  // If running in browser environment, initialize UI logic
  if (typeof document !== 'undefined') {
    const bodyData = document.body ? document.body.dataset : {};
    const serviceMode = bodyData.mode === 'service';
    // DOM Elements
    const connPill = document.getElementById('conn-pill');
    const connLabel = document.getElementById('conn-label');
    const taskStatusVal = document.getElementById('task-status-val');
    const execModeVal = document.getElementById('exec-mode-val');
    const revVal = document.getElementById('rev-val');
    const timeAgoVal = document.getElementById('time-ago-val');
    const goalHeading = document.getElementById('goal-heading');
    const taskIdRow = document.getElementById('task-id-row');
    const taskIdVal = document.getElementById('task-id-val');
    const nextStepMeta = document.getElementById('next-step-meta');
    const nextStepVal = document.getElementById('next-step-val');
    const reconnectBanner = document.getElementById('reconnect-banner');
    const reconnectText = document.getElementById('reconnect-text');

    const roadmapPanel = document.getElementById('roadmap-panel');
    const roadmapList = document.getElementById('roadmap-list');
    const roadmapCount = document.getElementById('roadmap-count');
    const roadmapCompleted = document.getElementById('roadmap-completed');
    const roadmapCompletedList = document.getElementById('roadmap-completed-list');
    const dependencyMap = document.getElementById('dependency-map');
    const dependencyMapToggle = document.getElementById('dependency-map-toggle');
    const mapViews = document.getElementById('map-views');
    const fullView = document.getElementById('map-full');
    const executableView = document.getElementById('map-executable');
    const provisionalKey = document.getElementById('map-provisional-key');

    const graphEmpty = document.getElementById('graph-empty');
    const graphViewport = document.getElementById('graph-viewport');
    const graphSvg = document.getElementById('graph-svg');
    const graphNodes = document.getElementById('graph-nodes');

    const retiredSection = document.getElementById('retired-section');
    const retiredCount = document.getElementById('retired-count');
    const retiredList = document.getElementById('retired-list');

    const detailsContainer = document.getElementById('details-container');
    const historyEmpty = document.getElementById('history-empty');
    const historyList = document.getElementById('history-list');

    // Application State
    let currentPlan = null; // displayed (rendered) plan snapshot
    let acceptedPlan = null; // latest accepted snapshot for SSE ordering
    let lastRawText = null;
    let selectedStepId = null;
    let route = null; // Display only. The published plan and worker readiness stay concrete.
    let executableOnly = serviceMode && globalThis.history?.state?.executableOnly === true;
    let nodeElementsMap = new Map(); // stepId -> { nodeEl, idEl, nextBadge, badgeEl, titleEl, ... }
    let edgeElementsMap = new Map(); // edgeKey -> { el, fromId, toId, d, state }
    let incidentEdgesMap = new Map(); // stepId -> Array<edgeEntry>
    let lastStepStatuses = new Map(); // stepId -> status
    let cachedLayout = null; // { stepIds, stepDeps, availableWidth, minFixedAvail, maxFixedAvail, maxFixedInclusive, positions, totalWidth, totalHeight, horizontal, nodeWidth, fixedWidth, routeRef, planStepsRef, executableOnly, selectedStepId }
    let lastObservedGraphWidth = null;
    let hasResizeObserver = false;
    let pendingLegacyRafId = null;
    let pendingIdentityReset = false;
    let pendingSelectedStepId = null;
    let pendingResizeRafId = null;
    let lastUpdatedAt = null;
    let lastUpdatedAtMs = NaN;
    let lastHeaderObjective = null;
    let transportStatus = 'connecting'; // 'connected' | 'connecting' | 'offline'
    let availabilityWarning = false;
    let consistencyWarning = false;
    const SERVICE_EVENTS_WINDOW_THRESHOLD = 250;
    const SERVICE_EVENTS_WINDOW_SIZE = 100;
    const SERVICE_EVENTS_OLDER_PAGE_SIZE = 250;
    let renderedPublicationIdentity = null;
    let renderedRoadmapVisible = false;
    let renderedRoadmapIdentity = null;
    let renderedRoadmapStages = null;
    const roadmapStageMap = new Map(); // stageId -> keyed DOM record
    let roadmapChangeIdentity = null;
    let roadmapChangeScannedLen = 0;
    let roadmapChangeLastEvent = null;
    let roadmapChangeRevision = null;
    let oldestRevealedSequence = Infinity;
    const serviceEventRowMap = new Map(); // event.sequence -> { li, details, summary, pre, event }
    let serviceEventsLoadMoreRow = null; // { li, btn }
    let serviceEventsLastRender = null;
    let detailsDom = null;
    let renderedDetailsEmptyState = null;
    let renderedHistoryEntries = []; // chronological [{ key, li, timeEl, ts }]
    let renderedHistoryEmpty = false;
    let renderedRetiredContent = null;
    const renderedBadges = new WeakMap();

    // Status visual configurations
    const STATUS_CONFIG = {
      complete: { label: 'Complete', iconType: 'complete', class: 'complete' },
      'in-progress': { label: 'Working', iconType: 'working', class: 'in-progress' },
      running: { label: 'Working', iconType: 'working', class: 'running' },
      blocked: { label: 'Blocked', iconType: 'blocked', class: 'blocked' },
      pending: { label: 'Pending', iconType: 'pending', class: 'pending' },
      planning: { label: 'Planning', iconType: 'planning', class: 'planning' },
      provisional: { label: 'Provisional', iconType: 'planning', class: 'provisional' },
      stopped: { label: 'Stopped', iconType: 'stopped', class: 'stopped' },
      retired: { label: 'Retired', iconType: 'retired', class: 'retired' }
    };

    const SVG_NS = 'http://www.w3.org/2000/svg';

    function createSvgIcon(type) {
      const svg = document.createElementNS(SVG_NS, 'svg');
      svg.setAttribute('viewBox', '0 0 16 16');
      svg.setAttribute('width', '16');
      svg.setAttribute('height', '16');
      svg.setAttribute('fill', 'none');
      svg.setAttribute('stroke', 'currentColor');
      svg.setAttribute('stroke-width', '1.7');
      svg.setAttribute('stroke-linecap', 'round');
      svg.setAttribute('stroke-linejoin', 'round');
      svg.setAttribute('aria-hidden', 'true');
      svg.setAttribute('focusable', 'false');
      svg.classList.add('status-icon');

      if (type === 'complete') {
        const path = document.createElementNS(SVG_NS, 'path');
        path.setAttribute('d', 'm4 8 3 3 5-6');
        svg.appendChild(path);
      } else if (type === 'working' || type === 'in-progress' || type === 'running') {
        const circle = document.createElementNS(SVG_NS, 'circle');
        circle.setAttribute('cx', '8');
        circle.setAttribute('cy', '8');
        circle.setAttribute('r', '6');
        const path = document.createElementNS(SVG_NS, 'path');
        path.setAttribute('d', 'M8 4v4l3 2');
        svg.appendChild(circle);
        svg.appendChild(path);
      } else if (type === 'blocked') {
        const triangle = document.createElementNS(SVG_NS, 'path');
        triangle.setAttribute('d', 'm8 2 7 12H1Z');
        const mark = document.createElementNS(SVG_NS, 'path');
        mark.setAttribute('d', 'M8 6v3m0 2v.1');
        svg.appendChild(triangle);
        svg.appendChild(mark);
      } else if (type === 'pending') {
        const circle = document.createElementNS(SVG_NS, 'circle');
        circle.setAttribute('cx', '8');
        circle.setAttribute('cy', '8');
        circle.setAttribute('r', '6');
        svg.appendChild(circle);
      } else if (type === 'stopped' || type === 'pause') {
        const path = document.createElementNS(SVG_NS, 'path');
        path.setAttribute('d', 'M5 3v10M11 3v10');
        svg.appendChild(path);
      } else if (type === 'planning') {
        const path = document.createElementNS(SVG_NS, 'path');
        path.setAttribute('d', 'M4 2h8v12H4zM6 5h4M6 8h4M6 11h2');
        svg.appendChild(path);
      } else if (type === 'retired') {
        const path = document.createElementNS(SVG_NS, 'path');
        path.setAttribute('d', 'M2 8h12');
        svg.appendChild(path);
      }
      return svg;
    }

    function renderStatusBadge(container, statusKey, customLabel) {
      const conf = STATUS_CONFIG[statusKey] || STATUS_CONFIG.pending;
      const label = customLabel || conf.label;
      const content = JSON.stringify([conf.iconType, label]);
      if (renderedBadges.get(container) === content) return container;
      container.textContent = '';
      const icon = createSvgIcon(conf.iconType);
      container.appendChild(icon);
      const labelSpan = document.createElement('span');
      setText(labelSpan, label);
      container.appendChild(labelSpan);
      renderedBadges.set(container, content);
      return container;
    }

    function setText(el, text) {
      if (!el) return;
      const value = text != null ? String(text) : '';
      if (el.textContent !== value) el.textContent = value;
    }

    function formatTimeAgoMs(ts, nowMs) {
      if (!Number.isFinite(ts)) return '—';
      const diffSec = Math.max(0, Math.floor((nowMs - ts) / 1000));

      if (diffSec < 5) return 'just now';
      if (diffSec < 60) return `${diffSec}s ago`;
      const diffMin = Math.floor(diffSec / 60);
      if (diffMin < 60) return `${diffMin}m ago`;
      const diffHours = Math.floor(diffMin / 60);
      if (diffHours < 24) return `${diffHours}h ago`;
      return `${Math.floor(diffHours / 24)}d ago`;
    }

    function formatTimeAgo(isoString, nowMs) {
      if (!isoString) return '—';
      const ts = Date.parse(isoString);
      if (!Number.isFinite(ts)) return '—';
      return formatTimeAgoMs(ts, nowMs !== undefined ? nowMs : Date.now());
    }

    function updateTimeAgoDisplay() {
      const nowMs = Date.now();
      if (lastUpdatedAt) {
        setText(timeAgoVal, formatTimeAgoMs(lastUpdatedAtMs, nowMs));
      } else {
        setText(timeAgoVal, '—');
      }

      // Update relative times in change history list directly from cached refs (no querySelectorAll)
      for (let i = 0; i < renderedHistoryEntries.length; i++) {
        const entry = renderedHistoryEntries[i];
        if (Number.isFinite(entry.ts)) {
          setText(entry.timeEl, formatTimeAgoMs(entry.ts, nowMs));
        }
      }
    }
    setInterval(updateTimeAgoDisplay, 1000);

    function updateBanner() {
      if (consistencyWarning) {
        setText(reconnectText, serviceMode
          ? 'Refreshing plan… Waiting for a consistent view.'
          : 'Plan consistency conflict: unexpected rollback or modified revision bytes. Retaining last confirmed state.');
        reconnectBanner.hidden = false;
      } else if (availabilityWarning) {
        setText(reconnectText, 'Published plan unavailable or invalid. Retaining last confirmed state.');
        reconnectBanner.hidden = false;
      } else if (transportStatus !== 'connected') {
        if (currentPlan) {
          setText(
            reconnectText,
            transportStatus === 'offline'
              ? 'Server offline. Displaying last confirmed state.'
              : 'Disconnected from server. Reconnecting… Displaying last confirmed state.'
          );
          reconnectBanner.hidden = false;
        } else {
          reconnectBanner.hidden = true;
        }
      } else {
        reconnectBanner.hidden = true;
      }
    }

    function setTransportStatus(status) {
      transportStatus = status;
      connPill.className = 'status-pill';
      if (status === 'connected') {
        connPill.classList.add('status-pill--connected');
        setText(connLabel, 'Connected');
      } else if (status === 'connecting') {
        connPill.classList.add('status-pill--connecting');
        setText(connLabel, currentPlan ? 'Reconnecting…' : 'Connecting…');
      } else {
        connPill.classList.add('status-pill--offline');
        setText(connLabel, 'Offline');
      }
      updateBanner();
    }

    function renderHeader(plan) {
      const objText = plan.objective || 'Untitled Plan';
      setText(goalHeading, objText);
      if (goalHeading && typeof goalHeading.setAttribute === 'function' && lastHeaderObjective !== objText) {
        lastHeaderObjective = objText;
        goalHeading.setAttribute('data-caveman', cavemanUltra(objText, 8));
        goalHeading.setAttribute('data-full', objText);
      }

      if (plan.taskId) {
        taskIdRow.hidden = false;
        setText(taskIdVal, plan.taskId);
      } else {
        taskIdRow.hidden = true;
      }

      // Task status badge (stopped has own distinct style)
      const tStatus = plan.status || 'planning';
      const nextStatusClass = `badge badge--${tStatus}`;
      if (taskStatusVal.className !== nextStatusClass) taskStatusVal.className = nextStatusClass;
      renderStatusBadge(taskStatusVal, tStatus);

      // Execution mode badge (mode badge is neutral)
      const eMode = plan.executionMode || '—';
      if (execModeVal.className !== 'badge badge--neutral') execModeVal.className = 'badge badge--neutral';
      setText(execModeVal, eMode);

      // Revision and updated time
      const revText = plan.revision != null
        ? (plan.generation ? `Rev #${plan.revision} (${plan.generation.slice(0, 8)})` : `Rev #${plan.revision}`)
        : '—';
      setText(revVal, revText);
      if (lastUpdatedAt !== plan.updatedAt) {
        lastUpdatedAt = plan.updatedAt;
        lastUpdatedAtMs = plan.updatedAt ? Date.parse(plan.updatedAt) : NaN;
        timeAgoVal.dateTime = plan.updatedAt;
        timeAgoVal.title = new Date(plan.updatedAt).toLocaleString();
      }
      updateTimeAgoDisplay();

      // Next step indicator
      if (nextStepMeta) {
        if (!serviceMode && plan.nextStepId) {
          nextStepMeta.hidden = false;
          setText(nextStepVal, plan.nextStepId);
        } else {
          nextStepMeta.hidden = true;
        }
      }
    }

    // A long branch needs one track from its source to its last join. Reuse
    // that track after the join, so width depends only on concurrent branches.
    function assignTracks(layers, branches) {
      const release = [];
      const free = [];
      let count = 0;
      for (const [layer, steps] of layers.entries()) {
        for (const track of release[layer] || []) free.push(track);
        for (const step of steps) {
          const branch = branches.get(step.id);
          if (!branch || branch.last <= layer + 1) continue;
          branch.track = free.pop() ?? ++count;
          if (!release[branch.last]) release[branch.last] = [];
          release[branch.last].push(branch.track);
        }
      }
      return count;
    }

    const MAX_HORIZONTAL_NODE_WIDTH = 248;
    const MIN_VERTICAL_NODE_WIDTH = 124;
    const MAX_VERTICAL_NODE_WIDTH = 240;
    const COMPACT_GRAPH_BREAKPOINT = 400;

    function computeDagLayout(steps, availableWidth) {
      const stepsById = new Map();
      for (let i = 0; i < steps.length; i++) {
        stepsById.set(steps[i].id, steps[i]);
      }

      const layerMemo = new Map();
      const visiting = new Set();

      function getLayer(id) {
        const cached = layerMemo.get(id);
        if (cached !== undefined) return cached;
        if (visiting.has(id)) return 0;
        visiting.add(id);

        const step = stepsById.get(id);
        let layer = 0;
        if (step && step.dependsOn && step.dependsOn.length > 0) {
          let maxDepLayer = -1;
          for (let i = 0; i < step.dependsOn.length; i++) {
            const depId = step.dependsOn[i];
            // If dep is retired or missing, don't consider for layout layer
            if (!stepsById.has(depId)) continue;
            let depLayer = layerMemo.get(depId);
            if (depLayer === undefined) depLayer = getLayer(depId);
            if (depLayer > maxDepLayer) {
              maxDepLayer = depLayer;
            }
          }
          layer = maxDepLayer + 1;
        }

        visiting.delete(id);
        layerMemo.set(id, layer);
        return layer;
      }

      for (let i = 0; i < steps.length; i++) {
        getLayer(steps[i].id);
      }

      const layers = [];
      const branches = new Map();
      for (let i = 0; i < steps.length; i++) {
        const s = steps[i];
        const l = layerMemo.get(s.id) || 0;
        while (layers.length <= l) {
          layers.push([]);
        }
        layers[l].push(s);
        // An edge can skip a layer only when another input sets the join's depth.
        if (!s.dependsOn || s.dependsOn.length < 2) continue;
        for (const id of s.dependsOn) {
          if (!branches.has(id)) branches.set(id, { targets: [], last: l });
          const branch = branches.get(id);
          branch.targets.push(s.id);
          branch.last = Math.max(branch.last, l);
        }
      }

      const containerEl = availableWidth == null ? document.getElementById('graph-container') : null;
      const available = availableWidth != null ? availableWidth : (containerEl ? containerEl.clientWidth : 800);
      const compact = available < COMPACT_GRAPH_BREAKPOINT;
      const padding = compact ? 10 : 24;
      const regimeMin = compact ? -Infinity : COMPACT_GRAPH_BREAKPOINT;
      const regimeMax = compact ? COMPACT_GRAPH_BREAKPOINT : Infinity;
      // Give each 2px stroke a 4px lane, including at the turns. Reserve the
      // 12px arrowhead and keep any overflow inside the scrollable graph.
      const pitch = 4;
      const gutter = (assignTracks(layers, branches) + 1) * pitch;
      const extra = Math.max(0, gutter - padding);
      const gap = Math.max(36, 2 * gutter + 12);
      const horizThreshold = layers.length * 200 + (layers.length - 1) * gap + padding * 2;
      const horizontal = horizThreshold <= available;
      let maxSiblings = 1;
      for (let i = 0; i < layers.length; i++) {
        if (layers[i].length > maxSiblings) maxSiblings = layers[i].length;
      }
      const nodeWidth = horizontal
        ? Math.min(MAX_HORIZONTAL_NODE_WIDTH, (available - padding * 2 - gap * (Math.max(1, layers.length) - 1)) / Math.max(1, layers.length))
        : Math.max(MIN_VERTICAL_NODE_WIDTH, Math.min(MAX_VERTICAL_NODE_WIDTH, (available - padding * 2 - extra - 16 * (maxSiblings - 1)) / maxSiblings));
      const nodeHeight = 128;
      const positions = new Map();
      // Once cards reach a fixed width, CSS can center the whole graph without
      // changing the coordinates of every node and dependency.
      const rowWidth = layers.length * nodeWidth + (layers.length - 1) * gap;
      const vertSpan = maxSiblings * (nodeWidth + 16) - 16;
      const vertIntrinsicWidth = vertSpan + padding * 2 + extra;
      const totalWidth = horizontal
        ? Math.min(available, rowWidth + padding * 2)
        : (nodeWidth > MIN_VERTICAL_NODE_WIDTH && nodeWidth < MAX_VERTICAL_NODE_WIDTH
          ? available
          : vertIntrinsicWidth);
      const totalHeight = horizontal
        ? maxSiblings * (nodeHeight + 24) - 24 + padding * 2 + extra
        : layers.length * (nodeHeight + gap) - gap + padding * 2;

      const fixedWidth = horizontal
        ? nodeWidth === MAX_HORIZONTAL_NODE_WIDTH
        : nodeWidth === MAX_VERTICAL_NODE_WIDTH;
      let minFixedAvail = available;
      let maxFixedAvail = available;
      let maxFixedInclusive = true;
      if (horizontal && nodeWidth === MAX_HORIZONTAL_NODE_WIDTH) {
        const horizMaxWidth = layers.length * MAX_HORIZONTAL_NODE_WIDTH + (layers.length - 1) * gap + padding * 2;
        minFixedAvail = Math.max(regimeMin, horizMaxWidth);
        maxFixedAvail = regimeMax;
        maxFixedInclusive = false;
      } else if (!horizontal && nodeWidth === MAX_VERTICAL_NODE_WIDTH) {
        minFixedAvail = Math.max(regimeMin, vertIntrinsicWidth);
        maxFixedAvail = Math.min(regimeMax, horizThreshold);
        maxFixedInclusive = false;
      } else if (!horizontal && nodeWidth === MIN_VERTICAL_NODE_WIDTH) {
        const strictCap = Math.min(regimeMax, horizThreshold);
        minFixedAvail = regimeMin;
        if (vertIntrinsicWidth < strictCap) {
          maxFixedAvail = vertIntrinsicWidth;
          maxFixedInclusive = true;
        } else {
          maxFixedAvail = strictCap;
          maxFixedInclusive = false;
        }
      }

      const left = (totalWidth - rowWidth) / 2;
      let margin = horizontal ? totalHeight : totalWidth;
      for (let layerIdx = 0; layerIdx < layers.length; layerIdx++) {
        const layerSteps = layers[layerIdx];
        const width = !horizontal && layerSteps.length === 1 ? Math.min(MAX_VERTICAL_NODE_WIDTH, totalWidth - padding * 2 - extra) : nodeWidth;
        const span = layerSteps.length * (horizontal ? nodeHeight + 24 : width + 16) - (horizontal ? 24 : 16);
        for (let stepIdx = 0; stepIdx < layerSteps.length; stepIdx++) {
          const step = layerSteps[stepIdx];
          const x = horizontal ? left + layerIdx * (width + gap) : (totalWidth + extra - span) / 2 + stepIdx * (width + 16);
          const y = horizontal ? (totalHeight + extra - span) / 2 + stepIdx * (nodeHeight + 24) : padding + layerIdx * (nodeHeight + gap);
          if (stepIdx === 0) margin = Math.min(margin, horizontal ? y : x);
          // Spread the endpoints of forks and joins in the order of their opposite nodes.
          const port = (stepIdx + 1) / (layerSteps.length + 1);
          positions.set(step.id, { x, y, width, height: nodeHeight, layer: layerIdx, port });
        }
      }
      // Walk sources in layout order once. The first inputs to each join arrive
      // from the margin, followed by direct connections in sibling order.
      for (const [id, pos] of positions) {
        const branch = branches.get(id);
        if (!branch) continue;
        if (branch.track) {
          const offset = branch.track * pitch;
          pos.bypass = { track: margin - gutter + offset, leave: offset, enter: 12 + offset };
        }
        for (const targetId of branch.targets) {
          const target = positions.get(targetId);
          if (!target.inputs) target.inputs = new Map();
          if (!target.inputs.has(pos)) target.inputs.set(pos, target.inputs.size + 1);
        }
      }
      return {
        positions,
        totalWidth,
        totalHeight,
        horizontal,
        nodeWidth,
        fixedWidth,
        availableWidth: available,
        minFixedAvail,
        maxFixedAvail,
        maxFixedInclusive
      };
    }

    function isSameTopology(activeSteps, layout) {
      if (!layout || layout.stepIds.length !== activeSteps.length) return false;
      for (let i = 0; i < activeSteps.length; i++) {
        const step = activeSteps[i];
        if (step.id !== layout.stepIds[i]) return false;
        const deps = step.dependsOn;
        const prevDeps = layout.stepDeps[i];
        const depLen = deps ? deps.length : 0;
        if (depLen !== prevDeps.length) return false;
        for (let j = 0; j < depLen; j++) {
          if (deps[j] !== prevDeps[j]) return false;
        }
      }
      return true;
    }

    function computeEdgePathData(sourcePos, targetPos, horizontal) {
      const long = targetPos.layer > sourcePos.layer + 1;
      // Keep the first quarter of the source free for its route to the margin.
      const direct = sourcePos.bypass ? 0.25 + 0.75 * targetPos.port : targetPos.port;
      const start = long ? 0.15 : direct;
      const inputs = targetPos.inputs;
      const end = inputs ? inputs.get(sourcePos) / (inputs.size + 1) : 0.5;
      const x1 = horizontal ? sourcePos.x + sourcePos.width : sourcePos.x + sourcePos.width * start;
      const y1 = horizontal ? sourcePos.y + sourcePos.height * start : sourcePos.y + sourcePos.height;
      const x2 = horizontal ? targetPos.x : targetPos.x + targetPos.width * end;
      const y2 = horizontal ? targetPos.y + targetPos.height * end : targetPos.y;
      if (long) {
        const {track, leave, enter} = sourcePos.bypass;
        return horizontal
          ? `M ${x1} ${y1} h ${leave} V ${track} H ${x2 - enter} V ${y2} L ${x2} ${y2}`
          : `M ${x1} ${y1} v ${leave} H ${track} V ${y2 - enter} H ${x2} L ${x2} ${y2}`;
      }
      const bend = Math.max(18, (horizontal ? x2 - x1 : y2 - y1) / 2);
      return horizontal
        ? `M ${x1} ${y1} C ${x1 + bend} ${y1}, ${x2 - bend} ${y2}, ${x2} ${y2}`
        : `M ${x1} ${y1} C ${x1} ${y1 + bend}, ${x2} ${y2 - bend}, ${x2} ${y2}`;
    }

    function computeEdgeState(sourceStatus, targetStatus) {
      if (targetStatus === 'provisional') return 'provisional';
      if (targetStatus === 'in-progress') return 'active';
      if (sourceStatus === 'complete') return 'complete';
      return 'default';
    }

    function applyEdgeState(entry, nextState) {
      if (entry.state === nextState) return;
      const el = entry.el;
      if (entry.state && entry.state !== 'default') el.classList.remove('edge-path--' + entry.state);
      if (nextState !== 'default') el.classList.add('edge-path--' + nextState);
      el.setAttribute('marker-end', 'url(#arrow-' + nextState + ')');
      entry.state = nextState;
    }

    function clearGraphNodesAndEdges() {
      for (const rec of nodeElementsMap.values()) {
        if (rec.changeTimer && typeof clearTimeout === 'function') clearTimeout(rec.changeTimer);
        rec.nodeEl.remove();
      }
      nodeElementsMap.clear();
      for (const entry of edgeElementsMap.values()) {
        entry.el.remove();
      }
      edgeElementsMap.clear();
      incidentEdgesMap.clear();
      lastStepStatuses.clear();
      cachedLayout = null;
    }

    function renderEdges(steps, positions, horizontal, topologyChanged, layoutChanged) {
      if (!topologyChanged && !layoutChanged) {
        // Status-only fast path: touch ONLY edges incident to steps whose status changed
        const changedStepIds = [];
        for (let i = 0; i < steps.length; i++) {
          const step = steps[i];
          if (lastStepStatuses.get(step.id) !== step.status) {
            changedStepIds.push(step.id);
            lastStepStatuses.set(step.id, step.status);
          }
        }
        for (let i = 0; i < changedStepIds.length; i++) {
          const incident = incidentEdgesMap.get(changedStepIds[i]);
          if (!incident) continue;
          for (let j = 0; j < incident.length; j++) {
            const entry = incident[j];
            applyEdgeState(entry, computeEdgeState(
              lastStepStatuses.get(entry.fromId),
              lastStepStatuses.get(entry.toId)
            ));
          }
        }
        return;
      }

      if (!topologyChanged && layoutChanged) {
        // Resize / layout-only path: reuse every SVG <path>, update d & any changed states
        for (let i = 0; i < steps.length; i++) {
          lastStepStatuses.set(steps[i].id, steps[i].status);
        }
        for (const entry of edgeElementsMap.values()) {
          const sourcePos = positions.get(entry.fromId);
          const targetPos = positions.get(entry.toId);
          if (!sourcePos || !targetPos) continue;
          const pathData = computeEdgePathData(sourcePos, targetPos, horizontal);
          if (entry.d !== pathData) {
            entry.el.setAttribute('d', pathData);
            entry.d = pathData;
          }
          applyEdgeState(entry, computeEdgeState(
            lastStepStatuses.get(entry.fromId),
            lastStepStatuses.get(entry.toId)
          ));
        }
        return;
      }

      // Topology changed: reconcile keyed edge pool & rebuild incident-edge index
      lastStepStatuses.clear();
      for (let i = 0; i < steps.length; i++) {
        lastStepStatuses.set(steps[i].id, steps[i].status);
      }
      incidentEdgesMap.clear();
      const seenEdgeKeys = new Set();
      const useFrag = typeof document.createDocumentFragment === 'function';
      let edgeFrag = null;

      for (let i = 0; i < steps.length; i++) {
        const step = steps[i];
        const targetPos = positions.get(step.id);
        if (!targetPos) continue;
        const deps = step.dependsOn;
        if (!deps || deps.length === 0) continue;

        for (let j = 0; j < deps.length; j++) {
          const depId = deps[j];
          const sourcePos = positions.get(depId);
          if (!sourcePos) continue;

          const baseKey = `${depId.length}:${depId}:${step.id}`;
          let key = baseKey;
          if (seenEdgeKeys.has(key)) {
            let suffix = 1;
            while (seenEdgeKeys.has(`${suffix}#${baseKey}`)) suffix++;
            key = `${suffix}#${baseKey}`;
          }
          seenEdgeKeys.add(key);

          const pathData = computeEdgePathData(sourcePos, targetPos, horizontal);
          const nextState = computeEdgeState(lastStepStatuses.get(depId), step.status);

          let entry = edgeElementsMap.get(key);
          if (entry) {
            if (entry.d !== pathData) {
              entry.el.setAttribute('d', pathData);
              entry.d = pathData;
            }
            applyEdgeState(entry, nextState);
          } else {
            const pathEl = document.createElementNS(SVG_NS, 'path');
            pathEl.setAttribute('d', pathData);
            pathEl.classList.add('edge-path');
            entry = { el: pathEl, fromId: depId, toId: step.id, d: pathData, state: null };
            applyEdgeState(entry, nextState);
            if (useFrag) {
              if (!edgeFrag) edgeFrag = document.createDocumentFragment();
              edgeFrag.appendChild(pathEl);
            } else {
              graphSvg.appendChild(pathEl);
            }
            edgeElementsMap.set(key, entry);
          }

          let fromList = incidentEdgesMap.get(depId);
          if (!fromList) {
            fromList = [];
            incidentEdgesMap.set(depId, fromList);
          }
          fromList.push(entry);
          if (step.id !== depId) {
            let toList = incidentEdgesMap.get(step.id);
            if (!toList) {
              toList = [];
              incidentEdgesMap.set(step.id, toList);
            }
            toList.push(entry);
          }
        }
      }

      for (const [key, entry] of edgeElementsMap.entries()) {
        if (!seenEdgeKeys.has(key)) {
          entry.el.remove();
          edgeElementsMap.delete(key);
        }
      }

      if (edgeFrag) graphSvg.appendChild(edgeFrag);
    }

    function renderNodes(steps, positions, topologyChanged) {
      if (topologyChanged) {
        const currentStepIds = new Set();
        for (let i = 0; i < steps.length; i++) currentStepIds.add(steps[i].id);
        for (const [id, rec] of nodeElementsMap.entries()) {
          if (!currentStepIds.has(id)) {
            if (rec.changeTimer && typeof clearTimeout === 'function') clearTimeout(rec.changeTimer);
            rec.nodeEl.remove();
            nodeElementsMap.delete(id);
          }
        }
      }

      const useFrag = typeof document.createDocumentFragment === 'function';
      let nodeFrag = null;

      for (let i = 0; i < steps.length; i++) {
        const step = steps[i];
        const pos = positions.get(step.id);
        if (!pos) continue;

        let rec = nodeElementsMap.get(step.id);
        const isNew = !rec;

        if (isNew) {
          const nodeEl = document.createElement('div');
          nodeEl.className = 'step-node';
          nodeEl.setAttribute('role', 'button');
          nodeEl.setAttribute('tabindex', '0');
          nodeEl.setAttribute('aria-pressed', 'false');
          nodeEl.setAttribute('aria-controls', 'details-container');

          const headerEl = document.createElement('div');
          headerEl.className = 'node-header';

          const idWrap = document.createElement('span');
          idWrap.className = 'node-id-group';

          const idEl = document.createElement('span');
          idEl.className = 'node-id';
          setText(idEl, step.id);
          idWrap.appendChild(idEl);

          const nextBadge = document.createElement('span');
          nextBadge.className = serviceMode ? 'node-current-badge' : 'node-next-badge';
          nextBadge.hidden = true;
          setText(nextBadge, serviceMode ? 'Current' : 'Next');
          idWrap.appendChild(nextBadge);

          headerEl.appendChild(idWrap);

          const badgeEl = document.createElement('span');
          badgeEl.className = 'node-status-badge';

          const titleEl = document.createElement('div');
          titleEl.className = 'node-title';

          nodeEl.appendChild(headerEl);
          nodeEl.appendChild(badgeEl);
          nodeEl.appendChild(titleEl);

          const stepId = step.id;
          const activate = () => {
            selectStep(stepId);
            if (nodeEl.dataset.status === 'provisional') document.getElementById('details-title')?.focus();
          };
          nodeEl.addEventListener('click', activate);
          nodeEl.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' || e.key === ' ') {
              e.preventDefault();
              activate();
            }
          });

          if (useFrag) {
            if (!nodeFrag) nodeFrag = document.createDocumentFragment();
            nodeFrag.appendChild(nodeEl);
          } else {
            graphNodes.appendChild(nodeEl);
          }
          rec = {
            nodeEl,
            idEl,
            nextBadge,
            badgeEl,
            titleEl,
            lastTitle: null,
            lastStatus: null,
            lastX: NaN,
            lastY: NaN,
            lastWidth: NaN,
            lastHeight: NaN,
            lastIsNext: false,
            lastSelected: false,
            changing: false,
            changeTimer: null
          };
          nodeElementsMap.set(stepId, rec);
        }

        const isNext = route.currentId === step.id && step.status !== 'complete' && step.status !== 'retired';
        const isSelected = step.id === selectedStepId;
        const posChanged = isNew || rec.lastX !== pos.x || rec.lastY !== pos.y;
        const sizeChanged = isNew || rec.lastWidth !== pos.width || rec.lastHeight !== pos.height;
        const statusChanged = !isNew && rec.lastStatus !== step.status;
        const statusOrNew = isNew || statusChanged;
        const titleChanged = isNew || rec.lastTitle !== step.title;
        const nextChanged = isNew || rec.lastIsNext !== isNext;
        const selectedChanged = isNew || rec.lastSelected !== isSelected;

        if (!posChanged && !sizeChanged && !statusOrNew && !titleChanged && !nextChanged && !selectedChanged) {
          continue;
        }

        const sConf = STATUS_CONFIG[step.status] || STATUS_CONFIG.pending;

        if (posChanged) {
          rec.nodeEl.style.transform = `translate(${pos.x}px, ${pos.y}px)`;
          rec.lastX = pos.x;
          rec.lastY = pos.y;
        }
        if (sizeChanged) {
          rec.nodeEl.style.width = `${pos.width}px`;
          rec.nodeEl.style.height = `${pos.height}px`;
          rec.lastWidth = pos.width;
          rec.lastHeight = pos.height;
        }
        if (statusOrNew || titleChanged) {
          rec.nodeEl.setAttribute('aria-label', `Step ${step.id} (${sConf.label}): ${step.title}`);
        }
        if (titleChanged) {
          rec.nodeEl.title = step.title;
          setText(rec.titleEl, step.title);
          rec.titleEl.title = step.title;
          rec.titleEl.setAttribute('aria-label', step.title);
          rec.titleEl.setAttribute('data-caveman', cavemanUltra(step.title, 6));
          rec.lastTitle = step.title;
        }

        if (statusChanged) {
          if (rec.changeTimer && typeof clearTimeout === 'function') clearTimeout(rec.changeTimer);
          rec.changing = true;
          const targetRec = rec;
          rec.changeTimer = setTimeout(() => {
            targetRec.changeTimer = null;
            targetRec.changing = false;
            targetRec.nodeEl.classList.remove('step-node--changed');
          }, 800);
        }

        if (statusOrNew) {
          rec.nodeEl.dataset.status = step.status;
          rec.lastStatus = step.status;
          rec.badgeEl.className = `node-status-badge badge badge--${sConf.class}`;
          renderStatusBadge(rec.badgeEl, step.status);
        }

        if (nextChanged) {
          rec.nextBadge.hidden = !isNext;
          rec.nodeEl.setAttribute('aria-current', isNext ? 'step' : 'false');
          rec.lastIsNext = isNext;
        }

        if (selectedChanged) {
          rec.nodeEl.setAttribute('aria-pressed', isSelected ? 'true' : 'false');
          rec.lastSelected = isSelected;
        }

        if (statusOrNew || nextChanged || selectedChanged) {
          let cls = `step-node step-node--${sConf.class}`;
          if (rec.changing) cls += ' step-node--changed';
          if (isSelected) cls += ' step-node--selected';
          if (isNext) cls += ' step-node--next';
          rec.nodeEl.className = cls;
        }
      }

      if (nodeFrag) graphNodes.appendChild(nodeFrag);
    }

    function syncRetiredSelection() {
      if (!retiredList || retiredList.children.length === 0) return;
      const retiredItems = retiredList.querySelectorAll('.retired-item');
      retiredItems.forEach(el => {
        const idTag = el.querySelector('.task-id-code');
        const isSelected = Boolean(idTag && idTag.textContent === selectedStepId);
        if (el.classList.contains('retired-item--selected') !== isSelected) {
          if (isSelected) {
            el.classList.add('retired-item--selected');
          } else {
            el.classList.remove('retired-item--selected');
          }
        }
        const pressed = isSelected ? 'true' : 'false';
        if (el.getAttribute('aria-pressed') !== pressed) {
          el.setAttribute('aria-pressed', pressed);
        }
      });
    }

    function renderRetired(retiredSteps) {
      if (!retiredSection || !retiredCount || !retiredList) return;
      if ((!retiredSteps || retiredSteps.length === 0) && renderedRetiredContent === '[]') return;
      const content = !retiredSteps || retiredSteps.length === 0
        ? '[]'
        : JSON.stringify(retiredSteps.map(step => [step.id, step.title, step.retiredReason || '']));
      if (renderedRetiredContent === content) {
        syncRetiredSelection();
        return;
      }
      renderedRetiredContent = content;

      if (!retiredSteps || retiredSteps.length === 0) {
        retiredSection.hidden = true;
        retiredList.textContent = '';
        setText(retiredCount, '0');
        return;
      }

      retiredSection.hidden = false;
      setText(retiredCount, String(retiredSteps.length));
      retiredList.textContent = '';

      retiredSteps.forEach(step => {
        const itemEl = document.createElement('div');
        const isSelected = step.id === selectedStepId;
        itemEl.className = 'retired-item';
        itemEl.setAttribute('role', 'button');
        itemEl.setAttribute('tabindex', '0');
        itemEl.setAttribute('aria-pressed', isSelected ? 'true' : 'false');
        itemEl.setAttribute('aria-controls', 'details-container');
        itemEl.setAttribute('aria-label', `Retired step ${step.id}: ${step.title}`);
        if (isSelected) {
          itemEl.classList.add('retired-item--selected');
        }

        const headerEl = document.createElement('div');
        headerEl.className = 'retired-item-header';

        const idEl = document.createElement('code');
        idEl.className = 'task-id-code';
        setText(idEl, step.id);

        const titleEl = document.createElement('span');
        titleEl.className = 'retired-item-title';
        setText(titleEl, step.title);

        headerEl.appendChild(idEl);
        headerEl.appendChild(titleEl);
        itemEl.appendChild(headerEl);

        if (step.retiredReason) {
          const reasonEl = document.createElement('div');
          reasonEl.className = 'retired-item-reason';
          setText(reasonEl, `Reason: ${step.retiredReason}`);
          itemEl.appendChild(reasonEl);
        }

        itemEl.addEventListener('click', () => selectStep(step.id));
        itemEl.addEventListener('keydown', (e) => {
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            selectStep(step.id);
          }
        });
        retiredList.appendChild(itemEl);
      });
    }

    function readGraphContainerWidth() {
      if (hasResizeObserver && lastObservedGraphWidth !== null) {
        return lastObservedGraphWidth;
      }
      const containerEl = document.getElementById('graph-container');
      return containerEl ? containerEl.clientWidth : 800;
    }

    function isWidthInInvariantRange(layout, width) {
      if (!layout) return false;
      if (layout.availableWidth === width) return true;
      return width >= layout.minFixedAvail &&
        (layout.maxFixedInclusive ? width <= layout.maxFixedAvail : width < layout.maxFixedAvail);
    }

    function renderGraph(availableWidth) {
      const resolvedWidth = availableWidth != null ? availableWidth : readGraphContainerWidth();
      if (
        cachedLayout &&
        cachedLayout.routeRef === route &&
        cachedLayout.planStepsRef === currentPlan.steps &&
        cachedLayout.executableOnly === executableOnly &&
        cachedLayout.selectedStepId === selectedStepId &&
        isWidthInInvariantRange(cachedLayout, resolvedWidth)
      ) {
        cachedLayout.availableWidth = resolvedWidth;
        return;
      }

      const allSteps = executableOnly ? currentPlan.steps : route.steps;
      // Retired steps are excluded from map DAG layout
      const activeSteps = [];
      const retiredSteps = [];
      for (let i = 0; i < allSteps.length; i++) {
        if (allSteps[i].status === 'retired') retiredSteps.push(allSteps[i]);
        else activeSteps.push(allSteps[i]);
      }

      if (serviceMode && mapViews) {
        setText(document.getElementById('map-full-count'), route.steps.length - retiredSteps.length);
        setText(document.getElementById('map-executable-count'), currentPlan.steps.length - retiredSteps.length);
        provisionalKey.hidden = executableOnly || route.steps.length === currentPlan.steps.length;
      }

      if (activeSteps.length === 0) {
        graphEmpty.hidden = false;
        setText(graphEmpty, executableOnly ? 'No executable steps in this view.' : 'No active steps in this plan.');
        graphViewport.hidden = true;
        clearGraphNodesAndEdges();
        renderRetired(retiredSteps);
        return;
      }

      graphEmpty.hidden = true;
      graphViewport.hidden = false;

      const topologyChanged = !isSameTopology(activeSteps, cachedLayout);
      const widthChanged = !topologyChanged && !isWidthInInvariantRange(cachedLayout, resolvedWidth);
      let geometryChanged = topologyChanged;

      if (topologyChanged || widthChanged) {
        const computed = computeDagLayout(activeSteps, resolvedWidth);
        const prevLayout = cachedLayout;
        geometryChanged = topologyChanged || !prevLayout ||
          prevLayout.totalWidth !== computed.totalWidth ||
          prevLayout.totalHeight !== computed.totalHeight ||
          prevLayout.horizontal !== computed.horizontal ||
          prevLayout.nodeWidth !== computed.nodeWidth ||
          prevLayout.fixedWidth !== computed.fixedWidth;

        const stepIds = topologyChanged ? activeSteps.map(s => s.id) : prevLayout.stepIds;
        const stepDeps = topologyChanged
          ? activeSteps.map(s => (s.dependsOn ? s.dependsOn.slice() : []))
          : prevLayout.stepDeps;
        cachedLayout = {
          stepIds,
          stepDeps,
          availableWidth: computed.availableWidth,
          minFixedAvail: computed.minFixedAvail,
          maxFixedAvail: computed.maxFixedAvail,
          maxFixedInclusive: computed.maxFixedInclusive,
          positions: geometryChanged ? computed.positions : prevLayout.positions,
          totalWidth: computed.totalWidth,
          totalHeight: computed.totalHeight,
          horizontal: computed.horizontal,
          nodeWidth: computed.nodeWidth,
          fixedWidth: computed.fixedWidth,
          routeRef: route,
          planStepsRef: currentPlan.steps,
          executableOnly,
          selectedStepId
        };

        if (geometryChanged) {
          graphViewport.dataset.fixedWidth = String(computed.fixedWidth);
          graphViewport.style.width = `${computed.totalWidth}px`;
          graphViewport.style.height = `${computed.totalHeight}px`;
          graphSvg.setAttribute('width', String(computed.totalWidth));
          graphSvg.setAttribute('height', String(computed.totalHeight));
          graphSvg.setAttribute('viewBox', `0 0 ${computed.totalWidth} ${computed.totalHeight}`);
        }
      } else {
        cachedLayout.availableWidth = resolvedWidth;
        cachedLayout.routeRef = route;
        cachedLayout.planStepsRef = currentPlan.steps;
        cachedLayout.executableOnly = executableOnly;
        cachedLayout.selectedStepId = selectedStepId;
      }

      renderEdges(activeSteps, cachedLayout.positions, cachedLayout.horizontal, topologyChanged, geometryChanged);
      renderNodes(activeSteps, cachedLayout.positions, topologyChanged);
      renderRetired(retiredSteps);
    }

    function showMap(selection, width) {
      const steps = executableOnly ? currentPlan.steps : route.steps;
      selectedStepId = steps.some(step => step.id === selection) ? selection : route.defaultId;
      renderGraph(width);
      renderDetails();
    }

    if (serviceMode && fullView && executableView) {
      fullView.checked = !executableOnly;
      executableView.checked = executableOnly;
      const switchView = () => {
        executableOnly = executableView.checked;
        // Keep only the filter on this page's history entry, including across reloads.
        try {
          history.replaceState({...history.state, executableOnly}, '');
        } catch {
          // A browser may restrict history updates. The live view still works.
        }
        if (currentPlan) showMap(selectedStepId);
      };
      fullView.addEventListener('change', switchView);
      executableView.addEventListener('change', switchView);
    }

    function selectStep(stepId) {
      const prevSelectedId = selectedStepId;
      selectedStepId = stepId;
      if (pendingLegacyRafId !== null && !pendingIdentityReset && acceptedPlan &&
          (acceptedPlan.steps || []).some(s => s.id === stepId)) {
        pendingSelectedStepId = stepId;
      }

      if (prevSelectedId && prevSelectedId !== stepId) {
        const prevRec = nodeElementsMap.get(prevSelectedId);
        if (prevRec) {
          prevRec.nodeEl.classList.remove('step-node--selected');
          prevRec.nodeEl.setAttribute('aria-pressed', 'false');
          prevRec.lastSelected = false;
        }
      }
      const nextRec = nodeElementsMap.get(stepId);
      if (nextRec) {
        nextRec.nodeEl.classList.add('step-node--selected');
        nextRec.nodeEl.setAttribute('aria-pressed', 'true');
        nextRec.lastSelected = true;
      }
      if (cachedLayout) cachedLayout.selectedStepId = stepId;

      syncRetiredSelection();

      renderDetails();
    }

    function prerequisiteTitle(id, title) {
      return title && title.length <= 72 ? title : id;
    }

    function updateDepTag(entry, step) {
      const status = step?.status || 'pending';
      const label = entry.named ? prerequisiteTitle(entry.id, step?.title) : entry.id;
      if (entry.status === status && entry.label === label) return;
      const conf = STATUS_CONFIG[status] || STATUS_CONFIG.pending;
      const name = label === entry.id ? label : `${label} [${entry.id}]`;
      entry.btn.setAttribute('aria-label', `Jump to prerequisite step ${name} (${conf.label})`);
      setText(entry.labelEl, label);
      entry.badgeEl.className = `dep-status-badge badge badge--${conf.class}`;
      renderStatusBadge(entry.badgeEl, status);
      entry.status = status;
      entry.label = label;
    }

    function createDepTagEntry(depId, step, named) {
      const depTag = document.createElement('button');
      depTag.type = 'button';
      depTag.className = 'dep-tag';
      const badgeEl = depTag.appendChild(document.createElement('span'));
      const labelEl = depTag.appendChild(document.createElement('span'));
      labelEl.className = named ? 'dep-tag-title' : 'dep-tag-id';
      const entry = {id: depId, named, btn: depTag, badgeEl, labelEl};
      updateDepTag(entry, step);

      depTag.addEventListener('click', () => {
        selectStep(depId);
        const targetRec = nodeElementsMap.get(depId);
        if (targetRec && typeof targetRec.nodeEl.focus === 'function') targetRec.nodeEl.focus();
      });

      return entry;
    }

    function populateDetailPrereqs(depSec, deps, stepsById, named) {
      const depItems = [];
      let depList = null;
      let noDepsEl = null;
      if (deps.length > 0) {
        depList = document.createElement('div');
        depList.style.display = 'flex';
        depList.style.flexWrap = 'wrap';
        depList.style.gap = '6px';
        for (let i = 0; i < deps.length; i++) {
          const depId = deps[i];
          const depStep = stepsById.get(depId);
          const entry = createDepTagEntry(depId, depStep, named);
          depItems.push(entry);
          depList.appendChild(entry.btn);
        }
        depSec.appendChild(depList);
      } else {
        noDepsEl = document.createElement('span');
        noDepsEl.style.color = 'var(--ink-muted)';
        noDepsEl.style.fontSize = '12px';
        setText(noDepsEl, 'None (root step)');
        depSec.appendChild(noDepsEl);
      }
      return { depList, noDepsEl, depItems };
    }

    function createEvidenceEntry(evText) {
      const li = document.createElement('li');
      li.className = 'evidence-item';

      const marker = document.createElement('span');
      marker.className = 'evidence-marker';
      setText(marker, '•');

      const textEl = document.createElement('span');
      setText(textEl, evText);

      li.appendChild(marker);
      li.appendChild(textEl);
      return { li, textEl, text: evText };
    }

    function renderDetails() {
      const steps = route.steps;
      if (steps.length === 0) {
        if (renderedDetailsEmptyState === 'empty') return;
        renderedDetailsEmptyState = 'empty';
        detailsDom = null;
        detailsContainer.textContent = '';
        const p = document.createElement('p');
        p.className = 'empty-message';
        setText(p, 'No step details available.');
        detailsContainer.appendChild(p);
        return;
      }

      const stepsById = new Map();
      for (let i = 0; i < steps.length; i++) {
        stepsById.set(steps[i].id, steps[i]);
      }
      const step = stepsById.get(selectedStepId);

      if (!step) {
        if (renderedDetailsEmptyState === 'unselected') return;
        renderedDetailsEmptyState = 'unselected';
        detailsDom = null;
        detailsContainer.textContent = '';
        const p = document.createElement('p');
        p.className = 'empty-message';
        setText(p, 'Select a node in the dependency map or retired list to view checks and evidence.');
        detailsContainer.appendChild(p);
        return;
      }

      renderedDetailsEmptyState = null;

      const hasRet = Boolean(step.status === 'retired' && step.retiredReason);
      const hasSum = Boolean(step.summary);
      const hasDet = Boolean(step.details);
      const provisional = step.status === 'provisional';
      const checkVal = provisional ? step.condition : step.check || 'None specified.';
      const deps = step.dependsOn || [];
      const evidence = step.evidence || [];

      if (detailsDom && detailsDom.stepId === step.id && detailsDom.provisional === provisional &&
          detailsDom.hasRet === hasRet && detailsDom.hasSum === hasSum && detailsDom.hasDet === hasDet) {
        // Incremental in-place patch for the currently selected step
        if (detailsDom.lastStatus !== step.status) {
          const sConf = STATUS_CONFIG[step.status] || STATUS_CONFIG.pending;
          detailsDom.statusBadge.className = `badge badge--${sConf.class}`;
          renderStatusBadge(detailsDom.statusBadge, step.status);
          detailsDom.lastStatus = step.status;
          if (detailsDom.noEvEl && evidence.length === 0) {
            setText(detailsDom.noEvEl, step.status === 'complete' ? 'No evidence recorded.' : 'Awaiting step verification.');
          }
        }
        if (detailsDom.lastTitle !== step.title) {
          setText(detailsDom.h3, step.title);
          detailsDom.lastTitle = step.title;
        }
        if (hasRet && detailsDom.lastRetiredReason !== step.retiredReason) {
          setText(detailsDom.retText, step.retiredReason);
          detailsDom.lastRetiredReason = step.retiredReason;
        }
        if (hasSum && detailsDom.lastSummary !== step.summary) {
          setText(detailsDom.sumText, step.summary);
          detailsDom.lastSummary = step.summary;
        }
        if (hasDet && detailsDom.lastDetails !== step.details) {
          setText(detailsDom.detText, step.details);
          detailsDom.lastDetails = step.details;
        }
        if (detailsDom.lastCheck !== checkVal) {
          setText(detailsDom.checkText, checkVal);
          detailsDom.lastCheck = checkVal;
        }

        // Prerequisites: O(D) check using stepsById map
        let depsIdSame = deps.length === detailsDom.depItems.length;
        if (depsIdSame) {
          for (let i = 0; i < deps.length; i++) {
            if (deps[i] !== detailsDom.depItems[i].id) {
              depsIdSame = false;
              break;
            }
          }
        }
        if (depsIdSame) {
          // Keep focused buttons attached when a prerequisite is renamed or promoted.
          for (let i = 0; i < deps.length; i++) {
            updateDepTag(detailsDom.depItems[i], stepsById.get(deps[i]));
          }
        } else {
          // Prerequisite ID list changed: reconcile depSec content
          if (detailsDom.depList) { detailsDom.depList.remove(); detailsDom.depList = null; }
          if (detailsDom.noDepsEl) { detailsDom.noDepsEl.remove(); detailsDom.noDepsEl = null; }
          const rebuilt = populateDetailPrereqs(detailsDom.depSec, deps, stepsById, provisional);
          detailsDom.depList = rebuilt.depList;
          detailsDom.noDepsEl = rebuilt.noDepsEl;
          detailsDom.depItems = rebuilt.depItems;
        }

        // Evidence: incremental append/update/trim without touching prerequisites
        if (evidence.length === 0) {
          if (detailsDom.evList) {
            detailsDom.evList.remove();
            detailsDom.evList = null;
            detailsDom.evItems = [];
          }
          if (!detailsDom.noEvEl) {
            const noEv = document.createElement('span');
            noEv.style.color = 'var(--ink-muted)';
            noEv.style.fontSize = '12px';
            detailsDom.evSec.appendChild(noEv);
            detailsDom.noEvEl = noEv;
          }
          setText(detailsDom.noEvEl, step.status === 'complete' ? 'No evidence recorded.' : 'Awaiting step verification.');
        } else {
          if (detailsDom.noEvEl) {
            detailsDom.noEvEl.remove();
            detailsDom.noEvEl = null;
          }
          if (!detailsDom.evList) {
            const evList = document.createElement('ul');
            evList.className = 'evidence-list';
            detailsDom.evSec.appendChild(evList);
            detailsDom.evList = evList;
          }
          const items = detailsDom.evItems;
          const common = Math.min(items.length, evidence.length);
          for (let i = 0; i < common; i++) {
            if (items[i].text !== evidence[i]) {
              setText(items[i].textEl, evidence[i]);
              items[i].text = evidence[i];
            }
          }
          for (let i = common; i < evidence.length; i++) {
            const entry = createEvidenceEntry(evidence[i]);
            items.push(entry);
            detailsDom.evList.appendChild(entry.li);
          }
          while (items.length > evidence.length) {
            items.pop().li.remove();
          }
        }
        return;
      }

      // Full render for a newly selected step (or changed optional section layout)
      detailsContainer.textContent = '';

      const sConf = STATUS_CONFIG[step.status] || STATUS_CONFIG.pending;

      const titleSec = document.createElement('div');
      titleSec.className = 'detail-section';
      const titleHeader = document.createElement('div');
      titleHeader.className = 'detail-title-header';

      const idTag = document.createElement('code');
      idTag.className = 'task-id-code';
      setText(idTag, step.id);

      const statusBadge = document.createElement('span');
      statusBadge.className = `badge badge--${sConf.class}`;
      renderStatusBadge(statusBadge, step.status);

      titleHeader.appendChild(idTag);
      titleHeader.appendChild(statusBadge);

      const h3 = document.createElement('h3');
      h3.style.fontSize = '15px';
      h3.style.fontWeight = '600';
      h3.style.marginTop = '6px';
      setText(h3, step.title);

      titleSec.appendChild(titleHeader);
      titleSec.appendChild(h3);
      detailsContainer.appendChild(titleSec);

      // Retired Reason if retired
      let retText = null;
      if (hasRet) {
        const retSec = document.createElement('div');
        retSec.className = 'detail-section';
        const retLabel = document.createElement('span');
        retLabel.className = 'detail-label';
        setText(retLabel, 'Retirement Reason');
        retSec.appendChild(retLabel);

        retText = document.createElement('div');
        retText.className = 'detail-value-text';
        setText(retText, step.retiredReason);
        retSec.appendChild(retText);
        detailsContainer.appendChild(retSec);
      }

      // Summary
      let sumText = null;
      if (hasSum) {
        const sumSec = document.createElement('div');
        sumSec.className = 'detail-section';
        const sumLabel = document.createElement('span');
        sumLabel.className = 'detail-label';
        setText(sumLabel, 'Summary');
        sumSec.appendChild(sumLabel);

        sumText = document.createElement('div');
        sumText.className = 'detail-value-text';
        setText(sumText, step.summary);
        sumSec.appendChild(sumText);
        detailsContainer.appendChild(sumSec);
      }

      // Details
      let detText = null;
      if (hasDet) {
        const detSec = document.createElement('div');
        detSec.className = 'detail-section';
        const detLabel = document.createElement('span');
        detLabel.className = 'detail-label';
        setText(detLabel, 'Details');
        detSec.appendChild(detLabel);

        detText = document.createElement('div');
        detText.className = 'detail-value-text';
        setText(detText, step.details);
        detSec.appendChild(detText);
        detailsContainer.appendChild(detSec);
      }

      // Prerequisites
      const depSec = document.createElement('div');
      depSec.className = 'detail-section';
      const depLabel = document.createElement('span');
      depLabel.className = 'detail-label';
      setText(depLabel, 'Prerequisites');
      depSec.appendChild(depLabel);

      const { depList, noDepsEl, depItems } = populateDetailPrereqs(depSec, deps, stepsById, provisional);
      detailsContainer.appendChild(depSec);

      // Check
      const checkSec = document.createElement('div');
      checkSec.className = 'detail-section';
      const checkLabel = document.createElement('span');
      checkLabel.className = 'detail-label';
      setText(checkLabel, provisional ? 'Ready for planning when' : 'Verification Check');
      checkSec.appendChild(checkLabel);

      const checkText = document.createElement('div');
      checkText.className = 'detail-value-text';
      setText(checkText, checkVal);
      checkSec.appendChild(checkText);
      detailsContainer.appendChild(checkSec);

      // Evidence
      const evSec = document.createElement('div');
      evSec.className = 'detail-section';
      const evLabel = document.createElement('span');
      evLabel.className = 'detail-label';
      setText(evLabel, 'Evidence');
      evSec.appendChild(evLabel);

      let evList = null;
      let noEvEl = null;
      const evItems = [];
      if (evidence.length > 0) {
        evList = document.createElement('ul');
        evList.className = 'evidence-list';

        for (let i = 0; i < evidence.length; i++) {
          const entry = createEvidenceEntry(evidence[i]);
          evItems.push(entry);
          evList.appendChild(entry.li);
        }
        evSec.appendChild(evList);
      } else {
        noEvEl = document.createElement('span');
        noEvEl.style.color = 'var(--ink-muted)';
        noEvEl.style.fontSize = '12px';
        setText(noEvEl, step.status === 'complete' ? 'No evidence recorded.' : 'Awaiting step verification.');
        evSec.appendChild(noEvEl);
      }
      if (!provisional) detailsContainer.appendChild(evSec);

      detailsDom = {
        stepId: step.id,
        provisional,
        hasRet,
        hasSum,
        hasDet,
        statusBadge,
        lastStatus: step.status,
        h3,
        lastTitle: step.title,
        retText,
        lastRetiredReason: hasRet ? step.retiredReason : null,
        sumText,
        lastSummary: hasSum ? step.summary : null,
        detText,
        lastDetails: hasDet ? step.details : null,
        depSec,
        depList,
        noDepsEl,
        depItems,
        checkText,
        lastCheck: checkVal,
        evSec,
        evList,
        noEvEl,
        evItems
      };
    }

    function historyEntryKey(entry) {
      return `${entry.revision}\0${entry.timestamp || ''}\0${entry.summary || 'Plan updated.'}\0${entry.authorizationNote || ''}\0${entry.recoveryNote || ''}`;
    }

    function createHistoryItemRecord(entry, key, nowMs) {
      const li = document.createElement('li');
      li.className = 'history-item';

      const meta = document.createElement('div');
      meta.className = 'history-meta';

      const rev = document.createElement('span');
      rev.className = 'history-rev';
      setText(rev, `Rev #${entry.revision}`);

      const time = document.createElement('time');
      time.className = 'history-time tabular';
      const ts = entry.timestamp ? Date.parse(entry.timestamp) : NaN;
      setText(time, Number.isFinite(ts) ? formatTimeAgoMs(ts, nowMs) : '—');
      time.setAttribute('title', entry.timestamp || '');

      meta.appendChild(rev);
      meta.appendChild(time);

      const summary = document.createElement('div');
      summary.className = 'history-summary';
      setText(summary, entry.summary || 'Plan updated.');

      li.appendChild(meta);
      li.appendChild(summary);

      if (entry.authorizationNote) {
        const authNoteEl = document.createElement('div');
        authNoteEl.className = 'history-note history-note--auth';
        setText(authNoteEl, `Auth: ${entry.authorizationNote}`);
        li.appendChild(authNoteEl);
      }

      if (entry.recoveryNote) {
        const recNoteEl = document.createElement('div');
        recNoteEl.className = 'history-note history-note--rec';
        setText(recNoteEl, `Recovery: ${entry.recoveryNote}`);
        li.appendChild(recNoteEl);
      }

      return { key, li, timeEl: time, ts };
    }

    function renderHistory(plan) {
      const history = plan.history || [];
      if (history.length === 0) {
        if (!renderedHistoryEmpty || renderedHistoryEntries.length > 0) {
          historyList.textContent = '';
          renderedHistoryEntries = [];
          renderedHistoryEmpty = true;
        }
        historyEmpty.hidden = false;
        return;
      }

      const nextLen = history.length;
      const nextKeys = new Array(nextLen);
      for (let i = 0; i < nextLen; i++) {
        nextKeys[i] = historyEntryKey(history[i]);
      }

      const prev = renderedHistoryEntries;
      const prevLen = prev.length;

      // Fast no-op check: identical history list
      if (prevLen === nextLen) {
        let identical = true;
        for (let i = 0; i < nextLen; i++) {
          if (prev[i].key !== nextKeys[i]) {
            identical = false;
            break;
          }
        }
        if (identical) return;
      }

      renderedHistoryEmpty = false;
      historyEmpty.hidden = true;
      const nowMs = Date.now();

      // Check for monotonic append or sliding window over renderedHistoryEntries
      if (prevLen > 0) {
        let matchedOffset = -1;
        for (let offset = 0; offset < prevLen; offset++) {
          const overlap = prevLen - offset;
          if (overlap > nextLen) continue;
          if (prev[offset].key !== nextKeys[0]) continue;
          let allMatch = true;
          for (let j = 1; j < overlap; j++) {
            if (prev[offset + j].key !== nextKeys[j]) {
              allMatch = false;
              break;
            }
          }
          if (allMatch) {
            matchedOffset = offset;
            break;
          }
        }

        if (matchedOffset >= 0) {
          const overlap = prevLen - matchedOffset;
          // Trim oldest entries shifted out of the sliding window (tail of reversed list)
          for (let i = 0; i < matchedOffset; i++) {
            prev[i].li.remove();
          }
          const nextEntries = prev.slice(matchedOffset);
          // Prepend only the newly appended entries (chronological -> newest ends up first)
          for (let i = overlap; i < nextLen; i++) {
            const rec = createHistoryItemRecord(history[i], nextKeys[i], nowMs);
            if (historyList.firstChild) {
              historyList.insertBefore(rec.li, historyList.firstChild);
            } else {
              historyList.appendChild(rec.li);
            }
            nextEntries.push(rec);
          }
          renderedHistoryEntries = nextEntries;
          return;
        }
      }

      // Non-monotonic reset / initial render: full rebuild
      historyList.textContent = '';
      const nextEntries = new Array(nextLen);
      for (let i = nextLen - 1; i >= 0; i--) {
        const rec = createHistoryItemRecord(history[i], nextKeys[i], nowMs);
        nextEntries[i] = rec;
        historyList.appendChild(rec.li);
      }
      renderedHistoryEntries = nextEntries;
    }

    function isPlanIdentityChange(prevPlan, nextPlan) {
      return Boolean(prevPlan && (
        prevPlan.taskId !== nextPlan.taskId ||
        (prevPlan.schemaVersion === 2 && nextPlan.generation !== prevPlan.generation)
      ));
    }

    function resolveSelectedStepId(candidateId, plan, readySteps) {
      const steps = plan.steps || [];
      const stepIds = new Set();
      for (let i = 0; i < steps.length; i++) stepIds.add(steps[i].id);

      if (candidateId && stepIds.has(candidateId)) return candidateId;
      const inProg = steps.find(s => s.status === 'in-progress');
      if (inProg) return inProg.id;
      if (!serviceMode && plan.nextStepId && stepIds.has(plan.nextStepId)) return plan.nextStepId;
      if (steps.length > 0) {
        const firstIncomplete = steps.find(s => readySteps?.has(s.id) && s.status === 'pending') ||
          steps.find(s => s.status !== 'complete' && s.status !== 'retired');
        return firstIncomplete ? firstIncomplete.id : steps[0].id;
      }
      return null;
    }

    function scheduleLegacyRender(plan, rawText) {
      if (isPlanIdentityChange(acceptedPlan, plan)) {
        pendingIdentityReset = true;
        pendingSelectedStepId = resolveSelectedStepId(null, plan);
      } else {
        const baseSelection = pendingLegacyRafId !== null ? pendingSelectedStepId : selectedStepId;
        pendingSelectedStepId = resolveSelectedStepId(baseSelection, plan);
      }
      acceptedPlan = plan;
      lastRawText = rawText;

      if (pendingLegacyRafId === null) {
        pendingLegacyRafId = requestAnimationFrame(() => {
          pendingLegacyRafId = null;
          const forceReset = pendingIdentityReset;
          const nextSelected = pendingSelectedStepId;
          pendingIdentityReset = false;
          pendingSelectedStepId = null;
          updateBanner();
          if (acceptedPlan) {
            renderAcceptedPlan(acceptedPlan, lastRawText, {forceIdentityReset: forceReset, preResolvedSelection: nextSelected});
          }
        });
      }
    }

    function onIncomingPlanEvent(rawText) {
      const decision = evaluatePlanUpdate(rawText, {
        currentPlan: acceptedPlan,
        lastRawText,
        consistencyWarning,
        availabilityWarning
      });

      if (decision.clearAvailability) {
        availabilityWarning = false;
      }
      if (decision.availabilityError) {
        availabilityWarning = true;
      }
      if (decision.clearConsistency) {
        consistencyWarning = false;
      }
      if (decision.consistencyWarning) {
        consistencyWarning = true;
      }

      if (!decision.accept) {
        updateBanner();
        return;
      }

      if (typeof requestAnimationFrame === 'function') {
        scheduleLegacyRender(decision.plan, rawText);
      } else {
        updateBanner();
        renderAcceptedPlan(decision.plan, rawText);
      }
    }

    function renderAcceptedPlan(plan, rawText, {
      identity: publicationIdentity, readySteps, outline = [], forceIdentityReset, preResolvedSelection
    } = {}) {
      if (pendingResizeRafId !== null && typeof cancelAnimationFrame === 'function') {
        cancelAnimationFrame(pendingResizeRafId);
        pendingResizeRafId = null;
      }
      // Read graph container width BEFORE header/DOM mutations to avoid forced synchronous reflows
      const availableGraphWidth = readGraphContainerWidth();

      const identityChanged = Boolean(forceIdentityReset) ||
        isPlanIdentityChange(currentPlan, plan) ||
        (publicationIdentity !== undefined && publicationIdentity !== renderedPublicationIdentity);
      if (identityChanged) {
        selectedStepId = null;
        clearGraphNodesAndEdges();
        detailsDom = null;
        renderedDetailsEmptyState = null;
        renderedHistoryEntries = [];
        renderedHistoryEmpty = false;
        renderedRetiredContent = null;
      }
      if (publicationIdentity !== undefined) renderedPublicationIdentity = publicationIdentity;
      currentPlan = plan;
      acceptedPlan = plan;
      lastRawText = rawText;

      renderHeader(currentPlan);

      // Only the confirmed publication supplies the outline. Keep the same IDs on promotion.
      const defaultId = resolveSelectedStepId(null, plan, readySteps);
      const working = plan.steps.some(step => step.id === defaultId && step.status === 'in-progress');
      const serviceCurrent = working || readySteps?.has(defaultId) ? defaultId : null;
      route = {
        steps: outline.length ? plan.steps.concat(outline.map(stage => ({
          id: stage.stage_id, title: stage.title, status: 'provisional',
          dependsOn: stage.dependencies, condition: stage.condition
        }))) : plan.steps,
        defaultId,
        currentId: serviceMode ? serviceCurrent : plan.nextStepId
      };
      showMap(preResolvedSelection !== undefined ? preResolvedSelection : selectedStepId, availableGraphWidth);
      renderHistory(currentPlan);
    }

    function textElement(tag, className, text) {
      const node = document.createElement(tag);
      node.className = className;
      setText(node, text);
      return node;
    }

    function roadmapStages(plan, outline, readySteps) {
      const concrete = new Map(plan.steps.filter(step => step.status !== 'retired').map(step => [step.id, step]));
      const titles = new Map(plan.steps.map(step => [step.id, step.title]));
      for (const stage of outline) titles.set(stage.stage_id, stage.title);
      const prerequisites = ids => ids.map(id => prerequisiteTitle(id, titles.get(id)));
      const stages = [], visited = new Set();
      // Visit concrete prerequisites before each published step.
      function visit(step) {
        if (visited.has(step.id)) return;
        visited.add(step.id);
        for (const id of step.dependsOn) {
          const dependency = concrete.get(id);
          if (dependency) visit(dependency);
        }
        const status = step.status === 'pending' && readySteps?.has(step.id) ? 'ready' : step.status;
        stages.push({id: step.id, title: step.title, status, prerequisites: prerequisites(step.dependsOn)});
      }
      for (const step of concrete.values()) visit(step);
      for (const stage of outline) {
        stages.push({id: stage.stage_id, title: stage.title, status: 'provisional',
          prerequisites: prerequisites(stage.dependencies), condition: stage.condition});
      }
      return stages;
    }

    function moveOrInsertChild(container, node, ref) {
      if (typeof container.moveBefore === 'function' && container.isConnected && node.isConnected) {
        container.moveBefore(node, ref || null);
        return;
      }
      if (ref) container.insertBefore(node, ref);
      else container.appendChild(node);
    }

    function syncChildrenOrder(container, desired, options) {
      const removeUnmatched = !options || options.removeUnmatched !== false;
      const keep = new Set(desired);
      if (removeUnmatched) {
        const existing = container.children;
        for (let i = existing.length - 1; i >= 0; i--) {
          const child = existing[i];
          if (!keep.has(child)) container.removeChild(child);
        }
      }
      const current = container.children;
      if (current.length === 0) {
        if (desired.length === 0) return;
        if (typeof document.createDocumentFragment === 'function') {
          let allDetached = true;
          for (let i = 0; i < desired.length; i++) {
            if (desired[i].isConnected) {
              allDetached = false;
              break;
            }
          }
          if (allDetached) {
            const frag = document.createDocumentFragment();
            for (let i = 0; i < desired.length; i++) frag.appendChild(desired[i]);
            container.appendChild(frag);
            return;
          }
        }
        for (let i = 0; i < desired.length; i++) {
          moveOrInsertChild(container, desired[i], null);
        }
        return;
      }
      if (current.length === desired.length) {
        let fastMatch = true;
        for (let i = 0; i < desired.length; i++) {
          if (current[i] !== desired[i]) {
            fastMatch = false;
            break;
          }
        }
        if (fastMatch) return;
      }
      let cursor = container.firstElementChild;
      for (const node of desired) {
        // Leave departing completed rows attached for the active list to move.
        // Moving a focused sibling with insertBefore would briefly drop focus.
        while (cursor && !keep.has(cursor)) cursor = cursor.nextElementSibling;
        if (node === cursor) cursor = cursor.nextElementSibling;
        else moveOrInsertChild(container, node, cursor);
      }
    }

    function isSameRoadmapStages(prevStages, nextStages) {
      if (!prevStages || prevStages.length !== nextStages.length) return false;
      for (let i = 0; i < nextStages.length; i++) {
        const a = prevStages[i], b = nextStages[i];
        if (a.id !== b.id || a.title !== b.title || a.status !== b.status || a.condition !== b.condition) return false;
        if (a.prerequisites.length !== b.prerequisites.length) return false;
        for (let j = 0; j < b.prerequisites.length; j++) {
          if (a.prerequisites[j] !== b.prerequisites[j]) return false;
        }
      }
      return true;
    }

    function updateRoadmapStageInfo(rec, prereqText, condText) {
      if (rec.prereqText === prereqText && rec.condText === condText) return;
      const hadInfo = rec.prereqText !== null || rec.condText !== undefined;
      const hasInfo = prereqText !== null || condText !== undefined;
      if (!hasInfo) {
        if (hadInfo && rec.infoEl) {
          rec.infoEl.remove();
          rec.infoEl = rec.prereqDt = rec.prereqDd = rec.condDt = rec.condDd = null;
        }
        rec.prereqText = null;
        rec.condText = undefined;
        return;
      }
      if (!rec.infoEl) {
        rec.infoEl = textElement('dl', 'roadmap-stage-information', '');
        rec.row.appendChild(rec.infoEl);
      }
      const needsStructureRebuild =
        (rec.prereqText !== null) !== (prereqText !== null) ||
        (rec.condText !== undefined) !== (condText !== undefined);
      if (needsStructureRebuild) {
        rec.infoEl.textContent = '';
        rec.prereqDt = rec.prereqDd = rec.condDt = rec.condDd = null;
        if (prereqText !== null) {
          rec.prereqDt = textElement('dt', '', 'Prerequisites');
          rec.prereqDd = textElement('dd', '', prereqText);
          rec.infoEl.appendChild(rec.prereqDt);
          rec.infoEl.appendChild(rec.prereqDd);
        }
        if (condText !== undefined) {
          rec.condDt = textElement('dt', '', 'What’s needed');
          rec.condDd = textElement('dd', '', condText);
          rec.infoEl.appendChild(rec.condDt);
          rec.infoEl.appendChild(rec.condDd);
        }
      } else {
        if (prereqText !== null && rec.prereqText !== prereqText) {
          setText(rec.prereqDd, prereqText);
        }
        if (condText !== undefined && rec.condText !== condText) {
          setText(rec.condDd, condText);
        }
      }
      rec.prereqText = prereqText;
      rec.condText = condText;
    }

    function createRoadmapStageButton(stageId, titleText) {
      const button = textElement('button', 'roadmap-step-title', titleText);
      button.type = 'button';
      button.dataset.stepId = stageId;
      button.setAttribute('aria-controls', 'details-container');
      button.addEventListener('click', () => {
        selectStep(stageId);
        document.getElementById('details-title')?.focus();
      });
      return button;
    }

    function isRoadmapRevisionEvent(ev) {
      return Boolean(ev && (
        ev.kind === 'revise_plan' ||
        (ev.kind === 'resolve_reassessment' && ev.payload?.decision === 'apply')
      ));
    }

    function findLatestRoadmapRevision(identity, events, latestRevisionHint = null) {
      const len = events.length;
      const canScanSuffix = roadmapChangeIdentity === identity &&
        len >= roadmapChangeScannedLen &&
        (roadmapChangeScannedLen === 0 || events[roadmapChangeScannedLen - 1] === roadmapChangeLastEvent);
      const stopIndex = canScanSuffix ? roadmapChangeScannedLen : 0;
      let found = canScanSuffix ? roadmapChangeRevision : null;
      for (let i = len - 1; i >= stopIndex; i--) {
        const ev = events[i];
        if (isRoadmapRevisionEvent(ev)) {
          found = ev;
          break;
        }
      }
      roadmapChangeIdentity = identity;
      roadmapChangeScannedLen = len;
      roadmapChangeLastEvent = len > 0 ? events[len - 1] : null;
      roadmapChangeRevision = found;
      if (isRoadmapRevisionEvent(latestRevisionHint)) {
        if (!found || (Number.isSafeInteger(latestRevisionHint.sequence) &&
            (!Number.isSafeInteger(found.sequence) || latestRevisionHint.sequence > found.sequence))) {
          return latestRevisionHint;
        }
      }
      return found;
    }

    function renderRoadmap(plan, outline, readySteps, identity, events, latestRevisionHint = null) {
      if (!roadmapPanel || !roadmapList || !roadmapCompleted || !roadmapCompletedList) return;
      // Later worker activity must not displace the reason for the last replan.
      const change = document.getElementById('roadmap-change');
      if (change) {
        const revision = findLatestRoadmapRevision(identity, events, latestRevisionHint);
        const reason = revision?.payload?.summary || revision?.payload?.reason;
        change.hidden = typeof reason !== 'string' || !reason.trim();
        setText(document.getElementById('roadmap-change-revision'),
          change.hidden ? '' : 'Latest plan change · Rev #' + revision.plan_revision);
        setText(document.getElementById('roadmap-change-reason'), change.hidden ? '' : reason);
      }
      const stages = outline.length || readySteps !== null ? roadmapStages(plan, outline, readySteps) : [];
      const visible = stages.length > 0;
      if (!visible && !renderedRoadmapVisible) return;
      if (visible && renderedRoadmapVisible && renderedRoadmapIdentity === identity &&
          isSameRoadmapStages(renderedRoadmapStages, stages)) {
        return;
      }

      const previousFocus = document.activeElement;
      const focusedStage = roadmapPanel.contains(previousFocus) ? previousFocus.dataset.stepId : null;
      if (visible !== renderedRoadmapVisible) {
        roadmapPanel.hidden = !visible;
        if (dependencyMap && dependencyMapToggle) {
          if (!visible) dependencyMap.open = true;
          dependencyMapToggle.hidden = !visible;
          document.getElementById('map-title').hidden = visible;
          mapViews.hidden = !visible;
        }
        renderedRoadmapVisible = visible;
      }

      if (!visible) {
        renderedRoadmapIdentity = null;
        renderedRoadmapStages = null;
        roadmapStageMap.clear();
        roadmapList.textContent = '';
        roadmapCompletedList.textContent = '';
        roadmapCompleted.hidden = true;
        roadmapList.hidden = true;
        setText(roadmapCount, '0 stages');
        if (focusedStage) {
          document.getElementById('details-title')?.focus({preventScroll: true});
        }
        return;
      }

      if (renderedRoadmapIdentity !== identity) {
        roadmapStageMap.clear();
        roadmapList.textContent = '';
        roadmapCompletedList.textContent = '';
        renderedRoadmapIdentity = identity;
      }
      renderedRoadmapStages = stages;

      const labels = { 'in-progress': 'In progress', ready: 'Ready', pending: 'Waiting',
        blocked: 'Blocked', complete: 'Complete', provisional: 'Provisional' };

      const activeNodes = [];
      const completedNodes = [];
      const seenIds = new Set();
      let restoredFocus = null;

      for (let i = 0; i < stages.length; i++) {
        const stage = stages[i];
        const stageKey = seenIds.has(stage.id) ? `${stage.id}\0${i}` : stage.id;
        seenIds.add(stageKey);
        const isProvisional = stage.status === 'provisional';
        const badgeKind = isProvisional ? 'planning' : stage.status;
        const badgeLabel = labels[stage.status];
        const prereqText = stage.prerequisites.length ? stage.prerequisites.join(', ') : null;
        const condText = stage.condition;

        let rec = roadmapStageMap.get(stageKey);
        if (!rec) {
          const row = textElement('li', `roadmap-stage roadmap-stage--${stage.status}`, '');
          const badgeEl = textElement('span', `badge badge--${badgeKind}`, badgeLabel);
          row.appendChild(badgeEl);
          const titleEl = textElement('h3', 'roadmap-stage-title', '');
          let buttonEl = null;
          if (isProvisional) {
            setText(titleEl, stage.title);
          } else {
            buttonEl = createRoadmapStageButton(stage.id, stage.title);
            titleEl.appendChild(buttonEl);
          }
          row.appendChild(titleEl);
          rec = {
            id: stage.id,
            row,
            badgeEl,
            titleEl,
            buttonEl,
            infoEl: null,
            prereqDt: null,
            prereqDd: null,
            condDt: null,
            condDd: null,
            status: stage.status,
            title: stage.title,
            isProvisional,
            prereqText: null,
            condText: undefined
          };
          updateRoadmapStageInfo(rec, prereqText, condText);
          roadmapStageMap.set(stageKey, rec);
        } else {
          if (rec.status !== stage.status) {
            rec.row.className = `roadmap-stage roadmap-stage--${stage.status}`;
            rec.badgeEl.className = `badge badge--${badgeKind}`;
            setText(rec.badgeEl, badgeLabel);
            rec.status = stage.status;
          }
          if (rec.isProvisional !== isProvisional) {
            rec.titleEl.textContent = '';
            if (isProvisional) {
              rec.buttonEl = null;
              setText(rec.titleEl, stage.title);
            } else {
              rec.buttonEl = createRoadmapStageButton(stage.id, stage.title);
              rec.titleEl.appendChild(rec.buttonEl);
            }
            rec.isProvisional = isProvisional;
            rec.title = stage.title;
          } else if (rec.title !== stage.title) {
            setText(rec.buttonEl || rec.titleEl, stage.title);
            rec.title = stage.title;
          }
          updateRoadmapStageInfo(rec, prereqText, condText);
        }

        if (stage.id === focusedStage && rec.buttonEl) {
          restoredFocus = rec.buttonEl;
        }
        (stage.status === 'complete' ? completedNodes : activeNodes).push(rec.row);
      }

      for (const [id, rec] of roadmapStageMap.entries()) {
        if (!seenIds.has(id)) {
          rec.row.remove();
          roadmapStageMap.delete(id);
        }
      }

      const completed = completedNodes.length;
      if (completed > 0) roadmapCompleted.hidden = false;
      if (activeNodes.length > 0) roadmapList.hidden = false;

      syncChildrenOrder(roadmapCompletedList, completedNodes, { removeUnmatched: false });
      syncChildrenOrder(roadmapList, activeNodes, { removeUnmatched: true });
      if (roadmapCompletedList.children.length !== completed) {
        syncChildrenOrder(roadmapCompletedList, completedNodes, { removeUnmatched: true });
      }

      if (completed === 0) roadmapCompleted.hidden = true;
      if (activeNodes.length === 0) roadmapList.hidden = true;
      setText(roadmapCount, `${stages.length} ${stages.length === 1 ? 'stage' : 'stages'}` +
        (outline.length ? ` · ${outline.length} provisional` : ''));

      if (focusedStage) {
        const focus = restoredFocus || document.getElementById('roadmap-scroll');
        if (focus && document.activeElement !== focus) {
          focus.focus({preventScroll: true});
        }
      }
    }

    function formatCardTime(isoString) {
      if (!isoString) return '';
      const d = new Date(isoString);
      if (isNaN(d.getTime())) return String(isoString);
      const months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
      const day = String(d.getUTCDate()).padStart(2, '0');
      const mon = months[d.getUTCMonth()];
      const yr = d.getUTCFullYear();
      const hr = String(d.getUTCHours()).padStart(2, '0');
      const min = String(d.getUTCMinutes()).padStart(2, '0');
      const rel = formatTimeAgo(isoString);
      return rel && rel !== '—' ? `${day} ${mon} ${yr}, ${hr}:${min} UTC · ${rel}` : `${day} ${mon} ${yr}, ${hr}:${min} UTC`;
    }

    function shortPlanId(planId) {
      if (!planId || typeof planId !== 'string') return '';
      return planId.length > 16 ? `${planId.slice(0, 8)}…${planId.slice(-4)}` : planId;
    }

    function nextPrettyTimeMs(isoString, nowMs) {
      const parsed = Date.parse(isoString);
      if (isNaN(parsed)) return Infinity;
      const diffSec = Math.max(0, Math.floor((nowMs - parsed) / 1000));
      if (diffSec < 60) return parsed + (diffSec + 1) * 1000;
      if (diffSec < 3600) return parsed + (Math.floor(diffSec / 60) + 1) * 60000;
      if (diffSec < 86400) return parsed + (Math.floor(diffSec / 3600) + 1) * 3600000;
      return parsed + (Math.floor(diffSec / 86400) + 1) * 86400000;
    }

    function refreshIndexRelativeTimes(entries) {
      const nowMs = Date.now();
      for (const entry of entries) {
        if (!entry || !entry.published_at || !entry.time) continue;
        if (nowMs >= entry.prettyNextAt || nowMs < entry.prettyComputedAt) {
          const pretty = formatCardTime(entry.published_at);
          if (entry.time.getAttribute('data-pretty') !== pretty) entry.time.setAttribute('data-pretty', pretty);
          entry.prettyComputedAt = nowMs;
          entry.prettyNextAt = nextPrettyTimeMs(entry.published_at, nowMs);
        }
      }
    }

    const serviceIndexCards = new Map();
    let serviceIndexEmptyNode = null;

    function renderServiceIndex(views) {
      const list = document.getElementById('plan-list');
      const nowMs = Date.now();
      const nextCards = new Map();
      const nodes = [];
      for (const view of views) {
        let entry = serviceIndexCards.get(view.plan_id);
        if (!entry) {
          const card = textElement('article', 'plan-card', '');
          card.dataset.planId = view.plan_id;
          const heading = textElement('h2', '', '');
          const link = textElement('a', '', '');
          link.setAttribute('href', '/plans/' + encodeURIComponent(view.plan_id));
          heading.appendChild(link);
          card.appendChild(heading);
          const meta = textElement('p', 'plan-card-meta', '');
          card.appendChild(meta);
          const published = textElement('p', 'plan-card-published', 'Published: ');
          const time = textElement('time', '', '');
          published.appendChild(time);
          card.appendChild(published);
          const code = textElement('code', 'task-id-code', view.plan_id);
          code.setAttribute('title', view.plan_id);
          code.setAttribute('data-short-id', shortPlanId(view.plan_id));
          card.appendChild(code);
          entry = {
            card, link, meta, time, code, workflowEl: null,
            objective: undefined, status: undefined, revision: undefined,
            published_at: undefined, prettyComputedAt: 0, prettyNextAt: 0, workflowText: null
          };
        }
        const {card, link, meta, time} = entry;
        if (entry.status !== view.status) {
          entry.status = view.status;
          card.dataset.status = view.status;
          card.setAttribute('data-status', view.status);
          meta.dataset.status = view.status;
          meta.setAttribute('data-status', view.status);
          setText(meta, `${view.status} · Rev #${view.metadata.revision}`);
          entry.revision = view.metadata.revision;
        } else if (entry.revision !== view.metadata.revision) {
          entry.revision = view.metadata.revision;
          setText(meta, `${view.status} · Rev #${view.metadata.revision}`);
        }
        if (entry.objective !== view.draft.objective) {
          entry.objective = view.draft.objective;
          setText(link, view.draft.objective);
          card.setAttribute('data-full-objective', view.draft.objective);
          link.setAttribute('data-caveman', cavemanUltra(view.draft.objective));
        }
        if (entry.published_at !== view.published_at) {
          entry.published_at = view.published_at;
          setText(time, view.published_at);
          time.setAttribute('datetime', view.published_at);
          time.setAttribute('data-pretty', formatCardTime(view.published_at));
          entry.prettyComputedAt = nowMs;
          entry.prettyNextAt = nextPrettyTimeMs(view.published_at, nowMs);
        } else if (nowMs >= entry.prettyNextAt || nowMs < entry.prettyComputedAt) {
          const pretty = formatCardTime(view.published_at);
          if (time.getAttribute('data-pretty') !== pretty) time.setAttribute('data-pretty', pretty);
          entry.prettyComputedAt = nowMs;
          entry.prettyNextAt = nextPrettyTimeMs(view.published_at, nowMs);
        }
        const workflowText = view.draft.workflow !== null && view.draft.workflow !== undefined
          ? 'Workflow: ' + Object.entries(view.draft.workflow).map(([key, value]) => `${key}: ${value}`).join('; ')
          : null;
        if (workflowText !== entry.workflowText) {
          entry.workflowText = workflowText;
          if (workflowText === null) {
            if (entry.workflowEl) {
              entry.workflowEl.remove();
              entry.workflowEl = null;
            }
          } else {
            if (!entry.workflowEl) {
              entry.workflowEl = textElement('p', 'workflow-info', workflowText);
              card.appendChild(entry.workflowEl);
            } else {
              setText(entry.workflowEl, workflowText);
            }
          }
        }
        nextCards.set(view.plan_id, entry);
        nodes.push(card);
      }
      serviceIndexCards.clear();
      for (const [id, entry] of nextCards) serviceIndexCards.set(id, entry);
      if (!views.length) {
        if (!serviceIndexEmptyNode) serviceIndexEmptyNode = textElement('p', 'empty-message', 'No committed plans.');
        nodes.push(serviceIndexEmptyNode);
      }
      syncServiceChildren(list, nodes);
    }

    // Compact pages remain separate from the backward-compatible full-plan index.
    const rawPlansPath = !bodyData.planId && typeof bodyData.plansUrl === 'string'
      ? bodyData.plansUrl.split(/[?#]/)[0]
      : '';
    const compactPrefixMatch = /^((?:\/[A-Za-z0-9._~-]+)*)\/api\/plan-index$/.exec(rawPlansPath);
    const compactPrefixValid = Boolean(compactPrefixMatch) &&
      !compactPrefixMatch[1].split('/').some(seg => seg === '.' || seg === '..');
    const compactIndexUrl = compactPrefixValid ? bodyData.plansUrl : null;
    const compactBasePrefix = compactPrefixValid ? compactPrefixMatch[1] : '';
    const compactIndexQuery = compactIndexUrl === null ? null :
      new URLSearchParams((compactIndexUrl.split('?')[1] || '').split('#')[0]);
    const planTabs = ['open', 'completed', 'archived'];
    const compactIndexTab = compactIndexUrl !== null && planTabs.includes(bodyData.planTab)
      ? bodyData.planTab : null;
    const planTabNav = compactIndexTab && document.getElementById('plan-tabs');
    const compactIndexLimit = compactIndexQuery && compactIndexQuery.has('limit') ? compactIndexQuery.get('limit') : '25';
    const compactIndexLimitQuery = 'limit=' + encodeURIComponent(compactIndexLimit);
    const compactIndexTabHref = compactBasePrefix + '/?' + (compactIndexTab === null ? '' : 'tab=' + compactIndexTab + '&');
    const compactIndexFirstHref = compactIndexTabHref + compactIndexLimitQuery;
    const compactIndexContinuation = compactIndexQuery && (compactIndexQuery.has('after') || compactIndexQuery.has('before'));
    let compactIndexNav = null;
    let compactIndexNotice = null;
    const compactIndexAnchors = new Map();

    function compactIndexUnavailable() {
      const error = new Error('Invalid or unavailable public plan index');
      error.code = 'unavailable';
      return error;
    }

    function prepareCompactIndex(value) {
      const limit = Number(compactIndexLimit);
      const object = item => item !== null && typeof item === 'object' && !Array.isArray(item);
      const keys = (item, expected) => object(item) && Object.keys(item).length === expected.length &&
        expected.every(key => Object.prototype.hasOwnProperty.call(item, key));
      const nonempty = item => typeof item === 'string' && item.trim().length > 0;
      const cursor = item => item === null || (typeof item === 'string' && item.length > 0 && item.length <= 1024);
      const pageKeys = ['plans', 'next_cursor', 'previous_cursor', 'epoch', 'collection_fence', 'store_sequence'];
      const itemKeys = ['plan_id', 'objective', 'status', 'revision', 'published_at', 'dashboard_url'];
      if (compactIndexTab !== null) {
        pageKeys.push('tab', 'counts');
        itemKeys.push('generation', 'ownership_version', 'paused');
      }
      if (!Number.isInteger(limit) || limit < 1 || limit > 100 || String(limit) !== compactIndexLimit ||
          !keys(value, pageKeys) ||
          !Array.isArray(value.plans) || value.plans.length > limit || !nonempty(value.epoch) ||
          !cursor(value.next_cursor) || !cursor(value.previous_cursor) ||
          !keys(value.collection_fence, ['count', 'max_rowid']) ||
          !Number.isInteger(value.collection_fence.count) || value.collection_fence.count < 0 ||
          !Number.isInteger(value.collection_fence.max_rowid) || value.collection_fence.max_rowid < 0 ||
          !Number.isSafeInteger(value.store_sequence) || value.store_sequence < 0) throw compactIndexUnavailable();
      if (compactIndexTab !== null && (value.tab !== compactIndexTab || !keys(value.counts, planTabs) ||
          !Object.values(value.counts).every(count => Number.isSafeInteger(count) && count >= 0))) {
        throw compactIndexUnavailable();
      }
      const seen = new Set();
      for (const plan of value.plans) {
        if (!keys(plan, itemKeys) ||
            !nonempty(plan.plan_id) || typeof plan.objective !== 'string' ||
            !['planning', 'running', 'blocked', 'stopped', 'complete'].includes(plan.status) ||
            !Number.isSafeInteger(plan.revision) || plan.revision < 1 ||
            awareMicros(plan.published_at) === null || !nonempty(plan.dashboard_url) || seen.has(plan.plan_id) ||
            (compactIndexTab !== null && (!nonempty(plan.generation) || typeof plan.paused !== 'boolean' ||
              !Number.isSafeInteger(plan.ownership_version) || plan.ownership_version < 0))) {
          throw compactIndexUnavailable();
        }
        seen.add(plan.plan_id);
      }
      // Prepare every relative href before any card, navigation or accepted content changes.
      return {
        epoch: value.epoch,
        counts: value.counts,
        plans: value.plans.map(plan => ({summary: plan, href: compactBasePrefix + '/plans/' + encodeURIComponent(plan.plan_id)})),
        navigation: [
          ['first', 'First', compactIndexContinuation || value.previous_cursor !== null ? compactIndexFirstHref : null],
          ['newer', 'Newer', value.previous_cursor === null ? null :
            compactIndexTabHref + 'before=' + encodeURIComponent(value.previous_cursor) + '&' + compactIndexLimitQuery],
          ['older', 'Older', value.next_cursor === null ? null :
            compactIndexTabHref + 'after=' + encodeURIComponent(value.next_cursor) + '&' + compactIndexLimitQuery]
        ],
        emptyText: compactIndexTab === null
          ? (value.collection_fence.count === 0 ? 'No committed plans.' : 'No plans on this page.')
          : (value.counts[compactIndexTab] === 0 ? `No ${compactIndexTab} plans.` : 'No plans on this page.')
      };
    }

    let compactIndexEtag = null;

    async function readCompactIndex() {
      const options = {cache: 'no-store', credentials: 'same-origin'};
      if (compactIndexEtag) options.headers = {'If-None-Match': compactIndexEtag};
      const response = await fetch(compactIndexUrl, options);
      const nextEtag = validResponseEtag(responseHeader(response, 'etag'));
      if (response.status === 304) {
        if (compactIndexEtag === null) throw compactIndexUnavailable();
        if (nextEtag !== null && etagOpaque(nextEtag) !== etagOpaque(compactIndexEtag)) {
          compactIndexEtag = null;
          throw compactIndexUnavailable();
        }
        if (nextEtag) compactIndexEtag = nextEtag;
        return null;
      }
      if (response.status === 409) {
        compactIndexEtag = null;
        const error = new Error('The plan list changed');
        error.code = 'plan_index_conflict';
        throw error;
      }
      if (!response.ok) throw compactIndexUnavailable();
      const prepared = prepareCompactIndex(await response.json());
      compactIndexEtag = nextEtag;
      return prepared;
    }

    function compactIndexNavigation() {
      if (!compactIndexNav) {
        compactIndexNav = document.getElementById('plan-index-nav');
        if (!compactIndexNav) {
          compactIndexNav = textElement('nav', 'plan-index-nav', '');
          compactIndexNav.id = 'plan-index-nav';
          compactIndexNav.setAttribute('id', 'plan-index-nav');
          compactIndexNav.setAttribute('aria-label', 'Plan pages');
          const list = document.getElementById('plan-list');
          (list.parentNode || document.body).appendChild(compactIndexNav);
        }
      }
      return compactIndexNav;
    }

    function compactIndexAnchor(nav, key, label, href) {
      const id = 'plan-index-' + key;
      let anchor = compactIndexAnchors.get(key) || Array.from(nav.querySelectorAll('a')).find(node =>
        (node.id || node.getAttribute('id')) === id);
      if (!anchor) {
        anchor = textElement('a', '', label);
        anchor.id = id;
        anchor.setAttribute('id', id);
      }
      compactIndexAnchors.set(key, anchor);
      setText(anchor, label);
      if (anchor.getAttribute('href') !== href) anchor.setAttribute('href', href);
      return anchor;
    }

    const compactCardCache = new WeakMap();
    let renderedCompactCardRefs = [];
    let compactIndexEmptyNode = null;
    let planTabCountRefs = null;

    function compactIndexCard(card, plan, href) {
      const nowMs = Date.now();
      let refs = card ? compactCardCache.get(card) : null;
      if (!refs) {
        let heading = card && card.querySelector('h2');
        let link = heading && heading.querySelector('a');
        let meta = card && card.querySelector('.plan-card-meta');
        let time = card && card.querySelector('time');
        let code = card && card.querySelector('.task-id-code');
        let published = card && Array.from(card.children).find(node =>
          node.tagName.toLowerCase() === 'p' && node.querySelector('time') === time);
        if (!link || !meta || !time || !code || !published || published.textContent !== 'Published: ' + time.textContent) {
          card = textElement('article', 'plan-card', '');
          card.dataset.planId = plan.plan_id;
          card.setAttribute('data-plan-id', plan.plan_id);
          heading = textElement('h2', '', '');
          link = textElement('a', '', '');
          heading.appendChild(link);
          meta = textElement('p', 'plan-card-meta', '');
          published = textElement('p', 'plan-card-published', 'Published: ');
          time = textElement('time', '', '');
          published.appendChild(time);
          code = textElement('code', 'task-id-code', '');
          card.appendChild(heading);
          card.appendChild(meta);
          card.appendChild(published);
          card.appendChild(code);
        }
        published.className = 'plan-card-published';
        refs = {
          link, meta, published, time, code,
          objective: undefined, href: undefined, status: undefined,
          revision: undefined, paused: undefined, published_at: undefined,
          plan_id: undefined, prettyComputedAt: 0, prettyNextAt: 0
        };
        compactCardCache.set(card, refs);
      }
      const {link, meta, time, code} = refs;
      // Equality checks preserve matching SSR descendants, including their text nodes.
      if (refs.objective !== plan.objective) {
        refs.objective = plan.objective;
        setText(link, plan.objective);
        const caveman = cavemanUltra(plan.objective);
        if (link.getAttribute('data-caveman') !== caveman) link.setAttribute('data-caveman', caveman);
        if (card.getAttribute('data-full-objective') !== plan.objective) card.setAttribute('data-full-objective', plan.objective);
      }
      if (refs.href !== href) {
        refs.href = href;
        if (link.getAttribute('href') !== href) link.setAttribute('href', href);
      }
      const paused = compactIndexTab !== null && plan.paused;
      if (refs.status !== plan.status || refs.revision !== plan.revision || refs.paused !== paused) {
        refs.status = plan.status;
        refs.revision = plan.revision;
        refs.paused = paused;
        setText(meta, `${plan.status} · Rev #${plan.revision}${paused ? ' · Paused' : ''}`);
        card.dataset.status = plan.status;
        if (card.getAttribute('data-status') !== plan.status) card.setAttribute('data-status', plan.status);
        meta.dataset.status = plan.status;
        if (meta.getAttribute('data-status') !== plan.status) meta.setAttribute('data-status', plan.status);
      }
      if (refs.published_at !== plan.published_at) {
        refs.published_at = plan.published_at;
        setText(time, plan.published_at);
        if (time.getAttribute('datetime') !== plan.published_at) time.setAttribute('datetime', plan.published_at);
        const pretty = formatCardTime(plan.published_at);
        if (time.getAttribute('data-pretty') !== pretty) time.setAttribute('data-pretty', pretty);
        refs.prettyComputedAt = nowMs;
        refs.prettyNextAt = nextPrettyTimeMs(plan.published_at, nowMs);
      } else if (nowMs >= refs.prettyNextAt || nowMs < refs.prettyComputedAt) {
        const pretty = formatCardTime(plan.published_at);
        if (time.getAttribute('data-pretty') !== pretty) time.setAttribute('data-pretty', pretty);
        refs.prettyComputedAt = nowMs;
        refs.prettyNextAt = nextPrettyTimeMs(plan.published_at, nowMs);
      }
      if (refs.plan_id !== plan.plan_id) {
        refs.plan_id = plan.plan_id;
        setText(code, plan.plan_id);
        const shortId = shortPlanId(plan.plan_id);
        if (code.getAttribute('data-short-id') !== shortId) code.setAttribute('data-short-id', shortId);
        if (code.getAttribute('title') !== plan.plan_id) code.setAttribute('title', plan.plan_id);
      }
      return card;
    }

    function renderCompactIndex(page) {
      const list = document.getElementById('plan-list');
      const focused = compactIndexTab !== null ? document.activeElement : null;
      const nav = compactIndexNavigation();
      const keepFocus = focused && (list.contains(focused) || nav.contains(focused) || ownerToolbar?.region.contains(focused));
      const cards = new Map();
      for (const card of list.children) {
        if (!card.classList.contains('plan-card')) continue;
        const id = card.getAttribute('data-plan-id') || card.dataset.planId;
        if (!cards.has(id)) cards.set(id, card);
      }
      const nodes = page.plans.map(item => compactIndexCard(cards.get(item.summary.plan_id), item.summary, item.href));
      renderedCompactCardRefs = nodes.map(card => compactCardCache.get(card)).filter(Boolean);
      if (compactIndexTab !== null) {
        renderPlanTabCounts(page.counts);
        renderPlanIndexChart(page.plans);
        renderOwnerPage(page, nodes);
      }
      if (!nodes.length) {
        const empty = compactIndexEmptyNode || list.querySelector('.empty-message') || textElement('p', 'empty-message', '');
        compactIndexEmptyNode = empty;
        setText(empty, page.emptyText);
        nodes.push(empty);
      }
      syncServiceChildren(list, nodes);
      const anchors = page.navigation.filter(item => item[2] !== null).map(item => compactIndexAnchor(nav, ...item));
      syncServiceChildren(nav, anchors);
      if (keepFocus && (document.activeElement !== focused || !planIndexFocusAvailable(focused))) restorePlanIndexFocus(focused);
    }

    function renderPlanTabCounts(counts) {
      if (!planTabNav) return;
      if (!planTabCountRefs) {
        planTabCountRefs = [];
        for (const link of planTabNav.querySelectorAll('a')) {
          const tab = link.getAttribute('data-tab');
          if (!planTabs.includes(tab)) continue;
          const href = '/?tab=' + tab + (compactIndexQuery.has('limit') ? '&limit=' + compactIndexLimit : '');
          const count = Array.from(link.querySelectorAll('span')).find(span => span.getAttribute('data-count') === tab);
          planTabCountRefs.push({link, tab, href, count});
        }
      }
      for (const entry of planTabCountRefs) {
        if (entry.link.getAttribute('href') !== entry.href) entry.link.setAttribute('href', entry.href);
        setText(entry.count, counts[entry.tab]);
      }
    }

    let chartSignature;
    function renderPlanIndexChart(items) {
      const header = reconnectBanner.parentNode;
      if (!header) return;
      const labels = {complete: 'Complete', running: 'Running', planning: 'Planning', blocked: 'Blocked', stopped: 'Stopped'};
      const counts = new Map(Object.keys(labels).map(status => [status, 0]));
      for (const {summary} of items) counts.set(summary.status, counts.get(summary.status) + 1);
      const signature = Array.from(counts.values()).join(',');
      if (chartSignature === signature) return;
      chartSignature = signature;
      let strip = header.querySelector('.index-chart-strip');
      if (!items.length) {
        if (strip) strip.hidden = true;
        return;
      }
      if (!strip) {
        strip = textElement('div', 'index-chart-strip', '');
        header.insertBefore(strip, reconnectBanner);
      }
      strip.hidden = false;
      strip.setAttribute('role', 'group');
      strip.setAttribute('aria-label', 'Plan status on this page');
      const chips = textElement('div', 'chart-chips', '');
      const bar = document.createElementNS(SVG_NS, 'svg');
      bar.setAttribute('class', 'status-bar-svg');
      bar.setAttribute('viewBox', '0 0 1000 10');
      bar.setAttribute('preserveAspectRatio', 'none');
      bar.setAttribute('aria-hidden', 'true');
      const present = Array.from(counts).filter(([, count]) => count > 0);
      const width = 1000 - 4 * (present.length - 1);
      let offset = 0;
      for (const [status, count] of present) {
        const fraction = count / items.length;
        const chip = textElement('span', 'chart-chip chart-chip--' + status, '');
        chip.appendChild(textElement('b', '', count));
        chip.appendChild(document.createTextNode(' ' + labels[status] + ' '));
        chip.appendChild(textElement('small', '', Math.round(100 * fraction) + '%'));
        chips.appendChild(chip);
        const segment = document.createElementNS(SVG_NS, 'rect');
        segment.setAttribute('class', 'chart-seg chart-seg--' + status);
        segment.setAttribute('x', String(offset));
        segment.setAttribute('width', String(width * fraction));
        segment.setAttribute('height', '10');
        segment.setAttribute('rx', '4');
        bar.appendChild(segment);
        offset += width * fraction + 4;
      }
      strip.textContent = '';
      strip.appendChild(chips);
      strip.appendChild(bar);
    }

    function planIndexFocusAvailable(node) {
      return !node.disabled && !node.hidden && !(ownerToolbar?.region.hidden && ownerToolbar.region.contains(node));
    }

    function restorePlanIndexFocus(node) {
      const attached = node && document.body.contains(node);
      if (attached && planIndexFocusAvailable(node)) {
        node.focus({preventScroll: true});
        return;
      }
      const menu = attached && node.closest('.plan-card-actions');
      const activeTab = planTabNav && Array.from(planTabNav.querySelectorAll('a')).find(link =>
        link.getAttribute('data-tab') === compactIndexTab);
      const fallback = (menu && menu.querySelector('summary')) || activeTab;
      if (fallback) fallback.focus({preventScroll: true});
    }

    const planActionLabels = {finish: 'Mark as finished', pause: 'Pause', resume: 'Resume', archive: 'Archive', restore: 'Restore'};
    const planActionDescriptions = {
      finish: 'The service checks completion requirements before marking this plan finished.',
      pause: 'Prevent new assignments. Existing assignments stay in place.',
      resume: 'Allow new assignments once any remaining blocks are cleared.',
      archive: 'Each plan is checked for active workers and unresolved resource use. Archived plans retain their history and can be restored.',
      restore: 'Return this plan to Open or Completed. Starting work is a separate step.'
    };
    const planActionSuccess = {finish: 'Marked as finished', pause: 'Paused', resume: 'Resumed', archive: 'Archived', restore: 'Restored'};
    let ownerEntries = new Map();
    let ownerEpoch;
    let ownerToolbar;
    let ownerControlsReady;
    let ownerActionDialog;

    function ownerControlsAllowed() {
      return bodyData.ownerControls === 'true' && typeof location !== 'undefined' &&
        ['http:', 'https:'].includes(location.protocol) && ['localhost', '127.0.0.1', '[::1]'].includes(location.hostname);
    }

    function eligiblePlanActions(plan) {
      if (compactIndexTab === 'archived') return ['restore'];
      if (plan.status === 'complete') return ['archive'];
      return ['finish', plan.paused ? 'resume' : 'pause', 'archive'];
    }

    function planActionButton(label, className = 'plan-action-button') {
      const button = textElement('button', className, label);
      button.type = 'button';
      return button;
    }

    function selectedOwnerPlans() {
      return Array.from(ownerEntries.values()).filter(entry => entry.checkbox && entry.checkbox.checked);
    }

    function updateOwnerSelection() {
      if (!ownerToolbar) return;
      const size = ownerEntries.size;
      const count = selectedOwnerPlans().length;
      setText(ownerToolbar.count, `${count} selected`);
      ownerToolbar.select.checked = size > 0 && count === size;
      ownerToolbar.select.indeterminate = count > 0 && count < size;
      ownerToolbar.archive.disabled = count === 0;
      ownerToolbar.region.hidden = size === 0;
    }

    function setupOwnerToolbar(region) {
      const select = document.createElement('input');
      select.type = 'checkbox';
      const label = textElement('label', 'plan-select-label', '');
      label.appendChild(select);
      label.appendChild(textElement('span', '', 'Select this page'));
      const count = textElement('span', 'plan-selection-count', '');
      count.setAttribute('role', 'status');
      const archive = planActionButton('Archive selected');
      select.addEventListener('change', () => {
        for (const entry of ownerEntries.values()) entry.checkbox.checked = select.checked;
        updateOwnerSelection();
      });
      archive.addEventListener('click', () => openPlanAction('archive', selectedOwnerPlans(), archive));
      region.appendChild(label);
      region.appendChild(count);
      region.appendChild(archive);
      return {region, select, count, archive};
    }

    function createOwnerCard(card, planId) {
      const controls = textElement('div', 'plan-card-actions', '');
      let checkbox;
      if (compactIndexTab !== 'archived') {
        checkbox = document.createElement('input');
        checkbox.type = 'checkbox';
        checkbox.addEventListener('change', updateOwnerSelection);
        const label = textElement('label', 'plan-select-label', '');
        label.appendChild(checkbox);
        label.appendChild(textElement('span', '', 'Select'));
        controls.appendChild(label);
      }
      const menu = textElement('details', 'plan-card-menu', '');
      const summary = textElement('summary', 'plan-action-button', 'Actions');
      const options = textElement('div', 'plan-card-options', '');
      const buttons = new Map(Object.entries(planActionLabels).map(([action, label]) => {
        const button = planActionButton(label);
        button.addEventListener('click', () => {
          const entry = ownerEntries.get(planId);
          if (entry) openPlanAction(action, [entry], button);
        });
        options.appendChild(button);
        return [action, button];
      }));
      menu.appendChild(summary);
      menu.appendChild(options);
      controls.appendChild(menu);
      card.appendChild(controls);
      return {card, checkbox, summary, buttons};
    }

    function renderOwnerPage(page, cards) {
      if (!ownerControlsAllowed()) return;
      const region = document.getElementById('plan-actions');
      if (!region) return;
      if (ownerControlsReady === undefined) {
        const dialog = document.createElement('dialog');
        ownerControlsReady = typeof dialog.showModal === 'function' && typeof crypto !== 'undefined' &&
          typeof crypto.randomUUID === 'function';
        if (!ownerControlsReady) {
          setText(region, 'Plan actions require a browser with secure dialogs and request IDs.');
        } else if (compactIndexTab !== 'archived') {
          ownerToolbar = setupOwnerToolbar(region);
        }
      }
      if (!ownerControlsReady) return;
      const nextEntries = new Map();
      page.plans.forEach(({summary: plan}, index) => {
        const card = cards[index];
        const previous = ownerEntries.get(plan.plan_id);
        const entry = previous && previous.card === card ? previous : createOwnerCard(card, plan.plan_id);
        if (entry.checkbox) {
          entry.checkbox.setAttribute('aria-label', 'Select ' + (plan.objective || plan.plan_id));
          if (ownerEpoch !== page.epoch || entry.plan?.generation !== plan.generation) entry.checkbox.checked = false;
        }
        entry.summary.setAttribute('aria-label', 'Actions for ' + (plan.objective || plan.plan_id));
        const eligible = eligiblePlanActions(plan);
        for (const [action, button] of entry.buttons) button.hidden = !eligible.includes(action);
        entry.plan = plan;
        nextEntries.set(plan.plan_id, entry);
      });
      ownerEpoch = page.epoch;
      ownerEntries = nextEntries;
      updateOwnerSelection();
    }

    function planCredentialField(container, label, description) {
      const field = textElement('label', 'plan-credential-field', '');
      field.appendChild(textElement('span', '', label));
      if (description) field.appendChild(textElement('small', '', description));
      const input = document.createElement('input');
      input.type = 'password';
      input.required = true;
      input.autocomplete = 'off';
      field.appendChild(input);
      container.appendChild(field);
      return input;
    }

    function renderPlanActionResults(list, targets, results, action) {
      results.forEach((result, index) => {
        const row = textElement('li', '', '');
        const {objective, target} = targets[index];
        row.appendChild(textElement('strong', '', objective || target.plan_id));
        if (objective) row.appendChild(textElement('small', '', target.plan_id));
        const message = result.ok ? planActionSuccess[action] + (result.replayed ? ' (previous request)' : '')
          : (action === 'archive' ? 'Skipped' : 'Could not apply action') + ' — ' + result.message;
        row.appendChild(textElement('span', result.ok ? 'plan-result-ok' : 'plan-result-error', message));
        list.appendChild(row);
      });
      list.hidden = false;
    }

    async function submitPlanAction(action, targets, grants, token) {
      // Forbid redirects and cross-origin delivery even when the page is served on loopback.
      const response = await fetch('/api/plan-actions', {
        method: 'POST', cache: 'no-store', credentials: 'omit', mode: 'same-origin', redirect: 'error',
        headers: {'Content-Type': 'application/json', Authorization: 'Bearer ' + token},
        body: JSON.stringify({action, targets: targets.map(({target}, index) => ({...target, orchestrator_token: grants[index]}))}),
        signal: AbortSignal.timeout?.(30000)
      });
      const value = await response.json();
      if (response.status !== 200 && typeof value?.error?.message === 'string') return {message: value.error.message};
      if (response.status !== 200 || !Array.isArray(value?.results) || value.results.length !== targets.length ||
          !value.results.every((result, index) => result?.plan_id === targets[index].target.plan_id &&
            (result.ok === true ? result.action === action : result.ok === false && typeof result.message === 'string'))) {
        throw new Error('Invalid plan action response');
      }
      return {results: value.results};
    }

    function openPlanAction(action, entries, trigger) {
      if (!ownerControlsAllowed() || !ownerControlsReady || ownerActionDialog || !entries.length || entries.length > 100 ||
          entries.some(({plan}) => !eligiblePlanActions(plan).includes(action))) return;

      // A reopened confirmation uses the current page. A retry reuses this exact snapshot and its keys.
      const targets = entries.map(({plan}) => ({objective: plan.objective, target: {
        plan_id: plan.plan_id, epoch: ownerEpoch, generation: plan.generation, revision: plan.revision,
        ownership_version: plan.ownership_version, key: crypto.randomUUID()
      }}));
      const dialog = textElement('dialog', 'plan-action-dialog', '');
      dialog.setAttribute('aria-labelledby', 'plan-action-title');
      dialog.setAttribute('aria-describedby', 'plan-action-description');
      const form = textElement('form', 'plan-action-form', '');
      form.autocomplete = 'off';
      const label = planActionLabels[action];
      const title = textElement('h2', '', `${label} ${targets.length} ${targets.length === 1 ? 'plan' : 'plans'}`);
      title.setAttribute('id', 'plan-action-title');
      title.tabIndex = -1;
      const description = textElement('p', 'plan-action-description', planActionDescriptions[action]);
      description.setAttribute('id', 'plan-action-description');
      form.appendChild(title);
      form.appendChild(description);

      const fields = textElement('div', 'plan-credential-fields', '');
      const help = textElement('details', 'plan-action-description', '');
      help.appendChild(textElement('summary', '', 'Where do I find these credentials?'));
      help.appendChild(textElement('p', '',
        'Use the service token from your local installation and the private orchestrator_token from each plan’s creation or latest takeover receipt. Keep both out of chat. These fields clear when you submit or close this dialog.'));
      fields.appendChild(help);
      const serviceToken = planCredentialField(fields, 'Service token');
      const grants = targets.map(({objective, target}) => planCredentialField(fields,
        'Owner grant for ' + (objective || target.plan_id),
        `${target.plan_id} · Rev #${target.revision}`));
      form.appendChild(fields);
      const status = textElement('p', 'plan-action-status', '');
      status.setAttribute('role', 'status');
      form.appendChild(status);
      const results = textElement('ul', 'plan-action-results', '');
      results.hidden = true;
      form.appendChild(results);
      const footer = textElement('div', 'plan-action-footer', '');
      const cancel = planActionButton('Cancel');
      const confirm = planActionButton(action === 'archive' ? 'Confirm archive' : label, 'plan-action-button plan-action-primary');
      confirm.type = 'submit';
      footer.appendChild(cancel);
      footer.appendChild(confirm);
      form.appendChild(footer);
      dialog.appendChild(form);

      let pending = false;
      function clearCredentials() {
        serviceToken.value = '';
        for (const input of grants) input.value = '';
      }
      function setPending(value) {
        pending = value;
        for (const input of [serviceToken, ...grants]) input.readOnly = value;
        confirm.setAttribute('aria-disabled', String(value));
        cancel.setAttribute('aria-disabled', String(value));
      }
      cancel.addEventListener('click', () => { if (!pending) dialog.close(); });
      dialog.addEventListener('cancel', event => { if (pending) event.preventDefault(); });
      dialog.addEventListener('close', () => {
        clearCredentials();
        window.removeEventListener('pagehide', clearCredentials);
        ownerActionDialog = null;
        dialog.remove();
        restorePlanIndexFocus(trigger);
      });
      form.addEventListener('submit', async event => {
        event.preventDefault();
        if (pending || confirm.hidden) return;
        if (!ownerControlsAllowed()) {
          clearCredentials();
          setText(status, 'Plan actions are only available on the local service.');
          return;
        }
        const token = serviceToken.value.trim();
        const values = grants.map(input => input.value.trim());
        const missing = [token, ...values].indexOf('');
        if (missing !== -1) {
          setText(status, 'Enter the service token and each plan’s owner grant.');
          [serviceToken, ...grants][missing].focus();
          return;
        }
        clearCredentials();
        setPending(true);
        setText(status, 'Submitting…');
        try {
          const outcome = await submitPlanAction(action, targets, values, token);
          if (outcome.results) {
            const updated = outcome.results.filter(result => result.ok).length;
            fields.hidden = true;
            confirm.hidden = true;
            setText(cancel, 'Done');
            setText(status, `${updated} of ${targets.length} updated.`);
            renderPlanActionResults(results, targets, outcome.results, action);
            for (const result of outcome.results) {
              const entry = ownerEntries.get(result.plan_id);
              if (result.ok && entry?.checkbox) entry.checkbox.checked = false;
            }
            updateOwnerSelection();
            cancel.focus();
            pollService();
          } else {
            setText(status, outcome.message);
            serviceToken.focus();
          }
        } catch {
          setText(status, 'No result was confirmed. Re-enter the credentials to retry the same request.');
          setText(confirm, 'Retry request');
          serviceToken.focus();
        } finally {
          setPending(false);
        }
      });

      ownerActionDialog = dialog;
      window.addEventListener('pagehide', clearCredentials);
      document.body.appendChild(dialog);
      dialog.showModal();
      title.focus();
    }

    function setCompactIndexNotice(message, restart) {
      if (compactIndexTab !== null && compactIndexNotice?.querySelector('span').textContent === message &&
          Boolean(compactIndexNotice.querySelector('a')) === restart) return;
      if (compactIndexNotice) {
        compactIndexNotice.remove();
        compactIndexNotice = null;
      }
      if (message === null) return;
      const list = document.getElementById('plan-list');
      if (compactIndexTab !== null && restart && list.querySelector('.index-notice')) return;
      compactIndexNotice = textElement('p', 'index-notice', '');
      compactIndexNotice.setAttribute('role', 'alert');
      compactIndexNotice.appendChild(textElement('span', '', message));
      if (restart) {
        const first = textElement('a', '', 'First');
        first.setAttribute('href', compactIndexFirstHref);
        compactIndexNotice.appendChild(textElement('span', '', ' '));
        compactIndexNotice.appendChild(first);
      }
      (list.parentNode || document.body).appendChild(compactIndexNotice);
    }

    function coordinationLabel(item) {
      const value = item.value;
      if (item.kind === 'attempt') return `Step ${value.step_id} · ${value.state} · ${value.assignee} · ${value.attempt_id}`;
      if (item.kind === 'reservation') return `Reservation ${value.use_id} · ${value.writer_active ? 'writer active' : 'writer inactive'} · ${value.unresolved ? 'unresolved' : 'resolved'}`;
      if (item.kind === 'hold') return `Hold ${value.hold_id} · ${value.kind} · ${value.step_id || 'whole plan'}`;
      if (item.kind === 'review') return `Review ${value.step_id} · ${value.review.verdict} · ${value.review.reviewer}`;
      return `Invalidation ${value.invalidation_id} · producer ${value.producer_step_id}`;
    }

    function coordinationIdentity(item) {
      const value = item.value;
      if (item.kind === 'review') {
        return [value.plan_id, value.step_id, value.attempt_id, value.definition_version, value.recorded_sequence];
      }
      return value[{attempt: 'attempt_id', reservation: 'use_id', hold: 'hold_id', invalidation: 'invalidation_id'}[item.kind]];
    }

    function deepEqual(a, b) {
      if (a === b) return true;
      if (a === null || b === null || typeof a !== 'object' || typeof b !== 'object') return false;
      const aArr = Array.isArray(a);
      if (aArr !== Array.isArray(b)) return false;
      if (aArr) {
        const len = a.length;
        if (len !== b.length) return false;
        for (let i = 0; i < len; i++) {
          if (!deepEqual(a[i], b[i])) return false;
        }
        return true;
      }
      const keysA = Object.keys(a);
      const keysB = Object.keys(b);
      if (keysA.length !== keysB.length) return false;
      for (let i = 0; i < keysA.length; i++) {
        const key = keysA[i];
        const valA = a[key];
        const valB = b[key];
        if (valA === valB) {
          if (valA === undefined && !Object.prototype.hasOwnProperty.call(b, key)) return false;
        } else if (valB === undefined && !Object.prototype.hasOwnProperty.call(b, key)) {
          return false;
        } else if (!deepEqual(valA, valB)) {
          return false;
        }
      }
      return true;
    }

    function encodeKeyPart(value) {
      const text = value === null || value === undefined ? '' : String(value);
      return `${text.length}:${text}`;
    }

    function coordinationRecordKey(identityPrefix, item) {
      const value = item.value;
      if (item.kind === 'review') {
        return identityPrefix + '|review|' + encodeKeyPart(value.plan_id) + '|' + encodeKeyPart(value.step_id) + '|' +
          encodeKeyPart(value.attempt_id) + '|' + encodeKeyPart(value.definition_version) + '|' +
          encodeKeyPart(value.recorded_sequence);
      }
      const id = item.kind === 'attempt' ? value.attempt_id
        : item.kind === 'reservation' ? value.use_id
        : item.kind === 'hold' ? value.hold_id
        : value.invalidation_id;
      return identityPrefix + '|' + item.kind + '|' + encodeKeyPart(id);
    }

    function eventRecordKey(identityPrefix, sequence) {
      return identityPrefix + '|event|' + sequence;
    }

    function eventSummaryText(event) {
      return `#${event.sequence} ${event.kind} · ${event.published_at} · actor ${event.actor}` +
        (event.origin_worker === null ? '' : ` · origin ${event.origin_worker}`) +
        (event.relay === null ? '' : ` · relay ${event.relay}`);
    }

    function syncServiceChildren(container, nodes) {
      const existing = container.childNodes;
      if (existing.length === nodes.length) {
        let same = true;
        for (let i = 0; i < nodes.length; i++) {
          if (existing[i] !== nodes[i]) {
            same = false;
            break;
          }
        }
        if (same) return;
      }
      const activeDoc = container.ownerDocument || (typeof document !== 'undefined' ? document : null);
      const previouslyFocused = activeDoc && activeDoc.activeElement &&
        typeof container.contains === 'function' && container.contains(activeDoc.activeElement)
        ? activeDoc.activeElement
        : null;
      const desired = [...new Set(nodes)];
      const retained = new Set(desired);
      for (let i = existing.length - 1; i >= 0; i--) {
        const child = existing[i];
        if (!retained.has(child)) container.removeChild(child);
      }
      if (container.children.length === 0) {
        if (desired.length === 0) return;
        if (typeof document.createDocumentFragment === 'function') {
          let allDetached = true;
          for (let i = 0; i < desired.length; i++) {
            if (desired[i].isConnected) {
              allDetached = false;
              break;
            }
          }
          if (allDetached) {
            const frag = document.createDocumentFragment();
            for (let i = 0; i < desired.length; i++) frag.appendChild(desired[i]);
            container.appendChild(frag);
            return;
          }
        }
        for (let i = 0; i < desired.length; i++) {
          moveOrInsertChild(container, desired[i], null);
        }
      } else {
        let cursor = container.firstElementChild;
        for (let i = 0; i < desired.length; i++) {
          const node = desired[i];
          if (node === cursor) {
            cursor = cursor.nextElementSibling;
          } else {
            moveOrInsertChild(container, node, cursor);
          }
        }
      }
      // Restore keyboard focus when fallback insertBefore/appendChild (browsers without moveBefore)
      // briefly detaches a retained focused descendant while reordering.
      if (previouslyFocused && activeDoc.activeElement !== previouslyFocused &&
          previouslyFocused.isConnected !== false && container.contains(previouslyFocused) &&
          typeof previouslyFocused.focus === 'function') {
        previouslyFocused.focus({ preventScroll: true });
      }
    }

    function ensureServiceEventRow(event, identityPrefix) {
      let rec = serviceEventRowMap.get(event.sequence);
      if (!rec) {
        const recordKey = eventRecordKey(identityPrefix, event.sequence);
        const details = textElement('details', '', '');
        details.dataset.recordIdentity = recordKey;
        const summary = textElement('summary', '', eventSummaryText(event));
        const pre = textElement('pre', '', JSON.stringify(event.payload, null, 2));
        details.appendChild(summary);
        details.appendChild(pre);
        const li = textElement('li', 'event-item', '');
        li.dataset.eventSequence = String(event.sequence);
        li.appendChild(details);
        rec = { li, details, summary, pre, event };
        serviceEventRowMap.set(event.sequence, rec);
      } else if (rec.event !== event) {
        // Same plan identity & sequence on a fresh payload object (e.g. full resync):
        // patch text in place without disturbing <details> identity or open state.
        setText(rec.summary, eventSummaryText(event));
        setText(rec.pre, JSON.stringify(event.payload, null, 2));
        rec.event = event;
      }
      return rec;
    }

    async function handleShowOlderEvents() {
      if (!serviceEventsLastRender || serviceLoadingOlderEvents) return;
      const { events, sequence, identityPrefix, startIndex } = serviceEventsLastRender;
      let availableInMemory = 0;
      for (let i = startIndex - 1; i >= 0; i--) {
        if (!serviceEventRowMap.has(events[i].sequence)) availableInMemory++;
      }
      if (availableInMemory < SERVICE_EVENTS_WINDOW_SIZE &&
          serviceHasOlderEvents && serviceNextBefore !== null && bodyData.eventsUrl) {
        serviceLoadingOlderEvents = true;
        const btn = serviceEventsLoadMoreRow && serviceEventsLoadMoreRow.btn;
        const expectedIdentity = serviceIdentity;
        const beforeSeq = serviceNextBefore;
        const view = serviceView;
        const anchorSeq = startIndex < events.length ? events[startIndex].sequence : Infinity;
        if (btn) {
          btn.setAttribute('aria-busy', 'true');
          setText(btn, 'Loading older events…');
        }
        try {
          const olderPage = await fetchOlderEventsPage(beforeSeq, SERVICE_EVENTS_OLDER_PAGE_SIZE, view);
          if (serviceIdentity !== expectedIdentity || serviceNextBefore !== beforeSeq || !serviceEventsLastRender ||
              serviceEventsLastRender.identityPrefix !== identityPrefix) {
            return;
          }
          const currentOldest = serviceEvents.length ? serviceEvents[0].sequence : Infinity;
          const prepended = olderPage.events.filter(ev => ev.sequence < currentOldest);
          if (prepended.length) {
            serviceEvents = prepended.concat(serviceEvents);
            serviceOldestLoadedSequence = serviceEvents[0].sequence;
            olderEventsVersion++;
          }
          serviceHasOlderEvents = olderPage.has_more;
          serviceNextBefore = olderPage.next_before;
          serviceUnloadedOlderCount = olderPage.has_more
            ? Math.max(1, serviceUnloadedOlderCount - prepended.length)
            : 0;
          const currentEvents = serviceEvents;
          let nextStart = anchorSeq === Infinity
            ? currentEvents.length
            : currentEvents.findIndex(ev => ev.sequence >= anchorSeq);
          if (nextStart < 0) nextStart = currentEvents.length;
          let remaining = SERVICE_EVENTS_WINDOW_SIZE;
          for (let i = nextStart - 1; i >= 0 && remaining; i--) {
            if (serviceEventRowMap.has(currentEvents[i].sequence)) continue;
            oldestRevealedSequence = currentEvents[i].sequence;
            remaining--;
          }
          renderServiceEventsList(currentEvents, serviceSequence, identityPrefix, { explicitExpand: true });
        } catch (error) {
          if (serviceIdentity === expectedIdentity && serviceNextBefore === beforeSeq &&
              serviceEventsLastRender?.identityPrefix === identityPrefix) {
            const changed = error?.status === 409;
            // A temporary failure must not hide events already on this device.
            // Keep the cursor unchanged so a retry asks for the same page.
            if (!changed && availableInMemory && events.length) {
              oldestRevealedSequence = events[0].sequence;
            }
            renderServiceEventsList(serviceEvents, serviceSequence, identityPrefix, { explicitExpand: true });
            if (btn) setText(btn, changed ? 'Plan changed. Refresh to see older events.' : 'Retry loading older events');
          }
        } finally {
          serviceLoadingOlderEvents = false;
          if (serviceEventsLoadMoreRow?.btn && typeof serviceEventsLoadMoreRow.btn.removeAttribute === 'function') {
            serviceEventsLoadMoreRow.btn.removeAttribute('aria-busy');
          } else if (serviceEventsLoadMoreRow?.btn) {
            serviceEventsLoadMoreRow.btn.setAttribute('aria-busy', 'false');
          }
        }
        return;
      }
      let remaining = SERVICE_EVENTS_WINDOW_SIZE;
      for (let i = startIndex - 1; i >= 0 && remaining; i--) {
        if (serviceEventRowMap.has(events[i].sequence)) continue;
        oldestRevealedSequence = events[i].sequence;
        remaining--;
      }
      renderServiceEventsList(events, sequence, identityPrefix, { explicitExpand: true });
    }

    function ensureServiceEventsLoadMoreRow() {
      if (!serviceEventsLoadMoreRow) {
        const li = textElement('li', 'event-window-control', '');
        const btn = textElement('button', 'service-events-load-more', '');
        btn.type = 'button';
        btn.setAttribute('aria-controls', 'service-events');
        btn.addEventListener('click', () => {
          handleShowOlderEvents();
        });
        li.appendChild(btn);
        serviceEventsLoadMoreRow = { li, btn };
      }
      return serviceEventsLoadMoreRow;
    }

    function renderServiceEventsList(events, sequence, identityPrefix, options = {}) {
      const explicitExpand = Boolean(options && options.explicitExpand);
      const eventList = document.getElementById('service-events');
      const activeEl = document.activeElement;
      const focusInsideEventList = Boolean(
        activeEl && typeof eventList.contains === 'function' && eventList.contains(activeEl)
      );
      const focusedLoadMore = Boolean(
        focusInsideEventList && serviceEventsLoadMoreRow && activeEl === serviceEventsLoadMoreRow.btn
      );
      let focusedSeq = -Infinity;
      if (focusInsideEventList && !focusedLoadMore && typeof activeEl.closest === 'function') {
        const focusedRow = activeEl.closest('.event-item');
        if (focusedRow && focusedRow.dataset && focusedRow.dataset.eventSequence != null) {
          focusedSeq = Number(focusedRow.dataset.eventSequence);
        }
      }

      if (serviceEventsLastRender?.identityPrefix !== identityPrefix) {
        oldestRevealedSequence = Infinity;
        serviceEventRowMap.clear();
      }

      const unloadedOlder = Math.max(0, serviceUnloadedOlderCount);
      const totalCount = events.length + unloadedOlder;
      // Only an explicit "Show older" expands the range. An open disclosure
      // keeps its own row, never the closed rows between it and that range.
      let startIndex = totalCount > SERVICE_EVENTS_WINDOW_THRESHOLD
        ? Math.max(0, events.length - SERVICE_EVENTS_WINDOW_SIZE)
        : 0;
      while (startIndex > 0 && events[startIndex - 1].sequence >= oldestRevealedSequence) startIndex--;
      serviceEventsLastRender = { events, sequence, identityPrefix, startIndex };
      const olderOpen = startIndex > 0 && Array.from(serviceEventRowMap.values()).some(
        row => row.details.open && row.event.sequence < events[startIndex].sequence
      );
      const visible = olderOpen
        ? events.filter((event, i) => i >= startIndex || serviceEventRowMap.get(event.sequence)?.details.open)
        : events.slice(startIndex);
      const hiddenCount = Math.max(0, totalCount - visible.length);
      const showControl = hiddenCount > 0 || serviceHasOlderEvents;

      const tailSuffix = serviceHasOlderEvents
        ? 'Older events load on demand.'
        : 'All pages consumed for this published state.';
      const summaryText = hiddenCount > 0
        ? `${totalCount} committed events · showing ${olderOpen ? '' : 'latest '}${visible.length} (${hiddenCount} older hidden) · last plan event sequence ${sequence}. ${tailSuffix}`
        : `${totalCount} committed events · last plan event sequence ${sequence}. ${tailSuffix}`;
      setText(document.getElementById('events-summary'), summaryText);

      const visibleSequences = new Set();
      const desiredNodes = [];
      let firstNewlyRevealedSummary = null;

      if (showControl) {
        const control = ensureServiceEventsLoadMoreRow();
        setText(control.btn, hiddenCount > 0
          ? `Show older events (${hiddenCount} remaining)`
          : 'Show older events');
        desiredNodes.push(control.li);
      }

      for (const event of visible) {
        visibleSequences.add(event.sequence);
        const existed = serviceEventRowMap.has(event.sequence);
        const rec = ensureServiceEventRow(event, identityPrefix);
        if (!existed && !firstNewlyRevealedSummary) {
          firstNewlyRevealedSummary = rec.summary;
        }
        desiredNodes.push(rec.li);
      }

      for (const [seq, rec] of serviceEventRowMap.entries()) {
        if (!visibleSequences.has(seq)) {
          rec.li.remove();
          serviceEventRowMap.delete(seq);
        }
      }

      syncChildrenOrder(eventList, desiredNodes);

      const focusLost = focusInsideEventList &&
        (!document.activeElement || !eventList.contains(document.activeElement));
      if (focusLost) {
        let fallbackFocus = null;
        if (showControl && serviceEventsLoadMoreRow) {
          fallbackFocus = serviceEventsLoadMoreRow.btn;
        } else if (focusedLoadMore && firstNewlyRevealedSummary) {
          fallbackFocus = firstNewlyRevealedSummary;
        } else {
          const target = visible.find(event => event.sequence >= focusedSeq) || visible[visible.length - 1];
          fallbackFocus = target && serviceEventRowMap.get(target.sequence).summary;
        }
        if (fallbackFocus && typeof fallbackFocus.focus === 'function') {
          if (explicitExpand) fallbackFocus.focus();
          else fallbackFocus.focus({ preventScroll: true });
        }
      }
    }

    let renderedResultVersions = null;
    let renderedResultVersionsText = '{}';
    let renderedCoordIdentity = null;
    let renderedCoordRecords = new Map();
    let renderedCoordEmptyNode = null;

    function renderCoordinationSummary(coord) {
      document.getElementById('published-state').dataset.storeSequence = String(coord.store_sequence);
      if (renderedResultVersions === null || !deepEqual(coord.result_versions, renderedResultVersions)) {
        renderedResultVersions = coord.result_versions;
        renderedResultVersionsText = JSON.stringify(coord.result_versions);
      }
      setText(document.getElementById('coordination-summary'),
        `Store sequence ${coord.store_sequence} · owner ${coord.ownership_actor} (version ${coord.ownership_version}). ` +
        Object.entries(coord.total_counts).map(([kind, count]) => `${kind}: ${count}`).join(' · ') +
        ` · Accepted result versions: ${renderedResultVersionsText}`);
    }

    function renderServiceState(view, items, events, sequence) {
      document.getElementById('service-section').hidden = false;
      document.getElementById('plan-index-link').hidden = false;
      const published = document.getElementById('published-state');
      published.hidden = false;
      published.dataset.revision = String(view.metadata.revision);
      published.dataset.eventSequence = String(sequence);
      setText(published, `Last published state: Rev #${view.metadata.revision} · ${view.published_at}`);
      const coord = view.coordination;
      renderCoordinationSummary(coord);
      const identityPrefix = encodeKeyPart(view.metadata.epoch) + '|' + encodeKeyPart(view.plan_id) + '|' +
        encodeKeyPart(view.metadata.generation);
      const list = document.getElementById('coordination-list');
      if (renderedCoordIdentity !== identityPrefix) {
        renderedCoordIdentity = identityPrefix;
        renderedCoordRecords.clear();
      }
      const nextCoordRecords = new Map();
      const coordinationNodes = [];
      for (let i = 0; i < items.length; i++) {
        const item = items[i];
        const key = coordinationRecordKey(identityPrefix, item);
        const summary = coordinationLabel(item);
        let rec = renderedCoordRecords.get(key);
        if (!rec) {
          const details = textElement('details', 'coordination-item coordination-item--' + item.kind, '');
          details.dataset.recordIdentity = key;
          const summaryEl = textElement('summary', '', summary);
          const preEl = textElement('pre', '', JSON.stringify(item.value, null, 2));
          details.appendChild(summaryEl);
          details.appendChild(preEl);
          rec = {details, summaryEl, preEl, summary, value: item.value};
        } else {
          if (rec.summary !== summary) {
            rec.summary = summary;
            setText(rec.summaryEl, summary);
          }
          if (!deepEqual(item.value, rec.value)) {
            rec.value = item.value;
            setText(rec.preEl, JSON.stringify(item.value, null, 2));
          }
        }
        nextCoordRecords.set(key, rec);
        coordinationNodes.push(rec.details);
      }
      renderedCoordRecords = nextCoordRecords;
      if (!items.length) {
        if (!renderedCoordEmptyNode) {
          renderedCoordEmptyNode = list.querySelector('.empty-message') ||
            textElement('p', 'empty-message', 'No coordination records.');
        }
        coordinationNodes.push(renderedCoordEmptyNode);
      }
      syncServiceChildren(list, coordinationNodes);
      const recovery = [coord.store_hold ? 'Store hold active.' : 'No store hold.'];
      if (coord.restore_cutoff) recovery.push(`Restored backup cutoff: ${coord.restore_cutoff}.`);
      if (items.some(item => item.kind === 'attempt' && (item.value.state === 'stale' ||
          (['assigned', 'active', 'submitted'].includes(item.value.state) && item.value.recovery_required)))) {
        recovery.push('Stale attempts require recovery.');
      }
      if (coord.has_unresolved_uses) recovery.push('Outstanding reservations require host work reconciliation.');
      if (coord.has_plan_holds) recovery.push('Plan holds require explicit resolution.');
      setText(document.getElementById('recovery-state'), recovery.join(' '));
      renderServiceEventsList(events, sequence, identityPrefix);
    }

    function responseHeader(response, name) {
      if (!response || !response.headers) return null;
      let raw = null;
      if (typeof response.headers.get === 'function') {
        raw = response.headers.get(name);
      } else {
        const lower = name.toLowerCase();
        for (const [k, v] of Object.entries(response.headers)) {
          if (k.toLowerCase() === lower) {
            raw = v;
            break;
          }
        }
      }
      if (typeof raw !== 'string') return null;
      const trimmed = raw.trim();
      return trimmed || null;
    }

    function validResponseEtag(value) {
      if (typeof value !== 'string') return null;
      return /^(?:W\/)?"[\x21\x23-\x7e\x80-\xff]*"$/.test(value) ? value : null;
    }

    function etagOpaque(value) {
      if (typeof value !== 'string') return null;
      return value.startsWith('W/') ? value.slice(2) : value;
    }

    function validPlanFence(value) {
      if (typeof value !== 'string') return null;
      return /^[\x21-\x7e]{1,128}$/.test(value) ? value : null;
    }

    function validWarningsKey(value) {
      if (typeof value !== 'string') return null;
      return /^[\x21-\x7e]{1,128}$/.test(value) ? value : null;
    }

    function appendQuery(baseUrl, query) {
      const qs = typeof query === 'string' ? query : query.toString();
      if (!qs) return baseUrl;
      return baseUrl + (baseUrl.includes('?') ? '&' : '?') + qs;
    }

    async function fetchPublicDetailed(url, etag = null, signal = null) {
      const options = {cache: 'no-store', credentials: 'same-origin'};
      if (signal) {
        if (signal.aborted) throw new Error('Publication superseded');
        options.signal = signal;
      }
      if (etag) options.headers = {'If-None-Match': etag};
      const response = await fetch(url, options);
      const nextEtag = validResponseEtag(responseHeader(response, 'etag'));
      const fence = validPlanFence(responseHeader(response, 'x-plan-fence'));
      const warningsKey = validWarningsKey(responseHeader(response, 'x-warnings-key'));
      if (response.status === 204) return {noContent: true, fence, warningsKey};
      if (response.status === 304) {
        if (!etag) throw new Error('Unexpected 304 without conditional ETag');
        if (nextEtag !== null && etagOpaque(nextEtag) !== etagOpaque(etag)) throw cursorConflict();
        return {notModified: true, etag: nextEtag || etag, fence, warningsKey, value: null};
      }
      let value;
      try {
        value = await response.json();
      } catch {
        const error = new Error('Public read unavailable');
        error.status = response.status;
        throw error;
      }
      if (!response.ok) {
        const error = new Error('Public read unavailable');
        error.status = response.status;
        error.code = value && value.error && value.error.code;
        throw error;
      }
      return {notModified: false, etag: nextEtag, fence, warningsKey, value};
    }

    function cursorConflict() {
      const error = new Error('Committed publication changed during paging');
      error.code = 'conflict';
      return error;
    }

    function awareMicros(value) {
      if (typeof value !== 'string') return null;
      const match = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,6}))?(Z|[+-]\d{2}:\d{2})$/.exec(value);
      if (!match) return null;
      const [year, month, day, hour, minute, second] = match.slice(1, 7).map(Number);
      const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
      const days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
      const zone = match[8];
      if (year < 1 || month < 1 || month > 12 || day < 1 || day > days[month - 1] ||
          hour > 23 || minute > 59 || second > 59 ||
          (zone !== 'Z' && (Number(zone.slice(1, 3)) > 23 || Number(zone.slice(4, 6)) > 59))) return null;
      const millis = Date.parse(`${match[1]}-${match[2]}-${match[3]}T${match[4]}:${match[5]}:${match[6]}${zone}`);
      if (!Number.isSafeInteger(millis)) return null;
      return BigInt(millis) * 1000n + BigInt((match[7] || '').padEnd(6, '0'));
    }

    function renderServiceWarnings(value) {
      const region = document.getElementById('recovery-warnings');
      if (!region) return;
      region.dataset.status = value === null ? 'unavailable' : 'current';
      region.dataset.observedAt = value === null ? '' : value.observed_at;
      if (value === null) {
        setText(region, 'Recorded inactivity warnings unavailable.');
        return;
      }
      const overdue = value.overdue;
      const unable = value.unassessable_activity;
      const text = overdue.length ? `${overdue.length} overdue recorded inactivity observations: ` +
        overdue.map(item => `${item.attempt_id} (${item.state})`).join(', ') + '.' : 'No overdue recorded inactivity.';
      setText(region, `${text} Observed at ${value.observed_at}; policy ${value.threshold_seconds} seconds.` +
        (unable.length ? ` Unable to assess recorded activity: ${unable.map(item => item.attempt_id).join(', ')}.` : '') +
        ' These observations require an owner decision and do not establish that host work failed or stopped.');
    }

    function validateServiceWarnings(value, view, items, viewFence = null, warningFence = null) {
      const object = item => item !== null && typeof item === 'object' && !Array.isArray(item);
      const keys = (item, expected) => object(item) && Object.keys(item).length === expected.length &&
        expected.every(key => Object.prototype.hasOwnProperty.call(item, key));
      const metadataKeys = ['epoch', 'plan_id', 'generation', 'revision', 'ownership_version', 'dashboard_url'];
      if (!keys(value, ['metadata', 'store_sequence', 'observed_at', 'threshold_seconds', 'overdue', 'unassessable_activity']) ||
          !keys(value.metadata, metadataKeys) || !Number.isSafeInteger(value.store_sequence) || value.store_sequence < 0 ||
          !Number.isSafeInteger(value.threshold_seconds) || value.threshold_seconds < 1 ||
          !Number.isSafeInteger(value.metadata.revision) || value.metadata.revision < 1 ||
          !Number.isSafeInteger(value.metadata.ownership_version) || value.metadata.ownership_version < 1 ||
          !['epoch', 'plan_id', 'generation', 'dashboard_url'].every(key => typeof value.metadata[key] === 'string' && value.metadata[key]) ||
          !Array.isArray(value.overdue) || !Array.isArray(value.unassessable_activity)) throw new Error('Invalid recovery advisory');
      const observed = awareMicros(value.observed_at);
      if (observed === null) throw new Error('Invalid recovery observation time');
      const fencedByHeader = Boolean(viewFence && warningFence);
      if (metadataKeys.some(key => value.metadata[key] !== view.metadata[key]) ||
          (fencedByHeader
            ? (warningFence !== viewFence || value.store_sequence < view.coordination.store_sequence)
            : value.store_sequence !== view.coordination.store_sequence)) throw cursorConflict();
      const attempts = new Map(), expected = {overdue: new Set(), unassessable_activity: new Set()};
      for (const item of items.filter(item => item.kind === 'attempt')) {
        const current = item.value;
        if (typeof current.attempt_id !== 'string' || !current.attempt_id || attempts.has(current.attempt_id) ||
            !Number.isSafeInteger(current.version) || current.version < 1) throw new Error('Invalid current attempt');
        attempts.set(current.attempt_id, current);
        if (!['assigned', 'active', 'submitted'].includes(current.state)) continue;
        const activity = awareMicros(current.last_activity);
        if (activity === null || activity > observed) expected.unassessable_activity.add(current.attempt_id);
        else if (observed - activity >= BigInt(value.threshold_seconds) * 1000000n) expected.overdue.add(current.attempt_id);
      }
      const seen = new Set();
      // The canonical DTO can display started_at for missing activity. Exact service-observed
      // unassessable membership is authoritative; that display fallback never proves freshness.
      for (const category of ['unassessable_activity', 'overdue']) {
        for (const item of value[category]) {
          if (!keys(item, ['attempt_id', 'version', 'state', 'last_activity']) ||
              typeof item.attempt_id !== 'string' || !item.attempt_id ||
              !Number.isSafeInteger(item.version) || item.version < 1 ||
              !['assigned', 'active', 'submitted'].includes(item.state) ||
              !(item.last_activity === null || typeof item.last_activity === 'string')) throw new Error('Invalid recovery attempt');
          const current = attempts.get(item.attempt_id);
          if (seen.has(item.attempt_id) || !current || item.version !== current.version || item.state !== current.state ||
              item.last_activity !== current.last_activity) throw cursorConflict();
          if (category === 'unassessable_activity') expected.overdue.delete(item.attempt_id);
          else if (!expected.overdue.has(item.attempt_id)) throw cursorConflict();
          seen.add(item.attempt_id);
        }
        if (category === 'unassessable_activity') {
          if ([...expected.unassessable_activity].some(identity => !seen.has(identity))) throw cursorConflict();
        } else if (value.overdue.length !== expected.overdue.size) throw cursorConflict();
      }
      return value;
    }

    async function readServiceWarnings(view, items, viewFence = null) {
      if (!bodyData.recoveryWarningsUrl) return null;
      try {
        const res = await fetchPublicDetailed(bodyData.recoveryWarningsUrl);
        return validateServiceWarnings(res.value, view, items, viewFence, res.fence);
      } catch (error) {
        if (error.code === 'conflict') throw error;
        return null;
      }
    }

    const SERVICE_COORD_FALLBACK_LIMIT = 500;
    const SERVICE_EVENTS_FALLBACK_LIMIT = 1000;
    const SERVICE_COORD_LEGACY_LIMIT = 100;
    const SERVICE_EVENTS_LEGACY_LIMIT = 100;
    let bundleSupported = Boolean(bodyData.bundleUrl);

    function hasNonStaleLiveAttempts(view, items) {
      const counts = view && view.coordination && view.coordination.total_counts;
      if (counts && typeof counts.recorded_nonstale_live_attempts === 'number') {
        return counts.recorded_nonstale_live_attempts > 0;
      }
      return items.some(item => item.kind === 'attempt' &&
        ['assigned', 'active', 'submitted'].includes(item.value.state));
    }

    let polling = false;
    let serviceEvents = [];
    let serviceSequence = 0;
    let serviceIdentity = null;
    let serviceHasOlderEvents = false;
    let serviceOldestLoadedSequence = null;
    let serviceNextBefore = null;
    let serviceUnloadedOlderCount = 0;
    let serviceLatestRoadmapRevision = null;
    let serviceLoadingOlderEvents = false;
    let olderEventsVersion = 0;
    let serviceWarningPublication = null;
    let serviceView = null;
    let serviceItems = [];
    let servicePlanEtag = null;
    let servicePlanFence = null;
    let serviceWarningsLast = null;
    let serviceWarningsKey = null;
    let serviceIndexEtag = null;
    let consecutiveFailures = 0;
    let ticksUntilNextPoll = 0;
    const MAX_BACKOFF_TICKS = 8;
    const HIDDEN_POLL_TICKS = 10;

    function matchesPublication(view, viewFence, sequence, pageFence) {
      const start = view.coordination.store_sequence;
      return viewFence && pageFence
        ? viewFence === pageFence && Number.isSafeInteger(sequence) && sequence >= start
        : sequence === start;
    }

    function validateCoordinationPage(page, view, maxLimit, viewFence = null, pageFence = null) {
      if (!isObject(page)) throw new Error('Invalid coordination page');
      if (page.plan_id !== view.plan_id || page.revision !== view.metadata.revision ||
          !matchesPublication(view, viewFence, page.store_sequence, pageFence)) throw cursorConflict();
      if (!Array.isArray(page.items) || page.items.length > maxLimit ||
          !page.items.every(item => item && ['attempt', 'reservation', 'hold', 'review', 'invalidation'].includes(item.kind) && item.value)) {
        throw new Error('Invalid coordination page');
      }
      if (page.next_cursor !== null && (typeof page.next_cursor !== 'string' || !page.next_cursor)) {
        throw new Error('Coordination cursor made no progress');
      }
      return page;
    }

    function appendValidatedEvents(target, pageEvents, view, sequence, maxLimit) {
      if (!Array.isArray(pageEvents) || pageEvents.length > maxLimit) throw new Error('Invalid event page');
      let nextSeq = sequence;
      for (const event of pageEvents) {
        if (!event || !Number.isSafeInteger(event.sequence) || event.sequence <= nextSeq || event.plan_id !== view.plan_id) {
          throw new Error('Event page made no progress');
        }
        if (event.sequence > view.coordination.store_sequence) throw cursorConflict();
        target.push(event);
        nextSeq = event.sequence;
      }
      return nextSeq;
    }

    async function fetchOlderEventsPage(beforeSeq, limit, view, signal = null) {
      const { plan_id: planId, metadata: { epoch, generation } } = view;
      let effectiveLimit = limit;
      while (true) {
        let page;
        try {
          const url = appendQuery(bodyData.eventsUrl, new URLSearchParams({
            before: String(beforeSeq),
            limit: String(effectiveLimit),
            epoch, generation
          }));
          const res = await fetchPublicDetailed(url, null, signal);
          page = res.value;
        } catch (error) {
          if (error && error.status === 413 && effectiveLimit > 1) {
            effectiveLimit = Math.max(1, Math.floor(effectiveLimit / 2));
            continue;
          }
          throw error;
        }
        if (!isObject(page) || !Array.isArray(page.events) || page.events.length > effectiveLimit ||
            typeof page.has_more !== 'boolean') {
          throw new Error('Invalid older event page');
        }
        let prevSeq = 0;
        for (const ev of page.events) {
          if (!ev || !Number.isSafeInteger(ev.sequence) || ev.sequence <= prevSeq ||
              ev.sequence >= beforeSeq || (planId && ev.plan_id !== planId)) {
            throw new Error('Invalid older event sequence');
          }
          prevSeq = ev.sequence;
        }
        const oldest = page.events.length ? page.events[0].sequence : null;
        const nextBefore = page.has_more
          ? (Number.isSafeInteger(page.next_before) && page.next_before > 0 && page.next_before < beforeSeq
              ? page.next_before : oldest)
          : null;
        if (page.has_more && (nextBefore === null || nextBefore >= beforeSeq)) {
          throw new Error('Older event page made no progress');
        }
        return {events: page.events, has_more: page.has_more, oldest_sequence: oldest, next_before: nextBefore};
      }
    }

    function extractPlanExtras(confirmed) {
      const outline = confirmed.draft.roadmap ?? [];
      if (!Array.isArray(outline) || !outline.every(stage => stage &&
          typeof stage.stage_id === 'string' && typeof stage.title === 'string' && typeof stage.condition === 'string' &&
          Array.isArray(stage.dependencies) && stage.dependencies.every(id => typeof id === 'string'))) {
        throw new Error('Invalid public roadmap');
      }
      const readyIds = confirmed.ready_step_ids;
      const readySteps = Array.isArray(readyIds) && readyIds.every(id => typeof id === 'string') ? new Set(readyIds) : null;
      return {outline, readySteps};
    }

    function validateOptionalWarnings(rawWarnings, view, items, viewFence = null, warningFence = null) {
      if (!bodyData.recoveryWarningsUrl || rawWarnings === null || rawWarnings === undefined) return null;
      try {
        return validateServiceWarnings(rawWarnings, view, items, viewFence, warningFence);
      } catch (error) {
        if (error.code === 'conflict') throw error;
        return null;
      }
    }

    async function drainCoordinationPages(view, viewFence, firstPage, limit, signal) {
      const items = firstPage ? firstPage.items.slice() : [];
      const cursors = new Set();
      let cursor = firstPage ? firstPage.next_cursor : null;
      if (firstPage && cursor === null) return items;
      do {
        if (cursors.has(cursor)) throw new Error('Coordination cursor made no progress');
        cursors.add(cursor);
        const query = new URLSearchParams();
        if (cursor !== null) query.set('after', cursor);
        query.set('limit', String(limit));
        const url = appendQuery(bodyData.coordinationUrl, query);
        const res = await fetchPublicDetailed(url, null, signal);
        const page = validateCoordinationPage(res.value, view, limit, viewFence, res.fence);
        items.push(...page.items);
        cursor = page.next_cursor;
      } while (cursor !== null);
      return items;
    }

    async function drainEventPages(view, viewFence, events, sequence, limit, signal) {
      let effectiveLimit = limit;
      while (true) {
        let page;
        try {
          const url = appendQuery(bodyData.eventsUrl, new URLSearchParams({
            after: String(sequence),
            limit: String(effectiveLimit)
          }));
          const res = await fetchPublicDetailed(url, null, signal);
          if (viewFence && res.fence && res.fence !== viewFence) throw cursorConflict();
          page = res.value;
        } catch (error) {
          if (error && error.status === 413 && effectiveLimit > 1) {
            effectiveLimit = Math.max(1, Math.floor(effectiveLimit / 2));
            continue;
          }
          throw error;
        }
        sequence = appendValidatedEvents(events, page.events, view, sequence, effectiveLimit);
        if (page.events.length < effectiveLimit || sequence >= view.coordination.store_sequence) break;
      }
      return {events, sequence};
    }

    async function drainServicePages(
      view, viewFence, firstCoord, events, sequence, moreEvents, embeddedWarnings,
      tailFetchBefore = null, totalCount = null,
    ) {
      // Parallel continuations belong to this publication only. Stop the other
      // streams before a conflicting or failed attempt can start a retry.
      const controller = new AbortController();
      const signal = controller.signal;
      try {
        const [items, history, advisory] = await Promise.all([
          drainCoordinationPages(view, viewFence, firstCoord, SERVICE_COORD_FALLBACK_LIMIT, signal),
          tailFetchBefore !== null
            ? fetchOlderEventsPage(tailFetchBefore, SERVICE_EVENTS_OLDER_PAGE_SIZE, view, signal)
                .then(olderPage => ({
                  events: olderPage.events,
                  sequence: olderPage.events.length
                    ? Math.max(sequence, olderPage.events[olderPage.events.length - 1].sequence)
                    : sequence,
                  hasOlderEvents: olderPage.has_more,
                  oldestLoadedSequence: olderPage.oldest_sequence,
                  nextBefore: olderPage.next_before,
                  unloadedOlderCount: olderPage.has_more
                    ? Math.max(1, (totalCount ?? olderPage.events.length) - olderPage.events.length)
                    : 0
                }))
            : (moreEvents
                ? drainEventPages(view, viewFence, events, sequence, SERVICE_EVENTS_FALLBACK_LIMIT, signal)
                : {events, sequence}),
          embeddedWarnings === null && bodyData.recoveryWarningsUrl
            ? fetchPublicDetailed(bodyData.recoveryWarningsUrl, null, signal).catch(error => {
                if (error.code === 'conflict') throw error;
                return {value: null, fence: null, warningsKey: null};
              })
            : {value: embeddedWarnings, fence: null, warningsKey: null}
        ]);
        const warnings = validateOptionalWarnings(advisory.value, view, items, viewFence, advisory.fence);
        return {items, ...history, warnings, warningsKey: warnings ? (advisory.warningsKey || null) : null};
      } catch (error) {
        controller.abort();
        throw error;
      }
    }

    async function unchangedPublication(view, etag, fence) {
      // Even a byte-for-byte unchanged plan can have newly overdue attempts.
      let warnings = serviceWarningsLast;
      let warningsKey = serviceWarningsKey;
      const warningsRefreshed = Boolean(bodyData.recoveryWarningsUrl && (
        hasNonStaleLiveAttempts(view, serviceItems) || !warnings ||
        warnings.overdue.length || warnings.unassessable_activity.length));
      if (warningsRefreshed) {
        warnings = await readServiceWarnings(view, serviceItems, fence);
        warningsKey = null;
      }
      return {unchanged: true, view, etag, fence, warnings, warningsKey, warningsRefreshed};
    }

    async function completeServicePublicationFromBundle(bundle, viewFence, responseWarningsKey = null) {
      if (isObject(bundle) && bundle.unchanged !== undefined) {
        const bundleFence = bundle.unchanged === true ? bundle.fence : bundle.unchanged;
        if (!serviceView || !servicePlanFence || bundleFence !== servicePlanFence ||
            (viewFence && viewFence !== servicePlanFence) || !Number.isSafeInteger(bundle.store_sequence) ||
            bundle.store_sequence < serviceView.coordination.store_sequence) throw cursorConflict();
        const view = bundle.store_sequence === serviceView.coordination.store_sequence ? serviceView : {
          ...serviceView, coordination: {...serviceView.coordination, store_sequence: bundle.store_sequence}
        };
        if (bundle.unchanged === true && bundle.recovery_warnings !== undefined && bundle.recovery_warnings !== null) {
          const warnings = validateOptionalWarnings(
            bundle.recovery_warnings, view, serviceItems, servicePlanFence, bundleFence || viewFence);
          const nextWkey = validWarningsKey(bundle.warnings_key) || responseWarningsKey || null;
          return {
            unchanged: true, view, etag: null, fence: servicePlanFence,
            warnings, warningsKey: warnings ? nextWkey : null, warningsRefreshed: true
          };
        }
        return unchangedPublication(view, null, servicePlanFence);
      }
      if (!isObject(bundle) || !isObject(bundle.plan) || !isObject(bundle.coordination) || !isObject(bundle.events) ||
          !(bundle.recovery_warnings === null || isObject(bundle.recovery_warnings))) {
        throw new Error('Invalid public plan bundle');
      }
      const view = bundle.plan;
      const plan = serviceSnapshot(view);
      if (view.plan_id !== bodyData.planId) throw new Error('Unexpected public plan identity');
      const identity = JSON.stringify([view.metadata.epoch, view.plan_id, view.metadata.generation]);
      const warningPublication = JSON.stringify([view.metadata, viewFence || view.coordination.store_sequence]);
      if (warningPublication !== serviceWarningPublication) renderServiceWarnings(null);
      const full = identity !== serviceIdentity || view.coordination.store_sequence < serviceSequence;

      const page = validateCoordinationPage(bundle.coordination, view, SERVICE_COORD_FALLBACK_LIMIT);
      const history = bundle.events;
      if (typeof history.has_more !== 'boolean') throw new Error('Invalid bundle event page');

      const isTail = history.mode === 'tail';
      let events;
      let sequence;
      let hasOlderEvents;
      let oldestLoadedSequence;
      let nextBefore;
      let unloadedOlderCount;
      let latestRoadmapRevision;
      let tailFetchBefore = null;
      let tailTotalCount = null;
      const capturedOlderVersion = olderEventsVersion;

      if (isTail) {
        if (typeof history.has_older !== 'boolean' ||
            !Number.isSafeInteger(history.total_count) || history.total_count < history.events.length ||
            !Number.isSafeInteger(history.next_after) || history.next_after < 0 ||
            history.next_after > view.coordination.store_sequence) {
          throw new Error('Invalid bundle tail event page');
        }
        events = [];
        const maxInSlice = appendValidatedEvents(events, history.events, view, 0, SERVICE_EVENTS_FALLBACK_LIMIT);
        if (events.length > 0) {
          if (history.oldest_sequence !== events[0].sequence || history.next_after !== maxInSlice) {
            throw new Error('Invalid bundle tail event bounds');
          }
          if (history.has_older) {
            if (history.next_before !== events[0].sequence) throw new Error('Invalid bundle tail cursor');
          } else if (history.next_before !== null) {
            throw new Error('Invalid bundle tail cursor');
          }
        } else {
          if (history.oldest_sequence !== null) throw new Error('Invalid empty tail event bounds');
          if (history.has_older) {
            if (!Number.isSafeInteger(history.next_before) || history.next_before < 1 || history.total_count < 1) {
              throw new Error('Invalid empty tail event cursor');
            }
          } else if (history.next_before !== null || history.total_count !== 0) {
            throw new Error('Invalid empty tail event cursor');
          }
        }
        let revHint = null;
        if (history.latest_roadmap_revision_event !== null && history.latest_roadmap_revision_event !== undefined) {
          const rev = history.latest_roadmap_revision_event;
          if (!isObject(rev) || rev.plan_id !== view.plan_id ||
              !Number.isSafeInteger(rev.sequence) || rev.sequence < 1 ||
              rev.sequence > view.coordination.store_sequence) {
            throw new Error('Invalid bundle roadmap revision event');
          }
          revHint = rev;
        }
        sequence = history.next_after;
        hasOlderEvents = history.has_older;
        oldestLoadedSequence = history.oldest_sequence;
        nextBefore = history.next_before;
        unloadedOlderCount = Math.max(0, history.total_count - events.length);
        latestRoadmapRevision = revHint;
        tailTotalCount = history.total_count;
        if (events.length === 0 && hasOlderEvents && nextBefore !== null && bodyData.eventsUrl) {
          tailFetchBefore = nextBefore;
        }
      } else {
        // Never advance the retained history until all streams have been confirmed.
        events = full ? [] : serviceEvents.slice();
        sequence = appendValidatedEvents(events, history.events, view, full ? 0 : serviceSequence,
          SERVICE_EVENTS_FALLBACK_LIMIT);
        if (history.next_after !== sequence) throw new Error('Invalid bundle event cursor');
        hasOlderEvents = full ? false : serviceHasOlderEvents;
        oldestLoadedSequence = full
          ? (events.length ? events[0].sequence : null)
          : (serviceOldestLoadedSequence !== null ? serviceOldestLoadedSequence : (events.length ? events[0].sequence : null));
        nextBefore = full ? null : serviceNextBefore;
        unloadedOlderCount = full ? 0 : serviceUnloadedOlderCount;
        latestRoadmapRevision = full ? null : serviceLatestRoadmapRevision;
      }

      const bundleWarningsKey = validWarningsKey(bundle.warnings_key) || responseWarningsKey || null;
      const state = {
        view, plan, ...extractPlanExtras(view), identity, warningPublication, fence: viewFence, etag: null,
        full: full || isTail, capturedOlderVersion,
        hasOlderEvents, oldestLoadedSequence, nextBefore, unloadedOlderCount, latestRoadmapRevision
      };
      if (page.next_cursor === null && !history.has_more && tailFetchBefore === null &&
          (bundle.recovery_warnings !== null || !bodyData.recoveryWarningsUrl)) {
        const warnings = validateOptionalWarnings(bundle.recovery_warnings, view, page.items);
        return {...state, items: page.items, events, sequence, warnings, warningsKey: warnings ? bundleWarningsKey : null};
      }

      const completed = await drainServicePages(
        view, viewFence, page, events, sequence, history.has_more,
        bundle.recovery_warnings, tailFetchBefore, tailTotalCount
      );
      // The full readiness projection may exceed the response limit. Confirm
      // overflow against just the plan's identity, version and scoped fence.
      const check = await fetchPublicDetailed(appendQuery(bodyData.bundleUrl, 'fence=1'));
      const fence = check.value;
      if (!isObject(fence) || fence.plan_id !== view.plan_id || fence.epoch !== view.metadata.epoch ||
          fence.generation !== view.metadata.generation || fence.revision !== view.metadata.revision ||
          fence.ownership_version !== view.metadata.ownership_version || fence.updated_at !== view.published_at ||
          !matchesPublication(view, viewFence, fence.store_sequence, check.fence)) throw cursorConflict();
      view.coordination.store_sequence = fence.store_sequence;
      const finalWkey = completed.warnings ? (completed.warningsKey || bundleWarningsKey) : null;
      return {...state, ...completed, warningsKey: finalWkey};
    }

    async function readServicePublicationFallback(upgraded) {
      const first = await fetchPublicDetailed(bodyData.planUrl, servicePlanEtag);
      const view = first.notModified ? serviceView : first.value;
      if (first.notModified) {
        if (!view) {
          servicePlanEtag = null;
          throw new Error('Unexpected 304 without cached plan');
        }
        if (servicePlanFence && first.fence && first.fence !== servicePlanFence) throw cursorConflict();
      } else {
        serviceSnapshot(view);
        if (view.plan_id !== bodyData.planId) throw new Error('Unexpected public plan identity');
      }

      // A different plan can change the response sequence without invalidating
      // this plan's coordination pages or event history.
      const samePlan = serviceView && first.fence && first.fence === servicePlanFence &&
        view.coordination.store_sequence > serviceView.coordination.store_sequence &&
        JSON.stringify(view.metadata) === JSON.stringify(serviceView.metadata);
      if (first.notModified || samePlan) {
        return unchangedPublication(view, first.etag, first.fence || servicePlanFence);
      }
      const viewEtag = first.etag;
      const viewFence = first.fence;
      const identity = JSON.stringify([view.metadata.epoch, view.plan_id, view.metadata.generation]);
      const warningPublication = viewFence
        ? JSON.stringify([view.metadata, viewFence])
        : JSON.stringify([view.metadata, view.coordination.store_sequence]);
      if (warningPublication !== serviceWarningPublication) renderServiceWarnings(null);
      const full = identity !== serviceIdentity || view.coordination.store_sequence < serviceSequence;
      const capturedOlderVersion = olderEventsVersion;

      let events = full ? [] : serviceEvents.slice();
      let sequence = full ? 0 : serviceSequence;
      let items, warnings;
      if (upgraded) {
        const moreEvents = full || sequence < view.coordination.store_sequence;
        ({items, events, sequence, warnings} = await drainServicePages(
          view, viewFence, null, events, sequence, moreEvents, null));
      } else {
        items = await drainCoordinationPages(view, viewFence, null, SERVICE_COORD_LEGACY_LIMIT);
        ({events, sequence} = await drainEventPages(view, viewFence, events, sequence, SERVICE_EVENTS_LEGACY_LIMIT));
        warnings = await readServiceWarnings(view, items, viewFence);
      }

      // A final public read fences the independently read pages. When an ETag is available,
      // If-None-Match confirms an unchanged plan with 304 instead of redownloading the payload.
      const confirmedRes = await fetchPublicDetailed(bodyData.planUrl, viewEtag);
      let confirmed;
      let confirmedEtag = viewEtag;
      let confirmedFence = viewFence;
      if (confirmedRes.notModified) {
        if (viewFence && confirmedRes.fence && confirmedRes.fence !== viewFence) throw cursorConflict();
        confirmed = view;
        confirmedEtag = confirmedRes.etag || viewEtag;
        confirmedFence = confirmedRes.fence || viewFence;
      } else {
        confirmed = confirmedRes.value;
        confirmedEtag = confirmedRes.etag;
        confirmedFence = confirmedRes.fence;
        const fencedByHeader = Boolean(viewFence && confirmedRes.fence);
        if (confirmed.plan_id !== view.plan_id || confirmed.metadata.epoch !== view.metadata.epoch ||
            confirmed.metadata.generation !== view.metadata.generation || confirmed.metadata.revision !== view.metadata.revision ||
            confirmed.metadata.ownership_version !== view.metadata.ownership_version ||
            (fencedByHeader
              ? confirmedRes.fence !== viewFence
              : confirmed.coordination.store_sequence !== view.coordination.store_sequence)) throw cursorConflict();
      }
      const plan = serviceSnapshot(confirmed);
      const {outline, readySteps} = extractPlanExtras(confirmed);
      return {
        unchanged: false, view: confirmed, plan, outline, readySteps, items, events, sequence,
        identity, warnings, warningsKey: null, warningPublication, etag: confirmedEtag, fence: confirmedFence,
        full, capturedOlderVersion,
        hasOlderEvents: full ? false : serviceHasOlderEvents,
        oldestLoadedSequence: full ? (events.length ? events[0].sequence : null) : serviceOldestLoadedSequence,
        nextBefore: full ? null : serviceNextBefore,
        unloadedOlderCount: full ? 0 : serviceUnloadedOlderCount,
        latestRoadmapRevision: full ? null : serviceLatestRoadmapRevision
      };
    }

    function scheduleNextServicePoll(failed) {
      const hidden = Boolean(typeof document !== 'undefined' && document.hidden);
      if (failed) {
        consecutiveFailures++;
        const backoff = Math.min(MAX_BACKOFF_TICKS, 1 << Math.min(consecutiveFailures - 1, 10));
        ticksUntilNextPoll = Math.max(backoff, hidden ? HIDDEN_POLL_TICKS : 1) - 1;
      } else {
        consecutiveFailures = 0;
        ticksUntilNextPoll = (hidden ? HIDDEN_POLL_TICKS : 1) - 1;
      }
    }

    async function readServicePublication() {
      if (!bundleSupported) return readServicePublicationFallback(Boolean(bodyData.bundleUrl));

      let url;
      if (serviceView) {
        const {epoch, generation} = serviceView.metadata;
        const query = new URLSearchParams({
          after: String(serviceSequence),
          epoch,
          generation,
          events_mode: 'tail'
        });
        if (servicePlanFence) {
          query.set('known_fence', servicePlanFence);
          query.set('known_sequence', String(serviceView.coordination.store_sequence));
        }
        const wantsWarnings = Boolean(bodyData.recoveryWarningsUrl && (
          hasNonStaleLiveAttempts(serviceView, serviceItems) || !serviceWarningsLast ||
          serviceWarningsLast.overdue.length || serviceWarningsLast.unassessable_activity.length));
        if (wantsWarnings) {
          query.set('include_warnings', '1');
          if (servicePlanFence && serviceWarningsKey) query.set('warnings_key', serviceWarningsKey);
        }
        url = appendQuery(bodyData.bundleUrl, query);
      } else {
        const query = new URLSearchParams({events_mode: 'tail'});
        if (bodyData.recoveryWarningsUrl) query.set('include_warnings', '1');
        url = appendQuery(bodyData.bundleUrl, query);
      }
      let response;
      try {
        response = await fetchPublicDetailed(url);
      } catch (error) {
        if (![404, 405, 413, 501].includes(error?.status)) throw error;
        const fallback = await readServicePublicationFallback(true);
        if (error.status !== 413) bundleSupported = false;
        return fallback;
      }
      if (response.noContent) {
        if (!serviceView || !servicePlanFence || response.fence !== servicePlanFence) throw cursorConflict();
        if (response.warningsKey && serviceWarningsKey && response.warningsKey === serviceWarningsKey) {
          return {
            unchanged: true,
            view: serviceView,
            etag: null,
            fence: servicePlanFence,
            warnings: serviceWarningsLast,
            warningsKey: response.warningsKey,
            warningsRefreshed: false
          };
        }
        return unchangedPublication(serviceView, null, servicePlanFence);
      }
      return completeServicePublicationFromBundle(response.value, response.fence, response.warningsKey);
    }

    async function pollService() {
      if (polling) return;
      polling = true;
      try {
        if (compactIndexUrl !== null) {
          try {
            const page = await readCompactIndex();
            if (page !== null) renderCompactIndex(page);
            else refreshIndexRelativeTimes(renderedCompactCardRefs);
            availabilityWarning = false;
            consistencyWarning = false;
            setTransportStatus('connected');
            setCompactIndexNotice(null);
            scheduleNextServicePoll(false);
          } catch (error) {
            const conflict = error && error.code === 'plan_index_conflict';
            availabilityWarning = !conflict;
            consistencyWarning = false;
            setTransportStatus(conflict ? 'connected' : 'offline');
            if (conflict) {
              const nav = compactIndexNavigation();
              const first = compactIndexAnchor(nav, 'first', 'First', compactIndexFirstHref);
              syncServiceChildren(nav, [first, ...Array.from(nav.children).filter(node => node !== first)]);
            }
            // Apply the index notice after the generic status banner has updated.
            setCompactIndexNotice(conflict
              ? 'The plan list changed since this page was opened. Restart from the first page to continue.'
              : 'Plan list unavailable. Retaining last confirmed page.', conflict);
            scheduleNextServicePoll(!conflict);
          }
          return;
        }
        for (let attempt = 0; attempt < 2; attempt++) {
          try {
            if (bodyData.planId) {
              const state = await readServicePublication();
              if (state.unchanged) {
                if (state.view !== serviceView) {
                  renderCoordinationSummary(state.view.coordination);
                  serviceView = state.view;
                }
                servicePlanEtag = state.etag;
                servicePlanFence = state.fence;
                if (state.warningsRefreshed) {
                  renderServiceWarnings(state.warnings);
                  serviceWarningsLast = state.warnings;
                  serviceWarningsKey = state.warningsKey || null;
                } else if (state.warningsKey) {
                  serviceWarningsKey = state.warningsKey;
                }
              } else {
                let mergedEvents = state.events;
                let mergedHasOlder = state.hasOlderEvents;
                let mergedOldest = state.oldestLoadedSequence;
                let mergedNextBefore = state.nextBefore;
                let mergedUnloaded = state.unloadedOlderCount;
                if (!state.full && state.identity === serviceIdentity &&
                    state.capturedOlderVersion !== olderEventsVersion) {
                  const firstSeq = mergedEvents.length ? mergedEvents[0].sequence : Infinity;
                  const extraOlder = serviceEvents.filter(ev => ev.sequence < firstSeq);
                  if (extraOlder.length) mergedEvents = extraOlder.concat(mergedEvents);
                  mergedHasOlder = serviceHasOlderEvents;
                  mergedOldest = mergedEvents.length ? mergedEvents[0].sequence : serviceOldestLoadedSequence;
                  mergedNextBefore = serviceNextBefore;
                  mergedUnloaded = serviceUnloadedOlderCount;
                }
                serviceHasOlderEvents = Boolean(mergedHasOlder);
                serviceOldestLoadedSequence = mergedOldest;
                serviceNextBefore = mergedNextBefore;
                serviceUnloadedOlderCount = Math.max(0, mergedUnloaded || 0);
                serviceLatestRoadmapRevision = state.latestRoadmapRevision || null;
                renderAcceptedPlan(state.plan, null, state);
                renderRoadmap(state.plan, state.outline, state.readySteps, state.identity, mergedEvents,
                  serviceLatestRoadmapRevision);
                renderServiceState(state.view, state.items, mergedEvents, state.sequence);
                renderServiceWarnings(state.warnings);
                serviceWarningPublication = state.warningPublication;
                serviceView = state.view;
                serviceItems = state.items;
                servicePlanEtag = state.etag;
                servicePlanFence = state.fence;
                serviceWarningsLast = state.warnings;
                serviceWarningsKey = state.warningsKey || null;
                serviceEvents = mergedEvents;
                serviceSequence = state.sequence;
                serviceIdentity = state.identity;
              }
            } else {
              const res = await fetchPublicDetailed(bodyData.plansUrl, serviceIndexEtag);
              if (!res.notModified) {
                const value = res.value;
                if (!value || !Array.isArray(value.plans)) throw new Error('Invalid public plan index');
                value.plans.forEach(serviceSnapshot);
                renderServiceIndex(value.plans);
                serviceIndexEtag = res.etag;
              } else {
                if (serviceIndexEtag === null) throw new Error('Unexpected 304 without cached index');
                if (res.etag) serviceIndexEtag = res.etag;
                refreshIndexRelativeTimes(serviceIndexCards.values());
              }
            }
            availabilityWarning = false;
            consistencyWarning = false;
            setTransportStatus('connected');
            scheduleNextServicePoll(false);
            break;
          } catch (error) {
            renderServiceWarnings(null);
            serviceWarningsLast = null;
            serviceWarningsKey = null;
            const conflict = error?.code === 'conflict';
            if (conflict) {
              servicePlanEtag = null;
              servicePlanFence = null;
              serviceIndexEtag = null;
            }
            if (conflict && attempt === 0) continue;
            // A busy store can change during both reads without losing the connection.
            consistencyWarning = conflict && Boolean(bodyData.planId);
            availabilityWarning = !consistencyWarning;
            setTransportStatus(consistencyWarning ? 'connected' : 'offline');
            scheduleNextServicePoll(!consistencyWarning);
            break;
          }
        }
      } finally {
        polling = false;
      }
    }

    function onServiceTick() {
      if (polling) return;
      if (ticksUntilNextPoll > 0) {
        ticksUntilNextPoll--;
        return;
      }
      pollService();
    }

    function initService() {
      setTransportStatus('connecting');
      if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
        document.addEventListener('visibilitychange', () => {
          if (!document.hidden) {
            ticksUntilNextPoll = 0;
            pollService();
          }
        });
      }
      if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
        window.addEventListener('online', () => {
          consecutiveFailures = 0;
          ticksUntilNextPoll = 0;
          pollService();
        });
      }
      pollService();
      setInterval(onServiceTick, 1000);
    }

    function initEvents() {
      setTransportStatus('connecting');

      // SSE is the sole source: initialfetch removed
      const eventSource = new EventSource('/events');

      eventSource.onopen = function () {
        // onopen alone does not clear data warnings
        setTransportStatus('connected');
      };

      eventSource.addEventListener('plan', function (event) {
        try {
          onIncomingPlanEvent(event.data);
        } catch (err) {
          console.error('Failed to process incoming plan event:', err);
        }
      });

      eventSource.addEventListener('state-error', function () {
        availabilityWarning = true;
        updateBanner();
      });

      eventSource.onerror = function () {
        if (eventSource.readyState === 2 /* CLOSED */) {
          setTransportStatus('offline');
        } else {
          setTransportStatus('connecting');
        }
      };
    }

    const containerEl = document.getElementById('graph-container');
    if (containerEl && typeof ResizeObserver !== 'undefined') {
      hasResizeObserver = true;
      lastObservedGraphWidth = containerEl.clientWidth > 0 ? containerEl.clientWidth : null;
      new ResizeObserver((entries) => {
        const entry = entries && entries[0];
        const nextWidth = entry && entry.contentRect && typeof entry.contentRect.width === 'number'
          ? entry.contentRect.width
          : containerEl.clientWidth;
        if (nextWidth <= 0 || nextWidth === lastObservedGraphWidth) return;
        lastObservedGraphWidth = nextWidth;
        if (!currentPlan) return;
        if (typeof requestAnimationFrame === 'function') {
          if (pendingLegacyRafId !== null) return; // upcoming rAF will paint with latest width
          if (pendingResizeRafId === null) {
            pendingResizeRafId = requestAnimationFrame(() => {
              pendingResizeRafId = null;
              if (currentPlan) renderGraph(lastObservedGraphWidth);
            });
          }
        } else {
          renderGraph(lastObservedGraphWidth);
        }
      }).observe(containerEl);
    }

    if (typeof document.addEventListener === 'function') {
      document.addEventListener('click', function (e) {
        const target = e && e.target;
        if (!target || typeof target.closest !== 'function') return;
        if (target.closest('a') || target.closest('.plan-card-actions')) return;
        const card = target.closest('.plan-card');
        if (card && card.classList) {
          card.classList.toggle('is-expanded');
          return;
        }
        const goal = target.closest('#goal-heading');
        if (goal && goal.classList) {
          goal.classList.toggle('is-expanded');
        }
      });
    }

    const initialize = serviceMode ? initService : initEvents;
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', initialize);
    } else {
      initialize();
    }
  }

  return {
    evaluatePlanUpdate,
    cavemanUltra
  };
});
