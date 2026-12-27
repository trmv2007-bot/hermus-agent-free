'use strict';
/**
 * The room's setup card (roadmap item 8: it answers on day one) -- source
 * contract plus behaviour in a small fake DOM.
 *
 * A person whose machine has no model yet gets one quiet card: use a local
 * model on this machine, or paste a free key. The shipped markup carries one
 * static input and no "survey", "verdict" or "capture" copy; the key field is
 * built by script as a password field; preparation is polled with a bounded
 * setTimeout chain (no interval) only while the installer is running; the key
 * is never logged, echoed or left in the field; and "Not now" only hides the
 * card for this page.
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

function setupBlock() {
  const start = JS.indexOf('/* ----------------------------------------------------------------- setup */');
  const end = JS.indexOf('/* -------------------------------------------------------------- the survey */', start);
  assert.ok(start !== -1 && end > start, 'the setup block is present');
  return JS.slice(start, end);
}

function setupMarkup() {
  const start = HTML.indexOf('id="setupCard"');
  const end = HTML.indexOf('</section>', start);
  assert.ok(start !== -1 && end > start, 'the setup card slot is present');
  return HTML.slice(HTML.lastIndexOf('<section', start), end + '</section>'.length);
}

function stubState(overrides) {
  return Object.assign(
    {
      name: 'Rover',
      resolved: { kind: 'stub', model: 'mock/mock' },
      brain: { kind: 'stub' },
      detection: { ollama: { installed: true, serving: false } },
      smallest_model: 'llama3.2:1b',
      free_key_options: [
        {
          provider: 'mistral',
          label: 'Mistral',
          model: 'mistral/devstral',
          env_key: 'MISTRAL_API_KEY',
          url: 'https://console.mistral.ai/api-keys',
          configured: true
        },
        {
          provider: 'groq',
          label: 'Groq',
          model: 'groq/llama-3.1-8b',
          env_key: 'GROQ_API_KEY',
          url: 'https://console.groq.com/keys',
          configured: false
        },
        {
          provider: 'gemini',
          label: 'Google Gemini',
          model: 'gemini/flash',
          env_key: 'GEMINI_API_KEY',
          url: 'https://aistudio.google.com/apikey',
          configured: false
        }
      ],
      free_keys: { mistral: true, groq: false, gemini: false }
    },
    overrides || {}
  );
}

function localState(overrides) {
  return Object.assign(
    {
      name: 'Rover',
      resolved: { kind: 'local', model: 'ollama/llama3.2:1b' },
      brain: { kind: 'local', model: 'ollama/llama3.2:1b' },
      answering: { ref: 'ollama/llama3.2:1b' },
      detection: { ollama: { installed: true, serving: true } }
    },
    overrides || {}
  );
}

/* --------------------------------------------------------------- fake DOM */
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
    appendChild(child) {
      child.parentNode = this;
      this.children.push(child);
      return child;
    },
    insertBefore(child, ref) {
      const at = this.children.indexOf(ref);
      child.parentNode = this;
      if (at < 0) this.children.push(child);
      else this.children.splice(at, 0, child);
      return child;
    },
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
      const want = sel.toUpperCase();
      const out = [];
      (function walk(current) {
        current.children.forEach((child) => {
          if (child.tagName === want) out.push(child);
          walk(child);
        });
      })(this);
      return out;
    }
  };
  return node;
}

function boot(options) {
  const opts = options || {};
  const all = [];
  const prebuilt = {};
  function slot(tag, id, extra) {
    const node = makeNode(tag);
    node.id = id;
    if (extra) Object.assign(node, extra);
    all.push(node);
    prebuilt[id] = node;
    return node;
  }
  slot('section', 'setupCard', { hidden: true });
  slot('div', 'setupBody');
  slot('div', 'setupActions');
  slot('p', 'setupStatus', { hidden: true });
  slot('span', 'roomName');
  slot('p', 'under');
  slot('div', 'being');
  slot('div', 'homeNotice', { hidden: true });
  slot('div', 'thread');
  slot('span', 'modelBadge', { hidden: true });
  slot('span', 'modelBadgeName');
  slot('span', 'modelBadgeKind');

  const calls = [];
  const timers = [];
  const logs = [];
  const body = {
    attrs: {},
    setAttribute(name, value) { this.attrs[name] = String(value); },
    getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attrs, name) ? this.attrs[name] : null; },
    removeAttribute(name) { delete this.attrs[name]; }
  };
  const document = {
    readyState: 'complete',
    title: '',
    body,
    createElement(tag) { const node = makeNode(tag); all.push(node); return node; },
    querySelector(sel) {
      if (sel.startsWith('#') && sel.indexOf(' ') === -1) {
        const id = sel.slice(1);
        if (prebuilt[id]) return prebuilt[id];
        return all.find((node) => node.id === id) || null;
      }
      return null;
    },
    querySelectorAll() { return []; }
  };

  const store = {};
  const sandbox = {
    window: { addEventListener() {} },
    document,
    location: { search: '' },
    localStorage: {
      getItem(key) { return Object.prototype.hasOwnProperty.call(store, key) ? store[key] : null; },
      setItem(key, value) { store[key] = String(value); }
    },
    URLSearchParams,
    setTimeout(fn, ms) { timers.push({ fn, ms }); return timers.length; },
    clearTimeout() {},
    fetch(url, init) {
      calls.push({ url: String(url), init: init || {} });
      if (opts.respond) return opts.respond(String(url), init || {});
      return Promise.reject(new Error('offline'));
    },
    console: {
      log(...a) { logs.push(['log', ...a]); },
      warn(...a) { logs.push(['warn', ...a]); },
      error(...a) { logs.push(['error', ...a]); }
    }
  };
  vm.createContext(sandbox);
  vm.runInContext(JS, sandbox, { filename: 'companion.js' });
  return { room: sandbox.window.RoverRoom, all, calls, timers, logs, prebuilt, body };
}

function jsonResponse(body, status) {
  const code = status || 200;
  return Promise.resolve({
    ok: code >= 200 && code < 300,
    status: code,
    json() { return Promise.resolve(body); }
  });
}

async function flush(times) {
  const count = times || 6;
  for (let i = 0; i < count; i += 1) await new Promise((resolve) => setImmediate(resolve));
}

function tick(timers) {
  const timer = timers.shift();
  assert.ok(timer, 'a timer was scheduled');
  timer.fn();
  return timer;
}

/* ------------------------------------------------------ source contract */
test('the room markup keeps one input and gains one hidden setup slot with none of the banned words', () => {
  assert.equal(HTML.split('<input').length - 1, 1);
  assert.doesNotMatch(HTML, /<textarea/i);
  assert.doesNotMatch(HTML, /survey/i);
  assert.doesNotMatch(HTML, /verdict/i);
  assert.doesNotMatch(HTML, /capture/i);
  const card = setupMarkup();
  assert.ok(/<section class="setup" id="setupCard"[^>]*hidden/.test(card), 'the card ships hidden');
  for (const id of ['setupTitle', 'setupLead', 'setupBody', 'setupActions', 'setupStatus']) {
    assert.ok(card.includes(`id="${id}"`), id);
  }
  assert.ok(card.includes('aria-labelledby="setupTitle"'));
  assert.ok(card.includes('role="status"'));
  assert.ok(!card.includes('<input'), 'the key field is built by script, never in markup');
  assert.ok(!card.includes('<textarea'));
  assert.ok(!card.includes('<button'), 'actions are created by script');
  assert.ok(HTML.indexOf('id="setupCard"') > HTML.indexOf('id="briefCard"'), 'after the brief slot');
  assert.ok(HTML.indexOf('id="setupCard"') < HTML.indexOf('id="being"'), 'at the top of the stage');
});

test('the setup block never uses an interval, markup strings, logging or a hardcoded token', () => {
  assert.equal(JS.split('setInterval(').length - 1, 0);
  const block = setupBlock();
  assert.ok(!block.includes('setInterval'));
  assert.ok(!block.includes('innerHTML'));
  assert.ok(!block.includes('insertAdjacentHTML'));
  assert.ok(!block.includes('console.'), 'nothing about a key or a choice is logged');
  assert.ok(!block.includes('X-Rover-Token'), 'the token travels through headers(), never hardcoded');
  assert.ok(!block.includes('?token='));
  assert.ok(!block.includes('showModal'));
  assert.ok(!block.includes('role="dialog"'));
  assert.ok(!block.includes('localStorage'), 'the key is never written to browser storage');
  assert.ok(block.includes('var SETUP_POLL_MS = 2000;'));
  assert.ok(block.includes('var SETUP_POLL_LIMIT = 120;'));
  assert.ok(block.includes('if (tries >= SETUP_POLL_LIMIT)'));
  assert.equal(block.split('setTimeout(').length - 1, 1, 'one bounded timed chain, nothing else');
  assert.ok(block.includes('headers: headers({ "Content-Type": "application/json" })'));
  assert.ok(block.includes('body: JSON.stringify(payload)'));
  assert.ok(block.includes('field.type = "password";'));
  assert.ok(block.includes('document.createElement("input")'));
  assert.ok(block.includes('link.rel = "noopener";'));
  assert.ok(block.includes('/^https?:\\/\\//i.test(url)'), 'only http(s) links are followed');
  // The setup block sits before the survey and brief slices, so neither of
  // their zero-timer pins is weakened.
  const surveyStart = JS.indexOf('/* -------------------------------------------------------------- the survey */');
  const briefStart = JS.indexOf('/* ---------------------------------------------------------------- the brief */');
  const bootStart = JS.indexOf('window.addEventListener("DOMContentLoaded"');
  const surveySlice = JS.slice(surveyStart, briefStart);
  const briefSlice = JS.slice(briefStart, bootStart);
  assert.ok(!surveySlice.includes('SETUP_CHOICE_URL'));
  assert.ok(!briefSlice.includes('SETUP_CHOICE_URL'));
  assert.ok(!briefSlice.includes('setTimeout'));
  assert.ok(!surveySlice.includes('setTimeout'));
  assert.ok(JS.includes('renderSetup: renderSetup'));
  assert.ok(JS.includes('applyRoomState: applyRoomState'));
});

test('the setup card is plain: hairline surfaces, sentence case, 44px targets on phones', () => {
  for (const sel of [
    '.setup {',
    '.setup[hidden] { display: none; }',
    '.setup-title {',
    '.setup-lead {',
    '.setup-note {',
    '.setup-section + .setup-section {',
    '.setup-providers {',
    '.setup-keyrow input {',
    '.setup-link {',
    '.setup-actions {',
    '.setup-status {',
    '.setup-status[hidden] { display: none; }',
    '.setup-status[data-tone="bad"] { color: var(--bad); }'
  ]) {
    assert.ok(CSS.includes(sel), sel);
  }
  assert.ok(CSS.includes('body[data-setup="open"] .being { display: none; }'), 'the character steps aside while the card is open');
  assert.ok(!/\.setup[^{]*\{[^}]*text-transform\s*:\s*uppercase/.test(CSS));
  assert.ok(!/\.setup[^{]*\{[^}]*border-radius\s*:\s*999/.test(CSS));
  assert.ok(!/\.setup[^{]*\{[^}]*box-shadow/.test(CSS), 'no glow on the setup card');
  const phone = CSS.slice(CSS.indexOf('@media (max-width: 560px)', CSS.indexOf('.setup-status[data-tone="bad"]')));
  assert.ok(phone.includes('.setup button,'));
  assert.ok(phone.includes('min-height: 44px;'));
  assert.ok(phone.includes('.setup-keyrow input { font-size: 16px; }'));
});

/* --------------------------------------------- behaviour (fake DOM, vm) */
test('the card stays hidden and builds nothing when a model already answers', () => {
  const { room, all, body } = boot({});
  room.renderSetup(localState());
  assert.equal(all.find((n) => n.id === 'setupCard').hidden, true);
  assert.equal(body.attrs['data-setup'], undefined, 'the character stays on screen');
  assert.equal(all.filter((n) => n.id === 'setupLocal').length, 0);
  assert.equal(all.filter((n) => n.tagName === 'INPUT').length, 0);
});

test('a stub shows the card with the local model, its size, and the key choices from state', () => {
  const { room, all, body } = boot({});
  room.renderSetup(stubState());
  assert.equal(all.find((n) => n.id === 'setupCard').hidden, false);
  assert.equal(body.attrs['data-setup'], 'open', 'the character steps aside for the card');

  const local = all.find((n) => n.id === 'setupLocal');
  assert.equal(local.textContent, 'Use a local model');
  const note = all.find((n) => n.id === 'setupLocalNote');
  assert.equal(note.textContent, 'llama3.2:1b downloads once, about 1.3 GB.');

  const chips = all.filter((n) => n.className === 'setup-provider');
  assert.deepEqual(chips.map((c) => c.textContent), ['Mistral (saved)', 'Groq', 'Google Gemini']);
  assert.equal(chips[0].attrs['aria-pressed'], 'true');
  assert.equal(chips[1].attrs['aria-pressed'], 'false');

  const link = all.find((n) => n.id === 'setupKeyLink');
  assert.equal(link.href, 'https://console.mistral.ai/api-keys');
  assert.equal(link.textContent, 'Get a free Mistral key');
  assert.equal(link.target, '_blank');
  assert.equal(link.rel, 'noopener');

  const field = all.find((n) => n.id === 'setupKey');
  assert.equal(field.tagName, 'INPUT');
  assert.equal(field.type, 'password');
  assert.equal(field.autocomplete, 'off');
  assert.equal(all.filter((n) => n.tagName === 'INPUT').length, 1, 'one key field, built by script');

  assert.equal(all.find((n) => n.id === 'setupCheck').textContent, 'Check again');
  assert.equal(all.find((n) => n.id === 'setupLater').textContent, 'Not now');

  // Choosing another provider moves the pressed state and the key page.
  chips[1].click();
  assert.equal(chips[1].attrs['aria-pressed'], 'true');
  assert.equal(chips[0].attrs['aria-pressed'], 'false');
  assert.equal(link.href, 'https://console.groq.com/keys');
  assert.equal(link.textContent, 'Get a free Groq key');
});

test('an unsafe provider url is never put on the link', () => {
  const state = stubState({
    free_key_options: [
      { provider: 'bad', label: 'Bad', url: 'javascript:alert(1)', configured: false }
    ]
  });
  const { room, all } = boot({});
  room.renderSetup(state);
  const link = all.find((n) => n.id === 'setupKeyLink');
  assert.equal(link.href, undefined);
  assert.equal(link.attrs.href, undefined);
  assert.equal(link.textContent, 'Get a free Bad key');
});

test('pure helpers: the local payload asks to install only when Ollama is not serving', () => {
  const { room } = boot({});
  assert.deepEqual(JSON.parse(JSON.stringify(room.localChoicePayload(stubState()))), { choice: 'local', allow_install: true });
  const serving = stubState({ detection: { ollama: { installed: true, serving: true } } });
  assert.deepEqual(JSON.parse(JSON.stringify(room.localChoicePayload(serving))), { choice: 'local' });
  assert.deepEqual(JSON.parse(JSON.stringify(room.setupKeyPayload('groq', '  abc  '))), { choice: 'freekey', provider: 'groq', key: 'abc' });
  assert.equal(room.safeSetupText('bad key secret123 rejected', 'secret123'), 'bad key [hidden] rejected');
  assert.equal(room.safeSetupText('no key problem', ''), 'no key problem');
});

test('no model yet: choosing local asks for the local rung, polls once per tick, then hides on a real local state', async () => {
  const state = stubState();
  const { room, all, calls, timers, logs, body } = boot({
    respond: (url, init) => {
      if (url === '/api/v1/onboarding/brain' && init.method === 'POST') {
        return jsonResponse({
          ok: false,
          error: 'no local model answered yet',
          fix: 'pull the smallest model',
          prepare: { phase: 'running', detail: 'pulling llama3.2:1b (about 1.3 GB, once)' }
        });
      }
      if (url === '/api/v1/onboarding/prepare/status') {
        const statusCalls = calls.filter((c) => c.url === '/api/v1/onboarding/prepare/status').length;
        if (statusCalls < 3) {
          return jsonResponse({ phase: 'running', detail: 'pulling llama3.2:1b', done: false, ok: false });
        }
        return jsonResponse({ phase: 'done', detail: 'llama3.2:1b is ready', done: true, ok: true });
      }
      if (url === '/api/v1/onboarding/state') return jsonResponse(localState());
      return jsonResponse({});
    }
  });
  room.renderSetup(state);
  const card = all.find((n) => n.id === 'setupCard');
  const local = all.find((n) => n.id === 'setupLocal');
  const status = all.find((n) => n.id === 'setupStatus');

  local.click();
  await flush();
  const post = calls.find((c) => c.url === '/api/v1/onboarding/brain');
  assert.ok(post, 'a choice was posted');
  assert.equal(post.init.method, 'POST');
  assert.deepEqual(JSON.parse(post.init.body), { choice: 'local', allow_install: true });
  assert.equal(post.init.headers['Content-Type'], 'application/json');
  assert.equal(status.hidden, false);
  assert.ok(status.textContent.includes('pulling llama3.2:1b'));
  assert.equal(local.disabled, true, 'controls wait while preparing');
  assert.equal(timers.length, 1);
  assert.equal(timers[0].ms, 2000);

  tick(timers);
  await flush();
  assert.equal(calls.filter((c) => c.url === '/api/v1/onboarding/prepare/status').length, 1);
  assert.equal(timers.length, 1, 'still running: one more bounded wait');

  tick(timers);
  await flush();
  assert.equal(calls.filter((c) => c.url === '/api/v1/onboarding/prepare/status').length, 2);
  assert.equal(timers.length, 1);

  tick(timers);
  await flush();
  assert.equal(calls.filter((c) => c.url === '/api/v1/onboarding/prepare/status').length, 3);
  assert.equal(timers.length, 0, 'done stops the chain');
  const stateCall = calls.find((c) => c.url === '/api/v1/onboarding/state');
  assert.ok(stateCall, 'the room re-read the state after a real answer');
  assert.equal(stateCall.init.method, undefined, 'plain GET');
  assert.equal(card.hidden, true, 'card hides once a local model answers');
  assert.equal(body.attrs['data-setup'], undefined, 'the character comes back');
  assert.equal(status.hidden, true);
  assert.equal(all.find((n) => n.id === 'under').textContent, 'answered on this machine');
  assert.equal(logs.length, 0, 'nothing was logged');
});

test('a serving Ollama asks for local without an install flag, and success hides the card', async () => {
  const state = stubState({ detection: { ollama: { installed: true, serving: true } } });
  const { room, all, calls, timers } = boot({
    respond: (url, init) => {
      if (url === '/api/v1/onboarding/brain' && init.method === 'POST') {
        return jsonResponse({ ok: true, brain: { kind: 'local', model: 'ollama/llama3.2:1b' } });
      }
      if (url === '/api/v1/onboarding/state') return jsonResponse(localState());
      return jsonResponse({});
    }
  });
  room.renderSetup(state);
  all.find((n) => n.id === 'setupLocal').click();
  await flush();
  const post = calls.find((c) => c.url === '/api/v1/onboarding/brain');
  assert.deepEqual(JSON.parse(post.init.body), { choice: 'local' });
  assert.equal(timers.length, 0, 'a saved local choice needs no poll');
  assert.equal(all.find((n) => n.id === 'setupCard').hidden, true);
});

test('needs_install stops the poll, shows the fix line, and Check again re-reads the state', async () => {
  let serving = false;
  const state = stubState();
  const { room, all, calls, timers } = boot({
    respond: (url, init) => {
      if (url === '/api/v1/onboarding/brain' && init.method === 'POST') {
        return jsonResponse({
          ok: false,
          error: 'no local model answered yet',
          prepare: { phase: 'running', detail: 'checking your machine' }
        });
      }
      if (url === '/api/v1/onboarding/prepare/status') {
        return jsonResponse({
          phase: 'needs_install',
          detail: 'Ollama is not installed. Install it from https://ollama.com/download, then press Check again.',
          done: true,
          ok: false
        });
      }
      if (url === '/api/v1/onboarding/state') return jsonResponse(stubState({ detection: { ollama: { installed: true, serving } } }));
      return jsonResponse({});
    }
  });
  room.renderSetup(state);
  const local = all.find((n) => n.id === 'setupLocal');
  const status = all.find((n) => n.id === 'setupStatus');
  local.click();
  await flush();
  assert.equal(timers.length, 1);
  tick(timers);
  await flush();
  assert.equal(timers.length, 0, 'needs_install stops polling');
  assert.equal(local.disabled, false, 'the person can act again');
  assert.ok(status.textContent.includes('ollama.com/download'));
  assert.equal(status.attrs['data-tone'], undefined);

  // Ollama was started by hand; Check again re-reads the state and the next
  // click asks for local without allow_install.
  serving = true;
  all.find((n) => n.id === 'setupCheck').click();
  await flush();
  assert.equal(local.disabled, false);
  assert.equal(status.hidden, true);
  local.click();
  await flush();
  const posts = calls.filter((c) => c.url === '/api/v1/onboarding/brain');
  assert.equal(posts.length, 2);
  assert.deepEqual(JSON.parse(posts[1].init.body), { choice: 'local' });
});

test('the poll is bounded: after 120 ticks it stops and asks the person to press Check again', async () => {
  const { room, all, timers } = boot({
    respond: (url, init) => {
      if (url === '/api/v1/onboarding/brain' && init.method === 'POST') {
        return jsonResponse({ ok: false, prepare: { phase: 'running', detail: 'checking your machine' } });
      }
      if (url === '/api/v1/onboarding/prepare/status') {
        return jsonResponse({ phase: 'running', detail: 'pulling llama3.2:1b', done: false, ok: false });
      }
      return jsonResponse({});
    }
  });
  room.renderSetup(stubState());
  all.find((n) => n.id === 'setupLocal').click();
  await flush();
  for (let i = 0; i < 120; i += 1) {
    tick(timers);
    await flush(2);
  }
  assert.equal(timers.length, 0, 'no timer survives the cap');
  assert.equal(all.find((n) => n.id === 'setupLocal').disabled, false);
  assert.ok(all.find((n) => n.id === 'setupStatus').textContent.includes('Check again'));
});

test('a free key posts the chosen provider and key once, clears the field, and never echoes or logs the key', async () => {
  const secret = 'gsk_supersecretvalue_123';
  const { room, all, calls, logs } = boot({
    respond: (url, init) => {
      if (url === '/api/v1/onboarding/brain' && init.method === 'POST') {
        return jsonResponse({ ok: true, brain: { kind: 'keyless', provider: 'groq' } });
      }
      if (url === '/api/v1/onboarding/state') {
        return jsonResponse(localState({ resolved: { kind: 'keyless', model: 'groq/llama-3.1-8b' }, brain: { kind: 'keyless' } }));
      }
      return jsonResponse({});
    }
  });
  room.renderSetup(stubState());
  const field = all.find((n) => n.id === 'setupKey');
  const save = all.find((n) => n.id === 'setupKeySave');
  const status = all.find((n) => n.id === 'setupStatus');
  all.find((n) => n.id === 'setupCard');
  const chips = all.filter((n) => n.className === 'setup-provider');
  chips[1].click(); // Groq
  field.value = '  ' + secret + '  ';
  save.click();
  assert.equal(field.value, '', 'the field is cleared as soon as the key is read');
  await flush();

  const post = calls.find((c) => c.url === '/api/v1/onboarding/brain');
  assert.ok(post);
  assert.equal(post.init.method, 'POST');
  assert.deepEqual(JSON.parse(post.init.body), { choice: 'freekey', provider: 'groq', key: secret });
  assert.equal(post.init.headers['Content-Type'], 'application/json');

  const texts = all.map((n) => String(n.textContent || '')).join('|');
  assert.ok(!texts.includes(secret), 'the key is never rendered');
  assert.equal(logs.length, 0, 'the key is never logged');
  assert.equal(all.find((n) => n.id === 'setupCard').hidden, true);
  assert.equal(status.hidden, true);
  assert.equal(all.find((n) => n.id === 'under').textContent, 'words leave this machine');
});

test('a rejected key keeps the card open with a plain error, the key redacted and the field empty', async () => {
  const secret = 'gsk_rejectedvalue_456';
  const { room, all, logs } = boot({
    respond: (url, init) => {
      if (url === '/api/v1/onboarding/brain' && init.method === 'POST') {
        return jsonResponse({ ok: false, error: 'the provider refused ' + secret + ' (401)' });
      }
      return jsonResponse({});
    }
  });
  room.renderSetup(stubState());
  const field = all.find((n) => n.id === 'setupKey');
  const status = all.find((n) => n.id === 'setupStatus');
  const save = all.find((n) => n.id === 'setupKeySave');
  field.value = secret;
  save.click();
  await flush();
  assert.equal(field.value, '');
  assert.equal(save.disabled, false);
  assert.equal(status.hidden, false);
  assert.equal(status.attrs['data-tone'], 'bad');
  assert.ok(!status.textContent.includes(secret), 'the key is redacted from the error');
  assert.ok(status.textContent.includes('[hidden]'));
  assert.equal(all.find((n) => n.id === 'setupCard').hidden, false);
  assert.equal(logs.length, 0);
});

test('an empty key or a network failure says so plainly and does not post', async () => {
  const { room, all, calls } = boot({
    respond: () => Promise.reject(new Error('offline'))
  });
  room.renderSetup(stubState());
  const field = all.find((n) => n.id === 'setupKey');
  const status = all.find((n) => n.id === 'setupStatus');
  all.find((n) => n.id === 'setupKeySave').click();
  await flush();
  assert.equal(calls.length, 0);
  assert.equal(status.textContent, 'Paste the key first.');
  assert.equal(status.attrs['data-tone'], 'bad');

  field.value = 'abc123';
  all.find((n) => n.id === 'setupKeySave').click();
  await flush();
  assert.equal(calls.length, 1);
  assert.equal(status.hidden, false);
  assert.ok(status.textContent.includes('not saved'));
  assert.equal(all.find((n) => n.id === 'setupCard').hidden, false);
});

test('Not now hides the card for this page with no request and no timer', async () => {
  const { room, all, calls, timers, body } = boot({});
  room.renderSetup(stubState());
  const card = all.find((n) => n.id === 'setupCard');
  assert.equal(body.attrs['data-setup'], 'open');
  all.find((n) => n.id === 'setupLater').click();
  assert.equal(card.hidden, true);
  assert.equal(body.attrs['data-setup'], undefined, 'the character comes back');
  assert.equal(calls.length, 0, 'Not now posts nothing');
  assert.equal(timers.length, 0);
  room.renderSetup(stubState());
  assert.equal(card.hidden, true, 'it stays hidden for the rest of this page');
});

test('a state change while preparing cancels the queued poll and hides the card', async () => {
  const { room, all, calls, timers } = boot({
    respond: (url, init) => {
      if (url === '/api/v1/onboarding/brain' && init.method === 'POST') {
        return jsonResponse({ ok: false, prepare: { phase: 'running', detail: 'checking your machine' } });
      }
      return jsonResponse({ phase: 'running', detail: 'pulling llama3.2:1b' });
    }
  });
  room.renderSetup(stubState());
  all.find((n) => n.id === 'setupLocal').click();
  await flush();
  assert.equal(timers.length, 1);
  const before = calls.length;
  room.renderSetup(localState());
  assert.equal(all.find((n) => n.id === 'setupCard').hidden, true);
  tick(timers);
  await flush();
  assert.equal(calls.length, before, 'the stale timer fetches nothing');
});

test('the header badge names the configured model and says when a backup answers', () => {
  const { room, prebuilt } = boot({});
  room.renderModelBadge({
    resolved: { kind: 'keyless', name: 'openai-fast', model: 'pollinations/openai-fast', degraded: true },
    configured: { ref: 'pooled/pooled-model', name: 'pooled-model', kind: 'pooled', chosen: true },
    answering: { ref: 'pollinations/openai-fast', model: 'openai-fast', tier: 'keyless', degraded: true },
    degraded: { active: true }
  });
  assert.equal(prebuilt.modelBadge.hidden, false);
  assert.equal(prebuilt.modelBadgeName.textContent, 'pooled-model', 'still names what the person configured');
  assert.equal(prebuilt.modelBadgeKind.textContent, 'backup: openai-fast');
  assert.equal(prebuilt.modelBadge.attrs['data-kind'], 'cloud');
  assert.match(prebuilt.modelBadge.title, /Configured pooled-model \(cloud\); backup answering: openai-fast/);

  // Healthy: the same badge, no backup wording, title unchanged from before.
  room.renderModelBadge({
    resolved: { kind: 'pooled', name: 'pooled-model', model: 'pooled/pooled-model' },
    configured: { ref: 'pooled/pooled-model', name: 'pooled-model', kind: 'pooled', chosen: true },
    answering: { ref: 'pooled/pooled-model', model: 'pooled-model', tier: 'pooled', degraded: false },
    degraded: { active: false }
  });
  assert.equal(prebuilt.modelBadgeName.textContent, 'pooled-model');
  assert.equal(prebuilt.modelBadgeKind.textContent, 'cloud');
  assert.equal(prebuilt.modelBadge.title, 'Answering with pooled-model (cloud)');

  // Older payloads without configured/degraded still render the answered model.
  room.renderModelBadge({ resolved: { kind: 'local', name: 'llama3.2:1b' } });
  assert.equal(prebuilt.modelBadgeName.textContent, 'llama3.2:1b');
  assert.equal(prebuilt.modelBadgeKind.textContent, 'on this machine');
  assert.equal(prebuilt.modelBadge.attrs['data-kind'], 'local');
});
