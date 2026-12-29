# Rover — quickstart

A free companion that runs on your own computer. This page is enough to install it,
open it, and get a real answer. The developer path is at the bottom.

The story is the same everywhere: **install → it answers before it asks → the room →
three commands.** The README says it in the same order; `docs/DEVELOPERS.md` holds
everything a person never needs.

---

## 1. Install

**Windows 10/11** — open PowerShell and paste this:

```powershell
$p = Join-Path $env:TEMP "rover-install.ps1"
Invoke-WebRequest -UseBasicParsing "https://raw.githubusercontent.com/trmv2007-bot/rover-agent-free/main/install.ps1" -OutFile $p
powershell.exe -NoProfile -ExecutionPolicy Bypass -File $p
```

**macOS, Linux, WSL or Termux** — paste this in a terminal:

```bash
curl -fsSL https://raw.githubusercontent.com/trmv2007-bot/rover-agent-free/main/install.sh | bash
```

It takes a few minutes, installs into its own folder, never touches your
documents, and running it twice is safe.

## 2. It answers before it asks you anything

You do not need a local model or a key for a first answer. With neither, Rover
answers through a free endpoint that needs no account — Pollinations first,
OVHcloud AI Endpoints beneath it — and the room says once, under that answer,
that your words left the machine.

The installer offers a model on your own computer only when nothing else can
answer, because local is faster and nothing leaves the machine:

```
No model was found on this machine. Install Ollama (free, no account) and
download llama3.2:1b?  [Y/n]
```

Say yes: about 0.6 GB, once, no account, no cost. Say no and the keyless tier
keeps answering. It does not ask for a key; if you want a larger allowance, the
Model row in Systems names the exact variable to add.

## 3. Open it

The installer puts Rover in its own folder and does not add it to `PATH`, so start
from there:

```bash
cd ~/rover-agent-free && ./rover
```

Windows, in PowerShell:

```powershell
cd $env:USERPROFILE\rover-agent-free; .\rover
```

That is the whole command. If Rover is not installed it installs first; if it is
not running it starts on `127.0.0.1` only; then it opens the room at
**http://127.0.0.1:8000/**. A gated gateway (`ROVER_GATEWAY_TOKEN`) gets the token
in the address it opens, so the room works on the first try.

There is no first-run questionnaire. Rover records the model it resolved by
measurement, keeps the name `Rover`, and applies the safe policy: it asks before
touching a file or running a command. The room opens on your first useful answer.
If nothing can answer, it says so once and Systems names the command that fixes
it. It does not pretend.

## 4. Use it

After that, the room is one character and one input line. Type, press Enter, read.
Stop is the same button while a turn runs, and an action that needs your yes
arrives as one card in the conversation.

The one quiet control, **Systems**, answers what it can do here in four sentences —
model, voice, computer, memory — and names the single command that fixes anything
missing. Nothing in it is needed to use the product. Everything else the console
can do is behind Diagnostics inside it, and opens only when you ask.

<img src="docs/assets/rover-systems.png" alt="Systems: four sentences about model, voice, computer and memory, with Diagnostics folded away" width="820">

### The three commands

```bash
./rover              # install it if needed, start it, and open the room
./rover undo         # undo the last thing it changed
./rover understand   # what it can and cannot do on this machine
```

Nothing else on the command line is needed to use Rover. The terminal chat is
still there as `./rover tui`, for working without a browser.

---

## Common questions

**Does it cost anything?** No. Local models are free. The free-tier keys are free
plans with no card. There is no paid tier in this build.

**Does my data leave my computer?** Not with a local model. Only a free-tier key
sends your words to that provider, and never in the default setup.

**Where are my files?** Rover keeps everything in `~/.rover` (Windows:
`C:\Users\<you>\.rover`). Deleting that folder resets it completely, and nothing
outside it is touched.

**How do I change the model or its permissions later?** Open **Systems** in the
room. The Model row names what answered and the one command that changes it; the
permission policy is the same one the approval card enforces.

**Nothing answers.** Run `rover understand` — it prints what can answer here and
what it cannot. `rover doctor` prints the full diagnosis if that is not enough.

**I changed something I did not mean to.** `rover undo` puts the last journaled
change back; `rover undo --list` shows the last few.

---

# Developer path

Everything below assumes you are changing the code. The complete list, grouped by
what each command is for, is `docs/DEVELOPERS.md`.

## From a clone

```bash
git clone https://github.com/trmv2007-bot/rover-agent-free.git
cd rover-agent-free
./setup.sh            # Windows: .\setup.cmd
```

`setup.sh` / `setup.ps1` own host detection and packages; `bootstrap.py` owns the
virtualenv, dependencies, data layout and the live Doctor. Useful forms:

```bash
./setup.sh --verify-only     # change nothing, just run the Doctor
./setup.sh --repair          # repair a broken .venv and retry
./setup.sh --skip-optional   # required packages only
```

## Checks

```bash
make test        # pytest tests/ (skips tests/eval), about a minute
make lint        # ruff, whole tree, line length 130
make typecheck
make selfcheck   # offline self-test on mock/mock with a scoreboard
```

`test`, `lint` and `typecheck` must stay green. New behaviour gets a test; the
README's build-status table cites the test behind every row.

## Surfaces

| Address | What it is |
|---|---|
| `/` | The room: character, one input line, Systems |
| `/welcome` | An old bookmark; redirects to the room |
| `/companion` | The room: character, one input line, Systems |
| `/control` | The developer console: probe panels, engine detail, the doctor |
| `/docs` | OpenAPI |
| `/readyz` | Real readiness, the same answer the boot line prints |

## Optional integrations

Optional packages degrade to an explicit `unavailable` state with a reason; they
never break import, startup or a test. `requirements-optional.txt` lists them.

## Environment

Every field is overridable with a `ROVER_` prefix (`ROVER_MODEL`,
`ROVER_HOME`, `ROVER_GATEWAY_PORT`, …). `ROVER_MOCK_UI=1` enables the console's
mock fixture layer, which is a design tool and is disabled otherwise.
