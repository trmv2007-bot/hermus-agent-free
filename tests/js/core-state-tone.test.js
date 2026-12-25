'use strict';
/**
 * The hero status chip's colour must follow its words. It was hard-coded to
 * "tag ok", so ATTENTION and DISCONNECTED both rendered green.
 *
 * Extracts the real stateTone() from gateway/static/nexus.js and checks the
 * static markup uses the neutral tone for its initial "Waiting" label.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ROOT = path.join(__dirname, '..', '..');
const NEXUS = fs.readFileSync(path.join(ROOT, 'gateway', 'static', 'nexus.js'), 'utf8');
const HTML = fs.readFileSync(path.join(ROOT, 'gateway', 'control.html'), 'utf8');

function balancedSource(name) {
  const start = NEXUS.indexOf(`function ${name}(`);
  assert.ok(start !== -1, `${name} exists`);
  let depth = 0;
  for (let i = NEXUS.indexOf('{', start); i < NEXUS.length; i += 1) {
    if (NEXUS[i] === '{') depth += 1;
    else if (NEXUS[i] === '}') {
      depth -= 1;
      if (depth === 0) return NEXUS.slice(start, i + 1);
    }
  }
  throw new Error(`unbalanced ${name}`);
}

function loadTone() {
  const sandbox = {};
  vm.createContext(sandbox);
  vm.runInContext(balancedSource('stateTone') + '\nthis.stateTone = stateTone;', sandbox);
  return sandbox.stateTone;
}

test('stateTone maps labels to ok / warn / bad', () => {
  const tone = loadTone();
  assert.equal(tone('READY'), 'ok');
  assert.equal(tone('idle'), 'ok');
  assert.equal(tone('DONE'), 'ok');
  assert.equal(tone('ATTENTION'), 'bad');
  assert.equal(tone('DISCONNECTED'), 'bad');
  assert.equal(tone('error'), 'bad');
  assert.equal(tone('FAILED'), 'bad');
  assert.equal(tone('WORKING'), 'warn');
  assert.equal(tone('LISTENING'), 'warn');
  assert.equal(tone('WAITING'), 'warn');
  assert.equal(tone(''), 'warn');
});

test('setState applies the tone class and the chip starts neutral', () => {
  const src = balancedSource('setState');
  assert.ok(src.includes("stateEl.classList.remove('ok', 'warn', 'bad', 'err')"));
  assert.ok(src.includes('stateEl.classList.add(stateTone(label))'));
  assert.ok(/<span class="tag warn" id="coreState">Waiting<\/span>/.test(HTML), 'idle "Waiting" is not painted green');
  assert.ok(NEXUS.includes('addEvent, setState, stateTone, badgeTitle'), 'tone helper is testable');
});
