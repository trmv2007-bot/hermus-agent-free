"""Obsidian vault export + personal-memory import (roadmap item 18).

* ``GET  /api/v1/obsidian/preview``          the Markdown files that would be written (read-only, no vault path)
* ``POST /api/v1/obsidian/export``           validate the chosen vault and preview or write ``<vault>/Rover/``
* ``POST /api/v1/obsidian/import/preview``   parse inbox Markdown into plain entries and, only on apply, save them as notes

Mounted under the same gateway gate as every other control-plane router
(``_check_gateway_auth`` in ``gateway.gateway``): when a token is configured the
caller sends ``X-Rover-Token``; with no token only this machine is served.
The two POST routes reuse the browser-shaped guard from ``routes_feedback``:
a cross-origin ``Origin`` is refused (403), the body must be
``application/json`` (415), and each client host gets 30 writes a minute
(429 + ``Retry-After``).

Nothing is written to the vault unless the request says ``apply: true``; a
dry-run validates the folder and every target and changes nothing. Imported
entries go through the existing notes store (``core.notes.notes.add``), never
directly into memory tables, and entries already in the notes store are skipped
so repeating an import is safe.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from core import obsidian_export as obsidian
from core.notes import Notes, NotesStorageError, notes
from gateway.routes_feedback import _guard_write

router = APIRouter(prefix="/api/v1", tags=["obsidian"])

PREVIEW_CHARS = 600


class ExportIn(BaseModel):
    """A chosen vault folder and whether to actually write. Unknown keys are a 422."""

    model_config = ConfigDict(extra="forbid")

    vault_dir: str = Field(min_length=1, max_length=obsidian.MAX_VAULT_PATH)
    apply: bool = False


class ImportIn(BaseModel):
    """Inbox Markdown from a vault or pasted into the request; apply saves it as notes."""

    model_config = ConfigDict(extra="forbid")

    vault_dir: str | None = Field(default=None, min_length=1, max_length=obsidian.MAX_VAULT_PATH)
    files: dict[str, str] | None = None
    apply: bool = False

    @field_validator("files")
    @classmethod
    def _files_capped(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        if value is None:
            return value
        if len(value) > obsidian.IMPORT_FILES_LIMIT:
            raise ValueError(f"Import at most {obsidian.IMPORT_FILES_LIMIT} files at a time")
        for name, text in value.items():
            if not name or len(name) > 200:
                raise ValueError("Each imported file needs a short name")
            if len(text) > obsidian.IMPORT_FILE_MAX:
                raise ValueError("An imported file is too large")
        return value


def _title_of(text: str, path: str) -> str:
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped[2:].strip()[:120] or path
    return path


def _preview_of(text: str) -> str:
    if len(text) <= PREVIEW_CHARS:
        return text
    return text[: PREVIEW_CHARS - 3].rstrip() + "..."


@router.get("/obsidian/preview")
def obsidian_preview() -> dict[str, Any]:
    """The five export files and a short preview; never writes and never names a vault path."""
    files = obsidian.build_export()
    items = [
        {
            "path": path,
            "bytes": len(text.encode("utf-8")),
            "title": _title_of(text, path),
            "preview": _preview_of(text),
        }
        for path, text in files.items()
    ]
    return {"folder": obsidian.EXPORT_ROOT, "count": len(items), "files": items}


@router.post("/obsidian/export", dependencies=[Depends(_guard_write)])
def obsidian_export_vault(body: ExportIn) -> dict[str, Any]:
    """Dry-run by default; only ``apply: true`` writes Markdown under ``<vault>/Rover/``."""
    try:
        result = obsidian.export_to_vault(body.vault_dir, apply=body.apply, dry_run=not body.apply)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except OSError:
        raise HTTPException(
            status_code=503,
            detail="Your vault could not be written, so the export may be incomplete.",
        )
    return {
        "ok": True,
        "folder": result["folder"],
        "dry_run": result["dry_run"],
        "applied": result["applied"],
        "count": result["count"],
        "planned": result["planned"],
        "written": result["written"],
        "skipped": result["skipped"],
    }


@router.post("/obsidian/import/preview", dependencies=[Depends(_guard_write)])
def obsidian_import(body: ImportIn) -> dict[str, Any]:
    """Parse inbox Markdown into plain entries; only ``apply: true`` saves them as notes."""
    if body.files is not None:
        files: Mapping[str, str | bytes] = body.files
    elif body.vault_dir is not None:
        try:
            obsidian.resolve_vault(body.vault_dir)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        files = obsidian.read_inbox(body.vault_dir)
    else:
        raise HTTPException(
            status_code=422,
            detail="Choose your Obsidian vault folder or paste Markdown to import.",
        )

    entries = obsidian.parse_import(files)
    if not body.apply:
        return {
            "ok": True,
            "applied": False,
            "count": len(entries),
            "entries": entries,
            "saved": 0,
            "skipped_existing": 0,
        }

    try:
        existing = {
            str(row.get("text") or "").strip().lower()
            for row in Notes(notes.path).list(limit=500)
            if isinstance(row, dict)
        }
    except Exception:  # noqa: BLE001 - an unreadable notes list means nothing is known to be saved
        existing = set()

    saved = 0
    skipped = 0
    try:
        for entry in entries:
            key = entry["text"].strip().lower()
            if key in existing:
                skipped += 1
                continue
            notes.add(entry["text"])
            existing.add(key)
            saved += 1
    except NotesStorageError:
        raise HTTPException(
            status_code=503,
            detail="Your notes file could not be written, so the import may be incomplete.",
        )
    return {
        "ok": True,
        "applied": True,
        "count": len(entries),
        "entries": entries,
        "saved": saved,
        "skipped_existing": skipped,
    }


__all__ = ["router"]
