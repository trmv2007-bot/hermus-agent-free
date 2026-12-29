# Rover Quickstart

## 3-Step Setup

### Step 1: Install

**Windows (PowerShell):**
```powershell
git clone https://github.com/trmv2007-bot/hermus-agent-free
cd hermus-agent-free
.\setup.cmd
```

**Linux/macOS:**
```bash
git clone https://github.com/trmv2007-bot/hermus-agent-free
cd hermus-agent-free
./setup.sh
```

That's the whole install. It creates a project-local `.venv`, installs the packages, and opens the room on `127.0.0.1:8000`. It never touches your documents, and re-running the setup command is safe: it repairs what is already there. The first one takes a few minutes — it downloads Python packages and one Chromium for the browser tools, one phase at a time.

Without Git yet? This one-liner downloads the same tree as a zip instead, into `%USERPROFILE%\rover` on Windows or `~/rover` elsewhere:

```powershell
$p = Join-Path $env:TEMP "rover-install.ps1"
Invoke-WebRequest -UseBasicParsing "https://raw.githubusercontent.com/trmv2007-bot/hermus-agent-free/main/install.ps1" -OutFile $p
powershell.exe -NoProfile -ExecutionPolicy Bypass -File $p
```

```bash
curl -fsSL https://raw.githubusercontent.com/trmv2007-bot/hermus-agent-free/main/install.sh | bash
```

### Step 2: Start Rover

```powershell
# Basic start (recommended for first time)
.\rover

# With OS agent mode (full permissions, no approval cards):
$env:ROVER_FULL_ACCESS = "1"
.\rover
```

### Step 3: Use it

Three commands. That's the whole command line:

```bash
./rover              # start the room, open at 127.0.0.1:8000
./rover undo         # undo the last thing it changed
./rover understand   # what it can and cannot do on this machine
```

### Optional: OS Agent Mode

Set `ROVER_FULL_ACCESS=1` for full OS-level agent permissions:
- No approval cards for non-red-line actions
- Sandbox disabled
- Web private-address blocking disabled
- Emergency stop always live
- Zone-red actions (credential access, etc.) always DENY

```powershell
$env:ROVER_FULL_ACCESS = "1"
.\rover
```

## What it will not do

- **Nothing changes without a way back.** Every mutating action is previewed, journaled and undoable with `rover undo`.
- **No paid service is required or default.** Local models first, free tiers second. There is no paid tier in this build.
- **Nothing interrupts you.** No modal, no focus steal, no notification while you are typing, in a call, or fullscreen; proactive surfaces batch into a digest.

## Build status

1563 passed / 2 skipped / **0 failed**.

---

Need help? `./rover understand` answers "what can and cannot do on this machine" with a concise read-only picture of capabilities, permissions, and sandbox status.