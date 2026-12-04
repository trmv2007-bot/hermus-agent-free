"""Undo and preview endpoints — the product's take-it-back and look-first surface.

* ``GET  /api/v1/undo``             the journal, newest first
* ``POST /api/v1/undo/{id}``        put one action back, verifying nothing moved since
* ``POST /api/v1/undo/last``        the same, for the most recent undoable action
* ``POST /api/v1/preview``          describe what an action would do, and mint its one-keystroke token
* ``POST /api/v1/preview/{token}``  act on what was shown, through the journaled tool path

Undo is deliberately not gated by the write policy: refusing to hand a person
back their own prior bytes would be the bigger failure. The *act* behind a
preview token runs through ``tool_registry.execute``, which keeps the permission
gate, the preview gate and the undo journal in the same path as every other tool.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

router = APIRouter(prefix="/api/v1", tags=["undo"])


@router.get("/undo")
async def undo_list(limit: int = 20):
    """Journaled actions, newest first."""
    from core.undo import get_undo_journal

    journal = get_undo_journal()
    entries = journal.list(limit)
    return {
        "success": True,
        "count": len(entries),
        "entries": entries,
        "undoable": sum(1 for entry in entries if entry["reversible"] and entry["state"] in ("applied", "partial")),
        # An entry in ``pending`` was journaled before its action and never sealed
        # by that process: a crash left it, and the next start recovers it.
        "unfinished": sum(1 for entry in entries if entry["state"] == "pending"),
    }


@router.post("/undo/last")
async def undo_last(payload: dict | None = None):
    """Undo the most recent undoable action."""
    from core.undo import get_undo_journal

    force = bool((payload or {}).get("force"))
    result = get_undo_journal().undo_last(force=force)
    return result


@router.post("/undo/recover")
async def undo_recover(payload: dict | None = None):
    """Undo what a crashed process left journaled, using the journal alone.

    This is the restart path: an action interrupted by a crash is taken back on
    the next run without any memory of the process that performed it. Entries
    owned by a process that is still running are left alone.
    """
    from core.undo import get_undo_journal

    force = bool((payload or {}).get("force"))
    return get_undo_journal().recover(force=force)


@router.get("/undo/inventory")
async def undo_inventory():
    """Every tool that changes state, and whether undo covers it.

    ``unclassified`` is the gap list — a registered tool that looks like a
    mutation and has no row. It is empty when the inventory is complete, and a
    test fails when it is not.
    """
    from core.permissions import permission_manager
    from core.tool_registry import tool_registry
    from core.undo_inventory import counts, remainder, rows, unclassified

    listed = rows()
    missing = unclassified(
        getattr(tool_registry, "executors", {}) or {},
        lambda name: permission_manager.classify(name, {}).get("risk"),
    )
    return {
        "success": True,
        "count": len(listed),
        "complete": not missing,
        "unclassified": missing,
        # Counted, not summarised: a person reading this can see how much of the
        # surface has a tested inverse, how much refuses until they accept it, and
        # how much still has only an announcement.
        "counts": counts(),
        "remainder": remainder(),
        "entries": listed,
    }


@router.post("/undo/{entry_id}")
async def undo_one(entry_id: str, payload: dict | None = None):
    """Undo one journaled action by id."""
    from core.undo import get_undo_journal

    force = bool((payload or {}).get("force"))
    result = get_undo_journal().undo(entry_id, force=force)
    if not result.get("success") and "no undo entry" in str(result.get("error", "")):
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@router.post("/preview")
async def preview_action(payload: dict):
    """Describe an action and issue the token that lets it act."""
    from core.dry_run import preview

    tool = str(payload.get("tool") or "").strip()
    if not tool:
        raise HTTPException(status_code=400, detail="tool is required")
    args = payload.get("args") or {}
    if not isinstance(args, dict):
        raise HTTPException(status_code=400, detail="args must be an object")
    result = preview(tool, args)
    if not result.get("ok"):
        raise HTTPException(status_code=422, detail=result)
    return result


@router.post("/preview/{token}")
async def confirm_action(token: str):
    """Act on a previewed action — the one keystroke, through the journaled path."""
    from core.dry_run import confirm

    result = confirm(token)
    if not result.get("ok") and str(result.get("error", "")).startswith("unknown or expired"):
        raise HTTPException(status_code=409, detail=result["error"])
    return result


# ---------------------------------------------------------------------------
# The named acknowledgement for an action that cannot be undone
# ---------------------------------------------------------------------------


@router.get("/acknowledgements")
async def acknowledgement_list():
    """The irreversible actions waiting for the person's word, and the recent record."""
    from core.acknowledgement import get_acknowledgements

    store = get_acknowledgements()
    return {
        "success": True,
        "pending": store.pending(),
        "recent": store.recent(20),
        "status": store.status(),
    }


@router.post("/acknowledgements/{request_id}")
async def acknowledgement_accept(request_id: str, payload: dict):
    """Accept one irreversible action, with exactly the phrase the card showed."""
    from core.acknowledgement import get_acknowledgements

    phrase = str(payload.get("phrase") or "")
    if not phrase:
        raise HTTPException(status_code=400, detail="phrase is required")
    result = get_acknowledgements().accept(
        request_id,
        phrase,
        accepted_by=str(payload.get("accepted_by") or "the person at this machine"),
        source="gateway",
    )
    if not result.get("success"):
        raise HTTPException(status_code=409, detail=result)
    return result


@router.post("/acknowledgements/{request_id}/decline")
async def acknowledgement_decline(request_id: str, payload: dict | None = None):
    """Decline one irreversible action; it will not run."""
    from core.acknowledgement import get_acknowledgements

    result = get_acknowledgements().decline(
        request_id, declined_by=str((payload or {}).get("declined_by") or "the person at this machine")
    )
    if not result.get("success"):
        raise HTTPException(status_code=404, detail=result)
    return result
