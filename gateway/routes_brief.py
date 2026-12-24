"""Morning brief / evening digest for the Room (roadmap item 9) - read only.

``GET /api/v1/brief/today`` returns the brief computed on demand by
``core.brief.build_brief`` from stores Rover already writes (tasks, notes,
goals, pending approvals, yesterday's/today's turns). There is no write route:
dismissal is a per-day client-side flag in the Room, so nothing here needs a
write guard and nothing here creates, edits or deletes a file. No timers, no
model, no network.

Mounted under the same gateway gate as every other control-plane router
(``_check_gateway_auth`` in ``gateway.gateway``): when a token is configured the
caller sends ``X-Rover-Token``; with no token only this machine is served.

``at`` is an optional ISO timestamp that pins the clock for tests and for a
person checking what the card would say at another hour; an unreadable value
is ignored and the server's own local time is used.

The brief opts in (``awareness=True``) to the optional PC-signal lines from the
awareness journal under the data directory (``core/awareness/brief_feed.py``):
minutes at the PC and a low-battery note. That feed only reads the journal the
awareness layer already writes; no desktop, clipboard or battery call happens
per request, and with no journal (or awareness turned off/paused) no PC line
appears.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Query

from core import brief

router = APIRouter(prefix="/api/v1", tags=["brief"])

AT_MAX = 64


def _clock_from(at: str | None) -> datetime | None:
    """Parse the optional ``at`` clock pin; anything unreadable means "now"."""
    raw = str(at or "").strip()
    if not raw or len(raw) > AT_MAX:
        return None
    try:
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        return stamp.astimezone()
    return stamp


@router.get("/brief/today")
def brief_today(at: str | None = Query(default=None, max_length=AT_MAX)) -> dict[str, Any]:
    """Today's brief (kind morning/evening/none); missing stores read empty, never 500."""
    return brief.build_brief(now=_clock_from(at), awareness=True)


__all__ = ["router"]
