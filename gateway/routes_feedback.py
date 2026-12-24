"""Feedback surface: explicit Helpful / Not helpful verdicts on Room replies.

* ``POST /api/v1/feedback``           record one rating (append-only, local)
* ``GET  /api/v1/feedback/summary``   roll-up for the Diagnostics report (only route with notes)
* ``GET  /api/v1/usage/report``       "How you use Rover this week" over existing local data
  (read-only, counts only, no message or prompt text - built by ``core/usage_report.py``)

Mounted under the same gateway gate as every other control-plane router
(``_check_gateway_auth`` in ``gateway.gateway``): when a token is configured
the caller sends ``X-Rover-Token``; with no token only this machine is served.
Writes add a second, browser-shaped guard as defence in depth: a cross-origin
``Origin`` is refused (403), the body must be ``application/json`` (415), and
each client host gets 30 writes a minute (429 + ``Retry-After``).

Nothing here is read by the model, and a note is never logged or echoed back
by the write route; only the gated summary returns note text.
"""

from __future__ import annotations

import re
import threading
import time
from collections import deque
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from core import usage_log, usage_report

router = APIRouter(prefix="/api/v1", tags=["feedback"])

WRITES_PER_MINUTE = 30
WINDOW_SECONDS = 60.0

_LOCK = threading.Lock()
_HITS: dict[str, deque[float]] = {}

#: Same-origin browser posts from this machine only (http, loopback host, any port).
_ORIGIN_OK = re.compile(r"^http://(?:127\.0\.0\.1|localhost|\[::1\])(?::\d{1,5})?$")


def reset_rate_limiter() -> None:
    """Forget every recorded write (test isolation / operational reset)."""
    with _LOCK:
        _HITS.clear()


def _client_key(request: Request) -> str:
    client = request.scope.get("client")
    if isinstance(client, (tuple, list)) and client:
        return str(client[0] or "unknown")
    return "unknown"


def _rate_check(key: str) -> tuple[bool, int]:
    """Return ``(allowed, retry_after_seconds)`` for one write from ``key``."""
    now = time.monotonic()
    cutoff = now - WINDOW_SECONDS
    with _LOCK:
        hits = _HITS.setdefault(key, deque())
        while hits and hits[0] <= cutoff:
            hits.popleft()
        if len(hits) >= WRITES_PER_MINUTE:
            return False, max(1, int(WINDOW_SECONDS - (now - hits[0]) + 0.999))
        hits.append(now)
        if len(_HITS) > 5000:
            for stale in [k for k, v in _HITS.items() if not v or v[-1] <= cutoff]:
                _HITS.pop(stale, None)
        return True, 0


def _guard_write(request: Request) -> None:
    """Refuse forged browser posts, form posts and bursts before the body is read."""
    origin = (request.headers.get("origin") or "").strip()
    if origin and not _ORIGIN_OK.match(origin):
        raise HTTPException(status_code=403, detail="Forbidden - cross-origin feedback posts are not accepted")
    media = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if media != "application/json":
        raise HTTPException(status_code=415, detail="Content-Type must be application/json")
    allowed, retry_after = _rate_check(_client_key(request))
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Too many feedback writes - try again in a moment",
            headers={"Retry-After": str(retry_after)},
        )


class RatingIn(BaseModel):
    """One explicit verdict. Unknown keys are a 422, never silently kept."""

    model_config = ConfigDict(extra="forbid")

    run_id: str = Field(min_length=8, max_length=37)
    job_id: str | None = Field(default=None, max_length=37)
    surface: Literal["room", "mission"] = "room"
    rating: Literal["up", "down"]
    tags: list[Literal["wrong", "too_long", "didnt_do_it", "slow", "unsafe", "confusing"]] = Field(
        default_factory=list, max_length=usage_log.TAG_MAX
    )
    note: str | None = Field(default=None, max_length=usage_log.NOTE_MAX)

    @field_validator("run_id")
    @classmethod
    def _valid_run_id(cls, value: str) -> str:
        value = value.strip()
        if not usage_log.valid_run_id(value):
            raise ValueError("run_id must look like run_<lowercase id> or job_<lowercase id>")
        return value

    @field_validator("job_id")
    @classmethod
    def _valid_job_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            return None
        if not usage_log.valid_job_id(value):
            raise ValueError("job_id must look like job_<lowercase id> or run_<lowercase id>")
        return value


@router.post("/feedback", dependencies=[Depends(_guard_write)])
def post_feedback(body: RatingIn) -> dict[str, Any]:
    saved = usage_log.record(
        "rating",
        run_id=body.run_id,
        job_id=body.job_id,
        surface=body.surface,
        rating=body.rating,
        tags=list(body.tags),
        note=body.note or "",
    )
    return {"ok": True, "id": body.run_id, "saved": bool(saved)}


@router.get("/feedback/summary")
def feedback_summary(days: int = Query(default=7, ge=1, le=365)) -> dict[str, Any]:
    events = usage_log.read_events(days=days)
    latest: dict[str, dict[str, Any]] = {}
    for event in events:
        if event.get("kind") == "rating" and isinstance(event.get("run_id"), str):
            latest[event["run_id"]] = event

    up = 0
    down = 0
    by_tag: dict[str, int] = {}
    by_day: dict[str, dict[str, int]] = {}
    notes: list[tuple[str, int, str, str, str]] = []
    for index, event in enumerate(latest.values()):
        rating = event.get("rating")
        if rating == "up":
            up += 1
        elif rating == "down":
            down += 1
        else:
            continue
        for tag in event.get("tags") or []:
            if isinstance(tag, str):
                by_tag[tag] = by_tag.get(tag, 0) + 1
        day = str(event.get("ts") or "")[:10]
        if day:
            slot = by_day.setdefault(day, {"up": 0, "down": 0})
            slot[rating] += 1
        note = event.get("note")
        if isinstance(note, str) and note:
            notes.append((str(event.get("ts") or ""), index, event["run_id"], rating, note))

    # Newest first; same-second timestamps break the tie by append order.
    notes.sort(key=lambda item: (item[0], item[1]), reverse=True)
    recent_notes = [
        {"ts": ts, "run_id": run_id, "rating": rating, "note": note}
        for ts, _index, run_id, rating, note in notes[:20]
    ]
    return {
        "up": up,
        "down": down,
        "by_tag": dict(sorted(by_tag.items(), key=lambda kv: (-kv[1], kv[0]))),
        "by_day": {key: by_day[key] for key in sorted(by_day)},
        "recent_notes": recent_notes,
        "totals": {
            "ratings": up + down,
            "up": up,
            "down": down,
            "notes": len(notes),
            "events": len(events),
            "days": days,
        },
    }


@router.get("/usage/report")
def usage_report_view(days: int = Query(default=7, ge=1, le=90)) -> dict[str, Any]:
    """Read-only weekly report; missing stores come back as empty rows, never a 500.

    Unlike ``/feedback/summary`` this response never carries rating notes or any
    message text - only counts, model names, tool names, capped error clusters
    and storage sizes.
    """
    return usage_report.build_report(days=days)
