"""Checkpoints and the product's own updates: two inverses, two refusals.

A checkpoint is the one mutation whose inverse is the product's own snapshot
system: a new checkpoint is taken back by deleting it, and a restore is taken
back by the checkpoint taken *before* it ran. The two actions that replace the
installation or the environment have no inverse an entry can hold, so they are
refused by the inventory instead of being announced.
"""

from __future__ import annotations

import pytest

from core import undo as undo_mod
from core.undo import UndoJournal, begin_tool, finish_tool


@pytest.fixture
def journal(tmp_path, monkeypatch):
    store = UndoJournal(tmp_path / "journal")
    monkeypatch.setattr(undo_mod, "_journal", store)
    return store


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """The real rollback manager, pointed at a tree and a store of this test's own."""
    from core.rollback import rollback_manager

    root = tmp_path / "tree"
    root.mkdir()
    (root / "keep.txt").write_text("the file the tree already had\n", encoding="utf-8")
    monkeypatch.setattr(rollback_manager, "workspace_dir", root)
    monkeypatch.setattr(rollback_manager, "storage_dir", tmp_path / "checkpoints")
    return rollback_manager


def test_a_new_checkpoint_is_deleted_and_the_older_ones_are_kept(journal, workspace):
    older = workspace.checkpoint(label="before the risky change")

    entry = begin_tool(journal, "rollback_checkpoint", {"label": "before the other change"})
    created = workspace.checkpoint(label="before the other change")
    finish_tool(journal, entry, {"success": True, "checkpoint": created.to_dict()})

    assert entry.reversible is True
    ids = [cp.id for cp in workspace.list_checkpoints()]
    assert older.id in ids and created.id in ids
    assert entry.steps == [{"op": "delete_checkpoint", "checkpoint_id": created.id}]

    result = journal.undo(entry.id)

    assert result["success"] is True, result
    remaining = [cp.id for cp in workspace.list_checkpoints()]
    assert remaining == [older.id], "the undo removed its own checkpoint and nothing else"
    assert (workspace.storage_dir / older.id).is_dir()


def test_a_restore_is_undone_by_the_checkpoint_taken_before_it(journal, workspace):
    keep = workspace.workspace_dir / "keep.txt"
    keep.write_text("the version the person had\n", encoding="utf-8")
    old = workspace.checkpoint(label="long ago")
    keep.write_text("work the person did after that checkpoint\n", encoding="utf-8")

    entry = begin_tool(journal, "rollback_restore", {"checkpoint_id": old.id})
    pre = entry.meta.get("pre_checkpoint")
    assert pre, "a restore must take a checkpoint of the tree before it runs"
    restored = workspace.restore(old.id)
    finish_tool(journal, entry, restored)

    # The restore really put the old snapshot back over the newer work.
    assert keep.read_text(encoding="utf-8") == "the version the person had\n"

    result = journal.undo(entry.id)

    assert result["success"] is True, result
    assert keep.read_text(encoding="utf-8") == "work the person did after that checkpoint\n"
    assert workspace.get_checkpoint(pre) is None, "the pre-restore checkpoint existed only for this undo"


@pytest.mark.parametrize("tool", ["do_update", "install_package"])
def test_an_install_is_refused_before_it_runs(tool, monkeypatch):
    from core.config import config
    from core.tool_registry import tool_registry
    from core.undo_inventory import INVENTORY, REFUSED

    assert INVENTORY[tool].guarantee == REFUSED
    monkeypatch.setattr(config, "ask_policy", "allow", raising=False)
    tool_registry.load()
    calls: list[dict] = []
    monkeypatch.setitem(tool_registry.executors, tool, lambda **kw: calls.append(kw) or {"success": True})

    result = tool_registry.execute(tool, {})

    assert result["error"] == "refused_by_inventory", result
    assert "cannot be undone" in result["reason"]
    assert calls == []


def test_a_checkpoint_that_crashes_before_the_seal_is_deleted_by_recovery(journal, workspace):
    """The listing taken before the call is enough to name, and remove, what appeared."""
    older = workspace.checkpoint(label="already there")

    entry = begin_tool(journal, "rollback_checkpoint", {"label": "the crashed one"})
    crashed = workspace.checkpoint(label="the crashed one")
    # The process died here: nothing sealed the entry, so it is still pending —
    # and its owner is a process that no longer exists, which is what recovery
    # checks before it takes anything back.
    entry.meta["owner"] = {"pid": 0, "token": "dead-token", "host": ""}
    journal._write(entry)

    assert entry.state == "pending"
    assert entry.steps == []

    result = journal.recover()

    assert result["recovered"][0]["success"] is True, result["recovered"][0]
    remaining = [cp.id for cp in workspace.list_checkpoints()]
    assert remaining == [older.id], "recovery removed the checkpoint the crash left behind"
    assert crashed.id not in remaining
