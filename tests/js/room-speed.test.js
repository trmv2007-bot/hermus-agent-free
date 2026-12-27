'use strict';
/**
 * Speaking speed in the Room: a script-built speed row in Diagnostics (so the
 * page keeps its single input line), posting to POST /voice/prefs and painting
 * the saved rate from /voice/live/status.
 *
 * Run: node --test tests/js/room-speed.test.js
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
    disabled: false,
    value: '',
    textContent: '',
    title: '',
    dataset: {},
    attrs: {},
    style: {},
    children: [],
    parentNode: null,
    listeners,
    get firstChild() { return node.children[0] || null; },
    setAttribute(name, value) { node.attrs[name] = String(value); },
    getAttribute(name) { return Object.prototype.hasOwnProperty.call(node.attrs, name) ? node.attrs[name] : null; },
    removeAttribute(name) { delete node.attrs[name]; },
    appendChild(child) { child.parentNode = node; node.children.push(child); return child; },
    insertBefore(child, ref) {
      child.parentNode = node;
      const at = ref ? node.children.indexOf(ref) : -1;
      if (at >= 0) node.children.splice(at, 0, child); else node.children.push(child);
      return child;
    },
    removeChild(child) {
      const at = node.children.indexOf(child);
      if (at >= 0) node.children.splice(at, 1);
      child.parentNode = null;
      return child;
    },
    addEventListener(type, fn) { listeners[type] = fn; },
    click() { if (listeners.click) listeners.click({ preventDefault() {} }); },
    focus() { node.focused = true; },
    classList: { toggle() {}, contains() { return false; }, add() {}, remove() {} },
    querySelector(sel) { return node.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      if (String(sel).startsWith('.')) return byClass(node, String(sel).slice(1));
      return [];
    }
  };
  return node;
}

function boot() {
  const calls = [];
  let responder = () => ({ ok: true, prefs: { rate: 206 } });
  const body = makeNode('body');
  const sayInput = makeNode('input');
  sayInput.id = 'say';
  const voicePicker = makeNode('div');
  voicePicker.id = 'voicePicker';
  voicePicker.hidden = true;
  const note = makeNode('p');
  note.textContent = 'A local neural voice, downloaded only when you ask.';
  voicePicker.appendChild(note);
  const document = {
    body,
    createElement(tag) { return makeNode(tag); },
    querySelector(sel) {
      if (sel === '#say') return sayInput;
      if (sel === '#voicePicker') return voicePicker;
      return null;
    },
    querySelectorAll() { return []; }
  };
  const sandbox = {
    window: { addEventListener() {} },
    document,
    location: { search: '' },
    localStorage: { getItem() { return null; }, setItem() {} },
    navigator: {},
    URLSearchParams,
    fetch(url, opts) {
      calls.push({ url: String(url), opts: opts || {} });
      return Promise.resolve({ json: () => Promise.resolve(responder(url, opts)) });
    },
    console: { log() {}, warn() {}, error() {} }
  };
  vm.createContext(sandbox);
  vm.runInContext(JS, sandbox, { filename: 'companion.js' });
  return {
    room: sandbox.window.RoverRoom,
    voicePicker,
    calls,
    setResponder(fn) { responder = fn; }
  };
}

const tick = () => new Promise((resolve) => setImmediate(resolve));

/* ------------------------------------------------------ source and markup */

test('the speed control is built by script: markup keeps one input and no speed row', () => {
  assert.equal(HTML.split('<input').length - 1, 1, 'still exactly one input');
  assert.ok(!HTML.includes('speed-row') && !HTML.includes('speed-btn'));
  assert.ok(JS.includes('fetch("/voice/prefs"'));
  assert.ok(JS.includes('installSpeedRow();'));
  assert.ok(JS.includes('voice.rate = Number(body && body.rate)'));
  assert.equal(JS.split('setInterval(').length - 1, 0, 'no polling timer');
  assert.ok(CSS.includes('.speed-row .speed-btn'));
  assert.ok(CSS.includes('[aria-pressed="true"]'));
});

/* ------------------------------------------------------------- behaviour */

test('installSpeedRow builds one speed row with the four rates, 1x pressed at 165', () => {
  const { room, voicePicker } = boot();
  const row = room.installSpeedRow();
  assert.ok(row);
  assert.equal(voicePicker.firstChild, row, 'the row comes before the voice list');
  assert.equal(voicePicker.querySelectorAll('.speed-row').length, 1);

  const label = row.querySelector('.speed-label');
  assert.equal(label.textContent, 'Speaking speed');
  assert.equal(row.getAttribute('role'), 'group');
  assert.equal(row.getAttribute('aria-label'), 'Speaking speed');

  const buttons = row.querySelectorAll('.speed-btn');
  assert.deepEqual(buttons.map((b) => b.textContent), ['0.8×', '1×', '1.25×', '1.5×']);
  assert.deepEqual(buttons.map((b) => b.getAttribute('data-rate')), ['132', '165', '206', '248']);
  assert.deepEqual(buttons.map((b) => b.getAttribute('aria-pressed')), ['false', 'true', 'false', 'false']);
  buttons.forEach((b) => assert.equal(b.type, 'button'));

  room.installSpeedRow();
  assert.equal(voicePicker.querySelectorAll('.speed-row').length, 1, 'never duplicates the row');
});

test('clicking a speed posts the rate and paints the saved one', async () => {
  const { room, voicePicker, calls, setResponder } = boot();
  room.installSpeedRow();
  setResponder((url, opts) => {
    assert.equal(url, '/voice/prefs');
    assert.equal(opts.method, 'POST');
    return { ok: true, prefs: JSON.parse(opts.body) };
  });
  const buttons = voicePicker.querySelectorAll('.speed-btn');
  buttons[2].click();
  assert.ok(buttons.every((b) => b.disabled), 'buttons wait while saving');
  await tick();
  assert.equal(calls.length, 1);
  assert.deepEqual(JSON.parse(calls[0].opts.body), { rate: 206 });
  assert.deepEqual(buttons.map((b) => b.getAttribute('aria-pressed')), ['false', 'false', 'true', 'false']);
  assert.ok(buttons.every((b) => !b.disabled), 'buttons come back');
  const status = voicePicker.querySelector('.speed-status');
  assert.equal(status.textContent, '');
});

test('a refused rate keeps the old pressed button and says so', async () => {
  const { room, voicePicker, setResponder } = boot();
  room.installSpeedRow();
  setResponder(() => ({ ok: false, error: 'rate must be a number' }));
  const buttons = voicePicker.querySelectorAll('.speed-btn');
  buttons[0].click();
  await tick();
  assert.deepEqual(buttons.map((b) => b.getAttribute('aria-pressed')), ['false', 'true', 'false', 'false']);
  assert.equal(voicePicker.querySelector('.speed-status').textContent, 'rate must be a number');
  assert.ok(buttons.every((b) => !b.disabled));
});

test('a clamped rate from the server becomes the pressed button', async () => {
  const { room, voicePicker, setResponder } = boot();
  room.installSpeedRow();
  setResponder(() => ({ ok: true, prefs: { rate: 320 } }));
  voicePicker.querySelectorAll('.speed-btn')[3].click();
  await tick();
  assert.deepEqual(voicePicker.querySelectorAll('.speed-btn').map((b) => b.getAttribute('aria-pressed')),
    ['false', 'false', 'false', 'false'], '320 is none of the preset buttons');
});

test('voiceSpeeds maps 1x to Piper default 165', () => {
  const { room } = boot();
  const one = room.voiceSpeeds.find((s) => s.label === '1×');
  assert.equal(one.rate, 165);
  const rates = Array.from(room.voiceSpeeds, (s) => s.rate);
  assert.deepEqual(rates, [132, 165, 206, 248], 'slowest first');
});
