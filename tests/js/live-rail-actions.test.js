'use strict';
/**
 * The room's live rail (room-live.js) run in a fake DOM.
 *
 * Before: a pending approval in the rail was text only - answering it meant
 * opening the Control room; nothing in the rail said what the desktop agent
 * was doing on the PC; and the connection pill read "offline" both before the
 * first connect and after a drop.
 * After: each waiting row carries Approve / Deny right on the row (Approve is
 * the same bounded 30-minute, one-use request the inline card sends), the "On
 * your PC" card reads /computer/status in plain words, and the link pill says
 * connecting -> live -> offline - retrying. No innerHTML, no new timer.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const STATIC = path.join(__dirname, '..', '..', 'gateway', 'static');
const LIVE_JS = fs.readFileSync(path.join(STATIC, 'room-live.js'), 'utf8');
const HTML = fs.readFileSync(path.join(STATIC, 'companion.html'), 'utf8');
const CSS = fs.readFileSync(path.join(STATIC, 'rover.css'), 'utf8');

const count = (haystack, needle) => haystack.split(needle).length - 1;

const RAIL_IDS = ['liveRail', 'liveState', 'liveDoing', 'liveFacts', 'liveWait', 'liveWaitCount',
  'liveWaitList', 'livePcState', 'livePcLine', 'livePcFacts', 'liveGoalCount', 'liveGoalList',
  'liveGoalEmpty', 'liveLink', 'liveFeed', 'liveFeedEmpty', 'liveBrowserState', 'liveBrowserLine',
  'liveBrowseFrame'];

function makeNode(tag, id) {
  const node = {
    tagName: String(tag || 'div').toUpperCase(),
    id: id || '',
    className: '',
    hidden: false,
    disabled: false,
    textContent: '',
    style: {},
    attrs: {},
    dataset: {},
    children: [],
    parentNode: null,
    listeners: {},
    setAttribute(name, value) { this.attrs[name] = String(value); },
    getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attrs, name) ? this.attrs[name] : null; },
    removeAttribute(name) { delete this.attrs[name]; },
    appendChild(child) { child.parentNode = this; this.children.push(child); return child; },
    removeChild(child) {
      const at = this.children.indexOf(child);
      if (at >= 0) this.children.splice(at, 1);
      child.parentNode = null;
      return child;
    },
    addEventListener(type, fn) { this.listeners[type] = fn; },
    click() { if (this.listeners.click) this.listeners.click(); },
    querySelectorAll(cls) {
      const want = String(cls).replace(/^\./, '');
      const out = [];
      (function walk(cur) {
        cur.children.forEach((c) => {
          if (String(c.className).split(/\s+/).includes(want)) out.push(c);
          walk(c);
        });
      })(this);
      return out;
    },
  };
  Object.defineProperty(node, 'firstChild', { get() { return this.children[0] || null; } });
  return node;
}

const jsonResponse = (body) => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) });
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

function boot(options) {
  const opts = options || {};
  const nodes = {};
  RAIL_IDS.forEach((id) => { nodes[id] = makeNode('div', id); });
  nodes.liveWait.hidden = true;
  nodes.livePcFacts.hidden = true;
  const calls = [];
  const timers = [];
  const sockets = [];

  function FakeWebSocket(url) {
    this.url = url;
    this.readyState = 0;
    sockets.push(this);
  }

  const document = {
    readyState: 'complete',
    getElementById(id) { return Object.prototype.hasOwnProperty.call(nodes, id) ? nodes[id] : null; },
    createElement(tag) { return makeNode(tag); },
    addEventListener() {},
  };
  const sandbox = {
    window: { addEventListener() {} },
    document,
    location: { search: '', protocol: 'http:', host: '127.0.0.1:8000', origin: 'http://127.0.0.1:8000' },
    localStorage: { getItem() { return null; }, setItem() {} },
    URLSearchParams,
    WebSocket: FakeWebSocket,
    setTimeout(fn, ms) { timers.push({ fn, ms }); return timers.length; },
    clearTimeout() {},
    fetch(url, init) {
      const u = String(url);
      calls.push({ url: u, init: init || {} });
      if (opts.respond) return opts.respond(u, init || {});
      return jsonResponse({});
    },
    console: { log() {}, warn() {}, error() {} },
  };
  sandbox.window.WebSocket = FakeWebSocket;
  vm.createContext(sandbox);
  vm.runInContext(LIVE_JS, sandbox, { filename: 'room-live.js' });
  return { nodes, calls, timers, sockets, live: sandbox.window.RoverLive };
}

const PENDING = [
  { id: 'approval_live', status: 'pending', tool: 'computer_action', title: 'Approve computer_action', summary: 'Rename 14 screenshots', expired: false },
  { id: 'approval_old', status: 'pending', tool: 'browser', title: 'Approve browser', expired: true },
  { id: 'approval_done', status: 'approved', tool: 'jobs', title: 'Approve jobs', expired: false },
];

function routes(overrides) {
  const table = Object.assign({
    '/jobs': { jobs: [] },
    '/permissions/pending': { pending: PENDING },
    '/missions/summary?limit=4': { missions: [] },
    '/computer/status': { active: true, halted: false, current_task: null, task_stats: { total: 0, running: 0, failed: 0 } },
    '/browser/status': { open: false },
    '/events/recent?limit=40': { events: [] },
    '/presence': { presence: { state: 'idle', detail: 'ready', active_goal: null, last_goal: null } },
  }, overrides || {});
  return (url) => jsonResponse(table[url] === undefined ? {} : table[url]);
}

test('a waiting approval gets Approve and Deny on its row; expired and resolved ones do not', async () => {
  const { nodes, calls } = boot({ respond: routes() });
  await tick(); await tick(); await tick();
  assert.equal(nodes.liveWait.hidden, false);
  assert.equal(nodes.liveWaitCount.textContent, '1');
  const rows = nodes.liveWaitList.children;
  assert.equal(rows.length, 1, 'only pending, unexpired requests are listed');
  const row = rows[0];
  assert.equal(row.className, 'live-row live-wait-row');
  const main = row.children[0];
  assert.equal(main.className, 'live-row-main');
  assert.equal(main.textContent, 'Approve computer_action');
  assert.equal(row.children[1].textContent, 'Rename 14 screenshots');
  const acts = row.children[2];
  assert.equal(acts.className, 'live-wait-actions');
  assert.deepEqual(acts.children.map((b) => b.textContent), ['Approve', 'Deny']);
  assert.deepEqual(acts.children.map((b) => b.className), ['live-btn live-btn-approve', 'live-btn']);
  assert.equal(acts.children[0].getAttribute('aria-label'), 'Approve once: Approve computer_action');
  assert.equal(acts.children[1].getAttribute('aria-label'), 'Deny: Approve computer_action');
  assert.equal(acts.children[0].type, 'button');
  assert.equal(acts.children[1].type, 'button');
  const note = row.children[3];
  assert.equal(note.className, 'live-row-sub live-wait-note');
  assert.ok(calls.some((c) => c.url === '/permissions/pending'));
});

test('Approve on the row posts the bounded once grant and shows progress then the outcome', async () => {
  let answer = { success: true };
  const { nodes, calls } = boot({
    respond: (url, init) => {
      if (url === '/permissions/pending/resolve') return jsonResponse(answer);
      return routes()(url, init);
    },
  });
  await tick(); await tick(); await tick();
  const row = nodes.liveWaitList.children[0];
  const acts = row.children[2];
  const note = row.children[3];
  acts.children[0].click();
  assert.equal(note.textContent, 'approving...');
  assert.equal(acts.children[0].disabled, true);
  assert.equal(acts.children[1].disabled, true);
  const post = calls.find((c) => c.url === '/permissions/pending/resolve');
  assert.ok(post, 'resolve was posted');
  assert.equal(post.init.method, 'POST');
  assert.equal(post.init.headers['Content-Type'], 'application/json');
  assert.deepEqual(JSON.parse(post.init.body), {
    id: 'approval_live', decision: 'approve', ttl_minutes: 30, max_uses: 1, retry: true,
  });
  await tick(); await tick(); await tick();
  assert.equal(note.textContent, 'approved once');
  assert.ok(calls.filter((c) => c.url === '/permissions/pending').length >= 2, 'the rail refreshes after resolving');
  assert.equal(calls.filter((c) => c.url === '/permissions/pending/resolve').length, 1);
});

test('Approve says so when the approved action ran and failed', async () => {
  const { nodes, calls } = boot({
    respond: (url) => {
      if (url === '/permissions/pending/resolve') return jsonResponse({ success: true, retry: { success: false, error: 'blocked' } });
      return routes()(url);
    },
  });
  await tick(); await tick(); await tick();
  const row = nodes.liveWaitList.children[0];
  row.children[2].children[0].click();
  await tick(); await tick(); await tick();
  assert.equal(row.children[3].textContent, 'approved once - the action did not run');
  assert.equal(calls.filter((c) => c.url === '/permissions/pending/resolve').length, 1);
});

test('Deny on the row posts a plain deny with no grant limits and no retry', async () => {
  const { nodes, calls } = boot({
    respond: (url) => {
      if (url === '/permissions/pending/resolve') return jsonResponse({ success: true });
      return routes()(url);
    },
  });
  await tick(); await tick(); await tick();
  const row = nodes.liveWaitList.children[0];
  row.children[2].children[1].click();
  assert.equal(row.children[3].textContent, 'denying...');
  const post = calls.find((c) => c.url === '/permissions/pending/resolve');
  assert.deepEqual(JSON.parse(post.init.body), {
    id: 'approval_live', decision: 'deny', ttl_minutes: null, max_uses: null, retry: false,
  });
  await tick(); await tick(); await tick();
  assert.equal(row.children[3].textContent, 'denied');
});

test('a refused resolve shows the real error and gives the buttons back', async () => {
  const { nodes, calls } = boot({
    respond: (url) => {
      if (url === '/permissions/pending/resolve') {
        return jsonResponse({ success: false, error: 'approval request expired; nothing was approved' });
      }
      return routes()(url);
    },
  });
  await tick(); await tick(); await tick();
  const row = nodes.liveWaitList.children[0];
  const acts = row.children[2];
  acts.children[0].click();
  await tick(); await tick(); await tick();
  assert.equal(row.children[3].textContent, 'approval request expired; nothing was approved');
  assert.equal(acts.children[0].disabled, false);
  assert.equal(acts.children[1].disabled, false);
  assert.equal(calls.filter((c) => c.url === '/permissions/pending/resolve').length, 1);
});

test('"On your PC" reads /computer/status in plain words', async () => {
  const working = boot({
    respond: routes({
      '/computer/status': {
        active: true, halted: false,
        current_task: { task: 'rename screenshots', progress: 40, status: 'running' },
        task_stats: { total: 3, running: 1, failed: 0 },
      },
    }),
  });
  await tick(); await tick(); await tick();
  assert.equal(working.nodes.livePcState.getAttribute('data-state'), 'working');
  assert.equal(working.nodes.livePcState.textContent, 'working');
  assert.equal(working.nodes.livePcLine.textContent, 'Using the computer: rename screenshots (40%)');
  assert.equal(working.nodes.livePcFacts.hidden, false);
  assert.deepEqual(working.nodes.livePcFacts.children.map((c) => c.textContent),
    ['1 running', '3 tasks recorded']);

  const last = boot({
    respond: routes({
      '/computer/status': {
        active: true, halted: false,
        current_task: { task: 'rename screenshots', progress: 100, status: 'completed' },
        task_stats: { total: 1, running: 0, failed: 0 },
      },
    }),
  });
  await tick(); await tick(); await tick();
  assert.equal(last.nodes.livePcState.getAttribute('data-state'), 'ready');
  assert.equal(last.nodes.livePcState.textContent, 'ready');
  assert.equal(last.nodes.livePcLine.textContent, 'Last task: rename screenshots (100%)');
  assert.deepEqual(last.nodes.livePcFacts.children.map((c) => c.textContent), ['1 task recorded']);

  const halted = boot({
    respond: routes({
      '/computer/status': { active: true, halted: true, halt_reason: 'you pressed stop', task_stats: {} },
    }),
  });
  await tick(); await tick(); await tick();
  assert.equal(halted.nodes.livePcState.getAttribute('data-state'), 'stopped');
  assert.equal(halted.nodes.livePcState.textContent, 'halted');
  assert.equal(halted.nodes.livePcLine.textContent, 'Stopped: you pressed stop');
  assert.deepEqual(halted.nodes.livePcFacts.children.map((c) => c.textContent), ['No tasks recorded yet']);
});

test('"On your PC" says when the PC is free, unavailable or still being checked', async () => {
  const free = boot({ respond: routes() });
  await tick(); await tick(); await tick();
  assert.equal(free.nodes.livePcState.getAttribute('data-state'), 'ready');
  assert.equal(free.nodes.livePcState.textContent, 'ready');
  assert.equal(free.nodes.livePcLine.textContent, 'The PC is free. Nothing is running on it.');
  assert.equal(free.nodes.livePcFacts.hidden, false);
  assert.deepEqual(free.nodes.livePcFacts.children.map((c) => c.textContent), ['No tasks recorded yet']);

  const off = boot({ respond: routes({ '/computer/status': { active: false } }) });
  await tick(); await tick(); await tick();
  assert.equal(off.nodes.livePcLine.textContent, 'The computer is not available right now.');

  const none = boot({
    respond: (url) => (url === '/computer/status' ? jsonResponse(null) : routes()(url)),
  });
  await tick(); await tick(); await tick();
  assert.equal(none.nodes.livePcState.textContent, 'checking');
  assert.equal(none.nodes.livePcLine.textContent, 'Checking what is on the PC.');
  assert.equal(none.nodes.livePcFacts.hidden, true);
});

test('the link pill says connecting, then live, then offline - retrying after a drop', async () => {
  const { nodes, sockets, timers } = boot({ respond: routes() });
  await tick(); await tick(); await tick();
  assert.equal(sockets.length, 1, 'one dashboard socket is opened');
  assert.ok(sockets[0].url.indexOf('/dashboard/events') > 0);
  assert.equal(nodes.liveLink.textContent, 'connecting');
  assert.equal(nodes.liveLink.getAttribute('data-state'), 'offline');

  sockets[0].onopen();
  assert.equal(nodes.liveLink.textContent, 'live');
  assert.equal(nodes.liveLink.getAttribute('data-state'), 'linked');

  sockets[0].onclose();
  assert.equal(nodes.liveLink.textContent, 'offline - retrying');
  assert.equal(nodes.liveLink.getAttribute('data-state'), 'offline');
  assert.equal(timers.length, 1);
  assert.equal(timers[0].ms, 2500);
  await tick(); await tick();
});

test('source: the rail stays text-only, one timer, and the new card and CSS are shipped', () => {
  assert.equal(count(LIVE_JS, 'innerHTML'), 0);
  assert.equal(count(LIVE_JS, 'setInterval('), 0);
  assert.equal(count(LIVE_JS, 'setTimeout('), 1);
  assert.ok(LIVE_JS.includes('window.RoverLive.resolve = resolveApproval;'));
  assert.ok(LIVE_JS.indexOf('window.RoverLive.onNow = onNow;') < LIVE_JS.indexOf('window.RoverLive.resolve = resolveApproval;'));
  assert.ok(LIVE_JS.includes('everLinked ? "offline - retrying" : "connecting"'));

  // The PC card sits between WAITING FOR YOU and GOALS, plain text only.
  const waitAt = HTML.indexOf('id="liveWait"');
  const pcAt = HTML.indexOf('class="live-card live-pc"');
  const goalsAt = HTML.indexOf('class="live-card live-goals"');
  assert.ok(waitAt > 0 && pcAt > waitAt && goalsAt > pcAt, 'On your PC sits between waiting and goals');
  const pc = HTML.slice(pcAt, goalsAt);
  for (const id of ['livePcTitle', 'livePcState', 'livePcLine', 'livePcFacts']) {
    assert.ok(pc.includes('id="' + id + '"'), 'PC card has #' + id);
  }
  assert.ok(!/<(a|button|input)\b/.test(pc), 'the PC card adds no focusable element');
  assert.ok(/<ul class="live-facts" id="livePcFacts"[^>]*hidden/.test(pc), 'the facts list starts hidden');

  // CSS: the hover-safe hidden rule, the new pill tones, the row buttons and
  // the phone NOW strip.
  assert.ok(CSS.includes('.live-facts[hidden] { display: none; }'));
  assert.ok(CSS.includes('.live-pill[data-state="ready"]'));
  assert.ok(CSS.includes('.live-pill[data-state="stopped"]'));
  assert.ok(CSS.includes('.live-wait-actions { display: flex;'));
  assert.ok(CSS.includes('.live-btn-approve'));
  const phoneAt = CSS.indexOf('@media (max-width: 760px) {\n  body.room { display: flex;');
  assert.ok(phoneAt > 0, 'the phone NOW strip block exists');
  const phone = CSS.slice(phoneAt);
  assert.ok(phone.includes('body.room > .live-rail { display: contents; }'));
  assert.ok(phone.includes('position: sticky;') && phone.includes('top: 0;'));
  assert.ok(phone.includes('.live-btn, .live-links a { min-height: 44px; }'));
});

/* ------------------------------------------- the task in the NOW line, live */

const flush = async () => { for (let i = 0; i < 8; i += 1) await tick(); };
/* Quiet base for the NOW-line cases: no pending approval and no computer task,
   so the only thing that could make the rail busy is what the case sets up. */
const quiet = (overrides) => routes(Object.assign({ '/permissions/pending': { pending: [] } }, overrides || {}));
const wsEvent = (type, data, id) => JSON.stringify({ type, id: id || 'evt_live', ts: '2026-01-01T00:00:00Z', data });

test('the NOW line names the request a running job carries, never its raw kind', async () => {
  const { nodes, live, calls } = boot({
    respond: quiet({
      '/jobs': { jobs: [{ id: 'j1', kind: 'runtime.turn', status: 'running', payload: { text: 'open notepad and write hello world' } }] },
    }),
  });
  const heard = [];
  live.onNow((info) => heard.push(info));
  live.refresh();
  await flush();
  assert.ok(calls.some((c) => c.url === '/presence'), 'the rail reads durable presence');
  assert.equal(nodes.liveState.getAttribute('data-state'), 'working');
  assert.ok(nodes.liveDoing.textContent.includes('open notepad and write hello world'), nodes.liveDoing.textContent);
  assert.ok(!nodes.liveDoing.textContent.includes('runtime.turn'), 'raw job kind never reaches the line');
  const facts = nodes.liveFacts.children.map((c) => c.textContent);
  assert.ok(facts.some((f) => f.startsWith('1 active job - open notepad and write hello world')), facts.join(' | '));
  assert.ok(!facts.some((f) => f.includes('runtime.turn')), 'raw job kind never reaches the facts');
  const info = heard[heard.length - 1];
  assert.ok(info && info.line.includes('open notepad and write hello world'), 'the thread listener hears the request');
  assert.equal(info.goal, 'open notepad and write hello world');
});

test('a job without payload text falls back to plain words, never the kind', async () => {
  const { nodes } = boot({
    respond: quiet({
      '/jobs': { jobs: [{ id: 'j2', kind: 'agent.computer', status: 'running', payload: {} }] },
    }),
  });
  await flush();
  assert.equal(nodes.liveDoing.textContent, 'working on a computer task');
  const research = boot({
    respond: quiet({ '/jobs': { jobs: [{ id: 'j3', kind: 'research.deep', status: 'running', payload: {} }] } }),
  });
  await flush();
  assert.equal(research.nodes.liveDoing.textContent, 'working on research');
  const queued = boot({
    respond: quiet({ '/jobs': { jobs: [{ id: 'j4', kind: 'runtime.turn', status: 'queued', payload: {} }] } }),
  });
  await flush();
  assert.equal(queued.nodes.liveDoing.textContent, 'queued: your request');
});

test('a live presence.changed event updates the NOW line with the current step and keeps the goal', async () => {
  let presence = { presence: { state: 'idle', detail: 'ready', active_goal: null, last_goal: null } };
  const base = quiet();
  const { nodes, sockets, live } = boot({
    respond: (url) => (url === '/presence' ? jsonResponse(presence) : base(url)),
  });
  await flush();
  assert.equal(nodes.liveState.getAttribute('data-state'), 'idle');
  assert.equal(nodes.liveDoing.textContent, 'Nothing running. Ask below and it shows up here.');

  presence = { presence: { state: 'working', detail: 'working \u00b7 browser_navigate', active_goal: 'open notepad and write hello world' } };
  sockets[0].onmessage({
    data: wsEvent('presence.changed', { state: 'working', detail: 'working \u00b7 browser_navigate', active_goal: 'open notepad and write hello world' }),
  });
  assert.equal(nodes.liveState.getAttribute('data-state'), 'working', 'painted from the event itself, before any fetch');
  assert.equal(nodes.liveDoing.textContent, 'working on open notepad and write hello world - using browser_navigate');
  assert.equal(nodes.liveFeed.children.length, 0, 'a presence change does not spam the activity feed');
  await flush();
  assert.equal(nodes.liveDoing.textContent, 'working on open notepad and write hello world - using browser_navigate', 'the confirming refresh keeps the same line');
  assert.ok(nodes.liveFacts.children.map((c) => c.textContent).includes('Step: using browser_navigate'));
  const heard = [];
  live.onNow((info) => heard.push(info));
  live.refresh();
  await flush();
  assert.equal(heard[heard.length - 1].line, 'working on open notepad and write hello world - using browser_navigate');
});

test('durable presence alone carries the goal and the verifying step after a reload', async () => {
  const { nodes, live } = boot({
    respond: quiet({ '/presence': { presence: { state: 'working', detail: 'checking the result', active_goal: 'summarise report.pdf' } } }),
  });
  const heard = [];
  live.onNow((info) => heard.push(info));
  live.refresh();
  await flush();
  assert.equal(nodes.liveState.getAttribute('data-state'), 'working');
  assert.equal(nodes.liveDoing.textContent, 'working on summarise report.pdf - checking the result');
  const info = heard[heard.length - 1];
  assert.equal(info.busy, true);
  assert.equal(info.state, 'working');
  assert.equal(info.jobs, 0);
  assert.equal(info.goal, 'summarise report.pdf');
  assert.ok(info.line.includes('summarise report.pdf'));
});

test('a thinking presence shows the request without echoing the focusing phrase as a step', async () => {
  const { nodes } = boot({
    respond: quiet({ '/presence': { presence: { state: 'thinking', detail: 'focusing on tidy the notes folder', active_goal: 'tidy the notes folder' } } }),
  });
  await flush();
  assert.equal(nodes.liveDoing.textContent, 'working on tidy the notes folder');
  assert.ok(!nodes.liveDoing.textContent.includes('focusing on'));
});

test('idle, sleeping, offline and error presence are not "working"', async () => {
  for (const state of ['idle', 'sleeping', 'offline', 'error']) {
    const { nodes } = boot({
      respond: quiet({ '/presence': { presence: { state, detail: 'ready', active_goal: 'old goal', last_goal: 'old goal' } } }),
    });
    await flush();
    assert.equal(nodes.liveState.getAttribute('data-state'), 'idle', state + ' is not busy');
    assert.equal(nodes.liveDoing.textContent, 'Nothing running. Ask below and it shows up here.', state + ' shows the idle line');
  }
});

test('a waiting-approval presence keeps the waiting line, not a working one', async () => {
  const { nodes } = boot({
    respond: quiet({
      '/presence': { presence: { state: 'waiting_approval', detail: 'waiting for your approval', active_goal: 'send the invoice' } },
      '/permissions/pending': { pending: PENDING },
    }),
  });
  await flush();
  assert.equal(nodes.liveDoing.textContent, 'waiting for your approval');
  assert.equal(nodes.liveState.getAttribute('data-state'), 'waiting');
});

test('a running computer job shows the task text from its payload, not the kind', async () => {
  const { nodes } = boot({
    respond: quiet({
      '/jobs': { jobs: [{ id: 'j5', kind: 'agent.computer', status: 'running', payload: { task: 'open notepad' } }] },
      '/presence': { presence: { state: 'working', detail: 'working \u00b7 computer_action', active_goal: 'open notepad' } },
    }),
  });
  await flush();
  assert.equal(nodes.liveDoing.textContent, 'working on open notepad - using computer_action');
  assert.ok(!nodes.liveDoing.textContent.includes('agent.computer'));
  const facts = nodes.liveFacts.children.map((c) => c.textContent);
  assert.ok(facts.includes('1 active job - open notepad'), facts.join(' | '));
  assert.ok(facts.includes('Step: using computer_action'), facts.join(' | '));
});
