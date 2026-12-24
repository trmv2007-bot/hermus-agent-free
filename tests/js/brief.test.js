'use strict';
/**
 * Morning brief / evening digest in the Room (roadmap item 9) -- source-level contract.
 *
 * The room script is not a module and owns no DOM outside the browser, so
 * these tests read the shipped files and pin the promises that matter: the
 * markup keeps exactly one input, the brief card is a hidden slot with no
 * focusable addition to the pinned Tab walk, the card fetches the gated
 * read-only route once on boot through the shared auth helper, every server
 * string is rendered as text (never as markup), dismissal is one localStorage
 * key per local date, and nothing here polls or runs on a timer.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const ROOT = path.join(__dirname, '..', '..');
const STATIC = path.join(ROOT, 'gateway', 'static');
const HTML = fs.readFileSync(path.join(STATIC, 'companion.html'), 'utf8');
const JS = fs.readFileSync(path.join(STATIC, 'companion.js'), 'utf8');
const CSS = fs.readFileSync(path.join(STATIC, 'companion.css'), 'utf8');
const ROUTE = fs.readFileSync(path.join(ROOT, 'gateway', 'routes_brief.py'), 'utf8');
const BRIEF = fs.readFileSync(path.join(ROOT, 'core', 'brief.py'), 'utf8');
const GATEWAY = fs.readFileSync(path.join(ROOT, 'gateway', 'gateway.py'), 'utf8');

function briefBlock() {
  const start = JS.indexOf('/* ---------------------------------------------------------------- the brief */');
  const end = JS.indexOf('window.addEventListener("DOMContentLoaded"', start);
  assert.ok(start !== -1 && end > start, 'the brief block is present');
  return JS.slice(start, end);
}

function briefMarkup() {
  const start = HTML.indexOf('id="briefCard"');
  const end = HTML.indexOf('</section>', start);
  assert.ok(start !== -1 && end > start, 'the brief card slot is present');
  return HTML.slice(HTML.lastIndexOf('<section', start), end + '</section>'.length);
}

test('the room markup keeps its single input and gains one hidden brief slot', () => {
  assert.equal(HTML.split('<input').length - 1, 1);
  assert.doesNotMatch(HTML, /<textarea/i);
  const card = briefMarkup();
  assert.ok(/<section class="brief" id="briefCard"[^>]*hidden/.test(card), 'the card ships hidden');
  for (const id of ['briefTitle', 'briefLines', 'briefDismiss']) {
    assert.ok(card.includes(`id="${id}"`), id);
  }
  assert.ok(card.includes('id="briefTitle"'));
  assert.ok(card.includes('aria-labelledby="briefTitle"'));
  const dismiss = card.slice(card.indexOf('id="briefDismiss"'));
  assert.ok(dismiss.includes('type="button"'));
  assert.ok(dismiss.includes('aria-label="Dismiss today\'s brief"'));
  assert.ok(dismiss.includes('tabindex="-1"'), 'the pinned five-stop Tab walk is unchanged');
  assert.ok(card.includes('>Dismiss</button>'));
  assert.ok(!card.includes('<input'), 'the brief never adds an input');
  assert.ok(!card.includes('<textarea'));
  assert.ok(!/<button[^>]*briefDismiss[^>]*tabindex="0"/.test(card));
  assert.ok(HTML.indexOf('id="briefCard"') < HTML.indexOf('id="being"'), 'the card sits at the top of the stage');
  assert.ok(HTML.indexOf('id="briefCard"') > HTML.indexOf('id="stage"'));
});

test('no script-owned timer lives in the brief code or the room script', () => {
  assert.equal(JS.split('setInterval(').length - 1, 0);
  const block = briefBlock();
  assert.ok(!block.includes('setInterval('));
  assert.ok(!block.includes('setTimeout('));
  assert.ok(!block.includes('setInterval') && !block.includes('setTimeout'));
});

test('the brief is fetched once on boot from the gated read-only route via headers()', () => {
  const block = briefBlock();
  assert.ok(block.includes('fetch("/api/v1/brief/today", { headers: headers() })'));
  assert.ok(!block.includes('method: "POST"'), 'the brief route is read-only');
  assert.ok(!block.includes('X-Rover-Token'), 'the token travels through headers(), never hardcoded');
  assert.ok(block.includes('resp.ok ? resp.json() : null'));
  assert.ok(block.includes('.catch(function () { /* no card when Rover cannot be reached */ });'));
  const boot = JS.slice(JS.indexOf('window.addEventListener("DOMContentLoaded"'));
  assert.ok(boot.includes('loadBrief();'), 'fetched on boot');
  assert.ok(boot.includes('$("#briefDismiss").addEventListener("click", dismissBrief)') ||
    boot.includes('briefDismiss.addEventListener("click", dismissBrief)'));
  assert.ok(JS.includes('renderBrief: renderBrief') && JS.includes('dismissBrief: dismissBrief'));
  // No fetch of the brief anywhere else (no timer, no per-turn refresh).
  assert.equal(JS.split('/api/v1/brief/today').length - 1, 1);
});

test('the renderer writes plain text only and caps what it shows', () => {
  const block = briefBlock();
  assert.ok(block.includes('function renderBrief(body)'));
  assert.ok(block.includes('body.kind === "none"'));
  assert.ok(block.includes('!Array.isArray(body.lines)'));
  assert.ok(block.includes('body.lines.slice(0, 5)'));
  assert.ok(block.includes('title.textContent = String(body.title'));
  assert.ok(block.includes('item.textContent = line;'));
  assert.ok(block.includes('list.appendChild(item)'));
  assert.ok(!block.includes('innerHTML'), 'server text is never parsed as markup');
  assert.ok(!block.includes('insertAdjacentHTML'));
  assert.ok(!block.includes('esc('), 'no HTML string is built, so nothing needs escaping');
  assert.ok(block.includes('document.createElement("li")'));
  assert.ok(block.includes('card.hidden = false'));
  assert.ok(block.includes('card.setAttribute("data-kind", String(body.kind))'));
  assert.ok(block.includes('card.setAttribute("data-date", day)'));
});

test('dismissal is remembered per local date in localStorage and also works with Esc', () => {
  const block = briefBlock();
  assert.ok(block.includes('var BRIEF_DISMISS_PREFIX = "rover.brief.dismissed.";'));
  assert.ok(block.includes('localStorage.getItem(BRIEF_DISMISS_PREFIX + localDate)'));
  assert.ok(block.includes('localStorage.setItem(BRIEF_DISMISS_PREFIX + day, "1")'));
  assert.ok(block.includes('function dismissBrief()'));
  assert.ok(block.includes('card.hidden = true'));
  assert.ok(block.includes('if (!/^\\d{4}-\\d{2}-\\d{2}$/.test(day) || briefDismissed(day)) return;'));
  assert.ok(block.includes('function briefDismissed(localDate)'));
  const keys = JS.slice(JS.indexOf('window.addEventListener("keydown"'), JS.indexOf('window.RoverRoom = {'));
  assert.ok(keys.includes('if (briefCard && !briefCard.hidden) { e.preventDefault(); dismissBrief(); return; }'));
  assert.ok(keys.indexOf('$("#systems").open') < keys.indexOf('briefCard && !briefCard.hidden'),
    'the Diagnostics sheet and the palette handle Esc before the brief');
});

test('the brief card is plain: no pill badge, no uppercase micro-label, no modal', () => {
  for (const sel of ['.brief {', '.brief[hidden] { display: none; }', '.brief-title {', '.brief-dismiss {', '.brief-lines li {']) {
    assert.ok(CSS.includes(sel), sel);
  }
  assert.ok(!/\.brief[^{]*\{[^}]*text-transform\s*:\s*uppercase/.test(CSS));
  assert.ok(!/\.brief[^{]*\{[^}]*border-radius\s*:\s*999/.test(CSS));
  const block = briefBlock();
  assert.ok(!block.includes('showModal'));
  assert.ok(!block.includes('role="dialog"'));
  assert.ok(!block.includes('toast(') && !block.includes('window.toast'), 'no toast on fetch success or failure');
});

test('the server side is gated, read-only and follows the five windows', () => {
  assert.ok(GATEWAY.includes('from gateway.routes_brief import router as _brief_router'));
  assert.ok(GATEWAY.includes('app.include_router(_brief_router, dependencies=_gate_control)'));
  assert.ok(ROUTE.includes('router = APIRouter(prefix="/api/v1"'));
  assert.ok(ROUTE.includes('@router.get("/brief/today")'));
  for (const verb of ['.post(', '.put(', '.delete(', '.patch(']) {
    assert.ok(!ROUTE.includes(verb), `routes_brief stays read-only (${verb})`);
  }
  assert.ok(BRIEF.includes('MORNING_START, MORNING_END = 5, 11'));
  assert.ok(BRIEF.includes('EVENING_START, EVENING_END = 17, 22'));
  assert.ok(BRIEF.includes('QUIET_START, QUIET_END = 22, 5'));
  assert.ok(BRIEF.includes('"Morning brief"') && BRIEF.includes('"Evening digest"'));
  assert.ok(ROUTE.includes('brief.build_brief(now=_clock_from(at), awareness=True)'));
});
