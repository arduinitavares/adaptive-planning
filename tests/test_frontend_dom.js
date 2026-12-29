'use strict';
// Execute the actual dashboard in a deliberately small DOM/EventSource harness.
// This checks behavior and node identity, not browser CSS layout or computed color.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

class Element {
  constructor(tag = 'div') {
    this.tagName = tag; this.nodeType = 1; this.childNodes = []; this.parent = null;
    this.className = ''; this.style = {}; this.dataset = {}; this.attributes = {};
    this.hidden = false; this.open = false; this.listeners = {}; this.clientWidth = 800;
    this.classList = {
      add: (...names) => { this.className = [...new Set(this.className.split(' ').filter(Boolean).concat(names))].join(' '); },
      remove: (...names) => { this.className = this.className.split(' ').filter(n => !names.includes(n)).join(' '); },
      contains: name => this.className.split(' ').includes(name)
    };
  }
  get children() { return this.childNodes.filter(child => child.nodeType === 1); }
  get firstElementChild() { return this.children[0] || null; }
  get nextElementSibling() {
    if (!this.parent) return null;
    const siblings = this.parent.children;
    return siblings[siblings.indexOf(this) + 1] || null;
  }
  get firstChild() { return this.childNodes[0] || null; }
  set textContent(value) {
    const text = value == null ? '' : String(value);
    for (const child of this.childNodes) child.parent = null;
    this.childNodes = [];
    if (text) this.appendChild({nodeType: 3, textContent: text, parent: null});
  }
  get textContent() { return this.childNodes.map(child => child.textContent).join(''); }
  appendChild(child) {
    if (child.parent) child.parent.removeChild(child);
    child.parent = this; this.childNodes.push(child); return child;
  }
  insertBefore(child, reference) {
    if (child.parent) child.parent.removeChild(child);
    const index = this.childNodes.indexOf(reference);
    if (index < 0) throw new Error('Reference child is not attached');
    child.parent = this; this.childNodes.splice(index, 0, child); return child;
  }
  removeChild(child) {
    const index = this.childNodes.indexOf(child);
    if (index < 0) throw new Error('Child is not attached');
    this.childNodes.splice(index, 1); child.parent = null; return child;
  }
  setAttribute(key, value) { this.attributes[key] = String(value); if (key === 'title') this.title = value; }
  getAttribute(key) { return key === 'title' ? this.title : this.attributes[key]; }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  remove() { if (this.parent) this.parent.removeChild(this); }
  contains(node) { return node === this || !!node && this.contains(node.parent); }
  closest(selector) {
    const matches = selector.startsWith('.') ? this.classList.contains(selector.slice(1)) : this.tagName === selector;
    return matches ? this : this.parent?.closest(selector) || null;
  }
  focus() {
    let root = this;
    while (root.parent) root = root.parent;
    if (root.ownerDocument) root.ownerDocument.activeElement = this;
  }
  querySelectorAll(selector) {
    const matches = child => selector.startsWith('.') ? child.classList.contains(selector.slice(1)) : child.tagName === selector;
    return this.children.flatMap(child => [...(matches(child) ? [child] : []), ...child.querySelectorAll(selector)]);
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}

function testLegacy(mode) {
const elements = new Map();
const el = id => { if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); };
let source;
class EventSource {
  constructor(url) { assert.equal(url, '/events'); this.readyState = 1; this.listeners = {}; source = this; }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  send(name, data) { this.listeners[name]({data}); }
}
let now = Date.parse('2026-10-03T10:00:00Z');
class Clock extends Date { constructor(...args) { super(...(args.length ? args : [now])); } static now() { return now; } }
const intervals = [];
const errors = [];
const context = {
  document: {body: {dataset: mode ? {mode} : {}}, readyState: 'complete', getElementById: el, createElement: tag => new Element(tag), createElementNS: (_, tag) => new Element(tag)},
  EventSource, Date: Clock, console: {error: (...args) => errors.push(args)},
  setInterval: (fn, delay) => { assert.equal(delay, 1000); intervals.push(fn); }, setTimeout: () => 0
};
vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../assets/dashboard/app.js'), 'utf8'), context);
source.onopen();
const step = (id, status) => ({id, title: id, status, dependsOn: [], check: 'Check ' + id, evidence: []});
const initial = {
  schemaVersion: 2, generation: 'g1', revision: 1, taskId: 't', objective: '<img onerror="fail">',
  status: 'running', executionMode: 'complete-task', nextStepId: 'A', changeSummary: 'Initial',
  updatedAt: '2026-10-03T10:00:00Z',
  scope: {mode: 'complete-task', sinceRevision: 1, baseline: [], claimed: null},
  steps: [step('A', 'in-progress'), step('B', 'pending'), {...step('R', 'retired'), retiredReason: 'No longer required', evidence: ['Inspection evidence'], details: 'Retained details'}],
  history: [{revision: 1, timestamp: '2026-10-03T10:00:00Z', summary: 'Initial', authorizationNote: 'User requested completion'}]
};
const send = plan => source.send('plan', typeof plan === 'string' ? plan : JSON.stringify(plan));
send(initial);
assert.deepEqual(errors, []);
assert.equal(el('goal-heading').textContent, initial.objective); // content stays text
assert.equal(el('goal-heading').children.length, 0);
assert.equal(el('graph-nodes').children.length, 2); // retirement excluded from map
assert.equal(el('exec-mode-val').className, 'badge badge--neutral');
assert.ok(el('graph-nodes').children[0].classList.contains('step-node--in-progress'));
assert.ok(el('graph-nodes').children[1].classList.contains('step-node--pending'));
assert.equal(el('graph-nodes').children[0].querySelector('.status-icon').getAttribute('aria-hidden'), 'true');
assert.equal(el('graph-nodes').children[0].getAttribute('aria-label'), 'Step A (Working): A');
assert.equal(el('retired-count').textContent, '1');
assert.equal(el('retired-section').hidden, false);
assert.equal(el('retired-section').open, false);
el('retired-list').children[0].listeners.click();
assert.match(el('details-container').textContent, /No longer required/);
assert.match(el('details-container').textContent, /Inspection evidence/);
assert.match(el('details-container').textContent, /Retained details/);

const historyNode = el('history-list').children[0];
source.send('state-error');
assert.equal(el('reconnect-banner').hidden, false);
source.onopen();
assert.equal(el('reconnect-banner').hidden, false); // transport alone cannot clear data warning
send(initial);
assert.equal(el('reconnect-banner').hidden, true);
assert.equal(el('history-list').children[0], historyNode); // identical recovery does not rerender

const corruptions = [plan => { plan.steps = [null]; }, plan => { plan.steps[0].evidence = [null]; },
  plan => { plan.history = [null]; }, plan => { plan.history[0].summary = {}; },
  plan => { plan.updatedAt = 'bad'; }, plan => { plan.status = []; },
  plan => { plan.steps[0].dependsOn = {}; }, plan => { plan.steps[0].details = []; }];
for (const mutate of corruptions) {
  const bad = JSON.parse(JSON.stringify(initial)); mutate(bad); send(bad);
  assert.equal(el('history-list').children[0], historyNode);
  assert.equal(el('goal-heading').textContent, initial.objective);
  assert.equal(el('reconnect-banner').hidden, false);
  send(initial);
  assert.equal(el('reconnect-banner').hidden, true);
}
send({...initial, objective: 'conflicting bytes'});
assert.match(el('reconnect-text').textContent, /consistency conflict/);
send(initial);
assert.match(el('reconnect-text').textContent, /consistency conflict/);
const newer = {...initial, revision: 2, status: 'stopped', nextStepId: 'B',
  steps: [step('A', 'blocked'), step('B', 'pending'), initial.steps[2]]};
send(newer);
assert.equal(el('reconnect-banner').hidden, true);
assert.equal(el('task-status-val').className, 'badge badge--stopped');
assert.equal(el('task-status-val').querySelector('.status-icon').getAttribute('aria-hidden'), 'true');
send(initial); // positive valid revision 1 below current revision 2
assert.match(el('reconnect-text').textContent, /consistency conflict/);
const replacement = {...initial, generation: 'g2', objective: 'Replacement task', nextStepId: 'B',
  status: 'planning', steps: [step('A', 'pending'), {...step('B', 'pending'), dependsOn: ['A']}]};
send(replacement);
assert.equal(el('reconnect-banner').hidden, true);
assert.equal(el('details-container').querySelector('.task-id-code').textContent, 'B');
assert.equal(el('retired-section').hidden, true);
const depTag = el('details-container').querySelector('.dep-tag');
assert.equal(depTag.getAttribute('aria-label'), 'Jump to prerequisite step A (Pending)');
assert.equal(depTag.querySelector('.status-icon').getAttribute('aria-hidden'), 'true');
assert.equal(depTag.querySelector('.dep-tag-id').textContent, 'A');
depTag.listeners.click();
assert.equal(el('details-container').querySelector('.task-id-code').textContent, 'A');
assert.ok(el('graph-nodes').children[0].classList.contains('step-node--selected'));
assert.equal(el('graph-nodes').children[0].getAttribute('aria-pressed'), 'true');
assert.ok(el('graph-nodes').children[0].querySelector('.node-status-badge'));

const replacementHistoryNode = el('history-list').children[0];
now += 10000;
intervals[0]();
assert.equal(el('history-list').children[0], replacementHistoryNode);
assert.equal(el('history-list').querySelector('.history-time').textContent, '10s ago');
source.readyState = 2; source.onerror();
assert.equal(el('conn-label').textContent, 'Offline');
assert.ok(el('conn-pill').classList.contains('status-pill--offline'));
source.readyState = 0; source.onerror();
assert.equal(el('conn-label').textContent, 'Reconnecting…');
source.onopen();
send(replacement);
assert.equal(el('reconnect-banner').hidden, true);
assert.equal(el('history-list').children[0], replacementHistoryNode);
assert.deepEqual(errors, []);
console.log('Actual dashboard DOM/event regressions passed');
}

const hostile = '<script>globalThis.executed = true</script>';
const publishedAt = '2026-10-06T12:00:00+00:00';
const serviceStep = (id, status) => ({id, title: hostile + id, status, dependsOn: [],
  check: 'Committed check', evidence: [hostile + ' evidence'], summary: 'Observation'});
const serviceView = () => ({
  plan_id: 'service-plan', metadata: {epoch: 'epoch-1', plan_id: 'service-plan', generation: 'service-generation',
    revision: 1, ownership_version: 1, dashboard_url: 'http://127.0.0.1:8790/plans/service-plan'},
  draft: {objective: hostile, acceptance_criteria: ['Public criterion'], constraints: ['Public constraint'],
    facts: ['Observed fact'], assumptions: ['Assumption'], next_check: 'Observe published changes',
    authorization: {mode: 'complete-task', interval: '', since_revision: 1, note: 'Authorized', baseline: [], claimed: null},
    steps: ['a', 'b', 'c'].map(id => ({step_id: id, title: hostile + id, dependencies: [], completion_check: 'Committed check',
      document: null, definition_version: 'v1', review_required: false, final_gate: false})),
    documents: [], workspace_refs: [], workflow: null, horizon: 10, stop_reason: null, block_reason: null},
  legacy_snapshot: {schemaVersion: 2, generation: 'service-generation', revision: 1, taskId: 'service-plan', objective: hostile,
    updatedAt: publishedAt, status: 'blocked', executionMode: 'complete-task', changeSummary: 'Committed creation', nextStepId: 'a',
    scope: {mode: 'complete-task', sinceRevision: 1, baseline: [], claimed: null},
    steps: [serviceStep('a', 'in-progress'), serviceStep('b', 'in-progress'), serviceStep('c', 'blocked')],
    history: [{revision: 1, timestamp: publishedAt, summary: 'Committed creation'}]},
  legacy_publication: null, status: 'blocked', published_at: publishedAt,
  coordination: {attempts: [], reservations: [], holds: [], reviews: [], result_versions: {}, store_hold: true,
    restore_cutoff: '2026-10-05T12:00:00+00:00', ownership_actor: 'owner', ownership_version: 1,
    store_sequence: 205, next_cursor: 'summary-cursor', total_counts: {attempts: 3, reservations: 1, holds: 1, reviews: 1, invalidations: 1, orphan_uses: 0},
    has_live_attempts: true, has_unresolved_uses: true, has_plan_holds: true}
});
const attempt = (id, stepId, state) => ({kind: 'attempt', value: {attempt_id: id, step_id: stepId, assignee: 'worker-' + id,
  state, prior_state: state === 'stale' ? 'active' : null, version: 1, definition_version: 'v1', last_activity: publishedAt,
  context: {kind: 'read-only', repository_id: null, workspace_id: null, repository_exclusive: false, external_ids: [], writes: false, checked_base: null},
  recovery_required: state === 'stale', result_version: null}});
const firstItems = [attempt('att-a', 'a', 'active'), attempt('att-b', 'b', 'active')];
const secondItems = [attempt('att-c', 'c', 'stale'),
  {kind: 'reservation', value: {use_id: 'use-1', plan_id: 'service-plan', attempt_id: 'att-a', absent_work_id: null,
    resource_ids: ['resource-1'], actor: 'worker-att-a', writer_active: true, unresolved: true, repository_exclusive: false}},
  {kind: 'hold', value: {hold_id: 'hold-1', kind: 'stale', step_id: 'c', source_id: 'att-c', reason: hostile + ' hold'}},
  {kind: 'review', value: {plan_id: 'service-plan', step_id: 'a', attempt_id: 'att-a', definition_version: 'v1', recorded_sequence: 200,
    review: {reviewer: 'reviewer', artifact: {kind: 'code', identity: 'artifact', version: 'v1', digest: null, summary: hostile},
      verdict: 'failed', findings: [hostile + ' finding'], evidence: [{summary: hostile + ' review evidence', artifact: null,
        workspace_id: null, check: 'inspect', result: 'failed', limitations: ['Limited to synthetic fixture'], blockers: []}], verification_use_id: null}}},
  {kind: 'invalidation', value: {invalidation_id: 'invalid-1', producer_step_id: 'a', result_version: 'result-1',
    affected_steps: ['c'], resolved_steps: [], recorded_sequence: 201}}];
const event = sequence => ({sequence, plan_revision: sequence === 1 ? 1 : null, plan_id: 'service-plan',
  kind: 'record_checkpoint', actor: 'orchestrator', origin_worker: 'worker-origin', relay: 'owner-relay', published_at: publishedAt,
  payload: {checkpoint: {outcome: 'passed', check: 'public check', evidence: [{summary: hostile + ' event evidence', artifact: null,
    workspace_id: null, check: 'inspection', result: 'passed', limitations: [], blockers: []}], reassessment: {summary: 'stable', facts: [],
    assumptions: [], disposition: 'unchanged', reason: 'observed', affected_steps: [], unbounded: false, proposed_draft: null},
    origin_worker: 'worker-origin', relay: 'owner-relay', artifact: null}}});

function serviceHarness(responder, {index = false, warnings = null, date = Date, plansUrl = null, setup = null} = {}) {
  const elements = new Map();
  const el = id => {
    if (elements.has(id)) return elements.get(id);
    if (id.startsWith('plan-index-') && id !== 'plan-index-link') return null;
    const element = new Element();
    elements.set(id, element);
    return element;
  };
  const body = new Element('body');
  const targetPlansUrl = plansUrl || (index ? '/api/plans' : null);
  body.dataset = targetPlansUrl ? {mode: 'service', plansUrl: targetPlansUrl} : {mode: 'service', planId: 'service-plan',
    planUrl: '/api/plans/service-plan', coordinationUrl: '/api/plans/service-plan/coordination', eventsUrl: '/api/plans/service-plan/events'};
  if (warnings !== null) body.dataset.recoveryWarningsUrl = '/api/plans/service-plan/recovery-warnings';
  const intervals = [], calls = [], errors = [];
  let active = 0, maximumActive = 0;
  const context = {
    document: {body, readyState: 'complete', getElementById: el, createElement: tag => new Element(tag),
      createElementNS: (_, tag) => new Element(tag), createTextNode: text => ({nodeType: 3, textContent: text, parent: null})},
    EventSource: class {constructor() {assert.fail('Service mode must not subscribe to legacy SSE');}},
    Date: date, URLSearchParams, encodeURIComponent, AbortController,
    fetch: async (url, options) => {
      assert.equal(options.cache, 'no-store'); assert.equal(options.credentials, 'same-origin');
      assert.ok(!options.method || options.method === 'GET');
      assert.ok(!options.headers || !options.headers.Authorization);
      calls.push(url); active++; maximumActive = Math.max(maximumActive, active);
      try {
        return await (warnings !== null && url === body.dataset.recoveryWarningsUrl
          ? warnings(url, calls.length, options) : responder(url, calls.length, options));
      } finally {active--;}
    },
    localStorage: {getItem: () => assert.fail('No persisted progress'), setItem: () => assert.fail('No persisted progress')},
    sessionStorage: {getItem: () => assert.fail('No persisted progress'), setItem: () => assert.fail('No persisted progress')},
    console: {error: (...args) => errors.push(args)},
    setInterval: (fn, delay) => {assert.equal(delay, 1000); intervals.push(fn); return intervals.length;},
    setTimeout: () => 0
  };
  if (setup) setup({el, elements, body, context});
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../assets/dashboard/app.js'), 'utf8'), context);
  const settle = () => new Promise(resolve => setImmediate(resolve));
  return {el, elements, body, calls, errors, context, settle, maximumActive: () => maximumActive,
    tick: async () => {for (const fn of intervals) await fn(); await settle();}};
}
const response = (value, status = 200, headers = null) => ({
  ok: status >= 200 && status < 300,
  status,
  headers: headers ? {get: name => headers[name.toLowerCase()] ?? null} : undefined,
  json: async () => value === null ? null : JSON.parse(JSON.stringify(value))
});

function roadmapFixture(view, readiness = true, history = {state: null, replaceState(value) {this.state = value;}}) {
  const planUrl = '/api/plans/service-plan' + (readiness ? '?readiness=1' : '');
  view.coordination.store_sequence = 1;
  view.coordination.store_hold = false;
  view.coordination.has_live_attempts = false;
  view.coordination.has_unresolved_uses = false;
  view.coordination.has_plan_holds = false;
  view.coordination.total_counts = {attempts: 0, reservations: 0, holds: 0, reviews: 0, invalidations: 0, orphan_uses: 0};
  const state = {view, confirmation: null, events: [{...event(1), kind: 'create_plan', payload: {}}]};
  let confirm = false;
  const h = serviceHarness(url => {
    if (url === planUrl) {
      const read = confirm && state.confirmation ? state.confirmation : state.view;
      confirm = false;
      return response(read);
    }
    if (url === '/api/plans/service-plan/coordination?limit=100') {
      return response({plan_id: state.view.plan_id, revision: state.view.metadata.revision,
        store_sequence: state.view.coordination.store_sequence, total_counts: state.view.coordination.total_counts,
        items: [], next_cursor: null});
    }
    assert.ok(url.startsWith('/api/plans/service-plan/events?'));
    const query = new URLSearchParams(url.split('?')[1]);
    confirm = true;
    return response({events: state.events.filter(item => item.sequence > Number(query.get('after')))});
  }, {setup: ({el, body, context}) => {
    body.dataset.planUrl = planUrl;
    context.history = history;
    body.ownerDocument = context.document;
    body.appendChild(el('roadmap-panel')).hidden = true;
    const scroll = el('roadmap-panel').appendChild(el('roadmap-scroll'));
    scroll.appendChild(el('roadmap-list'));
    scroll.appendChild(el('roadmap-completed')).appendChild(el('roadmap-completed-list'));
    body.appendChild(el('dependency-map')).open = true;
    el('dependency-map').appendChild(el('dependency-map-toggle')).hidden = true;
    el('dependency-map').appendChild(el('graph-nodes'));
    el('dependency-map').appendChild(el('map-views')).hidden = true;
    el('map-views').appendChild(el('map-full'));
    el('map-views').appendChild(el('map-executable'));
    body.appendChild(el('details-title'));
  }});
  return {h, state, planUrl};
}

function roadmapStep(id, title, status, dependsOn = []) {
  return {...serviceStep(id, status), title, dependsOn, evidence: []};
}

function roadmapScope(view, steps, roadmap, next) {
  view.legacy_snapshot.steps = steps;
  view.legacy_snapshot.nextStepId = next;
  view.draft.steps = steps.filter(step => step.status !== 'retired').map(step => ({
    step_id: step.id, title: step.title, dependencies: step.dependsOn, completion_check: step.check,
    document: null, definition_version: 'v1', review_required: false, final_gate: false
  }));
  if (roadmap !== undefined) view.draft.roadmap = roadmap;
}

const roadmapRows = (h, list = 'roadmap-list') => h.el(list).children.map(row =>
  [row.querySelector('.roadmap-stage-title').textContent, row.querySelector('.badge').textContent]);

async function testDenseProvisionalDependencies() {
  const plan = serviceView();
  const sources = Array.from({length: 10}, (_, i) => roadmapStep('s' + i, 'Source ' + i, 'pending'));
  const targets = Array.from({length: 25}, (_, i) => roadmapStep('t' + i, 'Target ' + i,
    i === 0 ? 'in-progress' : 'pending', sources.map(step => step.id)));
  roadmapScope(plan, [...sources, ...targets], [
    {stage_id: 'later', title: 'Provisional', dependencies: ['s0'], condition: 'After review'}
  ], 's0');
  const {h} = roadmapFixture(plan);
  h.el('graph-container').clientWidth = 320;
  await h.settle();
  const svg = h.el('graph-svg');
  const source = h.el('graph-nodes').children.find(node => node.querySelector('.node-id').textContent === 's0');
  source.listeners.click();
  const highlights = svg.querySelectorAll('.edge-path--highlighted');
  assert.equal(highlights.length, 3);
  assert.ok(highlights.some(path => path.classList.contains('edge-path--provisional')));
  assert.ok(highlights.some(path => path.classList.contains('edge-path--active')));
  const arrows = svg.querySelectorAll('.edge-arrow-compound--highlighted');
  assert.deepEqual(arrows.map(path => path.getAttribute('d').split('M').length - 1), [24, 1, 1]);
  assert.ok(arrows[2].classList.contains('edge-arrow-compound--provisional'));
  h.el('map-executable').checked = true;
  h.el('map-full').checked = false;
  h.el('map-executable').listeners.change();
  assert.equal(svg.querySelectorAll('.edge-path').length, 250);
  assert.equal(svg.querySelectorAll('.edge-arrow-compound').length, 0);
}

async function testFullDependencyMap() {
  const plan = serviceView();
  const create = roadmapStep('create', 'Create workspace', 'pending');
  const setup = roadmapStep('setup', 'Confirm setup', 'pending', ['create']);
  const outline = [
    {stage_id: 'inputs', title: 'Check inputs', dependencies: ['setup'], condition: 'A sample is available.'},
    {stage_id: 'requirements', title: 'Verify requirements', dependencies: ['setup'], condition: 'We have a spec.'},
    {stage_id: 'prototype', title: 'Build prototype', dependencies: ['inputs', 'requirements'], condition: 'Both checks passed.'}
  ];
  roadmapScope(plan, [create, setup], outline, 'setup');
  plan.ready_step_ids = ['create'];
  const {h, state} = roadmapFixture(plan);
  h.el('graph-container').clientWidth = 286; // 320px screen, less page padding and panel borders.
  await h.settle();
  const nodes = () => h.el('graph-nodes').children;
  const node = id => nodes().find(el => el.querySelector('.node-id').textContent === id);
  const edges = () => h.el('graph-svg').querySelectorAll('.edge-path');
  const provisionalEdges = () => edges().filter(edge => edge.classList.contains('edge-path--provisional'));
  const details = h.el('details-container');
  const full = h.el('map-full'), executable = h.el('map-executable');
  const choose = radio => {
    full.checked = radio === full;
    executable.checked = radio === executable;
    radio.listeners.change();
  };
  assert.equal(h.el('dependency-map').open, true);
  assert.equal(h.el('map-views').hidden, false);
  assert.equal(full.checked, true);
  assert.equal(h.el('map-full-count').textContent, '5');
  assert.equal(h.el('map-executable-count').textContent, '2');
  assert.equal(nodes().length, 5);
  assert.equal(edges().length, 5);
  assert.equal(h.el('graph-viewport').style.width, '286px', 'Both branches fit on a phone');
  const targets = edges().map(edge => edge.getAttribute('d').split(' ').slice(-2).join(' '));
  assert.equal(new Set(targets).size, 5, 'Joining arrowheads are distinct');
  assert.equal(provisionalEdges().length, 4);
  assert.ok(provisionalEdges().every(edge => edge.getAttribute('marker-end') === 'url(#arrow-provisional)'));
  assert.equal(node('create').getAttribute('aria-current'), 'step', 'Prefer readiness over a legacy hint');
  assert.equal(node('create').querySelector('.node-current-badge').hidden, false);
  assert.equal(node('setup').getAttribute('aria-current'), 'false');
  const source = node('create');
  const join = node('prototype');
  assert.ok(join.classList.contains('step-node--provisional'));
  assert.match(join.getAttribute('aria-label'), /Provisional/);
  join.listeners.keydown({key: 'Enter', preventDefault() {}});
  assert.equal(join.getAttribute('aria-pressed'), 'true');
  assert.equal(source.getAttribute('aria-current'), 'step', 'Selection does not move current work');
  assert.match(details.textContent, /Build prototype/);
  assert.match(details.textContent, /Both checks passed/);
  assert.doesNotMatch(details.textContent, /Verification Check|Awaiting step verification/);
  const deps = details.querySelectorAll('.dep-tag');
  assert.deepEqual(deps.map(dep => dep.querySelector('.dep-tag-title').textContent),
    ['Check inputs', 'Verify requirements']);
  deps[0].listeners.click();
  assert.equal(h.context.document.activeElement, node('inputs'));
  assert.match(details.textContent, /A sample is available/);
  const calls = h.calls.length;
  choose(executable);
  assert.deepEqual(nodes().map(el => el.querySelector('.node-id').textContent), ['create', 'setup']);
  assert.equal(edges().length, 1);
  assert.equal(source, node('create'));
  assert.equal(source.getAttribute('aria-pressed'), 'true');
  assert.match(details.textContent, /Create workspace/);
  assert.equal(h.calls.length, calls, 'View changes stay local');

  // A new publication and a reload preserve the filter, without persisting plan contents.
  state.view.coordination.store_sequence++;
  await h.tick();
  assert.equal(nodes().length, 2);
  assert.equal(executable.checked, true);
  assert.equal(h.el('map-provisional-key').hidden, true);
  const reload = roadmapFixture(structuredClone(state.view), true, h.context.history).h;
  await reload.settle();
  assert.equal(reload.el('map-executable').checked, true);
  assert.equal(reload.el('graph-nodes').children.length, 2);
  choose(full);
  const inputs = node('inputs');
  inputs.listeners.keydown({key: ' ', preventDefault() {}});
  const oldEdges = edges();
  const promoted = roadmapStep('inputs', 'Check inputs', 'pending', ['setup']);
  promoted.check = 'Inspect the sample file.';
  roadmapScope(state.view, [create, setup, promoted], outline.slice(1), 'setup');
  state.view.metadata.revision = state.view.legacy_snapshot.revision = 2;
  state.view.coordination.store_sequence++;
  await h.tick();
  assert.equal(inputs, node('inputs'), 'Promotion keeps the selected node');
  assert.equal(inputs.getAttribute('aria-pressed'), 'true');
  assert.ok(inputs.classList.contains('step-node--pending'));
  assert.match(details.textContent, /Inspect the sample file/);
  assert.doesNotMatch(details.textContent, /A sample is available/);
  assert.equal(nodes().length, 5);
  assert.equal(edges().length, 5);
  assert.ok(edges().every((edge, i) => edge === oldEdges[i]), 'Same connections keep their paths');
  assert.equal(provisionalEdges().length, 3);
  assert.equal(h.el('map-executable-count').textContent, '3');
  assert.equal(h.el('roadmap-count').textContent, '5 stages · 2 provisional');
  assert.deepEqual(h.errors, []);
}

async function testLongDependencyMap() {
  // A direct prerequisite across intervening stages needs its own visible path.
  const create = roadmapStep('create', 'Create workspace', 'pending');
  const setup = roadmapStep('setup', 'Confirm setup', 'pending', ['create']);
  const chain = Array.from({length: 11}, (_, i) => ({
    stage_id: 'stage-' + i, title: 'Future step ' + i, condition: 'Review complete',
    dependencies: i === 0 ? ['setup'] : ['stage-' + (i - 1)]
  }));
  chain[3].dependencies.push('setup');
  const large = serviceView();
  roadmapScope(large, [create, setup], chain, 'create');
  large.ready_step_ids = ['create'];
  const {h} = roadmapFixture(large);
  h.el('graph-container').clientWidth = 286;
  await h.settle();
  const links = h.el('graph-svg').querySelectorAll('.edge-path');
  assert.equal(h.el('graph-nodes').children.length, 13);
  assert.equal(links.length, 13);
  assert.equal(new Set(links.map(link => link.getAttribute('d').split(' ').slice(-2).join(' '))).size, 13);
  assert.deepEqual(h.errors, []);

  const future = (stage_id, ...dependencies) => ({
    stage_id, title: 'Stage ' + stage_id, dependencies, condition: 'Ready for review.'
  });
  async function paths(width, roots, stages) {
    const view = serviceView();
    roadmapScope(view, roots.map(id => roadmapStep(id, id, 'pending')), stages, roots[0]);
    view.ready_step_ids = roots;
    const {h} = roadmapFixture(view);
    h.el('graph-container').clientWidth = width;
    await h.settle();
    assert.deepEqual(h.errors, []);
    return h.el('graph-svg').querySelectorAll('.edge-path').map(el => el.getAttribute('d'));
  }

  const bypasses = lines => lines.filter(d => !d.includes(' C ')).map(d => {
    const [x, y, leave, track, arrival] = d.match(/-?[\d.]+/g).map(Number);
    return {departure: (d.includes(' h ') ? x : y) + leave, track, arrival};
  });

  // Trace independent branches through both turns and along the margin.
  for (const width of [900, 286]) {
    const parallel = await paths(width, ['a', 'b', 'c'], [
      future('d', 'c'), future('x', 'a', 'd'), future('y', 'b', 'd')
    ]);
    const long = bypasses(parallel);
    assert.equal(long.length, 2);
    for (const part of ['departure', 'track', 'arrival']) {
      assert.ok(Math.abs(long[0][part] - long[1][part]) >= 2,
        `Independent paths overlap at ${part} at ${width}px`);
    }
  }

  // Three long prerequisites and an adjacent one all terminate on the same card.
  const fanIn = await paths(286, ['a'], [
    future('b', 'a'), future('c', 'b'), future('d', 'c'), future('e', 'a', 'b', 'c', 'd')
  ]);
  assert.equal(fanIn.length, 7);
  const heads = fanIn.slice(-4).map(d => Number(d.split(' ').at(-2))).sort((a, b) => a - b);
  for (let i = 1; i < heads.length; i++) {
    assert.ok(heads[i] - heads[i - 1] >= 12, `Overlapping 12px arrow markers at ${heads}`);
  }

  // At the busiest layer all ten long prerequisites run beside one another.
  // A second root leaves only the minimum margin on a phone.
  const sequence = Array.from({length: 12}, (_, i) => future('s' + (i + 1), 's' + i));
  for (let i = 0; i < 10; i++) sequence[10 + i % 2].dependencies.push('s' + i);
  const dense = await paths(286, ['s0', 'secondary'], sequence);
  const roots = Array.from({length: 10}, (_, i) => 's' + i);
  const wide = await paths(900, roots, [
    future('mid', 's0'), future('x', 'mid', ...roots.slice(0, 5)), future('y', 'mid', ...roots.slice(5))
  ]);
  const tracks = lines => bypasses(lines).map(edge => edge.track);
  for (const lines of [dense, wide]) {
    const crowded = tracks(lines).sort((a, b) => a - b);
    assert.equal(crowded.length, 10);
    assert.ok(crowded[0] >= 1, 'Keep outermost stroke inside the viewport');
    for (let i = 1; i < crowded.length; i++) {
      assert.ok(crowded[i] - crowded[i - 1] >= 2, `Overlapping 2px strokes at ${crowded}`);
    }
  }

  // Reuse the same margin space for successive, non-overlapping dependencies.
  const sparse = await paths(286, ['a', 'secondary'], [
    future('b', 'a'), future('c', 'a', 'b'), future('d', 'c'), future('e', 'd', 'c')
  ]);
  assert.equal(tracks(sparse).length, 2);
  assert.equal(new Set(tracks(sparse)).size, 1);
}

async function testRoadmapRevision() {
  const initial = serviceView();
  initial.status = initial.legacy_snapshot.status = 'running';
  const inspect = roadmapStep('inspect', 'Inspect input data', 'pending');
  const build = roadmapStep('build', 'Build the prototype', 'pending', ['inspect']);
  const outline = [
    {stage_id: 'validate', title: 'Validate the prototype', dependencies: ['build'], condition: 'The prototype can run against the input.'},
    {stage_id: 'review', title: 'Obtain independent review', dependencies: ['validate'], condition: 'Validation evidence is available.'}
  ];
  roadmapScope(initial, [inspect, build], outline, 'build');
  initial.ready_step_ids = ['inspect'];
  const {h, state, planUrl} = roadmapFixture(initial);
  await h.settle();
  const firstRows = [
    [inspect.title, 'Ready'], [build.title, 'Waiting'], [outline[0].title, 'Provisional'], [outline[1].title, 'Provisional']
  ];
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.equal(h.el('roadmap-panel').hidden, false);
  assert.equal(h.el('roadmap-count').textContent, '4 stages · 2 provisional');
  assert.equal(h.el('roadmap-change').hidden, true);
  assert.equal(h.el('roadmap-completed').hidden, true);
  assert.deepEqual(roadmapRows(h), firstRows);
  const list = h.el('roadmap-list');
  assert.equal(list.children[1].querySelector('dd').textContent, inspect.title);
  assert.deepEqual(list.children[2].querySelectorAll('dd').map(dd => dd.textContent), [build.title, outline[0].condition]);
  assert.deepEqual(list.children[3].querySelectorAll('dd').map(dd => dd.textContent), [outline[0].title, outline[1].condition]);
  assert.equal(list.querySelectorAll('button').length, 2);
  assert.equal(h.el('graph-nodes').children.length, 4);
  assert.equal(h.el('next-step-meta').hidden, true);
  assert.equal(h.el('graph-nodes').querySelector('.node-next-badge'), null);
  assert.equal(h.el('dependency-map-toggle').hidden, false);
  assert.equal(h.el('dependency-map').open, true);
  assert.deepEqual(h.calls, [planUrl, '/api/plans/service-plan/coordination?limit=100',
    '/api/plans/service-plan/events?after=0&limit=100', planUrl]);

  const revised = JSON.parse(JSON.stringify(initial));
  const reason = 'Inspection found a missing calibration file.';
  const recovery = roadmapStep('recover', 'Recover the calibration file', 'in-progress', ['inspect']);
  revised.metadata.revision = revised.legacy_snapshot.revision = revised.coordination.store_sequence = 2;
  revised.legacy_snapshot.changeSummary = reason;
  revised.legacy_snapshot.history.push({revision: 2, timestamp: publishedAt, summary: reason, recoveryNote: 'Obtain the source file.'});
  revised.ready_step_ids = [];
  roadmapScope(revised, [
    {...build, status: 'blocked', dependsOn: ['recover']},
    {...inspect, status: 'complete', evidence: ['Recorded input inventory']},
    recovery,
    {...roadmapStep('obsolete', 'Obsolete approach', 'retired'), retiredReason: 'Superseded'}
  ], outline, 'build');
  state.view = revised;
  state.events.push({...event(2), plan_revision: 2, kind: 'resolve_reassessment', payload: {decision: 'apply', reason}});
  state.confirmation = initial;
  const initialRow = list.children[0];
  h.el('dependency-map').open = true;
  await h.tick();
  assert.equal(list.children[0], initialRow, 'An unconfirmed revision must not replace the displayed roadmap');
  assert.deepEqual(roadmapRows(h), firstRows);
  state.confirmation = null;
  await h.tick();
  assert.deepEqual(roadmapRows(h), [[recovery.title, 'In progress'], [build.title, 'Blocked'],
    [outline[0].title, 'Provisional'], [outline[1].title, 'Provisional']]);
  assert.equal(list.children[0].querySelector('dd').textContent, inspect.title);
  assert.equal(list.children[1].querySelector('dd').textContent, recovery.title);
  assert.deepEqual(roadmapRows(h, 'roadmap-completed-list'), [[inspect.title, 'Complete']]);
  assert.equal(h.el('roadmap-count').textContent, '5 stages · 2 provisional');
  assert.equal(h.el('roadmap-change').hidden, false);
  assert.equal(h.el('roadmap-change-revision').textContent, 'Latest plan change · Rev #2');
  assert.equal(h.el('roadmap-change-reason').textContent, reason);
  assert.equal(h.el('graph-nodes').children.length, 5);
  assert.equal(h.el('map-full-count').textContent, '5');
  assert.equal(h.el('map-executable-count').textContent, '3');
  assert.equal(h.el('graph-nodes').querySelector('.step-node--in-progress').getAttribute('aria-current'), 'step');
  assert.equal(h.el('graph-nodes').querySelector('.step-node--blocked').getAttribute('aria-current'), 'false');
  assert.equal(h.el('retired-count').textContent, '1');
  assert.equal(h.el('dependency-map').open, true, 'A revision preserves the user’s open dependency map');
  assert.match(h.el('history-list').children[0].textContent, /missing calibration file.*Obtain the source file/);
  assert.match(h.el('history-list').children[1].textContent, /Committed creation/);
  assert.match(h.el('service-events').children[1].textContent, /resolve_reassessment/);
  h.el('roadmap-completed-list').querySelector('button').listeners.click();
  assert.match(h.el('details-container').textContent, /Recorded input inventory/);
  assert.equal(h.context.document.activeElement, h.el('details-title'));

  await h.tick();
  const focused = list.children[0].querySelector('button');
  focused.focus();
  revised.ready_step_ids = ['build'];
  revised.legacy_snapshot.steps[0].status = 'pending';
  revised.coordination.store_sequence = 3;
  await h.tick();
  assert.equal(roadmapRows(h)[1][1], 'Ready');
  assert.equal(revised.metadata.revision, 2);
  const versionWithReadiness = list.children[0];
  assert.equal(h.context.document.activeElement, versionWithReadiness.querySelector('button'));
  await h.tick();
  assert.equal(list.children[0], versionWithReadiness, 'An unchanged poll keeps roadmap nodes attached');

  revised.metadata.revision = revised.legacy_snapshot.revision = revised.coordination.store_sequence = 4;
  roadmapScope(revised, [...revised.legacy_snapshot.steps,
    roadmapStep('validate', outline[0].title, 'pending', ['build'])], [], 'validate');
  await h.tick();
  assert.deepEqual(roadmapRows(h), [[recovery.title, 'In progress'], [build.title, 'Ready'],
    [outline[0].title, 'Waiting']]);
  assert.equal(list.children[2].querySelector('dd').textContent, build.title);
  assert.equal(h.el('roadmap-count').textContent, '4 stages');
  assert.equal(h.el('graph-nodes').children.length, 4);
  assert.equal(h.el('map-full-count').textContent, '4');
  assert.equal(h.el('map-executable-count').textContent, '4');
  assert.equal(h.el('map-provisional-key').hidden, true);
  assert.equal(h.el('graph-svg').querySelectorAll('.edge-path--provisional').length, 0);
  assert.deepEqual(h.errors, []);
}

async function testRoadmapHostileAndLegacy() {
  const view = serviceView();
  const completed = Array.from({length: 10}, (_, i) => roadmapStep('past-' + i, 'Completed work ' + i, 'complete'));
  const current = roadmapStep('current', hostile, 'pending', [completed.at(-1).id]);
  const {h, state} = roadmapFixture(view, false);
  await h.settle();
  assert.equal(h.el('roadmap-panel').hidden, true);
  assert.equal(h.el('dependency-map-toggle').hidden, true);
  assert.equal(h.el('dependency-map').open, true);
  assert.equal(h.el('graph-nodes').children.length, 3);
  assert.equal(h.el('graph-nodes').querySelector('.node-next-badge'), null);

  const longTitle = '<img onerror="globalThis.executed=true">' + 'X'.repeat(9950);
  roadmapScope(state.view, [...completed, current], [
    {stage_id: 'follow-up', title: longTitle, dependencies: ['current'], condition: hostile},
    {stage_id: 'review', title: 'Review changes', dependencies: ['follow-up'], condition: 'Evidence is available.'}
  ], 'current');
  await h.tick();
  const list = h.el('roadmap-list');
  assert.deepEqual(roadmapRows(h), [[hostile, 'Waiting'], [longTitle, 'Provisional'], ['Review changes', 'Provisional']]);
  assert.equal(h.el('roadmap-completed-list').children.length, 10);
  assert.deepEqual(list.children[1].querySelectorAll('dd').map(dd => dd.textContent), [hostile, hostile]);
  assert.equal(list.children[2].querySelector('dd').textContent, 'follow-up');
  assert.equal(list.querySelectorAll('img').length, 0);
  assert.equal(list.querySelectorAll('script').length, 0);
  const provisional = h.el('graph-nodes').querySelector('.step-node--provisional');
  provisional.listeners.click();
  assert.ok(h.el('details-container').textContent.includes(hostile));
  assert.equal(h.el('details-container').querySelectorAll('script').length, 0);
  assert.equal(provisional.querySelectorAll('img').length, 0);
  assert.equal(h.context.executed, undefined);
  assert.deepEqual(h.errors, []);
}

async function testService() {
  let view = serviceView(), eventCount = 205, writeDuringRead = false;
  let failNext = false, conflictNext = false, pendingResolve = null, deferNext = false;
  const h = serviceHarness(async url => {
    if (failNext) {failNext = false; throw new Error('synthetic disconnect');}
    if (deferNext) {deferNext = false; await new Promise(resolve => {pendingResolve = resolve;});}
    if (url === '/api/plans/service-plan') return response(view);
    if (url.startsWith('/api/plans/service-plan/coordination')) {
      const query = new URLSearchParams(url.split('?')[1]);
      assert.equal(query.get('limit'), '100');
      const after = query.get('after');
      if (!after && writeDuringRead) view.coordination.store_sequence++;
      if (after === 'page-2' && conflictNext) {
        conflictNext = false;
        view = JSON.parse(JSON.stringify(view));
        view.metadata.revision = view.legacy_snapshot.revision = 2;
        view.legacy_snapshot.history.push({revision: 2, timestamp: publishedAt, summary: 'Revision after conflict'});
        view.legacy_snapshot.changeSummary = 'Revision after conflict';
        return response({error: {code: 'conflict', message: 'Restart cursor'}}, 409);
      }
      assert.ok(after === null || after === 'page-2'); // Summary cursor must not hide invalidations.
      return response({plan_id: view.plan_id, revision: view.metadata.revision, store_sequence: view.coordination.store_sequence,
        total_counts: view.coordination.total_counts, items: after ? secondItems : firstItems, next_cursor: after ? null : 'page-2'});
    }
    if (url.startsWith('/api/plans/service-plan/events')) {
      const query = new URLSearchParams(url.split('?')[1]);
      assert.equal(query.get('limit'), '100');
      const after = Number(query.get('after'));
      return response({events: Array.from({length: Math.min(100, Math.max(0, eventCount - after))}, (_, i) => event(after + i + 1))});
    }
    assert.fail('Unexpected public endpoint ' + url);
  });
  await h.settle();
  assert.equal(h.el('conn-label').textContent, 'Connected', 'Service mode must poll public committed projections');
  assert.equal(h.el('goal-heading').textContent, hostile);
  assert.equal(h.el('goal-heading').children.length, 0);
  assert.equal(h.el('graph-nodes').querySelectorAll('.step-node--in-progress').length, 2);
  assert.match(h.el('details-container').textContent, /<script>.* evidence/);
  assert.equal(h.el('details-container').querySelectorAll('script').length, 0);
  assert.equal(h.el('coordination-list').children.length, 7);
  assert.match(h.el('coordination-list').textContent, /att-a/);
  assert.match(h.el('coordination-list').textContent, /att-b/);
  assert.match(h.el('coordination-list').textContent, /stale/);
  assert.match(h.el('coordination-list').textContent, /<script>.* finding/);
  assert.match(h.el('coordination-list').textContent, /invalid-1/);
  assert.equal(h.el('coordination-list').querySelectorAll('script').length, 0);
  assert.equal(h.el('service-events').children.length, 205);
  assert.match(h.el('service-events').textContent, /worker-origin/);
  assert.match(h.el('service-events').textContent, /owner-relay/);
  assert.match(h.el('service-events').textContent, /<script>.* event evidence/);
  assert.match(h.el('published-state').textContent, /2026-10-06T12:00:00\+00:00/);
  assert.match(h.el('recovery-state').textContent, /store hold/i);
  assert.match(h.el('recovery-state').textContent, /2026-10-05/);
  assert.ok(h.calls.includes('/api/plans/service-plan/events?after=100&limit=100'));
  assert.ok(h.calls.includes('/api/plans/service-plan/events?after=200&limit=100'));
  assert.equal(h.context.executed, undefined);
  assert.equal(h.maximumActive(), 1);

  // Same semantic revision may acquire new committed coordination; do not apply legacy byte-conflict rules.
  eventCount = 206;
  view.coordination.store_sequence = 206;
  await h.tick();
  assert.ok(h.calls.includes('/api/plans/service-plan/events?after=205&limit=100'));
  assert.equal(h.el('service-events').children.length, 206);
  assert.equal(h.el('reconnect-banner').hidden, true);

  // While a fetch is pending, repeated timer ticks cannot start another polling cycle.
  deferNext = true;
  const pendingTick = h.tick();
  await h.settle();
  const pendingCalls = h.calls.length;
  await h.tick();
  assert.equal(h.calls.length, pendingCalls);
  pendingResolve(); await pendingTick;
  assert.equal(h.maximumActive(), 1);

  // A disconnect retains the last complete view and cached immutable events; recovery resumes incrementally.
  failNext = true;
  await h.tick();
  assert.equal(h.el('conn-label').textContent, 'Offline');
  assert.equal(h.el('reconnect-banner').hidden, false);
  assert.equal(h.el('service-events').children.length, 206);
  const reconnectStart = h.calls.length;
  await h.tick();
  assert.ok(h.calls.slice(reconnectStart).includes('/api/plans/service-plan/events?after=206&limit=100'));
  assert.ok(!h.calls.slice(reconnectStart).includes('/api/plans/service-plan/events?after=0&limit=100'));
  assert.equal(h.el('reconnect-banner').hidden, true);
  assert.equal(h.el('service-events').children.length, 206);

  // Cursor revision conflicts restart read_plan and coordination, without mixing partial snapshots.
  conflictNext = true;
  const conflictStart = h.calls.length;
  await h.tick();
  assert.ok(h.calls.slice(conflictStart).filter(url => url === '/api/plans/service-plan').length >= 2);
  assert.match(h.el('rev-val').textContent, /Rev #2/);
  assert.equal(h.el('coordination-list').children.length, 7);
  assert.equal(h.el('service-events').children.length, 206);
  assert.equal(h.el('reconnect-banner').hidden, true);

  // Unrelated writes can move the store sequence on both attempts, even with all HTTP 200s.
  const confirmedEvent = h.el('service-events').firstChild;
  assert.ok(confirmedEvent);
  writeDuringRead = true;
  const busyStart = h.calls.length;
  await h.tick();
  assert.equal(h.calls.slice(busyStart).filter(url => url === '/api/plans/service-plan').length, 2);
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.equal(h.el('reconnect-banner').hidden, false);
  assert.match(h.el('reconnect-text').textContent, /refreshing/i);
  assert.equal(h.el('published-state').dataset.storeSequence, '206', 'Keep the last confirmed view');

  assert.strictEqual(h.el('service-events').firstChild, confirmedEvent);
  writeDuringRead = false;
  const quietStart = h.calls.length;
  await h.tick();
  assert.ok(h.calls.slice(quietStart).includes('/api/plans/service-plan/events?after=206&limit=100'));
  assert.ok(!h.calls.slice(quietStart).includes('/api/plans/service-plan/events?after=0&limit=100'));
  assert.equal(h.el('published-state').dataset.storeSequence, '208');
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.equal(h.el('reconnect-banner').hidden, true);
  assert.deepEqual(h.errors, []);
  console.log('Service dashboard safe DOM, two active attempts, all pages, one in-flight, and reconnect/conflict regressions passed');
}

async function testServiceIndex() {
  const first = serviceView(), second = serviceView();
  second.plan_id = second.metadata.plan_id = second.legacy_snapshot.taskId = 'second-plan';
  second.draft.workflow = {name: hostile + ' workflow'};
  const h = serviceHarness(url => {
    assert.equal(url, '/api/plans'); return response({plans: [first, second]});
  }, {index: true});
  await h.settle();
  assert.equal(h.el('plan-list').children.length, 2);
  assert.equal(h.el('plan-list').querySelectorAll('a')[0].getAttribute('href'), '/plans/service-plan');
  assert.equal(h.el('plan-list').querySelectorAll('a')[1].getAttribute('href'), '/plans/second-plan');
  assert.equal(h.el('plan-list').querySelectorAll('.workflow-info').length, 1);
  assert.match(h.el('plan-list').textContent, /Rev #1/);
  assert.match(h.el('plan-list').textContent, /2026-10-06/);
  assert.equal(h.el('plan-list').querySelectorAll('script').length, 0);
  assert.equal(h.context.executed, undefined);
  assert.deepEqual(h.errors, []);
  console.log('Service multi-plan index safe text and optional workflow regressions passed');
}

function detailsFixture(options = {}) {
  const state = {view: serviceView(), items: JSON.parse(JSON.stringify([...firstItems, ...secondItems])), eventCount: 205, event1: event(1)};
  state.view.coordination.next_cursor = null;
  const h = serviceHarness(url => {
    if (url === '/api/plans/service-plan') return response(state.view);
    const query = new URLSearchParams(url.split('?')[1]);
    assert.equal(query.get('limit'), '100');
    if (url.startsWith('/api/plans/service-plan/coordination')) {
      assert.equal(query.get('after'), null);
      return response({plan_id: state.view.plan_id, revision: state.view.metadata.revision,
        store_sequence: state.view.coordination.store_sequence, total_counts: state.view.coordination.total_counts,
        items: state.items, next_cursor: null});
    }
    if (url.startsWith('/api/plans/service-plan/events')) {
      const after = Number(query.get('after'));
      return response({events: Array.from({length: Math.min(100, Math.max(0, state.eventCount - after))},
        (_, i) => after + i + 1 === 1 ? state.event1 : event(after + i + 1))});
    }
    assert.fail('Unexpected public endpoint ' + url);
  }, options);
  return {h, state};
}

function coordinationDetails(h, kind, matches) {
  const details = h.el('coordination-list').children.find(node =>
    node.classList.contains('coordination-item--' + kind) && matches(JSON.parse(node.querySelector('pre').textContent)));
  assert.ok(details, 'Missing coordination record of kind ' + kind);
  return details;
}

function eventDetails(h, sequence) {
  const details = h.el('service-events').querySelectorAll('details').find(node =>
    node.querySelector('summary').textContent.startsWith(`#${sequence} `));
  assert.ok(details, 'Missing event ' + sequence);
  return details;
}

async function testExpandedDetailsUnchanged() {
  const {h} = detailsFixture();
  await h.settle();
  const attemptDetails = coordinationDetails(h, 'attempt', value => value.attempt_id === 'att-a');
  const reviewDetails = coordinationDetails(h, 'review', value => value.recorded_sequence === 200);
  const payloadDetails = eventDetails(h, 1);
  attemptDetails.open = reviewDetails.open = payloadDetails.open = true;
  await h.tick();
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.equal(h.el('published-state').dataset.revision, '1');
  assert.equal(h.el('published-state').dataset.storeSequence, '205');
  assert.deepEqual({
    attempt: coordinationDetails(h, 'attempt', value => value.attempt_id === 'att-a').open,
    review: coordinationDetails(h, 'review', value => value.recorded_sequence === 200).open,
    event: eventDetails(h, 1).open
  }, {attempt: true, review: true, event: true}, 'Unchanged successful polls must preserve opened evidence and findings');
  assert.equal(coordinationDetails(h, 'attempt', value => value.attempt_id === 'att-a'), attemptDetails);
  assert.equal(coordinationDetails(h, 'review', value => value.recorded_sequence === 200), reviewDetails);
  assert.equal(eventDetails(h, 1), payloadDetails);
  assert.equal(coordinationDetails(h, 'attempt', value => value.attempt_id === 'att-b').open, false);
  assert.equal(eventDetails(h, 2).open, false);
  assert.deepEqual(h.errors, []);
  console.log('Opened coordination findings and event evidence survive unchanged successful polls; closed records remain closed');
}

async function testExpandedDetailsUnrelatedAddition() {
  const {h, state} = detailsFixture();
  await h.settle();
  const records = [
    ['attempt', value => value.attempt_id === 'att-a'],
    ['reservation', value => value.use_id === 'use-1'],
    ['hold', value => value.hold_id === 'hold-1'],
    ['review', value => value.recorded_sequence === 200],
    ['invalidation', value => value.invalidation_id === 'invalid-1']
  ];
  const opened = records.map(([kind, matches]) => coordinationDetails(h, kind, matches));
  for (const details of opened) details.open = true;
  const payloadDetails = eventDetails(h, 1);
  payloadDetails.open = true;
  const newReview = JSON.parse(JSON.stringify(state.items.find(item => item.kind === 'review')));
  newReview.value.recorded_sequence = 202;
  state.items = [
    {kind: 'hold', value: {hold_id: 'att-a', kind: 'reassessment', step_id: 'b', source_id: 'source-2', reason: 'Unrelated hold'}},
    newReview, attempt('att-new', 'b', 'released'), ...state.items.reverse()
  ];
  Object.assign(state.view.coordination.total_counts, {attempts: 4, holds: 2, reviews: 2});
  state.view.coordination.store_sequence = state.eventCount = 206;
  await h.tick();
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.equal(h.el('published-state').dataset.revision, '1');
  assert.equal(h.el('published-state').dataset.storeSequence, '206');
  assert.deepEqual({
    coordination: records.map(([kind, matches]) => coordinationDetails(h, kind, matches).open),
    event: eventDetails(h, 1).open
  }, {coordination: [true, true, true, true, true], event: true},
  'Unrelated committed additions and record reordering must preserve expansions by durable identity');
  records.forEach(([kind, matches], i) => assert.equal(coordinationDetails(h, kind, matches), opened[i]));
  assert.equal(eventDetails(h, 1), payloadDetails);
  assert.equal(coordinationDetails(h, 'attempt', value => value.attempt_id === 'att-b').open, false);
  assert.equal(coordinationDetails(h, 'attempt', value => value.attempt_id === 'att-new').open, false);
  assert.equal(coordinationDetails(h, 'hold', value => value.hold_id === 'att-a').open, false, 'Different kinds cannot share expansion state');
  assert.equal(coordinationDetails(h, 'review', value => value.recorded_sequence === 202).open, false, 'New review of the same attempt starts closed');
  assert.equal(eventDetails(h, 2).open, false);
  assert.equal(eventDetails(h, 206).open, false, 'New event starts closed');

  // Current user choices, including closing old records, survive subsequent polls.
  opened[0].open = opened[3].open = payloadDetails.open = false;
  coordinationDetails(h, 'attempt', value => value.attempt_id === 'att-b').open = eventDetails(h, 2).open = true;
  await h.tick();
  assert.equal(coordinationDetails(h, 'attempt', value => value.attempt_id === 'att-a').open, false);
  assert.equal(coordinationDetails(h, 'review', value => value.recorded_sequence === 200).open, false);
  assert.equal(eventDetails(h, 1).open, false);
  assert.equal(coordinationDetails(h, 'attempt', value => value.attempt_id === 'att-b').open, true);
  assert.equal(eventDetails(h, 2).open, true);

  // A restored epoch can reuse public record IDs without inheriting the previous publication's UI state.
  state.view.metadata.epoch = 'epoch-2';
  await h.tick();
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.ok(h.el('coordination-list').querySelectorAll('details').every(details => !details.open));
  assert.ok(h.el('service-events').querySelectorAll('details').every(details => !details.open));
  assert.deepEqual(h.errors, []);
  console.log('Durable record identity preserves expansions through unrelated additions and reordering; closed/new/reused-epoch records remain closed');
}

class StableClock extends Date {
  constructor(...args) {super(...(args.length ? args : [publishedAt]));}
  static now() {return Date.parse(publishedAt);}
}

function snapshotTree(node) {
  assert.ok(node, 'Expected a rendered node');
  return {node, text: node.textContent, children: (node.childNodes || []).map(snapshotTree)};
}

function assertSameTree(actual, saved, label) {
  assert.equal(actual, saved.node, label + ' identity');
  assert.equal(actual.textContent, saved.text, label + ' content');
  const children = actual.childNodes || [];
  assert.equal(children.length, saved.children.length, label + ' descendants');
  saved.children.forEach((child, i) => assertSameTree(children[i], child, label));
}

async function testStablePublication() {
  const {h, state} = detailsFixture({date: StableClock});
  await h.settle();
  const a = coordinationDetails(h, 'attempt', value => value.attempt_id === 'att-a');
  const review = coordinationDetails(h, 'review', value => value.recorded_sequence === 200);
  const firstEvent = eventDetails(h, 1);
  a.open = review.open = firstEvent.open = true;
  const ids = ['graph-nodes', 'details-container', 'history-list', 'goal-heading', 'published-state'];
  const planTrees = ids.map(id => snapshotTree(h.el(id)));
  const records = h.el('coordination-list').children.map(snapshotTree);
  const eventOne = snapshotTree(firstEvent), eventTwo = snapshotTree(eventDetails(h, 2));
  for (const id of ['goal-heading', 'published-state']) assert.equal(h.el(id).firstChild.nodeType, 3);
  const unchanged = (siblings = records) => {
    ids.forEach((id, i) => assertSameTree(h.el(id), planTrees[i], id));
    for (const saved of siblings) {
      assert.ok(h.el('coordination-list').children.includes(saved.node), 'Retained record is attached');
      assertSameTree(saved.node, saved, 'Unchanged coordination');
    }
    assertSameTree(eventDetails(h, 1), eventOne, 'Event 1');
    assertSameTree(eventDetails(h, 2), eventTwo, 'Event 2');
    assert.equal(a.open, true); assert.equal(review.open, true); assert.equal(firstEvent.open, true);
  };
  const poll = async () => {
    const start = h.calls.length;
    await h.tick();
    assert.equal(h.el('conn-label').textContent, 'Connected');
    assert.equal(h.el('reconnect-banner').hidden, true);
    const calls = h.calls.slice(start);
    assert.equal(calls[calls.length - 1], '/api/plans/service-plan', 'Final canonical fence');
    assert.ok(calls.filter(url => url === '/api/plans/service-plan').length >= 2);
    return calls;
  };

  // Unchanged outer details alone are insufficient: retain every captured descendant/text node.
  await poll(); unchanged();
  assert.equal(h.el('published-state').dataset.storeSequence, '205');

  // Add committed content and reorder existing records, with coherent counts and event watermark.
  const originalOrder = h.el('coordination-list').children.slice();
  state.items = [
    {kind: 'hold', value: {hold_id: 'hold-added', kind: 'reassessment', step_id: 'b',
      source_id: 'source-added', reason: 'Unrelated committed observation'}},
    ...state.items.slice().reverse()
  ];
  state.view.coordination.total_counts.holds = 2;
  state.view.coordination.store_sequence = state.eventCount = 206;
  const additionCalls = await poll();
  assert.ok(additionCalls.includes('/api/plans/service-plan/events?after=205&limit=100'));
  unchanged();
  const added = coordinationDetails(h, 'hold', value => value.hold_id === 'hold-added');
  const expectedOrder = [added, ...originalOrder.reverse()];
  assert.equal(h.el('coordination-list').children.length, expectedOrder.length);
  expectedOrder.forEach((node, i) => assert.equal(h.el('coordination-list').children[i], node, 'Public order'));
  assert.match(added.querySelector('summary').textContent, /hold-added/);
  assert.equal(JSON.parse(added.querySelector('pre').textContent).reason, 'Unrelated committed observation');
  assert.match(h.el('coordination-summary').textContent, /\b206\b/);
  assert.match(h.el('coordination-summary').textContent, /holds:\s*2\b/);
  assert.equal(h.el('service-events').children.length, 206);
  assert.equal(h.el('published-state').dataset.storeSequence, '206');
  assert.equal(h.el('published-state').dataset.eventSequence, '206');
  assert.match(h.el('events-summary').textContent, /\b206\b/);
  assert.deepEqual(JSON.parse(eventDetails(h, 206).querySelector('pre').textContent), event(206).payload);
  assert.equal(added.open, false); assert.equal(eventDetails(h, 206).open, false);

  // One heartbeat updates its payload/label and preserves open choice plus untouched sibling subtrees.
  const changed = state.items.find(item => item.kind === 'attempt' && item.value.attempt_id === 'att-a');
  Object.assign(changed.value, {version: 2, last_activity: '2026-10-06T12:00:01+00:00', assignee: 'worker-heartbeat'});
  state.view.coordination.store_sequence = state.eventCount = 207;
  const addedTree = snapshotTree(added);
  await poll(); unchanged([...records.filter(saved => saved.node !== a), addedTree]);
  const updated = coordinationDetails(h, 'attempt', value => value.attempt_id === 'att-a');
  assert.equal(updated, a); assert.equal(updated.open, true);
  const payload = JSON.parse(updated.querySelector('pre').textContent);
  assert.deepEqual([payload.version, payload.last_activity, payload.assignee],
    [2, '2026-10-06T12:00:01+00:00', 'worker-heartbeat']);
  assert.match(updated.querySelector('summary').textContent, /worker-heartbeat/);

  // A genuine objective change must render even at the same canonical revision/metadata.
  state.view.draft.objective = state.view.legacy_snapshot.objective = 'Observe a revised public objective';
  await poll();
  assert.equal(h.el('goal-heading').textContent, 'Observe a revised public objective');
  assert.equal(state.view.metadata.revision, 1); assert.equal(state.view.legacy_snapshot.revision, 1);
  assert.equal(h.el('published-state').dataset.revision, '1');

  // Existing epoch resync reloads changed event 1; immutable incremental siblings stayed retained above.
  state.view.metadata.epoch = 'epoch-2';
  state.event1.actor = 'restored-orchestrator';
  state.event1.payload.checkpoint.check = 'Revalidated restored event evidence';
  const resyncCalls = await poll();
  assert.ok(resyncCalls.includes('/api/plans/service-plan/events?after=0&limit=100'));
  const restored = eventDetails(h, 1);
  assert.equal(JSON.parse(restored.querySelector('pre').textContent).checkpoint.check, 'Revalidated restored event evidence');
  assert.match(restored.querySelector('summary').textContent, /restored-orchestrator/);
  assert.equal(restored.open, false, 'Restored epoch starts fresh expansions');
  assert.equal(h.el('service-events').children.length, 207);
  assert.deepEqual(h.errors, []);
  console.log('Stable publication regressions passed');
}

async function testStablePublicationWarnings() {
  const warning = {metadata: serviceView().metadata, store_sequence: 205, observed_at: publishedAt,
    threshold_seconds: 6, overdue: [], unassessable_activity: []};
  const {h, state} = detailsFixture({date: StableClock, warnings: () => response(warning)});
  await h.settle();
  const a = coordinationDetails(h, 'attempt', value => value.attempt_id === 'att-a');
  const review = coordinationDetails(h, 'review', value => value.recorded_sequence === 200);
  const firstEvent = eventDetails(h, 1);
  a.open = review.open = firstEvent.open = true;
  assert.equal(h.el('recovery-warnings').dataset.status, 'current');
  assert.equal(h.el('recovery-warnings').dataset.observedAt, publishedAt);
  const ids = ['graph-nodes', 'details-container', 'history-list', 'goal-heading', 'published-state',
    'coordination-list', 'service-events'];
  const trees = ids.map(id => snapshotTree(h.el(id)));
  const authority = JSON.stringify(state.view), records = JSON.stringify(state.items);
  for (const [observed, valid] of [
    ['2026-10-06T12:00:05+00:00', true],
    ['2026-10-06T12:00:05', false], // Observation alone changes; missing zone must be validated.
    ['2026-10-06T12:00:05.000001+00:00', true]
  ]) {
    warning.observed_at = observed;
    const previousText = h.el('recovery-warnings').textContent;
    const start = h.calls.length;
    await h.tick();
    const calls = h.calls.slice(start);
    const advisoryIndex = calls.indexOf('/api/plans/service-plan/recovery-warnings');
    assert.ok(advisoryIndex >= 0, 'Unchanged authority still fetches warnings');
    assert.ok(calls.lastIndexOf('/api/plans/service-plan') > advisoryIndex, 'Fence follows advisory validation');
    assert.equal(calls[calls.length - 1], '/api/plans/service-plan');
    assert.ok(calls.filter(url => url === '/api/plans/service-plan').length >= 2);
    assert.equal(h.el('conn-label').textContent, 'Connected');
    assert.equal(h.el('reconnect-banner').hidden, true);
    const region = h.el('recovery-warnings');
    assert.equal(region.dataset.status, valid ? 'current' : 'unavailable');
    assert.equal(region.dataset.observedAt, valid ? observed : '');
    assert.notEqual(region.textContent, previousText, 'Visible observation/status advances');
    if (valid) assert.ok(region.textContent.includes(observed));
    assert.equal(JSON.stringify(state.view), authority, 'Warnings do not mutate authority');
    assert.equal(JSON.stringify(state.items), records); assert.equal(state.eventCount, 205);
    ids.forEach((id, i) => assertSameTree(h.el(id), trees[i], 'Observation-only ' + id));
    assert.equal(a.open, true); assert.equal(review.open, true); assert.equal(firstEvent.open, true);
  }
  assert.deepEqual(h.errors, []);
  assert.equal(h.maximumActive(), 1);
  console.log('Stable publication warning regressions passed');
}

async function testRecoveryWarnings() {
  let view = serviceView();
  const items = Array.from({length: 101}, (_, i) => attempt(i === 100 ? hostile : 'warning-' + i, 'a',
    ['assigned', 'active', 'submitted'][i % 3]));
  view.coordination.total_counts.attempts = 101;
  let observed = publishedAt, overdue = [], unable = [], fail = false, corrupt = null, mutateAfterWarning = false;
  const item = value => ({attempt_id: value.attempt_id, version: value.version, state: value.state,
    last_activity: value.last_activity});
  const warningValue = () => ({metadata: JSON.parse(JSON.stringify(view.metadata)),
    store_sequence: view.coordination.store_sequence, observed_at: observed, threshold_seconds: 6,
    overdue: overdue.map(i => item(items[i].value)), unassessable_activity: unable.map(i => item(items[i].value))});
  const h = serviceHarness(url => {
    if (url === '/api/plans/service-plan') return response(view);
    if (url.startsWith('/api/plans/service-plan/coordination')) {
      const after = new URLSearchParams(url.split('?')[1]).get('after');
      return response({plan_id: view.plan_id, revision: view.metadata.revision, store_sequence: view.coordination.store_sequence,
        items: after ? items.slice(100) : items.slice(0, 100), next_cursor: after ? null : 'last-warning-page'});
    }
    if (url.startsWith('/api/plans/service-plan/events')) return response({events: []});
    assert.fail('Unexpected warning publication endpoint ' + url);
  }, {warnings: () => {
    if (fail) throw new Error('Synthetic advisory unavailable');
    const value = warningValue();
    if (corrupt) corrupt(value);
    if (mutateAfterWarning) {
      mutateAfterWarning = false;
      view.metadata.revision = view.legacy_snapshot.revision = 2;
      view.legacy_snapshot.changeSummary = 'New fenced publication';
    }
    return response(value);
  }});
  await h.settle();
  assert.equal(h.el('recovery-warnings').dataset.status, 'current');
  assert.match(h.el('recovery-warnings').textContent, /No overdue recorded inactivity/);
  assert.ok(h.calls.indexOf('/api/plans/service-plan/recovery-warnings') < h.calls.lastIndexOf('/api/plans/service-plan'));
  const canonical = h.el('published-state').textContent;
  observed = '2026-10-06T12:00:06+00:00';
  overdue = Array.from({length: 101}, (_, i) => i); // All 101 are six seconds old, including the second page.
  await h.tick();
  assert.equal(h.el('published-state').textContent, canonical);
  assert.equal(h.el('recovery-warnings').dataset.observedAt, observed);
  assert.match(h.el('recovery-warnings').textContent, /101 overdue/);
  assert.match(h.el('recovery-warnings').textContent, /<script>globalThis.executed/);
  assert.equal(h.el('recovery-warnings').querySelectorAll('script').length, 0);
  assert.equal(h.context.executed, undefined);

  // Every metadata field and the global store sequence must match the canonical publication.
  const metadataChanges = [
    v => {v.metadata.epoch = 'another-epoch';}, v => {v.metadata.plan_id = 'another-plan';},
    v => {v.metadata.generation = 'another-generation';}, v => {v.metadata.revision++;},
    v => {v.metadata.ownership_version++;}, v => {v.metadata.dashboard_url += '/foreign';},
    v => {v.store_sequence++;}, v => {v.overdue[100].version++;},
    v => {v.overdue[100].state = 'accepted';}, v => {v.overdue[100].last_activity = publishedAt + 'bad';},
    v => {v.overdue.pop();}, v => {v.overdue.push({...v.overdue[0]});},
    v => {v.overdue[0].attempt_id = 'unknown';}
  ];
  for (const change of metadataChanges) {
    corrupt = change;
    const start = h.calls.length;
    await h.tick();
    assert.equal(h.el('recovery-warnings').dataset.status, 'unavailable');
    assert.doesNotMatch(h.el('recovery-warnings').textContent, /101 overdue|<script>/);
    assert.ok(h.calls.slice(start).filter(url => url === '/api/plans/service-plan/recovery-warnings').length <= 2);
    corrupt = null;
    await h.tick();
    assert.equal(h.el('recovery-warnings').dataset.status, 'current');
  }
  for (const change of [v => {v.threshold_seconds = 0;}, v => {v.threshold_seconds = true;},
      v => {v.observed_at = '2026-10-06T12:00:06';}, v => {v.overdue[0].version = Number.MAX_SAFE_INTEGER + 1;},
      v => {v.extra = 'unexpected';}, v => {v.metadata.extra = 'unexpected';}]) {
    corrupt = change;
    await h.tick();
    assert.equal(h.el('conn-label').textContent, 'Connected', 'Advisory shape failure may retain a valid canonical view');
    assert.equal(h.el('recovery-warnings').dataset.status, 'unavailable');
    corrupt = null;
    await h.tick();
  }
  fail = true;
  await h.tick();
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.match(h.el('recovery-warnings').textContent, /unavailable/i);
  assert.doesNotMatch(h.el('recovery-warnings').textContent, /101 overdue/);
  fail = false;
  await h.tick();
  // Preserve the service's microsecond boundary rather than rounding it into browser milliseconds.
  for (const current of items) current.value.last_activity = '2026-10-06T12:00:00.000001+00:00';
  view.coordination.store_sequence++;
  observed = '2026-10-06T13:00:06.000000+01:00';
  overdue = [];
  await h.tick();
  assert.equal(h.el('recovery-warnings').dataset.status, 'current');
  assert.match(h.el('recovery-warnings').textContent, /No overdue recorded inactivity/);
  observed = '2026-10-06T13:00:06.000001+01:00';
  overdue = Array.from({length: 101}, (_, i) => i);
  await h.tick();
  assert.match(h.el('recovery-warnings').textContent, /101 overdue/);
  items[0].value.last_activity = '2026-10-06T12:00:00';
  items[1].value.last_activity = '2026-10-06T13:00:07+01:00';
  view.coordination.store_sequence++;
  unable = [0, 1];
  overdue = overdue.slice(2);
  await h.tick();
  assert.equal(h.el('recovery-warnings').dataset.status, 'current');
  assert.match(h.el('recovery-warnings').textContent, /Unable to assess recorded activity: warning-0, warning-1/);
  for (const change of [v => {v.unassessable_activity.pop();},
      v => {v.unassessable_activity[0].version++;}, v => {v.unassessable_activity[0].state = 'accepted';},
      v => {v.unassessable_activity[0].last_activity = publishedAt;},
      v => {v.overdue.push({...v.unassessable_activity[0]});}]) {
    corrupt = change;
    await h.tick();
    assert.equal(h.el('recovery-warnings').dataset.status, 'unavailable');
    corrupt = null;
    await h.tick();
  }
  for (const current of items) current.value.last_activity = publishedAt;
  view.coordination.store_sequence++;
  observed = '2026-10-06T12:00:06+00:00';
  // Canonical activity can be a started_at fallback; service-observed raw absence remains unassessable.
  unable = [0];
  overdue = Array.from({length: 100}, (_, i) => i + 1);
  await h.tick();
  assert.equal(h.el('recovery-warnings').dataset.status, 'current');
  assert.match(h.el('recovery-warnings').textContent, /100 overdue/);
  assert.match(h.el('recovery-warnings').textContent, /Unable to assess recorded activity: warning-0/);
  unable = [];
  overdue = Array.from({length: 101}, (_, i) => i);
  await h.tick();
  // A foreign-plan event changes only the global watermark, and old warnings cannot attach to it.
  view.coordination.store_sequence++;
  corrupt = v => {v.store_sequence--;};
  await h.tick();
  assert.equal(h.el('recovery-warnings').dataset.status, 'unavailable');
  corrupt = null;
  await h.tick();
  mutateAfterWarning = true;
  await h.tick();
  assert.equal(h.el('published-state').dataset.revision, '2', 'The final canonical read must fence after the advisory fetch');
  assert.equal(h.el('recovery-warnings').dataset.status, 'current');
  view.metadata.epoch = 'new-warning-epoch';
  fail = true;
  await h.tick();
  assert.equal(h.el('recovery-warnings').dataset.status, 'unavailable');
  assert.doesNotMatch(h.el('recovery-warnings').textContent, /101 overdue/);
  assert.equal(h.maximumActive(), 1);
  console.log('Pure-time recovery warnings: all pages, exact metadata/store fence, bounded retry, unavailable clearing and escaped text passed');
}

function createSSRCard(item) {
  const card = new Element('article');
  card.className = 'plan-card';
  card.dataset.planId = item.plan_id;
  card.setAttribute('data-plan-id', item.plan_id);
  const heading = new Element('h2');
  const link = new Element('a');
  link.setAttribute('href', '/plans/' + encodeURIComponent(item.plan_id));
  link.textContent = item.objective;
  heading.appendChild(link);
  card.appendChild(heading);
  const meta = new Element('p');
  meta.className = 'plan-card-meta';
  meta.textContent = `${item.status} · Rev #${item.revision}`;
  card.appendChild(meta);
  const published = new Element('p');
  published.textContent = 'Published: ';
  const time = new Element('time');
  time.textContent = item.published_at;
  published.appendChild(time);
  card.appendChild(published);
  const code = new Element('code');
  code.className = 'task-id-code';
  code.textContent = item.plan_id;
  card.appendChild(code);
  return card;
}

if (!Object.getOwnPropertyDescriptor(Element.prototype, 'parentNode')) {
  Object.defineProperty(Element.prototype, 'parentNode', {
    get() { return this.parent; },
    configurable: true
  });
}

function isAttached(node, root) {
  let curr = node;
  while (curr) {
    if (curr === root) return true;
    curr = curr.parentNode || curr.parent;
  }
  return false;
}

function visibleNoticeText(h) {
  const notices = [];
  const banner = h.el('reconnect-banner');
  if (banner && !banner.hidden) {
    notices.push(banner.textContent);
  }
  const collectAlerts = el => {
    if (!el || el.hidden) return;
    if (el !== banner && (el.classList.contains('index-notice') || el.getAttribute('role') === 'alert')) {
      notices.push(el.textContent);
    }
    for (const child of el.children) collectAlerts(child);
  };
  collectAlerts(h.body);
  return notices.join(' ').trim();
}

async function testCompactIndexCore() {
  const plansUrl = '/api/plan-index?after=chosen-cursor&limit=2';
  const hostileObj1 = hostile + ' <script>fail()</script> plan-1';
  const hostileObj2 = hostile + ' plan-2 & "quote"';
  const planId1 = 'plan/one?special=1&user=alice';
  const planId2 = 'plan/two#anchor?x=2';
  const plan1 = {
    plan_id: planId1,
    objective: hostileObj1,
    status: 'running',
    revision: 2,
    published_at: publishedAt,
    dashboard_url: 'http://foreign.example.com:9999/malicious/link1'
  };
  const plan2 = {
    plan_id: planId2,
    objective: hostileObj2,
    status: 'complete',
    revision: 4,
    published_at: publishedAt,
    dashboard_url: 'http://foreign.example.com:9999/malicious/link2'
  };
  const wirePage = {
    plans: [plan1, plan2],
    next_cursor: 'cursor-next-initial',
    previous_cursor: 'cursor-prev-initial',
    epoch: 'epoch-1',
    collection_fence: {count: 6, max_rowid: 10},
    store_sequence: 100
  };

  let card1, card2, nav, firstAnchor, newerAnchor, olderAnchor;
  let cardTree1, cardTree2;
  const h = serviceHarness(url => {
    assert.equal(url, plansUrl);
    return response(wirePage);
  }, {
    plansUrl,
    setup: ({el, elements, body}) => {
      const container = new Element('div');
      container.className = 'app-container';
      body.appendChild(container);

      const header = new Element('header');
      header.className = 'app-header';
      container.appendChild(header);

      const banner = el('reconnect-banner');
      banner.id = 'reconnect-banner';
      banner.className = 'banner banner--warning';
      banner.hidden = true;
      banner.setAttribute('role', 'alert');
      header.appendChild(banner);

      const bannerText = el('reconnect-text');
      bannerText.id = 'reconnect-text';
      banner.appendChild(bannerText);

      const planList = el('plan-list');
      planList.className = 'plan-list';
      planList.setAttribute('aria-label', 'Committed plans');
      container.appendChild(planList);

      card1 = createSSRCard(plan1);
      card2 = createSSRCard(plan2);
      planList.appendChild(card1);
      planList.appendChild(card2);
      cardTree1 = snapshotTree(card1);
      cardTree2 = snapshotTree(card2);

      nav = new Element('nav');
      nav.id = 'plan-index-nav';
      nav.className = 'plan-index-nav';
      nav.setAttribute('aria-label', 'Plan pages');
      elements.set('plan-index-nav', nav);

      firstAnchor = new Element('a');
      firstAnchor.id = 'plan-index-first';
      firstAnchor.textContent = 'First';
      firstAnchor.setAttribute('href', '/?limit=2');
      elements.set('plan-index-first', firstAnchor);
      nav.appendChild(firstAnchor);

      newerAnchor = new Element('a');
      newerAnchor.id = 'plan-index-newer';
      newerAnchor.textContent = 'Newer';
      newerAnchor.setAttribute('href', '/?before=' + encodeURIComponent(wirePage.previous_cursor) + '&limit=2');
      elements.set('plan-index-newer', newerAnchor);
      nav.appendChild(newerAnchor);

      olderAnchor = new Element('a');
      olderAnchor.id = 'plan-index-older';
      olderAnchor.textContent = 'Older';
      olderAnchor.setAttribute('href', '/?after=' + encodeURIComponent(wirePage.next_cursor) + '&limit=2');
      elements.set('plan-index-older', olderAnchor);
      nav.appendChild(olderAnchor);

      container.appendChild(nav);
    }
  });

  assert.equal(h.el('plan-index-absent'), null);
  await h.settle();
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.equal(h.el('plan-list').children.length, 2);
  assert.equal(h.context.executed, undefined);
  assert.equal(h.el('plan-list').querySelectorAll('script').length, 0);
  assert.equal(h.el('plan-list').querySelectorAll('a')[0].getAttribute('href'), '/plans/' + encodeURIComponent(plan1.plan_id));
  assert.equal(h.el('plan-list').querySelectorAll('a')[1].getAttribute('href'), '/plans/' + encodeURIComponent(plan2.plan_id));
  assert.notEqual(h.el('plan-list').querySelectorAll('a')[0].getAttribute('href'), plan1.dashboard_url);
  assert.notEqual(h.el('plan-list').querySelectorAll('a')[1].getAttribute('href'), plan2.dashboard_url);
  assert.equal(h.el('plan-list').querySelectorAll('a')[0].textContent, plan1.objective);
  assert.equal(h.el('plan-list').querySelectorAll('a')[1].textContent, plan2.objective);
  assertSameTree(h.el('plan-list').children[0], cardTree1, 'Card 1 SSR retention');
  assertSameTree(h.el('plan-list').children[1], cardTree2, 'Card 2 SSR retention');
  assert.ok(isAttached(nav, h.body), 'Navigation attached to rendered body');
  assert.notEqual(nav.parent, h.el('plan-list'), 'Navigation is outside plan-list');
  assert.equal(nav.children[0], firstAnchor);
  assert.equal(nav.children[1], newerAnchor);
  assert.equal(nav.children[2], olderAnchor);

  wirePage.store_sequence = 101;
  wirePage.previous_cursor = 'cursor-prev-opaque/2&special=yes';
  wirePage.next_cursor = 'cursor-next-opaque/2&special=yes';
  await h.tick();
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assertSameTree(h.el('plan-list').children[0], cardTree1, 'Card 1 retained on cursor change');
  assertSameTree(h.el('plan-list').children[1], cardTree2, 'Card 2 retained on cursor change');
  assert.ok(isAttached(nav, h.body), 'Navigation remains attached to rendered body');
  assert.notEqual(nav.parent, h.el('plan-list'), 'Navigation is outside plan-list');
  assert.equal(h.el('plan-index-nav'), nav);
  assert.equal(nav.children[0], firstAnchor, 'First anchor retained identity in nav');
  assert.equal(nav.children[1], newerAnchor, 'Newer anchor retained identity in nav');
  assert.equal(nav.children[2], olderAnchor, 'Older anchor retained identity in nav');
  assert.equal(firstAnchor.getAttribute('href'), '/?limit=2');
  assert.equal(newerAnchor.getAttribute('href'), '/?before=' + encodeURIComponent(wirePage.previous_cursor) + '&limit=2');
  assert.equal(olderAnchor.getAttribute('href'), '/?after=' + encodeURIComponent(wirePage.next_cursor) + '&limit=2');

  wirePage.store_sequence = 102;
  plan1.objective = hostile + ' modified first objective without revision bump';
  await h.tick();
  assert.equal(h.el('conn-label').textContent, 'Connected');
  const card1Updated = h.el('plan-list').children[0];
  const card1Link = card1Updated.querySelector('a');
  assert.equal(card1Link.textContent, plan1.objective);
  assert.equal(card1Link.getAttribute('href'), '/plans/' + encodeURIComponent(plan1.plan_id));
  assert.notEqual(card1Link.getAttribute('href'), plan1.dashboard_url);
  assert.ok(card1Link.getAttribute('href').startsWith('/plans/'));
  assert.equal(card1Updated.querySelector('.plan-card-meta').textContent, `${plan1.status} · Rev #${plan1.revision}`);
  assert.equal(card1Updated.querySelector('time').textContent, plan1.published_at);
  assert.equal(card1Updated.querySelector('.task-id-code').textContent, plan1.plan_id);
  assert.match(h.el('plan-list').textContent, /modified first objective without revision bump/);
  assertSameTree(h.el('plan-list').children[1], cardTree2, 'Card 2 tree identity preserved');

  assert.ok(!h.calls.includes('/api/plans'));
  assert.ok(h.calls.every(url => url === plansUrl));
  assert.equal(h.maximumActive(), 1);

  wirePage.store_sequence = 103;
  wirePage.plans = [];
  wirePage.collection_fence = {count: 2, max_rowid: 10};
  await h.tick();
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.match(h.el('plan-list').textContent, /No plans on this page/);
  assert.doesNotMatch(h.el('plan-list').textContent, /No committed plans/);

  wirePage.store_sequence = 104;
  wirePage.collection_fence = {count: 0, max_rowid: 0};
  wirePage.previous_cursor = null;
  wirePage.next_cursor = null;
  await h.tick();
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.match(h.el('plan-list').textContent, /No committed plans\./);

  assert.deepEqual(h.errors, []);
  assert.ok(!h.calls.includes('/api/plans'));
  assert.ok(h.calls.every(url => url === plansUrl));
  assert.equal(h.maximumActive(), 1);
  console.log('Compact plan index core regressions passed');
}

async function testCompactIndexErrors() {
  const plansUrl = '/api/plan-index?after=selected-cursor&limit=2';
  const plan1 = {
    plan_id: 'plan/one',
    objective: 'Initial canonical planning objective 1',
    status: 'planning',
    revision: 1,
    published_at: publishedAt,
    dashboard_url: 'http://foreign.example.com/malicious1'
  };
  const plan2 = {
    plan_id: 'plan/two',
    objective: 'Initial canonical planning objective 2',
    status: 'running',
    revision: 2,
    published_at: publishedAt,
    dashboard_url: 'http://foreign.example.com/malicious2'
  };
  const validPage = {
    plans: [plan1, plan2],
    next_cursor: 'cursor-next-opaque',
    previous_cursor: 'cursor-prev-opaque',
    epoch: 'epoch-1',
    collection_fence: {count: 5, max_rowid: 6},
    store_sequence: 10
  };

  let card1, card2, cardTree1, cardTree2, nav, firstAnchor, newerAnchor, olderAnchor;
  let planListTree, navTree, planHrefs, navHrefs;
  let mode = 'valid';
  let deferredResolve = null;

  const h = serviceHarness(url => {
    assert.equal(url, plansUrl);
    if (mode === '409') {
      return response({error: {code: 'conflict', message: 'The plan collection changed'}}, 409);
    }
    if (mode === 'throw') {
      throw new Error('network disconnected');
    }
    if (mode === 'deferred') {
      return new Promise(resolve => { deferredResolve = resolve; });
    }
    if (typeof mode === 'object' && mode !== null) {
      return response(mode);
    }
    return response(validPage);
  }, {
    plansUrl,
    setup: ({el, elements, body}) => {
      const container = new Element('div');
      container.className = 'app-container';
      body.appendChild(container);

      const header = new Element('header');
      header.className = 'app-header';
      container.appendChild(header);

      const banner = el('reconnect-banner');
      banner.id = 'reconnect-banner';
      banner.className = 'banner banner--warning';
      banner.hidden = true;
      banner.setAttribute('role', 'alert');
      header.appendChild(banner);

      const bannerText = el('reconnect-text');
      bannerText.id = 'reconnect-text';
      banner.appendChild(bannerText);

      const planList = el('plan-list');
      planList.className = 'plan-list';
      planList.setAttribute('aria-label', 'Committed plans');
      container.appendChild(planList);

      card1 = createSSRCard(plan1);
      card2 = createSSRCard(plan2);
      planList.appendChild(card1);
      planList.appendChild(card2);
      cardTree1 = snapshotTree(card1);
      cardTree2 = snapshotTree(card2);

      nav = new Element('nav');
      nav.id = 'plan-index-nav';
      nav.className = 'plan-index-nav';
      nav.setAttribute('aria-label', 'Plan pages');
      elements.set('plan-index-nav', nav);

      firstAnchor = new Element('a');
      firstAnchor.id = 'plan-index-first';
      firstAnchor.textContent = 'First';
      firstAnchor.setAttribute('href', '/?limit=2');
      elements.set('plan-index-first', firstAnchor);
      nav.appendChild(firstAnchor);

      newerAnchor = new Element('a');
      newerAnchor.id = 'plan-index-newer';
      newerAnchor.textContent = 'Newer';
      newerAnchor.setAttribute('href', '/?before=' + encodeURIComponent(validPage.previous_cursor) + '&limit=2');
      elements.set('plan-index-newer', newerAnchor);
      nav.appendChild(newerAnchor);

      olderAnchor = new Element('a');
      olderAnchor.id = 'plan-index-older';
      olderAnchor.textContent = 'Older';
      olderAnchor.setAttribute('href', '/?after=' + encodeURIComponent(validPage.next_cursor) + '&limit=2');
      elements.set('plan-index-older', olderAnchor);
      nav.appendChild(olderAnchor);

      container.appendChild(nav);
    }
  });

  await h.settle();
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.equal(h.el('plan-list').children.length, 2);
  assertSameTree(h.el('plan-list').children[0], cardTree1, 'Initial accepted card 1 SSR retention');
  assertSameTree(h.el('plan-list').children[1], cardTree2, 'Initial accepted card 2 SSR retention');
  planListTree = snapshotTree(h.el('plan-list'));
  navTree = snapshotTree(nav);
  planHrefs = h.el('plan-list').querySelectorAll('a').map(a => a.getAttribute('href'));
  navHrefs = nav.children.map(a => a.getAttribute('href'));

  mode = '409';
  const callsBefore409 = h.calls.length;
  await h.tick();
  assert.ok(h.calls.length - callsBefore409 <= 2, 'No endless retry loop on 409');
  assert.ok(h.calls.every(url => url === plansUrl), 'Chosen page URL retained on 409');
  assert.notEqual(h.el('conn-label').textContent, 'Offline', 'Status not offline on 409');
  assertSameTree(h.el('plan-list'), planListTree, 'Accepted card tree unchanged on 409');
  assert.ok(isAttached(nav, h.body), 'Navigation remains attached on 409');
  const attachedFirst = nav.children[0] || h.el('plan-index-first');
  assert.ok(isAttached(attachedFirst, h.body), 'First link attached on 409');
  assert.equal(attachedFirst.getAttribute('href'), '/?limit=2', 'First relative href ?limit=2');
  const notice409 = visibleNoticeText(h);
  assert.match(notice409, /restart.*(?:first|first page)/i, 'Visible notice directs restart from First page');
  assert.ok(!h.calls.includes('/api/plans'), 'Did not autofetch /api/plans');
  assert.ok(!h.calls.includes('/api/plan-index'), 'Did not autofetch bare first page');

  mode = 'throw';
  await h.tick();
  assert.equal(h.el('conn-label').textContent, 'Offline', 'Offline on disconnect');
  assertSameTree(h.el('plan-list'), planListTree, 'Accepted card tree kept on disconnect');

  mode = 'valid';
  await h.tick();
  assert.equal(h.el('conn-label').textContent, 'Connected', 'Connected after recovery');
  assert.equal(visibleNoticeText(h), '', 'All visible conflict and disconnect notices cleared');
  assertSameTree(h.el('plan-list'), planListTree, 'Card tree unchanged after recovery');
  assert.ok(isAttached(nav, h.body), 'Nav identity and attachment retained');
  assert.equal(nav.children[0], firstAnchor, 'First anchor identity retained in nav');
  assert.equal(nav.children[0].getAttribute('href'), '/?limit=2');

  const omitKey = (obj, key) => { const copy = {...obj}; delete copy[key]; return copy; };
  const malformedCases = [
    {label: 'null plans', page: {...validPage, plans: null}},
    {label: 'not array plans', page: {...validPage, plans: 'invalid'}},
    {label: 'missing plans', page: omitKey(validPage, 'plans')},
    {label: 'missing next_cursor', page: omitKey(validPage, 'next_cursor')},
    {label: 'missing previous_cursor', page: omitKey(validPage, 'previous_cursor')},
    {label: 'missing epoch', page: omitKey(validPage, 'epoch')},
    {label: 'empty epoch', page: {...validPage, epoch: ''}},
    {label: 'missing collection_fence', page: omitKey(validPage, 'collection_fence')},
    {label: 'missing store_sequence', page: omitKey(validPage, 'store_sequence')},
    {label: 'next_cursor number', page: {...validPage, next_cursor: 123}},
    {label: 'next_cursor object', page: {...validPage, next_cursor: {cursor: 'abc'}}},
    {label: 'next_cursor array', page: {...validPage, next_cursor: ['abc']}},
    {label: 'empty next_cursor', page: {...validPage, next_cursor: ''}},
    {label: 'previous_cursor number', page: {...validPage, previous_cursor: 123}},
    {label: 'previous_cursor object', page: {...validPage, previous_cursor: {cursor: 'abc'}}},
    {label: 'previous_cursor array', page: {...validPage, previous_cursor: ['abc']}},
    {label: 'empty previous_cursor', page: {...validPage, previous_cursor: ''}},
    {label: 'negative store_sequence', page: {...validPage, store_sequence: -1}},
    {label: 'string store_sequence', page: {...validPage, store_sequence: '10'}},
    {label: 'fractional store_sequence', page: {...validPage, store_sequence: 10.5}},
    {label: 'wrong fence count type', page: {...validPage, collection_fence: {count: 'three', max_rowid: 6}}},
    {label: 'negative fence count', page: {...validPage, collection_fence: {count: -1, max_rowid: 6}}},
    {label: 'negative max_rowid', page: {...validPage, collection_fence: {count: 3, max_rowid: -1}}},
    {label: 'duplicate plan id', page: {...validPage, plans: [plan1, {...plan1}]}},
    {label: 'missing plan_id', page: {...validPage, plans: [omitKey(plan1, 'plan_id'), plan2]}},
    {label: 'missing objective', page: {...validPage, plans: [omitKey(plan1, 'objective'), plan2]}},
    {label: 'missing status', page: {...validPage, plans: [omitKey(plan1, 'status'), plan2]}},
    {label: 'missing revision', page: {...validPage, plans: [omitKey(plan1, 'revision'), plan2]}},
    {label: 'missing published_at', page: {...validPage, plans: [omitKey(plan1, 'published_at'), plan2]}},
    {label: 'missing dashboard_url', page: {...validPage, plans: [omitKey(plan1, 'dashboard_url'), plan2]}},
    {label: 'wrong numeric revision', page: {...validPage, plans: [{...plan1, revision: 'one'}, plan2]}},
    {label: 'non-string plan_id', page: {...validPage, plans: [{...plan1, plan_id: 123}, plan2]}},
    {label: 'non-string objective', page: {...validPage, plans: [{...plan1, objective: 123}, plan2]}},
    {label: 'non-string status', page: {...validPage, plans: [{...plan1, status: 123}, plan2]}},
    {label: 'non-string published_at', page: {...validPage, plans: [{...plan1, published_at: 123}, plan2]}},
    {label: 'non-string dashboard_url', page: {...validPage, plans: [{...plan1, dashboard_url: 123}, plan2]}},
    {label: 'unknown status completed', page: {...validPage, plans: [{...plan1, status: 'completed'}, plan2]}},
    {label: 'unknown status bogus', page: {...validPage, plans: [{...plan1, status: 'bogus'}, plan2]}},
    // Detect unbounded selected pages using only valid, unique summaries.
    {label: 'three valid summaries exceed selected limit 2', page: {...validPage,
      plans: [{...plan1, objective: 'Rejected oversized prefix'}, plan2,
        {...plan1, plan_id: 'plan/three', objective: 'Valid unique third card'}],
      next_cursor: 'rejected-next-three', previous_cursor: 'rejected-prev-three', store_sequence: 11}},
    {label: '101 valid unique summaries exceed global maximum', page: {...validPage,
      plans: Array.from({length: 101}, (_, i) => ({...plan1,
        plan_id: 'oversized-plan-' + i, objective: 'Valid oversized summary ' + i})),
      collection_fence: {count: 101, max_rowid: 101},
      next_cursor: 'rejected-next-101', previous_cursor: 'rejected-prev-101', store_sequence: 11}},
    {label: 'late malformed summary atomic rejection', page: {...validPage, plans: [{...plan1, objective: 'Modified first objective that must not apply'}, omitKey(plan2, 'revision')], next_cursor: 'cursor-next-rejected', previous_cursor: 'cursor-prev-rejected', store_sequence: 11}}
  ];

  for (const {label, page} of malformedCases) {
    mode = page;
    await h.tick();
    const conn = h.el('conn-label').textContent;
    assert.ok(conn === 'Offline' || /unavailable|error/i.test(conn) || /unavailable|error/i.test(h.body.textContent),
      'Error state on: ' + label);
    assert.equal(h.el('plan-list').children.length, 2, 'Card count retained on: ' + label);
    assert.equal(h.el('plan-list').children[0], card1, 'First card identity retained on: ' + label);
    assert.equal(h.el('plan-list').children[1], card2, 'Second card identity retained on: ' + label);
    assert.equal(h.el('plan-list').children[0].querySelector('a').textContent, plan1.objective, 'First card text retained on: ' + label);
    assert.equal(h.el('plan-list').children[1].querySelector('a').textContent, plan2.objective, 'Second card text retained on: ' + label);
    assertSameTree(h.el('plan-list'), planListTree, 'Whole list retained on: ' + label);
    assert.deepEqual(h.el('plan-list').querySelectorAll('a').map(a => a.getAttribute('href')),
      planHrefs, 'All accepted card hrefs retained on: ' + label);
    assert.ok(isAttached(nav, h.body), 'Nav attached on: ' + label);
    assert.equal(h.el('plan-index-nav'), nav, 'Nav retained on: ' + label);
    assertSameTree(nav, navTree, 'Whole nav retained on: ' + label);
    for (let i = 0; i < nav.children.length; i++) {
      assert.equal(nav.children[i].getAttribute('href'), navHrefs[i], 'Nav href ' + i + ' retained on: ' + label);
    }
    assert.ok(!h.calls.includes('/api/plans'), 'No fallback on: ' + label);
    assert.ok(h.calls.every(url => url === plansUrl), 'Chosen URL on: ' + label);

    mode = 'valid';
    await h.tick();
    assert.equal(h.el('conn-label').textContent, 'Connected', 'Restored connected after: ' + label);
    assertSameTree(h.el('plan-list'), planListTree, 'Cards retained after restore: ' + label);
    assert.deepEqual(h.el('plan-list').querySelectorAll('a').map(a => a.getAttribute('href')),
      planHrefs, 'All accepted card hrefs retained after restore: ' + label);
    assert.ok(isAttached(nav, h.body), 'Nav attached after restore: ' + label);
    assertSameTree(nav, navTree, 'Whole nav retained after restore: ' + label);
    for (let i = 0; i < nav.children.length; i++) {
      assert.equal(nav.children[i].getAttribute('href'), navHrefs[i], 'Nav href ' + i + ' retained after restore: ' + label);
    }
  }

  mode = 'deferred';
  const callsBeforeDeferred = h.calls.length;
  const pending1 = h.tick();
  const pending2 = h.tick();
  await h.settle();
  assert.equal(typeof deferredResolve, 'function', 'Deferred resolver function exists');
  assert.equal(h.calls.length - callsBeforeDeferred, 1, 'Only one new fetch began');
  assert.equal(h.maximumActive(), 1, 'Max inflight is 1 while pending');
  deferredResolve(response(validPage));
  await Promise.all([pending1, pending2]);
  await h.settle();
  assert.equal(h.maximumActive(), 1, 'Max inflight is 1 after settle');
  assert.equal(h.el('conn-label').textContent, 'Connected', 'Connected after deferred settle');

  const bareUrl = '/api/plan-index';
  const barePage = {
    plans: [plan1],
    next_cursor: 'opaque-older-cursor',
    previous_cursor: null,
    epoch: 'epoch-1',
    collection_fence: {count: 5, max_rowid: 10},
    store_sequence: 20
  };
  let bareOlderAnchor;
  const hBare = serviceHarness(url => {
    assert.equal(url, bareUrl, 'Default fetch URL is bare');
    return response(barePage);
  }, {
    plansUrl: bareUrl,
    setup: ({el, elements, body}) => {
      const planList = el('plan-list');
      planList.className = 'plan-list';
      body.appendChild(planList);

      const navBare = new Element('nav');
      navBare.id = 'plan-index-nav';
      navBare.className = 'plan-index-nav';
      elements.set('plan-index-nav', navBare);

      bareOlderAnchor = new Element('a');
      bareOlderAnchor.id = 'plan-index-older';
      bareOlderAnchor.textContent = 'Older';
      elements.set('plan-index-older', bareOlderAnchor);
      navBare.appendChild(bareOlderAnchor);

      body.appendChild(navBare);
    }
  });

  await hBare.settle();
  assert.equal(hBare.el('conn-label').textContent, 'Connected');
  assert.equal(bareOlderAnchor.getAttribute('href'), '/?after=opaque-older-cursor&limit=25');
  assert.ok(hBare.calls.every(url => url === bareUrl), 'Default fetch URL remained bare');
  console.log('Compact plan index error and recovery regressions passed');
}

function compactIndexFixture(plansUrl, limit, plans) {
  // Mount real SSR trees and poll the public page, without invoking validator internals.
  const state = {page: {
    plans, next_cursor: 'opaque/9223372036854775807?raw=%2F&x=1'.padEnd(1024, '.'),
    previous_cursor: null, epoch: 'fixture-epoch',
    collection_fence: {count: plans.length + 1, max_rowid: JSON.parse('9223372036854775807')},
    store_sequence: 10
  }};
  const cardTrees = [];
  let nav;
  const h = serviceHarness(url => {
    assert.equal(url, plansUrl, 'Keep the selected compact page URL');
    return response(state.page);
  }, {
    plansUrl,
    setup: ({el, elements, body}) => {
      const banner = el('reconnect-banner');
      banner.hidden = true;
      banner.setAttribute('role', 'alert');
      banner.appendChild(el('reconnect-text'));
      body.appendChild(banner);
      const list = el('plan-list');
      list.className = 'plan-list';
      body.appendChild(list);
      for (const plan of plans) {
        const card = createSSRCard(plan);
        list.appendChild(card);
        cardTrees.push(snapshotTree(card));
      }
      nav = new Element('nav');
      nav.id = 'plan-index-nav';
      nav.className = 'plan-index-nav';
      nav.setAttribute('aria-label', 'Plan pages');
      elements.set(nav.id, nav);
      const older = new Element('a');
      older.id = 'plan-index-older';
      older.textContent = 'Older';
      older.setAttribute('href', '/?after=' + encodeURIComponent(state.page.next_cursor) + '&limit=' + limit);
      elements.set(older.id, older);
      nav.appendChild(older);
      body.appendChild(nav);
    }
  });
  return {h, state, cardTrees, nav};
}

async function testCompactIndexStatuses() {
  // Detect exclusion of stopped on initial acceptance and running-to-stopped updates.
  const plan = {plan_id: 'stopped-plan', objective: 'Canonical stopped objective', status: 'stopped',
    revision: 1, published_at: publishedAt, dashboard_url: 'http://foreign.example.com/stopped'};
  const sibling = {...plan, plan_id: 'unchanged-sibling', objective: 'Unchanged sibling', status: 'complete'};
  const {h, state, cardTrees, nav} = compactIndexFixture('/api/plan-index?limit=2', 2, [plan, sibling]);
  await h.settle();
  assert.equal(h.el('conn-label').textContent, 'Connected', 'Initial stopped plan must be accepted');
  assert.equal(visibleNoticeText(h), '');
  assert.equal(h.el('plan-list').children.length, 2);
  cardTrees.forEach((tree, i) => assertSameTree(h.el('plan-list').children[i], tree, 'Initial stopped-page SSR tree'));
  const firstCard = h.el('plan-list').children[0];
  const siblingHref = h.el('plan-list').children[1].querySelector('a').getAttribute('href');
  const navTree = snapshotTree(nav), navHrefs = nav.children.map(a => a.getAttribute('href'));
  assert.ok(isAttached(nav, h.body));
  assert.equal(navHrefs[0], '/?after=' + encodeURIComponent(state.page.next_cursor) + '&limit=2',
    'Keep a maximum-length opaque cursor and MAX_INT64 collection fence');
  for (const status of ['planning', 'blocked', 'complete', 'running', 'stopped']) {
    plan.status = status;
    plan.revision++;
    state.page.store_sequence++;
    await h.tick();
    assert.equal(h.el('conn-label').textContent, 'Connected', 'Accept canonical status ' + status);
    assert.equal(visibleNoticeText(h), '');
    assert.equal(h.el('plan-list').children.length, 2);
    assert.equal(h.el('plan-list').children[0], firstCard);
    assert.equal(firstCard.querySelector('.plan-card-meta').textContent, `${status} · Rev #${plan.revision}`);
    assert.equal(firstCard.querySelector('a').getAttribute('href'), '/plans/stopped-plan');
    assertSameTree(h.el('plan-list').children[1], cardTrees[1], 'Whole unchanged sibling on ' + status);
    assert.equal(h.el('plan-list').children[1].querySelector('a').getAttribute('href'), siblingHref);
    assert.ok(isAttached(nav, h.body));
    assertSameTree(nav, navTree, 'Unchanged navigation on ' + status);
    assert.deepEqual(nav.children.map(a => a.getAttribute('href')), navHrefs);
  }
  assert.deepEqual(h.errors, []);
  assert.ok(h.calls.every(url => url === '/api/plan-index?limit=2'));
  assert.equal(h.maximumActive(), 1);
  console.log('Compact plan index canonical statuses and whole sibling retention passed');
}

async function testCompactIndexLimit(plansUrl, limit) {
  // Detect missing effective default/requested/global bounds before any DOM mutation.
  const plans = Array.from({length: limit}, (_, i) => ({
    plan_id: 'limit-' + limit + '-' + i, objective: 'Valid boundary summary ' + i, status: 'planning',
    revision: 1, published_at: publishedAt, dashboard_url: 'http://foreign.example.com/boundary/' + i
  }));
  const {h, state, cardTrees, nav} = compactIndexFixture(plansUrl, limit, plans);
  await h.settle();
  assert.equal(h.el('conn-label').textContent, 'Connected', 'Accept valid boundary ' + limit);
  assert.equal(h.el('plan-list').children.length, limit);
  cardTrees.forEach((tree, i) => assertSameTree(h.el('plan-list').children[i], tree, 'Accepted boundary card ' + i));
  assert.ok(isAttached(nav, h.body));
  assert.equal(nav.children.length, 1);
  assert.equal(nav.children[0].getAttribute('href'),
    '/?after=' + encodeURIComponent(state.page.next_cursor) + '&limit=' + limit);
  const listTree = snapshotTree(h.el('plan-list')), navTree = snapshotTree(nav);
  const cardHrefs = h.el('plan-list').querySelectorAll('a').map(a => a.getAttribute('href'));
  const navHrefs = nav.children.map(a => a.getAttribute('href'));
  const acceptedPage = state.page;
  state.page = {...acceptedPage,
    plans: [{...plans[0], objective: 'Rejected oversized prefix must not render'}, ...plans.slice(1),
      {...plans[0], plan_id: 'limit-' + limit + '-extra', objective: 'Valid unique extra summary'}],
    next_cursor: 'rejected-older', previous_cursor: 'rejected-newer', store_sequence: 11
  };
  await h.tick();
  assert.equal(h.el('conn-label').textContent, 'Offline', 'Reject boundary plus one for limit ' + limit);
  assert.match(visibleNoticeText(h), /unavailable/i);
  assertSameTree(h.el('plan-list'), listTree, 'Whole accepted boundary card tree');
  assert.deepEqual(h.el('plan-list').querySelectorAll('a').map(a => a.getAttribute('href')), cardHrefs);
  assert.ok(isAttached(nav, h.body));
  assertSameTree(nav, navTree, 'Whole accepted boundary nav tree');
  assert.deepEqual(nav.children.map(a => a.getAttribute('href')), navHrefs);
  state.page = acceptedPage;
  await h.tick();
  assert.equal(h.el('conn-label').textContent, 'Connected', 'Recover the accepted boundary ' + limit);
  assert.equal(visibleNoticeText(h), '');
  assertSameTree(h.el('plan-list'), listTree, 'Boundary cards retained after recovery');
  assertSameTree(nav, navTree, 'Boundary nav retained after recovery');
  assert.deepEqual(h.el('plan-list').querySelectorAll('a').map(a => a.getAttribute('href')), cardHrefs);
  assert.deepEqual(nav.children.map(a => a.getAttribute('href')), navHrefs);
  assert.deepEqual(h.errors, []);
  assert.ok(h.calls.every(url => url === plansUrl));
  assert.equal(h.maximumActive(), 1);
  console.log('Compact plan index limit ' + limit + ' boundary and atomic rejection passed');
}

function managedIndexFixture({tab = 'open', hostname = 'localhost', owner = true, dialogSupport = true, cursor = ''} = {}) {
  const plansUrl = `/api/plan-index?tab=${tab}&limit=2${cursor}`;
  const ordinary = {
    plan_id: 'plan-one', objective: 'Inspect <script> data', status: 'running', revision: 3,
    published_at: publishedAt, dashboard_url: 'http://foreign.example.com/plan-one',
    ownership_version: 2, generation: 'generation-one', paused: false
  };
  const plans = tab === 'open' ? [ordinary, {
    ...ordinary, plan_id: 'plan-two', objective: 'Review results', status: 'stopped', paused: true, generation: 'generation-two'
  }] : [{...ordinary, status: 'complete'}];
  const state = {page: {
    plans, tab, counts: {open: 14, completed: 20, archived: 5}, next_cursor: 'older/page', previous_cursor: null,
    epoch: 'installation-epoch', collection_fence: {count: 39, max_rowid: 40}, store_sequence: 10
  }, http: 200};
  const posts = [];
  const windowListeners = new Map();
  let nextKey = 0;
  let detachedFocus = null;
  const h = serviceHarness(url => {
    assert.equal(url, plansUrl);
    return response(state.page, state.http);
  }, {plansUrl, setup: ({el, body, context}) => {
    const doc = context.document;
    body.ownerDocument = doc;
    Object.assign(body.dataset, {planTab: tab, ownerControls: String(owner)});
    context.location = {protocol: 'http:', hostname};
    context.crypto = {randomUUID: () => 'e33ba6d9-20f4-4a4c-a25c-' + String(++nextKey).padStart(12, '0')};
    context.AbortSignal = AbortSignal;
    context.window = {
      addEventListener: (event, listener) => windowListeners.set(event, listener),
      removeEventListener: event => windowListeners.delete(event)
    };
    const create = doc.createElement;
    doc.createElement = tag => {
      const node = create(tag);
      if (tag === 'input') node.value = '';
      if (tag === 'dialog' && dialogSupport) {
        node.showModal = () => { node.open = true; };
        node.close = () => { node.open = false; node.listeners.close(); };
      }
      return node;
    };
    const read = context.fetch;
    context.fetch = (url, options) => {
      if (options.method !== 'POST') return read(url, options);
      assert.equal(url, '/api/plan-actions');
      assert.equal(options.cache, 'no-store');
      assert.equal(options.credentials, 'omit');
      assert.equal(options.redirect, 'error');
      assert.equal(options.mode, 'same-origin');
      assert.equal(options.headers['Content-Type'], 'application/json');
      assert.equal(options.headers.Authorization, 'Bearer fixture-service');
      posts.push(JSON.parse(options.body));
      return state.post();
    };
    const header = new Element('header');
    const banner = el('reconnect-banner');
    banner.appendChild(el('reconnect-text'));
    header.appendChild(banner);
    body.appendChild(header);
    const tabs = el('plan-tabs');
    tabs.tagName = 'nav';
    for (const [id, label] of [['open', 'Open'], ['completed', 'Completed'], ['archived', 'Archived']]) {
      const anchor = new Element('a');
      anchor.setAttribute('data-tab', id);
      anchor.setAttribute('href', '/?tab=' + id);
      if (id === tab) anchor.setAttribute('aria-current', 'page');
      anchor.textContent = label + ' ';
      const count = new Element('span');
      count.setAttribute('data-count', id);
      count.textContent = '0';
      anchor.appendChild(count);
      tabs.appendChild(anchor);
    }
    body.appendChild(tabs);
    body.appendChild(el('plan-actions'));
    const list = el('plan-list');
    // Mimic a browser dropping focus when a focused card is moved.
    const remove = list.removeChild.bind(list);
    list.removeChild = child => {
      if (child.contains(doc.activeElement)) {
        detachedFocus = doc.activeElement;
        doc.activeElement = body;
      }
      return remove(child);
    };
    for (const plan of plans) list.appendChild(createSSRCard(plan));
    body.appendChild(list);
  }});
  return {h, state, posts, detachedFocus: () => detachedFocus, windowListeners};
}

const visiblePlanActions = card => card.querySelectorAll('button').filter(button => !button.hidden);
const findButton = (node, text) => node.querySelectorAll('button').find(button => button.textContent === text);
function fillPlanCredentials(dialog) {
  const passwords = dialog.querySelectorAll('input');
  passwords.forEach((input, index) => {
    assert.equal(input.type, 'password');
    assert.equal(input.autocomplete, 'off');
    assert.equal(input.getAttribute('name'), undefined);
    input.value = index === 0 ? 'fixture-service' : `fixture-owner-${index}`;
  });
  return passwords;
}

async function testManagedPlanIndex() {
  const {h, state, posts, detachedFocus, windowListeners} = managedIndexFixture();
  await h.settle();
  const list = h.el('plan-list');
  const [one, two] = list.children;
  const tabs = h.el('plan-tabs');
  assert.deepEqual(tabs.children.map(link => link.textContent), ['Open 14', 'Completed 20', 'Archived 5']);
  assert.equal(tabs.children[1].getAttribute('href'), '/?tab=completed&limit=2');
  assert.equal(tabs.children[0].getAttribute('aria-current'), 'page');
  assert.equal(one.querySelector('a').getAttribute('href'), '/plans/plan-one');
  assert.equal(visibleNoticeText(h), '');
  assert.equal(one.querySelector('script'), null);
  assert.deepEqual(visiblePlanActions(one).map(button => button.textContent), ['Mark as finished', 'Pause', 'Archive']);
  assert.deepEqual(visiblePlanActions(two).map(button => button.textContent), ['Mark as finished', 'Resume', 'Archive']);
  assert.equal(two.querySelector('.plan-card-meta').textContent, 'stopped · Rev #3 · Paused');
  assert.match(h.body.querySelector('.index-chart-strip').textContent, /1 Running 50%1 Stopped 50%/);
  assert.equal(h.body.querySelector('.plan-index-nav').querySelector('a').getAttribute('href'), '/?tab=open&after=older%2Fpage&limit=2');

  const archiveOne = findButton(one, 'Archive');
  const menu = one.querySelector('details');
  menu.open = true;
  archiveOne.focus();
  one.querySelector('input').checked = true;
  one.querySelector('input').listeners.change();
  const actions = h.el('plan-actions');
  assert.match(actions.textContent, /1 selected/);
  const selectPage = actions.querySelector('input');
  assert.equal(selectPage.indeterminate, true);
  state.page.plans.reverse();
  await h.tick();
  assert.equal(list.children[1], one);
  assert.equal(menu.open, true);
  assert.equal(detachedFocus(), archiveOne);
  assert.equal(h.context.document.activeElement, archiveOne);
  assert.equal(one.querySelector('input').checked, true);

  archiveOne.listeners.click();
  let dialog = h.body.querySelector('dialog');
  assert.equal(dialog.open, true);
  assert.ok(findButton(dialog, 'Confirm archive'));
  assert.equal(posts.length, 0);
  let passwords = fillPlanCredentials(dialog);
  windowListeners.get('pagehide')();
  assert.ok(passwords.every(input => input.value === ''));
  passwords = fillPlanCredentials(dialog);
  findButton(dialog, 'Cancel').listeners.click();
  assert.ok(passwords.every(input => input.value === ''));
  assert.equal(h.body.querySelector('dialog'), null);
  assert.equal(h.context.document.activeElement, archiveOne);
  assert.equal(posts.length, 0);

  selectPage.checked = true;
  selectPage.listeners.change();
  findButton(actions, 'Archive selected').listeners.click();
  dialog = h.body.querySelector('dialog');
  assert.match(dialog.textContent, /Archive 2 plans/);
  assert.match(dialog.textContent, /plan-one · Rev #3/);
  passwords = fillPlanCredentials(dialog);
  passwords[1].focus();
  const form = dialog.querySelector('form');
  const submit = () => form.listeners.submit({preventDefault() {}});
  state.page.plans = [{...state.page.plans[1], revision: 4, ownership_version: 3, status: 'blocked'}];
  state.page.counts.open--;
  state.page.counts.completed++;
  await h.tick();
  assert.equal(list.children[0], one);
  assert.equal(h.context.document.activeElement, passwords[1]);
  assert.equal(h.body.querySelector('dialog'), dialog);
  assert.equal(passwords[1].value, 'fixture-owner-1');
  assert.match(actions.textContent, /1 selected/);
  assert.equal(tabs.children[1].textContent, 'Completed 21');
  assert.match(h.body.querySelector('.index-chart-strip').textContent, /1 Blocked 100%/);
  assert.match(dialog.textContent, /plan-one · Rev #3/);

  state.post = () => Promise.reject(new Error('Lost connection'));
  await submit();
  assert.match(dialog.textContent, /No result was confirmed/);
  assert.ok(findButton(dialog, 'Retry request'));
  assert.ok(passwords.every(input => input.value === ''));
  assert.equal(posts.length, 1);
  assert.equal(posts[0].action, 'archive');
  assert.deepEqual(posts[0].targets, [
    {plan_id: 'plan-two', epoch: state.page.epoch, generation: 'generation-two', revision: 3, ownership_version: 2,
      key: 'e33ba6d9-20f4-4a4c-a25c-000000000002', orchestrator_token: 'fixture-owner-1'},
    {plan_id: 'plan-one', epoch: state.page.epoch, generation: 'generation-one', revision: 3, ownership_version: 2,
      key: 'e33ba6d9-20f4-4a4c-a25c-000000000003', orchestrator_token: 'fixture-owner-2'}
  ]);
  fillPlanCredentials(dialog);
  state.post = () => response({results: [
    {plan_id: 'plan-two', ok: true, action: 'archive', status: 'stopped', archived: true, revision: 4, replayed: true},
    {plan_id: 'plan-one', ok: false, code: 'conflict', message: '<script> Current revision is 4.'}
  ]});
  await submit();
  assert.deepEqual(posts[1], posts[0]);
  assert.match(dialog.textContent, /1 of 2 updated/);
  assert.match(dialog.textContent, /Archived \(previous request\)/);
  assert.match(dialog.textContent, /Skipped — <script> Current revision is 4/);
  assert.equal(dialog.querySelector('script'), null);
  assert.ok(passwords.every(input => input.value === ''));
  findButton(dialog, 'Done').listeners.click();
  assert.equal(h.context.document.activeElement, findButton(actions, 'Archive selected'));
  await h.settle();

  state.page = {...state.page, counts: {...state.page.counts, open: 0}, plans: [], next_cursor: null};
  await h.tick();
  assert.match(list.textContent, /No open plans/);
  assert.equal(h.body.querySelector('.index-chart-strip').hidden, true);
  assert.equal(actions.hidden, true);
  assert.equal(h.context.document.activeElement, tabs.children[0]);
  assert.deepEqual(h.errors, []);
}

async function testManagedPlanIndexBoundaries() {
  for (const options of [{hostname: '192.168.1.10'}, {hostname: 'localhost.example'}, {owner: false}, {dialogSupport: false}]) {
    const {h, posts} = managedIndexFixture({...options, tab: 'completed'});
    await h.settle();
    assert.equal(h.el('conn-label').textContent, 'Connected');
    assert.equal(h.el('plan-list').querySelector('button'), null);
    assert.equal(h.el('plan-list').querySelector('input'), null);
    assert.equal(posts.length, 0);
  }

  const {h, state, posts} = managedIndexFixture({tab: 'archived', hostname: '[::1]', cursor: '&before=old'});
  await h.settle();
  const card = h.el('plan-list').children[0];
  assert.deepEqual(visiblePlanActions(card).map(button => button.textContent), ['Restore']);
  assert.equal(card.querySelector('input'), null);
  assert.equal(h.el('plan-actions').children.length, 0);
  const button = findButton(card, 'Restore');
  button.listeners.click();
  const dialog = h.body.querySelector('dialog');
  assert.match(dialog.textContent, /Starting work is a separate step/);
  const passwords = fillPlanCredentials(dialog);
  const submit = () => dialog.querySelector('form').listeners.submit({preventDefault() {}});
  h.context.location.hostname = '127.0.0.1.example';
  await submit();
  assert.equal(posts.length, 0);
  assert.ok(passwords.every(input => input.value === ''));
  h.context.location.hostname = '127.0.0.1';
  fillPlanCredentials(dialog);
  state.post = () => response({error: {code: 'unauthorized', message: 'Owner credentials were rejected.'}}, 401);
  await submit();
  assert.match(dialog.textContent, /Owner credentials were rejected/);
  assert.equal(posts.length, 1);
  assert.equal(posts[0].action, 'restore');
  assert.ok(passwords.every(input => input.value === ''));
  findButton(dialog, 'Cancel').listeners.click();

  const cardBefore = snapshotTree(card);
  state.page.tab = 'completed';
  await h.tick();
  assert.equal(h.el('conn-label').textContent, 'Offline');
  assertSameTree(card, cardBefore, 'A mismatched tab must retain the last confirmed page');
  state.http = 409;
  await h.tick();
  const first = h.body.querySelector('.plan-index-nav').children[0];
  assert.equal(first.getAttribute('href'), '/?tab=archived&limit=2');
  const noticeLink = h.body.querySelector('.index-notice').querySelector('a');
  noticeLink.focus();
  await h.tick();
  assert.equal(h.body.querySelector('.index-notice').querySelector('a') === noticeLink, true, 'Keep the recovery link across polls');
  assert.equal(h.context.document.activeElement === noticeLink, true);
  assert.ok(h.calls.every(url => url === '/api/plan-index?tab=archived&limit=2&before=old'));
}

async function testEtag304IdleAndPureTimeWarnings() {
  const planUrl = '/api/plans/service-plan?readiness=1';
  const view = serviceView();
  view.coordination.store_hold = false;
  view.coordination.has_unresolved_uses = false;
  view.coordination.has_plan_holds = false;
  view.coordination.total_counts = {
    attempts: 1, reservations: 0, holds: 0, reviews: 0, invalidations: 0, orphan_uses: 0,
    recorded_nonstale_live_attempts: 1
  };
  let etag = 'W/"plan-etag-v1"';
  let fence = 'plan-fence-v1';
  let items = [attempt('att-live', 'a', 'active')];
  let events = [event(1), event(2)];
  let observed = publishedAt;
  let overdue = [];
  const warningPayload = () => ({
    metadata: JSON.parse(JSON.stringify(view.metadata)),
    store_sequence: view.coordination.store_sequence,
    observed_at: observed,
    threshold_seconds: 6,
    overdue,
    unassessable_activity: []
  });

  const h = serviceHarness((url, _, options) => {
    const inm = options.headers && options.headers['If-None-Match'];
    if (url === planUrl) {
      if (inm === etag) return response(null, 304, {etag, 'x-plan-fence': fence});
      return response(view, 200, {etag, 'x-plan-fence': fence});
    }
    if (url.startsWith('/api/plans/service-plan/coordination')) {
      return response({
        plan_id: view.plan_id, revision: view.metadata.revision, store_sequence: view.coordination.store_sequence,
        total_counts: view.coordination.total_counts, items, next_cursor: null
      }, 200, {'x-plan-fence': fence});
    }
    if (url.startsWith('/api/plans/service-plan/events')) {
      const after = Number(new URLSearchParams(url.split('?')[1]).get('after'));
      return response({events: events.filter(ev => ev.sequence > after)}, 200, {'x-plan-fence': fence});
    }
    assert.fail('Unexpected endpoint ' + url);
  }, {
    warnings: () => response(warningPayload(), 200, {'x-plan-fence': fence}),
    setup: ({body}) => { body.dataset.planUrl = planUrl; }
  });

  await h.settle();
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.equal(h.el('service-events').children.length, 2);
  assert.equal(h.el('recovery-warnings').dataset.status, 'current');
  assert.match(h.el('recovery-warnings').textContent, /No overdue recorded inactivity/);

  // Idle poll with active attempts: 304 skips /coordination, /events, and 2nd plan read,
  // while STILL refreshing /recovery-warnings as wall-clock time crosses threshold!
  observed = '2026-10-06T12:00:06+00:00';
  overdue = [{attempt_id: 'att-live', version: 1, state: 'active', last_activity: publishedAt}];
  const idleStart = h.calls.length;
  await h.tick();
  const idleCalls = h.calls.slice(idleStart);
  assert.deepEqual(idleCalls, [planUrl, '/api/plans/service-plan/recovery-warnings']);
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.equal(h.el('recovery-warnings').dataset.observedAt, observed);
  assert.match(h.el('recovery-warnings').textContent, /1 overdue/);

  // Transition plan to 0 non-stale live attempts (new ETag -> 200), then idle poll sends ONLY 1 single 304!
  etag = 'W/"plan-etag-v2"';
  fence = 'plan-fence-v2';
  items = [attempt('att-live', 'a', 'accepted')];
  view.coordination.total_counts.recorded_nonstale_live_attempts = 0;
  view.coordination.has_live_attempts = false;
  view.coordination.store_sequence = 206;
  events.push(event(206));
  overdue = [];
  await h.tick();
  assert.equal(h.el('service-events').children.length, 3);
  assert.match(h.el('recovery-warnings').textContent, /No overdue recorded inactivity/);

  const quietStart = h.calls.length;
  await h.tick();
  assert.deepEqual(h.calls.slice(quietStart), [planUrl], 'Quiet plan with 0 live attempts needs only a single 304');
  assert.deepEqual(h.errors, []);

  // Compact /api/plan-index 304 Not Modified skips re-render and keeps DOM identity untouched.
  const plansUrl = '/api/plan-index?tab=open&limit=2';
  const indexPage = {
    plans: [{
      plan_id: 'idx-1', objective: 'Indexed plan', status: 'planning', revision: 1,
      published_at: publishedAt, dashboard_url: 'http://127.0.0.1:8790/plans/idx-1',
      generation: 'g-1', ownership_version: 1, paused: false
    }],
    tab: 'open', counts: {open: 1, completed: 0, archived: 0},
    next_cursor: null, previous_cursor: null, epoch: 'epoch-1',
    collection_fence: {count: 1, max_rowid: 1}, store_sequence: 10
  };
  let idxEtag = '"idx-etag-1"';
  let idx304Count = 0;
  const hi = serviceHarness((url, _, options) => {
    assert.equal(url, plansUrl);
    if (options.headers && options.headers['If-None-Match'] === idxEtag) {
      idx304Count++;
      return response(null, 304, {etag: idxEtag});
    }
    return response(indexPage, 200, {etag: idxEtag});
  }, {
    plansUrl,
    setup: ({el, body}) => {
      body.dataset.planTab = 'open';
      const header = new Element('header');
      header.appendChild(el('reconnect-banner'));
      body.appendChild(header);
      body.appendChild(el('plan-list'));
    }
  });
  await hi.settle();
  const cardBefore = snapshotTree(hi.el('plan-list').children[0]);
  await hi.tick();
  assert.equal(idx304Count, 1);
  assert.equal(hi.el('conn-label').textContent, 'Connected');
  assertSameTree(hi.el('plan-list').children[0], cardBefore, '304 compact index card retained');
  assert.deepEqual(hi.errors, []);
  console.log('ETag 304 idle polling and pure-time recovery warnings regressions passed');
}

async function testCrossPlanFenceNoLivelock() {
  const planUrl = '/api/plans/service-plan?readiness=1';
  const view = serviceView();
  let fence = 'fence-plan-a-v1';
  let globalSeq = 205;
  let lastConfirmedSeq;
  let bumpPlanAFenceOnPage2 = false;
  let changeDuringEvents = false;
  let changeAtConfirmation = false;
  const h = serviceHarness(url => {
    // Simulate continuous unrelated Plan B writes advancing global store_sequence on every single HTTP request!
    globalSeq++;
    if (url === planUrl) {
      if (changeAtConfirmation) {
        changeAtConfirmation = false;
        fence = 'fence-plan-a-v4';
      }
      // Every unrelated write rotates the response ETag. No counter header is needed.
      lastConfirmedSeq = globalSeq;
      const etag = '"sequence-' + globalSeq + '"';
      const snap = JSON.parse(JSON.stringify(view));
      snap.coordination.store_sequence = globalSeq;
      return response(snap, 200, {etag, 'x-plan-fence': fence});
    }
    if (url.startsWith('/api/plans/service-plan/coordination')) {
      const after = new URLSearchParams(url.split('?')[1]).get('after');
      if (after === 'p2' && bumpPlanAFenceOnPage2) {
        bumpPlanAFenceOnPage2 = false;
        fence = 'fence-plan-a-v2';
        return response({error: {code: 'conflict', message: 'Plan A changed'}}, 409);
      }
      return response({
        plan_id: view.plan_id, revision: view.metadata.revision, store_sequence: globalSeq,
        total_counts: view.coordination.total_counts,
        items: after ? secondItems : firstItems,
        next_cursor: after ? null : 'p2'
      }, 200, {'x-plan-fence': fence});
    }
    if (url.startsWith('/api/plans/service-plan/events')) {
      const after = Number(new URLSearchParams(url.split('?')[1]).get('after'));
      const evs = after === 0 ? [event(1), event(2)] : [];
      if (changeDuringEvents) {
        changeDuringEvents = false;
        changeAtConfirmation = true;
        return response({events: [event(3)]}, 200);
      }
      return response({events: evs}, 200);
    }
    assert.fail('Unexpected endpoint ' + url);
  }, {
    warnings: () => {
      globalSeq++;
      return response({
        metadata: JSON.parse(JSON.stringify(view.metadata)),
        store_sequence: globalSeq,
        observed_at: publishedAt,
        threshold_seconds: 6,
        overdue: [],
        unassessable_activity: []
      }, 200, {'x-plan-fence': fence});
    },
    setup: ({body}) => { body.dataset.planUrl = planUrl; }
  });

  await h.settle();
  // Even though global store_sequence advanced on EVERY request during initial drain, X-Plan-Fence stayed
  // constant so Plan A loaded cleanly on the first try with zero conflicts and zero livelock!
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.equal(h.el('reconnect-banner').hidden, true);
  assert.equal(h.el('coordination-list').children.length, 7);
  assert.equal(h.el('service-events').children.length, 2);
  assert.equal(h.el('recovery-warnings').dataset.status, 'current');
  assert.equal(h.calls.filter(u => u === planUrl).length, 2, 'Initial load + single confirmation, no retries');

  assert.equal(h.el('published-state').dataset.storeSequence, String(lastConfirmedSeq));

  // Unrelated writes refresh the summary and warnings without draining unchanged history.
  const tickStart = h.calls.length;
  await h.tick();
  assert.deepEqual(h.calls.slice(tickStart), [planUrl, '/api/plans/service-plan/recovery-warnings']);
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.equal(h.el('reconnect-banner').hidden, true);

  assert.equal(h.el('published-state').dataset.storeSequence, String(lastConfirmedSeq));
  assert.ok(h.el('coordination-summary').textContent.startsWith('Store sequence ' + lastConfirmedSeq + ' ·'));
  // When Plan A ITSELF changes mid-drain (409 / fence change), client retries and recovers cleanly.
  fence = 'fence-plan-a-v1b';
  bumpPlanAFenceOnPage2 = true;
  await h.tick();
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.equal(h.el('reconnect-banner').hidden, true);
  // No event-page header is needed. A concurrent plan change must discard
  // the unconfirmed event and retry from the last published sequence.
  const start = h.calls.length;
  fence = 'fence-plan-a-v3';
  changeDuringEvents = true;
  await h.tick();
  const reads = h.calls.slice(start).filter(u => u.includes('/events?'));
  assert.equal(reads.length, 2);
  assert.ok(reads.every(u => u.includes('after=2&')));
  assert.equal(h.el('service-events').children.length, 2);
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.deepEqual(h.errors, []);
  console.log('Cross-plan X-Plan-Fence non-livelock regressions passed');
}

async function testDroppedConnectionBackoffAndVisibility() {
  const planUrl = '/api/plans/service-plan?readiness=1';
  const view = serviceView();
  view.coordination.total_counts.recorded_nonstale_live_attempts = 0;
  view.coordination.has_live_attempts = false;
  let etag = '"drop-etag-1"';
  let fence = 'drop-fence-1';
  let offline = false;
  let eventCount = 205;
  const docListeners = new Map();
  const winListeners = new Map();

  const h = serviceHarness((url, _, options) => {
    if (offline) throw new Error('network down');
    const inm = options.headers && options.headers['If-None-Match'];
    if (url === planUrl) {
      if (inm === etag) return response(null, 304, {etag, 'x-plan-fence': fence});
      return response(view, 200, {etag, 'x-plan-fence': fence});
    }
    if (url.startsWith('/api/plans/service-plan/coordination')) {
      return response({
        plan_id: view.plan_id, revision: view.metadata.revision, store_sequence: view.coordination.store_sequence,
        total_counts: view.coordination.total_counts, items: [], next_cursor: null
      }, 200, {'x-plan-fence': fence});
    }
    if (url.startsWith('/api/plans/service-plan/events')) {
      const after = Number(new URLSearchParams(url.split('?')[1]).get('after'));
      return response({
        events: Array.from({length: Math.min(100, Math.max(0, eventCount - after))}, (_, i) => event(after + i + 1))
      }, 200, {'x-plan-fence': fence});
    }
    assert.fail('Unexpected endpoint ' + url);
  }, {
    setup: ({body, context}) => {
      body.dataset.planUrl = planUrl;
      context.document.hidden = false;
      context.document.addEventListener = (name, fn) => docListeners.set(name, fn);
      context.window = {addEventListener: (name, fn) => winListeners.set(name, fn)};
    }
  });

  await h.settle();
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.equal(h.el('service-events').children.length, 205);
  const firstEventNode = h.el('service-events').firstChild;

  // Exponential backoff during outage: fail #1 -> wait 1s, fail #2 -> wait 2s (skip 1 tick), fail #3 -> wait 4s (skip 3 ticks).
  offline = true;
  let before = h.calls.length;
  await h.tick(); // fail #1 (backoff=1 -> next tick runs)
  assert.equal(h.calls.length - before, 1);
  assert.equal(h.el('conn-label').textContent, 'Offline');
  assert.equal(h.el('service-events').children.length, 205);

  before = h.calls.length;
  await h.tick(); // fail #2 (backoff=2 -> skips next tick)
  assert.equal(h.calls.length - before, 1);

  before = h.calls.length;
  await h.tick(); // skipped by 2s backoff
  assert.equal(h.calls.length - before, 0, 'Tick after 2nd failure must be skipped by backoff');

  before = h.calls.length;
  await h.tick(); // fail #3 (backoff=4 -> skips next 3 ticks)
  assert.equal(h.calls.length - before, 1);

  before = h.calls.length;
  await h.tick(); // skipped (1/3)
  await h.tick(); // skipped (2/3)
  assert.equal(h.calls.length - before, 0, 'Ticks during 4s backoff must be skipped');

  // Restoring connectivity + firing window "online" recovers immediately via 304 without after=0 redownload!
  offline = false;
  const recStart = h.calls.length;
  winListeners.get('online')();
  await h.settle();
  assert.deepEqual(h.calls.slice(recStart), [planUrl], 'Online recovery with 0 DB changes uses 304');
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.equal(h.el('reconnect-banner').hidden, true);
  assert.strictEqual(h.el('service-events').firstChild, firstEventNode);

  // Outage where +1 event was committed while offline: recovers incrementally from after=205, never after=0!
  offline = true;
  await h.tick(); // fail #1
  offline = false;
  etag = '"drop-etag-2"';
  fence = 'drop-fence-2';
  eventCount = 206;
  view.coordination.store_sequence = 206;
  const incStart = h.calls.length;
  await h.tick();
  const incCalls = h.calls.slice(incStart);
  assert.ok(incCalls.includes('/api/plans/service-plan/events?after=205&limit=100'));
  assert.ok(!incCalls.includes('/api/plans/service-plan/events?after=0&limit=100'));
  assert.equal(h.el('service-events').children.length, 206);
  assert.strictEqual(h.el('service-events').firstChild, firstEventNode);

  // document.hidden slows polling to every 10s; visibilitychange -> visible polls immediately.
  h.context.document.hidden = true;
  await h.tick(); // runs once while hidden, schedules 9 skipped ticks
  const hiddenStart = h.calls.length;
  for (let i = 0; i < 9; i++) await h.tick();
  assert.equal(h.calls.length - hiddenStart, 0, 'Hidden tab skips 9 consecutive 1s ticks');
  await h.tick(); // 10th tick polls
  assert.equal(h.calls.length - hiddenStart, 1, 'Hidden tab polls on 10th tick');

  const visStart = h.calls.length;
  h.context.document.hidden = false;
  docListeners.get('visibilitychange')();
  await h.settle();
  assert.equal(h.calls.length - visStart, 1, 'Becoming visible triggers immediate poll');
  assert.deepEqual(h.errors, []);
  console.log('Dropped connection retention, exponential backoff, online and visibility throttling regressions passed');
}

async function testIncrementalRenderAndKeyedIndex() {
  let stringifyCalls = 0;
  let queryCalls = 0;
  const origStringify = JSON.stringify;
  const state = {
    view: serviceView(),
    items: JSON.parse(origStringify([...firstItems, ...secondItems])),
    eventCount: 25
  };
  state.view.coordination.next_cursor = null;
  const h = serviceHarness(url => {
    if (url === '/api/plans/service-plan') return response(state.view);
    if (url.startsWith('/api/plans/service-plan/coordination')) {
      return response({
        plan_id: state.view.plan_id, revision: state.view.metadata.revision,
        store_sequence: state.view.coordination.store_sequence, total_counts: state.view.coordination.total_counts,
        items: state.items, next_cursor: null
      });
    }
    if (url.startsWith('/api/plans/service-plan/events')) {
      const after = Number(new URLSearchParams(url.split('?')[1]).get('after'));
      return response({
        events: Array.from({length: Math.min(100, Math.max(0, state.eventCount - after))}, (_, i) => event(after + i + 1))
      });
    }
    assert.fail('Unexpected endpoint ' + url);
  }, {
    setup: ({context}) => {
      context.JSON = {
        parse: JSON.parse,
        stringify: (...args) => {
          stringifyCalls++;
          return origStringify(...args);
        }
      };
    }
  });
  await h.settle();

  const coordList = h.el('coordination-list');
  const eventList = h.el('service-events');
  const openAttempt = coordinationDetails(h, 'attempt', v => v.attempt_id === 'att-a');
  const openEvent = eventDetails(h, 1);
  openAttempt.open = true;
  openEvent.open = true;

  // Instrument querySelector/querySelectorAll on the rendered containers.
  const origQsaCoord = coordList.querySelectorAll.bind(coordList);
  const origQsaEvents = eventList.querySelectorAll.bind(eventList);
  coordList.querySelectorAll = sel => { queryCalls++; return origQsaCoord(sel); };
  eventList.querySelectorAll = sel => { queryCalls++; return origQsaEvents(sel); };

  // Idle 200 poll: 0 container querySelectorAll calls, preserved open state, O(1) stringify (no per-item/event churn).
  queryCalls = 0;
  stringifyCalls = 0;
  await h.tick();
  assert.equal(queryCalls, 0, 'Idle renderServiceState must not scan details with querySelectorAll');
  assert.ok(stringifyCalls <= 10, `Expected O(1) metadata/plan stringify calls on idle (not 25+7 per-record calls), got ${stringifyCalls}`);
  assert.equal(openAttempt.open, true);
  assert.equal(openEvent.open, true);

  // +1 event: formats ONLY the 1 new event, preserves existing 25 event nodes and open states.
  const prevCalls = stringifyCalls;
  state.eventCount = 26;
  state.view.coordination.store_sequence = 206;
  queryCalls = 0;
  stringifyCalls = 0;
  await h.tick();
  assert.equal(queryCalls, 0);
  assert.equal(stringifyCalls, prevCalls + 1, 'Adding 1 event should add exactly 1 JSON.stringify call');
  assert.equal(eventList.children.length, 26);
  assert.equal(openAttempt.open, true);
  assert.equal(openEvent.open, true);

  // Epoch change resets caches and closes all expansions.
  state.view.metadata.epoch = 'epoch-reset';
  await h.tick();
  assert.ok(origQsaCoord('details').every(d => !d.open), 'Epoch reset closes coordination details');
  assert.ok(origQsaEvents('details').every(d => !d.open), 'Epoch reset closes event details');

  // Legacy renderServiceIndex reuses keyed card nodes across polls and preserves .is-expanded.
  const p1 = serviceView(), p2 = serviceView();
  p2.plan_id = p2.metadata.plan_id = p2.legacy_snapshot.taskId = 'second-plan';
  let plansData = [p1, p2];
  const hi = serviceHarness(() => response({plans: plansData}), {index: true});
  await hi.settle();
  const [card1, card2] = hi.el('plan-list').children;
  card1.classList.add('is-expanded');
  await hi.tick();
  assert.strictEqual(hi.el('plan-list').children[0], card1, 'Keyed service index preserves card 1 identity');
  assert.strictEqual(hi.el('plan-list').children[1], card2, 'Keyed service index preserves card 2 identity');
  assert.equal(card1.classList.contains('is-expanded'), true);
  p2.draft.workflow = {stage: 'verify'};
  p2.metadata.revision = p2.legacy_snapshot.revision = 2;
  plansData = [p2];
  await hi.tick();
  assert.equal(hi.el('plan-list').children.length, 1);
  assert.strictEqual(hi.el('plan-list').children[0], card2);
  assert.match(card2.textContent, /Rev #2/);
  assert.match(card2.textContent, /Workflow: stage: verify/);
  assert.deepEqual(h.errors, []);
  assert.deepEqual(hi.errors, []);
  console.log('Incremental renderServiceState and keyed renderServiceIndex regressions passed');
}

async function testIndexRelativeTimesRefreshOn304() {
  let now = Date.parse(publishedAt);
  class AdvancingClock extends Date {
    constructor(...args) { super(...(args.length ? args : [now])); }
    static now() { return now; }
  }

  // 1. Compact plan index (/api/plan-index) refreshes data-pretty relative time across 304 Not Modified.
  const compactUrl = '/api/plan-index?tab=open&limit=2';
  const compactPage = {
    plans: [{
      plan_id: 'idx-time-1', objective: 'Indexed relative time plan', status: 'running', revision: 1,
      published_at: publishedAt, dashboard_url: 'http://127.0.0.1:8790/plans/idx-time-1',
      generation: 'g-time', ownership_version: 1, paused: false
    }],
    tab: 'open', counts: {open: 1, completed: 0, archived: 0},
    next_cursor: null, previous_cursor: null, epoch: 'epoch-1',
    collection_fence: {count: 1, max_rowid: 1}, store_sequence: 10
  };
  const compactEtag = '"compact-time-etag-1"';
  let compact304s = 0;
  const hc = serviceHarness((url, _, options) => {
    assert.equal(url, compactUrl);
    if (options.headers && options.headers['If-None-Match'] === compactEtag) {
      compact304s++;
      return response(null, 304, {etag: compactEtag});
    }
    return response(compactPage, 200, {etag: compactEtag});
  }, {
    plansUrl: compactUrl,
    date: AdvancingClock,
    setup: ({el, body}) => {
      body.dataset.planTab = 'open';
      const header = new Element('header');
      header.appendChild(el('reconnect-banner'));
      body.appendChild(header);
      body.appendChild(el('plan-list'));
    }
  });
  await hc.settle();
  const compactCard = hc.el('plan-list').children[0];
  const compactTime = compactCard.querySelector('time');
  assert.match(compactTime.getAttribute('data-pretty'), /just now$/);
  assert.equal(compactTime.textContent, publishedAt);

  // Instrument querySelector on compactCard to prove 304 relative-time refresh does 0 querySelector calls.
  let compactQSel = 0;
  const origCompactQSel = compactCard.querySelector.bind(compactCard);
  compactCard.querySelector = sel => { compactQSel++; return origCompactQSel(sel); };

  now += 120_000; // +120 seconds -> "2m ago"
  await hc.tick();
  assert.equal(compact304s, 1);
  assert.equal(compactQSel, 0, '304 compact index relative-time refresh must use cached refs without querySelector');
  assert.strictEqual(hc.el('plan-list').children[0], compactCard);
  assert.match(compactTime.getAttribute('data-pretty'), /2m ago$/);
  assert.equal(compactTime.textContent, publishedAt);
  assert.deepEqual(hc.errors, []);

  // 2. Full service index (/api/plans) also refreshes data-pretty relative time across 304 Not Modified.
  now = Date.parse(publishedAt);
  const fullView = serviceView();
  const fullEtag = '"full-index-time-etag-1"';
  let full304s = 0;
  const hf = serviceHarness((url, _, options) => {
    assert.equal(url, '/api/plans');
    if (options.headers && options.headers['If-None-Match'] === fullEtag) {
      full304s++;
      return response(null, 304, {etag: fullEtag});
    }
    return response({plans: [fullView]}, 200, {etag: fullEtag});
  }, {index: true, date: AdvancingClock});
  await hf.settle();
  const fullCard = hf.el('plan-list').children[0];
  const fullTime = fullCard.querySelector('time');
  assert.match(fullTime.getAttribute('data-pretty'), /just now$/);
  assert.equal(fullTime.textContent, publishedAt);

  let fullQSel = 0;
  const origFullQSel = fullCard.querySelector.bind(fullCard);
  fullCard.querySelector = sel => { fullQSel++; return origFullQSel(sel); };

  now += 120_000; // +120 seconds -> "2m ago"
  await hf.tick();
  assert.equal(full304s, 1);
  assert.equal(fullQSel, 0, '304 full service index relative-time refresh must use cached refs without querySelector');
  assert.strictEqual(hf.el('plan-list').children[0], fullCard);
  assert.match(fullTime.getAttribute('data-pretty'), /2m ago$/);
  assert.equal(fullTime.textContent, publishedAt);
  assert.deepEqual(hf.errors, []);
  console.log('Index relative publication time refresh on 304 regressions passed');
}

async function testProxyStrippedAndMalformedHeadersFallback() {
  const planUrl = '/api/plans/service-plan?readiness=1';
  const planSetup = ({body}) => {
    body.dataset.planUrl = planUrl;
    body.dataset.recoveryWarningsUrl = '/api/plans/service-plan/recovery-warnings';
  };

  // 1. Proxy strips both ETag and X-Plan-Fence completely: falls back cleanly to exact store_sequence fencing.
  const view1 = serviceView();
  view1.coordination.store_sequence = 30;
  let strippedPlanGets = 0;
  let strippedInmHeaders = 0;
  const hs = serviceHarness((url, _, options) => {
    if (options.headers && options.headers['If-None-Match']) strippedInmHeaders++;
    if (url === planUrl) {
      strippedPlanGets++;
      return response(view1, 200, {}); // No ETag, no X-Plan-Fence!
    }
    if (url.startsWith('/api/plans/service-plan/coordination')) {
      return response({
        plan_id: view1.plan_id, revision: view1.metadata.revision, store_sequence: view1.coordination.store_sequence,
        items: [], next_cursor: null, total_counts: view1.coordination.total_counts
      }, 200, {});
    }
    if (url.startsWith('/api/plans/service-plan/events')) return response({events: []}, 200, {});
    if (url === '/api/plans/service-plan/recovery-warnings') {
      return response({
        metadata: view1.metadata, store_sequence: view1.coordination.store_sequence,
        observed_at: view1.published_at, threshold_seconds: 900, overdue: [], unassessable_activity: []
      }, 200, {});
    }
    throw new Error('Unexpected stripped-header URL ' + url);
  }, {setup: planSetup});
  await hs.settle();
  assert.equal(hs.el('conn-label').textContent, 'Connected');
  assert.equal(strippedPlanGets, 2);
  assert.equal(strippedInmHeaders, 0);

  // Advance store_sequence and poll again without headers: still succeeds cleanly without sending If-None-Match.
  view1.coordination.store_sequence = 31;
  await hs.tick();
  assert.equal(hs.el('conn-label').textContent, 'Connected');
  assert.equal(hs.el('published-state').dataset.storeSequence, '31');
  assert.equal(strippedInmHeaders, 0);
  assert.deepEqual(hs.errors, []);

  // 2. Proxy strips X-Plan-Fence on /recovery-warnings during a 304 tick after Plan B advances store_sequence:
  //    client detects conflict, clears cached ETag/fence, retries unconditionally (200), and stays connected!
  const view2 = serviceView();
  view2.coordination.store_sequence = 40;
  let seq2 = 40;
  let stripWarnFence = false;
  let plan200AfterStrip = 0;
  const etag2 = 'W/"proxy-warn-v1"';
  const fence2 = 'proxy-fence-v1';
  const hw = serviceHarness((url, _, options) => {
    const inm = options.headers && options.headers['If-None-Match'];
    if (url === planUrl) {
      if (inm === etag2) return response(null, 304, {etag: etag2, 'x-plan-fence': fence2});
      if (stripWarnFence) plan200AfterStrip++;
      const snap = JSON.parse(JSON.stringify(view2));
      snap.coordination.store_sequence = seq2;
      return response(snap, 200, {etag: etag2, 'x-plan-fence': fence2});
    }
    if (url.startsWith('/api/plans/service-plan/coordination')) {
      return response({
        plan_id: view2.plan_id, revision: view2.metadata.revision, store_sequence: seq2,
        items: [{kind: 'attempt', value: {
          attempt_id: 'att-w', step_id: 'a', assignee: 'worker-a', state: 'active', version: 1,
          definition_version: 'v1', last_activity: view2.published_at, recovery_required: false
        }}],
        next_cursor: null, total_counts: {...view2.coordination.total_counts, recorded_nonstale_live_attempts: 1}
      }, 200, {'x-plan-fence': fence2});
    }
    if (url.startsWith('/api/plans/service-plan/events')) return response({events: []}, 200, {'x-plan-fence': fence2});
    if (url === '/api/plans/service-plan/recovery-warnings') {
      return response({
        metadata: view2.metadata, store_sequence: seq2,
        observed_at: view2.published_at, threshold_seconds: 900, overdue: [], unassessable_activity: []
      }, 200, stripWarnFence ? {} : {'x-plan-fence': fence2});
    }
    throw new Error('Unexpected warn-strip URL ' + url);
  }, {setup: planSetup});
  await hw.settle();
  assert.equal(hw.el('conn-label').textContent, 'Connected');

  // Plan B advances global store_sequence while proxy strips X-Plan-Fence on /recovery-warnings.
  seq2 = 41;
  stripWarnFence = true;
  await hw.tick();
  assert.equal(plan200AfterStrip, 1, 'Stripped warning fence mismatch must trigger clean 200 retry');
  assert.equal(hw.el('conn-label').textContent, 'Connected');
  assert.equal(hw.el('published-state').dataset.storeSequence, '41');
  assert.equal(hw.el('recovery-warnings').dataset.status, 'current');
  assert.deepEqual(hw.errors, []);

  // 3. Malformed ETag & X-Plan-Fence headers are ignored (never echoed into If-None-Match), and
  //    mismatched-opaque / unsolicited 304 responses are safely rejected without corrupting state.
  const view3 = serviceView();
  view3.coordination.store_sequence = 50;
  let mode3 = 'malformed';
  let sawBadInm = false;
  let recovered200 = 0;
  const hm = serviceHarness((url, _, options) => {
    const inm = options.headers && options.headers['If-None-Match'];
    if (inm && !/^(?:W\/)?"[\x21\x23-\x7e\x80-\xff]*"$/.test(inm)) sawBadInm = true;
    if (url === planUrl) {
      if (mode3 === 'malformed') {
        return response(view3, 200, {etag: 'unquoted-bad-etag', 'x-plan-fence': 'bad fence with spaces'});
      }
      if (mode3 === 'unsolicited-304') {
        return response(null, 304, {etag: 'W/"should-not-trust"'});
      }
      if (mode3 === 'valid-etag') {
        if (inm === 'W/"good-etag"') return response(null, 304, {etag: 'W/"good-etag"', 'x-plan-fence': 'good-fence'});
        return response(view3, 200, {etag: 'W/"good-etag"', 'x-plan-fence': 'good-fence'});
      }
      if (mode3 === 'mismatched-304') {
        if (inm) return response(null, 304, {etag: 'W/"different-opaque-tag"', 'x-plan-fence': 'good-fence'});
        recovered200++;
        return response(view3, 200, {etag: 'W/"recovered-etag"', 'x-plan-fence': 'good-fence'});
      }
    }
    if (url.startsWith('/api/plans/service-plan/coordination')) {
      return response({
        plan_id: view3.plan_id, revision: view3.metadata.revision, store_sequence: view3.coordination.store_sequence,
        items: [], next_cursor: null, total_counts: view3.coordination.total_counts
      }, 200, mode3 === 'malformed' ? {'x-plan-fence': 'bad\r\nfence'} : {'x-plan-fence': 'good-fence'});
    }
    if (url.startsWith('/api/plans/service-plan/events')) {
      return response({events: []}, 200, {'x-plan-fence': 'good-fence'});
    }
    if (url === '/api/plans/service-plan/recovery-warnings') {
      return response({
        metadata: view3.metadata, store_sequence: view3.coordination.store_sequence,
        observed_at: view3.published_at, threshold_seconds: 900, overdue: [], unassessable_activity: []
      }, 200, {'x-plan-fence': 'good-fence'});
    }
    throw new Error('Unexpected malformed-header URL ' + url);
  }, {setup: planSetup});
  await hm.settle();
  assert.equal(hm.el('conn-label').textContent, 'Connected');
  assert.equal(sawBadInm, false, 'Malformed ETag must never be echoed in If-None-Match');

  // Unsolicited 304 (when no ETag was cached) must be rejected as offline, never trusted!
  mode3 = 'unsolicited-304';
  await hm.tick();
  assert.equal(hm.el('conn-label').textContent, 'Offline');

  // Establish a valid cached ETag, then inject a mismatched-opaque 304: must conflict, clear ETag, and recover on retry!
  mode3 = 'valid-etag';
  await hm.tick();
  assert.equal(hm.el('conn-label').textContent, 'Connected');
  mode3 = 'mismatched-304';
  await hm.tick();
  assert.equal(recovered200, 1, 'Mismatched-opaque 304 must clear ETag and recover with unconditional 200');
  assert.equal(hm.el('conn-label').textContent, 'Connected');
  assert.equal(sawBadInm, false);
  assert.deepEqual(hm.errors, []);

  // 4. Compact index also rejects malformed ETags, unsolicited 304, and mismatched-opaque 304 safely.
  const compactUrl = '/api/plan-index?tab=open&limit=2';
  const compactPage = {
    plans: [{
      plan_id: 'idx-proxy-1', objective: 'Proxy compact plan', status: 'running', revision: 1,
      published_at: '2026-10-06T12:00:00Z', dashboard_url: 'http://127.0.0.1:8790/plans/idx-proxy-1',
      generation: 'g-proxy', ownership_version: 1, paused: false
    }],
    tab: 'open', counts: {open: 1, completed: 0, archived: 0},
    next_cursor: null, previous_cursor: null, epoch: 'epoch-1',
    collection_fence: {count: 1, max_rowid: 1}, store_sequence: 10
  };
  let idxMode = 'malformed';
  let idxSawInm = false;
  let idxRecovered = 0;
  const hi = serviceHarness((url, _, options) => {
    assert.equal(url, compactUrl);
    const inm = options.headers && options.headers['If-None-Match'];
    if (inm) idxSawInm = true;
    if (idxMode === 'malformed') return response(compactPage, 200, {etag: '*'});
    if (idxMode === 'valid') return response(compactPage, 200, {etag: '"idx-good-1"'});
    if (idxMode === 'mismatched-304') return response(null, 304, {etag: '"idx-other-9"'});
    if (idxMode === 'recover') {
      assert.equal(inm, undefined, 'Mismatched 304 must clear compactIndexEtag before next poll');
      idxRecovered++;
      return response(compactPage, 200, {etag: '"idx-good-2"'});
    }
    throw new Error('Unexpected idxMode ' + idxMode);
  }, {
    plansUrl: compactUrl,
    setup: ({el, body}) => {
      body.dataset.planTab = 'open';
      const header = new Element('header');
      header.appendChild(el('reconnect-banner'));
      body.appendChild(header);
      body.appendChild(el('plan-list'));
    }
  });
  await hi.settle();
  assert.equal(hi.el('conn-label').textContent, 'Connected');
  await hi.tick();
  assert.equal(idxSawInm, false, 'Malformed wildcard ETag "*" must never be stored or sent in If-None-Match');

  idxMode = 'valid';
  await hi.tick();
  idxMode = 'mismatched-304';
  await hi.tick();
  assert.equal(hi.el('conn-label').textContent, 'Offline');
  idxMode = 'recover';
  await hi.tick();
  assert.equal(idxRecovered, 1);
  assert.equal(hi.el('conn-label').textContent, 'Connected');
  assert.deepEqual(hi.errors, []);
  console.log('Proxy-stripped and malformed header fallback regressions passed');
}

function testEvaluatePlanUpdateFastPath() {
  let parseCount = 0;
  const OrigJSON = JSON;
  const sandbox = {
    module: {exports: {}},
    JSON: {
      parse(...args) { parseCount++; return OrigJSON.parse(...args); },
      stringify: OrigJSON.stringify.bind(OrigJSON)
    }
  };
  sandbox.exports = sandbox.module.exports;
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../assets/dashboard/app.js'), 'utf8'), sandbox);
  const {evaluatePlanUpdate} = sandbox.module.exports;

  const v2Plan = {
    schemaVersion: 2, generation: 'gen-fast', revision: 1, taskId: 'task-fast',
    objective: 'Fast path check', status: 'running', executionMode: 'complete-task',
    nextStepId: 's1', changeSummary: 'Initial', updatedAt: '2026-10-03T10:00:00Z',
    scope: {mode: 'complete-task', sinceRevision: 1, baseline: [], claimed: null},
    steps: [{id: 's1', title: 'S1', status: 'in-progress', dependsOn: [], check: 'C', evidence: []}],
    history: [{revision: 1, timestamp: '2026-10-03T10:00:00Z', summary: 'Initial'}]
  };
  const rawV2 = OrigJSON.stringify(v2Plan);
  const rInit = evaluatePlanUpdate(rawV2, null);
  assert.equal(rInit.accept, true);
  assert.equal(rInit.reason, 'initial');
  assert.equal(parseCount, 1);

  const state = {currentPlan: rInit.plan, lastRawText: rawV2, consistencyWarning: false, availabilityWarning: true};
  for (let i = 0; i < 5; i++) {
    const rReplay = evaluatePlanUpdate(rawV2, state);
    assert.equal(rReplay.accept, false);
    assert.equal(rReplay.plan, rInit.plan);
    assert.equal(rReplay.rawText, rawV2);
    assert.equal(rReplay.clearAvailability, true);
    assert.equal(rReplay.keepConsistency, true);
    assert.equal(rReplay.reason, 'identical');
    assert.deepEqual(Object.keys(rReplay).sort(),
      ['accept', 'clearAvailability', 'keepConsistency', 'plan', 'rawText', 'reason']);
  }
  assert.equal(parseCount, 1, 'Identical SSE replays must short-circuit without calling JSON.parse');

  // Conflicting bytes must not evict the accepted payload from the fast-path cache.
  const conflicting = OrigJSON.stringify({...v2Plan, objective: 'Conflicting bytes'});
  const rConflict = evaluatePlanUpdate(conflicting, state);
  assert.equal(rConflict.accept, false);
  assert.equal(rConflict.consistencyWarning, true);
  assert.equal(rConflict.reason, 'equal_key_changed_bytes');
  const parsesAfterConflict = parseCount;
  const rReplayAfterConflict = evaluatePlanUpdate(rawV2, state);
  assert.equal(rReplayAfterConflict.reason, 'identical');
  assert.equal(parseCount, parsesAfterConflict, 'Cached accepted payload survives conflicting events');

  // Synthetic state mismatch (currentPlan.revision !== cached raw revision) must NOT falsely hit identical.
  const rSyntheticRollback = evaluatePlanUpdate(rawV2, {currentPlan: {...v2Plan, revision: 2}, lastRawText: rawV2});
  assert.equal(rSyntheticRollback.accept, false);
  assert.equal(rSyntheticRollback.consistencyWarning, true);
  assert.equal(rSyntheticRollback.reason, 'rollback');

  // Identical v1 replay also takes the O(1) fast path without JSON.parse.
  const v1Plan = {
    schemaVersion: 1, revision: 1, taskId: 'task-v1', objective: 'V1 fast path',
    status: 'planning', executionMode: 'first-step', nextStepId: 'a',
    changeSummary: 'Init', updatedAt: '2026-10-03T10:00:00Z',
    steps: [{id: 'a', title: 'A', status: 'pending', dependsOn: [], check: 'C', evidence: []}],
    history: [{revision: 1, timestamp: '2026-10-03T10:00:00Z', summary: 'Init'}]
  };
  const rawV1 = OrigJSON.stringify(v1Plan);
  const rV1Init = evaluatePlanUpdate(rawV1, null);
  assert.equal(rV1Init.accept, true);
  const parsesBeforeV1Replay = parseCount;
  const rV1Replay = evaluatePlanUpdate(rawV1, {currentPlan: rV1Init.plan, lastRawText: rawV1});
  assert.equal(rV1Replay.reason, 'identical');
  assert.equal(rV1Replay.plan, rV1Init.plan);
  assert.equal(parseCount, parsesBeforeV1Replay, 'Identical v1 replays must not re-parse');

  console.log('evaluatePlanUpdate O(1) identical replay fast-path regressions passed');
}

function createPerfLegacyHarness({enableResizeObserver = false, enableRaf = false} = {}) {
  const elements = new Map();
  const el = id => { if (!elements.has(id)) elements.set(id, new Element(id === 'graph-svg' ? 'svg' : 'div')); return elements.get(id); };
  const counts = {htmlCreates: 0, svgCreates: 0, svgPathCreates: 0};
  let source = null;
  class MockEventSource {
    constructor(url) { assert.equal(url, '/events'); this.readyState = 1; this.listeners = {}; source = this; }
    addEventListener(name, fn) { this.listeners[name] = fn; }
    send(name, data) { this.listeners[name]({data}); }
  }
  const observers = [];
  class MockResizeObserver {
    constructor(cb) { this.cb = cb; this.targets = []; observers.push(this); }
    observe(target) { this.targets.push(target); }
    trigger(width) {
      for (const target of this.targets) {
        if (width !== undefined) target.clientWidth = width;
        this.cb([{target, contentRect: {width: target.clientWidth, height: 600}}]);
      }
    }
  }
  let rafQueue = [];
  let rafSeq = 0;
  const requestAnimationFrame = fn => { const id = ++rafSeq; rafQueue.push({id, fn}); return id; };
  const cancelAnimationFrame = id => { rafQueue = rafQueue.filter(item => item.id !== id); };
  const flushRaf = () => {
    const batch = rafQueue;
    rafQueue = [];
    for (const item of batch) item.fn(0);
    return batch.length;
  };
  let now = Date.parse('2026-10-03T10:00:00Z');
  class Clock extends Date { constructor(...args) { super(...(args.length ? args : [now])); } static now() { return now; } }
  const intervals = [], timeouts = [], errors = [];
  const context = {
    document: {
      body: {dataset: {mode: 'legacy'}}, readyState: 'complete', getElementById: el,
      createElement: tag => { counts.htmlCreates++; return new Element(tag); },
      createElementNS: (_, tag) => {
        counts.svgCreates++;
        if (tag === 'path') counts.svgPathCreates++;
        return new Element(tag);
      }
    },
    EventSource: MockEventSource,
    Date: Clock,
    console: {error: (...args) => errors.push(args)},
    setInterval: (fn, delay) => { assert.equal(delay, 1000); intervals.push(fn); return intervals.length; },
    setTimeout: fn => { timeouts.push(fn); return timeouts.length; },
    clearTimeout: () => {}
  };
  if (enableResizeObserver) context.ResizeObserver = MockResizeObserver;
  if (enableRaf) {
    context.requestAnimationFrame = requestAnimationFrame;
    context.cancelAnimationFrame = cancelAnimationFrame;
  }
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../assets/dashboard/app.js'), 'utf8'), context);
  source.onopen();
  const send = plan => source.send('plan', typeof plan === 'string' ? plan : JSON.stringify(plan));
  const resetCounts = () => { counts.htmlCreates = counts.svgCreates = counts.svgPathCreates = 0; };
  return {el, counts, resetCounts, send, source, observers, flushRaf, intervals, timeouts, errors, setNow: v => { now = v; }};
}

function testIncrementalDagSvgAndNodes() {
  const h = createPerfLegacyHarness();
  const mkStep = (id, status, dependsOn = []) => ({
    id, title: 'Step ' + id, status, dependsOn, check: 'Check ' + id, evidence: []
  });
  const basePlan = {
    schemaVersion: 2, generation: 'g-dag', revision: 1, taskId: 'dag-task',
    objective: 'DAG reuse test', status: 'running', executionMode: 'complete-task',
    nextStepId: 'A', changeSummary: 'Initial', updatedAt: '2026-10-03T10:00:00Z',
    scope: {mode: 'complete-task', sinceRevision: 1, baseline: [], claimed: null},
    steps: [
      mkStep('A', 'in-progress', []),
      mkStep('B', 'pending', ['A']),
      mkStep('C', 'pending', ['B']),
      mkStep('D', 'pending', ['A'])
    ],
    history: [{revision: 1, timestamp: '2026-10-03T10:00:00Z', summary: 'Initial'}]
  };
  h.send(basePlan);
  const initialEdges = h.el('graph-svg').querySelectorAll('.edge-path');
  assert.equal(initialEdges.length, 3);
  const initialNodes = new Map(h.el('graph-nodes').children.map(n => [n.querySelector('.node-id').textContent, n]));
  assert.equal(initialNodes.size, 4);

  // Status-only update: A -> complete, B -> in-progress (0 edge SVG creates!)
  h.resetCounts();
  const rev2 = {
    ...basePlan, revision: 2, nextStepId: 'B', changeSummary: 'Advance to B',
    updatedAt: '2026-10-03T10:00:10Z',
    steps: [
      mkStep('A', 'complete', []),
      mkStep('B', 'in-progress', ['A']),
      mkStep('C', 'pending', ['B']),
      mkStep('D', 'pending', ['A'])
    ],
    history: [...basePlan.history, {revision: 2, timestamp: '2026-10-03T10:00:10Z', summary: 'Advance to B'}]
  };
  h.send(rev2);
  const afterStatusEdges = h.el('graph-svg').querySelectorAll('.edge-path');
  assert.equal(afterStatusEdges.length, 3);
  for (let i = 0; i < 3; i++) {
    assert.equal(afterStatusEdges[i], initialEdges[i], 'Status-only update must reuse SVG edge ' + i);
  }
  assert.equal(h.el('graph-svg').querySelectorAll('.edge-path--active').length, 1);
  assert.equal(h.el('graph-svg').querySelectorAll('.edge-path--complete').length, 1);
  assert.equal(afterStatusEdges[0].getAttribute('marker-end'), 'url(#arrow-active)'); // A -> B
  assert.equal(afterStatusEdges[1].getAttribute('marker-end'), 'url(#arrow-default)'); // B -> C
  assert.equal(afterStatusEdges[2].getAttribute('marker-end'), 'url(#arrow-complete)'); // A -> D

  assert.ok(initialNodes.get('A').classList.contains('step-node--changed'));
  assert.ok(initialNodes.get('B').classList.contains('step-node--changed'));
  assert.ok(!initialNodes.get('C').classList.contains('step-node--changed'));
  assert.ok(!initialNodes.get('D').classList.contains('step-node--changed'));
  assert.ok(initialNodes.get('B').classList.contains('step-node--next'));
  assert.equal(initialNodes.get('B').querySelector('.node-next-badge').hidden, false);
  assert.equal(initialNodes.get('A').querySelector('.node-next-badge').hidden, true);

  // Topology change: remove B->C, retire D, add E depending on C
  const edgeAB = initialEdges[0];
  const edgeBC = initialEdges[1];
  const edgeAD = initialEdges[2];
  const rev3 = {
    ...rev2, revision: 3, changeSummary: 'Replan topology', updatedAt: '2026-10-03T10:00:20Z',
    steps: [
      mkStep('A', 'complete', []),
      mkStep('B', 'in-progress', ['A']),
      mkStep('C', 'pending', []),
      {...mkStep('D', 'retired', ['A']), retiredReason: 'Replaced by E'},
      mkStep('E', 'pending', ['C'])
    ],
    history: [...rev2.history, {revision: 3, timestamp: '2026-10-03T10:00:20Z', summary: 'Replan topology'}]
  };
  h.send(rev3);
  const afterTopoEdges = h.el('graph-svg').querySelectorAll('.edge-path');
  assert.equal(afterTopoEdges.length, 2);
  assert.ok(afterTopoEdges.includes(edgeAB), 'Surviving edge A->B is reused across topology change');
  assert.equal(edgeBC.parent, null, 'Removed edge B->C must be detached');
  assert.equal(edgeAD.parent, null, 'Edge to retired step D must be detached');
  assert.equal(h.el('graph-nodes').children.length, 4);
  assert.equal(h.el('retired-count').textContent, '1');
  assert.deepEqual(h.errors, []);
  console.log('Keyed SVG edge pool, status-only reuse, and topology update regressions passed');
}

function testIncrementalHistoryAndDetails() {
  const h = createPerfLegacyHarness();
  const baseMs = Date.parse('2026-10-03T10:00:00Z');
  const mkHist = (start, end) => Array.from({length: end - start + 1}, (_, i) => ({
    revision: start + i,
    timestamp: new Date(baseMs + (start + i) * 1000).toISOString(),
    summary: `Rev entry ${start + i}`
  }));
  const plan = {
    schemaVersion: 2, generation: 'g-hd', revision: 100, taskId: 'hd-task',
    objective: 'History and details incremental check', status: 'running', executionMode: 'complete-task',
    nextStepId: 'C', changeSummary: 'Rev 100', updatedAt: new Date(baseMs + 100000).toISOString(),
    scope: {mode: 'complete-task', sinceRevision: 1, baseline: [], claimed: null},
    steps: [
      {id: 'A', title: 'Step A', status: 'pending', dependsOn: [], check: 'Check A', evidence: []},
      {id: 'B', title: 'Step B', status: 'pending', dependsOn: [], check: 'Check B', evidence: []},
      {id: 'C', title: 'Step C', status: 'in-progress', dependsOn: ['A', 'B'], check: 'Check C', evidence: ['ev-0', 'ev-1']},
      {id: 'D', title: 'Step D', status: 'complete', dependsOn: [], check: 'Check D', evidence: []}
    ],
    history: mkHist(1, 100)
  };
  h.send(plan);

  const histNodesBefore = [...h.el('history-list').children];
  assert.equal(histNodesBefore.length, 100);
  assert.equal(histNodesBefore[0].querySelector('.history-rev').textContent, 'Rev #100');
  assert.equal(histNodesBefore[99].querySelector('.history-rev').textContent, 'Rev #1');
  const depBtnsBefore = h.el('details-container').querySelectorAll('.dep-tag');
  assert.equal(depBtnsBefore.length, 2);
  const evItemsBefore = h.el('details-container').querySelectorAll('.evidence-item');
  assert.equal(evItemsBefore.length, 2);

  // Slide history > 100 AND update/append evidence on selected step C (prerequisites unchanged)
  h.resetCounts();
  const rev101 = {
    ...plan, revision: 101, updatedAt: new Date(baseMs + 101000).toISOString(),
    steps: [
      plan.steps[0], plan.steps[1],
      {...plan.steps[2], evidence: ['ev-0', 'ev-1-edited', 'ev-2']},
      plan.steps[3]
    ],
    history: mkHist(2, 101)
  };
  h.send(rev101);
  assert.equal(h.counts.svgCreates, 0, 'Evidence-only update must not recreate prerequisite SVG badges');
  const histAfter101 = h.el('history-list').children;
  assert.equal(histAfter101.length, 100);
  assert.match(histAfter101[0].textContent, /Rev #101/);
  assert.equal(histNodesBefore[99].parent, null, 'Evicted oldest history item must be detached');
  for (let i = 0; i < 99; i++) {
    assert.equal(histAfter101[i + 1], histNodesBefore[i], 'Sliding history must reuse existing DOM item ' + i);
  }
  const depBtnsAfterEv = h.el('details-container').querySelectorAll('.dep-tag');
  assert.equal(depBtnsAfterEv[0], depBtnsBefore[0], 'Prerequisite button A must not be recreated on evidence update');
  assert.equal(depBtnsAfterEv[1], depBtnsBefore[1], 'Prerequisite button B must not be recreated on evidence update');
  const evItemsAfter = h.el('details-container').querySelectorAll('.evidence-item');
  assert.equal(evItemsAfter.length, 3);
  assert.equal(evItemsAfter[0], evItemsBefore[0], 'Unchanged evidence item 0 reused');
  assert.equal(evItemsAfter[1], evItemsBefore[1], 'Edited evidence item 1 patched in place');
  assert.match(evItemsAfter[1].textContent, /ev-1-edited/);
  assert.match(evItemsAfter[2].textContent, /ev-2/);

  // Relative timestamp interval updates incrementally prepended history items
  h.setNow(baseMs + 120000);
  h.intervals[0]();
  assert.equal(histAfter101[0].querySelector('.history-time').textContent, '19s ago');

  // Prerequisite status change refreshes badge in place without recreating dep-tag buttons
  const rev102 = {
    ...rev101, revision: 102, updatedAt: new Date(baseMs + 102000).toISOString(),
    steps: [
      {...rev101.steps[0], status: 'complete'},
      rev101.steps[1],
      rev101.steps[2],
      rev101.steps[3]
    ],
    history: mkHist(3, 102)
  };
  h.send(rev102);
  const depBtnsAfterStatus = h.el('details-container').querySelectorAll('.dep-tag');
  assert.equal(depBtnsAfterStatus[0], depBtnsBefore[0], 'Prerequisite button A reused on status flip');
  assert.equal(depBtnsAfterStatus[1], depBtnsBefore[1], 'Prerequisite button B reused on status flip');
  assert.equal(depBtnsAfterStatus[0].getAttribute('aria-label'), 'Jump to prerequisite step A (Complete)');
  assert.equal(depBtnsAfterStatus[1].getAttribute('aria-label'), 'Jump to prerequisite step B (Pending)');

  // Prerequisite dependency list change refreshes buttons cleanly, and non-monotonic history resets cleanly
  const rev103 = {
    ...rev102, revision: 103, updatedAt: new Date(baseMs + 103000).toISOString(),
    steps: [
      rev102.steps[0], rev102.steps[1],
      {...rev102.steps[2], dependsOn: ['A', 'D'], evidence: []},
      rev102.steps[3]
    ],
    history: [
      {revision: 90, timestamp: new Date(baseMs + 90000).toISOString(), summary: 'Reset base'},
      {revision: 103, timestamp: new Date(baseMs + 103000).toISOString(), summary: 'Reset latest'}
    ]
  };
  h.send(rev103);
  const depIds = h.el('details-container').querySelectorAll('.dep-tag-id').map(n => n.textContent);
  assert.deepEqual(depIds, ['A', 'D']);
  assert.match(h.el('details-container').textContent, /Awaiting step verification/);
  assert.equal(h.el('history-list').children.length, 2);
  assert.match(h.el('history-list').children[0].textContent, /Rev #103.*Reset latest/);
  assert.match(h.el('history-list').children[1].textContent, /Rev #90.*Reset base/);
  assert.deepEqual(h.errors, []);
  console.log('Incremental renderHistory and O(N) renderDetails regressions passed');
}

async function testKeyedRoadmapNodeIdentityAndFocus() {
  {
    const view = serviceView();
    const a = roadmapStep('a', 'First', 'complete');
    const b = roadmapStep('b', 'Second', 'complete');
    const c = roadmapStep('c', 'Third', 'pending');
    view.ready_step_ids = ['c'];
    roadmapScope(view, [a, b, c], [], 'c');
    const {h, state} = roadmapFixture(view);
    await h.settle();
    h.el('roadmap-completed').open = true;
    const completed = h.el('roadmap-completed-list');
    const [first, second] = completed.children;
    const button = second.querySelector('button');
    button.focus();
    let interrupted = false;
    const remove = completed.removeChild.bind(completed);
    completed.removeChild = child => {
      if (child.contains(h.context.document.activeElement)) {
        h.context.document.activeElement = h.body;
        interrupted = true;
      }
      return remove(child);
    };
    state.view.metadata.revision = state.view.legacy_snapshot.revision = state.view.coordination.store_sequence = 2;
    roadmapScope(state.view, [{...a, status: 'in-progress'}, b, c], [], 'a');
    await h.tick();
    assert.equal(h.el('roadmap-list').children[0], first);
    assert.equal(completed.children[0], second);
    assert.equal(interrupted, false, 'Reopening a sibling must not detach a focused completed row');
    assert.equal(h.context.document.activeElement, button);
    assert.deepEqual(h.errors, []);
  }

  const initial = serviceView();
  initial.status = initial.legacy_snapshot.status = 'running';
  const s1 = roadmapStep('s1', 'Stage one', 'in-progress');
  const s2 = roadmapStep('s2', 'Stage two', 'pending', ['s1']);
  const outline = [{stage_id: 's3', title: 'Provisional stage three', dependencies: ['s2'], condition: 'Stage two done'}];
  roadmapScope(initial, [s1, s2], outline, 's1');
  initial.ready_step_ids = [];
  const {h, state} = roadmapFixture(initial);
  await h.settle();

  const list = h.el('roadmap-list');
  const [row1, row2, row3] = list.children;
  const btn1 = row1.querySelector('button');
  const btn2 = row2.querySelector('button');
  btn1.focus();
  assert.equal(h.context.document.activeElement, btn1);

  // Flip readiness on stage 2: every row & button must stay the exact same DOM node and focus must stay intact
  state.view.ready_step_ids = ['s2'];
  state.view.coordination.store_sequence = 2;
  await h.tick();
  assert.equal(list.children[0], row1, 'Row 1 DOM node preserved across readiness flip');
  assert.equal(list.children[1], row2, 'Row 2 DOM node preserved across readiness flip');
  assert.equal(list.children[2], row3, 'Provisional row 3 DOM node preserved across readiness flip');
  assert.equal(list.children[0].querySelector('button'), btn1);
  assert.equal(list.children[1].querySelector('button'), btn2);
  assert.equal(row2.querySelector('.badge').textContent, 'Ready');
  assert.ok(row2.classList.contains('roadmap-stage--ready'));
  assert.equal(h.context.document.activeElement, btn1, 'Focus stays on exact same button node');

  // Complete stage 1: same <li> moves cleanly to roadmap-completed-list while remaining rows stay attached
  state.view.metadata.revision = state.view.legacy_snapshot.revision = state.view.coordination.store_sequence = 3;
  roadmapScope(state.view, [{...s1, status: 'complete'}, {...s2, status: 'in-progress'}], outline, 's2');
  state.view.ready_step_ids = [];
  await h.tick();
  assert.equal(h.el('roadmap-completed-list').children[0], row1, 'Completed stage reuses exact <li> node');
  assert.equal(list.children[0], row2, 'Remaining active stage reuses exact <li> node');
  assert.equal(list.children[1], row3, 'Provisional stage reuses exact <li> node');

  // Promote provisional stage s3 to concrete step: reuses <li> and upgrades title to interactive button
  state.view.metadata.revision = state.view.legacy_snapshot.revision = state.view.coordination.store_sequence = 4;
  roadmapScope(state.view, [
    {...s1, status: 'complete'}, {...s2, status: 'in-progress'},
    roadmapStep('s3', 'Concrete stage three', 'pending', ['s2'])
  ], [], 's2');
  await h.tick();
  assert.equal(list.children[1], row3, 'Promoted stage reuses exact <li> node');
  assert.equal(row3.querySelector('button').textContent, 'Concrete stage three');
  assert.equal(row3.querySelector('.badge').textContent, 'Waiting');
  assert.equal(row3.querySelectorAll('dd').length, 1, 'Condition row removed on promotion to concrete step');

  // Preserve focused button identity when updating another stage and during simultaneous bidirectional moves
  const btn3 = row3.querySelector('button');
  btn3.focus();
  assert.equal(h.context.document.activeElement, btn3);
  state.view.metadata.revision = state.view.legacy_snapshot.revision = state.view.coordination.store_sequence = 5;
  roadmapScope(state.view, [
    {...s1, status: 'in-progress'},
    {...s2, status: 'complete'},
    roadmapStep('s3', 'Concrete stage three', 'pending', ['s2'])
  ], [], 's1');
  state.events.push({...event(2), plan_revision: 5, kind: 'revise_plan', payload: {summary: 'Reopened stage one'}});
  await h.tick();
  assert.equal(list.children[0], row1, 'Reopened stage s1 moves back to active list reusing exact <li>');
  assert.equal(list.children[1], row3, 'Stage s3 stays in active list reusing exact <li>');
  assert.equal(h.el('roadmap-completed-list').children[0], row2, 'Completed stage s2 moves to completed list reusing exact <li>');
  assert.equal(h.context.document.activeElement, btn3, 'Focus stays on exact button node while other stages swap lists');
  assert.equal(h.el('roadmap-change').hidden, false);
  assert.equal(h.el('roadmap-change-revision').textContent, 'Latest plan change · Rev #5');
  assert.equal(h.el('roadmap-change-reason').textContent, 'Reopened stage one');

  // Appending ordinary worker events keeps the latest plan change intact
  state.view.coordination.store_sequence = 6;
  state.events.push({...event(3), kind: 'record_checkpoint'});
  await h.tick();
  assert.equal(h.el('roadmap-change').hidden, false);
  assert.equal(h.el('roadmap-change-reason').textContent, 'Reopened stage one');

  // Retiring/removing a stage cleanly detaches the removed <li> without recreating surviving rows
  state.view.metadata.revision = state.view.legacy_snapshot.revision = state.view.coordination.store_sequence = 7;
  roadmapScope(state.view, [
    {...s1, status: 'in-progress'},
    {...s2, status: 'retired', retiredReason: 'No longer needed'},
    roadmapStep('s3', 'Concrete stage three', 'pending', ['s1'])
  ], [], 's1');
  await h.tick();
  assert.equal(row2.parent, null, 'Removed stage <li> must be detached cleanly');
  assert.equal(h.el('roadmap-completed-list').children.length, 0);
  assert.equal(h.el('roadmap-completed').hidden, true);
  assert.equal(list.children[0], row1, 'Surviving active stage s1 keeps exact <li>');
  assert.equal(list.children[1], row3, 'Surviving active stage s3 keeps exact <li>');
  assert.equal(h.context.document.activeElement, btn3, 'Focus stays on surviving stage button after sibling removal');

  // Plan identity change rebuilds fresh roadmap rows and resets change banner cleanly
  state.view.metadata.epoch = 'epoch-roadmap-reset';
  state.events = [{...event(1), kind: 'create_plan', payload: {}}];
  state.view.coordination.store_sequence = 1;
  await h.tick();
  assert.notEqual(list.children[0], row1, 'Identity reset rebuilds fresh roadmap rows');
  assert.equal(h.el('roadmap-change').hidden, true, 'Identity reset clears stale roadmap change banner');
  assert.deepEqual(h.errors, []);
  console.log('Keyed renderRoadmap DOM identity, focus preservation, cleanup, and promotion regressions passed');
}

async function testServiceEventsWindowingAndReuse() {
  // 1. Boundary test: 250 events (unwindowed, no button) -> 251 events (windowed to latest 100 + button)
  const boundaryState = {view: serviceView(), eventCount: 250};
  boundaryState.view.coordination.store_sequence = 250;
  boundaryState.view.coordination.next_cursor = null;
  const hBoundary = serviceHarness(url => {
    if (url === '/api/plans/service-plan') return response(boundaryState.view);
    if (url.startsWith('/api/plans/service-plan/coordination')) {
      return response({plan_id: boundaryState.view.plan_id, revision: boundaryState.view.metadata.revision,
        store_sequence: boundaryState.view.coordination.store_sequence,
        total_counts: boundaryState.view.coordination.total_counts, items: [], next_cursor: null});
    }
    if (url.startsWith('/api/plans/service-plan/events')) {
      const after = Number(new URLSearchParams(url.split('?')[1]).get('after'));
      return response({events: Array.from(
        {length: Math.min(100, Math.max(0, boundaryState.eventCount - after))},
        (_, i) => event(after + i + 1)
      )});
    }
    assert.fail('Unexpected endpoint ' + url);
  }, {setup: ({el, body, context}) => {
    body.ownerDocument = context.document;
    body.appendChild(el('service-events'));
  }});
  await hBoundary.settle();

  const bList = hBoundary.el('service-events');
  assert.equal(bList.children.length, 250, '250 events render unwindowed with no button');
  assert.equal(bList.querySelector('button'), null, 'No Show older events button at 250 events');
  assert.equal(bList.children[0].dataset.eventSequence, '1', 'Oldest-first order starts at #1');
  assert.equal(bList.children[249].dataset.eventSequence, '250', 'Oldest-first order ends at #250');

  // Open event #200 before crossing the 250 -> 251 threshold
  const event200Details = eventDetails(hBoundary, 200);
  const event200Row = bList.children[199];
  event200Details.open = true;

  // Cross threshold to 251 events -> windowed to latest 100 (#152..#251) + control row
  boundaryState.eventCount = 251;
  boundaryState.view.coordination.store_sequence = 251;
  await hBoundary.tick();
  assert.equal(bList.children.length, 101, '251 events window to 100 rows + 1 load-more control');
  assert.equal(bList.querySelectorAll('details').length, 100, 'Exactly 100 event disclosures rendered');
  const controlRow = bList.children[0];
  assert.equal(controlRow.dataset.eventSequence, undefined, 'Load-more control must not carry data-event-sequence');
  const loadMoreBtn = controlRow.querySelector('button');
  assert.ok(loadMoreBtn, 'Load-more button rendered');
  assert.equal(loadMoreBtn.type, 'button');
  assert.equal(loadMoreBtn.getAttribute('aria-controls'), 'service-events');
  assert.equal(loadMoreBtn.textContent, 'Show older events (151 remaining)');
  assert.equal(bList.children[1].dataset.eventSequence, '152', 'Window starts at #152 (oldest-first)');
  assert.equal(bList.children[100].dataset.eventSequence, '251', 'Window ends at #251');
  assert.equal(eventDetails(hBoundary, 200), event200Details, 'Event #200 <details> reused across 250->251 transition');
  assert.equal(event200Details.open, true, 'Event #200 stays open across 250->251 transition');
  assert.equal(bList.children[200 - 152 + 1], event200Row, 'Event #200 <li> reused across transition');

  // Click "Show older events" with keyboard focus -> expands by +100 (51 remaining), keeps focus on button
  loadMoreBtn.focus();
  assert.equal(hBoundary.context.document.activeElement, loadMoreBtn);
  loadMoreBtn.listeners.click();
  assert.equal(bList.children.length, 201, 'First click expands to 200 events + 1 control');
  assert.equal(loadMoreBtn.textContent, 'Show older events (51 remaining)');
  assert.equal(bList.children[1].dataset.eventSequence, '52');
  assert.equal(bList.children[200].dataset.eventSequence, '251');
  assert.equal(eventDetails(hBoundary, 200), event200Details);
  assert.equal(event200Details.open, true);
  assert.equal(hBoundary.context.document.activeElement, loadMoreBtn, 'Focus stays on load-more button while more remain');

  // Second click (<= 100 remain: 51) reveals all remaining events, removes button, moves focus cleanly
  loadMoreBtn.listeners.click();
  assert.equal(bList.children.length, 251, 'Second click shows all 251 events');
  assert.equal(bList.querySelector('button'), null, 'Button removed once all events are visible');
  assert.equal(bList.children[0].dataset.eventSequence, '1');
  assert.equal(bList.children[250].dataset.eventSequence, '251');
  assert.equal(eventDetails(hBoundary, 200), event200Details);
  assert.equal(event200Details.open, true);
  assert.equal(hBoundary.context.document.activeElement, bList.children[0].querySelector('summary'),
    'Removing focused load-more button shifts focus to first newly revealed event summary');
  assert.deepEqual(hBoundary.errors, []);

  // 2. Large plan (600 events): bounded polling, open <details> reuse, batch expansion, and plan identity reset
  const largeState = {view: serviceView(), eventCount: 600};
  largeState.view.coordination.store_sequence = 600;
  largeState.view.coordination.next_cursor = null;
  const hLarge = serviceHarness(url => {
    if (url === '/api/plans/service-plan') return response(largeState.view);
    if (url.startsWith('/api/plans/service-plan/coordination')) {
      return response({plan_id: largeState.view.plan_id, revision: largeState.view.metadata.revision,
        store_sequence: largeState.view.coordination.store_sequence,
        total_counts: largeState.view.coordination.total_counts, items: [], next_cursor: null});
    }
    if (url.startsWith('/api/plans/service-plan/events')) {
      const after = Number(new URLSearchParams(url.split('?')[1]).get('after'));
      return response({events: Array.from(
        {length: Math.min(100, Math.max(0, largeState.eventCount - after))},
        (_, i) => event(after + i + 1)
      )});
    }
    assert.fail('Unexpected endpoint ' + url);
  }, {setup: ({el, body, context}) => {
    body.ownerDocument = context.document;
    body.appendChild(el('service-events'));
  }});
  await hLarge.settle();

  const lList = hLarge.el('service-events');
  assert.equal(lList.children.length, 101, '600 events window to latest 100 + 1 control');
  assert.equal(lList.querySelectorAll('details').length, 100);
  const largeBtn = lList.children[0].querySelector('button');
  assert.equal(largeBtn.textContent, 'Show older events (500 remaining)');
  assert.match(hLarge.el('events-summary').textContent, /600 committed events.*showing latest 100.*500 older hidden/);
  assert.equal(lList.children[1].dataset.eventSequence, '501');
  assert.equal(lList.children[100].dataset.eventSequence, '600');

  const row501 = lList.children[1];
  const row550 = lList.children[50];
  const details550 = eventDetails(hLarge, 550);
  details550.open = true;

  // Poll 5 new events one by one without expanding: DOM stays bounded at 101, evicted rows detach, #550 stays open
  for (let seq = 601; seq <= 605; seq++) {
    largeState.eventCount = seq;
    largeState.view.coordination.store_sequence = seq;
    await hLarge.tick();
    assert.equal(lList.children.length, 101, `Window stays bounded at 101 children after event #${seq}`);
    assert.equal(lList.querySelectorAll('details').length, 100);
    assert.equal(largeBtn.textContent, `Show older events (${seq - 100} remaining)`);
    assert.equal(lList.children[1].dataset.eventSequence, String(seq - 99));
    assert.equal(lList.children[100].dataset.eventSequence, String(seq));
    assert.equal(eventDetails(hLarge, 550), details550, `Event #550 <details> reused at #${seq}`);
    assert.equal(details550.open, true, `Event #550 remains open at #${seq}`);
    assert.equal(eventDetails(hLarge, seq).open, false, `New event #${seq} starts closed`);
  }
  assert.equal(row501.parent, null, 'Evicted out-of-window row #501 must be detached');
  assert.equal(lList.children[550 - 506 + 1], row550, 'In-window row #550 <li> reused across sliding polls');

  // Expand by +100 batches until all 605 events are revealed
  largeBtn.listeners.click();
  assert.equal(lList.children.length, 201);
  assert.equal(largeBtn.textContent, 'Show older events (405 remaining)');
  assert.equal(lList.children[1].dataset.eventSequence, '406');
  assert.equal(eventDetails(hLarge, 550), details550);
  assert.equal(details550.open, true);

  for (const expectedRemaining of [305, 205, 105, 5]) {
    largeBtn.listeners.click();
    assert.equal(largeBtn.textContent, `Show older events (${expectedRemaining} remaining)`);
  }
  largeBtn.listeners.click();
  assert.equal(lList.children.length, 605, 'All 605 events visible after exhausting remaining batches');
  assert.equal(lList.querySelector('button'), null, 'Button removed once all 605 events are shown');
  assert.equal(lList.children[0].dataset.eventSequence, '1');
  assert.equal(lList.children[604].dataset.eventSequence, '605');
  assert.equal(eventDetails(hLarge, 550), details550);
  assert.equal(details550.open, true);

  // Plan identity change (epoch) resets expanded window back to default 100 and clears open state
  largeState.view.metadata.epoch = 'epoch-reset-1';
  await hLarge.tick();
  assert.equal(lList.children.length, 101, 'Epoch change resets expanded window to latest 100 + control');
  assert.equal(lList.querySelectorAll('details').length, 100);
  assert.equal(lList.children[0].querySelector('button').textContent, 'Show older events (505 remaining)');
  assert.notEqual(eventDetails(hLarge, 550), details550, 'Epoch change creates fresh event <details>');
  assert.equal(eventDetails(hLarge, 550).open, false, 'Epoch change resets open state');

  // Expand once, then change plan generation -> resets expanded window back to default 100
  lList.children[0].querySelector('button').listeners.click();
  assert.equal(lList.children.length, 201);
  largeState.view.metadata.generation = largeState.view.legacy_snapshot.generation = 'generation-reset-2';
  await hLarge.tick();
  assert.equal(lList.children.length, 101, 'Generation change resets expanded window to latest 100 + control');
  assert.equal(lList.children[0].querySelector('button').textContent, 'Show older events (505 remaining)');
  assert.deepEqual(hLarge.errors, []);

  // 3. Native browser focus-loss regressions: removing a focused event row must not drop focus to document.body
  function focusDropEventsFixture(initialCount) {
    const state = {view: serviceView(), eventCount: initialCount};
    state.view.coordination.store_sequence = initialCount;
    state.view.coordination.next_cursor = null;
    let droppedFocus = null;
    const h = serviceHarness(url => {
      if (url === '/api/plans/service-plan') return response(state.view);
      if (url.startsWith('/api/plans/service-plan/coordination')) {
        return response({plan_id: state.view.plan_id, revision: state.view.metadata.revision,
          store_sequence: state.view.coordination.store_sequence,
          total_counts: state.view.coordination.total_counts, items: [], next_cursor: null});
      }
      if (url.startsWith('/api/plans/service-plan/events')) {
        const after = Number(new URLSearchParams(url.split('?')[1]).get('after'));
        return response({events: Array.from(
          {length: Math.min(100, Math.max(0, state.eventCount - after))},
          (_, i) => event(after + i + 1)
        )});
      }
      assert.fail('Unexpected endpoint ' + url);
    }, {setup: ({el, body, context}) => {
      const doc = context.document;
      body.ownerDocument = doc;
      const list = el('service-events');
      const remove = list.removeChild.bind(list);
      // Model Chromium dropping activeElement to document.body whenever a focused node/ancestor is removed.
      list.removeChild = child => {
        if (doc.activeElement && child.contains(doc.activeElement)) {
          droppedFocus = doc.activeElement;
          doc.activeElement = body;
        }
        return remove(child);
      };
      body.appendChild(list);
      body.appendChild(el('details-title'));
    }});
    return {h, state, droppedFocus: () => droppedFocus, resetDroppedFocus: () => { droppedFocus = null; }};
  }

  // Reading an open event keeps that payload visible until it closes.
  {
    const {h, state, droppedFocus} = focusDropEventsFixture(600);
    await h.settle();
    const list = h.el('service-events');
    const row = list.children[1];
    const details = eventDetails(h, 501);
    const summary = details.querySelector('summary');
    details.open = true;
    summary.focus();
    state.eventCount = state.view.coordination.store_sequence = 601;
    await h.tick();
    assert.ok(list.children[1] === row, 'An open event must stay attached as new events arrive');
    assert.equal(list.children[101].dataset.eventSequence, '601');
    assert.equal(details.open, true);
    assert.equal(h.context.document.activeElement, summary);
    assert.equal(droppedFocus(), null);
    details.open = false;
    state.eventCount = state.view.coordination.store_sequence = 602;
    await h.tick();
    assert.equal(row.parent, null);
    assert.equal(list.children.length, 101);
    assert.equal(list.children[1].dataset.eventSequence, '503');
    assert.equal(list.children[100].dataset.eventSequence, '602');
    assert.equal(h.context.document.activeElement, list.querySelector('button'));
    assert.deepEqual(h.errors, []);
  }

  // A long-lived open payload must not pin the closed events that follow it.
  {
    const {h, state, droppedFocus} = focusDropEventsFixture(600);
    await h.settle();
    const list = h.el('service-events');
    const button = list.querySelector('button');
    const first = eventDetails(h, 501);
    first.open = true;
    const summary = first.querySelector('summary');
    summary.focus();
    state.eventCount = state.view.coordination.store_sequence = 900;
    await h.tick();
    assert.equal(list.children.length, 102, 'Only the control, open event and latest 100 belong in the list');
    assert.equal(list.children[1].dataset.eventSequence, '501');
    assert.equal(list.children[2].dataset.eventSequence, '801');
    assert.equal(list.children[101].dataset.eventSequence, '900');
    assert.equal(button.textContent, 'Show older events (799 remaining)');
    assert.equal(eventDetails(h, 501), first);
    assert.equal(first.open, true);
    assert.equal(h.context.document.activeElement, summary);
    assert.equal(droppedFocus(), null);
    button.listeners.click();
    assert.equal(list.children.length, 202);
    assert.equal(list.children[2].dataset.eventSequence, '701');
    assert.equal(button.textContent, 'Show older events (699 remaining)');
    button.listeners.click();
    button.listeners.click();
    assert.equal(button.textContent, 'Show older events (499 remaining)');
    assert.equal(list.children[1].dataset.eventSequence, '500', 'A page reveals 100 hidden events, skipping open ones');
    assert.equal(eventDetails(h, 501), first);
    assert.equal(first.open, true);
    assert.equal(h.context.document.activeElement, summary);
    assert.equal(droppedFocus(), null);
    assert.deepEqual(h.errors, []);
  }

  // A partially expanded window keeps its oldest event across a multi-page append.
  {
    const {h, state, droppedFocus} = focusDropEventsFixture(305);
    await h.settle();
    const list = h.el('service-events');
    const button = list.querySelector('button');
    button.listeners.click();
    const edge = eventDetails(h, 106);
    // Explicit expansion alone keeps the boundary, even without an open disclosure.
    const summary = edge.querySelector('summary');
    summary.focus();
    state.eventCount = state.view.coordination.store_sequence = 410;
    await h.tick();
    assert.equal(button.textContent, 'Show older events (105 remaining)');
    assert.equal(list.children[1].dataset.eventSequence, '106');
    assert.equal(list.children[305].dataset.eventSequence, '410');
    assert.equal(eventDetails(h, 106), edge);
    assert.equal(edge.open, false);
    assert.equal(droppedFocus(), null);
    assert.equal(h.context.document.activeElement, summary);
    button.listeners.click();
    assert.equal(list.children[1].dataset.eventSequence, '6');
    assert.equal(button.textContent, 'Show older events (5 remaining)');
    assert.deepEqual(h.errors, []);
  }

  // Appending new events must preserve the history a reader explicitly revealed.
  {
    const {h, state, droppedFocus, resetDroppedFocus} = focusDropEventsFixture(300);
    await h.settle();
    const list = h.el('service-events');
    const btn = list.children[0].querySelector('button');
    assert.equal(btn.textContent, 'Show older events (200 remaining)');
    btn.focus();
    btn.listeners.click();
    assert.equal(btn.textContent, 'Show older events (100 remaining)');
    assert.equal(h.context.document.activeElement, btn);
    btn.listeners.click();
    assert.equal(list.children.length, 300);
    assert.equal(list.querySelector('button'), null);
    assert.equal(droppedFocus(), btn, 'Removing exhausted load-more control triggers native focus drop');
    const row1 = list.children[0];
    const details1 = eventDetails(h, 1);
    const summary1 = details1.querySelector('summary');
    assert.equal(h.context.document.activeElement, summary1, 'Final click focuses event #1 summary');

    details1.open = true;
    resetDroppedFocus();
    state.eventCount = 301;
    state.view.coordination.store_sequence = 301;
    await h.tick();
    assert.equal(list.children.length, 301);
    assert.equal(list.children[0] === row1, true, 'The oldest revealed event must stay attached');
    assert.equal(list.children[300].dataset.eventSequence, '301');
    assert.equal(list.querySelector('button'), null);
    assert.equal(eventDetails(h, 1), details1);
    assert.equal(details1.open, true);
    assert.equal(droppedFocus(), null);
    assert.equal(h.context.document.activeElement, summary1);
    assert.deepEqual(h.errors, []);
  }

  // Case 3b: 250 -> 251 threshold crossing with event #1 focused, plus unwindowed fallback & external focus non-interference
  {
    const {h, state, droppedFocus, resetDroppedFocus} = focusDropEventsFixture(250);
    await h.settle();
    const list = h.el('service-events');
    assert.equal(list.children.length, 250);
    const row1 = list.children[0];
    const summary1 = eventDetails(h, 1).querySelector('summary');
    summary1.focus();
    assert.equal(h.context.document.activeElement, summary1);

    state.eventCount = 251;
    state.view.coordination.store_sequence = 251;
    await h.tick();
    assert.equal(row1.parent, null, 'Evicted event #1 row is detached on 250->251 crossing');
    assert.equal(list.children.length, 101, 'Window stays bounded at 100 events + 1 load-more control');
    assert.equal(droppedFocus(), summary1, 'Threshold crossing eviction triggered native focus drop');
    const btn = list.children[0].querySelector('button');
    assert.equal(btn.textContent, 'Show older events (151 remaining)');
    assert.equal(h.context.document.activeElement, btn,
      'Focus transfers to Show older events button on 250->251 crossing instead of document.body');

    // When no load-more button survives (identity reset to <= 250 events), focus moves to nearest visible <summary>
    const summary251 = eventDetails(h, 251).querySelector('summary');
    summary251.focus();
    resetDroppedFocus();
    state.view.metadata.epoch = 'epoch-small-reset';
    state.eventCount = 5;
    state.view.coordination.store_sequence = 5;
    await h.tick();
    assert.equal(list.children.length, 5);
    assert.equal(list.querySelector('button'), null);
    assert.equal(droppedFocus(), summary251);
    assert.equal(h.context.document.activeElement, eventDetails(h, 5).querySelector('summary'),
      'Without a load-more button, focus falls back to the nearest visible event <summary>');

    // Focus outside #service-events must never be stolen when events evict
    const outside = h.el('details-title');
    outside.focus();
    state.eventCount = 260;
    state.view.coordination.store_sequence = 260;
    await h.tick();
    assert.equal(h.context.document.activeElement, outside, 'External focus must not be stolen during window eviction');
    assert.deepEqual(h.errors, []);
  }
  console.log('Service events windowing, load-more expansion, bounded polling reuse, focus transfer, and identity reset regressions passed');
}

function testResizeObserverAndRafCoalescing() {
  // 1. ResizeObserver unchanged width skips work completely; changing width reuses SVG edges
  const hRo = createPerfLegacyHarness({enableResizeObserver: true, enableRaf: false});
  const plan = {
    schemaVersion: 2, generation: 'g-ro', revision: 1, taskId: 'ro-task',
    objective: 'Resize test', status: 'running', executionMode: 'complete-task',
    nextStepId: 'A', changeSummary: 'Init', updatedAt: '2026-10-03T10:00:00Z',
    scope: {mode: 'complete-task', sinceRevision: 1, baseline: [], claimed: null},
    steps: [
      {id: 'A', title: 'A', status: 'in-progress', dependsOn: [], check: 'C', evidence: []},
      {id: 'B', title: 'B', status: 'pending', dependsOn: ['A'], check: 'C', evidence: []},
      {id: 'C', title: 'C', status: 'pending', dependsOn: ['B'], check: 'C', evidence: []}
    ],
    history: [{revision: 1, timestamp: '2026-10-03T10:00:00Z', summary: 'Init'}]
  };
  hRo.send(plan);
  const edges = hRo.el('graph-svg').querySelectorAll('.edge-path');
  assert.equal(edges.length, 2);
  const initialD = edges.map(e => e.getAttribute('d'));
  const initialViewBox = hRo.el('graph-svg').getAttribute('viewBox');

  let dWrites = 0;
  for (const edge of edges) {
    const origSetAttr = edge.setAttribute.bind(edge);
    edge.setAttribute = (k, v) => { if (k === 'd') dWrites++; return origSetAttr(k, v); };
  }
  hRo.resetCounts();
  for (let i = 0; i < 10; i++) hRo.observers[0].trigger(800);
  hRo.observers[0].trigger(0); // collapsed container (e.g. closed <details>) must not reflow/redraw
  assert.equal(hRo.counts.svgCreates, 0, 'Same-width or collapsed ResizeObserver must not create SVG nodes');
  assert.equal(dWrites, 0, 'Same-width or collapsed ResizeObserver must skip edge recomputation');

  // Change width enough to flip horizontal (800 -> 400 vertical): 0 SVG creates, updated d & viewBox
  hRo.observers[0].trigger(400);
  assert.equal(hRo.counts.svgCreates, 0, 'Changing-width ResizeObserver must reuse SVG edges');
  assert.equal(dWrites, 2, 'Changing-width ResizeObserver updates d on reused edges');
  assert.notEqual(hRo.el('graph-svg').getAttribute('viewBox'), initialViewBox);
  assert.notDeepEqual(edges.map(e => e.getAttribute('d')), initialD);

  // 2. Legacy SSE rAF coalescing updates state/consistency synchronously while coalescing DOM paint
  const hRaf = createPerfLegacyHarness({enableResizeObserver: true, enableRaf: true});
  hRaf.send(plan);
  assert.equal(hRaf.el('graph-nodes').children.length, 0, 'Initial rAF render waits for animation frame');
  assert.equal(hRaf.flushRaf(), 1);
  assert.equal(hRaf.el('graph-nodes').children.length, 3);
  assert.equal(hRaf.el('rev-val').textContent, 'Rev #1 (g-ro)');

  // Burst revisions 2..5, replay 5, then send rollback rev 3 BEFORE flushing rAF
  for (let r = 2; r <= 5; r++) {
    hRaf.send({...plan, revision: r, changeSummary: 'Rev ' + r});
  }
  const rev5Raw = JSON.stringify({...plan, revision: 5, changeSummary: 'Rev 5'});
  hRaf.send(rev5Raw); // identical replay
  hRaf.send({...plan, revision: 3, changeSummary: 'Rollback 3'}); // rollback must reject synchronously
  assert.equal(hRaf.el('reconnect-banner').hidden, false, 'Rollback warning fires synchronously during rAF burst');
  assert.match(hRaf.el('reconnect-text').textContent, /consistency conflict/);
  assert.equal(hRaf.el('rev-val').textContent, 'Rev #1 (g-ro)', 'DOM still awaits animation frame');

  assert.equal(hRaf.flushRaf(), 1, 'All burst updates coalesce into a single rAF callback');
  assert.equal(hRaf.el('rev-val').textContent, 'Rev #5 (g-ro)', 'Flushed frame renders latest accepted revision');
  assert.equal(hRaf.el('reconnect-banner').hidden, false, 'Consistency conflict banner survives flush');

  // Generation replacement + follow-up rev inside one rAF burst still triggers identity reset
  // and keeps the selection reconciled on gen2Rev1 ('B') even when rev 2 changes nextStepId to 'A'
  const gen2Rev1 = {...plan, generation: 'g-ro-2', revision: 1, nextStepId: 'B', steps: [
    {id: 'A', title: 'A2', status: 'pending', dependsOn: [], check: 'C', evidence: []},
    {id: 'B', title: 'B2', status: 'pending', dependsOn: ['A'], check: 'C', evidence: []}
  ]};
  hRaf.send(gen2Rev1);
  hRaf.send({...gen2Rev1, revision: 2, nextStepId: 'A'});
  assert.equal(hRaf.flushRaf(), 1);
  assert.equal(hRaf.el('rev-val').textContent, 'Rev #2 (g-ro-2)');
  assert.equal(hRaf.el('graph-nodes').children.length, 2);
  assert.equal(hRaf.el('details-container').querySelector('.task-id-code').textContent, 'B');

  // Step removal + ID reuse inside one rAF burst must reconcile logical selection synchronously:
  // (1) user selects pending B ("Build tooling"), (2) rev 4 removes B (selection falls back to A),
  // (3) rev 5 reintroduces unrelated B ("Publish release notes") before rAF fires -> A stays selected.
  const hReuse = createPerfLegacyHarness({enableResizeObserver: true, enableRaf: true});
  const reuseRev1 = {
    ...plan, generation: 'g-reuse', revision: 1, nextStepId: 'A',
    steps: [
      {id: 'A', title: 'Core implementation', status: 'in-progress', dependsOn: [], check: 'C', evidence: []},
      {id: 'B', title: 'Build tooling', status: 'pending', dependsOn: ['A'], check: 'C', evidence: []}
    ]
  };
  hReuse.send(reuseRev1);
  assert.equal(hReuse.flushRaf(), 1);
  const nodeB = hReuse.el('graph-nodes').children.find(n => n.querySelector('.node-id').textContent === 'B');
  nodeB.listeners.click();
  assert.equal(hReuse.el('details-container').querySelector('.task-id-code').textContent, 'B');

  const reuseRev2 = {
    ...reuseRev1, revision: 2, changeSummary: 'Remove B',
    steps: [{id: 'A', title: 'Core implementation', status: 'in-progress', dependsOn: [], check: 'C', evidence: []}]
  };
  const reuseRev3 = {
    ...reuseRev1, revision: 3, changeSummary: 'Add unrelated B',
    steps: [
      {id: 'A', title: 'Core implementation', status: 'in-progress', dependsOn: [], check: 'C', evidence: []},
      {id: 'B', title: 'Publish release notes', status: 'pending', dependsOn: ['A'], check: 'C', evidence: []}
    ]
  };
  hReuse.send(reuseRev2);
  hReuse.send(reuseRev3);
  assert.equal(hReuse.flushRaf(), 1, 'Rev 2 and Rev 3 coalesce into one animation frame');
  assert.equal(hReuse.el('details-container').querySelector('.task-id-code').textContent, 'A',
    'Selection must fall back to A when B is removed and an unrelated B is reintroduced before rAF');
  const finalNodes = new Map(hReuse.el('graph-nodes').children.map(n => [n.querySelector('.node-id').textContent, n]));
  assert.ok(finalNodes.get('A').classList.contains('step-node--selected'));
  assert.equal(finalNodes.get('A').getAttribute('aria-pressed'), 'true');
  assert.ok(!finalNodes.get('B').classList.contains('step-node--selected'));
  assert.equal(finalNodes.get('B').getAttribute('aria-pressed'), 'false');
  assert.equal(finalNodes.get('B').querySelector('.node-title').textContent, 'Publish release notes');

  // Stale Enter/click on focused graph node after replacement plan arrives but before next rAF:
  // Focus S2 in task A, hold rAF, deliver task B reusing S2 with default S1, press Enter on focused S2.
  // Before flush, details remain bound to displayed task A; after flush, task B selects S1 with S1 details.
  const hReplace = createPerfLegacyHarness({enableResizeObserver: true, enableRaf: true});
  const taskA = {
    ...plan, generation: 'gen-task-a', revision: 1, taskId: 'task-a', nextStepId: 'S1',
    steps: [
      {id: 'S1', title: 'Task A step 1', status: 'in-progress', dependsOn: [], check: 'Check A-S1', evidence: ['Ev A-S1']},
      {id: 'S2', title: 'Task A step 2', status: 'pending', dependsOn: ['S1'], check: 'Check A-S2', evidence: ['Ev A-S2']}
    ]
  };
  hReplace.send(taskA);
  assert.equal(hReplace.flushRaf(), 1);
  const taskANodeS2 = hReplace.el('graph-nodes').children.find(n => n.querySelector('.node-id').textContent === 'S2');
  taskANodeS2.focus();

  const taskB = {
    ...plan, generation: 'gen-task-b', revision: 1, taskId: 'task-b', nextStepId: 'S1',
    steps: [
      {id: 'S1', title: 'Task B default step 1', status: 'in-progress', dependsOn: [], check: 'Check B-S1', evidence: ['Ev B-S1']},
      {id: 'S2', title: 'Task B unrelated step 2', status: 'pending', dependsOn: ['S1'], check: 'Check B-S2', evidence: ['Ev B-S2']}
    ]
  };
  hReplace.send(taskB); // accepted, waiting for rAF

  // Press Enter on the still-displayed, focused task A node S2 before the frame commits task B
  let prevented = false;
  taskANodeS2.listeners.keydown({key: 'Enter', preventDefault() { prevented = true; }});
  assert.equal(prevented, true);
  assert.match(hReplace.el('details-container').textContent, /Check A-S2/,
    'Pre-flush interaction must stay bound to displayed task A');
  assert.doesNotMatch(hReplace.el('details-container').textContent, /Check B-S2/,
    'Pre-flush interaction must not leak unpainted task B details');

  // Flush the animation frame: task B commits and selects default S1 with S1 details
  assert.equal(hReplace.flushRaf(), 1);
  assert.equal(hReplace.el('details-container').querySelector('.task-id-code').textContent, 'S1',
    'Replacement plan must select its default step S1, not stale task A S2');
  assert.match(hReplace.el('details-container').textContent, /Check B-S1.*Ev B-S1/);
  assert.doesNotMatch(hReplace.el('details-container').textContent, /Check B-S2/);
  const taskBNodes = new Map(hReplace.el('graph-nodes').children.map(n => [n.querySelector('.node-id').textContent, n]));
  assert.ok(taskBNodes.get('S1').classList.contains('step-node--selected'));
  assert.equal(taskBNodes.get('S1').getAttribute('aria-pressed'), 'true');
  assert.ok(!taskBNodes.get('S2').classList.contains('step-node--selected'));
  assert.equal(taskBNodes.get('S2').getAttribute('aria-pressed'), 'false');

  // Same-plan pre-flush click on a valid step still survives the frame redraw
  const taskBRev2 = {
    ...taskB, revision: 2, changeSummary: 'Advance B',
    steps: [
      {...taskB.steps[0], status: 'complete'},
      {...taskB.steps[1], status: 'pending'}
    ]
  };
  hReplace.send(taskBRev2);
  taskBNodes.get('S2').listeners.click();
  assert.equal(hReplace.flushRaf(), 1);
  assert.equal(hReplace.el('details-container').querySelector('.task-id-code').textContent, 'S2',
    'Explicit same-plan click on an existing step before rAF stays selected');

  assert.deepEqual(hRo.errors, []);
  assert.deepEqual(hRaf.errors, []);
  assert.deepEqual(hReuse.errors, []);
  assert.deepEqual(hReplace.errors, []);
  console.log('ResizeObserver unchanged-width skip and legacy rAF burst coalescing regressions passed');
}

async function testBundleIncrementalHistory() {
  const base = '/api/plans/service-plan/bundle';
  const view = serviceView();
  let events = Array.from({length: 1000}, (_, i) => event(i + 1));
  let disconnect = false;
  const received = [];
  const h = serviceHarness(url => {
    assert.equal(url.split('?')[0], base);
    if (disconnect) throw new Error('connection lost');
    const query = new URLSearchParams(url.split('?')[1]);
    const same = query.get('epoch') === view.metadata.epoch && query.get('generation') === view.metadata.generation;
    const after = same ? Number(query.get('after')) : 0;
    const tail = events.filter(item => item.sequence > after);
    received.push(tail.length);
    const last = events.at(-1).sequence;
    view.coordination.store_sequence = last;
    return response({
      plan: view, coordination: {plan_id: view.plan_id, revision: 1, store_sequence: last, items: [], next_cursor: null},
      events: {events: tail, has_more: false, next_after: last}, recovery_warnings: null
    });
  }, {setup: ({body}) => { body.dataset.bundleUrl = base; }});
  await h.settle();
  const list = h.el('service-events');
  assert.equal(list.querySelectorAll('details').length, 100);
  for (let page = 0; page < 9; page++) list.querySelector('button').listeners.click();
  const first = list.firstChild;
  await h.tick();
  assert.deepEqual(received, [1000, 0], 'A quiet poll must not download 1,000 old events');
  assert.equal(list.children.length, 1000);
  assert.strictEqual(list.firstChild, first);
  disconnect = true;
  await h.tick();
  assert.equal(h.el('conn-label').textContent, 'Offline');
  disconnect = false;
  events.push(event(1002));
  await h.tick();
  assert.deepEqual(received, [1000, 0, 1]);
  assert.equal(list.children.length, 1001);
  assert.strictEqual(list.firstChild, first);
  assert.equal(h.el('published-state').dataset.eventSequence, '1002');
  view.metadata.epoch = 'restored';
  events = [event(1100)];
  await h.tick();
  assert.equal(list.children.length, 1);
  assert.equal(list.firstChild.dataset.eventSequence, '1100');
  view.metadata.generation = view.legacy_snapshot.generation = 'replacement';
  events = [event(1200)];
  await h.tick();
  assert.equal(list.children.length, 1);
  assert.equal(list.firstChild.dataset.eventSequence, '1200');
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.deepEqual(h.errors, []);
}

async function testBundleAbortsSupersededDrains() {
  const base = '/api/plans/service-plan/bundle';
  const view = serviceView();
  view.coordination.store_sequence = 1002;
  let attempts = 0, abortedBeforeRetry = false, signal, release;
  const h = serviceHarness((url, _, options) => {
    if (url === base) {
      attempts++;
      if (attempts === 2) abortedBeforeRetry = signal?.aborted;
      return response({
        plan: view,
        coordination: {plan_id: view.plan_id, revision: 1, store_sequence: 1002,
          items: attempts === 1 ? firstItems : firstItems.concat(secondItems), next_cursor: attempts === 1 ? 'stale' : null},
        events: {events: attempts === 1 ? [event(1)] : [event(1), event(1002)],
          has_more: attempts === 1, next_after: attempts === 1 ? 1 : 1002},
        recovery_warnings: null
      });
    }
    if (url.includes('/coordination?')) return response({error: {code: 'conflict'}}, 409);
    if (url.endsWith('/events?after=1&limit=1000')) {
      signal = options.signal;
      // Even a response already being decoded when abort arrives must not start another page.
      return new Promise(resolve => { release = resolve; });
    }
    assert.fail('Abandoned request: ' + url);
  }, {setup: ({body}) => { body.dataset.bundleUrl = base; }});
  await h.settle();
  assert.equal(attempts, 2);
  release(response({events: Array.from({length: 1000}, (_, i) => event(i + 2))}));
  await h.settle();
  assert.equal(abortedBeforeRetry, true);
  assert.equal(h.calls.filter(url => url.includes('/events?')).length, 1);
  assert.equal(h.el('published-state').dataset.eventSequence, '1002');
  assert.equal(h.el('coordination-list').children.length, 7);
  assert.equal(h.el('service-events').children.length, 2);
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.deepEqual(h.errors, []);
}

async function testBundleBootstrapSingleFetchAndNoFence() {
  const view = serviceView();
  view.coordination.store_sequence = 3;
  view.ready_step_ids = ['a'];
  const items = [...firstItems, ...secondItems];
  const events = [event(1), event(2), event(3)];
  const warnings = {
    metadata: JSON.parse(JSON.stringify(view.metadata)),
    store_sequence: 3,
    observed_at: publishedAt,
    threshold_seconds: 900,
    overdue: [],
    unassessable_activity: []
  };
  let bundleCalls = 0;
  const h = serviceHarness(url => {
    if (url.split('?')[0] === '/api/plans/service-plan/bundle') {
      bundleCalls++;
      const query = new URLSearchParams(url.split('?')[1]);
      const after = Number(query.get('after'));
      if (query.get('known_fence') === 'pub-4') {
        if (query.get('known_sequence') === '5') {
          return {status: 204, headers: {'x-plan-fence': 'pub-4'}, json: () => assert.fail('Empty response')};
        }
        return response({unchanged: 'pub-4', store_sequence: 5}, 200, {'x-plan-fence': 'pub-4'});
      }
      return response({
        plan: view,
        coordination: {
          plan_id: view.plan_id,
          revision: view.metadata.revision,
          store_sequence: view.coordination.store_sequence,
          items,
          next_cursor: null,
          total_counts: view.coordination.total_counts
        },
        events: {events: events.filter(ev => ev.sequence > after), has_more: false, next_after: events.at(-1).sequence},
        recovery_warnings: warnings
      }, 200, {'x-plan-fence': 'pub-' + events.at(-1).sequence});
    }
    assert.fail('Single-transaction bundle must not hit secondary endpoint: ' + url);
  }, {
    warnings: () => response(warnings, 200, {'x-plan-fence': 'pub-4'}),
    setup: ({body}) => {
      body.dataset.bundleUrl = '/api/plans/service-plan/bundle';
    }
  });
  await h.settle();
  assert.deepEqual(h.calls, ['/api/plans/service-plan/bundle']);
  assert.equal(bundleCalls, 1);
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.equal(h.el('reconnect-banner').hidden, true);
  assert.equal(h.el('goal-heading').textContent, hostile);
  assert.equal(h.el('goal-heading').children.length, 0);
  assert.equal(h.el('coordination-list').children.length, items.length);
  assert.equal(h.el('service-events').children.length, 3);
  assert.equal(h.el('recovery-warnings').dataset.status, 'current');
  assert.equal(h.el('published-state').dataset.storeSequence, '3');

  // Subsequent poll also uses 1 atomic bundle fetch and preserves existing DOM nodes.
  const firstEventNode = h.el('service-events').firstChild;
  view.coordination.store_sequence = 4;
  warnings.store_sequence = 4;
  events.push(event(4));
  const pollStart = h.calls.length;
  await h.tick();
  assert.deepEqual(h.calls.slice(pollStart), [
    '/api/plans/service-plan/bundle?after=3&epoch=epoch-1&generation=service-generation&known_fence=pub-3&known_sequence=3'
  ]);
  assert.equal(h.el('service-events').children.length, 4);
  assert.strictEqual(h.el('service-events').firstChild, firstEventNode);
  assert.equal(h.el('published-state').dataset.storeSequence, '4');
  // The unchanged plan still needs a fresh time-based advisory for its live attempts.
  warnings.observed_at = '2026-10-06T12:01:00+00:00';
  warnings.store_sequence = 6;
  await h.tick();
  assert.equal(h.calls.length, pollStart + 3);
  assert.equal(h.calls.at(-1), '/api/plans/service-plan/recovery-warnings');
  assert.equal(h.el('recovery-warnings').dataset.observedAt, warnings.observed_at);
  assert.equal(h.el('published-state').dataset.storeSequence, '5');
  assert.equal(h.el('published-state').dataset.eventSequence, '4');
  assert.strictEqual(h.el('service-events').firstChild, firstEventNode);
  warnings.observed_at = '2026-10-06T12:02:00+00:00';
  await h.tick();
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.equal(h.el('recovery-warnings').dataset.observedAt, warnings.observed_at);
  assert.equal(h.el('published-state').dataset.storeSequence, '5');
  assert.deepEqual(h.errors, []);
  console.log('Bundle single-fetch bootstrap (no second fence) regressions passed');
}

async function testBundleOverflowPaginationAndFinalFence() {
  const view = serviceView();
  view.coordination.store_sequence = 5;
  const page1Items = firstItems;
  const page2Items = secondItems;
  const allEvents = [event(1), event(2), event(3), event(4), event(5)];
  const warnings = {
    metadata: JSON.parse(JSON.stringify(view.metadata)),
    store_sequence: 5,
    observed_at: publishedAt,
    threshold_seconds: 900,
    overdue: [],
    unassessable_activity: []
  };
  let fenceMismatchOnce = false;
  const h = serviceHarness(async url => {
    if (url === '/api/plans/service-plan/bundle' || url.startsWith('/api/plans/service-plan/bundle?after=5&')) {
      const initial = !url.includes('?');
      return response({
        plan: view,
        coordination: {
          plan_id: view.plan_id,
          revision: view.metadata.revision,
          store_sequence: view.coordination.store_sequence,
          items: page1Items,
          next_cursor: 'coord-overflow-2',
          total_counts: view.coordination.total_counts
        },
        events: initial ? {events: allEvents.slice(0, 2), has_more: true, next_after: 2}
          : {events: [], has_more: false, next_after: 5},
        recovery_warnings: null // Deferred due to MAX_PAGE_BYTES budget
      });
    }
    if (url === '/api/plans/service-plan/bundle?fence=1') {
      const fence = {
        epoch: view.metadata.epoch,
        plan_id: view.plan_id,
        generation: view.metadata.generation,
        revision: view.metadata.revision,
        ownership_version: view.metadata.ownership_version,
        updated_at: view.published_at,
        store_sequence: view.coordination.store_sequence
      };
      if (fenceMismatchOnce) {
        fenceMismatchOnce = false;
        fence.store_sequence = 6;
      }
      return response(fence);
    }
    if (url === '/api/plans/service-plan') {
      // Simulate ?readiness=1 returning 413 on a large plan: bundle overflow must fence via ?fence=1, never planUrl.
      return response({error: {code: 'limit_exceeded', message: 'Oversized legacy_publication'}}, 413);
    }
    if (url === '/api/plans/service-plan/coordination?after=coord-overflow-2&limit=500') {
      return response({
        plan_id: view.plan_id,
        revision: view.metadata.revision,
        store_sequence: view.coordination.store_sequence,
        items: page2Items,
        next_cursor: null,
        total_counts: view.coordination.total_counts
      });
    }
    if (url.startsWith('/api/plans/service-plan/events?')) {
      const query = new URLSearchParams(url.split('?')[1]);
      assert.equal(query.get('limit'), '1000');
      const after = Number(query.get('after'));
      return response({events: allEvents.filter(item => item.sequence > after)});
    }
    assert.fail('Unexpected overflow endpoint: ' + url);
  }, {
    warnings: () => response(warnings),
    setup: ({body}) => {
      body.dataset.bundleUrl = '/api/plans/service-plan/bundle';
    }
  });
  await h.settle();
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.equal(h.el('coordination-list').children.length, page1Items.length + page2Items.length);
  assert.equal(h.el('service-events').children.length, 5);
  assert.equal(h.el('recovery-warnings').dataset.status, 'current');
  assert.equal(h.calls[0], '/api/plans/service-plan/bundle');
  assert.ok(h.calls.includes('/api/plans/service-plan/coordination?after=coord-overflow-2&limit=500'));
  assert.ok(h.calls.includes('/api/plans/service-plan/events?after=2&limit=1000'));
  assert.ok(h.calls.includes('/api/plans/service-plan/recovery-warnings'));
  assert.equal(h.calls[h.calls.length - 1], '/api/plans/service-plan/bundle?fence=1',
    'Overflow drain must finish with lightweight ?fence=1 instead of ?readiness=1');
  assert.ok(!h.calls.includes('/api/plans/service-plan'), 'Overflow drain must not re-fetch oversized planUrl');

  // Unchanged second poll reuses cached overflow events without re-fetching /events.
  const tick2Start = h.calls.length;
  await h.tick();
  const tick2Calls = h.calls.slice(tick2Start);
  assert.ok(!tick2Calls.some(url => url.startsWith('/api/plans/service-plan/events')),
    'Unchanged overflow poll should reuse cached events');
  assert.equal(h.el('service-events').children.length, 5);

  // Fence mismatch during overflow retries cleanly without showing partial state.
  fenceMismatchOnce = true;
  const tick3Start = h.calls.length;
  await h.tick();
  const tick3Calls = h.calls.slice(tick3Start);
  assert.equal(tick3Calls.filter(url => url.startsWith('/api/plans/service-plan/bundle?after=5&')).length, 2);
  assert.equal(tick3Calls.filter(url => url === '/api/plans/service-plan/bundle?fence=1').length, 2);
  assert.equal(h.el('conn-label').textContent, 'Connected');
  assert.equal(h.el('reconnect-banner').hidden, true);
  assert.deepEqual(h.errors, []);
  console.log('Bundle overflow pagination, deferred warnings, event reuse, and lightweight ?fence=1 regressions passed');
}

async function testBundleFallbackAndUpgradedPaginationLimits() {
  for (const fallbackStatus of [404, 405, 501]) {
    const view = serviceView();
    view.coordination.store_sequence = 1000;
    const warnings = {
      metadata: JSON.parse(JSON.stringify(view.metadata)),
      store_sequence: 1000,
      observed_at: publishedAt,
      threshold_seconds: 900,
      overdue: [],
      unassessable_activity: []
    };
    const h = serviceHarness(async url => {
      if (url === '/api/plans/service-plan/bundle') {
        // Simulate plain-text 404/405/501 from older server or proxy
        return {
          ok: false,
          status: fallbackStatus,
          json: async () => {throw new SyntaxError('Unexpected token N in JSON');}
        };
      }
      if (url === '/api/plans/service-plan') return response(view);
      if (url === '/api/plans/service-plan/coordination?limit=500') {
        await Promise.resolve();
        return response({
          plan_id: view.plan_id,
          revision: view.metadata.revision,
          store_sequence: view.coordination.store_sequence,
          items: firstItems,
          next_cursor: null,
          total_counts: view.coordination.total_counts
        });
      }
      if (url === '/api/plans/service-plan/events?after=0&limit=1000') {
        await Promise.resolve();
        // Exact multiple of 1000 matching store_sequence=1000 -> must NOT send after=1000!
        return response({events: Array.from({length: 1000}, (_, i) => event(i + 1))});
      }
      assert.fail(`Unexpected fallback endpoint (status=${fallbackStatus}): ${url}`);
    }, {
      warnings: async () => {
        await Promise.resolve();
        return response(warnings);
      },
      setup: ({body}) => {
        body.dataset.bundleUrl = '/api/plans/service-plan/bundle';
      }
    });
    await h.settle();
    assert.equal(h.el('conn-label').textContent, 'Connected', `Fallback must recover on HTTP ${fallbackStatus}`);
    assert.equal(h.el('reconnect-banner').hidden, true);
    assert.equal(h.el('coordination-list').children.length, firstItems.length);
    assert.match(h.el('events-summary').textContent, /^1000 committed events/);
    assert.equal(h.el('service-events').querySelectorAll('details').length, 100);
    assert.equal(h.el('recovery-warnings').dataset.status, 'current');
    assert.ok(h.maximumActive() >= 2, 'Fallback Wave 2 must fetch coordination, events, and warnings concurrently');
    assert.ok(!h.calls.includes('/api/plans/service-plan/events?after=1000&limit=1000'),
      'Must not send trailing empty event page when lastSeq === store_sequence');

    // Subsequent poll remembers bundleSupported=false and skips /bundle.
    const nextStart = h.calls.length;
    await h.tick();
    const nextCalls = h.calls.slice(nextStart);
    assert.ok(!nextCalls.includes('/api/plans/service-plan/bundle'), 'Subsequent polls should skip unsupported /bundle');
    assert.ok(!nextCalls.some(url => url.startsWith('/api/plans/service-plan/events')),
      'Unchanged fallback poll should skip /events when sequence === store_sequence');
    assert.deepEqual(h.errors, []);
  }

  // Legacy path (no bundleUrl): exact multiple of 100 matching store_sequence skips wasted trailing empty page.
  const exactView = serviceView();
  exactView.coordination.store_sequence = 200;
  const hLegacy = serviceHarness(url => {
    if (url === '/api/plans/service-plan') return response(exactView);
    if (url === '/api/plans/service-plan/coordination?limit=100') {
      return response({
        plan_id: exactView.plan_id,
        revision: exactView.metadata.revision,
        store_sequence: 200,
        items: firstItems,
        next_cursor: null,
        total_counts: exactView.coordination.total_counts
      });
    }
    if (url.startsWith('/api/plans/service-plan/events?')) {
      const query = new URLSearchParams(url.split('?')[1]);
      assert.equal(query.get('limit'), '100');
      const after = Number(query.get('after'));
      assert.ok(after < 200, 'Must not send wasted trailing empty page at after=200');
      return response({events: Array.from({length: 100}, (_, i) => event(after + i + 1))});
    }
    assert.fail('Unexpected legacy exact-multiple endpoint: ' + url);
  });
  await hLegacy.settle();
  assert.equal(hLegacy.el('service-events').children.length, 200);
  assert.ok(!hLegacy.calls.includes('/api/plans/service-plan/events?after=200&limit=100'));
  assert.deepEqual(hLegacy.errors, []);
  console.log('Bundle 404/405/501 fallback, upgraded 500/1000 limits, concurrency, and no-trailing-empty-event regressions passed');
}

async function testEventDrain413HalvingAndBundle413Fallback() {
  // Case 1: Bundle overflow event drain encounters HTTP 413 on limit=1000 (221 total events, 105 in bundle,
  // server allows at most 60 events per /events page) and halves 1000->500->250->125->62->31 cleanly,
  // finishing with lightweight ?fence=1 while ?readiness=1 would 413.
  const view1 = serviceView();
  view1.coordination.store_sequence = 221;
  const all221 = Array.from({length: 221}, (_, i) => event(i + 1));
  const warnings1 = {
    metadata: JSON.parse(JSON.stringify(view1.metadata)),
    store_sequence: 221,
    observed_at: publishedAt,
    threshold_seconds: 900,
    overdue: [],
    unassessable_activity: []
  };
  const seenLimitsOverflow = [];
  const h1 = serviceHarness(async url => {
    if (url === '/api/plans/service-plan/bundle') {
      return response({
        plan: view1,
        coordination: {
          plan_id: view1.plan_id,
          revision: view1.metadata.revision,
          store_sequence: 221,
          items: firstItems,
          next_cursor: null,
          total_counts: view1.coordination.total_counts
        },
        events: {events: all221.slice(0, 105), has_more: true, next_after: 105},
        recovery_warnings: warnings1
      });
    }
    if (url === '/api/plans/service-plan/bundle?fence=1') {
      return response({
        epoch: view1.metadata.epoch,
        plan_id: view1.plan_id,
        generation: view1.metadata.generation,
        revision: view1.metadata.revision,
        ownership_version: view1.metadata.ownership_version,
        updated_at: view1.published_at,
        store_sequence: 221
      });
    }
    if (url === '/api/plans/service-plan') {
      return response({error: {code: 'limit_exceeded', message: 'Oversized plan'}}, 413);
    }
    if (url.startsWith('/api/plans/service-plan/events?')) {
      const query = new URLSearchParams(url.split('?')[1]);
      const after = Number(query.get('after'));
      const limit = Number(query.get('limit'));
      seenLimitsOverflow.push([after, limit]);
      if (limit > 60) {
        return response({error: {code: 'limit_exceeded', message: 'Event page exceeds 10MB'}}, 413);
      }
      return response({events: all221.filter(item => item.sequence > after).slice(0, limit)});
    }
    assert.fail('Unexpected bundle-overflow 413 endpoint: ' + url);
  }, {
    warnings: () => assert.fail('Warnings were embedded in bundle'),
    setup: ({body}) => {
      body.dataset.bundleUrl = '/api/plans/service-plan/bundle';
    }
  });
  await h1.settle();
  assert.equal(h1.el('conn-label').textContent, 'Connected');
  assert.equal(h1.el('reconnect-banner').hidden, true);
  assert.equal(h1.el('service-events').children.length, 221);
  assert.equal(h1.el('published-state').dataset.eventSequence, '221');
  assert.deepEqual(seenLimitsOverflow, [
    [105, 1000], [105, 500], [105, 250], [105, 125], [105, 62],
    [105, 31], [136, 31], [167, 31], [198, 31]
  ]);
  assert.ok(!h1.calls.includes('/api/plans/service-plan'));
  assert.equal(h1.calls[h1.calls.length - 1], '/api/plans/service-plan/bundle?fence=1');
  assert.deepEqual(h1.errors, []);

  // Case 2: Defense-in-depth HTTP 413 on /bundle falls back to upgraded multi-endpoint path,
  // and /events HTTP 413 halves 1000->500->250->125->62 cleanly until all 221 events are drained.
  const seenLimitsFallback = [];
  const h2 = serviceHarness(async url => {
    if (url === '/api/plans/service-plan/bundle') {
      return response({error: {code: 'limit_exceeded', message: 'Bundle exceeds 10MB'}}, 413);
    }
    if (url === '/api/plans/service-plan') return response(view1);
    if (url === '/api/plans/service-plan/coordination?limit=500') {
      return response({
        plan_id: view1.plan_id,
        revision: view1.metadata.revision,
        store_sequence: 221,
        items: firstItems,
        next_cursor: null,
        total_counts: view1.coordination.total_counts
      });
    }
    if (url.startsWith('/api/plans/service-plan/events?')) {
      const query = new URLSearchParams(url.split('?')[1]);
      const after = Number(query.get('after'));
      const limit = Number(query.get('limit'));
      seenLimitsFallback.push([after, limit]);
      if (limit > 100) {
        return response({error: {code: 'limit_exceeded', message: 'Event page exceeds 10MB'}}, 413);
      }
      return response({events: all221.filter(item => item.sequence > after).slice(0, limit)});
    }
    assert.fail('Unexpected 413-fallback endpoint: ' + url);
  }, {
    warnings: () => response(warnings1),
    setup: ({body}) => {
      body.dataset.bundleUrl = '/api/plans/service-plan/bundle';
    }
  });
  await h2.settle();
  assert.equal(h2.el('conn-label').textContent, 'Connected');
  assert.equal(h2.el('reconnect-banner').hidden, true);
  assert.equal(h2.el('service-events').children.length, 221);
  assert.equal(h2.el('published-state').dataset.eventSequence, '221');
  assert.deepEqual(seenLimitsFallback, [
    [0, 1000], [0, 500], [0, 250], [0, 125],
    [0, 62], [62, 62], [124, 62], [186, 62]
  ]);
  assert.deepEqual(h2.errors, []);

  // Case 3: Single event exceeding 10MB even at limit=1 terminates cleanly without infinite retry.
  let limitOneCalls = 0;
  const h3 = serviceHarness(async url => {
    if (url === '/api/plans/service-plan/bundle') {
      return response({
        plan: view1,
        coordination: {
          plan_id: view1.plan_id,
          revision: view1.metadata.revision,
          store_sequence: 221,
          items: firstItems,
          next_cursor: null,
          total_counts: view1.coordination.total_counts
        },
        events: {events: [], has_more: true, next_after: 0},
        recovery_warnings: warnings1
      });
    }
    if (url.startsWith('/api/plans/service-plan/events?')) {
      const limit = Number(new URLSearchParams(url.split('?')[1]).get('limit'));
      if (limit === 1) limitOneCalls++;
      return response({error: {code: 'limit_exceeded', message: 'Single event exceeds 10MB'}}, 413);
    }
    assert.fail('Unexpected terminal-413 endpoint: ' + url);
  }, {
    warnings: () => response(warnings1),
    setup: ({body}) => {
      body.dataset.bundleUrl = '/api/plans/service-plan/bundle';
    }
  });
  await h3.settle();
  assert.equal(limitOneCalls, 1, 'Must stop halving once limit reaches 1');
  assert.equal(h3.el('conn-label').textContent, 'Offline');
  assert.deepEqual(h3.errors, []);
  console.log('HTTP 413 adaptive event-limit halving and /bundle 413 fallback regressions passed');
}

function testCavemanLinearParityAndPerformance() {
  const {performance} = require('node:perf_hooks');
  const sandbox = {module: {exports: {}}, exports: {}, console};
  sandbox.exports = sandbox.module.exports;
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../assets/dashboard/app.js'), 'utf8'), sandbox);
  const {cavemanUltra} = sandbox.module.exports;
  assert.equal(typeof cavemanUltra, 'function');

  const REF_STOP = new Set([
    'the', 'a', 'an', 'into', 'with', 'for', 'from', 'by', 'to', 'and', 'of', 'in',
    'on', 'at', 'is', 'are', 'be', 'been', 'this', 'that', 'its', 'their', 'current',
    'future', 'optional', 'authorized', 'remaining', 'work', 'system', 'initial'
  ]);
  function referenceCavemanUltra(text, maxWords = 7) {
    if (!text || typeof text !== 'string') return '';
    let s = text.replace(/\s*\([^)]*\)/g, '').trim().replace(/\.+$/, '');
    s = s
      .replace(/\bwithout\s+(\w+)ing\b/gi, 'no-$1')
      .replace(/\bwithout\b/gi, 'no')
      .replace(/\barchitecture\b/gi, 'arch')
      .replace(/\bconfiguration\b/gi, 'config')
      .replace(/\bcomputer vision\b/gi, 'CV')
      .replace(/\bcalibration\b/gi, 'calib')
      .replace(/\bcontinuation\b/gi, 'cont')
      .replace(/\bpersistence\b/gi, 'persist')
      .replace(/\bacceptance\b/gi, 'accept')
      .replace(/\bsynchronization\b/gi, 'sync')
      .replace(/\binspection\b/gi, 'inspect')
      .replace(/\bcontainer-specific\b/gi, 'container')
      .replace(/\bzero-downtime\b/gi, '0-downtime');
    const rawWords = s.split(/\s+/).map(w => w.replace(/^[,;:]+|[,;:]+$/g, '')).filter(Boolean);
    const kept = [];
    const seen = new Set();
    for (const w of rawWords) {
      const lw = w.toLowerCase();
      if (REF_STOP.has(lw)) continue;
      if (seen.has(lw) && lw.length > 3) continue;
      seen.add(lw);
      kept.push(w);
    }
    const list = kept.length ? kept : rawWords;
    const out = list.slice(0, maxWords).join(' ');
    return list.length > maxWords ? out + '…' : out;
  }

  assert.equal(cavemanUltra(''), '');
  assert.equal(cavemanUltra(null), '');
  assert.equal(cavemanUltra(undefined), '');
  assert.equal(cavemanUltra(42), '');

  const jsSpaces = [
    '\t', '\n', '\v', '\f', '\r', ' ', '\u00a0', '\u1680',
    '\u2000', '\u2001', '\u2002', '\u2003', '\u2004', '\u2005', '\u2006', '\u2007', '\u2008', '\u2009', '\u200a',
    '\u2028', '\u2029', '\u202f', '\u205f', '\u3000', '\ufeff'
  ];
  const edgeCases = [
    '   ',
    jsSpaces.join(''),
    'the a an into with for from by to and of in on at',
    'Implement zero-downtime architecture (with calibration) without breaking persistence.',
    'a   (b) c',
    'a   (b',
    'a (b (c) d)',
    'a (b (c) (d) e)',
    '((a))',
    'a  (x)  (y)',
    'a  (x)  (y',
    '   (x)',
    '()',
    ') (a) )',
    'a\t\n\r\f\v (x)',
    'a\u00a0\ufeff\u3000 (x) b',
    'a\u00a0(unclosed',
    'a.... (b)',
    'a. (b)   ',
    'foo...',
    'foo...\nbar',
    'a...b...c',
    'without   running',
    'WITHOUT\tTesting',
    'without\n\r\f\v\u00a0\ufeffbreaking',
    'without ing',
    'without without running',
    'without without withouting',
    'without withouting',
    'without architectureing',
    'without a_b_ing',
    'without a-b-ing',
    'without running-fast',
    'without caféing',
    'caféwithout running',
    'without',
    'without!',
    'WITHOUT.',
    'xwithout running',
    'Architecture, Configuration; Computer Vision: Calibration & Continuation!',
    'computer  vision vs computer\tvision vs computer vision',
    'Persistence acceptance synchronization inspection container-specific zero-downtime',
    ',,, ;;; ::: ,foo; :bar, a,,b',
    'repeat repeat dup dup foo foo bar bar baz baz',
    'one two three four five six seven eight nine ten'
  ];
  for (const sp of jsSpaces) {
    edgeCases.push(`alpha${sp}(remove me) beta`);
    edgeCases.push(`alpha${sp}(unclosed`);
    edgeCases.push(`without${sp}running`);
  }
  for (const sample of edgeCases) {
    for (const mw of [1, 3, 5, 6, 7, 8, 12]) {
      assert.equal(cavemanUltra(sample, mw), referenceCavemanUltra(sample, mw),
        `Edge parity mismatch for ${JSON.stringify(sample)} (maxWords=${mw})`);
    }
  }

  let seed = 20261229;
  const rand = () => { seed = (seed * 1664525 + 1013904223) >>> 0; return seed / 4294967296; };
  const pick = arr => arr[Math.floor(rand() * arr.length)];
  const fuzzTokens = [
    ' ', '  ', '\t', '\n', '\r', '\f', '\v', '\u00a0', '\u1680', '\u2000', '\u2028', '\u2029', '\u202f', '\u3000', '\ufeff',
    '(', ')', '()', '(a)', ' (b (c) d)', ' (unclosed', '((', '))',
    'without', 'WITHOUT', 'Without', 'running', 'RUNNING', 'ing', 'a_ing', '1ing',
    'withouting', 'architectureing', 'caféing',
    'architecture', 'configuration', 'computer vision', 'computer  vision',
    'calibration', 'continuation', 'persistence', 'acceptance',
    'synchronization', 'inspection', 'container-specific', 'zero-downtime',
    '.', '...', ',', ';', ':', ',,', ';;', '::',
    'the', 'a', 'work', 'system', 'foo', 'bar', 'baz', 'qux', '-', '!'
  ];
  for (let i = 0; i < 3000; i++) {
    const count = Math.floor(rand() * 23);
    let sample = '';
    for (let j = 0; j < count; j++) sample += pick(fuzzTokens);
    const mw = pick([1, 3, 5, 6, 7, 10]);
    const got = cavemanUltra(sample, mw);
    const exp = referenceCavemanUltra(sample, mw);
    assert.equal(got, exp, `Fuzz parity mismatch at ${i}: ${JSON.stringify(sample)} (maxWords=${mw})`);
  }

  // Linear-time regression checks on 10k adversarial payloads (uncached via unique maxWords)
  const adversarial = [
    ['spaces', 'a' + ' '.repeat(9996) + 'b'],
    ['unclosed_parens', '('.repeat(9998)],
    ['mixed_spaces_unclosed_parens', ' '.repeat(4999) + '('.repeat(4999)],
    ['dots', 'a' + '.'.repeat(9996) + 'b'],
    ['punct', 'a' + ','.repeat(9996) + 'b'],
    ['without_spaces', 'without' + ' '.repeat(9990) + 'x'],
    ['without_words', 'without ' + 'a'.repeat(9990)],
    ['without_ing_prefix', 'without ' + 'ing'.repeat(3330) + 'x'],
    ['repeated_without', 'without '.repeat(1249)],
    ['adjacent_parens', ' (x)'.repeat(2499)]
  ];
  let nonce = 100;
  for (const [name, payload] of adversarial) {
    assert.equal(typeof cavemanUltra(payload, nonce++), 'string'); // warm up
    const samples = [];
    for (let i = 0; i < 5; i++) {
      const t0 = performance.now();
      cavemanUltra(payload, nonce++);
      samples.push(performance.now() - t0);
    }
    const medianMs = samples.sort((a, b) => a - b)[2];
    assert.ok(medianMs < 10, `cavemanUltra(${name}) median ${medianMs.toFixed(2)} ms (limit 10 ms)`);
  }

  // End-to-end DOM rendering check with adversarial 9,998-char objective & step title
  const h = createPerfLegacyHarness();
  const advObjective = 'Deploy' + ' '.repeat(9984) + 'service.';
  const advTitle = 'Verify' + '('.repeat(9986) + 'ok';
  const t0 = performance.now();
  h.send({
    schemaVersion: 2, generation: 'gen-caveman', revision: 1, taskId: 'task-caveman',
    objective: advObjective, status: 'running', executionMode: 'complete-task',
    nextStepId: 'S1', changeSummary: 'Initial', updatedAt: '2026-10-03T10:00:00Z',
    scope: {mode: 'complete-task', sinceRevision: 1, baseline: [], claimed: null},
    steps: [{id: 'S1', title: advTitle, status: 'in-progress', dependsOn: [], check: 'Check', evidence: []}],
    history: [{revision: 1, timestamp: '2026-10-03T10:00:00Z', summary: 'Initial'}]
  });
  const domMs = performance.now() - t0;
  assert.ok(domMs < 500, `DOM render with 10k adversarial objective/title took ${domMs.toFixed(2)} ms`);
  assert.equal(h.el('goal-heading').getAttribute('data-caveman'), 'Deploy service');
  assert.equal(h.el('graph-nodes').children[0].querySelector('.node-title').getAttribute('data-caveman'), advTitle);
  assert.deepEqual(h.errors, []);

  console.log('cavemanUltra linear-time parity and anti-ReDoS regressions passed');
}

function testDenseDagCompoundSvgBatching() {
  // Helper: build a 2-layer bipartite DAG (layer0: L0_0..L0_{a-1}, layer1: L1_0..L1_{b-1}) with exact edgeCount edges.
  // Because it has 2 layers, clientWidth=800 renders horizontal=true and clientWidth=400 renders horizontal=false!
  function buildBipartiteDag(revision, edgeCount, {
    generation = 'g-compound',
    completeCount = 5,
    activeCount = 2,
    retiredSteps = [],
    nextStepId = 'L1_0'
  } = {}) {
    const leftCount = 20;
    const rightCount = 20;
    assert.ok(edgeCount <= leftCount * rightCount);
    const steps = [];
    for (let i = 0; i < leftCount; i++) {
      steps.push({
        id: `L0_${i}`,
        title: `Source ${i}`,
        status: i < completeCount ? 'complete' : 'pending',
        dependsOn: [],
        check: `Check L0_${i}`,
        evidence: []
      });
    }
    let added = 0;
    for (let j = 0; j < rightCount; j++) {
      const deps = [];
      for (let i = 0; i < leftCount && added < edgeCount; i++) {
        deps.push(`L0_${i}`);
        added++;
      }
      steps.push({
        id: `L1_${j}`,
        title: `Target ${j}`,
        status: j < activeCount ? 'in-progress' : 'pending',
        dependsOn: deps,
        check: `Check L1_${j}`,
        evidence: []
      });
    }
    for (const r of retiredSteps) steps.push(r);
    return {
      schemaVersion: 2,
      generation,
      revision,
      taskId: 'compound-dag-task',
      objective: 'Compound DAG test',
      status: 'running',
      executionMode: 'complete-task',
      nextStepId,
      changeSummary: `Rev ${revision}`,
      updatedAt: `2026-10-03T10:00:${String(revision).padStart(2, '0')}Z`,
      scope: {mode: 'complete-task', sinceRevision: 1, baseline: [], claimed: null},
      steps,
      history: [{revision, timestamp: `2026-10-03T10:00:${String(revision).padStart(2, '0')}Z`, summary: `Rev ${revision}`}]
    };
  }

  const countSubpaths = d => (d ? d.split('M').length - 1 : 0);

  // 1. Threshold switching in both directions: 250 -> 300 -> 200 -> 300 with zero leaked SVG nodes
  const h = createPerfLegacyHarness({enableResizeObserver: true, enableRaf: false});
  const svg = h.el('graph-svg');

  // Exactly 250 edges: remains in individual mode (100% untouched behavior)
  h.send(buildBipartiteDag(1, 250, {completeCount: 5, activeCount: 2}));
  const individualPaths250 = svg.querySelectorAll('.edge-path');
  assert.equal(individualPaths250.length, 250, '250 edges must stay in individual per-edge mode');
  assert.equal(svg.querySelectorAll('.edge-path--compound').length, 0);
  assert.equal(svg.querySelectorAll('.edge-arrow-compound').length, 0);
  assert.equal(svg.classList.contains('graph-svg--has-selection'), false);
  assert.ok(individualPaths250.every(p => /^url\(#arrow-(?:default|complete|active)\)$/.test(p.getAttribute('marker-end'))));

  // Cross threshold upward: 250 -> 300 edges (15 right nodes x 20 left deps = 300 edges)
  // L1_0, L1_1 are in-progress -> 40 active edges (2 target nodes)
  // L1_2..L1_14 (13 targets): 5 complete sources each = 65 complete edges, 15 pending sources each = 195 default edges
  // Default selection picks first in-progress step L1_0 (20 incident edges)
  const plan300 = buildBipartiteDag(2, 300, {
    completeCount: 5,
    activeCount: 2,
    retiredSteps: [{
      id: 'R_RETIRED', title: 'Retired step', status: 'retired',
      dependsOn: ['L0_0'], check: 'Check R', evidence: [], retiredReason: 'Obsolete'
    }]
  });
  h.send(plan300);

  // All 250 previous individual edge nodes must be detached (zero leaks)
  assert.ok(individualPaths250.every(p => p.parent === null), 'Switching individual -> compound must detach all individual edge nodes');
  const svgPaths300 = svg.children.filter(c => c.tagName === 'path');
  assert.equal(svgPaths300.length, 8, 'Compound mode with all 4 non-empty buckets uses exactly 8 SVG <path> nodes');
  assert.ok(svgPaths300.every(p => p.getAttribute('marker-end') === undefined), 'Compound paths must not use marker-end');
  assert.equal(svg.classList.contains('graph-svg--has-selection'), true);

  // Verify exact paint order: default -> complete -> active -> highlighted (stroke then arrow per bucket)
  const expectedClasses = [
    ['edge-path', 'edge-path--compound'],
    ['edge-arrow-compound', 'edge-arrow-compound--default'],
    ['edge-path', 'edge-path--compound', 'edge-path--complete'],
    ['edge-arrow-compound', 'edge-arrow-compound--complete'],
    ['edge-path', 'edge-path--compound', 'edge-path--active'],
    ['edge-arrow-compound', 'edge-arrow-compound--active'],
    ['edge-path', 'edge-path--compound', 'edge-path--highlighted'],
    ['edge-arrow-compound', 'edge-arrow-compound--highlighted']
  ];
  expectedClasses.forEach((clsList, idx) => {
    for (const cls of clsList) {
      assert.ok(svgPaths300[idx].classList.contains(cls), `Child ${idx} must have class ${cls}`);
    }
  });
  assert.ok(!svgPaths300[0].classList.contains('edge-path--complete'));
  assert.ok(!svgPaths300[0].classList.contains('edge-path--active'));
  assert.ok(!svgPaths300[0].classList.contains('edge-path--highlighted'));

  // Verify exact bucket separation and cubic-bezier / arrowhead geometry (horizontal layout at width=800)
  const defaultStroke = svgPaths300[0];
  const defaultArrow = svgPaths300[1];
  const completeStroke = svgPaths300[2];
  const completeArrow = svgPaths300[3];
  const activeStroke = svgPaths300[4];
  const activeArrow = svgPaths300[5];
  const hlStroke = svgPaths300[6];
  const hlArrow = svgPaths300[7];

  assert.equal(countSubpaths(defaultStroke.getAttribute('d')), 195, 'Default compound bucket has 195 edges');
  assert.equal(countSubpaths(completeStroke.getAttribute('d')), 65, 'Complete compound bucket has 65 edges');
  assert.equal(countSubpaths(activeStroke.getAttribute('d')), 40, 'Active compound bucket has 40 edges');
  assert.equal(countSubpaths(hlStroke.getAttribute('d')), 20, 'Highlighted overlay has 20 edges incident to L1_0');
  assert.equal(countSubpaths(defaultArrow.getAttribute('d')), 13, 'Default arrowhead path deduplicates to 13 target nodes');
  assert.equal(countSubpaths(completeArrow.getAttribute('d')), 13, 'Complete arrowhead path deduplicates to 13 target nodes');
  assert.equal(countSubpaths(activeArrow.getAttribute('d')), 2, 'Active arrowhead path deduplicates to 2 active targets');
  assert.equal(countSubpaths(hlArrow.getAttribute('d')), 1, 'Highlighted arrowhead path has 1 target anchor for L1_0');

  // Verify exact horizontal arrowhead tangent geometry (ux=1, uy=0 -> tipX = x2 + scale, tipY = y2, symmetric base y)
  const parseFirstArrow = d => {
    const m = /^M(-?\d+(?:\.\d+)?) (-?\d+(?:\.\d+)?)L(-?\d+(?:\.\d+)?) (-?\d+(?:\.\d+)?)L(-?\d+(?:\.\d+)?) (-?\d+(?:\.\d+)?)Z/.exec(d);
    assert.ok(m, 'Arrowhead must be a closed triangle subpath: ' + d);
    return {b1x: Number(m[1]), b1y: Number(m[2]), tipX: Number(m[3]), tipY: Number(m[4]), b2x: Number(m[5]), b2y: Number(m[6])};
  };
  const horizArrow = parseFirstArrow(activeArrow.getAttribute('d'));
  assert.equal(horizArrow.b1x, horizArrow.b2x, 'Horizontal arrowhead base corners share X');
  assert.ok(horizArrow.tipX > horizArrow.b1x, 'Horizontal arrowhead points +X');
  assert.ok(Math.abs((horizArrow.b1y + horizArrow.b2y) / 2 - horizArrow.tipY) < 0.2, 'Horizontal arrowhead is symmetric around tipY');
  assert.ok(Math.abs((horizArrow.tipX - horizArrow.b1x) - 12) < 0.2, 'Active arrowhead length = 10 * 1.2 = 12px');

  // 2. Step-selection edge highlighting in compound mode (clicking another step updates ONLY highlighted overlay)
  let baseWrites = 0;
  for (const baseEl of [defaultStroke, defaultArrow, completeStroke, completeArrow, activeStroke, activeArrow]) {
    const orig = baseEl.setAttribute.bind(baseEl);
    baseEl.setAttribute = (k, v) => { baseWrites++; return orig(k, v); };
  }
  const nodeL0_0 = h.el('graph-nodes').children.find(n => n.querySelector('.node-id').textContent === 'L0_0');
  const nodeL1_19 = h.el('graph-nodes').children.find(n => n.querySelector('.node-id').textContent === 'L1_19');
  h.resetCounts();
  nodeL0_0.listeners.click();
  assert.equal(baseWrites, 0, 'Clicking a step must not rewrite base compound buckets');
  const selectedStrokes = () => svg.querySelectorAll('.edge-path--highlighted');
  const selectedArrows = () => svg.querySelectorAll('.edge-arrow-compound--highlighted');
  assert.equal(selectedStrokes().length, 2, 'Mixed states must stay distinct on selection');
  assert.equal(selectedArrows().length, 2);
  assert.equal(selectedStrokes()[1], hlStroke, 'Selection reuses the active stroke');
  assert.equal(selectedArrows()[1], hlArrow, 'Selection reuses the active arrows');
  assert.ok(hlStroke.classList.contains('edge-path--active'));
  assert.ok(hlArrow.classList.contains('edge-arrow-compound--active'));
  assert.ok(selectedStrokes()[0].classList.contains('edge-path--complete'));
  assert.ok(selectedArrows()[0].classList.contains('edge-arrow-compound--complete'));
  assert.deepEqual(selectedStrokes().map(p => countSubpaths(p.getAttribute('d'))), [13, 2]);
  assert.deepEqual(selectedArrows().map(p => countSubpaths(p.getAttribute('d'))), [13, 2]);
  assert.equal(svg.classList.contains('graph-svg--has-selection'), true);

  // Clicking an isolated node (L1_19 has 0 edges) or retired step cleanly removes highlighted overlay & selection class
  nodeL1_19.listeners.click();
  assert.equal(hlStroke.parent, null, 'Selecting step with 0 incident edges detaches highlighted stroke path');
  assert.equal(hlArrow.parent, null, 'Selecting step with 0 incident edges detaches highlighted arrow path');
  assert.equal(svg.classList.contains('graph-svg--has-selection'), false);
  assert.equal(svg.children.filter(c => c.tagName === 'path').length, 6);

  // Clicking back to L0_0 reattaches highlighted overlay at the top of paint order
  nodeL0_0.listeners.click();
  assert.equal(svg.classList.contains('graph-svg--has-selection'), true);
  assert.equal(svg.children.filter(c => c.tagName === 'path').length, 10);
  assert.ok(svg.children[svg.children.length - 2].classList.contains('edge-path--highlighted'));
  assert.ok(svg.children[svg.children.length - 1].classList.contains('edge-arrow-compound--highlighted'));

  // Clicking retired step removes highlighted overlay cleanly
  h.el('retired-list').children[0].listeners.click();
  assert.equal(svg.classList.contains('graph-svg--has-selection'), false);
  assert.equal(svg.children.filter(c => c.tagName === 'path').length, 6);
  nodeL0_0.listeners.click(); // restore selection for resize & status tests

  // 3. Status-only update in compound mode: remove all active edges -> active bucket detaches cleanly, then returns before highlighted
  const plan300NoActive = buildBipartiteDag(3, 300, {
    completeCount: 5, activeCount: 0, retiredSteps: plan300.steps.slice(-1)
  });
  h.send(plan300NoActive);
  assert.equal(activeStroke.parent, null, 'Empty active compound stroke bucket must detach');
  assert.equal(activeArrow.parent, null, 'Empty active compound arrow bucket must detach');
  assert.equal(svg.children.filter(c => c.tagName === 'path').length, 6);
  assert.equal(countSubpaths(completeStroke.getAttribute('d')), 75, 'Complete bucket grows to 75 when active steps become pending');
  assert.equal(countSubpaths(defaultStroke.getAttribute('d')), 225, 'Default bucket grows to 225');
  assert.equal(selectedStrokes().length, 1);
  assert.equal(countSubpaths(selectedStrokes()[0].getAttribute('d')), 15);
  assert.ok(selectedArrows()[0].classList.contains('edge-arrow-compound--complete'));

  const plan300ActiveAgain = buildBipartiteDag(4, 300, {
    completeCount: 5, activeCount: 1, retiredSteps: plan300.steps.slice(-1)
  });
  h.send(plan300ActiveAgain);
  const pathsAfterReactivate = svg.children.filter(c => c.tagName === 'path');
  assert.equal(pathsAfterReactivate.length, 10);
  assert.deepEqual(selectedArrows().map(p => countSubpaths(p.getAttribute('d'))), [14, 1]);
  assert.ok(pathsAfterReactivate[4].classList.contains('edge-path--active'), 'Re-created active bucket inserts before highlighted');
  assert.ok(pathsAfterReactivate[6].classList.contains('edge-path--highlighted'), 'Highlighted remains last in paint order');

  // 4. Resize in compound mode (horizontal 800px -> vertical 400px): 0 SVG path creates, vertical arrowhead tangent (ux=0, uy=1)
  h.resetCounts();
  h.observers[0].trigger(400);
  assert.equal(h.counts.svgPathCreates, 0, 'Resize in compound mode must reuse all compound <path> nodes');
  const vertArrow = parseFirstArrow(svg.querySelector('.edge-arrow-compound--active').getAttribute('d'));
  assert.equal(vertArrow.b1y, vertArrow.b2y, 'Vertical arrowhead base corners share Y');
  assert.ok(vertArrow.tipY > vertArrow.b1y, 'Vertical arrowhead points +Y');
  assert.ok(Math.abs((vertArrow.b1x + vertArrow.b2x) / 2 - vertArrow.tipX) < 0.2, 'Vertical arrowhead is symmetric around tipX');
  assert.ok(Math.abs((vertArrow.tipY - vertArrow.b1y) - 12) < 0.2, 'Vertical active arrowhead length = 12px');

  // 5. Cross threshold back down: 300 -> 200 edges -> all compound paths detached, 200 individual edges rendered
  const compoundBeforeDown = svg.children.filter(c => c.tagName === 'path');
  assert.equal(compoundBeforeDown.length, 10);
  h.send(buildBipartiteDag(5, 200, {completeCount: 5, activeCount: 2}));
  assert.ok(compoundBeforeDown.every(p => p.parent === null), 'Switching compound -> individual must detach every compound path');
  assert.equal(svg.classList.contains('graph-svg--has-selection'), false);
  assert.equal(svg.querySelectorAll('.edge-path--compound').length, 0);
  assert.equal(svg.querySelectorAll('.edge-arrow-compound').length, 0);
  const individualPaths200 = svg.children.filter(c => c.tagName === 'path');
  assert.equal(individualPaths200.length, 200, 'Downward crossing restores exact 200 individual edge paths');
  assert.ok(individualPaths200.every(p => /^url\(#arrow-(?:default|complete|active)\)$/.test(p.getAttribute('marker-end'))));

  // 6. Cross upward again (200 -> 300), then plan generation reset to small DAG (10 edges): zero leaked SVG nodes
  h.send(buildBipartiteDag(6, 300, {completeCount: 5, activeCount: 2}));
  const compoundBeforeReset = svg.children.filter(c => c.tagName === 'path');
  assert.equal(compoundBeforeReset.length, 10);
  h.send(buildBipartiteDag(1, 10, {generation: 'g-compound-reset', completeCount: 2, activeCount: 1}));
  assert.ok(compoundBeforeReset.every(p => p.parent === null), 'Generation reset must detach all compound paths');
  assert.equal(svg.classList.contains('graph-svg--has-selection'), false);
  assert.equal(svg.children.filter(c => c.tagName === 'path').length, 10);

  // 7. Retired-step boundary check: 260 raw deps (13 targets x 20 sources) where 13 point to retired L0_0 -> 247 active edges -> stays individual!
  const boundaryRetired = buildBipartiteDag(2, 260, {generation: 'g-compound-reset', completeCount: 0, activeCount: 0});
  boundaryRetired.steps[0].status = 'retired';
  boundaryRetired.steps[0].retiredReason = 'Retired source';
  h.send(boundaryRetired);
  assert.equal(svg.querySelectorAll('.edge-path--compound').length, 0, 'Retired edges excluded from 250-edge compound threshold');
  assert.equal(svg.children.filter(c => c.tagName === 'path').length, 247);

  assert.deepEqual(h.errors, []);
  console.log('Dense DAG compound SVG batching, threshold switching, bucket separation, and highlighting regressions passed');
}

async function testCoordinationWindowingAndLazyPre() {
  const mkItems = (count, versionMap = {}) => Array.from({length: count}, (_, i) => {
    const rec = attempt(`att-${i}`, `step-${i % 5}`, i === 0 ? 'active' : 'released');
    rec.value.version = versionMap[i] ?? 1;
    rec.value.notes = `payload-${i}`;
    return rec;
  });

  function coordFixture(initialCount, {spyStringify = false} = {}) {
    const state = {
      view: serviceView(),
      items: mkItems(initialCount),
      stringifyCalls: 0
    };
    state.view.coordination.store_sequence = 1;
    state.view.coordination.next_cursor = null;
    state.view.coordination.total_counts = {
      attempts: initialCount, reservations: 0, holds: 0, reviews: 0, invalidations: 0, orphan_uses: 0
    };
    let droppedFocus = null;
    let lastFocusOptions = null;

    const h = serviceHarness(url => {
      if (url === '/api/plans/service-plan') return response(state.view);
      if (url.startsWith('/api/plans/service-plan/coordination')) {
        const query = new URLSearchParams(url.split('?')[1]);
        const start = query.get('after') ? Number(query.get('after')) : 0;
        const limit = Number(query.get('limit') || '100');
        const slice = state.items.slice(start, start + limit);
        const next = start + slice.length < state.items.length ? String(start + slice.length) : null;
        return response({
          plan_id: state.view.plan_id,
          revision: state.view.metadata.revision,
          store_sequence: state.view.coordination.store_sequence,
          total_counts: state.view.coordination.total_counts,
          items: slice,
          next_cursor: next
        });
      }
      if (url.startsWith('/api/plans/service-plan/events')) return response({events: []});
      assert.fail('Unexpected endpoint ' + url);
    }, {setup: ({el, body, context}) => {
      const doc = context.document;
      body.ownerDocument = doc;
      const list = el('coordination-list');
      const remove = list.removeChild.bind(list);
      list.removeChild = child => {
        if (doc.activeElement && child.contains(doc.activeElement)) {
          droppedFocus = doc.activeElement;
          doc.activeElement = body;
        }
        return remove(child);
      };
      const origCreate = doc.createElement.bind(doc);
      doc.createElement = tag => {
        const node = origCreate(tag);
        const origFocus = node.focus.bind(node);
        node.focus = opts => { lastFocusOptions = opts; return origFocus(); };
        return node;
      };
      if (spyStringify) {
        const OrigJSON = JSON;
        context.JSON = {
          parse: OrigJSON.parse.bind(OrigJSON),
          stringify(...args) {
            if (args[1] === null && args[2] === 2) state.stringifyCalls++;
            return OrigJSON.stringify(...args);
          }
        };
      }
      body.appendChild(list);
      body.appendChild(el('details-title'));
    }});
    return {
      h, state,
      droppedFocus: () => droppedFocus,
      resetDroppedFocus: () => { droppedFocus = null; },
      lastFocusOptions: () => lastFocusOptions
    };
  }

  // Search must include records beyond the current window, also across polls.
  {
    const {h, state} = coordFixture(350);
    await h.settle();
    const list = h.el('coordination-list');
    const search = h.el('coordination-search');
    const filter = value => {
      search.value = value;
      search.listeners.input();
    };
    assert.equal(h.el('coordination-filter').hidden, false);
    assert.doesNotMatch(list.textContent, /att-300/);
    filter('ATT-300');
    assert.equal(list.children.length, 1);
    const row = list.children[0];
    assert.match(row.querySelector('summary').textContent, /att-300/);
    row.open = true;
    row.listeners.toggle();
    assert.equal(JSON.parse(row.querySelector('pre').textContent).attempt_id, 'att-300');
    state.items = mkItems(350, {300: 2});
    state.view.coordination.store_sequence++;
    await h.tick();
    assert.equal(list.children[0], row);
    assert.equal(JSON.parse(row.querySelector('pre').textContent).version, 2);
    filter('no such attempt');
    assert.match(list.textContent, /No matching coordination records/);
    filter('released');
    assert.equal(list.querySelectorAll('details').length, 100);
    list.querySelector('button').listeners.click();
    assert.equal(list.querySelectorAll('details').length, 200);
    assert.doesNotMatch(list.textContent, /att-0\b/);
    filter('');
    assert.match(list.textContent, /att-0\b/);
  }

  // 1. Boundary test: 250 items (unwindowed, eager <pre>, no button) -> 251 items (windowed to 100 + open preserved + button)
  {
    const {h, state, droppedFocus, resetDroppedFocus, lastFocusOptions} = coordFixture(250);
    await h.settle();
    const list = h.el('coordination-list');
    assert.equal(list.children.length, 250, '250 items render unwindowed with no Show more button');
    assert.equal(list.querySelector('button'), null);
    assert.ok(list.children.every(d => d.querySelector('pre').textContent.length > 0), 'All <= 250 items populate <pre> eagerly');
    assert.equal(JSON.parse(list.children[0].querySelector('pre').textContent).attempt_id, 'att-0');
    assert.equal(JSON.parse(list.children[249].querySelector('pre').textContent).attempt_id, 'att-249');

    // Open item #200 and focus closed item #150 before crossing 250 -> 251
    const item200 = list.children[200];
    const item150 = list.children[150];
    const item0 = list.children[0];
    item200.open = true;
    const summary150 = item150.querySelector('summary');
    summary150.focus();
    assert.equal(h.context.document.activeElement, summary150);

    state.items = mkItems(251);
    state.view.coordination.store_sequence = 2;
    state.view.coordination.total_counts.attempts = 251;
    await h.tick();

    assert.equal(list.children.length, 102, '251 items with 1 open out-of-window item -> 100 + 1 open + 1 button');
    assert.equal(list.children[0], item0, 'In-window item #0 reuses exact <details> node');
    assert.equal(list.children[100], item200, 'Open item #200 preserved in public order beyond index 99');
    assert.equal(item200.open, true);
    assert.equal(item150.parent, null, 'Evicted closed item #150 detached cleanly');
    const btn = list.children[101];
    assert.equal(btn.tagName, 'button');
    assert.equal(btn.type, 'button');
    assert.equal(btn.className, 'coordination-load-more');
    assert.equal(btn.getAttribute('aria-controls'), 'coordination-list');
    assert.equal(btn.textContent, 'Show more coordination items (150 remaining)');
    assert.equal(droppedFocus(), summary150, 'Detaching focused closed item #150 triggered native focus drop');
    assert.equal(h.context.document.activeElement, item200.querySelector('summary'),
      'Focus transfers to nearest surviving <summary> when focused row detaches');
    assert.equal(lastFocusOptions()?.preventScroll, true);

    // Closing item #200 (now focused at row index 100) and polling detaches it cleanly -> focus moves to surviving row #99
    item200.open = false;
    resetDroppedFocus();
    state.view.coordination.store_sequence = 3;
    await h.tick();
    assert.equal(item200.parent, null, 'Closing out-of-window item #200 detaches it on next poll');
    assert.equal(list.children.length, 101);
    assert.equal(btn.textContent, 'Show more coordination items (151 remaining)');
    assert.equal(droppedFocus(), item200.querySelector('summary'));
    assert.equal(h.context.document.activeElement, list.children[99].querySelector('summary'),
      'Evicting focused row #100 moves focus to nearest surviving <summary> (#99), not Show more');
    assert.equal(lastFocusOptions()?.preventScroll, true);
    assert.deepEqual(h.errors, []);
  }

  // 2. Lazy <pre> population on toggle, live refresh while closed & open, zero eager stringify, bounded polls (500 items)
  {
    const {h, state} = coordFixture(500, {spyStringify: true});
    await h.settle();
    const list = h.el('coordination-list');
    assert.equal(list.children.length, 101, '500 items window to 100 + 1 button');
    assert.equal(list.querySelectorAll('details').length, 100);
    assert.equal(state.stringifyCalls, 0, 'Closed windowed coordination items must not call JSON.stringify on initial render');
    assert.ok(list.querySelectorAll('details').every(d => d.querySelector('pre').textContent === ''),
      'All closed windowed <pre> nodes start empty');
    assert.equal(list.children[100].textContent, 'Show more coordination items (400 remaining)');

    // Open item #0 -> toggle populates exact pretty JSON on demand
    const d0 = list.children[0];
    const d3 = list.children[3];
    const d50 = list.children[50];
    d0.open = true;
    d0.listeners.toggle();
    assert.equal(state.stringifyCalls, 1, 'Opening 1 item stringifies exactly once');
    assert.equal(d0.querySelector('pre').textContent, JSON.stringify(state.items[0].value, null, 2));
    assert.equal(d3.querySelector('pre').textContent, '', 'Other closed items remain empty');

    // Close item #0, open item #3
    d0.open = false;
    d0.listeners.toggle();
    d3.open = true;
    d3.listeners.toggle();
    assert.equal(state.stringifyCalls, 2);

    // Poll update mutates closed item #0 (v2), open item #3 (v5), closed item #50 (v9), plus adds 5 new items (505 total)
    state.items = mkItems(505, {0: 2, 3: 5, 50: 9});
    state.view.coordination.store_sequence = 2;
    state.view.coordination.total_counts.attempts = 505;
    await h.tick();
    assert.equal(list.children.length, 101, 'DOM stays strictly bounded at 101 across growing polls');
    assert.equal(list.children[100].textContent, 'Show more coordination items (405 remaining)');
    assert.equal(state.stringifyCalls, 3, 'Poll only stringifies the 1 open changed item (#3), never closed items');
    assert.equal(JSON.parse(d3.querySelector('pre').textContent).version, 5, 'Already-open item #3 updates live on poll');
    assert.equal(d50.querySelector('pre').textContent, '', 'Closed item #50 stays empty until opened');

    // Unchanged poll for open item #3 must preserve <pre> text node identity and skip JSON.stringify
    const d3PreTextNode = d3.querySelector('pre').firstChild;
    state.view.coordination.store_sequence = 3;
    await h.tick();
    assert.equal(state.stringifyCalls, 3, 'Unchanged open item skips JSON.stringify');
    assert.equal(d3.querySelector('pre').firstChild, d3PreTextNode, 'Unchanged open <pre> preserves exact text node');

    // Reopen closed item #0 -> renders fresh v2 JSON! Open item #50 -> renders fresh v9 JSON!
    d0.open = true;
    d0.listeners.toggle();
    assert.equal(JSON.parse(d0.querySelector('pre').textContent).version, 2, 'Reopened closed item #0 renders fresh v2');
    d50.open = true;
    d50.listeners.toggle();
    assert.equal(JSON.parse(d50.querySelector('pre').textContent).version, 9, 'Newly opened closed item #50 renders fresh v9');
    assert.deepEqual(h.errors, []);
  }

  // 3. "Show more" expansion, open-item skip counting, button removal, focus handoff, identity reset & downward transition
  {
    const {h, state, droppedFocus, resetDroppedFocus, lastFocusOptions} = coordFixture(260);
    await h.settle();
    const list = h.el('coordination-list');
    const btn = list.querySelector('button');
    assert.equal(btn.textContent, 'Show more coordination items (160 remaining)');

    // Focus button and expand once -> 200 items + button (60 remaining), focus moves to first newly revealed <summary> (#100)
    btn.focus();
    btn.listeners.click();
    assert.equal(list.children.length, 201);
    assert.equal(btn.textContent, 'Show more coordination items (60 remaining)');
    assert.equal(h.context.document.activeElement, list.children[100].querySelector('summary'),
      'Activating Show more moves focus to first newly revealed <summary> even when more pages remain');
    assert.equal(lastFocusOptions(), undefined, 'Explicit Show more expansion uses plain focus() so offscreen summaries scroll into view');
    assert.equal(droppedFocus(), null);
    assert.equal(list.children[150].querySelector('pre').textContent, '', 'Newly revealed closed rows stay lazy');

    // Second click exhausts remaining 60 -> all 260 shown, button removed, focus shifts to first newly revealed summary (#200)
    btn.focus();
    btn.listeners.click();
    assert.equal(list.children.length, 260);
    assert.equal(list.querySelector('button'), null, 'Button removed once all items are visible');
    assert.equal(droppedFocus(), btn);
    assert.equal(h.context.document.activeElement, list.children[200].querySelector('summary'),
      'Removing focused Show more button shifts focus to first newly revealed <summary>');
    assert.equal(lastFocusOptions(), undefined, 'Final Show more expansion uses plain focus() so newly revealed summary stays visible');

    // Plan identity change (epoch) resets expanded window back to default 100 and clears open state
    const openItem5 = list.children[5];
    openItem5.open = true;
    resetDroppedFocus();
    state.view.metadata.epoch = 'epoch-coord-reset-1';
    state.items = mkItems(400);
    state.view.coordination.store_sequence = 10;
    await h.tick();
    assert.equal(list.children.length, 101, 'Epoch reset restores default 100 window + button');
    assert.equal(list.children[100].textContent, 'Show more coordination items (300 remaining)');
    assert.notEqual(list.children[5], openItem5, 'Epoch reset creates fresh coordination nodes');
    assert.equal(list.children[5].open, false);

    // Expand once, then change plan generation -> resets back to default 100
    list.children[100].listeners.click();
    assert.equal(list.children.length, 201);
    state.view.metadata.generation = state.view.legacy_snapshot.generation = 'gen-coord-reset-2';
    state.view.coordination.store_sequence = 11;
    await h.tick();
    assert.equal(list.children.length, 101, 'Generation reset restores default 100 window + button');
    assert.equal(list.children[100].textContent, 'Show more coordination items (300 remaining)');

    // Focus item #50 then reset identity to 5 items (no button survives) -> focus shifts to nearest surviving <summary> (#4)
    const summary50 = list.children[50].querySelector('summary');
    summary50.focus();
    resetDroppedFocus();
    state.view.metadata.epoch = 'epoch-coord-small';
    state.items = mkItems(5);
    state.view.coordination.store_sequence = 12;
    await h.tick();
    assert.equal(list.children.length, 5);
    assert.equal(list.querySelector('button'), null);
    assert.equal(droppedFocus(), summary50);
    assert.equal(h.context.document.activeElement, list.children[4].querySelector('summary'),
      'Without Show more button, focus falls back to nearest surviving <summary>');
    assert.equal(lastFocusOptions()?.preventScroll, true);

    // External focus must never be stolen when coordination rows evict
    const outside = h.el('details-title');
    outside.focus();
    state.items = mkItems(300);
    state.view.coordination.store_sequence = 13;
    await h.tick();
    assert.equal(h.context.document.activeElement, outside, 'External focus must not be stolen during coordination windowing');

    // Windowed (300) -> unwindowed (150) on same plan identity: lazy closed items eagerly populate <pre>, button removed
    assert.equal(list.children.length, 101);
    assert.equal(list.children[50].querySelector('pre').textContent, '');
    state.items = mkItems(150);
    state.view.coordination.store_sequence = 14;
    await h.tick();
    assert.equal(list.children.length, 150);
    assert.equal(list.querySelector('button'), null);
    assert.ok(list.children.every(d => d.querySelector('pre').textContent.length > 0),
      'Transitioning windowed -> unwindowed eagerly populates all <pre> nodes');
    assert.deepEqual(h.errors, []);
  }

  // 4. Out-of-window open item skipped cleanly when counting +100 batch reveal
  {
    const {h, state, lastFocusOptions} = coordFixture(250);
    await h.settle();
    const list = h.el('coordination-list');
    const item105 = list.children[105];
    item105.open = true;
    state.items = mkItems(350);
    state.view.coordination.store_sequence = 2;
    await h.tick();
    // 0..99 + open #105 + button (249 remaining) = 102 children
    assert.equal(list.children.length, 102);
    const btn = list.children[101];
    assert.equal(btn.textContent, 'Show more coordination items (249 remaining)');
    btn.focus();
    btn.listeners.click();
    // Reveals 100 NEW hidden items (skipping already-open #105) -> 201 items + button (149 remaining)
    assert.equal(list.children.length, 202);
    assert.equal(list.children[105], item105);
    assert.equal(item105.open, true);
    assert.equal(btn.textContent, 'Show more coordination items (149 remaining)');
    assert.equal(h.context.document.activeElement, list.children[100].querySelector('summary'),
      'Show more moves focus to first newly revealed <summary> (#100) while additional pages remain');
    assert.equal(lastFocusOptions(), undefined);
    assert.deepEqual(h.errors, []);
  }

  // 5. Multi-page "Show more" expansion, polling top-row eviction, button shrink, and empty-list focus preservation
  {
    const {h, state, droppedFocus, resetDroppedFocus, lastFocusOptions} = coordFixture(350);
    await h.settle();
    const list = h.el('coordination-list');
    const btn = list.querySelector('button');
    assert.equal(btn.textContent, 'Show more coordination items (250 remaining)');

    // 5a. Expanding a 350-item list via "Show more" when more pages remain focuses first newly revealed <summary>
    btn.focus();
    btn.listeners.click();
    assert.equal(list.children.length, 201);
    assert.equal(btn.textContent, 'Show more coordination items (150 remaining)');
    assert.equal(h.context.document.activeElement, list.children[100].querySelector('summary'),
      'First expansion on 350-item list focuses newly revealed row #100 summary');
    assert.equal(lastFocusOptions(), undefined);

    btn.focus();
    btn.listeners.click();
    assert.equal(list.children.length, 301);
    assert.equal(btn.textContent, 'Show more coordination items (50 remaining)');
    assert.equal(h.context.document.activeElement, list.children[200].querySelector('summary'),
      'Second expansion on 350-item list focuses newly revealed row #200 summary');
    assert.equal(lastFocusOptions(), undefined);

    // 5b. Polling eviction of a focused top row focuses nearest surviving <summary> at that index (not "Show more")
    state.view.metadata.epoch = 'epoch-top-evict';
    state.items = mkItems(350);
    state.view.coordination.store_sequence = 2;
    await h.tick();
    assert.equal(list.children.length, 101);
    const evictedRow = list.children[2];
    const evictedSummary = evictedRow.querySelector('summary');
    evictedSummary.focus();
    resetDroppedFocus();
    // Move att-2 to the end (past window boundary 100) as if released and reordered
    const reordered = state.items.filter(it => it.value.attempt_id !== 'att-2');
    reordered.push(state.items[2]);
    state.items = reordered;
    state.view.coordination.store_sequence = 3;
    await h.tick();
    assert.equal(evictedRow.parent, null, 'Evicted row att-2 must detach');
    assert.equal(droppedFocus(), evictedSummary);
    assert.equal(h.context.document.activeElement, list.children[2].querySelector('summary'),
      'Polling eviction of focused top row #2 focuses surviving row #2 <summary> rather than jumping to Show more');
    assert.equal(list.children[2].querySelector('summary').textContent.includes('att-3'), true);
    assert.equal(lastFocusOptions()?.preventScroll, true);

    // 5c. Focused "Show more" button removed by poll when list shrinks (no newly revealed rows) -> last surviving <summary>
    const shrinkBtn = list.querySelector('button');
    assert.ok(shrinkBtn);
    shrinkBtn.focus();
    resetDroppedFocus();
    state.items = state.items.slice(0, 80);
    state.view.coordination.store_sequence = 4;
    await h.tick();
    assert.equal(list.children.length, 80);
    assert.equal(list.querySelector('button'), null);
    assert.equal(droppedFocus(), shrinkBtn);
    assert.equal(h.context.document.activeElement, list.children[79].querySelector('summary'),
      'Removing focused Show more button on shrink focuses last surviving <summary>');
    assert.equal(lastFocusOptions()?.preventScroll, true);

    // 5d. Transitioning from a focused row to an empty list focuses tabindex="-1" empty-state <p> (never document.body)
    const soleSummary = list.children[0].querySelector('summary');
    soleSummary.focus();
    resetDroppedFocus();
    state.items = [];
    state.view.coordination.store_sequence = 5;
    state.view.coordination.total_counts.attempts = 0;
    await h.tick();
    assert.equal(list.children.length, 1);
    const emptyMsg = list.children[0];
    assert.equal(emptyMsg.className, 'empty-message');
    assert.equal(emptyMsg.getAttribute('tabindex'), '-1');
    assert.equal(droppedFocus(), soleSummary);
    assert.equal(h.context.document.activeElement, emptyMsg,
      'Transitioning from focused row to empty list focuses tabindex=-1 empty-state paragraph');
    assert.equal(lastFocusOptions()?.preventScroll, true);

    // 5e. Repopulating from empty while empty-state <p> is focused hands focus cleanly to first row <summary>
    resetDroppedFocus();
    state.items = mkItems(350);
    state.view.coordination.store_sequence = 6;
    state.view.coordination.total_counts.attempts = 350;
    await h.tick();
    assert.equal(droppedFocus(), emptyMsg);
    assert.equal(h.context.document.activeElement, list.children[0].querySelector('summary'),
      'Repopulating from focused empty-state paragraph moves focus to first row <summary>');
    assert.equal(lastFocusOptions()?.preventScroll, true);

    // 5f. Transitioning from focused "Show more" button to an empty list (epoch reset) focuses tabindex="-1" empty-state <p>
    const emptyBtn = list.querySelector('button');
    assert.ok(emptyBtn);
    emptyBtn.focus();
    resetDroppedFocus();
    state.view.metadata.epoch = 'epoch-empty-reset';
    state.items = [];
    state.view.coordination.store_sequence = 7;
    state.view.coordination.total_counts.attempts = 0;
    await h.tick();
    assert.equal(list.children.length, 1);
    assert.equal(list.children[0], emptyMsg);
    assert.equal(emptyMsg.getAttribute('tabindex'), '-1');
    assert.equal(droppedFocus(), emptyBtn);
    assert.equal(h.context.document.activeElement, emptyMsg,
      'Transitioning from focused Show more button to empty list focuses tabindex=-1 empty-state paragraph');
    assert.equal(lastFocusOptions()?.preventScroll, true);
    assert.deepEqual(h.errors, []);
  }

  console.log('Coordination list windowing, lazy <pre> refresh, focus handoff, and identity reset regressions passed');
}

(async () => {
  if (process.argv[2] === '--case' && process.argv[3] === 'roadmap') {
    assert.equal(process.argv.length, 4, 'Unknown focused DOM scenario');
    await testFullDependencyMap();
    await testLongDependencyMap();
    await testRoadmapRevision();
    await testRoadmapHostileAndLegacy();
    console.log('Service roadmap regressions passed');
    return;
  }
  if (process.argv[2] === '--case' && process.argv[3] === 'plan-management') {
    assert.equal(process.argv.length, 4, 'Unknown focused DOM scenario');
    await testManagedPlanIndex();
    return testManagedPlanIndexBoundaries();
  }
  if (process.argv[2] === '--case' && process.argv[3] === 'stable-publication') {
    assert.equal(process.argv.length, 4, 'Unknown focused DOM scenario');
    await testStablePublication();
    return testStablePublicationWarnings();
  }
  if (process.argv[2] === '--case' && process.argv[3] === 'compact-index-core') {
    assert.equal(process.argv.length, 4, 'Unknown focused DOM scenario');
    return testCompactIndexCore();
  }
  if (process.argv[2] === 'compact-index-core') return testCompactIndexCore();
  if (process.argv[2] === '--case' && process.argv[3] === 'compact-index-errors') {
    assert.equal(process.argv.length, 4, 'Unknown focused DOM scenario');
    return testCompactIndexErrors();
  }
  if (process.argv[2] === 'compact-index-errors') return testCompactIndexErrors();
  if (process.argv[2] === '--case' && process.argv[3] === 'compact-index-statuses') {
    assert.equal(process.argv.length, 4, 'Unknown focused DOM scenario');
    return testCompactIndexStatuses();
  }
  if (process.argv[2] === '--case' && process.argv[3] === 'compact-index-default-limit') {
    assert.equal(process.argv.length, 4, 'Unknown focused DOM scenario');
    return testCompactIndexLimit('/api/plan-index', 25);
  }
  if (process.argv[2] === '--case' && process.argv[3] === 'compact-index-max-limit') {
    assert.equal(process.argv.length, 4, 'Unknown focused DOM scenario');
    return testCompactIndexLimit('/api/plan-index?limit=100', 100);
  }
  if (process.argv[2] === 'expanded-unchanged') return testExpandedDetailsUnchanged();
  if (process.argv[2] === 'expanded-unrelated') return testExpandedDetailsUnrelatedAddition();
  if (process.argv[2] === 'recovery-warnings') return testRecoveryWarnings();
  assert.equal(process.argv.length, 2, 'Unknown focused DOM scenario');
  testLegacy(); // Absent body mode remains legacy.
  testLegacy('legacy');
  await testService();
  await testFullDependencyMap();
  await testLongDependencyMap();
  await testRoadmapRevision();
  await testRoadmapHostileAndLegacy();
  await testServiceIndex();
  await testExpandedDetailsUnchanged();
  await testExpandedDetailsUnrelatedAddition();
  await testRecoveryWarnings();
  await testStablePublication();
  await testStablePublicationWarnings();
  await testCompactIndexCore();
  await testCompactIndexErrors();
  await testCompactIndexStatuses();
  await testCompactIndexLimit('/api/plan-index', 25);
  await testCompactIndexLimit('/api/plan-index?limit=100', 100);
  await testManagedPlanIndex();
  await testManagedPlanIndexBoundaries();
  await testEtag304IdleAndPureTimeWarnings();
  await testCrossPlanFenceNoLivelock();
  await testDroppedConnectionBackoffAndVisibility();
  await testIncrementalRenderAndKeyedIndex();
  await testIndexRelativeTimesRefreshOn304();
  await testProxyStrippedAndMalformedHeadersFallback();
  testEvaluatePlanUpdateFastPath();
  testIncrementalDagSvgAndNodes();
  testIncrementalHistoryAndDetails();
  await testKeyedRoadmapNodeIdentityAndFocus();
  await testServiceEventsWindowingAndReuse();
  testResizeObserverAndRafCoalescing();
  await testBundleIncrementalHistory();
  await testBundleAbortsSupersededDrains();
  await testBundleBootstrapSingleFetchAndNoFence();
  await testBundleOverflowPaginationAndFinalFence();
  await testBundleFallbackAndUpgradedPaginationLimits();
  await testEventDrain413HalvingAndBundle413Fallback();
  testCavemanLinearParityAndPerformance();
  testDenseDagCompoundSvgBatching();
  await testDenseProvisionalDependencies();
  await testCoordinationWindowingAndLazyPre();
})().catch(error => {console.error(error); process.exitCode = 1;});
