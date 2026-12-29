# Rover

<img src="docs/assets/rover-room.png" alt="The room: one character, one input line, and a single Systems control in the corner" width="820">

<p align="center">
<a href="https://github.com/trmv2007-bot/rover-agent-free/actions/workflows/test.yml"><img alt="CI" src="https://img.shields.io/github/actions/workflow/status/trmv2007-bot/rover-agent-free/test.yml?branch=main&label=CI"></a>
</p>

A free companion that runs on your own computer. It answers, remembers, can work
your desktop when you allow it, and never changes anything without a way back.

It is not a chatbot with a dashboard attached. You open it and there is one
character and one input line; the machinery behind it is reachable, but it is not
the product.

## Install

You need [Git](https://git-scm.com/downloads) and Python 3.10 or newer. The
commands below make the checkout, install into it, and open the room.

**Windows 10/11** — PowerShell, in the folder you want the checkout in:

```powershell
git clone https://github.com/trmv2007-bot/rover-agent-free
cd rover-agent-free
.\setup.cmd
.\rover
```

**Linux, macOS, WSL or Termux**:

```bash
git clone https://github.com/trmv2007-bot/rover-agent-free
cd rover-agent-free
./setup.sh
./rover
```

That is the whole install. It creates a project-local `.venv`, installs the
packages, and opens the room on `127.0.0.1:8000`. It never touches your
documents, and re-running the setup command is safe: it repairs what is already
there. The first one takes a few minutes — it downloads Python packages and one
Chromium for the browser tools, one phase at a time.

Without Git yet? This one-liner downloads the same tree as a zip instead, into
`%USERPROFILE%\rover` on Windows or `~/rover` elsewhere:

```powershell
$p = Join-Path $env:TEMP "rover-install.ps1"
Invoke-WebRequest -UseBasicParsing "https://raw.githubusercontent.com/trmv2007-bot/rover-agent-free/main/install.ps1" -OutFile $p
powershell.exe -NoProfile -ExecutionPolicy Bypass -File $p
```

```bash
curl -fsSL https://raw.githubusercontent.com/trmv2007-bot/rover-agent-free/main/install.sh | bash
```

## Renamed twice: rover, then Cato, now Rover

The product is called **Rover** now. There is nothing you have to do:

- the command is `rover` (`rover`, `rover stop`, `rover mic selftest`). Both
  older commands, `rover` and `rover`, still run, forward to `rover`, and print
  one line saying the name changed. They are temporary and go away in a later
  release;
- settings are `ROVER_*`. A `rover_*` or `rover_*` variable an existing install
  exports is still read - `ROVER_*` wins, then `rover_*`, then `rover_*` - and
  one warning line names whatever old name took effect;
- the home is `~/.rover`. On the first start your `~/.rover` data is **copied**
  into it once (or `~/.rover` when there is no `~/.rover`); the old folder is
  left exactly as it was as a fallback, and a `~/.rover` that already holds data
  is never written over.

## First run: it answers before it asks you anything

A fresh install resolves a model down a ladder and says which rung answered:

1. a model on your machine — no key, no rate limit, nothing you type leaves the computer;
2. a **keyless** hosted free tier (Pollinations, then OVHcloud AI Endpoints) — no account, no key, no sign-up. The room says so the first time a turn goes there, because "your words left this machine" is not something to leave implicit;
3. a free-tier key, if you pasted one (Groq, Mistral, OpenRouter, Gemini — all free, no card);
4. the offline stub, named as the stub, with the one command that fixes it.

Two rungs only exist on a machine that already has them, and both are named out
loud rather than used quietly:

- a **pooled gateway** on this machine (a KeyPool or a proxy on `127.0.0.1:8787`).
  It looks local and is not: it forwards to a hosted model with the key already
  in your environment, and every surface that names the model also says your
  words leave the machine;
- **`ROVER_MODEL`**, if you set it yourself. A model you named is never
  second-guessed; it is probed, and if it cannot answer the room says so.

The installer still offers to install a local model when nothing else can
answer, because local is faster and private: one question, about 0.6 GB, no
account. Say yes and the first answer comes from your own computer. Say no and
the keyless tier answers; nothing else is asked. Nothing is downloaded without
that answer, and the installer no longer asks for a key — a credential is added
in the one place Systems names it.

The room listens on `127.0.0.1` only, because a command nobody asked for a network
listener from should not open one. `rover gateway start` binds `127.0.0.1` by
default too: putting it on every interface (for webhooks or a LAN fleet) is the
deliberate step `--host 0.0.0.0` (or `ROVER_GATEWAY_HOST`), and it refuses to start
unless `ROVER_GATEWAY_TOKEN` is set.

The room is the first screen. There is no setup questionnaire: the model is
resolved by measurement — a local runtime when one is serving, the keyless free
tier otherwise — the name is `Rover`, and the policy is the safe one, ask before
touching a file or running a command. When nothing can answer, the room says so
once and Systems names the command that fixes it. Nothing says you chose
something you did not: a model the install resolved for itself is named as the
model this install found.

## Use it

Three commands. That is the whole command line for a person:

```bash
./rover              # install it if needed, start it, and open the room
./rover undo         # undo the last thing it changed
./rover understand   # what it can and cannot do on this machine
```

Run them from the checkout. Nothing is added to `PATH`; add that folder yourself
if you want the bare `rover` everywhere.

The room's port is `8000`, and a second room does not race the first:

```bash
./rover --port 8001  # this room, on the port you name
```

With no `--port`, a launcher that finds `8000` taken says so, opens the next free
port, and prints the line that pins it (`rover --port 8001`). With `--port`, a
taken port is one sentence and a refusal, never a bind failure. A room that
belongs to *this* checkout and is still running is simply reopened.

In the room:

- **Type.** One input line, one answer, streaming as it arrives. Stop is the same
  button while a turn runs.
- **Watch the plan.** A turn with steps shows them above the conversation, and a
  step only advances when a tool result backs it.
- **Approve in place.** An action that needs your yes arrives as one card inside
  the conversation, never as a modal that steals your caret.
- **Systems** is the one quiet control in the corner. It answers four questions —
  model, voice, computer, memory — in four sentences, and names the single command
  that fixes anything missing. Nothing in it is needed to use the room.
- **Ctrl P** goes anywhere else: the plan, the journal, what it remembers.

Everything the operator console can do is behind the room's Systems sheet, under
Diagnostics, and it opens only when you ask for it.

## What it will not do

- **Nothing changes without a way back.** Every mutating action is previewed,
  journaled and undoable with `rover undo`.
- **No paid service is required or default.** Local models first, free tiers
  second. There is no paid tier in this build.
- **Nothing interrupts you.** No modal, no focus steal, no notification while you
  are typing, in a call, or fullscreen; proactive surfaces batch into a digest.
- **No claim the code does not back.** If a surface is a stub, it says so or it is
  not there. The table below names the test behind every row.

## Build status

Every row names the test that backs it. If a claim has no test, it is not here.
The same suite runs with `make test` on Linux and macOS and with
`py -3 -m pytest tests -q --ignore=tests/eval` on Windows, and on every pull
request. It is platform-neutral by construction: browser code is proven by running
the real frontend files in Node, never through a command line Windows would refuse
to build.

| What you get | The test that backs it |
|---|---|
| A first run that resolves a model, proves it answers, and refuses a profile it cannot honour | `tests/test_first_run_onboarding.py` |
| One input line, one character, one Systems control, and Stop mid-turn, at 1440 and 420 | `tests/browser/test_room.py` |
| Nothing on first open looks like a status board | `tests/browser/test_surfaces.py` |
| A typed question gets its answer, fast, with no pollers left open | `tests/browser/test_first_answer.py` |
| The plan is visible, and each step has its receipt | `tests/browser/test_room_thinking.py` |
| Voice: hold to talk, hear the answer, stop on a word | `tests/test_voice_executive_bridge.py` |
| Every mutation previewed, journaled and undoable | `tests/test_undo_guarantee.py` |
| Undo holds against partial actions, crashes, external edits and failed rollbacks | `tests/test_undo_adversarial.py` |
| Every state-changing tool has an undo decision, enforced | `tests/test_undo_inventory.py` |
| The undo journal answers over the gateway | `tests/test_undo_routes.py` |
| `rover understand` answers from a real capability probe | `tests/test_self_model.py` |
| Memory and skills that carry across sessions | `tests/test_learning_loop.py` |
| Quiet proactivity and schedules that stay inside quiet hours | `tests/test_proactive.py`, `tests/test_phase8_scheduler.py` |
| A read-only picture of the desktop | `tests/test_world_awareness.py` |
| Reading and working the desktop under your permission | `tests/test_computer_agent_v2.py` |
| Installing on a fresh machine | `tests/test_bootstrap_runtime.py` |

## Documentation

| Document | Purpose |
|---|---|
| `QUICKSTART.md` | The same story, with the common questions answered |
| `docs/DEVELOPERS.md` | Every developer command, the gates, and the surfaces |
| `CHANGES.md` | What changed, measured, in order |
| `ARCHITECTURE.md` | Canonical architecture reference |
| `RED_LINES.md` | What it will never do, and why |
| `docs/HARNESS.md` | Measuring the agent on task suites |
| `docs/presence.md` | The floating character and its pointer |

## Developers

`./rover --help` lists three commands first, then everything else under a
Developers heading. The long form of that list is `docs/DEVELOPERS.md`: missions,
harnesses, model fleets, routing, the sentinel, multi-key fan-out, the presence
shell and self-improvement are all still there, all one command away, and none of
them needed to use the product.

```bash
./setup.sh          # Windows: .\setup.cmd
make test           # pytest tests/ (skips tests/eval), about a minute
make lint           # ruff, line length 130
make typecheck
```

## License

MIT. See `LICENSE`.
