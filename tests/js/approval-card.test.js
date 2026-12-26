'use strict';
/**
 * The room's inline approval card (companion.js approvalCard), run in a fake
 * DOM.
 *
 * Before: the card was a title, a line and three buttons; the red lines it
 * touched and when the ask expires were not shown, and "Always allow" sent a
 * permanent, unlimited grant on one click with no confirmation.
 * After: notes under the what/where lines say why it is asking and how long
 * the ask stands; Always allow asks first, naming the tool, the scope and
 * where to revoke it; a refusal from the gateway leaves the card answerable
 * and says why; once and deny keep their bounded payloads.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const STATIC = path.join(__dirname, '..', '..', 'gateway', 'static');
const JS = fs.readFileSync(path.join(STATIC, 'companion.js'), 'utf8');

function makeNode(tag) {
  const node = {
    tagName: String(tag).toUpperCase(),
    id: '',
    className: '',
    hidden: false,
    textContent: '',
    value: '',
    disabled: false,
    dataset: {},
    attrs: {},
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
    remove() { if (this.parentNode) this.parentNode.removeChild(this); },
    addEventListener(type, fn) { this.listeners[type] = fn; },
    focus() { this.focused = true; },
    click() { if (this.listeners.click) this.listeners.click(); },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const cls = sel.charAt(0) === '.' ? sel.slice(1) : '';
      const out = [];
      (function walk(current) {
        current.children.forEach((child) => {
          if (cls && String(child.className).split(/\s+/).includes(cls)) out.push(child);
          walk(child);
        });
      })(this);
      return out;
    },
  };
  return node;
}

function jsonResponse(body) {
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) });
}

const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

function boot(options) {
  const opts = options || {};
  const all = [];
  const stage = makeNode('div');
  stage.id = 'stage';
  stage.scrollHeight = 100;
  const calls = [];

  const document = {
    readyState: 'complete',
    body: makeNode('body'),
    createElement(tag) { const node = makeNode(tag); all.push(node); return node; },
    querySelector(sel) {
      if (sel === '#stage') return stage;
      if (sel.charAt(0) === '#') return all.find((n) => n.id === sel.slice(1)) || null;
      if (sel.charAt(0) === '.') {
        const cls = sel.slice(1);
        return all.find((n) => String(n.className).split(/\s+/).includes(cls)) || null;
      }
      return null;
    },
  };
  const store = {};
  const sandbox = {
    window: { addEventListener() {} },
    document,
    location: { search: '' },
    localStorage: {
      getItem(key) { return Object.prototype.hasOwnProperty.call(store, key) ? store[key] : null; },
      setItem(key, value) { store[key] = String(value); },
    },
    URLSearchParams,
    fetch(url, init) {
      calls.push({ url: String(url), init: init || {} });
      if (opts.respond) return opts.respond(String(url), init || {});
      return Promise.reject(new Error('offline'));
    },
    console: { log() {}, warn() {}, error() {} },
  };
  if (typeof opts.confirm === 'function') sandbox.window.confirm = opts.confirm;
  vm.createContext(sandbox);
  vm.runInContext(JS, sandbox, { filename: 'companion.js' });
  return { room: sandbox.window.RoverRoom, calls };
}

function mount(room, request) {
  const row = makeNode('section');
  row.className = 'exchange';
  const reply = makeNode('div');
  reply.className = 'reply';
  row.appendChild(reply);
  room.approvalCard(reply, request);
  const card = row.children.find((c) => c.className === 'card-inline');
  const act = card ? card.children.find((c) => c.className === 'act') : null;
  return { row, reply, card, act };
}

const REQUEST = {
  id: 'approval_1',
  tool: 'computer_action',
  title: 'Approve computer_action',
  summary: 'Rename 14 screenshots',
  suggested_resources: ['C:\\Users\\rishi\\Desktop'],
  safety: { red_lines: [3] },
  expires_at: '2026-12-26T12:00:00Z',
};

function posted(call) {
  return JSON.parse(call.init.body);
}

test('the card lists what, where, the red line it touches and when the ask expires', () => {
  const { room } = boot({});
  const { card, act } = mount(room, REQUEST);
  assert.ok(card, 'card is rendered inside the exchange');
  assert.equal(card.dataset.approvalId, 'approval_1');
  const texts = card.children.map((c) => c.textContent);
  assert.equal(texts[0], 'Approve computer_action');
  assert.equal(texts[1], 'Rename 14 screenshots');
  assert.ok(texts.some((t) => t.includes('Desktop')), 'the scope line names the target');
  const notes = card.children.filter((c) => c.className === 'card-note').map((c) => c.textContent);
  assert.equal(notes.length, 2);
  assert.match(notes[0], /Touches red line 3/);
  assert.match(notes[0], /asks first/);
  assert.match(notes[0], /grant never covers a red line/);
  assert.match(notes[1], /expires at 2026-12-26T12:00:00Z/);
  assert.deepEqual(act.children.map((b) => b.textContent), ['Approve', 'Always allow', 'Deny']);
  assert.ok(card.children.indexOf(act) > card.children.indexOf(card.children.find((c) => c.className === 'card-note')));
});

test('several red lines read as a list; no red lines or expiry adds no note', () => {
  const { room } = boot({});
  const two = mount(room, Object.assign({}, REQUEST, { safety: { red_lines: [2, 4] }, expires_at: '' })).card;
  const notes = two.children.filter((c) => c.className === 'card-note').map((c) => c.textContent);
  assert.equal(notes.length, 1);
  assert.match(notes[0], /Touches red lines 2, 4/);
  const plain = mount(room, { id: 'approval_plain', tool: 'browser', title: 'Approve browser' }).card;
  assert.equal(plain.children.filter((c) => c.className === 'card-note').length, 0);
});

test('allow once sends the bounded 30-minute, one-use request and settles the card', async () => {
  const { room, calls } = boot({
    respond: () => jsonResponse({ success: true, retry: { success: true, result: { output: 'renamed 14 files' } } }),
  });
  const { card, act } = mount(room, REQUEST);
  const title = card.children[0];
  act.children[0].click();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, '/permissions/pending/resolve');
  assert.equal(calls[0].init.method, 'POST');
  assert.equal(calls[0].init.headers['Content-Type'], 'application/json');
  assert.deepEqual(posted(calls[0]), {
    id: 'approval_1', decision: 'approve', ttl_minutes: 30, max_uses: 1, retry: true,
  });
  assert.ok(act.children.every((b) => b.disabled), 'buttons lock while the answer is in flight');
  await tick();
  assert.equal(card.dataset.resolved, 'true');
  assert.equal(title.textContent, 'Approved');
  assert.ok(!card.children.includes(act), 'the buttons are replaced by the outcome');
  assert.equal(card.children[card.children.length - 1].textContent, 'Approved. renamed 14 files');
});

test('deny sends no grant limits, keeps the retry off and says nothing changed', async () => {
  const { room, calls } = boot({ respond: () => jsonResponse({ success: true }) });
  const { card, act } = mount(room, REQUEST);
  act.children[2].click();
  assert.deepEqual(posted(calls[0]), {
    id: 'approval_1', decision: 'deny', ttl_minutes: null, max_uses: null, retry: false,
  });
  await tick();
  assert.equal(card.dataset.resolved, 'true');
  assert.equal(card.children[0].textContent, 'Denied');
  assert.equal(card.children[card.children.length - 1].textContent, 'Denied. Nothing was changed.');
});

test('always allow asks first naming the tool, the scope and where to revoke', async () => {
  const questions = [];
  const { room, calls } = boot({
    confirm(q) { questions.push(q); return true; },
    respond: () => jsonResponse({ success: true }),
  });
  const { card, act } = mount(room, REQUEST);
  act.children[1].click();
  assert.equal(questions.length, 1);
  assert.match(questions[0], /Allow computer_action always for C:\\Users\\rishi\\Desktop\?/);
  assert.match(questions[0], /revoke it in the Control room \(Approvals tab, grants table\)/);
  assert.equal(calls.length, 1);
  assert.deepEqual(posted(calls[0]), {
    id: 'approval_1', decision: 'approve', ttl_minutes: null, max_uses: null, retry: true, grant_mode: 'always',
  });
  await tick();
  assert.equal(card.dataset.resolved, 'true');
  assert.equal(card.children[0].textContent, 'Always allowed');
  assert.match(card.children[card.children.length - 1].textContent,
    /^Always allowed for computer_action until you revoke it in the Control room\./);
});

test('declining the always prompt changes nothing and sends nothing', () => {
  const { room, calls } = boot({ confirm: () => false, respond: () => jsonResponse({ success: true }) });
  const { card, act } = mount(room, REQUEST);
  act.children[1].click();
  assert.equal(calls.length, 0, 'no request leaves the page when the person says no');
  assert.equal(card.dataset.resolved, undefined);
  assert.ok(act.children.every((b) => !b.disabled));
  assert.ok(card.children.includes(act));
});

test('without a confirmed scope the prompt falls back to every action of the tool', () => {
  const questions = [];
  const { room } = boot({ confirm(q) { questions.push(q); return true; }, respond: () => jsonResponse({ success: true }) });
  const { act } = mount(room, { id: 'approval_2', tool: 'browser', title: 'Approve browser', suggested_resources: [] });
  act.children[1].click();
  assert.match(questions[0], /Allow browser always for every action of browser\?/);
});

test('a refusal from the gateway leaves the card answerable and says why', async () => {
  const { room, calls } = boot({
    respond: () => jsonResponse({ success: false, error: 'approval request expired; nothing was approved' }),
  });
  const { card, act } = mount(room, REQUEST);
  act.children[0].click();
  await tick();
  assert.equal(calls.length, 1);
  assert.equal(card.dataset.resolved, undefined, 'a refused answer is not marked resolved');
  assert.ok(act.children.every((b) => !b.disabled), 'the buttons come back');
  assert.equal(card.children[card.children.length - 1].textContent,
    'Not recorded: approval request expired; nothing was approved');
});

test('a network failure leaves the card answerable and names the error', async () => {
  const { room } = boot({});
  const { card, act } = mount(room, REQUEST);
  act.children[0].click();
  await tick();
  assert.equal(card.dataset.resolved, undefined);
  assert.ok(act.children.every((b) => !b.disabled));
  assert.equal(card.children[card.children.length - 1].textContent, 'Could not record that: offline');
});

test('source: the card is exported for the rail test and keeps its confirmation guard', () => {
  assert.ok(JS.includes('approvalCard: approvalCard'));
  assert.ok(JS.includes('if (typeof window.confirm === "function" && !window.confirm(question)) return;'));
  assert.ok(JS.includes('payload.grant_mode = "always";'));
});