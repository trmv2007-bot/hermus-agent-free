# Developers

Everything `cato --help` lists under **Developers** is here, with one line per
command. None of it is needed to use the product. The three commands a person
needs are on the first screen of `cato --help`:

```
./cato              install it, or start it and open the room
./cato undo         undo the last thing it changed
./cato understand   say what it can and cannot do on this machine
```

The launcher is `./cato` (`bin/cato`) on Linux, macOS, WSL and Termux, and
`.\cato` (`cato.cmd`) on Windows. It is not installed on `PATH`: run it from the
folder the installer used (`~/hermus-agent-free` or
`%USERPROFILE%\hermus-agent-free`), or add that folder to `PATH` yourself.

`cato tui` is the terminal chat that used to be the default, kept for working
without a browser.

---

## From a clone

```bash
git clone https://github.com/trmv2007-bot/hermus-agent-free.git
cd hermus-agent-free
./setup.sh            # Windows: .\setup.cmd
```

`setup.sh` / `setup.ps1` own host detection and packages; `bootstrap.py` owns the
virtualenv, dependencies, data layout and the live Doctor.

```bash
./setup.sh --verify-only     # change nothing, just run the Doctor
./setup.sh --repair          # repair a broken .venv and retry
./setup.sh --skip-optional   # required packages only
```

## Gates

```bash
make test        # pytest tests/ (skips tests/eval), about a minute
make lint        # ruff, whole tree, line length 130
make typecheck
make selfcheck   # offline self-test on mock/mock with a scoreboard
```

`test`, `lint` and `typecheck` must stay green. New behaviour gets a test; the
README's build-status table cites the test behind every row. Suites that need a
home must be given a temporary one:

```bash
CATO_HOME="$(mktemp -d)" CATO_DATA_DIR="$CATO_HOME/data" python -m pytest -q tests
```

`tests/conftest.py` refuses to start a session whose `CATO_HOME` is inside the
real user home, because a suite once deleted a person's setup record.

## Running it

| Command | What it does |
|---|---|
| `cato` | Install if needed, start the gateway on `127.0.0.1`, open the room |
| `cato gateway start [--port N] [--host H]` | The gateway on its own; binds `0.0.0.0` unless `--host` or `CATO_GATEWAY_HOST` says otherwise |
| `cato gateway service [--port N] [--host H]` | The same gateway kept up: starts it, starts it again whenever it exits, and leaves a gateway that is already serving alone. Binds `127.0.0.1` by default. This is the action a logon task runs. |
| `cato tui` | Terminal chat |
| `cato doctor` | Full installation and runtime diagnosis |
| `cato bootstrap` | Setup and health in one idempotent command |
| `cato check` | Offline selfcheck on `mock/mock` with a scoreboard |
| `cato update` | Pull a newer version from GitHub |
| `cato jobs list`, `jobs status <id>`, `jobs events <id>` | Inspect the durable job log |

## What it knows and what it may change

| Command | What it does |
|---|---|
| `cato understand [--json]` | The capability section the prompt carries, with the probe behind it |
| `cato improve "<goal>" [--plan-only]` | Draft and test a change to itself in an isolated worktree; never applies it |
| `cato presence status\|start\|stop\|install` | The desktop presence shell, its live state and its heartbeat |
| `cato powers list\|registry` | The capability ledger: current, missing and discovered powers (the runtime ledger is `<CATO_HOME>/CAPABILITY_LEDGER.md`; the tracked copy at the repo root is the shipped template) |
| `cato profile create\|list\|use` | Agent personas with independent memory and system prompt |
| `cato skill list`, `cato forge …` | Skills, and harvesting, validating and quarantining them |
| `cato mem2 …`, `cato embed …` | Typed long-term memory and semantic indexing |
| `cato context get\|preference\|goal\|focus\|project` | Persistent personal context |

## Safety and undo

| Command | What it does |
|---|---|
| `cato undo [id]`, `cato undo --list` | Undo the last journaled action, or list and undo one by id |
| `cato undo --recover` | Undo every action an interrupted process left unfinished, from the journal alone |
| `cato perms …` | ALLOW / ASK / DENY per tool |
| `cato safety report\|preflight\|scan-folder` | Autonomy safety reports and the preflight scan |
| `cato emergency stop\|resume\|status` | The global red-line stop |
| `cato rollback …` | Checkpoints and transactional rollback |
| `cato sandbox status\|run\|python` | Sandbox backends, and running a command or code in one |
| `cato verify …` | Domain verification subsystem |

## Work, agents and missions

| Command | What it does |
|---|---|
| `cato run "<goal>"` | The autonomous plan / act / verify / repair loop |
| `cato mission start\|status\|list` | Objective-driven missions with verification |
| `cato plan …` | DeepThink plan persistence and resume |
| `cato agent start\|list\|stop` | Persistent background agents |
| `cato subagent …`, `cato delegate …` | Parallel sub-agents and JSON-RPC workers |
| `cato counsel run "<question>"` | A council of models that plans, critiques and synthesises |
| `cato swe run "<task>"` | Software-engineering mode: inspect, edit, build, test, review |
| `cato research "<question>"` | Multi-source web research with citations |
| `cato computer …`, `cato screen …` | The computer agent, and screen recording/verification |
| `cato eval …` | Measure thinking strategies |

## Models, routing and harnesses

| Command | What it does |
|---|---|
| `cato harness run\|models\|compare` | Task suites against any configured model, with reports |
| `cato router choose` | Per-step model selection |
| `cato fleet …` | Distribute tasks across several models and keys |
| `cato multikey …` | Any OpenAI-compatible key: health, models, rate limits |
| `cato multiai …` | Several AIs talking to each other |
| `cato api …` | Register a custom HTTP API as a tool |
| `cato engine status\|install\|start\|download` | Local engine detection and model downloads |
| `cato tools`, `cato mcp …` | The tool registry, and external MCP servers |

## Reacting to the machine

| Command | What it does |
|---|---|
| `cato sentinel run\|status\|install\|alerts` | The always-alert core: reacts to events without polling |
| `cato awareness [--pause\|--resume]` | Read-only PC awareness: focused window, power, idle, displays |
| `cato cron add\|list\|status\|enable\|remove` | Natural-language scheduling |
| `cato watchdog [error]` | Classify and repair failures |
| `cato artifacts list\|export` | Artifact-centric workspace explorer |
| `cato workspace …` | Per-project isolation |

## Surfaces

| Address | What it is |
|---|---|
| `/` | The room: character, one input line, Systems |
| `/welcome` | An old bookmark; redirects to the room |
| `/companion` | The room: character, one input line, Systems |
| `/control` | The developer console: the probe panels, engine detail, the doctor |
| `/docs` | OpenAPI |
| `/readyz` | Real readiness, the same answer the boot line prints |

The console is for bug reports and for watching a running system. It is reached
from the room's Systems sheet, under Diagnostics, and the room never renders it.

## Environment

Every field is overridable with a `CATO_` prefix (`CATO_MODEL`,
`CATO_HOME`, `CATO_GATEWAY_PORT`, …). `CATO_MOCK_UI=1` enables the console's
mock fixture layer, which is a design tool and is disabled otherwise. Optional
packages degrade to an explicit `unavailable` state with a reason; they never
break import, startup or a test. `requirements-optional.txt` lists them.
