'use strict';
/**
 * Room quality-of-life: Copy / Ask again on answers, Save transcript in the
 * palette (Markdown download), Up-arrow recall of the last question, "/" to
 * focus the line and Esc to stop a running turn.
 *
 * The new controls are built by script so the page markup keeps its single
 * input; the behaviour runs in a small fake DOM with the real companion.js.
 *
 * Run: node --test tests/js/room-qol.test.js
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
    id: '',
    className: '',
    type: '',
    hidden: false,
    value: '',
    textContent: '',
    download: '',
    href: '',
    dataset: {},
    attrs: {},
    style: {},
    children: [],
    parentNode: null,
    listeners,
    setAttribute(name, value) { node.attrs[name] = String(value); },
    getAttribute(name) { return Object.prototype.hasOwnProperty.call(node.attrs, name) ? node.attrs[name] : null; },
    removeAttribute(name) { delete node.attrs[name]; },
    appendChild(child) { child.parentNode = node; node.children.push(child); return child; },
    removeChild(child) {
      const at = node.children.indexOf(child);
      if (at >= 0) node.children.splice(at, 1);
      child.parentNode = null;
      return child;
    },
    remove() { if (node.parentNode) node.parentNode.removeChild(node); },
    addEventListener(type, fn) { listeners[type] = fn; },
    click() { if (listeners.click) listeners.click({ preventDefault() {} }); },
    focus() { node.focused = true; },
    select() {},
    setSelectionRange() {},
    classList: { toggle() {}, contains() { return false; }, add() {}, remove() {} },
    querySelector(sel) { return node.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      if (String(sel).startsWith('.')) return byClass(node, String(sel).slice(1));
      return [];
    }
  };
  return node;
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

function boot() {
  const copied = [];
  const blobs = [];
  const clicked = [];
  const revoked = [];
  const rows = [];
  const body = makeNode('body');
  const sayInput = makeNode('input');
  sayInput.id = 'say';
  const paletteHost = makeNode('div');
  paletteHost.id = 'palette';
  const document = {
    body,
    createElement(tag) {
      const el = makeNode(tag);
      if (tag === 'a') {
        el.click = () => { clicked.push({ download: el.download, text: blobs.length ? blobs[blobs.length - 1].parts.join('') : '' }); };
      }
      return el;
    },
    querySelector(sel) {
      if (sel === '#palette') return paletteHost;
      if (sel === '#say') return sayInput;
      return null;
    },
    querySelectorAll(sel) { return sel === '#thread .exchange' ? rows : []; },
    execCommand() { return false; }
  };
  class FakeBlob {
    constructor(parts, opts) { this.parts = parts.map(String); this.type = opts && opts.type; blobs.push(this); }
  }
  const store = {};
  const sandbox = {
    window: { addEventListener() {} },
    document,
    location: { search: '' },
    localStorage: {
      getItem(key) { return Object.prototype.hasOwnProperty.call(store, key) ? store[key] : null; },
      setItem(key, value) { store[key] = String(value); }
    },
    navigator: { clipboard: { writeText(text) { copied.push(text); return Promise.resolve(); } } },
    URLSearchParams,
    URL: { createObjectURL() { return 'blob:test'; }, revokeObjectURL(url) { revoked.push(url); } },
    Blob: FakeBlob,
    fetch() { return Promise.reject(new Error('offline')); },
    console: { log() {}, warn() {}, error() {} }
  };
  vm.createContext(sandbox);
  vm.runInContext(JS, sandbox, { filename: 'companion.js' });
  return { room: sandbox.window.RoverRoom, rows, copied, blobs, clicked, revoked, sayInput };
}

const tick = () => new Promise((resolve) => setImmediate(resolve));

/* ------------------------------------------------------ source and markup */

test('the new controls are built by script: the page markup keeps one input and no tool bars', () => {
  assert.equal(HTML.split('<input').length - 1, 1, 'still exactly one input');
  for (const word of ['reply-tools', 'reply-tool', 'Ask again', 'Save transcript']) {
    assert.ok(!HTML.includes(word), 'not in markup: ' + word);
  }
  assert.equal(JS.split('setInterval(').length - 1, 0, 'no script-owned polling timer');
});

test('reply tools use textContent only and stay sentence case with plain styling', () => {
  const start = JS.indexOf('function replyTools(row) {');
  const end = JS.indexOf('function dropReplyTools(row) {', start);
  assert.ok(start !== -1 && end > start, 'replyTools sits before dropReplyTools');
  const block = JS.slice(start, end);
  assert.ok(block.includes('document.createElement("button")'));
  assert.ok(block.includes('type = "button"'));
  assert.ok(block.includes('"Copy"') && block.includes('"Copied"') && block.includes('"Ask again"'));
  assert.ok(!block.includes('innerHTML'), 'no markup injection');
  assert.ok(!block.includes('setInterval'));
  assert.ok(CSS.includes('.reply-tools {') && CSS.includes('.reply-tool {'));
  assert.ok(CSS.includes('min-height: 44px'), '44 px hit area on the tool buttons');
  assert.ok(CSS.includes('.exchange:not(:last-child) .reply-tool[data-act="again"] { display: none; }'),
    'Ask again only shows on the newest exchange');
  assert.ok(!/\.(reply-tools|reply-tool)[^{]*\{[^}]*text-transform\s*:\s*uppercase/.test(CSS));
  assert.ok(!/\.(reply-tools|reply-tool)[^{]*\{[^}]*border-radius\s*:\s*999/.test(CSS));
});

test('answer draws the tools for real answers only and drops them on quiet lines', () => {
  assert.ok(JS.includes('if (typeof replyTools === "function") replyTools(reply.parentNode);'));
  assert.ok(JS.includes('dropReplyTools(reply.parentNode)'));
});

/* ------------------------------------------------------------- behaviour */

test('Copy copies the answer text and confirms with Copied', async () => {
  const { room, copied } = boot();
  const row = turnRow('what failed?', 'The gateway restarted.\n\nVerified: port 8000 answers.');
  room.replyTools(row);
  const tools = row.querySelector('.reply-tools');
  assert.ok(tools, 'tool bar appended once');
  const buttons = tools.querySelectorAll('.reply-tool');
  assert.equal(buttons.length, 2);
  const copy = buttons[0];
  const again = buttons[1];
  assert.equal(copy.textContent, 'Copy');
  assert.equal(copy.getAttribute('data-act') || copy.dataset.act, 'copy');
  assert.equal(again.dataset.act, 'again');
  assert.equal(again.textContent, 'Ask again');

  copy.click();
  await tick();
  assert.equal(copied.length, 1);
  assert.match(copied[0], /gateway restarted/);
  assert.match(copied[0], /Verified: port 8000 answers/);
  assert.equal(copy.textContent, 'Copied');

  room.replyTools(row);
  assert.equal(row.querySelectorAll('.reply-tools').length, 1, 'drawing twice never duplicates the bar');
});

test('Ask again re-sends the question only when the room is idle and it is not a capture command', () => {
  const start = JS.indexOf('function replyTools(row) {');
  const end = JS.indexOf('function dropReplyTools(row) {', start);
  const block = JS.slice(start, end);
  const again = block.slice(block.indexOf('again.addEventListener'));
  assert.ok(again.includes('if (busy) return;'));
  assert.ok(again.includes('row.querySelector(".said")'));
  assert.ok(again.includes('captureKind(text)'));
  assert.ok(again.includes('say(text)'));
});

test('dropReplyTools removes the bar when a line turns into a quiet note', () => {
  const { room } = boot();
  const row = turnRow('q', 'a');
  room.replyTools(row);
  assert.ok(row.querySelector('.reply-tools'));
  room.dropReplyTools(row);
  assert.equal(row.querySelector('.reply-tools'), null);
});

test('conversationMarkdown exports the whole thread as plain Markdown', () => {
  const { room, rows } = boot();
  rows.push(turnRow('first question', 'first answer'));
  rows.push(turnRow('second | question', 'answer with **stars** kept as text'));
  const md = room.conversationMarkdown();
  assert.match(md, /^# Rover conversation\n/);
  assert.match(md, /\*\*You:\*\*\n\nfirst question/);
  assert.match(md, /\*\*Rover:\*\*\n\nfirst answer/);
  assert.match(md, /second \| question/);
  assert.match(md, /answer with \*\*stars\*\* kept as text/);
  assert.ok(md.endsWith('\n'), 'ends with a newline');
});

test('exportConversation downloads a dated .md file and revokes the URL', () => {
  const { room, rows, clicked, revoked } = boot();
  rows.push(turnRow('hello', 'hi there'));
  const filename = room.exportConversation();
  assert.match(filename, /^rover-conversation-\d{4}-\d{2}-\d{2}\.md$/);
  assert.equal(clicked.length, 1);
  assert.equal(clicked[0].download, filename);
  assert.match(clicked[0].text, /\*\*You:\*\*\n\nhello/);
  assert.match(clicked[0].text, /\*\*Rover:\*\*\n\nhi there/);
  assert.deepEqual(revoked, ['blob:test']);
});

test('the palette lists Save transcript as an action row after the destinations', async () => {
  const { room, rows, clicked } = boot();
  rows.push(turnRow('q', 'a'));
  const items = room.paletteItems();
  assert.equal(items[0].name, 'Control room', 'destinations stay first');
  const actions = Array.from(items.filter((it) => it.action));
  assert.deepEqual(actions.map((a) => a.name), ['Save transcript', 'New conversation']);
  const last = actions[1];
  assert.ok(!last.href, 'an action row has no destination');
  assert.equal(actions[0].action, 'export');
  room.runPaletteAction('export');
  assert.equal(clicked.length, 1, 'the palette action runs the export');
  assert.match(clicked[0].text, /\*\*You:\*\*\n\nq/);
});

test('the palette draws actions as buttons and keeps destination rows as links', () => {
  const start = JS.indexOf('function renderPalette(query) {');
  const end = JS.indexOf('function paletteMove(delta) {', start);
  const block = JS.slice(start, end);
  assert.ok(block.includes('it.action'));
  assert.ok(block.includes('<button type="button" class="'));
  assert.ok(block.includes('data-action="'));
  assert.ok(block.includes('<a class="'), 'links unchanged');
  assert.ok(JS.includes('it.getAttribute("data-action")') && JS.includes('runPaletteAction'), 'Enter runs actions');
  assert.ok(JS.includes('$("#paletteList").addEventListener("click"'), 'clicking an action button runs it');
});

/* ------------------------------------------------------------- keyboard */

test('slash focuses the line from outside a field, Esc stops a running turn, Up recalls the last question', () => {
  assert.ok(JS.includes('var lastSaid = "";'));
  assert.ok(JS.includes('lastSaid = String(text);'), 'say() remembers what was asked');
  const keys = JS.slice(JS.indexOf('window.addEventListener("keydown"'), JS.indexOf('window.RoverRoom = {'));
  assert.ok(keys.includes('e.key === "/"') && keys.includes('$("#say").focus()'));
  assert.ok(keys.includes('!typing') && keys.includes('!open && !$("#systems").open'), 'never steals a key from a field or a dialog');
  assert.ok(keys.indexOf('$("#systems").open') < keys.indexOf('if (busy) { e.preventDefault(); stop(); return; }'),
    'dialogs close before Esc stops the turn');
  assert.ok(JS.includes('if (e.key !== "ArrowUp" || e.ctrlKey || e.metaKey || e.altKey) return;'));
  assert.ok(JS.includes('input.value = lastSaid;'));
});

function balanced(name) {
  const start = JS.indexOf('function ' + name + '(');
  assert.ok(start !== -1, name + ' exists');
  let depth = 0;
  for (let i = JS.indexOf('{', start); i < JS.length; i += 1) {
    if (JS[i] === '{') depth += 1;
    else if (JS[i] === '}') { depth -= 1; if (depth === 0) return JS.slice(start, i + 1); }
  }
  throw new Error('unbalanced ' + name);
}

test('closing the palette before its open timer fires never moves focus into the hidden box', () => {
  const box = { calls: 0, focus() { this.calls += 1; } };
  let pending = null;
  const host = {
    open: false,
    classList: { toggle(cls, on) { host.open = !!on; }, contains(cls) { return cls === 'open' && host.open; } },
    setAttribute() {}
  };
  const sandbox = {
    $: (sel) => sel === '#palette' ? host : null,
    document: { activeElement: null },
    renderPalette() {},
    paletteInput() { return box; },
    setTimeout(fn) { pending = fn; },
    clearTimeout() {}
  };
  vm.createContext(sandbox);
  vm.runInContext('var paletteReturn = null;\n' + balanced('showPalette') + '\nshowPalette(true); showPalette(false);', sandbox);
  pending();
  assert.equal(box.calls, 0, 'a palette closed before its timer fired does not steal focus');
  vm.runInContext('showPalette(true);', sandbox);
  pending();
  assert.equal(box.calls, 1, 'a palette left open still focuses its field');
});

