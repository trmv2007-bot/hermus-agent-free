"""What Rover remembers about you - read + edit surface over existing memory.

Backs three gated gateway routes (``gateway/realtime.py``):

* ``GET  /memory/summary``       grouped overview of typed memory (counts by kind,
  pinned, recent, most important, most used) plus the editable "About you" block;
* ``POST /memory/profile``       save the "About you" text (capped, plain text);
* ``POST /memory/{id}/pin``      pin / unpin one memory by id.

Nothing here creates a table or a column: typed memory is read through
``MemoryStore.overview`` / ``MemoryFacade`` (the same store the recall routes
use), pinning goes through ``MemoryFacade.pin``, and "About you" is a single
string field (``about_you``) in the existing user model file
(``config.user_model_path`` -> ``data/user_model.json``). No row is ever deleted
here, and no table other than ``memories`` (read + the existing ``pinned``
column) is touched.
"""

from __future__ import annotations

import threading
from datetime import datetime
from pathlib import Path
from typing import Any

ABOUT_MAX = 2000
ABOUT_KEY = "about_you"
PREVIEW_MAX = 320

_LOCK = threading.Lock()
_CACHE: dict[tuple[str, str], Any] = {}


def _clean_about(text: Any) -> str:
    """Normalise an About-you note: plain text, LF newlines, no control chars."""
    if not isinstance(text, str):
        raise ValueError("about_you must be text")
    out = text.replace("\r\n", "\n").replace("\r", "\n")
    out = "".join(ch for ch in out if ch == "\n" or ch == "\t" or ord(ch) >= 32)
    out = "\n".join(line.rstrip() for line in out.split("\n")).strip()
    if len(out) > ABOUT_MAX:
        raise ValueError(f"about_you is limited to {ABOUT_MAX} characters")
    return out


def reset_cache() -> None:
    """Drop cached facades built for a scratch config (test isolation)."""
    with _LOCK:
        for fac in _CACHE.values():
            try:
                fac.close()
            except Exception:
                pass
        _CACHE.clear()


def _facade():
    """The process memory facade, or a facade for the configured DB if they differ.

    In normal use the singleton already points at the configured ``memory2.db``.
    When config points somewhere else (an isolated ``ROVER_HOME`` in tests, or a
    scratch ``ROVER_DATA_DIR``) a facade for that exact DB is built and cached,
    so a route can never read or write a different home than the one configured.
    """
    from core.config import config
    from core.memory import MemoryFacade, memory as singleton

    want_db = config.resolve_path(config.memory2_db_path)
    have = getattr(getattr(getattr(singleton, "_store", None), "store", None), "db_path", None)
    try:
        same = have is not None and Path(have).resolve() == want_db.resolve()
    except OSError:
        same = False
    if same:
        return singleton
    key = (str(want_db), str(config.resolve_path(config.memory_db_path)))
    with _LOCK:
        fac = _CACHE.get(key)
        if fac is None:
            fac = MemoryFacade(db_path=str(want_db))
            _CACHE[key] = fac
        return fac


def _preview(row: dict[str, Any]) -> dict[str, Any]:
    content = " ".join(str(row.get("content") or "").split())
    if len(content) > PREVIEW_MAX:
        content = content[: PREVIEW_MAX - 1].rstrip() + "\u2026"
    return {
        "id": int(row.get("id") or 0),
        "kind": str(row.get("kind") or "memory"),
        "content": content,
        "ts": str(row.get("ts") or ""),
        "importance": float(row.get("importance") or 0.0),
        "access_count": int(float(row.get("access_count") or 0)),
        "pinned": bool(row.get("pinned")),
    }


def _profile(fac) -> tuple[dict[str, Any], str]:
    """Return (public profile dict, error note or '')."""
    try:
        model = fac.load_user_model() if fac is not None else {}
        if not isinstance(model, dict):
            model = {}
        about = model.get(ABOUT_KEY)
        about = about if isinstance(about, str) else ""
        return {
            "about_you": about[:ABOUT_MAX],
            "updated": str(model.get("last_updated") or ""),
            "max_length": ABOUT_MAX,
        }, ""
    except Exception as exc:  # noqa: BLE001
        return {"about_you": "", "updated": "", "max_length": ABOUT_MAX}, f"profile unavailable: {str(exc)[:160]}"


def _empty_overview() -> dict[str, Any]:
    return {
        "total": 0,
        "archived": 0,
        "pinned": 0,
        "by_kind": {},
        "pinned_items": [],
        "recent": [],
        "important": [],
        "frequent": [],
    }


def get_summary(*, recent_limit: int = 10, pinned_limit: int = 50, top_limit: int = 5) -> dict[str, Any]:
    """Grouped, human-readable overview of what Rover remembers. Never raises for a bad DB."""
    notes: list[str] = []
    fac = None
    try:
        fac = _facade()
    except Exception as exc:  # noqa: BLE001
        notes.append(f"memory store unavailable: {str(exc)[:160]}")
    overview = _empty_overview()
    if fac is not None:
        try:
            overview = fac.overview(recent_limit=recent_limit, pinned_limit=pinned_limit, top_limit=top_limit)
        except Exception as exc:  # noqa: BLE001
            notes.append(f"memory store unavailable: {str(exc)[:160]}")
    profile, perr = _profile(fac)
    if perr:
        notes.append(perr)
    return {
        "success": len(notes) == 0,
        "generated": datetime.now().isoformat(timespec="seconds"),
        "counts": {
            "total": int(overview.get("total") or 0),
            "archived": int(overview.get("archived") or 0),
            "pinned": int(overview.get("pinned") or 0),
            "by_kind": dict(overview.get("by_kind") or {}),
        },
        "pinned": [_preview(r) for r in overview.get("pinned_items") or []],
        "recent": [_preview(r) for r in overview.get("recent") or []],
        "important": [_preview(r) for r in overview.get("important") or []],
        "frequent": [_preview(r) for r in overview.get("frequent") or []],
        "profile": profile,
        "notes": notes,
    }


def save_about(text: Any) -> dict[str, Any]:
    """Validate and persist the About-you block. Raises ValueError on bad input."""
    cleaned = _clean_about(text)
    try:
        fac = _facade()
        model = fac.load_user_model()
        if not isinstance(model, dict):
            model = {}
        # Keep about_you first so the system prompt's user-model slice always
        # carries it (agent._build_system_prompt reads the model as JSON).
        ordered = {ABOUT_KEY: cleaned}
        for key, value in model.items():
            if key in (ABOUT_KEY, "last_updated"):
                continue
            ordered[key] = value
        ordered["last_updated"] = datetime.now().isoformat(timespec="seconds")
        fac.save_user_model(ordered)
        profile, perr = _profile(fac)
        if perr:
            return {"success": False, "error": perr, "profile": profile}
        return {"success": True, "profile": profile}
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": f"could not save: {str(exc)[:160]}"}


def set_pinned(memory_id: Any, pinned: bool) -> dict[str, Any]:
    """Pin / unpin one typed memory by id. Returns not_found=True for unknown ids."""
    try:
        mid = int(memory_id)
    except (TypeError, ValueError):
        return {"success": False, "not_found": True, "error": "memory id must be a whole number"}
    if mid <= 0:
        return {"success": False, "not_found": True, "error": "memory id must be positive"}
    try:
        fac = _facade()
        row = fac.row_by_id("typed", mid)
        if not row:
            return {"success": False, "not_found": True, "error": "memory not found"}
        res = fac.pin(mid, bool(pinned))
        if not res.get("success"):
            return {"success": False, "id": mid, "pinned": bool(row.get("pinned")), "error": res.get("error") or "pin failed"}
        fresh = fac.row_by_id("typed", mid) or dict(row, pinned=1 if pinned else 0)
        return {"success": True, "id": mid, "pinned": bool(pinned), "item": _preview(fresh)}
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "id": mid, "pinned": False, "error": f"could not update: {str(exc)[:160]}"}
