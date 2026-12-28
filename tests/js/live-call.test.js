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

function earBlock() {
  const start = JS.indexOf('var ear = {');
  const end = JS.indexOf('/* the call button', start);
  assert.ok(start !== -1 && end > start, 'the microphone block is present');
  return JS.slice(start, end);
}

function speakBlock() {
  const start = JS.indexOf('var speak = {');
  const end = JS.indexOf('/* the microphone', start);
  assert.ok(start !== -1 && end > start, 'the speech block is present');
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
  const calls = { earStart: 0, earAbort: 0, playerReset: 0, interrupts: 0, muted: 0, under: [], timers: [], cleared: [] };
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
    interruptVoice: () => { calls.interrupts += 1; calls.playerReset += 1; },
    speak: {
      pending: o.speakPending || 0,
      muted: false,
      mute: () => { sandbox.speak.muted = true; calls.muted += 1; },
    },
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

function makeEarHarness(over) {
  const o = over || {};
  const sayInput = { value: o.sayValue || '' };
  const calls = { under: [], micStates: [], moods: [], cancellations: [], chunks: [], stops: [], liveMiss: [], schedule: [], say: [] };
  const network = [];
  const fetch = (url, init) => {
    if (url === '/voice/live/cancel') {
      calls.cancellations.push(JSON.parse(init.body || '{}').id || '');
      return Promise.resolve({ json: () => Promise.resolve({ success: true }) });
    }
    if (url === '/voice/live/chunk') calls.chunks.push({ init });
    if (url === '/voice/live/stop') calls.stops.push({ init });
    return new Promise((resolve, reject) => { network.push({ url, init, resolve, reject }); });
  };
  const sandbox = {
    $: (sel) => (sel === '#say' ? sayInput : null),
    under: (text, tone) => calls.under.push({ text, tone }),
    micState: (state) => calls.micStates.push(state),
    mood: (next) => calls.moods.push(next),
    busy: false,
    voice: o.voice || { stt: { available: true }, tts: { available: true } },
    liveCall: {
      on: o.liveOn !== false,
      miss: (delay) => calls.liveMiss.push(delay),
      markHeard: () => {},
      schedule: (delay) => calls.schedule.push(delay),
      spokeAt: 0,
    },
    player: { busy: () => !!o.playerBusy, reset: () => {} },
    speak: { pending: o.speakPending || 0 },
    fetch,
    headers: (h) => h || {},
    sessionId: 'sess-1',
    concatBytes: (list) => {
      const size = list.reduce((n, part) => n + part.length, 0);
      const out = new Uint8Array(size);
      let at = 0;
      list.forEach((part) => { out.set(part, at); at += part.length; });
      return out;
    },
    toPcm16: () => new Uint8Array(0),
    barLevel: () => {},
    interruptVoice: () => {},
    stop: () => {},
    say: (text) => calls.say.push(text),
    navigator: { language: 'en-US', mediaDevices: o.mediaDevices || {} },
    AudioContext: o.audioContext ? function FakeCtx() {} : undefined,
    window: {},
    Date,
    Promise,
    Uint8Array,
    setTimeout,
    clearTimeout,
  };
  sandbox.window = sandbox;
  const ctx = vm.createContext(sandbox);
  vm.runInContext(earBlock(), ctx, { filename: 'companion.js' });
  if (o.withCall) vm.runInContext(callBlock(), ctx, { filename: 'companion.js' });
  return {
    ctx, ear: ctx.ear, sayInput, calls, network, liveCall: ctx.liveCall,
    reply: (index, body) => {
      const req = network[index];
      assert.ok(req, 'expected network request ' + index + ' to exist');
      req.resolve({ json: () => Promise.resolve(body) });
    },
    fail: (index, err) => {
      const req = network[index];
      assert.ok(req, 'expected network request ' + index + ' to exist');
      req.reject(err || new Error('offline'));
    },
  };
}

function makeSpeakHarness(over) {
  const o = over || {};
  const asked = [];
  const failures = [];
  const notes = [];
  const replyEl = { textContent: '' };
  const sandbox = {
    plain: (text) => String(text || '').replace(/<think>[\s\S]*?<\/think>/gi, '').trim(),
    $: (sel) => (sel === '#thread .exchange:last-child .reply' ? replyEl : null),
    voice: { tts: { available: true } },
    player: { generation: 0, push: () => {}, busy: () => false },
    liveCall: { fail: (why) => { failures.push(why); }, schedule: () => {} },
    under: (text, tone) => { notes.push({ text, tone }); },
    headers: (h) => h || {},
    sessionId: 'sess-1',
    fetch: o.fetch || ((url, init) => {
      asked.push(JSON.parse(init.body).text);
      return Promise.resolve({ json: () => Promise.resolve({ success: true, clips: [] }) });
    }),
  };
  sandbox.window = sandbox;
  const ctx = vm.createContext(sandbox);
  vm.runInContext(speakBlock(), ctx, { filename: 'companion.js' });
  return { ctx, speak: ctx.speak, asked, failures, notes, replyEl };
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

test('the call does not open while a typed turn is busy and says to end the turn first', () => {
  const h = makeHarness({ busy: true });
  h.ctx.liveCall.refresh();
  h.ctx.liveCall.toggle();
  assert.equal(h.ctx.liveCall.on, false);
  assert.equal(h.calls.earStart, 0);
  const last = h.calls.under[h.calls.under.length - 1];
  assert.match(last.text, /can't start during a turn/);
  assert.match(last.text, /Stop or Esc/);
  assert.ok(!/starts when this answer finishes/.test(last.text), 'never promises a call that will not start on its own');
  assert.equal(h.calls.timers.length, 0, 'no timer was armed while the call is off');
});

test('a microphone that fails after the server opened a listen cancels that listen and keeps the reason', async () => {
  const refused = new Error('Permission denied');
  refused.name = 'NotAllowedError';
  const h = makeEarHarness({
    withCall: true,
    audioContext: true,
    mediaDevices: { getUserMedia: () => Promise.reject(refused) }
  });
  assert.equal(h.liveCall.canTalk(), true);
  h.liveCall.on = true;
  h.liveCall.listen();
  await settle();
  assert.equal(h.calls.under.length, 0, 'the server has not answered yet');
  h.reply(0, { success: true, id: 'L-mic' });
  await settle();
  assert.deepEqual(h.calls.cancellations, ['L-mic'], 'the opened listen session is cancelled instead of leaking');
  assert.equal(h.ear.state, 'off');
  assert.equal(h.ear.failure, '', 'the reason was handed to the call and cleared');
  assert.equal(h.liveCall.on, false, 'the call ends');
  const last = h.calls.under[h.calls.under.length - 1];
  assert.match(last.text, /microphone permission was refused/, 'the specific microphone reason stays on the footer');
  assert.match(last.text, /live call ended/);
  assert.equal(last.tone, 'bad');
  assert.ok(!/voice stopped answering/.test(last.text), 'the generic sentence does not overwrite the specific reason');
});

test('a generic voice failure still ends the call with the fallback sentence', () => {
  const h = makeHarness();
  h.ctx.liveCall.refresh();
  h.ctx.liveCall.toggle();
  h.ctx.liveCall.fail();
  const last = h.calls.under[h.calls.under.length - 1];
  assert.match(last.text, /live call ended/);
  assert.match(last.text, /voice stopped answering/);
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

// --- ending a call invalidates every in-flight ear state -------------------

test('ending a call aborts an opening or stop-in-flight ear, and fail() closes a listening mic', () => {
  for (const state of ['opening', 'closed', 'listening', 'stopping']) {
    const h = makeHarness({ earState: state });
    h.ctx.liveCall.on = true;
    h.ctx.liveCall.fail();
    assert.equal(h.ctx.liveCall.on, false, state + ': the call ends');
    assert.equal(h.calls.earAbort, 1, state + ': fail() aborts the ear');
  }
  for (const state of ['opening', 'closed']) {
    const h = makeHarness({ earState: state });
    h.ctx.liveCall.on = true;
    h.ctx.liveCall.toggle();
    assert.equal(h.ctx.liveCall.on, false, state + ': pressing end ends the call');
    assert.equal(h.calls.earAbort, 1, state + ': pressing end aborts the ear');
  }
  const h = makeHarness({ earState: 'closed' });
  h.ctx.liveCall.on = true;
  for (let i = 0; i < 4; i += 1) h.ctx.liveCall.markEmpty();
  assert.equal(h.calls.earAbort, 0, 'no abort before the call actually ends');
  assert.equal(h.ctx.liveCall.markEmpty(), true);
  assert.equal(h.calls.earAbort, 1, 'the fifth empty ends the call and aborts a closed ear');
});

test('ending a call for an approval card leaves the reason on the footer', async () => {
  const h = makeHarness();
  h.ctx.liveCall.refresh();
  h.ctx.liveCall.toggle();
  await settle();
  h.sandbox.ear.state = 'closed';
  h.sandbox.playerBusy = true;
  h.ctx.liveCall.stop(true, 'live call ended — this action needs your approval');
  assert.equal(h.ctx.liveCall.on, false);
  assert.equal(h.calls.earAbort, 1);
  assert.equal(h.calls.playerReset, 1, 'ending the call cuts a voice still playing');
  assert.equal(h.calls.under[h.calls.under.length - 1].text, 'live call ended — this action needs your approval');
  assert.equal(h.calls.under[h.calls.under.length - 1].tone, 'quiet');
});

test('a stop response arriving after the call ended is ignored', async () => {
  const h = makeEarHarness();
  const ear = h.ear;
  ear.state = 'listening';
  ear.listenId = 'L1';
  ear.close();
  await settle();
  assert.equal(ear.state, 'closed');
  assert.equal(h.calls.stops.length, 1);
  ear.abort();  // the call ended while /voice/live/stop was in flight
  h.reply(0, { success: true, text: 'late words' });
  await settle();
  assert.equal(ear.state, 'off');
  assert.deepEqual(h.calls.say, [], 'a late transcript must not start a turn after the call ended');
  assert.equal(h.sayInput.value, '');
  assert.deepEqual(h.calls.liveMiss, []);

  const quiet = makeEarHarness();
  quiet.ear.state = 'listening';
  quiet.ear.listenId = 'L1b';
  quiet.ear.close();
  await settle();
  quiet.ear.abort();
  quiet.reply(0, { success: false, error: 'no speech detected' });
  await settle();
  assert.deepEqual(quiet.calls.liveMiss, [], 'a late empty stop must not count as a miss after the call ended');
});

test('aborting while the server is opening a listen cancels the session it returned', async () => {
  const h = makeEarHarness();
  const pending = h.ear.start({ passive: true });
  await settle();
  assert.equal(h.ear.state, 'opening');
  h.ear.abort();
  h.reply(0, { success: true, id: 'L-open' });
  await pending;
  await settle();
  assert.deepEqual(h.calls.cancellations, ['L-open']);
  assert.equal(h.ear.state, 'off');
});

// --- one chunk in flight at a time, and no late partial after close --------

test('a chunk in flight is never doubled and finish waits for it before closing', async () => {
  const h = makeEarHarness();
  const ear = h.ear;
  ear.state = 'listening';
  ear.listenId = 'L2';
  ear.pending = [new Uint8Array([1])];
  ear.send();
  await settle();
  assert.equal(h.calls.chunks.length, 1);
  ear.finish();
  await settle();
  assert.equal(h.calls.chunks.length, 1, 'finish never sends a second chunk alongside the one in flight');
  assert.equal(h.calls.stops.length, 0, 'close waits instead of letting the chunk partial land after close');
  h.reply(0, { success: true, text: 'half' });
  await settle();
  assert.equal(h.calls.stops.length, 1, 'the stop request follows the final chunk');
  assert.equal(ear.state, 'closed');
  h.reply(1, { success: true, text: 'finished words' });
  await settle();
  assert.equal(ear.state, 'off');
  assert.deepEqual(h.calls.say, ['finished words']);
});

test('finish during an in-flight chunk sends the queued tail once, then closes', async () => {
  const h = makeEarHarness();
  const ear = h.ear;
  ear.state = 'listening';
  ear.listenId = 'L3';
  ear.pending = [new Uint8Array([1])];
  ear.send();
  await settle();
  ear.pending.push(new Uint8Array([2]));
  ear.finish();
  await settle();
  assert.equal(h.calls.chunks.length, 1);
  h.reply(0, { success: true, text: 'one' });
  await settle();
  assert.equal(h.calls.chunks.length, 2, 'the queued tail is sent as the next chunk');
  assert.equal(h.calls.stops.length, 0);
  h.reply(1, { success: true, text: 'one two' });
  await settle();
  assert.equal(h.calls.stops.length, 1);
  h.reply(2, { success: true, text: 'one two' });
  await settle();
  assert.equal(ear.state, 'off');
  assert.deepEqual(h.calls.say, ['one two']);
});

test('an aborted listen ignores a late chunk partial', async () => {
  const h = makeEarHarness();
  const ear = h.ear;
  ear.state = 'listening';
  ear.listenId = 'L4';
  ear.pending = [new Uint8Array([1])];
  ear.send();
  await settle();
  ear.abort();
  await settle();
  h.reply(0, { success: true, text: 'late partial' });
  await settle();
  assert.equal(ear.state, 'off');
  assert.equal(h.sayInput.value, '', 'the late partial must not repopulate #say');
  assert.deepEqual(h.calls.liveMiss, []);
});

test('a chunk error response or dropped request ends the listen and lets the call move on', async () => {
  const h = makeEarHarness();
  const ear = h.ear;
  ear.state = 'listening';
  ear.listenId = 'L-unknown';
  ear.pending = [new Uint8Array([1, 2])];
  ear.send();
  await settle();
  h.reply(0, { success: false, error: 'unknown listen session' });
  await settle();
  assert.equal(ear.state, 'off');
  assert.deepEqual(h.calls.cancellations, ['L-unknown']);
  assert.deepEqual(h.calls.liveMiss, [600]);
  assert.match(h.calls.under[h.calls.under.length - 1].text, /transcript did not come back/);
  assert.equal(h.calls.under[h.calls.under.length - 1].tone, 'bad');

  const dropped = makeEarHarness();
  dropped.ear.state = 'listening';
  dropped.ear.listenId = 'L-drop';
  dropped.ear.pending = [new Uint8Array([3, 4])];
  dropped.ear.send();
  await settle();
  dropped.fail(0);
  await settle();
  assert.equal(dropped.ear.state, 'off');
  assert.deepEqual(dropped.calls.liveMiss, [600]);
});

// --- speech is the brief final answer, never tool narration ----------------

test('the room speaks only the final answer: deltas never stream to speech', () => {
  assert.ok(!/speak\.(stream|remainder|tail)\(/.test(JS), 'no incremental speech calls remain');
  assert.ok(JS.includes('if (ev === "tool_call" || ev === "tool_result") speak.tool();'),
    'tool events mark the turn as noisy');
  assert.ok(JS.includes('speak.final(d.text);'), 'agent_response speaks the final answer');
  assert.ok(JS.includes('if (this.source || this.noise) return;'),
    'a tool turn never falls back to the visible step text');
  const delta = JS.slice(JS.indexOf('if (ev === "llm_delta" && d.text) {'), JS.indexOf('if (ev === "agent_response") {'));
  assert.ok(!delta.includes('speak.'), 'llm_delta touches no speech');
});

test('speak.final trims an answer to two plain sentences with markup stripped', () => {
  const h = makeSpeakHarness();
  h.speak.final('**HoYoPlay is closed.** I stopped the process and checked the disk. A third sentence stays on screen.');
  assert.deepEqual(h.asked, ['HoYoPlay is closed. I stopped the process and checked the disk.']);
  assert.equal(h.speak.source, h.asked[0]);
  assert.equal(h.speak.spoken, h.asked[0].length, 'spoken is the brief length, not the raw answer length');
});

test('speak.brief drops think blocks, code, links and URLs and caps a long sentence', () => {
  const h = makeSpeakHarness();
  h.speak.final('<think>secret plan</think>See [the docs](https://example.com/a) and https://example.com/b. Done.');
  assert.deepEqual(h.asked, ['See the docs and. Done.']);
  const h2 = makeSpeakHarness();
  h2.speak.final('word '.repeat(80).trim() + '.');
  assert.equal(h2.asked.length, 1);
  assert.ok(h2.asked[0].length <= 200, 'spoken brief stays inside 200 characters, got ' + h2.asked[0].length);
  assert.ok(h2.asked[0].endsWith('...'), 'a cut sentence is marked with an ellipsis');
});

test('speak.final speaks once per turn and flush never repeats it', () => {
  const h = makeSpeakHarness();
  h.speak.final('First answer.');
  h.speak.final('A second agent_response in the same turn.');
  assert.deepEqual(h.asked, ['First answer.']);
  h.replyEl.textContent = 'First answer.';
  h.speak.flush();
  assert.deepEqual(h.asked, ['First answer.']);
});

test('a tool turn never voices its visible narration; only the final answer is spoken', () => {
  const h = makeSpeakHarness();
  h.speak.tool();
  h.replyEl.textContent = 'Let me check your files.';
  h.speak.flush();
  assert.deepEqual(h.asked, [], 'no fallback to the last step text on a tool turn');
  h.speak.final('Everything is backed up.');
  assert.deepEqual(h.asked, ['Everything is backed up.']);
});

test('a plain turn with no agent_response falls back to the visible reply at turn end', () => {
  const h = makeSpeakHarness();
  h.replyEl.textContent = 'Plain **text** reply with a link https://example.com here.';
  h.speak.flush();
  assert.deepEqual(h.asked, ['Plain text reply with a link here.']);
  h.speak.flush();
  assert.deepEqual(h.asked, ['Plain text reply with a link here.'], 'one brief per turn');
});

test('a code-only answer says the answer is on screen instead of reading code', () => {
  const h = makeSpeakHarness();
  h.speak.final('```python\nprint("hello")\n```');
  assert.deepEqual(h.asked, ['The answer is on screen.']);
});

// --- turn paths that can strand a live call --------------------------------

test('first contact, an approval card and the terminal catch each re-arm or end the call', () => {
  const lookStart = JS.indexOf('function firstLook(');
  const lookEnd = JS.indexOf('/* ----------------------------------------------------------------- setup */', lookStart);
  assert.ok(lookStart !== -1 && lookEnd > lookStart, 'firstLook is present');
  const firstLook = JS.slice(lookStart, lookEnd);
  assert.match(firstLook, /setBusy\(false\);[\s\S]*if \(liveCall\.on\) liveCall\.schedule\(250\);/,
    'first contact re-arms the call once the card turn has finished');

  assert.ok(JS.includes('if (liveCall.on && sawApproval) liveCall.stop(true, "live call ended'),
    'the normal approval path ends the call instead of skipping schedule()');
  const catchStart = JS.indexOf('live("turn_end", "turn failed");');
  const catchEnd = JS.indexOf('function stop()', catchStart);
  assert.ok(catchStart !== -1 && catchEnd > catchStart, 'the terminal turn catch is present');
  const terminalCatch = JS.slice(catchStart, catchEnd);
  assert.ok(terminalCatch.includes('liveCall.schedule(250)'), 'the terminal catch reschedules the call');
  assert.ok(terminalCatch.includes('sawApproval) liveCall.stop(true, "live call ended'), 'and ends it cleanly for an approval card');
  assert.ok(JS.includes('if (liveCall.on) liveCall.stop(true, "live call ended'),
    'the no-model early return ends the call cleanly');
});

// --- a failed clip must never wedge the player ------------------------------

function playerBlock() {
  const start = JS.indexOf('var player = (function () {');
  const end = JS.indexOf('function notePlaying(', start);
  assert.ok(start !== -1 && end > start, 'the player block is present');
  return JS.slice(start, end);
}

function makePlayerHarness() {
  const played = [];
  const scheduled = [];
  const moods = [];
  const speechStops = { count: 0 };
  const bad = new Set();
  class FakeAudio {
    constructor() {
      this.listeners = {};
      this._src = '';
      this.error = null;
      this.preload = '';
    }
    set src(value) { this._src = String(value); this.error = null; }
    get src() { return this._src; }
    addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
    fire(type) { (this.listeners[type] || []).slice().forEach((fn) => fn()); }
    play() {
      played.push(this._src);
      if (bad.has(this._src)) return Promise.reject(Object.assign(new Error('cannot play'), { name: 'NotSupportedError' }));
      return Promise.resolve();
    }
    pause() {}
    removeAttribute() { this._src = ''; }
    load() {}
  }
  const sandbox = {
    Audio: FakeAudio,
    busy: false,
    activeAudio: null,
    mood: (next) => moods.push(next),
    notePlaying: () => {},
    liveCall: {
      spokeAt: 0,
      schedule: (delay) => scheduled.push(delay),
    },
  };
  sandbox.window = sandbox;
  const ctx = vm.createContext(sandbox);
  vm.runInContext(playerBlock(), ctx, { filename: 'companion.js' });
  return {
    player: ctx.player, played, scheduled, moods, bad,
    failWithError() {
      const el = ctx.player.element();
      el.error = { code: 4, message: 'broken clip' };
      el.fire('error');
    }
  };
}

test('a clip whose play() rejects advances to the next clip and the queue drains', async () => {
  const h = makePlayerHarness();
  h.bad.add('/bad');
  h.bad.add('/bad2');
  h.player.push({ audio_url: '/bad' }, 0);
  h.player.push({ audio_url: '/bad2' }, 0);
  h.player.push({ audio_url: '/good' }, 0);
  assert.deepEqual(h.played, ['/bad'], 'the broken clip was attempted first');
  await settle();
  assert.deepEqual(h.played, ['/bad', '/bad2', '/good'], 'each rejected clip is skipped and the next one starts');
  assert.equal(h.player.busy(), true, 'the good clip is still queued while it plays');
  assert.deepEqual(h.scheduled, [], 'the call is not reopened while a good clip is still pending');
  h.player.element().fire('ended');
  assert.equal(h.player.busy(), false, 'the queue drains');
  assert.deepEqual(h.scheduled, [300], 'the live call is scheduled to listen again');
});

test('a 404-style error event advances past the clip once and reopens the live call', () => {
  const h = makePlayerHarness();
  h.player.push({ audio_url: '/missing' }, 0);
  h.player.push({ audio_url: '/next' }, 0);
  assert.deepEqual(h.played, ['/missing']);
  h.failWithError();
  assert.deepEqual(h.played, ['/missing', '/next'], 'the error event advances to the next clip');
  assert.equal(h.player.busy(), true);
  // A stale error event from the failed clip (the new load has no error) is ignored.
  h.player.element().fire('error');
  assert.deepEqual(h.played, ['/missing', '/next'], 'no double advance on a stale error');
  assert.equal(h.player.busy(), true);
  h.failWithError();
  assert.equal(h.player.busy(), false, 'the queue drains once every clip has failed');
  assert.deepEqual(h.scheduled, [300], 'the live call is scheduled to listen again');
  assert.equal(h.moods[h.moods.length - 1], 'idle');
});

test('play() rejection and the error event for the same clip only advance once', async () => {
  const h = makePlayerHarness();
  h.bad.add('/bad');
  h.player.push({ audio_url: '/bad' }, 0);
  h.player.push({ audio_url: '/good' }, 0);
  // The error event arrives first; then the rejected play() promise settles.
  h.failWithError();
  assert.deepEqual(h.played, ['/bad', '/good']);
  await settle();
  assert.deepEqual(h.played, ['/bad', '/good'], 'the late rejection of the failed clip must not skip the next clip');
  assert.equal(h.player.busy(), true, 'the next clip is still playing/queued');
  // The same clip reporting failure twice (error plus rejection) also advances once.
  h.player.element().fire('ended');
  assert.equal(h.player.busy(), false);
  assert.deepEqual(h.scheduled, [300]);
});

// --- ending a call silences the rest of the answer, not just the playing clip

test('speak.mute silences final and flush, and reset() unmutes and clears noise', () => {
  const h = makeSpeakHarness();
  h.speak.final('First sentence. Second');
  assert.deepEqual(h.asked, ['First sentence. Second']);
  h.speak.pending = 2;
  h.speak.mute();
  assert.equal(h.speak.muted, true);
  assert.equal(h.speak.pending, 0, 'clips still being fetched are no longer owed');
  const gen = h.speak.generation;
  assert.ok(gen > 0, 'late /voice/speak responses become stale');
  h.replyEl.textContent = 'First sentence. Second half. Third one.';
  h.speak.flush();
  h.speak.final('First sentence. Second half. Third one.');
  h.speak.final('A revised answer.');
  assert.deepEqual(h.asked, ['First sentence. Second'], 'nothing more is asked once muted');
  h.speak.reset();
  assert.equal(h.speak.muted, false, 'a fresh conversation speaks again');
  assert.equal(h.speak.noise, false, 'a fresh conversation is not marked as a tool turn');
  assert.equal(h.speak.source, '', 'the once-per-turn guard is cleared');
  assert.ok(h.speak.generation > gen);
  h.replyEl.textContent = 'Fresh answer.';
  h.speak.flush();
  assert.deepEqual(h.asked, ['First sentence. Second', 'Fresh answer.']);
});

test('ending a live call cuts the voice even when only synthesis is pending', () => {
  const h = makeHarness({ speakPending: 1 });
  h.ctx.liveCall.refresh();
  h.ctx.liveCall.toggle();
  assert.equal(h.sandbox.playerBusy, false, 'no clip is playing yet');
  h.ctx.liveCall.stop(true);
  assert.equal(h.ctx.liveCall.on, false);
  assert.equal(h.calls.interrupts, 1, 'ending the call tells the gateway to drop the voice');
  assert.equal(h.calls.muted, 1, 'and refuses to speak the rest of the answer');
  assert.equal(h.sandbox.speak.muted, true);
  assert.equal(h.calls.under[h.calls.under.length - 1].text, 'live call ended');

  const approval = makeHarness({ speakPending: 1 });
  approval.ctx.liveCall.on = true;
  approval.ctx.liveCall.stop(true, 'live call ended \u2014 this action needs your approval');
  assert.equal(approval.calls.interrupts, 1, 'an approval card ending the call silences pending speech too');
  assert.equal(approval.sandbox.speak.muted, true);
  assert.equal(approval.calls.under[approval.calls.under.length - 1].text,
    'live call ended \u2014 this action needs your approval');
});

test('a failed /voice/speak keeps its own reason on the footer during a call', async () => {
  const h = makeSpeakHarness({
    fetch: () => Promise.resolve({ json: () => Promise.resolve({ success: false, error: 'piper is not installed' }) }),
  });
  h.speak.ask('Hello there.');
  await settle();
  assert.deepEqual(h.failures, ['speech stays on screen \u2014 piper is not installed'],
    'the call is handed the specific reason, not nothing');
  assert.equal(h.notes[h.notes.length - 1].text, 'speech stays on screen \u2014 piper is not installed');
  assert.equal(h.notes[h.notes.length - 1].tone, 'bad');
  assert.equal(h.speak.pending, 0);

  const c = makeHarness();
  c.ctx.liveCall.refresh();
  c.ctx.liveCall.toggle();
  c.ctx.liveCall.fail('speech stays on screen \u2014 piper is not installed');
  const last = c.calls.under[c.calls.under.length - 1];
  assert.equal(last.text, 'live call ended \u2014 speech stays on screen \u2014 piper is not installed');
  assert.equal(last.tone, 'bad');
  assert.ok(!/voice stopped answering/.test(last.text), 'the generic sentence never replaces a known reason');
});

test('microphone errors other than a refusal become sentences the person can act on', async () => {
  const cases = [
    ['NotFoundError', 'Requested device not found', /no microphone was found/],
    ['NotReadableError', 'Could not start audio source', /microphone is busy or could not be read/],
    ['SecurityError', 'The operation is insecure.', /microphone is blocked on this page/],
  ];
  for (const [name, raw, want] of cases) {
    const err = new Error(raw);
    err.name = name;
    const h = makeEarHarness({ mediaDevices: { getUserMedia: () => Promise.reject(err) } });
    h.ear.start().catch(() => {});
    await settle();
    h.reply(0, { success: true, id: 'L-' + name });
    await settle();
    assert.equal(h.ear.state, 'off', name + ': back to off');
    assert.match(h.ear.failure, want, name + ': the footer gets a fixable sentence, not the raw browser text');
    assert.ok(!h.ear.failure.includes(raw), name + ': raw browser message is not shown');
    assert.deepEqual(h.calls.cancellations, ['L-' + name], name + ': the opened listen is cancelled');
    assert.match(h.calls.under[h.calls.under.length - 1].text, want);
  }

  const offline = makeEarHarness({ mediaDevices: { getUserMedia: () => Promise.reject(new Error('never reached')) } });
  offline.ear.start().catch(() => {});
  await settle();
  offline.fail(0, new TypeError('Failed to fetch'));
  await settle();
  assert.equal(offline.ear.state, 'off');
  assert.equal(offline.ear.failure, 'Rover did not answer \u2014 check the connection, then try again');
  assert.deepEqual(offline.calls.cancellations, [], 'nothing was opened, so nothing is cancelled');
});

test('a typed turn releases an open microphone and unmutes speech before it starts', () => {
  const start = JS.indexOf('function say(text) {');
  const end = JS.indexOf('if (firstContact) {', start);
  assert.ok(start !== -1 && end > start, 'the head of say() is present');
  const head = JS.slice(start, end);
  assert.ok(head.includes('if (ear.state !== "off") ear.abort();'),
    'a listening microphone is closed before the typed turn starts');
  assert.ok(head.indexOf('ear.abort()') > head.indexOf('if (!text || busy) return;'));
  assert.ok(head.indexOf('ear.abort()') < head.indexOf('setBusy(true)'),
    'the mic is released before the turn becomes busy');
  assert.ok(head.includes('speak.muted = false;'), 'a new turn speaks again even after a call ended muted');
  /* close() sets ear.state to "off" before say(), so the voice path never
     aborts the listen it just finished. */
  const closeAt = JS.indexOf('    close: function () {');
  assert.ok(closeAt > 0, 'ear.close is present');
  const closeCall = JS.indexOf('say(text);', closeAt);
  assert.ok(closeCall > closeAt);
  assert.ok(JS.indexOf('self.state = "off";', closeAt) < closeCall,
    'close() marks the ear off before submitting its transcript');
});

test('voice mode disabled gates the call and mic before either can open', () => {
  const h = makeHarness({
    voice: {
      enabled: false,
      stt: { available: true },
      tts: { available: true },
      reason: 'voice mode enabled (set ROVER_VOICE_ENABLED=1)',
    },
  });
  h.ctx.liveCall.refresh();
  assert.equal(h.ctx.liveCall.canTalk(), false, 'a disabled voice mode never opens a call, even with models installed');
  assert.equal(h.attrs['aria-disabled'], 'true');
  h.ctx.liveCall.toggle();
  assert.equal(h.ctx.liveCall.on, false);
  const last = h.calls.under[h.calls.under.length - 1];
  assert.match(last.text, /ROVER_VOICE_ENABLED/, 'the footer names the switch that turns voice back on');

  assert.ok(JS.includes('voice.enabled = !(body && body.enabled === false)'),
    'voiceStatus reads the gateway enabled flag');
  assert.ok(JS.includes('if (!voice.enabled) voice.reason = "voice mode enabled (set ROVER_VOICE_ENABLED=1)"'),
    'the disabled reason is set before liveCall.refresh() so both controls explain it');
  assert.ok(JS.includes('if (!voice.enabled) {\n          mic.setAttribute("aria-disabled", "true");'),
    'the mic button stays disabled when voice mode is off');
  assert.ok(JS.includes('if (voice.enabled === false) {\n        fillRow("voice", "off", "Off: voice mode is disabled (set ROVER_VOICE_ENABLED=1).");'),
    'the Systems row says voice mode is disabled');
});

test('/new drops the old microphone listen and re-arms a live call for the new conversation', () => {
  const start = JS.indexOf('function startFreshConversation() {');
  const end = JS.indexOf('if (liveCall.on) liveCall.schedule(250);', start);
  assert.ok(start !== -1 && end > start, 'startFreshConversation is present');
  const body = JS.slice(start, end + 'if (liveCall.on) liveCall.schedule(250);'.length);
  assert.ok(body.includes('if (ear.state !== "off") ear.abort();'),
    'an open listen from the old conversation is cancelled, so no late partial refills the cleared line');
  assert.ok(body.indexOf('ear.abort()') > body.indexOf('interruptVoice();'));
  assert.ok(body.indexOf('if (liveCall.on) liveCall.schedule(250);') > body.indexOf('input.focus();'),
    'a live call left on opens a fresh listen after the new conversation is in place');
});
