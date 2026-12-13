"""Processes the acceptance matrix starts, mutates, and kills.

The matrix's crash column is only worth anything if the process really dies at a
mutation boundary and a *new* process then reads the state back. This script is
both halves of that:

    python _acceptance_child.py crash <journal_root> <marker> <mode> [args]

performs one action through the shipped ``begin_tool`` path and then waits to be
killed (the marker records that the mutation boundary has been reached);

    python _acceptance_child.py recover <journal_root> <out>

is the restart: it opens the same journal, runs ``recover()`` and writes the
report where the parent can read it. All state lives under the temporary home
the parent passes in ``HERMUS_HOME``/``HERMUS_DATA_DIR``.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _frames(count: int, size: tuple[int, int] = (640, 480)):
    from PIL import Image

    for index in range(count):
        yield Image.new("RGB", size, (index * 7 % 255, 40, 200 - index * 5 % 200))


def _recorder(count: int):
    from core.computer.recorder import ScreenRecorder

    recorder = ScreenRecorder(fps=10)
    now = time.time()
    for index, image in enumerate(_frames(count)):
        recorder._append(recorder._make_record(image, now + index / 10, index / 10))
    return recorder


def crash(journal_root: Path, marker: Path, mode: str, args: list[str]) -> int:
    from core.undo import UndoJournal, begin_tool

    journal = UndoJournal(journal_root)
    if mode.startswith("record"):
        from core.computer import recording_policy

        root = Path(args[0])
        root.mkdir(parents=True, exist_ok=True)
        recording_policy.root = root.resolve()
        target = recording_policy.output_path(args[1])
        entry = begin_tool(journal, "screen_record_save", {"path": args[1]})
        recorder = _recorder(120)
        if mode == "record-after":
            saved = recorder.save(str(target))
            marker.write_text(
                json.dumps(
                    {"pid": os.getpid(), "phase": "after", "sha256": _sha(target), "bytes": _size(target), "saved": saved}
                ),
                encoding="utf-8",
            )
        else:
            # The save blocks while FFmpeg consumes frames; the parent polls for
            # the scratch file and kills this process (and FFmpeg) mid-write.
            marker.write_text(json.dumps({"pid": os.getpid(), "phase": "before", "part": str(_part(target))}), encoding="utf-8")
            recorder.save(str(target))
            marker.write_text(json.dumps({"pid": os.getpid(), "phase": "finished-unsealed"}), encoding="utf-8")
        time.sleep(120)
        return 0

    if mode.startswith("file-"):
        path = Path(args[0])
        if mode == "file-write":
            content = ("ACCEPTANCE " * 40000).encode("utf-8")
            entry = begin_tool(journal, "file_write", {"path": str(path), "content": content.decode("utf-8")})
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("wb") as handle:
                handle.write(content[: len(content) // 3])
                handle.flush()
                os.fsync(handle.fileno())
                marker.write_text(json.dumps({"pid": os.getpid(), "bytes": path.stat().st_size}), encoding="utf-8")
                time.sleep(120)
        elif mode == "file-write-after":
            content = ("ACCEPTANCE AFTER " * 2000).encode("utf-8")
            entry = begin_tool(journal, "file_write", {"path": str(path), "content": content.decode("utf-8")})
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            marker.write_text(json.dumps({"pid": os.getpid(), "bytes": path.stat().st_size}), encoding="utf-8")
            time.sleep(120)
        elif mode == "file-delete":
            entry = begin_tool(journal, "delete_file", {"path": str(path)})
            path.unlink()
            marker.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
            time.sleep(120)
        elif mode == "file-move":
            destination = Path(args[1])
            entry = begin_tool(journal, "move_file", {"path": str(path), "destination": str(destination)})
            path.replace(destination)
            marker.write_text(json.dumps({"pid": os.getpid(), "dest": str(destination)}), encoding="utf-8")
            time.sleep(120)
        else:
            raise SystemExit(f"unknown file mode {mode!r}")
        return 0

    if mode == "checkpoint":
        from core.rollback import rollback_manager

        tree = Path(args[0])
        store = Path(args[1])
        tree.mkdir(parents=True, exist_ok=True)
        store.mkdir(parents=True, exist_ok=True)
        rollback_manager.workspace_dir = tree
        rollback_manager.storage_dir = store
        begin_tool(journal, "rollback_checkpoint", {"label": "the crashed checkpoint"})
        created = rollback_manager.checkpoint(label="the crashed checkpoint")
        marker.write_text(json.dumps({"pid": os.getpid(), "id": created.id, "store": str(store)}), encoding="utf-8")
        time.sleep(120)
        return 0

    if mode == "delegated-writer":
        # Stands in for work the product handed to another agent: it writes
        # outside the product, and it is not in this process's journal.
        source = Path(args[0])
        payload = ("DELEGATED " * 30000).encode("utf-8")
        with source.open("wb") as handle:
            for offset in range(0, len(payload), 4096):
                handle.write(payload[offset : offset + 4096])
                handle.flush()
                time.sleep(0.01)
            marker.write_text(json.dumps({"pid": os.getpid(), "bytes": source.stat().st_size}), encoding="utf-8")
        time.sleep(120)
        return 0

    raise SystemExit(f"unknown crash mode {mode!r}")


def _part(target: Path) -> Path:
    return target.with_name(f"{target.stem}.part{target.suffix}")


def _sha(path: Path) -> str | None:
    import hashlib

    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def recover(journal_root: Path, out: Path) -> int:
    from core.undo import UndoJournal

    if os.environ.get("HERMUS_ACCEPTANCE_ROLLBACK_TREE"):
        from core.rollback import rollback_manager

        rollback_manager.workspace_dir = Path(os.environ["HERMUS_ACCEPTANCE_ROLLBACK_TREE"])
        rollback_manager.storage_dir = Path(os.environ["HERMUS_ACCEPTANCE_ROLLBACK_STORE"])
    if os.environ.get("HERMUS_ACCEPTANCE_RECORDING_ROOT"):
        from core.computer import recording_policy

        recording_policy.root = Path(os.environ["HERMUS_ACCEPTANCE_RECORDING_ROOT"]).resolve()
    journal = UndoJournal(journal_root)
    forced = str(os.environ.get("HERMUS_ACCEPTANCE_FORCE") or "").strip().lower() in {"1", "yes", "true", "on"}
    report = journal.recover(force=forced)
    out.write_text(json.dumps(report, default=str), encoding="utf-8")
    return 0


def force_undo(journal_root: Path, entry_id: str, out: Path) -> int:
    """Force one entry a default recovery refused, in a fresh process."""
    from core.undo import UndoJournal

    if os.environ.get("HERMUS_ACCEPTANCE_ROLLBACK_TREE"):
        from core.rollback import rollback_manager

        rollback_manager.workspace_dir = Path(os.environ["HERMUS_ACCEPTANCE_ROLLBACK_TREE"])
        rollback_manager.storage_dir = Path(os.environ["HERMUS_ACCEPTANCE_ROLLBACK_STORE"])
    journal = UndoJournal(journal_root)
    out.write_text(json.dumps(journal.undo(entry_id, force=True), default=str), encoding="utf-8")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        raise SystemExit("usage: _acceptance_child.py crash|recover|force ...")
    mode = argv[1]
    if mode == "crash":
        return crash(Path(argv[2]), Path(argv[3]), argv[4], argv[5:])
    if mode == "recover":
        return recover(Path(argv[2]), Path(argv[3]))
    if mode == "force":
        return force_undo(Path(argv[2]), argv[3], Path(argv[4]))
    raise SystemExit(f"unknown mode {mode!r}")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
