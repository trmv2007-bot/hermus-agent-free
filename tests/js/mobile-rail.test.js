'use strict';
/**
 * Mobile tab rail + readable tables at 390px (roadmap item 15, UI audit item 14)
 * -- source contract and selectTab behaviour.
 *
 * Before: at 390px only 4 of the 11 tabs were visible on a 929px rail with no
 * snap or touch sizing, a chosen tab could stay off-screen, and 7/8-column
 * tables were squeezed into 362px (every cell wrapped to fragments).
 * After: the same 11 ARIA tabs scroll on one snapped rail with 44px targets,
 * the chosen tab is parked inside the rail, and every wide table sits in a
 * .table-wrap that scrolls sideways at <=720px (desktop untouched).
 * No timer is added, no new asset is added, and desktop rules stay outside
 * the phone media query.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const STATIC = path.join(__dirname, '..', '..', 'gateway', 'static');
const HTML = fs.readFileSync(path.join(STATIC, '..', 'control.html'), 'utf8');
const ROOM_JS = fs.readFileSync(path.join(STATIC, 'control-room.js'), 'utf8');
const USAGE_JS = fs.readFileSync(path.join(STATIC, 'usage-report.js'), 'utf8');
const CSS = fs.readFileSync(path.join(STATIC, 'rover.css'), 'utf8');
const NEXUS_CSS = fs.readFileSync(path.join(STATIC, 'nexus.css'), 'utf8');

const TABS = ['overview', 'approvals', 'missions', 'jobs', 'agents', 'computer', 'presence',
  'memory', 'capabilities', 'safety', 'systems'];
const WRAPPED_TABLES = ['jobs', 'missions', 'approvalBundles', 'pendingApprovals', 'approvalGrants',
  'redLines', 'undoEntries', 'compTasks'];

const PHONE_MARKER = '/* ============ phone: tab rail touch targets + sideways tables';
const MEMORY_MARKER = '/* ============ memory: what Rover remembers about you';
const PHONE_CSS = (() => {
  const start = CSS.indexOf(PHONE_MARKER);
  const end = CSS.indexOf(MEMORY_MARKER, start);
  assert.ok(start !== -1 && end > start, 'phone rail/tables section exists before the memory section');
  return CSS.slice(start, end);
})();

function selectTabSource() {
  const start = ROOM_JS.indexOf('function selectTab(name, opts) {');
  assert.ok(start !== -1, 'selectTab exists');
  let depth = 0;
  for (let i = ROOM_JS.indexOf('{', start); i < ROOM_JS.length; i += 1) {
    if (ROOM_JS[i] === '{') depth += 1;
    else if (ROOM_JS[i] === '}') {
      depth -= 1;
      if (depth === 0) return ROOM_JS.slice(start, i + 1);
    }
  }
  throw new Error('unbalanced selectTab');
}

test('all 11 ARIA tabs stay: ids, data-tab, aria-controls, not a select', () => {
  const tabs = HTML.match(/role="tab"/g) || [];
  assert.equal(tabs.length, 11);
  for (const name of TABS) {
    const re = new RegExp(`<button id="tabbtn-${name}"\\s+role="tab"\\s+aria-controls="tab-${name}"[^>]*data-tab="${name}"[^>]*>[^<]+</button>`);
    assert.match(HTML, re, `tab ${name} keeps its id, role, aria-controls and data-tab`);
    assert.ok(HTML.includes(`<section id="tab-${name}"`), `panel ${name} exists`);
  }
  const nav = HTML.slice(HTML.indexOf('<nav class="tabrail"'), HTML.indexOf('</nav>', HTML.indexOf('<nav class="tabrail"')));
  assert.ok(!/<select\b/.test(nav), 'the rail is still buttons, not a dropdown');
  assert.ok(!/tabindex="0"\s+role="tab"/.test(HTML), 'no duplicate tab button was added');
});

test('the rail is one snapped horizontal scroller with a visible affordance', () => {
  const wide = CSS.slice(CSS.indexOf('@media (max-width: 1080px) {'), CSS.indexOf('@media (max-width: 760px) {'));
  assert.ok(wide.includes('overflow-x: auto;'));
  assert.ok(wide.includes('flex-wrap: nowrap;'));
  assert.ok(wide.includes('scroll-snap-type: x proximity;'));
  assert.ok(wide.includes('-webkit-overflow-scrolling: touch;'));
  assert.ok(wide.includes('overscroll-behavior-x: contain;'));
  assert.ok(wide.includes('mask-image: linear-gradient(90deg'), 'edge fade hints at more tabs');
  // 44px touch targets and non-shrinking buttons live in the phone block only.
  assert.ok(PHONE_CSS.includes('@media (max-width: 720px) {'));
  assert.ok(PHONE_CSS.includes('min-height: 44px;'));
  assert.ok(PHONE_CSS.includes('flex: 0 0 auto;'));
  assert.ok(PHONE_CSS.includes('scroll-snap-align: start;'));
  assert.ok(PHONE_CSS.includes('scrollbar-width: thin;'), 'thin scrollbar gives position feedback');
  assert.ok(PHONE_CSS.includes('padding: 6px 34px 6px 10px;'), 'tail padding clears the fade when scrolled to the end');
  // Desktop keeps its sidebar: the phone overrides never leak into the desktop rail.
  const desktop = CSS.slice(0, CSS.indexOf('@media (max-width: 1080px) {'));
  assert.ok(desktop.includes('.tabrail {\n  width: 200px;'), 'desktop rail rule untouched');
  assert.ok(!/@media[^{]*\{\s*\.tabrail\s*\{[^}]*min-height:\s*44px/.test(desktop), 'no 44px rule outside the phone block');
});

test('selectTab brings the chosen tab into view without timers', () => {
  const src = selectTabSource();
  assert.ok(src.includes('activeBtn.scrollIntoView({ block: "nearest", inline: "nearest" })'));
  assert.ok(src.includes('typeof activeBtn.scrollIntoView === "function"'), 'guarded for DOM stubs');
  assert.ok(src.includes('activeBtn.closest ? activeBtn.closest(".tabrail") : null'));
  assert.ok(src.includes('rail.scrollWidth > rail.clientWidth + 1'), 'sideways correction only fires on a scrolling rail');
  assert.ok(src.includes('rail.scrollLeft = rail.scrollLeft + (br.left - rr.left) - 10;'));
  assert.ok(!/set(Interval|Timeout)\s*\(/.test(src), 'no timer in selectTab');
  assert.equal(ROOM_JS.split('setInterval(').length - 1, 0);
  assert.equal(USAGE_JS.split('setInterval(').length - 1, 0);
});

function fakeTab(tab, offsetLeft, width, rail) {
  const cls = new Set();
  return {
    dataset: { tab },
    closest(sel) { return sel === '.tabrail' ? rail : null; },
    offsetLeft, width, tabIndex: -1, attrs: {}, calls: [],
    classList: { toggle(c, on) { if (on) cls.add(c); else cls.delete(c); }, has(c) { return cls.has(c); } },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    scrollIntoView(opts) { this.calls.push(opts); if (this._land) this._land(); },
  };
}

function runSelectTab(rail, tabs, name) {
  const document = {
    querySelectorAll(sel) {
      if (sel === 'nav [role=tab]') return tabs;
      return [];
    },
  };
  const context = { document };
  vm.runInNewContext(`"use strict";\n${selectTabSource()}`, context);
  context.selectTab(name, { noRefresh: true });
}

test('a chosen tab whose tail the snap clipped is parked at the leading edge', () => {
  const rail = { scrollWidth: 1024, clientWidth: 390, scrollLeft: 0,
    getBoundingClientRect: () => ({ left: 0, right: 390 }) };
  const tabs = TABS.map((t, i) => fakeTab(t, [10, 73, 191, 250, 355, 426, 540, 645, 721, 834, 896][i],
    [61, 116, 57, 103, 69, 112, 102, 74, 111, 60, 93][i], rail));
  tabs.forEach((b) => { b.getBoundingClientRect = () => ({ left: b.offsetLeft - rail.scrollLeft, right: b.offsetLeft - rail.scrollLeft + b.width }); });
  const presence = tabs[6];
  // Simulate the browser snapping scrollIntoView back to the previous tab:
  // presence ends up clipped at 297..399 in a 390px rail.
  presence._land = () => { rail.scrollLeft = 243; };

  runSelectTab(rail, tabs, 'presence');

  assert.equal(presence.calls.length, 1);
  assert.equal(presence.calls[0].block, 'nearest');
  assert.equal(presence.calls[0].inline, 'nearest');
  assert.equal(presence.classList.has('on'), true);
  assert.equal(tabs[0].classList.has('on'), false);
  assert.equal(presence.attrs['aria-selected'], 'true');
  assert.equal(tabs[0].attrs['aria-selected'], 'false');
  // Parked with its own snap point: 243 + (297 - 0) - 10 = 530 -> left 10, right 112.
  assert.equal(rail.scrollLeft, 530);
  assert.ok(presence.offsetLeft - rail.scrollLeft >= 6);
  assert.ok(presence.offsetLeft - rail.scrollLeft + presence.width <= 390 - 34);
});

test('a tab already inside the rail is left where it is, and desktop never scrolls sideways', () => {
  const rail = { scrollWidth: 1024, clientWidth: 390, scrollLeft: 0,
    getBoundingClientRect: () => ({ left: 0, right: 390 }) };
  const tabs = TABS.map((t, i) => fakeTab(t, [10, 73, 191, 250, 355, 426, 540, 645, 721, 834, 896][i],
    [61, 116, 57, 103, 69, 112, 102, 74, 111, 60, 93][i], rail));
  tabs.forEach((b) => { b.getBoundingClientRect = () => ({ left: b.offsetLeft - rail.scrollLeft, right: b.offsetLeft - rail.scrollLeft + b.width }); });
  runSelectTab(rail, tabs, 'jobs');
  assert.equal(rail.scrollLeft, 0, 'a fully visible tab needs no sideways move');

  // Desktop: the sidebar does not overflow horizontally (scrollWidth == clientWidth).
  const side = { scrollWidth: 199, clientWidth: 199, scrollLeft: 0 };
  const sideTabs = TABS.map((t, i) => fakeTab(t, 10, 179, side));
  sideTabs.forEach((b) => { b.getBoundingClientRect = () => ({ left: 10, right: 189 }); });
  const systems = sideTabs[10];
  const original = Object.getOwnPropertyDescriptor(side, 'scrollLeft');
  let wrote = false;
  Object.defineProperty(side, 'scrollLeft', {
    get() { return original ? original.value : 0; },
    set() { wrote = true; },
  });
  runSelectTab(side, sideTabs, 'systems');
  assert.equal(systems.calls.length, 1, 'scrollIntoView still runs for vertical nearest on desktop');
  assert.equal(wrote, false, 'no horizontal scrollLeft write on the desktop rail');
});

test('every static data table sits in a named sideways-scroll region', () => {
  for (const id of WRAPPED_TABLES) {
    const at = HTML.indexOf(`<table id="${id}">`);
    assert.ok(at !== -1, `table ${id} exists`);
    const before = HTML.slice(Math.max(0, at - 400), at);
    const open = before.lastIndexOf('<div class="table-wrap"');
    assert.ok(open !== -1, `table ${id} has a .table-wrap`);
    const openTag = before.slice(open, before.indexOf('>', open) + 1);
    assert.ok(openTag.includes('role="region"'), `${id} wrap is a named region`);
    assert.match(openTag, /aria-label="[A-Z][^"]+"/, `${id} wrap has a plain label`);
    assert.ok(!/<\/div>/.test(before.slice(open)), `table ${id} wrap opens immediately before the table`);
    const close = HTML.indexOf('</table>', at);
    assert.ok(HTML.slice(close, close + 40).includes('</table>\n          </div>'), `table ${id} wrap closes after it`);
  }
  const wraps = HTML.match(/<div class="table-wrap"/g) || [];
  assert.equal(wraps.length, WRAPPED_TABLES.length, 'no stray or missing wraps');
  // The control room keeps exactly two deliberately tabbable elements (the
  // selected tab and the status badge); the wraps must not add tab stops.
  assert.equal((HTML.match(/tabindex="0"/g) || []).length, 2);
  assert.ok(!/<div class="table-wrap"[^>]*tabindex/.test(HTML));
  assert.equal(HTML.match(/role="region"/g).length, WRAPPED_TABLES.length, 'only the table wraps use region');
});

test('sideways table rules live in the phone block and keep desktop identical', () => {
  assert.ok(PHONE_CSS.includes('.table-wrap {'));
  assert.ok(PHONE_CSS.includes('overflow-x: auto;'));
  assert.ok(PHONE_CSS.includes('overflow-y: hidden;'));
  assert.ok(PHONE_CSS.includes('overscroll-behavior-x: contain;'));
  assert.ok(PHONE_CSS.includes('.table-wrap > table { min-width: 600px; }'));
  for (const id of ['jobs', 'missions', 'approvalBundles', 'pendingApprovals', 'approvalGrants',
    'redLines', 'undoEntries', 'compTasks', 'usage-table']) {
    assert.ok(PHONE_CSS.includes(`table#${id}`) || PHONE_CSS.includes(`table.${id}`), `${id} has a readable minimum width`);
  }
  assert.ok(PHONE_CSS.includes('.table-wrap > table td[colspan] { text-align: left; }'),
    'empty-state rows stay readable at the start of the scroll');
  const phoneAt = PHONE_CSS.indexOf('@media (max-width: 720px) {');
  const minAt = PHONE_CSS.indexOf('.table-wrap > table { min-width: 600px; }');
  assert.ok(phoneAt !== -1 && minAt > phoneAt, 'min-width rules apply only at <=720px, so desktop tables never scroll');
  // The base .table-wrap rule adds no scrollbar on desktop: tables fit there.
  const desktop = CSS.slice(0, CSS.indexOf('@media (max-width: 1080px) {'));
  assert.ok(!/table[^{]*\{[^}]*min-width/.test(desktop), 'no desktop table min-width');
  // Desktop table rules from nexus.css are still the shipped ones.
  assert.ok(NEXUS_CSS.includes('table {\n  width: 100%;\n  border-collapse: collapse;'));
});

test('the usage report wraps its generated tables too and adds no new asset', () => {
  assert.ok(USAGE_JS.includes('const wrap = el("div", "table-wrap");'));
  assert.ok(USAGE_JS.includes('wrap.appendChild(node);'));
  assert.ok(USAGE_JS.includes('return wrap;'));
  assert.ok(!USAGE_JS.includes('document.write'));
  assert.equal(HTML.match(/<link rel="stylesheet"/g).length, 4, 'still four stylesheets');
  assert.ok(!HTML.includes('rover-mobile.css'));
});
