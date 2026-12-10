"""The WAL journal mode is only safe on a SQLite runtime without the WAL-reset bug.

SQLite 3.7.0 through 3.51.2 can lose a committed transaction when two
connections on the same WAL database write or checkpoint at the same instant
(https://sqlite.org/wal.html#the_wal_reset_bug). A checkpoint marks part of a
transaction as copied when it is not, so those pages never reach the database
file; a later reader then finds a schema whose root page is past the end of the
file and fails with ``SQLITE_IOERR_SHORT_READ`` ("unable to get the page").

That bug was fixed in 3.51.3 and backported to 3.50.7 and 3.44.6. The product
runs on whatever SQLite its Python links, and CPython builds on Windows and in
the test images currently link an older library, so asking for WAL there leaves
every memory store exposed. The stores ask this module for the journal mode
instead: WAL on a fixed runtime, the rollback journal (DELETE) on a vulnerable
one. DELETE is the mode the bug does not touch, and the stores already set a
busy timeout, so concurrent writers wait rather than fail.

Once the linked SQLite is fixed the same code returns "WAL" again; nothing else
about the stores changes.
"""

from __future__ import annotations

import sqlite3

WAL_INTRODUCED = (3, 7, 0)
WAL_RESET_FIXED = (3, 51, 3)
BACKPORTS = ((3, 50, 7), (3, 44, 6))


def wal_reset_fixed(version: tuple[int, ...] | None = None) -> bool:
    """True when this SQLite has the WAL-reset fix (or predates WAL entirely)."""
    current = tuple(version if version is not None else sqlite3.sqlite_version_info)
    if current < WAL_INTRODUCED:
        return True
    if current >= WAL_RESET_FIXED:
        return True
    for branch in BACKPORTS:
        if branch <= current < (branch[0], branch[1] + 1):
            return True
    return False


def journal_mode(version: tuple[int, ...] | None = None) -> str:
    """The journal mode a product database should use on this runtime."""
    return "WAL" if wal_reset_fixed(version) else "DELETE"


def describe(version: tuple[int, ...] | None = None) -> str:
    """One line for a doctor or a log: what runtime, which mode, and why."""
    current = tuple(version if version is not None else sqlite3.sqlite_version_info)
    mode = journal_mode(current)
    text = ".".join(str(part) for part in current)
    if mode == "WAL":
        return f"SQLite {text} has the WAL-reset fix; WAL enabled"
    return (
        f"SQLite {text} predates the WAL-reset fix (3.51.3; backports 3.50.7 and 3.44.6); "
        "WAL disabled for product databases so two connections cannot corrupt one"
    )
