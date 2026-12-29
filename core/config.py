"""Config for Rover"""

import os
from pathlib import Path

from .env_alias import install_env_aliases

# A machine that ran the rover-era product has rover_ variables exported or
# in its .env. Map them onto their ROVER_ names before anything reads a setting,
# so one spelling reaches pydantic, os.getenv and every child process. The
# mapped names are what the CLI's one warning line is built from.
install_env_aliases()

# Load the repository-local .env before Config reads any env var. Without this
# a provider configured only through ``.env`` (OPENROUTER_API_KEY,
# GEMINI_API_KEY, NVIDIA_API_KEY, ...) is invisible to the provider resolver,
# model fleet and fallback logic even though it is "configured". ``override``
# stays False so real exported environment variables still win.
#
# ROVER_NO_DOTENV=1 skips the load. The test suite sets it: a developer's
# personal .env (raised step budgets, doctor caps, verify thresholds, ...) would
# otherwise change what the tests assert, making the suite depend on whoever's
# machine it runs on.
if os.getenv("ROVER_NO_DOTENV", "") not in ("1", "true", "True"):
    try:
        from dotenv import load_dotenv

        load_dotenv(os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env"))
    except Exception:  # python-dotenv is optional until setup.sh installs it
        pass
    # A legacy name that came from .env, not the shell, is mapped here.
    install_env_aliases()


from typing import Annotated, Any

from pydantic import BeforeValidator, Field
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


def csv_list(value: str) -> list:
    """Parse a comma-separated env value into a clean list of strings.

    Blank entries are dropped: a trailing comma or an unset variable must not
    produce a wake-word alias of "" (which would match everything).
    """
    return [item.strip() for item in str(value or "").split(",") if item.strip()]


#: Env values that mean "false" for every boolean flag. This replicates the
#: legacy expression ``os.getenv(...) not in ("0", "false", "False")`` exactly:
#: anything else — including "true", "yes", "2" or even "" — means True.
_FLAG_FALSE_TOKENS = frozenset({"0", "false", "False"})


def _parse_env_flag(value: Any) -> Any:
    """Before-validator preserving the legacy boolean-flag semantics."""
    if isinstance(value, str):
        return value not in _FLAG_FALSE_TOKENS
    return value


#: A boolean setting read from the environment with legacy flag semantics.
EnvFlag = Annotated[bool, BeforeValidator(_parse_env_flag)]


def _parse_csv_value(value: Any) -> Any:
    """Before-validator preserving the legacy ``csv_list(os.getenv(...))`` semantics."""
    if isinstance(value, str):
        return csv_list(value)
    return value


#: A comma-separated list setting (blank entries dropped, see :func:`csv_list`).
#: ``NoDecode`` keeps settings from JSON-decoding the raw env string before
#: the validator splits it (``"a, b"`` is not JSON).
CsvList = Annotated[list[str], NoDecode, BeforeValidator(_parse_csv_value)]


def _parse_ack_mode(value: Any) -> Any:
    """Before-validator for ``voice_ack_mode`` (defaults, strips, lowercases)."""
    if isinstance(value, str):
        return (value or "canned").strip().lower()
    return value


#: Voice acknowledgement mode (``canned`` | ``live``), normalized like before.
AckMode = Annotated[str, BeforeValidator(_parse_ack_mode)]


class Config(BaseSettings):
    """Rover configuration — every field overridable via its documented env var.

    Previously a plain ``BaseModel`` with ``os.getenv(...)`` defaults frozen at
    import time; now a ``BaseSettings`` model so values are validated, typed
    (ints/floats/flags/lists parse instead of crashing the import), and a
    fresh ``Config()`` honors the *current* environment. The module-level
    ``config`` singleton below still reflects the import-time environment.
    """

    model_config = SettingsConfigDict(env_prefix="ROVER_", case_sensitive=True, populate_by_name=True, extra="ignore")
    # LLM Provider - free options
    # pooled/..., ollama/..., groq/..., hf/..., mock/...  (ROVER_MODEL also
    # scopes a whole process tree — sub-agent workers inherit it.)
    #
    # The default is this machine's pooled gateway, because that is what the
    # person who runs this PC asked the product to use. A machine without one
    # still answers: the ladder falls through to the keyless and keyed rungs,
    # and the reason it fell through is kept.
    model: str = Field(default="pooled/pooled-model", validation_alias="ROVER_MODEL")
    # Local runtimes are kept, not selected. With this off, Ollama and friends
    # are never chosen by the ladder or recorded by an upgrade; a person who
    # names a local model (``--model ollama/...``) still gets it, and setting
    # this to 1 puts the local rung back where it was.
    allow_local_models: EnvFlag = Field(default=False, validation_alias="ROVER_ALLOW_LOCAL_MODELS")
    # Keyless hosted tiers (Pollinations, OVHcloud anonymous) are the rung that
    # lets a fresh install answer with no key. Off means the ladder never
    # chooses them as a backup: a busy configured model is followed by the
    # keyed rungs or the honest stub, not by an anonymous endpoint.
    allow_keyless_backup: EnvFlag = Field(default=True, validation_alias="ROVER_ALLOW_KEYLESS_BACKUP")
    ollama_base_url: str = Field(default="http://localhost:11434", validation_alias="ROVER_OLLAMA_BASE_URL")
    # Default model Ollama is asked for when the accelerator router picks it
    # (GPU reasoning / CPU-only boxes).
    ollama_default_model: str = Field(default="llama3.1:8b", validation_alias="ROVER_OLLAMA_MODEL")
    ollama_vision_model: str = Field(default="llava:7b", validation_alias="ROVER_OLLAMA_VISION_MODEL")
    # Context window Ollama is asked for. A model's own default is often much
    # smaller than the prompt this app builds (a 6,000-token history budget plus
    # ~1,700 tokens of tool schemas), and Ollama truncates rather than refusing —
    # measured on this PC: 6,018 tokens sent, 2,050 reached the model, and a turn
    # that had its history cut answered with a refusal instead of the earlier
    # question. 0 leaves Ollama's own default in place.
    ollama_num_ctx: int = Field(default=16384, validation_alias="ROVER_OLLAMA_NUM_CTX")

    # Output token budget sent as ``max_tokens`` on every hosted chat call
    # (ROVER_MAX_TOKENS). Rover used to send none, so the upstream provider's
    # own default decided how long an answer could be - and some free tiers cut
    # a reply at a few hundred tokens with no signal to the caller. 16384 leaves
    # room for a reasoning model's thinking plus a long answer; 0 sends no
    # max_tokens and keeps the provider default. A reply that still stops with
    # finish_reason="length" is marked in the answer and in the turn telemetry.
    max_tokens: int = Field(default=16384, validation_alias="ROVER_MAX_TOKENS")

    # ---- Local engine routing (NPU via NoLlama / GPU via Ollama) -----------
    # auto | pipelined | npu | gpu | cpu | off
    #   auto       → detect hardware and pick (NPU+GPU = pipelined)
    #   pipelined  → NPU keeps background work, GPU does heavy reasoning
    #   npu / gpu  → force every role onto one accelerator
    #   cpu        → Ollama on CPU (NoLlama is Intel-only and slower there)
    local_engine_mode: str = Field(default="auto", validation_alias="ROVER_LOCAL_ENGINE")
    # NoLlama (https://github.com/aweussom/NoLlama) — OpenVINO server for the
    # Intel NPU / Arc iGPU. Port 8010, NOT its 8000 default: the Rover gateway
    # already serves 8000.
    nollama_port: int = Field(default=8010, validation_alias="ROVER_NOLLAMA_PORT")
    nollama_dir: str = Field(default="~/.rover/nollama", validation_alias="ROVER_NOLLAMA_DIR")
    nollama_models_dir: str = Field(default="~/models", validation_alias="ROVER_NOLLAMA_MODELS")
    nollama_state_path: str = Field(default="data/nollama_state.json", validation_alias="ROVER_NOLLAMA_STATE")
    nollama_log_path: str = Field(default="data/nollama.log", validation_alias="ROVER_NOLLAMA_LOG")
    # Start the local engine with the gateway when the hardware supports it.
    nollama_autostart: EnvFlag = Field(default=False, validation_alias="ROVER_NOLLAMA_AUTOSTART")
    # Models the router asks NoLlama to serve (OpenVINO IR directory names).
    nollama_npu_model: str = Field(default="Qwen3-8B-int4-cw-ov", validation_alias="ROVER_NOLLAMA_NPU_MODEL")
    nollama_gpu_model: str = Field(default="MiniCPM5-1B-int4-g128-ov", validation_alias="ROVER_NOLLAMA_GPU_MODEL")
    nollama_vision_model: str = Field(default="Qwen3-VL-8B-Instruct-int8-ov", validation_alias="ROVER_NOLLAMA_VISION_MODEL")

    # ---- Optional speech / avatar integrations -----------------------------
    omnivoice_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_OMNIVOICE_ENABLED")
    omnivoice_model: str = Field(default="k2-fsa/OmniVoice", validation_alias="ROVER_OMNIVOICE_MODEL")
    omnivoice_device: str = Field(default="auto", validation_alias="ROVER_OMNIVOICE_DEVICE")
    omnivoice_prompt_dir: str = Field(default="data/speech/prompts", validation_alias="ROVER_OMNIVOICE_PROMPTS")
    heygem_tts_url: str = Field(default="http://127.0.0.1:18180", validation_alias="ROVER_HEYGEM_TTS_URL")
    heygem_face2face_url: str = Field(default="http://127.0.0.1:8383/easy", validation_alias="ROVER_HEYGEM_FACE2FACE_URL")
    heygem_timeout_s: float = Field(default=120.0, validation_alias="ROVER_HEYGEM_TIMEOUT")
    avatar_output_dir: str = Field(default="data/avatar", validation_alias="ROVER_AVATAR_DIR")
    handy_model_dirs: str = Field(default="", validation_alias="ROVER_HANDY_MODELS_DIRS")
    stt_normalize_default: EnvFlag = Field(default=True, validation_alias="ROVER_STT_NORMALIZE")
    stt_strip_fillers_default: EnvFlag = Field(default=False, validation_alias="ROVER_STT_STRIP_FILLERS")

    # ---- Rover doctor: the small model that repairs Rover itself ---------
    doctor_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_DOCTOR_ENABLED")
    # Auto-triage when a run/job fails (bounded by cooldown + daily cap).
    doctor_auto: EnvFlag = Field(default=False, validation_alias="ROVER_DOCTOR_AUTO")
    # Let the doctor look things up online when it does not recognise a failure.
    doctor_ask_internet: EnvFlag = Field(default=True, validation_alias="ROVER_DOCTOR_INTERNET")
    # "" = follow the accelerator plan's "doctor" role.
    doctor_model: str = Field(default="", validation_alias="ROVER_DOCTOR_MODEL")
    doctor_cooldown_minutes: int = Field(default=15, validation_alias="ROVER_DOCTOR_COOLDOWN_MIN")
    doctor_daily_cap: int = Field(default=12, validation_alias="ROVER_DOCTOR_DAILY_CAP")
    # Anything still "running"/"queued" after this many minutes is treated as
    # stuck work and reported (and optionally reaped) — nothing is left in a
    # processing state forever.
    doctor_stuck_minutes: int = Field(default=20, validation_alias="ROVER_DOCTOR_STUCK_MIN")
    doctor_reports_dir: str = Field(default="data/doctor", validation_alias="ROVER_DOCTOR_REPORTS")

    groq_api_key: str | None = Field(default=None, validation_alias="GROQ_API_KEY")
    hf_token: str | None = Field(default=None, validation_alias="HF_TOKEN")
    openai_api_key: str | None = Field(default=None, validation_alias="OPENAI_API_KEY")
    openrouter_api_key: str | None = Field(default=None, validation_alias="OPENROUTER_API_KEY")
    gemini_api_key: str | None = Field(default=None, validation_alias="GEMINI_API_KEY")
    anthropic_api_key: str | None = Field(default=None, validation_alias="ANTHROPIC_API_KEY")

    # Agent loop
    # Default tool-step budget per turn. 8 was far too tight for "build this
    # app, test it, fix every error, and keep going until it works" style
    # goals — the loop hit the cap and force-synthesized an answer mid-work.
    # 32 keeps simple chat cheap (the governor scales the per-task budget
    # down for easy tasks) while giving real work room to finish.
    max_tool_steps: int = Field(default=32, validation_alias="ROVER_MAX_TOOL_STEPS")

    # Chat/multi-chat turns are held to a much tighter tool budget than agent
    # turns, because a chat message is usually a question rather than a job.
    # Raise this (or set it equal to max_tool_steps) to let chat turns run long
    # tool chains too.
    chat_max_steps: int = Field(default=2, validation_alias="ROVER_CHAT_MAX_STEPS")
    # The reasoning governor normally hands a task only a *share* of
    # max_tool_steps, scaled by classified difficulty (6.25% .. 100%), so easy
    # tasks stay cheap. Set to 1 to grant the full max_tool_steps budget to every
    # task regardless of difficulty.
    step_budget_full: EnvFlag = Field(default=False, validation_alias="ROVER_STEP_BUDGET_FULL")

    # ---- Universal mission runtime -----------------------------------------
    # Route every execution surface (agent.autonomous(), /command?autonomous,
    # /stream/command, queue jobs, CLI, channels, scheduler) through the
    # MissionEngine runtime so behavior no longer depends on the entry point.
    mission_runtime_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_MISSION_RUNTIME")
    # Auto-promote goal-like messages ("build … and keep going until it works")
    # to full missions even when the caller did not set autonomous=true.
    mission_auto_classify: EnvFlag = Field(default=True, validation_alias="ROVER_MISSION_AUTO_CLASSIFY")
    # Default step budget for a mission. A mission owns the whole lifecycle
    # (plan -> implement -> test -> inspect -> repair -> retest), so it must be
    # larger than a single agent turn (max_tool_steps), not smaller.
    mission_budget_steps: int = Field(default=48, validation_alias="ROVER_MISSION_BUDGET_STEPS")
    # When the mission runtime crashes, report MISSION FAILED with diagnostics.
    # Opt in to the old "answer with a chat turn instead" behaviour only for
    # interactive demos — it hides failures behind plausible prose.
    mission_fallback_to_chat: EnvFlag = Field(default=False, validation_alias="ROVER_MISSION_FALLBACK_TO_CHAT")
    # Pre-flight model capability negotiation (tools/vision/context/...).
    model_capability_check: EnvFlag = Field(default=True, validation_alias="ROVER_MODEL_CAPABILITY_CHECK")
    # Auto-select a compatible model when the selected one cannot do the job.
    # On by default: a tool-required request must recover to a tool-capable
    # provider instead of silently failing with "no model providers".
    auto_select_model: EnvFlag = Field(default=True, validation_alias="ROVER_AUTO_SELECT_MODEL")

    # DeepThink — plan-first thinking (Phase 0)
    think_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_THINK_ENABLED")

    # DeepThink strategies + lessons loop (Phase 3)
    # auto | none | reflexion | self_consistency | verify
    think_strategy: str = Field(default="auto", validation_alias="ROVER_STRATEGY")
    self_consistency_k: int = Field(default=3, validation_alias="ROVER_SELF_CONSISTENCY_K")
    verify_threshold: int = Field(default=4, validation_alias="ROVER_VERIFY_THRESHOLD")
    lessons_in_prompt: int = Field(default=8, validation_alias="ROVER_LESSONS_IN_PROMPT")

    # Project-scoped memory (Phase 4)
    project: str = Field(default="default", validation_alias="ROVER_PROJECT")

    # Counsel System — council of AIs that plans together and upgrades itself (Phases 0-2)
    counsel_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_COUNSEL_ENABLED")
    counsel_min_difficulty: int = Field(default=4, validation_alias="ROVER_COUNSEL_MIN_DIFFICULTY")
    counsel_max_members: int = Field(default=6, validation_alias="ROVER_COUNSEL_MAX_MEMBERS")
    counsel_max_rounds: int = Field(default=3, validation_alias="ROVER_COUNSEL_MAX_ROUNDS")
    # A council multiplies a turn (members × rounds × fallback rungs), so it
    # carries a wall-clock budget of its own and finishes with the work it has
    # instead of holding the turn open for hours.
    counsel_timeout: float = Field(default=240.0, validation_alias="ROVER_COUNSEL_TIMEOUT")
    # Plan-execution caps the council used to lift to 1000 under full access
    # (one difficulty-4 turn then looped on its first step for 10+ minutes). 0
    # keeps the built-in value: the constitution in normal mode, a finite
    # full-access default (6 replans, 8 tool rounds per step) when full access
    # is on. A positive value overrides in either mode.
    counsel_max_replans: int = Field(default=0, validation_alias="ROVER_COUNSEL_MAX_REPLANS")
    counsel_tool_rounds: int = Field(default=0, validation_alias="ROVER_COUNSEL_TOOL_ROUNDS")
    # Optional wall-clock budget for a council while full access is on. Full
    # access removes the deadline by default (0); a positive value bounds the
    # session to that many seconds.
    counsel_full_access_timeout: float = Field(default=0.0, validation_alias="ROVER_COUNSEL_FULL_ACCESS_TIMEOUT")
    # Meta-Counsel reviews each session and proposes self-upgrades
    counsel_auto_review: EnvFlag = Field(default=True, validation_alias="ROVER_COUNSEL_AUTO_REVIEW")

    # Memory
    memory_db_path: str = "data/memory.db"
    memory2_db_path: str = "data/memory2.db"
    user_model_path: str = "data/user_model.json"
    trajectory_path: str = "data/trajectories.jsonl"

    # Workspace — per-project isolation (agent OS layout)
    workspace_dir: str = Field(default="~/.rover", validation_alias="ROVER_HOME")
    # Checkpoint retention: keep the newest N checkpoints and cap the store at
    # M MB after each new checkpoint. 0 = no limit (default: an existing
    # backlog is only pruned when the person opts in via `rover rollback prune`
    # or by setting these).
    checkpoint_keep: int = Field(default=0, validation_alias="ROVER_CHECKPOINT_KEEP")
    checkpoint_max_mb: int = Field(default=0, validation_alias="ROVER_CHECKPOINT_MAX_MB")

    # ---- Architecture upgrades (full wiring) -------------------------------
    # Permissions: enforce ALLOW/ASK/DENY on every tool call (always audited).
    permissions_enforce: EnvFlag = Field(default=True, validation_alias="ROVER_PERMISSIONS_ENFORCE")
    # How an ASK decision resolves when no interactive prompt is attached.
    # "allow" (default, backward-compatible) | "deny" (strict / fail-safe).
    ask_policy: str = Field(default="allow", validation_alias="ROVER_ASK_POLICY")
    # Full-access (OS agent) mode: run with the owner's own permissions on this
    # machine — no approval cards, no red-line refusals, no undo-inventory
    # refusals, no sandbox jail, no desktop approval gate, and no web
    # private-address block. Emergency stop stays live as the owner's brake.
    # Set via environment: ROVER_FULL_ACCESS=1 (or .env: full_access=True)
    # When enabled, the agent operates with the owner's own permissions:
    # no approval cards, no red-line refusals, no undo-inventory refusals,
    # no sandbox jail, no desktop approval gate, no web private-address block.
    # Emergency stop remains live as the owner's brake.
    full_access: EnvFlag = Field(default=False, validation_alias="ROVER_FULL_ACCESS")
    # Whether the run_elevated tool may ask Windows for administrator rights via
    # the real UAC prompt. Even when enabled the person clicks Yes in UAC, and
    # outside full-access mode Rover asks for approval first.
    elevation_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_ELEVATION_ENABLED")
    # How long an agent turn waits for a person to answer an approval card
    # before returning the "waiting for approval" answer. A model-chosen
    # multi-step workflow has to survive the approval pause; 0 keeps the old
    # stop-at-the-first-card behavior.
    approval_wait_seconds: int = Field(default=300, validation_alias="ROVER_APPROVAL_WAIT_SECONDS")
    # How long an unanswered approval card stays actionable. The turn that
    # asked for it is long gone after this, so the card is shown as expired
    # instead of claiming to wait, and approving it later is refused.
    approval_request_ttl_minutes: int = Field(default=1440, validation_alias="ROVER_APPROVAL_REQUEST_TTL_MINUTES")
    # Memory 2.0: typed + scored recall injected into the system prompt + auto-persist.
    memory2_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_MEMORY2_ENABLED")
    # Model Router 2.0: per-turn model selection.
    router2_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_ROUTER2_ENABLED")
    # ---- Thinking layer: routing, a visible plan, verification ---------------
    # Every chat turn is routed (local model or free hosted tier) with the reason
    # recorded, gets a visible plan when it needs more than one action, and
    # leaves a receipt proving what it changed — or says it could not.
    thinking_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_THINKING_ENABLED")
    thinking_routing_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_THINKING_ROUTING_ENABLED")
    # auto | local | free_hosted — pins the tier when a person wants it pinned.
    route_tier: str = Field(default="auto", validation_alias="ROVER_ROUTE_TIER")
    # One repair turn after a failed verification. Never a second.
    thinking_repair_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_THINKING_REPAIR_ENABLED")
    # Autonomous verify/repair gate applied after the ReAct loop.
    autonomous_enabled: EnvFlag = Field(default=False, validation_alias="ROVER_AUTONOMOUS_ENABLED")
    # Self-healing watchdog on task/tool failures (gateway + agent).
    watchdog_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_WATCHDOG_ENABLED")
    # Keep persistent background agents alive (gateway watchdog tick).
    background_agents_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_BG_AGENTS_ENABLED")
    # Active persona / profile name (independent memory + system prompt).
    profile: str = Field(default="fairy", validation_alias="ROVER_PROFILE")

    # ---- Presence / continuity layer ---------------------------------------
    # Gives Rover a durable identity, visible operational state, ongoing goals
    # and a lightweight heartbeat. The heartbeat is observability only: it never
    # calls a model or performs an action without an explicit request.
    presence_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_PRESENCE_ENABLED")
    presence_state_path: str = Field(default="data/presence.json", validation_alias="ROVER_PRESENCE_STATE")
    presence_heartbeat_seconds: int = Field(default=30, validation_alias="ROVER_PRESENCE_HEARTBEAT_SECONDS")
    # Emit one heartbeat event every N beats (state changes always emit).
    presence_event_every: int = Field(default=5, validation_alias="ROVER_PRESENCE_EVENT_EVERY")
    # An ongoing goal becomes eligible for a visible check-in suggestion after
    # this many minutes without a user/agent touch. By default this is only a
    # visible suggestion; set ROVER_PRESENCE_PROACTIVE_CHECKINS=1 to queue one
    # read-only status check through the normal runtime path.
    presence_checkin_after_minutes: int = Field(default=240, validation_alias="ROVER_PRESENCE_CHECKIN_AFTER_MINUTES")
    presence_proactive_checkins: EnvFlag = Field(default=False, validation_alias="ROVER_PRESENCE_PROACTIVE_CHECKINS")

    # ---- Sentinel (always-alert, event-driven core) --------------------------
    # Salience thresholds in [0,1]: >= alert_threshold -> notify+enqueue,
    # >= enqueue_threshold -> enqueue a job, >= note_threshold -> attention
    # note, >= llm_triage_threshold -> one-shot LLM act/ignore triage.
    sentinel_alert_threshold: float = Field(default=0.75, validation_alias="ROVER_SENTINEL_ALERT_THRESHOLD")
    sentinel_enqueue_threshold: float = Field(default=0.5, validation_alias="ROVER_SENTINEL_ENQUEUE_THRESHOLD")
    sentinel_note_threshold: float = Field(default=0.25, validation_alias="ROVER_SENTINEL_NOTE_THRESHOLD")
    sentinel_llm_triage_threshold: float = Field(default=0.45, validation_alias="ROVER_SENTINEL_LLM_TRIAGE_THRESHOLD")
    sentinel_llm_triage_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_SENTINEL_LLM_TRIAGE_ENABLED")
    # Periodic event->memory consolidation ("learning about my things"), seconds.
    sentinel_consolidate_seconds: int = Field(default=300, validation_alias="ROVER_SENTINEL_CONSOLIDATE_SECONDS")
    # Propose a durable proactive rule after this many acted-on repeats of the
    # same event pattern (proposals still need human approval to enable).
    sentinel_rule_propose_after: int = Field(default=3, validation_alias="ROVER_SENTINEL_RULE_PROPOSE_AFTER")
    # When the gateway starts, also run the sentinel inline (always-alert core).
    sentinel_with_gateway: EnvFlag = Field(default=True, validation_alias="ROVER_SENTINEL_WITH_GATEWAY")
    # Model spec used for sentinel LLM triage when spawned by the gateway.
    sentinel_model: str = Field(default="auto", validation_alias="ROVER_SENTINEL_MODEL")
    # Min seconds between sentinel-alert-triggered proactive check-ins.
    sentinel_checkin_cooldown_seconds: int = Field(default=900, validation_alias="ROVER_SENTINEL_CHECKIN_COOLDOWN_SECONDS")
    # Bounded autonomous curiosity: Personal Space only works after a quiet period,
    # has a daily cycle cap, and runs curiosity turns read-only until the owner approves a proposal.
    personal_space_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_PERSONAL_SPACE_ENABLED")
    personal_space_state_path: str = Field(default="data/personal_space.json", validation_alias="ROVER_PERSONAL_SPACE_STATE")
    personal_space_interval_seconds: int = Field(default=900, validation_alias="ROVER_PERSONAL_SPACE_INTERVAL_SECONDS")
    personal_space_idle_minutes: int = Field(default=10, validation_alias="ROVER_PERSONAL_SPACE_IDLE_MINUTES")
    personal_space_daily_cap: int = Field(default=4, validation_alias="ROVER_PERSONAL_SPACE_DAILY_CAP")

    # Semantic memory / embeddings (free local)
    embeddings_db_path: str = "data/embeddings.db"
    embedding_model: str = Field(default="nomic-embed-text", validation_alias="ROVER_EMBED_MODEL")
    # auto | ollama | hash  (hash = deterministic offline fallback, no probing)
    embedding_backend: str = Field(default="auto", validation_alias="ROVER_EMBED_BACKEND")

    # ---- Hybrid memory + decay (retrieval upgrades) ------------------------
    # FTS5 BM25 + dense vectors fused with Reciprocal Rank Fusion for recall.
    memory_hybrid_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_MEMORY_HYBRID")
    # Store per-memory float32 embeddings (sqlite-vec if installed, else cosine scan).
    memory_vectors_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_MEMORY_VECTORS")
    # Recency half-life (days) for exponential decay; lengthens with access count.
    memory_half_life_days: float = Field(default=30.0, validation_alias="ROVER_MEMORY_HALF_LIFE_DAYS")
    # Never silence a memory completely: decay multiplier is floored here.
    memory_decay_floor: float = Field(default=0.35, validation_alias="ROVER_MEMORY_DECAY_FLOOR")
    # Token budget for the memories injected into the system prompt.
    memory_budget_tokens: int = Field(default=600, validation_alias="ROVER_MEMORY_BUDGET_TOKENS")
    memory_archive_below: float = Field(default=0.08, validation_alias="ROVER_MEMORY_ARCHIVE_BELOW")
    memory_purge_below: float = Field(default=0.02, validation_alias="ROVER_MEMORY_PURGE_BELOW")
    memory_working_ttl_hours: float = Field(default=48.0, validation_alias="ROVER_MEMORY_WORKING_TTL_HOURS")
    memory_rrf_k: int = Field(default=60, validation_alias="ROVER_MEMORY_RRF_K")
    memory_prior_weight: float = Field(default=0.35, validation_alias="ROVER_MEMORY_PRIOR_WEIGHT")
    memory_sweep_minutes: int = Field(default=60, validation_alias="ROVER_MEMORY_SWEEP_MINUTES")

    # ---- Harness: turn context, durable session state, swarm mail ----------
    # The harness owns per-turn compaction, session records and recall entirely.
    harness_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_HARNESS_ENABLED")
    # Token budget for the assembled prompt; older payloads are elided above it.
    harness_budget_tokens: int = Field(default=6000, validation_alias="ROVER_HARNESS_BUDGET_TOKENS")
    # Newest messages that are never modified by compaction.
    harness_keep_recent: int = Field(default=6, validation_alias="ROVER_HARNESS_KEEP_RECENT")
    # Per-message character cap when an old tool/user payload is elided.
    harness_tool_payload_chars: int = Field(default=1200, validation_alias="ROVER_HARNESS_TOOL_PAYLOAD_CHARS")
    # Session records older than this (and not live) are pruned.
    harness_session_ttl_hours: float = Field(default=168.0, validation_alias="ROVER_HARNESS_SESSION_TTL_HOURS")
    harness_max_sessions: int = Field(default=500, validation_alias="ROVER_HARNESS_MAX_SESSIONS")
    # Cascade recall: hits injected per turn and the per-stage deadline.
    harness_recall_limit: int = Field(default=4, validation_alias="ROVER_HARNESS_RECALL_LIMIT")
    harness_recall_timeout_ms: int = Field(default=800, validation_alias="ROVER_HARNESS_RECALL_TIMEOUT_MS")

    # ---- Skill forge: post-task trajectory → SKILL.md ----------------------
    skill_forge_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_SKILL_FORGE")
    skill_forge_min_tools: int = Field(default=3, validation_alias="ROVER_SKILL_FORGE_MIN_TOOLS")
    # LLM distillation is optional; a deterministic template is used without it.
    skill_forge_use_llm: EnvFlag = Field(default=True, validation_alias="ROVER_SKILL_FORGE_LLM")
    skill_forge_dedupe_similarity: float = Field(default=0.72, validation_alias="ROVER_SKILL_FORGE_DEDUPE")
    skill_forge_max_skills: int = Field(default=200, validation_alias="ROVER_SKILL_FORGE_MAX")
    # Self-improvement safety: a procedure is only distilled into a skill after
    # it has been observed to succeed this many times in *independent* runs
    # (1 = learn from a single run, 2 = require a repeat — the default).
    skill_forge_min_repeats: int = Field(default=2, validation_alias="ROVER_SKILL_FORGE_MIN_REPEATS")
    # Require verified success (verifier verdict or clean independent evidence)
    # before harvesting — never learn a procedure from a failed/bogus run.
    skill_forge_require_verified: EnvFlag = Field(default=True, validation_alias="ROVER_SKILL_FORGE_REQUIRE_VERIFIED")

    # ---- Gateway async queue + streaming ----------------------------------
    gateway_queue_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_QUEUE_ENABLED")
    gateway_queue_workers: int = Field(default=4, validation_alias="ROVER_QUEUE_WORKERS")
    gateway_queue_maxsize: int = Field(default=500, validation_alias="ROVER_QUEUE_MAXSIZE")
    # Retention: finished jobs kept in memory (list_jobs / Running now) and
    # finished result files kept in data/jobs/results/. The durable jobs.jsonl
    # log stays append-only either way, so dropped jobs are still discoverable
    # by id, in recent_jobs() and in the usage/brief reports.
    gateway_queue_keep_finished: int = Field(default=20, validation_alias="ROVER_QUEUE_KEEP_FINISHED")
    gateway_queue_keep_results: int = Field(default=100, validation_alias="ROVER_QUEUE_KEEP_RESULTS")
    gateway_queue_timeout: float = Field(default=300.0, validation_alias="ROVER_QUEUE_TIMEOUT")
    # inprocess | redis (redis is optional; falls back to inprocess)
    gateway_queue_retry_backoff: float = Field(default=1.5, validation_alias="ROVER_QUEUE_RETRY_BACKOFF")
    gateway_queue_cancel_grace: float = Field(default=15.0, validation_alias="ROVER_QUEUE_CANCEL_GRACE")
    gateway_queue_backend: str = Field(default="inprocess", validation_alias="ROVER_QUEUE_BACKEND")
    # durable job log (results/ lives next to it); relative paths anchor to the repo
    gateway_jobs_log: str = Field(default="data/jobs/jobs.jsonl", validation_alias="ROVER_QUEUE_LOG")
    redis_url: str | None = Field(default=None, validation_alias="REDIS_URL")
    gateway_stream_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_STREAM_ENABLED")
    gateway_stream_tokens: EnvFlag = Field(default=True, validation_alias="ROVER_STREAM_TOKENS")
    #: Plain conversation answers from a short prompt instead of the full agent
    #: prompt. Measured on the pooled endpoint: 1.73 s to first token instead of
    #: 4.05 s. Work-shaped messages keep the full turn; a short answer that asks
    #: for a tool is dropped and the full turn runs. ROVER_FAST_CHAT=0 restores
    #: the old single path.
    fast_chat_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_FAST_CHAT")

    # ---- Per-turn tool selection -------------------------------------------
    # Every agent call otherwise ships all ~197 tool schemas: measured at ~16K
    # characters of schema on this machine, re-sent on every step of the ReAct
    # loop. A turn starts from the six-tool core set and discovers the rest
    # through `expand_tools`, which adds the matching schema for the same turn.
    tool_subset_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_TOOL_SUBSET")
    # 0 disables subsetting. Values at or above the catalog size are a no-op.
    # 40 keeps the local turn's established surface; a constrained tier starts
    # from the six-tool core instead and ignores this limit.
    tool_subset_limit: int = Field(default=40, validation_alias="ROVER_TOOL_SUBSET_LIMIT")
    # core: only the six named tools plus the expander, whatever the tier.
    # scored: the roomy core plus request-relevant tools, up to the limit above.
    # auto: core on a tier with a published character budget, scored elsewhere.
    tool_subset_mode: str = Field(default="auto", validation_alias="ROVER_TOOL_SUBSET_MODE")
    # ---- Prompt size -------------------------------------------------------
    # auto: the compact prompt on a tier with a published character budget, the
    # full prompt elsewhere. on/off force it for measurement.
    prompt_compact_mode: str = Field(default="auto", validation_alias="ROVER_PROMPT_COMPACT")

    # ---- Hands-free voice loop ---------------------------------------------
    # OFF by default and deliberately so: an always-hot microphone is a standing
    # privacy commitment, not a convenience setting. Turning this on means the
    # browser keeps the mic open for as long as the Voice tab is armed, and audio
    # is sent to the speech-to-text backend on every detected utterance.
    voice_handsfree: EnvFlag = Field(default=False, validation_alias="ROVER_VOICE_HANDSFREE")
    # Word that must start an utterance before it is acted on. With the wake word
    # required, ambient speech is transcribed and then discarded without ever
    # reaching the model.
    voice_wake_word: str = Field(default="jarvis", validation_alias="ROVER_VOICE_WAKE_WORD")
    # Comma-separated mistranscriptions of the wake word that speech-to-text
    # actually produces on this install. The matcher tolerates ~2 edits; anything
    # further out has to be declared here rather than by loosening the budget,
    # which would let ordinary words un-gate the microphone.
    voice_wake_aliases: CsvList = Field(default_factory=list, validation_alias="ROVER_VOICE_WAKE_ALIASES")
    voice_wake_required: EnvFlag = Field(default=True, validation_alias="ROVER_VOICE_WAKE_REQUIRED")
    # Trailing silence that ends an utterance.
    voice_silence_ms: int = Field(default=900, validation_alias="ROVER_VOICE_SILENCE_MS")
    # Leading voice needed before we believe someone is talking (kills key clicks).
    voice_speech_ms: int = Field(default=140, validation_alias="ROVER_VOICE_SPEECH_MS")
    # Hard cap so a noisy room cannot record forever.
    voice_max_utterance_ms: int = Field(default=20000, validation_alias="ROVER_VOICE_MAX_UTTERANCE_MS")
    # Shorter than this is a cough, not a command.
    voice_min_utterance_ms: int = Field(default=350, validation_alias="ROVER_VOICE_MIN_UTTERANCE_MS")
    # Interrupt the assistant's own speech when the user starts talking.
    voice_barge_in: EnvFlag = Field(default=True, validation_alias="ROVER_VOICE_BARGE_IN")

    # ---- Voice-first (Jarvis) mode -----------------------------------------
    # A normal agent turn sends the whole tool catalog (~20K prompt tokens) and
    # takes seconds to tens of seconds. A voice conversation cannot sit in
    # silence that long, so /voice/command speaks a short acknowledgment first
    # and queues the real work behind it. See gateway/routes_voice.py.
    voice_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_VOICE_ENABLED")
    # How the immediate acknowledgment is produced:
    #   canned -> local phrase pool, no model call at all (fastest: local TTS only)
    #   llm    -> tools-free model call (personalised, but pays model latency)
    #   off    -> no acknowledgment; just transcribe and queue
    voice_ack_mode: AckMode = Field(default="canned", validation_alias="ROVER_VOICE_ACK_MODE")
    # Pipe-separated acknowledgment pool used by the canned mode.
    voice_ack_phrases: str = Field(
        default="On it.|Got it.|I'll handle that.|Right away.|Working on it now.",
        validation_alias="ROVER_VOICE_ACK_PHRASES",
    )
    # Synthesize the final answer for speech when the job finishes.
    voice_speak_answer: EnvFlag = Field(default=True, validation_alias="ROVER_VOICE_SPEAK_ANSWER")
    # Speech-only truncation. Long answers stay complete in the transcript and
    # job result; only the spoken clip is shortened so replies stay listenable.
    voice_answer_max_chars: int = Field(default=900, validation_alias="ROVER_VOICE_ANSWER_MAX_CHARS")
    # Whisper model for inbound microphone audio.
    # "base" commits an utterance in about 0.4 s of decode here, against 2.7 s
    # for "small", and the live partial beside it is what makes speech feel
    # immediate. "small" is still the most accurate on CPU — it is exact where
    # base mishears "model download" as "metal download" — so
    # ROVER_VOICE_STT_MODEL=small is the accuracy-over-latency choice.
    voice_stt_model: str = Field(default="base", validation_alias="ROVER_VOICE_STT_MODEL")

    # ---- Tool sandboxing ---------------------------------------------------
    # auto | docker | podman | gvisor | local | off
    sandbox_mode: str = Field(default="auto", validation_alias="ROVER_SANDBOX")
    sandbox_image: str = Field(default="python:3.11-alpine", validation_alias="ROVER_SANDBOX_IMAGE")
    sandbox_cpus: float = Field(default=1.0, validation_alias="ROVER_SANDBOX_CPUS")
    sandbox_memory_mb: int = Field(default=1024, validation_alias="ROVER_SANDBOX_MEMORY_MB")
    sandbox_pids: int = Field(default=128, validation_alias="ROVER_SANDBOX_PIDS")
    sandbox_timeout: int = Field(default=60, validation_alias="ROVER_SANDBOX_TIMEOUT")
    sandbox_disk_mb: int = Field(default=256, validation_alias="ROVER_SANDBOX_DISK_MB")
    # 0 = no network inside sandboxes (default, safest)
    sandbox_network: EnvFlag = Field(default=False, validation_alias="ROVER_SANDBOX_NETWORK")
    sandbox_read_only: EnvFlag = Field(default=True, validation_alias="ROVER_SANDBOX_RO_ROOTFS")
    sandbox_workspace_rw: EnvFlag = Field(default=True, validation_alias="ROVER_SANDBOX_WORKSPACE_RW")
    sandbox_runtime: str = Field(default="", validation_alias="ROVER_SANDBOX_RUNTIME")  # e.g. runsc / kata

    # ---- Hierarchical sub-agent delegation --------------------------------
    delegation_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_DELEGATION")
    delegation_max_workers: int = Field(default=4, validation_alias="ROVER_DELEGATION_WORKERS")
    delegation_max_depth: int = Field(default=2, validation_alias="ROVER_DELEGATION_MAX_DEPTH")
    delegation_timeout: float = Field(default=120.0, validation_alias="ROVER_DELEGATION_TIMEOUT")
    delegation_rpc: EnvFlag = Field(default=True, validation_alias="ROVER_DELEGATION_RPC")

    # ---- Web acquisition (Scrapling-backed, canonical core.web gateway) -----
    # All production web actions flow through core.web.WebGateway -> strategy
    # router -> Scrapling. Scrapling is an OPTIONAL dependency: with it absent
    # the subsystem degrades to typed "not installed" results, never crashes.
    web_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_WEB_ENABLED")
    # auto | static | dynamic | stealth — what the router prefers when the
    # agent does not name a strategy. AUTO = cheapest sufficient (static first).
    web_default_strategy: str = Field(default="auto", validation_alias="ROVER_WEB_STRATEGY")
    # JS-rendered fetching (Playwright Chromium). Needs `scrapling install`.
    web_dynamic_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_WEB_DYNAMIC")
    # Stealth/anti-bot fetching is OFF by default: it is only used when a
    # normal acquisition genuinely fails AND an operator turned it on.
    web_stealth_enabled: EnvFlag = Field(default=False, validation_alias="ROVER_WEB_STEALTH")
    # Whether stealth may solve Cloudflare-style interstitials (needs
    # ROVER_WEB_STEALTH=1 too; still requires an explicit per-call opt-in).
    web_stealth_solve_cloudflare: EnvFlag = Field(default=False, validation_alias="ROVER_WEB_STEALTH_CF")
    # On Android/Termux, keep browser strategies off until explicitly enabled
    # AND verified (Rover never claims untested browser support).
    web_termux_restrict: EnvFlag = Field(default=True, validation_alias="ROVER_WEB_TERMUX_RESTRICT")

    # Timeouts / sizes (resource control — spec §11)
    web_request_timeout: float = Field(default=20.0, validation_alias="ROVER_WEB_TIMEOUT")
    web_browser_timeout: float = Field(default=45.0, validation_alias="ROVER_WEB_BROWSER_TIMEOUT")
    web_max_response_bytes: int = Field(default=5242880, validation_alias="ROVER_WEB_MAX_RESPONSE_BYTES")
    web_max_redirects: int = Field(default=10, validation_alias="ROVER_WEB_MAX_REDIRECTS")
    # Budget of page text kept per result / handed toward the model.
    web_max_content_chars: int = Field(default=20000, validation_alias="ROVER_WEB_MAX_CONTENT_CHARS")

    # SSRF posture. Private/loopback/link-local targets are ALWAYS blocked
    # unless this is explicitly set — for tests or self-hosted intranets.
    web_allow_private_addresses: EnvFlag = Field(default=False, validation_alias="ROVER_WEB_ALLOW_PRIVATE_ADDRESSES")
    # Optional domain policy (comma-separated; `*.example.com` wildcards ok).
    # Empty allow list = all (non-blocked) public domains permitted.
    web_allowed_domains: CsvList = Field(default_factory=list, validation_alias="ROVER_WEB_ALLOWED_DOMAINS")
    web_blocked_domains: CsvList = Field(default_factory=list, validation_alias="ROVER_WEB_BLOCKED_DOMAINS")

    # Crawl ceilings (background crawls go through the canonical JobQueue).
    web_crawl_max_pages: int = Field(default=100, validation_alias="ROVER_WEB_CRAWL_MAX_PAGES")
    web_crawl_max_depth: int = Field(default=4, validation_alias="ROVER_WEB_CRAWL_MAX_DEPTH")
    web_crawl_concurrency: int = Field(default=8, validation_alias="ROVER_WEB_CRAWL_CONCURRENCY")
    web_crawl_wall_clock: float = Field(default=600.0, validation_alias="ROVER_WEB_CRAWL_WALL_CLOCK")
    web_crawl_per_domain_delay_ms: int = Field(default=500, validation_alias="ROVER_WEB_CRAWL_DELAY_MS")

    # Sessions: in-memory cookie jars pinned to explicit domains, never
    # serialized and never shown to the model.
    web_max_sessions: int = Field(default=8, validation_alias="ROVER_WEB_MAX_SESSIONS")
    web_session_ttl: float = Field(default=1800.0, validation_alias="ROVER_WEB_SESSION_TTL")

    # Page cache (canonical core.cache LRUCache). Only unauthenticated GETs.
    web_cache_enabled: EnvFlag = Field(default=True, validation_alias="ROVER_WEB_CACHE")
    web_cache_size: int = Field(default=128, validation_alias="ROVER_WEB_CACHE_SIZE")
    web_cache_ttl: int = Field(default=600, validation_alias="ROVER_WEB_CACHE_TTL")

    # MCP servers config
    mcp_servers_path: str = "data/mcp_servers.json"

    # Skills
    skills_dir: str = "skills"
    auto_skill_threshold: int = 3  # auto-create skill after 3+ tool calls

    # Gateway + channels
    telegram_bot_token: str | None = Field(default=None, validation_alias="TELEGRAM_BOT_TOKEN")
    # Where sentinel alerts are pushed (set by `rover telegram setup`; read by
    # gateway.channels.get_telegram_chat_id). Without it notifications stay local.
    telegram_chat_id: str | None = Field(default=None, validation_alias="TELEGRAM_CHAT_ID")
    discord_bot_token: str | None = Field(default=None, validation_alias="DISCORD_BOT_TOKEN")
    # Optional secret for the Telegram *webhook* route (setWebhook secret_token).
    # When set, /webhook/telegram requires the matching X-Telegram-Bot-Api-Secret-Token
    # header; when unset the webhook stays open (legacy poll/webhook setups).
    telegram_webhook_secret: str | None = Field(default=None, validation_alias="ROVER_TELEGRAM_WEBHOOK_SECRET")
    gateway_port: int = 8000
    # auto | polling | webhook
    telegram_mode: str = Field(default="auto", validation_alias="ROVER_TELEGRAM_MODE")
    # Start Discord/Telegram listeners with gateway
    auto_start_channels: EnvFlag = Field(default=True, validation_alias="ROVER_AUTO_CHANNELS")
    gateway_api_token: str | None = Field(default=None, validation_alias="ROVER_GATEWAY_TOKEN")

    # Scheduler
    scheduler_db: str = "data/scheduler.db"

    # TUI
    history_file: str = "data/tui_history.txt"

    # Paths
    @property
    def base_dir(self) -> Path:
        # Find project root (where this file's parent's parent has README)
        return Path(__file__).parent.parent

    @property
    def data_dir(self) -> Path:
        """Root of the ``data/`` tree, honouring ``ROVER_DATA_DIR``.

        The variable is documented (docs/DEVELOPERS.md, ARCHITECTURE_INVENTORY)
        as the way to point a run at a scratch folder, and a few modules already
        read it directly. ``resolve_path`` did not, so a test run with an
        isolated home still wrote every ``data/…`` record into the checkout and
        read the previous run's state back — which is how a whole suite could
        pass file by file and fail as one process.
        """
        raw = (os.environ.get("ROVER_DATA_DIR") or "").strip()
        return Path(raw) if raw else self.base_dir / "data"

    def resolve_path(self, p: str) -> Path:
        path = Path(p)
        if path.is_absolute():
            return path
        if path.parts and path.parts[0] == "data":
            return self.data_dir.joinpath(*path.parts[1:])
        return self.base_dir / path


config = Config()

# First Rover start on a machine that still has ~/.rover (or ~/.rover): copy it
# into ~/.rover once, never move or delete the old folder. Done here because
# every entry point imports config before it reads the home.
from .home_migration import migrate_legacy_home  # noqa: E402

migrate_legacy_home()
