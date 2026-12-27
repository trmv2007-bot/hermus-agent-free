'use strict';
/**
 * Presence look helpers (look.js) and the surrounding overlay wiring:
 * size, opacity, captions and on-screen placement.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const LOOK = require(path.join(__dirname, '..', '..', 'gateway', 'static', 'presence', 'look.js'));
const DIR = path.join(__dirname, '..', '..', 'gateway', 'static', 'presence');
const APP_JS = fs.readFileSync(path.join(DIR, 'app.js'), 'utf8');
const APP_CSS = fs.readFileSync(path.join(DIR, 'app.css'), 'utf8');
const HTML = fs.readFileSync(path.join(DIR, 'index.html'), 'utf8');

const params = (query) => new URLSearchParams(query);
const dist = (a, b) => Math.hypot(a.x - b.x, a.y - b.y);

test('sanitizePrefs clamps scale and opacity and keeps defaults for junk', () => {
  assert.deepEqual(LOOK.sanitizePrefs(null), { scale: 1, opacity: 1, captions: true });
  assert.deepEqual(LOOK.sanitizePrefs({ scale: 9, opacity: -2 }), { scale: 1.6, opacity: 0.3, captions: true });
  assert.deepEqual(LOOK.sanitizePrefs({ scale: 0.1, opacity: 4 }), { scale: 0.6, opacity: 1, captions: true });
  assert.deepEqual(LOOK.sanitizePrefs({ scale: '1.25', opacity: '0.8' }), { scale: 1.25, opacity: 0.8, captions: true });
  assert.deepEqual(LOOK.sanitizePrefs({ scale: 'nope', opacity: NaN, captions: 'off' }), { scale: 1, opacity: 1, captions: false });
  assert.deepEqual(LOOK.sanitizePrefs({ scale: true, captions: 'maybe' }), { scale: 1, opacity: 1, captions: true });
});

test('sanitizePrefs merges a partial patch over a base', () => {
  const base = { scale: 1.25, opacity: 0.7, captions: false };
  assert.deepEqual(LOOK.sanitizePrefs({ scale: 0.8 }, base), { scale: 0.8, opacity: 0.7, captions: false });
  assert.deepEqual(LOOK.sanitizePrefs({ captions: 1 }, base), { scale: 1.25, opacity: 0.7, captions: true });
});

test('prefsFromQuery reads only valid look overrides', () => {
  assert.deepEqual(LOOK.prefsFromQuery(params('scale=1.3&opacity=0.5&captions=0')), { scale: 1.3, opacity: 0.5, captions: false });
  assert.deepEqual(LOOK.prefsFromQuery(params('captions=on')), { captions: true });
  assert.deepEqual(LOOK.prefsFromQuery(params('scale=99&opacity=&captions=maybe')), { scale: 1.6 });
  assert.deepEqual(LOOK.prefsFromQuery(params('')), {});
  assert.deepEqual(LOOK.prefsFromQuery(null), {});
});

test('cycleScale steps compact -> default -> large -> compact, both ways', () => {
  assert.deepEqual(LOOK.SCALE_STEPS, [0.8, 1, 1.25]);
  assert.equal(LOOK.cycleScale(1), 1.25);
  assert.equal(LOOK.cycleScale(1.25), 0.8);
  assert.equal(LOOK.cycleScale(0.8), 1);
  assert.equal(LOOK.cycleScale(1, -1), 0.8);
  assert.equal(LOOK.cycleScale(0.7), 1);
  assert.equal(LOOK.cycleScale(undefined), 1.25);
});

test('bubblePlacement sits above by default, below near the top, never off-screen', () => {
  const size = [200, 60];
  const normal = LOOK.bubblePlacement(500, 600, 44, size, 1000, 800);
  assert.equal(normal.placement, 'above');
  assert.ok(normal.y + size[1] < 600 - 44, 'bubble clears the character');
  assert.equal(normal.x, 400);

  const high = LOOK.bubblePlacement(500, 100, 44, size, 1000, 800);
  assert.equal(high.placement, 'below');
  assert.ok(high.y > 100 + 44, 'below placement clears the character');

  const left = LOOK.bubblePlacement(20, 600, 44, size, 1000, 800);
  assert.ok(left.x >= 8, 'clamped to the left edge');
  const right = LOOK.bubblePlacement(990, 600, 44, size, 1000, 800);
  assert.ok(right.x + size[0] <= 1000 - 8, 'clamped to the right edge');

  const topCorner = LOOK.bubblePlacement(300, 20, 30, [900, 400], 400, 300);
  assert.ok(topCorner.x >= 8 && topCorner.y >= 8);
  assert.ok(topCorner.y + 400 <= 300 - 8 + 400 || topCorner.y <= 300 - 8, 'y is clamped on-screen');
});

test('quick buttons sit on the upper shoulders inside the shell hit circle', () => {
  for (const r of [30, 44, 80]) {
    const [left, right] = LOOK.quickPositions(400, 300, r);
    assert.ok(left.x < 400 && right.x > 400);
    assert.ok(left.y < 300 && right.y < 300, 'above the centre');
    for (const spot of [left, right]) {
      const d = dist({ x: spot.x, y: spot.y }, { x: 400, y: 300 });
      assert.ok(d < r * 1.35, 'inside the 1.35 r interactive circle');
    }
    assert.ok(LOOK.quickHitRadius(r) > 0);
  }
});

test('renderer source: look.js loads before app.js and the quick controls exist', () => {
  assert.ok(HTML.includes('id="quick"'));
  assert.ok(HTML.includes('id="quick-size"'));
  assert.ok(HTML.includes('id="quick-captions"'));
  const lookAt = HTML.indexOf('/presence/overlay/look.js__TOKEN_QUERY__');
  const appAt = HTML.indexOf('/presence/overlay/app.js__TOKEN_QUERY__');
  assert.ok(lookAt > 0 && appAt > lookAt, 'look.js loads before app.js');
  assert.ok(!HTML.includes('innerHTML'));
});

test('renderer source: look prefs are applied, saved, pushed and guarded', () => {
  assert.equal((APP_JS.match(/innerHTML/g) || []).length, 0, 'no innerHTML in the renderer');
  assert.ok(APP_JS.includes('rover.presence.prefs.v1'));
  assert.ok(APP_JS.includes('localStorage.getItem(PREFS_KEY)'));
  assert.ok(APP_JS.includes('fetch("/api/presence/prefs"'));
  assert.ok(APP_JS.includes('document.body.dataset.captions = prefs.captions ? "on" : "off"'));
  assert.ok(APP_JS.includes('document.documentElement.style.opacity = String(prefs.opacity)'));
  assert.ok(APP_JS.includes('X-Rover-Token'));
  assert.ok(APP_JS.includes('typeof prefs !== "undefined"'), 'updateBubble tolerates the sliced-test sandbox');
  assert.ok(APP_JS.includes('typeof Look !== "undefined"'), 'bubble placement has an inline fallback');
  assert.ok(APP_JS.includes('cycleScale(prefs.scale)'));
});

test('renderer CSS hides the bubble when captions are off and shows quick buttons only on hover', () => {
  assert.ok(APP_CSS.includes('body[data-captions="off"] .bubble'));
  assert.ok(APP_CSS.includes('.quick[data-visible="true"] .quick__btn'));
  assert.ok(APP_CSS.includes('pointer-events: none;'));
  const offRule = APP_CSS.slice(APP_CSS.indexOf('body[data-captions="off"] .bubble'));
  assert.ok(offRule.slice(0, 120).includes('display: none;'));
});
