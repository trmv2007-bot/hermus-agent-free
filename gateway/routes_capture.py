"""Quick capture: one line from the Room into a Personal OS task or a note.

* ``POST /api/v1/tasks``           save one task through the existing Personal OS store
  (``data/personal_os.json`` - the same object ``/personal-os/tasks`` uses)
* ``POST /api/v1/notes``           save one note (``data/notes.json``, see ``core.notes``)
* ``GET  /api/v1/capture/recent``  newest open tasks and notes for the Room's quiet line

Mounted under the same gateway gate as every other control-plane router
(``_check_gateway_auth`` in ``gateway.gateway``): with a token configured the
caller sends ``X-Rover-Token``; with no token only this machine is served.
Writes reuse the browser-shaped guard from ``routes_feedback``: a cross-origin
``Origin`` is refused (403), the body must be ``application/json`` (415), and
each client host gets 30 writes a minute (429 + ``Retry-After``).

The text is folded to one line and capped; empty or oversized text is a 422 and
writes nothing. A task is only reported saved once it is readable back from
disk, because the personal task store swallows write errors. Nothing here reads
chat prompts, messages or model output.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator

from core.notes import INPUT_MAX, NOTE_MAX, TASK_MAX, NotesStorageError, fold_line, notes
from gateway.routes_feedback import _guard_write

router = APIRouter(prefix="/api/v1", tags=["capture"])


class CaptureIn(BaseModel):
    """One captured line. Unknown keys are a 422, never silently kept."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(max_length=INPUT_MAX)

    @field_validator("text")
    @classmethod
    def _fold(cls, value: str) -> str:
        return fold_line(value, limit=INPUT_MAX)


def _too_long(kind: str, cap: int) -> HTTPException:
    return HTTPException(status_code=422, detail=f"A {kind} must be 1 to {cap} characters on one line.")


def _clean(body: CaptureIn, kind: str, cap: int) -> str:
    text = body.text
    if not text or len(text) > cap:
        raise _too_long(kind, cap)
    return text


def _task_on_disk(path: Path, task_id: str) -> bool:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return False
    return f'"{task_id}"' in raw


@router.post("/tasks", dependencies=[Depends(_guard_write)])
def capture_task(body: CaptureIn) -> dict[str, Any]:
    from core.personal_os import personal_os

    text = _clean(body, "task", TASK_MAX)
    try:
        item = personal_os.add_task(text)
    except ValueError:
        raise _too_long("task", TASK_MAX)
    if not _task_on_disk(personal_os.path, item["id"]):
        personal_os.tasks.pop(item["id"], None)
        try:
            Path(str(personal_os.path) + ".tmp").unlink(missing_ok=True)
        except OSError:
            pass
        raise HTTPException(status_code=503, detail="Your tasks file could not be written, so nothing was saved.")
    open_tasks = sum(1 for t in personal_os.tasks.values() if t.status not in {"done", "completed"})
    return {"ok": True, "kind": "task", "item": item, "open_tasks": open_tasks}


@router.post("/notes", dependencies=[Depends(_guard_write)])
def capture_note(body: CaptureIn) -> dict[str, Any]:
    text = _clean(body, "note", NOTE_MAX)
    try:
        item = notes.add(text)
    except ValueError:
        raise _too_long("note", NOTE_MAX)
    except NotesStorageError:
        raise HTTPException(status_code=503, detail="Your notes file could not be written, so nothing was saved.")
    return {"ok": True, "kind": "note", "item": item, "count": notes.count()}


@router.get("/capture/recent")
def capture_recent(limit: int = Query(default=3, ge=1, le=20)) -> dict[str, Any]:
    """Newest open tasks + notes, and the open task count. Missing storage is empty, never a 500."""
    from core.personal_os import personal_os

    rows = [t for t in personal_os.tasks.values() if t.status not in {"done", "completed"}]
    rows.sort(key=lambda t: float(t.created_at or 0), reverse=True)
    tasks = [
        {"id": t.id, "title": t.title, "created_at": t.created_at, "status": t.status}
        for t in rows[:limit]
    ]
    try:
        recent_notes = notes.list(limit=limit)
    except OSError:
        recent_notes = []
    return {"tasks": tasks, "notes": recent_notes, "open_tasks": len(rows)}
