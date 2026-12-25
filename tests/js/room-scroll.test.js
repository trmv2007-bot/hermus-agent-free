/**
 * Room scroll: the chat bar stays put when the thread scrolls up, and reading
 * older messages is never undone by streaming output.
 *
 * Before: the Room page grew with its thread, so scrolling up pushed the dock
 * (input line) and survey down out of the viewport; and every llm_delta called
 * toBottom(true), yanking a reader back to the bottom while Rover streamed.
 * After: on desktop the Room is exactly one viewport tall and only .stage
 * scrolls; the thread follows new output only while the person is at the
 * bottom (sending a line or returning to the bottom re-pins it).
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const STATIC = path.join(__dirname, '..', '..', 'gateway', 'static');
const CSS = fs.readFileSync(path.join(STATIC, 'rover.css'), 'utf8');
const ROOM_CSS = fs.readFileSync(path.join(STATIC, 'companion.css'), 'utf8');
const JS = fs.readFileSync(path.join(STATIC, 'companion.js'), 'utf8').replace(/\r\n/g, '\n');

function desktopRoomBlock() {
  const start = CSS.indexOf('/* ============ the room: live rail');
  const end = CSS.indexOf('/* ============ responsive ============ */');
  assert.ok(start > 0 && end > start, 'rail block markers exist');
  const block = CSS.slice(start, end);
  const at = block.indexOf('@media (min-width: 1081px) {');
  assert.ok(at > 0, 'desktop placement block exists');
  return block.slice(at);
}

test('desktop Room is pinned to the viewport and only the stage scrolls', () => {
  const block = desktopRoomBlock();
  const rule = block.slice(block.indexOf('body.room {'), block.indexOf('}', block.indexOf('body.room {')));
  assert.ok(rule.includes('height: 100vh;'), 'one viewport tall (fallback)');
  assert.ok(rule.includes('height: 100dvh;'), 'one viewport tall (dynamic)');
  assert.ok(rule.includes('overflow: hidden;'), 'the page itself does not scroll');
  assert.ok(rule.includes('minmax(0, 1fr) auto auto'), 'stage row is the flexible one, survey and dock stay auto');
  assert.ok(/\.stage \{[^}]*overflow-y:\s*auto;/s.test(ROOM_CSS), 'the stage is the scroller');
});

test('scrolling up stops the follow; sending or returning to the bottom resumes it', () => {
  assert.ok(JS.includes('var follow = true;'), 'follow flag exists');
  assert.ok(JS.includes('function keepPinned() {\n    toBottom(follow);\n  }'), 'keepPinned follows the flag');
  assert.ok(
    JS.includes('stage.addEventListener("scroll", function () { follow = nearBottom(); }, { passive: true });'),
    'scroll listener updates the flag'
  );
  const exchange = JS.slice(JS.indexOf('function exchange(saidText, runId)'), JS.indexOf('/* ------------------------------------------------------ reply formatting */'));
  assert.ok(exchange.includes('follow = true;') && exchange.includes('toBottom(true);'), 'sending a new line pins to the bottom');
  assert.equal((JS.match(/follow = true;\n\s+toBottom\(true\);/g) || []).length, 3, 'exchange, restore and first look re-pin');
});

test('streaming, tool activity and approval cards never yank a scrolled-up reader', () => {
  const deltaAt = JS.indexOf('if (ev === "llm_delta" && d.text) {');
  const delta = JS.slice(deltaAt, JS.indexOf('return;', deltaAt));
  assert.ok(delta.includes('keepPinned();'), 'llm_delta follows the flag');
  assert.ok(!delta.includes('toBottom(true)'), 'llm_delta no longer forces the bottom');
  assert.ok(JS.includes('blocks.forEach(function (b) { if (b.trim()) handle(b); });\n          keepPinned();'), 'each stream batch keeps the pin');
  const approvalAt = JS.indexOf('reply.parentNode.appendChild(card);');
  const after = JS.slice(approvalAt, approvalAt + 120);
  assert.ok(after.includes('keepPinned();') && !after.includes('toBottom(true)'), 'approval card follows the flag');
  assert.equal((JS.match(/toBottom\(true\)/g) || []).length, 3, 'only send / restore / first look force the bottom');
});