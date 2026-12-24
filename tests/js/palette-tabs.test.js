'use strict';
/**
 * Command palette jumps to the eleven tabs (roadmap item 10, one front door).
 *
 * Before: Ctrl+P searched only the ten surface modals (Focus, Learning,
 * Routines...). There was no way to reach a tab by name, so "goals",
 * "approvals", "models" or "diagnostics" found nothing.
 * After: the palette lists the eleven tabs first, in rail order, matching the
 * rail labels, with plain keywords. Enter on a tab row closes the palette and
 * switches the tab; surface rows keep opening their modal as before.
 * No timer is added and no new asset is added.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const STATIC = path.join(__dirname, '..', '..', 'gateway', 'static');
const HTML = fs.readFileSync(path.join(STATIC, '..', 'control.html'), 'utf8');
const NEXUS = fs.readFileSync(path.join(STATIC, 'nexus.js'), 'utf8');

const TABS = ['overview', 'approvals', 'missions', 'jobs', 'agents', 'computer', 'presence',
  'memory', 'capabilities', 'safety', 'systems'];

function railTabs() {
  const out = [];
  const re = /<button id="tabbtn-([a-z]+)"[^>]*role="tab"[^>]*data-tab="([a-z]+)"[^>]*>([^<]+)<\/button>/g;
  let m;
  while ((m = re.exec(HTML))) out.push({ tab: m[2], label: m[3].trim() });
  return out;
}

function paletteSource() {
  const start = NEXUS.indexOf('const PALETTE_ITEMS=[');
  const end = NEXUS.indexOf('/* A command palette is a keyboard instrument', start);
  assert.ok(start !== -1 && end > start, 'palette data and paletteEntries sit together');
  return NEXUS.slice(start, end);
}

function balancedSource(name) {
  const start = NEXUS.indexOf(`function ${name}(`);
  assert.ok(start !== -1, `${name} exists`);
  let depth = 0;
  for (let i = NEXUS.indexOf('{', start); i < NEXUS.length; i += 1) {
    if (NEXUS[i] === '{') depth += 1;
    else if (NEXUS[i] === '}') {
      depth -= 1;
      if (depth === 0) return NEXUS.slice(start, i + 1);
    }
  }
  throw new Error(`unbalanced ${name}`);
}

function loadEntries() {
  const sandbox = {};
  vm.createContext(sandbox);
  vm.runInContext(`${paletteSource()}\nthis.entries = paletteEntries; this.tabs = TAB_PALETTE_ITEMS;`, sandbox);
  // JSON round-trip copies plain data out of the VM realm; strings created in
  // another context fail deepStrictEqual otherwise.
  return {
    entries: (q) => JSON.parse(JSON.stringify(sandbox.entries(q))),
    tabs: JSON.parse(JSON.stringify(sandbox.tabs)),
  };
}

test('the palette lists all eleven tabs in rail order with the rail labels', () => {
  const { tabs } = loadEntries();
  const rail = railTabs();
  assert.equal(rail.length, 11);
  assert.deepEqual(rail.map((r) => r.tab), TABS);
  assert.equal(tabs.length, 11);
  assert.deepEqual(tabs.map((t) => t[2]), TABS, 'palette tab order matches the rail');
  assert.deepEqual(tabs.map((t) => t[0]), rail.map((r) => r.label), 'palette tab labels match the rail');
  for (const [name, desc, tab] of tabs) {
    assert.ok(name.length > 0 && desc.length > 0 && tab.length > 0, 'every row has name, keywords and tab');
    assert.ok(!/[A-Z]{2,}/.test(desc.replace(/API/g, '')), `keywords are plain sentence case: ${desc}`);
  }
});

test('plain keywords find the right tab first', () => {
  const { entries } = loadEntries();
  const first = (q) => {
    const rows = entries(q);
    return rows.length ? rows[0] : null;
  };
  const cases = {
    approvals: 'approvals',
    'approval requests': 'approvals',
    pending: 'approvals',
    missions: 'missions',
    'start a goal': 'missions',
    jobs: 'jobs',
    queue: 'jobs',
    replay: 'jobs',
    agents: 'agents',
    helpers: 'agents',
    pc: 'computer',
    mouse: 'computer',
    presence: 'presence',
    'personal space': 'presence',
    memory: 'memory',
    recall: 'memory',
    skills: 'memory',
    capabilities: 'capabilities',
    safety: 'safety',
    'emergency stop': 'safety',
    'red lines': 'safety',
    diagnostics: 'systems',
    systems: 'systems',
    models: 'systems',
    telemetry: 'systems',
    doctor: 'systems',
    today: 'overview',
    overview: 'overview',
  };
  for (const [q, tab] of Object.entries(cases)) {
    const row = first(q);
    assert.ok(row, `"${q}" matches something`);
    assert.equal(row.kind, 'tab', `"${q}" lands on a tab, not a modal`);
    assert.equal(row.tab, tab, `"${q}" -> ${tab}`);
  }
  assert.equal(first('zzz no such thing'), null);
});

test('tabs come before surfaces and surfaces still resolve', () => {
  const { entries } = loadEntries();
  const rows = entries('');
  const firstSurface = rows.findIndex((r) => r.kind === 'surface');
  assert.ok(firstSurface === 11, 'all eleven tabs are listed before the first surface');
  assert.ok(rows.slice(0, 11).every((r) => r.kind === 'tab'));
  assert.ok(rows.slice(11).every((r) => r.kind === 'surface'));
  const names = rows.slice(11).map((r) => r.name);
  for (const name of ['Focus', 'Learning', 'Routines', 'Personal Space', 'Console manifest']) {
    assert.ok(names.includes(name), `surface "${name}" is still in the palette`);
  }
});

test('renderPalette tags tab rows with data-palette-tab and surface rows with data-palette-open', () => {
  const render = balancedSource('renderPalette');
  const host = { innerHTML: '' };
  const input = { value: '' };
  const sandbox = {
    paletteActive: 0,
    esc: (s) => String(s),
    $: (sel) => (sel === '#paletteInput' ? input : sel === '#paletteList' ? host : null),
  };
  vm.createContext(sandbox);
  vm.runInContext(`${paletteSource()}\n${render}\nthis.renderPalette = renderPalette;`, sandbox);

  input.value = 'missions';
  sandbox.renderPalette();
  assert.ok(host.innerHTML.includes('data-palette-tab="missions"'), 'Goals row carries its tab');
  assert.ok(!host.innerHTML.includes('data-palette-open'), 'no modal row for "missions"');
  assert.ok(host.innerHTML.includes('<b>Goals</b>'));
  assert.ok(host.innerHTML.includes('<kbd>1</kbd>'), 'first row keeps its digit hint');

  input.value = 'models';
  sandbox.renderPalette();
  const firstRow = host.innerHTML.slice(host.innerHTML.indexOf('<button'), host.innerHTML.indexOf('</button>'));
  assert.ok(firstRow.includes('data-palette-tab="systems"'), 'Enter on "models" switches to Diagnostics');
  assert.ok(host.innerHTML.includes('data-palette-open="Models"'), 'the Models surface is still listed below');

  input.value = 'zzz no such thing';
  sandbox.renderPalette();
  assert.ok(host.innerHTML.includes('No ROVER surface found.'));
});

test('clicking a tab row closes the palette and switches tabs; surface rows still open', () => {
  const start = NEXUS.indexOf("$('#palette')?.addEventListener('click'");
  assert.ok(start !== -1, 'palette click handler exists');
  const block = NEXUS.slice(start, NEXUS.indexOf('});', start) + 3);
  const tabAt = block.indexOf("closest('[data-palette-tab]')");
  const openAt = block.indexOf("closest('[data-palette-open]')");
  assert.ok(tabAt !== -1 && openAt !== -1 && tabAt < openAt, 'tab rows are handled first');
  const tabBranch = block.slice(tabAt, openAt);
  assert.ok(tabBranch.includes('showPalette(false)'), 'palette closes after choosing a tab');
  assert.ok(tabBranch.includes('tabItem.dataset.paletteTab'), 'reads the tab name from the row');
  assert.ok(tabBranch.includes('window.selectTab(tab)'), 'uses the real selectTab when present');
  assert.ok(tabBranch.includes("'#tabbtn-'+tab"), 'falls back to the tab button when selectTab is missing');
  assert.ok(tabBranch.includes('return;'), 'does not fall through into surface open');
  assert.ok(block.slice(openAt).includes('open(item.dataset.paletteOpen)'), 'surface rows keep opening');
});

test('Ctrl+K falls back to the Room when the Home ask box is gone; no timer added', () => {
  assert.ok(NEXUS.includes("if(cmd)cmd.focus();else location.href='/companion';"), 'Ctrl+K lands in the Room without a #command box');
  assert.ok(!/setInterval\(/.test(NEXUS), 'no polling timer added to nexus.js');
});

test('reopening the palette starts from a clean query (no stale filter from last time)', () => {
  const src = balancedSource('showPalette');
  const host = {
    classes: new Set(),
    attrs: {},
    classList: { toggle(c, on) { if (on) host.classes.add(c); else host.classes.delete(c); } },
    setAttribute(k, v) { host.attrs[k] = v; },
  };
  const input = { value: 'diagnosticsgoals', focused: false, focus() { this.focused = true; } };
  let rendered = 0;
  const sandbox = {
    paletteActive: 3,
    $: (sel) => (sel === '#palette' ? host : sel === '#paletteInput' ? input : null),
    renderPalette: () => { rendered += 1; sandbox.seenValue = input.value; },
    setTimeout: () => {},
  };
  vm.createContext(sandbox);
  vm.runInContext(`${src}\nthis.showPalette = showPalette;`, sandbox);
  sandbox.showPalette(true);
  assert.equal(input.value, '', 'opening clears the previous query so typing starts fresh');
  assert.equal(sandbox.seenValue, '', 'the list renders for the empty query');
  assert.equal(sandbox.paletteActive, 0, 'the first row is active again');
  assert.equal(rendered, 1);
  assert.ok(host.classes.has('open') && host.attrs['aria-hidden'] === 'false');
});
