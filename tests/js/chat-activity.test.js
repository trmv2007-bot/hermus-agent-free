'use strict';
/**
 * Room chat activity: inside each exchange the room shows what Rover is doing
 * on that turn (live line + the tools and plan steps it worked through), and
 * outside a turn a thread-level line for background work (jobs, computer,
 * shared browser, an approval waiting for you).
 *
 * Before: the chat showed "On it." and then nothing until the answer arrived;
 * what ran in between was only in the side rail.
 * After: the exchange carries its own trace; plain one-step answers fold it
 * away; the thread-level line is text only, hidden when idle, and never a
 * new focusable element or a second exchange.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const STATIC = path.join(__dirname, '..', '..', 'gateway', 'static');
const HTML = fs.readFileSync(path.join(STATIC, 'companion.html'), 'utf8');
const ROOM_JS = fs.readFileSync(path.join(STATIC, 'companion.js'), 'utf8');
const LIVE_JS = fs.readFileSync(path.join(STATIC, 'room-live.js'), 'utf8');
const CSS = fs.readFileSync(path.join(STATIC, 'rover.css'), 'utf8');
const JS = ROOM_JS.replace(/\r\n/g, '\n');
const count = (haystack, needle) => haystack.split(needle).length - 1;

function roomSlice(from, to) {
  const a = JS.indexOf(from);
  const b = JS.indexOf(to, a);
  assert.ok(a > 0 && b > a, 'slice markers exist: ' + from);
  return JS.slice(a, b);
}

const DOING = roomSlice('/* ------------------------------------------------------ what it is doing */', '/* the receipt ------------------------------------------------------- */');

test('the activity block is plain text inside the exchange, not a control or a second exchange', () => {
  assert.ok(DOING.includes('function doingBegin(row)'));
  assert.ok(DOING.includes('function doingEvent(work, ev, d)'));
  assert.ok(DOING.includes('function doingEnd(work, outcome)'));
  assert.ok(DOING.includes('function paintThreadNow(info)'));
  assert.ok(DOING.includes('function bindLiveNow()'));
  assert.equal(count(DOING, 'innerHTML'), 0, 'activity is built with textContent only');
  assert.equal(count(DOING, 'createElement("button")'), 0, 'no button is created in the activity');
  for (const banned of ['<button', '<a ', '<input', '<textarea', 'tabindex', 'addEventListener', 'role="dialog"', 'showModal']) {
    assert.ok(!DOING.includes(banned), 'activity must not carry ' + banned);
  }
  assert.ok(DOING.includes('nowLine.setAttribute("role", "status")'), 'the live line is a polite status');
  assert.ok(!/pending/i.test(DOING), 'no raw plan word leaks into the activity source');
  for (const glyph of ['needs your approval', 'waiting for your approval', 'waiting for your go-ahead', 'writing the answer', 'thinking', 'checking the result']) {
    assert.ok(DOING.includes(glyph), 'visible wording: ' + glyph);
  }
});

test('exchange() carries a hidden activity slot before the reply', () => {
  const at = JS.indexOf('function exchange(saidText, runId)');
  const end = JS.indexOf('/* ------------------------------------------------------ reply formatting */', at);
  const fn = JS.slice(at, end);
  assert.ok(fn.includes('doing.className = "doing";'));
  assert.ok(fn.includes('doing.hidden = true;'));
  assert.ok(fn.indexOf('row.appendChild(doing);') > 0);
  assert.ok(fn.indexOf('row.appendChild(doing);') < fn.indexOf('row.appendChild(reply);'), 'the activity sits above the answer');
  assert.ok(fn.includes('row.className = "exchange";'));
  assert.equal(count(fn, '"exchange"'), 1, 'the activity does not add a second exchange class');
});

test('say() opens, feeds and closes the activity for each turn', () => {
  assert.ok(JS.includes('var work = doingBegin(made.row);'));
  assert.ok(JS.includes('doingPhase(work, "working", "thinking");'));
  assert.ok(JS.includes('doingEvent(work, ev, d);'));
  assert.ok(JS.includes('doingEnd(work, sawApproval ? "waiting" : (failed ? "failed" : "done"));'));
  assert.ok(JS.includes('doingEnd(doingCurrent, "stopped");'));
  assert.ok(JS.includes('doingEnd(work, "failed");'));
  assert.ok(JS.indexOf('doingEvent(work, ev, d);') < JS.indexOf('if (ev === "llm_delta" && d.text) {'), 'activity hears every event before the answer handlers');
  assert.ok(JS.includes('    loadSurvey();\n    bindLiveNow();'), 'the chat listens to the rail once the page is up');
  assert.equal(count(JS, 'loadSurvey();'), 2, 'the survey prompt count is unchanged');
  assert.ok(JS.includes('window.RoverLive && typeof window.RoverLive.onNow === "function"'));
  assert.equal(count(JS, 'setInterval('), 0);
});

test('room-live.js exposes onNow without touching its timer, export literal or text-only rule', () => {
  assert.ok(LIVE_JS.includes('window.RoverLive = { note: note, refresh: refresh };'));
  assert.ok(LIVE_JS.includes('window.RoverLive.onNow = onNow;'));
  assert.ok(LIVE_JS.indexOf('window.RoverLive = { note: note, refresh: refresh };') < LIVE_JS.indexOf('window.RoverLive.onNow = onNow;'));
  assert.equal(count(LIVE_JS, 'setTimeout('), 1);
  assert.equal(count(LIVE_JS, 'setInterval('), 0);
  assert.equal(count(LIVE_JS, 'innerHTML'), 0);
  assert.ok(LIVE_JS.includes('function onNow(fn)'));
  assert.ok(LIVE_JS.includes('nowListener = typeof fn === "function" ? fn : null;'));
  const at = LIVE_JS.indexOf('if (nowListener) {');
  assert.ok(at > 0 && LIVE_JS.indexOf('} catch (e) { /* a chat listener never breaks the rail */ }', at) > at);
  assert.ok(LIVE_JS.includes('task: !!task, browser: { open: !!br.open, busy: !!br.busy },'));
});

test('rover.css styles the activity inside the rail block without heavy effects', () => {
  const rail = CSS.slice(CSS.indexOf('/* ============ the room: live rail'), CSS.indexOf('/* ============ responsive ============ */'));
  const block = rail.slice(rail.indexOf('.doing {'), rail.indexOf('/* Desktop: the rail is its own column beside the stage.'));
  assert.ok(block.length > 200, 'activity rules live in the rail block');
  for (const piece of [
    '.doing[hidden] { display: none; }',
    '.doing-now[hidden] { display: none; }',
    '.doing-item[data-state="done"]::before',
    '.doing-item[data-state="failed"]::before',
    '.doing-item[data-state="waiting"]::before',
    '.thread-now {',
    '.thread-now[hidden] { display: none; }',
    'order: 5;'
  ]) assert.ok(block.includes(piece), 'missing rule: ' + piece);
  for (const banned of ['animation', 'box-shadow', 'text-transform', '999px', 'table']) {
    assert.ok(!block.includes(banned), 'activity CSS stays plain: ' + banned);
  }
  assert.equal(count(HTML, '<input'), 1);
  assert.equal(count(HTML, '<textarea'), 0);
});

/* --------------------------------------------------------------- fake DOM */
function makeNode(tag, cls) {
  const node = {
    tagName: String(tag).toUpperCase(),
    id: '',
    className: cls || '',
    hidden: false,
    textContent: '',
    attrs: {},
    children: [],
    parentNode: null,
    setAttribute(n, v) { this.attrs[n] = String(v); },
    getAttribute(n) { return Object.prototype.hasOwnProperty.call(this.attrs, n) ? this.attrs[n] : null; },
    removeAttribute(n) { delete this.attrs[n]; },
    appendChild(child) { child.parentNode = this; this.children.push(child); return child; },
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
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const cls = sel.charAt(0) === '.' ? sel.slice(1) : '';
      const id = sel.charAt(0) === '#' ? sel.slice(1) : '';
      const out = [];
      (function walk(cur) {
        cur.children.forEach((c) => {
          if (cls && String(c.className).split(/\s+/).includes(cls)) out.push(c);
          if (id && c.id === id) out.push(c);
          walk(c);
        });
      })(this);
      return out;
    }
  };
  Object.defineProperty(node, 'firstChild', { get() { return this.children[0] || null; } });
  Object.defineProperty(node, 'lastChild', { get() { return this.children[this.children.length - 1] || null; } });
  return node;
}

function bootRoom() {
  const thread = makeNode('div', 'thread');
  thread.id = 'thread';
  const created = [];
  const document = {
    readyState: 'complete',
    body: { setAttribute() {} },
    createElement(tag) { const n = makeNode(tag); created.push(n); return n; },
    querySelector(sel) {
      if (sel === '#thread') return thread;
      if (sel.charAt(0) === '.') {
        const cls = sel.slice(1);
        return created.find((n) => String(n.className).split(/\s+/).includes(cls)) || null;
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
    fetch() { return Promise.reject(new Error('offline')); },
    console: { log() {}, warn() {}, error() {} }
  };
  vm.createContext(sandbox);
  vm.runInContext(ROOM_JS, sandbox, { filename: 'companion.js' });
  return { room: sandbox.window.RoverRoom, thread };
}

function makeExchange() {
  const row = makeNode('section', 'exchange');
  const said = makeNode('p', 'said');
  const host = makeNode('div', 'doing');
  host.hidden = true;
  const reply = makeNode('div', 'reply');
  row.appendChild(said);
  row.appendChild(host);
  row.appendChild(reply);
  return { row, host, reply };
}

const visibleText = (work) => [work.words.textContent].concat(work.list.children.map((c) => c.textContent)).join(' | ');

test('a tool turn reports the call, its outcome and its time, in plain words', () => {
  const { room } = bootRoom();
  const ex = makeExchange();
  const work = room.doingBegin(ex.row);
  assert.equal(work.host, ex.host);
  assert.equal(ex.host.hidden, true);
  assert.equal(work.now.hidden, true);

  room.doingEvent(work, 'tool_call', { step: 1, tool: 'browser', args: { action: 'open', url: 'https://example.com' } });
  assert.equal(ex.host.hidden, false);
  assert.equal(work.now.hidden, false);
  assert.equal(work.words.textContent, 'using browser');
  assert.equal(work.rows, 1);
  const first = work.list.children[0];
  assert.equal(first.attrs['data-state'], 'working');
  assert.equal(first.textContent, 'using browser - action: open - url: https://example.com');

  room.doingEvent(work, 'tool_result', { step: 1, tool: 'browser', ms: 1200, error: false });
  assert.equal(first.attrs['data-state'], 'done');
  assert.equal(first.textContent, 'using browser - action: open - url: https://example.com - done - 1.2s');
  assert.equal(work.words.textContent, 'thinking');

  room.doingEvent(work, 'tool_call', { step: 2, tool: 'file_read', args: { path: 'notes.md' } });
  assert.equal(work.writing, false, 'a later step may stream again');
  room.doingEvent(work, 'tool_result', { step: 2, tool: 'file_read', ms: 40, error: true });
  const second = work.list.children[1];
  assert.equal(second.attrs['data-state'], 'failed');
  assert.equal(second.textContent, 'using file_read - path: notes.md - failed - 40 ms');
  assert.ok(!/pending/i.test(visibleText(work)));
});

test('plan steps are ticked off in the chat with the same honest words', () => {
  const { room } = bootRoom();
  const ex = makeExchange();
  const work = room.doingBegin(ex.row);
  room.doingEvent(work, 'plan_ready', { steps: [{ goal: 'write notes.md', status: 'pending' }, { goal: 'check it', status: 'pending' }] });
  const a = work.list.children[0];
  const b = work.list.children[1];
  assert.equal(a.attrs['data-state'], 'working');
  assert.equal(a.textContent, 'write notes.md - in progress');
  assert.equal(b.attrs['data-state'], 'planned');
  assert.equal(b.textContent, 'check it - planned');
  assert.equal(work.words.textContent, 'step 1 of 2 - write notes.md');
  assert.ok(!/pending/i.test(visibleText(work)), 'the raw plan status is never printed');

  room.doingEvent(work, 'plan_step', { step: 1, status: 'done', goal: 'write notes.md' });
  assert.equal(a.attrs['data-state'], 'done');
  assert.equal(a.textContent, 'write notes.md - verified');
  assert.equal(work.words.textContent, 'step 2 of 2 - check it');

  room.doingEvent(work, 'plan_finished', { steps: [{ goal: 'write notes.md', status: 'done' }, { goal: 'check it', status: 'pending' }] });
  assert.equal(b.attrs['data-state'], 'skipped');
  assert.equal(b.textContent, 'check it - not reached');
  assert.ok(!/pending/i.test(visibleText(work)));
});

test('approval, writing and the end of the turn: the live line goes, the list stays', () => {
  const { room } = bootRoom();
  const ex = makeExchange();
  const work = room.doingBegin(ex.row);
  room.doingEvent(work, 'tool_call', { step: 1, tool: 'computer_action', args: { action: 'rename', count: 14 } });
  room.doingEvent(work, 'tool_result', { step: 1, tool: 'computer_action', ms: 0, error: false });
  room.doingEvent(work, 'approval_required', { step: 1, tool: 'computer_action', approval_request: { title: 'Approve computer_action' } });
  assert.equal(work.words.textContent, 'waiting for your approval');
  assert.equal(work.waiting.li.attrs['data-state'], 'waiting');
  assert.equal(work.waiting.li.textContent, 'needs your approval: Approve computer_action');

  room.doingEvent(work, 'approval_resolved', { decision: 'approve', tool: 'computer_action' });
  assert.equal(work.waiting, null);
  assert.equal(work.list.children[1].attrs['data-state'], 'done');
  assert.equal(work.list.children[1].textContent, 'you approved: computer_action');
  assert.equal(work.words.textContent, 'thinking');

  room.doingEvent(work, 'llm_delta', { text: 'All ' });
  assert.equal(work.words.textContent, 'writing the answer');
  room.doingEvent(work, 'llm_delta', { text: 'done.' });
  room.doingEnd(work, 'done');
  assert.equal(work.now.hidden, true, 'the live line goes when the turn is over');
  assert.equal(ex.host.hidden, false, 'the list of what it did stays');
  assert.equal(ex.host.attrs['data-state'], 'done');

  room.doingEvent(work, 'llm_delta', { text: 'never' });
  assert.equal(work.words.textContent, 'writing the answer', 'the helper stays usable after end');
});

test('a plain one-step answer leaves no trace; a waiting approval keeps its line', () => {
  const { room } = bootRoom();
  const ex = makeExchange();
  const plain = room.doingBegin(ex.row);
  room.doingPhase(plain, 'working', 'thinking');
  assert.equal(ex.host.hidden, false, 'thinking shows while the turn runs');
  assert.equal(plain.words.textContent, 'thinking');
  room.doingEvent(plain, 'llm_delta', { text: 'hello' });
  assert.equal(plain.words.textContent, 'writing the answer');
  room.doingEnd(plain, 'done');
  assert.equal(ex.host.hidden, true, 'nothing to list folds the block away');
  assert.equal(plain.rows, 0);
  assert.equal(plain.list.children.length, 0);

  const waiting = room.doingBegin(ex.row);
  room.doingEvent(waiting, 'approval_required', { step: 1, tool: 'computer_action', approval_request: { title: 'Approve computer_action' } });
  assert.equal(ex.host.hidden, false);
  room.doingEnd(waiting, 'waiting');
  assert.equal(ex.host.hidden, false);
  assert.equal(waiting.now.hidden, false);
  assert.equal(waiting.words.textContent, 'waiting for your approval');
  assert.equal(ex.host.attrs['data-state'], 'waiting');
});

test('stopping a turn and a failed turn hide the live line and keep what happened', () => {
  const { room } = bootRoom();
  const ex = makeExchange();
  const work = room.doingBegin(ex.row);
  room.doingEvent(work, 'tool_call', { step: 1, tool: 'shell', args: { command: 'dir' } });
  room.doingEvent(work, 'run_error', { error: 'provider timed out' });
  assert.equal(work.words.textContent, 'stopped: provider timed out');
  assert.equal(work.now.attrs['data-state'], 'failed');
  room.doingEnd(work, 'failed');
  assert.equal(work.now.hidden, true);
  assert.equal(ex.host.hidden, false);
  assert.equal(ex.host.attrs['data-state'], 'failed');

  const empty = room.doingBegin(ex.row);
  room.doingEnd(empty, 'stopped');
  assert.equal(ex.host.hidden, true);
});

test('the thread-level line shows background work only, never inside a turn, first in the DOM', () => {
  const { room, thread } = bootRoom();
  const exchange = makeNode('section', 'exchange');
  thread.appendChild(exchange);

  room.paintThreadNow({ turn: { active: false }, jobs: 0, waiting: 0, browser: { open: false, busy: false }, task: false, line: 'Nothing running.' });
  assert.equal(thread.querySelector('.thread-now'), null, 'idle adds no markup to the thread');

  room.paintThreadNow({ turn: { active: false }, jobs: 0, waiting: 0, browser: { open: true, busy: true }, task: false, line: 'browsing: Example Domain' });
  const row = thread.querySelector('.thread-now');
  assert.ok(row, 'browsing shows a thread line');
  assert.equal(row.parentNode, thread);
  assert.equal(thread.children[0], row, 'first in the DOM, so the newest exchange stays last-child');
  assert.equal(thread.children[thread.children.length - 1], exchange);
  assert.equal(row.hidden, false);
  assert.equal(row.attrs['data-state'], 'working');
  assert.equal(row.lastChild.textContent, 'Rover is browsing: Example Domain');

  room.paintThreadNow({ turn: { active: false }, jobs: 2, waiting: 0, browser: { open: false, busy: false }, task: false, line: 'working on runtime.turn (running)' });
  assert.equal(row.lastChild.textContent, 'Rover is working on runtime.turn (running)');
  assert.equal(thread.querySelectorAll('.thread-now').length, 1, 'one line, reused');

  room.paintThreadNow({ turn: { active: false }, jobs: 0, waiting: 1, browser: { open: false, busy: false }, task: false, line: 'waiting for your approval' });
  assert.equal(row.lastChild.textContent, 'Rover is waiting for your approval');
  assert.equal(row.attrs['data-state'], 'waiting');

  room.paintThreadNow({ turn: { active: true, doing: 'thinking' }, jobs: 0, waiting: 1, browser: { open: false, busy: false }, task: false, line: 'thinking' });
  assert.equal(row.hidden, true, 'the chat activity already shows the turn');

  room.paintThreadNow({ turn: { active: false }, jobs: 0, waiting: 0, browser: { open: true, busy: false }, task: false, line: 'browser open: Example Domain' });
  assert.equal(row.hidden, true, 'an idle open browser is not activity');

  const nowRow = thread.querySelector('.thread-now');
  assert.ok(!nowRow.className.split(/\s+/).includes('exchange'), 'the thread line is not an exchange');
  assert.ok(!nowRow.className.split(/\s+/).includes('reply'), 'the thread line is not a reply');
  for (const sel of ['table', 'canvas', 'feed', 'kpi', 'receipt']) {
    assert.equal(thread.querySelectorAll('.' + sel).length, 0);
  }
});
