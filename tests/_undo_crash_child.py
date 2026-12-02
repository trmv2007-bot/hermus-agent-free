"""A child process that begins a mutating action and is killed in the middle of it.

Only ``tests/test_undo_adversarial.py`` runs this. It journals an action the way
the tool path does, applies part of it, writes a marker, and then waits to be
killed — so the journal the test recovers from was written by a process that no
longer exists, by a real abrupt kill and not a mock.

    python _undo_crash_child.py <journal_root> <workdir> <marker> <mode>

``mode`` is ``write`` (half of an existing file written), ``write_new`` (half of a
file being created) or ``shell`` (three of five files renamed before the command
was interrupted).
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

RENAMES = " && ".join([f"mv f{i}.txt g{i}.txt" for i in range(5)])


def main(argv: list[str]) -> int:
    if len(argv) < 5:
        raise SystemExit(f"usage: {Path(argv[0]).name} <journal_root> <workdir> <marker> <mode>")
    journal_root, workdir, marker, mode = argv[1:5]
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from core.undo import UndoJournal, begin_tool

    journal = UndoJournal(Path(journal_root))
    work = Path(workdir)

    if mode == "write":
        target = work / "half.txt"
        content = "NEW CONTENT " * 500
        begin_tool(journal, "file_write", {"path": str(target), "content": content})
        target.write_text(content[:120], encoding="utf-8")
    elif mode == "write_new":
        target = work / "fresh.txt"
        content = "BRAND NEW " * 500
        begin_tool(journal, "file_write", {"path": str(target), "content": content})
        target.write_text(content[:120], encoding="utf-8")
    elif mode == "shell":
        begin_tool(journal, "shell_execute", {"command": RENAMES, "cwd": str(work)})
        for index in range(3):
            os.replace(work / f"f{index}.txt", work / f"g{index}.txt")
    else:
        raise SystemExit(f"unknown mode {mode!r}")

    Path(marker).write_text(str(os.getpid()), encoding="utf-8")
    time.sleep(120)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
