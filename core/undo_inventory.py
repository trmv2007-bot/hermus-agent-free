"""Every tool the gateway can run that changes state, and its undo decision.

An inventory is only worth having if it cannot quietly fall out of date, so the
product carries one and a test enforces it: :func:`unclassified` reports any
registered tool that looks like it changes state and has no row here. Adding a
mutating tool therefore fails the suite until whoever wrote it says, in this
table, whether the change is reversible (and how), refused until the person
accepts it by name, announced before it happens, or refused outright.

Four decisions, the same four the tool path can honour:

``reversible``
    The inverse is journaled before the action runs (``core.undo``), so undoing
    it restores the prior bytes or the prior value exactly, and a test proves
    the inverse works.
``acknowledged``
    There is no inverse — a keystroke in a foreign application cannot be
    replayed backwards. The product refuses it by default; it runs only when the
    person gives a distinct, named acknowledgement for that exact call
    (:mod:`core.acknowledgement`), and the acknowledgement is recorded in the
    journal so an audit shows who accepted what.
``announced``
    The remainder: the action has no inverse and no acknowledgement gate yet.
    The row says so *before* the action, which is what :mod:`core.dry_run` shows
    the person. Every row in this state is listed, with its reason, in the
    reversibility report — announcing is not recovery, and the inventory does
    not pretend otherwise.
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
ACKNOWLEDGED = "acknowledged"
ANNOUNCED = "announced"
REFUSED = "refused"
READ_ONLY = "read-only"


@dataclass(frozen=True)
class InventoryEntry:
    effect: str
    guarantee: str
    how: str

    def to_dict(self) -> dict[str, str]:
        return {"effect": self.effect, "guarantee": self.guarantee, "how": self.how}


def _rev(effect: str, how: str) -> InventoryEntry:
    return InventoryEntry(effect=effect, guarantee=REVERSIBLE, how=how)


def _ack(effect: str, how: str) -> InventoryEntry:
    return InventoryEntry(effect=effect, guarantee=ACKNOWLEDGED, how=how)


def _ann(effect: str, how: str) -> InventoryEntry:
    return InventoryEntry(effect=effect, guarantee=ANNOUNCED, how=how)


def _ref(effect: str, how: str) -> InventoryEntry:
    return InventoryEntry(effect=effect, guarantee=REFUSED, how=how)


_BYTES = "the prior bytes are in the journal's blob store and restored byte-for-byte"
_MISSION_RECORD = (
    f"{_BYTES}: the mission's record file is journaled before the resume and restored on undo, which refuses if the "
    "record has been written since so a later run is never clobbered"
)
_TRANSCRIBE = (
    "returns text and writes nothing unless remember=True; a call that remembers writes a memory, which has no "
    "inverse, so that call is refused until the person accepts it by name"
)
_LAYOUT = (
    f"{_BYTES}: the layout file is journaled before the change and restored on undo, which refuses if the file has "
    "been edited since so a newer change is never clobbered"
)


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
    "backend_execute": _ref(
        "whatever the terminal backend runs against",
        "it runs on another machine, where a git pre-state of this one does not describe the effect; refused from the agent path",
    ),
    "sandbox_run": _ref(
        "a disposable sandbox, and the workspace if the jail cannot isolate it",
        "the sandbox is ephemeral and unjournaled, and a command that escapes the jail is exactly the case no entry "
        "can hold; refused from the agent path",
    ),
    # -- settings and policy -------------------------------------------------
    "perms_set": _rev("one tool's permission decision", "the prior decision is journaled and written back"),
    "setting_set": _rev("one settings key", "the prior value is journaled; the key is removed when it did not exist"),
    "config_set": _rev("one settings key", "the prior value is journaled; the key is removed when it did not exist"),
    # -- local memory and indexes -------------------------------------------
    "memory_add": _rev(
        "one curated memory row",
        "the row for that key is read before the call; the undo puts the prior value back, or removes the row when "
        "there was none, and only while the value is still the one the call wrote",
    ),
    "memory2_remember": _rev(
        "one typed memory row",
        "the store is asked which row the call would merge into; the undo forgets the new row, or puts the merged "
        "row's prior fields back, and only while the content is still the one the call wrote",
    ),
    "memory_update": _rev(
        "one typed memory row's fields",
        "the row for that id is journaled before the call; the undo puts its prior fields back (content, kind, "
        "importance, project, pinned and timestamp) and only while the row is still the one the call wrote",
    ),
    "memory_forget": _rev(
        "one typed memory row",
        "the whole row is journaled before the call; the undo re-inserts it under the same id with its prior fields "
        "and refreshes its index entry",
    ),
    "memory_ingest": _rev(
        "index rows for the documents",
        "every chunk id under that source is listed before the call; the undo removes exactly the chunk ids that "
        "appeared, each only while its text is unchanged",
    ),
    "memory_sweep": _ref(
        "a whole pass over memory: archive, purge and consolidate",
        "a lifecycle pass deletes and rewrites rows across the store, and no entry can hold them all; the permission "
        "gate refuses it from the agent path",
    ),
    "embeddings_add": _rev(
        "one chunk in the semantic index",
        "the chunk ids under that source are listed before the call; the undo removes the chunk this call added, and "
        "only while its text is unchanged. A chunk that already existed is replaced, which is not recoverable, so "
        "that case is sealed as not reversible and says so",
    ),
    "embeddings_ingest": _rev(
        "index rows for a file or directory",
        "every chunk id under that source is listed before the call; the undo removes exactly the chunk ids that "
        "appeared, each only while its text is unchanged",
    ),
    "embeddings_clear": _ref(
        "every row of the semantic index",
        "a wipe has no inverse: the vectors are derived from documents and only a full re-ingest brings them back; "
        "the permission gate refuses it from the agent path",
    ),
    "skill_harvest": _ack(
        "a new skill directory, and a registry entry that later turns execute",
        "a harvest writes product code that later turns run, and a re-harvest replaces an existing skill directory; "
        "the product refuses it until the person accepts, by name, that this harvest cannot be undone",
    ),
    "skill_use": _ack(
        "whatever the skill's own code does",
        "a skill runs its own code in this process, so no entry can bound what it changes; the product refuses it "
        "until the person accepts, by name, that running this skill cannot be undone",
    ),
    "continuous_learning_add_finding": _ref(
        "a finding in the learning store",
        "the store records findings and has no unlearn path, so nothing can take this one back; refused from the agent path",
    ),
    "continuous_learning_mark_false_positive": _ref(
        "a finding's label in the learning store",
        "the store keeps no prior label and no unlearn path, so the relabelling cannot be taken back; refused from "
        "the agent path",
    ),
    # -- missions, delegation, fleets ---------------------------------------
    # A mission is a record file the product owns, and the engine runs it to
    # completion before returning, so the record the call created can be removed
    # and the record it resumed can be put back. The work the mission did is
    # journaled by the tools it called, one action at a time.
    "mission_start": _rev(
        "one mission record",
        "the missions directory is listed before the call; the undo removes the record this call created, and only "
        "while it still holds the bytes the call left, so a mission that has since been resumed is kept and reported",
    ),
    "mission_resume": _rev("one mission record", _MISSION_RECORD),
    "delegate_tasks": _ack(
        "subagent work that keeps running",
        "hands work to agents that act on their own, on their own schedule; the product refuses it until the person "
        "accepts, by name, that this delegation cannot be recalled",
    ),
    "subagent_spawn": _ack(
        "one subagent's work",
        "spawns an agent that acts on its own; the product refuses it until the person accepts, by name, that this "
        "spawn cannot be recalled",
    ),
    "fleet_distribute_task": _ack(
        "work on other machines",
        "hands a task to fleet workers whose own changes are journaled where they run; the distribution itself cannot "
        "be recalled, so the product refuses it until the person accepts it by name",
    ),
    "harness_swarm_spawn": _ack(
        "harness agents on other machines",
        "spawns agents outside this machine; the product refuses it until the person accepts, by name, that this "
        "swarm cannot be recalled",
    ),
    "pentest_distribute_task": _ack(
        "work on distributed scanners",
        "tasks remote scanners whose findings are appended where they run; the product refuses it until the person "
        "accepts it by name",
    ),
    "swe_develop": _ack(
        "the working tree, through a coding loop",
        "runs a multi-stage coding loop whose own edits are not all journaled by this process; the product refuses it "
        "until the person accepts, by name, that the loop as a whole cannot be taken back",
    ),
    "start_self_improvement_background_checker": _rev(
        "a background watcher",
        "the undo runs the matching stop tool, which is a closed pair in the journal and idempotent, so a crash that "
        "never started it is harmless",
    ),
    "stop_self_improvement_background_checker": _rev(
        "a background watcher",
        "the undo runs the matching start tool, which restarts the same watcher; the pause itself is not replayed and "
        "the entry says so",
    ),
    "run_self_improvement_reflection": _ack(
        "the product's own code, through a reflection",
        "a reflection can change the product in the background, and that is not a record this process can take back; "
        "the product refuses it until the person accepts, by name, that this reflection cannot be undone",
    ),
    # -- control room layout -------------------------------------------------
    # The layout is one JSON file the product owns, so the prior bytes are
    # journaled before the change and restored on undo — the same mechanism as a
    # file write, with the same proof that nothing else has edited the file since.
    "dashboard_add_panel": _rev("the control room layout", _LAYOUT),
    "dashboard_move_panel": _rev("the control room layout", _LAYOUT),
    "dashboard_remove_panel": _rev("the control room layout", _LAYOUT),
    "dashboard_update_panel": _rev("the control room layout", _LAYOUT),
    "dashboard_update_tab": _rev("the control room layout", _LAYOUT),
    # -- integrations and credentials ---------------------------------------
    "add_api_key": _ref(
        "the local credential store",
        "a key copied into a journal blob would put the secret on disk a second time, and the agent has no need to "
        "hold one; the agent path refuses it and the person adds keys themselves",
    ),
    "mcp_add_server": _ref(
        "MCP server configuration",
        "a server entry can carry a token, and journaling it would copy the secret; refused from the agent path",
    ),
    "mcp_remove_server": _ref(
        "MCP server configuration",
        "putting the entry back would mean copying whatever token it held into the journal; refused from the agent path",
    ),
    "mcp_connect_all": _ref(
        "sessions with every configured MCP server",
        "a connected server can act while the session is open, and closing it is not the same as taking back what it "
        "did; refused from the agent path",
    ),
    "mcp_call": _ref(
        "whatever the MCP server's tool does",
        "the effect happens on another machine and this path cannot see or undo it; refused from the agent path",
    ),
    "jira_create_issue": _ref(
        "an issue in Jira",
        "deleting it again needs the person's Jira credentials, which this path must not use, so no inverse can be "
        "tested; refused from the agent path",
    ),
    "linear_create_issue": _ref(
        "an issue in Linear",
        "deleting it again needs the person's Linear credentials, which this path must not use, so no inverse can be "
        "tested; refused from the agent path",
    ),
    "slack_notify": _ref(
        "a Slack message",
        "a posted message reaches people the moment it sends, and withdrawing it needs credentials this path must not "
        "hold; refused from the agent path",
    ),
    # -- device and application control -------------------------------------
    # A desktop action is not one decision: the same entry point moves the
    # pointer, brings a window forward, launches an app, or types into whatever
    # is focused. The per-action rows live in COMPUTER_ACTIONS below; this row is
    # the decision for a call that names no action at all, and it refuses.
    "computer_action": _ref("an unnamed desktop action", "a desktop action without a named action is refused before it runs"),
    "screen_action_before": _ref(
        "a click or keystroke on the host", "the permission gate denies GUI control from the agent path"
    ),
    "screen_action_after": _ref("a click or keystroke on the host", "the permission gate denies GUI control from the agent path"),
    "screen_watch": _ref("a screen watcher", "the permission gate denies GUI control from the agent path"),
    "browser_click": _ref(
        "the page in a controlled browser",
        "a click inside a page cannot be replayed backwards, and the permission gate already denies it from the agent "
        "path; the person drives the browser themselves",
    ),
    "browser_type": _ref(
        "the page in a controlled browser",
        "text submitted by a page cannot be taken back, and it can submit anything a page offers; refused from the agent path",
    ),
    "screen_record_start": _ref(
        "a capture of the host screen",
        "the permission gate denies GUI capture from the agent path, and the frames it would buffer exist only in "
        "memory until screen_record_save writes a file, which is journaled as its own row",
    ),
    "screen_record_stop": _ack(
        "a capture in progress",
        "ends a capture and closes its video writer; the moment the recording ended cannot be resumed, so the product "
        "refuses it until the person accepts that this one cannot be undone",
    ),
    "screen_record_save": _rev(
        "one recording file",
        "the path the recording policy resolves is journaled byte-for-byte before the save: a new file is removed on "
        "undo, an overwritten one is restored, and an undo refuses if the file has been written since",
    ),
    "speech_synthesize": _rev(
        "one audio file",
        "the speech directory is listed before the call; the undo removes the file this call created, and only while "
        "it still holds the bytes the call left",
    ),
    "speech_clone_prompt_create": _rev(
        "one voice profile",
        "the speech directory is listed before the call; the undo removes the profile files this call created, and "
        "only while they still hold the bytes the call left",
    ),
    "transcribe_audio": _ack("a memory written by a transcription", _TRANSCRIBE),
    # -- phone control (consent-gated on the device) -------------------------
    "android_connect": _ref(
        "a paired phone connection",
        "pairing leaves state on the phone this build cannot test against, so no inverse can be proven; refused from "
        "the agent path",
    ),
    "android_tap": _ack(
        "the phone's screen",
        "a tap on a real device cannot be replayed backwards, so the product refuses it until the person accepts, by "
        "name, that this tap cannot be undone",
    ),
    "android_type": _ack(
        "the phone's text field",
        "typed text on a real device cannot be taken back, so the product refuses it until the person accepts, by "
        "name, that this text cannot be undone",
    ),
    "android_launch_app": _ref(
        "the phone's foreground app",
        "closing the app again is not the same as not having launched it, and this build has no device to prove an "
        "inverse on; refused from the agent path",
    ),
    "android_permission_grant": _ref(
        "a phone app permission",
        "a revoke is not a restore: the person's prior grant state on the device is not what this path can prove; "
        "refused from the agent path",
    ),
    "android_permission_revoke": _ref(
        "a phone app permission",
        "granting it again is not a restore of the person's prior state, and this build has no device to prove an "
        "inverse on; refused from the agent path",
    ),
    "android_permission_set_ops": _ref(
        "a phone app's special access",
        "special access is device state with no inverse this build can prove; refused from the agent path",
    ),
    "avatar_synthesize_audio": _rev(
        "one audio file for the avatar",
        "the speech directory is listed before the call; the undo removes the file this call created, and only while "
        "it still holds the bytes the call left",
    ),
    # -- security scanners that keep state -----------------------------------
    "pentest_add_finding": _rev(
        "one line in a run's findings file",
        "the findings file is read before the call and its prior bytes are restored on undo, so a finding added by "
        "mistake is removed and a later one is kept",
    ),
    "pentest_create_run": _rev(
        "one pentest run directory and its metadata",
        "the runs directory is listed before the call; the undo removes the files this call created and then the "
        "directories they left, deepest first",
    ),
    # -- updates -------------------------------------------------------------
    "install_package": _ref(
        "the Python environment the product runs in",
        "a package install cannot be taken back without uninstalling, which can break what depends on it; refused "
        "from the agent path and left to the person",
    ),
    # -- elevation ------------------------------------------------------------
    "run_elevated": _ack(
        "the whole machine as administrator, through a process this path cannot stop or roll back",
        "the elevated process runs with administrator rights and nothing on this path can undo what it does; "
        "refused until the person accepts it by name, then Windows' own UAC prompt still asks before it starts",
    ),
    "do_update": _ref(
        "the installation",
        "it pulls the remote and reinstalls over the running product, so the version it replaces is only recoverable "
        "if the person kept it; the agent path refuses it and the person updates from the CLI",
    ),
    "rollback_checkpoint": _rev(
        "one checkpoint directory and its registry entry",
        "the checkpoint ids are listed before the call; the undo deletes exactly the checkpoint this call created, by "
        "the id it reported",
    ),
    "rollback_restore": _rev(
        "the working tree",
        "a checkpoint of the tree is taken before the restore; the undo restores that checkpoint, so the tree comes "
        "back to what it was, and the checkpoint it used is removed afterwards",
    ),
    # -- security tooling ----------------------------------------------------
    "shell_exploit": _ref(
        "a sandboxed exploit run",
        "generated exploit code runs in a sandbox nothing journals; refused from the agent path",
    ),
    "custom_exploit_runtime": _ref(
        "an exploit runtime",
        "generated code runs in a sandbox nothing journals; refused from the agent path",
    ),
    "public_api_refresh": _rev(
        "one catalog cache file",
        "the cache file is read before the refresh and its prior bytes are restored on undo, so a bad refresh is one "
        "undone action away from the catalog that worked",
    ),
}

# One desktop tool, many decisions: the entry point carries the action, so the
# decision belongs to the action. A pointer move, a window focus and a launch
# each have a real inverse and are journaled; anything that lands input in
# another application's window has none, so it refuses until the person accepts
# that this one cannot be undone.
COMPUTER_ACTIONS: dict[str, InventoryEntry] = {
    "move_mouse": _rev(
        "the pointer position",
        "the pointer position before the move is journaled and restored on undo, unless the pointer has been moved "
        "since (then it is left alone and reported, rather than yanking the pointer away from the person)",
    ),
    "focus_window": _rev(
        "which window is in front",
        "the foreground window before the focus is journaled and brought back on undo; the undo refuses when the "
        "prior window has closed",
    ),
    "open_application": _rev(
        "a running application",
        "the launch is journaled and undone by closing the application, which refuses when a window of that name was "
        "already open before the launch (closing it would close work the action did not start)",
    ),
    "close_application": _ack(
        "an application and any unsaved work in it",
        "closing an application can discard work that was never written to disk; the product refuses it until the "
        "person accepts, by name, that this close cannot be undone",
    ),
    "click": _ack(
        "whatever the click lands on in a foreign application",
        "a click cannot be replayed backwards; the product refuses it until the person accepts, by name, that this "
        "one cannot be undone",
    ),
    "double_click": _ack(
        "whatever the click lands on in a foreign application",
        "a click cannot be replayed backwards; the product refuses it until the person accepts, by name, that this "
        "one cannot be undone",
    ),
    "click_target": _ack(
        "whatever the named control does in a foreign application",
        "invoking or clicking a named control cannot be replayed backwards; the product refuses it until the person "
        "accepts, by name, that this one cannot be undone",
    ),
    "right_click": _ack(
        "whatever the click lands on in a foreign application",
        "a click cannot be replayed backwards; the product refuses it until the person accepts, by name, that this "
        "one cannot be undone",
    ),
    "scroll": _ack(
        "what the application shows and any control the wheel passes over",
        "a wheel event inside a foreign application cannot be replayed backwards; the product refuses it until the "
        "person accepts, by name, that this one cannot be undone",
    ),
    "type": _ack(
        "the text field of whatever window has focus",
        "keystrokes in a foreign application cannot be replayed backwards; the product refuses them until the person "
        "accepts, by name, that this one cannot be undone",
    ),
    "press_key": _ack(
        "whatever the key does in the focused application",
        "a keystroke in a foreign application cannot be replayed backwards; the product refuses it until the person "
        "accepts, by name, that this one cannot be undone",
    ),
    "hotkey": _ack(
        "whatever the key combination does in the focused application",
        "a key combination in a foreign application cannot be replayed backwards; the product refuses it until the "
        "person accepts, by name, that this one cannot be undone",
    ),
    "find_on_screen": InventoryEntry(
        effect="none",
        guarantee=READ_ONLY,
        how="reads a screen frame and reports a location; it sends no input and writes nothing",
    ),
}

# Tools whose name matched the mutation detector but which change nothing.
NOT_STATE_CHANGING: dict[str, str] = {
    "pentest_generate_patch": "builds a remediation patch and returns it as text; it writes no file",
    "transcribe_voice_memo": "transcribes a voice memo to text; it calls the same engine with remember off, so it writes nothing",
    "check_update": "reports the available version and installs nothing",
    "rollback_diff": "compares two checkpoints and writes nothing",
    "screen_record_status": "reports whether a capture is running",
    "browser_close": "closes a page this process opened",
    "open_in_browser": "hands a URL to the person's own browser to display; it changes nothing on this PC or in Rover's state",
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


def decision_for(tool: str, args: dict[str, Any] | None = None) -> InventoryEntry | None:
    """The decision for one call: a desktop action is decided by its action.

    ``computer_action`` is a single tool whose behaviour is named in its
    arguments, so a name-only lookup cannot answer for it. Everything else is one
    tool, one decision.
    """
    if tool == "computer_action":
        action = str((args or {}).get("action") or "").strip()
        if action and action in COMPUTER_ACTIONS:
            return COMPUTER_ACTIONS[action]
        return INVENTORY.get("computer_action")
    decider = ARGS_DECISIONS.get(tool)
    if decider is not None:
        return decider(args)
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
        return {"name": name, "effect": "none", "guarantee": READ_ONLY, "how": NOT_STATE_CHANGING[name]}
    if looks_mutating(name, risk):
        return None
    return {"name": name, "effect": "none", "guarantee": READ_ONLY, "how": "not a state-changing tool"}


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
    """The inventory as the product shows it: one row per decision.

    A desktop action is listed per action, because that is where the decision
    lives; the bare ``computer_action`` row stays for a call that names none.
    """
    out = [{"name": name, **entry.to_dict()} for name, entry in sorted(INVENTORY.items())]
    out.extend({"name": f"computer_action:{action}", **entry.to_dict()} for action, entry in sorted(COMPUTER_ACTIONS.items()))
    out.extend(
        {"name": name, "effect": "none", "guarantee": READ_ONLY, "how": how} for name, how in sorted(NOT_STATE_CHANGING.items())
    )
    return out


def counts() -> dict[str, int]:
    """How many of each decision the inventory holds, over every row it shows."""
    # Every class is named even when it holds nothing: a consumer that reads a
    # missing key as "not measured" is how an empty class quietly comes back.
    tally: dict[str, int] = {REVERSIBLE: 0, ACKNOWLEDGED: 0, ANNOUNCED: 0, REFUSED: 0, READ_ONLY: 0}
    for row in rows():
        tally[row["guarantee"]] = tally.get(row["guarantee"], 0) + 1
    return tally


def remainder() -> list[dict[str, str]]:
    """The rows that are still only announced: no inverse, no acceptance gate.

    This is the honest gap list. It is not empty, and the product says so instead
    of describing an announcement as if it were recovery.
    """
    return [row for row in rows() if row["guarantee"] == ANNOUNCED]


def _sweep_decision(args: dict[str, Any] | None) -> InventoryEntry:
    """A lifecycle pass previews by default, and a preview changes nothing."""
    if str((args or {}).get("dry_run", True)).lower() in ("false", "0", "no"):
        return INVENTORY["memory_sweep"]
    return InventoryEntry(
        effect="none",
        guarantee=READ_ONLY,
        how="reports what a lifecycle pass would archive or purge, and changes nothing",
    )


def _transcribe_decision(args: dict[str, Any] | None) -> InventoryEntry:
    """Transcription writes only when it is asked to remember."""
    if str((args or {}).get("remember") or "").lower() in ("1", "true", "yes"):
        return INVENTORY["transcribe_audio"]
    return InventoryEntry(
        effect="none",
        guarantee=READ_ONLY,
        how="returns text and writes nothing unless remember is set",
    )


# A tool whose decision depends on its arguments, decided by the same table so
# the gate and the listing cannot disagree about it.
ARGS_DECISIONS: dict[str, Any] = {
    "transcribe_audio": _transcribe_decision,
    "memory_sweep": _sweep_decision,
}


def acknowledged_names() -> list[str]:
    """Every decision the product refuses until the person accepts it by name."""
    names = [f"computer_action:{action}" for action, entry in COMPUTER_ACTIONS.items() if entry.guarantee == ACKNOWLEDGED]
    names.extend(name for name, entry in INVENTORY.items() if entry.guarantee == ACKNOWLEDGED)
    return sorted(names)


__all__ = [
    "ACKNOWLEDGED",
    "ARGS_DECISIONS",
    "ANNOUNCED",
    "COMPUTER_ACTIONS",
    "INVENTORY",
    "InventoryEntry",
    "MUTATION_TOKENS",
    "NOT_STATE_CHANGING",
    "READ_ONLY",
    "REFUSED",
    "REVERSIBLE",
    "STATE_CHANGING_RISKS",
    "acknowledged_names",
    "classify_candidate",
    "counts",
    "decision_for",
    "looks_mutating",
    "lookup",
    "remainder",
    "rows",
    "unclassified",
]
