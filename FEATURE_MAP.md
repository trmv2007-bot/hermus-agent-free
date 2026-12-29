# Rover Feature Map — Comprehensive

## 1. Full Project Structure

```
C:\Users\rishi\Agent\hermus-agent-free/
├── .env, .env.example                    # Configuration
├── .github/                              # CI/CD
├── .pytest_cache/, .remember/            # Caches
├── .venv/                                # Python virtual env
├── ARCHITECTURE.md                       # Canonical architecture reference
├── AUTONOMY_BOUNDARIES.md                # Autonomy boundaries
├── CAPABILITY_LEDGER.md                  # Capability ledger
├── CHANGES.md                            # Change history
├── CONTRIBUTING.md                       # Contributing guide
├── Makefile                              # Build/test commands
├── README.md                             # User-facing documentation
├── RoverLauncher.cmd, rover.cmd          # CLI launchers
├── activate.sh                           # Shell activation
├── bootstrap.py                          # Project bootstrap
├── install.ps1, install.sh, install_*.sh # Installers
├── rover.py                              # CLI shim
├── cato.py, cato-gateway                 # Legacy gateway references
├── core/                                 # Core package (~300 modules)
│   ├── __init__.py                        # Package marker
│   ├── agent.py                           # RoverAgent main loop
│   ├── models/gateway.py                  # ModelGateway facade
│   ├── tools/gateway.py                   # ToolGateway facade
│   ├── tool_registry.py                   # Tool auto-discovery + executors
│   ├── contracts.py                       # Type definitions (EventEnvelope, etc.)
│   ├── events/bus.py                      # Canonical EventBus
│   ├── events/envelope.py                 # Event envelope type
│   ├── permissions.py                     # ALLOW/ASK/DENY permission system
│   ├── undo.py                            # Undo/journal system
│   ├── memory/                            # Memory subsystem
│   ├── memory2.py                         # Memory 2.0 (vector store)
│   ├── state/                             # State management
│   ├── computer/                          # Computer control subsystem
│   ├── models/                            # Model selection/resolution
│   ├── brain.py                           # Core reasoning engine
│   ├── llm.py                             # LLM adapter layer
│   ├── config.py                          # Runtime configuration
│   ├── doctor.py                          # Diagnostics/health
│   ├── errors.py                          # Error taxonomy
│   ├── trajectory.py                      # Execution trajectory
│   ├── autonomy.py                        # Autonomy engine
│   ├── integration hooks
├── gateway/                              # HTTP gateway layer
│   ├── gateway.py                         # HTTP transport + middleware
│   ├── routes_console.py                  # Console manifest routes
│   └── control/                           # Control room UI
├── tests/                                # ~350 test files
│   ├── test_undo_guarantee.py           # Undo guarantee tests
│   ├── test_undo_adversarial.py         # Undo robustness tests
│   ├── test_architecture_gates.py       # Architecture gate tests
│   ├── test_capability_flows.py         # Capability flow tests
│   ├── test_self_model.py               # Self-model tests
│   ├── test_learning_loop.py            # Learning loop tests
│   └── ... (300+ more)
├── skills/                               # Agent skills
├── data/                                 # Runtime data
├── missions/                             # Mission definitions
├── pentest/                              # Pentest modules
├── tools/                                # Tool implementations
│   └── gateway.py                         # Tool gateway
├── android_companion/                    # Android bridge
├── presence_app/                         # Floating character
├── scripts/                              # Utility scripts
├── staging_area/, staging_integration/   # Integration staging
└── workspace/                            # Working directory
```

## 2. Major Feature Categories

| Category | Description | Source Files |
|---|---|---|
| **CLI & Room** | User interaction: `rover` command, input line, character display, Systems panel | `rover.py`, `rover_cli/`, `gateway/control.html` |
| **Model Resolution** | Model selection ladder: local → keyless → keyed → stub; capability-aware resolution | `core/models/gateway.py`, `core/provider_resolver.py`, `core/model_capabilities.py` |
| **Tool Execution** | Tool invocation through ToolGateway with permission gating, preview, journaling | `core/tools/gateway.py`, `core/tool_registry.py`, `core/permissions.py` |
| **Computer Control** | Desktop interaction: pointer movement, clicks, typing, screen analysis, app control | `core/computer/controller.py`, `core/computer/tools.py`, `core/computer/grounded_controller.py` |
| **Undo/Journal System** | Full reversion guarantee: every mutation journaled before execution, previewable, undoable | `core/undo.py`, `core/permissions.py` (integrated) |
| **Permission System** | ALLOW/ASK/DENY decision framework with risk classification, approval cards, audit log | `core/permissions.py`, `core/config.py` |
| **EventBus** | Canonical durable event bus: publish → subscribe/replay → UI projection | `core/events/bus.py` |
| **Memory System** | Curated + typed memory: semantic recall, persistence across sessions, decay lifecycle | `core/memory/`, `core/memory2.py` |
| **Model Gateway** | Single facade for provider discovery, capability negotiation, fallback selection, health tracking | `core/models/gateway.py` |
| **Mission Engine** | Task planning, execution, pause/resume, completion, autonomy lifecycle | `core/mission.py`, `core/autonomy.py` |
| **Agent Pool/Roles** | Named agent registry, delegation, sub-agent spawning, role-based task distribution | `core/agents/`, `core/agent_manager.py` |
| **Web Acquisition** | Browser control, web navigation, extraction, crawling via Scrapling backend | `core/web/`, `core/browser_session.py` |
| **Voice/TTS/STT** | Text-to-speech, speech synthesis, voice commands, accessibility | `core/speech.py`, `core/voice/` |
| **Android Control** | ADB transport, UI tree dumping, app launching, consent-gated remote control | `core/android/` |
| **Safety & Red Lines** | Red-line policy, safety policy assessment, emergency stop, policy enforcement | `core/safety_policy.py`, `core/permissions.py` |
| **Gateway HTTP Layer** | CORS, rate limiting, request ID, envelope middleware, lifecycle management | `gateway/gateway.py`, `core/console.py` |
| **Scheduling** | Proactive scheduling, phase-based automation, phase8 scheduler | `core/proactive.py`, `core/scheduler/` |
| **Skills/Forge** | Skill management, harvesting, skill forge distillation, skill library | `core/skill_manager.py`, `core/skill_forge.py` |
| **Council/Deliberation** | Multi-AI council sessions, voting, plan synthesis | `core/counsel/` |
| **Embeddings/Vector Search** | Hybrid BM25+dense retrieval, semantic search, embedding store | `core/embeddings.py` |
| **Dashboard/Control Room** | Systems tab, console manifest, panel-driven UI, real-time projections | `gateway/static/control*.js`, `core/console.py` |

## 3. Completion Status

| Feature | Status | Notes |
|---|---|---|
| Model resolution ladder (local→keyless→keyed→stub) | ✅ Fully implemented | `core/models/gateway.py`, `core/provider_resolver.py` |
| Tool gateway with permission gating | ✅ Fully implemented | `core/tools/gateway.py`, integrated with `core/permissions.py` |
| Undo/journal system (preview → journal → undo) | ✅ Fully implemented | `core/undo.py`, 31 undo test suites pass |
| Permission ALLOW/ASK/DENY system | ✅ Fully implemented | `core/permissions.py`, 20+ permission test suites |
| EventBus with durable log | ✅ Fully implemented | `core/events/bus.py`, JSONL persistence |
| Computer control (pointer, clicks, typing) | ⚠️ Partially working | GUI tools DENY by default; requires explicit approval; E2E untested without device |
| Voice/TTS functionality | ✅ Implemented | `core/speech.py`, TTS working locally |
| Model selection with capability probing | ✅ Fully implemented | `core/models/gateway.py`, `core/model_capabilities.py` |
| Mission engine (plan → execute → complete) | ✅ Fully implemented | `core/mission.py`, behavioral proofs pass |
| Skill management/harvesting | ✅ Implemented | `core/skill_manager.py`, `core/skill_forge.py` |
| Web browser control | ⚠️ Partially working | Browser tools available; network risk requires ASK approval |
| Android control subsystem | ⚠️ Reference built, E2E unverified | `core/android/`; physical device/emulator E2E not verified |
| Dashboard control room UI | ✅ Fully implemented | `/control` endpoint; all legacy surfaces deleted |
| Proactive automation/scheduling | ✅ Implemented | `core/proactive.py`, phase8 scheduler |
| Embedding-based memory search | ✅ Fully implemented | `core/embeddings.py`, hybrid BM25+vector |
| Gateway HTTP middleware (CORS, rate limit, envelope) | ✅ Fully implemented | `gateway/gateway.py` |

## 4. End-to-End Workflow

```
User Input (CLI / Room → 
  │
  ▼
rover.py CLI entry → 
  │
  ▼
core.harness.governed_turn() ──▶ ModelGateway.llm() (model resolution)
  │                                                  │
  │                                                  ▼
  │                                              ToolGateway.execute() ──▶ Permission Gate
  │                                                  │           │
  │                                                  ▼           ▼
  │                                              Tool execution   DENY/ASK/ALLOW
  │                                                  │           │
  │                                                  ▼           ▼
  │                                              ToolResult ←─────┘
  │                                                  │
  │                                                  ▼
  │                                          EventBus.publish() ──▶ UI projection
  │                                                  │
  │                                                  ▼
  │                                          Live state update ──▶ Memory store
  │                                                  │
  │                                                  ▼
  │                                          Model outcome recording ──▣ Circuit/Stats
  │
  ▼
ModelGateway.chat() / complete() returns LLMResponse
  │
  ▼
ToolResult + content → Room displays answer + plan steps
  │
  ▼
Operator approves ASK decisions via Approvals tab
  │
  ▼
Undo journal available via rover undo
```

Key tracing flow:
- **Trace ID**: Generated per turn → propagated through ToolGateway._execute_raw → emitted in EventEnvelope
- **Mission ID / Run ID**: Carried through delegation jobs, inherited by sub-agents
- **Every component** feeds the same EventBus with trace_id/mission_id

## 5. Key Architectural Components

### EventBus
- **Ownership**: `core.events.EventBus` — single authoritative source
- **Persistence**: Durable JSONL event log (append-only)
- **API**: `publish(envelope)`, `subscribe(event_type)`, `replay(since_cursor)`, `cursor` property
- **UI projection**: Dashboard is a projection of snapshot + replay, never owns truth

### ToolGateway
- **Ownership**: `core.tools.ToolGateway` — one legal invocation path
- **Contract**: Descriptor resolution → permission gate → execution → typed ToolResult
- **Events**: Emits EventEnvelope on every tool call (started/ succeeded/failed)
- **Fallback chains**: Registry-level retry/alternate tools (Phase 4, P3)
- **One invocation contract**: No caller invokes subprocess/pyautogui directly

### ModelGateway
- **Ownership**: `core.models.ModelGateway` — one public facade
- **Resolution ladder**: Local model → keyless tier (Pollinations/OVH) → free-tier key → offline stub
- **Capability negotiation**: `negotiate_capabilities()`, `select_compatible_model()`
- **Fallback selection**: Ordered fallbacks, circuit breakers, per-model telemetry
- **One entry point**: `llm()`, `chat()`, `chat_with_fallback()`, `select_model()`

### Permission System (ALLOW/ASK/DENY)
- **Risk categories**: READ, WRITE, EXECUTE, NETWORK, GUI, ADMIN, CREDENTIALS
- **Default decisions per tool**: Predefined in `DEFAULT_POLICY` dict
- **Override mechanisms**: Per-agent, per-tool allow/deny lists, full_access mode
- **Approval cards**: Created for ASK decisions; consumable single-use grants
- **Emergency stop**: Red-line brake that cannot be re-enabled by allowlists
- **Safety policy**: Zone classification (green/yellow/red) per-tool action

### Undo/Journal System
- **Pre-action journaling**: Entry written BEFORE action executes
- **Content-addressed blob store**: SHA256 of prior bytes, stored separately
- **5 reversible tool classes**: file operations, shell (git worktree), settings, memory, desktop
- **5 undo failure modes**: partial success, post-write error, process death, file changed under us, rollback failure
- **Guarantee**: "Every mutation previewed, journaled and undoable with `rover undo`"

### Model Resolution Ladder
1. **Local model** — on machine, no key, no rate limit (Ollama)
2. **Keyless tier** — Pollinations, then OVHcloud AI Endpoints (free, no account)
3. **Free-tier key** — Groq, Mistral, OpenRouter, Gemini (no card required)
4. **Offline stub** — Named explicitly; fails honestly if unreachable

Selection uses `ModelGateway.select()` with requirement scoring (tools, vision, reasoning, context window).

## 6. What Works Well vs What Needs Enhancement

### ✅ Working Well

| Area | Evidence |
|---|---|
| Model resolution | All 4 rungs functional; on-boarding test proves model selection |
| Undo/journal | 31 test suites pass; adversarial undo tests pass; content-addressed blobs work |
| Permission system | ALLOW/ASK/DENY fully implemented; 20+ test suites; approval grants work |
| EventBus | Durable JSONL log; cursor-based replay; subscriber system works |
| Tool gateway | Descriptor resolution + permission gate + typed results; fallback chains work |
| Gateway HTTP middleware | CORS, rate limiting, envelope middleware; all test suites pass |
| Memory system | Hybrid BM25+vector search; cross-session persistence; decay lifecycle |
| Dashboard control room | `/control` single production UI; legacy surfaces deleted; manifest-driven |
| Mission engine | Plan→execute→complete lifecycle; pause/resume; duplicate-execution prevention |
| Skill management | Harvesting, forge distillation, skill library; auto-skill creation works |
| Voice/TTS | Local TTS functional; status probes work; selftest passes |

### ⚠️ Needs Enhancement

| Area | Blockers / Gaps |
|---|---|
| Computer control (GUI) | Tools DENY by default (`click`, `type_text`, `mouse`); requires explicit `ROVER_PERMS` overrides; E2E untested without physical display/device |
| Android E2E | Reference built but no physical device/emulator; `android_companion` bridge needs live device |
| Browser E2E | Network tools require ASK approval; no full browser-mediated task completion test |
| Pooled gateway | KeyPool/proxy on 127.0.0.1:8787 exists but not integrated into default model resolution |
| Full-access mode | `full_access` config enables bypass but safety red lines still enforced; documented but rarely used |
| Emergency stop | Closed circuit; cannot be re-enabled once active; needs operational procedure docs |
| Cross-platform computer control | Windows-specific ADB/transport; Linux/macOS paths not equally validated |

### 📊 Test Suite Summary
- **Total test files**: ~350
- **Architecture gates**: 31 gates + 3 behavioral proofs + delegation-connectivity proof
- **Result**: 684 passed, 2 skipped, 16 warnings, **0 failures** (as of CHANGES.md)
- **Key passing test categories**: undo guarantee, architecture gates, capability flows, model gateway fallback, permission system, self-model, learning loop

## References

- `ARCHITECTURE.md` — Canonical architecture reference (post-consolidation)
- `CHANGES.md` — Change history with test suite status
- `CAPABILITY_LEDGER.md` — Capability ledger and blocked action tracking
- `AUTONOMY_BOUNDARIES.md` — Autonomy boundaries and governance
- `RED_LINES.md` — What the system will never do
- `docs/DEVELOPERS.md` — Developer commands, gates, surfaces
- `tests/test_architecture_gates.py` — 31 architecture gate tests
- `tests/test_undo_guarantee.py` — Undo guarantee test suite
- `tests/test_capability_flows.py` — Capability flow tests (Tasks 1-8)
- `tests/test_behavioral_boundary_proof.py` — 3 behavioral proof tests