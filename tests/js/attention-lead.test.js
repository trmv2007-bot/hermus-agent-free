'use strict';
/**
 * Home hierarchy: when something needs the person, the "Needs you" card leads
 * the page full width; when nothing does it stays a quiet card in the grid.
 *
 * Extracts the real syncAttentionLead() from gateway/static/nexus.js and runs
 * it against a tiny fake DOM (same style as palette-tabs.test.js).
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ROOT = path.join(__dirname, '..', '..');
const STATIC = path.join(ROOT, 'gateway', 'static');
const HTML = fs.readFileSync(path.join(ROOT, 'gateway', 'control.html'), 'utf8');
const NEXUS = fs.readFileSync(path.join(STATIC, 'nexus.js'), 'utf8');
const CSS = fs.readFileSync(path.join(STATIC, 'rover.css'), 'utf8');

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

function makeClassList() {
  const s = new Set();
  return {
    toggle(c, on) { if (on === undefined) { if (s.has(c)) s.delete(c); else s.add(c); } else if (on) s.add(c); else s.delete(c); },
    contains(c) { return s.has(c); },
  };
}

function load() {
  const sandbox = { $: () => null };
  vm.createContext(sandbox);
  vm.runInContext(balancedSource('syncAttentionLead') + '\nthis.syncAttentionLead = syncAttentionLead;', sandbox);
  return sandbox.syncAttentionLead;
}

function fakeDom() {
  const grid = { classList: makeClassList() };
  const card = { classList: makeClassList(), closest: (sel) => (sel === '.today-grid' ? grid : null) };
  return { grid, card };
}

test('Needs you leads Home only while attention items exist', () => {
  const sync = load();
  const { grid, card } = fakeDom();
  const host = { querySelector: (sel) => (sel === '.attention-item' ? { id: 'a1' } : null) };
  // The real function resolves the card through the page's $ helper; point it
  // at our fake card.
  const run = (h) => {
    const sandbox = { $: (sel) => (sel === '#needsYouCard' ? card : null) };
    vm.createContext(sandbox);
    vm.runInContext(balancedSource('syncAttentionLead') + '\nthis.run = syncAttentionLead;', sandbox);
    sandbox.run(h);
  };
  run(host);
  assert.equal(card.classList.contains('has-attention'), true);
  assert.equal(grid.classList.contains('needs-lead'), true);
  run({ querySelector: () => null });
  assert.equal(card.classList.contains('has-attention'), false);
  assert.equal(grid.classList.contains('needs-lead'), false);
  // Missing host or card must never throw.
  assert.doesNotThrow(() => { sync(null); run(null); });
});

test('control.html marks the card and rover.css defines the lead layout', () => {
  assert.ok(/id="needsYouCard"/.test(HTML));
  assert.ok(/class="card needs-you" id="needsYouCard"/.test(HTML));
  assert.ok(CSS.includes('.today-grid.needs-lead { grid-template-columns: minmax(0, 1fr); }'));
  assert.ok(CSS.includes('.today-grid.needs-lead .needs-you.has-attention'));
  assert.ok(CSS.includes('.job-wait'));
  assert.ok(!/setInterval\(/.test(NEXUS), 'no new timers in nexus.js');
  // Still exactly one input on the companion page and the tab pins intact.
  assert.equal((HTML.match(/role="tab"/g) || []).length, 11);
});
