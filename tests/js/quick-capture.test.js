'use strict';
/**
 * Room quick capture (roadmap item 12) -- source-level contract.
 *
 * The room script is not a module and owns no DOM outside the browser, so
 * these tests read the shipped files and pin the promises that matter:
 * the markup keeps exactly one input and gains no capture controls (the tab
 * walk in tests/browser/test_room.py is exact), the capture prefix is
 * explicit ("task:" / "note:"), it posts to the gated /api/v1 routes through
 * the shared auth helper, the confirmation copy is plain sentence case, and
 * nothing here polls.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const STATIC = path.join(__dirname, '..', '..', 'gateway', 'static');
const HTML = fs.readFileSync(path.join(STATIC, 'companion.html'), 'utf8');
const JS = fs.readFileSync(path.join(STATIC, 'companion.js'), 'utf8');
const CSS = fs.readFileSync(path.join(STATIC, 'companion.css'), 'utf8');

function captureBlock() {
  const start = JS.indexOf('/* --------------------------------------------------------------- capture */');
  const end = JS.indexOf('/* ---------------------------------------------------------- the thinking */');
  assert.ok(start !== -1 && end > start, 'the capture block is present');
  return JS.slice(start, end);
}

test('the room markup keeps its single input and gains no capture controls or hint', () => {
  assert.equal(HTML.split('<input').length - 1, 1);
  assert.doesNotMatch(HTML, /capture/i, 'the capture hint is built by script, not markup');
  assert.doesNotMatch(HTML, /<textarea/i);
});

test('no script-owned timer lives in the capture code or the room script', () => {
  assert.equal(JS.split('setInterval(').length - 1, 0);
  const block = captureBlock();
  assert.ok(!block.includes('setInterval('));
  assert.ok(!block.includes('setTimeout('), 'confirmations are not timed');
});

test('capture is an explicit task: / note: prefix and nothing looser', () => {
  const block = captureBlock();
  assert.ok(block.includes('prefix: "task:"'));
  assert.ok(block.includes('prefix: "note:"'));
  assert.ok(block.includes('lower.indexOf("task:") === 0'));
  assert.ok(block.includes('lower.indexOf("note:") === 0'));
  assert.ok(block.includes('return "";'), 'anything without the prefix is a normal message');
  assert.ok(block.includes('function captureKind(text)'));
  // A plain word like "task" or "note" alone is not a capture.
  assert.ok(!block.includes('indexOf("task")'), 'the colon is required');
  assert.ok(!block.includes('indexOf("note")'), 'the colon is required');
});

test('the capture POSTs go to the gated routes through the shared auth headers helper', () => {
  const block = captureBlock();
  assert.ok(block.includes('route: "/api/v1/tasks"'));
  assert.ok(block.includes('route: "/api/v1/notes"'));
  assert.ok(block.includes('fetch(spec.route, {'));
  assert.ok(block.includes('method: "POST"'));
  assert.ok(block.includes('headers: headers({ "Content-Type": "application/json" })'));
  assert.ok(block.includes('body: JSON.stringify({ text: content })'));
  assert.ok(block.includes('!resp.ok || !body || body.ok !== true'));
  assert.ok(block.includes('"Not saved: "'));
  assert.ok(!block.includes('X-Rover-Token'), 'the token travels through headers(), never hardcoded');
  assert.ok(!block.includes('/stream/command'), 'capture never sends a chat turn');
  assert.ok(!block.includes('say('), 'capture never calls the chat turn');
  assert.ok(block.includes('fetch("/api/v1/capture/recent?limit=3", { headers: headers() })'));
});

test('confirmation and hint copy is plain sentence case', () => {
  const block = captureBlock();
  assert.ok(block.includes('"Saved to your tasks."'));
  assert.ok(block.includes('"Saved to your notes."'));
  assert.ok(block.includes('"Saving to your "'));
  assert.ok(block.includes('"Press Enter to save this as a task."'));
  assert.ok(block.includes('"Press Enter to save this as a note."'));
  assert.ok(block.includes('"Start with \\"task:\\" or \\"note:\\" to save it without sending."'));
  assert.ok(block.includes('"Nothing to save yet - type the task after \\"task:\\"."'));
  assert.ok(block.includes('"Nothing to save yet - type the note after \\"note:\\"."'));
  assert.ok(block.includes('label: "Save task"'));
  assert.ok(block.includes('label: "Save note"'));
  assert.ok(!block.includes('"Save Task"') && !block.includes('"Save Note"'), 'sentence case');
});

test('the hint is built by script with no new focusable control and no input', () => {
  const block = captureBlock();
  assert.ok(block.includes('document.createElement("p")'));
  assert.ok(block.includes('captureHint.className = "capture-hint"'));
  assert.ok(block.includes('captureHint.id = "captureHint"'));
  assert.ok(block.includes('dock.appendChild(captureHint)'));
  assert.ok(!block.includes('<input'), 'no input is ever created for capture');
  assert.ok(!block.includes('<textarea'));
  assert.ok(!block.includes('createElement("button")'), 'no button: the pinned tab walk stays exact');
  assert.ok(!block.includes('tabindex'), 'nothing is taken out of the tab order either');
  assert.ok(JS.includes('installCaptureHint();') && JS.includes('loadRecentCaptures();'));
  assert.ok(JS.includes('$("#say").addEventListener("input", syncCapture);'));
});

test('a prefix is captured before say() runs and the button says what Enter will do', () => {
  const start = JS.indexOf('$("#line").addEventListener("submit"');
  const end = JS.indexOf('$("#go").addEventListener("click"', start);
  assert.ok(start !== -1 && end > start);
  const submit = JS.slice(start, end);
  const kindAt = submit.indexOf('var kind = captureKind(text)');
  const sayAt = submit.indexOf('say(text)');
  assert.ok(kindAt !== -1 && sayAt > kindAt, 'capture is checked before the chat path');
  assert.ok(submit.includes('saveCapture(kind, content)'));
  assert.ok(submit.includes('if (!content) { paintHint(CAPTURE[kind].empty, "bad"); return; }'));
  assert.ok(submit.includes('if (!captureBusy) saveCapture(kind, content);'));
  const block = captureBlock();
  assert.ok(block.includes('go.textContent = CAPTURE[kind].label;'));
  assert.ok(block.includes('go.textContent = "Send";'));
  assert.ok(block.includes('go.setAttribute("aria-label", CAPTURE[kind].label + " without sending");'));
  assert.ok(JS.includes('captureKind: captureKind'));
});

test('the hint line is quiet: no uppercase micro-label and no pill badge', () => {
  assert.ok(CSS.includes('.capture-hint {'));
  assert.ok(CSS.includes('.capture-hint[data-tone="bad"] { color: var(--bad); }'));
  assert.ok(!/\.capture-hint[^{]*\{[^}]*text-transform\s*:\s*uppercase/.test(CSS));
  assert.ok(!/\.capture-hint[^{]*\{[^}]*border-radius\s*:\s*999/.test(CSS));
  assert.ok(/\.capture-hint\s*\{[^}]*max-width:\s*min\(660px, 100%\)/.test(CSS), 'the hint wraps inside the input width');
});
