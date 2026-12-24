'use strict';
/**
 * Memory tab: "What Rover remembers about you" (roadmap item 13)
 * -- source-level contract.
 *
 * The control room is classic browser scripts plus one HTML file, so these
 * checks read the shipped files and pin the promises that matter: the card
 * sits at the top of the Memory tab, it fetches the gated summary route and
 * posts edits/pins through the shared client, it owns no timer, it keeps the
 * existing Memory tab content, and new copy stays plain (no pills, no mono
 * uppercase labels, sentence case).
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const STATIC = path.join(__dirname, '..', '..', 'gateway', 'static');
const HTML = fs.readFileSync(path.join(STATIC, '..', 'control.html'), 'utf8');
const ROOM_JS = fs.readFileSync(path.join(STATIC, 'control-room.js'), 'utf8');
const CSS = fs.readFileSync(path.join(STATIC, 'rover.css'), 'utf8');

test('the About-you card is the first card of the Memory tab and keeps what was there', () => {
  const memStart = HTML.indexOf('id="tab-memory"');
  assert.ok(memStart !== -1);
  const mem = HTML.slice(memStart, HTML.indexOf('<!-- ============ PRESENCE', memStart));
  const aboutAt = mem.indexOf('id="memoryAboutCard"');
  const summaryAt = mem.indexOf('id="memorySummaryCard"');
  const nowAt = mem.indexOf('id="memoryStatsRefresh"');
  const recallAt = mem.indexOf('id="memoryRecallQuery"');
  const skillsAt = mem.indexOf('id="skillList"');
  assert.ok(aboutAt !== -1 && summaryAt !== -1 && nowAt !== -1 && recallAt !== -1 && skillsAt !== -1);
  assert.ok(aboutAt < summaryAt && summaryAt < nowAt && nowAt < recallAt && recallAt < skillsAt,
    'About you, then pinned/recent, then the existing Memory now / Recall / Skill memory cards');
  assert.ok(mem.includes('What Rover remembers about you'));
  for (const id of ['memoryAboutInput', 'memoryAboutSave', 'memoryAboutCancel', 'memoryAboutNote',
    'memorySummaryCounts', 'memoryPinnedList', 'memoryRecentList', 'memorySummaryRefresh', 'memoryKpis', 'memoryIndexNote']) {
    assert.ok(mem.includes(`id="${id}"`), id);
  }
  assert.ok(mem.includes('<textarea id="memoryAboutInput"'));
  assert.ok(mem.includes('maxlength="2000"'));
  assert.ok(mem.includes('>Save</button>') && mem.includes('>Cancel</button>'));
  assert.ok(mem.includes('>Refresh</button>'));
  // The Memory tab body still has no nested <section> (tests split it on </section>).
  assert.ok(!mem.slice(0, mem.indexOf('<!-- ============ PRESENCE')).includes('<section'));
});

test('the 11 tabs stay intact and the Memory tab button is untouched', () => {
  assert.equal((HTML.match(/role="tab"/g) || []).length, 11);
  assert.ok(HTML.includes('id="tabbtn-memory"'));
  assert.ok(!/id="memoryAboutCard"[^>]*role="tab"/.test(HTML));
});

test('the tab talks to the gated summary / profile / pin routes through the shared client', () => {
  assert.ok(ROOM_JS.includes('"/memory/summary"'), 'summary fetch URL');
  assert.ok(ROOM_JS.includes('"/memory/profile"'), 'About-you save URL');
  assert.ok(ROOM_JS.includes('"/pin"'), 'pin route suffix');
  assert.ok(ROOM_JS.includes('getJSON("/memory2/stats"), getJSON("/memory/summary")'));
  assert.ok(ROOM_JS.includes('Promise.allSettled([getJSON("/memory2/stats"), getJSON("/memory/summary")])'));
  assert.ok(ROOM_JS.includes('function renderMemorySummary('));
  assert.ok(ROOM_JS.includes('function saveMemoryAbout('));
  assert.ok(ROOM_JS.includes('function cancelMemoryAbout('));
  assert.ok(ROOM_JS.includes('function toggleMemoryPin('));
  assert.ok(ROOM_JS.includes('function memoryItemHtml('));
  // Writes carry the token header when one is configured - never in the URL.
  assert.ok(ROOM_JS.includes('"X-Rover-Token": GW_TOKEN'));
  assert.ok(!ROOM_JS.slice(ROOM_JS.indexOf('function memoryJsonHeaders')).split('async function toggleMemoryPin')[0].includes('?token='));
  // Wiring: buttons and delegated pin clicks are bound at start-up.
  assert.ok(ROOM_JS.includes('$("#memoryAboutSave")?.addEventListener("click", saveMemoryAbout)'));
  assert.ok(ROOM_JS.includes('$("#memoryAboutCancel")?.addEventListener("click", cancelMemoryAbout)'));
  assert.ok(ROOM_JS.includes('$("#memorySummaryRefresh")?.addEventListener("click", refreshMemory)'));
  assert.ok(ROOM_JS.includes('closest("[data-memory-pin]")'));
  // Opening the tab still refreshes everything.
  assert.ok(ROOM_JS.includes('else if (name === "memory") refreshMemory();'));
});

test('no timer is added to the control room scripts', () => {
  assert.equal(ROOM_JS.split('setInterval(').length - 1, 0);
  const memorySection = ROOM_JS.slice(ROOM_JS.indexOf('// "What Rover remembers about you"'), ROOM_JS.indexOf('async function recallMemory'));
  assert.ok(memorySection.length > 0);
  assert.ok(!memorySection.includes('setInterval('));
  assert.ok(!memorySection.includes('setTimeout('));
});

test('the renderer shows plain rows with Pin / Unpin and escapes memory text', () => {
  const start = ROOM_JS.indexOf('function memoryItemHtml(');
  const end = ROOM_JS.indexOf('async function refreshMemory()');
  const block = ROOM_JS.slice(start, end);
  assert.ok(block.includes('const label = pinned ? "Unpin" : "Pin";'));
  assert.ok(block.includes('data-memory-pin="'));
  assert.ok(block.includes('data-pinned="'));
  assert.ok(block.includes('esc(String((m && m.content) || ""))'), 'memory text is escaped before innerHTML');
  assert.ok(block.includes('esc(String((m && m.kind) || "memory"))'));
  assert.ok(!block.includes('class="pill'), 'no pill badges in the new rows');
  assert.ok(!block.includes('class="tag"'), 'no tag chips in the new rows');
  assert.ok(block.includes('No pinned memories yet'));
  assert.ok(block.includes('No memories yet'));
  assert.ok(block.includes('Nothing saved yet'));
  assert.ok(block.includes('unavailable right now'), 'a failed summary is an honest line, not a crash');
  // Titles are sentence case, not shouty.
  const htmlStart = HTML.indexOf('id="memoryAboutCard"');
  const summaryStart = HTML.indexOf('id="memorySummaryCard"');
  const html = HTML.slice(htmlStart, HTML.indexOf('id="memoryStatsRefresh"', summaryStart));
  assert.ok(html.includes('<h2>What Rover remembers about you</h2>'));
  assert.ok(html.includes('<h2>Pinned and recent</h2>'));
  assert.ok(!/text-transform:\s*uppercase/.test(CSS.slice(CSS.indexOf('/* ============ memory: what Rover remembers about you ============ */'))));
});

test('the existing Memory tab behaviour is preserved', () => {
  assert.ok(ROOM_JS.includes('function renderMemoryStats('));
  assert.ok(ROOM_JS.includes('label: "memory stats", onRetryId: "memory"'));
  assert.ok(ROOM_JS.includes('"Recall index live: FTS5 "'));
  assert.ok(ROOM_JS.includes("No skills distilled yet"));
});
