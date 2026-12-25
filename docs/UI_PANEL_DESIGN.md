# ROVER UI — every panel, how it should look

Design spec for every surface a person can open: the 11 Control Room panels,
the Room, and the secondary surfaces.

Status (audited 2026-12-25 on the live gateway, read-only headless Edge,
1440x960; 0 console errors, no horizontal overflow on any panel):

- **Visual system**: done. One HOLO language, shared by Control Room and Room.
- **Per-panel written spec**: this document (there was only the environment
  direction in `FAIRY_JARVIS_CONTROL_ENVIRONMENT.md` and `JARVIS_FAIRY_ENVIRONMENT.md`).
- **Per-panel build**: all 11 panels + the Room exist and render with real data.
- **Open gaps**: data hygiene and two oversized panels (see section 6).

## 1. One visual language (HOLO)

From `gateway/static/nexus.css`; components live in `rover.css` (Control
Room), `companion.css` (Room), `hud.css` (living layer), `control.css`
(accessibility contract).

| Role | Token | Value |
| --- | --- | --- |
| Canvas | `--bg` / `--bg-deep` | `#040912` / `#02050b` deep-space void |
| Panels | `--surface`/`--surface-2`/`--surface-3` | `#0a1220` / `#0d1726` / `#122034` |
| Glass | `--glass` | `rgba(10, 18, 32, 0.66)` |
| Hairlines | `--line` / `--line-strong` | `rgba(139,187,255,0.10)` / `0.24` |
| Ink | `--ink` / `--ink-2` | `#e6f1ff` / `#bad0e8` |
| Accent | `--accent` | `#ececee` ice-cyan family (single accent) |
| Semantic | `--good` / `--warn` / `--bad` | `#3ddc97` / `#ffc86b` / `#ff6584`, quiet |
| Type | `--font` | Inter stack, 13.5px base, 10.5px HUD floor, tracked uppercase labels |
| Shape | `--radius` / `--radius-sm` | 16px / 11px |

Rules:

- Light is one ice-cyan family. Green/amber/coral only for state, never decor.
- Panels are glass with hairline edges; HUD readouts use mono.
- Motion is slow, dim and optional: everything respects
  `prefers-reduced-motion` and `.calm`.
- Untrusted/server text is escaped before it reaches the DOM; the Room
  markdown renderer builds nodes with `textContent`/`createTextNode` and never
  renders images from reply text.

## 2. Shell contract (Control Room, `/control`)

- **Topbar**: wordmark `ROVER` + "personal companion"; connection cluster
  (`aria-live="polite"`): state dot, state label (`Online`), link state
  (`live`), round-trip (`276 ms`); model pill (`Model · Auto`); status badge
  (`Healthy`); `Palette` (Ctrl+P); `Room`.
- **Left tabrail** (`role="tablist"`, 3 labelled groups, roving `tabindex`):

  | Group | Tabs (tab id -> label) |
  | --- | --- |
  | Today | `overview` -> Home, `approvals` -> Waiting for you |
  | Your work | `missions` -> Goals, `jobs` -> Running now, `agents` -> Helpers, `computer` -> Your computer |
  | Rover itself | `presence` -> Who Rover is, `memory` -> Memory, `capabilities` -> What it can do, `safety` -> Safety, `systems` -> Diagnostics |

  Each tab button has `aria-controls="tab-<id>"`; the matching
  `<section id="tab-<id>" role="tabpanel" aria-labelledby="tabbtn-<id>">` is
  the only visible panel.
- **Panel anatomy**: one panel reads top to bottom as cards. A card is a glass
  box with a title row (small tracked label, optional pill/meta on the right)
  and a body of KPI tiles, a table, a `form-grid`, or a `.note` empty state.
  Primary action is one filled button; everything else is ghost.
- **Palette** (`role="dialog"`, Ctrl+P): one search box, flat list of every
  surface and action; destinations must stay reachable even when a control is
  folded away.
- **Modal** (`role="dialog" aria-modal="true"`), **toasts**
  (`aria-live="polite"`), and folded `<details>` cards ("More surfaces",
  "For developers") keep raw tooling off the main reading path.

## 3. Control Room panels

### Home — `overview`

- **Job**: glanceable answer to "what is it doing, does it need me, is it safe".
- **Look**: 3-column card grid. `Rover` card: name, "Personal companion on
  this PC.", state pill (`READY`/`IDLE`), model line + `Change`, links to Room
  and Diagnostics. `Needs you` card: one actionable item with `Diagnose` /
  `Dismiss`, or "Nothing needs you right now / All systems ready". `Goal`
  card: state pill (`WORKING`/`IDLE`), goal title or "no active goal", helper
  line "Goal runs stream here as Rover works." `Activity`: live event feed,
  newest first, one line per event with time.
- **Live today**: 418px; 3 columns; feed shows job and model-catalog events;
  empty states clean. During boot, the model line can read "Model: none
  reachable" before discovery finishes and then switch to "Model: Auto, best
  available" (34 deployments) — see gap 4.

### Waiting for you — `approvals`

- **Job**: one door for anything asking permission: pending asks, scoped
  grants, and the request history.
- **Look**: `Pending` card with a table (request, goal, waiting, title,
  actions) or a quiet single-row empty state; `Create scoped approval grant`
  card with a form (prompt, tool, red lines, resources, purpose) and the
  active grants table (grant, tool, uses, purpose, created, expires,
  actions); request history below. Expired rows are dimmed and folded, never
  mixed with things that need a decision.
- **Live today**: 1525px. Pending shows its empty row. Eight expired
  `computer_task` rows from 2026-12-23 ("expired 20h ago") still show, and the
  grants table has nine `capability_activate` rows worded "0/inf never revoke"
  — see gap 1 and 2.

### Goals — `missions`

- **Job**: set a goal, watch it, read the report, see what Rover learned.
- **Look**: `New goal` form, `Goal list` table with status chips, a quiet
  count line when old/blocked goals are folded with an explicit
  `Show N old/blocked` button, `Goal report`, then the learning cards
  (`Rover learned`, `Lessons`, `Skills`, `Proposals`) and `Check the goal`.
- **Live today**: 1593px; the list shows "no active or recent goals in the
  last 7 days — 344 old/blocked hidden" — the right pattern; other panels
  should copy it.

### Running now — `jobs`

- **Job**: what is executing, replay a run, remote approvals.
- **Look**: `Jobs` table, or the single quiet line "Nothing is running right
  now."; `Replay` card with one run-id input and a timeline feed; `Remote
  approvals` card with its own empty line.
- **Live today**: 589px, all empty states clean. Reference for empty states.

### Helpers — `agents`

- **Job**: specialist helpers, the helper team, messages, provider keys.
- **Look**: `Helper team` card with one row per helper (role, model, state);
  `Add a helper` form; GPU card with a KPI tile; `Messages`; `API keys` shows
  presence/health only — the key itself is never printed.
- **Live today**: 784px, consistent.

### Your computer — `computer`

- **Job**: desktop-control status, recent tasks, run a task, system health.
- **Look**: `Status` KPI row (backend, screen, input capability), `Recent
  tasks` table (time, action, result, undo), `Run a task` form, `System
  health` and `Doctor` results.
- **Live today**: 995px; one recent task (`open notepad`), fine.

### Who Rover is — `presence`

- **Job**: Rover's own identity, check-ins, goals, and its Personal Space.
- **Look**: `Check-ins` card with schedule/state pill, `Identity` form
  (saved on this PC, with a saved note), `Goals`, `Personal Space` entry
  that opens the overlay. No secret fields.
- **Live today**: 749px; fine; Personal Space opens as an overlay.

### Memory — `memory`

- **Job**: what Rover remembers about you, why, and recall.
- **Look**: short "about" card; `Pinned and recent` (two columns); `Memory
  map` canvas with legend and a text fallback; `Memory now`; `Recall` search
  box with results; `How Rover learns` note.
- **Live today**: 2163px tall — tallest non-Safety panel; see gap 5.

### What it can do — `capabilities`

- **Job**: the honest tool/provider inventory and how to enable more.
- **Look**: `At a glance` KPI row (209 tools, 25 providers), `Capabilities`
  list grouped by area, `Set up a capability` form, `Local defense`.
- **Live today**: 1109px; fine.

### Safety — `safety`

- **Job**: the safety state, the red lines, what was undone, and the event
  timeline.
- **Look**: `Safety core` summary card (status, approvals pending/expired,
  blocked goals, Emergency stop state — one pill per fact, each linking
  somewhere that explains it); `Red-line policy` numbered table (11 rules,
  read-only); `Undo history` table (newest first, capped); `Safety Event
  Timeline` feed; `Reports & prompts`; `Hands-free voice`.
- **Live today**: 3447px tall, single 1544px card, `Safety core` reads
  "needs review", "blocked goals: 272" — see gap 3 and 5.

### Diagnostics — `systems`

- **Job**: usage, runtime checks, this PC, models; tools folded away.
- **Look**: `How you use Rover this week` usage report (day bars, KPI row);
  `Checks` groups as compact tables; `This PC`; `Models` (model-surface card
  with discovered deployments and telemetry). Below: folded `More surfaces`
  dock (System health, Capabilities, State, Models, Console, Personal Space,
  Routines, Devices, Focus, Learning), folded `For developers` (raw command),
  toasts.
- **Live today**: 1321px; reads as a settings page; fine.

## 4. Room — `/companion` (person-facing screen)

- **Header**: lowercase `rover`; model badge (name + `cloud`/`local`);
  `Control room` and `Diagnostics`; offline banner; one-line home notice.
- **Stage** (one screen, no tabs): optional morning/evening `brief` card
  (one card, Dismiss out of the Tab walk, Esc closes); `setup` card only when
  no model can answer; the `being` orb (`data-mood` idle/working/...); the
  `.turn` area with the thread (`role="log"`) and an optional Plan side card
  whose steps advance only on tool results.
- **Dock**: mic (`Hold to talk`, truthful disabled state with reason), `>`
  prefix, one text input, `Send`; status line under it. Exactly one `<input`
  on the page is a pinned contract.
- **Sheets**: `Diagnostics` dialog scrolls only its body so Close stays put;
  command palette dialog; Esc and backdrop close leave the Room unchanged.
- **Replies**: model replies render as Markdown (headings, bold/em, lists,
  nested lists, code, blockquote, links). Links get safe attributes; images
  are never emitted from reply text.
- **Live today**: clean; the only gap is brief content (gap 1/3).

## 5. Secondary surfaces

| Surface | Path | Look |
| --- | --- | --- |
| Presence overlay | `/presence/overlay` (+ `presence/app.css`, `app.js`) | Electron companion HUD: orb + status + quick voice, same HOLO voice |
| Mic self-test | `/static/mic-selftest.html` | developer diagnostic, not linked from the main UI |
| Room systems sheet | `companion.html#systems` | title + Close fixed, only body scrolls |

## 6. Open gaps (live evidence, 2026-12-25)

1. **Expired approvals stay loud.** `Waiting for you` lists 8 expired
   `computer_task` approval rows dated 2026-12-23; the Room brief says "8
   approvals waiting" while `Pending` says "no requests waiting". Should
   count only pending/unexpired asks; expired rows dimmed or folded.
2. **Blanket grants read as noise.** 9 `capability_activate` grants with
   0/inf uses, purpose "activate all cloned Anything skills", show as normal
   active grants. Should be summarised or flagged as never-expiring.
3. **"blocked goals: 272" without a path.** Safety core and the brief lead
   with 272 blocked goals; Goals already folds 344 old/blocked behind a
   button. Safety should say what they are and link to the filtered list.
4. **Transient "Model: none reachable" on Home.** Before the catalog resolves
   the Home card claims no model; after discovery it reads "Model: Auto, best
   available". Should show a loading state ("Checking models...") until the
   first catalog response, never a false empty claim.
5. **Two panels are very tall.** Safety 3447px (one 1544px card) and Memory
   2163px. Add anchor chips / collapsible sections (Red lines, Undo history,
   Timeline; Memory map, Recall, How it learns) so each panel opens with the
   summary above the fold.
6. **Safety core "needs review" is unexplained.** State it in one line with
   the reason and a button to the item that needs review.

## 7. Verification

- Read-only headless Edge against the live gateway at 1440x960: all 11 tabs
  render real data, active tab tracking works, `document.scrollWidth <=
  clientWidth` on every panel, 0 console errors.
- Pinned source counts stay intact in `gateway/control.html` (11 `role="tab"`,
  8 `role="region"`, 8 `</table>`, 4 `<link rel="stylesheet"`, 31 `<input`),
  `gateway/static/companion.html` (exactly 1 `<input`), and no `setInterval(`
  in `nexus.js` or `companion.js`.
- No live endpoint was mutated during the audit; no files outside this repo
  were changed.
