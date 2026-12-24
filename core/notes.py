"""Local notes for quick capture (roadmap item 12).

A note is a short one-liner saved from the Room with the ``note:`` prefix.
Notes live in ``data/notes.json`` under the active data directory
(``ROVER_DATA_DIR`` or the repo's ``data/``), beside ``personal_os.json``.
Adding a note only appends to that list; the write is atomic (temporary file
then replace). Missing or corrupt storage reads as an empty list; a write that
cannot reach disk raises :class:`NotesStorageError` so the caller can say
"Not saved" instead of claiming success.

No network, no model, and note text is never logged.
"""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

#: Longest task title a capture may save (the personal task store keeps 500).
TASK_MAX = 300
#: Longest note a capture may save.
NOTE_MAX = 2000
#: Hard cap on the raw request text before folding.
INPUT_MAX = 4000

_SPACE = re.compile(r"\s+")
_LOCK = threading.RLock()


def fold_line(text: Any, *, limit: int = INPUT_MAX) -> str:
    """Fold any text to one plain line: control characters and newlines become spaces."""
    raw = str(text or "")[: max(0, int(limit))]
    raw = "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in raw)
    return _SPACE.sub(" ", raw).strip()


def notes_path() -> Path:
    """Where notes live for the active data directory (resolved at call time)."""
    from core.config import config

    return Path(config.resolve_path("data/notes.json"))


class NotesStorageError(RuntimeError):
    """The notes file could not be written; nothing was saved."""


class Notes:
    """A small durable list of captured notes, newest last on disk."""

    def __init__(self, path: str | Path | None = None) -> None:
        self._path = Path(path) if path is not None else None

    @property
    def path(self) -> Path:
        return self._path if self._path is not None else notes_path()

    def _read(self) -> list[dict[str, Any]]:
        try:
            rows = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(rows, list):
            return []
        return [row for row in rows if isinstance(row, dict) and row.get("id") and isinstance(row.get("text"), str)]

    def add(self, text: str) -> dict[str, Any]:
        folded = fold_line(text)[:NOTE_MAX]
        if not folded:
            raise ValueError("note text is required")
        note = {"id": f"note_{uuid4().hex[:12]}", "text": folded, "created_at": time.time()}
        with _LOCK:
            rows = self._read()
            rows.append(note)
            target = self.path
            tmp = target.with_suffix(target.suffix + ".tmp")
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_text(json.dumps(rows, indent=2, default=str), encoding="utf-8")
                tmp.replace(target)
            except OSError as exc:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise NotesStorageError("notes storage could not be written") from exc
        return dict(note)

    def list(self, limit: int = 50) -> list[dict[str, Any]]:
        """Newest first; a created_at tie keeps the later-written row first."""
        limit = max(1, min(500, int(limit)))
        with _LOCK:
            rows = self._read()
        indexed = list(enumerate(rows))
        indexed.sort(key=lambda pair: (float(pair[1].get("created_at") or 0), pair[0]), reverse=True)
        return [dict(row) for _index, row in indexed[:limit]]

    def count(self) -> int:
        with _LOCK:
            return len(self._read())


notes = Notes()

__all__ = [
    "INPUT_MAX",
    "NOTE_MAX",
    "TASK_MAX",
    "Notes",
    "NotesStorageError",
    "fold_line",
    "notes",
    "notes_path",
]
