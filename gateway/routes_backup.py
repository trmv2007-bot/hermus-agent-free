"""Backup surface: one-click backup/restore of Rover's home.

* ``GET  /api/v1/backup``            list backups
* ``POST /api/v1/backup``            create one now
* ``POST /api/v1/backup/{name}/restore``  restore (data files only)

Backups never contain ``.env`` or key files — see ``tools.backup``. Read-ish
and local-only: creating/restoring touches only the person's own home.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

router = APIRouter(prefix="/api/v1/backup", tags=["backup"])


@router.get("")
def list_backup():
    from tools.backup import list_backups

    return {"success": True, "backups": list_backups()}


@router.post("")
def create_backup():
    from tools.backup import create_backup as _create

    return {"success": True, **_create()}


@router.post("/{name}/restore")
def restore_backup(name: str):
    from tools.backup import backups_dir, restore_backup as _restore

    # ``name`` comes from the URL; keep it inside the backups dir.
    target = backups_dir() / name
    try:
        target.resolve().relative_to(backups_dir().resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail="backup name escapes the backups folder")
    result = _restore(target)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("error") or "backup not found")
    return {"success": True, **result}
