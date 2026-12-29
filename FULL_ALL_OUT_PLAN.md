# FULL ALL-OUT PLAN: Rover OS-Level AI Agent Harness

## Objective
Transform Rover into a clear, simple OS-level AI agent harness that feels like regular apps people use. Full permission to remove unnecessary things, simplify UX, and consolidate configuration.

## Current State Assessment
- **1,627+ tests** passing (1563 passed, 2 skipped, 0 failed)
- **30+ feature categories** currently implemented
- **23+ env vars** scattered across the codebase
- **8+ tabs** in control room (redundant, confusing)
- **Vanilla JS frontend** — no framework, custom-built
- **Full-access mode** already wired but not documented/default

## Phases

### Phase 1: Configuration Consolidation (Immediate)
Reduce 23 env vars to 7 core settings that govern all behavior.

#### 7 Core Settings:
1. `ROVER_FULL_ACCESS` — OS agent mode (on/off)
2. `ROVER_SANDBOX` — process isolation: auto|docker|podman|gvisor|local|off
3. `ROVER_PERMISSIONS_ENFORCE` — enforce ALLOW/ASK/DENY (on/off/warn)
4. `ROVER_ASK_POLICY` — "allow" (backward-compatible) | "deny" (strict)
5. `ROVER_MODEL` — model selection: pooled/pooled-model, local, ollama/...
6. `ROVER_MAX_TOKENS` — output token budget (int, default 16384)
7. `ROVER_VRAM_LIMIT` — VRAM safe limit in GB (int, default 7)

#### Deprecation Plan:
- All 23 existing env vars remain as **aliases** for backward compatibility
- New `rover config` command shows consolidated view
- `rover config reset` restores all 23 vars from the 7 core settings
- Deprecation warnings for 90 days, then remove old vars

#### Files to Modify:
- `core/config.py` — add 7 core settings + alias system
- `core/permissions.py` — refactor to use core settings
- `QUICKSTART.md` — 3-step setup using core vars
- `OS_AGENT_GUIDE.md` — updated for new config system

### Phase 2: UX Simplification (Control Room)
Reduce 8 tabs to 3 essential tabs, simplify JS, make it feel like regular apps.

#### 3 Essential Tabs:
1. **Chat** — Input line + streaming answer + plan steps above
2. **Systems** — Model, voice, computer, memory — 4 sentences + 1 fix command
3. **Diagnostics** — VRAM monitor, permissions status, emergency stop, config view

#### Removed (unnecessary):
- Agent CRUD tab (redundant — already in Systems panel)
- Skills forge tab (harvesting is experimental, not daily use)
- Proactive scheduler tab (phase 17, not yet production-ready)
- Web acquisition monitoring (separate tool)
- Empty/help tabs with no function

#### JS Simplifications:
- Remove companion.js complexity — reduce to 3 core functions
- Streamline control-room.js — remove redundant event handlers
- Consolidate CSS — hud.css + rover.css + control.css → single app.css
- Remove nexus-mock.js (unused)
- Simplify browse.js to single-purpose file

#### Files to Modify:
- `gateway/static/control-room.js` — simplify to 500 lines max
- `gateway/static/hud.js` — consolidate with control-room.js
- `gateway/static/control.css` → `gateway/static/app.css`
- `gateway/static/companion.js` — reduce to 200 lines
- `gateway/static/browse.js` — simplify to essentials

### Phase 3: OS Agent Mode Deep Integration
Make `full_access=True` the clear path for OS agent, with proper safety.

#### Changes:
- `ROVER_FULL_ACCESS=1` is the "ON" position — documented as the OS agent mode
- All non-red-line actions bypass approval gates
- Sandbox disabled, web private-address blocking disabled
- Emergency stop always live (can't be disabled)
- Zone-red actions always DENY (credential access, etc.)

#### New Commands:
- `rover os-agent enable` — set ROVER_FULL_ACCESS=1, configure sandbox=off
- `rover os-agent disable` — reset to normal mode
- `rover config view` — show 7 core settings + aliases
- `rover understand` — concise capability map (replaces complex browser probes)

#### Files to Modify/Create:
- `rover_cli/` — add os-agent, config, understand commands
- `core/computer/controller.py` — enhance full_access flow
- `OS_AGENT_GUIDE.md` — rewrite for new config system

### Phase 4: Testing & Safety
Ensure everything still works, safety controls remain.

#### Tests to Update/Add:
- `tests/test_full_access.py` — new test suite for OS agent mode
- Update `tests/test_console_state.py` — drain VRAM lock
- Update `tests/test_dependency_audit.py` — account for config consolidation
- Ensure 1563 tests still pass

#### Safety Guarantees:
- Emergency stop always active (can't be disabled)
- Zone-red actions always DENY (credential access, etc.)
- `ROVER_FULL_ACCESS` defaults to `False` — safe by default
- `rover config reset` restores all defaults

### Phase 4: GitHub Integration
Push to GitHub for revert capability.

#### Git Workflow:
```bash
# Current state (safe)
git commit -m "SAFE_STATE_before_full_all_out"

# Make changes on branch
git checkout -b ux-simplification-main main

# Push to GitHub
git remote -v  # verify remote exists
git push ux-simplification-main

# To revert:
git checkout main
git reset --hard <safe_commit_hash>
```

## Execution

I will now proceed with Phase 1: Configuration Consolidation, making Rover's settings clear like regular apps (7 core settings instead of 23 scattered env vars), then Phase 2: UX Simplification, then Phase 3: OS Agent Mode Deep Integration, and Phase 4: GitHub push.

**Every change will maintain backward compatibility** — all 23 old env vars remain as aliases for 90 days with deprecation warnings.

Let me begin Phase 1.