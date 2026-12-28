/**
 * Room history restore: every stored turn is drawn, not just the last six, and
 * a question whose answer never came back is still shown with a quiet note.
 *
 * Extracts the real restore() from gateway/static/companion.js and runs it
 * against a tiny harness (same style as attention-lead.test.js).
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const STATIC = path.join(__dirname, '..', '..', 'gateway', 'static');
const JS = fs.readFileSync(path.join(STATIC, 'companion.js'), 'utf8').replace(/\r\n/g, '\n');

function balancedSource(name) {
  const start = JS.indexOf(`function ${name}(`);
  assert.ok(start !== -1, `${name} exists`);
  let depth = 0;
  for (let i = JS.indexOf('{', start); i < JS.length; i += 1) {
    if (JS[i] === '{') depth += 1;
    else if (JS[i] === '}') {
      depth -= 1;
      if (depth === 0) return JS.slice(start, i + 1);
    }
  }
  throw new Error(`unbalanced ${name}`);
}

function runRestore(turns) {
  const calls = { exchanges: [], answers: [], plans: [], marks: 0, bottoms: 0 };
  const sandbox = {
    sessionId: 'room_test',
    restored: false,
    restoreSeq: 0,
    hadTurns: false,
    follow: false,
    headers: () => ({}),
    validRunId: (id) => typeof id === 'string' && /^(?:run|job)_[a-z0-9]{4,32}$/.test(id),
    plain: (s) => s,
    hello: () => {},
    exchange: (q, run) => { calls.exchanges.push([q, run]); return { row: { id: calls.exchanges.length }, reply: {} }; },
    answer: (reply, text, tone) => { calls.answers.push([reply, text, tone]); },
    settleReceipt: () => {},
    settleNote: () => {},
    drawPlan: (steps) => { calls.plans.push(steps); },
    markSaid: () => { calls.marks += 1; },
    toBottom: () => { calls.bottoms += 1; },
    fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve({ turns }) }),
  };
  vm.createContext(sandbox);
  vm.runInContext(balancedSource('restore') + '\nrestore();', sandbox);
  return new Promise((resolve) => setTimeout(() => resolve({ calls, sandbox }), 0));
}

function turn(role, text, n) {
  return { role, text, ts: 1700000000 + n, run_id: `run_${String(n).padStart(6, '0')}`, thinking: null };
}

test('restore draws the whole stored history, not just the last six turns', () => {
  const restore = balancedSource('restore');
  assert.ok(!restore.includes('.slice(-6)'), 'the six-turn cap is gone');
  assert.ok(restore.includes('turns.forEach(function (t) {'), 'every stored turn is walked');
  assert.ok(restore.includes('if (lastQ) {'), 'an unanswered trailing question is kept');
});

test('restore replays every exchange the server kept, oldest first', async () => {
  const turns = [];
  for (let i = 0; i < 10; i += 1) {
    turns.push(turn('user', `question ${i}`, i * 2));
    turns.push(turn('assistant', `answer ${i}`, i * 2 + 1));
  }
  const { calls, sandbox } = await runRestore(turns);
  assert.equal(calls.exchanges.length, 10);
  assert.deepEqual(calls.exchanges.map((e) => e[0]), turns.filter((t) => t.role === 'user').map((t) => t.text));
  assert.equal(calls.answers.length, 10);
  assert.ok(calls.answers.every((a) => a[2] === undefined), 'real answers keep their markdown rendering');
  assert.equal(sandbox.hadTurns, true);
  assert.equal(sandbox.restored, true);
  assert.ok(calls.bottoms >= 1, 'the restored thread lands at the bottom');
});

test('a question with no recorded answer is shown with a quiet note instead of dropped', async () => {
  const turns = [
    turn('user', 'first question', 0),
    turn('assistant', 'first answer', 1),
    turn('user', 'stopped question', 2),
  ];
  const { calls } = await runRestore(turns);
  assert.deepEqual(calls.exchanges.map((e) => e[0]), ['first question', 'stopped question']);
  assert.equal(calls.answers.length, 2);
  assert.equal(calls.answers[1][2], 'quiet');
  assert.match(calls.answers[1][1], /no answer/i);
});

test('a plan attached to the newest turn is redrawn on restore', async () => {
  const steps = [{ n: 1, goal: 'look', action: 'investigate', label: 'look', status: 'done' }];
  const turns = [
    turn('user', 'q', 0),
    Object.assign(turn('assistant', 'a', 1), { thinking: { plan: { steps } } }),
  ];
  const { calls } = await runRestore(turns);
  assert.equal(calls.plans.length, 1);
  assert.deepEqual(calls.plans[0], steps);
});

test('an earlier unanswered question is kept when another question follows it', async () => {
  const turns = [
    turn('user', 'stopped question', 0),
    turn('user', 'second question', 2),
    turn('assistant', 'second answer', 3),
  ];
  const { calls } = await runRestore(turns);
  assert.deepEqual(calls.exchanges.map((e) => e[0]), ['stopped question', 'second question']);
  assert.equal(calls.answers.length, 2, 'both questions get their reply');
  assert.equal(calls.answers[0][2], 'quiet');
  assert.match(calls.answers[0][1], /no answer/i);
  assert.equal(calls.answers[1][2], undefined, 'the real answer is not turned into a note');
  assert.equal(calls.answers[1][1], 'second answer');
});

