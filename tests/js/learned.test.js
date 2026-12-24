'use strict';
/**
 * Goals tab: evidence-backed goal report + "Rover learned" (roadmap item 14)
 * -- source contract and vm behaviour.
 *
 * The control room is classic browser scripts plus one HTML file, so these
 * checks read the shipped files and then boot the real control-room.js in a
 * Node vm against a minimal DOM stub to drive the new renderers. The promises:
 * every goal row offers a plain Evidence action; the report repeats the
 * server's honest verdict and escapes every string; "Rover learned" reads
 * /api/v1/learned, caps lessons with a "Show all N" toggle, and approves or
 * dismisses only through the existing Personal Space routes. No timer is added
 * and no new <input> is added to control.html.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const STATIC = path.join(__dirname, '..', '..', 'gateway', 'static');
const HTML = fs.readFileSync(path.join(STATIC, '..', 'control.html'), 'utf8');
const ROOM_JS = fs.readFileSync(path.join(STATIC, 'control-room.js'), 'utf8');
const CSS = fs.readFileSync(path.join(STATIC, 'rover.css'), 'utf8');

const REPORT_BLOCK = ROOM_JS.slice(
  ROOM_JS.indexOf('/* Goal report (evidence-backed, item 14)'),
  ROOM_JS.indexOf('function missionPreflight(){'),
);
const LEARNED_BLOCK = ROOM_JS.slice(
  ROOM_JS.indexOf('/* "Rover learned" (item 14)'),
  ROOM_JS.indexOf('function missionPreflight(){'),
);
const CSS_BLOCK = CSS.slice(CSS.indexOf('/* ============ goals: evidence-backed report'));

function makeEl(tag) {
  return {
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
    removeEventListener() {}, focus() {}, blur() {}, click() { (this._handlers.click || []).forEach((fn) => fn({ target: this })); },
    closest() { return null; }, contains() { return false; },
    querySelector() { return null; }, querySelectorAll() { return []; }, getElementsByTagName() { return []; },
    getBoundingClientRect() { return { top: 0, left: 0, width: 0, height: 0 }; },
    insertAdjacentHTML() {}, scrollIntoView() {}, scrollTop: 0, scrollHeight: 0, checked: false,
  };
}

/** Boot control-room.js with the given routes. Routes may be changed later. */
function boot(routes, token) {
  const els = new Map();
  const el = (sel) => { if (!els.has(sel)) els.set(sel, makeEl('div')); return els.get(sel); };
  const calls = [];
  const document = {
    createElement: (t) => makeEl(t),
    addEventListener() {},
    querySelector: el,
    querySelectorAll: () => [],
    getElementById: (id) => el('#' + id),
  };
  const sandbox = {
    console, setTimeout, clearTimeout, document,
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
    __ROVER_GATEWAY_TOKEN: token || '',
    fetch: async (url, init) => {
      const method = String((init && init.method) || 'GET').toUpperCase();
      calls.push({ url: String(url), method, headers: (init && init.headers) || {}, body: init ? init.body : undefined });
      const p = String(url).split('?')[0];
      const hit = Object.prototype.hasOwnProperty.call(routes, p) ? routes[p] : {};
      let status = 200;
      let payload = hit;
      if (hit && typeof hit === 'object' && Object.prototype.hasOwnProperty.call(hit, '__status')) {
        status = hit.__status;
        payload = hit.__body;
      }
      return { ok: status >= 200 && status < 300, status, headers: { get: () => null }, text: async () => JSON.stringify(payload) };
    },
  };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(ROOM_JS, sandbox, { filename: 'control-room.js' });
  return { ctx: sandbox, el, calls };
}

const settle = () => new Promise((r) => setTimeout(r, 15));

function reportPayload(extra) {
  return Object.assign({
    mission_id: 'msn_done',
    title: 'Check the downloads folder',
    goal: 'Check the downloads folder',
    state: 'completed',
    domain: '',
    started_at: null,
    finished_at: '2026-12-24T10:00:00',
    blocker_reason: null,
    final_proof: '',
    verified: true,
    status_line: 'Verified - the mission finished with verification evidence recorded.',
    evidence: [
      { kind: 'verification', label: 'check: files', detail: 'status: passed', ok: true },
      { kind: 'artifact', label: 'report.txt', detail: '/tmp/report.txt', ok: true },
      { kind: 'job', label: 'Job job_1 (runtime.turn)', detail: 'status: succeeded', ok: true },
      { kind: 'timeline', label: 'Finished', detail: '2026-12-24T10:00:00', ok: null },
    ],
    counts: { evidence: 4, verification: 1, artifacts: 1, jobs: 1 },
    unreadable: false,
  }, extra || {});
}

function blockedPayload(extra) {
  return Object.assign(reportPayload(), {
    mission_id: 'msn_blocked',
    title: 'Send the weekly note',
    state: 'blocked',
    verified: false,
    status_line: 'Not done - blocked: No model backend reachable.',
    evidence: [
      { kind: 'blocker', label: 'Blocker', detail: 'No model backend reachable.', ok: false },
      { kind: 'artifact', label: 'missing.txt', detail: '/tmp/missing.txt (missing or empty)', ok: false },
    ],
    counts: { evidence: 2, verification: 0, artifacts: 1, jobs: 0 },
  }, extra || {});
}

function learnedPayload(overrides) {
  const lessons = [];
  for (let i = 1; i <= 10; i += 1) {
    lessons.push({ id: i, title: 'Lesson ' + i, text: 'Lesson text ' + i, category: 'general', status: 'active', times_applied: i, outcome_improved: 0 });
  }
  return Object.assign({
    generated_at: '2026-12-24T12:00:00',
    lessons,
    skills: [
      { name: 'search_web', title: 'Search the web', description: 'Look things up.', status: 'active', runs: 4, successes: 3, tools: ['web'] },
      { name: 'draft_note', title: 'Draft a note', description: '', status: 'testing', runs: 0, successes: 0, tools: [] },
    ],
    proposals: [
      { id: 'p_pending', title: 'Prepare a readiness note', summary: 'A short summary.', status: 'pending', category: 'note', confidence: 0.8,
        approve_path: '/personal-space/proposals/p_pending/approve', reject_path: '/personal-space/proposals/p_pending/dismiss' },
      { id: 'p_done', title: 'Old proposal', summary: 'Already handled.', status: 'dismissed', category: null, confidence: null,
        approve_path: '/personal-space/proposals/p_done/approve', reject_path: '/personal-space/proposals/p_done/dismiss' },
    ],
    proposal_counts: { pending: 1, approved: 0, rejected: 1, total: 2 },
    counts: { lessons: 10, skills: 2, proposals: 2, pending_proposals: 1 },
  }, overrides || {});
}

// ---------------------------------------------------------------------------
// Static contract
// ---------------------------------------------------------------------------
test('Goals tab carries both new cards in order and keeps 11 tabs and 31 inputs', () => {
  assert.equal((HTML.match(/role="tab"/g) || []).length, 11);
  // 31 after roadmap item 10 removed the Home hero ask box (its one #command input);
  // the Room link replaces it, so no new input was added here.
  assert.equal((HTML.match(/<input\b/g) || []).length, 31, 'no new input was added to control.html');
  const missionsAt = HTML.indexOf('id="tab-missions"');
  const tableAt = HTML.indexOf('<table id="missions">');
  const reportAt = HTML.indexOf('id="missionReportCard"');
  const learnedAt = HTML.indexOf('id="learnedCard"');
  const checkAt = HTML.indexOf('<h2>Check the goal</h2>');
  assert.ok(missionsAt !== -1 && tableAt !== -1 && reportAt !== -1 && learnedAt !== -1 && checkAt !== -1);
  assert.ok(tableAt < reportAt && reportAt < learnedAt && learnedAt < checkAt,
    'report card, then Rover learned, then Check the goal - all inside the Goals tab');
  assert.ok(HTML.indexOf('id="tab-approvals"') > learnedAt && HTML.indexOf('id="tab-approvals"') > checkAt);
  assert.ok(/id="missionReportCard"[^>]*hidden/.test(HTML), 'report card starts hidden');
  for (const id of ['missionReportBody', 'missionReportClose', 'learnedRefresh', 'learnedCounts',
    'learnedLessons', 'learnedSkills', 'learnedProposals', 'learnedNote']) {
    assert.ok(HTML.includes(`id="${id}"`), id);
  }
  assert.ok(HTML.includes('<h2>Goal report</h2>'));
  assert.ok(HTML.includes('<h2>Rover learned</h2>'));
  for (const heading of ['Lessons', 'Skills', 'Proposals']) {
    assert.ok(HTML.includes(`<h3 class="learned-subhead">${heading}</h3>`), heading);
  }
  assert.ok(HTML.includes('>Close</button>') && HTML.includes('>Refresh</button>'));
  // The new markup adds no inputs, scripts, or tab roles.
  const newBlock = HTML.slice(reportAt, checkAt);
  assert.ok(!/<input\b/.test(newBlock), 'no inputs in the new cards');
  assert.ok(!/role="tab"/.test(newBlock));
  assert.ok(!/<script\b/.test(newBlock));
});

test('scripts call the report and learned routes, the existing proposal routes, and own no timer', () => {
  assert.ok(ROOM_JS.includes('getJSON("/missions/" + encodeURIComponent(id) + "/report")'));
  assert.ok(ROOM_JS.includes('getJSON("/api/v1/learned?limit=20")'));
  assert.ok(ROOM_JS.includes('else if (name === "missions") { refreshMissions(); refreshLearned(); }'));
  assert.ok(ROOM_JS.includes('$("#learnedRefresh")?.addEventListener("click", refreshLearned)'));
  assert.ok(ROOM_JS.includes('$("#missionReportClose")?.addEventListener("click", closeMissionReport)'));
  assert.ok(ROOM_JS.includes('data-mission-report="${esc(m.mission_id)}">Evidence</button>'));
  assert.ok(ROOM_JS.includes('button[data-mission-report]'));
  // Approve / dismiss reuse only the existing Personal Space routes and send no body.
  assert.ok(ROOM_JS.includes('"/personal-space/proposals/"'));
  assert.ok(ROOM_JS.includes('"/approve"') && ROOM_JS.includes('"/dismiss"'));
  assert.ok(ROOM_JS.includes('requestJSON(path, { method: "POST", headers: learnedJsonHeaders() })'));
  assert.ok(ROOM_JS.includes('"X-Rover-Token": GW_TOKEN'));
  assert.ok(LEARNED_BLOCK.includes('/^\\/personal-space\\/proposals\\/[^/?#]+\\/(approve|dismiss)$/'));
  assert.ok(!LEARNED_BLOCK.includes('body:'), 'approve/dismiss send no request body');
  // No timers anywhere in the file, and none in the new blocks.
  assert.equal(ROOM_JS.split('setInterval(').length - 1, 0);
  for (const block of [REPORT_BLOCK, LEARNED_BLOCK]) {
    assert.ok(block.length > 0);
    assert.ok(!block.includes('setInterval(') && !block.includes('setTimeout('));
  }
});

test('new copy is plain sentence case with no pills, badges, or neon', () => {
  for (const block of [REPORT_BLOCK, LEARNED_BLOCK]) {
    assert.ok(!block.includes('class="pill'), 'no pill badges');
    assert.ok(!block.includes('class="tag'), 'no tag chips');
    assert.ok(!/class="[^"]*\b(badge|chip)\b/.test(block));
  }
  const requiredEscapes = [
    'esc(label)', 'esc(kindWord)', 'esc(detail)', 'esc(String(n.title || n.mission_id || "Goal"))',
    'esc(String(n.status_line', 'esc(text || "Untitled lesson")', 'esc(bits.join(" - "))',
    'esc(String((s && (s.title || s.name)) || "Untitled skill"))',
    'esc(String((p && p.title) || "Untitled proposal"))', 'esc(summary)', 'esc(id)',
  ];
  for (const needle of requiredEscapes) assert.ok(ROOM_JS.includes(needle), `missing escape: ${needle}`);
  assert.ok(!/text-transform\s*:\s*uppercase/.test(CSS_BLOCK), 'sentence case only');
  assert.ok(!/border-radius\s*:\s*999/.test(CSS_BLOCK), 'no pill shapes');
  assert.ok(!/@keyframes|animation\s*:|box-shadow\s*:|text-shadow\s*:/.test(CSS_BLOCK), 'no glow or motion');
  for (const selector of ['.goal-report-head {', '.goal-report-verdict {', '.goal-evidence-row {',
    '.goal-evidence-detail {', '.learned-subhead {', '.learned-item {', '.learned-meta {', '.learned-more {']) {
    assert.ok(CSS_BLOCK.includes(selector), `missing style: ${selector}`);
  }
});

// ---------------------------------------------------------------------------
// Goal report behaviour
// ---------------------------------------------------------------------------
test('goal rows offer Evidence and a verified report shows the honest verdict, counts and evidence', async () => {
  const routes = {
    '/missions': { missions: [{ mission_id: 'msn_done', state: 'completed', progress_pct: 100 }] },
    '/permissions/pending': { pending: [] },
    '/safety/events': { events: [] },
    '/missions/msn_done/report': reportPayload(),
  };
  const { ctx, el, calls } = boot(routes);
  await settle();
  await ctx.refreshMissions();
  assert.ok(el('#missions tbody').innerHTML.includes('data-mission-report="msn_done">Evidence</button>'));
  calls.length = 0;
  await ctx.loadMissionReport('msn_done');
  const get = calls.find((c) => c.url === '/missions/msn_done/report');
  assert.ok(get && get.method === 'GET');
  assert.equal(el('#missionReportCard').hidden, false);
  const html = el('#missionReportBody').innerHTML;
  assert.ok(html.includes('Check the downloads folder'));
  assert.ok(html.includes('goal-report-verdict is-verified">Verified</span>'));
  assert.ok(!html.includes('Not confirmed done'));
  assert.ok(html.includes('Verified - the mission finished with verification evidence recorded.'));
  assert.ok(html.includes('4 evidence items - 1 checks - 1 files - 1 runs'));
  assert.ok(html.includes('check: files') && html.includes('status: passed') && html.includes('check - passed'));
  assert.ok(html.includes('report.txt') && html.includes('file - present'));
  assert.ok(html.includes('Job job_1 (runtime.turn)') && html.includes('run - succeeded'));
  assert.ok(html.includes('timeline') && !html.includes('timeline - null'));
  // Close hides the card again.
  ctx.closeMissionReport();
  assert.equal(el('#missionReportCard').hidden, true);
});

test('an unverified or unreadable report never gets a verified marker', async () => {
  const routes = {
    '/missions/msn_blocked/report': blockedPayload(),
    '/missions/msn_unreadable/report': reportPayload({
      mission_id: 'msn_unreadable', state: 'unknown', verified: false, unreadable: true,
      status_line: 'Mission file could not be read - this goal is not confirmed done.',
      evidence: [], counts: { evidence: 0, verification: 0, artifacts: 0, jobs: 0 },
    }),
  };
  const { ctx, el } = boot(routes);
  await settle();
  await ctx.loadMissionReport('msn_blocked');
  let html = el('#missionReportBody').innerHTML;
  assert.ok(html.includes('goal-report-verdict is-unconfirmed">Not confirmed done</span>'));
  assert.ok(html.includes('Not done - blocked: No model backend reachable.'));
  assert.ok(html.includes('blocker - blocked') && html.includes('file - missing'));
  assert.ok(!/class="goal-report-verdict is-verified"/.test(html));
  await ctx.loadMissionReport('msn_unreadable');
  html = el('#missionReportBody').innerHTML;
  assert.ok(html.includes('Not confirmed done'));
  assert.ok(html.includes('No evidence has been recorded for this goal yet.'));
  assert.ok(html.includes('Mission file could not be read - this goal is not confirmed done.'));
});

test('report text is escaped and a missing goal gets a quiet 404 note', async () => {
  const routes = {
    '/missions/msn_xss/report': blockedPayload({
      mission_id: 'msn_xss',
      title: '<img src=x onerror=alert(1)>',
      status_line: '<script>alert("x")</script> not done',
      evidence: [{ kind: 'verification', label: '<b>check</b>', detail: '<img src=y onerror=alert(2)>', ok: false }],
    }),
    '/missions/missing/report': { __status: 404, __body: { success: false, error: 'mission_not_found', message: 'mission not found' } },
  };
  const { ctx, el } = boot(routes);
  await settle();
  await ctx.loadMissionReport('msn_xss');
  let html = el('#missionReportBody').innerHTML;
  assert.ok(!html.includes('<img'), 'no raw tag from report text');
  assert.ok(!html.includes('<script>'), 'no raw script from status line');
  assert.ok(html.includes('&lt;img src=x onerror=alert(1)&gt;'));
  assert.ok(html.includes('&lt;b&gt;check&lt;/b&gt;') && html.includes('check - not passed'));
  await ctx.loadMissionReport('missing');
  html = el('#missionReportBody').innerHTML;
  assert.ok(html.includes('No report found for that goal. It may not exist on this PC.'));
  assert.equal(el('#missionReportCard').hidden, false);
});

// ---------------------------------------------------------------------------
// Rover learned behaviour
// ---------------------------------------------------------------------------
test('Rover learned renders counts, caps lessons at 8 with Show all N, and lists skills/proposals', async () => {
  const routes = { '/api/v1/learned': learnedPayload() };
  const { ctx, el, calls } = boot(routes);
  await settle();
  calls.length = 0;
  await ctx.refreshLearned();
  const get = calls.find((c) => c.url === '/api/v1/learned?limit=20');
  assert.ok(get && get.method === 'GET');
  assert.equal(el('#learnedCounts').textContent, '10 lessons - 2 skills - 1 proposal waiting for you');
  const lessonsHtml = el('#learnedLessons').innerHTML;
  assert.ok(lessonsHtml.includes('Lesson text 1') && lessonsHtml.includes('Lesson text 8'));
  assert.ok(!lessonsHtml.includes('Lesson text 10'), 'lessons beyond 8 are hidden until Show all');
  assert.ok(lessonsHtml.includes('data-learned-all="1">Show all 10</button>'));
  const skillsHtml = el('#learnedSkills').innerHTML;
  assert.ok(skillsHtml.includes('Search the web') && skillsHtml.includes('active - 3 of 4 runs worked'));
  assert.ok(skillsHtml.includes('Draft a note') && skillsHtml.includes('testing - no runs yet'));
  const proposalsHtml = el('#learnedProposals').innerHTML;
  assert.ok(proposalsHtml.includes('Prepare a readiness note') && proposalsHtml.includes('waiting for you'));
  assert.ok(proposalsHtml.includes('data-learned-decision="approve" data-proposal-id="p_pending">Approve</button>'));
  assert.ok(proposalsHtml.includes('data-learned-decision="dismiss" data-proposal-id="p_pending">Dismiss</button>'));
  assert.ok(proposalsHtml.includes('Old proposal') && proposalsHtml.includes('dismissed'));
  assert.equal(proposalsHtml.split('data-learned-decision=').length - 1, 2, 'only the pending proposal has actions');
  // Show all 10 through the wired click handler, then collapse back.
  const handler = el('#learnedLessons')._handlers.click[0];
  const fakeBtn = { closest: (sel) => (sel === 'button[data-learned-all]' ? {} : null) };
  handler({ target: fakeBtn });
  assert.ok(el('#learnedLessons').innerHTML.includes('Lesson text 10'));
  assert.ok(el('#learnedLessons').innerHTML.includes('Show fewer'));
  assert.equal(el('#learnedLessons').innerHTML.split('class="learned-item"').length - 1, 10);
  handler({ target: fakeBtn });
  assert.ok(!el('#learnedLessons').innerHTML.includes('Lesson text 10'));
});

test('learned text is escaped and empty or failed loads stay quiet', async () => {
  const routes = {
    '/api/v1/learned': learnedPayload({
      lessons: [{ id: 1, title: 'x', text: '<img src=x onerror=alert(1)>', category: '<b>c</b>' }],
      skills: [{ name: 's', title: '</strong><script>alert(2)</script>', status: 'active', runs: 1, successes: 1 }],
      proposals: [{ id: 'p"><img src=x>', title: '<script>alert(3)</script>', summary: '<img src=y>', status: 'pending', approve_path: '', reject_path: '' }],
      counts: { lessons: 1, skills: 1, proposals: 1, pending_proposals: 1 },
      proposal_counts: { pending: 1, approved: 0, rejected: 0, total: 1 },
    }),
  };
  const { ctx, el } = boot(routes);
  await settle();
  await ctx.refreshLearned();
  let html = el('#learnedLessons').innerHTML + el('#learnedSkills').innerHTML + el('#learnedProposals').innerHTML;
  assert.ok(!html.includes('<img') && !html.includes('<script>'), 'no raw markup from learned data');
  assert.ok(html.includes('&lt;img src=x onerror=alert(1)&gt;'));
  assert.ok(html.includes('&lt;script&gt;alert(3)&lt;/script&gt;'));
  // A failed read blanks the lists with a plain note, never stale data.
  routes['/api/v1/learned'] = { __status: 500, __body: { success: false, message: 'learned report unavailable' } };
  await ctx.refreshLearned();
  assert.ok(el('#learnedCounts').textContent.includes('What Rover learned is unavailable right now: learned report unavailable'));
  assert.ok(el('#learnedProposals').innerHTML.includes('Proposals could not be loaded.'));
  assert.ok(!el('#learnedProposals').innerHTML.includes('data-learned-decision'));
});

test('Approve posts to the proposal route with no body and refreshes; Dismiss does the same', async () => {
  const routes = { '/api/v1/learned': learnedPayload() };
  const { ctx, el, calls } = boot(routes, 'test-token');
  await settle();
  await ctx.refreshLearned();
  routes['/api/v1/learned'] = learnedPayload({
    proposals: [{ id: 'p_pending', title: 'Prepare a readiness note', summary: '', status: 'queued',
      approve_path: '/personal-space/proposals/p_pending/approve', reject_path: '/personal-space/proposals/p_pending/dismiss' }],
    counts: { lessons: 10, skills: 2, proposals: 1, pending_proposals: 0 },
    proposal_counts: { pending: 0, approved: 1, rejected: 0, total: 1 },
  });
  calls.length = 0;
  const btn = makeEl('button');
  await ctx.decideProposal('p_pending', 'approve', btn);
  const posts = calls.filter((c) => c.method === 'POST');
  assert.equal(posts.length, 1);
  assert.equal(posts[0].url, '/personal-space/proposals/p_pending/approve');
  assert.equal(posts[0].body, undefined, 'no request body is sent');
  assert.equal(posts[0].headers['X-Rover-Token'], 'test-token');
  assert.equal(posts[0].headers['Accept'], 'application/json');
  assert.ok(calls.some((c) => c.method === 'GET' && c.url === '/api/v1/learned?limit=20'), 'panel refreshes after the decision');
  assert.equal(el('#learnedNote').textContent, 'Proposal approved and queued.');
  assert.equal(el('#learnedCounts').textContent, '10 lessons - 2 skills - 0 proposals waiting for you');
  assert.ok(!el('#learnedProposals').innerHTML.includes('data-learned-decision'), 'decided proposal loses its buttons');
  assert.equal(btn.disabled, true, 'the old row button stays disabled; the refreshed row replaces it');

  // Dismiss: seed a pending proposal again, then dismiss it.
  routes['/api/v1/learned'] = learnedPayload({ proposals: [{ id: 'p_two', title: 'Second proposal', summary: '', status: 'pending',
    approve_path: '/personal-space/proposals/p_two/approve', reject_path: '/personal-space/proposals/p_two/dismiss' }] });
  await ctx.refreshLearned();
  routes['/api/v1/learned'] = learnedPayload({ proposals: [{ id: 'p_two', title: 'Second proposal', summary: '', status: 'dismissed',
    approve_path: '/personal-space/proposals/p_two/approve', reject_path: '/personal-space/proposals/p_two/dismiss' }],
    counts: { lessons: 10, skills: 2, proposals: 1, pending_proposals: 0 } });
  calls.length = 0;
  await ctx.decideProposal('p_two', 'dismiss', makeEl('button'));
  const dismissPosts = calls.filter((c) => c.method === 'POST');
  assert.equal(dismissPosts.length, 1);
  assert.equal(dismissPosts[0].url, '/personal-space/proposals/p_two/dismiss');
  assert.equal(dismissPosts[0].body, undefined);
  assert.equal(el('#learnedNote').textContent, 'Proposal dismissed.');
});

test('only same-origin proposal paths are called; failures and stale ids stay quiet', async () => {
  const routes = {
    '/api/v1/learned': learnedPayload({
      proposals: [{ id: 'p_bad', title: 'Bad path', summary: '', status: 'pending',
        approve_path: 'https://example.invalid/steal', reject_path: '//example.invalid/dismiss' }],
      counts: { lessons: 10, skills: 2, proposals: 1, pending_proposals: 1 },
    }),
    '/personal-space/proposals/p_bad/approve': { __status: 409, __body: { success: false, error: 'proposal_not_pending', message: 'proposal is not pending' } },
  };
  const { ctx, el, calls } = boot(routes);
  await settle();
  await ctx.refreshLearned();
  const btn = makeEl('button');
  calls.length = 0;
  await ctx.decideProposal('p_bad', 'approve', btn);
  const posts = calls.filter((c) => c.method === 'POST');
  assert.equal(posts.length, 1);
  assert.equal(posts[0].url, '/personal-space/proposals/p_bad/approve', 'untrusted payload paths fall back to the known route');
  assert.ok(!calls.some((c) => c.url.includes('example.invalid')));
  assert.equal(el('#learnedNote').textContent, 'Could not approve that proposal: proposal is not pending');
  assert.equal(btn.disabled, false, 'failed decision re-enables the button');

  // Malformed reject path also falls back to the constructed same-origin route.
  assert.equal(ctx.proposalPathFor({ id: 'p_bad', reject_path: '//example.invalid/dismiss' }, 'dismiss'),
    '/personal-space/proposals/p_bad/dismiss');

  // Unknown proposal id: quiet note, no network call.
  calls.length = 0;
  await ctx.decideProposal('p_gone', 'approve', makeEl('button'));
  assert.equal(calls.filter((c) => c.method === 'POST').length, 0);
  assert.ok(el('#learnedNote').textContent.includes('no longer in the list'));
});
