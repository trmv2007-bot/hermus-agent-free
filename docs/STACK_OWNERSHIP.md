# Stack ownership - which module owns which job

The repository has four areas where more than one module can look like it owns the
same job: **memory**, **model selection**, **agent delegation**, and **events**.
This file is the contract that says who owns what, which modules are facades or
migration shims, and what must stay true so a second answer does not creep back in.

`ARCHITECTURE.md` describes the runtime shape; `docs/ARCHITECTURE_INVENTORY.md`
records what was measured on the machine. This file is the narrower, testable
statement for the overlapping stacks, and `tests/test_stack_ownership.py` pins the
parts a rename or a new import would silently break. It does not merge stacks or
delete modules - it names the owner and the retirement condition for each shim.

## Rules that apply to every stack

1. One writable owner per responsibility. Every other module is a facade (re-exports
   the owner), an adapter (calls the owner), a backend (private to the owner), or a
   documented migration bridge with a deletion condition.
2. A module that is not the owner does not import the owner's private backend. The
   gate test lists the only allowed backend importers per stack.
3. New features call the owner, never the shim or the backend.

## Memory

| Role | Module | Notes |
|---|---|---|
| Canonical owner (only writable path) | `core/memory/store.py` `MemoryFacade`, singleton `core.memory.memory` / `get_memory()` | typed memory, session history, curated memory, user model, token usage, undo rows |
| Typed backend (private) | `core/memory2.py` (`Memory2` / `MemoryStore` / `memory2` singleton) | five typed stores, hybrid FTS5 + vector retrieval, decay, sweep, prompt-budget packing. Only `core/memory/*` may import it, plus tests |
| Legacy backend (private) | `core/compat/legacy_memory.py` `Memory` | SQLite session/curated/user-model store; owned by the facade, not a second public writer |
| Per-turn recall owner | `core/harness/memory_graph.py` | the one cascade recall the agent loop consumes per turn (lexical -> embeddings -> typed memory, each stage bounded) |
| Read-only adapter | `core/executive_memory.py` | turns mission outcomes into durable rows through `MemoryFacade`; no own store |
| Migration tooling | `core/memory/migration.py` | reads the legacy v1 DB and verifies the copy; not a runtime writer |
| CLI admin surface | `rover_cli/g_memory.py` (`rover mem2 ...`) | goes through `core.memory.memory`; `compact_working_memory`, query-form `forget`, `explain`, `sweep`, `reindex` are facade methods |
| Other readers | `core/memory_summary.py`, `core/profiles.py`, `core/hybrid_search.py`, `core/embeddings.py`, `core/decay.py` | summaries/profiles construct a `MemoryFacade`; hybrid search, embeddings and decay are components of the typed backend |

What the gate pins: `core.memory.memory` is the facade (not a second `Memory`
instance), `core/memory/store.py` and `core/memory/migration.py` are the only
production importers of `core.memory2` / `core.compat.legacy_memory`, and the
facade exposes the operations the CLI uses (`remember`, `recall`, `hybrid_recall`,
`explain`, `recall_context`, `forget`, `pin`, `update`, `compact_working_memory`,
`sweep`, `reindex`, `index_stats`).

## Model selection

These modules answer different questions; none replaces another.

| Question | Owner | Notes |
|---|---|---|
| Which model *should* answer, from what is configured | `core/brain.py` `resolve_brain()` | a plan + fix command, walked in rungs: local -> keyless -> keyed -> stub |
| Which rung *did* answer this run | `core/ladder.py` | measured chain; `answered` / `rejected` / `busy` / `gone` are separate outcomes |
| One model call / provider execution | `core/models/gateway.py` `ModelGateway` (`get_model_gateway()`) | the only selection + fallback + outcome-recording entry point; reuses the modules below rather than reimplementing them |
| Discoverable model catalog for the UI | `core/models/model_catalog.py` | runtime catalog; provider presets are fallbacks only |
| Measured quality evidence | `core/model_measurement.py`, `core/thinking/routing.py` | measured routing; never spend what is not free |
| Stored user preferences | `core/models/model_preferences.py`; shim `core/model_preferences.py` | the shim is a pure re-export, kept for old import paths |
| Free-tier quota accounting | `core/free_tier.py`; `core/multi_key.py` key store + rate limits | consulted before any free-tier fan-out (e.g. the council) |
| Credential discovery | `core/providers.py` presets, `core/provider_resolver.py`, `core/key_sources.py` | one answer to "what providers and keys exist" |
| Hardware / local capability detection | `core/local_first.py` | GPU/VRAM and local-server probes for status surfaces; **not** the answer selector |
| Free-key auto-provisioning route | `core/free_keys.py` | called only by `/keys/auto-provision-free`; not on the answer path |
| Fan-out across models/keys | `core/model_fleet.py`, `core/router2.py` | consumers of the key store; the council and multi-AI panels are the callers |
| Day-one setup state | `core/brain.py` `FREE_TIER` / `free_key_status()` / `local_status()` | what the onboarding routes and the Room setup card read |

The gate pins that `core/model_preferences.py` defines nothing of its own (a pure
re-export of `core.models.model_preferences`) and that `core/local_first.py` does
not import the answer-selection modules.

## Agents and delegation

| Role | Module | Notes |
|---|---|---|
| Foreground agent loop | `core/agent.py` `RoverAgent` | ReAct tool loop for one turn; used by `core/runtime.py`, `core/mission.py`, `core/agent_manager.py` |
| Persistent agent pool / roles / messaging | `core/agents/*` (`AgentPool`, role classes, `MessageBus`) | submits a canonical `runtime.turn` job; never simulates completion |
| Multi-process delegation (canonical) | `core/delegation.py` | JSON-RPC 2.0 workers over stdio, depth budget, cooperative cancel, aggregated results |
| Public delegation facade | `subagents/subagent.py` | thin facade over `core.delegation.delegation`; keeps the historical API stable |
| Planning helpers | `core/agent_dag.py`, `core/agent_delegation.py` | dependency DAG and executive specialist assignment - they plan; `MissionEngine` executes |
| Turn governance / harness | `core/harness/runtime.py` `governed_turn` / `governed_call` | every self-assembled prompt goes through it; `core/harness/memory_graph.py` is the recall owner |

## Events

| Role | Module | Notes |
|---|---|---|
| Canonical durable bus | `core/events/bus.py` `EventBus` (`core.events.get_bus()`) | one `EventEnvelope` stream, durable JSONL log, subscribe + replay with a cursor |
| Migration bridge | `core/dashboard_events.py` `DashboardEventBus` | keeps the historical `{id, type, ts, data}` dict API for gateway/speech/tests; every publish is also canonicalized and published to `EventBus`. Deleted once producers call `core.events.publish` |
| Live run stream (projection) | `core/run_events.py` `RunBus` | token/tool-step streaming to SSE/WS clients; bounded ring buffer with replay for reconnect |
| Computer events (projection) | `core/computer/events.py` | mirrors into the canonical bus |
| Agent traffic bus | `core/agents/messaging.py` `MessageBus` | agent-to-agent messages, not the durable system event log |

## Compatibility shims

| Shim | Canonical target | Removal condition |
|---|---|---|
| `core/model_preferences.py` | `core/models/model_preferences.py` | when no import path uses `core.model_preferences` |
| `core/orchestrator.py` (`ROVEROrchestrator`) | `core/rover_engine.py` (`Intent`, `engine`) | when integrations import `core.rover_engine` directly |
| `core/dashboard_events.py` | `core/events/` | when every producer calls `core.events.publish` and consumers read `EventEnvelope` |
| `core/memory2.py` `memory2` singleton | `core.memory.memory` | the module itself stays (it is the typed backend); the module-level singleton is only for tests/back-compat |
| `subagents/subagent.py` | `core/delegation.py` | facade is the documented public API; it stays |

## What is deliberately not merged

- `core/harness/memory_graph.py` (per-turn recall cascade) is not folded into
  `MemoryFacade`: it composes recall reads with deadlines and stays the single
  per-turn recall owner.
- `core/memory2.py` is not deleted or split: the facade delegates typed operations
  to it and it owns the SQLite schema and indexes.
- `core/model_fleet.py` / `core/router2.py` are not folded into `ModelGateway`: the
  gateway delegates to them for fan-out and task-fit scoring.
- `core/agents/*` and `core/delegation.py` remain separate: one is a persistent pool
  with role messaging, the other spawns isolated worker processes.
