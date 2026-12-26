'use strict';
/**
 * Control Room Live Telemetry: the WS snapshot, live frames and the 5 s poll
 * must not duplicate, invert or freeze rows.
 *
 * Before: refreshTelemetry(false) was a no-op once the feed had loaded, so a
 * dropped /dashboard/events socket froze the feed; every reconnect snapshot
 * was prepended again (duplicates, oldest at top); and nothing reconnected.
 * After: rows are deduplicated by event id, ordered newest-first by timestamp,
 * the poll appends unseen rows, and the WS reconnects with backoff.
 *
 * Run: node --test tests/js/control-room-telemetry.test.js
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ROOT = path.join(__dirname, '..', '..');
const ROOM_JS = fs.readFileSync(path.join(ROOT, 'gateway', 'static', 'control-room.js'), 'utf8');

const NOW = Date.parse('2026-12-25T12:00:00Z');
const at = (s) => new Date(NOW - s * 1000).toISOString();
const ev = (id, secondsAgo, type, extra) => Object.assign({
  id, type: type || 'job.completed', ts: at(secondsAgo), data: { status: 'succeeded' },
}, extra || {});

function makeEl(tag) {
  const el = {
    tagName: (tag || 'div').toUpperCase(),
    children: [], attrs: {}, dataset: {}, style: {}, textContent: '',
    className: '', tabIndex: 0, title: '', value: '',
    hidden: false, disabled: false, childElementCount: 0, parentNode: null, _handlers: {}, _html: '',
    classList: { _s: new Set(), add(c) { this._s.add(c); }, remove(c) { this._s.delete(c); }, toggle() {}, contains(c) { return this._s.has(c); } },
    appendChild(c) { this.children.push(c); c.parentNode = this; this.childElementCount = this.children.length; return c; },
    prepend(c) { this.children.unshift(c); c.parentNode = this; this.childElementCount = this.children.length; return c; },
    insertBefore(c, ref) {
      const i = this.children.indexOf(ref);
      if (i < 0) return this.appendChild(c);
      this.children.splice(i, 0, c); c.parentNode = this; this.childElementCount = this.children.length; return c;
    },
    append() {}, removeChild(c) { this.children = this.children.filter((x) => x !== c); this.childElementCount = this.children.length; return c; }, remove() {},
    setAttribute(k, v) { this.attrs[k] = String(v); }, getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    removeAttribute(k) { delete this.attrs[k]; }, hasAttribute(k) { return k in this.attrs; },
    addEventListener(type, fn) { (this._handlers[type] = this._handlers[type] || []).push(fn); },
    removeEventListener() {}, focus() {}, blur() {}, click() { (this._handlers.click || []).forEach((fn) => fn()); },
    closest() { return null; }, contains() { return false; },
    querySelector() { return null; }, querySelectorAll() { return []; }, getElementsByTagName() { return []; },
    getBoundingClientRect() { return { top: 0, left: 0, width: 0, height: 0 }; },
    insertAdjacentHTML() {}, scrollIntoView() {}, scrollTop: 0, scrollHeight: 0, checked: false,
  };
  Object.defineProperty(el, 'innerHTML', {
    get() { return el._html; },
    set(v) { el._html = String(v); if (!v) { el.children = []; el.childElementCount = 0; } },
  });
  return el;
}

/** Boot control-room.js with a frozen clock, controllable WS and long timers. */
function boot(routes) {
  const RealDate = Date;
  class FrozenDate extends RealDate {
    constructor(...args) { if (args.length === 0) super(NOW); else super(...args); }
    static now() { return NOW; }
  }
  const els = new Map();
  const el = (sel) => { if (!els.has(sel)) els.set(sel, makeEl('div')); return els.get(sel); };
  const sockets = [];
  const timers = [];
  function FakeWebSocket(url) {
    this.url = url; this.onopen = null; this.onmessage = null; this.onclose = null; this.onerror = null;
    this.closed = false;
    sockets.push(this);
  }
  FakeWebSocket.prototype.close = function () { if (this.closed) return; this.closed = true; if (this.onclose) this.onclose(); };
  FakeWebSocket.prototype.send = function () {};
  const document = {
    createElement: (t) => makeEl(t),
    addEventListener() {},
    querySelector: el,
    querySelectorAll: () => [],
    getElementById: (id) => el('#' + id),
  };
  const sandbox = {
    console, Date: FrozenDate,
    setTimeout: (fn, ms) => { if (Number(ms) >= 1000) { timers.push({ fn, ms }); return 1000 + timers.length; } return setTimeout(fn, ms); },
    clearTimeout,
    document,
    location: { search: '', pathname: '/control', hash: '', protocol: 'http:', host: 'localhost:8000' },
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    history: { replaceState() {} },
    WebSocket: FakeWebSocket,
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
  return { ctx: sandbox, el, sockets, timers, T: sandbox.RoverTelemetry };
}

const settle = () => new Promise((r) => setTimeout(r, 20));
const ids = (feed) => feed.children.map((c) => (c.innerHTML.match(/class="e">([^<]*)</) || ['', c.innerHTML])[1]);

test('first load renders newest-first; a force refresh rebuilds without duplicating', async () => {
  const routes = { '/events/recent': { events: [ev('e3', 10), ev('e2', 20), ev('e1', 30)] } };
  const { el, T } = boot(routes);
  await settle();
  const feed = el('#tmFeed');
  assert.deepEqual(ids(feed), ['job completed', 'job completed', 'job completed']);
  assert.equal(feed.children.length, 3);
  assert.ok(feed.children[0].innerHTML.includes('succeeded'), 'detail column shows the concrete status');
  // Newest first: the 10 s old row leads, the 30 s old row is last.
  assert.ok(feed.children[0].innerHTML.includes('10s') || feed.children[0].innerHTML.includes('just now') || feed.children[0].innerHTML.includes('0m'));
  await T.refreshTelemetry(true);
  assert.equal(feed.children.length, 3, 'a force refresh must not stack the same events again');
  assert.equal(T.seenCount(), 3);
});

test('the 5 s poll appends only unseen events (a dropped WS no longer freezes the feed)', async () => {
  const routes = { '/events/recent': { events: [ev('e2', 20), ev('e1', 30)] } };
  const { el, T } = boot(routes);
  await settle();
  const feed = el('#tmFeed');
  assert.equal(feed.children.length, 2);
  // A new event lands on the server; the poll is not a no-op any more.
  routes['/events/recent'] = { events: [ev('e3', 5), ev('e2', 20), ev('e1', 30)] };
  await T.refreshTelemetry(false);
  assert.equal(feed.children.length, 3, 'the poll appends the unseen event');
  assert.ok(feed.children[0].innerHTML.includes('5s') || feed.children[0].innerHTML.includes('just now') || feed.children[0].innerHTML.includes('0m'));
  // Polling again with no change adds nothing.
  await T.refreshTelemetry(false);
  assert.equal(feed.children.length, 3);
});

test('a reconnect snapshot (newest-first on the wire) is deduped, ordered oldest-last, backfill lands below', async () => {
  const { el, T } = boot({ '/events/recent': { events: [] } });
  await settle();
  const feed = el('#tmFeed');
  feed.innerHTML = '';
  feed.dataset.ready = '1';
  const ws = el; // unused
  // Simulate the live socket directly through a fresh boot for determinism.
  const routes = { '/events/recent': { events: [ev('e3', 10), ev('e2', 20), ev('e1', 30)] } };
  const b = boot(routes);
  await settle();
  const f2 = b.el('#tmFeed');
  assert.equal(f2.children.length, 3);
  const socket = b.sockets[b.sockets.length - 1];
  assert.ok(socket && typeof socket.onmessage === 'function', 'telemetry socket is open');
  assert.ok(typeof socket.onclose === 'function', 'socket has an onclose handler (reconnect)');
  // Snapshot: e4 newest, an older missed event e0 at the tail, everything else already shown.
  socket.onmessage({ data: JSON.stringify({ kind: 'snapshot', events: [ev('e4', 5), ev('e3', 10), ev('e2', 20), ev('e1', 30), ev('e0', 60)] }) });
  assert.equal(f2.children.length, 5, 'no duplicates from the snapshot; only unseen rows added');
  assert.equal(f2.children[0].dataset.ts, String(NOW - 5000), 'newest row on top');
  assert.equal(f2.children[4].dataset.ts, String(NOW - 60000), 'older backfilled event lands at the bottom');
  // A live frame for an id already on screen is ignored; a ping is ignored.
  socket.onmessage({ data: JSON.stringify({ id: 'e4', type: 'job.completed', ts: at(5), status: 'succeeded' }) });
  socket.onmessage({ data: JSON.stringify({ kind: 'ping', ts: at(0) }) });
  assert.equal(f2.children.length, 5);
  // A genuinely new live frame goes on top.
  socket.onmessage({ data: JSON.stringify({ id: 'e5', type: 'job.started', ts: at(1), status: 'running' }) });
  assert.equal(f2.children.length, 6);
  assert.equal(f2.children[0].dataset.ts, String(NOW - 1000));
});

test('a dropped telemetry socket schedules a reconnect with growing backoff', async () => {
  const { el, sockets, timers } = boot({ '/events/recent': { events: [] } });
  await settle();
  const initial = sockets.length;
  assert.ok(initial >= 1, 'boot opens the telemetry socket');
  const first = sockets[sockets.length - 1];
  let base = timers.length;
  first.onclose();
  assert.equal(timers.length, base + 1, 'one reconnect timer scheduled');
  assert.equal(timers[timers.length - 1].ms, 2000, 'first retry is 2 s');
  timers.pop().fn();
  assert.equal(sockets.length, initial + 1, 'reconnect opens a new socket');
  const second = sockets[sockets.length - 1];
  base = timers.length;
  second.onclose();
  assert.equal(timers.length, base + 1);
  assert.equal(timers[timers.length - 1].ms, 4000, 'backoff doubles');
  timers.pop().fn();
  assert.equal(sockets.length, initial + 2);
  // onopen resets the backoff.
  sockets[sockets.length - 1].onopen();
  base = timers.length;
  sockets[sockets.length - 1].onclose();
  assert.equal(timers.length, base + 1);
  assert.equal(timers[timers.length - 1].ms, 2000, 'a successful open resets the backoff');
});

test('queue and computer lifecycle events render plain labels and concrete detail', async () => {
  const task = { id: 'c1', type: 'task_paused', ts: at(1), data: { task_id: 't-9', state: 'paused', reason: 'user' } };
  const stop = { id: 'c2', type: 'emergency_stop', ts: at(2), data: { active: true, reason: 'user stopped' } };
  const { el } = boot({ '/events/recent': { events: [task, stop] } });
  await settle();
  const feed = el('#tmFeed');
  const html = feed.children.map((c) => c.innerHTML).join('\n');
  assert.ok(html.includes('task paused'), 'underscore lifecycle label reads as words');
  assert.ok(html.includes('t-9 paused'), 'detail names the task and its state');
  assert.ok(html.includes('emergency stop'), 'emergency stop label');
  assert.ok(html.includes('user stopped'), 'emergency stop reason');
});