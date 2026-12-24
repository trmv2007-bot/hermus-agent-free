"""Feedback surface: explicit Helpful / Not helpful verdicts on Room replies.

* ``POST /api/v1/feedback``           record one rating (append-only, local)
* ``GET  /api/v1/feedback/summary``   roll-up for the Diagnostics report (only route with notes)
* ``GET  /api/v1/usage/report``       "How you use Rover this week" over existing local data
  (read-only, counts only, no message or prompt text - built by ``core/usage_report.py``)
* ``GET  /api/v1/usage/export/preview`` redacted export text (md or json); writes nothing
* ``POST /api/v1/usage/export``       writes the same text to ``~/.rover/exports/`` (newest 10 kept)
* ``GET  /api/v1/usage/survey``       one-time survey state (asked once, never again after any answer)
* ``POST /api/v1/usage/survey``       records the one-time answer (idempotent once answered)
* ``GET|POST /api/v1/usage/settings`` feedback opt-out (``enabled``) and survey reset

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
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from core import usage_export, usage_log, usage_report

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


# ------------------------------------------------------------------- export
@router.get("/usage/export/preview")
def usage_export_preview(
    days: int = Query(default=7, ge=1, le=90),
    format: Literal["md", "json"] = Query(default="md"),
) -> dict[str, Any]:
    """Redacted export text for review; strictly read-only, writes no file."""
    try:
        return usage_export.build_export_text(days=days, format=format)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


class ExportIn(BaseModel):
    """Save request: days window and file format only; unknown keys are a 422."""

    model_config = ConfigDict(extra="forbid")

    days: int = Field(default=7, ge=1, le=90)
    format: Literal["md", "json"] = "md"


@router.post("/usage/export", dependencies=[Depends(_guard_write)])
def usage_export_save(body: ExportIn) -> dict[str, Any]:
    """Write the redacted export under the Rover home and keep the newest 10 files."""
    try:
        saved = usage_export.save_export(days=body.days, format=body.format)
    except usage_export.ExportError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return {"ok": True, "path": saved["path"], "bytes": saved["bytes"]}


# ------------------------------------------------------------- one-time survey
def _survey_answer_for(version: str) -> str | None:
    """Recorded answer or dismissal for one survey version, from either store."""
    settings = usage_log.get_settings()
    answer = settings.get("survey_answers", {}).get(version)
    if answer in usage_log.SURVEY_ANSWERS:
        return answer
    row = usage_log.latest_by_run("ui_survey").get(version)
    if isinstance(row, dict) and row.get("answer") in usage_log.SURVEY_ANSWERS:
        return row["answer"]
    return None


def _survey_payload() -> dict[str, Any]:
    state = usage_log.survey_state()
    settings = usage_log.get_settings()
    enabled = bool(settings.get("enabled", True))
    try:
        replies = usage_report.count_answered_turns()
    except Exception:
        replies = 0
    threshold = usage_log.SURVEY_MIN_REPLIES
    return {
        "version": state["version"],
        "answered": state["answered"],
        "answer": state["answer"],
        "enabled": enabled,
        "replies": replies,
        "threshold": threshold,
        "needs_prompt": bool(enabled and not state["answered"] and replies >= threshold),
    }


class SurveyIn(BaseModel):
    """One survey answer; unknown keys are a 422."""

    model_config = ConfigDict(extra="forbid")

    answer: Literal["useful", "too_complicated", "not_sure", "dismissed"]
    note: str | None = Field(default=None, max_length=usage_log.NOTE_MAX)
    version: str | None = Field(default=None, max_length=8)

    @field_validator("version")
    @classmethod
    def _valid_version(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not usage_log.VERSION_RE.fullmatch(value):
            raise ValueError("version must look like v1")
        return value


@router.get("/usage/survey")
def usage_survey_state() -> dict[str, Any]:
    """Whether to show the one-time card: only after 8 replies and only once ever."""
    return _survey_payload()


@router.post("/usage/survey", dependencies=[Depends(_guard_write)])
def usage_survey_answer(body: SurveyIn) -> dict[str, Any]:
    """Record the survey once; after any answer or dismissal the existing state wins."""
    version = body.version or usage_log.survey_state()["version"]
    existing = _survey_answer_for(version)
    if existing is not None:
        return {"ok": True, "saved": False, "already": True, "version": version, "answer": existing}
    saved = usage_log.record("ui_survey", version=version, answer=body.answer, note=body.note or "")
    if not saved:
        raise HTTPException(status_code=500, detail="Could not save the survey answer on this PC")
    return {"ok": True, "saved": True, "already": False, "version": version, "answer": body.answer}


# ------------------------------------------------------------------- settings
class UsageSettingsIn(BaseModel):
    """Edge-triggered settings: ``{"enabled": bool}`` and/or ``{"reset_survey": true}``."""

    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool | None = None
    reset_survey: StrictBool = False


@router.get("/usage/settings")
def usage_settings_view() -> dict[str, Any]:
    settings = usage_log.get_settings()
    return {"enabled": bool(settings.get("enabled", True)), "survey_version": usage_log.current_survey_version(settings)}


@router.post("/usage/settings", dependencies=[Depends(_guard_write)])
def usage_settings_update(body: UsageSettingsIn) -> dict[str, Any]:
    if body.enabled is None and not body.reset_survey:
        raise HTTPException(status_code=422, detail="Nothing to change: send enabled or reset_survey")
    if body.enabled is not None:
        usage_log.update_settings(enabled=body.enabled)
    if body.reset_survey:
        usage_log.reset_survey()
    settings = usage_log.get_settings()
    return {"ok": True, "enabled": bool(settings.get("enabled", True)), "survey_version": usage_log.current_survey_version(settings)}
