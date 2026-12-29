# Presence overlay — the floating character

ROVER has a face now. A holographic character lives on the desktop, breathes
while it is idle, changes state while it works, says one sentence at a time, and
physically points an arrow at the spot it is about to click or type in.

It is **optional software**: nothing else in ROVER imports it at startup, and
the gateway behaves identically when the character is asleep, absent, or has
never been installed.

```
gateway/static/presence/     the renderer (HTML + CSS + canvas JS, no build step)
presence_app/                state bridge, geometry/DPI, shell launcher, demo, client
gateway/routes_presence_overlay.py   the API + the /presence/overlay page
core/presence_pointer.py     the computer-use seam
rover_cli/presence_cmd.py   rover presence …
```

## Run it

```bash
rover gateway start          # the API + the renderer page (port 8000 by default)
rover presence install       # one-time: Electron runtime into data/presence_shell
rover presence start         # the floating character, always-on-top
rover presence demo          # it speaks and points at three screen regions
rover presence stop          # closes the shell (and a gateway it started itself)

# look controls
rover presence start --scale 1.2 --opacity 0.85 --no-captions
rover presence look --scale 0.8          # compact (0.6-1.6; quick steps 0.8 / 1 / 1.25)
rover presence look --opacity 0.6        # translucent (0.3-1.0)
rover presence look --captions off       # hide the subtitle bubble, keep the character
```

Without the shell you can still see everything in a browser tab:
`http://localhost:8000/presence/overlay`. The page is the same renderer the
shell hosts, so screenshots, theming and testing all work without Electron.

The shell keeps its Electron profile inside the install:
`data/presence_shell/profile` (`ROVER_DATA_DIR`; a `rover_DATA_DIR` or `rover_DATA_DIR` from an
older install is still read for this release). That is what makes the
single-instance lock per install: two installs on two ports can each show a
character. The launcher passes its resolved data
directory to the shell even when the caller never exported one, so a normal
install gets its own profile without extra environment setup.

### Clicking and moving it

- **Click** the character and it opens the room URL in the browser. That is the
  one deliberate focus change in this feature; the character never takes focus
  on its own.
- **Drag** it anywhere inside the primary display. It stays there across a
  restart: the position is saved as `dock.json` in the install's shell profile.
- While the character is acting as the pointer, the click/drag handlers stand
  down (see the takeover section); the person's hand must not fight it.
- The shell's main process polls the real pointer every 80 ms and decides
  whether the character is under it. Renderer `mousemove` is still used, but it
  is not trusted on its own: Windows stops forwarding it while another app owns
  the foreground (Electron #33281), which is the normal state for a companion.
- Hover the character and two small buttons fade in on its upper shoulders,
  inside the same hit circle: the left one cycles character size (S / M / L)
  and the right one toggles captions (CC). They are `tabindex="-1"` and
  click-through until hovered, so they never steal keyboard focus from the app
  you are in.

## The seven states

| state       | what it reads as                                  |
| ----------- | ------------------------------------------------- |
| `idle`      | breathing, three slow orbitals, occasional drift   |
| `listening` | rings widen, soft ripples travel outward          |
| `thinking`  | counter-rotating arcs speed up, dust spirals in    |
| `acting`    | rings tighten, one bright arc holds the target bearing |
| `speaking`  | the core pulses in a speech rhythm                 |
| `error`     | warm accent shift, a broken dash ring              |
| `sleeping`  | everything dims and sinks, one faint ring          |

Every transition is a cross-fade of colour, radius and speed (380 ms for
adjacent moods, 700 ms otherwise, slower still when leaving `error`), so nothing
cuts. `prefers-reduced-motion` — or `?reduced=1` — stops the travelling arrow,
the pulses and the transitions.

```bash
curl -X POST localhost:8000/api/presence/state -H 'content-type: application/json' \
     -d '{"state":"thinking","ttl_ms":4000}'   # decays back to idle by itself
curl -X POST localhost:8000/api/presence/say -H 'content-type: application/json' \
     -d '{"text":"Reading the page you left open."}'
```

## The API

| method | path                     | body                                            |
| ------ | ------------------------ | ----------------------------------------------- |
| GET    | `/api/presence/state`    | —                                               |
| GET    | `/api/presence/stream`   | — (server-sent snapshots)                       |
| POST   | `/api/presence/state`    | `{state, ttl_ms?, rationale?}`                  |
| POST   | `/api/presence/point`    | `{x, y, w, h, label?, ttl_ms?, space?}`         |
| POST   | `/api/presence/say`      | `{text, ttl_ms?}`                               |
| GET    | `/api/presence/prefs`   | — (`{scale, opacity, captions}`)                |
| POST   | `/api/presence/prefs`   | `{scale?, opacity?, captions?}`                 |
| POST   | `/api/presence/hide`     | —                                               |
| POST   | `/api/presence/show`     | —                                               |
| POST   | `/api/presence/retract`  | —                                               |
| POST   | `/api/presence/input`    | `{idle_ms}` (typing guard, sent by the shell)   |
| POST   | `/api/presence/displays` | `[{x, y, w, h, scale, physical?}]` in DIP       |

`space` is `dip` (default) or `physical`. Physical rects are converted per
monitor through the registered display layout, which is what keeps the arrow on
the right screen on a mixed-DPI multimonitor machine.

**Validation is total.** `x` must be a number, sides must be positive and under
20 000 px, TTLs clamp to 300 ms…60 s, labels to 96 characters, subtitles to 240.
Anything else answers `400 {"ok": false, "error": "…"}` naming the field. The
gateway never sees an exception from a malformed rect — there is a test for it.

**Readable subtitles.** A `say` without an explicit `ttl_ms` keeps the old
4.5 s hold for short lines (up to ~55 characters); longer subtitles stay up
longer (~60 ms per character, capped at 60 s) so a two-line sentence can be
read before it fades. An explicit `ttl_ms` always wins.

## Size, opacity and captions

`GET /api/presence/prefs` returns the renderer's current look:
`{"scale": 1.0, "opacity": 1.0, "captions": true}`. `POST /api/presence/prefs`
merges a partial update. `scale` clamps to 0.6-1.6, `opacity` to 0.3-1.0, and
`captions` accepts a boolean or `"on"`/`"off"`; a non-numeric scale or a
non-boolean captions value is refused with 400 and the old prefs stay. Unknown
keys are ignored.

The renderer applies the prefs live: `scale` multiplies the character's radius
(and the shell's hit circle), `opacity` is applied to the page root, and with
captions off the bubble is hidden while the character and its pointing label
stay. The same values can be pinned from the URL
(`?scale=1.25&opacity=0.8&captions=0`) for screenshots. Precedence is URL
params > the choice saved in this Electron profile's `localStorage`
(`rover.presence.prefs.v1`) > the gateway snapshot; a change made with the
quick buttons is saved locally and pushed to the gateway so every open overlay
agrees. With no URL overrides, a fresh gateway's defaults never clobber a
saved local choice.

## Pointing, exactly

A point is a rect plus a TTL. The renderer:

1. grows the rect by 7 px and rings *that* box — the ring's inner edge is
   outside the target at any stroke width up to the gap, so the target is never
   drawn over;
2. sends a travelling arrow from the character to the nearest point on that ring,
   so the arrowhead also stops outside the target;
3. pulses the ring, then retracts the arrow back to the character before the TTL
   ends, and clears the label.

The label is placed above the ring, below it at the top of the screen, or
dropped entirely if neither fits — never on top of the target.

## Wire real actions

`core/computer/controller.py` calls `core.presence_pointer.announce(action, args)`
immediately before every gated action and `announce_result` after it. Clicks and
moves point at the cursor; typing points at the focused window (measured with
Win32 `GetForegroundWindow`/`GetWindowRect`, and skipped when that cannot be
measured rather than guessed). A failed action puts the character in `error`.

While a turn is running, an action point is held until the turn ends rather than
expiring in 4 s while the model is still working; `end_turn` clears it before
the answer's own point is drawn. A point made outside a turn keeps its short TTL.

* `ROVER_PRESENCE_POINTER=0` unhooks it entirely.
* `ROVER_PRESENCE_LEAD_MS=350` makes the controller wait up to that long before
  acting, so the arrow visibly lands *before* the click. Default `0`: the overlay
  never delays a real action unless a cursor walk below needs it.

### Rover's own cursor while it drives the desktop

When ROVER clicks, types or scrolls on your PC, **the floating character is the
cursor you see acting** - not your own arrow jumping around.

- Before the action lands the character leaves its dock and travels to the spot
  (`take`, ~120-260 ms), pins itself there for as long as the real input runs
  (`hold`), and walks home once the action has reported back and a short 650 ms
  dwell has passed. Fast sequences (click, type, key) reuse the same cursor
  instead of making a round trip for each one.
- **Your real pointer is put back** where you left it after a click, scroll or
  `click_target`, but only if it is still sitting on the target (within 64 px).
  If you moved it yourself, your move wins. Typing never touches the pointer.
- **The shell shows itself.** If the Electron runtime is already installed and
  the floating character is not up, the first located action starts it
  (`presence_app.shell.ensure_shell`, retried at most every 45 s). It never
  downloads or installs anything.
- **No watcher, no wait.** With no renderer connected the cursor state is still
  written to the bridge but the seam does not sleep for a walk nobody can see.
  When the overlay is live, the reach costs its travel time so the character is
  seen landing before the click; `ROVER_PRESENCE_LEAD_MS` can ask for more.
- The real clicks, keys and scrolls still go through the controller's existing
  input backends unchanged - this is presentation, not a different input path.
- `ROVER_PRESENCE_AUTOSTART=0` stops the seam from starting the shell.
- `ROVER_PRESENCE_RESTORE_POINTER=0` leaves the native pointer where the backend
  put it.
- `click_target` on a UIA element also carries the element's centre to the
  seam, so the cursor travels to the control before it is invoked.

## Pointing at what it is talking about

When a room turn ends, the character can show you the thing the answer is about.
One class of reference is resolved today, and it needs no screen reading: **a
window that is open on the desktop and that the answer names.** Both the inline
`/command` path and the queued `/stream/command` path the room uses call the
same indiroverr.

- Names come from the accessibility window list: the process stem
  (`notepad`, `chrome`) and the segments of the title (`notes.txt`,
`Visual Studio Code`). A term shorter than four characters never matches.
- The longest matching term wins. If two different windows tie, nothing is
  pointed at: a wrong point is worse than no point.
- On a match the character travels to the window's bottom-right corner (nearest
  its dock, so it never crosses the thing it is pointing at), the ring frames the
  window, one sentence names it — `This is the "notes.txt - Notepad" window you and
  I are talking about.` — and it walks home after 2.6 s.
- On no match it does not move at all, and the log records why
  (`no window named`, `more than one window matches`).

It never takes the pointer, never takes focus and never blocks the answer: the
indiroverr runs on a daemon thread after the turn is already returned.
`ROVER_PRESENCE_TALK=0` disables it.

Known limit, stated rather than papered over: this is a *window* class of
reference. It cannot point at a paragraph inside a page or a control inside an
app, because it never reads the screen — doing that honestly needs a screenshot
plus vision (or the accessibility tree of the target app), which is a separate
slice.

## The pointer takeover: the avatar as the cursor (explicit CLI/API)

While computer use *displays* Rover's cursor through the overlay (above), the
takeover below is the separate, explicit `rover presence cursor` /
`/api/presence/takeover` path that drives the real OS pointer itself.

`rover presence cursor click X Y` · `rover presence cursor drag X1 Y1 X2 Y2` ·
`POST /api/presence/takeover {"action": "click", "x": 640, "y": 300}`

Instead of pointing at what it is about to do, the character can *be* the
pointer for one action. It leaves the dock, shrinks to a cursor, travels to the
thing along a curve Python and the renderer both compute, performs one click or
drag, and walks home. The real pointer is returned to exactly where it was.

**What stops it.** Esc, or the person moving the mouse, aborts between any two
steps. A press is always paired with a release — on success, on refusal, on
interrupt and on failure — and a watchdog releases the button after four seconds
even if the action thread is wedged. A stuck button is a data-loss bug, so this
is belt and braces rather than one `try/finally`.

**What it refuses, in code** (`presence_app/cursor.py:refusal_for`), before it
moves a pixel:

| refused | why |
| ------- | --- |
| UAC / secure-desktop windows (`consent.exe`, `LogonUI`, a non-`Default` input desktop) | only the person drives those |
| password and credential fields (UIA `IsPassword`, or a credential-shaped control or window name) | a password must never be typed or clicked by the product |
| terminals with a destructive command already typed (`rm -rf`, `git reset --hard`, `format`, …) | Enter is one click away and cannot be taken back |
| terminals whose text cannot be read | fail closed: an unread command line is not a safe target |
| a point it cannot name back | a guessed target is worse than none |
| a point on no display | nothing to act on |

**What it says afterwards.** One sentence plus the list of what changed, e.g.
`Clicked in "notes.txt - Notepad". I'm back in the corner.` The change list is
what was *observed* after the fact (window title, the focused field's value when
the accessibility tree offers one), never what the action intended.

**What it does not do yet.** Copy and paste are designed but not built: taking the
clipboard means owning a restore path for whatever was there before, and that is
a larger slice than one click and one drag. The OS arrow is not hidden: hiding it
over another application's window needs either a blank system cursor (a desktop
with no visible pointer if the process dies) or a window that eats the click it
is performing. The character is drawn at the hotspot instead, and the arrow is
left alone.

**Input note.** Synthetic pointer input is discarded by Windows (UIPI) while an
elevated application owns the foreground, so a takeover during that time reports
an interrupt rather than pretending the click landed.

**What the report proves.** It says what was sent and what changed afterwards; it
does not prove the click landed. When the point sits over a window owned by a
higher-integrity process while a normal window has focus, Windows can drop the
click without telling us, and that is indistinguishable from an app that ignored
it — so the sentence names what was under the pointer, not that it responded.

**When the person takes over.** Esc or a hand on the mouse stops it between any
two steps, including a move that lands between two of its own 8 ms steps. On a
hand interruption the pointer is left exactly where the person put it; the
character walks home on its own.

## Platform support, honestly

| platform | shell                    | what was actually verified                         |
| -------- | ------------------------ | -------------------------------------------------- |
| Windows 11 | Electron, verified     | transparent click-through window, pointing at real windows, multi-monitor display layout, `GetForegroundWindow` typing target |
| macOS    | Electron, same code path | not run here — transparency + `setVisibleOnAllWorkspaces` are the documented Electron behaviour, nothing was measured |
| Linux    | Electron, same code path | not run here — needs a compositor (`enable-transparent-visuals` is set); X11 only |
| any      | browser tab              | the renderer alone, which is the whole visual layer |

The typing target is Windows-only: on macOS/Linux the character simply does not
point for keystrokes instead of pointing somewhere wrong.

## Known limits

* **Fullscreen** (games, video) is not detected: a click-through overlay cannot
  reliably see another app's exclusive fullscreen state. The character is
  invisible until something points or says, and `rover presence hide` /
  `/api/presence/hide` puts it away.
* The window can only *see* the pointer over the character; the desktop below it
  is untouched.
* The browser-tab renderer cannot know the desktop layout, so `physical` rects
  fall back to the page's own device pixel ratio there. The shell registers the
  real layout.
* The quick look buttons depend on renderer hover events; the Electron shell
  already forwards those, and the browser tab uses `mousemove`. Look prefs are
  stored in the profile's `localStorage` and in the running gateway's memory,
  not in a config file, so a fresh profile starts at 100 % / captions on.
