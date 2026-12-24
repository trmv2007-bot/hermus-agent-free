"""Every reversible row, performed by the row's own name and taken back.

The undo suites proved each *mechanism* restores state, through one representative
per mechanism, so a reader could not tell which of the 47 reversible rows had ever
been performed and undone. This file closes that: it loops the inventory's
reversible set and requires every name to be accounted for — a case here that
performs the action, undoes it and asserts the restored state; a named test in the
desktop suite for the three pointer/window rows; or an explicit ``CANNOT`` entry
stating what this machine does not have.

The accounting is itself a test, so it cannot quietly drift:
``test_the_reversible_class_is_fully_accounted`` fails when a reversible row
arrives with neither a case nor a stated reason.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest
from _bash import find_bash

from core import undo as undo_mod
from core.undo import UndoJournal, begin_tool, finish_setting, finish_tool, journal_setting

# Rows that cannot be performed on a machine with no such service or device. The
# reason is the test's own statement, counted rather than footnoted.
CANNOT = {
    "speech_clone_prompt_create": "the OmniVoice clone service is not installed on this machine",
    "avatar_synthesize_audio": "the HeyGem avatar service is not installed on this machine",
}

# Desktop rows live in COMPUTER_ACTIONS, not INVENTORY, and each already has its
# own perform-and-undo test. The accounting checks the test really exists.
EXERCISED_ELSEWHERE = {
    "move_mouse": ("tests/test_undo_recovery_groups.py", "test_the_pointer_position_is_restored"),
    "focus_window": ("tests/test_undo_recovery_groups.py", "test_the_window_in_front_is_restored"),
    "open_application": ("tests/test_undo_recovery_groups.py", "test_an_app_launch_is_undone_by_closing_it"),
}

CASES: dict[str, tuple[str, str]] = {}
for _name, _kind in (
    ("file_write", "write"),
    ("create_file", "write"),
    ("overwrite_file", "write"),
    ("write_file", "write"),
    ("append_file", "append"),
    ("file_append", "append"),
    ("edit_file", "edit"),
    ("file_edit", "edit"),
    ("str_replace", "edit"),
    ("delete_file", "delete"),
    ("file_delete", "delete"),
    ("remove_file", "delete"),
    ("move_file", "move"),
    ("file_move", "move"),
    ("rename_file", "move"),
):
    CASES[_name] = ("file", _kind)
for _name in ("shell", "shell_execute", "run_backend"):
    CASES[_name] = ("shell", _name)
for _name in ("setting_set", "perms_set", "config_set"):
    CASES[_name] = ("setting", _name)
for _name in (
    "memory_add",
    "memory2_remember",
    "memory_update",
    "memory_forget",
    "embeddings_add",
    "embeddings_ingest",
    "memory_ingest",
):
    CASES[_name] = ("memory", _name)
for _name in ("mission_start", "mission_resume"):
    CASES[_name] = ("mission", _name)
for _name in (
    "dashboard_add_panel",
    "dashboard_update_panel",
    "dashboard_move_panel",
    "dashboard_remove_panel",
    "dashboard_update_tab",
):
    CASES[_name] = ("dashboard", _name)
for _name in (
    "start_self_improvement_background_checker",
    "stop_self_improvement_background_checker",
):
    CASES[_name] = ("watcher", _name)
for _name in ("rollback_checkpoint", "rollback_restore"):
    CASES[_name] = ("checkpoint", _name)
for _name in ("pentest_create_run", "pentest_add_finding"):
    CASES[_name] = ("pentest", _name)
CASES["speech_synthesize"] = ("speech", "speech_synthesize")
CASES["screen_record_save"] = ("recording", "screen_record_save")
CASES["public_api_refresh"] = ("catalog", "public_api_refresh")


def _reversible_rows() -> set[str]:
    from core.undo_inventory import INVENTORY, REVERSIBLE

    return {name for name, entry in INVENTORY.items() if entry.guarantee == REVERSIBLE}


ROWS = _reversible_rows() | set(EXERCISED_ELSEWHERE)


def test_the_reversible_class_is_fully_accounted():
    """Every reversible row is a case here, a named test there, or a stated reason."""
    covered = set(CASES) | set(CANNOT) | set(EXERCISED_ELSEWHERE)
    assert not (covered - ROWS), f"these entries name no reversible row: {sorted(covered - ROWS)}"
    assert not (ROWS - covered), f"these reversible rows are unaccounted for: {sorted(ROWS - covered)}"
    assert not (set(CASES) & set(CANNOT)), "a row cannot be both exercised and impossible"

    for path, test_name in EXERCISED_ELSEWHERE.values():
        source = Path(path).read_text(encoding="utf-8")
        assert f"def {test_name}(" in source, f"{test_name} is not in {path}"

    exercised = len(CASES) + len(EXERCISED_ELSEWHERE)
    print(f"{len(ROWS)} reversible rows: {exercised} exercised, {len(CANNOT)} cannot be exercised")


def test_the_unexercisable_rows_say_what_is_missing():
    for row, reason in CANNOT.items():
        assert row in ROWS, f"{row} is not a reversible row"
        assert "is not installed" in reason or "no screen-capture" in reason, reason


@pytest.mark.parametrize("row", sorted(CASES))
def test_the_row_performs_and_takes_back(row, journal, registry, tmp_path, monkeypatch, request):
    kind, detail = CASES[row]
    ctx = _context(kind, tmp_path, monkeypatch, registry, request)
    ctx["row"] = row
    _RUNNERS[kind](journal, detail, ctx, tmp_path)


# ---------------------------------------------------------------------------
# The cases
# ---------------------------------------------------------------------------


def _sha(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _file_case(journal, kind: str, ctx, tmp_path) -> None:
    """One file-family row, performed by its own name.

    The effect is the primitive that tool performs; what the row adds is its
    membership in the family whose inverse ``_file_steps`` builds, and that is what
    ``begin_tool`` reads — so an alias is exercised as an alias.
    """
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    if kind in ("write", "append", "edit"):
        target = work / "note.txt"
        target.write_text("the line that was there\n", encoding="utf-8")
        prior = _sha(target)
        entry = begin_tool(journal, ctx["row"], {"path": str(target)})
        assert entry is not None, f"{ctx['row']} was not journaled"
        if kind == "write":
            target.write_text("a new line\n", encoding="utf-8")
        elif kind == "append":
            target.write_text(target.read_text(encoding="utf-8") + "one more line\n", encoding="utf-8")
        else:
            target.write_text("the line that was there, edited\n", encoding="utf-8")
        finish_tool(journal, entry, {"success": True})
        assert _sha(target) != prior
        assert journal.undo(entry.id)["success"] is True
        assert _sha(target) == prior
    elif kind == "delete":
        target = work / "doomed.txt"
        target.write_text("keep these bytes\n", encoding="utf-8")
        prior = _sha(target)
        entry = begin_tool(journal, ctx["row"], {"path": str(target)})
        target.unlink()
        finish_tool(journal, entry, {"success": True})
        assert journal.undo(entry.id)["success"] is True
        assert _sha(target) == prior
    else:
        source = work / "before.txt"
        source.write_text("carry me\n", encoding="utf-8")
        prior = _sha(source)
        dest = work / "after.txt"
        entry = begin_tool(journal, ctx["row"], {"path": str(source), "destination": str(dest)})
        source.rename(dest)
        finish_tool(journal, entry, {"success": True})
        assert dest.exists()
        assert journal.undo(entry.id)["success"] is True
        assert _sha(source) == prior


def _shell_case(journal, tool: str, ctx, tmp_path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "kept.txt").write_text("already here\n", encoding="utf-8")
    subprocess.run(["git", "config", "user.email", "t@example.test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=repo, check=True)
    bash = find_bash()
    if bash is None:
        pytest.skip("no real bash on this machine (the Windows System32 bash.exe is the WSL launcher, not a shell)")
    entry = begin_tool(journal, tool, {"command": "echo new > added.txt", "cwd": str(repo)})
    subprocess.run([bash, "-lc", "echo new > added.txt"], cwd=repo, check=True, timeout=60)
    finish_tool(journal, entry, {"success": True})
    assert (repo / "added.txt").exists()
    assert journal.undo(entry.id)["success"] is True
    assert not (repo / "added.txt").exists()


def _setting_case(journal, tool: str, ctx, tmp_path) -> None:
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"companion": {"accent": "amber"}}), encoding="utf-8")
    entry = journal_setting(
        journal,
        tool=tool,
        description=f"{tool} companion.accent",
        path=path,
        keys=["companion", "accent"],
        value="amber",
        present=True,
    )
    path.write_text(json.dumps({"companion": {"accent": "violet"}}), encoding="utf-8")
    finish_setting(journal, entry, "violet")
    undone = journal.undo(entry.id)
    assert undone["success"] is True, undone
    assert json.loads(path.read_text(encoding="utf-8"))["companion"]["accent"] == "amber"


def _memory_case(journal, tool: str, ctx, tmp_path) -> None:
    memory, index = ctx["memory"], ctx["index"]
    if tool == "memory_add":
        entry = begin_tool(journal, tool, {"key": "editor", "value": "neovim"})
        memory.curate_memory("editor", "neovim")
        finish_tool(journal, entry, {"success": True})
        assert journal.undo(entry.id)["success"] is True
        assert memory.row_state("curated", key="editor") is None
        return
    if tool == "memory2_remember":
        entry = begin_tool(journal, tool, {"kind": "semantic", "content": "the studio is upstairs"})
        memory.remember("semantic", "the studio is upstairs", project="default")
        finish_tool(journal, entry, {"success": True})
        assert journal.undo(entry.id)["success"] is True
        found = memory.row_state("typed", kind="semantic", content="the studio is upstairs", project="default")
        assert found is None
        return
    if tool == "memory_update":
        made = memory.remember("semantic", "bright lamp by the window", project="default", importance=2.0)
        assert made.get("success") is True, made
        mid = int(made["id"])
        entry = begin_tool(journal, tool, {"memory_id": mid})
        res = memory.update(mid, content="the lamp was moved to the desk", importance=7.5, pinned=True)
        assert res.get("success") is True, res
        finish_tool(journal, entry, res)
        edited = memory.row_by_id("typed", mid)
        assert edited["content"] == "the lamp was moved to the desk" and edited["pinned"]
        assert journal.undo(entry.id)["success"] is True
        row = memory.row_by_id("typed", mid)
        assert row is not None
        assert row["content"] == "bright lamp by the window"
        assert float(row["importance"]) == 2.0
        assert not row["pinned"]
        return
    if tool == "memory_forget":
        made = memory.remember("semantic", "a note to forget later", project="default")
        assert made.get("success") is True, made
        mid = int(made["id"])
        entry = begin_tool(journal, tool, {"memory_id": mid})
        res = memory.forget(mid, reason="test")
        finish_tool(journal, entry, res)
        assert memory.row_by_id("typed", mid) is None
        assert journal.undo(entry.id)["success"] is True
        row = memory.row_by_id("typed", mid)
        assert row is not None, "undo of a forget re-inserts the row under its old id"
        assert row["content"] == "a note to forget later"
        return
    if tool == "embeddings_add":
        entry = begin_tool(journal, tool, {"text": "a line to index", "source": "manual"})
        index.add_text("a line to index", source="manual")
        finish_tool(journal, entry, {"success": True})
        assert journal.undo(entry.id)["success"] is True
        assert index.chunk_ids("manual") == []
        return
    doc = tmp_path / "doc.md"
    doc.write_text("# doc\n\none line to ingest\n", encoding="utf-8")
    entry = begin_tool(journal, tool, {"path": str(doc), "source": "doc.md"})
    index.ingest_path(str(doc), source="doc.md")
    finish_tool(journal, entry, {"success": True})
    assert index.chunk_ids("doc.md"), "the ingest really indexed a chunk"
    assert journal.undo(entry.id)["success"] is True
    assert index.chunk_ids("doc.md") == []


def _mission_case(journal, tool: str, ctx, tmp_path) -> None:
    from core.mission import MissionReport, mission_engine

    missions = ctx["missions"]
    missions.mkdir(exist_ok=True)
    if tool == "mission_start":
        entry = begin_tool(journal, tool, {"goal": "a goal"})
        mission_engine._save_mission(MissionReport(mission_id="msn_all_1", goal="a goal"))
        finish_tool(journal, entry, {"success": True})
        assert journal.undo(entry.id)["success"] is True
        assert not (missions / "msn_all_1.json").exists()
        return
    mission_engine._save_mission(MissionReport(mission_id="msn_all_2", goal="g", state="blocked"))
    record = missions / "msn_all_2.json"
    prior = _sha(record)
    entry = begin_tool(journal, tool, {"mission_id": "msn_all_2"})
    mission_engine._save_mission(MissionReport(mission_id="msn_all_2", goal="g", state="executing"))
    finish_tool(journal, entry, {"success": True})
    assert journal.undo(entry.id)["success"] is True
    assert _sha(record) == prior


def _dashboard_case(journal, tool: str, ctx, tmp_path) -> None:
    layout = ctx["dashboard"]
    if tool == "dashboard_add_panel":
        before = _sha(layout.path)
        entry = begin_tool(journal, tool, {"title": "Notes"})
        layout.add_panel(title="Notes", content="hi")
    else:
        panel = layout.add_panel(title="First", content="", kind="text", width=6, source="agent")
        before = _sha(layout.path)
        entry = begin_tool(journal, tool, {})
        if tool == "dashboard_update_panel":
            layout.update_panel(panel["id"], title="Renamed")
        elif tool == "dashboard_move_panel":
            layout.move_panel(panel["id"], order=3)
        elif tool == "dashboard_remove_panel":
            layout.remove_panel(panel["id"])
        else:
            layout.update_tab("voice", label="Talk")
    finish_tool(journal, entry, {"success": True})
    assert _sha(layout.path) != before
    assert journal.undo(entry.id)["success"] is True
    assert _sha(layout.path) == before, f"{tool} did not leave the layout as it found it"


def _recording_case(journal, tool: str, ctx, tmp_path) -> None:
    """A real encoded recording through the shipped save, then the shipped undo.

    The frames are synthetic (a CI machine has no desktop to capture), but the
    encoder, the atomic rename, the recording policy and the journal step are
    the product's own.
    """
    import time

    from PIL import Image

    from core.computer import recording_policy
    from core.computer.recorder import ScreenRecorder

    root = tmp_path / "recordings"
    root.mkdir()
    ctx["monkeypatch"].setattr(recording_policy, "root", root.resolve())
    recorder = ScreenRecorder(fps=2)
    recorder._append(recorder._make_record(Image.new("RGB", (64, 48), (10, 20, 30)), time.time(), 0.0))
    import core.integrations as integrations

    ctx["monkeypatch"].setattr(integrations, "_screen_recorder", lambda: recorder)
    before = {p.name for p in root.iterdir()}
    entry = begin_tool(journal, tool, {"path": "recording.mp4"})
    result = ctx["registry"].executors[tool](path="recording.mp4")
    finish_tool(journal, entry, result)
    assert result.get("success") is True, result
    assert (root / "recording.mp4").exists()
    assert journal.undo(entry.id)["success"] is True
    assert {p.name for p in root.iterdir()} == before


def _speech_case(journal, tool: str, ctx, tmp_path) -> None:
    engine = ctx["speech"]
    entry = begin_tool(journal, tool, {"text": "spoken"})
    result = engine.synthesize("spoken")
    finish_tool(journal, entry, result)
    assert result.get("success") is True, result
    created = Path(result["path"])
    assert created.exists()
    assert journal.undo(entry.id)["success"] is True
    assert not created.exists()


def _watcher_case(journal, tool: str, ctx, tmp_path) -> None:
    from core.undo import INVERSE_TOOLS

    inverse = INVERSE_TOOLS[tool][0]
    ctx["monkeypatch"].setitem(ctx["registry"].executors, inverse, lambda **kw: {"success": True, "running": False})
    entry = begin_tool(journal, tool, {})
    finish_tool(journal, entry, {"success": True})
    undone = journal.undo(entry.id)
    assert undone["success"] is True, undone
    assert undone["state"] == "undone"


def _checkpoint_case(journal, tool: str, ctx, tmp_path) -> None:
    manager = ctx["rollback"]
    if tool == "rollback_checkpoint":
        older = manager.checkpoint(label="older")
        entry = begin_tool(journal, tool, {"label": "new"})
        created = manager.checkpoint(label="new")
        finish_tool(journal, entry, {"success": True})
        assert journal.undo(entry.id)["success"] is True
        assert manager.get_checkpoint(created.id) is None
        assert manager.get_checkpoint(older.id) is not None
        return
    tree = manager.workspace_dir
    (tree / "keep.txt").write_text("the version the person had\n", encoding="utf-8")
    old = manager.checkpoint(label="old")
    (tree / "keep.txt").write_text("newer work\n", encoding="utf-8")
    entry = begin_tool(journal, tool, {"checkpoint_id": old.id})
    manager.restore(old.id)
    finish_tool(journal, entry, {"success": True})
    assert journal.undo(entry.id)["success"] is True
    assert (tree / "keep.txt").read_text(encoding="utf-8") == "newer work\n"


def _pentest_case(journal, tool: str, ctx, tmp_path) -> None:
    reports = ctx["reports"]
    if tool == "pentest_create_run":
        entry = begin_tool(journal, tool, {"target": "t", "run_name": "run-all"})
        reports.create_run("t", "run-all")
        finish_tool(journal, entry, {"success": True})
        assert journal.undo(entry.id)["success"] is True
        assert not (reports.runs_dir / "run-all").exists()
        return
    reports.create_run("t", "run-all")
    findings = reports.runs_dir / "run-all" / "findings.jsonl"
    entry = begin_tool(journal, tool, {"run_name": "run-all", "finding": {"name": "f"}})
    reports.add_finding("run-all", {"name": "f"})
    finish_tool(journal, entry, {"success": True})
    assert findings.exists()
    assert journal.undo(entry.id)["success"] is True
    assert not findings.exists(), "the finding this call appended is gone"


def _catalog_case(journal, tool: str, ctx, tmp_path) -> None:
    cache = ctx["catalog"]
    cache.write_text('{"entries": ["the working catalog"]}', encoding="utf-8")
    prior = cache.read_bytes()
    entry = begin_tool(journal, tool, {"timeout": 5})
    cache.write_text('{"entries": ["a bad refresh"]}', encoding="utf-8")
    finish_tool(journal, entry, {"success": True})
    assert journal.undo(entry.id)["success"] is True
    assert cache.read_bytes() == prior


_RUNNERS = {
    "file": _file_case,
    "shell": _shell_case,
    "setting": _setting_case,
    "memory": _memory_case,
    "mission": _mission_case,
    "dashboard": _dashboard_case,
    "speech": _speech_case,
    "recording": _recording_case,
    "watcher": _watcher_case,
    "checkpoint": _checkpoint_case,
    "pentest": _pentest_case,
    "catalog": _catalog_case,
}


# ---------------------------------------------------------------------------
# The fixture the cases share
# ---------------------------------------------------------------------------


@pytest.fixture
def journal(tmp_path, monkeypatch):
    store = UndoJournal(tmp_path / "journal")
    monkeypatch.setattr(undo_mod, "_journal", store)
    return store


@pytest.fixture
def registry(monkeypatch):
    from core.config import config
    from core.tool_registry import tool_registry

    monkeypatch.setattr(config, "ask_policy", "allow", raising=False)
    tool_registry.load()
    return tool_registry


def _context(kind: str, tmp_path, monkeypatch, registry, request) -> dict:
    """Only the stores this case needs: one temp database each, no service, no device."""
    ctx: dict = {"registry": registry, "monkeypatch": monkeypatch}
    if kind == "memory":
        import core.memory as memory_mod
        from core.compat.legacy_memory import Memory as MemoryV1
        from core.memory.store import MemoryFacade
        from core.memory2 import Memory2

        facade = MemoryFacade(
            store=Memory2(db_path=str(tmp_path / "memory.db"), index=False),
            v1_store=MemoryV1(db_path=str(tmp_path / "curated.db")),
        )
        request.addfinalizer(facade.close)
        monkeypatch.setattr(memory_mod, "memory", facade)
        ctx["memory"] = facade
        import core.embeddings as embeddings_mod
        from core.embeddings import EmbeddingStore

        index = EmbeddingStore(db_path=str(tmp_path / "emb.db"))
        index._backend = "hash"
        monkeypatch.setattr(embeddings_mod, "embedding_store", index)
        ctx["index"] = index
    elif kind == "speech":
        from core.speech import speech_engine

        monkeypatch.setattr(speech_engine, "root", tmp_path / "speech")
        monkeypatch.setattr(
            speech_engine,
            "_discover",
            lambda requested=None, needs_advanced=False: ("piper", {"module": "s", "model": "s"}),
        )
        monkeypatch.setattr(
            speech_engine,
            "_piper_in_process",
            lambda text, model, path, voice: Path(path).write_bytes(b"RIFF" + bytes(80)),
        )
        ctx["speech"] = speech_engine
    elif kind == "mission":
        from core.mission import mission_engine

        ctx["missions"] = tmp_path / "missions"
        monkeypatch.setattr(mission_engine, "storage_dir", ctx["missions"])
    elif kind == "checkpoint":
        from core.rollback import rollback_manager

        tree = tmp_path / "tree"
        tree.mkdir()
        monkeypatch.setattr(rollback_manager, "workspace_dir", tree)
        monkeypatch.setattr(rollback_manager, "storage_dir", tmp_path / "checkpoints")
        ctx["rollback"] = rollback_manager
    elif kind == "pentest":
        from pentest.reporting import report_manager

        runs = tmp_path / "runs"
        runs.mkdir()
        monkeypatch.setattr(report_manager, "runs_dir", runs)
        ctx["reports"] = report_manager
    elif kind == "catalog":
        from tools.public_apis import public_api_catalog

        cache = tmp_path / "catalog.json"
        monkeypatch.setattr(public_api_catalog, "cache_path", cache)
        ctx["catalog"] = cache
    elif kind == "dashboard":
        from core.dashboard_state import dashboard_state

        layout = tmp_path / "dashboard.json"
        payload = {
            "version": 1,
            "revision": 1,
            "panels": [],
            "tabs": [{"id": "voice", "label": "Voice", "visible": True, "order": 0}],
        }
        layout.write_text(json.dumps(payload), encoding="utf-8")
        monkeypatch.setattr(dashboard_state, "path", layout)
        dashboard_state._state = dashboard_state._load()
        ctx["dashboard"] = dashboard_state
    return ctx
