'use strict';
/**
 * UI audit leftovers (items 1-13): Home attention overflow / dismiss vs never
 * show / inline approval rows, event-driven kernel refresh, Computer KPI model,
 * telemetry detail for pc_monitor + rover_notice, Room feed incremental paint,
 * companion focus ring + Goals wording, presence overlay rationale + HOLO
 * palette, rover.css token cleanup, docs.
 *
 * Behaviour tests extract the real functions from the served files and run
 * them against small fake objects, same style as attention-lead.test.js and
 * live-rail-actions.test.js.
 *
 * Run: node --test tests/js/ui-audit-leftovers.test.js
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ROOT = path.join(__dirname, '..', '..');
const STATIC = path.join(ROOT, 'gateway', 'static');
const read = (...parts) => fs.readFileSync(path.join(...parts), 'utf8');

const NEXUS = read(STATIC, 'nexus.js');
const CONTROL_ROOM = read(STATIC, 'control-room.js');
const ROOM_LIVE = read(STATIC, 'room-live.js');
const ROVER_CSS = read(STATIC, 'rover.css');
const COMPANION_CSS = read(STATIC, 'companion.css');
const COMPANION_HTML = read(STATIC, 'companion.html');
const CONTROL_HTML = path.join(ROOT, 'gateway', 'control.html');
const PRESENCE_JS = read(STATIC, 'presence', 'app.js');
const PRESENCE_CSS = read(STATIC, 'presence', 'app.css');
const PRESENCE_HTML = read(STATIC, 'presence', 'index.html');
const DOCS = read(ROOT, 'docs', 'UI_PANEL_DESIGN.md');

/** Extract a top-level function declaration by balanced braces. */
function fnSource(src, name) {
  const start = src.indexOf(`function ${name}(`);
  assert.ok(start !== -1, `${name} exists`);
  let depth = 0;
  for (let i = src.indexOf('{', start); i < src.length; i += 1) {
    if (src[i] === '{') depth += 1;
    else if (src[i] === '}') {
      depth -= 1;
      if (depth === 0) return src.slice(start, i + 1);
    }
  }
  throw new Error(`unbalanced ${name}`);
}

function sliceFrom(src, startMarker, endMarker) {
  const start = src.indexOf(startMarker);
  assert.ok(start !== -1, `start marker: ${startMarker}`);
  const end = src.indexOf(endMarker, start);
  assert.ok(end > start, `end marker after ${startMarker}: ${endMarker}`);
  return src.slice(start, end);
}

function makeStore() {
  const map = {};
  return {
    map,
    getItem(k) { return Object.prototype.hasOwnProperty.call(map, k) ? map[k] : null; },
    setItem(k, v) { map[k] = String(v); },
    removeItem(k) { delete map[k]; },
  };
}

// ---------------------------------------------------------------- attention
function attentionSandbox() {
  const escLine = NEXUS.slice(NEXUS.indexOf('const esc = '), NEXUS.indexOf('\n', NEXUS.indexOf('const esc = ')));
  const store = makeStore();
  const sandbox = { localStorage: store };
  vm.createContext(sandbox);
  const code = [
    escLine,
    sliceFrom(NEXUS, 'const ATTENTION_DISMISS_KEY=', 'function attentionRowHtml('),
    fnSource(NEXUS, 'attentionRowHtml'),
    'this.attentionKey = attentionKey; this.attentionAction = attentionAction; this.attentionView = attentionView;',
    'this.attentionDismissed = attentionDismissed; this.dismissAttention = dismissAttention; this.attentionRowHtml = attentionRowHtml;',
    'this.KEYS = { soft: ATTENTION_DISMISS_KEY, hard: ATTENTION_FORGOT_KEY };',
  ].join('\n');
  vm.runInContext(code, sandbox);
  return { api: sandbox, store };
}

test('attentionView filters dismissed items before capping and reports overflow', () => {
  const { api } = attentionSandbox();
  const items = Array.from({ length: 10 }, (_, i) => ({ title: `Item ${i}`, detail: 'd', severity: 'high' }));
  const full = api.attentionView(items, [], 8, false);
  assert.equal(full.rows.length, 8);
  assert.equal(full.extra, 2);
  assert.equal(full.total, 10);
  assert.equal(full.rows[0].title, 'Item 0');
  const expanded = api.attentionView(items, [], 8, true);
  assert.equal(expanded.rows.length, 10);
  assert.equal(expanded.extra, 0);
  assert.equal(expanded.total, 10);
  // Dismissing is removed BEFORE the cap, so a fresh item is never pushed
  // behind a hidden row.
  const dismissed = items.slice(0, 2).map(api.attentionKey);
  const after = api.attentionView(items, dismissed, 8, false);
  assert.equal(after.total, 8);
  assert.equal(after.rows.length, 8);
  assert.equal(after.extra, 0);
  assert.equal(after.rows[0].title, 'Item 2');
  // Empty / junk inputs never throw.
  assert.deepEqual(JSON.parse(JSON.stringify(api.attentionView(null, null, 0, false))), { rows: [], extra: 0, total: 0 });
  const one = api.attentionView([{ title: 'x' }], ['nope'], undefined, false);
  assert.equal(one.total, 1);
});

test('dismissAttention: Dismiss is a capped 50-entry history, Never show is permanent', () => {
  const { api, store } = attentionSandbox();
  assert.equal(api.KEYS.soft, 'rover_attention_dismissed_v1');
  assert.equal(api.KEYS.hard, 'rover_attention_forgotten_v1');
  for (let i = 0; i < 60; i += 1) api.dismissAttention(`soft-${i}`, false);
  const soft = JSON.parse(store.map['rover_attention_dismissed_v1']);
  assert.equal(soft.length, 50);
  assert.ok(!soft.includes('soft-0'), 'oldest dismissed key ages out');
  assert.ok(soft.includes('soft-59'));
  assert.equal(store.map['rover_attention_forgotten_v1'], undefined);

  api.dismissAttention('perm-1', true);
  assert.equal(api.attentionDismissed().includes('perm-1'), true);
  assert.equal(store.map['rover_attention_forgotten_v1'], JSON.stringify(['perm-1']));
  // 80 more soft dismissals cannot evict the permanent key.
  for (let i = 0; i < 80; i += 1) api.dismissAttention(`later-${i}`, false);
  assert.equal(api.attentionDismissed().includes('perm-1'), true);
  const hard = JSON.parse(store.map['rover_attention_forgotten_v1']);
  assert.deepEqual(hard, ['perm-1']);
  // Permanent forget also removes the key from the soft ring; combinations
  // never duplicate a key.
  api.dismissAttention('soft-59', true);
  const both = api.attentionDismissed();
  assert.equal(both.filter((k) => k === 'soft-59').length, 1);
  assert.equal(both.includes('perm-1'), true);
  // Empty key is ignored.
  api.dismissAttention('', true);
  assert.deepEqual(JSON.parse(store.map['rover_attention_forgotten_v1']), ['perm-1', 'soft-59']);
});

test('attentionRowHtml renders up to 3 inline approval rows with approve/deny actions', () => {
  const { api } = attentionSandbox();
  const requests = ['r1', 'r2', 'r3', 'r4'].map((id) => ({
    id, title: `Ask ${id}`, tool: 'shell_execute', summary: `run ${id} <b>`,
  }));
  const item = {
    title: '4 approval request(s) waiting', detail: '2 older', severity: 'high', source: 'permissions',
    target: 'approvals', ids: ['r1', 'r2', 'r3', 'r4'], requests,
  };
  const html = api.attentionRowHtml(item);
  assert.equal((html.match(/class="att-request"/g) || []).length, 3);
  assert.ok(html.includes('<span class="att-requests">'));
  assert.ok(html.includes('data-request-id="r1"'));
  assert.ok(!html.includes('data-request-id="r4"'));
  assert.ok(html.includes('data-attention-resolve="approve" data-request-id="r1">Approve</button>'));
  assert.ok(html.includes('data-attention-resolve="deny" data-request-id="r1">Deny</button>'));
  assert.ok(html.includes('data-goto="approvals"'));
  assert.ok(html.includes('>Review</button>'));
  // Permissions and safety items cannot be dismissed or forgotten.
  assert.ok(!html.includes('data-attention-dismiss'));
  assert.ok(!html.includes('data-attention-forget'));
  const safety = api.attentionRowHtml({ title: 'Stopped', detail: 'x', source: 'safety', target: 'safety' });
  assert.ok(!safety.includes('data-attention-dismiss'));
  assert.ok(safety.includes('data-goto="safety"'));
  // Untrusted text is escaped; a regular item keeps Dismiss + Never show.
  const plain = api.attentionRowHtml({ title: '<img src=x>', detail: 'd', source: 'jobs', target: 'jobs' });
  assert.ok(!plain.includes('<img'));
  assert.ok(plain.includes('&lt;img src=x&gt;'));
  assert.ok(plain.includes('data-attention-dismiss='));
  assert.ok(plain.includes('data-attention-forget='));
  assert.ok(plain.includes('>Diagnose</button>'));
  assert.ok(!plain.includes('class="att-requests"'));
});

test('Home renders the overflow row as attention-more, never as an attention-item', () => {
  const render = fnSource(NEXUS, 'renderAttention');
  assert.ok(render.includes('attentionView(kernel && kernel.attention, dismissed, 8, !!state.attentionExpanded)'));
  assert.ok(render.includes('<li class="attention-more">'));
  assert.ok(render.includes('data-attention-toggle='));
  assert.ok(render.includes('Show all'));
  assert.ok(render.includes('Show fewer'));
  const moreRow = (render.match(/class="attention-more"[^>]*>/) || [''])[0];
  assert.ok(!/attention-item/.test(moreRow));
  const wire = fnSource(NEXUS, 'wireAttentionClick');
  assert.ok(wire.includes("api('/permissions/pending/resolve',{method:'POST'"));
  assert.ok(wire.includes('id:rid,decision:decision'));
  assert.ok(wire.includes("decision==='approve'?30:null"));
  assert.ok(wire.includes("decision==='approve'?1:null"));
  assert.ok(wire.includes("retry:decision==='approve'"));
  assert.ok(wire.includes('refreshKernel()'));
  assert.ok(wire.includes('state.attentionBusy'));
});

test('kernel refresh is event-driven: relevant events only, debounced, slow fallback', () => {
  const sandbox = {};
  vm.createContext(sandbox);
  vm.runInContext(
    sliceFrom(NEXUS, 'const KERNEL_EVENT_RE=', 'function scheduleKernelRefresh(')
      + '\nthis.kernelEventRelevant = kernelEventRelevant;',
    sandbox,
  );
  const rel = sandbox.kernelEventRelevant;
  for (const type of ['permission.approval.requested', 'permission.approval.resolved', 'job.updated',
    'job.failed', 'task_started', 'task_finished', 'pc_monitor', 'rover_notice', 'session_failed',
    'emergency_stop', 'emergency_stop_released']) {
    assert.equal(rel({ type }), true, `${type} is relevant`);
  }
  for (const type of ['agent_response', 'speech_ready', 'browser_navigated', 'heartbeat', '', 'pc_monitor_extra']) {
    assert.equal(rel({ type }), false, `${type} is ignored`);
  }
  // presence.changed ticks on every step: only state-changing ones refresh.
  assert.equal(rel({ type: 'presence.changed', data: { state: 'acting', rationale: 'x' } }), false);
  assert.equal(rel({ type: 'presence.changed', data: { state: 'waiting_approval' } }), true);
  assert.equal(rel({ type: 'presence.changed', data: { state: 'error' } }), true);
  assert.equal(rel({ type: 'presence.changed', data: { state: 'idle' } }), true);
  assert.equal(rel({ type: 'presence.changed', data: { state: 'sleeping' } }), true);
  assert.equal(rel({ type: 'presence.changed', data: { state: 'acting', run_id: 'run_1' } }), true);
  assert.equal(rel(null), false);

  const sched = fnSource(NEXUS, 'scheduleKernelRefresh');
  assert.ok(sched.includes('}, 350)'), 'debounced 350 ms');
  assert.ok(sched.includes('if(kernelLive.timer) return;'), 'one trailing refresh per burst');
  const rec = fnSource(NEXUS, 'scheduleKernelReconnect');
  assert.ok(rec.includes('kernelLive.retryMs'));
  const connect = fnSource(NEXUS, 'connectKernelStream');
  assert.ok(connect.includes("'/dashboard/events'"));
  assert.ok(connect.includes("msg.kind==='snapshot'"));
  assert.ok(connect.includes('kernelEventRelevant(msg)'));
  assert.ok(NEXUS.includes('Math.min(30000, kernelLive.retryMs*2)'));
  assert.ok(NEXUS.includes("RoverBus.every('kernel', 30000, refreshKernel, {immediate:false})"));
  assert.ok(!NEXUS.includes("every('kernel', 2500"), 'the 2.5 s poll is gone');
  assert.ok(!/setInterval\(/.test(NEXUS), 'no polling timer added to nexus.js');
});

// ------------------------------------------------------------- control room
function controlRoomSandbox() {
  const sandbox = {};
  vm.createContext(sandbox);
  vm.runInContext(
    fnSource(CONTROL_ROOM, 'tmDetail') + '\n' + fnSource(CONTROL_ROOM, 'computerKpis')
      + '\nthis.tmDetail = tmDetail; this.computerKpis = computerKpis;',
    sandbox,
  );
  return sandbox;
}

test('computerKpis reads task_stats, recording (object or bool) and monitor', () => {
  const { computerKpis } = controlRoomSandbox();
  const byLabel = (rows) => Object.fromEntries(rows.map((r) => [r.label, r.value]));
  const on = byLabel(computerKpis({
    active: true, task_stats: { running: 2, total: 5 }, recording: { running: true }, monitor: { active: true },
  }));
  assert.deepEqual(on, { control: 'active', running: '2', 'total tasks': '5', recording: 'on', 'PC watch': 'watching' });
  const off = byLabel(computerKpis({ active: false, task_stats: { running: 0, total: 0 }, recording: { running: false }, monitor: { active: false } }));
  assert.deepEqual(off, { control: 'halted', running: '0', 'total tasks': '0', recording: 'off', 'PC watch': 'off' });
  // Flat bool recording, legacy recorder key, missing monitor.
  assert.equal(byLabel(computerKpis({ recording: true })).recording, 'on');
  assert.equal(byLabel(computerKpis({ recorder: { running: true } })).recording, 'on');
  assert.equal(byLabel(computerKpis({ recorder: { running: false } })).recording, 'off');
  assert.equal(byLabel(computerKpis({})).recording, 'off');
  assert.equal(byLabel(computerKpis({ monitor: null }))['PC watch'], 'off');
  assert.equal(byLabel(computerKpis({ monitor: true }))['PC watch'], 'off');
  // Legacy stats key + running at top level still count.
  const legacy = byLabel(computerKpis({ stats: { total: 3 }, running: 1 }));
  assert.equal(legacy.running, '1');
  assert.equal(legacy['total tasks'], '3');
  // Junk input yields the safe zero row set.
  assert.equal(computerKpis(null).length, 5);
  assert.equal(byLabel(computerKpis('nope')).control, 'halted');
  assert.ok(CONTROL_ROOM.includes('window.RoverTelemetry = { tmAppend, tmDetail, tmHumanType, refreshTelemetry, connectTmStream, seenCount: () => TM_SEEN.size, computerKpis };'));
  assert.ok(CONTROL_ROOM.includes('cells.innerHTML = computerKpis(st).map((row) => kpi(row.value, row.label)).join("");'));
  assert.ok(CONTROL_ROOM.includes('RoverBus.every("computer"'));
});

test('tmDetail describes pc_monitor and rover_notice events', () => {
  const { tmDetail } = controlRoomSandbox();
  const ev = (type, data) => ({ type, data });
  assert.equal(tmDetail(ev('pc_monitor', { event: 'observation', window: 'Notepad', text: 'hello world' })), 'Notepad: hello world');
  assert.equal(tmDetail(ev('pc_monitor', { event: 'observation', text: 'plain' })), 'plain');
  assert.equal(tmDetail(ev('pc_monitor', { event: 'alert', message: 'suspicious dialog' })), 'suspicious dialog');
  assert.equal(tmDetail(ev('pc_monitor', { event: 'alert' })), 'alert');
  assert.equal(tmDetail(ev('pc_monitor', { event: 'suggestion', text: 'take a break' })), 'idea: take a break');
  assert.equal(tmDetail(ev('pc_monitor', { event: 'started' })), 'watching your PC');
  assert.equal(tmDetail(ev('pc_monitor', { event: 'stopped' })), 'stopped watching');
  assert.equal(tmDetail(ev('pc_monitor', { event: 'fallback', text: 'no vision model' })), 'fallback: no vision model');
  assert.equal(tmDetail(ev('pc_monitor', { event: 'fallback' })), 'fallback: text only');
  assert.equal(tmDetail(ev('pc_monitor', { text: 'something' })), 'something');
  assert.equal(tmDetail(ev('pc_monitor', {})), 'update');
  assert.equal(tmDetail(ev('rover_notice', { title: 'Update', text: 'ready to install' })), 'Update - ready to install');
  assert.equal(tmDetail(ev('rover_notice', { text: 'just text' })), 'just text');
  assert.equal(tmDetail(ev('rover_notice', {})), '');
  // Existing branches unchanged.
  assert.equal(tmDetail(ev('permission.approval.requested', { tool: 'shell_execute' })), 'shell_execute');
  assert.equal(tmDetail(ev('job.completed', { status: 'succeeded' })), 'succeeded');
  assert.equal(tmDetail({ command: 'pc_monitor' }), 'pc_monitor');
  assert.equal(tmDetail(null), '');
});

// -------------------------------------------------------------- room-live
function fakeNode(tag) {
  const el = { tagName: String(tag || 'li').toUpperCase(), children: [], attrs: {}, className: '', textContent: '', parentNode: null };
  Object.defineProperty(el, 'firstChild', { get() { return el.children[0] || null; } });
  Object.defineProperty(el, 'nextSibling', {
    get() {
      if (!el.parentNode) return null;
      const sib = el.parentNode.children;
      const i = sib.indexOf(el);
      return i >= 0 ? (sib[i + 1] || null) : null;
    },
  });
  el.appendChild = (c) => {
    if (c.parentNode) c.parentNode.removeChild(c);
    el.children.push(c); c.parentNode = el; return c;
  };
  el.insertBefore = (c, ref) => {
    if (c.parentNode) c.parentNode.removeChild(c);
    const i = ref ? el.children.indexOf(ref) : -1;
    if (i < 0) el.children.push(c); else el.children.splice(i, 0, c);
    c.parentNode = el; return c;
  };
  el.removeChild = (c) => {
    const i = el.children.indexOf(c);
    if (i >= 0) { el.children.splice(i, 1); c.parentNode = null; }
    return c;
  };
  el.setAttribute = (k, v) => { el.attrs[k] = String(v); };
  el.getAttribute = (k) => (Object.prototype.hasOwnProperty.call(el.attrs, k) ? el.attrs[k] : null);
  return el;
}

function feedSandbox() {
  const listEl = fakeNode('ol');
  const emptyEl = fakeNode('p');
  const env = { listEl, emptyEl };
  const sandbox = {
    env,
    data: { feed: [] },
    MAX_FEED: 30,
    document: { createElement: (t) => fakeNode(t) },
    $: (id) => (id === 'liveFeed' ? env.listEl : id === 'liveFeedEmpty' ? env.emptyEl : null),
    clear: (node) => { while (node && node.firstChild) node.removeChild(node.firstChild); },
    span: (cls, text) => { const s = fakeNode('span'); s.className = cls; s.textContent = text; return s; },
    timeOf: () => '00:00',
  };
  vm.createContext(sandbox);
  const push = sliceFrom(ROOM_LIVE, 'var feedSeq = 0;', 'function handleBrowserEvent(');
  vm.runInContext(
    [fnSource(ROOM_LIVE, 'feedKey'), fnSource(ROOM_LIVE, 'feedRow'), fnSource(ROOM_LIVE, 'paintFeed'), push,
      'this.pushFeed = pushFeed; this.paintFeed = paintFeed; this.feedKey = feedKey;'].join('\n'),
    sandbox,
  );
  return { sandbox, env };
}

const feedKeys = (listEl) => listEl.children.map((c) => c.getAttribute('data-feed-key'));

test('room activity feed prepends one keyed row and keeps existing row nodes', () => {
  const { sandbox, env } = feedSandbox();
  const { pushFeed, paintFeed } = sandbox;
  pushFeed({ ts: '1', label: 'you', text: 'first' });
  pushFeed({ id: 'evt-1', ts: '2', label: 'tool', text: 'second' });
  assert.equal(sandbox.data.feed[0]._k, 'e:evt-1');
  assert.equal(sandbox.data.feed[1]._k, 'l:1');
  paintFeed();
  assert.deepEqual(feedKeys(env.listEl), ['e:evt-1', 'l:1']);
  assert.equal(env.emptyEl.hidden, true, 'empty note hidden while rows exist');
  const rowOne = env.listEl.children[0];
  const rowTwo = env.listEl.children[1];
  assert.equal(rowOne.children.length, 3);
  assert.equal(rowOne.children[0].textContent, '00:00');
  assert.equal(rowOne.children[1].textContent, 'tool');
  assert.equal(rowOne.children[2].textContent, 'second');
  assert.equal(rowTwo.children[2].textContent, 'first');

  // A new event lands in front; the two existing rows are the SAME nodes.
  pushFeed({ id: 'evt-2', ts: '3', label: 'job', text: 'third' });
  paintFeed();
  assert.deepEqual(feedKeys(env.listEl), ['e:evt-2', 'e:evt-1', 'l:1']);
  assert.equal(env.listEl.children[1], rowOne, 'existing row node reused');
  assert.equal(env.listEl.children[2], rowTwo, 'existing row node reused');
  assert.notEqual(env.listEl.children[0], rowOne);

  // Repainting the same state touches no nodes.
  paintFeed();
  assert.equal(env.listEl.children[1], rowOne);
  assert.equal(env.listEl.children.length, 3);

  // A client-side note (no id) gets a local key.
  pushFeed({ ts: '4', label: 'you', text: 'typed' });
  assert.equal(sandbox.data.feed[0]._k, 'l:2');
  paintFeed();
  assert.deepEqual(feedKeys(env.listEl), ['l:2', 'e:evt-2', 'e:evt-1', 'l:1']);
});

test('room activity feed caps at MAX_FEED and drops the tail row', () => {
  const { sandbox, env } = feedSandbox();
  const { pushFeed, paintFeed } = sandbox;
  for (let i = 0; i < 40; i += 1) pushFeed({ id: `evt-${i}`, ts: String(i), label: 'job', text: `row ${i}` });
  assert.equal(sandbox.data.feed.length, 30);
  paintFeed();
  const keys = feedKeys(env.listEl);
  assert.equal(keys.length, 30);
  assert.equal(keys[0], 'e:evt-39');
  assert.equal(keys[29], 'e:evt-10');
  const kept = env.listEl.children[28];
  assert.equal(kept.getAttribute('data-feed-key'), 'e:evt-11');
  pushFeed({ id: 'evt-40', ts: '41', label: 'job', text: 'row 40' });
  paintFeed();
  const after = feedKeys(env.listEl);
  assert.equal(after.length, 30);
  assert.equal(after[0], 'e:evt-40');
  assert.ok(!after.includes('e:evt-10'), 'oldest row trimmed');
  assert.equal(after[29], 'e:evt-11');
  assert.equal(env.listEl.children[29], kept, 'surviving tail row is the same node');
  assert.equal(env.emptyEl.hidden, true);
});

test('room activity feed falls back to a rebuild when insertBefore is unavailable', () => {
  const { sandbox, env } = feedSandbox();
  env.listEl.insertBefore = undefined;
  const { pushFeed, paintFeed } = sandbox;
  pushFeed({ id: 'evt-a', label: 'tool', text: 'a' });
  pushFeed({ id: 'evt-b', label: 'tool', text: 'b' });
  paintFeed();
  assert.deepEqual(feedKeys(env.listEl), ['e:evt-b', 'e:evt-a']);
  assert.equal(env.emptyEl.hidden, true);
  const before = env.listEl.children.slice();
  paintFeed();
  assert.deepEqual(feedKeys(env.listEl), ['e:evt-b', 'e:evt-a']);
  assert.notEqual(env.listEl.children[0], before[0], 'fallback clears and rebuilds');
  sandbox.data.feed.length = 0;
  paintFeed();
  assert.equal(env.listEl.children.length, 0);
  assert.equal(env.emptyEl.hidden, false, 'empty note shown when there are no rows');
});

test('room-live source keeps the reconnect pin and the keyed row attribute', () => {
  assert.ok(ROOM_LIVE.includes('}, 2500);'), 'reconnect delay is still 2.5 s');
  assert.ok(ROOM_LIVE.includes('li.setAttribute("data-feed-key", key)'));
  assert.ok(ROOM_LIVE.includes('typeof listEl.insertBefore === "function"'));
  assert.ok(!ROOM_LIVE.includes('setInterval('), 'no interval added');
  assert.ok(ROOM_LIVE.includes('var MAX_FEED = 30;'));
  assert.ok(ROOM_LIVE.includes('if (data.seen[id]) return;'));
});

// ------------------------------------------------------------- companion
test('companion focus rings use the HOLO cyan ring, not neutral gray', () => {
  assert.ok(COMPANION_CSS.includes('.call:focus-visible { outline: none; box-shadow: 0 0 0 3px rgba(34, 211, 238, 0.42); }'));
  assert.ok(COMPANION_CSS.includes('.mic:focus-visible { outline: none; box-shadow: 0 0 0 3px rgba(34, 211, 238, 0.42); }'));
  assert.ok(!COMPANION_CSS.includes('rgba(236, 236, 238, 0.18)'));
  // The call control pins stay put.
  for (const pin of ['.call {', '.call svg {', '.call:hover', '.call[aria-disabled="true"]', '.call[data-state="on"]']) {
    assert.ok(COMPANION_CSS.includes(pin), pin);
  }
  assert.ok(!COMPANION_CSS.includes('setInterval('));
});

test('companion live rail says Goals while the link still targets the missions tab id', () => {
  assert.ok(COMPANION_HTML.includes('<ul class="live-list" id="liveGoalList" aria-label="Goals"></ul>'));
  assert.ok(COMPANION_HTML.includes('<p class="live-empty" id="liveGoalEmpty">No goals yet.</p>'));
  assert.ok(COMPANION_HTML.includes('<a id="liveGoalsLink" href="/control?tab=missions">Goals</a>'));
  assert.ok(!/>Missions</.test(COMPANION_HTML));
  assert.ok(!COMPANION_HTML.includes('aria-label="Missions"'));
  assert.ok(!/No missions yet/.test(COMPANION_HTML));
  assert.equal((COMPANION_HTML.match(/<input/g) || []).length, 1);
  assert.ok(/id="mic"[^>]*aria-disabled="true"/.test(COMPANION_HTML));
  const rail = COMPANION_HTML.slice(COMPANION_HTML.indexOf('class="live-rail'), COMPANION_HTML.indexOf('</aside>', COMPANION_HTML.indexOf('class="live-rail')));
  assert.ok(rail.indexOf('liveWait') < rail.indexOf('livePcTitle') && rail.indexOf('livePcTitle') < rail.indexOf('liveGoalsTitle'));
  assert.ok(COMPANION_HTML.indexOf('/static/companion.js') < COMPANION_HTML.indexOf('/static/room-live.js'));
});

// -------------------------------------------------------------- presence
function presenceSandbox() {
  const bubble = { offsetWidth: 140, offsetHeight: 38, style: {}, dataset: {} };
  const bubbleTitle = { textContent: '', hidden: true };
  const bubbleText = { textContent: '' };
  const srEl = { textContent: '' };
  const bubbleState = { text: '', title: '', pending: '', titlePending: '', spokenId: '' };
  const state = { say: null, rationale: '', name: 'idle' };
  const labelEl = { dataset: { tone: 'idle' } };
  const sandbox = {
    bubble, bubbleTitle, bubbleText, srEl, bubbleState, state, labelEl,
    char: { x: 200, y: 200, r: 44 },
    viewport: { w: 900, h: 700 },
    clamp: (v, lo, hi) => Math.max(lo, Math.min(hi, v)),
    typingNow: () => false,
  };
  vm.createContext(sandbox);
  vm.runInContext(
    [fnSource(PRESENCE_JS, 'updateBubble'), fnSource(PRESENCE_JS, 'applyPointTone'),
      'this.updateBubble = updateBubble; this.applyPointTone = applyPointTone;'].join('\n'),
    sandbox,
  );
  return sandbox;
}

test('presence bubble shows the kernel rationale for waiting/error when no say is active', () => {
  const p = presenceSandbox();
  const { state, bubbleState, bubble, bubbleTitle, bubbleText, srEl } = p;

  // waiting + rationale
  state.name = 'waiting';
  state.rationale = 'waiting for approval: shell_execute';
  p.updateBubble(0);
  p.updateBubble(0);
  assert.equal(bubbleState.text, 'waiting for approval: shell_execute');
  assert.equal(bubbleState.title, 'Waiting for you');
  assert.equal(bubbleTitle.textContent, 'Waiting for you');
  assert.equal(bubbleTitle.hidden, false);
  assert.equal(bubbleText.textContent, 'waiting for approval: shell_execute');
  assert.equal(bubble.dataset.visible, 'true');
  assert.equal(srEl.textContent, 'Waiting for you: waiting for approval: shell_execute');

  // error + rationale
  state.name = 'error';
  state.rationale = 'model backend unreachable';
  p.updateBubble(0);
  p.updateBubble(0);
  assert.equal(bubbleState.text, 'model backend unreachable');
  assert.equal(bubbleState.title, 'Error');
  assert.equal(bubbleTitle.textContent, 'Error');

  // A live say always wins over the rationale.
  state.say = { text: 'Done, two files changed.', title: 'Rover', expires_at: Date.now() / 1000 + 60 };
  state.name = 'waiting';
  state.rationale = 'waiting for approval: shell';
  p.updateBubble(0);
  p.updateBubble(0);
  assert.equal(bubbleState.text, 'Done, two files changed.');
  assert.equal(bubbleState.title, 'Rover');

  // No say and no rationale (or idle state) clears the bubble.
  state.say = null;
  state.name = 'idle';
  state.rationale = 'stale rationale while idle';
  p.updateBubble(0);
  assert.equal(bubbleState.text, '');
  assert.equal(bubble.dataset.visible, 'false');
  state.name = 'waiting';
  state.rationale = '';
  p.updateBubble(0);
  assert.equal(bubbleState.text, '');
  assert.equal(bubble.dataset.visible, 'false');
});

test('presence label tone follows the current state even when the point id is unchanged', () => {
  const p = presenceSandbox();
  const tone = () => p.labelEl.dataset.tone;
  assert.equal(p.applyPointTone(), 'idle');
  p.state.name = 'waiting';
  assert.equal(p.applyPointTone(), 'waiting');
  assert.equal(tone(), 'waiting');
  p.state.name = 'error';
  assert.equal(p.applyPointTone(), 'error');
  assert.equal(tone(), 'error');
  p.state.name = 'acting';
  assert.equal(p.applyPointTone(), 'idle');
  assert.equal(tone(), 'idle');

  // setPoint: a new state while the same point stays on screen still retones,
  // and a relabelled point drops the cached label size.
  const choreo = {
    id: null, rect: null, label: '', startedAt: 0, totalMs: 0, fadingOut: false, fadeAt: 0,
  };
  const labelText = { textContent: '' };
  const srEl = { textContent: '' };
  const sandbox = {
    choreo, labelEl: { dataset: { tone: 'idle', w: '80', h: '20' } }, labelText, srEl,
    origin: { x: 0, y: 0 }, state: { name: 'waiting' },
  };
  vm.createContext(sandbox);
  vm.runInContext(
    fnSource(PRESENCE_JS, 'applyPointTone') + '\n' + fnSource(PRESENCE_JS, 'setPoint')
      + '\nthis.setPoint = setPoint;',
    sandbox,
  );
  sandbox.setPoint({ id: 'p1', x: 10, y: 20, w: 30, h: 40, label: 'Approve', ttl_ms: 4000 }, 100);
  assert.equal(sandbox.labelEl.dataset.tone, 'waiting');
  assert.equal(sandbox.labelText.textContent, 'Approve');
  assert.equal(sandbox.choreo.id, 'p1');
  sandbox.state.name = 'error';
  sandbox.choreo.startedAt = 111;
  sandbox.setPoint({ id: 'p1', x: 10, y: 20, w: 30, h: 40, label: 'Approve', ttl_ms: 4000 }, 200);
  assert.equal(sandbox.labelEl.dataset.tone, 'error', 'same id still retones');
  assert.equal(sandbox.choreo.startedAt, 111, 'same id does not restart the arrow');
  // Relabel drops the measured width/height cache so the label is re-measured.
  sandbox.setPoint({ id: 'p1', x: 10, y: 20, w: 30, h: 40, label: 'Deny', ttl_ms: 4000 }, 300);
  assert.equal(sandbox.choreo.label, 'Deny');
  assert.equal(sandbox.labelText.textContent, 'Deny');
  assert.equal('w' in sandbox.labelEl.dataset, false);
  assert.equal('h' in sandbox.labelEl.dataset, false);
});

test('presence overlay uses the HOLO palette and tokens (item 9)', () => {
  assert.ok(PRESENCE_CSS.includes('--ice: #22d3ee;'));
  assert.ok(PRESENCE_CSS.includes('--ember: #ff5d7a;'));
  assert.ok(PRESENCE_CSS.includes('--warn: #ffc35c;'));
  assert.ok(PRESENCE_CSS.includes('--glass: rgba(6, 18, 34, 0.72);'));
  assert.ok(PRESENCE_CSS.includes('--ink: rgba(232, 246, 255, 0.95);'));
  assert.ok(PRESENCE_CSS.includes('"Share Tech Mono"'));
  assert.ok(PRESENCE_CSS.includes('linear-gradient(158deg, #030812 0%, #0a1a2e 44%, #01040a 100%)'));
  assert.ok(!PRESENCE_CSS.includes('#7fe3ff'), 'old mint accent gone');
  assert.ok(!PRESENCE_CSS.includes('rgba(127, 227, 255'), 'old mint rgba gone');
  assert.ok(!PRESENCE_CSS.includes('#ffb08a'), 'old peach ember gone');
  assert.ok(PRESENCE_CSS.includes('.point-label[data-tone="waiting"]'));
  assert.ok(PRESENCE_CSS.includes('.point-label[data-tone="error"]'));
  assert.ok(PRESENCE_HTML.includes('<meta name="theme-color" content="#030812" />'));
  assert.ok(PRESENCE_HTML.includes('<meta name="color-scheme" content="dark" />'));
  // Palette entries per state, all in the HOLO families.
  assert.equal(PRESENCE_JS.split('waiting: { core:').length - 1, 1);
  assert.equal(PRESENCE_JS.split('waiting: { spin:').length - 1, 1);
  assert.ok(PRESENCE_JS.includes('idle: { core: [182, 247, 255], rim: [34, 211, 238], aura: [47, 123, 255] }'));
  assert.ok(PRESENCE_JS.includes('waiting: { core: [255, 233, 199], rim: [255, 195, 92], aura: [206, 140, 48] }'));
  assert.ok(PRESENCE_JS.includes('error: { core: [255, 208, 217], rim: [255, 93, 122], aura: [206, 70, 96] }'));
  assert.ok(!PRESENCE_JS.includes('[127, 227, 255]'));
  assert.ok(PRESENCE_JS.includes('state.rationale = String(snapshot.rationale || "")'));
  assert.ok(PRESENCE_JS.includes('applyPointTone();'));
  assert.ok(PRESENCE_JS.includes('state.visible = snapshot.visible !== false;'));
  assert.ok(PRESENCE_JS.includes('if (PINNED) {'));
  assert.ok(PRESENCE_JS.includes('shell?.show?.();'));
});

// --------------------------------------------------------------- rover.css
test('rover.css pass-2 cleanup: attention CSS added, old grays and purple replaced by tokens', () => {
  for (const rule of ['.att-requests {', '.att-request {', '.att-request strong {', '.att-request small {',
    '.att-request .att-actions {', '.attention-more {', '.attention-more .btn {']) {
    assert.ok(ROVER_CSS.includes(rule), rule);
  }
  for (const old of ['#8b7cf6', '#a9a9bd', '#ececf2', '#f4736b', '#23232e', '#38384a', '#1b1b24', 'rgba(0,0,0,0.85)', 'rgba(33,33,45,0.97)']) {
    assert.ok(!ROVER_CSS.includes(old), `${old} should be tokenised`);
  }
  assert.ok(ROVER_CSS.includes('.memgraph-filter { font: inherit; font-size: 12.5px; line-height: 1.2; padding: 6px 11px; border-radius: 999px; border: 1px solid var(--line-strong); background: var(--surface-2); color: var(--ink);'));
  assert.ok(ROVER_CSS.includes('.memgraph-filter.on { background: var(--violet); border-color: var(--violet); color: var(--bg-deep); font-weight: 600; }'));
  assert.ok(ROVER_CSS.includes('.goal-evidence-list { margin-top: 10px; border-top: 1px solid var(--line); }'));
  assert.ok(ROVER_CSS.includes('.goal-evidence-row { padding: 8px 0; border-bottom: 1px solid var(--line); }'));
  assert.ok(ROVER_CSS.includes('.toast { background: var(--glass); border-color: var(--line-strong); border-radius: 8px; }'));
  assert.ok(ROVER_CSS.includes('text-decoration-color: var(--line-strong); text-underline-offset: 4px;'));
  assert.ok(ROVER_CSS.includes('scrollbar-color: var(--line-strong) transparent;'));
  assert.ok(ROVER_CSS.includes('.tabrail::-webkit-scrollbar-thumb { background: var(--line-strong); border-radius: 2px; }'));
  // The usage-report pin kept its hairlines.
  assert.ok(ROVER_CSS.includes('border-top: 1px solid #161619'));
  assert.ok(ROVER_CSS.includes('border-bottom: 1px solid #1a1a1d'));
  // HOLO tokens are the source of truth.
  assert.ok(ROVER_CSS.includes('--accent: #22d3ee;'));
  assert.ok(ROVER_CSS.includes('--glass: rgba(6, 18, 34, 0.72);'));
  // Balanced braces (this file is not parsed by a real CSS parser here).
  let depth = 0;
  let min = 0;
  for (const ch of ROVER_CSS) {
    if (ch === '{') depth += 1;
    else if (ch === '}') { depth -= 1; if (depth < min) min = depth; }
  }
  assert.equal(depth, 0, 'rover.css braces balance');
  assert.equal(min, 0);
});

// ------------------------------------------------------------------- docs
test('UI_PANEL_DESIGN.md documents HOLO tokens, pass 2 and the audit leftovers', () => {
  assert.ok(DOCS.includes('pass 1 + pass 2 complete'));
  assert.ok(DOCS.includes('UI audit leftovers closed 2026-12-27'));
  assert.ok(DOCS.includes('| Canvas | `--bg` / `--bg-deep` | `#030812` / `#01040a`'));
  assert.ok(DOCS.includes('| Accent | `--accent` / `--accent-strong` / `--neon` / `--accent-ink` | `#22d3ee` / `#67e8f9` / `#2f7bff` / `#b6f4ff` |'));
  assert.ok(DOCS.includes('| Shape | `--radius` / `--radius-sm` | 6px / 4px |'));
  assert.ok(!DOCS.includes('#ececee'), 'old neutral accent removed from the palette table');
  assert.ok(DOCS.includes('Never show'));
  assert.ok(DOCS.includes('rover_attention_forgotten_v1'));
  assert.ok(DOCS.includes('.attention-more'));
  assert.ok(DOCS.includes('theme-color #030812'));
  assert.ok(DOCS.includes('/control?tab=missions'));
  assert.ok(DOCS.includes('computerKpis') && DOCS.includes('tmDetail'));
  assert.ok(DOCS.includes('350 ms') && DOCS.includes('30 s'));
});
