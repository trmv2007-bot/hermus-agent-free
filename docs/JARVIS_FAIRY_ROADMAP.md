# ⚡ ROVER — Master Capability Build Map

This roadmap is the implementation order for evolving ROVER from a reactive
agent into a persistent, proactive personal AI. Later phases build on earlier
execution, verification, memory, observability and safety boundaries; they do
not replace them.

| Phase | Capability | Depends on | Status |
|---|---|---|---|
| 1 | Verified computer-control execution loop | Computer + safety | ✅ Complete |
| 2 | Voice presence + executive integration | Runtime + voice | ✅ Complete |
| 3 | Control Room / system observability | Runtime events + state | ✅ Complete |
| 4 | Learning, memory and reusable skills | Memory + verification | ✅ Complete |
| 5 | End-to-end autonomy facade + safety hardening | Executive + runtime | ✅ Complete |
| 6 | Runtime reliability + observability | Autonomy facade + EventBus | ✅ Complete |
| 7 | Proactive event-driven automation | EventBus + JobQueue | ✅ Complete |
| 8 | Scheduling + time awareness | Automation + JobQueue | ✅ Complete |
| 9 | Persistent personal context | MemoryFacade + session history | ✅ Complete |
| 10 | World awareness / live World Model | Observation adapters + state | ✅ Complete |
| 11 | Advanced long-horizon planning | World Model + missions | ✅ Complete |
| 12 | Specialist agent ecosystem | Delegation + capability contracts | ✅ Complete |
| 13 | Multimodal intelligence | Vision + documents + browser | ✅ Complete |
| 14 | Natural conversation + interruption | Voice + runtime steering | ✅ Complete |
| 15 | Personal Operating System layer | World Model + agents + integrations | ✅ Complete |
| 16 | Self-improving agent | Verified outcomes + skills | ✅ Complete |
| 17 | Distributed ROVER | Shared identity + memory + device workers | ✅ Complete |
| 18 | Reliability & recovery | Queue + distributed control plane + state | ✅ Complete |
| 19 | JARVIS × FAIRY adaptive model environment | ModelGateway + Control Room + World Model | ✅ Complete |
| 20 | ROVER-native AI (an agent-class model built specially for Rover) | Later - not now (owner decision 2026-12-24) | Planned |

## Architectural invariants

ROVER keeps these rules across every phase:

1. Mission Runtime remains the canonical execution lifecycle.
2. Tool execution goes through the canonical ToolGateway.
3. Model selection/completion goes through ModelGateway.
4. Memory writes go through MemoryFacade.
5. EventBus is the canonical event authority.
6. Proactive and scheduled work enters the same queue/runtime path as normal work.
7. Verification is required before claiming successful completion.
8. Approval, red-line, sandbox and emergency-stop controls remain authoritative.
9. Self-improvement cannot silently weaken protected safety controls.
10. New subsystems should add capability, not create competing execution engines.

## Phase 8 — Scheduling & Time Awareness

Completed. ROVER gained durable, timezone-aware one-shot and recurring
schedules, natural-language schedule parsing, restart restoration, enable /
disable lifecycle, run limits, optional quiet-hour deferral, next/last-run
tracking, and canonical JobQueue submission.

See docs/PHASE_8_SCHEDULING.md.

## Phase 9 — Persistent Personal Context

Completed. ROVER gained a structured context layer for explicit preferences,
goals, project records and current focus. Each turn can combine that durable
profile with relevant typed memories and recent session history.

The context layer is built on MemoryFacade rather than creating a competing
memory writer, and explicit personal facts are captured only from recognizable
user statements.

See docs/PHASE_9_PERSONAL_CONTEXT.md.

## Phase 10 — World Awareness / Live World Model

Completed. ROVER now reconciles enabled observation connectors plus local Git, runtime process, and existing-browser state into the canonical WorldModel, with freshness, provenance, confidence, change detection and gateway visibility.

See docs/PHASE_10_WORLD_AWARENESS.md.

## Phase 11 — Advanced Long-Horizon Planning

Completed. ROVER now generates dependency-aware, checkpointed long-horizon plans with explicit success criteria and structured replanning triggers. MissionEngine remains the canonical executor.

See docs/PHASE_11_LONG_HORIZON_PLANNING.md.

## Phase 12 — Specialist Agent Ecosystem

Completed. ROVER now exposes explicit specialist capability contracts covering capabilities, inputs, outputs, permissions, resource limits and verification requirements. Delegation plans carry those contracts into their DAG nodes.

See docs/PHASE_12_SPECIALIST_ECOSYSTEM.md.

## Phase 13 — Multimodal Intelligence

Completed. ROVER now unifies image analysis, document extraction and browser visual state into structured multimodal evidence with provenance, confidence and WorldModel visibility.

See docs/PHASE_13_MULTIMODAL_INTELLIGENCE.md.

## Phase 14 — Natural Conversation + Interruption

Completed. ROVER now has bounded conversation sessions, explicit session/run
correlation, mid-run steering and interruption through RunBus, background
notifications, WebSocket steering controls, and voice output interruption
generation state. Existing Mission Runtime, verification and safety controls
remain authoritative.

See docs/PHASE_14_NATURAL_CONVERSATION.md.
## Completion rule

A phase is complete only when:

- it has a stable interface;
- at least one real runtime path uses it;
- failures are observable and recoverable where appropriate;
- persistence/safety boundaries have regression coverage; and
- the Control Room / gateway can report its state from real backend evidence.


## Phase 15 — Personal Operating System

Completed. ROVER now provides a durable Personal OS control plane for tasks,
priorities, areas, project context and personal briefings, while aggregating
schedules, proactive automations and World Model state. Task execution routes
through the canonical JobQueue/runtime path.

See docs/PHASE_15_PERSONAL_OS.md.


## Phase 16 — Self-Improving Agent

Completed. Reflection now feeds a governed improvement controller that creates
auditable proposals, evaluates them with the deterministic EvolutionPolicy,
and separates allowed development work from review-required or denied changes.
Existing SkillForge verification/repeatability, lessons and quarantine remain
part of the learning loop.

See docs/PHASE_16_SELF_IMPROVING_AGENT.md.


## Phase 17 — Distributed ROVER

Completed. ROVER now has a durable distributed coordination foundation with
explicit node registration, capability routing, heartbeat/stale detection,
assignments, emergency-stop-aware dispatch, and gateway visibility.

See docs/PHASE_17_DISTRIBUTED_ROVER.md.


## Phase 18 — Reliability & Recovery

Completed. ROVER now has a reliability control plane with bounded retry policy,
circuit breakers, durable idempotency receipts, crash/resume checkpoints,
incident tracking, integrity-checked state snapshots, resource/degraded-mode
signals, and distributed lease/fencing support. Recovery remains subordinate to
approval, red-line, sandbox, verification and emergency-stop controls.

See docs/PHASE_18_RELIABILITY_RECOVERY.md.


## Phase 19 — JARVIS × FAIRY Adaptive Model Environment

Completed. ROVER now has a discovery-first model environment rather than a
dashboard hardcoded around particular model names. Configured provider/runtime
bundles are discovered into a secret-free catalog, roles can be set to Auto or
an explicitly discovered deployment, and the canonical ModelGateway resolves
those choices at runtime.

The main agent, planning/reasoning paths and Meta-Counsel respect explicit
dashboard selections. Vision selection is capability-driven rather than tied to
a fixed model ID. ModelGateway also records per-model runtime telemetry for the
Control Room.

The Nexus dashboard now presents the model environment as part of ROVER's
persistent operating surface: discovery, role selection, live sync,
capability/reachability information, latency telemetry and a dedicated Models
surface.

See docs/JARVIS_FAIRY_ENVIRONMENT_SPEC.md.

### Phase 19 follow-on work

The next improvements should be workload-specific routing and evaluation rather
than more hardcoded model lists:

- quality-gated model fallback;
- task-class routing based on real ROVER workload telemetry;
- token/cost budgets where provider data exists;
- model approval/subset governance;
- full mission traces connecting routing → tools → verification;
- physical device connectors that make ROVER inhabit the user's environment.

These follow-on items remain subordinate to the existing approval, red-line,
sandbox, verification and emergency-stop controls.


## Phase 20 - ROVER-native AI / agent-class model (planned, later - not now)

Owner decision 2026-12-24: ROVER will eventually get an AI built specifically
for it, as an agent class - a model/agent tuned for ROVER's own loop (planning,
tool use, approval-gated PC control, verification, memory and house style)
rather than only swapping general-purpose models through ModelGateway. This is
a later plan item, explicitly not current work: no training, no fine-tuning and
no local model pulls now.

Also on 2026-12-24 the owner said local models are not needed for now, so the
item-19 local 8B-class bake-off row is dropped; item 19 stays hosted-only
(Groq measured 4/15; Mistral key present; Gemini/OpenRouter need keys).

Until this phase starts, ROVER keeps using hosted free/keyed model tiers
through the existing ModelGateway, tier routing and the counsel free-quota
gate. When it starts it must keep the invariants above: ModelGateway stays the
single model boundary, every tool call goes through ToolGateway, and approval,
red-line, sandbox, verification and emergency-stop controls stay authoritative.


## Research-driven environment layer

The ROVER Nexus/Control Room now follows a FAIRY × JARVIS interaction target: proactive attention, operational context, mission visibility, safety state, and dynamic model selection in one environment. Model deployments are discovered from configured runtimes and capability evidence rather than hardcoded into the dashboard. See `docs/FAIRY_JARVIS_CONTROL_ENVIRONMENT.md`.
