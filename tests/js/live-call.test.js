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
  assert.ok(JS.includes('liveCall.miss(450)'), 'silence or no speech re-listens (or keeps listening during an answer)');
  assert.ok(JS.includes('liveCall.miss(600)'), 'a lost transcript re-listens');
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
      start: (opts) => { calls.earStart += 1; sandbox.ear.lastOpts = opts; return o.startResult || Promise.resolve(true); },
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

test('with barge-in on the microphone reopens while the answer is busy or playing', async () => {
  const h = makeHarness({ voice: { stt: { available: true }, tts: { available: true }, reason: '', bargeIn: true } });
  h.ctx.liveCall.refresh();
  h.ctx.liveCall.toggle();
  await settle();
  assert.equal(h.calls.earStart, 1);

  // A running turn (thinking) and a voice still being fetched no longer block
  // the passive listener when barge-in is enabled.
  h.sandbox.busy = true;
  h.sandbox.speak.pending = 1;
  h.ctx.liveCall.schedule(250);
  h.runTimers();
  assert.equal(h.calls.earStart, 2, 'listens over the running turn/voice');
  assert.equal(h.sandbox.ear.lastOpts && h.sandbox.ear.lastOpts.passive, true, 'the call reopens the mic passively');
});

test('barge-in off keeps the half-duplex wait for speech and turn to finish', async () => {
  const h = makeHarness({ voice: { stt: { available: true }, tts: { available: true }, reason: '', bargeIn: false }, busy: true });
  h.ctx.liveCall.refresh();
  h.ctx.liveCall.on = true;
  h.ctx.liveCall.schedule(250);
  h.runTimers();
  assert.equal(h.calls.earStart, 0, 'no listening while busy');
  h.sandbox.busy = false;
  h.sandbox.speak.pending = 1;
  h.runTimers();
  assert.equal(h.calls.earStart, 0, 'no listening while speech is pending');
  h.sandbox.speak.pending = 0;
  h.runTimers();
  assert.equal(h.calls.earStart, 1, 'listens once idle');
});

test('an empty listen during an answer keeps listening without counting toward ending the call', async () => {
  const h = makeHarness({ voice: { stt: { available: true }, tts: { available: true }, reason: '', bargeIn: true } });
  h.ctx.liveCall.refresh();
  h.ctx.liveCall.on = true;
  h.sandbox.busy = true;
  for (let i = 0; i < 7; i += 1) {
    h.ctx.liveCall.miss(450);
    assert.equal(h.ctx.liveCall.emptyStreak, 0);
    h.runTimers();
  }
  assert.equal(h.ctx.liveCall.on, true, 'a long answer never ends the call');
  h.sandbox.busy = false;
  for (let i = 0; i < 5; i += 1) {
    h.ctx.liveCall.miss(450);
    h.runTimers();
  }
  assert.equal(h.ctx.liveCall.on, false, 'five empty listens when idle still end the call');
});

test('source: barge-in cuts the voice, stays passive when reopening and reads the server flag', () => {
  assert.ok(JS.includes('voice.bargeIn = !!(body && body.barge_in);'), 'reads barge_in from /voice/live/status');
  assert.ok(JS.includes('if (!passive) interruptVoice();'), 'only a person pressing the mic cuts speech');
  assert.ok(JS.includes('ear.start({ passive: true })'), 'the call reopens the mic passively');
  assert.ok(JS.includes('if (!voice.bargeIn && (busy || player.busy() || speak.pending > 0)) return;'),
    'half-duplex fallback when barge-in is off');
  assert.ok(JS.includes('else if (player.busy() || speak.pending > 0) interruptVoice();'),
    'interrupting a spoken answer (turn already ended) cuts playback');
  assert.ok(JS.includes('if (busy) stop();'), 'interrupting a running turn cancels it');
  assert.ok(JS.includes('fetch("/voice/speak/stop"'), 'tells the gateway its output is stale');
});

test('the echo gate ignores Rover\'s own voice and needs a sustained louder barge', () => {
  const start = JS.indexOf('frame: function (samples) {');
  assert.ok(start !== -1, 'ear.frame is present');
  let depth = 0;
  let end = -1;
  for (let i = JS.indexOf('{', start); i < JS.length; i += 1) {
    if (JS[i] === '{') depth += 1;
    else if (JS[i] === '}') { depth -= 1; if (depth === 0) { end = i + 1; break; } }
  }
  assert.ok(end > start);
  const src = JS.slice(start, end);
  const num = (name) => Number(new RegExp('var ' + name + ' = ([0-9.]+);').exec(JS)[1]);
  const sandbox = {
    clock: 1000,
    Date: { now: () => sandbox.clock },
    ECHO_LEVEL: num('ECHO_LEVEL'),
    ECHO_TAIL_MS: num('ECHO_TAIL_MS'),
    BARGE_CONFIRM_MS: num('BARGE_CONFIRM_MS'),
    liveCall: { on: true, spokeAt: 0 },
    player: { busy: () => sandbox.guarding },
    guarding: false,
    toPcm16: () => new Uint8Array(0),
    barLevel: () => {},
    calls: { send: 0, finish: 0 },
  };
  sandbox.window = sandbox;
  const ctx = vm.createContext(sandbox);
  const frame = vm.runInContext('({' + src + '})', ctx).frame;
  const ear = {
    speechHeardAt: 0, lastVoiceAt: 0, bargeAt: 0, startedAt: 1000,
    totalSamples: 0, sentSamples: 0, voicedSamples: 0, pending: [],
    pendingSamples: 0, inFlight: false, rate: 16000,
    send: () => {}, finish: () => { sandbox.calls.finish += 1; },
  };
  const loud = new Float32Array(2048).fill(0.08);
  const medium = new Float32Array(2048).fill(0.025);

  // Not guarding: one normal-level frame is speech (0.025 > 0.012).
  frame.call(ear, medium);
  assert.ok(ear.speechHeardAt > 0, 'normal speech is heard immediately');
  ear.speechHeardAt = 0; ear.lastVoiceAt = 0;

  // Guarding (Rover audible): the same/typical echo level is ignored.
  sandbox.guarding = true;
  for (let i = 0; i < 20; i += 1) { sandbox.clock += 40; frame.call(ear, medium); }
  assert.equal(ear.speechHeardAt, 0, 'echo below the barge level never counts');
  assert.equal(ear.lastVoiceAt, 0);

  // A real barge: loud, but only after the sustained confirmation window.
  sandbox.clock += 40; frame.call(ear, loud);
  assert.equal(ear.speechHeardAt, 0, 'one loud frame is not a barge yet');
  sandbox.clock += 100; frame.call(ear, loud);
  assert.equal(ear.speechHeardAt, 0, 'still inside the confirmation window');
  sandbox.clock += 400; frame.call(ear, loud);
  assert.ok(ear.speechHeardAt > 0, 'sustained louder speech becomes a barge');
  assert.equal(ear.lastVoiceAt, sandbox.clock);

  // A short blip followed by quiet resets the confirmation.
  ear.speechHeardAt = 0; ear.lastVoiceAt = 0; ear.bargeAt = 0;
  frame.call(ear, loud);
  sandbox.clock += 40; frame.call(ear, medium);
  sandbox.clock += 400; frame.call(ear, loud);
  assert.equal(ear.speechHeardAt, 0, 'a short loud blip must not confirm');
});
