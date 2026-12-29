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
- **Audit leftovers**: the 13 follow-ups from the post-pass-2 audit are closed
  (section 6a).

## 1. One visual language (HOLO)

The HOLO//BRIDGE tokens live in `gateway/static/rover.css` (the single
source of truth; `nexus.css` loads the fonts); components live in `rover.css`
(Control Room), `companion.css` (Room), `hud.css` (living layer),
`control.css` (accessibility contract), and `presence/app.css` (overlay,
same values). The original black/plain-paper sheet earlier in `rover.css`
stays for structural rules only.

| Role | Token | Value |
| --- | --- | --- |
| Canvas | `--bg` / `--bg-deep` | `#030812` / `#01040a` deep-space void + starfield, grid, scanlines |
| Panels | `--surface`/`--surface-2`/`--surface-3` | `#071322` / `#0a1a2e` / `#0f2540` |
| Glass | `--glass` / `--holo-chip` | `rgba(6, 18, 34, 0.72)` / translucent cyan chip |
| Hairlines | `--line` / `--line-strong` | `rgba(56,189,248,0.16)` / `0.42` |
| Ink | `--ink` / `--ink-2` / `--muted` / `--dim` | `#e8f6ff` / `#a9cdea` / `#7ea6c7` / `#5f84a3` |
| Accent | `--accent` / `--accent-strong` / `--neon` / `--accent-ink` | `#22d3ee` / `#67e8f9` / `#2f7bff` / `#b6f4ff` |
| Semantic | `--good` / `--warn` / `--bad` / `--violet` | `#34e0a1` / `#ffc35c` / `#ff5d7a` / `#8b9bff`, quiet |
| Type | `--font-display` / `--mono` / `--font` | Oxanium, Share Tech Mono (readouts), Inter stack 13.5px base, 10.5px HUD floor |
| Shape | `--radius` / `--radius-sm` | 6px / 4px |

Rules:

- Light is one ice-cyan family. Green/amber/coral only for state, never decor.
- Panels are glass with hairline edges; HUD readouts use mono.
- Motion is slow, dim and optional: everything respects
  `prefers-reduced-motion` and `.calm`.
- Untrusted/server text is escaped before it reaches the DOM; the Room
  markdown renderer builds nodes with `textContent`/`createTextNode` and never
  renders images from reply text.

### 1a. HOLO//BRIDGE template layer (pass 1 + pass 2 complete, 2026-12-25)

A visual-only sheet applied inside `gateway/static/rover.css` (between the
old reduced-motion block and the phone block) reskins Home and the Room; pass 2
extended the same tokens to the other 10 tabs, and the pass-2 cleanup replaced
the remaining old palette values (usage report, memory graph, goal evidence,
toast, mobile tab rail) and the presence overlay with these tokens. Light
theme is the `:root[data-theme="light"]` override below.

| Role | Token | Value (dark) |
| --- | --- | --- |
| Canvas | `--bg` / `--bg-deep` | `#030812` / `#01040a` + fixed starfield, grid, scanlines |
| Surfaces | `--surface` / `--surface-2` / `--surface-3` | `#071322` / `#0a1a2e` / `#0f2540` |
| Glass | `--glass` / `--holo-chip` | `rgba(6,18,34,0.72)` / translucent cyan chip |
| Lines | `--line` / `--line-strong` | `rgba(56,189,248,0.16)` / `0.42` |
| Ink | `--ink` / `--ink-2` / `--muted` / `--dim` | `#e8f6ff` / `#a9cdea` / `#7ea6c7` / `#5f84a3` |
| Accent | `--accent` / `--accent-strong` / `--neon` | `#22d3ee` / `#67e8f9` / `#2f7bff` |
| Type | `--font-display` / `--mono` / `--font` | Oxanium (display), Share Tech Mono (readouts), Inter stack (body) |
| Shape | `--radius` / `--radius-sm` | 6px / 4px |

- Fonts are self-hosted (`gateway/static/fonts/`, SIL OFL 1.1, see
  `fonts/LICENSE.txt`) through `@font-face` at the top of `nexus.css` and an
  allow-listed `GET /static/fonts/{font_name}` route in `gateway.py`.
- Light theme: `:root[data-theme="light"]` overrides every token
  (bg `#dcebf7`, accent `#0e7490`, ink `#06182b`); the toggle (`#themeToggle`)
  sits in the Control Room topbar and first in the Room doors, stores
  `localStorage["rover-theme"]`, and an inline head script applies the saved
  or system theme before first paint (no timers).
- All layer animations (starfield drift, HUD ring, orb arcs, attention pulse)
  stop under `prefers-reduced-motion` and `.calm`.

## 2. Shell contract (Control Room, `/control`)

- **Topbar**: wordmark `ROVER` + "personal companion"; connection cluster
  (`aria-live="polite"`): state dot, state label (`Online`), link state
  (`live`), round-trip (`276 ms`); model pill (`Model · Auto`); status badge
  (`Healthy`); `Palette` (Ctrl+P); `Room`; `Light`/`Dark` theme toggle
  (in the topbar; label hidden under 760px, wordmark hidden under 480px).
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
- **Look (HOLO//BRIDGE pass 1)**: HUD band header (arc-reactor ring, kicker
  `ROVER // CONTROL ROOM`, name `Rover`, "Personal companion on this PC.",
  right-aligned status readout `#coreState` / `#coreNow` / `#coreDetail`),
  then one HUD strip (`Talk to Rover in the Room`, model line + `Change`,
  `Diagnostics`), then a two-column grid. `Needs you` card: actionable
  items with `Review` / `Dismiss` / `Never show`, or "Nothing needs you
  right now / All systems ready". A pending approval item carries up to 3
  compact request rows with `Approve` (30 minutes, one use, retried once) and
  `Deny`, resolved in place via `/permissions/pending/resolve`. `Dismiss`
  hides the item in this browser (capped 50-entry history); `Never show`
  hides it permanently in this browser (separate unbounded key). Approvals and
  the emergency stop cannot be dismissed. More than 8 visible items collapse
  behind a quiet `.attention-more` row ("+N more" / `Show all` /
  `Show fewer`), which is never an `.attention-item`. While anything is
  listed the card is the full-width lead of Home (`.today-grid.needs-lead`,
  warning left edge, status "1 item needs you"); once the last item is dismissed
  or resolved it returns to the left column. The kernel refreshes on dashboard
  bus events (debounced) instead of polling every 2.5 s; a 30 s `RoverBus`
  fallback covers a dropped socket. `Goal` card: state pill (`WORKING`/`IDLE`), goal title or "no
  active goal", helper line "Goal runs stream here as Rover works."
  `Activity`: live event feed, newest first, one line per event with time.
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
  mixed with things that need a decision. Each unexpired pending row offers
  four choices: `allow once` (this exact action, one use, 30 minutes),
  `allow 1 hour` (this tool and scope, reusable for an hour), `allow always`
  (this tool and scope, no expiry, until revoked) and `deny`; an expired row
  keeps only `dismiss`. The grant form asks for minutes (default 60) and uses
  (default 1); a never-expiring grant needs `always: true` / `--always`.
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
  A running goal carries `pause` (stops after the step already running; the
  goal becomes `paused`, stays in the default list and offers `resume`).
- **Live today**: 1593px; the list shows "no active or recent goals in the
  last 7 days — 344 old/blocked hidden" — the right pattern; other panels
  should copy it.

### Running now — `jobs`

- **Job**: what is executing, replay a run, remote approvals.
- **Look**: `Jobs` table, or the single quiet line "Nothing is running right
  now."; `Replay` card with one run-id input and a timeline feed; `Remote
  approvals` card with its own empty line. An active row prints why it is
  still waiting under its status, from real queue fields only:
  `queued - waiting for a free worker`, `retrying in Ns - attempt a/b
  failed: <error>` (from `next_run_at`), `working for Ns`.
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

- **Header**: `ROVER` wordmark with orb mark; model badge (name +
  `cloud`/`local`); `Light`/`Dark` theme toggle, `Control room` and
  `Diagnostics` (wraps to a second line under 760px); offline banner; one-line
  home notice. Keyboard walk: skip link, theme toggle, Control room,
  Diagnostics, then the dock.
- **Stage** (one screen, no tabs): optional morning/evening `brief` card
  (one card, Dismiss out of the Tab walk, Esc closes); `setup` card only when
  no model can answer; the `being` orb (cyan core, two orbiting arcs, two
  rings, wings and four sparks; `data-mood` idle/working/...); the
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
| Presence overlay | `/presence/overlay` (+ `presence/app.css`, `app.js`) | Electron companion HUD: orb + status + quick voice, HOLO palette (`--ice #22d3ee`, glass `rgba(6,18,34,0.72)`, Share Tech Mono labels, backdrop `#030812`, `theme-color #030812`); waiting/error label tone follows the current state, and the bubble shows the kernel `rationale` ("Waiting for you" / "Error") when no `say` is active |
| Mic self-test | `/static/mic-selftest.html` | developer diagnostic, not linked from the main UI |
| Room systems sheet | `companion.html#systems` | title + Close fixed, only body scrolls |

## 6. Gaps found 2026-12-25 and their resolution

All six were fixed and verified by execution (live gateway + headless Edge);
the original finding is kept so the reasoning stays readable.

1. **Expired approvals stay loud — fixed.** `core/usage_report.py` counts
   expired pending asks in a new `approvals.expired` key and leaves them out
   of `pending` and the oldest-age figure; `core/brief.py` therefore stops
   leading with them. `Waiting for you` renders expired rows dimmed
   (`tr.row-expired`) and folded behind a `Show N expired` button
   (`#pendingShowExpired`, `aria-expanded`); the toggle flips the already
   rendered rows in place so it reacts even while the page is still loading,
   then refreshes in the background. Live: `approvals: 0 · 8 expired`,
   usage report `pending 0 / expired 8`, brief has no approval line.
2. **Blanket grants read as noise — fixed.** `#grantSummary` states how many
   active grants never expire and have no use limit; each such row carries a
   `never-expiring` tag. Live: "9 of 9 active grants never expire and have no
   use limit — revoke any you no longer need."
3. **"blocked goals: 272" without a path — fixed.** `_goal_lines` in
   `core/brief.py` only counts blocked goals as actionable when they are
   recent (7 days), wait on a still-pending unexpired approval request, or
   have no readable timestamp; the brief no longer leads with the stale
   backlog. The Goals tab keeps the raw total on the pill but stores the
   actionable count in `dataset.actionable`, applying the same rule: it
   checks `/permissions/pending` (cached briefly) so a blocked goal whose
   approval was denied, expired or is missing no longer counts as waiting;
   Safety shows "blocked goals needing review" and its `Open Goals` button
   jumps to the `blocked` filter (one fetch). Failed counts read as `?` /
   "needs review", never a calm zero. Live: 272 blocked, 0 actionable;
   Safety reads `safety core: clear`.
4. **Transient "Model: none reachable" on Home — fixed.** The Home model
   line now reads "Checking models…" until the first catalog answer. Live
   boot log: `checking… → Checking models… → Auto, best available`.
5. **Two panels are very tall - fixed by navigation + caps.** Safety and
   Memory page-heads carry jump chips (6 and 7) that scroll to each card
   with a scroll margin so sticky chrome (topbar, mobile tab strip) never
   covers the heading; Safety/Memory inner scrollers cap at 420px (tables)
   and 320px (feeds); the Safety core also links straight to approvals /
   filtered goals. The panels themselves still run ~2100px on the live data
   because they hold many cards; further collapsing was deferred.
6. **Safety core "needs review" is unexplained — fixed.** `#safetyReason`
   spells out brake / approvals waiting / recent blocked / older archived
   goals, or "Nothing needs review right now."; buttons `Review approvals`
   and `Open Goals` (blocked filter) sit in the Safety core card. The card's
   `#jarvisSafetyCore` KPI strip now exists (brake / pending approvals /
   blocked goals needing review / capabilities), with the raw count pills
   kept below it.

### Top three follow-ups shipped 2026-12-25

7. **Approval cards lock people into unlimited grants — fixed.** Resolving a
   pending approval takes an explicit `grant_mode`: `once` keeps the exact
   `args_digest`, one use, a 30-minute expiry (or the ttl passed); `hour`
   drops the digest so the grant matches the tool/scope, unlimited uses for 60
   minutes; `always` is scope-matched with no expiry and no use limit. An
   unknown mode is refused before the request changes state, and the legacy
   no-mode resolve still produces the bounded 30-minute / one-use grant.
   Inline cards in Room and the companion page send `ttl_minutes: 30,
   max_uses: 1`; the dashboard, Room and companion all request bounded grants.
   `POST /permissions/approve` and `rover perms approve` now default to 60
   minutes and one use; `always: true` (which forces no expiry and no use
   limit even if ttl/uses were passed) or `--always` is the only way to mint an
   unlimited grant from those surfaces. `rover perms resolve` gained
   `--grant-mode once|hour|always`.
8. **Home buried the thing that needs a person — fixed.** `#needsYouCard`
   (class `needs-you`) becomes the single full-width lead of `.today-grid`
   whenever it has attention items; `syncAttentionLead` in `nexus.js` toggles
   `has-attention` on the card and `needs-lead` on the grid after every
   render, dismiss and kernel failure. Live: `today-grid needs-lead` with
   "1 item needs you".
9. **Running goals could not be paused; running jobs did not say why they wait
   — fixed.** `MissionState.PAUSED` is resumable and never terminal.
   `pause_mission` refuses unknown, terminal (completed/cancelled), failed and
   blocked goals with a clear message and is idempotent on an already-paused
   goal; `POST /missions/{id}/pause` answers 200 / 409 (exists on ValueError)
   / 404 (missing). A pause is cooperative: the step already running finishes,
   `_call_executor` makes later nodes do no work, and the loop stops right
   after `execute_dag` with state `paused` and no `finished_at`; `resume`
   clears the flag and resets blocked/failed nodes to ready. Goals keeps
   paused goals in the default list, offers `pause` on running rows and
   `resume` on paused ones, and "Resume blocked" never touches paused goals.
   The queue now records `next_run_at` while a retry waits (cleared on start
   and finalize) and `Job.brief()` exposes it; the jobs table prints the wait
   reason line (`.job-wait`).

**Known residual (found during the live audit):** on a cold page load the
model catalog probe and engine status can hold the browser's few
connections for ~8s, so background refreshes queue behind them. The new
expired toggle and jump chips respond without waiting on that; other panels
still fill in once the probes finish.

### UI audit leftovers closed 2026-12-27

The 13 items from the post-pass-2 audit, each pinned by tests:

1. **Approvals from Home.** `PresenceKernel.attention()` attaches a compact
   `requests` list (`id/title/tool/summary`, max 20) to the pending-approvals
   item; Home renders up to 3 `.att-request` rows with `Approve` / `Deny`
   posting `/permissions/pending/resolve` (`ttl_minutes 30`, `max_uses 1`,
   `retry` on approve) and refreshes the kernel.
2. **Overlay says why it is waiting.** The presence renderer stores
   `snapshot.rationale`; with no active `say`, `waiting` and `error` states
   show it in the bubble ("Waiting for you" / "Error"). A live say still wins.
3. **Needs-you overflow.** Dismissed keys are filtered before the 8-row cap;
   the rest collapse behind a quiet `.attention-more` row (+N more, Show all /
   Show fewer) that is not an `.attention-item`.
4. **Dismiss vs Never show.** `Dismiss` keeps the capped 50-entry
   `rover_attention_dismissed_v1` history; `Never show` writes the separate
   permanent `rover_attention_forgotten_v1` key, and `attentionDismissed()`
   returns both.
5. **Event-driven kernel refresh.** `nexus.js` opens its own
   `/dashboard/events` socket and debounces one kernel refresh (350 ms) on
   permission/job/task/PC-monitor/notice/turn/emergency events and relevant
   presence changes; reconnect backs off 2 s → 30 s; the `RoverBus` fallback
   is 30 s instead of 2.5 s.
6. **Computer KPIs tell the truth.** `computerKpis(st)` reads `task_stats`,
   `recording` (object or bool) and `monitor`, and adds recording and
   `PC watch` tiles.
7. **Telemetry details.** `tmDetail` now describes `pc_monitor`
   (observation / alert / suggestion / started / stopped / fallback) and
   `rover_notice` like the Room feed.
8. **Companion focus ring.** `.mic:focus-visible` and `.call:focus-visible`
   use the cyan HOLO ring instead of neutral gray.
9. **Overlay palette.** `presence/app.css` uses the HOLO tokens and backdrop;
   `presence/index.html` carries `theme-color #030812`.
10. **This document** now lists the HOLO tokens in section 1, marks pass 2
    complete, and describes the Home card and overlay as built.
11. **Incremental Room feed.** `room-live.js` paints the activity feed by
    keyed event id (fallback rebuild where `insertBefore` is absent), so an
    incoming event prepends one row instead of rebuilding the list.
12. **Pass-2 token cleanup.** Usage report, memory graph, goal evidence,
    toast and the phone tab rail use tokens (no leftover gray/purple); new
    CSS covers `.att-requests`, `.att-request` and `.attention-more`.
13. **Goals wording in the Room.** `companion.html` live rail says Goals
    (aria-label, empty state, link text) while the href stays
    `/control?tab=missions`.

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
- 2026-12-25 post-fix audit (headless Edge 1440x960 and 390x844, live
  gateway): all 11 tabs render real data, 0 console errors / failed requests,
  0 horizontal overflow on desktop and mobile; companions page 1 `<input`;
  pins intact (11 tabs, 2 `tabindex="0"`, 8 regions, 8 tables, 4 stylesheets,
  31 inputs). Tests: 170 JS tests pass; `tests -q --ignore=tests/eval
  --ignore=tests/browser` plus approval/brief/usage contract suites pass.
  The usage report detail lives behind the `Full weekly report` disclosure;
  opened, its `Waiting for you` block reads "Nothing waiting." followed by
  "8 expired requests can no longer be approved."
- 2026-12-25 follow-up verification (after gateway restart, new pid):
  read-only headless Edge at 1440x960 — Home shows `card needs-you
  has-attention` inside `today-grid needs-lead`, status "1 item needs you";
  Waiting for you lists 8 expired rows folded behind `Show 8 expired`, and
  expanded every row carries only `dismiss` (0 approve buttons, 0 console
  errors, 0 failed requests, 0 horizontal overflow); pins intact (11 tabs,
  2 `tabindex="0"`, 8 regions, 8 tables, 4 stylesheets, 31 inputs). The
  served `control-room.js` carries the three `data-pending-mode` choices,
  `data-mission-pause` and `jobWaitReason`; served `rover.css` carries
  `.job-wait` and `.today-grid.needs-lead`. Live data had no unexpired
  pending approval, no running goal and no active job, so the three-choice
  buttons, `pause` button and wait-reason line could not be observed on live
  rows — they are covered by the JS tests (DOM stub) and the Python route
  and engine tests instead. Tests: 174 JS tests pass; new
  `tests/test_approval_choices.py` (18) and `tests/test_mission_pause.py` (6)
  pass; regression subset (approvals, missions, queue, realtime, control-room
  UX, JS client, dashboard, nexus, CLI) 250 passed / 2 skipped and 239 passed.
  No live endpoint was mutated.

- 2026-12-25 HOLO//BRIDGE pass 1 (Home + Room only; rest of the tabs not yet
  reskinned). New font route `GET /static/fonts/{name}` allow-lists the two
  woff2 files (200 `font/woff2`, 14044 + 13500 B; `LICENSE.txt`, other names
  and path traversal 404); gateway restarted via the scheduled task and
  `/healthz` 200. Read-only headless Edge on the live gateway at 1440x960 and
  390x844: both fonts loaded (`document.fonts.check` true), 0 console errors,
  0 exceptions, 0 failed requests, 0 non-GET requests; `#themeToggle` switches
  dark <-> light, stores `rover-theme`, survives reload, label/aria flip, and
  the light Room renders light top bar and dock; Home and Room have no
  horizontal overflow at 360/390/480/600/768/900/1024/1280/1440 (nothing past
  the right edge; mobile topbar hides the `Ctrl P` hint and theme label, the
  Room top bar wraps its doors). Focus order starts skip link -> theme toggle
  -> Control room -> Diagnostics. Tests: 174 JS tests pass; pytest subsets
  `test_home_essentials` (stale literal card count replaced with a class
  regex), `test_mobile_layout`, `test_learned_ui`, `test_nexus_visual_contract`
  20 passed; 98 passed (control-room UX, bugfixes, approval choices, dashboard
  approval card, nexus command center/conversation, routines, personal space,
  scheduler contract, dynamic model selection, command answer loop, quick
  wins); 153 passed (first-run onboarding, jarvis control plane, human round
  4/5, voice live, home migration outcomes, usage report). Browser pytest was
  not run locally (no Chromium); `tests/browser/test_room.py` `FOCUS_ORDER`
  updated for the theme toggle. No live endpoint was mutated.

- 2026-12-25 Room live rail, shared Rover browser and Always allow. Room
  (`/companion`) gains a right-hand live rail (desktop >=1081px: 372px sticky
  column, stage/dock keep 1fr; phone: stacked under the dock) with NOW (pill +
  one-line doing + queue/computer/browser facts), WAITING FOR YOU (hidden at
  zero), GOALS (open count + newest rows from `GET /missions/summary?limit=4`,
  slim rows, 1.2 KB, 0.08 s), ACTIVITY (event feed from
  `GET /events/recent` + WS `/dashboard/events`, dedup by id, capped at 30
  rows) and BROWSER (state pill, line and the embedded `/browse?embed=1`
  iframe, tabindex -1 so the tab walk is not trapped; height posted by the
  child, clamped 96-560 px). `/browse` is one shared `BrowserSession`
  (`core/browser_session.py`, daemon thread + queue, lazy Playwright, Edge
  then Chrome) used by both the page and the agent's `tools/browser.py`;
  routes `GET /browser/status|frame`, `POST /browser/open|action|close`
  behind the normal gateway gate. Back/Forward follow the session's own
  history: no-op at the ends (never about:blank), and the recorded neighbour
  is opened directly if the browser lands elsewhere. Approval card gains
  `Always allow` (`grant_mode: "always"`, no ttl/max; red lines and the red
  zone are still refused by `core/approval.py`; revocable in the Control
  room). Verified: `node --test tests/js/*.test.js` 181 pass (incl. new
  `live-rail.test.js`); new `tests/test_rover_browser.py` 32 pass; isolated
  pytest subset 126 passed. Live headless Edge run on the gateway (1440x960
  and 390x844): 0 console errors, 0 failed requests, no horizontal overflow;
  rail 372x960 sticky, phone rail below the dock with 32 px links; theme
  toggle light/dark; `/browse` opens example.com (blob frame 1280x800),
  controls settle enabled, Back at the first page is a no-op, close returns
  to start and `/browser/status` reports open false; Room shows CLOSED ->
  OPEN "Example Domain" and back to CLOSED; tab walk tail `go ->
  openBrowserLink -> liveApprovalsLink -> liveGoalsLink -> skipToInput`.
  `tests/browser/test_room.py` itself was not run (no bundled Chromium);
  its `FOCUS_ORDER` was updated by hand. No live endpoint was mutated.

- 2026-12-25 Room chat shows what Rover is doing. Each exchange in
  `/companion` now carries a hidden `.doing` block between the ask and the
  reply, filled live from the same SSE stream: a one-line live status
  (`.doing-now`, "thinking" / "using <tool>" / "step 2 of 3 - <goal>" /
  "writing the answer" / "waiting for your approval") and a plain list of
  what happened (plan steps ticked with the same honest words as the goal
  panel, each tool call with up to two short argument hints and its outcome
  and time, approvals and go-ahead waits, "more tools", run errors). A plain
  one-step answer folds the block away when the turn ends; a waiting
  approval keeps its line; a stopped or failed turn hides the live line and
  keeps the list. While no turn is running, a thread-level `.thread-now`
  line (first in the DOM, ordered last visually) says when Rover is working
  in the background (jobs, computer task, busy browser, waiting approval),
  fed by a new `RoverLive.onNow` hook in `room-live.js` (the timer,
  export literal and text-only rule are unchanged). The block is
  textContent only - no buttons, no focusables, no new `setInterval`, no
  new `#thread` children, no `.plan-step` / `.receipt` / `.card-inline`
  classes. CSS uses the existing tokens (`--good/--bad/--warn/--muted/--dim`),
  so light theme follows. Verified: `node --test tests/js/*.test.js` 192
  pass (new `chat-activity.test.js`, 11 tests); isolated pytest subset
  (rover browser, first-run onboarding, home essentials, approval choices,
  gateway loopback auth, phase13 multimodal, JS client) 126 passed;
  `node --check` on both JS files. Live headless Edge run on the running
  gateway (1440x960 and 390x844, fake SSE stream injected via a `fetch`
  override, read-only on the gateway): 0 console errors, 0 exceptions, 0
  failed requests, no horizontal overflow on desktop or phone. Observed in
  the room: a turn with a plan and two tools went thinking -> "step 1 of 2 -
  write notes.md" -> "using write_file" -> "done - 840 ms" -> "step 2 of 2 -
  check it" -> "checking the result" -> "writing the answer" -> done (block
  kept, `data-state="done"`, 1 verified receipt, 0 new cards); a plain turn
  hid the block again; an approval turn showed the waiting row and kept
  "waiting for your approval" after the stream closed; `.thread-now`
  appeared with a fake background job, was hidden when the job cleared and
  while a turn was active, and sat visually below the newest exchange; at
  390 px the block fits the thread width. Light theme checked too:
  `themeToggle` flips to light, the block keeps dark ink on the light card
  (live line rgb(11, 79, 102), rows rgb(29, 58, 85)) and the same step/tool
  rows, 0 console errors, no overflow. No raw status words in the page
  text. The tab walk on a warm gateway can include the pre-existing
  scrollable `#liveFeed` (rail list, `overflow-y: auto`) between `go` and
  `openBrowserLink`; the new markup adds no focusable element, and
  `FOCUS_ORDER` in `tests/browser/test_room.py` was left as shipped (the
  browser suite was not run locally - no bundled Chromium).

- 2026-12-25 Full-access (OS agent) mode. New opt-in setting `full_access`
  (`ROVER_FULL_ACCESS`, default off) lets the owner run Rover with their own
  permissions on the machine. Flag off keeps every existing gate byte-identical
  (regression batches: 286 passed / 9 skipped and 163 passed, flag off). Flag
  on: `permissions.check` allows with `full_access: True` (classifier still
  reports honest risk for audit, no approval card is created); safety policy
  and autonomy preflight return green/READY; tool registry skips the preview
  gate, the undo-inventory/acknowledgement gate and runs a mutation when the
  undo journal is unavailable; `shell_execute` and `Sandbox.run` execute
  directly on the host (inherited env, no dangerous-pattern screen, no jail;
  audit lines carry `full_access: True`; `/sandbox/status` reports
  `backend: "host"`); desktop policy/controller skip the approval, inventory
  and high-risk gates and allow typing without a declared focus target;
  remote-turn pointer and `rover_state` local-only refusals are skipped;
  web security allows private/internal hosts, blocked ports and URL
  credentials; pentest target/scope guards allow any target; local scan
  missions start unblocked; self-edit and evolution protected-path lists stop
  protecting; `/navigator/fetch` allows local URLs; the presence-overlay
  pointer policy is skipped; `require_local_pointer` allows a LAN peer (token
  policy still applies); security diagnostics report full-access mode honestly
  instead of failing SSRF assertions. Emergency stop stays live everywhere
  (permission check, desktop brake, preflight, controller). Verified: new
  `tests/test_full_access.py` 26 passed; flag-off regression batches 286
  passed / 9 skipped (config, red lines, approvals, desktop authority,
  acknowledgement, sandbox, undo inventory, dry-run, preflights, pointer,
  turn origin, emergency stop, web redirect, pentest guards, onboarding,
  boundary proof, execution guards) and 163 passed (self-edit, evolution,
  local defense, rover state, presence cursor, jarvis control plane, phase16);
  `node --test tests/js/*.test.js` 192 passed. Live gateway restarted with
  `ROVER_FULL_ACCESS=true` in the untracked `.env`: `/healthz` ok,
  `/sandbox/status` shows `full_access: true`, `backend: "host"`, and
  `POST /sandbox/run` with `echo rm -rf / && whoami` returned 200,
  `backend: "host"`, stdout `rm -rf /` + `my_pc\rishi`, audit line
  `full_access: True`. `tests/browser/test_room.py` and
  `test_room_thinking.py` were not run locally (no bundled Chromium).

- 2026-12-25 Full access keeps the safety red lines; every other non-red-line
  limit removed. `ROVER_FULL_ACCESS` no longer makes the classifier report
  green: `core/safety_policy.py::assess_tool_action` runs identically in both
  modes (and its destructive-pattern regex was fixed so `rm -rf /`,
  `rm -rf /*`, `rm -fr / --no-preserve-root` classify red). Under full access
  `permissions.check` and the desktop controller's `_gate` deny red-zone
  actions (`red_line_blocked: True` on the permission audit; controller reason
  `red-line action blocked: ...`) while still allowing yellow/green actions
  without an approval card, and emergency stop stays first. Autonomy preflight
  reports `BLOCKED_BY_RED_LINE` for red goals and READY for the rest;
  `EvolutionPolicy` stops protecting paths but still denies red-line content
  (control bypass etc.). Remaining non-red-line limits patched: browser
  `normalize_url` accepts non-http(s) schemes (`file:`, `about:`, `data:`,
  `javascript:`, ...) and `_act_key` skips the key whitelist; `select_tools`
  offers the full catalog (no `expand_tools` guesswork); `WebSessionManager`
  skips blocked domains (per-session domain pinning kept); `ToolRunner`
  allowed-tool whitelist and Android op allowlist/consent gate bypassed (Android
  unknown op still rejected). Verified: `tests/test_full_access.py` 31 passed;
  regression batch 450 passed / 10 skipped (config, red lines, approvals,
  desktop authority, acknowledgement, sandbox, undo inventory, dry-run,
  preflights, pointer, turn origin, emergency stop, web redirect, pentest
  guards, onboarding, boundary proof, execution guards, rover browser,
  tool select, web sessions, web gateway, android, evolution, self-edit,
  phase16); `node --test tests/js/*.test.js` 192 passed. Unchecked:
  `tests/browser/test_room.py`, `test_room_thinking.py` (no bundled Chromium).

- 2026-12-25 Full access: Rover actually sees the PC on every turn. The Room
  chat's tool-less "fast turn" (`core/fast_turn.py`, FAIRY prompt: "You have no
  tools and cannot see their machine") answered machine questions that had no
  action verb ("what games do I have?") with "I don't have direct access to your
  file system", and its `looks_like_tool_request` fallback missed "direct
  access"/"can't browse" wording. `fast_turn_allowed()` now returns False under
  full access, so every turn runs the full tool loop; `core/self_model.py`
  identity states when full access is on that Rover may read/write/delete files
  anywhere, run any command, launch programs and control the desktop, with only
  the red lines and emergency stop left to refuse (the compact prompt's
  permission line matches); machine nouns (games, steam, programs, software,
  libraries, drives, pc, ...) keep turns on the full path even flag-off and the
  fallback regex catches "don't have direct access", "still can't browse",
  "point me to", "provide a list". Verified: `tests/test_fast_turn.py`,
  `test_self_model.py`, `test_full_access.py`, turn bounds/origin, thinking
  turn, agent delegation, onboarding, desktop authority, red lines, config,
  evolution, self-edit: 223 passed; JS 192 passed. Live with `.env` loaded:
  identity contains the full-access sentence, `fast_turn_allowed() == False`,
  `is_simple_conversation("what games do I have") == False`, self-model section
  lists 209 tools including `file_read`, `file_write`, `shell_execute`.

- 2026-12-25 Full access live check: Rover ran host commands, and glued tool
  arguments are split into separate calls. `core/openai_compat.py` gained
  `_decode_argument_objects()`, used by `_parse_tool_calls` (non-stream) and the
  streaming pending-call loop: a pooled model emitted two calls' arguments
  back-to-back (`{"command":"a"}{"command":"b"}`) or as a JSON array of
  objects in one `tool_calls` entry, which surfaced as four `shell_execute()`
  missing 'command' errors. Each object is now its own call (extra ids get a
  `_1`, `_2` suffix); malformed text keeps the `{"raw": ...}` fallback.
  Verified: `tests/test_openai_compat_messages.py` + `test_fast_turn.py` +
  `test_full_access.py` + `test_self_model.py` 64 passed. Live gateway
  (session `live-fullaccess-fix2`, `run_2d24704c`): POST `/stream/command`
  "In my pc bruh, what games do I have installed? Check Steam and Epic folders
  on this PC." ran 4 `shell_execute` host calls (backend `host`, "full
  access"), one succeeded (`dir /b C:\*Steam* ...` -> Program Files); the
  model guessed wrong paths (Steam actually lives in `D:\program files\steam`
  per the registry, Epic in `C:\Program Files (x86)\Epic Games`), the
  unverified receipt triggered the repair turn, which routed to the council
  and came back as a plan, not a game list. Access is proven; the weak answer
  is the pooled model's path guessing, not a permission gate.

- 2026-12-25 Results, not steps; learn from mistakes; full-access step limits lifted.
  The games question from the previous entry came back as a `PROPOSAL: 1. Use ls ...`
  because the unverified receipt triggered a repair turn, and that repair prompt
  auto-convened the council whose synthesizer echoed its own plan. Fixed at the
  root:
  - **Results, not steps.** New `core/result_first.py` (`asks_for_how`,
    `claims_no_access`, `looks_like_plan_only`, `results_nudge`): deterministic,
    zero tokens. The agent system prompt now says to report what it actually
    found/did and give steps only when the person asks how; under full access it
    also says Rover runs on this PC and must never claim it cannot access it.
    The agent loop nudges a plan-only or "no access" final answer back to its
    tools (max 2 per turn, gated on `full_access`, emits `result_nudge`), never
    on an explicit how-to ask. Council `synthesize()` now sends execution
    results only (no plan text — that was the echo source) and rejects a
    plan-only synthesiser reply unless `asks_for_how(goal)`; fallback
    `_evidence_answer()` builds the answer from step evidence. `repair_instruction`
    rewritten to demand the result, check real state, and never claim no access.
    Repair prompts never convene a council (`is_repair_prompt` /
    `REPAIR_PREFIX`, checked in `Governor.should_use_council`).
  - **Learn from mistakes.** `LessonsStore.distill_tool_failure` now takes the
    failing call's args and task, adds an error-class hint ("resolve the real
    path", "timeout -> shorter command", ...), indexes task keywords, and
    dedupes on a signature hash (`sig:<hash>`). New `distill_unverified` runs in
    `TurnMind.finish` on an unverified first attempt, so the lesson exists
    before the repair prompt is built. Callers pass args+task (agent loop,
    council execution).
  - **Step caps gone under `ROVER_FULL_ACCESS`.** `Governor.step_budget`
    returns `None` (loop condition is `while budget_steps is None or ...`),
    chat cap gone; `_turn_timeout()` returns 0.0 and the inline `POST /command`
    skips `asyncio.wait_for`; council: `timeout_seconds=inf` / `deadline=None`
    (queue's `as_completed(timeout=None)`), `max_replans=1000`,
    `tool_rounds_cap=1000`, no 8-step truncation; repair loop repeats while
    unverified and making progress (`FULL_ACCESS_REPAIR_ATTEMPTS=8`; normal
    mode stays 1); mission defaults 10000 steps, 200 repairs/extensions, DAG
    `max_rounds=10000`. Explicit caller budgets are still honoured. Flag off is
    byte-identical.
  - **Receipt honesty.** A read-only request (`wants_change=False`) with at
    least one substantiated command/web/file fact is `verified` even when other
    exploratory probes failed (problems still listed). Question subjects
    ("what games do I have installed") are no longer mistaken for change claims
    (`_CLAIM_RE` lookbehinds). `evidence_line` / `summary_line` cite a
    substantiated probe only, and `_command_evidence` falls back to the call's
    args command when an error result omits it (it used to print "$  -> exit ?").
  - **Verified:** focused pytest 198 passed (`test_result_first.py`,
    `test_thinking_receipt.py`, `test_learning_loop.py`, `test_full_access.py`
    incl. new governor/timeout/council/mission/plan-parse/nudge tests,
    `test_turn_bounds.py`, `test_approval_timeout_margin.py`, `test_deepthink.py`,
    `test_thinking_turn.py`, `test_counsel_system.py`,
    `test_counsel_free_gate.py`, `test_universal_runtime.py`, `test_config.py`,
    `test_thinking_routing.py`); after the evidence-line fix, 152 passed in the
    receipt/full-access/result-first/learning/council subset. JS `node --test`
    192 passed. Browser room tests unchecked (no bundled Chromium locally).
  - **Live** (gateway restarted, session `live-fullaccess-fix3`, `run_7aa846a4`):
    POST `/stream/command` on the same games question ran 33 steps / 32
    `shell_execute` calls (well past the old caps), receipt
    `verified: true` ("verified 16 commands"), no council session, and the answer
    was the result: Steam install at `D:\Program Files\steam` with no games in
    `steamapps\common`, Epic only launcher components in
    `C:\Program Files (x86)\Epic Games`, therefore no games in the standard
    library folders. `data/memory.db` gained lessons #44-46 carrying the exact
    command, the task keywords and the error hint (e.g. "resolve the real
    path", "retry with a shorter command"). Post-run flaw fixed: the appended
    "Verified:" line had cited a failed probe (empty command) - now cites the
    first substantiated probe.

- 2026-12-25 Voice, answer style, timeout guidance and a living starfield (post
  "Master" answer audit):
  - **No more "Master".** Root cause was the default `profile="fairy"` preset
    ("You address the user as 'Master' under your user agreement ... subservient
    yet contractual") plus the canned voice acks ("On it, Master."). The
    `fairy` preset is now direct/concise ("never call them 'Master' or another
    honorific") and `voice_ack_phrases` defaults to plain acks. Both the full and
    compact system prompts gained an answer-style rule (lead with the concrete
    result, short, plain "you", no honorific/roleplay, no unsolicited "let me
    know...") and the full-access prompt a Windows probe rule (registry, app
    config, `libraryfolders.vdf`, named folders over whole-drive scans; never
    retry a failed/timed-out command unchanged).
  - **Self-correcting timeouts.** `tools/shell.py` returns
    "Timeout after {limit}s - command too broad or hung. Narrow the command or
    check a targeted source (avoid recursive whole-drive scans), raise the
    timeout only if it legitimately needs longer, and never retry it unchanged."
    with `"timeout": limit` in full-access results; the sandbox timeout carries
    the same guidance; the `shell_execute` tool description now truthfully says
    host shell in full access, sandbox otherwise, and warns against retrying a
    timed-out command.
  - **Night sky alive.** `gateway/static/rover.css`: background starfield drift
    sped up 90s -> 36s with a larger travel (-48px, -34px), a second twinkling
    foreground-star layer (`html::after`, `holo-twinkle` 7s + `holo-star-drift`
    46s) added, and dark-mode sweep tokens raised to 0.06/0.05. `html::after`
    is included in the `prefers-reduced-motion`, `.calm` and print stops. The
    Room page (`companion.html`) does not load the canvas core, so CSS was the
    whole background; no `animation-play-state: paused` rule exists.
  - **Not lifted / unchanged:** `subagent_spawn` / `delegate_tasks` step
    payloads are already overridden to unlimited steps under full access by
    `Governor.step_budget` returning `None`; the 300s `submit_and_wait` wait
    in `subagents/subagent.py` stays (it reports a still-running job, not a
    step cap). `core/computer/computer_agent.py`'s per-state 60s wait and
    `max_replans=3` are not on the normal web chat turn path. `delegation_timeout`
    is a wait/cancel boundary and stays.
  - **Verified:** `py_compile` OK on changed modules; focused pytest 60 passed
    (`test_result_first.py`, `test_full_access.py`, `test_request_budget.py`);
    `test_control_room_ux.py` + `test_sandbox.py` 30 passed, 9 skipped
    (posix-only); JS `node --test` 192 passed. CSS braces balanced 834/834,
    `prefers-reduced-motion` >= 2, `html::after` present in reduced-motion and
    `.calm` stops. Browser room tests unchecked (no bundled Chromium locally);
    visual check of the animated sky is pending a live screenshot.

- 2026-12-25 Room scroll: the chat bar stays put and scrolling up is not undone:
  - **Dock leaves the screen on scroll-up.** `body.room` only had
    `min-height: 100dvh` (`companion.css:5-11`), and the desktop grid's
    `minmax(0, 1fr)` stage row sized to its content, so the whole document
    grew with the thread and scrolling up pushed `.dock` (the input line) and
    the survey card below the fold. The desktop rule
    (`rover.css`, `@media (min-width: 1081px)`) now pins `body.room` to
    `height: 100vh; height: 100dvh; overflow: hidden;` so the room is exactly
    one viewport tall and `.stage` (already `overflow-y: auto; min-height: 0`)
    is the only scroller; survey and dock stay in their auto rows.
  - **Streaming yanked a reader back down.** Every `llm_delta`, SSE batch and
    approval card called `toBottom(true)` unconditionally. `companion.js`
    gained a `follow` flag: an `#stage` scroll listener sets
    `follow = nearBottom()` (90px threshold) and `keepPinned()` =
    `toBottom(follow)` is used by `llm_delta`, each stream batch in
    `pump()` and the approval card. `follow = true; toBottom(true);` remains
    only in `exchange()` (sending a new line), history restore and first look
    - pinned as 3 occurrences in `tests/js/room-scroll.test.js`.
  - **Phones unchanged:** below 1081px the page still scrolls as one column and
    the live rail stacks under the dock; only the desktop view is locked.
  - **Verified:** live gateway `/companion` in headless Edge (CDP) at
    1280x574: `body` height 574 = viewport, document `scrollHeight` 574 (no
    page scroll, `window.scrollTo(0, 500)` stays at 0), `#stage` scrolls
    (scrollHeight 1719 vs clientHeight 313 with forced long thread), `.dock`
    rect 461-574 and survey 374-461 identical at bottom, middle and top scroll
    positions, zero console errors; screenshot confirms dock + survey visible
    over a scrolled thread. Phone emulation 390x844 still page-scrolls
    (body 4613). JS `node --test "tests/js/*.test.js"` 195 passed (3 new in
    `tests/js/room-scroll.test.js`). Browser pytest suite still unchecked
    (no bundled Chromium locally).

- 2026-12-25 Room history survives restarts, and Rover's two browsers are
  separated:
  - **Old Room messages came back.** `ConversationManager` kept turns only in
    memory and `get_or_create` dropped sessions after 200, so a gateway restart
    emptied every room; `companion.js restore()` also rendered only the last 6
    turns. Turns now persist under `data/conversations/<session>.json`
    (atomic tmp + `os.replace`), each session keeps a 200-turn deque, and an
    evicted or missing session reloads from disk. When no file exists yet,
    `_backfill_session` rebuilds the room from `data/jobs/jobs.jsonl`: queued
    `runtime.turn` rows joined to `agent_response` by job id, merged and
    ordered by parsed ISO timestamp, unanswered user turns kept, result cached
    by (path, mtime, size) and persisted. `restore()` renders every turn; a
    trailing unanswered user turn gets a quiet "No answer was recorded for this
    turn." note instead of disappearing. `_on_run_event` now records the answer
    on `run_finished`/`run_error` only, guards with `live["recorded"]`, and no
    longer drops `_live` on `cancel_requested`/`steer_applied`, so stopped runs
    keep their answer.
  - **Built-in browser vs. the person's browser.** Incident `web_local_e2515730`
    opened the person's Chrome, drove the hidden headless `browser_navigate`
    page, claimed YouTube was playing, then `taskkill /F /IM chrome.exe /T`
    killed their Chrome and Room tab. `tools/browser.py` now describes every
    `browser_*` tool as Rover's built-in hidden headless browser (shown only on
    /browse and the Room panel, never on the person's screen) and adds
    `open_in_browser(url)`: normalises the URL (bare text becomes a DuckDuckGo
    search), refuses non-http(s) unless full access, calls
    `webbrowser.open(url, new=2)`, and says plainly it is the person's visible
    browser that Rover cannot read or control. `computer_action` now says it
    acts on the live visible desktop and that `open_application('chrome')`
    opens the normal browser, not `browser_*`. Full and compact prompts carry
    the two-browser rule (use `open_in_browser` unless told "in your browser",
    close Rover's page with `browser_close`, never taskkill
    chrome.exe/msedge.exe or `close_application` for its own browsing).
    `core/awareness/render.py` appends "the browser window(s) on screen are the
    person's own visible browser, not Rover's built-in browser_* page" whenever
    chrome/msedge/firefox/brave/opera/vivaldi/chromium is focused or open.
    `open_in_browser` is NETWORK/ALLOW in `core/permissions.py`, listed in
    `NOT_STATE_CHANGING`, and kept in `ROOMY_CORE_TOOLS`; `first_look`'s
    browser blurb no longer says "drive a real browser". `tools/shell.py` adds
    an advisory `warning` when a shell command runs a process-level kill
    against a browser image (not a hard block - closing their browser on request
    is still allowed).
  - **Verified:** new `tests/test_conversation_persistence.py` (8: reload across
    managers, eviction reload, out-of-order journal rebuild with noise, same-second
    answer stays before the next question, file stays authoritative after backfill,
    stopped run records answer and notifications, steer keeps answer, one run
    attached to two sessions records the answer in both), `tests/js/room-history.test.js` (4: no
    `.slice(-6)`, replays 10 exchanges, unanswered trailing quiet note, plan
    redraw), `tests/test_browser_two_browsers.py` (12: registry/descriptions,
    computer_action blurb, open_in_browser handoff/refusal/search/fallback,
    permissions + inventory, ROOMY_CORE_TOOLS, awareness note, full + compact
    prompts, shell warning). Focused pytest batches 231 passed, 2 skipped;
    JS `node --test "tests/js/*.test.js"` 199 passed.
  - **Live:** gateway restarted (healthy pid 12764). `GET
    /conversation/room_5p4cc2dbsi` returned 75 turns (38 user, 37 assistant),
    first "ooo" at 2026-12-15 00:14, last unanswered "run security analysis on
    my pc" at 2026-12-25 21:09; `data/conversations/room_5p4cc2dbsi.json` was
    written (28,039 bytes, gitignored). Headless Edge loading `/companion` with
    `rover_room_session=room_5p4cc2dbsi` rendered 37 `.exchange` rows, first
    "ooo", second "what services r runnings?", last question with the quiet
    unanswered note, zero JS exceptions; top and bottom screenshots confirm old
    and recent messages. One assistant turn pairs onto the most recent user
    turn, so 38 user turns render as 37 exchanges (accepted). `tests/browser/*`
    was not run (no bundled Chromium locally); the browser prompt rules were
    unit-tested, not exercised through a live model turn.
