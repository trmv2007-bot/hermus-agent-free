"""A first start never decides silently: every migration outcome says what happened.

Four outcomes, each one line:

* **copied** - there was no Rover home, so the old one was copied into a new one;
* **merged** - the Rover home existed but held no onboarding record, no memory
  rows and no sessions, so the old home was copied into it and anything already
  there that was newer was kept;
* **refused** - the Rover home already holds real data, so nothing is copied
  over it; the line names both homes, their counts and the command that chooses;
* **nothing** - there is no older home, it is empty, or the current home already
  holds at least as much.

The bug this file exists for: an empty ``~/.rover`` skeleton (a 36 KB
``executive.sqlite3`` with zero rows) made the migration return ``None``, so a
person's 2,631 memories and their onboarding record were never copied and the
first Rover screen pretended the install was fresh.
"""

from __future__ import annotations

import json
import sqlite3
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


def _home(path: Path, *, rows: int = 0, sessions: int = 0, onboarding: bool = True) -> Path:
    """A home with a real executive database, optional sessions and onboarding."""
    path.mkdir(parents=True)
    if onboarding:
        (path / "onboarding.json").write_text('{"done": true, "name": "rover"}', encoding="utf-8")
    database = path / "executive.sqlite3"
    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "CREATE TABLE executive_state (key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at REAL NOT NULL)"
        )
        for index in range(rows):
            connection.execute(
                "INSERT INTO executive_state(key, value_json, updated_at) VALUES(?, ?, ?)",
                (f"key-{index}", '{"fact": "blue"}', 1.0 + index),
            )
        connection.commit()
    finally:
        connection.close()
    if sessions:
        (path / "sessions").mkdir()
        for index in range(sessions):
            (path / "sessions" / f"session-{index}.json").write_text("{}", encoding="utf-8")
    return path


def _rows(path: Path) -> int:
    connection = sqlite3.connect(path)
    try:
        return int(connection.execute("SELECT COUNT(*) FROM executive_state").fetchone()[0])
    finally:
        connection.close()


def _env(monkeypatch, source: Path, target: Path) -> None:
    monkeypatch.setenv("rover_HOME", str(source))
    monkeypatch.setenv("ROVER_HOME", str(target))
    monkeypatch.delenv("rover_HOME", raising=False)


def test_row_count_skips_a_table_name_that_is_not_an_identifier(tmp_path):
    """Table names come from SQLite, so only an ordinary identifier is queried."""
    home = tmp_path / "odd-home"
    home.mkdir()
    connection = sqlite3.connect(home / "executive.sqlite3")
    try:
        connection.execute('CREATE TABLE "odd name" (value TEXT)')
        connection.execute('INSERT INTO "odd name" VALUES (?)', ("x",))
        connection.execute(
            "CREATE TABLE executive_state (key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at REAL NOT NULL)"
        )
        connection.execute("INSERT INTO executive_state VALUES ('k', '{}', 1.0)")
        connection.commit()
    finally:
        connection.close()

    reading = home_migration._read_home(home)

    assert reading.memory_rows == 1, "a non-identifier table name was pasted into SQL"


def test_a_target_with_an_empty_database_is_migrated_into(tmp_path, monkeypatch):
    """An empty skeleton is not a reason to skip: migrate, keep what is newer."""
    source = _home(tmp_path / "old-home", rows=3, sessions=1)
    target = _home(tmp_path / "new-home", rows=0, onboarding=False)
    (target / "stray.json").write_text('{"keep": true}', encoding="utf-8")
    _env(monkeypatch, source, target)

    line = home_migration.migrate_legacy_home()

    assert line and "copied" in line, line
    assert str(source) in line and str(target) in line
    assert "held no onboarding" in line
    assert (target / "stray.json").read_text(encoding="utf-8") == '{"keep": true}', "the stray file was lost"
    assert (target / "onboarding.json").exists(), "the onboarding record was not copied"
    assert (target / "sessions" / "session-0.json").exists(), "the session was not copied"
    # The target's own database was newer, but it held zero rows: an empty
    # skeleton must never replace the fuller one.
    assert _rows(target / "executive.sqlite3") == 3, "the empty target database won over the source"
    assert _rows(source / "executive.sqlite3") == 3, "the old home was changed"
    assert (source / "onboarding.json").exists(), "the old home was moved or emptied"
    assert home_migration.status()["state"] == "merged"


def test_a_target_with_real_data_is_never_overlaid_and_says_so(tmp_path, monkeypatch):
    """The refusal names both homes, their counts, and the command that chooses."""
    source = _home(tmp_path / "old-home", rows=5, sessions=2)
    target = _home(tmp_path / "new-home", rows=1)
    (target / "onboarding.json").write_text('{"done": false, "name": "rover"}', encoding="utf-8")
    _env(monkeypatch, source, target)

    line = home_migration.migrate_legacy_home()

    assert line and "did not copy" in line, line
    assert str(source) in line and str(target) in line
    assert "5 memory rows" in line and "1 memory row," in line
    assert "rover home adopt --from" in line
    assert _rows(target / "executive.sqlite3") == 1, "the target database was overlaid"
    assert (target / "onboarding.json").read_text(encoding="utf-8") == '{"done": false, "name": "rover"}'
    assert not (target / "sessions" / "session-0.json").exists(), "the source sessions were copied"
    assert _rows(source / "executive.sqlite3") == 5, "the source database changed"

    report = home_migration.status()
    assert report["state"] == "refused"
    assert report["degraded"] is True, "a fuller older home exists and the product pretends it is fresh"
    assert report["notice"] == line
    json.dumps(home_migration.status_payload())


def test_the_status_endpoint_reports_a_degraded_home(tmp_path, monkeypatch):
    """The first screen reads /api/status; it must not claim a fresh install."""
    source = _home(tmp_path / "old-home", rows=5)
    target = _home(tmp_path / "new-home", rows=1)
    _env(monkeypatch, source, target)
    home_migration.migrate_legacy_home()

    from fastapi.testclient import TestClient

    from gateway.gateway import app

    body = TestClient(app).get("/api/status").json()

    assert body["home_migration"]["state"] == "refused"
    assert body["home_migration"]["degraded"] is True
    assert "rover home adopt --from" in body["home_migration"]["notice"]


def test_the_room_state_carries_the_migration_sentence(tmp_path, monkeypatch):
    """The first screen fetches this payload; it must carry the refusal."""
    source = _home(tmp_path / "old-home", rows=5)
    target = _home(tmp_path / "new-home", rows=1)
    _env(monkeypatch, source, target)
    home_migration.migrate_legacy_home()

    from gateway.routes_onboarding import state_payload

    body = state_payload()

    assert body["home_migration"]["state"] == "refused"
    assert body["home_migration"]["degraded"] is True
    assert "rover home adopt --from" in body["home_migration"]["notice"]


def test_the_first_screen_has_a_place_for_the_sentence():
    root = Path(__file__).resolve().parent.parent
    html = (root / "gateway" / "static" / "companion.html").read_text(encoding="utf-8")
    script = (root / "gateway" / "static" / "companion.js").read_text(encoding="utf-8")

    assert 'id="homeNotice"' in html, "the room has nowhere to put the migration sentence"
    assert "s.home_migration" in script and "homeNotice" in script, "the room ignores the migration sentence"


def test_no_target_copies_as_before(tmp_path, monkeypatch):
    source = _home(tmp_path / "old-home", rows=2)
    target = tmp_path / "new-home"
    _env(monkeypatch, source, target)

    line = home_migration.migrate_legacy_home()

    assert line and "copied" in line
    assert str(source) in line and str(target) in line
    assert _rows(target / "executive.sqlite3") == 2
    assert (target / "onboarding.json").exists()
    assert (source / "onboarding.json").exists(), "the old home was moved or emptied"
    assert home_migration.status()["state"] == "copied"


def test_no_source_says_nothing_to_migrate_and_starts_clean(tmp_path, monkeypatch):
    source = tmp_path / "never-existed"
    target = tmp_path / "new-home"
    _env(monkeypatch, source, target)

    line = home_migration.migrate_legacy_home()

    assert line and "nothing to migrate" in line.lower(), line
    assert str(source) in line and str(target) in line
    assert not target.exists(), "a clean start created a home"
    assert home_migration.status()["state"] == "nothing"


def test_the_named_command_really_adopts_the_older_home(tmp_path, monkeypatch):
    """The refusal's command is executable, and it keeps the abandoned home."""
    source = _home(tmp_path / "old-home", rows=5)
    target = _home(tmp_path / "new-home", rows=1)
    (target / "onboarding.json").write_text('{"done": false}', encoding="utf-8")
    _env(monkeypatch, source, target)
    home_migration.migrate_legacy_home()

    line = home_migration.adopt_home(source)

    assert line and "now uses" in line, line
    assert _rows(target / "executive.sqlite3") == 5
    assert (target / "onboarding.json").read_text(encoding="utf-8") == '{"done": true, "name": "rover"}'
    assert _rows(source / "executive.sqlite3") == 5, "the old home was moved or emptied"
    backups = list(tmp_path.glob("new-home.before-adopt-*"))
    assert len(backups) == 1, f"the previous home was not kept: {backups}"
    assert _rows(backups[0] / "executive.sqlite3") == 1
    assert home_migration.status()["state"] == "adopted"
