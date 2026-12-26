/* Live call: hands-free voice conversation in the Room.
 *
 * The call button turns the room into a call: the microphone opens, what was
 * said goes in as an ordinary turn, the spoken answer plays, and the
 * microphone opens again once the voice stops. Pressing the button again ends
 * it. Everything here runs without a microphone or a speaker: the markup and
 * source are checked for the contract, and the real liveCall block is run in a
 * Node vm against stubs for the microphone, the player and the voice facts.
 *
 * Run: node --test "tests/js/*.test.js"
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const STATIC = path.join(__dirname, '..', '..', 'gateway', 'static');
const HTML = fs.readFileSync(path.join(STATIC, 'companion.html'), 'utf8');
const CSS = fs.readFileSync(path.join(STATIC, 'companion.css'), 'utf8');
const JS = fs.readFileSync(path.join(STATIC, 'companion.js'), 'utf8');

function callBlock() {
  const start = JS.indexOf('/* the call button');
  const end = JS.indexOf('function toPcm16(', start);
  assert.ok(start !== -1 && end > start, 'the live-call block is present');
  return JS.slice(start, end);
}

test('the dock carries a live-call button after the microphone, disabled before any click', () => {
  const mic = HTML.indexOf('id="mic"');
  const call = HTML.indexOf('id="call"');
  const say = HTML.indexOf('id="say"');
  assert.ok(mic !== -1 && call !== -1 && say !== -1);
  assert.ok(mic < call && call < say, 'the call button sits between the microphone and the input');
  const tag = HTML.slice(HTML.lastIndexOf('<button', call), HTML.indexOf('>', call) + 1);
  assert.match(tag, /type="button"/);
  assert.match(tag, /aria-disabled="true"/);
  assert.match(tag, /aria-pressed="false"/);
  assert.match(tag, /aria-label="Start a live call"/);
  assert.equal(HTML.split('<input').length - 1, 1, 'still exactly one input in the room');
});

test('the call button has the round control styling with a visible on state and focus ring', () => {
  for (const piece of ['.call {', '.call svg {', '.call:hover', '.call:focus-visible', '.call[aria-disabled="true"]', '.call[data-state="on"]']) {
    assert.ok(CSS.includes(piece), 'missing CSS rule: ' + piece);
  }
});

test('the call never runs a repeating timer and is wired at boot', () => {
  assert.equal(JS.split('setInterval(').length - 1, 0, 'no setInterval anywhere in the room script');
  const block = callBlock();
  assert.ok(block.includes('var liveCall = {'));
  assert.ok(block.includes('function wireCall()'));
  assert.ok(!block.includes('setInterval('), 'the call is driven by one scheduled check, never a repeating timer');
  assert.ok(JS.includes('wireCall();'), 'boot wires the call button');
  assert.ok(JS.includes('liveCall.refresh();'), 'boot paints the call button from the voice facts');
});

test('the call hooks into turn end, playback end, voice fetch, silence and stop', () => {
  assert.ok(JS.includes('if (player.busy() || speak.pending > 0)'), 'waits for speech still being fetched or played');
  assert.ok(JS.includes('if (!queue.length) { mood(busy ? "busy" : "idle"); liveCall.schedule(300); return; }'),
    'playback ending opens the microphone again');
  assert.ok(JS.includes('if (liveCall.on && !sawApproval) liveCall.schedule(250);'),
    'a finished turn with no approval card re-listens');
  assert.ok(JS.includes('liveCall.schedule(450)'), 'silence or no speech re-listens');
  assert.ok(JS.includes('liveCall.schedule(600)'), 'a lost transcript re-listens');
  assert.ok(JS.includes('if (liveCall.on) liveCall.schedule(300);'), 'pressing stop during a call re-listens');
  assert.ok(JS.includes('if (!sawApproval) speak.flush();'), 'a call with no voice still ends the turn normally');
  assert.ok(JS.includes('liveCall.refresh();'), 'voice status refreshes the call gate');
});

function makeHarness(over) {
  const o = over || {};
  const attrs = {};
  const listeners = {};
  const btn = {
    title: '',
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    addEventListener: (type, fn) => { listeners[type] = fn; },
  };
  const calls = { earStart: 0, earAbort: 0, playerReset: 0, under: [], timers: [], cleared: [] };
  const timers = new Map();
  let nextTimer = 1;
  const sandbox = {
    $: (sel) => (sel === '#call' ? btn : null),
    under: (text, tone) => calls.under.push({ text, tone }),
    busy: !!o.busy,
    voice: o.voice || { stt: { available: true }, tts: { available: true }, reason: '' },
    ear: {
      state: o.earState || 'off',
      supported: () => (o.supported === undefined ? true : o.supported),
      start: () => { calls.earStart += 1; return o.startResult || Promise.resolve(true); },
      abort: () => { calls.earAbort += 1; },
    },
    playerBusy: !!o.playerBusy,
    player: {
      busy: () => !!sandbox.playerBusy,
      reset: () => { calls.playerReset += 1; },
    },
    speak: { pending: o.speakPending || 0 },
    setTimeout: (fn, delay) => { const id = nextTimer++; timers.set(id, { fn, delay }); calls.timers.push(delay); return id; },
    clearTimeout: (id) => { calls.cleared.push(id); timers.delete(id); },
  };
  sandbox.window = sandbox;
  const ctx = vm.createContext(sandbox);
  vm.runInContext(callBlock(), ctx, { filename: 'companion.js' });
  return {
    ctx, btn, attrs, listeners, calls, sandbox,
    fire: () => { assert.ok(listeners.click, 'click listener registered'); listeners.click({ preventDefault() {} }); },
    runTimers: () => {
      const pending = Array.from(timers.entries());
      timers.clear();
      pending.forEach(([, t]) => t.fn());
      return pending.length;
    },
  };
}

const settle = async () => { for (let i = 0; i < 6; i += 1) await new Promise((r) => setTimeout(r, 0)); };

test('the call button stays disabled and says why when there is no speech recognizer', () => {
  const h = makeHarness({ voice: { stt: { available: false }, tts: { available: true }, reason: 'whisper is not installed' } });
  h.ctx.liveCall.refresh();
  assert.equal(h.attrs['aria-disabled'], 'true');
  assert.match(h.btn.title, /whisper is not installed/);
  h.ctx.liveCall.toggle();
  assert.equal(h.ctx.liveCall.on, false);
  assert.equal(h.calls.earStart, 0);
  assert.match(h.calls.under[h.calls.under.length - 1].text, /live call needs whisper is not installed/);
});

test('a click turns the call on, opens the microphone and flips the button state', async () => {
  const h = makeHarness();
  h.ctx.wireCall();
  h.ctx.liveCall.refresh();
  assert.equal(h.attrs['aria-disabled'], 'false');
  h.fire();
  await settle();
  assert.equal(h.ctx.liveCall.on, true);
  assert.equal(h.attrs['aria-pressed'], 'true');
  assert.equal(h.attrs['data-state'], 'on');
  assert.equal(h.attrs['aria-label'], 'End the live call');
  assert.equal(h.calls.earStart, 1);
});

test('after the answer is spoken the microphone opens again, one scheduled check at a time', async () => {
  const h = makeHarness();
  h.ctx.liveCall.refresh();
  h.ctx.liveCall.toggle();
  await settle();
  assert.equal(h.calls.earStart, 1);

  // While an answer is still being fetched or played the call waits and checks
  // again instead of opening the microphone over the voice.
  h.sandbox.speak.pending = 1;
  h.ctx.liveCall.schedule(250);
  assert.equal(h.calls.timers[h.calls.timers.length - 1], 250);
  h.runTimers();
  assert.equal(h.calls.earStart, 1, 'must not listen while speech is pending');
  assert.equal(h.sandbox.speak.pending > 0, true);

  h.sandbox.speak.pending = 0;
  h.runTimers();
  assert.equal(h.calls.earStart, 2, 'listens once the voice is done');

  // With the call off, a schedule does nothing at all.
  h.ctx.liveCall.stop(true);
  h.ctx.liveCall.schedule(250);
  assert.equal(h.runTimers(), 0);
});

test('pressing the call button again ends the call and aborts a listening microphone', async () => {
  const h = makeHarness();
  h.ctx.liveCall.refresh();
  h.ctx.liveCall.toggle();
  await settle();
  h.sandbox.ear.state = 'listening';
  h.sandbox.playerBusy = true;
  h.ctx.liveCall.toggle();
  assert.equal(h.ctx.liveCall.on, false);
  assert.equal(h.attrs['aria-pressed'], 'false');
  assert.equal(h.attrs['data-state'], 'off');
  assert.equal(h.calls.earAbort, 1);
  assert.equal(h.calls.playerReset, 1, 'ending a call stops a voice that is mid-answer');
  const last = h.calls.under[h.calls.under.length - 1];
  assert.equal(last.text, 'live call ended');
  assert.equal(last.tone, 'quiet');
});

test('a microphone that refuses to open ends the call and leaves the reason on the footer', async () => {
  const refused = { startResult: Promise.reject(new Error('NotAllowed')) };
  const h = makeHarness(refused);
  h.ctx.liveCall.refresh();
  h.ctx.liveCall.toggle();
  try { await h.ctx.liveCall.listen(); } catch (e) {}
  await settle();
  assert.equal(h.ctx.liveCall.on, false);
  assert.equal(h.attrs['aria-pressed'], 'false');
  const last = h.calls.under[h.calls.under.length - 1];
  assert.match(last.text, /live call ended/);
  // The button itself stays available: the person can allow the microphone and retry.
  assert.equal(h.attrs['aria-disabled'], 'false');
});

test('the call does not open while a typed turn is busy', () => {
  const h = makeHarness({ busy: true });
  h.ctx.liveCall.refresh();
  h.ctx.liveCall.toggle();
  assert.equal(h.ctx.liveCall.on, false);
  assert.equal(h.calls.earStart, 0);
});

test('a browser without microphone support keeps the call disabled', () => {
  const h = makeHarness({ supported: false });
  h.ctx.liveCall.refresh();
  assert.equal(h.attrs['aria-disabled'], 'true');
  h.ctx.liveCall.toggle();
  assert.equal(h.ctx.liveCall.on, false);
});


test('consecutive empty transcripts end the call instead of reopening the microphone forever', () => {
  const h = makeHarness({});
  h.ctx.liveCall.refresh();
  h.ctx.liveCall.toggle();
  assert.equal(h.ctx.liveCall.on, true);
  for (let i = 0; i < 4; i += 1) {
    assert.equal(h.ctx.liveCall.markEmpty(), false);
  }
  assert.equal(h.ctx.liveCall.on, true);
  assert.equal(h.ctx.liveCall.markEmpty(), true, 'the fifth empty turn ends the call');
  assert.equal(h.ctx.liveCall.on, false);
  assert.equal(h.attrs['aria-pressed'], 'false');
  const last = h.calls.under[h.calls.under.length - 1];
  assert.match(last.text, /live call ended/);
  assert.equal(last.tone, 'quiet');
});

test('a real transcript resets the empty counter and starts the echo window', () => {
  const h = makeHarness({});
  h.ctx.liveCall.refresh();
  h.ctx.liveCall.toggle();
  h.ctx.liveCall.markEmpty();
  h.ctx.liveCall.markEmpty();
  h.ctx.liveCall.markHeard();
  assert.equal(h.ctx.liveCall.emptyStreak, 0);
  assert.ok(h.ctx.liveCall.spokeAt > 0, 'playback end marks when Rover last spoke');
  for (let i = 0; i < 4; i += 1) {
    assert.equal(h.ctx.liveCall.markEmpty(), false, 'the streak starts over after a real turn');
  }
});
