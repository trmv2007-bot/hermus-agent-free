'use strict';
/**
 * Diagnostics "How you use Rover this week" report (feedback design, Slice 2)
 * -- source-level contract.
 *
 * usage-report.js is a classic browser script (no DOM at require time), so
 * these tests read the shipped files and pin the promises that matter:
 * the section sits at the top of the Diagnostics tab, the script is served
 * same-origin with defer, it fetches the gated report route with the token
 * header, it never owns a timer, and it stays plain paper (no pills, no
 * uppercase labels, no innerHTML).
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const STATIC = path.join(__dirname, '..', '..', 'gateway', 'static');
const HTML = fs.readFileSync(path.join(STATIC, '..', 'control.html'), 'utf8');
const JS = fs.readFileSync(path.join(STATIC, 'usage-report.js'), 'utf8');
const ROOM_JS = fs.readFileSync(path.join(STATIC, 'control-room.js'), 'utf8');
const CSS = fs.readFileSync(path.join(STATIC, 'rover.css'), 'utf8');

test('Diagnostics carries the report section first and loads the script deferred', () => {
  const systemsAt = HTML.indexOf('id="tab-systems"');
  const sectionAt = HTML.indexOf('id="usageReport"');
  const panelsAt = HTML.indexOf('id="consolePanels"');
  assert.ok(systemsAt !== -1 && sectionAt !== -1 && panelsAt !== -1);
  assert.ok(systemsAt < sectionAt && sectionAt < panelsAt, 'section sits at the top of the Diagnostics tab, above the console panels');
  assert.ok(HTML.includes('How you use Rover this week'));
  assert.ok(HTML.includes('<script src="/static/usage-report.js" defer></script>'));
  assert.ok(HTML.indexOf('/static/scheduler.js') < HTML.indexOf('/static/usage-report.js'), 'the scheduler loads first');
  assert.ok(HTML.includes('id="usageReportRefresh"'));
  assert.ok(HTML.includes('id="usageReportBody"'));
  // The section is a plain <section>, not a tab and not a card.
  assert.ok(!/id="usageReport"[^>]*role="tab"/.test(HTML));
});

test('the script owns no timer and is the only new static asset', () => {
  assert.equal(JS.split('setInterval(').length - 1, 0);
  assert.equal(JS.split('setTimeout(').length - 1, 0, 'fetches happen on tab activation / click only');
  assert.equal(ROOM_JS.split('setInterval(').length - 1, 0);
  assert.doesNotMatch(JS, /\bsetInterval\b|\bsetTimeout\b/);
});

test('the report is fetched from the gated route with the token header through the shared client', () => {
  assert.ok(JS.includes('const REPORT_URL = "/api/v1/usage/report?days=7";'));
  assert.ok(JS.includes('window.RoverNexus.api(REPORT_URL)'), 'prefers the control room client that sends X-Rover-Token');
  assert.ok(JS.includes('function headers(extra)'));
  assert.ok(JS.includes('out["X-Rover-Token"] = token'));
  assert.ok(JS.includes('headers: headers()'), 'the fetch fallback also carries the token header');
  assert.ok(!JS.includes('?token='), 'never puts the token in the URL');
  assert.ok(JS.includes('rover_gateway_token'));
  assert.ok(JS.includes('"Could not load the report: "'), 'failures are shown as a quiet line, not a crash');
});

test('the view loads on first Diagnostics open and on Refresh click', () => {
  assert.ok(JS.includes('window.addEventListener("rover:tab"'));
  assert.ok(JS.includes('if (name === "systems") loadReport(false)'));
  assert.ok(JS.includes('parts.button.addEventListener("click", refresh)'));
  assert.ok(ROOM_JS.includes('new CustomEvent("rover:tab", { detail: { name } })'), 'refreshTab announces the opened tab');
  assert.ok(JS.includes('window.RoverUsageReport = { refresh, loadReport }'));
});

test('the renderer prints plain sentences and hairline tables, never markup from data', () => {
  assert.ok(!JS.includes('innerHTML'));
  assert.ok(!JS.includes('insertAdjacentHTML'));
  assert.ok(!JS.includes('outerHTML'));
  assert.ok(!JS.includes('document.write'));
  assert.ok(JS.includes('node.textContent = String(text)'), 'all report text is written via textContent');
  for (const label of [
    'Turns per day',
    'Models and cost',
    'Your ratings',
    'Tools you reach for',
    'Waiting for you',
    'What broke',
    'Storage on this PC',
    'No data yet',
    'No turns yet in the last ',
    'No model usage recorded yet.',
    'No ratings yet. Use Helpful or Not helpful on a Room reply.',
  ]) {
    assert.ok(JS.includes(label), `missing label: ${label}`);
  }
  assert.ok(JS.includes('model.cost_label'), 'cost wording comes from the server ("free (not metered)")');
  assert.ok(JS.includes('TAG_WORDS') && JS.includes('Didn\'t do it'));
  // No badge / pill vocabulary or uppercase micro-labels in the view.
  assert.doesNotMatch(JS, /className\s*=\s*"[^"]*\b(pill|badge)\b/);
  assert.ok(!CSS.includes('text-transform: uppercase;\n  color: var(--muted);\n  font-family: var(--mono)'));
});

test('expired approvals are named instead of silently dropped', () => {
  assert.ok(JS.includes('const expired = Number(approvals.expired) || 0;'));
  assert.ok(JS.includes('can no longer be approved.'));
  assert.ok(JS.includes('plural(expired, "request")'));
});

test('report styles are plain paper hairlines, scoped to the report only', () => {
  for (const selector of [
    '.usage-report {',
    '.usage-report-head {',
    '.usage-report-body {',
    '.usage-block {',
    '.usage-line {',
    '.usage-sub {',
    '.usage-quiet {',
    '.usage-report .usage-table {',
    '.usage-report .usage-day-empty td',
  ]) {
    assert.ok(CSS.includes(selector), `missing style: ${selector}`);
  }
  const start = CSS.indexOf('.usage-report {');
  const end = CSS.indexOf('/* ============ phone:', start);
  assert.ok(start !== -1 && end > start);
  const block = CSS.slice(start, end);
  assert.ok(!/text-transform\s*:\s*uppercase/.test(block), 'sentence case only');
  assert.ok(!/border-radius\s*:\s*999/.test(block), 'no pill badges');
  assert.ok(!/@keyframes|animation\s*:|box-shadow\s*:\s*0\s+0/.test(block), 'no glow, no motion');
  // Hairlines: the table uses bottom borders only, and blocks separate with a top hairline.
  assert.ok(block.includes('border-top: 1px solid #161619'));
  assert.ok(block.includes('border-bottom: 1px solid #1a1a1d'));
});
