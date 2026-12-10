"""The memory stores ask for a journal mode this SQLite runtime can run safely.

SQLite 3.7.0 through 3.51.2 have the WAL-reset bug: two connections on one WAL
database that write and checkpoint at the same instant can lose a committed
transaction, and the next reader sees a root page past the end of the file
(SQLITE_IOERR_SHORT_READ). The stores must not ask for WAL on such a runtime.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

from core.sqlite_compat import describe, journal_mode, wal_reset_fixed

REPO = Path(__file__).resolve().parents[1]


def test_the_documented_boundaries_are_respected():
    # WAL arrived in 3.7.0; the bug arrived with it.
    assert wal_reset_fixed((3, 6, 0)) is True
    assert wal_reset_fixed((3, 7, 0)) is False
    # Fixed in 3.51.3, backported to 3.50.7 and 3.44.6.
    assert wal_reset_fixed((3, 51, 2)) is False
    assert wal_reset_fixed((3, 51, 3)) is True
    assert wal_reset_fixed((3, 50, 6)) is False
    assert wal_reset_fixed((3, 50, 7)) is True
    assert wal_reset_fixed((3, 44, 5)) is False
    assert wal_reset_fixed((3, 44, 6)) is True
    # A release outside the backported branches stays unsafe, not "newer".
    assert wal_reset_fixed((3, 45, 1)) is False
    assert journal_mode((3, 50, 4)) == "DELETE"
    assert journal_mode((3, 51, 3)) == "WAL"
    assert "WAL disabled" in describe((3, 50, 4))
    assert "WAL enabled" in describe((3, 51, 3))


def _journal_mode_of(path: Path) -> str:
    conn = sqlite3.connect(path)
    try:
        return str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).upper()
    finally:
        conn.close()


def test_the_session_store_opens_in_the_safe_mode(tmp_path):
    from core.memory import Memory

    store = Memory(db_path=str(tmp_path / "memory.db"))
    try:
        assert _journal_mode_of(tmp_path / "memory.db") == journal_mode()
    finally:
        store.close()


def test_the_typed_store_opens_in_the_safe_mode(tmp_path):
    from core.memory2 import Memory2

    store = Memory2(db_path=str(tmp_path / "memory2.db"), index=False)
    try:
        assert _journal_mode_of(tmp_path / "memory2.db") == journal_mode()
    finally:
        store.store.close()


def test_parallel_processes_commit_every_row(tmp_path):
    """Three writers on one store must all land, with no lost transaction.

    This is the shape the suite's delegation workers used to create in the
    session database, and the shape SQLite's WAL-reset bug corrupts.
    """
    db = tmp_path / "shared.db"
    code = (
        "import sys;"
        "from core.memory import Memory;"
        "store = Memory(db_path=sys.argv[1]);"
        "store.add_session_message(sys.argv[2], 'user', sys.argv[2] + ' wrote this');"
        "store.close()"
    )
    writers = [subprocess.Popen([sys.executable, "-c", code, str(db), f"s{index}"], cwd=str(REPO)) for index in range(3)]
    for index, writer in enumerate(writers):
        assert writer.wait(timeout=120) == 0, f"writer {index} failed"
    from core.memory import Memory

    store = Memory(db_path=str(db))
    try:
        rows = store.search_sessions("wrote", limit=1000)
        assert len(rows) == 3, f"a committed session message is missing: {len(rows)} rows"
        assert sorted(row["session_id"] for row in rows) == ["s0", "s1", "s2"]
    finally:
        store.close()
    check = sqlite3.connect(db)
    try:
        assert check.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
    finally:
        check.close()
