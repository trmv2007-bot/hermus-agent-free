"""A first start on a large home: it says what it is doing, and it keeps its work.

Three ways this went wrong on a real upgrade, and the promise each one now has:

* the copy printed nothing for minutes, which reads as a hang - so it says one
  line naming both folders and the files copied so far, at least every 15 s;
* something created the target while the copy ran, the final rename failed with
  ``WinError 5``, and minutes of finished work were deleted - so a finished copy
  is never thrown away, and the line says where it is;
* an empty target that appeared mid-copy is filled rather than refused - the
  person is not left with an empty home and their data in a folder nobody named.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import home_migration  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_state():
    home_migration.reset_for_tests()
    yield
    home_migration.reset_for_tests()


def _source(parent: Path, files: int = 3) -> Path:
    old = parent / "old-home"
    (old / "memory").mkdir(parents=True)
    for index in range(files):
        (old / "memory" / f"fact-{index}.json").write_text('{"fact": "blue"}', encoding="utf-8")
    (old / "onboarding.json").write_text('{"done": true}', encoding="utf-8")
    return old


class _Sink:
    def __init__(self):
        self.lines: list[str] = []

    def write(self, text: str) -> None:
        self.lines.extend(text.splitlines())

    def flush(self) -> None:
        pass


def test_a_slow_copy_says_how_far_it_has_got(tmp_path, monkeypatch):
    old = _source(tmp_path, files=4)
    new = tmp_path / "new-home"
    monkeypatch.setenv("rover_HOME", str(old))
    monkeypatch.setenv("ROVER_HOME", str(new))
    # Every file is a heartbeat: the interval is what makes it silent, not logic.
    monkeypatch.setattr(home_migration, "HEARTBEAT_S", 0)
    sink = _Sink()
    monkeypatch.setattr(home_migration.sys, "stderr", sink)

    line = home_migration.migrate_legacy_home()

    heartbeats = [entry for entry in sink.lines if "still copying" in entry]
    assert len(heartbeats) == 5, sink.lines
    assert all(str(old) in entry and str(new) in entry for entry in heartbeats)
    assert not any(".incoming" in entry for entry in heartbeats), "a person is shown the staging folder"
    assert "1 files so far" in heartbeats[0] and "5 files so far" in heartbeats[-1]
    assert line and str(new) in line, "the summary line still names the new home"


def test_a_quick_copy_says_nothing_extra(tmp_path, monkeypatch):
    old = _source(tmp_path, files=2)
    new = tmp_path / "new-home"
    monkeypatch.setenv("rover_HOME", str(old))
    monkeypatch.setenv("ROVER_HOME", str(new))
    sink = _Sink()
    monkeypatch.setattr(home_migration.sys, "stderr", sink)

    assert home_migration.migrate_legacy_home()
    assert sink.lines == [], "a small home must not be narrated"


def test_a_target_that_appears_mid_copy_keeps_the_finished_work(tmp_path, monkeypatch):
    old = _source(tmp_path, files=3)
    new = tmp_path / "new-home"
    monkeypatch.setenv("rover_HOME", str(old))
    monkeypatch.setenv("ROVER_HOME", str(new))
    real_copy = home_migration._copy_tree

    def copy_then_something_else_creates_the_target(source, staging, target, **kwargs):
        copied = real_copy(source, staging, target, **kwargs)
        target.mkdir()
        (target / "someone-else.json").write_text('{"who": "a stray start"}', encoding="utf-8")
        return copied

    monkeypatch.setattr(home_migration, "_copy_tree", copy_then_something_else_creates_the_target)

    line = home_migration.migrate_legacy_home()

    assert line and "\n" not in line
    kept = Path(line.split("kept in ", 1)[1].split(" instead", 1)[0])
    assert kept.is_dir(), line
    assert (kept / "memory" / "fact-2.json").exists(), "the finished copy was deleted"
    assert (kept / "onboarding.json").exists()
    assert str(new) in line and str(old) in line
    assert sorted(p.name for p in new.iterdir()) == ["someone-else.json"], "the target was written over"
    assert (old / "memory" / "fact-2.json").exists()


def test_an_empty_target_that_appears_mid_copy_is_filled(tmp_path, monkeypatch):
    old = _source(tmp_path, files=2)
    new = tmp_path / "new-home"
    monkeypatch.setenv("rover_HOME", str(old))
    monkeypatch.setenv("ROVER_HOME", str(new))
    real_copy = home_migration._copy_tree

    def copy_then_an_empty_folder_appears(source, staging, target, **kwargs):
        copied = real_copy(source, staging, target, **kwargs)
        target.mkdir()
        return copied

    monkeypatch.setattr(home_migration, "_copy_tree", copy_then_an_empty_folder_appears)

    line = home_migration.migrate_legacy_home()

    assert line and "copied" in line and "into" in line
    assert (new / "memory" / "fact-1.json").exists()
    assert not list(tmp_path.glob("new-home.incoming-*")), "the staging folder was left behind"


def test_an_interrupted_copy_leaves_no_half_home(tmp_path, monkeypatch):
    old = _source(tmp_path, files=3)
    new = tmp_path / "new-home"
    monkeypatch.setenv("rover_HOME", str(old))
    monkeypatch.setenv("ROVER_HOME", str(new))

    def dies_halfway(source, staging, target, **kwargs):
        staging.mkdir(parents=True, exist_ok=True)
        (staging / "partial.json").write_text("{}", encoding="utf-8")
        raise OSError("disk full")

    monkeypatch.setattr(home_migration, "_copy_tree", dies_halfway)

    line = home_migration.migrate_legacy_home()

    assert line and "disk full" in line and "untouched" in line
    assert not new.exists(), "a half-copied home was published"
    assert not list(tmp_path.glob("new-home.incoming-*")), "an incomplete staging folder was kept"
    assert (old / "memory" / "fact-0.json").exists()


def test_a_second_attempt_does_not_reuse_the_first_staging_folder(tmp_path, monkeypatch):
    """The staging name belongs to the attempt: a leftover cannot be mistaken for a copy."""
    old = _source(tmp_path, files=1)
    new = tmp_path / "new-home"
    stale = tmp_path / f"new-home.incoming-{os.getpid()}"
    stale.mkdir()
    (stale / "stale.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("rover_HOME", str(old))
    monkeypatch.setenv("ROVER_HOME", str(new))

    line = home_migration.migrate_legacy_home()

    assert line and "copied" in line
    assert not (new / "stale.json").exists(), "a stale staging folder leaked into the new home"
    assert (new / "onboarding.json").exists()
