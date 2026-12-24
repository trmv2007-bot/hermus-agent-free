'use strict';
/**
 * Room feedback detail (tags + optional note) and the one-time survey
 * (feedback design, Slice 3) -- source contract plus behaviour of the pure
 * helpers exposed on window.RoverRoom, run in a small fake DOM.
 *
 * The room script is not a module and owns no DOM outside the browser, so the
 * source-level checks read the shipped files: markup keeps one input and no
 * textarea/verdict/survey controls, "Not helpful" expands inline tags and one
 * optional line, "Not now" records dismissed, the survey card is built by
 * script and never uses a timer, and everything stays plain sentence case.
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

function surveyBlock() {
  const start = JS.indexOf('/* -------------------------------------------------------------- the survey */');
  const end = JS.indexOf('/* ---------------------------------------------------------------- the brief */', start);
  assert.ok(start !== -1 && end > start, 'the survey block is present');
  return JS.slice(start, end);
}

function detailBlock() {
  const start = JS.indexOf('function openDetail()');
  const end = JS.indexOf('yes.addEventListener("click"', start);
  assert.ok(start !== -1 && end > start, 'openDetail sits inside drawVerdict before the listeners');
  return JS.slice(start, end);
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
  const dock = makeNode('footer');
  dock.id = '';
  dock.className = 'dock';
  const body = makeNode('body');
  body.appendChild(dock);
  const calls = [];

  const document = {
    readyState: 'complete',
    body: { setAttribute() {} },
    createElement(tag) { const node = makeNode(tag); all.push(node); return node; },
    querySelector(sel) {
      if (sel.startsWith('#')) {
        const id = sel.slice(1);
        const found = all.find((node) => node.id === id);
        if (found) return found;
        return dock.children.find((node) => node.id === id) || null;
      }
      if (sel.startsWith('.')) {
        const cls = sel.slice(1);
        if (String(dock.className).split(/\s+/).includes(cls)) return dock;
        const found = all.find((node) => String(node.className).split(/\s+/).includes(cls));
        return found || null;
      }
      return null;
    }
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
    fetch(url, init) {
      calls.push({ url: String(url), init: init || {} });
      if (opts.respond) return opts.respond(String(url), init || {});
      return Promise.reject(new Error('offline'));
    },
    console: { log() {}, warn() {}, error() {} }
  };
  vm.createContext(sandbox);
  vm.runInContext(JS, sandbox, { filename: 'companion.js' });
  return { room: sandbox.window.RoverRoom, dock, calls, all };
}

function jsonResponse(body, status) {
  const code = status || 200;
  return Promise.resolve({
    ok: code >= 200 && code < 300,
    status: code,
    json() { return Promise.resolve(body); }
  });
}

/* ------------------------------------------------------ source contract */
test('the room markup keeps one input and gains no textarea, verdict or survey controls', () => {
  assert.equal(HTML.split('<input').length - 1, 1);
  assert.doesNotMatch(HTML, /<textarea/i);
  assert.doesNotMatch(HTML, /survey/i);
  assert.doesNotMatch(HTML, /verdict/i);
});

test('no room script timer, and the survey block never polls', () => {
  assert.equal(JS.split('setInterval(').length - 1, 0);
  const block = surveyBlock();
  assert.ok(!block.includes('setInterval'));
  assert.ok(!block.includes('setTimeout'));
  assert.ok(!block.includes('innerHTML'));
  assert.ok(!block.includes("insertAdjacentHTML"));
  assert.ok(block.includes('var SURVEY_URL = "/api/v1/usage/survey";'));
  assert.ok(block.includes('fetch(SURVEY_URL, { headers: headers() })'), 'state read on boot via the shared headers helper');
  assert.ok(block.includes('method: "POST"'));
  assert.ok(block.includes('headers: headers({ "Content-Type": "application/json" })'));
  assert.ok(block.includes('JSON.stringify(surveyPayload(answer, note))'));
  assert.ok(!block.includes('X-Rover-Token'), 'the token travels through headers(), never hardcoded');
  assert.ok(!block.includes('?token='));
});

test('the survey asks once with three plain answers and a Not now link', () => {
  const block = surveyBlock();
  assert.ok(block.includes('title.textContent = "How does Rover feel so far?";'));
  for (const pair of [
    '{ answer: "useful", label: "Useful" }',
    '{ answer: "too_complicated", label: "Too complicated" }',
    '{ answer: "not_sure", label: "Not sure yet" }'
  ]) {
    assert.ok(block.includes(pair), pair);
  }
  assert.ok(block.includes('later.textContent = "Not now";'));
  assert.ok(block.includes('postSurvey("dismissed", "")'), 'Not now records dismissed');
  assert.ok(block.includes('sendBtn.textContent = "Send answer";'));
  assert.ok(block.includes('cancel.textContent = "Cancel";'));
  assert.ok(block.includes('area.maxLength = 280;'));
  assert.ok(block.includes('area.rows = 1;'));
  assert.ok(block.includes('document.createElement("textarea")'), 'the arena is created by script, never in markup');
  assert.ok(!block.includes('<textarea'));
  assert.ok(block.includes('card.id = "surveyCard";'));
  assert.ok(block.includes('card.setAttribute("aria-labelledby", "surveyTitle");'));
  assert.ok(block.includes('dock.parentNode.insertBefore(card, dock);'), 'sits above the dock, not a modal');
  assert.ok(!block.includes('showModal'));
  assert.ok(!block.includes('role="dialog"'));
  assert.ok(!/about "?AI/i.test(block), 'asks nothing about AI');
  assert.ok(!block.includes('toast(') && !block.includes('window.toast'));
});

test('survey answers are recorded once, gated by the server state, and checked at boot and turn end', () => {
  const block = surveyBlock();
  assert.ok(block.includes('function shouldShowSurvey(state)'));
  assert.ok(block.includes('state.needs_prompt === true && state.answered !== true'));
  assert.ok(block.includes('function hideSurvey()'));
  assert.ok(block.includes('card.hidden = true'));
  assert.ok(block.includes('function loadSurvey()'));
  assert.ok(block.includes('return fetch(SURVEY_URL, { headers: headers() })'));
  const boot = JS.slice(JS.indexOf('window.addEventListener("DOMContentLoaded"'));
  assert.ok(boot.includes('loadSurvey();'), 'checked on boot');
  assert.equal(JS.split('loadSurvey();').length - 1, 2, 'boot plus one turn-end check, nothing else');
  assert.ok(JS.includes('$("#say").focus();\n      loadSurvey();') || JS.includes('$("#say").focus();\r\n      loadSurvey();'),
    're-checked when a turn finishes');
  assert.ok(JS.includes('surveyPayload: surveyPayload'));
  assert.ok(JS.includes('shouldShowSurvey: shouldShowSurvey'));
  assert.ok(JS.includes('loadSurvey: loadSurvey'));
  assert.ok(JS.includes('hideSurvey: hideSurvey'));
  const hide = block.slice(block.indexOf('later.addEventListener("click"'));
  assert.ok(hide.indexOf('hideSurvey();') < hide.indexOf('postSurvey("dismissed", "")'),
    'Not now hides even if the POST fails');
});

test('Not helpful expands inline tag chips and one optional line, then posts tags and note', () => {
  const block = detailBlock();
  assert.ok(block.includes('yes.hidden = true;') && block.includes('no.hidden = true;'));
  for (const pair of ['["wrong", "Wrong"]', '["too_long", "Too long"]', '["didnt_do_it", "Didn\'t do it"]',
    '["slow", "Slow"]', '["unsafe", "Unsafe"]', '["confusing", "Confusing"]']) {
    assert.ok(block.includes(pair), pair);
  }
  assert.ok(block.includes('chip.setAttribute("aria-pressed", "false")'));
  assert.ok(block.includes('if (tags.length >= 3) return;'), 'at most three tags');
  assert.ok(block.includes('document.createElement("textarea")'));
  assert.ok(!block.includes('<textarea'));
  assert.ok(block.includes('area.maxLength = 280;'));
  assert.ok(block.includes('area.placeholder = "What was wrong? (optional)";'));
  assert.ok(block.includes('sendBtn.textContent = "Send feedback";'));
  assert.ok(block.includes('cancel.textContent = "Cancel";'));
  assert.ok(block.includes('var payload = { run_id: runId, surface: "room", rating: "down" };'));
  assert.ok(block.includes('if (tags.length) payload.tags = tags.slice();'));
  assert.ok(block.includes('if (text) payload.note = text;'));
  assert.ok(block.includes('fetch("/api/v1/feedback"'));
  assert.ok(block.includes('headers: headers({ "Content-Type": "application/json" })'));
  assert.ok(block.includes('body: JSON.stringify(payload)'));
  assert.ok(block.includes('body.saved !== true'));
  assert.ok(block.includes('"Thanks - kept on this PC."'));
  assert.ok(block.includes('"Not saved: "'));
  assert.ok(!block.includes('setInterval('));
  assert.ok(JS.includes('no.addEventListener("click", openDetail);'));
  assert.ok(!JS.includes('no.addEventListener("click", function () { send("down"); })'), 'Not helpful no longer posts bare down');
});

test('detail and survey styles are plain: hairline field, 44px targets, no pill, uppercase or glow', () => {
  for (const selector of ['.verdict-detail {', '.verdict-tags {', '.verdict-tag {', '.verdict-text {',
    '.verdict-actions {', '.survey {', '.survey[hidden] { display: none; }', '.survey-title {',
    '.survey-actions {', '.survey-actions[hidden] { display: none; }', '.survey-detail {',
    '.survey-text {', '.survey-status {', '.survey-status[hidden] { display: none; }']) {
    assert.ok(CSS.includes(selector), selector);
  }
  assert.ok(CSS.includes('.verdict button[hidden] { display: none; }'));
  assert.ok(!/\.(verdict-(tag|detail|text|actions)|survey[^{]*)[^{]*\{[^}]*text-transform\s*:\s*uppercase/.test(CSS));
  assert.ok(!/\.(verdict-(tag|detail|text|actions)|survey[^{]*)[^{]*\{[^}]*border-radius\s*:\s*999/.test(CSS));
  assert.ok(!/\.survey[^{]*\{[^}]*box-shadow/.test(CSS));
  assert.ok(CSS.includes('min-height: 44px'));
});

/* --------------------------------------------- behaviour (fake DOM, vm) */
test('pure helpers: survey payload trims, caps at 280 and omits an empty note', () => {
  const { room } = boot({ respond: () => jsonResponse({ needs_prompt: false }) });
  assert.deepEqual(JSON.parse(JSON.stringify(room.surveyPayload('useful', ''))), { answer: 'useful' });
  assert.deepEqual(JSON.parse(JSON.stringify(room.surveyPayload('too_complicated', '   '))), { answer: 'too_complicated' });
  assert.deepEqual(
    JSON.parse(JSON.stringify(room.surveyPayload('too_complicated', '  too many settings  '))),
    { answer: 'too_complicated', note: 'too many settings' }
  );
  const long = room.surveyPayload('dismissed', 'x'.repeat(400));
  assert.equal(long.note.length, 280);
  assert.ok(!Object.prototype.hasOwnProperty.call(room.surveyPayload('not_sure', null), 'note'));
});

test('pure helper: shouldShowSurvey only when the server says prompt and not yet answered', () => {
  const { room } = boot({ respond: () => jsonResponse({}) });
  assert.equal(room.shouldShowSurvey({ needs_prompt: true, answered: false }), true);
  assert.equal(room.shouldShowSurvey({ needs_prompt: true }), true);
  assert.equal(room.shouldShowSurvey({ needs_prompt: true, answered: true }), false);
  assert.equal(room.shouldShowSurvey({ needs_prompt: false, answered: false }), false);
  assert.equal(room.shouldShowSurvey({ answered: false }), false);
  assert.equal(room.shouldShowSurvey(null), false);
  assert.equal(room.shouldShowSurvey(undefined), false);
});

test('loadSurvey keeps the card hidden when the server says no and never builds it', async () => {
  const { room, all, calls } = boot({
    respond: () => jsonResponse({ version: 'v1', answered: false, needs_prompt: false, replies: 3, threshold: 8 })
  });
  const shown = await room.loadSurvey();
  assert.equal(shown, false);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, '/api/v1/usage/survey');
  assert.equal(calls[0].init.method, undefined, 'state read is a plain GET');
  assert.equal(all.length, 0, 'no survey card is created until it is needed');
});

test('loadSurvey shows the card after enough replies, Useful posts once and hides it', async () => {
  const posted = [];
  const { room, dock, calls, all } = boot({
    respond: (url, init) => {
      if (init.method === 'POST') {
        posted.push({ url, body: JSON.parse(init.body), raw: init.body, headers: init.headers });
        return jsonResponse({ ok: true, saved: true, already: false, version: 'v1', answer: 'useful' });
      }
      return jsonResponse({ version: 'v1', answered: false, needs_prompt: true, replies: 8, threshold: 8 });
    }
  });
  const shown = await room.loadSurvey();
  assert.equal(shown, true);
  const card = all.find((node) => node.id === 'surveyCard');
  assert.ok(card, 'survey card built by script');
  assert.equal(card.hidden, false);
  assert.equal(card.className, 'survey');
  assert.equal(card.attrs['aria-labelledby'], 'surveyTitle');
  assert.equal(card.parentNode, dock.parentNode, 'inserted beside the dock');
  const at = dock.parentNode.children.indexOf(card);
  const dockAt = dock.parentNode.children.indexOf(dock);
  assert.ok(at >= 0 && at < dockAt, 'sits above the dock');
  const title = card.children.find((node) => node.id === 'surveyTitle');
  assert.equal(title.textContent, 'How does Rover feel so far?');
  const buttons = card.querySelectorAll('button');
  assert.deepEqual(buttons.map((b) => b.textContent), ['Useful', 'Too complicated', 'Not sure yet', 'Not now']);

  buttons[0].click();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(posted.length, 1);
  assert.equal(posted[0].url, '/api/v1/usage/survey');
  assert.deepEqual(posted[0].body, { answer: 'useful' });
  assert.equal(typeof posted[0].raw, 'string');
  assert.equal(posted[0].headers['Content-Type'], 'application/json');
  assert.equal(card.hidden, true, 'card disappears after one interaction');
  assert.equal(await room.loadSurvey(), false, 'settled for this page; no second read');
  assert.equal(calls.length, 2, 'one GET, one POST, nothing more');
});

test('Too complicated opens one optional line; Send answer posts the note', async () => {
  const posted = [];
  const { room, all } = boot({
    respond: (url, init) => {
      if (init.method === 'POST') {
        posted.push(JSON.parse(init.body));
        return jsonResponse({ ok: true, saved: true, already: false, version: 'v1', answer: 'too_complicated' });
      }
      return jsonResponse({ version: 'v1', answered: false, needs_prompt: true, replies: 9, threshold: 8 });
    }
  });
  await room.loadSurvey();
  const card = all.find((node) => node.id === 'surveyCard');
  const choice = card.querySelectorAll('button').find((b) => b.textContent === 'Too complicated');
  choice.click();
  const area = card.querySelectorAll('textarea')[0];
  assert.ok(area, 'note field appears only after Too complicated');
  assert.equal(area.maxLength, 280);
  assert.equal(area.rows, 1);
  area.value = '  too many settings  ';
  const send = card.querySelectorAll('button').find((b) => b.textContent === 'Send answer');
  assert.ok(send);
  assert.ok(card.querySelectorAll('button').some((b) => b.textContent === 'Cancel'));
  send.click();
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(posted, [{ answer: 'too_complicated', note: 'too many settings' }]);
  assert.equal(card.hidden, true);
});

test('Not now hides at once and records dismissed', async () => {
  const posted = [];
  const { room, all, calls } = boot({
    respond: (url, init) => {
      if (init.method === 'POST') {
        posted.push(JSON.parse(init.body));
        return Promise.reject(new Error('offline'));
      }
      return jsonResponse({ version: 'v1', answered: false, needs_prompt: true, replies: 12, threshold: 8 });
    }
  });
  await room.loadSurvey();
  const card = all.find((node) => node.id === 'surveyCard');
  const later = card.querySelectorAll('button').find((b) => b.textContent === 'Not now');
  later.click();
  assert.equal(card.hidden, true, 'hides even when the POST will fail');
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(posted, [{ answer: 'dismissed' }]);
  assert.equal(await room.loadSurvey(), false);
  assert.equal(calls.length, 2, 'no re-read after the owner closed it on this page');
});

test('a failed answer keeps the card open with a plain Not saved line', async () => {
  const { room, all } = boot({
    respond: (url, init) => {
      if (init.method === 'POST') return jsonResponse({ detail: 'Could not save the survey answer on this PC' }, 500);
      return jsonResponse({ version: 'v1', answered: false, needs_prompt: true, replies: 8, threshold: 8 });
    }
  });
  await room.loadSurvey();
  const card = all.find((node) => node.id === 'surveyCard');
  const useful = card.querySelectorAll('button').find((b) => b.textContent === 'Useful');
  useful.click();
  await new Promise((resolve) => setImmediate(resolve));
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(card.hidden, false, 'stays open so the owner can retry');
  const status = card.children.find((node) => node.className === 'survey-status');
  assert.equal(status.hidden, false);
  assert.ok(status.textContent.startsWith('Not saved: '));
  assert.ok(status.textContent.includes('Could not save the survey answer on this PC'));
  assert.equal(status.attrs['data-tone'], 'bad');
  assert.equal(useful.disabled, false, 'buttons are usable again');
});
