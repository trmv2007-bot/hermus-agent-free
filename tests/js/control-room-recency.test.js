'use strict';
/**
 * Goals and Running now open on active/recent rows; old or blocked history is
 * behind an explicit, counted toggle ("Show N old/blocked") so nothing is
 * hidden silently. These tests boot the real gateway/static/control-room.js
 * in a Node vm against a minimal DOM stub (same idea as
 * tests/test_control_room_ux.py) and drive the real refreshMissions() /
 * refreshJobs() with fixed gateway responses.
 *
 * Run: node --test tests/js/control-room-recency.test.js
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ROOT = path.join(__dirname, '..', '..');
const ROOM_JS = fs.readFileSync(path.join(ROOT, 'gateway', 'static', 'control-room.js'), 'utf8');
const CONTROL_HTML = fs.readFileSync(path.join(ROOT, 'gateway', 'control.html'), 'utf8');
const NEXUS_CSS = fs.readFileSync(path.join(ROOT, 'gateway', 'static', 'nexus.css'), 'utf8');

const NOW = Date.parse('2026-12-24T12:00:00Z');
const DAY = 24 * 60 * 60 * 1000;
const daysAgo = (n) => new Date(NOW - n * DAY).toISOString();

function makeEl(tag) {
  const el = {
    tagName: (tag || 'div').toUpperCase(),
    children: [], attrs: {}, dataset: {}, style: {}, textContent: '',
    className: '', innerHTML: '', tabIndex: 0, title: '', value: '',
    hidden: false, disabled: false, childElementCount: 0, parentNode: null, _handlers: {},
    classList: { _s: new Set(), add(c) { this._s.add(c); }, remove(c) { this._s.delete(c); }, toggle() {}, contains(c) { return this._s.has(c); } },
    appendChild(c) { this.children.push(c); c.parentNode = this; this.childElementCount = this.children.length; return c; },
    prepend(c) { this.children.unshift(c); c.parentNode = this; this.childElementCount = this.children.length; return c; },
    append() {}, insertBefore() {}, removeChild(c) { this.children = this.children.filter((x) => x !== c); return c; }, remove() {},
    setAttribute(k, v) { this.attrs[k] = String(v); }, getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    removeAttribute(k) { delete this.attrs[k]; }, hasAttribute(k) { return k in this.attrs; },
    addEventListener(type, fn) { (this._handlers[type] = this._handlers[type] || []).push(fn); },
    removeEventListener() {}, focus() {}, blur() {}, click() { (this._handlers.click || []).forEach((fn) => fn()); },
    closest() { return null; }, contains() { return false; },
    querySelector() { return null; }, querySelectorAll() { return []; }, getElementsByTagName() { return []; },
    getBoundingClientRect() { return { top: 0, left: 0, width: 0, height: 0 }; },
    insertAdjacentHTML() {}, scrollIntoView() {}, scrollTop: 0, scrollHeight: 0, checked: false,
  };
  return el;
}

/** Boot control-room.js with a frozen clock and the given gateway routes. */
function boot(routes) {
  const RealDate = Date;
  class FrozenDate extends RealDate {
    constructor(...args) { if (args.length === 0) super(NOW); else super(...args); }
    static now() { return NOW; }
  }
  const els = new Map();
  const el = (sel) => { if (!els.has(sel)) els.set(sel, makeEl('div')); return els.get(sel); };
  const document = {
    createElement: (t) => makeEl(t),
    addEventListener() {},
    querySelector: el,
    querySelectorAll: () => [],
    getElementById: (id) => el('#' + id),
  };
  const sandbox = {
    console, Date: FrozenDate, setTimeout, clearTimeout,
    document,
    location: { search: '', pathname: '/control', hash: '', protocol: 'http:', host: 'localhost:8000' },
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    history: { replaceState() {} },
    WebSocket: function () { this.close = () => {}; this.send = () => {}; },
    EventSource: function () { this.close = () => {}; },
    setInterval: () => 0, clearInterval: () => {},
    navigator: { mediaDevices: null, clipboard: null, getUserMedia: null },
    matchMedia: () => ({ matches: false, addEventListener() {}, addListener() {} }),
    requestAnimationFrame: (fn) => setTimeout(fn, 0),
    cancelAnimationFrame: () => {},
    Audio: function () { this.play = () => Promise.resolve(); this.pause = () => {}; },
    speechSynthesis: { speak() {}, cancel() {} },
    fetch: async (url) => {
      const p = String(url).split('?')[0];
      const hit = Object.prototype.hasOwnProperty.call(routes, p) ? routes[p] : {};
      return { ok: true, status: 200, headers: { get: () => null }, text: async () => JSON.stringify(hit) };
    },
  };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(ROOM_JS, sandbox, { filename: 'control-room.js' });
  return { ctx: sandbox, el };
}

const settle = () => new Promise((r) => setTimeout(r, 10));

// ---------------------------------------------------------------------------
// Pure recency helpers
// ---------------------------------------------------------------------------
function helperCtx() {
  return boot({}).ctx.RoverRecency;
}

test('missions: active, approval-waiting and recent rows stay; old blocked/failed collapse', () => {
  const R = helperCtx();
  assert.equal(R.RECENT_DAYS, 7);
  const rows = [
    { mission_id: 'm_active_old', state: 'executing', started_at: daysAgo(40) },
    { mission_id: 'm_approval_old', state: 'blocked', started_at: daysAgo(40), approval_request: { id: 'ap_1' } },
    { mission_id: 'm_recent_done', state: 'completed', started_at: daysAgo(3), finished_at: daysAgo(2) },
    { mission_id: 'm_old_blocked', state: 'blocked', started_at: daysAgo(30) },
    { mission_id: 'm_old_failed', state: 'failed', started_at: daysAgo(40), finished_at: daysAgo(39) },
    { mission_id: 'm_old_cancelled', state: 'cancelled', started_at: daysAgo(60), finished_at: daysAgo(59) },
    { mission_id: 'm_no_stamp', state: 'blocked' },
  ];
  const view = R.partitionCurrent(rows, R.missionIsActive, NOW, R.RECENT_WINDOW_MS);
  // vm arrays have a different realm prototype, so compare joined ids.
  assert.equal(view.current.map((m) => m.mission_id).join(','),
    'm_active_old,m_approval_old,m_recent_done,m_no_stamp');
  assert.equal(view.old.map((m) => m.mission_id).join(','), 'm_old_blocked,m_old_failed,m_old_cancelled');
});

test('jobs: active states stay regardless of age; old finished rows collapse; missing timestamp stays', () => {
  const R = helperCtx();
  const rows = [
    { id: 'j_queued_old', status: 'queued', created_at: (NOW - 30 * DAY) / 1000 },
    { id: 'j_running_old', status: 'running', created_at: (NOW - 30 * DAY) / 1000 },
    { id: 'j_recent_ok', status: 'succeeded', created_at: (NOW - 2 * DAY) / 1000 },
    { id: 'j_old_ok', status: 'succeeded', created_at: (NOW - 30 * DAY) / 1000 },
    { id: 'j_old_failed', status: 'failed', created_at: (NOW - 30 * DAY) / 1000 },
    { id: 'j_no_stamp', status: 'succeeded' },
  ];
  const view = R.partitionCurrent(rows, R.jobIsActive, NOW, R.RECENT_WINDOW_MS);
  assert.equal(view.current.map((j) => j.id).join(','), 'j_queued_old,j_running_old,j_recent_ok,j_no_stamp');
  assert.equal(view.old.map((j) => j.id).join(','), 'j_old_ok,j_old_failed');
});

test('latestStampMs reads epoch seconds, epoch ms and ISO and keeps the newest', () => {
  const R = helperCtx();
  assert.equal(R.latestStampMs({ created_at: 1798095849.168 }), 1798095849168);
  assert.equal(R.latestStampMs({ created_at: 1798095849168 }), 1798095849168);
  assert.equal(R.latestStampMs({ started_at: daysAgo(10), finished_at: daysAgo(2) }), NOW - 2 * DAY);
  assert.ok(Number.isNaN(R.latestStampMs({})));
  assert.ok(Number.isNaN(R.latestStampMs(null)));
});

test('toggle labels and summary copy stay plain sentence case with visible counts', () => {
  const R = helperCtx();
  assert.equal(R.viewToggleLabel(338, false, 'old/blocked'), 'Show 338 old/blocked');
  assert.equal(R.viewToggleLabel(338, true, 'old/blocked'), 'Hide old/blocked');
  assert.equal(R.viewToggleLabel(4, false, 'old'), 'Show 4 old');
  assert.equal(R.viewSummary(12, 338, false, 'old/blocked'), '12 active or recent · 338 old/blocked hidden');
  assert.equal(R.viewSummary(12, 338, true, 'old/blocked'), '12 active or recent · 338 old/blocked shown');
  assert.equal(R.viewSummary(12, 0, false, 'old/blocked'), '12 active or recent');
  assert.equal(R.viewSummary(0, 344, false, 'old/blocked'), '0 active or recent · 344 old/blocked hidden');
});

// ---------------------------------------------------------------------------
// Goals tab: real refreshMissions()
// ---------------------------------------------------------------------------
function missionRoutes() {
  return {
    '/missions': {
      missions: [
        { mission_id: 'msn_active', state: 'executing', progress_pct: 40, started_at: daysAgo(20) },
        { mission_id: 'msn_recent', state: 'completed', progress_pct: 100, started_at: daysAgo(2), finished_at: daysAgo(1) },
        { mission_id: 'msn_blocked_1', state: 'blocked', progress_pct: 0, started_at: daysAgo(30),
          blocker_reason: 'No model backend reachable (no Ollama and no API key). Configure a model before running missions.' },
        { mission_id: 'msn_blocked_2', state: 'blocked', progress_pct: 0, started_at: daysAgo(31), blocker_reason: 'no model backend' },
        { mission_id: 'msn_blocked_3', state: 'blocked', progress_pct: 0, started_at: daysAgo(32), blocker_reason: 'no model backend' },
        { mission_id: 'msn_failed_1', state: 'failed', progress_pct: 10, started_at: daysAgo(40), finished_at: daysAgo(39) },
      ],
    },
    '/permissions/pending': { pending: [] },
    '/safety/events?limit=80': { events: [] },
  };
}

test('Goals default: active and recent rows shown, old/blocked counted behind a toggle', async () => {
  const { ctx, el } = boot(missionRoutes());
  await settle();
  await ctx.refreshMissions();
  const count = el('#missionCount').textContent;
  const toggle = el('#missionShowOld');
  const body = el('#missions tbody').innerHTML;
  assert.equal(count, '2 active or recent · 4 old/blocked hidden');
  assert.equal(toggle.textContent, 'Show 4 old/blocked');
  assert.equal(toggle.hidden, false);
  assert.equal(toggle.getAttribute('aria-expanded'), 'false');
  assert.ok(body.includes('msn_active'));
  assert.ok(body.includes('msn_recent'));
  assert.ok(!body.includes('msn_blocked_1'), 'old blocked rows must be collapsed by default');
  assert.ok(!body.includes('msn_failed_1'));
  assert.equal(el('#blockedMissionCount').textContent, 'blocked goals: 3', 'blocked total stays visible');

  // Click the toggle: old rows appear and the summary says so.
  toggle.click();
  await settle();
  await ctx.refreshMissions();
  const shownBody = el('#missions tbody').innerHTML;
  assert.equal(el('#missionCount').textContent, '2 active or recent · 4 old/blocked shown');
  assert.equal(el('#missionShowOld').textContent, 'Hide old/blocked');
  assert.equal(el('#missionShowOld').getAttribute('aria-expanded'), 'true');
  assert.ok(shownBody.includes('msn_blocked_1'));
  assert.ok(shownBody.includes('msn_failed_1'));
  assert.ok(shownBody.includes('connect a model'));

  // Click again: back to the default view.
  el('#missionShowOld').click();
  await settle();
  await ctx.refreshMissions();
  assert.equal(el('#missionCount').textContent, '2 active or recent · 4 old/blocked hidden');
  assert.equal(el('#missionShowOld').textContent, 'Show 4 old/blocked');
  assert.ok(!el('#missions tbody').innerHTML.includes('msn_blocked_1'));
});

test('Goals with only old rows: empty state names the hidden count instead of claiming there is nothing', async () => {
  const { ctx, el } = boot({
    '/permissions/pending': { pending: [] },
    '/missions': { missions: [
      { mission_id: 'msn_old_a', state: 'blocked', started_at: daysAgo(30) },
      { mission_id: 'msn_old_b', state: 'blocked', started_at: daysAgo(31) },
    ] },
  });
  await settle();
  await ctx.refreshMissions();
  const body = el('#missions tbody').innerHTML;
  assert.equal(el('#missionCount').textContent, '0 active or recent · 2 old/blocked hidden');
  assert.equal(el('#missionShowOld').textContent, 'Show 2 old/blocked');
  assert.ok(body.includes('no active or recent goals in the last 7 days'));
  assert.ok(body.includes('2 old/blocked hidden'));
  assert.ok(!body.includes('no goals yet'));
});

test('Goals: choosing a named state is explicit and bypasses the recency gate', async () => {
  const { ctx, el } = boot(missionRoutes());
  await settle();
  el('#missionStateFilter').value = 'blocked';
  await ctx.refreshMissions();
  const body = el('#missions tbody').innerHTML;
  assert.equal(el('#missionCount').textContent, 'showing 3 of 6');
  assert.equal(el('#missionShowOld').hidden, true, 'the recency toggle does not apply to an explicit state');
  assert.ok(body.includes('msn_blocked_1'));
  assert.ok(body.includes('msn_blocked_3'));
  assert.ok(!body.includes('msn_active'));
});

test('Goals: an old blocked goal only needs review while its approval is still pending and unexpired', async () => {
  const { ctx, el } = boot({
    '/permissions/pending': { pending: [
      { id: 'ap_live', expired: false, expires_at: new Date(NOW + DAY).toISOString() },
      { id: 'ap_expired', expired: true, expires_at: new Date(NOW - DAY).toISOString() },
    ] },
    '/missions': { missions: [
      { mission_id: 'msn_waiting', state: 'blocked', started_at: daysAgo(40), approval_request: { id: 'ap_live' } },
      { mission_id: 'msn_denied', state: 'blocked', started_at: daysAgo(40), approval_request: { id: 'ap_denied' } },
      { mission_id: 'msn_expired', state: 'blocked', started_at: daysAgo(40), approval_request: { id: 'ap_expired' } },
    ] },
  });
  await settle();
  await ctx.refreshMissions();
  assert.equal(el('#blockedMissionCount').textContent, 'blocked goals: 3');
  assert.equal(el('#blockedMissionCount').dataset.actionable, '1',
    'denied and expired approval links no longer keep an old blocked goal actionable, same rule as the brief');
});

// ---------------------------------------------------------------------------
// Running now tab: real refreshJobs()
// ---------------------------------------------------------------------------
function jobFixture(id, status, ageDays, extra) {
  return Object.assign({
    id, kind: 'runtime.turn', status, attempts: 1, max_attempts: 1,
    created_at: (NOW - ageDays * DAY) / 1000, payload: { text: 'hello from ' + id },
  }, extra || {});
}

test('Running now default: only active jobs shown; finished jobs sit behind Show N recent', async () => {
  const routes = {
    '/jobs': { jobs: [
      jobFixture('job_queued_old', 'queued', 30),
      jobFixture('job_running', 'running', 0),
      jobFixture('job_recent_ok', 'succeeded', 0),
      jobFixture('job_old_ok', 'succeeded', 30),
      jobFixture('job_old_failed', 'failed', 31),
    ] },
    '/queue/status': { queue: { backend: 'inprocess', workers: 4, by_status: { running: 1, succeeded: 2, failed: 1 } } },
  };
  const { ctx, el } = boot(routes);
  await settle();
  await ctx.refreshJobs();
  let body = el('#jobs tbody').innerHTML;
  assert.equal(el('#jobFilterNote').textContent, '2 running now · 3 recent hidden');
  assert.equal(el('#jobsShowOld').textContent, 'Show 3 recent');
  assert.equal(el('#jobsShowOld').hidden, false);
  assert.equal(el('#jobsShowOld').getAttribute('aria-expanded'), 'false');
  assert.equal(el('#jobcount').textContent, '2 running');
  assert.ok(body.includes('job_queued_old'), 'a still-queued job stays visible however old it is');
  assert.ok(body.includes('job_running'));
  assert.ok(!body.includes('job_recent_ok'), 'a finished job must not appear while Show recent is off');
  assert.ok(!body.includes('job_old_ok'));
  assert.ok(!body.includes('job_old_failed'));

  el('#jobsShowOld').click();
  await settle();
  await ctx.refreshJobs();
  const shown = el('#jobs tbody').innerHTML;
  assert.equal(el('#jobFilterNote').textContent, '2 running now · 3 recent shown');
  assert.equal(el('#jobsShowOld').textContent, 'Hide recent');
  assert.equal(el('#jobsShowOld').getAttribute('aria-expanded'), 'true');
  assert.ok(shown.includes('job_running'));
  assert.ok(shown.includes('job_recent_ok'));
  assert.ok(shown.includes('job_old_ok'));
  assert.ok(shown.includes('job_old_failed'));

  el('#jobsShowOld').click();
  await settle();
  await ctx.refreshJobs();
  assert.equal(el('#jobsShowOld').textContent, 'Show 3 recent');
  assert.ok(!el('#jobs tbody').innerHTML.includes('job_recent_ok'));
});

test('Running now with nothing active says so and keeps finished jobs behind the toggle', async () => {
  const routes = { '/jobs': { jobs: [jobFixture('job_done', 'succeeded', 0)] }, '/queue/status': { queue: {} } };
  const { ctx, el } = boot(routes);
  await settle();
  await ctx.refreshJobs();
  const body = el('#jobs tbody').innerHTML;
  assert.equal(el('#jobFilterNote').textContent, '0 running now · 1 recent hidden');
  assert.equal(el('#jobsShowOld').textContent, 'Show 1 recent');
  assert.equal(el('#jobsShowOld').hidden, false);
  assert.equal(el('#jobcount').textContent, '0 running');
  assert.ok(body.includes('Nothing is running right now.'));
  assert.ok(!body.includes('job_done'));
});

test('Running now with no jobs at all hides the toggle and shows the idle line', async () => {
  const routes = { '/jobs': { jobs: [] }, '/queue/status': { queue: {} } };
  const { ctx, el } = boot(routes);
  await settle();
  await ctx.refreshJobs();
  assert.equal(el('#jobFilterNote').textContent, '');
  assert.equal(el('#jobsShowOld').hidden, true);
  assert.equal(el('#jobcount').textContent, '0 running');
  assert.ok(el('#jobs tbody').innerHTML.includes('Nothing is running right now.'));
});

test('splitJobs and jobViewSummary stay plain sentence case with visible counts', () => {
  const R = helperCtx();
  const view = R.splitJobs([
    { id: 'j_run', status: 'running' },
    { id: 'j_done', status: 'succeeded' },
    { id: 'j_fail', status: 'failed' },
    { id: 'j_queue', status: 'queued' },
  ]);
  assert.equal(view.active.map((j) => j.id).join(','), 'j_run,j_queue');
  assert.equal(view.finished.map((j) => j.id).join(','), 'j_done,j_fail');
  assert.equal(R.jobViewSummary(2, 3, false), '2 running now · 3 recent hidden');
  assert.equal(R.jobViewSummary(2, 3, true), '2 running now · 3 recent shown');
  assert.equal(R.jobViewSummary(1, 0, false), '1 running now');
  assert.equal(R.jobViewSummary(0, 5, false), '0 running now · 5 recent hidden');
});

// ---------------------------------------------------------------------------
// Markup / static contract
// ---------------------------------------------------------------------------
test('control.html wires both toggles as plain hidden buttons and keeps 11 tabs', () => {
  assert.equal((CONTROL_HTML.match(/role="tab"/g) || []).length, 11);
  assert.ok(/id="missionShowOld"[^>]*hidden/.test(CONTROL_HTML));
  assert.ok(/id="jobsShowOld"[^>]*hidden/.test(CONTROL_HTML));
  assert.ok(CONTROL_HTML.includes('<option value="all">active and recent</option>'));
  assert.ok(CONTROL_HTML.includes('id="missionCount"'));
  assert.ok(CONTROL_HTML.includes('id="jobFilterNote"'));
  assert.ok(CONTROL_HTML.includes('id="jobcount"'));
  assert.ok(NEXUS_CSS.includes('.btn[hidden] { display: none; }'), 'a hidden toggle button must not be forced visible by .btn display');
  assert.ok(!/setInterval\(/.test(ROOM_JS), 'no new timers in control-room.js');
  assert.ok(ROOM_JS.includes('SHOW_OLD_MISSIONS') && ROOM_JS.includes('SHOW_OLD_JOBS'));
  assert.ok(ROOM_JS.includes('window.RoverRecency'));
});

// ---------------------------------------------------------------------------
// Jobs: why an active job has not finished yet (real queue fields only)
// ---------------------------------------------------------------------------
test('jobWaitReason: queued, retrying, running and finished jobs from real fields', () => {
  const R = helperCtx();
  assert.equal(R.jobWaitReason({ status: 'queued', attempts: 0, max_attempts: 3 }), 'queued - waiting for a free worker');
  assert.equal(R.jobWaitReason({ status: 'queued', attempts: 2, max_attempts: 3, error: 'model timeout',
    next_run_at: new Date(NOW + 7000).toISOString() }),
    'retrying in 7s - attempt 2/3 failed: model timeout');
  assert.equal(R.jobWaitReason({ status: 'queued', attempts: 1, max_attempts: 3, error: 'boom',
    next_run_at: new Date(NOW - 5000).toISOString() }),
    'retry due now - attempt 1/3 failed: boom');
  assert.equal(R.jobWaitReason({ status: 'queued', attempts: 1, max_attempts: 3, error: 'boom' }),
    'waiting to retry - attempt 1/3 failed: boom');
  assert.equal(R.jobWaitReason({ status: 'queued', attempts: 2, max_attempts: 3 }),
    're-queued after attempt 2/3');
  assert.equal(R.jobWaitReason({ status: 'running', elapsed_ms: 12400 }), 'working for 12s');
  assert.equal(R.jobWaitReason({ status: 'running', started_at: NOW / 1000 - 5 }), 'working for 5s');
  assert.equal(R.jobWaitReason({ status: 'succeeded' }), '');
  assert.equal(R.jobWaitReason({ status: 'failed', error: 'x' }), '');
  assert.equal(R.jobWaitReason(null), '');
});

test('Running now: the queue row prints the wait reason and paused goals stay visible with resume + pause buttons', async () => {
  const routes = {
    '/jobs': { jobs: [
      jobFixture('job_retry', 'queued', 0, { attempts: 2, max_attempts: 4, error: 'model timeout',
        next_run_at: new Date(NOW + 9000).toISOString() }),
      jobFixture('job_work', 'running', 0, { elapsed_ms: 30000 }),
    ] },
    '/queue/status': { queue: {} },
    '/permissions/pending': { pending: [] },
    '/missions': { missions: [
      { mission_id: 'msn_exec', state: 'executing', started_at: daysAgo(40), progress_pct: 10 },
      { mission_id: 'msn_paused_old', state: 'paused', started_at: daysAgo(40), progress_pct: 45 },
      { mission_id: 'msn_blocked_old', state: 'blocked', started_at: daysAgo(40) },
    ] },
  };
  const { ctx, el } = boot(routes);
  await settle();
  await ctx.refreshJobs();
  const jobs = el('#jobs tbody').innerHTML;
  assert.ok(jobs.includes('job-wait'));
  assert.ok(jobs.includes('retrying in 9s - attempt 2/4 failed: model timeout'));
  assert.ok(jobs.includes('working for 30s'));

  await ctx.refreshMissions();
  const goals = el('#missions tbody').innerHTML;
  assert.ok(goals.includes('msn_exec'));
  assert.ok(goals.includes('msn_paused_old'), 'a paused goal stays in the default active view even when old');
  assert.ok(!goals.includes('msn_blocked_old'), 'old blocked goals still collapse behind the toggle');
  assert.ok(/data-mission-pause="msn_exec"/.test(goals), 'a running goal can be paused');
  assert.ok(/data-mission-resume="msn_paused_old"/.test(goals), 'a paused goal can be resumed');
  assert.ok(!/data-mission-resume="msn_paused_old"[^>]*>[^<]*<\/button> pause/.test(goals));
  assert.ok(!/data-mission-pause="msn_paused_old"/.test(goals), 'an already paused goal offers resume, not pause');
  assert.ok(ROOM_JS.includes('/pause') && ROOM_JS.includes('data-mission-pause'));
});
