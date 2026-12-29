'use strict';
/**
 * Quick chips above the line and slash commands answered in the room
 * (/new, /export, /model, /help). Both are built by script so companion.html
 * keeps its single input, and both stay out of the Tab walk.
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

function fakeAudio() {
  const state = { created: [], played: [], paused: 0 };
  class FakeAudio {
    constructor() {
      this.listeners = {};
      this._src = '';
      this.error = null;
      this.preload = '';
      state.created.push(this);
    }
    set src(value) { this._src = String(value); this.error = null; }
    get src() { return this._src; }
    addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
    fire(type) { (this.listeners[type] || []).slice().forEach((fn) => fn()); }
    play() { state.played.push(this._src); return Promise.resolve(); }
    pause() { state.paused += 1; }
    removeAttribute() { this._src = ''; }
    load() {}
  }
  return { FakeAudio, state };
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

function boot(over) {
  const o = over || {};
  const audio = o.audio || fakeAudio();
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
    navigator: {}, URLSearchParams, AbortController, TextDecoder,
    URL: { createObjectURL() { return 'blob:test'; }, revokeObjectURL() {} },
    Blob: FakeBlob,
    Audio: audio.FakeAudio,
    fetch: o.fetch || function () { return Promise.reject(new Error('offline')); },
    console: { log() {}, warn() {}, error() {} }
  };
  vm.createContext(sandbox);
  vm.runInContext(JS, sandbox, { filename: 'companion.js' });
  const room = sandbox.window.RoverRoom;
  room.installCaptureHint();
  return { room, dock, line, sayInput, thread, underEl, rows, clicked, blobs, store, audio: audio.state };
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
  assert.deepEqual(Array.from(room.slashMatchesFor(''), (c) => c.name), ['/new', '/export', '/model', '/help']);
  assert.deepEqual(Array.from(room.slashMatchesFor('ex'), (c) => c.name), ['/export']);
  assert.deepEqual(Array.from(room.slashMatchesFor('mo'), (c) => c.name), ['/model']);
  assert.deepEqual(Array.from(room.slashMatchesFor('zzz'), (c) => c.name), []);
});

test('/help answers in the room with the command list and never sends a turn', () => {
  const { room, thread, sayInput } = boot();
  room.runSlash('/help');
  const exchanges = thread.querySelectorAll('.exchange');
  assert.equal(exchanges.length, 1, 'help draws its own exchange');
  const reply = exchanges[0].querySelector('.reply');
  assert.match(reply.textContent, /\/new \u2014 start a fresh conversation/);
  assert.match(reply.textContent, /\/export/);
  assert.match(reply.textContent, /\/model \u2014 list or switch models/);
  assert.match(reply.textContent, /\/help \u2014 list these commands/);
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
  const before = store.rover_room_session;
  assert.equal(room.startFreshConversation(), true);
  assert.equal(thread.children.length, 1, 'only the greeting is left');
  const hello = thread.querySelector('.hello');
  assert.ok(hello, 'the room greets again');
  assert.notEqual(store.rover_room_session, before);
  assert.match(store.rover_room_session, /^room_/);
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
  assert.equal(dock.querySelector('.slash-menu').querySelectorAll('.slash-item').length, 4);
  sayInput.value = '/mo';
  room.syncCapture();
  const modelItems = dock.querySelector('.slash-menu').querySelectorAll('.slash-item');
  assert.equal(modelItems.length, 1);
  assert.equal(modelItems[0].getAttribute('data-command'), '/model');
  sayInput.value = 'hello';
  room.syncCapture();
  assert.equal(dock.querySelector('.slash-menu').hidden, true, 'a plain message closes the list');
});

/* ------------------------------------------- Enter and highlight state --- */

const settle = async () => { for (let i = 0; i < 8; i += 1) await new Promise((r) => setTimeout(r, 0)); };

test('Enter on a typed slash prefix runs the highlighted command, not the literal prefix', () => {
  const { room, dock, sayInput, clicked } = boot();
  room.installLineHelpers();
  const hint = dock.querySelector('.capture-hint');
  sayInput.value = '/ex';
  room.syncCapture();
  assert.match(hint.textContent, /Enter runs \/export/);
  room.submitLine({ preventDefault() {} });
  assert.equal(clicked.length, 1, 'Enter ran /export (a download happened), not an unknown /ex');
  assert.equal(sayInput.value, '');
  assert.equal(dock.querySelector('.slash-menu').hidden, true);
});

test('Enter runs whichever slash command the arrows highlighted, matching the hint', () => {
  const { room, dock, sayInput, clicked, thread } = boot();
  room.installLineHelpers();
  const hint = dock.querySelector('.capture-hint');
  sayInput.value = '/';
  room.syncCapture();
  assert.match(hint.textContent, /Enter runs \/new/);
  room.sayKeydown({ key: 'ArrowDown', preventDefault() {} });
  assert.match(hint.textContent, /Enter runs \/export/);
  room.submitLine({ preventDefault() {} });
  assert.equal(clicked.length, 1, 'the highlighted /export ran');
  assert.equal(thread.querySelectorAll('.exchange').length, 0, '/help did not run');

  sayInput.value = '/';
  room.syncCapture();
  room.sayKeydown({ key: 'ArrowUp', preventDefault() {} });
  assert.match(hint.textContent, /Enter runs \/help/);
  room.submitLine({ preventDefault() {} });
  assert.equal(thread.querySelectorAll('.exchange').length, 1, 'the highlighted /help ran');
  assert.equal(clicked.length, 1, '/export did not run a second time');
});

test('closing the slash menu resets the highlight, so reopening starts on the first match', () => {
  const { room, dock, sayInput, thread } = boot();
  room.installLineHelpers();
  const hint = dock.querySelector('.capture-hint');
  sayInput.value = '/';
  room.syncCapture();
  room.sayKeydown({ key: 'ArrowDown', preventDefault() {} });
  room.sayKeydown({ key: 'ArrowDown', preventDefault() {} });
  assert.match(hint.textContent, /Enter runs \/model/);
  room.sayKeydown({ key: 'ArrowDown', preventDefault() {} });
  assert.match(hint.textContent, /Enter runs \/help/);
  room.sayKeydown({ key: 'Escape', preventDefault() {} });
  assert.equal(dock.querySelector('.slash-menu').hidden, true);

  sayInput.value = '';
  room.syncCapture();
  sayInput.value = '/';
  room.syncCapture();
  assert.match(hint.textContent, /Enter runs \/new/, 'reopening the list highlights its first match again');
  const items = dock.querySelector('.slash-menu').querySelectorAll('.slash-item');
  const active = items.filter((item) => /\bactive\b/.test(item.className));
  assert.equal(active.length, 1);
  assert.equal(active[0].getAttribute('data-command'), '/new');
  room.submitLine({ preventDefault() {} });
  assert.equal(thread.querySelectorAll('.exchange').length, 0, 'Enter ran /new, not the old /help highlight');
  assert.ok(thread.querySelector('.hello'));
});

test('typing a new prefix after arming the menu re-highlights from the top', () => {
  const { room, dock, sayInput } = boot();
  room.installLineHelpers();
  const hint = dock.querySelector('.capture-hint');
  sayInput.value = '/';
  room.syncCapture();
  room.sayKeydown({ key: 'ArrowDown', preventDefault() {} });
  assert.match(hint.textContent, /Enter runs \/export/);
  sayInput.value = '/e';
  room.syncCapture();
  assert.match(hint.textContent, /Enter runs \/export/);
  room.runSlash('/export');
  sayInput.value = '/h';
  room.syncCapture();
  assert.match(hint.textContent, /Enter runs \/help/);
});

/* ------------------------------------------- /new releases old state ---- */

test('/new stops the voice: queued clips are dropped and the old session is told to stop', async () => {
  const fetches = [];
  const fetch = (url, init) => {
    fetches.push({ url, init });
    if (url === '/voice/speak') {
      return Promise.resolve({ json: () => Promise.resolve({ success: true, clips: [{ audio_url: '/clip-1' }, { audio_url: '/clip-2' }] }) });
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve({ success: true }) });
  };
  const { room, store, audio } = boot({ fetch });
  const oldSession = store.rover_room_session;
  assert.match(oldSession, /^room_/);
  room.speak.ask('The old answer is still being spoken.');
  await settle();
  assert.deepEqual(audio.played, ['/clip-1'], 'the first clip started playing');
  assert.equal(room.player.busy(), true, 'another clip is still queued');
  assert.equal(room.startFreshConversation(), true);
  const stop = fetches.find((f) => f.url === '/voice/speak/stop');
  assert.ok(stop, 'the gateway is told the old voice is stale');
  assert.equal(JSON.parse(stop.init.body).session_id, oldSession, 'stopped for the old session, not the new one');
  assert.notEqual(store.rover_room_session, oldSession);
  assert.equal(room.player.busy(), false, 'queued clips from the old reply are dropped');
  assert.equal(audio.paused, 1, 'the clip that was playing is paused');
  assert.equal(room.speak.pending, 0);
});

test('/new drops a late /voice/speak response from the old conversation', async () => {
  const speech = deferred();
  const fetch = (url) => {
    if (url === '/voice/speak') return speech.promise;
    return Promise.resolve({ ok: true, json: () => Promise.resolve({ success: true }) });
  };
  const { room, audio } = boot({ fetch });
  room.speak.ask('Late old answer.');
  assert.equal(room.speak.pending, 1);
  room.startFreshConversation();
  assert.equal(room.speak.pending, 0, 'the new conversation owes no speech');
  speech.resolve({ json: () => Promise.resolve({ success: true, clips: [{ audio_url: '/old-clip' }] }) });
  await settle();
  assert.equal(room.speak.pending, 0, 'the late reply must not change the new pending count');
  assert.equal(room.player.busy(), false, 'no old clip is queued into the new conversation');
  assert.deepEqual(audio.played, []);
});

test('control: a restore that is not superseded still redraws the stored turns', async () => {
  const fetch = (url) => {
    if (String(url).indexOf('/conversation/') === 0) {
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({
          turns: [
            { role: 'user', text: 'kept question', run_id: '', ts: 1 },
            { role: 'assistant', text: 'kept answer', run_id: '', ts: 2 }
          ]
        })
      });
    }
    return Promise.reject(new Error('offline'));
  };
  const { room, thread } = boot({ fetch });
  room.restore();
  await settle();
  assert.equal(thread.querySelectorAll('.exchange').length, 1, 'the stored turn was drawn');
  assert.equal(byClass(thread, 'reply')[0].textContent, 'kept answer');
});

test('/new ignores a stored-conversation redraw that resolves after the fresh session started', async () => {
  const snap = deferred();
  const urls = [];
  const fetch = (url) => {
    urls.push(String(url));
    if (String(url).indexOf('/conversation/') === 0) return snap.promise;
    return Promise.reject(new Error('offline'));
  };
  const { room, thread, store } = boot({ fetch });
  const oldSession = store.rover_room_session;
  room.restore();
  assert.ok(urls.some((u) => u.indexOf('/conversation/' + oldSession) === 0), 'the old snapshot was requested');
  assert.equal(room.startFreshConversation(), true);
  snap.resolve({
    ok: true,
    json: () => Promise.resolve({
      turns: [
        { role: 'user', text: 'old question', run_id: '', ts: 1 },
        { role: 'assistant', text: 'old answer', run_id: '', ts: 2 }
      ]
    })
  });
  await settle();
  assert.equal(thread.querySelectorAll('.exchange').length, 0, 'old turns were not drawn into the new session');
  assert.ok(thread.querySelector('.hello'), 'only the fresh greeting is there');
});

/* ------------------------------------------- Esc, hints and stale menus --- */

test('Esc that closes the command list stops there and does not also reach the room', () => {
  const { room, dock, sayInput } = boot();
  room.installLineHelpers();
  const hint = dock.querySelector('.capture-hint');
  sayInput.value = '/';
  room.syncCapture();
  assert.equal(dock.querySelector('.slash-menu').hidden, false);
  let stopped = false;
  const e = {
    key: 'Escape',
    preventDefault() { e.defaultPrevented = true; },
    stopPropagation() { stopped = true; }
  };
  room.sayKeydown(e);
  assert.equal(e.defaultPrevented, true, 'the field keeps its own Escape');
  assert.equal(stopped, true, 'the same Escape must not bubble on to dismiss the brief or stop a turn');
  assert.equal(dock.querySelector('.slash-menu').hidden, true);
  assert.match(hint.textContent, /Start with "task:"/);
  const keydown = JS.slice(JS.indexOf('function sayKeydown(e)'), JS.indexOf('function submitLine(e)'));
  assert.ok(keydown.indexOf('e.stopPropagation') !== -1 && keydown.indexOf('e.stopPropagation') < keydown.indexOf('slashOpen = false'),
    'propagation stops in the slash Escape branch before the list closes');
});

test('/help replaces the command-list hint with the idle line', () => {
  const { room, dock, sayInput } = boot();
  room.installLineHelpers();
  const hint = dock.querySelector('.capture-hint');
  sayInput.value = '/h';
  room.syncCapture();
  assert.match(hint.textContent, /Enter runs \/help\. Tab completes/);
  room.runSlash('/help');
  assert.ok(!/Tab completes|Esc closes the list/.test(hint.textContent), 'the closed list no longer promises its keys: ' + hint.textContent);
  assert.match(hint.textContent, /Start with "task:"/);
});

test('New conversation from the palette clears a half-typed command list too', () => {
  const { room, dock, sayInput } = boot();
  room.installLineHelpers();
  sayInput.value = '/ex';
  room.syncCapture();
  assert.equal(dock.querySelector('.slash-menu').hidden, false);
  room.runPaletteAction('new');
  const menu = dock.querySelector('.slash-menu');
  assert.equal(menu.hidden, true, 'the old list is gone with the old conversation');
  assert.equal(menu.children.length, 0);
  sayInput.value = '/';
  room.syncCapture();
  const active = menu.querySelectorAll('.slash-item').filter((item) => /\bactive\b/.test(item.className));
  assert.equal(active.length, 1);
  assert.equal(active[0].getAttribute('data-command'), '/new', 'reopening starts fresh on the first match');
});

test('a question chip clears a half-typed command list before sending', async () => {
  const { room, dock, sayInput } = boot();
  room.installLineHelpers();
  sayInput.value = '/ex';
  room.syncCapture();
  assert.equal(dock.querySelector('.slash-menu').hidden, false);
  const chips = byClass(dock, 'quick-chips')[0].querySelectorAll('.quick-chip');
  chips[0].click();
  assert.equal(dock.querySelector('.slash-menu').hidden, true, 'no stale list survives the chip');
  assert.equal(sayInput.value, '');
  await settle();
});

test('/new resets the old turn footer: text, hover detail, tone and mood', () => {
  const { room, underEl, thread, store } = boot();
  room.applyRoomState({ name: 'Rover', resolved: { kind: 'cloud' }, brain: { kind: 'cloud' } });
  underEl.textContent = 'words leave this machine · 1.2s';
  underEl.title = 'old routing reason';
  underEl.setAttribute('data-tone', 'bad');
  assert.equal(room.startFreshConversation(), true);
  assert.equal(underEl.textContent, '', 'no telemetry from the old conversation');
  assert.equal(underEl.title, '', 'no old routing detail on hover');
  assert.equal(underEl.getAttribute('data-tone'), null);
  assert.notEqual(store.rover_room_session, undefined);

  room.applyRoomState({ name: 'Rover', resolved: { kind: 'stub' }, brain: { kind: 'stub' } });
  assert.match(underEl.textContent, /no model yet/);
  room.startFreshConversation();
  assert.match(underEl.textContent, /no model yet/, 'a fresh conversation still says there is no model');
  assert.equal(underEl.getAttribute('data-tone'), 'bad');
  assert.ok(thread.querySelector('.hello'));
});

test('a greeting drawn before onboarding state arrives picks up the companion name', async () => {
  const { room, thread } = boot();
  room.restore();
  await settle();
  const first = thread.querySelector('.hello');
  assert.ok(first, 'restore greeted the room');
  assert.equal(first.textContent, 'Ask me anything.');
  room.applyRoomState({ name: 'Nova', resolved: { kind: 'cloud' }, brain: { kind: 'cloud' } });
  const hello = thread.querySelector('.hello');
  assert.equal(hello.textContent, 'I am Nova. Ask me anything.', 'the late onboarding state renames the greeting');
  assert.equal(thread.querySelectorAll('.hello').length, 1, 'no second greeting is appended');
});

/* ------------------------------------------------------- /model switching */

const MODEL_CATALOG = {
  probe: true,
  count: 4,
  providers: [
    { provider: 'gemini', name: 'Gemini', model_count: 2 },
    { provider: 'pooled', name: 'Pooled', model_count: 2 }
  ],
  models: [
    { ref: 'pooled/pooled-deepseek', id: 'pooled-deepseek', provider: 'pooled', provider_name: 'Pooled', source: 'live', reachable: true, available: true, capabilities: { tools: 'yes' } },
    { ref: 'pooled/pooled-qwen', id: 'pooled-qwen', provider: 'pooled', provider_name: 'Pooled', source: 'live', reachable: false, available: true, capabilities: { tools: 'yes' } },
    { ref: 'gemini/models/gemini-2.5-flash', id: 'gemini-2.5-flash', provider: 'gemini', provider_name: 'Gemini', source: 'live', reachable: true, available: true, capabilities: { tools: 'yes' } },
    { ref: 'gemini/models/gemini-2.5-pro', id: 'gemini-2.5-pro', provider: 'gemini', provider_name: 'Gemini', source: 'live', reachable: true, available: true, capabilities: { tools: 'yes' } }
  ]
};

const MODEL_SELECTED = {
  version: 1,
  selections: { default: 'pooled/pooled-deepseek' },
  roles: ['default', 'reasoning', 'vision', 'coding', 'background', 'doctor', 'voice'],
  effective: {
    configured: { ref: 'pooled/pooled-deepseek' },
    answering: { ref: 'pooled/pooled-deepseek' },
    resolved: { kind: 'pooled', model: 'pooled/pooled-deepseek', provider: 'pooled', name: 'pooled-deepseek' },
    degraded: { active: false }
  }
};

const ROOM_STATE = {
  name: 'Rover',
  resolved: { kind: 'pooled', model: 'gemini/models/gemini-2.5-flash', provider: 'gemini' },
  answering: { ref: 'gemini/models/gemini-2.5-flash' },
  brain: { kind: 'pooled' },
  privacy: 'state privacy line',
  fix: '',
  degraded: { active: false }
};

const flushAll = async () => { for (let i = 0; i < 30; i += 1) await new Promise((r) => setTimeout(r, 0)); };

function modelBoot(over) {
  const o = over || {};
  const fetches = [];
  const fetch = (url, init) => {
    const u = String(url);
    const method = (init && init.method) || 'GET';
    const body = init && init.body ? JSON.parse(init.body) : null;
    fetches.push({ url: u, method, body, headers: (init && init.headers) || null });
    if (u.indexOf('/models/catalog') === 0) {
      if (o.catalogFail) return Promise.resolve({ ok: false, status: 500, json: () => Promise.resolve({}) });
      return Promise.resolve({ ok: true, json: () => Promise.resolve(o.catalog || MODEL_CATALOG) });
    }
    if (u === '/models/selected') return Promise.resolve({ ok: true, json: () => Promise.resolve(o.selected || MODEL_SELECTED) });
    if (u === '/models/select') {
      if (o.selectFail) return Promise.resolve({ ok: false, status: 400, json: () => Promise.resolve({ success: false, error: o.selectFail }) });
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({
          success: true,
          role: 'default',
          model: body && body.model,
          effective: (o.selected || MODEL_SELECTED).effective
        })
      });
    }
    if (u === '/api/v1/onboarding/state') {
      if (o.stateFail) return Promise.reject(new Error('offline'));
      return Promise.resolve({ ok: true, json: () => Promise.resolve(o.state || ROOM_STATE) });
    }
    return Promise.reject(new Error('offline'));
  };
  return Object.assign(boot({ fetch }), { fetches });
}

test('/model lists the available models, providers and current choice without calling a model', async () => {
  const { room, thread, sayInput, fetches } = modelBoot();
  room.runSlash('/model');
  await flushAll();
  const exchanges = thread.querySelectorAll('.exchange');
  assert.equal(exchanges.length, 1, '/model draws its own exchange');
  const reply = exchanges[0].querySelector('.reply').textContent;
  assert.match(reply, /4 models from 2 providers/);
  assert.match(reply, /Now answering: pooled\/pooled-deepseek/);
  assert.match(reply, /gemini \(2\)/);
  assert.match(reply, /pooled \(2\)/);
  assert.match(reply, /\/model <name> to switch/);
  const catalog = fetches.find((f) => f.url.indexOf('/models/catalog') === 0);
  assert.ok(catalog, 'the catalog was fetched');
  assert.match(catalog.url, /probe=true&refresh=true/);
  assert.ok(fetches.some((f) => f.url === '/models/selected'), 'the current choice was read');
  assert.equal(fetches.filter((f) => f.method === 'POST').length, 0, 'listing switches nothing');
  assert.ok(fetches.every((f) => f.url.indexOf('/models/') === 0 || f.url.indexOf('/api/v1/onboarding/') === 0),
    'no turn or model call was made');
  assert.equal(sayInput.value, '');
});

test('/model <name> switches the default model, saves it, and refreshes the room state', async () => {
  const { room, thread, sayInput, fetches, underEl } = modelBoot();
  room.runSlash('/model deepseek');
  await flushAll();
  const posts = fetches.filter((f) => f.url === '/models/select');
  assert.equal(posts.length, 1, 'one selection was saved');
  assert.equal(posts[0].method, 'POST');
  assert.deepEqual(posts[0].body, { role: 'default', model: 'pooled/pooled-deepseek' });
  assert.match(posts[0].headers['Content-Type'], /application\/json/);
  const reply = thread.querySelectorAll('.exchange')[0].querySelector('.reply').textContent;
  assert.match(reply, /Switched to pooled\/pooled-deepseek\. The next turn uses it\./);
  assert.ok(fetches.some((f) => f.url === '/api/v1/onboarding/state'), 'room state refreshed after the switch');
  assert.equal(underEl.title, 'state privacy line', 'applyRoomState ran on the fresh state');
  assert.equal(thread.querySelectorAll('.exchange').length, 1, 'only the command row, never a model turn');
  assert.equal(sayInput.value, '');
});

test('submitLine keeps the argument after the command word', async () => {
  const { room, sayInput, fetches } = modelBoot();
  sayInput.value = '/model gemini/models/gemini-2.5-flash';
  room.submitLine({ preventDefault() {} });
  await flushAll();
  const posts = fetches.filter((f) => f.url === '/models/select');
  assert.equal(posts.length, 1);
  assert.deepEqual(posts[0].body, { role: 'default', model: 'gemini/models/gemini-2.5-flash' });
  assert.equal(sayInput.value, '', 'the line is cleared');
});

test('/model matches a bare model id and reports an offline sibling in a provider listing', async () => {
  const fuzzy = modelBoot();
  fuzzy.room.runSlash('/model gemini-2.5-flash');
  await flushAll();
  let posts = fuzzy.fetches.filter((f) => f.url === '/models/select');
  assert.equal(posts.length, 1);
  assert.deepEqual(posts[0].body, { role: 'default', model: 'gemini/models/gemini-2.5-flash' });

  const listed = modelBoot();
  listed.room.runSlash('/model pooled');
  await flushAll();
  const reply = listed.thread.querySelectorAll('.exchange')[0].querySelector('.reply').textContent;
  assert.match(reply, /pooled has 2 models:/);
  assert.match(reply, /pooled\/pooled-deepseek/);
  assert.match(reply, /pooled\/pooled-qwen \(offline\)/);
  posts = listed.fetches.filter((f) => f.url === '/models/select');
  assert.equal(posts.length, 0, 'a provider listing with several models switches nothing');
});

test('a provider with a single model switches directly', async () => {
  const soloCatalog = {
    probe: true,
    count: 1,
    providers: [{ provider: 'solo', name: 'Solo', model_count: 1 }],
    models: [{ ref: 'solo/only-model', id: 'only-model', provider: 'solo', provider_name: 'Solo', source: 'live', reachable: true }]
  };
  const { room, fetches } = modelBoot({ catalog: soloCatalog });
  room.runSlash('/model solo');
  await flushAll();
  const posts = fetches.filter((f) => f.url === '/models/select');
  assert.equal(posts.length, 1);
  assert.deepEqual(posts[0].body, { role: 'default', model: 'solo/only-model' });
});

test('an ambiguous or unknown /model name lists choices and switches nothing', async () => {
  const ambiguous = modelBoot();
  ambiguous.room.runSlash('/model gemini-2.5');
  await flushAll();
  const text = ambiguous.thread.querySelectorAll('.exchange')[0].querySelector('.reply').textContent;
  assert.match(text, /Several models match "gemini-2.5"\. Pick one with the full name:/);
  assert.match(text, /gemini\/models\/gemini-2\.5-flash/);
  assert.match(text, /gemini\/models\/gemini-2\.5-pro/);
  assert.equal(ambiguous.fetches.filter((f) => f.url === '/models/select').length, 0);

  const unknown = modelBoot();
  unknown.room.runSlash('/model claude');
  await flushAll();
  const miss = unknown.thread.querySelectorAll('.exchange')[0].querySelector('.reply').textContent;
  assert.match(miss, /No available model matches "claude"\. Type \/model to see what is available\./);
  assert.equal(unknown.fetches.filter((f) => f.url === '/models/select').length, 0);
});

test('/model auto resets the default role to Auto', async () => {
  const { room, thread, fetches } = modelBoot();
  room.runSlash('/model auto');
  await flushAll();
  const posts = fetches.filter((f) => f.url === '/models/select');
  assert.equal(posts.length, 1);
  assert.deepEqual(posts[0].body, { role: 'default', model: 'auto' });
  const reply = thread.querySelectorAll('.exchange')[0].querySelector('.reply').textContent;
  assert.match(reply, /Switched to Auto \(best available model\)\. The next turn uses it\./);
});

test('/model reports a rejected selection and a failed catalog on the row instead of throwing', async () => {
  const rejected = modelBoot({ selectFail: 'model is not currently discoverable' });
  rejected.room.runSlash('/model gemini-2.5-flash');
  await flushAll();
  const reply = rejected.thread.querySelectorAll('.exchange')[0].querySelector('.reply').textContent;
  assert.match(reply, /Could not switch to gemini\/models\/gemini-2\.5-flash: model is not currently discoverable\./);
  assert.ok(!rejected.fetches.some((f) => f.url === '/api/v1/onboarding/state'),
    'a rejected switch does not pretend the room state changed');

  const offline = modelBoot({ catalogFail: true });
  offline.room.runSlash('/model deepseek');
  await flushAll();
  const failText = offline.thread.querySelectorAll('.exchange')[0].querySelector('.reply').textContent;
  assert.match(failText, /Could not load the model list\. Check that the gateway is running, then try \/model again\./);
});

