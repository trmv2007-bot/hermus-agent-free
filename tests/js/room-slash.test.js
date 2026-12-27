'use strict';
/**
 * Quick chips above the line and slash commands answered in the room
 * (/new, /export, /help). Both are built by script so companion.html keeps
 * its single input, and both stay out of the Tab walk.
 *
 * Run: node --test tests/js/room-slash.test.js
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const STATIC = path.join(__dirname, '..', '..', 'gateway', 'static');
const HTML = fs.readFileSync(path.join(STATIC, 'companion.html'), 'utf8');
const JS = fs.readFileSync(path.join(STATIC, 'companion.js'), 'utf8');
const CSS = fs.readFileSync(path.join(STATIC, 'companion.css'), 'utf8');

function byClass(node, cls, out) {
  const acc = out || [];
  node.children.forEach((child) => {
    if (String(child.className || '').split(/\s+/).includes(cls)) acc.push(child);
    byClass(child, cls, acc);
  });
  return acc;
}

function makeNode(tag) {
  const listeners = {};
  const node = {
    tagName: String(tag).toUpperCase(),
    id: '', className: '', type: '', hidden: false, value: '', textContent: '',
    tabIndex: 0, dataset: {}, attrs: {}, style: {}, children: [], parentNode: null, listeners,
    get firstChild() { return node.children[0] || null; },
    setAttribute(n, v) { node.attrs[n] = String(v); },
    getAttribute(n) { return Object.prototype.hasOwnProperty.call(node.attrs, n) ? node.attrs[n] : null; },
    removeAttribute(n) { delete node.attrs[n]; },
    appendChild(c) { c.parentNode = node; node.children.push(c); return c; },
    insertBefore(c, ref) {
      c.parentNode = node;
      const at = ref ? node.children.indexOf(ref) : -1;
      if (at >= 0) node.children.splice(at, 0, c); else node.children.push(c);
      return c;
    },
    removeChild(c) { const i = node.children.indexOf(c); if (i >= 0) node.children.splice(i, 1); c.parentNode = null; return c; },
    remove() { if (node.parentNode) node.parentNode.removeChild(node); },
    addEventListener(t, fn) { listeners[t] = fn; },
    click() { if (listeners.click) listeners.click({ preventDefault() {} }); },
    focus() { node.focused = true; },
    setSelectionRange() {},
    classList: { toggle() {}, contains() { return false; }, add() {}, remove() {} },
    querySelector(sel) { return node.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) { return String(sel).startsWith('.') ? byClass(node, String(sel).slice(1)) : []; }
  };
  return node;
}

function boot() {
  const blobs = [];
  const clicked = [];
  const rows = [];
  const sayInput = makeNode('input');
  sayInput.id = 'say';
  const dock = makeNode('footer');
  const line = makeNode('form');
  line.id = 'line';
  line.appendChild(sayInput);
  dock.appendChild(line);
  const thread = makeNode('div');
  thread.id = 'thread';
  const underEl = makeNode('p');
  underEl.id = 'under';
  const store = {};
  const goBtn = makeNode('button');
  goBtn.id = 'go';
  const stage = makeNode('div');
  stage.id = 'stage';
  const plan = makeNode('div');
  plan.id = 'plan';
  const planSteps = makeNode('ol');
  planSteps.id = 'planSteps';
  const document = {
    body: makeNode('body'),
    createElement(tag) {
      const el = makeNode(tag);
      if (tag === 'a') el.click = () => { clicked.push({ download: el.download, text: blobs.length ? blobs[blobs.length - 1].parts.join('') : '' }); };
      return el;
    },
    querySelector(sel) {
      const scoped = /^#thread \.(\w+)$/.exec(sel);
      if (scoped) return byClass(thread, scoped[1])[0] || null;
      if (sel === '#say') return sayInput;
      if (sel === '.dock') return dock;
      if (sel === '#line') return line;
      if (sel === '#thread') return thread;
      if (sel === '#under') return underEl;
      if (sel === '#go') return goBtn;
      if (sel === '#stage') return stage;
      if (sel === '#plan') return plan;
      if (sel === '#planSteps') return planSteps;
      if (sel === '.slash-menu') return byClass(dock, 'slash-menu')[0] || null;
      return null;
    },
    querySelectorAll(sel) {
      if (sel === '#thread .exchange') return byClass(thread, 'exchange');
      return [];
    },
    execCommand() { return false; }
  };
  class FakeBlob {
    constructor(parts, opts) { this.parts = parts.map(String); this.type = opts && opts.type; blobs.push(this); }
  }
  const sandbox = {
    window: { addEventListener() {} },
    document,
    location: { search: '' },
    localStorage: { getItem(k) { return store[k] || null; }, setItem(k, v) { store[k] = String(v); } },
    navigator: {}, URLSearchParams,
    URL: { createObjectURL() { return 'blob:test'; }, revokeObjectURL() {} },
    Blob: FakeBlob,
    fetch() { return Promise.reject(new Error('offline')); },
    console: { log() {}, warn() {}, error() {} }
  };
  vm.createContext(sandbox);
  vm.runInContext(JS, sandbox, { filename: 'companion.js' });
  const room = sandbox.window.RoverRoom;
  room.installCaptureHint();
  return { room, dock, line, sayInput, thread, underEl, rows, clicked, blobs, store };
}

function turnRow(question, answerText) {
  const row = makeNode('section');
  row.className = 'exchange';
  const said = makeNode('p');
  said.className = 'said';
  said.textContent = question;
  const reply = makeNode('div');
  reply.className = 'reply';
  reply.textContent = answerText;
  row.appendChild(said);
  row.appendChild(reply);
  return row;
}

/* ------------------------------------------------------ source and markup */

test('chips and slash menu are built by script: the markup keeps one input', () => {
  assert.equal(HTML.split('<input').length - 1, 1);
  for (const word of ['quick-chips', 'quick-chip', 'slash-menu', 'slash-item']) {
    assert.ok(!HTML.includes(word), 'not in markup: ' + word);
  }
  assert.equal(JS.split('setInterval(').length - 1, 0);
  assert.ok(CSS.includes('.quick-chip {') && CSS.includes('.slash-item {'));
  assert.ok(CSS.includes('body[data-said="true"] .quick-chips'), 'chips hide after the first turn');
  assert.ok(CSS.includes('body[data-busy="true"] .quick-chips'), 'chips hide during a turn');
});

test('chips and the menu stay out of the Tab walk', () => {
  const { room, dock } = boot();
  room.installLineHelpers();
  const chip = dock.querySelector('.quick-chip');
  assert.equal(chip.tabIndex, -1);
  assert.equal(chip.type, 'button');
  const menu = dock.querySelector('.slash-menu');
  assert.equal(menu.hidden, true);
});

/* ------------------------------------------------------------- behaviour */

test('installLineHelpers puts the chips above the line and keeps one row', () => {
  const { room, dock, line } = boot();
  room.installLineHelpers();
  const chips = byClass(dock, 'quick-chips');
  assert.equal(chips.length, 1);
  assert.ok(dock.children.indexOf(chips[0]) < dock.children.indexOf(line), 'chips sit above the line');
  const buttons = chips[0].querySelectorAll('.quick-chip');
  assert.deepEqual(buttons.map((b) => b.textContent),
    ['What can you help me with?', 'What is on my task list?', 'New task', 'New note']);
  assert.equal(chips[0].getAttribute('role'), 'group');
  assert.equal(chips[0].getAttribute('aria-label'), 'Suggested prompts');
});

test('a task chip fills the line with the capture prefix instead of sending', () => {
  const { room, dock, sayInput, thread } = boot();
  room.installLineHelpers();
  const buttons = dock.querySelector('.quick-chip').parentNode.querySelectorAll('.quick-chip');
  buttons[2].click();
  assert.equal(sayInput.value, 'task: ');
  assert.equal(thread.querySelectorAll('.exchange').length, 0, 'nothing was sent');
  assert.equal(sayInput.focused, true);
});

test('slash commands match by prefix and findSlash is exact', () => {
  const { room } = boot();
  assert.deepEqual(Array.from(room.slashMatchesFor(''), (c) => c.name), ['/new', '/export', '/help']);
  assert.deepEqual(Array.from(room.slashMatchesFor('ex'), (c) => c.name), ['/export']);
  assert.deepEqual(Array.from(room.slashMatchesFor('zzz'), (c) => c.name), []);
});

test('/help answers in the room with the command list and never sends a turn', () => {
  const { room, thread, sayInput } = boot();
  room.runSlash('/help');
  const exchanges = thread.querySelectorAll('.exchange');
  assert.equal(exchanges.length, 1, 'help draws its own exchange');
  const reply = exchanges[0].querySelector('.reply');
  assert.match(reply.textContent, /\/new — start a fresh conversation/);
  assert.match(reply.textContent, /\/export/);
  assert.equal(sayInput.value, '');
});

test('/export downloads the transcript and says which file it saved', () => {
  const { room, thread, clicked, dock } = boot();
  const hint = dock.querySelector('.capture-hint');
  thread.appendChild(turnRow('hello', 'hi there'));
  room.runSlash('/export');
  assert.equal(clicked.length, 1);
  assert.match(clicked[0].download, /^rover-conversation-\d{4}-\d{2}-\d{2}\.md$/);
  assert.match(clicked[0].text, /\*\*You:\*\*/);
  assert.match(hint.textContent, /Saved rover-conversation-/);
});

test('/new clears the thread, starts a new session id and re-greets', () => {
  const { room, thread, store } = boot();
  thread.appendChild(turnRow('old question', 'old answer'));
  const before = store.cato_room_session;
  assert.equal(room.startFreshConversation(), true);
  assert.equal(thread.children.length, 1, 'only the greeting is left');
  const hello = thread.querySelector('.hello');
  assert.ok(hello, 'the room greets again');
  assert.notEqual(store.cato_room_session, before);
  assert.match(store.cato_room_session, /^room_/);
});

test('an unknown slash command says so and reaches no model', () => {
  const { room, thread, dock } = boot();
  const hint = dock.querySelector('.capture-hint');
  room.runSlash('/nope');
  assert.equal(thread.querySelectorAll('.exchange').length, 0);
  assert.match(hint.textContent, /Unknown command \/nope/);
  assert.equal(hint.getAttribute('data-tone'), 'bad');
});

test('the palette lists New conversation as a second action row', () => {
  const { room, thread } = boot();
  thread.appendChild(turnRow('q', 'a'));
  const items = room.paletteItems();
  const actions = Array.from(items.filter((it) => it.action), (a) => a.name);
  assert.deepEqual(actions, ['Save transcript', 'New conversation']);
  room.runPaletteAction('new');
  assert.equal(thread.querySelectorAll('.exchange').length, 0, 'the thread was cleared');
  assert.ok(thread.querySelector('.hello'));
});

test('typing a slash command opens the list and Tab completes it', () => {
  const { room, dock, sayInput } = boot();
  room.installLineHelpers();
  sayInput.value = '/ex';
  room.syncCapture();
  const menu = dock.querySelector('.slash-menu');
  assert.equal(menu.hidden, false);
  const items = menu.querySelectorAll('.slash-item');
  assert.equal(items.length, 1);
  assert.equal(items[0].getAttribute('data-command'), '/export');
  sayInput.value = '/';
  room.syncCapture();
  assert.equal(dock.querySelector('.slash-menu').querySelectorAll('.slash-item').length, 3);
  sayInput.value = 'hello';
  room.syncCapture();
  assert.equal(dock.querySelector('.slash-menu').hidden, true, 'a plain message closes the list');
});
