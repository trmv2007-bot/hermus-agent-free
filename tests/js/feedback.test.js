'use strict';
/**
 * Room verdict buttons (roadmap item 6, Slice 1) -- source-level contract.
 *
 * The room script is not a module and owns no DOM outside the browser, so
 * these tests read the shipped files and pin the promises that matter:
 * one input in the markup, verdict controls built by script, labels in plain
 * sentence case, the run id carried on the row, and the feedback POST going
 * through the existing auth headers helper.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const STATIC = path.join(__dirname, '..', '..', 'gateway', 'static');
const HTML = fs.readFileSync(path.join(STATIC, 'companion.html'), 'utf8');
const JS = fs.readFileSync(path.join(STATIC, 'companion.js'), 'utf8');
const CSS = fs.readFileSync(path.join(STATIC, 'companion.css'), 'utf8');

test('the room markup keeps its single input and gains no verdict controls', () => {
  assert.equal(HTML.split('<input').length - 1, 1);
  assert.doesNotMatch(HTML, /verdict/i, 'verdict controls are created by script, not markup');
  assert.doesNotMatch(HTML, /<textarea/i);
});

test('no script-owned timer and verdict labels are sentence case', () => {
  assert.equal(JS.split('setInterval(').length - 1, 0);
  assert.ok(JS.includes('"Helpful"'));
  assert.ok(JS.includes('"Not helpful"'));
  assert.ok(!JS.includes('"Not Helpful"'), 'sentence case: Not helpful');
  assert.ok(JS.includes('"Thanks - kept on this PC."'));
  assert.ok(JS.includes('"Not saved: "'));
  assert.ok(JS.includes('"verdict"') && JS.includes('"verdict-note"'));
});

test('the verdict row is built by script with plain buttons and no pill styling', () => {
  const start = JS.indexOf('function drawVerdict(');
  const end = JS.indexOf('/* --------------------------------------------------------------- one turn */');
  assert.ok(start !== -1 && end > start);
  const block = JS.slice(start, end);
  assert.ok(block.includes('document.createElement("div")'));
  assert.ok(block.includes('document.createElement("button")'));
  assert.ok(block.includes('type = "button"'));
  assert.ok(block.includes('aria-pressed'));
  assert.ok(!block.includes('<input'), 'no input is ever created for verdicts');
  assert.ok(!block.includes('<textarea'));
  assert.ok(CSS.includes('.verdict {') && CSS.includes('.verdict-note {'));
  assert.ok(CSS.includes('.verdict[data-settled="true"]'), 'the settled line stays visible outside hover');
  assert.ok(CSS.includes('min-height: 44px'), '44 px hit area on the verdict buttons');
  assert.ok(!/\.verdict[^{]*\{[^}]*text-transform\s*:\s*uppercase/.test(CSS), 'no uppercase micro-labels');
  assert.ok(!/\.verdict[^{]*\{[^}]*border-radius\s*:\s*999/.test(CSS), 'no pill badges');
});

test('a turn carries data-run-id from the gateway run id, live and restored', () => {
  assert.ok(JS.includes('resp.headers.get("X-Rover-Job")'));
  assert.ok(JS.includes('row.dataset.runId = runId'));
  assert.ok(JS.includes('made.row.dataset.runId = jobId'));
  assert.ok(JS.includes('function validRunId('));
  assert.ok(JS.includes('^run_[a-z0-9]{4,32}') || JS.includes('(?:run|job)_[a-z0-9]{4,32}'));
  assert.ok(JS.includes('validRunId(t.run_id)'), 'restored turns reuse the snapshot run_id when valid');
  assert.ok(JS.includes('t.role === "user"') && JS.includes('exchange(lastQ,'));
  // Quiet/error lines and approval cards drop the verdict controls.
  assert.ok(JS.includes('clearVerdict(reply.parentNode)'));
  const answerBlock = JS.slice(JS.indexOf('function answer('), JS.indexOf('function splitNote('));
  assert.ok(answerBlock.includes('tone === "quiet" || tone === "error"'));
  const card = JS.slice(JS.indexOf('function approvalCard('), JS.indexOf('function approvalCard(') + 300);
  assert.ok(card.includes('clearVerdict(reply.parentNode)'));
});

test('the feedback POST uses the shared auth headers helper and posts to the gated route', () => {
  const start = JS.indexOf('function send(rating)');
  const end = JS.indexOf('yes.addEventListener("click"', start);
  assert.ok(start !== -1 && end > start);
  const send = JS.slice(start, end);
  assert.ok(send.includes('fetch("/api/v1/feedback"'));
  assert.ok(send.includes('method: "POST"'));
  assert.ok(send.includes('headers: headers({ "Content-Type": "application/json" })'));
  assert.ok(send.includes('JSON.stringify({ run_id: runId, surface: "room", rating: rating })'));
  assert.ok(send.includes('body.saved !== true'));
  assert.ok(send.includes('"Not saved: "'));
  assert.ok(!send.includes('X-Rover-Token'), 'the token travels through headers(), never hardcoded');
  assert.ok(!send.includes('setInterval('));
  assert.ok(send.includes('"up"') && send.includes('"down"'));
});
