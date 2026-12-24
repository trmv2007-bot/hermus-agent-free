'use strict';
/**
 * Memory map: 3D graph of what Rover remembers + editing a memory
 * -- source-level contract and behaviour in the Node vm harness.
 *
 * The graph is canvas-only and plain scripts, so the pins are: the card sits
 * in the Memory tab after Pinned and recent and before Memory now, it adds no
 * <input> to control.html and no asset file, it reads GET /memory2/graph, an
 * edit sends PATCH /memory2/{id} with the token header, and no timer is added
 * (one requestAnimationFrame loop in the browser).
 *
 * Run: node --test tests/js/memory-graph.test.js
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ROOT = path.join(__dirname, '..', '..');
const ROOM_JS = fs.readFileSync(path.join(ROOT, 'gateway', 'static', 'control-room.js'), 'utf8');
const HTML = fs.readFileSync(path.join(ROOT, 'gateway', 'control.html'), 'utf8');
const CSS = fs.readFileSync(path.join(ROOT, 'gateway', 'static', 'rover.css'), 'utf8');

function makeEl(tag) {
  const el = {
    tagName: (tag || 'div').toUpperCase(),
    children: [], attrs: {}, dataset: {}, style: {}, textContent: '', innerHTML: '',
    className: '', value: '', hidden: false, disabled: false,
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    childElementCount: 0, parentNode: null, firstElementChild: null, lastElementChild: null,
    appendChild(c) { this.children.push(c); c.parentNode = this; this.childElementCount = this.children.length; return c; },
    prepend(c) { this.children.unshift(c); c.parentNode = this; this.childElementCount = this.children.length; },
    append() {}, insertBefore(c) { this.children.push(c); return c; }, removeChild(c) { this.children = this.children.filter((x) => x !== c); return c; },
    remove() {}, focus() {}, blur() {}, scrollTop: 0, scrollHeight: 0, checked: false,
    contains() { return false; },
    setAttribute(k, v) { this.attrs[k] = String(v); }, getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    removeAttribute(k) { delete this.attrs[k]; }, hasAttribute(k) { return k in this.attrs; },
    addEventListener() {}, removeEventListener() {}, closest() { return null; },
    querySelector() { return null; }, querySelectorAll() { return []; },
    getBoundingClientRect() { return { top: 0, left: 0, width: 0, height: 0 }; },
  };
  return el;
}

/** Boot control-room.js with fixed routes and a recording fetch. */
function boot(routes, reply) {
  const els = new Map();
  const el = (sel) => { if (!els.has(sel)) els.set(sel, makeEl('div')); return els.get(sel); };
  const calls = [];
  const document = {
    createElement: (t) => makeEl(t),
    addEventListener() {},
    querySelector: el,
    querySelectorAll: () => [],
    getElementById: (id) => el('#' + id),
    activeElement: null,
  };
  const fetch = async (url, opts = {}) => {
    const p = String(url).split('?')[0];
    const method = String(opts.method || 'GET').toUpperCase();
    calls.push({ method, path: p, body: opts.body ? JSON.parse(opts.body) : null, headers: opts.headers || {} });
    const hit = typeof reply === 'function' ? reply(method, p, opts) : (routes[p] || routes[method + ' ' + p] || {});
    const ok = !(hit && hit.__status && hit.__status >= 400);
    const status = (hit && hit.__status) || (ok ? 200 : 400);
    const payload = hit && hit.__status ? hit.body : hit;
    return { ok, status, headers: { get: () => null }, text: async () => JSON.stringify(payload) };
  };
  const sandbox = {
    console, Date, setTimeout, clearTimeout,
    document, fetch,
    location: { search: '', pathname: '/control', hash: '', protocol: 'http:', host: 'localhost:8000' },
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    history: { replaceState() {} },
    WebSocket: function () { this.close = () => {}; this.send = () => {}; },
    EventSource: function () { this.close = () => {}; },
    setInterval: () => 0, clearInterval: () => {},
    navigator: { mediaDevices: null, clipboard: null, getUserMedia: null },
    matchMedia: () => ({ matches: false, addEventListener() {}, addListener() {} }),
    requestAnimationFrame: () => 1, cancelAnimationFrame: () => {},
    Audio: function () { this.play = () => Promise.resolve(); this.pause = () => {}; },
    speechSynthesis: { speak() {}, cancel() {} },
  };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(ROOM_JS, sandbox, { filename: 'control-room.js' });
  return { ctx: sandbox, el, calls };
}

const settle = () => new Promise((r) => setTimeout(r, 10));
const graphPayload = () => ({
  nodes: [
    { id: 11, kind: 'semantic', content: 'Rishi codes on Windows with Edge', importance: 7, pinned: true, used: 3, created_at: '2026-12-20T10:00:00Z', truncated: false },
    { id: 12, kind: 'episodic', content: 'A long memory that was cut in the graph payload and needs the full row before editing', importance: 2, pinned: false, used: 0, created_at: '2026-12-21T10:00:00Z', truncated: true },
    { id: 13, kind: 'procedural', content: 'Run tests before claiming done', importance: 5, pinned: false, used: 1, created_at: '2026-12-22T10:00:00Z', truncated: false },
  ],
  links: [
    { source: 11, target: 13, weight: 0.8, reason: 'shared topic' },
    { source: 11, target: 99, weight: 0.5, reason: 'dangling link is ignored' },
  ],
  total: 3, truncated: false,
});

// ---------------------------------------------------------------------------
// Static contract
// ---------------------------------------------------------------------------
test('Memory map card sits after Pinned and recent, before Memory now, with one canvas and no new input', () => {
  const memStart = HTML.indexOf('id="tab-memory"');
  const mem = HTML.slice(memStart, HTML.indexOf('<!-- ============ PRESENCE', memStart));
  const aboutAt = mem.indexOf('id="memoryAboutCard"');
  const summaryAt = mem.indexOf('id="memorySummaryCard"');
  const graphAt = mem.indexOf('id="memoryGraphCard"');
  const nowAt = mem.indexOf('id="memoryStatsRefresh"');
  assert.ok(aboutAt !== -1 && summaryAt !== -1 && graphAt !== -1 && nowAt !== -1);
  assert.ok(aboutAt < summaryAt && summaryAt < graphAt && graphAt < nowAt);
  assert.ok(mem.includes('<canvas id="memoryGraphCanvas"'));
  for (const id of ['memoryGraphRefresh', 'memoryGraphNote', 'memoryGraphStage', 'memoryGraphFilters', 'memoryGraphZoom', 'memoryGraphHint', 'memoryGraphDetail']) {
    assert.ok(mem.includes(`id="${id}"`), id);
  }
  assert.equal((HTML.match(/<input\b/g) || []).length, 31, 'no new <input> in control.html');
  assert.equal((HTML.match(/role="tab"/g) || []).length, 11);
  assert.equal((HTML.match(/<canvas\b/g) || []).length, 1, 'only the memory graph canvas lives in control.html');
});

test('graph code reads the graph route, edits through PATCH, and adds no timer', () => {
  assert.ok(ROOM_JS.includes('getJSON("/memory2/graph")'));
  assert.ok(ROOM_JS.includes('method: "PATCH"'));
  assert.ok(ROOM_JS.includes('"/memory2/" + encodeURIComponent('));
  assert.ok(ROOM_JS.includes('function memoryGraphDetailClick('));
  assert.ok(ROOM_JS.includes('function saveMemoryGraphEdit('));
  assert.ok(ROOM_JS.includes('function saveMemoryItemEdit('));
  assert.ok(ROOM_JS.includes('requestAnimationFrame(memoryGraphLoop)'));
  assert.equal(ROOM_JS.split('setInterval(').length - 1, 0);
  const graphBlock = ROOM_JS.slice(ROOM_JS.indexOf('// ---------- MEMORY MAP'), ROOM_JS.indexOf('async function refreshOverview()'));
  assert.ok(graphBlock.length > 0);
  assert.ok(!graphBlock.includes('setInterval(') && !graphBlock.includes('setTimeout('), 'the map uses rAF only');
  assert.ok(!graphBlock.includes('Math.random('), 'layout is deterministic');
  assert.ok(CSS.includes('.memgraph-stage {'));
  assert.ok(CSS.includes('.memgraph-detail {'));
  assert.ok(CSS.includes('@media (max-width: 720px)'));
});

// ---------------------------------------------------------------------------
// Pure helpers
// ---------------------------------------------------------------------------
test('buildMemoryGraph positions nodes deterministically, keeps old places and drops dangling links', () => {
  const { ctx } = boot({});
  const G = ctx.RoverMemoryGraph;
  const a = G.buildMemoryGraph(graphPayload(), {});
  assert.equal(a.nodes.length, 3);
  assert.equal(a.links.length, 1, 'link to a missing node is dropped');
  assert.equal(a.links[0].source, 11);
  assert.equal(a.links[0].target, 13);
  assert.equal(a.total, 3);
  assert.equal(a.truncated, false);
  const b = G.buildMemoryGraph(graphPayload(), {});
  for (let i = 0; i < 3; i++) {
    assert.equal(a.nodes[i].x, b.nodes[i].x);
    assert.equal(a.nodes[i].y, b.nodes[i].y);
    assert.equal(a.nodes[i].z, b.nodes[i].z);
  }
  assert.ok(a.nodes[0].d > a.nodes[1].d, 'pinned + important memory is a bigger sphere');
  assert.equal(a.nodes[0].pinned, true);
  assert.equal(a.nodes[1].truncated, true);
  // A refresh keeps the previous position for an existing id.
  const moved = JSON.parse(JSON.stringify(a.nodes));
  moved[2].x = 1234;
  const prev = {};
  moved.forEach((n) => { prev[n.id] = n; });
  const c = G.buildMemoryGraph({ nodes: [graphPayload().nodes[2]], links: [], total: 1, truncated: false }, prev);
  assert.equal(c.nodes[0].x, 1234);
  // Empty payload never throws.
  const empty = G.buildMemoryGraph(null, {});
  assert.equal(empty.nodes.length, 0);
  assert.equal(empty.total, 0);
});

// ---------------------------------------------------------------------------
// Behaviour in the vm harness
// ---------------------------------------------------------------------------
test('refreshMemory loads the map, builds filter buttons and reports an empty graph honestly', async () => {
  const payload = graphPayload();
  const routes = {
    '/memory2/stats': { memory: { total: 3, by_kind: { semantic: 1, episodic: 1, procedural: 1 }, recall_index: { available: false } }, skills: { skills: [] } },
    '/memory/summary': { counts: { total: 3, pinned: 1, archived: 0, by_kind: { semantic: 1 } }, profile: {}, pinned: [], recent: [], notes: [] },
    '/memory2/graph': payload,
  };
  const { ctx, el } = boot(routes, (method, p) => {
    if (method === 'GET' && p === '/memory2/graph') return payload;
    if (routes[p]) return routes[p];
    return { detail: 'stub' };
  });
  await ctx.refreshMemory();
  await settle();
  const G = ctx.RoverMemoryGraph;
  assert.equal(G.MG.nodes.length, 3);
  assert.equal(G.MG.byId[11].kind, 'semantic');
  assert.equal(G.MG.adj[11][13], true);
  const filters = el('#memoryGraphFilters').innerHTML;
  assert.ok(filters.includes('data-mg-filter="all"'));
  assert.ok(filters.includes('data-mg-filter="pinned"'));
  assert.ok(filters.includes('data-mg-filter="episodic"'));
  assert.ok(filters.includes('class="memgraph-filter on" data-mg-filter="all"'));
  const note = el('#memoryGraphNote').textContent;
  assert.ok(note.includes('3 memories mapped'));
  assert.ok(note.includes('1 link'));
  ctx.memoryGraphFilterClick({ target: { closest: () => ({ getAttribute: () => 'pinned' }) } });
  assert.equal(G.MG.filter, 'pinned');
  assert.ok(el('#memoryGraphFilters').innerHTML.includes('aria-pressed="true">'));
  ctx.memoryGraphApply({ nodes: [], links: [], total: 0, truncated: false });
  assert.ok(el('#memoryGraphNote').textContent.includes('No memories to map yet'));
  assert.equal(el('#memoryGraphFilters').innerHTML, '');
});

test('a failed graph fetch keeps the card honest instead of throwing', async () => {
  const { ctx, el } = boot({}, (method, p) => {
    if (p === '/memory2/graph') return { __status: 503, body: { detail: 'memory store unavailable' } };
    return { memory: {}, skills: {} };
  });
  await ctx.refreshMemoryGraph();
  await settle();
  assert.ok(el('#memoryGraphNote').textContent.includes('could not be loaded'));
  assert.equal(ctx.RoverMemoryGraph.MG.nodes.length, 0);
});

test('selecting a node renders its details; a long (cut) memory is loaded whole before editing', async () => {
  const payload = graphPayload();
  const full = 'A long memory that was cut in the graph payload and needs the full row before editing. FULL TEXT END.';
  const calls = [];
  const { ctx, el } = boot({}, (method, p) => {
    calls.push(method + ' ' + p);
    if (p === '/memory2/graph') return payload;
    if (method === 'GET' && p === '/memory2/12') return { success: true, memory: { id: 12, kind: 'episodic', content: full, pinned: false } };
    if (method === 'GET' && p === '/memory2/stats') return { memory: { total: 3, by_kind: {}, recall_index: { available: false } }, skills: { skills: [] } };
    if (method === 'GET' && p === '/memory/summary') return { counts: { total: 3, pinned: 0, archived: 0 }, profile: {}, pinned: [], recent: [], notes: [] };
    return {};
  });
  ctx.memoryGraphApply(payload);
  ctx.selectMemoryNode(11);
  const detail = el('#memoryGraphDetail');
  assert.equal(detail.hidden, false);
  assert.ok(detail.innerHTML.includes('Rishi codes on Windows with Edge'));
  assert.ok(detail.innerHTML.includes('data-mg-action="edit"'));
  assert.ok(detail.innerHTML.includes('Unpin'), 'pinned memory offers Unpin');
  assert.ok(detail.innerHTML.includes('Semantic'));
  // Long memory: Edit asks the row route for the whole text and waits for it.
  ctx.selectMemoryNode(12);
  await ctx.startMemoryGraphEdit();
  assert.ok(calls.includes('GET /memory2/12'), 'full row fetched before editing a cut memory');
  assert.equal(ctx.RoverMemoryGraph.MG.editing.loading, false);
  assert.equal(ctx.RoverMemoryGraph.MG.editing.draft, full);
  assert.ok(el('#memoryGraphDetail').innerHTML.includes('FULL TEXT END.'));
  // A short memory opens the editor straight away without a fetch.
  ctx.selectMemoryNode(13);
  await ctx.startMemoryGraphEdit();
  assert.equal(ctx.RoverMemoryGraph.MG.editing.draft, 'Run tests before claiming done');
  ctx.selectMemoryNode(null);
  assert.equal(detail.hidden, true);
});

test('saving an edit sends PATCH /memory2/{id} with content and kind, then updates the graph and lists', async () => {
  const payload = graphPayload();
  const { ctx, el, calls } = boot({}, (method, p) => {
    if (p === '/memory2/graph') return payload;
    if (method === 'PATCH' && p === '/memory2/13') {
      return { success: true, id: 13, updated: ['content', 'kind'], memory: { id: 13, kind: 'semantic', content: 'Always verify before reporting done', importance: 5, pinned: false, truncated: false } };
    }
    if (p === '/memory2/stats') return { memory: { total: 3, by_kind: {}, recall_index: { available: false } }, skills: { skills: [] } };
    if (p === '/memory/summary') return { counts: { total: 3, pinned: 0, archived: 0 }, profile: {}, pinned: [], recent: [], notes: [] };
    return {};
  });
  ctx.memoryGraphApply(payload);
  ctx.selectMemoryNode(13);
  await ctx.startMemoryGraphEdit();
  el('#memoryGraphEditText').value = 'Always verify before reporting done';
  el('#memoryGraphEditKind').value = 'semantic';
  await ctx.saveMemoryGraphEdit({ disabled: false });
  const patch = calls.find((c) => c.method === 'PATCH');
  assert.ok(patch, 'a PATCH was sent');
  assert.equal(patch.path, '/memory2/13');
  assert.deepEqual(JSON.parse(JSON.stringify(patch.body)), { content: 'Always verify before reporting done', kind: 'semantic' });
  assert.equal(ctx.RoverMemoryGraph.MG.byId[13].content, 'Always verify before reporting done');
  assert.equal(ctx.RoverMemoryGraph.MG.byId[13].kind, 'semantic');
  assert.equal(ctx.RoverMemoryGraph.MG.editing, null);
  assert.equal(el('#memoryGraphDetail').innerHTML.includes('Always verify before reporting done'), true);
});

test('an empty or refused edit stays in the editor and says why; a failed PATCH keeps the editor open', async () => {
  const payload = graphPayload();
  const { ctx, el } = boot({}, (method, p) => {
    if (p === '/memory2/graph') return payload;
    if (method === 'PATCH') return { __status: 409, body: { success: false, error: 'duplicates another live memory' } };
    if (p === '/memory2/stats') return { memory: {}, skills: {} };
    if (p === '/memory/summary') return { counts: {}, profile: {}, pinned: [], recent: [], notes: [] };
    return {};
  });
  ctx.memoryGraphApply(payload);
  ctx.selectMemoryNode(11);
  await ctx.startMemoryGraphEdit();
  el('#memoryGraphEditText').value = '   ';
  await ctx.saveMemoryGraphEdit({ disabled: false });
  assert.ok(ctx.RoverMemoryGraph.MG.editing, 'editor stays open');
  assert.ok(el('#memoryGraphDetail').innerHTML.includes('Write something first.'));
  el('#memoryGraphEditText').value = 'a duplicate';
  await ctx.saveMemoryGraphEdit({ disabled: false });
  assert.ok(ctx.RoverMemoryGraph.MG.editing, 'editor stays open on failure');
  assert.ok(el('#memoryGraphDetail').innerHTML.includes('Could not save:'), 'the refusal is shown');
  assert.equal(ctx.RoverMemoryGraph.MG.byId[11].content, 'Rishi codes on Windows with Edge', 'the node is unchanged');
});

test('memory rows carry an Edit button and stay sentence case with no pill or tag classes', () => {
  const { ctx } = boot({});
  const html = ctx.memoryItemHtml({ id: 7, kind: 'semantic', content: 'hello <b>world</b>', pinned: false, ts: '2026-12-20T10:00:00Z' });
  assert.ok(html.includes('data-memory-edit="7"'));
  assert.ok(html.includes('data-memory-pin="7"'));
  assert.ok(html.includes('&lt;b&gt;world&lt;/b&gt;'));
  assert.ok(!html.includes('class="pill') && !html.includes('class="tag'));
  const block = ROOM_JS.slice(ROOM_JS.indexOf('function memoryItemHtml('), ROOM_JS.indexOf('async function refreshMemory()'));
  assert.ok(block.includes('data-memory-edit="'));
  assert.ok(ROOM_JS.includes('closest("[data-memory-edit]")'));
  assert.ok(ROOM_JS.includes('closest("[data-memory-edit-save]")'));
  assert.ok(ROOM_JS.includes('function saveMemoryItemEdit('));
});
