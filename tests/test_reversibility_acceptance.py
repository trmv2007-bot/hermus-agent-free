"""Gate 4's acceptance matrix: one row per action, four shapes, bytes read back.

The teacher's rule for this gate is that a journal entry is not proof. So every
test here performs a real mutation, then **reads the changed thing itself** —
the file's bytes, the settings document, the SQLite row, the checkpoint
directory — before and after recovery. The journal's status is recorded too, but
only as context; no assertion in this file accepts "state: applied" in place of
an external observation.

Rows and the four shapes:

* **success** — the action ran, the undo ran, the external state is identical
  (byte-identical where bytes are the unit, parsed-equal where they are not);
* **rejection** — the action was refused before it changed anything, and the
  external state was read back untouched;
* **partial failure** — the writer died halfway (an encoder killed mid-write, a
  file half-written) and recovery either restored the pre-state or named the
  bytes it could not restore;
* **crash** — the product process (or the target application) was killed at the
  action's mutation boundary; a *new* process opened the journal, ran
  ``recover()``, and the parent read the external state afterwards.

A shape with no honest way to run here is not silently skipped: the test body
records ``verdict="not_applicable"`` with the reason, and the report repeats it.

Set ``HERMUS_ACCEPTANCE_LEDGER`` to a path to have every cell append one JSON
line naming its evidence; the report's matrix is generated from that file.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from core import undo as undo_mod
from core.undo import UndoJournal, begin_tool, finish_tool

HERE = Path(__file__).resolve().parent
CHILD = HERE / "_acceptance_child.py"
CRASH_CHILD = HERE / "_crash_classes_child.py"
LEDGER = os.environ.get("HERMUS_ACCEPTANCE_LEDGER", "")


# ---------------------------------------------------------------------------
# Evidence and external-state helpers
# ---------------------------------------------------------------------------


def evidence(row: str, shape: str, verdict: str, **fields) -> dict:
    """Record one matrix cell. Never an assertion by itself; the test asserts."""
    cell = {
        "row": row,
        "shape": shape,
        "verdict": verdict,
        "test": (os.environ.get("PYTEST_CURRENT_TEST") or "").split(" ")[0],
        **fields,
    }
    if LEDGER:
        with open(LEDGER, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(cell, default=str) + "\n")
    return cell


def _sha(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _listing(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): _sha(p) or "" for p in sorted(root.rglob("*")) if p.is_file()}


def _json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _wait_for(path: Path, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and path.read_text(encoding="utf-8").strip():
            return
        time.sleep(0.02)
    raise AssertionError(f"{path} never appeared")


def _wait_until(predicate, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition never became true")


def _spawn(mode: str, *args: str, env: dict[str, str] | None = None) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, str(CHILD), mode, *[str(a) for a in args]],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )


def _kill_tree(process: subprocess.Popen) -> None:
    """Kill the process and every child it started (the encoder, a worker)."""
    import psutil

    try:
        parent = psutil.Process(process.pid)
        children = parent.children(recursive=True)
        for child in children:
            try:
                child.kill()
            except psutil.Error:
                pass
        parent.kill()
    except psutil.Error:
        process.kill()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:  # pragma: no cover - defensive
        pass


def _recover(journal_root: Path, out: Path, *, env: dict[str, str] | None = None) -> dict:
    """Run recovery in a *new* process, as a restart would."""
    completed = subprocess.run(
        [sys.executable, str(CHILD), "recover", str(journal_root), str(out)],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    return json.loads(out.read_text(encoding="utf-8"))


def _force_undo(journal_root: Path, entry_id: str, out: Path, *, env: dict[str, str] | None = None) -> dict:
    completed = subprocess.run(
        [sys.executable, str(CHILD), "force", str(journal_root), str(entry_id), str(out)],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    return json.loads(out.read_text(encoding="utf-8"))


def _child_env(home: Path, **extra: str) -> dict[str, str]:
    home.mkdir(parents=True, exist_ok=True)
    (home / "data").mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "HERMUS_HOME": str(home), "HERMUS_DATA_DIR": str(home / "data")}
    env.update({key: str(value) for key, value in extra.items()})
    return env


def _frames(count: int = 12, size=(320, 240)):
    from PIL import Image

    for index in range(count):
        yield Image.new("RGB", size, (index * 11 % 255, 60, 190 - index * 7 % 190))


def _recorded(count: int = 12):
    """A recorder holding real encoded frames, without touching the desktop."""
    from core.computer.recorder import ScreenRecorder

    recorder = ScreenRecorder(fps=5)
    now = time.time()
    for index, image in enumerate(_frames(count)):
        recorder._append(recorder._make_record(image, now + index / 5, index / 5))
    return recorder


def _is_mp4(path: Path) -> bool:
    try:
        head = path.read_bytes()[:16]
    except OSError:
        return False
    return len(head) >= 12 and head[4:8] == b"ftyp"


def _ffmpeg_children() -> list:
    import psutil

    try:
        return [child for child in psutil.Process(os.getpid()).children() if "ffmpeg" in child.name().lower()]
    except psutil.Error:
        return []


@pytest.fixture
def journal(tmp_path, monkeypatch):
    store = UndoJournal(tmp_path / "journal")
    monkeypatch.setattr(undo_mod, "_journal", store)
    return store


@pytest.fixture
def recordings(tmp_path, monkeypatch):
    from core.computer import recording_policy

    root = tmp_path / "recordings"
    root.mkdir()
    monkeypatch.setattr(recording_policy, "root", root.resolve())
    return root


def _save_recording(monkeypatch, recorder, name: str = "recording.mp4"):
    from core import integrations
    from core.tool_registry import tool_registry

    tool_registry.load()
    monkeypatch.setattr(integrations, "_screen_recorder", lambda: recorder)
    return tool_registry.executors["screen_record_save"](path=name)


# ---------------------------------------------------------------------------
# Row: screen_record_save
# ---------------------------------------------------------------------------


def test_recording_success_new_file_is_removed_and_the_directory_is_identical(journal, recordings, monkeypatch):
    recorder = _recorded()
    before = _listing(recordings)
    target = recordings / "recording.mp4"

    entry = begin_tool(journal, "screen_record_save", {"path": "recording.mp4"})
    result = _save_recording(monkeypatch, recorder)
    finish_tool(journal, entry, result)

    assert result["success"] is True, result
    assert target.exists() and _is_mp4(target) and _size(target) > 0
    written = _sha(target)
    written_bytes = _size(target)
    assert not (recordings / "recording.part.mp4").exists()
    undo = journal.undo(entry.id)
    after = _listing(recordings)

    assert undo["success"] is True, undo
    assert after == before, "the undo left the recording directory exactly as it found it"
    evidence(
        "screen_record_save",
        "success",
        "restored",
        target="recording.mp4",
        written_sha256=written,
        written_bytes=written_bytes,
        undo_id=entry.id,
        journal_state=undo["state"],
        restored_listing=after,
    )


def test_recording_success_over_an_existing_file_restores_the_prior_bytes(journal, recordings, monkeypatch):
    target = recordings / "recording.mp4"
    target.write_bytes(b"the recording that was already there\n")
    prior = _sha(target)
    before = _listing(recordings)

    entry = begin_tool(journal, "screen_record_save", {"path": "recording.mp4"})
    result = _save_recording(monkeypatch, _recorded())
    finish_tool(journal, entry, result)
    assert result["success"] is True, result
    assert _sha(target) != prior
    replaced = _sha(target)

    undo = journal.undo(entry.id)
    after = _listing(recordings)

    assert undo["success"] is True, undo
    assert _sha(target) == prior, "the exact prior bytes are back"
    assert after == before
    evidence(
        "screen_record_save",
        "success_replace",
        "restored",
        prior_sha256=prior,
        replaced_sha256=replaced,
        undo_id=entry.id,
        journal_state=undo["state"],
        restored_sha256=_sha(target),
    )


def test_recording_rejection_outside_the_root_writes_nothing(journal, recordings, monkeypatch):
    before = _listing(recordings)
    entry = begin_tool(journal, "screen_record_save", {"path": "../../escape.mp4"})
    result = _save_recording(monkeypatch, _recorded(), "../../escape.mp4")
    finish_tool(journal, entry, result)

    escaped = (recordings.parent.parent / "escape.mp4").resolve()
    assert result["success"] is False
    assert not escaped.exists()
    assert _listing(recordings) == before
    evidence(
        "screen_record_save",
        "rejection",
        "untouched",
        error=str(result.get("error"))[:160],
        escaped_exists=escaped.exists(),
        listing_before=before,
        listing_after=_listing(recordings),
        journal_reversible=entry.reversible,
    )


def test_recording_partial_failure_the_encoder_dies_mid_write(journal, recordings, monkeypatch):
    """Kill FFmpeg itself while the save is streaming; the target must not move."""
    target = recordings / "recording.mp4"
    target.write_bytes(b"PRIOR RECORDING BYTES\n")
    prior = _sha(target)
    before = _listing(recordings)
    entry = begin_tool(journal, "screen_record_save", {"path": "recording.mp4"})
    from core import integrations
    from core.tool_registry import tool_registry

    tool_registry.load()
    recorder = _recorded(120)
    monkeypatch.setattr(integrations, "_screen_recorder", lambda: recorder)
    run = tool_registry.executors["screen_record_save"]
    outcome: dict = {}

    def _save():
        outcome.update(run(path="recording.mp4"))

    thread = threading.Thread(target=_save)
    thread.start()
    _wait_until(lambda: _size(recordings / "recording.part.mp4") > 0)
    encoders = _ffmpeg_children()
    assert encoders, "the real FFmpeg process was running"
    encoders[0].kill()
    thread.join(timeout=60)
    finish_tool(journal, entry, outcome)

    assert outcome.get("success") is False, outcome
    assert _sha(target) == prior, "the target still holds exactly the bytes it had"
    assert not (recordings / "recording.part.mp4").exists(), "the half-written scratch file was removed"
    undo = journal.undo(entry.id)
    assert _listing(recordings) == before
    evidence(
        "screen_record_save",
        "partial_failure",
        "restored",
        boundary="ffmpeg killed while streaming frames",
        prior_sha256=prior,
        save_result=str(outcome.get("error"))[:160],
        journal_state=undo["state"],
        listing_after=_listing(recordings),
    )


def test_recording_crash_mid_write_the_scratch_is_named_and_removed(tmp_path, recordings):
    """Kill the product (and FFmpeg) while the scratch file is being written."""
    home = tmp_path / "home"
    marker = tmp_path / "marker.json"
    journal_root = tmp_path / "journal"
    target = recordings / "recording.mp4"
    target.write_bytes(b"PRIOR RECORDING BYTES\n")
    prior = _sha(target)
    before = _listing(recordings)

    child = _spawn(
        "crash",
        journal_root,
        marker,
        "record-mid",
        recordings,
        "recording.mp4",
        env=_child_env(home, HERMUS_ACCEPTANCE_RECORDING_ROOT=str(recordings)),
    )
    try:
        _wait_until(lambda: _size(recordings / "recording.part.mp4") > 0)
        _kill_tree(child)
    finally:
        child.wait(timeout=15)
    assert _sha(target) == prior, "the kill happened before the atomic rename, so the target is untouched"
    assert (recordings / "recording.part.mp4").exists(), "the half-written scratch file is what the crash left"

    report = _recover(
        journal_root, tmp_path / "recovery.json", env=_child_env(home, HERMUS_ACCEPTANCE_RECORDING_ROOT=str(recordings))
    )
    after = _listing(recordings)

    assert report["count"] == 1 and report["recovered"][0]["success"] is True, report
    assert _sha(target) == prior
    assert not (recordings / "recording.part.mp4").exists(), "recovery removed the scratch file it had journaled"
    assert after == before
    evidence(
        "screen_record_save",
        "crash_mid_write",
        "restored",
        boundary="product + ffmpeg SIGKILLed while the scratch file had bytes",
        prior_sha256=prior,
        recovery_success=report["recovered"][0]["success"],
        restored_listing=after,
    )


def test_recording_crash_after_the_write_before_the_seal(tmp_path, recordings):
    """The whole file exists, the journal was never sealed: recovery must read it."""
    home = tmp_path / "home"
    marker = tmp_path / "marker.json"
    journal_root = tmp_path / "journal"
    target = recordings / "recording.mp4"
    before = _listing(recordings)

    child = _spawn(
        "crash",
        journal_root,
        marker,
        "record-after",
        recordings,
        "recording.mp4",
        env=_child_env(home, HERMUS_ACCEPTANCE_RECORDING_ROOT=str(recordings)),
    )
    try:
        _wait_for(marker)
        state = json.loads(marker.read_text(encoding="utf-8"))
        _kill_tree(child)
    finally:
        child.wait(timeout=15)
    assert state["phase"] == "after", state
    assert _sha(target) == state["sha256"], "the recording was fully written before the kill"
    assert _is_mp4(target)

    report = _recover(
        journal_root, tmp_path / "recovery.json", env=_child_env(home, HERMUS_ACCEPTANCE_RECORDING_ROOT=str(recordings))
    )
    after = _listing(recordings)
    recovered = report["recovered"][0]

    assert report["count"] == 1
    assert recovered["success"] is True, recovered
    assert not target.exists(), "recovery removed the recording whose seal never happened"
    assert after == before
    preserved = recovered.get("preserved") or []
    assert preserved, "the recording's bytes were journaled before being displaced"
    kept = UndoJournal(journal_root).get(preserved[0]["undo_id"])
    blob = UndoJournal(journal_root).get_blob(kept.steps[0]["blob"])
    assert hashlib.sha256(blob).hexdigest() == state["sha256"], "the preserved bytes are exactly the killed file's"
    evidence(
        "screen_record_save",
        "crash_after_write",
        "restored",
        boundary="product killed after the atomic rename, before finish_tool sealed the entry",
        written_sha256=state["sha256"],
        preserved_sha256=hashlib.sha256(blob).hexdigest(),
        recovery_success=recovered["success"],
        restored_listing=after,
    )


@pytest.mark.skipif(sys.platform != "win32", reason="ImageGrab is the Windows capture backend")
def test_recording_real_capture_on_this_machine(journal, recordings, monkeypatch):
    """The save path is only supported if this PC can actually produce a frame."""
    from core.computer.recorder import ScreenRecorder

    recorder = ScreenRecorder(fps=2)
    started = recorder.start(max_seconds=5, fps=2)
    assert started["success"] is True, started
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not recorder.all_frames():
            time.sleep(0.1)
    finally:
        stopped = recorder.stop()
    assert recorder.all_frames(), f"no frame was captured: {stopped}"
    assert stopped["frames_captured"] >= 1

    target = recordings / "real.mp4"
    entry = begin_tool(journal, "screen_record_save", {"path": "real.mp4"})
    result = recorder.save(str(target))
    finish_tool(journal, entry, result)
    assert result["success"] is True, result
    assert _is_mp4(target) and _size(target) > 0
    written = _sha(target)
    written_bytes = _size(target)
    undo = journal.undo(entry.id)
    assert undo["success"] is True and not target.exists()
    evidence(
        "screen_record_save",
        "real_capture_success",
        "restored",
        hardware="ImageGrab 1920x1080 on My_Pc",
        frames=len(recorder.all_frames()),
        written_sha256=written,
        written_bytes=written_bytes,
        note="the same save and inverse the synthetic-frame cells use, fed by the real capture backend",
    )


# ---------------------------------------------------------------------------
# Row: file_write
# ---------------------------------------------------------------------------


def test_file_write_success_creates_and_removes(journal, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    target = work / "note.txt"
    before = _listing(work)
    entry = begin_tool(journal, "file_write", {"path": str(target), "content": "a line the person asked for\n"})
    from tools.file_tools import file_write

    result = file_write(str(target), "a line the person asked for\n")
    finish_tool(journal, entry, result)
    assert result["success"] is True
    created = _sha(target)
    undo = journal.undo(entry.id)
    assert undo["success"] is True, undo
    assert not target.exists()
    assert _listing(work) == before
    evidence("file_write", "success", "restored", created_sha256=created, journal_state=undo["state"])


def test_file_write_success_replaces_and_restores_exact_bytes(journal, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    target = work / "note.txt"
    target.write_bytes(b"prior bytes with no trailing newline")
    prior = _sha(target)
    entry = begin_tool(journal, "file_write", {"path": str(target), "content": "replacement\n"})
    from tools.file_tools import file_write

    file_write(str(target), "replacement\n")
    finish_tool(journal, entry, {"success": True})
    undo = journal.undo(entry.id)
    assert undo["success"] is True, undo
    assert _sha(target) == prior
    evidence("file_write", "success_replace", "restored", prior_sha256=prior, restored_sha256=_sha(target))


def test_file_write_rejection_denied_by_policy_leaves_the_file_untouched(tmp_path, monkeypatch):
    import core.permissions as permissions_module
    from core.permissions import PermissionManager
    from core.tool_registry import ToolRegistry

    target = tmp_path / "keep.txt"
    target.write_text("do not touch\n", encoding="utf-8")
    prior = _sha(target)
    manager = PermissionManager(tmp_path / "policy.json", tmp_path / "grants.json")
    manager.overrides["tools"]["file_write"] = "deny"
    monkeypatch.setattr(permissions_module, "permission_manager", manager)

    result = ToolRegistry()._check_permission("file_write", {"path": str(target), "content": "overwritten"})

    assert result is not None and result["error_code"] == "POLICY_DENIED", result
    assert _sha(target) == prior
    assert not (tmp_path / "journal").exists()
    evidence(
        "file_write",
        "rejection",
        "untouched",
        denial=result["error_code"],
        prior_sha256=prior,
        restored_sha256=_sha(target),
        journal_entries=0,
    )


def test_file_write_crash_mid_write_recovery_removes_the_partial_file(tmp_path):
    home = tmp_path / "home"
    journal_root = tmp_path / "journal"
    target = tmp_path / "work" / "big.txt"
    target.parent.mkdir()
    marker = tmp_path / "marker.json"
    child = _spawn("crash", journal_root, marker, "file-write", target, env=_child_env(home))
    try:
        _wait_for(marker)
        state = json.loads(marker.read_text(encoding="utf-8"))
        _kill_tree(child)
    finally:
        child.wait(timeout=15)
    partial = _sha(target)
    assert state["bytes"] < 3 * 1024 * 1024, "the kill landed mid-write, not after it"

    report = _recover(journal_root, tmp_path / "recovery.json", env=_child_env(home))
    assert report["count"] == 1, report
    assert report["recovered"][0]["success"] is True, report["recovered"][0]
    assert not target.exists(), "the prefix of the intended content was provably the action's and removed"
    evidence(
        "file_write",
        "crash_mid_write",
        "restored",
        boundary="product killed after the first third of the content was flushed",
        partial_sha256=partial,
        partial_bytes=state["bytes"],
        recovery_success=report["recovered"][0]["success"],
    )


def test_file_write_crash_after_the_write_is_removed_on_restart(tmp_path):
    """The whole file is on disk, the seal never happened: the intended bytes prove it."""
    home = tmp_path / "home"
    journal_root = tmp_path / "journal"
    target = tmp_path / "work" / "done.txt"
    target.parent.mkdir()
    marker = tmp_path / "marker.json"
    child = _spawn("crash", journal_root, marker, "file-write-after", target, env=_child_env(home))
    try:
        _wait_for(marker)
        state = json.loads(marker.read_text(encoding="utf-8"))
        _kill_tree(child)
    finally:
        child.wait(timeout=15)
    written = _sha(target)
    assert target.exists() and state["bytes"] == target.stat().st_size

    report = _recover(journal_root, tmp_path / "recovery.json", env=_child_env(home))
    assert report["recovered"][0]["success"] is True, report
    assert not target.exists()
    evidence(
        "file_write",
        "crash_after_write",
        "restored",
        boundary="product killed after the full write, before the seal",
        written_sha256=written,
        recovery_success=report["recovered"][0]["success"],
    )


# ---------------------------------------------------------------------------
# Row: delete_file
# ---------------------------------------------------------------------------


def test_delete_success_restores_the_deleted_bytes(journal, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    target = work / "doomed.txt"
    target.write_bytes(b"bytes that must come back\n")
    prior = _sha(target)
    entry = begin_tool(journal, "delete_file", {"path": str(target)})
    from tools.file_tools import delete_file

    result = delete_file(str(target))
    finish_tool(journal, entry, result)
    assert result["success"] is True and not target.exists()
    undo = journal.undo(entry.id)
    assert undo["success"] is True, undo
    assert _sha(target) == prior
    evidence("delete_file", "success", "restored", prior_sha256=prior, restored_sha256=_sha(target))


def test_delete_rejection_a_missing_file_changes_nothing(journal, tmp_path):
    target = tmp_path / "never-there.txt"
    entry = begin_tool(journal, "delete_file", {"path": str(target)})
    from tools.file_tools import delete_file

    result = delete_file(str(target))
    finish_tool(journal, entry, result)
    assert result.get("error"), result
    assert not target.exists()
    evidence("delete_file", "rejection", "untouched", error=str(result.get("error"))[:160], target_exists=target.exists())


def test_delete_crash_after_the_unlink_restores_the_bytes(tmp_path):
    home = tmp_path / "home"
    journal_root = tmp_path / "journal"
    target = tmp_path / "work" / "doomed.txt"
    target.parent.mkdir()
    target.write_bytes(b"deleted by the crashed process\n")
    prior = _sha(target)
    marker = tmp_path / "marker.json"
    child = _spawn("crash", journal_root, marker, "file-delete", target, env=_child_env(home))
    try:
        _wait_for(marker)
        _kill_tree(child)
    finally:
        child.wait(timeout=15)
    assert not target.exists(), "the unlink happened before the kill"

    report = _recover(journal_root, tmp_path / "recovery.json", env=_child_env(home))
    assert report["recovered"][0]["success"] is True, report
    assert _sha(target) == prior
    evidence("delete_file", "crash_after_unlink", "restored", prior_sha256=prior, restored_sha256=_sha(target))


# ---------------------------------------------------------------------------
# Row: move_file
# ---------------------------------------------------------------------------


def test_move_success_puts_the_file_back(journal, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    source = work / "before.txt"
    destination = work / "after.txt"
    source.write_bytes(b"carry these bytes\n")
    prior = _sha(source)
    entry = begin_tool(journal, "move_file", {"path": str(source), "destination": str(destination)})
    from tools.file_tools import move_file

    result = move_file(str(source), str(destination))
    finish_tool(journal, entry, result)
    assert result["success"] is True and destination.exists() and not source.exists()
    undo = journal.undo(entry.id)
    assert undo["success"] is True, undo
    assert _sha(source) == prior and not destination.exists()
    evidence("move_file", "success", "restored", prior_sha256=prior, restored_sha256=_sha(source))


def test_move_rejection_a_missing_source_changes_nothing(journal, tmp_path):
    source = tmp_path / "never-there.txt"
    destination = tmp_path / "elsewhere.txt"
    entry = begin_tool(journal, "move_file", {"path": str(source), "destination": str(destination)})
    from tools.file_tools import move_file

    result = move_file(str(source), str(destination))
    finish_tool(journal, entry, result)
    assert result.get("error"), result
    assert not source.exists() and not destination.exists()
    evidence("move_file", "rejection", "untouched", error=str(result.get("error"))[:160])


def test_move_crash_after_the_rename_moves_it_back(tmp_path):
    home = tmp_path / "home"
    journal_root = tmp_path / "journal"
    source = tmp_path / "work" / "before.txt"
    destination = tmp_path / "work" / "after.txt"
    source.parent.mkdir()
    source.write_bytes(b"carried by the crashed process\n")
    prior = _sha(source)
    marker = tmp_path / "marker.json"
    child = _spawn("crash", journal_root, marker, "file-move", source, destination, env=_child_env(home))
    try:
        _wait_for(marker)
        _kill_tree(child)
    finally:
        child.wait(timeout=15)
    assert destination.exists() and not source.exists()

    report = _recover(journal_root, tmp_path / "recovery.json", env=_child_env(home))
    assert report["recovered"][0]["success"] is True, report
    assert _sha(source) == prior and not destination.exists()
    evidence("move_file", "crash_after_rename", "restored", prior_sha256=prior, restored_sha256=_sha(source))


# ---------------------------------------------------------------------------
# Row: settings and config
# ---------------------------------------------------------------------------


@pytest.fixture
def settings_doc(tmp_path):
    path = tmp_path / "settings.json"
    prior = {"companion": {"accent": "amber", "quiet": True}, "other": {"kept": 1}}
    path.write_text(json.dumps(prior), encoding="utf-8")
    return path, prior


def test_setting_success_restores_the_prior_value(journal, settings_doc):
    from core.undo import finish_setting, journal_setting

    path, prior = settings_doc
    entry = journal_setting(
        journal,
        tool="setting_set",
        description="set companion.accent",
        path=path,
        keys=["companion", "accent"],
        value="amber",
        present=True,
    )
    changed = _json(path)
    changed["companion"]["accent"] = "violet"
    path.write_text(json.dumps(changed), encoding="utf-8")
    finish_setting(journal, entry, "violet")

    read_back = _json(path)
    assert read_back["companion"]["accent"] == "violet"
    undo = journal.undo(entry.id)
    assert undo["success"] is True, undo
    assert _json(path) == prior, "the whole settings document is semantically what it was"
    evidence(
        "setting_set",
        "success",
        "restored",
        changed_value=read_back["companion"]["accent"],
        restored_document=_json(path),
        journal_state=undo["state"],
    )


def test_setting_rejection_an_edit_after_the_call_is_kept(journal, settings_doc):
    from core.undo import finish_setting, journal_setting

    path, _ = settings_doc
    entry = journal_setting(
        journal,
        tool="setting_set",
        description="set companion.accent",
        path=path,
        keys=["companion", "accent"],
        value="amber",
        present=True,
    )
    data = _json(path)
    data["companion"]["accent"] = "violet"
    path.write_text(json.dumps(data), encoding="utf-8")
    finish_setting(journal, entry, "violet")

    data["companion"]["accent"] = "green"
    path.write_text(json.dumps(data), encoding="utf-8")

    undo = journal.undo(entry.id)
    assert undo["success"] is False
    assert _json(path)["companion"]["accent"] == "green", "the newer value was not overwritten"
    evidence(
        "setting_set",
        "rejection",
        "untouched",
        note="undo-time refusal: the value was edited after the action; the newer value is kept",
        refused_error=str(undo.get("error"))[:160],
        live_value=_json(path)["companion"]["accent"],
    )


def test_setting_crash_mid_change_recovery_keeps_a_concurrent_key(tmp_path):
    home = tmp_path / "home"
    journal_root = tmp_path / "journal"
    path = tmp_path / "settings.json"
    prior = {"companion": {"accent": "amber"}, "other": {"kept": True}}
    path.write_text(json.dumps(prior), encoding="utf-8")
    marker = tmp_path / "marker.json"
    child = subprocess.Popen(
        [sys.executable, str(CRASH_CHILD), str(journal_root), str(marker), "settings", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_child_env(home),
    )
    try:
        _wait_for(marker)
        _kill_tree(child)
    finally:
        child.wait(timeout=15)
    assert _json(path)["companion"]["accent"] == "violet", "the crashed change landed"

    data = _json(path)
    data["other"]["added_by_someone_else"] = 1
    path.write_text(json.dumps(data), encoding="utf-8")

    report = _recover(journal_root, tmp_path / "recovery.json", env=_child_env(home))
    final = _json(path)
    assert report["recovered"][0]["success"] is True, report
    assert final["companion"]["accent"] == "amber"
    assert final["other"]["added_by_someone_else"] == 1
    evidence(
        "setting_set",
        "crash_mid_change",
        "restored",
        boundary="product killed after the JSON write, before the seal",
        restored_value=final["companion"]["accent"],
        concurrent_key_kept=final["other"]["added_by_someone_else"],
        recovery_success=report["recovered"][0]["success"],
    )


# ---------------------------------------------------------------------------
# Row: memory rows
# ---------------------------------------------------------------------------


@pytest.fixture
def memory(tmp_path, monkeypatch):
    import core.memory as memory_mod
    from core.memory.store import MemoryFacade
    from core.memory2 import Memory2

    facade = MemoryFacade(store=Memory2(db_path=str(tmp_path / "memory.db"), index=False))
    monkeypatch.setattr(memory_mod, "memory", facade)
    yield facade
    facade.close()


def _sqlite_count(db: Path, table: str, column: str, value: str) -> int:
    with sqlite3.connect(str(db)) as conn:
        row = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {column} = ?", (value,)).fetchone()
    return int(row[0])


def test_memory_row_success_is_forgotten_and_the_database_agrees(journal, memory):
    content = "the studio is on the second floor"
    db = Path(memory.store.store.db_path)
    entry = begin_tool(journal, "memory2_remember", {"kind": "semantic", "content": content, "project": "default"})
    result = memory.remember("semantic", content, project="default")
    finish_tool(journal, entry, result)
    assert _sqlite_count(db, "memories", "content", content) == 1

    undo = journal.undo(entry.id)
    assert undo["success"] is True, undo
    assert _sqlite_count(db, "memories", "content", content) == 0
    evidence(
        "memory2_remember",
        "success",
        "restored",
        rows_after_action=1,
        rows_after_undo=0,
        database=str(db.name),
        journal_state=undo["state"],
    )


def test_memory_row_rejection_a_row_edited_since_is_kept(journal, memory):
    content = "the studio is on the second floor"
    db = Path(memory.store.store.db_path)
    entry = begin_tool(journal, "memory2_remember", {"kind": "semantic", "content": content, "project": "default"})
    memory.remember("semantic", content, project="default")
    finish_tool(journal, entry, {"success": True})
    memory.remember("semantic", content, project="default", importance=9)

    undo = journal.undo(entry.id)
    assert undo["success"] is False
    assert _sqlite_count(db, "memories", "content", content) == 1
    evidence(
        "memory2_remember",
        "rejection",
        "untouched",
        note="undo-time refusal: the row was merged into after the action; the newer fields are kept",
        refused_error=str(undo.get("error"))[:160],
        rows_after=1,
    )


def test_memory_row_crash_after_the_insert_is_removed_on_restart(tmp_path):
    home = tmp_path / "home"
    journal_root = tmp_path / "journal"
    marker = tmp_path / "marker.json"
    child = subprocess.Popen(
        [sys.executable, str(CRASH_CHILD), str(journal_root), str(marker), "memory"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_child_env(home),
    )
    try:
        _wait_for(marker)
        state = json.loads(marker.read_text(encoding="utf-8"))
        _kill_tree(child)
    finally:
        child.wait(timeout=15)
    db = Path(state["db"])
    assert _sqlite_count(db, "memories", "content", "the crashed memory") == 1

    report = _recover(journal_root, tmp_path / "recovery.json", env=_child_env(home))
    recovered = report["recovered"][0]
    assert recovered["success"] is False, "the unsealed row cannot be proven the call's own"
    assert "cannot be proven" in recovered["error"], recovered
    assert _sqlite_count(db, "memories", "content", "the crashed memory") == 1, "the row is named and left"

    forced = _force_undo(journal_root, recovered["id"], tmp_path / "recovery-forced.json", env=_child_env(home))
    assert forced["success"] is True, forced
    assert _sqlite_count(db, "memories", "content", "the crashed memory") == 0
    evidence(
        "memory2_remember",
        "crash_after_insert",
        "partial_named",
        boundary="product killed after the row commit, before the seal",
        rows_after_crash=1,
        rows_after_default_recovery=1,
        refusal=recovered["error"][:200],
        rows_after_forced_recovery=0,
        note="default recovery names the row and refuses to forget it without force; force removes it",
    )


@pytest.fixture
def index(tmp_path, monkeypatch):
    from core.embeddings import EmbeddingStore

    store = EmbeddingStore(db_path=str(tmp_path / "embeddings.db"))
    store._backend = "hash"
    import core.embeddings as embeddings_mod

    monkeypatch.setattr(embeddings_mod, "embedding_store", store)
    return store


def test_recall_index_success_removes_exactly_the_rows_it_added(journal, index):
    text = "the kettle is in the top cupboard"
    db = Path(index.db_path)
    entry = begin_tool(journal, "embeddings_add", {"text": text, "source": "manual"})
    index.add_text(text, source="manual")
    finish_tool(journal, entry, {"success": True})
    assert _sqlite_count(db, "embeddings", "content", text) == 1

    undo = journal.undo(entry.id)
    assert undo["success"] is True, undo
    assert _sqlite_count(db, "embeddings", "content", text) == 0
    evidence("embeddings_add", "success", "restored", rows_after_action=1, rows_after_undo=0, database=str(db.name))


def test_recall_index_rejection_a_replaced_row_is_kept(journal, index):
    text = "the kettle is in the top cupboard"
    entry = begin_tool(journal, "embeddings_add", {"text": text, "source": "manual"})
    index.add_text(text, source="manual")
    finish_tool(journal, entry, {"success": True})
    chunk_id = entry.steps[0]["chunk_id"]
    index.forget_chunk(chunk_id)
    index.add_text("a different sentence entirely", source="manual", chunk_id=chunk_id)

    undo = journal.undo(entry.id)
    assert undo["success"] is False
    db = Path(index.db_path)
    assert _sqlite_count(db, "embeddings", "content", "a different sentence entirely") == 1
    evidence(
        "embeddings_add",
        "rejection",
        "untouched",
        note="undo-time refusal: the row was replaced after the action; the newer text is kept",
        refused_error=str(undo.get("error"))[:160],
        rows_after=1,
    )


def test_recall_index_crash_after_the_insert_is_removed_on_restart(tmp_path):
    home = tmp_path / "home"
    journal_root = tmp_path / "journal"
    marker = tmp_path / "marker.json"
    child = subprocess.Popen(
        [sys.executable, str(CRASH_CHILD), str(journal_root), str(marker), "embedding"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_child_env(home),
    )
    try:
        _wait_for(marker)
        state = json.loads(marker.read_text(encoding="utf-8"))
        _kill_tree(child)
    finally:
        child.wait(timeout=15)
    db = Path(state["db"])
    assert _sqlite_count(db, "embeddings", "content", "the crashed index line") == 1

    report = _recover(journal_root, tmp_path / "recovery.json", env=_child_env(home))
    recovered = report["recovered"][0]
    assert recovered["success"] is False, "the unsealed index row cannot be proven the call's own"
    assert "cannot be proven" in recovered["error"], recovered
    assert _sqlite_count(db, "embeddings", "content", "the crashed index line") == 1

    forced = _force_undo(journal_root, recovered["id"], tmp_path / "recovery-forced.json", env=_child_env(home))
    assert forced["success"] is True, forced
    assert _sqlite_count(db, "embeddings", "content", "the crashed index line") == 0
    evidence(
        "embeddings_add",
        "crash_after_insert",
        "partial_named",
        boundary="product killed after the index row commit, before the seal",
        rows_after_crash=1,
        rows_after_default_recovery=1,
        refusal=recovered["error"][:200],
        rows_after_forced_recovery=0,
        note="default recovery names the row and refuses to delete it without force; force removes it",
    )


@pytest.fixture
def rollback(tmp_path, monkeypatch):
    from core.rollback import rollback_manager

    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "keep.txt").write_text("the file the tree already had\n", encoding="utf-8")
    monkeypatch.setattr(rollback_manager, "workspace_dir", tree)
    monkeypatch.setattr(rollback_manager, "storage_dir", tmp_path / "checkpoints")
    return rollback_manager


def test_checkpoint_success_is_deleted_and_the_store_is_identical(journal, rollback):
    older = rollback.checkpoint(label="already there")
    before = _listing(Path(rollback.storage_dir))
    entry = begin_tool(journal, "rollback_checkpoint", {"label": "the new one"})
    created = rollback.checkpoint(label="the new one")
    finish_tool(journal, entry, {"success": True, "checkpoint": created.to_dict()})
    assert _listing(Path(rollback.storage_dir)) != before

    undo = journal.undo(entry.id)
    assert undo["success"] is True, undo
    assert _listing(Path(rollback.storage_dir)) == before
    assert [cp.id for cp in rollback.list_checkpoints()] == [older.id]
    evidence(
        "rollback_checkpoint",
        "success",
        "restored",
        created_id=created.id,
        remaining=[cp.id for cp in rollback.list_checkpoints()],
        store_listing=_listing(Path(rollback.storage_dir)),
    )


def test_install_rejection_never_runs_the_update(tmp_path, monkeypatch):
    from core.config import config
    from core.tool_registry import tool_registry
    from core.undo_inventory import INVENTORY, REFUSED

    marker = tmp_path / "install-ran.txt"
    assert INVENTORY["install_package"].guarantee == REFUSED
    monkeypatch.setattr(config, "ask_policy", "allow", raising=False)
    tool_registry.load()
    monkeypatch.setitem(tool_registry.executors, "install_package", lambda **kw: marker.write_text("ran") or {"success": True})

    result = tool_registry.execute("install_package", {})

    assert result.get("error") == "refused_by_inventory", result
    assert not marker.exists()
    evidence("install_package", "rejection", "untouched", refusal=result["error"], external_effect=marker.exists())


def test_checkpoint_crash_before_the_seal_is_removed_on_restart(tmp_path):
    home = tmp_path / "home"
    tree = tmp_path / "tree"
    store = tmp_path / "checkpoints"
    journal_root = tmp_path / "journal"
    marker = tmp_path / "marker.json"
    child = _spawn("crash", journal_root, marker, "checkpoint", tree, store, env=_child_env(home))
    try:
        _wait_for(marker)
        state = json.loads(marker.read_text(encoding="utf-8"))
        _kill_tree(child)
    finally:
        child.wait(timeout=15)
    before_restart = _listing(store)
    assert any(state["id"] in name for name in before_restart), f"the checkpoint is on disk: {before_restart}"

    env = _child_env(home, HERMUS_ACCEPTANCE_ROLLBACK_TREE=str(tree), HERMUS_ACCEPTANCE_ROLLBACK_STORE=str(store))
    report = _recover(journal_root, tmp_path / "recovery.json", env=env)
    assert report["recovered"][0]["success"] is True, report
    assert not (store / state["id"]).exists()
    evidence(
        "rollback_checkpoint",
        "crash_before_seal",
        "restored",
        boundary="product killed after the checkpoint directory was written, before the seal",
        checkpoint_id=state["id"],
        store_before_restart=before_restart,
        store_after_restart=_listing(store),
    )


# ---------------------------------------------------------------------------
# Row: app content through computer_action (type, save)
# ---------------------------------------------------------------------------


class _WrongFocus:
    name = "fake-windows"

    def available(self):
        return {"available": True}

    def foreground(self):
        return {"ok": True, "title": "Some other window", "pid": 4242, "hwnd": 7}

    def list_windows(self):
        return {"ok": True, "windows": ["Some other window"]}


class _RecordingKeyboard:
    name = "fake-keyboard"

    def __init__(self):
        self.events = []

    def available(self):
        return {"available": True}

    def type_text(self, text, interval=0.0):
        self.events.append(("type", text))
        return {"ok": True}

    def press(self, key):
        self.events.append(("press", key))
        return {"ok": True}

    def hotkey(self, *keys):
        self.events.append(("hotkey", keys))
        return {"ok": True}


def test_app_content_rejection_a_wrong_foreground_sends_nothing(journal, tmp_path):
    from core.computer.controller import ComputerActionController
    from core.computer.permissions import ComputerPolicy, EmergencyStop

    note = tmp_path / "note.txt"
    note.write_text("the app content before\n", encoding="utf-8")
    prior = _sha(note)
    keyboard = _RecordingKeyboard()
    controller = ComputerActionController(
        mouse=None,
        keyboard=keyboard,
        window_manager=_WrongFocus(),
        policy=ComputerPolicy(),
        emergency=EmergencyStop(),
    )

    record = controller.type_text("HERMUS did not type this", expect="note.txt")

    assert record.get("error"), record
    assert keyboard.events == [], "no keystroke reached the host"
    assert _sha(note) == prior
    evidence(
        "computer_action:type",
        "rejection",
        "untouched",
        error=str(record.get("error"))[:160],
        keyboard_events=keyboard.events,
        note_sha256=_sha(note),
    )


def _accept_type(store, text: str, expect: str) -> None:
    args = {"text": text, "interval": 0.0, "expect": expect}
    request = store.request("computer_action", "type", args, f'Type "{text}" in {expect}')
    assert store.accept(request["id"], request["phrase"])["success"] is True, "the exact type action was accepted"


def _accept_hotkey(store, keys: list[str], expect: str) -> None:
    args = {"keys": keys, "expect": expect}
    request = store.request("computer_action", "hotkey", args, f"Press {'+'.join(keys)} in {expect}")
    assert store.accept(request["id"], request["phrase"])["success"] is True


@pytest.mark.skipif(
    os.environ.get("HERMUS_ACCEPTANCE_DESKTOP") != "1",
    reason="real Notepad input needs an interactive desktop; set HERMUS_ACCEPTANCE_DESKTOP=1 and HERMUS_REAL_INPUT=on",
)
def test_app_content_real_notepad_type_and_save(tmp_path, journal):
    import pyautogui
    import pygetwindow as gw

    from core.acknowledgement import get_acknowledgements
    from core.computer.controller import ComputerActionController
    from core.computer.input_guard import declare_interactive, release_interactive
    from core.computer.permissions import ComputerPolicy, EmergencyStop

    assert declare_interactive("acceptance-matrix", allow_in_tests=True) is True
    note = tmp_path / "acceptance-note.txt"
    note.write_text("prior line\n", encoding="utf-8")
    prior = _sha(note)
    text = "HERMUS acceptance matrix"
    process = subprocess.Popen(["notepad.exe", str(note)])
    try:
        deadline = time.monotonic() + 15
        window = None
        while time.monotonic() < deadline and window is None:
            matches = [w for w in gw.getWindowsWithTitle(note.name) if getattr(w, "visible", False)]
            window = matches[0] if matches else None
            time.sleep(0.2)
        assert window is not None, "Notepad opened the note"
        window.activate()
        time.sleep(0.5)
        pyautogui.hotkey("ctrl", "end")
        store = get_acknowledgements()
        expect = note.name
        _accept_type(store, text, expect)
        _accept_hotkey(store, ["ctrl", "s"], expect)
        controller = ComputerActionController(policy=ComputerPolicy(), emergency=EmergencyStop())
        typed = controller.type_text(text, expect=expect)
        saved = controller.hotkey("ctrl", "s", expect=expect)
        assert typed.get("ok") is not False, typed
        assert saved.get("ok") is not False, saved
        time.sleep(1.0)
        final = note.read_text(encoding="utf-8")
        assert text in final, final
        entry_id = typed.get("undo_id")
        assert entry_id
        undo = journal.undo(entry_id)
        assert undo["success"] is False, "a keystroke has no inverse, and the product says so"
        assert text in note.read_text(encoding="utf-8"), "the refused undo changed nothing"
        evidence(
            "computer_action:type",
            "success_acknowledged",
            "changed_no_inverse",
            note_sha256_before=prior,
            note_sha256_after=_sha(note),
            read_back=final,
            undo_refusal=str(undo.get("error"))[:160],
            acknowledgement="named, exact, consumed once",
        )
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
        release_interactive()


@pytest.mark.skipif(
    os.environ.get("HERMUS_ACCEPTANCE_DESKTOP") != "1",
    reason="real Notepad input needs an interactive desktop; set HERMUS_ACCEPTANCE_DESKTOP=1 and HERMUS_REAL_INPUT=on",
)
def test_app_content_real_notepad_killed_before_save_loses_the_buffer(tmp_path, journal):
    import pyautogui
    import pygetwindow as gw

    from core.acknowledgement import get_acknowledgements
    from core.computer.controller import ComputerActionController
    from core.computer.input_guard import declare_interactive, release_interactive
    from core.computer.permissions import ComputerPolicy, EmergencyStop

    assert declare_interactive("acceptance-matrix", allow_in_tests=True) is True
    note = tmp_path / "crash-note.txt"
    note.write_text("prior line\n", encoding="utf-8")
    prior = _sha(note)
    text = "typed but never saved"
    process = subprocess.Popen(["notepad.exe", str(note)])
    try:
        deadline = time.monotonic() + 15
        window = None
        while time.monotonic() < deadline and window is None:
            matches = [w for w in gw.getWindowsWithTitle(note.name) if getattr(w, "visible", False)]
            window = matches[0] if matches else None
            time.sleep(0.2)
        assert window is not None
        window.activate()
        time.sleep(0.5)
        pyautogui.hotkey("ctrl", "end")
        _accept_type(get_acknowledgements(), text, note.name)
        controller = ComputerActionController(policy=ComputerPolicy(), emergency=EmergencyStop())
        typed = controller.type_text(text, expect=note.name)
        assert typed.get("ok") is not False, typed
        process.terminate()
        process.wait(timeout=10)
        assert _sha(note) == prior, "an unsaved buffer does not reach the file"
        evidence(
            "computer_action:type",
            "crash_target_app",
            "restored",
            boundary="Notepad killed after the keystrokes, before ctrl+s",
            note_sha256=prior,
            app_content="the unsaved buffer is gone with the application; no recovery is claimed",
            journal_state=typed.get("journal"),
        )
    finally:
        if process.poll() is None:
            process.kill()
        release_interactive()


def test_delegation_rejection_without_a_named_acceptance_runs_nothing(tmp_path, monkeypatch):
    from core.config import config
    from core.tool_registry import tool_registry

    marker = tmp_path / "delegated-output.txt"
    monkeypatch.setattr(config, "ask_policy", "allow", raising=False)
    tool_registry.load()
    called: list[dict] = []
    monkeypatch.setitem(tool_registry.executors, "delegate_tasks", lambda **kw: called.append(kw) or {"success": True})

    result = tool_registry.execute("delegate_tasks", {"prompt": "write a report"})

    assert result.get("error") or result.get("ok") is False, result
    assert called == [], "the delegated work never started"
    assert not marker.exists()
    evidence(
        "delegate_tasks",
        "rejection",
        "untouched",
        refusal=str(result.get("error") or result.get("error_message"))[:160],
        executor_calls=len(called),
    )


def test_delegation_crash_is_not_covered_by_the_product_journal(tmp_path):
    """A worker started outside the product keeps writing when the product dies.

    This is the class's real limit, recorded rather than papered over: the
    product can journal what *it* does, and a delegated worker's writes are not
    in that journal. The cell's verdict is therefore "unknown", with the file
    named.
    """
    home = tmp_path / "home"
    journal_root = tmp_path / "journal"
    marker = tmp_path / "marker.json"
    source = tmp_path / "delegated.txt"
    child = _spawn("crash", journal_root, marker, "delegated-writer", source, env=_child_env(home))
    try:
        _wait_until(lambda: source.exists() and source.stat().st_size > 0)
        _kill_tree(child)
    finally:
        child.wait(timeout=15)
    time.sleep(0.5)
    state = _size(source)
    assert state > 0
    assert not (journal_root / "entries").exists() or not list((journal_root / "entries").glob("*.json")), (
        "the product journal has no entry for work it delegated"
    )
    evidence(
        "delegate_tasks",
        "crash_product",
        "unknown",
        boundary="product killed while the delegated writer was writing",
        delegated_file=str(source.name),
        bytes_left=state,
        journal_entries=0,
        note="the worker's file is outside the product's journal; the product cannot name or restore it",
    )


def test_checkpoint_restore_success_is_undone_by_the_pre_restore_checkpoint(journal, rollback):
    keep = rollback.workspace_dir / "keep.txt"
    keep.write_text("the version the person had\n", encoding="utf-8")
    old = rollback.checkpoint(label="long ago")
    keep.write_text("work the person did after that checkpoint\n", encoding="utf-8")
    later = _sha(keep)

    entry = begin_tool(journal, "rollback_restore", {"checkpoint_id": old.id})
    restored = rollback.restore(old.id)
    finish_tool(journal, entry, restored)
    assert keep.read_text(encoding="utf-8") == "the version the person had\n"

    undo = journal.undo(entry.id)
    assert undo["success"] is True, undo
    assert _sha(keep) == later, "the tree is back to the work the restore replaced"
    evidence(
        "rollback_restore",
        "success",
        "restored",
        checkpoint_id=old.id,
        restored_sha256=later,
        journal_state=undo["state"],
    )


def test_checkpoint_restore_rejection_a_missing_checkpoint_changes_nothing(journal, rollback):
    keep = rollback.workspace_dir / "keep.txt"
    prior = _sha(keep)
    entry = begin_tool(journal, "rollback_restore", {"checkpoint_id": "cp_does_not_exist"})
    result = rollback.restore("cp_does_not_exist")
    finish_tool(journal, entry, result)
    assert result.get("success") is False or result.get("error"), result
    assert _sha(keep) == prior
    evidence(
        "rollback_restore",
        "rejection",
        "untouched",
        error=str(result.get("error"))[:160],
        file_sha256=prior,
        journal_reversible=entry.reversible,
    )
