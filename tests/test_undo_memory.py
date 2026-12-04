"""Memory and the semantic index: a row you can take back, or a refusal with a name.

Gate 4 for the memory group. Two kinds of inverse are tested here, because the
two stores are shaped differently:

* a **memory row** is either created or bumped by a write. Which one happened is
  only visible in the state before the call, so the journal holds that state and
  the undo forgets the new row or puts the old fields back;
* the **semantic index** mints a chunk id per text, so the journal holds the set
  of ids under that source and the undo removes exactly the ones that appeared.

Every undo refuses when the row it would touch has changed since the call, and a
lookup that fails is a refusal rather than a guess. The bulk tools — a lifecycle
sweep, an index wipe, and two learning-store writes with no unlearn path — are
refused by the permission gate instead of being announced.
"""

from __future__ import annotations

import hashlib

import pytest

from core import undo as undo_mod
from core.undo import UndoJournal, begin_tool, finish_tool


def _run(journal, tool, args, fn):
    """Journal the call, run it, seal it — the same three steps the registry takes."""
    entry = begin_tool(journal, tool, args)
    result = fn()
    finish_tool(journal, entry, result)
    return entry, result


def _sha(value) -> str:
    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()


@pytest.fixture
def journal(tmp_path, monkeypatch):
    store = UndoJournal(tmp_path / "journal")
    monkeypatch.setattr(undo_mod, "_journal", store)
    return store


@pytest.fixture
def memory(tmp_path, monkeypatch):
    """A fresh facade over a database of its own, wired into the lazy imports."""
    import core.memory as memory_mod
    from core.memory.store import MemoryFacade
    from core.memory2 import Memory2

    facade = MemoryFacade(store=Memory2(db_path=str(tmp_path / "memory.db"), index=False))
    monkeypatch.setattr(memory_mod, "memory", facade)
    yield facade
    facade.close()


@pytest.fixture
def index(tmp_path, monkeypatch):
    """The real embedding store, pointed at a database of its own and kept offline."""
    from core.embeddings import EmbeddingStore

    store = EmbeddingStore(db_path=str(tmp_path / "embeddings.db"))
    store._backend = "hash"
    import core.embeddings as embeddings_mod

    monkeypatch.setattr(embeddings_mod, "embedding_store", store)
    return store


# ---------------------------------------------------------------------------
# Curated memory: one row, addressed by its unique key
# ---------------------------------------------------------------------------


def test_a_curated_memory_the_call_wrote_is_forgotten(journal, memory):
    entry, _ = _run(
        journal,
        "memory_add",
        {"key": "editor", "value": "neovim"},
        lambda: memory.curate_memory("editor", "neovim", importance=7),
    )

    assert entry.reversible is True
    assert memory.row_state("curated", key="editor")["value"] == "neovim"
    assert [step["op"] for step in entry.steps] == ["forget_memory"]

    result = journal.undo(entry.id)

    assert result["success"] is True, result
    assert memory.row_state("curated", key="editor") is None


def test_a_curated_memory_the_call_replaced_is_put_back(journal, memory):
    memory.curate_memory("editor", "the old editor", importance=2)
    prior = memory.row_state("curated", key="editor")

    entry, _ = _run(
        journal,
        "memory_add",
        {"key": "editor", "value": "neovim"},
        lambda: memory.curate_memory("editor", "neovim", importance=9),
    )

    assert [step["op"] for step in entry.steps] == ["restore_memory"]
    assert entry.steps[0]["row"]["value"] == "the old editor"

    assert journal.undo(entry.id)["success"] is True
    restored = memory.row_state("curated", key="editor")
    assert restored["value"] == "the old editor"
    assert int(restored["importance"]) == int(prior["importance"])


def test_a_curated_memory_edited_after_the_call_is_left_alone(journal, memory):
    entry, _ = _run(
        journal,
        "memory_add",
        {"key": "editor", "value": "neovim"},
        lambda: memory.curate_memory("editor", "neovim"),
    )
    memory.curate_memory("editor", "someone typed this later")

    result = journal.undo(entry.id)

    assert result["success"] is False
    assert "changed since the action" in str(result.get("error") or result.get("steps"))
    assert memory.row_state("curated", key="editor")["value"] == "someone typed this later"


# ---------------------------------------------------------------------------
# Typed memory: a new row, or a row the call merged into
# ---------------------------------------------------------------------------


def test_a_typed_memory_is_forgotten_and_leaves_no_tombstone(journal, memory):
    entry, _ = _run(
        journal,
        "memory2_remember",
        {"kind": "semantic", "content": "the studio is on the second floor", "project": "default"},
        lambda: memory.remember("semantic", "the studio is on the second floor", project="default"),
    )

    assert entry.reversible is True
    new_id = memory.row_state("typed", kind="semantic", content="the studio is on the second floor")["id"]
    assert [step["op"] for step in entry.steps] == ["forget_memory"]

    assert journal.undo(entry.id)["success"] is True
    assert memory.row_by_id("typed", int(new_id)) is None


def test_a_typed_memory_the_call_merged_into_gets_its_fields_back(journal, memory):
    first = memory.remember("semantic", "the studio is on the second floor", project="default", importance=2)
    memory_id = int(first["id"])
    before = memory.row_by_id("typed", memory_id)

    entry, _ = _run(
        journal,
        "memory2_remember",
        {"kind": "semantic", "content": "the studio is on the second floor", "project": "default"},
        lambda: memory.remember("semantic", "the studio is on the second floor", project="default", importance=9),
    )

    assert entry.reversible is True
    assert [step["op"] for step in entry.steps] == ["restore_memory"], "a merge is not a new row"
    merged = memory.row_by_id("typed", memory_id)
    assert float(merged["importance"]) == 9.0

    assert journal.undo(entry.id)["success"] is True
    restored = memory.row_by_id("typed", memory_id)
    assert float(restored["importance"]) == float(before["importance"])
    assert restored["metadata"] == before["metadata"]


# ---------------------------------------------------------------------------
# The semantic index: the ids a call added, and only those
# ---------------------------------------------------------------------------


def test_the_index_row_the_call_added_is_removed(journal, index):
    entry, _ = _run(
        journal,
        "embeddings_add",
        {"text": "the kettle is in the top cupboard", "source": "manual"},
        lambda: index.add_text("the kettle is in the top cupboard", source="manual"),
    )

    assert entry.reversible is True
    assert len(index.chunk_ids("manual")) == 1
    assert [step["op"] for step in entry.steps] == ["forget_embedding"]

    assert journal.undo(entry.id)["success"] is True
    assert index.chunk_ids("manual") == []


def test_ingesting_a_file_removes_only_the_chunks_it_added(journal, index, tmp_path):
    existing = index.add_text("a line that was already indexed", source="notes.md:first.txt")
    kept = existing["chunk_id"]
    path = tmp_path / "notes.md"
    path.write_text("# Notes\n\nThe kettle is in the top cupboard.\n", encoding="utf-8")

    entry, _ = _run(
        journal,
        "embeddings_ingest",
        {"path": str(path), "source": "notes.md"},
        lambda: index.ingest_path(str(path), source="notes.md"),
    )

    after = set(index.chunk_ids("notes.md"))
    assert kept in after and len(after) > 1, "the ingest really added rows"
    assert entry.reversible is True

    assert journal.undo(entry.id)["success"] is True
    assert set(index.chunk_ids("notes.md")) == {kept}, "only the ids this call added were removed"


def test_a_chunk_that_already_existed_is_not_claimed_as_reversible(journal, index):
    first = index.add_text("a sentence that will be replaced", source="manual")

    entry, _ = _run(
        journal,
        "embeddings_add",
        {"text": "a sentence that will be replaced", "source": "manual"},
        lambda: index.add_text("a sentence that will be replaced", source="manual"),
    )

    assert entry.reversible is False, "a replaced row has no inverse this entry can perform"
    assert "already existed" in entry.reason
    assert index.chunk_digest(first["chunk_id"]) is not None, "the row is still there, as reported"


def test_an_index_row_edited_since_the_call_is_reported_not_deleted(journal, index):
    entry, _ = _run(
        journal,
        "embeddings_add",
        {"text": "the kettle is in the top cupboard", "source": "manual"},
        lambda: index.add_text("the kettle is in the top cupboard", source="manual"),
    )
    chunk_id = entry.steps[0]["chunk_id"]
    index.forget_chunk(chunk_id)
    index.add_text("a different sentence entirely", source="manual", chunk_id=chunk_id)

    result = journal.undo(entry.id)

    assert result["success"] is False
    assert "changed since the action" in str(result.get("error") or result.get("steps"))
    assert index.chunk_ids("manual") == [chunk_id], "the newer text was not deleted"


# ---------------------------------------------------------------------------
# The bulk tools: refused before they change anything
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("memory_sweep", {"dry_run": False}),
        ("embeddings_clear", {}),
        ("continuous_learning_add_finding", {"finding": "x"}),
        ("continuous_learning_mark_false_positive", {"finding_id": "f-1"}),
    ],
)
def test_a_bulk_memory_tool_is_refused_before_it_runs(tool, args, monkeypatch):
    from core.config import config
    from core.tool_registry import tool_registry
    from core.undo_inventory import INVENTORY, REFUSED

    assert INVENTORY[tool].guarantee == REFUSED
    monkeypatch.setattr(config, "ask_policy", "allow", raising=False)
    tool_registry.load()
    calls: list[dict] = []
    monkeypatch.setitem(tool_registry.executors, tool, lambda **kw: calls.append(kw) or {"success": True})

    result = tool_registry.execute(tool, dict(args))

    assert result["error"] == "refused_by_inventory", result
    assert "cannot be undone" in result["reason"]
    assert calls == [], "a refused action must not have run"


def test_a_lifecycle_preview_is_allowed_because_it_changes_nothing(monkeypatch):
    from core.config import config
    from core.tool_registry import tool_registry

    monkeypatch.setattr(config, "ask_policy", "allow", raising=False)
    tool_registry.load()
    monkeypatch.setitem(tool_registry.executors, "memory_sweep", lambda **kw: {"checked": 3, "dry_run": True})

    result = tool_registry.execute("memory_sweep", {"dry_run": True})

    assert result == {"checked": 3, "dry_run": True}, "the preview is read-only and stays available"


def test_skill_harvest_is_refused_until_the_person_accepts_that_exact_call(monkeypatch, tmp_path):
    from core import acknowledgement as ack_mod
    from core.tool_registry import tool_registry

    store = ack_mod.AcknowledgementStore(tmp_path / "acks.json")
    monkeypatch.setattr(ack_mod, "_store", store)
    tool_registry.load()
    calls: list[dict] = []
    monkeypatch.setitem(tool_registry.executors, "skill_harvest", lambda **kw: calls.append(kw) or {"created": True})

    refused = tool_registry.execute("skill_harvest", {"goal": "trim a branch"})

    assert refused["error"] == "acknowledgement_required"
    assert calls == []
    pending = refused["acknowledgement"]
    store.accept(pending["id"], pending["phrase"])

    ran = tool_registry.execute("skill_harvest", {"goal": "trim a branch"})

    assert ran == {"created": True}
    assert calls == [{"goal": "trim a branch"}]
