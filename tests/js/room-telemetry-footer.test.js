'use strict';
/**
 * The footer's turn telemetry: the line under the answer says how long the
 * turn took and how many tokens it spent, the tooltip names the model and the
 * full breakdown, and a reply cut at the output limit says so.
 *
 * Run: node --test tests/js/room-telemetry-footer.test.js
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ROOM_JS = fs.readFileSync(path.join(__dirname, '..', '..', 'gateway', 'static', 'companion.js'), 'utf8');
const JS = ROOM_JS.replace(/\r\n/g, '\n');

function helpers() {
  const from = JS.indexOf('function telemetryLine(t)');
  const to = JS.indexOf('/* ------------------------------------------------------- the stored answer */', from);
  assert.ok(from > 0 && to > from, 'telemetry helpers exist');
  const ctx = {};
  vm.runInNewContext(JS.slice(from, to) + '\nthis.telemetryLine = telemetryLine; this.telemetryTitle = telemetryTitle;', ctx);
  return ctx;
}

test('telemetryLine is compact: elapsed and tokens only', () => {
  const { telemetryLine } = helpers();
  assert.equal(telemetryLine(null), '');
  assert.equal(telemetryLine({}), '');
  assert.equal(telemetryLine({ elapsed_ms: 3200, total_tokens: 1200 }), '3.2s \u00b7 1.2k tok');
  assert.equal(telemetryLine({ elapsed_ms: 450, total_tokens: 87 }), '450ms \u00b7 87 tok');
  assert.equal(telemetryLine({ elapsed_ms: 900, total_tokens: 10, truncated: true }), '900ms \u00b7 10 tok \u00b7 cut short');
});

test('telemetryTitle names the model, return, tokens, steps and finish reason', () => {
  const { telemetryTitle } = helpers();
  const title = telemetryTitle({
    model: 'pooled/pooled-deepseek', returned_model: 'deepseek-v4.1-flash', tier: 'hosted',
    elapsed_ms: 3200, prompt_tokens: 100, completion_tokens: 20, total_tokens: 120, steps: 2,
    finish_reason: 'length',
  });
  assert.ok(title.includes('pooled/pooled-deepseek'));
  assert.ok(title.includes('served by deepseek-v4.1-flash'));
  assert.ok(title.includes('tier hosted'));
  assert.ok(title.includes('100 in / 20 out'));
  assert.ok(title.includes('2 steps'));
  assert.ok(title.includes('finish: length'));
  const stop = telemetryTitle({ model: 'm', finish_reason: 'stop', steps: 1 });
  assert.ok(!stop.includes('finish:'));
  assert.ok(stop.includes('1 step') && !stop.includes('1 steps'));
});

test('say() resets telemetry, agent_response and stored answer capture it, footer shows it', () => {
  const say = JS.slice(JS.indexOf('function say(text)'), JS.indexOf('function stop()'));
  assert.ok(say.includes('telemetryNow = null;'), 'a new turn starts with no stale telemetry');
  assert.ok(say.includes('var tele = reply.dataset.tone === "quiet" ? "" : telemetryLine(telemetryNow);'));
  assert.ok(say.includes('under([routed || modelLabel, tele].filter(Boolean).join(" \u00b7 "));'));
  assert.ok(say.includes('telemetryTitle(telemetryNow)'));
  const respAt = JS.indexOf('        if (ev === "agent_response") {');
  const respEnd = JS.indexOf('        if (ev === "approval_required")', respAt);
  assert.ok(respAt > 0 && respEnd > respAt, 'agent_response handler slice exists');
  const resp = JS.slice(respAt, respEnd);
  assert.ok(resp.includes('if (d.telemetry && typeof d.telemetry === "object") telemetryNow = d.telemetry;'));
  const stored = JS.slice(JS.indexOf('function fetchStoredAnswer'), JS.indexOf('/* --------------------------------------------------------------- one turn */'));
  assert.ok(stored.includes('if (result.telemetry && typeof result.telemetry === "object") telemetryNow = result.telemetry;'));
  assert.ok(JS.includes('var telemetryNow = null;'));
  assert.equal((JS.match(/telemetryNow/g) || []).length >= 5, true);
});
