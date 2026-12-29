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
    Date: date, URLSearchParams, encodeURIComponent,
    fetch: async (url, options) => {
      assert.equal(options.cache, 'no-store'); assert.equal(options.credentials, 'same-origin');
      assert.ok(!options.method || options.method === 'GET');
      assert.ok(!options.headers || !options.headers.Authorization);
      calls.push(url); active++; maximumActive = Math.max(maximumActive, active);
      try {
        return await (warnings !== null && url === body.dataset.recoveryWarningsUrl
          ? warnings(url, calls.length) : responder(url, calls.length));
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
const response = (value, status = 200) => ({ok: status >= 200 && status < 300, status, json: async () => JSON.parse(JSON.stringify(value))});

function roadmapFixture(view, readiness = true) {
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
    body.ownerDocument = context.document;
    body.appendChild(el('roadmap-panel')).hidden = true;
    const scroll = el('roadmap-panel').appendChild(el('roadmap-scroll'));
    scroll.appendChild(el('roadmap-list'));
    scroll.appendChild(el('roadmap-completed')).appendChild(el('roadmap-completed-list'));
    body.appendChild(el('dependency-map')).open = true;
    el('dependency-map').appendChild(el('dependency-map-toggle')).hidden = true;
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
  assert.equal(h.el('graph-nodes').children.length, 2);
  assert.equal(h.el('next-step-meta').hidden, true);
  assert.ok(h.el('graph-nodes').querySelectorAll('.node-next-badge').every(badge => badge.hidden));
  assert.equal(h.el('dependency-map-toggle').hidden, false);
  assert.equal(h.el('dependency-map').open, false);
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
  assert.equal(h.el('graph-nodes').children.length, 3);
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
  assert.ok(h.el('graph-nodes').querySelectorAll('.node-next-badge').every(badge => badge.hidden));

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

  // A disconnect retains the last complete view; recovery restarts event history from zero.
  failNext = true;
  await h.tick();
  assert.equal(h.el('conn-label').textContent, 'Offline');
  assert.equal(h.el('reconnect-banner').hidden, false);
  assert.equal(h.el('service-events').children.length, 206);
  const reconnectStart = h.calls.length;
  await h.tick();
  assert.ok(h.calls.slice(reconnectStart).includes('/api/plans/service-plan/events?after=0&limit=100'));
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
  assert.ok(h.calls.slice(quietStart).includes('/api/plans/service-plan/events?after=0&limit=100'));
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
  assert.deepEqual(h.errors, []);
  console.log('Keyed renderRoadmap DOM identity, focus preservation, and promotion regressions passed');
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
    if (url === '/api/plans/service-plan/bundle') {
      bundleCalls++;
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
        events: {events, has_more: false, next_after: events[events.length - 1].sequence},
        recovery_warnings: warnings
      });
    }
    assert.fail('Single-transaction bundle must not hit secondary endpoint: ' + url);
  }, {
    warnings: () => assert.fail('Bundle includes recovery_warnings; must not call /recovery-warnings separately'),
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
  assert.deepEqual(h.calls.slice(pollStart), ['/api/plans/service-plan/bundle']);
  assert.equal(h.el('service-events').children.length, 4);
  assert.strictEqual(h.el('service-events').firstChild, firstEventNode);
  assert.equal(h.el('published-state').dataset.storeSequence, '4');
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
    if (url === '/api/plans/service-plan/bundle') {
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
        events: {events: allEvents.slice(0, 2), has_more: true, next_after: 2},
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
  assert.equal(tick3Calls.filter(url => url === '/api/plans/service-plan/bundle').length, 2);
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
    assert.equal(h.el('service-events').children.length, 1000);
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

(async () => {
  if (process.argv[2] === '--case' && process.argv[3] === 'roadmap') {
    assert.equal(process.argv.length, 4, 'Unknown focused DOM scenario');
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
  testEvaluatePlanUpdateFastPath();
  testIncrementalDagSvgAndNodes();
  testIncrementalHistoryAndDetails();
  await testKeyedRoadmapNodeIdentityAndFocus();
  testResizeObserverAndRafCoalescing();
  await testBundleBootstrapSingleFetchAndNoFence();
  await testBundleOverflowPaginationAndFinalFence();
  await testBundleFallbackAndUpgradedPaginationLimits();
  await testEventDrain413HalvingAndBundle413Fallback();
})().catch(error => {console.error(error); process.exitCode = 1;});
