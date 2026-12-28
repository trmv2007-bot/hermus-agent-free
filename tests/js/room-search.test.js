'use strict';
/**
 * Find in this conversation (Ctrl+F / Cmd+F, or the header's Search door).
 *
 * The Room had no way to find a word in a long thread: the browser's own
 * Ctrl+F searched the chrome and the live rail, not the conversation. Now
 * Ctrl+F opens a script-built find bar (the page markup keeps its single
 * input), exchanges without a hit are filtered out, every hit is wrapped in a
 * plain <mark> built from text nodes, Enter / Next / Prev jump between hits,
 * and Esc puts the thread back exactly as it was.
 *
 * Run: node --test tests/js/room-search.test.js
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const STATIC = path.join(__dirname, '..', '..', 'gateway', 'static');
const HTML = fs.readFileSync(path.join(STATIC, 'companion.html'), 'utf8');
const JS = fs.readFileSync(path.join(STATIC, 'companion.js'), 'utf8');
const CSS = fs.readFileSync(path.join(STATIC, 'companion.css'), 'utf8');

/* ------------------------------------------------------------- fake DOM */

function makeDoc() {
  const doc = { activeElement: null, childNodes: [] };

  function textNode(text) {
    return {
      nodeType: 3,
      textContent: String(text),
      parentNode: null,
      remove() { if (this.parentNode) this.parentNode.removeChild(this); }
    };
  }

  function el(tag) {
    const listeners = {};
    const node = {
      nodeType: 1,
      tagName: String(tag).toUpperCase(),
      id: '',
      className: '',
      type: '',
      hidden: false,
      value: '',
      disabled: false,
      title: '',
      placeholder: '',
      autocomplete: '',
      spellcheck: true,
      selected: 0,
      dataset: {},
      attrs: {},
      style: {},
      childNodes: [],
      parentNode: null,
      listeners,
      scrolled: 0,
      setAttribute(name, value) { node.attrs[name] = String(value); },
      getAttribute(name) { return Object.prototype.hasOwnProperty.call(node.attrs, name) ? node.attrs[name] : null; },
      removeAttribute(name) { delete node.attrs[name]; },
      appendChild(child) {
        if (child.parentNode) child.parentNode.removeChild(child);
        child.parentNode = node;
        node.childNodes.push(child);
        return child;
      },
      insertBefore(child, ref) {
        if (child.parentNode) child.parentNode.removeChild(child);
        child.parentNode = node;
        const at = ref ? node.childNodes.indexOf(ref) : -1;
        if (at === -1) node.childNodes.push(child);
        else node.childNodes.splice(at, 0, child);
        return child;
      },
      removeChild(child) {
        const at = node.childNodes.indexOf(child);
        if (at >= 0) { node.childNodes.splice(at, 1); child.parentNode = null; }
        return child;
      },
      replaceChild(next, old) { node.insertBefore(next, old); node.removeChild(old); return old; },
      remove() { if (node.parentNode) node.parentNode.removeChild(node); },
      normalize() {
        let prev = null;
        node.childNodes.slice().forEach((c) => {
          if (c.nodeType === 3) {
            if (prev) { prev.textContent += c.textContent; node.removeChild(c); }
            else prev = c;
          } else prev = null;
        });
      },
      addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
      focus() { doc.activeElement = node; node.focused = true; },
      select() { node.selected += 1; },
      scrollIntoView(arg) { node.scrolled += 1; node.scrollArg = arg; },
      click() { fire(node, 'click', {}); },
      querySelector(sel) { return queryAll(node, sel)[0] || null; },
      querySelectorAll(sel) { return queryAll(node, sel); },
      get children() { return node.childNodes.filter((c) => c.nodeType === 1); },
      get firstChild() { return node.childNodes[0] || null; }
    };
    Object.defineProperty(node, 'textContent', {
      get() { return node.childNodes.map((c) => c.textContent).join(''); },
      set(value) {
        const s = String(value == null ? '' : value);
        node.childNodes.slice().forEach((c) => node.removeChild(c));
        if (s) node.appendChild(textNode(s));
      }
    });
    return node;
  }

  function fire(node, type, ev) {
    const e = Object.assign({
      type,
      preventDefault() { e.defaultPrevented = true; },
      stopPropagation() { e.propagationStopped = true; },
      target: node
    }, ev || {});
    (node.listeners[type] || []).slice().forEach((fn) => fn(e));
    return e;
  }

  function matchPart(node, part) {
    let rest = part;
    const idMatch = /#([A-Za-z0-9_-]+)/.exec(rest);
    if (idMatch) {
      if (node.id !== idMatch[1]) return false;
      rest = rest.replace(idMatch[0], '');
    }
    let tag = '';
    if (rest && rest[0] !== '.') {
      const dot = rest.indexOf('.');
      tag = dot === -1 ? rest : rest.slice(0, dot);
      rest = dot === -1 ? '' : rest.slice(dot);
    }
    const cls = rest.split('.').filter(Boolean);
    if (tag && tag !== '*' && node.tagName !== tag.toUpperCase()) return false;
    return cls.every((c) => (' ' + node.className + ' ').includes(' ' + c + ' '));
  }

  function descendants(root, out) {
    root.childNodes.forEach((c) => {
      if (c.nodeType !== 1) return;
      out.push(c);
      descendants(c, out);
    });
    return out;
  }

  function queryAll(root, selector) {
    const parts = String(selector).trim().split(/\s+/);
    let scope = [root];
    for (const part of parts) {
      const next = [];
      scope.forEach((s) => descendants(s, []).forEach((n) => {
        if (matchPart(n, part) && !next.includes(n)) next.push(n);
      }));
      scope = next;
    }
    return scope;
  }

  doc.createElement = el;
  doc.createTextNode = textNode;
  doc.querySelector = (sel) => queryAll(doc, sel)[0] || null;
  doc.querySelectorAll = (sel) => queryAll(doc, sel);
  doc.getElementById = (id) => queryAll(doc, '#' + id)[0] || null;
  doc.fire = fire;
  doc.el = el;
  doc.textNode = textNode;
  return doc;
}

/* A row as exchange() builds it: <section.exchange><p.said/><div.reply/><button/></section> */
function turnRow(doc, question, answerText, extraClass) {
  const row = doc.el('section');
  row.className = 'exchange' + (extraClass ? ' ' + extraClass : '');
  const said = doc.el('p');
  said.className = 'said';
  said.textContent = question;
  const reply = doc.el('div');
  reply.className = 'reply';
  reply.textContent = answerText;
  row.appendChild(said);
  row.appendChild(reply);
  return row;
}

function boot() {
  const doc = makeDoc();
  const body = doc.el('body');
  doc.body = body;
  doc.childNodes.push(body);
  const stage = doc.el('main');
  stage.id = 'stage';
  const turn = doc.el('div');
  turn.className = 'turn';
  const thread = doc.el('div');
  thread.id = 'thread';
  thread.className = 'thread';
  turn.appendChild(thread);
  stage.appendChild(turn);
  const nav = doc.el('nav');
  nav.className = 'room-doors';
  const theme = doc.el('button');
  theme.id = 'themeToggle';
  nav.appendChild(theme);
  const sayInput = doc.el('input');
  sayInput.id = 'say';
  const plan = doc.el('div');
  plan.id = 'plan';
  const planSteps = doc.el('ol');
  planSteps.id = 'planSteps';
  plan.appendChild(planSteps);
  body.appendChild(plan);
  body.appendChild(stage);
  body.appendChild(nav);
  body.appendChild(sayInput);
  doc.activeElement = sayInput;

  const winListeners = {};
  const sandbox = {
    window: { addEventListener(type, fn) { (winListeners[type] = winListeners[type] || []).push(fn); } },
    document: doc,
    location: { search: '' },
    localStorage: { getItem() { return null; }, setItem() {} },
    navigator: {},
    URLSearchParams,
    fetch() { return Promise.reject(new Error('offline')); },
    console: { log() {}, warn() {}, error() {} }
  };
  vm.createContext(sandbox);
  vm.runInContext(JS, sandbox, { filename: 'companion.js' });
  return { room: sandbox.window.RoverRoom, doc, body, stage, turn, thread, nav, theme, sayInput, winListeners };
}

function addRow(ctx, question, answerText, extraClass) {
  const row = turnRow(ctx.doc, question, answerText, extraClass);
  ctx.thread.appendChild(row);
  return row;
}

function marksIn(ctx) {
  return ctx.thread.querySelectorAll('mark.search-hit');
}

function visibleRows(ctx) {
  return ctx.thread.querySelectorAll('.exchange').filter((r) => !(' ' + r.className + ' ').includes(' search-out '));
}

function type(ctx, value) {
  const field = ctx.room.searchBar().querySelector('.room-search-field');
  field.value = value;
  ctx.doc.fire(field, 'input', {});
}

function findSection() {
  const start = JS.indexOf('/* ------------------------------------------------------ conversation search */');
  const end = JS.indexOf('/* ---------------------------------------------------------------- wiring */', start);
  assert.ok(start !== -1 && end > start, 'the conversation search section sits before wiring');
  return JS.slice(start, end);
}

/* ------------------------------------------------------ markup and source */

test('the search bar is built by script: the page markup keeps one input, no textarea, no bar', () => {
  assert.equal(HTML.split('<input').length - 1, 1, 'still exactly one input in the markup');
  assert.equal(HTML.split('<textarea').length - 1, 0, 'no textarea in the markup');
  for (const word of ['roomSearch', 'room-search', 'Search conversation', 'roomSearchDoor']) {
    assert.ok(!HTML.includes(word), 'not in companion.html: ' + word);
  }
  assert.equal(JS.split('setInterval(').length - 1, 0, 'no script-owned polling timer');
});

test('the search implementation never injects markup and builds only text nodes, marks and buttons', () => {
  const block = findSection();
  assert.ok(!block.includes('innerHTML'), 'no innerHTML anywhere in the search code');
  assert.ok(!block.includes('insertAdjacentHTML') && !block.includes('outerHTML'));
  assert.ok(block.includes('document.createTextNode('), 'matches are split with text nodes');
  assert.ok(block.includes('document.createElement("mark")'), 'hits are plain <mark> elements');
  assert.ok(block.includes('mark.textContent = hit.text'), 'the matched slice is set as text, never markup');
  assert.ok(block.includes('mark.className = "search-hit"'));
  assert.ok(!block.includes('setInterval('));
  assert.ok(!/eval\(|new Function/.test(block));
});

test('search CSS: sticky bar, hidden rows, safe marks, 44px targets, no uppercase badge styling', () => {
  assert.ok(CSS.includes('.room-search {'));
  assert.ok(CSS.includes('.room-search[hidden] { display: none; }'));
  const bar = CSS.slice(CSS.indexOf('.room-search {'), CSS.indexOf('.room-search[hidden]'));
  assert.ok(bar.includes('position: sticky') && bar.includes('top: 0'));
  assert.ok(CSS.includes('.exchange.search-out { display: none; }'));
  assert.ok(CSS.includes('#thread mark.search-hit {'));
  assert.ok(CSS.includes('#thread mark.search-hit.search-current {'));
  assert.ok(CSS.includes('background: var(--accent-ink);') && CSS.includes('color: var(--bg);'),
    'the current hit is a solid ink block, readable in both themes');
  assert.ok(CSS.includes('.room-search button {') && CSS.includes('min-height: 44px') && CSS.includes('min-width: 44px'));
  assert.ok(CSS.includes('.room-search-field:focus-visible') && CSS.includes('.room-search button:focus-visible'));
  assert.ok(!/\.room-search[^{]*\{[^}]*text-transform\s*:\s*uppercase/.test(CSS));
  assert.ok(!/\.room-search[^{]*\{[^}]*border-radius\s*:\s*999/.test(CSS));
});

/* ------------------------------------------------------------- behaviour */

test('Ctrl+F opens the find bar in the stage, focuses the field and selects any old query', () => {
  const ctx = boot();
  const { room, doc, stage, turn, sayInput } = ctx;
  assert.equal(doc.querySelector('.room-search'), null, 'nothing is built before the first open');

  room.openSearch();
  const bar = doc.querySelector('.room-search');
  assert.ok(bar, 'the bar now exists');
  assert.equal(bar.id, 'roomSearch');
  assert.equal(bar.getAttribute('role'), 'search');
  assert.equal(bar.hidden, false, 'the bar is visible');
  assert.equal(stage.childNodes.indexOf(bar), 0, 'the bar sits at the top of the stage, above the thread');
  assert.equal(stage.childNodes[stage.childNodes.indexOf(bar) + 1], turn);
  const field = bar.querySelector('.room-search-field');
  assert.equal(field.tagName, 'INPUT');
  assert.equal(field.id, 'roomSearchInput');
  assert.equal(field.type, 'text');
  assert.equal(field.getAttribute('aria-label'), 'Search this conversation');
  assert.equal(doc.activeElement, field, 'typing goes straight into the find field');
  assert.ok(field.selected >= 1, 'the old query is selected so typing replaces it');

  const buttons = bar.querySelectorAll('button');
  assert.deepEqual(buttons.map((b) => b.textContent), ['Prev', 'Next', 'Close']);
  for (const b of buttons) {
    assert.equal(b.type, 'button');
    assert.ok(b.getAttribute('aria-label'), 'every button is named for screen readers');
  }
  assert.ok(buttons[0].disabled && buttons[1].disabled, 'Prev and Next start disabled; nothing to step through yet');
  assert.equal(buttons[2].disabled, false, 'Close is always available');
  const count = bar.querySelector('.room-search-count');
  assert.equal(count.getAttribute('role'), 'status');
  assert.equal(count.getAttribute('aria-live'), 'polite');

  room.openSearch();
  assert.equal(doc.querySelectorAll('.room-search').length, 1, 'opening twice never duplicates the bar');
  room.closeSearch();
  assert.equal(doc.activeElement, sayInput, 'closing hands focus back where it came from');
  assert.equal(bar.hidden, true);
});

test('typing filters exchanges to those with a hit, case-insensitively, and keeps original casing in marks', () => {
  const ctx = boot();
  addRow(ctx, 'why did the Gateway restart?', 'The gateway crashed on port 8000.');
  addRow(ctx, 'what is the weather', 'Sunny and warm.');
  addRow(ctx, 'say GATEWAY again', 'ok');
  ctx.room.openSearch();

  type(ctx, 'GATEWAY');
  const rows = ctx.thread.querySelectorAll('.exchange');
  assert.deepEqual(visibleRows(ctx), [rows[0], rows[2]], 'the weather exchange is filtered out');
  assert.ok((' ' + rows[1].className + ' ').includes(' search-out '));
  assert.ok(!rows[0].className.includes('search-out') && !rows[2].className.includes('search-out'));

  const marks = marksIn(ctx);
  assert.deepEqual(marks.map((m) => m.textContent), ['Gateway', 'gateway', 'GATEWAY'],
    'marks keep the text exactly as written in the thread');
  assert.ok(marks.every((m) => m.tagName === 'MARK'));
  assert.equal(rows[0].querySelector('.said').textContent, 'why did the Gateway restart?', 'question text is unchanged');
  assert.equal(rows[0].querySelector('.reply').textContent, 'The gateway crashed on port 8000.', 'answer text is unchanged');

  const count = ctx.room.searchBar().querySelector('.room-search-count');
  assert.equal(count.textContent, '1 of 3 matches');
  assert.ok((' ' + marks[0].className + ' ').includes(' search-current '), 'the first hit is current');
  assert.ok(marks[0].scrolled >= 1, 'the first hit is scrolled into view');
  assert.equal(marks[0].scrollArg.block, 'center');
  const buttons = ctx.room.searchBar().querySelectorAll('button');
  assert.equal(buttons[0].disabled, false);
  assert.equal(buttons[1].disabled, false);

  type(ctx, 'restart');
  assert.deepEqual(visibleRows(ctx), [rows[0]], 'retyping clears old marks before filtering again');
  assert.deepEqual(marksIn(ctx).map((m) => m.textContent), ['restart']);
  assert.equal(count.textContent, '1 of 1 match');
});

test('Enter, Shift+Enter and the Next / Prev buttons cycle through hits and wrap at both ends', () => {
  const ctx = boot();
  addRow(ctx, 'one', 'alpha beta alpha');
  addRow(ctx, 'alpha question', 'nothing here');
  ctx.room.openSearch();
  const bar = ctx.room.searchBar();
  const field = bar.querySelector('.room-search-field');
  const count = bar.querySelector('.room-search-count');
  const buttons = bar.querySelectorAll('button');

  type(ctx, 'alpha');
  let marks = marksIn(ctx);
  assert.equal(marks.length, 3, 'both occurrences in one answer are marked');
  assert.equal(count.textContent, '1 of 3 matches');
  const key = (k, shift) => ctx.doc.fire(field, 'keydown', { key: k, shiftKey: !!shift });

  let e = key('Enter', false);
  assert.equal(e.defaultPrevented, true, 'Enter in the find field steps, it never submits the room line');
  assert.equal(count.textContent, '2 of 3 matches');
  assert.ok((' ' + marks[1].className + ' ').includes(' search-current '));
  assert.ok(!marks[0].className.includes('search-current'), 'only one hit is current');
  assert.ok(marks[1].scrolled >= 1, 'the current hit scrolls into view');

  key('Enter', true);
  assert.equal(count.textContent, '1 of 3 matches', 'Shift+Enter goes back');
  key('Enter', true);
  assert.equal(count.textContent, '3 of 3 matches', 'stepping back from the first wraps to the last');

  buttons[1].click();
  assert.equal(count.textContent, '1 of 3 matches', 'Next wraps from the last to the first');
  buttons[0].click();
  assert.equal(count.textContent, '3 of 3 matches', 'Prev wraps from the first to the last');
  assert.ok((' ' + marks[2].className + ' ').includes(' search-current '));
  assert.equal(marks[2].scrolled >= 1, true);

  ctx.room.closeSearch();
  ctx.room.openSearch();
  type(ctx, 'alpha');
  marks = marksIn(ctx);
  assert.equal(count.textContent, '1 of 3 matches', 'a fresh open starts from the first hit again');
  assert.ok((' ' + marks[0].className + ' ').includes(' search-current '));
});

test('no matches hides every exchange, says so plainly, and disables Prev / Next', () => {
  const ctx = boot();
  addRow(ctx, 'first', 'answer one');
  addRow(ctx, 'second', 'answer two');
  ctx.room.openSearch();
  const bar = ctx.room.searchBar();
  type(ctx, 'zzz-nothing');
  assert.equal(visibleRows(ctx).length, 0);
  assert.equal(marksIn(ctx).length, 0);
  assert.equal(bar.querySelector('.room-search-count').textContent, 'No matches');
  const buttons = bar.querySelectorAll('button');
  assert.ok(buttons[0].disabled && buttons[1].disabled);
  buttons[1].click();
  assert.equal(bar.querySelector('.room-search-count').textContent, 'No matches', 'Next is inert with no hits');
});

test('a query is literal text, not a pattern: regex characters match themselves', () => {
  const ctx = boot();
  addRow(ctx, 'price', 'It costs 5+ now; 555 is not the same.');
  addRow(ctx, 'pattern', 'Use a.b literally, not axb.');
  addRow(ctx, 'tags', 'Put <b>bold</b> in mind.');
  ctx.room.openSearch();

  type(ctx, '5+');
  assert.deepEqual(marksIn(ctx).map((m) => m.textContent), ['5+'], 'the plus is literal, not "one or more 5s"');
  assert.equal(visibleRows(ctx).length, 1);

  type(ctx, '(a.b)');
  assert.equal(marksIn(ctx).length, 0, 'parentheses are literal too');

  type(ctx, 'a.b');
  assert.deepEqual(marksIn(ctx).map((m) => m.textContent), ['a.b'], 'the dot does not match "axb"');

  type(ctx, '<b>');
  const tags = marksIn(ctx);
  assert.equal(tags.length, 1);
  assert.equal(tags[0].textContent, '<b>', 'markup-looking text stays text inside <mark>');
  assert.equal(tags[0].children.length, 0, 'no element was created from the query or the thread text');
});

test('words inside buttons and links are controls, not conversation, and are never marked', () => {
  const ctx = boot();
  const row = turnRow(ctx.doc, 'approve gateway restart?', 'Rover wants to restart the gateway.');
  const card = ctx.doc.el('div');
  card.className = 'approval-card';
  const btn = ctx.doc.el('button');
  btn.textContent = 'Approve gateway';
  const link = ctx.doc.el('a');
  link.textContent = 'gateway docs';
  card.appendChild(btn);
  card.appendChild(link);
  row.querySelector('.reply').appendChild(card);
  ctx.thread.appendChild(row);
  ctx.room.openSearch();
  type(ctx, 'gateway');
  const marks = marksIn(ctx);
  assert.equal(marks.length, 2, 'only the question and the sentence are marked');
  assert.equal(marks.some((m) => m.parentNode === btn || m.parentNode === link), false);
  assert.equal(btn.textContent, 'Approve gateway', 'button label is untouched');
  assert.equal(link.textContent, 'gateway docs', 'link text is untouched');
});

test('clearing the query puts every exchange back without closing the bar', () => {
  const ctx = boot();
  addRow(ctx, 'alpha', 'beta');
  addRow(ctx, 'gamma', 'delta');
  ctx.room.openSearch();
  const bar = ctx.room.searchBar();
  type(ctx, 'alpha');
  assert.equal(visibleRows(ctx).length, 1);
  type(ctx, '   ');
  assert.equal(visibleRows(ctx).length, 2, 'whitespace-only counts as an empty query');
  assert.equal(marksIn(ctx).length, 0);
  assert.equal(bar.querySelector('.room-search-count').textContent, '');
  assert.ok(bar.querySelectorAll('button')[0].disabled && bar.querySelectorAll('button')[1].disabled);
  assert.equal(bar.hidden, false, 'the bar stays open for a new query');
});

test('Esc or Close restores the thread exactly: no marks, one text node per run, rows and focus back', () => {
  const ctx = boot();
  const rows = [
    addRow(ctx, 'alpha first', 'alpha alpha in the answer', 'warm'),
    addRow(ctx, 'beta only', 'nothing'),
    addRow(ctx, 'gamma', 'alpha at the end')
  ];
  const beforeText = rows.map((r) => r.textContent);
  const beforeHtml = rows.map((r) => r.className);
  const beforeNodes = rows.map((r) => [r.querySelector('.said').childNodes.length, r.querySelector('.reply').childNodes.length]);

  ctx.room.openSearch();
  const bar = ctx.room.searchBar();
  const field = bar.querySelector('.room-search-field');
  type(ctx, 'alpha');
  assert.equal(marksIn(ctx).length, 4);
  assert.equal(visibleRows(ctx).length, 2);

  const esc = ctx.doc.fire(field, 'keydown', { key: 'Escape' });
  assert.equal(esc.defaultPrevented, true);
  assert.equal(esc.propagationStopped, true, 'Esc in the field never reaches the room handler that stops a turn');
  assert.equal(bar.hidden, true, 'the bar is hidden');
  assert.equal(field.value, '', 'the query is dropped');
  assert.equal(bar.querySelector('.room-search-count').textContent, '');
  assert.equal(marksIn(ctx).length, 0, 'no <mark> is left in the thread');
  assert.equal(visibleRows(ctx).length, 3, 'every row is visible again');
  assert.deepEqual(rows.map((r) => r.textContent), beforeText, 'the thread reads exactly as before');
  assert.deepEqual(rows.map((r) => r.className), beforeHtml, 'row classes are back to what they were (extra classes kept)');
  assert.deepEqual(rows.map((r) => [r.querySelector('.said').childNodes.length, r.querySelector('.reply').childNodes.length]),
    beforeNodes, 'split text nodes are merged back into one');
  assert.equal(ctx.doc.activeElement, ctx.sayInput, 'focus returns to the room line');

  ctx.room.openSearch();
  type(ctx, 'alpha');
  assert.equal(marksIn(ctx).length, 4, 'searching again after a close starts clean');
  bar.querySelector('.room-search-close').click();
  assert.equal(bar.hidden, true);
  assert.equal(marksIn(ctx).length, 0);
  assert.equal(visibleRows(ctx).length, 3);
});

test('a line mentioning the query inside nested markdown text is marked in place without touching structure', () => {
  const ctx = boot();
  const row = turnRow(ctx.doc, 'q', '');
  const reply = row.querySelector('.reply');
  const p = ctx.doc.el('p');
  p.appendChild(ctx.doc.createTextNode('Run '));
  const code = ctx.doc.el('code');
  code.textContent = 'gateway --status';
  p.appendChild(code);
  p.appendChild(ctx.doc.createTextNode(' and the gateway answers.'));
  reply.appendChild(p);
  const btn = ctx.doc.el('button');
  btn.textContent = 'Copy';
  row.appendChild(btn);
  ctx.thread.appendChild(row);

  ctx.room.openSearch();
  type(ctx, 'gateway');
  const marks = marksIn(ctx);
  assert.equal(marks.length, 2);
  assert.equal(marks[0].parentNode, code, 'the hit inside <code> is marked inside <code>');
  assert.equal(marks[1].parentNode, p);
  assert.equal(reply.querySelector('code').textContent, 'gateway --status', 'element structure is intact');
  assert.equal(row.querySelector('button').textContent, 'Copy', 'reply controls are untouched');
  ctx.room.closeSearch();
  assert.equal(reply.textContent, 'Run gateway --status and the gateway answers.');
  assert.equal(reply.querySelector('code').textContent, 'gateway --status');
  assert.equal(code.childNodes.length, 1, 'the code text is one node again');
  assert.equal(p.childNodes.length, 3, 'text, code, text: the original three children');
});

test('searchRefresh re-runs an open search after the thread changes, and is a no-op when closed', () => {
  const ctx = boot();
  addRow(ctx, 'alpha one', 'first');
  addRow(ctx, 'beta', 'second');
  ctx.room.openSearch();
  type(ctx, 'alpha');
  assert.equal(visibleRows(ctx).length, 1);
  const count = ctx.room.searchBar().querySelector('.room-search-count');
  assert.equal(count.textContent, '1 of 1 match');

  const fresh = addRow(ctx, 'new question', 'alpha just arrived');
  assert.equal(visibleRows(ctx).length, 2, 'before refresh the new row is simply visible');
  ctx.room.searchRefresh();
  const marks = marksIn(ctx);
  assert.equal(marks.length, 2, 'the new answer is marked too');
  assert.equal(visibleRows(ctx).length, 2);
  assert.equal(count.textContent, '1 of 2 matches');
  assert.equal(fresh.querySelector('.reply').querySelectorAll('mark.search-hit').length, 1);

  ctx.room.closeSearch();
  addRow(ctx, 'another', 'alpha again');
  assert.equal(ctx.room.searchRefresh(), undefined, 'closed search ignores refresh');
  assert.equal(marksIn(ctx).length, 0);
  assert.equal(visibleRows(ctx).length, 4, 'nothing is filtered while search is closed');
});

test('the search hooks are wired into the turn lifecycle, stop/abort, restore and first contact', () => {
  const sayStart = JS.indexOf('  function say(text) {');
  const stopStart = JS.indexOf('  function stop() {');
  const sayBody = JS.slice(sayStart, stopStart);
  assert.ok(sayBody.includes('live("turn_end", "answered from what is available here");\n      searchRefresh();'),
    'first-contact card refreshes an open search');
  assert.ok(sayBody.includes('answer(reply, plain(raw) || "Stopped.", raw ? null : "quiet");\n        searchRefresh();'),
    'a stopped turn refreshes after writing "Stopped."');
  assert.ok(sayBody.includes('settleNote(reply.parentNode);\n      /* A turn that ended while the find bar was open'),
    'a finished turn refreshes after the reply is final');
  assert.ok(sayBody.includes('doingEnd(work, "failed");\n      searchRefresh();'),
    'a failed turn refreshes too');
  const restoreAt = JS.indexOf('  function restore() {');
  const helloAt = JS.indexOf('  function hello() {');
  assert.ok(JS.slice(restoreAt, helloAt).includes('searchRefresh();'), 'stored conversation redraw refreshes an open search');
  assert.ok(JS.includes('window.addEventListener("DOMContentLoaded", function () {\n    wireTheme();\n    installSearchDoor();'));
});

test('the search bar, door and helpers are exposed on the test contract', () => {
  const ctx = boot();
  for (const fn of ['openSearch', 'closeSearch', 'searchRun', 'searchStep', 'searchRefresh', 'searchBar', 'installSearchDoor']) {
    assert.equal(typeof ctx.room[fn], 'function', fn + ' is exposed');
  }
});

test('the header Search door is built by script out of the Tab walk and opens the bar on click', () => {
  const ctx = boot();
  const { room, doc, nav, theme } = ctx;
  const door = room.installSearchDoor();
  assert.ok(door);
  assert.equal(door.id, 'roomSearchDoor');
  assert.equal(door.tagName, 'BUTTON');
  assert.equal(door.type, 'button');
  assert.equal(door.textContent, 'Search');
  assert.equal(door.getAttribute('tabindex'), '-1', 'out of the pinned header tab walk; Ctrl+F is the keyboard path');
  assert.ok(door.title.includes('Ctrl+F'));
  assert.equal(nav.childNodes[0], door, 'the door sits first in the header nav');
  assert.equal(nav.childNodes[1], theme);
  assert.equal(room.installSearchDoor(), null, 'a second call never adds a second door');
  assert.equal(nav.querySelectorAll('#roomSearchDoor').length, 1);

  door.click();
  const bar = doc.querySelector('.room-search');
  assert.ok(bar && bar.hidden === false, 'clicking Search opens the find bar');
  assert.equal(doc.activeElement, bar.querySelector('.room-search-field'));
});

test('Ctrl+F / Cmd+F opens the find bar and takes over the browser find; Esc closes search before stopping a turn', () => {
  const start = JS.indexOf('window.addEventListener("keydown", function (e) {', JS.indexOf('window.addEventListener("DOMContentLoaded"'));
  assert.ok(start !== -1, 'the room keydown handler exists');
  let depth = 0;
  let end = -1;
  for (let i = JS.indexOf('{', start); i < JS.length; i += 1) {
    if (JS[i] === '{') depth += 1;
    else if (JS[i] === '}') {
      depth -= 1;
      if (depth === 0) { end = i + 1; break; }
    }
  }
  const handlerSrc = 'window.addEventListener("keydown", ' + JS.slice(JS.indexOf('function (e)', start), end) + ');';

  const calls = [];
  const state = { paletteOpen: false, systemsOpen: false, finderOpen: false, busy: true };
  const palette = { classList: { contains: () => state.paletteOpen } };
  const systems = { get open() { return state.systemsOpen; } };
  const sandbox = {
    window: { addEventListener(type, fn) { sandbox.handler = fn; } },
    $: (sel) => ({
      '#palette': palette,
      '#systems': systems,
      '#briefCard': { hidden: true },
      '#say': { focus() { calls.push('say.focus'); } }
    }[sel] || null),
    showPalette: (on) => { state.paletteOpen = !!on; calls.push('palette:' + !!on); },
    openSearch: () => { state.finderOpen = true; calls.push('openSearch'); },
    closeSearch: () => { state.finderOpen = false; calls.push('closeSearch'); },
    dismissBrief: () => calls.push('dismissBrief'),
    closeSystems: () => calls.push('closeSystems'),
    stop: () => calls.push('stop'),
    get busy() { return state.busy; }
  };
  Object.defineProperty(sandbox, 'finder', { get() { return { open: state.finderOpen }; } });
  vm.createContext(sandbox);
  vm.runInContext(handlerSrc, sandbox);

  const press = (key, mods) => {
    const e = Object.assign({
      key, ctrlKey: false, metaKey: false, altKey: false, shiftKey: false, target: {},
      preventDefault() { e.defaultPrevented = true; }
    }, mods || {});
    sandbox.handler(e);
    return e;
  };

  calls.length = 0;
  let e = press('f', { ctrlKey: true });
  assert.equal(e.defaultPrevented, true, 'Ctrl+F is taken over from the browser find');
  assert.deepEqual(calls, ['openSearch']);

  calls.length = 0;
  e = press('F', { metaKey: true });
  assert.equal(e.defaultPrevented, true, 'Cmd+F on a Mac does the same');
  assert.deepEqual(calls, ['openSearch']);

  calls.length = 0;
  state.paletteOpen = true;
  e = press('f', { ctrlKey: true });
  assert.equal(e.defaultPrevented, true);
  assert.deepEqual(calls, ['palette:false', 'openSearch'], 'an open palette steps aside for the find bar');
  state.paletteOpen = false;

  calls.length = 0;
  state.systemsOpen = true;
  e = press('f', { ctrlKey: true });
  assert.ok(!e.defaultPrevented, 'with the Diagnostics dialog open the browser find is left alone');
  assert.deepEqual(calls, []);
  state.systemsOpen = false;

  calls.length = 0;
  state.finderOpen = true;
  e = press('Escape');
  assert.equal(e.defaultPrevented, true);
  assert.deepEqual(calls, ['closeSearch'], 'Esc closes the find bar and does NOT stop the running turn');

  calls.length = 0;
  state.finderOpen = false;
  e = press('Escape');
  assert.deepEqual(calls, ['stop'], 'with search closed Esc still stops the running turn as before');

  calls.length = 0;
  state.finderOpen = true;
  e = press('f', { ctrlKey: true, altKey: true });
  assert.ok(!e.defaultPrevented && calls.length === 0, 'Ctrl+Alt+F and other modified keys are not hijacked');
});

test('/new closes the find bar and drops hits that point at detached rows', () => {
  const ctx = boot();
  addRow(ctx, 'old gateway question', 'old gateway answer');
  ctx.room.openSearch();
  type(ctx, 'gateway');
  assert.equal(marksIn(ctx).length, 2);
  const bar = ctx.room.searchBar();
  const field = bar.querySelector('.room-search-field');
  const count = bar.querySelector('.room-search-count');
  const buttons = bar.querySelectorAll('button');
  assert.match(count.textContent, /of 2 matches/);

  assert.equal(ctx.room.startFreshConversation(), true);
  assert.equal(bar.hidden, true, 'the find bar closes with the old conversation');
  assert.equal(field.value, '', 'the old query is cleared');
  assert.equal(count.textContent, '', 'the stale match count is gone');
  assert.equal(buttons[0].disabled, true, 'Prev has nothing stale to step through');
  assert.equal(buttons[1].disabled, true);
  assert.equal(ctx.thread.querySelectorAll('.exchange').length, 0, 'old rows are gone');
  assert.equal(marksIn(ctx).length, 0, 'no marks remain in the fresh thread');
  ctx.room.searchStep(1);
  assert.equal(count.textContent, '', 'stepping cannot resurrect a detached hit');
  assert.equal(ctx.doc.activeElement, ctx.sayInput, 'focus lands on the fresh line');
});

test('/help keeps an open find bar current', () => {
  const ctx = boot();
  addRow(ctx, 'alpha', 'beta');
  ctx.room.openSearch();
  type(ctx, 'commands');
  assert.equal(marksIn(ctx).length, 0);
  assert.equal(visibleRows(ctx).length, 0);
  ctx.room.runSlash('/help');
  assert.ok(marksIn(ctx).length >= 1, 'the new help exchange is marked');
  assert.equal(visibleRows(ctx).length, 1, 'the old non-matching row stays hidden');
  const sayBody = JS.slice(JS.indexOf('  function say(text) {'), JS.indexOf('  function stop() {'));
  assert.ok(sayBody.includes('/* This turn also ends here: an open find bar must see its new row. */\n      searchRefresh();'),
    'the no-model turn also refreshes an open search');
});

test('Ctrl+P ignores AltGr combos and never opens an inert palette behind Diagnostics', () => {
  const start = JS.indexOf('window.addEventListener("keydown", function (e) {', JS.indexOf('window.addEventListener("DOMContentLoaded"'));
  let depth = 0;
  let end = -1;
  for (let i = JS.indexOf('{', start); i < JS.length; i += 1) {
    if (JS[i] === '{') depth += 1;
    else if (JS[i] === '}') { depth -= 1; if (depth === 0) { end = i + 1; break; } }
  }
  const handlerSrc = 'window.addEventListener("keydown", ' + JS.slice(JS.indexOf('function (e)', start), end) + ');';
  const calls = [];
  const state = { paletteOpen: false, systemsOpen: false };
  const sandbox = {
    window: { addEventListener(type, fn) { sandbox.handler = fn; } },
    $: (sel) => ({
      '#palette': { classList: { contains: () => state.paletteOpen } },
      '#systems': { get open() { return state.systemsOpen; } },
      '#briefCard': { hidden: true },
      '#say': { focus() { calls.push('say.focus'); } }
    }[sel] || null),
    showPalette: (on) => { state.paletteOpen = !!on; calls.push('palette:' + !!on); },
    openSearch: () => calls.push('openSearch'),
    closeSearch: () => {}, dismissBrief: () => {}, closeSystems: () => {}, stop: () => {},
    busy: false
  };
  Object.defineProperty(sandbox, 'finder', { get() { return { open: false }; } });
  vm.createContext(sandbox);
  vm.runInContext(handlerSrc, sandbox);
  const press = (key, mods) => {
    const e = Object.assign({
      key, ctrlKey: false, metaKey: false, altKey: false, shiftKey: false, target: {},
      preventDefault() { e.defaultPrevented = true; }
    }, mods || {});
    sandbox.handler(e);
    return e;
  };

  calls.length = 0;
  state.systemsOpen = true;
  let e = press('p', { ctrlKey: true });
  assert.ok(!e.defaultPrevented, 'with Diagnostics open Ctrl+P is not hijacked');
  assert.deepEqual(calls, []);
  state.systemsOpen = false;

  calls.length = 0;
  e = press('p', { ctrlKey: true, altKey: true });
  assert.ok(!e.defaultPrevented && calls.length === 0, 'Ctrl+Alt+P (AltGr) is left as typing');
  e = press('p', { metaKey: true, altKey: true });
  assert.ok(!e.defaultPrevented && calls.length === 0);

  calls.length = 0;
  e = press('P', { ctrlKey: true });
  assert.equal(e.defaultPrevented, true);
  assert.deepEqual(calls, ['palette:true']);
});

