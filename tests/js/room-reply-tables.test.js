'use strict';
/**
 * Room reply formatting: GitHub-style pipe tables render as real <table>
 * elements (header/delimiter/body, alignment, escaped pipes, inline code),
 * and streamed model steps are separated by a paragraph break instead of
 * gluing "...now.Fresh state..." together.
 *
 * Run: node --test tests/js/room-reply-tables.test.js
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const STATIC = path.join(__dirname, '..', '..', 'gateway', 'static');
const JS = fs.readFileSync(path.join(STATIC, 'companion.js'), 'utf8').replace(/\r\n/g, '\n');

function makeNode(tag) {
  let text = '';
  const node = {
    tagName: String(tag).toUpperCase(),
    className: '',
    attrs: {},
    style: {},
    children: [],
    parentNode: null,
    setAttribute(name, value) { node.attrs[name] = String(value); },
    getAttribute(name) { return Object.prototype.hasOwnProperty.call(node.attrs, name) ? node.attrs[name] : null; },
    removeAttribute(name) { delete node.attrs[name]; },
    appendChild(child) { child.parentNode = node; node.children.push(child); return child; },
  };
  Object.defineProperty(node, 'textContent', {
    get() {
      return text + node.children.map((c) => c.textContent).join('');
    },
    set(value) {
      text = String(value == null ? '' : value);
      node.children = [];
    },
    enumerable: true,
  });
  return node;
}

function textNode(text) {
  return { tagName: '#TEXT', textContent: String(text), children: [] };
}

function mdHarness() {
  const from = JS.indexOf('var MD_HTTP = /^https?:\\/\\//i;');
  const to = JS.indexOf('function renderMarkdown(host, text) {', from);
  assert.ok(from > 0 && to > from, 'markdown helpers exist');
  const document = {
    createElement: (tag) => makeNode(tag),
    createTextNode: (text) => textNode(text),
    createDocumentFragment: () => makeNode('#fragment'),
  };
  const ctx = { document };
  vm.runInNewContext(JS.slice(from, to) + '\nthis.mdBlocks = mdBlocks;', ctx);
  return (markdown) => ctx.mdBlocks(markdown);
}

function all(node, tag) {
  const out = [];
  (function walk(n) {
    if (n.tagName === tag) out.push(n);
    (n.children || []).forEach(walk);
  })(node);
  return out;
}

function rows(table) {
  return all(table, 'TR').map((tr) => tr.children.map((cell) => cell.textContent));
}

test('pipe table renders header, alignment and body rows', () => {
  const frag = mdHarness()('Here is what changed:\n\n| Area | Result | Count |\n| :--- | :---: | ---: |\n| Room | tables render | 1 |\n| Stream | steps separate | 2 |\n\nDone.');
  const wrap = all(frag, 'DIV').find((d) => d.className === 'md-table-wrap');
  assert.ok(wrap, 'table wrapped for horizontal scroll');
  const table = all(wrap, 'TABLE')[0];
  assert.ok(table && table.className === 'md-table');
  const thead = all(table, 'THEAD')[0];
  const tbody = all(table, 'TBODY')[0];
  assert.ok(thead && tbody);
  assert.deepEqual(rows(thead), [['Area', 'Result', 'Count']]);
  assert.deepEqual(rows(tbody), [['Room', 'tables render', '1'], ['Stream', 'steps separate', '2']]);
  const ths = all(thead, 'TH');
  assert.deepEqual(ths.map((t) => t.style.textAlign), ['left', 'center', 'right']);
  // surrounding paragraphs still render
  assert.ok(all(frag, 'P').some((p) => p.textContent === 'Here is what changed:'));
  assert.ok(all(frag, 'P').some((p) => p.textContent === 'Done.'));
});

test('table cells keep inline code, escaped pipes and stay text-only', () => {
  const md = '| Call | Notes |\n|---|---|\n| `shell_execute` | a \\| b |\n| <img src=x onerror=alert(1)> | **bold** |';
  const frag = mdHarness()(md);
  const table = all(frag, 'TABLE')[0];
  assert.ok(table, 'table rendered');
  const body = all(table, 'TBODY')[0];
  const cells = all(body, 'TD');
  assert.deepEqual(cells.map((c) => c.textContent), [
    'shell_execute', 'a | b',
    '<img src=x onerror=alert(1)>', 'bold',
  ]);
  assert.ok(all(cells[0], 'CODE').length === 1, 'inline code kept in cell');
  assert.ok(all(cells[3], 'STRONG').length === 1, 'emphasis kept in cell');
  // The literal <img is a text node, never an element.
  assert.equal(all(frag, 'IMG').length, 0);
  const helperSrc = JS.slice(JS.indexOf('function mdSplitRow(line) {'), JS.indexOf('function renderMarkdown(host, text) {'));
  assert.ok(!/innerHTML|insertAdjacentHTML|outerHTML/.test(helperSrc), 'table renderer never injects markup');
});

test('pipes without a delimiter row are not a table', () => {
  const frag = mdHarness()('a | b | c\njust text');
  assert.equal(all(frag, 'TABLE').length, 0);
  assert.equal(all(frag, 'P').length, 1);
});

test('a table ends at a blank line or another block', () => {
  const frag = mdHarness()('| A | B |\n|---|---|\n| 1 | 2 |\n\n- item one');
  const rowsOut = rows(all(frag, 'TBODY')[0]);
  assert.deepEqual(rowsOut, [['1', '2']]);
  assert.ok(all(frag, 'LI').length === 1, 'list after table still renders');
});

test('streamed model steps get a paragraph break between them', () => {
  const from = JS.indexOf('var raw = "";');
  const to = JS.indexOf('if (ev === "agent_response") {', from);
  assert.ok(from > 0 && to > from, 'stream handler slice exists');
  const src = JS.slice(from, to);
  assert.ok(src.includes('var deltaBreak = false;'), 'boundary flag declared');
  for (const ev of ['step_started', 'fast_turn_fallback', 'tool_call', 'tool_result', 'result_nudge', 'steer_applied']) {
    assert.ok(src.includes('ev === "' + ev + '"'), 'boundary event: ' + ev);
  }
  assert.ok(src.includes('deltaBreak = true;'), 'events mark the boundary');
  assert.ok(src.includes('raw = kept + "\\n\\n";'), 'next delta starts a new paragraph');
  assert.ok(src.indexOf('if (deltaBreak)') < src.indexOf('raw += d.text;'), 'break applied before appending');
});
