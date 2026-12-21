"""Undo as a guarantee, driven through the real tool path, against the five failures.

Each test performs a real mutation — through ``core.tools.ToolGateway``, or
through ``core.undo.journaled_tool_call``, the same seam the gateway uses — then
takes it back and asserts the only two outcomes the product is allowed to
produce:

* the machine is byte-identical to before, or
* the product says plainly and specifically what it could not restore and why.

Never a silent partial. The five shapes:

1. an action that partially succeeds (three of five files renamed, then a failure)
2. an action that succeeds but reports an error (the file changed, the tool crashed)
3. the process dies halfway through an action, leaving only the journal
4. the file changed externally after the action, before the undo
5. the rollback itself fails halfway
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from core import undo as undo_mod
from core.undo import PARTIAL, UNDONE, UndoJournal

CHILD = Path(__file__).with_name("_undo_crash_child.py")


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def journal(tmp_path, monkeypatch):
    store = UndoJournal(tmp_path / "journal")
    monkeypatch.setattr(undo_mod, "_journal", store)
    return store


@pytest.fixture
def permissions(tmp_path, monkeypatch):
    import core.permissions as perms

    manager = perms.PermissionManager(
        overrides_path=tmp_path / "permissions.json",
        approvals_path=tmp_path / "grants.json",
    )
    monkeypatch.setattr(perms, "permission_manager", manager)
    return manager


@pytest.fixture
def registry(journal, permissions):
    from core.tool_registry import tool_registry

    tool_registry.load(force=True)
    return tool_registry


@pytest.fixture
def gateway(registry):
    """The canonical invocation path: ToolGateway over the real registry."""
    from core.tools.gateway import ToolGateway

    return ToolGateway(registry)


@pytest.fixture
def repo(tmp_path):
    """A git work tree with five committed files."""
    if shutil.which("git") is None:
        pytest.skip("git not available")
    root = tmp_path / "repo"
    root.mkdir()
    for index in range(5):
        (root / f"f{index}.txt").write_bytes(f"original {index}\n".encode())
    for args in (
        ("init", "-q"),
        ("config", "user.email", "t@example.test"),
        ("config", "user.name", "Test"),
        ("add", "."),
        ("commit", "-qm", "init"),
    ):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    return root


def sha(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def tree(root: Path) -> dict[str, str | None]:
    """Every file under ``root`` with its sha256 — the before/after evidence."""
    out: dict[str, str | None] = {}
    for path in sorted(root.rglob("*")):
        if ".git" in path.parts:
            continue
        if path.is_file():
            out[str(path.relative_to(root))] = sha(path)
        elif path.is_dir():
            out[str(path.relative_to(root)) + "/"] = None
    return out


def last_state(journal: UndoJournal) -> str:
    entries = journal.list(1)
    assert entries, "the action was not journaled at all"
    return entries[0]["state"]


def run_child_and_kill(journal_root: Path, workdir: Path, mode: str, tmp_path: Path) -> int:
    """Run the crash child, wait until it is mid-action, then kill it outright."""
    marker = tmp_path / f"marker-{mode}"
    home = tmp_path / "child-home"
    home.mkdir(exist_ok=True)
    child = subprocess.Popen(  # noqa: S603 - our own script, our own args
        [sys.executable, str(CHILD), str(journal_root), str(workdir), str(marker), mode],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={
            **os.environ,
            "ROVER_NO_DOTENV": "1",
            "ROVER_HOME": str(home),
            "ROVER_DATA_DIR": str(home / "data"),
        },
    )
    deadline = time.time() + 120
    try:
        while not marker.exists():
            if child.poll() is not None:
                _, err = child.communicate(timeout=30)
                pytest.fail(f"the child exited before the kill: {err.decode('utf-8', 'replace')[-800:]}")
            if time.time() > deadline:
                pytest.fail("the child never reached the action")
            time.sleep(0.05)
    finally:
        child.kill()
        child.wait(timeout=60)
    assert child.returncode != 0, "the child was killed, so its exit code must not be a clean success"
    return child.returncode


# ---------------------------------------------------------------------------
# 1. An action that partially succeeds
# ---------------------------------------------------------------------------


def test_three_of_five_renames_then_a_failure_is_still_undoable(gateway, journal, repo):
    before = tree(repo)
    def rename(src: str, dst: str) -> str:
        return f"move /Y {src} {dst} >nul" if sys.platform == "win32" else f"mv {src} {dst}"

    command = " && ".join(
        [rename(f"f{i}.txt", f"g{i}.txt") for i in range(3)]
        + [rename("missing.txt", "g3.txt"), rename("f4.txt", "g4.txt")]
    )

    result = gateway.execute("shell_execute", {"command": command, "cwd": str(repo), "sandbox": "off"})

    assert result.ok is False, "the command must report the failure the person would see"
    assert (repo / "g0.txt").exists() and (repo / "f0.txt").exists() is False, "the action must really have moved files"
    assert tree(repo) != before

    entry = journal.last()
    assert entry is not None, "a failed action that changed files must still be the newest undoable entry"
    assert entry.state == PARTIAL
    assert entry.reversible is True
    assert entry.steps, "a partial action must journal an inverse, not an empty claim"
    assert "exit code 1" in entry.error, "the failure that stopped the batch must be recorded"

    undone = journal.undo_last()

    assert undone["success"] is True, undone
    assert undone["unrestored"] == []
    assert tree(repo) == before, "three renamed files must be put back, byte for byte"


def test_a_first_step_that_fails_before_changing_anything_is_reported_as_a_failure(registry, journal, repo):
    before = tree(repo)

    move_missing = "move /Y absent.txt gone.txt >nul" if sys.platform == "win32" else "mv absent.txt gone.txt"
    result = registry.execute("shell_execute", {"command": move_missing, "cwd": str(repo), "sandbox": "off"})

    assert result.get("success") is False
    entry = journal.get(journal.list(1)[0]["id"])
    assert entry.state == "failed", "an action that changed nothing is failed, not partial"
    assert tree(repo) == before


# ---------------------------------------------------------------------------
# 2. An action that succeeds but reports an error
# ---------------------------------------------------------------------------


def test_a_write_that_reports_an_error_after_changing_the_file_is_still_undoable(gateway, registry, journal, tmp_path):
    target = tmp_path / "late.txt"
    prior = b"prior bytes the person expects back\n"
    target.write_bytes(prior)

    def crash_after_writing(path: str, content: str) -> dict:
        Path(path).write_text(content, encoding="utf-8")
        raise RuntimeError("the tool crashed after the write")

    registry.register("file_write", crash_after_writing)

    result = gateway.execute("file_write", {"path": str(target), "content": "written, then the tool died"})

    assert result.ok is False, "the person is told the action failed"
    assert target.read_bytes() != prior, "but the file really did change"

    entry = journal.last()
    assert entry is not None
    assert entry.state == PARTIAL
    assert "crashed after the write" in entry.error

    undone = journal.undo_last()

    assert undone["success"] is True, undone
    assert target.read_bytes() == prior


def test_a_write_that_reports_an_error_without_changing_anything_is_not_claimed_as_undoable(gateway, registry, journal, tmp_path):
    target = tmp_path / "untouched.txt"

    def fail_before_writing(path: str, content: str) -> dict:
        raise RuntimeError("refused before touching the file")

    registry.register("file_write", fail_before_writing)

    gateway.execute("file_write", {"path": str(target), "content": "never written"})

    entries = journal.list(1)
    assert entries and entries[0]["state"] == "failed", "an action that changed nothing is failed, not undoable"
    assert not target.exists()
    assert journal.undo_last()["success"] is False
    assert "nothing to undo" in journal.undo_last()["error"]


# ---------------------------------------------------------------------------
# 3. The process dies halfway through an action
# ---------------------------------------------------------------------------


def test_a_killed_process_leaves_a_journal_the_next_run_recovers(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    target = work / "half.txt"
    prior = b"ORIGINAL - the person's own bytes\n"
    target.write_bytes(prior)
    journal_root = tmp_path / "journal"

    run_child_and_kill(journal_root, work, "write", tmp_path)

    partial = target.read_bytes()
    assert partial != prior and len(partial) < 500, "the child must have been killed mid-write"

    revived = UndoJournal(journal_root)
    pending = revived.pending()
    assert len(pending) == 1, "the journal written before the action must survive the kill"
    assert revived.is_orphaned(pending[0]), "the process that wrote it is gone"

    report = revived.recover()

    assert report["success"] is True, report
    assert report["count"] == 1
    assert target.read_bytes() == prior, "the interrupted write is taken back byte for byte"
    assert revived.get(pending[0].id).state == UNDONE


def test_a_killed_shell_command_is_recovered_from_its_journaled_pre_state(tmp_path, repo):
    before = tree(repo)
    journal_root = tmp_path / "journal"

    run_child_and_kill(journal_root, repo, "shell", tmp_path)

    assert (repo / "g0.txt").exists() and (repo / "f3.txt").exists(), "the command was killed with three of five done"
    assert tree(repo) != before

    revived = UndoJournal(journal_root)
    pending = revived.pending()
    assert len(pending) == 1
    assert pending[0].meta.get("git_pre"), "the pre-state was written before the command, which is why this works"

    refused = revived.recover()

    assert refused["success"] is False, "the files it cannot attribute are named, never deleted blind"
    assert {Path(item["path"]).name for item in refused["recovered"][0]["unrestored"]} == {"g0.txt", "g1.txt", "g2.txt"}
    assert (repo / "g0.txt").exists()

    forced = revived.undo(refused["recovered"][0]["id"], force=True)

    assert forced["success"] is True, forced
    assert tree(repo) == before, "every renamed file is back where it was"
    preserved = {Path(item["path"]).name: item["undo_id"] for item in forced["preserved"]}
    assert set(preserved) == {"g0.txt", "g1.txt", "g2.txt"}, "what was removed is saved, not lost"

    back = revived.undo(preserved["g0.txt"])

    assert back["success"] is True, back
    assert (repo / "g0.txt").read_bytes() == b"original 0\n", "one more undo returns the displaced bytes"


def test_recovery_leaves_a_live_action_alone(journal, tmp_path):
    """An entry whose process is still running is not 'crashed' — it is in progress."""
    target = tmp_path / "in-flight.txt"
    entry = journal.begin(
        tool="file_write",
        kind="file_write",
        description="write in-flight.txt",
        targets=[str(target)],
        steps=[{"op": "remove_file", "path": str(target), "verify": str(target)}],
    )
    target.write_text("the action is still running", encoding="utf-8")

    assert journal.is_orphaned(entry) is False
    refused = journal.undo(entry.id)
    assert refused["success"] is False
    assert refused.get("running") is True
    assert "still running" in refused["error"]

    report = journal.recover()
    assert report["recovered"] == []
    assert report["skipped"] and "live process" in report["skipped"][0]["reason"]
    assert target.exists()


# ---------------------------------------------------------------------------
# 4. The file changed externally, after the action
# ---------------------------------------------------------------------------


def test_an_externally_changed_file_is_refused_by_name_and_kept(gateway, journal, tmp_path):
    target = tmp_path / "shared.txt"
    target.write_bytes(b"v1")
    assert gateway.execute("file_write", {"path": str(target), "content": "v2"}).ok is True

    target.write_bytes(b"v3 - a person edited this afterwards")

    refused = journal.undo_last()

    assert refused["success"] is False
    assert str(target) in " ".join(item["path"] for item in refused["unrestored"]), "the refusal must name the file"
    message = refused["error"]
    assert "changed after the action" in message
    assert "left it untouched" in message
    assert "force" in message, "the message tells the person how to override it"
    assert target.read_bytes() == b"v3 - a person edited this afterwards", "the newer edit is never overwritten silently"

    forced = journal.undo_last(force=True)

    assert forced["success"] is True, forced
    assert target.read_bytes() == b"v1"


def test_one_externally_changed_file_does_not_leave_the_rest_silently_undone(gateway, journal, repo):
    before = tree(repo)
    command = "echo one> f0.txt && echo two> f1.txt"
    assert gateway.execute("shell_execute", {"command": command, "cwd": str(repo), "sandbox": "off"}).ok is True

    (repo / "f1.txt").write_bytes(b"the person's newer f1\n")

    refused = journal.undo_last()

    assert refused["success"] is False
    unrestored = [item["path"] for item in refused["unrestored"]]
    assert len(unrestored) == 1 and "f1.txt" in unrestored[0], refused
    assert (repo / "f0.txt").read_bytes() == b"original 0\n", "the restorable file is restored, not abandoned"
    assert (repo / "f1.txt").read_bytes() == b"the person's newer f1\n"
    assert refused["remaining"] == 1

    (repo / "f1.txt").unlink()
    resumed = journal.undo_last()

    assert resumed["success"] is True, resumed
    assert (repo / "f1.txt").read_bytes() == b"original 1\n"
    assert tree(repo) == before


# ---------------------------------------------------------------------------
# 5. The rollback itself fails halfway
# ---------------------------------------------------------------------------


def _sabotage(directory: Path) -> Path:
    """Replace a directory with a file of the same name, so a write into it fails.

    The directory's contents are parked outside the work tree so the comparison
    after the resume measures only what the rollback did.
    """
    aside = directory.parent.parent / (directory.name + "-aside")
    directory.rename(aside)
    directory.write_bytes(b"a file where the directory used to be")
    return aside


def test_a_rollback_that_fails_halfway_leaves_a_resumable_journal(gateway, journal, repo):
    before = tree(repo)
    for name in ("d", "e"):
        (repo / name).mkdir()
        (repo / name / "note.txt").write_bytes(f"{name} original\n".encode())
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "two dirs"], check=True, capture_output=True)
    before = tree(repo)

    command = "echo changed> d/note.txt && echo changed> e/note.txt"
    assert gateway.execute("shell_execute", {"command": command, "cwd": str(repo), "sandbox": "off"}).ok is True
    entry_id = journal.list(1)[0]["id"]

    entry = journal.get(entry_id)
    d_step = next(step for step in entry.steps if str(step.get("path", "")).endswith("note.txt") and "d" in step["path"])
    e_step = next(step for step in entry.steps if str(step.get("path", "")).endswith("note.txt") and "e" in step["path"])

    # Make the rollback fail for one of the two files only: steps run newest
    # first, so whichever comes first must land and the other must fail.
    failing = d_step if entry.steps.index(d_step) > entry.steps.index(e_step) else e_step
    failing_dir = Path(failing["path"]).parent
    _sabotage(failing_dir)

    failed = journal.undo(entry_id)

    assert failed["success"] is False
    assert failed["unrestored"], "the product must name what it could not restore"
    assert failed["remaining"] == 1
    assert failed["steps"] and sum(1 for step in failed["steps"] if step["ok"]) == 1

    survived = journal.get(entry_id)
    assert survived.state != UNDONE, "a half-done rollback is not reported as done"
    assert survived.steps_remaining() == 1, "the journal records which step is still owed"
    blobs = [step["blob"] for step in survived.steps if step.get("blob")]
    assert blobs and all((journal.blobs_dir / digest).exists() for digest in blobs), "no blob was spent"
    assert journal._entry_path(entry_id).exists()

    # The repair a person would make: put the directory back.
    failing_dir.unlink()
    failing_dir.mkdir()

    resumed = journal.undo(entry_id)

    assert resumed["success"] is True, resumed
    assert resumed["unrestored"] == []
    assert tree(repo) == before, "once the cause is repaired the rollback finishes byte for byte"
    assert journal.get(entry_id).state == UNDONE


def test_a_second_undo_attempt_does_not_accuse_a_file_it_already_restored(gateway, journal, repo, monkeypatch, tmp_path):
    """Resuming must not read its own earlier work as an external change."""
    before = tree(repo)
    command = "echo one> f0.txt && echo two> f1.txt"
    assert gateway.execute("shell_execute", {"command": command, "cwd": str(repo), "sandbox": "off"}).ok is True
    entry_id = journal.list(1)[0]["id"]

    real_apply = UndoJournal._apply_step
    calls = {"n": 0}

    def flaky(self, step, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"op": step.get("op"), "path": step.get("path"), "ok": False, "error": "the disk went away mid-rollback"}
        return real_apply(self, step, **kwargs)

    monkeypatch.setattr(UndoJournal, "_apply_step", flaky)
    first = journal.undo(entry_id)
    assert first["success"] is False

    monkeypatch.setattr(UndoJournal, "_apply_step", real_apply)
    second = journal.undo(entry_id)

    assert second["success"] is True, second
    assert "changed after the action" not in second.get("error", "")
    assert tree(repo) == before


# ---------------------------------------------------------------------------
# The report the person reads
# ---------------------------------------------------------------------------


def test_the_undo_report_names_every_path_and_its_reason(gateway, journal, repo, tmp_path):
    assert gateway.execute("file_write", {"path": str(tmp_path / "kept.txt"), "content": "v2"}).ok is True
    entry_id = journal.list(1)[0]["id"]
    (tmp_path / "kept.txt").write_bytes(b"someone else's bytes")

    report = journal.undo(entry_id)

    assert report["success"] is False
    item = report["unrestored"][0]
    assert Path(item["path"]) == tmp_path / "kept.txt"
    assert item["reason"], "a refusal without a reason is not a report"
    assert report["remaining"] == 1


def test_recovery_removes_a_file_the_interrupted_action_was_creating(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    journal_root = tmp_path / "journal"

    run_child_and_kill(journal_root, work, "write_new", tmp_path)

    created = work / "fresh.txt"
    assert created.exists() and len(created.read_bytes()) < 500

    revived = UndoJournal(journal_root)
    report = revived.recover()

    assert report["success"] is True, report
    assert not created.exists(), "a file the interrupted action created is removed"


def test_recovery_never_deletes_a_file_that_is_not_the_interrupted_action_s(tmp_path):
    """The proof is the intended bytes: a different file at the same path is not ours."""
    work = tmp_path / "work"
    work.mkdir()
    journal_root = tmp_path / "journal"
    marker = tmp_path / "marker-write_new"
    home = tmp_path / "child-home"
    home.mkdir(exist_ok=True)

    child = subprocess.Popen(  # noqa: S603 - our own script, our own args
        [sys.executable, str(CHILD), str(journal_root), str(work), str(marker), "write_new"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**os.environ, "ROVER_NO_DOTENV": "1", "ROVER_HOME": str(home), "ROVER_DATA_DIR": str(home / "data")},
    )
    deadline = time.time() + 120
    try:
        while not marker.exists():
            if child.poll() is not None:
                _, err = child.communicate(timeout=30)
                pytest.fail(f"the child exited before the kill: {err.decode('utf-8', 'replace')[-800:]}")
            if time.time() > deadline:
                pytest.fail("the child never reached the action")
            time.sleep(0.05)
    finally:
        child.kill()
        child.wait(timeout=60)

    created = work / "fresh.txt"
    assert created.exists()
    created.write_bytes(b"a different file a person put here")

    revived = UndoJournal(journal_root)
    report = revived.recover()

    assert report["success"] is False
    assert report["recovered"][0]["unrestored"], "the product must say it could not restore this"
    assert "not the file the interrupted action would have written" in report["recovered"][0]["unrestored"][0]["reason"]
    assert created.read_bytes() == b"a different file a person put here"

    # A refusal must not become permission on the next attempt: the same entry,
    # now ``partial``, still owns a file this action never wrote.
    entry_id = revived.pending()[0].id if revived.pending() else report["recovered"][0]["id"]
    again = revived.undo(entry_id)
    assert again["success"] is False, "a plain undo must repeat the refusal, not delete the file"
    assert created.read_bytes() == b"a different file a person put here"
    assert revived.undo_last()["success"] is False, "undo_last must not fall back to a destructive retry"

    forced = revived.undo(entry_id, force=True)
    assert forced["success"] is True, forced
    assert not created.exists(), "force is the only way through a refusal"


def test_recovery_does_not_overwrite_an_edit_made_after_the_crash(tmp_path):
    """A crash mid-overwrite, then a person's edit: recovery refuses, and says so."""
    work = tmp_path / "work"
    work.mkdir()
    target = work / "half.txt"
    prior = b"ORIGINAL - the person's own bytes\n"
    target.write_bytes(prior)
    journal_root = tmp_path / "journal"

    run_child_and_kill(journal_root, work, "write", tmp_path)
    target.write_bytes(b"an edit the person made after the crash")

    revived = UndoJournal(journal_root)
    report = revived.recover()

    assert report["success"] is False
    assert "cannot be shown to have written" in report["recovered"][0]["unrestored"][0]["reason"]
    assert target.read_bytes() == b"an edit the person made after the crash", "the newer bytes are never overwritten"

    entry_id = report["recovered"][0]["id"]
    forced = revived.undo(entry_id, force=True)

    assert forced["success"] is True, forced
    assert target.read_bytes() == prior
    assert forced["preserved"], "the person's edit is journaled before it is displaced"

    back = revived.undo(forced["preserved"][0]["undo_id"])

    assert back["success"] is True, back
    assert target.read_bytes() == b"an edit the person made after the crash"


def test_shell_recovery_keeps_a_file_the_person_created_after_the_crash(tmp_path, repo):
    before = tree(repo)
    journal_root = tmp_path / "journal"

    run_child_and_kill(journal_root, repo, "shell", tmp_path)
    later = repo / "notes-from-the-person.txt"
    later.write_bytes(b"written after the crash, by hand")

    revived = UndoJournal(journal_root)
    report = revived.recover()

    assert report["success"] is False, "the product must report every file it could not attribute"
    names = {Path(item["path"]).name for item in report["recovered"][0]["unrestored"]}
    assert "notes-from-the-person.txt" in names
    assert later.read_bytes() == b"written after the crash, by hand", "nothing is deleted on a guess"
    assert (repo / "g0.txt").exists(), "and nothing else is touched either"

    entry_id = report["recovered"][0]["id"]
    forced = revived.undo(entry_id, force=True)

    assert forced["success"] is True, forced
    assert tree(repo) == before, "with force the pre-crash tree comes back exactly"
    preserved = {Path(item["path"]).name: item["undo_id"] for item in forced["preserved"]}
    assert "notes-from-the-person.txt" in preserved, "the person's file is journaled before it is displaced"

    back = revived.undo(preserved["notes-from-the-person.txt"])

    assert back["success"] is True, back
    assert later.read_bytes() == b"written after the crash, by hand"


def test_the_partial_write_proof_is_exact_beyond_its_first_bytes(journal, tmp_path):
    """A file that merely shares a prefix is not this action's file."""
    target = tmp_path / "grow.txt"
    intended = b"".join(b"line %03d of the intended file\n" % index for index in range(40))
    entry = undo_mod.begin_tool(journal, "file_write", {"path": str(target), "content": intended.decode()})
    entry.meta["owner"] = {"pid": 999_999_999, "token": "gone", "host": __import__("socket").gethostname()}
    journal._write(entry)

    lookalike = intended[:400] + b"but a different remainder written by someone else\n"
    target.write_bytes(lookalike)

    refused = journal.undo(entry.id)
    assert refused["success"] is False
    assert target.read_bytes() == lookalike

    target.write_bytes(intended[:400])
    resumed = journal.undo(entry.id)
    assert resumed["success"] is True, resumed
    assert not target.exists()


def test_an_unrebuildable_inverse_is_reported_not_reported_as_undone(tmp_path, repo, journal):
    """A crashed command whose pre-state can no longer be read must not look undone."""
    import socket

    pre = undo_mod.capture_git_pre_state(journal, repo)
    assert pre and not pre.get("error")
    entry = journal.begin(
        tool="shell_execute",
        kind="shell",
        description="a command that moved HEAD before it died",
        targets=[str(repo)],
        meta={"git_pre": pre, "cwd": str(repo), "owner": {"pid": 999_999_999, "token": "gone", "host": socket.gethostname()}},
        reversible=True,
        deferred_steps=True,
    )
    (repo / "after.txt").write_bytes(b"committed after the crash\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "after"], check=True, capture_output=True)

    report = journal.recover()

    assert report["success"] is False
    assert "HEAD moved" in report["recovered"][0]["error"]
    survived = journal.get(entry.id)
    assert survived.state == "not_reversible", "an inverse that cannot be built is declared, not claimed"
    assert report["recovered"][0]["success"] is False


def test_undo_last_returns_the_newest_action_even_when_it_cannot_be_undone(gateway, journal, tmp_path):
    kept = tmp_path / "earlier-write.txt"
    assert gateway.execute("file_write", {"path": str(kept), "content": "v1"}).ok is True

    outside = tmp_path / "plain"
    outside.mkdir()
    assert gateway.execute("shell_execute", {"command": "echo hi > out.txt", "cwd": str(outside), "sandbox": "off"}).ok is True

    result = journal.undo_last()

    assert result["success"] is False
    assert "not reversible" in result["error"], "the newest action's refusal is what the person gets"
    assert kept.read_bytes() == b"v1", "an older, unrelated action is not undone in its place"


def test_a_crashed_shell_edit_of_a_tracked_file_is_recovered_from_its_pre_state(tmp_path, repo):
    """A formatter killed mid-run: its own file is restored, not refused."""
    import socket

    journal_root = tmp_path / "journal"
    journal = UndoJournal(journal_root)
    pre = undo_mod.capture_git_pre_state(journal, repo)
    assert pre and not pre.get("error")
    journal.begin(
        tool="shell_execute",
        kind="shell",
        description="run shell command: sed -i s/original/reformatted/ f0.txt",
        targets=[str(repo)],
        meta={
            "git_pre": pre,
            "cwd": str(repo),
            "command": "sed -i s/original/reformatted/ f0.txt",
            "owner": {"pid": 999_999_999, "token": "gone", "host": socket.gethostname()},
        },
        reversible=True,
        deferred_steps=True,
    )
    (repo / "f0.txt").write_bytes(b"reformatted 0\n")

    refused = journal.recover()

    assert refused["success"] is False, "a shell command's output cannot be proven from its content"
    assert (repo / "f0.txt").read_bytes() == b"reformatted 0\n"

    forced = journal.undo(refused["recovered"][0]["id"], force=True)

    assert forced["success"] is True, forced
    assert (repo / "f0.txt").read_bytes() == b"original 0\n"
    assert forced["preserved"], "the bytes it replaced are journaled first"

    back = journal.undo(forced["preserved"][0]["undo_id"])

    assert back["success"] is True, back
    assert (repo / "f0.txt").read_bytes() == b"reformatted 0\n"


def test_a_crashed_shell_command_does_not_restore_a_file_it_never_named(tmp_path, repo):
    import socket

    journal_root = tmp_path / "journal"
    journal = UndoJournal(journal_root)
    pre = undo_mod.capture_git_pre_state(journal, repo)
    journal.begin(
        tool="shell_execute",
        kind="shell",
        description="run shell command: sed -i s/x/y/ f0.txt",
        targets=[str(repo)],
        meta={
            "git_pre": pre,
            "cwd": str(repo),
            "command": "sed -i s/x/y/ f0.txt",
            "owner": {"pid": 999_999_999, "token": "gone", "host": socket.gethostname()},
        },
        reversible=True,
        deferred_steps=True,
    )
    (repo / "f9.txt").write_bytes(b"an edit nobody can attribute\n")

    report = journal.recover()

    assert report["success"] is False
    assert (repo / "f9.txt").read_bytes() == b"an edit nobody can attribute\n"


def test_a_journal_written_before_the_sealed_flag_keeps_its_old_behaviour(tmp_path, repo):
    """Old entries are sealed by definition: recovery must not re-diff the tree."""
    import json
    import socket

    journal_root = tmp_path / "journal"
    journal = UndoJournal(journal_root)
    pre = undo_mod.capture_git_pre_state(journal, repo)
    legacy = {
        "id": "undo_legacy_noop",
        "created_at": "2026-01-01T00:00:00+00:00",
        "tool": "shell_execute",
        "kind": "shell",
        "description": "run shell command: ls",
        "targets": [str(repo)],
        "reversible": True,
        "reason": "",
        "steps": [],
        "state": "applied",
        "undone_at": "",
        "error": "",
        "meta": {"git_pre": pre, "cwd": str(repo), "owner": {"pid": 999_999_999, "token": "gone", "host": socket.gethostname()}},
    }
    (journal.entries_dir / "undo_legacy_noop.json").write_text(json.dumps(legacy), encoding="utf-8")

    before = tree(repo)
    (repo / "f3.txt").write_bytes(b"the person's later work\n")
    after_their_edit = tree(repo)

    result = journal.undo_last()

    assert result.get("nothing_to_do") is True, result
    assert tree(repo) == after_their_edit, "an old sealed no-op entry must not revert work done since"
    assert before != after_their_edit


def test_a_crashed_entry_without_a_sealed_key_is_still_treated_as_unsealed(tmp_path):
    """A journal written before the flag existed: pending is never assumed sealed."""
    import socket

    journal_root = tmp_path / "journal"
    journal = UndoJournal(journal_root)
    target = tmp_path / "person.txt"
    target.write_bytes(b"the person's own file")
    legacy = {
        "id": "undo_legacy_pending",
        "created_at": "2026-01-01T00:00:00+00:00",
        "tool": "file_write",
        "kind": "file_write",
        "description": "write person.txt",
        "targets": [str(target)],
        "reversible": True,
        "reason": "",
        "steps": [{"op": "remove_file", "path": str(target), "verify": str(target)}],
        "state": "pending",
        "undone_at": "",
        "error": "",
        "meta": {"owner": {"pid": 999_999_999, "token": "gone", "host": socket.gethostname()}},
    }
    (journal.entries_dir / "undo_legacy_pending.json").write_text(json.dumps(legacy), encoding="utf-8")

    result = journal.undo_last()

    assert result["success"] is False, "a pending entry with no evidence must not be treated as sealed"
    assert target.read_bytes() == b"the person's own file"


def test_force_refuses_rather_than_destroy_bytes_it_cannot_journal(tmp_path):
    """The refusal promises the displaced bytes are saved; if they cannot be, nothing moves."""
    store = UndoJournal(tmp_path / "journal", max_blob_bytes=64)
    target = tmp_path / "grown.txt"
    target.write_bytes(b"small when the action began")
    entry = undo_mod.begin_tool(store, "file_write", {"path": str(target), "content": "replacement"})
    entry.meta["owner"] = {"pid": 999_999_999, "token": "gone", "host": __import__("socket").gethostname()}
    store._write(entry)

    grown = b"the person kept writing into this file after the crash, " * 4
    target.write_bytes(grown)

    result = store.undo(entry.id, force=True)

    assert result["success"] is False
    assert "journaling cap" in result["error"] or "journaling cap" in result["unrestored"][0]["reason"]
    assert target.read_bytes() == grown, "bytes that cannot be journaled are never destroyed"
    assert store.get(entry.id).steps_remaining() == 1, "the step stays owed, not spent"


def test_a_retried_force_recovery_journals_the_bytes_it_sees_this_time(tmp_path):
    """A second displacement must be saved too, not skipped because the path is known."""
    store = UndoJournal(tmp_path / "journal")
    target = tmp_path / "locked.txt"
    target.write_bytes(b"the prior bytes")
    entry = undo_mod.begin_tool(store, "file_write", {"path": str(target), "content": "replacement"})
    entry.meta["owner"] = {"pid": 999_999_999, "token": "gone", "host": __import__("socket").gethostname()}
    store._write(entry)
    target.write_bytes(b"A - the bytes the first attempt saw")

    real_replace = undo_mod.os.replace

    def refuse_the_target(src, dst, *args, **kwargs):
        if str(dst) == str(target):
            raise PermissionError("the file is locked")
        return real_replace(src, dst, *args, **kwargs)

    undo_mod.os.replace = refuse_the_target
    try:
        first = store.undo(entry.id, force=True)
    finally:
        undo_mod.os.replace = real_replace

    assert first["success"] is False
    assert target.read_bytes().startswith(b"A ")

    target.write_bytes(b"B - an edit the person made between attempts")

    second = store.undo(entry.id, force=True)

    assert second["success"] is True, second
    assert target.read_bytes() == b"the prior bytes"
    shadow_id = second["preserved"][0]["undo_id"]
    shadow = store.get(shadow_id)
    blobs = [step.get("blob") for step in shadow.steps]
    assert len(blobs) == 2, "both displacements are journaled"
    assert hashlib.sha256(b"B - an edit the person made between attempts").hexdigest() in blobs

    assert store.undo(shadow_id)["success"] is True
    assert target.read_bytes() == b"B - an edit the person made between attempts", (
        "the undo of the backup returns the bytes that were there on the last attempt"
    )


def test_two_paths_with_identical_bytes_are_both_preserved(tmp_path):
    """A backup keyed on bytes alone would lose one of two identical files."""
    import socket

    store = UndoJournal(tmp_path / "journal")
    first, second = tmp_path / "a.txt", tmp_path / "b.txt"
    first.write_bytes(b"shared prior")
    second.write_bytes(b"shared prior")
    entry = store.begin(
        tool="shell_execute",
        kind="shell",
        description="a command that touched two identical files",
        targets=[str(first), str(second)],
        steps=[
            {"op": "restore_file", "path": str(first), "blob": store.put_blob(b"shared prior")},
            {"op": "restore_file", "path": str(second), "blob": store.put_blob(b"shared prior")},
        ],
        meta={"owner": {"pid": 999_999_999, "token": "gone", "host": socket.gethostname()}},
    )
    store._write(entry)
    first.write_bytes(b"identical edit")
    second.write_bytes(b"identical edit")

    result = store.undo(entry.id, force=True)

    assert result["success"] is True, result
    shadow_id = result["preserved"][0]["undo_id"]
    shadow = store.get(shadow_id)
    paths = {step.get("path") for step in shadow.steps}
    assert paths == {str(first), str(second)}, "both files' bytes are recoverable"

    assert store.undo(shadow_id)["success"] is True
    assert first.read_bytes() == b"identical edit"
    assert second.read_bytes() == b"identical edit"


def _locked_undo(store, entry_id, target):
    """Run a force undo whose write to ``target`` fails, as a locked file would."""
    real_replace = undo_mod.os.replace

    def refuse(src, dst, *args, _real=real_replace, **kwargs):
        if str(dst) == str(target):
            raise PermissionError("locked")
        return _real(src, dst, *args, **kwargs)

    undo_mod.os.replace = refuse
    try:
        return store.undo(entry_id, force=True)
    finally:
        undo_mod.os.replace = real_replace


def test_a_path_displaced_twice_keeps_its_newest_bytes_recoverable(tmp_path):
    """A-B-A at one path: the backup returns what was there on the last attempt."""
    import socket

    store = UndoJournal(tmp_path / "journal")
    target = tmp_path / "flip.txt"
    target.write_bytes(b"prior")
    entry = store.begin(
        tool="file_write",
        kind="file_write",
        description="a write over flip.txt",
        targets=[str(target)],
        steps=[{"op": "restore_file", "path": str(target), "blob": store.put_blob(b"prior")}],
        meta={"owner": {"pid": 999_999_999, "token": "gone", "host": socket.gethostname()}},
    )
    store._write(entry)

    for content in (b"A", b"B", b"A"):
        target.write_bytes(content)
        _locked_undo(store, entry.id, target)

    shadow = store.get(store.get(entry.id).meta["shadow_id"])
    assert shadow.steps[0]["blob"] == hashlib.sha256(b"A").hexdigest(), "the newest displacement is restored last"
    assert store.undo(shadow.id)["success"] is True
    assert target.read_bytes() == b"A"
