'use strict';
/**
 * Diagnostics reads as a settings page, not a 40,000px wall of cards.
 *
 * Source-level contract for the compact layout:
 * - the weekly usage report is one plain sentence + a closed "Full weekly
 *   report" disclosure;
 * - checks are grouped into the manifest's sections (native <details>) and
 *   every check is itself a disclosure row, so the default view is ~7 lines;
 * - raw tools (command, event log, auth note) live behind one "For developers"
 *   disclosure at the bottom;
 * - no timers are added anywhere.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const STATIC = path.join(__dirname, '..', '..', 'gateway', 'static');
const HTML = fs.readFileSync(path.join(STATIC, '..', 'control.html'), 'utf8');
const CONSOLE_JS = fs.readFileSync(path.join(STATIC, 'console.js'), 'utf8');
const USAGE_JS = fs.readFileSync(path.join(STATIC, 'usage-report.js'), 'utf8');
const NEXUS_CSS = fs.readFileSync(path.join(STATIC, 'nexus.css'), 'utf8');
const ROVER_CSS = fs.readFileSync(path.join(STATIC, 'rover.css'), 'utf8');

function slice(text, start, end) {
  const a = text.indexOf(start);
  const b = text.indexOf(end, a);
  assert.ok(a !== -1 && b > a, `slice ${start} .. ${end}`);
  return text.slice(a, b);
}

const SYSTEMS = slice(HTML, 'id="tab-systems"', '</main>');

test('Diagnostics order: usage, checks, live cards, more surfaces, then developers', () => {
  const order = [
    'id="usageReport"',
    'class="card console-toolbar"',
    'id="consolePanels"',
    'systems-moved',
    'details class="card more-card"',
    'id="devDetails"',
    'class="meta auth-note"',
  ];
  let last = -1;
  for (const token of order) {
    const at = SYSTEMS.indexOf(token);
    assert.ok(at > last, `${token} is in order`);
    last = at;
  }
  const dev = SYSTEMS.slice(SYSTEMS.indexOf('<details class="card dev-card" id="devDetails"'));
  for (const id of ['cmdName', 'cmdArgs', 'cmdBtn', 'cmdOut', 'consoleEvents', 'auth-note']) {
    assert.ok(dev.includes(id), `${id} lives under For developers`);
  }
  assert.ok(/<details class="card dev-card" id="devDetails">\s*<summary>For developers<\/summary>/.test(dev));
  assert.ok(!/<details class="card dev-card" id="devDetails"[^>]*\bopen\b/.test(dev), 'developers block starts closed');
});

test('usage report is a glance line plus a closed disclosure', () => {
  assert.ok(USAGE_JS.includes('"usage-line usage-glance"'), 'glance line class');
  assert.ok(USAGE_JS.includes('el("details", "usage-more")'), 'native disclosure');
  assert.ok(USAGE_JS.includes('"Full weekly report"'));
  assert.ok(!/usage-more[^)]*open/.test(USAGE_JS), 'the full report starts closed');
  assert.ok(USAGE_JS.includes('function glanceText(report)'));
  for (const block of ['turnsBlock(report)', 'modelsBlock(report)', 'ratingsBlock(report)', 'toolsBlock(report)',
    'approvalsBlock(report)', 'errorsBlock(report)', 'storageBlock(report)', 'exportBlock()']) {
    assert.ok(USAGE_JS.includes(`body.appendChild(${block})`), `${block} stays in the full report`);
  }
  assert.ok(!/\bsetInterval\b|\bsetTimeout\b/.test(USAGE_JS), 'no timers');
});

test('checks are grouped disclosures and each check is a disclosure row', () => {
  assert.ok(CONSOLE_JS.includes('details class="console-group'), 'group is a details');
  assert.ok(CONSOLE_JS.includes('data-console-group="'));
  assert.ok(CONSOLE_JS.includes('details class="console-card '), 'card is a details');
  assert.ok(CONSOLE_JS.includes('<summary class="card-head">'));
  assert.ok(CONSOLE_JS.includes('function groupHtml(group, panels)'));
  assert.ok(CONSOLE_JS.includes('state.openCards'), 'opened checks survive re-renders');
  assert.ok(CONSOLE_JS.includes('state.openGroups'), 'opened groups survive re-renders');
  assert.ok(CONSOLE_JS.includes("addEventListener('toggle'"));
  assert.ok(CONSOLE_JS.includes('}, true);'), 'capture phase for non-bubbling toggle');
  // A check that did not answer is open, labelled, and listed first.
  assert.ok(CONSOLE_JS.includes("(open ? ' open' : '')"));
  assert.ok(CONSOLE_JS.includes('<span class="tag bad">Not answering</span>'));
  assert.ok(CONSOLE_JS.includes('bad.map((p) => cardHtml') && CONSOLE_JS.indexOf('bad.map((p) => cardHtml') < CONSOLE_JS.indexOf('ready.map((p) => cardHtml'));
  // Filter/group keep working and open matching groups.
  assert.ok(CONSOLE_JS.includes('const forced = !!state.filter || state.group !== \'all\';'));
  // The public surface the rest of the control room calls stays intact.
  assert.ok(CONSOLE_JS.includes('__test: { cellText, flatSummary, doctorReportHtml, resultRecord }'));
  assert.ok(!/\bsetInterval\b/.test(CONSOLE_JS), 'no polling timer');
});

test('diagnostics styles stay plain and phone-safe', () => {
  for (const selector of ['.console-group {', '.console-group > summary.console-group-head {', '.console-card > summary.card-head {', '.console-card .card-dot {', '.dev-card .dev-body {']) {
    assert.ok(NEXUS_CSS.includes(selector), `missing style: ${selector}`);
  }
  for (const selector of ['.usage-glance {', '.usage-more > summary {']) {
    assert.ok(ROVER_CSS.includes(selector), `missing style: ${selector}`);
  }
});
