'use strict';
/**
 * Room live rail + the shared Rover browser page (/browse, /browse?embed=1)
 * -- source contracts only; behaviour is covered by the Python route tests and
 * the headless browser probe.
 *
 * Before: the Room showed one orb and a dock; nothing said what Rover was
 * doing, what waited for you, or what page its browser had open.
 * After: a rail beside the stage (NOW / WAITING FOR YOU / GOALS / ACTIVITY /
 * BROWSER) fed by room-live.js from /dashboard/events + read-only refreshes,
 * and one browser page the person and the agent share.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const STATIC = path.join(__dirname, '..', '..', 'gateway', 'static');
const HTML = fs.readFileSync(path.join(STATIC, 'companion.html'), 'utf8');
const ROOM_JS = fs.readFileSync(path.join(STATIC, 'companion.js'), 'utf8');
const LIVE_JS = fs.readFileSync(path.join(STATIC, 'room-live.js'), 'utf8');
const BROWSE_HTML = fs.readFileSync(path.join(STATIC, 'browse.html'), 'utf8');
const BROWSE_JS = fs.readFileSync(path.join(STATIC, 'browse.js'), 'utf8');
const BROWSE_CSS = fs.readFileSync(path.join(STATIC, 'browse.css'), 'utf8');
const CSS = fs.readFileSync(path.join(STATIC, 'rover.css'), 'utf8');
const GATEWAY = fs.readFileSync(path.join(STATIC, '..', 'gateway.py'), 'utf8');
const ROUTES_BROWSER = fs.readFileSync(path.join(STATIC, '..', 'routes_browser.py'), 'utf8');

const count = (haystack, needle) => haystack.split(needle).length - 1;

test('the rail sits after the dock and carries the five cards + three links', () => {
  const railAt = HTML.indexOf('<aside class="live-rail" id="liveRail"');
  const railEnd = HTML.indexOf('</aside>', railAt);
  assert.ok(railAt > 0 && railEnd > railAt, 'the rail exists');
  const dockEnd = HTML.indexOf('</footer>');
  const dialogAt = HTML.indexOf('<dialog', dockEnd);
  assert.ok(dockEnd > 0 && railAt > dockEnd && railAt < dialogAt, 'rail is after the dock and before the diagnostics dialog');
  const rail = HTML.slice(railAt, railEnd);
  for (const id of ['liveState', 'liveDoing', 'liveFacts', 'liveWait', 'liveWaitCount', 'liveWaitList',
    'liveGoalCount', 'liveGoalList', 'liveGoalEmpty', 'liveLink', 'liveFeed', 'liveFeedEmpty',
    'liveBrowserState', 'liveBrowserLine', 'liveBrowseFrame']) {
    assert.ok(rail.includes('id="' + id + '"'), 'rail has #' + id);
  }
  assert.ok(/id="liveWait"[^>]*hidden/.test(rail), 'WAITING FOR YOU starts hidden (nothing waits)');
  assert.ok(/<iframe id="liveBrowseFrame" src="\/browse\?embed=1"[^>]*tabindex="-1"/.test(rail), 'the embedded browser is a view, not a tab stop');
  assert.ok(/<a id="openBrowserLink" href="\/browse">/.test(rail), 'browser link');
  assert.ok(/<a id="liveApprovalsLink" href="\/control\?tab=approvals">/.test(rail), 'approvals link');
  assert.ok(/<a id="liveGoalsLink" href="\/control\?tab=missions">/.test(rail), 'missions link');
  assert.ok(HTML.indexOf('/static/companion.js') < HTML.indexOf('/static/room-live.js'), 'room-live.js loads after companion.js');
  assert.ok(HTML.includes('class="sheet-diagnostics"'), 'the diagnostics sheet is still in the room');
  assert.ok(count(HTML, '<textarea') === 0 && count(HTML, '<input') === 1, 'still one input and no textarea');
});

test('rail CSS stays out of the control-room tab rail selectors', () => {
  const start = CSS.indexOf('/* ============ the room: live rail');
  const end = CSS.indexOf('/* ============ responsive ============ */');
  assert.ok(start > 0 && end > start, 'rail block sits before the responsive section');
  const block = CSS.slice(start, end);
  assert.ok(!block.includes('.tabrail'), 'no tab rail selectors in the rail block');
  assert.ok(!/\btable\b/.test(block), 'no table selectors in the rail block');
  assert.ok(block.includes('.live-rail {'), 'base rule');
  assert.ok(block.includes('@media (min-width: 1081px) {'), 'desktop placement is its own column');
  assert.ok(block.includes('body.room > .survey') && block.includes('body.room > .dock'), 'every grid cell is explicit, survey included');
  assert.ok(block.includes('grid-column: 2;') && block.includes('position: sticky;'), 'rail pinned beside the stage');
  assert.ok(block.includes('.live-card[hidden] { display: none; }'), 'hidden cards stay hidden');
  assert.ok(block.includes('.live-links a:focus-visible'), 'rail links show a focus ring');
  const mq1080 = CSS.indexOf('@media (max-width: 1080px) {');
  const mq760 = CSS.indexOf('@media (max-width: 760px) {', mq1080);
  assert.ok(CSS.slice(mq1080, mq760).includes('scroll-snap-type: x proximity;'), 'the 1080 block is still the tab rail block');
  assert.ok(CSS.slice(mq760).includes('.live-rail { border-left: 0; border-top: 1px solid var(--line);'), 'phone: rail stacks under the dock');
});

test('room-live.js: no interval, one guarded reconnect timer, token as a header only', () => {
  assert.equal(count(LIVE_JS, 'setInterval('), 0, 'no polling interval');
  assert.equal(count(LIVE_JS, 'setTimeout('), 1, 'only the reconnect delay');
  assert.ok(LIVE_JS.includes('}, 2500);'), 'reconnect delay is 2.5 s');
  assert.equal(count(LIVE_JS, 'rover_gateway_token'), 1);
  assert.ok(LIVE_JS.includes('h["X-Rover-Token"] = token'), 'token goes in the header');
  assert.ok(LIVE_JS.includes('"/dashboard/events"'), 'uses the dashboard event socket');
  assert.ok(LIVE_JS.includes('?token=" + encodeURIComponent(token)'), 'WS carries the token in the query (only transport that can)');
  for (const url of ['"/jobs"', '"/permissions/pending"', '"/missions/summary?limit=4"', '"/computer/status"', '"/browser/status"', '"/events/recent?limit=40"']) {
    assert.ok(LIVE_JS.includes(url), 'refreshes ' + url);
  }
  assert.equal(count(LIVE_JS, 'innerHTML'), 0, 'rail text is set with textContent only');
  assert.ok(LIVE_JS.includes('window.RoverLive = { note: note, refresh: refresh }'), 'companion.js can reach it');
});

test('room-live.js reads the bus honestly: pending only, newest state wins, feed capped', () => {
  assert.ok(LIVE_JS.includes('p.status === "pending" && !p.expired'), 'expired approvals never count as waiting');
  assert.ok(LIVE_JS.includes('var MAX_FEED = 30;'), 'feed cap');
  assert.ok(LIVE_JS.includes('msg.events.slice().reverse().forEach(addEvent)'), 'snapshot replayed oldest first');
  assert.ok(LIVE_JS.includes('if (data.seen[id]) return;'), 'events deduplicated by id');
  assert.ok(LIVE_JS.includes('if (type.indexOf("browser_") === 0) handleBrowserEvent(ev);'), 'browser events update the browser card');
  assert.ok(LIVE_JS.includes('if (t === "browser_frame" || t === "browser_state") return null;'), 'raw frame ticks do not spam the feed');
  assert.ok(LIVE_JS.includes('e.origin !== location.origin'), 'iframe height messages are same-origin only');
  assert.ok(LIVE_JS.includes('"rover-browse-height"'), 'listens for the embedded height');
});

test('browse.js: one page, shared session, header token, no tokens in URLs, no timers', () => {
  assert.equal(count(BROWSE_JS, 'setInterval('), 0, 'no polling interval');
  assert.equal(count(BROWSE_JS, 'setTimeout('), 1, 'only the reconnect delay');
  assert.ok(BROWSE_JS.includes('h["X-Rover-Token"] = token'), 'token goes in the header');
  assert.equal(count(BROWSE_JS, 'innerHTML'), 0, 'page text is set with textContent only');
  for (const url of ['"/browser/status"', '"/browser/frame"', '"/browser/open"', '"/browser/action"', '"/browser/close"']) {
    assert.ok(BROWSE_JS.includes(url), 'calls ' + url);
  }
  assert.ok(BROWSE_JS.includes('"X-Browser-Seq"'), 'skips re-fetching an unchanged frame');
  assert.ok(BROWSE_JS.includes('URL.createObjectURL(got.blob)') && BROWSE_JS.includes('URL.revokeObjectURL(old)'), 'frame arrives as a blob and old ones are freed');
  assert.ok(!/els\.frame\.src\s*=\s*["']\/browser\/frame/.test(BROWSE_JS), 'the frame image never carries the URL itself');
  for (const action of ['action: "back"', 'action: "forward"', 'action: "reload"', 'action: "click"', 'action: "type"', 'action: "scroll"', 'action: "text"']) {
    assert.ok(BROWSE_JS.includes(action), 'sends ' + action);
  }
  assert.ok(/Math\.min\(1, Math\.max\(0, \(e\.clientX - rect\.left\) \/ rect\.width\)\)/.test(BROWSE_JS), 'clicks are normalized to 0..1');
  assert.ok(BROWSE_JS.includes('"embed") === "1"') && BROWSE_JS.includes('setAttribute("data-embed", "1")'), 'embed mode');
  assert.ok(BROWSE_JS.includes('postMessage({ type: "rover-browse-height"'), 'reports its height to the Room');
  assert.ok(BROWSE_JS.includes('"/dashboard/events"'), 'updates arrive on the dashboard socket');
  assert.ok(BROWSE_CSS.includes('body[data-embed="1"] .bx-tools') && BROWSE_CSS.includes('display: none;'), 'embed hides the tools');
  assert.ok(BROWSE_HTML.includes('id="bxUrl"') && BROWSE_HTML.includes('id="bxFrame"'), 'address bar + frame');
  assert.ok(BROWSE_HTML.includes('/static/browse.js') && BROWSE_HTML.includes('/static/browse.css'), 'page loads its own assets');
});

test('gateway serves /browse and the three new assets, and gates the browser routes', () => {
  assert.ok(GATEWAY.includes('from gateway.routes_browser import router as _browser_router'));
  assert.ok(/app\.include_router\(_browser_router, dependencies=_gate_control\)/.test(GATEWAY), 'browser API sits behind the same auth gate');
  for (const asset of ['/static/room-live.js', '/static/browse.js', '/static/browse.css']) {
    assert.ok(GATEWAY.includes('"' + asset + '"'), 'serves ' + asset);
  }
  assert.ok(GATEWAY.includes('get("/browse"'), 'the /browse page route exists');
  for (const route of ['@router.get("/status")', '@router.get("/frame")', '@router.post("/open")', '@router.post("/action")', '@router.post("/close")']) {
    assert.ok(ROUTES_BROWSER.includes(route), 'browser router has ' + route);
  }
});

test('companion.js tells the rail what a turn is doing and offers a revocable Always allow', () => {
  assert.ok(ROOM_JS.includes('window.RoverLive && typeof window.RoverLive.note === "function"'), 'live() is guarded');
  for (const kind of ['live("turn_start"', 'live("turn_end"', 'live("tool"', 'live("plan"', 'live("step"', 'live("approval"', 'live("answer"']) {
    assert.ok(ROOM_JS.includes(kind), 'notes ' + kind);
  }
  assert.ok(ROOM_JS.includes('yes.textContent = "Approve";') && ROOM_JS.includes('no.textContent = "Deny";'), 'once and deny stay');
  assert.ok(ROOM_JS.includes('always.textContent = "Always allow";'), 'the owner relief valve is on the card');
  assert.ok(ROOM_JS.includes('payload.grant_mode = "always";'), 'always sends the grant mode');
  assert.ok(ROOM_JS.includes('ttl_minutes: decision === "approve" ? 30 : null') && ROOM_JS.includes('max_uses: decision === "approve" ? 1 : null'), 'plain approve stays bounded');
  assert.ok(ROOM_JS.includes('until you revoke it in the Control room'), 'the card says how to take it back');
  assert.equal(count(ROOM_JS, 'setInterval('), 0, 'no interval added to the room');
});

test('room-live.js names job, PC task and emergency stop events in the rail', () => {
  assert.ok(LIVE_JS.includes('if (t.indexOf("job.") === 0) {'), 'job lifecycle has a branch');
  assert.ok(LIVE_JS.includes('if (t.indexOf("task_") === 0) {'), 'computer task lifecycle has a branch');
  assert.ok(LIVE_JS.includes('t === "emergency_stop_released"'), 'emergency stop has a branch');
  assert.ok(LIVE_JS.includes('{ label: "PC", text:'), 'task rows are labelled PC, not clipped raw types');
});

test('the NOW rail and the Room thread show when Rover is watching the PC', () => {
  assert.ok(LIVE_JS.includes('var mon = comp.monitor && comp.monitor.active ? comp.monitor : null;'), 'paintNow reads the monitor');
  assert.ok(LIVE_JS.includes('"watching your PC"'), 'paintNow names the watching state');
  assert.ok(LIVE_JS.includes('monitor: !!mon'), 'the thread listener receives the monitor flag');
  assert.ok(ROOM_JS.includes('else if (monitor && info.line) text = name + " is " + String(info.line);'), 'the thread says Rover is watching');
  assert.ok(ROOM_JS.includes('monitor && quiet ? "watching"'), 'the thread line carries the watching state');
  assert.ok(CSS.includes('.thread-now[data-state="watching"]'), 'the watching thread line is styled');
});

test('the NOW line names the task and hears durable presence live, never a raw job kind', () => {
  assert.ok(LIVE_JS.includes('"/presence"'), 'refreshes durable presence');
  assert.ok(LIVE_JS.includes('if (t === "presence.changed") return null;'), 'presence changes do not spam the feed');
  assert.ok(LIVE_JS.includes('if (type === "presence.changed" && ev.data && typeof ev.data === "object")'), 'a presence event paints the rail at once');
  assert.ok(!LIVE_JS.includes('line = "working on " + String(running.kind'), 'the raw job kind is never the NOW line');
  assert.ok(LIVE_JS.includes('"your request"'), 'runtime.turn is named in plain words');
  assert.ok(LIVE_JS.includes('var job = running || jobs[0] || null;'), 'the running job, else the first active one');
  assert.ok(LIVE_JS.includes('var goalText = clip((turn.active && turn.goal) || (running && jobText(running)) || (pres && pres.goal) || "", 64);'), 'goal order: this tab, the job payload, durable presence');
  assert.ok(LIVE_JS.includes('list.push("Step: " + step)'), 'the current step is a fact');
  assert.ok(ROOM_JS.includes('else if (info.busy && info.line) text = name + " is " + String(info.line);'), 'the thread shows presence-only work too');
});
