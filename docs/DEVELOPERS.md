# Developers

Everything `rover --help` lists under **Developers** is here, with one line per
command. None of it is needed to use the product. The three commands a person
needs are on the first screen of `rover --help`:

```
./rover              install it, or start it and open the room
./rover undo         undo the last thing it changed
./rover understand   say what it can and cannot do on this machine
```

The launcher is `./rover` (`bin/rover`) on Linux, macOS, WSL and Termux, and
`.\rover` (`rover.cmd`) on Windows. It is not installed on `PATH`: run it from the
folder the installer used (`~/rover-agent-free` or
`%USERPROFILE%\rover-agent-free`), or add that folder to `PATH` yourself.

`rover tui` is the terminal chat that used to be the default, kept for working
without a browser.

---

## From a clone

```bash
git clone https://github.com/trmv2007-bot/rover-agent-free.git
cd rover-agent-free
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
ROVER_HOME="$(mktemp -d)" ROVER_DATA_DIR="$ROVER_HOME/data" python -m pytest -q tests
```

`tests/conftest.py` refuses to start a session whose `ROVER_HOME` is inside the
real user home, because a suite once deleted a person's setup record.

## Running it

| Command | What it does |
|---|---|
| `rover` | Install if needed, start the gateway on `127.0.0.1`, open the room |
| `rover gateway start [--port N] [--host H]` | The gateway on its own; binds `127.0.0.1` unless `--host` or `ROVER_GATEWAY_HOST` says otherwise. Any other interface refuses to start without `ROVER_GATEWAY_TOKEN`; with no token configured, gated routes answer loopback peers only. |
| `rover gateway service [--port N] [--host H]` | The same gateway kept up: starts it, starts it again whenever it exits, and leaves a gateway that is already serving alone. Binds `127.0.0.1` by default. This is the action a logon task runs. |
| `rover tui` | Terminal chat |
| `rover doctor` | Full installation and runtime diagnosis |
| `rover bootstrap` | Setup and health in one idempotent command |
| `rover check` | Offline selfcheck on `mock/mock` with a scoreboard |
| `rover update` | Pull a newer version from GitHub |
| `rover jobs list`, `jobs status <id>`, `jobs events <id>` | Inspect the durable job log |

## What it knows and what it may change

| Command | What it does |
|---|---|
| `rover understand [--json]` | The capability section the prompt carries, with the probe behind it |
| `rover improve "<goal>" [--plan-only]` | Draft and test a change to itself in an isolated worktree; never applies it |
| `rover presence status\|start\|stop\|install` | The desktop presence shell, its live state and its heartbeat |
| `rover powers list\|registry` | The capability ledger: current, missing and discovered powers (the runtime ledger is `<ROVER_HOME>/CAPABILITY_LEDGER.md`; the tracked copy at the repo root is the shipped template) |
| `rover profile create\|list\|use` | Agent personas with independent memory and system prompt |
| `rover skill list`, `rover forge …` | Skills, and harvesting, validating and quarantining them |
| `rover mem2 …`, `rover embed …` | Typed long-term memory and semantic indexing |
| `rover context get\|preference\|goal\|focus\|project` | Persistent personal context |

## Safety and undo

| Command | What it does |
|---|---|
| `rover undo [id]`, `rover undo --list` | Undo the last journaled action, or list and undo one by id |
| `rover undo --recover` | Undo every action an interrupted process left unfinished, from the journal alone |
| `rover perms …` | ALLOW / ASK / DENY per tool |
| `rover safety report\|preflight\|scan-folder` | Autonomy safety reports and the preflight scan |
| `rover emergency stop\|resume\|status` | The global red-line stop |
| `rover rollback …` | Checkpoints and transactional rollback |
| `rover sandbox status\|run\|python` | Sandbox backends, and running a command or code in one |
| `rover verify …` | Domain verification subsystem |

## Work, agents and missions

| Command | What it does |
|---|---|
| `rover run "<goal>"` | The autonomous plan / act / verify / repair loop |
| `rover mission start\|status\|list` | Objective-driven missions with verification |
| `rover plan …` | DeepThink plan persistence and resume |
| `rover agent start\|list\|stop` | Persistent background agents |
| `rover subagent …`, `rover delegate …` | Parallel sub-agents and JSON-RPC workers |
| `rover counsel run "<question>"` | A council of models that plans, critiques and synthesises |
| `rover swe run "<task>"` | Software-engineering mode: inspect, edit, build, test, review |
| `rover research "<question>"` | Multi-source web research with citations |
| `rover computer …`, `rover screen …` | The computer agent, and screen recording/verification |
| `rover eval …` | Measure thinking strategies |

## Models, routing and harnesses

| Command | What it does |
|---|---|
| `rover harness run\|models\|compare` | Task suites against any configured model, with reports |
| `rover router choose` | Per-step model selection |
| `rover fleet …` | Distribute tasks across several models and keys |
| `rover multikey …` | Any OpenAI-compatible key: health, models, rate limits |
| `rover multiai …` | Several AIs talking to each other |
| `rover api …` | Register a custom HTTP API as a tool |
| `rover engine status\|install\|start\|download` | Local engine detection and model downloads |
| `rover tools`, `rover mcp …` | The tool registry, and external MCP servers |

## Reacting to the machine

| Command | What it does |
|---|---|
| `rover sentinel run\|status\|install\|alerts` | The always-alert core: reacts to events without polling |
| `rover awareness [--pause\|--resume]` | Read-only PC awareness: focused window, power, idle, displays |
| `rover cron add\|list\|status\|enable\|remove` | Natural-language scheduling |
| `rover watchdog [error]` | Classify and repair failures |
| `rover artifacts list\|export` | Artifact-centric workspace explorer |
| `rover workspace …` | Per-project isolation |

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

Every field is overridable with a `ROVER_` prefix (`ROVER_MODEL`,
`ROVER_HOME`, `ROVER_GATEWAY_PORT`, …). `ROVER_MOCK_UI=1` enables the console's
mock fixture layer, which is a design tool and is disabled otherwise. Optional
packages degrade to an explicit `unavailable` state with a reason; they never
break import, startup or a test. `requirements-optional.txt` lists them.
