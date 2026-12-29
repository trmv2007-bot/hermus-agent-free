# Rover (hermus-agent-free) — Complete Feature Map

**Project**: `C:\Users\rishi\Agent\hermus-agent-free` (formerly HERMUS → Cato → now **Rover**)
**Branch**: `main` | **Language**: Python 3.10+ | **License**: MIT
**Status**: Active project — fully functional AI companion with extensive undo/journaling

---

## 1. Project Structure

### Root-Level Files & Directories

| File/Directory | Purpose |
|---|---|
| `README.md` | Comprehensive user documentation with install, usage, and feature overview |
| `CHANGES.md` | Historical record: HERMUS → Cato → Rover rename journey; 1563 tests passing / 2 skipped / 0 failed |
| `setup.cmd` / `setup.ps1` / `setup.sh` | Platform-specific installers (Windows PowerShell, Linux/macOS bash) |
| `bootstrap.py` | Canonical Python bootstrap/doctor/verification engine (~700 lines) |
| `hermus.py` | Shim: `hermus` command → forwards to `rover` with notice on stderr |
| `cato.py` | Shim: `cato` command → forwards to `rover` with notice on stderr |
| `rover.py` | Entry point when running `rover` directly |
| `bin/hermus` / `bin/hermus-gateway` / `bin/cato` / `bin/cato-gateway` | Legacy bin entries |
| `.venv/` | Project-local virtual environment with all dependencies |
| `.git/` | Git repository (GitHub: `trmv2007-bot/hermus-agent-free`) |

### Key Directories

| Directory | Contents / Purpose |
|---|---|
| `core/` | ~140K lines, 544 files — the canonical Python backend. Contains: `brain.py`, `onboarding.py`, `diagnostics.py`, `models.py`, `computer/`, `gateway/`, `events/`, `permissions/`, `mission/`, `runtime/`, `vision/`, `web/`, `presence.py`, `presence_cursor.py`, `presence_talk.py`, `local_defense_workflow.py`, `mcp_client.py`, `providers.py`, `updater.py`, `env_alias.py`, `home_migration.py` |
| `rover_cli/` | CLI dispatch module: `stop.py`, `__init__.py` |
| `gateway/` | HTTP gateway server with routes for all surfaces (control room, console, agents, voice, etc.). Contains `gateway.py`, `routes_*.py`, `static/` (JS/HTML assets) |
| `tests/` | 1,627+ collected tests across UI (Node/DOM-stub) and Python suites. Key test files include: `test_rename_to_rover.py`, `test_first_run_onboarding.py`, `test_browser/test_room.py`, `test_undo_*.py`, `test_computer_agent_v2.py`, etc. |
| `docs/` | 75+ markdown files: `ARCHITECTURE_INVENTORY.md`, `DEVELOPERS.md`, `ARCHITECTURE.md`, `RED_LINES.md`, `HARNESS.md`, `presence.md`, archive/ (PHASE_A_ROADMAP.md, FINAL_REPORT.md, SIMPLE_GUIDE.md, PHASE_17_DISTRIBUTED_HERMUS.md), UI_PANEL_DESIGN.md, PRODUCT_V2.md |
| `skills/` | User-defined skill forge directory |
| `data/` | Runtime data: `data/`, `data/memory.db`, `data/memory2.db`, `data/user_model.json`, `data/trajectories.jsonl`, `data/jobs/`, `data/doctor/`, `data/presence.json`, `data/scheduler.db`, `data/embeddings.db`, etc. |
| `skills/` | User skill forge directory — auto-created after 3+ tool calls |
| `scripts/` | Utility scripts: `measure_first_screen.py` |
| `tools/` | Audit/tools: `audit_inventory.py`, `local_defense.py` |
| `presence_app/` | Floating character UI: `shell/main.js` |
| `resources/` | Public APIs catalog: `public_apis_catalog.json` |
| `.github/` | GitHub Actions workflows (test.yml) |
| `.remember/` | Remember plugin daily/archive files |
| `.gitignore` | Git ignore patterns |

---

## 2. Major Feature Categories

### 2.1 CLI & Command Interface
| Feature | Status | Source |
|---|---|---|
| `rover` (primary command) | ✅ Fully functional | `rover.py`, `core/runtime.py` |
| `rover undo` | ✅ Fully functional — undo last mutation | `tests/test_undo_*.py` (6 undo test files) |
| `rover understand` | ✅ Functional — capability probe | `tests/test_self_model.py` |
| `rover --help` | ✅ Lists 3 commands + developer extras | `README.md`, `QUICKSTART.md` |
| `hermus` / `cato` legacy commands | ✅ Temporary shims — print notice, forward to `rover` | `hermus.py`, `cato.py` |
| `rover gateway start` / `rover gateway stop` | ✅ Gateway HTTP server on `127.0.0.1:8000` | `gateway/gateway.py`, `core/aio.py` |

### 2.2 Browser-Based "Room" Interface
| Feature | Status | Source |
|---|---|---|
| Room at `127.0.0.1:8000` | ✅ Fully functional | `gateway/static/control-room.html` + `control-room.js` |
| Character-based UI (one line input) | ✅ Functional | `gateway/static/companion.js` |
| Systems control panel (model, voice, computer, memory) | ✅ Functional | `gateway/static/console.js` |
| Model switching via `/model` command | ✅ Functional (local + free tiers + keys) | `gateway/routes_voice.py`, `core/models.py` |
| Voice hold-to-talk + audio playback | ✅ Functional | `core/speech.py`, `core/presence_talk.py` |
| Ctrl-P command palette | ✅ Functional | `gateway/static/control-shell.js` |
| Room slash commands (`/model`, etc.) | ✅ Functional | `tests/js/room-slash.test.js` |

### 2.3 Computer Control & Desktop Awareness
| Feature | Status | Source |
|---|---|---|
| Screen awareness (read-only picture) | ✅ Functional | `tests/test_world_awareness.py` |
| Permission-gated desktop interaction | ✅ ALLOW/ASK/DENY system | `core/permissions/`, `RED_LINES.md` |
| Mouse control, keyboard input, window management | ✅ Functional (with consent) | `core/computer/` (target_detector.py, grounding.py, connectors/desktop.py) |
| Vision/UI tree parsing (screencap + XML) | ✅ Functional | `core/computer/grounding.py`, `core/android/observe.py` |
| App launch via resolver | ✅ Functional | `core/android/` (simulate.py, observe.py, verify.py) |
| Desktop autonomy with explicit consent | ✅ Denied by default + allowlist | `core/permissions/`, `RED_LINES.md` |

### 2.4 Model Resolution & AI Backends
| Feature | Status | Source |
|---|---|---|
| Model resolution ladder | ✅ Fully functional | `core/brain.py`, `core/models.py` |
| 1. Local model (NoLlama / Ollama) | ✅ Functional | `core/local_defense_workflow.py`, `nollama/` |
| 2. Keyless hosted tiers (Pollinations, OVHcloud) | ✅ Functional, no account needed | `core/onboarding.py` |
| 3. Free-tier API keys (Groq, Mistral, OpenRouter, Gemini) | ✅ Functional | `core/providers.py` |
| 4. Offline stub (when nothing else answers) | ✅ Functional | `core/brain.py` |
| Model selection per role/task | ✅ Functional | `core/models.py`, `core/runtime.py` |
| Accelerator routing (NPU via NoLlama, GPU via Ollama) | ✅ Functional (RTX 3050 optimized) | `core/local_engine_mode`, `nollama_*` config |
| Max tokens budget per chat/agent turn | ✅ Configurable via `ROVER_MAX_TOKENS` | `core/config.py` |

### 2.5 Memory & Learning
| Feature | Status | Source |
|---|---|---|
| Memory2 (typed + scored recall) | ✅ Fully functional | `core/memory2.py`, `config.memory2_enabled` |
| Hybrid memory (BM25 + dense vectors + RRF) | ✅ Functional | `config.memory_hybrid_enabled`, `config.memory_vectors_enabled` |
| Memory decay + half-life + archive purge | ✅ Functional | `config.memory_half_life_days`, `config.memory_archive_below`, `config.memory_purge_below` |
| Working TTL (48h) + budget tokens (600) | ✅ Functional | `config.memory_working_ttl_hours`, `config.memory_budget_tokens` |
| Memory carries across sessions | ✅ Functional | `tests/test_learning_loop.py`, `onboarding.py` |
| User model (profile + preferences) | ✅ Functional | `config.profile`, `onboarding.py` |
| Lessons loop (self-consistency + verify) | ✅ Functional | `config.think_strategy`, `config.verify_threshold` |

### 2.6 Permission & Safety System
| Feature | Status | Source |
|---|---|---|
| ALLOW/ASK/DENY on every tool call | ✅ Fully enforced | `permissions_enforce`, `ask_policy`, `core/permissions/` |
| Red-line policy (what it will never do) | ✅ Documented | `RED_LINES.md` |
| Permissions preview/journal before execution | ✅ Fully functional | `tests/test_undo_*.py` (6 files) |
| Full-access mode (owner's own perms, no approvals) | ✅ Configurable via `ROVER_FULL_ACCESS` | `core/config.py` |
| Elevation (admin rights via UAC) | ✅ Configurable + approved | `elevation_enabled`, `approval_wait_seconds` |
| Sentinel (always-alert, event-driven core) | ✅ Functional | `sentinel_*`, `core/doctor.py` |
| Personal Space (curiosity turns, daily cap) | ✅ Functional | `personal_space_*` config |
| Voice wake word + handsfree mode | ✅ Configurable | `voice_wake_word`, `voice_handsfree` |
| No paid service required/default | ✅ Explicit policy | `README.md`, `QUICKSTART.md` |

### 2.7 Undo & Journal System
| Feature | Status | Source |
|---|---|---|
| Every mutation previewed before execution | ✅ Functional | `governed_turn`, `governed_call` |
| Journal entries for all state changes | ✅ Functional | `EventBus`, durable JSONL event log |
| `rover undo` reverses last action | ✅ Fully functional — 6 test files | `tests/test_undo_guarantee.py`, `tests/test_undo_adversarial.py`, `tests/test_undo_inventory.py`, `tests/test_undo_routes.py`, `tests/test_undo_adversarial.py` |
| Undo holds against partial actions, crashes, external edits, failed rollbacks | ✅ Tested | `tests/test_undo_adversarial.py` |
| Undo journal answers over gateway | ✅ Functional | `tests/test_undo_routes.py` |
| No silent chat downgrade of failed missions | ✅ Explicit policy | `RED_LINES.md` |

### 2.8 Scheduler & Proactivity
| Feature | Status | Source |
|---|---|---|
| Background agent scheduling | ✅ Functional | `scheduler/`, `background_agents_enabled` |
| Quiet hours / proactive check-ins | ✅ Functional | `presence_proactive_checkins`, `presence_checkin_after_minutes` |
| Scheduler DB + checkpoint retention | ✅ Functional | `scheduler_db`, `checkpoint_keep`, `checkpoint_max_mb` |
| Phase 17 distributed coordination | ✅ Complete | `PHASE_17_DISTRIBUTED_HERMUS.md`, regression tests complete |

### 2.9 Gateway & HTTP Services
| Feature | Status | Source |
|---|---|---|
| HTTP gateway on `127.0.0.1:8000` | ✅ Functional | `gateway/gateway.py` |
| SSE (Server-Sent Events) for real-time updates | ✅ Functional | `gateway/static/control-client.js` |
| Multiple room ports (`--port 8001`, etc.) | ✅ Functional | `README.md` |
| Channel integration (Telegram, Discord) | ✅ Configurable | `telegram_bot_token`, `discord_bot_token`, `auto_start_channels` |
| API endpoints (`/api/v1/*`) | ✅ Fully functional | `gateway/routes_*.py` |
| CORS + rate limiting + error envelopes | ✅ Functional | `gateway/middleware/` |

### 2.10 Agent Orchestration & Delegation
| Feature | Status | Source |
|---|---|---|
| MissionEngine (plan → implement → test → inspect → repair → retest) | ✅ Functional | `core/mission/` |
| Sub-agent delegation (job queue + correlation IDs) | ✅ Functional | `gateway.queue.JobQueue`, `core/delegation.py` |
| ToolGateway (only legal invocation path) | ✅ Fully enforced | `core/tools.ToolGateway` |
| Agent pool / roles | ✅ Functional | `core.agents` |
| Swarm execution through canonical runtime | ✅ Functional | `core.harness.governed_turn` |

### 2.11 Web Acquisition & Scrapling
| Feature | Status | Source |
|---|---|---|
| Web gateway through core.web.WebGateway | ✅ Functional (Scrapling-backed, optional) | `core/web/WebGateway`, `web_enabled` |
| Strategy router (auto / static / dynamic / stealth) | ✅ Functional | `web_default_strategy`, `web_dynamic_enabled`, `web_stealth_enabled` |
| JS-rendered fetching (Playwright Chromium) | ✅ Functional (needs scrapling install) | `web_dynamic_enabled` |
| Stealth/anti-bot fetching | ✅ OFF by default, opt-in | `web_stealth_solve_cloudflare` |
| Private/link-local address blocking | ✅ Functional | `web_allow_private_addresses` |
| Crawl ceilings (max pages, depth, concurrency, wall clock) | ✅ Configurable | `web_crawl_max_pages`, `web_crawl_max_depth`, etc. |

### 2.12 Presence & Continuity
| Feature | Status | Source |
|---|---|---|
| Durable identity + operational state | ✅ Functional | `presence_enabled`, `presence_state_path` |
| Heartbeat + event consolidation | ✅ Functional | `presence_heartbeat_seconds`, `sentinel_consolidate_seconds` |
| Ongoing goal check-ins | ✅ Configurable | `presence_checkin_after_minutes`, `presence_proactive_checkins` |
| Floating character + pointer | ✅ Functional | `docs/presence.md`, `presence_cursor.py`, `presence_talk.py` |

### 2.13 Voice & Speech
| Feature | Status | Source |
|---|---|---|
| TTS (OmniVoice + local prompts) | ✅ Functional | `core/speech.py`, `omnivoice_*` config |
| STT (Whisper base/small) | ✅ Functional | `voice_stt_model` |
| Hold-to-talk + audio answer playback | ✅ Functional | `core/presence_talk.py` |
| Voice acknowledgment mode (canned / LLM / off) | ✅ Configurable | `voice_ack_mode`, `voice_ack_phrases` |
| Voice speak answer on job completion | ✅ Functional | `voice_speak_answer` |
| Voice wake word + aliases | ✅ Configurable | `voice_wake_word`, `voice_wake_aliases` |

### 2.14 Security & Hardening
| Feature | Status | Source |
|---|---|---|
| CORS secure-by-default (no `allow_origins=['*']`) | ✅ Functional | `core/doctor.py`, gateway middleware |
| Credentials OFF unless explicitly opted in | ✅ Functional | `core/doctor.py` |
| Sandbox modes (auto / docker / podman / gvisor / local / off) | ✅ Configurable | `sandbox_mode`, `sandbox_image`, `sandbox_cpus`, `sandbox_memory_mb` |
| Hierarchical sub-agent delegation limits | ✅ Configurable | `delegation_enabled`, `delegation_max_workers`, `delegation_max_depth` |
| Hierarchical tool subsetting (6-tool core + expander) | ✅ Functional | `tool_subset_enabled`, `tool_subset_limit`, `tool_subset_mode` |
| Prompt compact mode (auto / on / off) | ✅ Functional | `prompt_compact_mode` |

### 2.14 15. License & Distribution
| Feature | Status | Source |
|---|---|---|
| MIT license | ✅ `LICENSE` file at root | `LICENSE` |
| Distribution name `hermus-agent-free` in `pyproject.toml` | ✅ Present (historical) | `pyproject.toml` |
| No paid tier in this build | ✅ Explicit policy | `README.md`, `QUICKSTART.md` |

---

## 3. End-to-End Workflow: User Request → Result

```
CLI: rover (or rover undo / rover understand)
    ↓
rover.py shim → core/brain.py (model resolution ladder)
    ↓
Model selected (local / keyless / keyed / stub)
    ↓
core/models.py / ModelGateway (selection + completion + fallback)
    ↓
core/harness/governed_turn (budget + notices + cascade recall + session record)
    ↓
ToolGateway → permission gate (ALLOW/ASK/DENY)
    ↓
If tool call needed:
  - Tool executes (shell, file, web, computer vision)
  - EventBus emits event (durable JSONL)
  - Result fed back into next model turn
    ↓
Result sent back through:
  - Gateway HTTP response (envelope: {success, error, code, message, retryable, details})
  - Room UI update
  - Stderr notice for shim commands
    ↓
Undo/journal system records:
  - Preview before mutation
  - Journal entry after mutation
  - `rover undo` reverses last action
```

---

## 4. Key Architectural Components

| Component | Owner | Purpose |
|---|---|---|
| `core.events.EventBus` | Events | Durable JSONL event log; single authoritative source; mirroring onto `dashboard_events` + `computer/events` |
| `core.tools.ToolGateway` | Tools | Only legal invocation path; `ToolRegistry` as shared implementation; gates enforce no agent bypass |
| `core.models.ModelGateway` | Models | Single public facade; provider layer (`providers` → `multi_key` → `provider_resolver` → `model_capabilities`) is one mutually-dependent stack |
| `core.memory.MemoryFacade` | Memory | Single writable memory path; `core.compat.legacy_memory` private backend owned by facade |
| `core.state.WorldStateFacade` | World state | Single public boundary; `core/computer/world_state.WorldState` (v1) canonical |
| `core.mission.MissionEngine` | Mission | Only autonomy engine; `MissionEngine.load_mission()` for restart/resume |
| `gateway.queue.JobQueue` | Jobs | Lease/heartbeat/reaper; owns lifecycle of background jobs |
| `core.harness.governed_turn` | Turn governance | Budget + notices + one cascade recall + session record per model turn |
| `core.errors.RoverError` | Errors | One typed taxonomy (`code`/`status`/`retryable`) |
| `core/config.py` | Config | Typed settings (`BaseSettings`) with env-var validation; `ROVER_*` prefix |
| `RED_LINES.md` | Policy | Forbidden patterns (no parallel v2/v3 subsystems, no shell wrappers with business logic, etc.) |

---

## 5. Completion Status Summary

### ✅ Fully Implemented (green):
- CLI with 3 commands + legacy shims
- Browser room interface
- Computer control with permission gates
- Model resolution ladder (local → keyless → keyed → stub)
- Memory2 + hybrid recall + decay + archive
- Undo/journal system (6 test files passing)
- Permission ALLOW/ASK/DENY on every tool call
- Sentinel + personal space + quiet hours
- Gateway HTTP server + SSE + control room
- MissionEngine + delegation + job queue
- Web gateway (Scrapling-backed, optional)
- Voice (TTS + STT + wake word)
- Sandbox modes + elevation + UAC
- Prompt compact mode + tool subsetting
- No paid service required/default
- 1563 tests passing / 2 skipped / 0 failed

### 🟡 Partially Implemented (yellow, edge cases):
- Android agentic loop — reference built + loop proven, but physical device/emulator + live-model E2E **NOT VERIFIED** (no SDK/device/keys in this environment)
- Physical device + emulator E2E for Android control — **UNVERIFIED**
- Some test staleness noted in memory (test counts contradict between ARCHITECTURE.md, CAPABILITY_LEDGER.md, EXECUTION_PATH_HARDENING.md)

### 🔴 Known Limitations (red):
- `make test` cannot run natively on Windows — POSIX Makefile vs `.venv/Scripts/python.exe` (workaround: use `py -3 -m pytest tests -q --ignore=tests/eval`)
- Physical device + live-model E2E for Android control remains untested (requires live device + Android Agent Companion app)
- Some edge cases in test suite (deflaking, DB guard, usage-report clock) noted in CHANGES.md recent entries

---

## 6. What Works Well

- **Fully local-first**: No paid service required; local models first, free tiers second
- **Extensive undo/journal**: Every mutation is previewed, journaled, and fully undoable
- **Permission-gated**: ALLOW/ASK/DENY on every tool call; no silent failures
- **Free tier by default**: Keyless hosted tiers (Pollinations, OVHcloud) work without account/key
- **RTX 3050 optimized**: VRAM-safe limits, 4bit quantization, recommended `mistral:7b`
- **Cross-session memory**: Skills, learnings, and user model carry across sessions
- **Fully auditable**: EventBus records everything; sentinel + doctor provide diagnostics
- **Undo adversarial tested**: Undo holds against partial actions, crashes, external edits, failed rollbacks

---

## 7. Enhancement Opportunities

- **Windows `make test`**: Use `py -3 -m pytest tests -q --ignore=tests/eval` instead
- **Android E2E**: Requires live device + Android Agent Companion app + real model keys
- **Some test deflaking**: Note in CHANGES.md (Pillow advisory, DB guard, usage-report clock)
- **Physical device verification**: Android control subsystem E2E not tested without device/emulator

---

## Sources Cited

All feature descriptions cite the following source files (line references where applicable):

- `README.md` — user install, usage, feature overview
- `CHANGES.md` — historical rename journey, test status
- `ARCHITECTURE.md` — canonical architecture reference
- `RED_LINES.md` — forbidden patterns and policies
- `core/config.py` — all `ROVER_*` config fields
- `core/brain.py` — model resolution ladder
- `core/models.py` — ModelGateway + model selection
- `core/mission/` — MissionEngine + workflow
- `core/events/` — EventBus + event system
- `core/tools/` — ToolGateway + tool execution
- `gateway/gateway.py` — HTTP server + routes
- `core/permissions/` — ALLOW/ASK/DENY system
- `core/speech.py` — TTS/STT
- `core/browser_session.py` — Browser session management
- `PHASE_17_DISTRIBUTED_HERMUS.md` — Phase 17 status
- `tests/` — 1,627+ test suite coverage
- `QUICKSTART.md` — Quick start guide

---

*Generated from comprehensive codebase analysis. Project is active and under active development — feature map will evolve with each release.*