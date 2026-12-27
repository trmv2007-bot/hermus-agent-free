"""The action inventory: every state-changing tool with a recorded decision.

The inventory is only trustworthy if it cannot silently miss a new tool, so
these tests fail when a registered tool looks like a mutation and nobody has
said whether undo covers it, whether it is announced before it happens, or
whether the product refuses it.
"""

from __future__ import annotations

import asyncio

from core.undo import MUTATING_TOOLS
from core.undo_inventory import (
    ACKNOWLEDGED,
    ANNOUNCED,
    INVENTORY,
    NOT_STATE_CHANGING,
    READ_ONLY,
    REFUSED,
    REVERSIBLE,
    looks_mutating,
    rows,
    unclassified,
)

SETTINGS_TOOLS = {"perms_set", "setting_set", "config_set"}


def _risk_of(name: str) -> str | None:
    from core.permissions import permission_manager

    return permission_manager.classify(name, {}).get("risk")


def _registered_tools() -> list[str]:
    from core.tool_registry import tool_registry

    tool_registry.load(force=True)
    return list(tool_registry.executors)


def test_every_state_changing_tool_the_gateway_can_execute_has_a_decision():
    missing = unclassified(_registered_tools(), _risk_of)
    assert missing == [], "these tools can change state and have no inventory row in core/undo_inventory.py: " + ", ".join(
        missing
    )


def test_a_new_mutating_tool_without_an_entry_fails_the_inventory():
    """The rot-stopper: adding a mutating tool must fail until it is classified."""
    from core.tool_registry import ToolRegistry

    registry = ToolRegistry()
    registry.register("notes_save", lambda **kwargs: {"success": True}, source="test")
    registry.register("archive_purge", lambda **kwargs: {"success": True}, source="test")
    registry.register("page_title", lambda **kwargs: {"title": "x"}, source="test")

    missing = unclassified(set(registry.executors), lambda name: "read")

    assert "notes_save" in missing
    assert "archive_purge" in missing
    assert "page_title" not in missing, "a read-only name must not be demanded of the inventory"


def test_a_new_tool_that_declares_a_write_risk_is_caught_even_with_a_quiet_name():
    from core.tool_registry import ToolRegistry

    registry = ToolRegistry()
    registry.register("sidecar_alpha", lambda **kwargs: {"success": True}, source="test")

    assert unclassified(set(registry.executors), lambda name: "write") == ["sidecar_alpha"]
    assert looks_mutating("sidecar_alpha", "write") is True


def test_every_reversible_row_is_actually_journaled_by_the_tool_path():
    """A row may only claim ``reversible`` if the gateway journals that tool."""
    claimed = {name for name, entry in INVENTORY.items() if entry.guarantee == REVERSIBLE}
    journaled = set(MUTATING_TOOLS) | SETTINGS_TOOLS
    assert claimed <= journaled, "these rows claim an inverse the tool path does not journal: " + ", ".join(
        sorted(claimed - journaled)
    )


def test_every_refused_row_is_refused_by_the_registry_gate(monkeypatch):
    """A refused row must be refused where the agent actually meets it.

    The registry reads the inventory before it journals anything, so a refused
    action never runs even when the permission table would allow it — the
    inventory is the one authority for "this has no inverse".
    """
    from core.config import config
    from core.tool_registry import tool_registry
    from core.undo_inventory import decision_for

    monkeypatch.setattr(config, "ask_policy", "allow", raising=False)
    tool_registry.load()
    refused = [name for name, entry in INVENTORY.items() if entry.guarantee == REFUSED]
    assert refused, "the inventory should record at least one refused action"
    # The one row that is refused only in its destructive form: a dry run writes
    # nothing, so the refusal is asserted against the call that would.
    refused_args = {"memory_sweep": {"dry_run": False}}
    for name in refused:
        args = refused_args.get(name, {})
        if decision_for(name, args).guarantee != REFUSED:
            continue
        calls: list[dict] = []

        def _stub(*_args, _calls=calls, **_kw):
            _calls.append(dict(_kw))
            return {"success": True}

        monkeypatch.setitem(tool_registry.executors, name, _stub)
        result = tool_registry.execute(name, args)
        error = str(result.get("error") or "")
        # Refused either by the permission table (the desktop) or by the inventory
        # gate (everything else); what matters is that nothing ran.
        assert error == "refused_by_inventory" or error.startswith("Permission DENIED"), (name, result)
        assert calls == [], f"{name} ran from the agent path despite being refused"


def test_a_preview_of_a_refused_lifecycle_pass_is_still_read_only():
    """A dry run changes nothing, so it is not the refused action."""
    from core.undo_inventory import READ_ONLY, decision_for

    assert decision_for("memory_sweep", {"dry_run": True}).guarantee == READ_ONLY
    assert decision_for("memory_sweep", {"dry_run": False}).guarantee == REFUSED


def test_announced_rows_say_what_the_person_is_told():
    for name, entry in INVENTORY.items():
        assert entry.effect, f"{name} has no effect recorded"
        assert entry.how, f"{name} has no explanation of what the person is told or how it is undone"
        if entry.guarantee == ANNOUNCED:
            assert "journal" not in entry.effect.lower() or "not journaled" in entry.how.lower()


def test_read_only_rows_are_not_also_inventoried_as_mutations():
    overlap = set(NOT_STATE_CHANGING) & set(INVENTORY)
    assert not overlap, f"these tools are listed twice: {sorted(overlap)}"


def test_the_inventory_holds_every_journaled_tool():
    missing = MUTATING_TOOLS - set(INVENTORY)
    assert not missing, f"journaled tools with no inventory row: {sorted(missing)}"


def test_the_api_serves_the_inventory_and_reports_it_complete():
    from gateway.routes_undo import undo_inventory

    payload = asyncio.run(undo_inventory())

    assert payload["success"] is True
    assert payload["complete"] is True, payload["unclassified"]
    assert payload["count"] == len(rows())
    guarantees = {entry["guarantee"] for entry in payload["entries"]}
    assert {REVERSIBLE, ACKNOWLEDGED, REFUSED, READ_ONLY} <= guarantees


def test_the_undo_listing_counts_partial_actions_as_undoable(tmp_path, monkeypatch):
    from core import undo as undo_mod
    from core.undo import PARTIAL, UndoJournal

    store = UndoJournal(tmp_path / "journal")
    monkeypatch.setattr(undo_mod, "_journal", store)
    entry = store.begin(
        tool="shell_execute",
        kind="shell",
        description="a batch that failed halfway",
        targets=[str(tmp_path)],
        steps=[{"op": "remove_file", "path": str(tmp_path / "x"), "verify": str(tmp_path / "x")}],
    )
    store.finalize(entry, ok=False, note="exit code 1", effect=True)
    assert store.get(entry.id).state == PARTIAL

    from gateway.routes_undo import undo_list

    listing = asyncio.run(undo_list())

    assert listing["undoable"] == 1
    assert listing["entries"][0]["state"] == PARTIAL


def test_the_listing_reports_an_unfinished_entry_for_recovery(tmp_path, monkeypatch):
    from core import undo as undo_mod
    from core.undo import UndoJournal

    store = UndoJournal(tmp_path / "journal")
    monkeypatch.setattr(undo_mod, "_journal", store)
    store.begin(
        tool="file_write",
        kind="file_write",
        description="a write that never returned",
        targets=[str(tmp_path / "crash.txt")],
        steps=[{"op": "remove_file", "path": str(tmp_path / "crash.txt"), "verify": str(tmp_path / "crash.txt")}],
    )

    from gateway.routes_undo import undo_list

    listing = asyncio.run(undo_list())

    assert listing["unfinished"] == 1
    assert listing["undoable"] == 0


# ---------------------------------------------------------------------------
# The fourth decision: refused until the person accepts it by name
# ---------------------------------------------------------------------------

EXPECTED_ACKNOWLEDGED = {
    "computer_action:click",
    "computer_action:click_target",
    "computer_action:close_application",
    "computer_action:double_click",
    "computer_action:hotkey",
    "computer_action:press_key",
    "computer_action:right_click",
    "computer_action:scroll",
    "computer_action:type",
    # Actions that are not input but have no inverse this process can take back:
    # work handed to other agents, a reflection that rewrites the product, a
    # capture that ends, and a memory a transcription writes.
    "delegate_tasks",
    "fleet_distribute_task",
    "harness_swarm_spawn",
    "pentest_distribute_task",
    "run_self_improvement_reflection",
    "screen_record_stop",
    "subagent_spawn",
    "swe_develop",
    "transcribe_audio",
    # Writes executable product code, or runs it in-process: neither has an
    # inverse an entry can hold.
    "skill_harvest",
    "skill_use",
    # Input on a phone, which is the desktop's class: it happens on a surface this
    # path cannot replay backwards, so it needs a name for each tap.
    "android_tap",
    "android_type",
    # Starting a process with administrator rights through UAC has no inverse
    # this path can hold, so the person accepts that exact call by name; Windows'
    # own UAC prompt is still the final gate.
    "run_elevated",
}


def test_the_acknowledged_rows_are_exactly_the_named_acceptance_class():
    """Adding or removing one of these must be a deliberate edit to this test.

    An acknowledgement is only for actions with no inverse at all: input that
    lands in someone else's window, work another agent runs on its own, a change
    the product makes to itself, or a capture that has already ended.
    """
    from core.undo_inventory import acknowledged_names

    assert set(acknowledged_names()) == EXPECTED_ACKNOWLEDGED


def test_every_desktop_action_the_controller_can_perform_has_a_decision():
    """A new desktop action with no row is refused, and this fails first."""
    from core.computer.controller import KNOWN_ACTIONS
    from core.undo_inventory import COMPUTER_ACTIONS

    mapped = {"type_text": "type"}
    for action in sorted(KNOWN_ACTIONS):
        name = mapped.get(action, action)
        assert name in COMPUTER_ACTIONS, f"desktop action {action} has no inventory row"


def test_an_acknowledged_row_never_claims_an_inverse():
    from core.undo_inventory import ACKNOWLEDGED, COMPUTER_ACTIONS, INVENTORY, REVERSIBLE

    rows = {name: entry for name, entry in INVENTORY.items()}
    rows.update({f"computer_action:{action}": entry for action, entry in COMPUTER_ACTIONS.items()})
    for name, entry in rows.items():
        if entry.guarantee == ACKNOWLEDGED:
            assert entry.guarantee != REVERSIBLE
            assert entry.how


def test_nothing_is_left_merely_announced():
    """Gate 4's target, as a test: every state-changing action is mechanised.

    An "announced" row was a sentence where the product needed a mechanism. The
    class is now empty — every row is reversible with a test, refused by name, or
    accepted by the person for that exact call — and this test is what keeps a new
    tool from quietly re-opening it.
    """
    from core.undo_inventory import ANNOUNCED, INVENTORY, counts, remainder

    announced = [name for name, entry in INVENTORY.items() if entry.guarantee == ANNOUNCED]
    assert announced == [], f"these rows are still only announced: {announced}"
    assert remainder() == [], "the remainder must be empty once nothing is announced"
    assert counts().get("announced", 0) == 0


def test_the_remainder_is_counted_and_every_row_in_it_has_a_reason():
    from core.undo_inventory import counts, remainder

    tally = counts()
    gap = remainder()
    assert tally["announced"] == len(gap) == 0, "nothing is only announced any more"
    for row in gap:
        assert row["how"], f"{row['name']} is announced with no explanation"
        assert row["effect"], f"{row['name']} is announced with no effect"


def test_the_api_reports_the_classification_and_the_gap():
    from gateway.routes_undo import undo_inventory

    payload = asyncio.run(undo_inventory())
    counts = payload["counts"]
    assert (
        counts["reversible"] + counts["acknowledged"] + counts["refused"] + counts["announced"] + counts["read-only"]
        == (payload["count"])
    )
    # The gap is a number the product reports about itself. It is zero now, and
    # the API must say so rather than showing a list that does not match it.
    assert len(payload["remainder"]) == counts["announced"]
    assert counts["announced"] == 0, "an announced row would be a sentence where a mechanism belongs"
