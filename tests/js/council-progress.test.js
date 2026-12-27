'use strict';
/**
 * Council progress in the Room: council_started / council_turn /
 * council_progress / council_finished drive the live "doing" line and leave
 * the rest of the event stream to the existing handlers.
 *
 * Run: node --test tests/js/council-progress.test.js
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ROOM_JS = fs.readFileSync(path.join(__dirname, '..', '..', 'gateway', 'static', 'companion.js'), 'utf8');
const JS = ROOM_JS.replace(/\r\n/g, '\n');

function harness() {
  const from = JS.indexOf('function doingEvent(work, ev, d) {');
  const to = JS.indexOf('/* The turn is over (or stopped, or waiting on you)', from);
  assert.ok(from > 0 && to > from, 'doingEvent exists');
  const added = [];
  const phases = [];
  const ctx = {
    doingAdd: (work, state, text) => { added.push({ state, text }); },
    doingPhase: (work, state, text) => { phases.push({ state, text }); },
    doingPlan: () => {},
    clipWords: (value, n) => {
      const s = String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
      return s.length > n ? s.slice(0, Math.max(0, n - 3)) + '...' : s;
    },
    doingTime: (ms) => {
      const n = Number(ms);
      if (!isFinite(n) || n < 0) return '';
      if (n >= 1000) return (n / 1000).toFixed(1) + 's';
      return Math.round(n) + ' ms';
    },
  };
  vm.runInNewContext(JS.slice(from, to) + '\nthis.doingEvent = doingEvent;', ctx);
  const work = { host: {}, writing: true };
  return { work, added, phases, run: (ev, d) => ctx.doingEvent(work, ev, d || {}) };
}

test('council_started names the council and stops the typing line', () => {
  const h = harness();
  h.run('council_started', { max_members: 3, max_rounds: 1 });
  assert.deepEqual(h.added, [{ state: 'info', text: 'council of 3 models, 1 round' }]);
  assert.equal(h.work.writing, false);
  assert.deepEqual(h.phases, [{ state: 'working', text: 'council deliberating' }]);
});

test('council_turn names the round in plain words', () => {
  const h = harness();
  h.run('council_turn', { agent: 'Ada', round: 1 });
  h.run('council_turn', { agent: 'Ada', round: 99 });
  h.run('council_turn', { agent: 'Ada', round: 98 });
  h.run('council_turn', { agent: 'chair', round: 97 });
  h.run('council_turn', { agent: 'Ada', round: 96 });
  h.run('council_turn', { agent: 'chair', round: 95 });
  assert.deepEqual(h.phases.map((p) => p.text), [
    'council: proposal from Ada',
    'council: vote from Ada',
    'council: plan from Ada',
    'council: executor',
    'council: replan from Ada',
    'council: final answer',
  ]);
});

test('a system note (cancel, budget) is not shown as a speaker', () => {
  const h = harness();
  h.run('council_turn', { agent: 'system', round: 0 });
  assert.deepEqual(h.phases, []);
});

test('council_progress shows the message and ignores an empty one', () => {
  const h = harness();
  h.run('council_progress', { message: 'step 2 of 3: check the logs' });
  h.run('council_progress', { message: '   ' });
  assert.equal(h.phases.length, 1);
  assert.equal(h.phases[0].text, 'council: step 2 of 3: check the logs');
});

test('council_finished reports steps, elapsed time and how it ended', () => {
  const ok = harness();
  ok.run('council_finished', { steps_done: 2, steps_total: 3, elapsed_ms: 42000 });
  assert.deepEqual(ok.added, [{ state: 'done', text: 'council finished: 2 of 3 steps - 42.0s' }]);

  const cancelled = harness();
  cancelled.run('council_finished', { steps_done: 0, steps_total: 2, cancelled: true, elapsed_ms: 500 });
  assert.deepEqual(cancelled.added, [{ state: 'failed', text: 'council finished: 0 of 2 steps (cancelled) - 500 ms' }]);

  const timedOut = harness();
  timedOut.run('council_finished', { steps_done: 0, steps_total: 0, timed_out: true, elapsed_ms: 1500 });
  assert.deepEqual(timedOut.added, [{ state: 'failed', text: 'council finished (time budget spent) - 1.5s' }]);

  const refused = harness();
  refused.run('council_finished', { steps_done: 0, steps_total: 0, refused: true, elapsed_ms: 20 });
  assert.deepEqual(refused.added, [{ state: 'info', text: 'council finished (no free model answered) - 20 ms' }]);
});

test('other events are left to the existing handlers', () => {
  const h = harness();
  h.run('council_unknown_event', { message: 'ignored' });
  h.run('run_error', {});
  assert.deepEqual(h.added, []);
  assert.deepEqual(h.phases, []);
});
