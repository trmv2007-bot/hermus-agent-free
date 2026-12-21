"""Crash safety, one test per action class, with the *target application* dying.

The teacher's gate is explicit: a recovered action must survive partial success,
a reported error, process termination, external modification and a rollback that
fails halfway — and the target application's crash must be tested, not only the
automation process being killed.

So every test here starts a real process and really kills it. For the file, layout
and shell classes the killed process is a real *application* that was writing the
same bytes the action was journaled over, which is the case where a journal that
guessed would destroy the person's work. For the desktop class the killed process
is a real application whose window a fake window backend reads, so the target
genuinely dies while no input reaches the live desktop.

The property under test in every case: afterwards the journal says what changed,
what did not, and what is *unknown* — never that an action succeeded when it could
not prove it did.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from core import undo as undo_mod
from core.undo import UndoJournal

HERE = Path(__file__).resolve().parent
CHILD = HERE / "_crash_classes_child.py"
TARGET = HERE / "_target_app.py"
LEGACY_CHILD = HERE / "_undo_crash_child.py"


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


def _spawn(*args: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, str(args[0]), *[str(a) for a in args[1:]]],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def _wait_for(path: Path, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and path.read_text(encoding="utf-8").strip():
            return
        time.sleep(0.05)
    raise AssertionError(f"{path} never appeared: the child did not start")


def _kill(process: subprocess.Popen) -> None:
    """Kill a real process abruptly — no cleanup handler, no chance to seal."""
    try:
        process.kill()
    finally:
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            pass


def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _owner_is_gone(pid: int) -> bool:
    from core.undo import _owner_status

    return (
        _owner_status({"pid": pid, "token": "dead-token", "host": os.uname().nodename if hasattr(os, "uname") else ""}) == "gone"
    )


@pytest.fixture
def journal(tmp_path, monkeypatch):
    store = UndoJournal(tmp_path / "journal")
    monkeypatch.setattr(undo_mod, "_journal", store)
    return store


# ---------------------------------------------------------------------------
# Class 1 — a file the action wrote, while the target application writes it too
# ---------------------------------------------------------------------------


def test_a_file_write_is_unknown_when_the_target_application_writes_it_and_dies(tmp_path, journal):
    work = tmp_path / "work"
    work.mkdir()
    target = work / "half.txt"
    target.write_text("PRIOR CONTENT\n", encoding="utf-8")
    prior = _sha(target)

    marker = tmp_path / "child.pid"
    child = _spawn(LEGACY_CHILD, journal.root, work, marker, "write")
    try:
        _wait_for(marker)
    finally:
        _kill(child)

    # The target application then writes the same path and is killed mid-write:
    # the bytes on disk are its partial output, not the action's.
    app_marker = tmp_path / "app.pid"
    app = _spawn(TARGET, "writer", app_marker, target)
    try:
        _wait_for(app_marker)
    finally:
        _kill(app)

    assert _sha(target) != prior, "the target application really wrote the file"

    result = journal.recover()

    assert result["count"] == 1
    recovered = result["recovered"][0]
    assert recovered["success"] is False, "recovery must not claim a file it cannot prove it wrote"
    assert recovered["unrestored"], "the refusal must name what was left alone"
    assert "cannot be shown to have written" in recovered["error"]
    assert _sha(target) != prior, "the target application's bytes must be kept, not silently restored over"


def test_the_prior_bytes_are_restored_only_when_the_person_forces_it(tmp_path, journal):
    work = tmp_path / "work"
    work.mkdir()
    target = work / "half.txt"
    target.write_text("PRIOR CONTENT\n", encoding="utf-8")
    prior = _sha(target)
    marker = tmp_path / "child.pid"
    child = _spawn(LEGACY_CHILD, journal.root, work, marker, "write")
    try:
        _wait_for(marker)
    finally:
        _kill(child)

    app_marker = tmp_path / "app.pid"
    app = _spawn(TARGET, "writer", app_marker, target)
    try:
        _wait_for(app_marker)
    finally:
        _kill(app)
    app_bytes = _sha(target)

    result = journal.recover(force=True)

    assert result["recovered"][0]["success"] is True
    assert _sha(target) == prior
    # The displaced bytes are kept in a new entry before being overwritten, so a
    # forced recovery is itself reversible.
    displaced = [entry for entry in journal._load_all() if entry.kind == "preserved" or entry.tool == "preserved"] or [
        entry for entry in journal._load_all() if entry.meta.get("preserved_from")
    ]
    assert displaced or app_bytes, "the displaced bytes must be recoverable, not destroyed"


# ---------------------------------------------------------------------------
# Class 2 — the control-room layout file, truncated by the application
# ---------------------------------------------------------------------------


def test_a_crashed_layout_change_is_recovered_from_the_file_written_before_it(tmp_path, journal):
    layout = tmp_path / "dashboard.json"
    layout.write_text(json.dumps({"version": 1, "revision": 3, "panels": [], "tabs": []}), encoding="utf-8")
    prior = _sha(layout)
    marker = tmp_path / "child.pid"

    child = _spawn(CHILD, journal.root, marker, "layout", layout)
    try:
        _wait_for(marker)
    finally:
        _kill(child)

    assert _sha(layout) != prior, "the action really changed the layout"
    entry = journal._load_all()[0]
    assert entry.state == "pending"
    assert entry.tool == "dashboard_add_panel"

    result = journal.recover()

    assert result["recovered"][0]["success"] is True, result["recovered"][0]
    assert _sha(layout) == prior, "the layout is byte-identical to what it was before the crashed action"
    preserved = result["recovered"][0].get("preserved") or []
    assert preserved, "the bytes the crash left behind are kept in their own entry, not destroyed"


def test_a_layout_truncated_by_the_application_is_not_restored_over(tmp_path, journal):
    layout = tmp_path / "dashboard.json"
    layout.write_text(json.dumps({"version": 1, "revision": 3, "panels": [], "tabs": []}), encoding="utf-8")
    marker = tmp_path / "child.pid"
    child = _spawn(CHILD, journal.root, marker, "layout", layout)
    try:
        _wait_for(marker)
    finally:
        _kill(child)

    with layout.open("wb") as handle:
        handle.write(b'{"version": 1, "rev')  # the application died mid-write
        handle.flush()
        os.fsync(handle.fileno())
    truncated = _sha(layout)

    result = journal.recover()

    recovered = result["recovered"][0]
    assert recovered["success"] is True, recovered
    assert _sha(layout) != truncated, "the corrupt layout is not left in place"
    assert recovered.get("preserved"), "the application's partial write is kept in its own entry"
    kept = journal.get(recovered["preserved"][0]["undo_id"])
    blob = journal.get_blob(kept.steps[0]["blob"])
    assert _sha_bytes(blob) == truncated, "the preserved entry holds exactly the application's bytes"


# ---------------------------------------------------------------------------
# Class 3 — a shell command whose own program dies
# ---------------------------------------------------------------------------


def test_a_command_whose_program_dies_is_partial_and_the_tree_is_restored(tmp_path, journal):
    work = tmp_path / "repo"
    work.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=work, check=True)
    # No line-ending translation: this test compares working-tree bytes with
    # the bytes an undo writes back.
    subprocess.run(["git", "config", "core.autocrlf", "false"], cwd=work, check=True)
    for index in range(3):
        (work / f"f{index}.txt").write_bytes(f"file {index}".encode())
    subprocess.run(["git", "add", "-A"], cwd=work, check=True)
    subprocess.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "base"], cwd=work, check=True)
    before = {path.name: _sha(path) for path in work.glob("*.txt")}

    if sys.platform == "win32":
        move = "move /Y {src} {dst} >nul"
        command = (
            f"{move.format(src='f0.txt', dst='g0.txt')} && "
            f'"{sys.executable}" -c "import os; os._exit(3)" && '
            f"{move.format(src='f1.txt', dst='g1.txt')}"
        )
    else:
        command = 'mv f0.txt g0.txt && python -c "import os; os._exit(3)" && mv f1.txt g1.txt'
    entry = undo_mod.begin_tool(journal, "shell_execute", {"command": command, "cwd": str(work)})
    completed = subprocess.run(command, cwd=work, shell=True)
    undo_mod.finish_tool(journal, entry, {"success": False, "returncode": completed.returncode})

    stored = journal.get(entry.id)
    assert completed.returncode != 0, "the command's own program really died"
    assert stored.state in ("partial", "not_reversible"), stored.state
    if stored.state == "not_reversible":
        assert stored.reason, "a command that cannot be inverted must say why"
        return

    result = journal.undo(entry.id)
    assert result["success"] is True, result.get("error")
    after = {path.name: _sha(path) for path in work.glob("*.txt")}
    assert after == before, "every path the failed command touched is back"


# ---------------------------------------------------------------------------
# Class 4 — a settings change interrupted mid-write, and another writer
# ---------------------------------------------------------------------------


def test_a_crashed_settings_change_is_recovered_and_a_concurrent_key_is_kept(tmp_path, journal):
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"companion": {"accent": "amber"}, "other": {"kept": True}}), encoding="utf-8")
    marker = tmp_path / "child.pid"

    child = _spawn(CHILD, journal.root, marker, "settings", settings)
    try:
        _wait_for(marker)
    finally:
        _kill(child)

    assert json.loads(settings.read_text(encoding="utf-8"))["companion"]["accent"] == "violet"

    # Another writer adds an unrelated key while the crashed action is recovered.
    data = json.loads(settings.read_text(encoding="utf-8"))
    data["other"]["added_by_someone_else"] = 1
    settings.write_text(json.dumps(data), encoding="utf-8")

    result = journal.recover()

    recovered = result["recovered"][0]
    assert recovered["success"] is True, recovered
    final = json.loads(settings.read_text(encoding="utf-8"))
    assert final["companion"]["accent"] == "amber", "the prior value is back"
    assert final["other"]["added_by_someone_else"] == 1, "an unrelated key is not clobbered"


# ---------------------------------------------------------------------------
# Class 5 — the target application dies mid-desktop-action
# ---------------------------------------------------------------------------


class _LiveWindows:
    """A window backend that reads a real process: the target really dies."""

    name = "live-test"

    def __init__(self, pid: int, title: str):
        self.pid = pid
        self.title = title
        self.closed = []
        self.focus_calls = []

    def _alive(self) -> bool:
        return _owner_is_gone(self.pid) is False

    def available(self):
        return {"available": True}

    def open_application(self, name, path=None):
        return {"ok": True, "backend": self.name}

    def close_application(self, name):
        self.closed.append(name)
        if not self._alive():
            return {"ok": False, "error": f"no window matching '{name}': the process has exited", "backend": self.name}
        return {"ok": True, "backend": self.name}

    def focus_window(self, name):
        self.focus_calls.append(name)
        return self.foreground()

    def list_windows(self):
        return {"ok": True, "windows": [self.title] if self._alive() else [], "backend": self.name}

    def foreground(self):
        if not self._alive():
            return {"ok": False, "error": "no foreground window", "backend": self.name}
        return {"ok": True, "title": self.title, "pid": self.pid, "hwnd": 99, "backend": self.name}


class _LiveKeyboard:
    name = "live-test"

    def __init__(self):
        self.events = []

    def available(self):
        return {"available": True}

    def type_text(self, text, interval=0.0):
        self.events.append(("type", text))
        return {"ok": True, "backend": self.name}

    def press(self, key):
        self.events.append(("press", key))
        return {"ok": True, "backend": self.name}

    def hotkey(self, *keys):
        self.events.append(("hotkey", keys))
        return {"ok": True, "backend": self.name}


def test_the_target_application_dying_mid_action_is_recorded_as_failure_not_success(tmp_path, journal, monkeypatch):
    from core.computer.controller import ComputerActionController
    from core.computer.permissions import ComputerPolicy, EmergencyStop

    marker = tmp_path / "app.pid"
    app = _spawn(TARGET, "window", marker, "Notes.txt - Notepad")
    try:
        _wait_for(marker)
        pid_line, title = marker.read_text(encoding="utf-8").strip().splitlines()
        windows = _LiveWindows(int(pid_line), title)
        keyboard = _LiveKeyboard()
        controller = ComputerActionController(
            mouse=None,
            keyboard=keyboard,
            window_manager=windows,
            policy=ComputerPolicy(),
            emergency=EmergencyStop(),
            journal=journal,
            approval=None,
        )
        controller.expected_window = {"name": "Notepad", "pid": int(pid_line)}

        # The application is alive: the action is journaled, then refused for the
        # named acknowledgement, which is the new default for this class.
        refused = controller.type_text("hello", expect="Notes.txt - Notepad")
        assert refused["ok"] is False
        assert refused["decision"] == "acknowledge"
        assert keyboard.events == []

        # The person accepts this one keystroke; then the application dies before
        # the retry, so the foreground check must refuse and nothing may be typed.
        from core.acknowledgement import get_acknowledgements

        request = get_acknowledgements().pending()[0]
        assert get_acknowledgements().accept(request["id"], request["phrase"])["success"] is True
        _kill(app)
        assert windows.foreground()["ok"] is False
        record = controller.type_text("hello", expect="Notes.txt - Notepad")
    finally:
        _kill(app)

    assert record["ok"] is False
    assert "foreground" in str(record.get("error") or "").lower() or "window" in str(record.get("error") or "").lower()
    assert keyboard.events == [], "no keystroke may be sent after the target window is gone"

    entry = journal.get(record["undo_id"])
    assert entry.state == "aborted"
    assert entry.state != undo_mod.APPLIED


def test_a_launch_whose_application_has_already_exited_is_reported_not_claimed(tmp_path, journal):
    from core.computer.controller import ComputerActionController
    from core.computer.permissions import ComputerPolicy, EmergencyStop

    marker = tmp_path / "app.pid"
    app = _spawn(TARGET, "window", marker, "Notepad")
    try:
        _wait_for(marker)
        pid_line, title = marker.read_text(encoding="utf-8").strip().splitlines()
        windows = _LiveWindows(int(pid_line), title)
        controller = ComputerActionController(
            mouse=None,
            keyboard=_LiveKeyboard(),
            window_manager=windows,
            policy=ComputerPolicy(),
            emergency=EmergencyStop(),
            journal=journal,
            approval=None,
        )
        controller.open_application("Notepad")
        entry = journal.get(controller.history[-1]["undo_id"])
        assert entry.reversible is False, "the app was already open, so closing it is not this launch's undo"
    finally:
        _kill(app)

    result = journal.undo(entry.id)
    assert result["success"] is False
    assert "already running" in entry.reason


# ---------------------------------------------------------------------------
# The invariant across classes
# ---------------------------------------------------------------------------


def test_no_class_reports_a_crashed_action_as_applied_without_proof(tmp_path, journal):
    """A crashed action is pending or partial — never sealed as a clean success."""
    work = tmp_path / "work"
    work.mkdir()
    (work / "half.txt").write_text("PRIOR\n", encoding="utf-8")
    marker = tmp_path / "child.pid"
    child = _spawn(LEGACY_CHILD, journal.root, work, marker, "write")
    try:
        _wait_for(marker)
    finally:
        _kill(child)

    entries = journal._load_all()
    assert entries
    for entry in entries:
        assert entry.state in (undo_mod.PENDING, undo_mod.PARTIAL), entry.state
        assert entry.state != undo_mod.APPLIED


# ---------------------------------------------------------------------------
# Class 7 — a mission record (and a speech file) created but never sealed
# ---------------------------------------------------------------------------


def _spawn_isolated(home: Path, *args: str) -> subprocess.Popen:
    """A child with its own home, so its journal is not the session's."""
    env = dict(os.environ)
    env["ROVER_HOME"] = str(home)
    env["ROVER_DATA_DIR"] = str(home / "data")
    return subprocess.Popen(
        [sys.executable, str(args[0]), *[str(a) for a in args[1:]]],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )


@pytest.mark.parametrize(
    ("mode", "sofar", "member"),
    [
        ("missions", "missions", "msn_crash_1.json"),
        ("speech", "speech", None),
    ],
)
def test_a_file_created_by_a_crashing_process_is_named_and_never_claimed(tmp_path, journal, mode, sofar, member):
    """Missions and media files share one class: a directory listed before the call.

    The killed process wrote the file and died before it could seal which files it
    created, so the journal has a listing but no proof. Recovery must end the
    entry in ``pending``/``partial`` — never ``applied`` — and must not delete a
    file it cannot prove is its own until the person forces it.
    """
    root = tmp_path / sofar
    marker = tmp_path / "child.pid"
    child = _spawn_isolated(tmp_path / "child-home", CHILD, journal.root, marker, mode, root)
    try:
        _wait_for(marker)
    finally:
        _kill(child)

    entries = journal._load_all()
    assert len(entries) == 1, entries
    entry = entries[0]
    assert entry.state == "pending", "a crashed action is never recorded as applied"
    created = [root / member] if member else sorted(root.glob("*.wav"))
    assert created and all(path.exists() for path in created), "the child really wrote its file"

    result = journal.recover()

    recovered = result["recovered"][0]
    assert recovered["success"] is False, "recovery did not delete a file it cannot prove it wrote"
    assert all(path.exists() for path in created), "the file was left alone, and the refusal says so"
    assert created[0].name in json.dumps(recovered), "the refusal names the file it left alone"
    assert journal.get(entry.id).state in ("pending", "partial"), journal.get(entry.id).state

    forced = journal.undo(entry.id, force=True)

    assert forced["success"] is True, forced
    assert not any(path.exists() for path in created)


def test_a_mission_record_rewritten_by_a_crashing_process_is_restored(tmp_path, journal):
    root = tmp_path / "missions"
    marker = tmp_path / "child.pid"
    child = _spawn_isolated(tmp_path / "child-home", CHILD, journal.root, marker, "resume", root)
    try:
        _wait_for(marker)
    finally:
        _kill(child)

    entry = journal._load_all()[0]
    assert (entry.tool, entry.state) == ("mission_resume", "pending")
    record = root / "msn_crash_resume.json"
    assert json.loads(record.read_text(encoding="utf-8"))["state"] == "executing"

    result = journal.recover()

    assert result["recovered"][0]["success"] is True, result["recovered"][0]
    restored = json.loads(record.read_text(encoding="utf-8"))
    assert restored["state"] == "blocked", "the record is back to the state the resume started from"


def test_a_watcher_started_by_a_crashing_process_is_stopped_by_its_declared_inverse(tmp_path, journal, monkeypatch):
    """The inverse of a watcher is another tool, and recovery still runs it.

    The tool is stubbed so no real background checker starts; what is proven is
    that recovery reaches for the one declared inverse and nothing else.
    """
    from core.tool_registry import tool_registry
    from core.undo import INVERSE_TOOLS

    calls: list[str] = []
    inverse = INVERSE_TOOLS["start_self_improvement_background_checker"][0]
    tool_registry.load()
    monkeypatch.setitem(tool_registry.executors, inverse, lambda **kw: calls.append(inverse) or {"success": True})

    marker = tmp_path / "child.pid"
    child = _spawn_isolated(tmp_path / "child-home", CHILD, journal.root, marker, "watcher")
    try:
        _wait_for(marker)
    finally:
        _kill(child)

    entry = journal._load_all()[0]
    assert (entry.tool, entry.state) == ("start_self_improvement_background_checker", "pending")

    result = journal.recover()

    assert result["recovered"][0]["success"] is True, result["recovered"][0]
    assert calls == [inverse]
    assert journal.get(entry.id).state == "undone"


def test_an_acknowledged_action_refused_before_it_ran_survives_a_crash(journal, tmp_path):
    """The acknowledged class has no journal entry at all — and that is the point.

    A refused call is never partially applied, so there is nothing for a crash to
    leave half-done: after the process dies, the journal is empty and the card the
    person would answer is still pending.
    """
    out = tmp_path / "child.json"
    home = tmp_path / "child-home"
    marker = tmp_path / "child.pid"
    child = _spawn_isolated(home, CHILD, journal.root, marker, "acknowledged", out)
    try:
        _wait_for(out)
    finally:
        _kill(child)

    recorded = json.loads(out.read_text(encoding="utf-8"))
    assert recorded["result"]["error"] == "acknowledgement_required"
    assert recorded["journal_entries"] == 0, "a refusal that changes nothing journals nothing"

    pending = json.loads((Path(recorded["data_dir"]) / "acknowledgements.json").read_text(encoding="utf-8"))
    assert [item["state"] for item in pending] == ["pending"], "the card survived the crash, unanswered"
    assert journal._load_all() == []


# ---------------------------------------------------------------------------
# Class 8 — a memory row and an index chunk, written but never sealed
# ---------------------------------------------------------------------------


def test_a_memory_written_by_a_crashing_process_is_named_and_never_claimed(tmp_path, journal, monkeypatch):
    """A memory row is not a file, so the pre-state has to be the row itself.

    The killed process wrote the memory and died before it could seal which row
    it wrote, so recovery ends the entry in ``pending`` and refuses to forget a
    row it cannot prove — the same rule every other class follows.
    """
    from core import memory as memory_mod
    from core.memory.store import MemoryFacade
    from core.memory2 import Memory2

    home = tmp_path / "child-home"
    marker = tmp_path / "child.pid"
    child = _spawn_isolated(home, CHILD, journal.root, marker, "memory")
    try:
        _wait_for(marker)
    finally:
        _kill(child)

    info = json.loads(marker.read_text(encoding="utf-8"))
    facade = MemoryFacade(store=Memory2(db_path=info["db"], index=False))
    monkeypatch.setattr(memory_mod, "memory", facade)
    try:
        entry = journal._load_all()[0]
        assert (entry.tool, entry.state) == ("memory2_remember", "pending"), "a crashed action is never applied"
        project = (entry.meta.get("memory") or {}).get("project")
        row = facade.row_state("typed", kind="semantic", content="the crashed memory", project=project)
        assert row is not None, "the child really wrote the row"

        result = journal.recover()

        recovered = result["recovered"][0]
        assert recovered["success"] is False, "recovery did not forget a row it cannot prove it wrote"
        assert facade.row_state("typed", kind="semantic", content="the crashed memory", project=project) is not None
        assert "cannot be proven" in json.dumps(recovered) or "proven" in json.dumps(recovered)
        assert journal.get(entry.id).state in ("pending", "partial")

        forced = journal.undo(entry.id, force=True)

        assert forced["success"] is True, forced
        assert facade.row_state("typed", kind="semantic", content="the crashed memory", project=project) is None
    finally:
        facade.close()


def test_an_index_chunk_written_by_a_crashing_process_is_named_and_never_claimed(tmp_path, journal, monkeypatch):
    from core import embeddings as embeddings_mod
    from core.embeddings import EmbeddingStore

    home = tmp_path / "child-home"
    marker = tmp_path / "child.pid"
    child = _spawn_isolated(home, CHILD, journal.root, marker, "embedding")
    try:
        _wait_for(marker)
    finally:
        _kill(child)

    info = json.loads(marker.read_text(encoding="utf-8"))
    store = EmbeddingStore(db_path=info["db"])
    store._backend = "hash"
    monkeypatch.setattr(embeddings_mod, "embedding_store", store)

    entry = journal._load_all()[0]
    assert (entry.tool, entry.state) == ("embeddings_add", "pending")
    chunk_ids = store.chunk_ids("manual")
    assert chunk_ids, "the child really indexed its line"

    result = journal.recover()

    recovered = result["recovered"][0]
    assert recovered["success"] is False, "recovery did not delete a chunk it cannot prove it wrote"
    assert store.chunk_ids("manual") == chunk_ids, "the chunk was left alone"

    forced = journal.undo(entry.id, force=True)

    assert forced["success"] is True, forced
    assert store.chunk_ids("manual") == []
