"""Every tool the gateway can run that changes state, and its undo decision.

An inventory is only worth having if it cannot quietly fall out of date, so the
product carries one and a test enforces it: :func:`unclassified` reports any
registered tool that looks like it changes state and has no row here. Adding a
mutating tool therefore fails the suite until whoever wrote it says, in this
table, whether the change is reversible (and how), announced before it happens,
or refused.

Three decisions, the same three the tool path can honour:

``reversible``
    The inverse is journaled before the action runs (``core.undo``), so undoing
    it restores the prior bytes or the prior value exactly.
``announced``
    There is no inverse — a pointer moved, a remote object was created, a
    memory was written — and the row says so *before* the action, which is what
    :mod:`core.dry_run` shows the person.
``refused``
    The permission gate never lets it run from the agent path.

A tool whose name looks mutating but which changes nothing is listed in
:data:`NOT_STATE_CHANGING` with the reason, so the decision stays explicit
instead of leaking out of the detector.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

REVERSIBLE = "reversible"
ANNOUNCED = "announced"
REFUSED = "refused"


@dataclass(frozen=True)
class InventoryEntry:
    effect: str
    guarantee: str
    how: str

    def to_dict(self) -> dict[str, str]:
        return {"effect": self.effect, "guarantee": self.guarantee, "how": self.how}


def _rev(effect: str, how: str) -> InventoryEntry:
    return InventoryEntry(effect=effect, guarantee=REVERSIBLE, how=how)


def _ann(effect: str, how: str) -> InventoryEntry:
    return InventoryEntry(effect=effect, guarantee=ANNOUNCED, how=how)


def _ref(effect: str, how: str) -> InventoryEntry:
    return InventoryEntry(effect=effect, guarantee=REFUSED, how=how)


_BYTES = "the prior bytes are in the journal's blob store and restored byte-for-byte"

INVENTORY: dict[str, InventoryEntry] = {
    # -- files: exact prior bytes ------------------------------------------
    "file_write": _rev("file contents", f"{_BYTES}; a new file and the directories it created are removed"),
    "write_file": _rev("file contents", f"{_BYTES}; a new file is removed"),
    "create_file": _rev("file contents", f"{_BYTES}; a new file is removed"),
    "overwrite_file": _rev("file contents", _BYTES),
    "append_file": _rev("file contents", f"{_BYTES}, captured before the append"),
    "file_append": _rev("file contents", f"{_BYTES}, captured before the append"),
    "file_edit": _rev("file contents", f"{_BYTES}, captured before the replacement"),
    "str_replace": _rev("file contents", f"{_BYTES}, captured before the replacement"),
    "edit_file": _rev("file contents", f"{_BYTES}, captured before the replacement"),
    "delete_file": _rev("one file", f"{_BYTES} and written back with its mode"),
    "file_delete": _rev("one file", f"{_BYTES} and written back with its mode"),
    "remove_file": _rev("one file", f"{_BYTES} and written back with its mode"),
    "move_file": _rev("one path -> another", "the move is reversed; it refuses if a file has reappeared at the old path"),
    "file_move": _rev("one path -> another", "the move is reversed; it refuses if a file has reappeared at the old path"),
    "rename_file": _rev("one path -> another", "the move is reversed; it refuses if a file has reappeared at the old path"),
    # -- shell --------------------------------------------------------------
    "shell_execute": _rev(
        "anything under the working directory",
        "the git pre-state is captured before the command; every touched path is restored from journaled bytes "
        "and HEAD, and a command outside a git work tree is declared not reversible before it runs",
    ),
    "shell": _rev("anything under the working directory", "same git pre-state capture as shell_execute"),
    "run_backend": _rev("anything under the working directory", "same git pre-state capture as shell_execute"),
    "backend_execute": _ann(
        "whatever the terminal backend runs against",
        "runs in a separate terminal backend, where a git pre-state of this machine does not describe the effect; "
        "the entry names the backend and the command before it runs",
    ),
    "sandbox_run": _ann(
        "a disposable sandbox, and the workspace if the jail cannot isolate it",
        "the sandbox is ephemeral and is not journaled; a command that escapes to the host is announced as a risk before it runs",
    ),
    # -- settings and policy -------------------------------------------------
    "perms_set": _rev("one tool's permission decision", "the prior decision is journaled and written back"),
    "setting_set": _rev("one settings key", "the prior value is journaled; the key is removed when it did not exist"),
    "config_set": _rev("one settings key", "the prior value is journaled; the key is removed when it did not exist"),
    # -- local memory and indexes -------------------------------------------
    "memory_add": _ann("curated memory", "a memory write has no inverse; the entry records what was added"),
    "memory2_remember": _ann("long-term memory", "a memory write has no inverse; the entry records what was added"),
    "memory_ingest": _ann("the semantic index", "documents are embedded into local storage; re-ingesting is idempotent"),
    "memory_sweep": _ann("memory lifecycle", "archives and purges stale memories; it previews with dry_run first"),
    "embeddings_add": _ann("the embedding index", "index rows are added; no inverse is recorded"),
    "embeddings_ingest": _ann("the embedding index", "a file or directory is embedded; no inverse is recorded"),
    "embeddings_clear": _ann("the embedding index", "every row is dropped; there is no inverse, so this is announced"),
    "skill_harvest": _ann("a new skill directory", "writes a SKILL.md; the new files are named in the entry"),
    "skill_use": _ann(
        "whatever the skill does", "a skill runs arbitrary code; it is announced and its own tools journal themselves"
    ),
    "continuous_learning_add_finding": _ann("the learning store", "a finding is recorded; no inverse is recorded"),
    "continuous_learning_mark_false_positive": _ann("the learning store", "a finding is relabelled; no inverse is recorded"),
    # -- missions, delegation, fleets ---------------------------------------
    "mission_start": _ann("a running mission", "starts work that keeps running; the entry names the mission to stop"),
    "mission_resume": _ann("a running mission", "resumes work; the entry names the mission to stop"),
    "delegate_tasks": _ann("subagent work", "spawns subagents that act on their own; what they change is journaled by them"),
    "subagent_spawn": _ann("subagent work", "spawns one subagent; what it changes is journaled by it"),
    "fleet_distribute_task": _ann("work on fleet workers", "hands a task to other machines, which journal their own changes"),
    "harness_swarm_spawn": _ann("harness agents", "spawns harness agents; their changes are journaled on their machines"),
    "pentest_distribute_task": _ann(
        "work on distributed scanners", "hands a task to scanners; findings are appended, not reversed"
    ),
    "swe_develop": _ann(
        "the working tree, through a coding loop", "the loop edits files through journaled tools; the loop itself is announced"
    ),
    "start_self_improvement_background_checker": _ann("a background thread", "starts a watcher; it is stopped by its stop tool"),
    "stop_self_improvement_background_checker": _ann("a background thread", "stops a watcher it started"),
    "run_self_improvement_reflection": _ann("the improvement proposal store", "writes a proposal; proposals are additive"),
    # -- control room layout -------------------------------------------------
    "dashboard_add_panel": _ann("the control room layout", "adds a panel; the layout is not journaled"),
    "dashboard_move_panel": _ann("the control room layout", "moves a panel; the layout is not journaled"),
    "dashboard_remove_panel": _ann("the control room layout", "removes a panel; the layout is not journaled"),
    "dashboard_update_panel": _ann("the control room layout", "edits a panel; the layout is not journaled"),
    "dashboard_update_tab": _ann("the control room layout", "edits a tab; the layout is not journaled"),
    # -- integrations and credentials ---------------------------------------
    "add_api_key": _ann("the local key store", "stores a key; the entry names the provider so it can be removed by hand"),
    "mcp_add_server": _ann("MCP server configuration", "registers a server; the entry names it so it can be removed"),
    "mcp_remove_server": _ann("MCP server configuration", "unregisters a server; the entry names it"),
    "mcp_connect_all": _ann("MCP server sessions", "opens sessions with configured servers; sessions end with the process"),
    "mcp_call": _ann(
        "whatever the MCP tool does", "a remote tool call; the row exists so a new MCP server cannot act unreviewed"
    ),
    "jira_create_issue": _ann("an issue in Jira", "creates a remote issue; it can be deleted in Jira, not by undo"),
    "linear_create_issue": _ann("an issue in Linear", "creates a remote issue; it can be deleted in Linear, not by undo"),
    "slack_notify": _ann("a Slack message", "posts to a channel; the entry names the channel and time so it can be withdrawn"),
    # -- device and application control -------------------------------------
    "computer_action": _ann(
        "the pointer, the keyboard and whatever they act on",
        "journaled as not reversible before the pointer moves, because an action cannot be replayed backwards",
    ),
    "screen_action_before": _ref(
        "a click or keystroke on the host", "the permission gate denies GUI control from the agent path"
    ),
    "screen_action_after": _ref("a click or keystroke on the host", "the permission gate denies GUI control from the agent path"),
    "screen_watch": _ref("a screen watcher", "the permission gate denies GUI control from the agent path"),
    "browser_click": _ann("the page in a controlled browser", "a click in a page cannot be replayed backwards; announced first"),
    "browser_type": _ann("the page in a controlled browser", "typed text cannot be replayed backwards; announced first"),
    "screen_record_start": _ann("a recording on disk", "starts a capture; the entry names it so it can be stopped"),
    "screen_record_stop": _ann("a recording on disk", "stops a capture"),
    "screen_record_save": _ann("a file on disk", "saves a recording; the new file is named in the entry"),
    "speech_synthesize": _ann("an audio file", "writes audio to the workspace; the new file is named in the entry"),
    "speech_clone_prompt_create": _ann("the voice profile store", "writes a voice profile; it can be deleted by hand"),
    "transcribe_audio": _ann("a transcript file", "writes a transcript; the new file is named in the entry"),
    "transcribe_voice_memo": _ann("a transcript file", "writes a transcript; the new file is named in the entry"),
    # -- phone control (consent-gated on the device) -------------------------
    "android_connect": _ann("a paired phone connection", "pairs a phone; unpairing is a manual step, so this is announced"),
    "android_tap": _ann("the phone's screen", "a tap on the phone cannot be replayed backwards; announced and consent-gated"),
    "android_type": _ann("the phone's text field", "typed text cannot be replayed backwards; announced and consent-gated"),
    "android_launch_app": _ann("the phone's foreground app", "launches an app; the prior foreground app is named in the entry"),
    "android_permission_grant": _ann(
        "a phone app permission", "grants an Android permission; it is revoked with android_permission_revoke"
    ),
    "android_permission_revoke": _ann(
        "a phone app permission", "revokes an Android permission; it is granted again with android_permission_grant"
    ),
    "android_permission_set_ops": _ann(
        "a phone app's special access", "changes special app access; the prior state is named in the entry"
    ),
    "avatar_synthesize_audio": _ann("an audio file", "writes audio for the avatar; the new file is named in the entry"),
    # -- security scanners that keep state -----------------------------------
    "pentest_add_finding": _ann("a pentest run's findings", "appends a finding; findings are additive"),
    "pentest_create_run": _ann("a pentest run", "creates a run record; the entry names it"),
    "pentest_generate_patch": _ann("a patch file", "writes a patch into the run directory; the new file is named in the entry"),
    # -- updates -------------------------------------------------------------
    "install_package": _ann("the Python environment", "installs a package; uninstalling is a manual step, so it is announced"),
    "do_update": _ann("the installation", "replaces product files; the entry names the version it replaces"),
    "rollback_checkpoint": _ann("a checkpoint", "writes a checkpoint; checkpoints are additive"),
    "rollback_restore": _ann("the working tree", "restores a checkpoint over the current tree; it is not itself journaled"),
    # -- security tooling ----------------------------------------------------
    "shell_exploit": _ann("a sandboxed exploit run", "runs in the sandbox and is not journaled"),
    "custom_exploit_runtime": _ann("an exploit runtime", "runs generated code in the sandbox and is not journaled"),
    "public_api_refresh": _ann("the public-API catalog", "refreshes a cached catalog; the prior catalog is not kept"),
}

# Tools whose name matched the mutation detector but which change nothing.
NOT_STATE_CHANGING: dict[str, str] = {
    "check_update": "reports the available version and installs nothing",
    "rollback_diff": "compares two checkpoints and writes nothing",
    "screen_record_status": "reports whether a capture is running",
    "browser_close": "closes a page this process opened",
    "browser_xss_test": "scans a URL the person names and writes no local state",
    "bug_bounty_workflow": "reads scope and reports; every write it makes goes through a journaled tool",
    "dast_scan": "scans a URL and appends findings through the scanner",
    "sast_scan": "reads files and appends findings",
    "sast_dast_combined": "reads files and scans URLs, appending findings",
    "attack_surface_mapping": "reads and reports",
    "fingerprinting": "probes a host and reports",
    "scan_api_spec": "reads an API spec and reports",
    "subdomain_enum": "resolves names and reports",
    "domain_verify": "checks DNS records and reports",
    "search_vuln_kb": "reads the local vulnerability knowledge base",
    "generate_bounty_poc": "generates a proof-of-concept into the sandbox and reports",
    "generate_compliance_report": "writes a report through a journaled file tool",
    "generate_github_actions_workflow": "generates CI config text for the person to save",
    "generate_gitlab_ci": "generates CI config text for the person to save",
    "generate_jenkinsfile": "generates CI config text for the person to save",
    "http_proxy_intercept": "records proxied traffic; the capture is bounded and in memory",
    "get_rate_limit_status": "reports the current rate limit",
    "check_api_key_health": "probes a key and reports",
    "test_api_key_response_time": "probes a key and reports",
    "test_custom_api_response_time": "probes an endpoint and reports",
    "harness_message": "sends a message to a harness agent, which acts for itself",
    "pentest_view_run": "reads one scan run",
    "mission_status": "reports mission state",
    "skill_list": "lists installed skills",
    "skill_forge_stats": "reports harvest statistics",
}

# Name tokens that mark a tool as a possible mutation, used to catch a new
# state-changing tool that nobody has classified yet.
MUTATION_TOKENS = frozenset(
    """
    write save create delete remove add append edit patch move rename copy set put
    update clear purge truncate install uninstall upgrade apply run exec execute
    spawn start stop restart restore rollback ingest synthesize record remember
    connect disconnect grant revoke tap type click press launch open close submit
    send post upload notify refresh resume distribute develop intercept proxy call
    sweep harvest forget overwrite erase reset
    """.split()
)

STATE_CHANGING_RISKS = frozenset({"write", "execute", "gui", "admin"})


def lookup(tool: str) -> InventoryEntry | None:
    return INVENTORY.get(tool)


def looks_mutating(name: str, risk: str | None = None) -> bool:
    """Whether a tool name (or its declared risk) says it may change state."""
    if risk and risk in STATE_CHANGING_RISKS:
        return True
    return bool(set(str(name).split("_")) & MUTATION_TOKENS)


def classify_candidate(name: str, risk: str | None = None) -> dict[str, Any] | None:
    """The inventory row for ``name``, or ``None`` when it has no decision."""
    entry = INVENTORY.get(name)
    if entry is not None:
        return {"name": name, **entry.to_dict()}
    if name in NOT_STATE_CHANGING:
        return {"name": name, "effect": "none", "guarantee": "read-only", "how": NOT_STATE_CHANGING[name]}
    if looks_mutating(name, risk):
        return None
    return {"name": name, "effect": "none", "guarantee": "read-only", "how": "not a state-changing tool"}


def unclassified(tools: Iterable[str], risk_of=None) -> list[str]:
    """Registered tools that look like mutations and have no inventory row."""
    missing: list[str] = []
    for name in sorted(set(tools)):
        risk = None
        if risk_of is not None:
            try:
                risk = risk_of(name)
            except Exception:  # noqa: BLE001 - a classification failure must not hide a gap
                risk = None
        if name in INVENTORY or name in NOT_STATE_CHANGING:
            continue
        if looks_mutating(name, risk):
            missing.append(name)
    return missing


def rows() -> list[dict[str, str]]:
    """The inventory as the product shows it: one row per tool."""
    out = [{"name": name, **entry.to_dict()} for name, entry in sorted(INVENTORY.items())]
    out.extend(
        {"name": name, "effect": "none", "guarantee": "read-only", "how": how} for name, how in sorted(NOT_STATE_CHANGING.items())
    )
    return out


__all__ = [
    "ANNOUNCED",
    "INVENTORY",
    "InventoryEntry",
    "MUTATION_TOKENS",
    "NOT_STATE_CHANGING",
    "REFUSED",
    "REVERSIBLE",
    "STATE_CHANGING_RISKS",
    "classify_candidate",
    "looks_mutating",
    "lookup",
    "rows",
    "unclassified",
]
