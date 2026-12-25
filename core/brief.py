"""Morning brief and evening digest for the Room (roadmap item 9).

``build_brief`` is one read-only projection over stores Rover already writes:

* tasks    -> ``data/personal_os.json`` (open count, the next task)
* notes    -> ``data/notes.json`` (notes saved today, evening only)
* goals    -> ``<ROVER_HOME>/missions/*.json`` (in progress / blocked counts)
* approvals-> ``<ROVER_HOME>/memory/approval_requests.json`` (pending count)
* turns    -> ``data/jobs/jobs.jsonl`` (runtime turns yesterday / today)
* pc       -> ``data/awareness/journal.jsonl`` (optional, only when the caller
  asks with ``awareness=True``: minutes at the PC today/yesterday and a
  low-battery note; see ``core/awareness/brief_feed.py``)

Nothing is written, cached or generated ahead of time, and nothing calls a
model or the network: the brief is computed when the Room asks for it. Missing,
empty or corrupt stores simply contribute no line, and the result is always a
well-formed payload. Every store is read directly as JSON/JSONL (the store
classes create directories or hold live state on construction), reusing the
read helpers ``core/usage_report.py`` already proved for the same files.

Windows (local time of ``now``):

* morning  05:00-11:00 -> kind ``"morning"``, title ``"Morning brief"``
* evening  17:00-22:00 -> kind ``"evening"``, title ``"Evening digest"``
* otherwise              -> kind ``"none"``, no lines (``quiet`` is true during
  the quiet hours 22:00-05:00 and false in the midday gap)

There is no scheduler hook here on purpose: the brief is pull-first. The Room
asks once when it opens; a client-side per-day dismissal in localStorage is
the whole "one card, dismissible" mechanism, so the server stays read-only.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any

from core import usage_report
from core.awareness import brief_feed as awareness_brief

#: Local-time windows, half-open ``[start, end)`` in hours.
MORNING_START, MORNING_END = 5, 11
EVENING_START, EVENING_END = 17, 22
QUIET_START, QUIET_END = 22, 5

MAX_LINES = 5
TEXT_MAX = 70

MORNING_TITLE = "Morning brief"
EVENING_TITLE = "Evening digest"

#: ``MissionState`` values that mean "still being worked on" (core/mission.py).
_ACTIVE_GOAL_STATES = {
    "pending",
    "requirements",
    "planning",
    "executing",
    "observing",
    "verifying",
    "diagnosing",
    "repairing",
    "continuing",
}
_DONE_TASK_STATES = {"done", "completed", "cancelled"}
_PRIORITY_ORDER = {"urgent": 0, "high": 1, "normal": 2, "low": 3}


# --------------------------------------------------------------------- helpers
def _window(now_dt: datetime) -> tuple[str, bool]:
    """(kind, quiet) for an aware local datetime. Quiet hours are 22:00-05:00."""
    hour = now_dt.hour
    quiet = hour >= QUIET_START or hour < QUIET_END
    if MORNING_START <= hour < MORNING_END:
        return "morning", False
    if EVENING_START <= hour < EVENING_END:
        return "evening", False
    return "none", quiet


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def _short(value: Any, cap: int = TEXT_MAX) -> str:
    """One plain line, capped with three dots (never a newline or a control char)."""
    raw = "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in str(value or ""))
    text = " ".join(raw.split())
    if len(text) <= cap:
        return text
    return text[: cap - 3].rstrip() + "..."


def _count_line(count: int, one: str, many: str) -> str:
    return one if count == 1 else many.format(n=count)


# -------------------------------------------------------------------- sections
def _task_lines(data_path: Path) -> list[str]:
    """Open task count and the next task to do (highest priority, then earliest due)."""
    raw = _read_json(data_path / "personal_os.json")
    if not isinstance(raw, list):
        return []
    open_rows: list[dict[str, Any]] = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        if not _short(row.get("title")):
            continue
        if str(row.get("status") or "open").strip().lower() in _DONE_TASK_STATES:
            continue
        open_rows.append(row)
    if not open_rows:
        return []

    def _key(row: dict[str, Any]) -> tuple[int, str, float]:
        priority = _PRIORITY_ORDER.get(str(row.get("priority") or "normal").strip().lower(), 2)
        due = str(row.get("due") or "9999")
        try:
            created = float(row.get("created_at") or 0)
        except (TypeError, ValueError):
            created = 0.0
        return (priority, due, created)

    open_rows.sort(key=_key)
    total = len(open_rows)
    next_title = _short(open_rows[0].get("title"))
    what = _count_line(total, "1 open task", "{n} open tasks")
    return [f"{what} - next: {next_title}"]


def _approval_lines(home_path: Path, now_dt: datetime) -> list[str]:
    """Pending approval requests, read the same way the weekly usage report reads them."""
    section = usage_report._approvals_section(home_path / "memory" / "approval_requests.json", now_dt)
    pending = int(section.get("pending") or 0)
    if pending <= 0:
        return []
    return [_count_line(pending, "You have 1 approval waiting.", "You have {n} approvals waiting.")]


#: A blocked goal older than this with no approval waiting is history, not a
#: call to action. The Goals tab folds the same window behind "Show N old/blocked".
BLOCKED_GOAL_DAYS = 7
_GOAL_STAMP_FIELDS = ("updated_at", "finished_at", "started_at", "created_at", "created")


def _goal_stamp_ms(raw: dict[str, Any], tz: Any) -> float | None:
    newest: datetime | None = None
    for key in _GOAL_STAMP_FIELDS:
        value = raw.get(key)
        # Mission records carry epoch milliseconds in some fields; _parse_ts
        # reads plain numbers as seconds.
        if isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) >= 1e11:
            value = value / 1000.0
        parsed = usage_report._parse_ts(value, tz)
        if parsed is not None and (newest is None or parsed > newest):
            newest = parsed
    return newest.timestamp() if newest is not None else None


def _pending_approval_ids(home_path: Path | None, now_dt: datetime) -> set[str] | None:
    """IDs of approval requests still waiting on a person, or None if unknowable.

    A blocked goal keeps its ``approval_request`` link even after the request
    is approved, denied or expires, so the link alone does not prove work is
    waiting. When the requests store can be read only a pending, unexpired
    request counts; when it cannot, the link is trusted as before.
    """
    if home_path is None:
        return None
    path = home_path / "memory" / "approval_requests.json"
    try:
        if not path.is_file():
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - a broken store leaves the link trusted
        return None
    requests = raw.get("requests", []) if isinstance(raw, dict) else raw
    if not isinstance(requests, list):
        return None
    try:
        from core.approval import request_expiry
    except Exception:  # noqa: BLE001
        request_expiry = None  # type: ignore[assignment]
    ids: set[str] = set()
    for item in requests:
        if not isinstance(item, dict) or item.get("status") != "pending":
            continue
        rid = item.get("id")
        if not isinstance(rid, str) or not rid:
            continue
        expired = False
        if request_expiry is not None:
            try:
                expired = bool(request_expiry(item, now=now_dt).get("expired"))
            except Exception:  # noqa: BLE001
                expired = False
        if not expired:
            ids.add(rid)
    return ids


def _goal_lines(missions_path: Path, now_dt: datetime, home_path: Path | None = None) -> list[str]:
    """Counts of goals in progress and blocked that still want a person.

    Only blocked goals touched in the last ``BLOCKED_GOAL_DAYS`` days, waiting
    on a pending unexpired approval request, or with no readable timestamp
    count as blocked - an unknown age is not the same as stale. Long-since
    blocked history stays out of the brief so it never leads with a number
    nobody can act on.
    """
    try:
        if not missions_path.is_dir():
            return []
        files = list(missions_path.glob("*.json"))
    except OSError:
        return []
    tz = now_dt.tzinfo or usage_report._local_tz()
    now_s = now_dt.timestamp()
    window_s = BLOCKED_GOAL_DAYS * 24 * 60 * 60
    pending_ids = _pending_approval_ids(home_path, now_dt)
    active = blocked = 0
    for path in files:
        raw = _read_json(path)
        if not isinstance(raw, dict):
            continue
        state = str(raw.get("state") or "").strip().lower()
        if state == "blocked":
            approval = raw.get("approval_request")
            aid = approval.get("id") if isinstance(approval, dict) else approval
            waiting = bool(aid) and (pending_ids is None or str(aid) in pending_ids)
            if waiting:
                blocked += 1
                continue
            stamp = _goal_stamp_ms(raw, tz)
            if stamp is None or (now_s - stamp) <= window_s:
                blocked += 1
        elif state in _ACTIVE_GOAL_STATES:
            active += 1
    lines: list[str] = []
    if blocked:
        lines.append(_count_line(blocked, "1 goal is blocked.", "{n} goals are blocked."))
    if active:
        lines.append(_count_line(active, "1 goal is in progress.", "{n} goals are in progress."))
    return lines


def _turns_between(jobs_path: Path, start: datetime, end: datetime, tz: Any) -> int:
    """Runtime turns queued in ``[start, end)``; usage_report owns the jobs.jsonl parsing."""
    try:
        queued, _finished = usage_report._read_jobs(jobs_path, start, end, tz)
    except Exception:  # noqa: BLE001 - a broken log is no turns, never a failed brief
        return 0
    return len(queued)


def _completed_today(data_path: Path, day_start: datetime, now_dt: datetime, tz: Any) -> int:
    raw = _read_json(data_path / "personal_os.json")
    if not isinstance(raw, list):
        return 0
    count = 0
    for row in raw:
        if not isinstance(row, dict):
            continue
        stamp = usage_report._parse_ts(row.get("completed_at"), tz)
        if stamp is not None and day_start <= stamp <= now_dt:
            count += 1
    return count


def _notes_today(data_path: Path, day_start: datetime, now_dt: datetime, tz: Any) -> int:
    raw = _read_json(data_path / "notes.json")
    if not isinstance(raw, list):
        return 0
    count = 0
    for row in raw:
        if not isinstance(row, dict) or not isinstance(row.get("text"), str):
            continue
        stamp = usage_report._parse_ts(row.get("created_at"), tz)
        if stamp is not None and day_start <= stamp <= now_dt:
            count += 1
    return count


def _safe(build, *args: Any) -> list[str]:
    try:
        return list(build(*args))
    except Exception:  # noqa: BLE001 - one unreadable store must never fail the whole brief
        return []


def _safe_count(count, *args: Any) -> int:
    try:
        return int(count(*args))
    except Exception:  # noqa: BLE001
        return 0


def _awareness_lines(
    awareness: Any,
    *,
    kind: str,
    data_path: Path,
    now_dt: datetime,
    day_start: datetime,
) -> list[str]:
    """Optional PC-signal lines (battery first, then minutes at the PC), else [].

    ``None``/``False``  no lines, nothing is read (the default)
    ``True``            read the awareness journal under ``data_path``
    a mapping           use the injected snapshot as-is (tests, other callers)
    """
    try:
        if awareness is True:
            return list(awareness_brief.brief_lines(data_path, now=now_dt, day_start=day_start, kind=kind))
        if isinstance(awareness, Mapping):
            return list(awareness_brief.lines_from_snapshot(kind, awareness))
    except Exception:  # noqa: BLE001 - PC lines are optional, never a failed brief
        return []
    return []


# --------------------------------------------------------------------- build
def build_brief(
    now: datetime | None = None,
    *,
    data_dir: str | Path | None = None,
    home: str | Path | None = None,
    missions_dir: str | Path | None = None,
    awareness: bool | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build today's brief (or digest) from existing local stores; never raises.

    ``now`` pins the clock for tests (naive means local time). ``data_dir``,
    ``home`` and ``missions_dir`` override the resolved roots for tests.
    ``awareness`` opts in to the PC-signal lines: leave it unset for no PC
    lines at all, pass ``True`` to read the awareness journal under the data
    directory, or pass a snapshot mapping to inject one (see
    ``core/awareness/brief_feed.py``).
    """
    now_dt = usage_report._now_for(now)
    tz = now_dt.tzinfo or usage_report._local_tz()
    try:
        data_path = Path(data_dir).expanduser() if data_dir is not None else usage_report.default_data_dir()
    except Exception:  # noqa: BLE001
        data_path = Path("data")
    try:
        home_path = Path(home).expanduser() if home is not None else usage_report.default_home()
    except Exception:  # noqa: BLE001
        home_path = Path("~/.rover").expanduser()
    missions_path = Path(missions_dir).expanduser() if missions_dir is not None else home_path / "missions"

    kind, quiet = _window(now_dt)
    result: dict[str, Any] = {
        "kind": kind,
        "title": "",
        "lines": [],
        "quiet": quiet,
        "generated_at": now_dt.isoformat(timespec="seconds"),
        "local_date": now_dt.date().isoformat(),
    }
    if kind == "none":
        return result

    day_start = datetime.combine(now_dt.date(), dtime.min, tzinfo=tz)
    jobs_path = data_path / "jobs" / "jobs.jsonl"

    tasks = _safe(_task_lines, data_path)
    approvals = _safe(_approval_lines, home_path, now_dt)
    goals = _safe(_goal_lines, missions_path, now_dt, home_path)
    aware = _awareness_lines(awareness, kind=kind, data_path=data_path, now_dt=now_dt, day_start=day_start)
    battery = [line for line in aware if line.startswith("Battery is at ")]
    pc = [line for line in aware if not line.startswith("Battery is at ")]

    activity: list[str] = []
    if kind == "morning":
        # Yesterday's local day is [day_start - 1 day, day_start).
        y_start = day_start - timedelta(days=1)
        turns = _turns_between(jobs_path, y_start, day_start, tz)
        if turns > 0:
            activity.append(_count_line(turns, "Yesterday you asked Rover 1 thing.", "Yesterday you asked Rover {n} things."))
        # Low battery sits high (it is rare and timely); the minutes-at-the-PC
        # line is the last thing dropped when the card is full.
        lines = (tasks + approvals + battery + goals + activity + pc)[:MAX_LINES]
        if not lines:
            lines = ["Nothing new since yesterday."]
        result["title"] = MORNING_TITLE
    else:
        turns = _turns_between(jobs_path, day_start, now_dt, tz)
        if turns > 0:
            activity.append(_count_line(turns, "You asked Rover 1 thing today.", "You asked Rover {n} things today."))
        done_count = _safe_count(_completed_today, data_path, day_start, now_dt, tz)
        if done_count > 0:
            activity.append(_count_line(done_count, "You finished 1 task today.", "You finished {n} tasks today."))
        notes_count = _safe_count(_notes_today, data_path, day_start, now_dt, tz)
        if notes_count > 0:
            activity.append(_count_line(notes_count, "You saved 1 note today.", "You saved {n} notes today."))
        lines = (activity + battery + tasks + approvals + goals + pc)[:MAX_LINES]
        if not lines:
            lines = ["Nothing new today."]
        result["title"] = EVENING_TITLE

    result["lines"] = lines
    return result


__all__ = [
    "EVENING_END",
    "EVENING_START",
    "EVENING_TITLE",
    "MAX_LINES",
    "MORNING_END",
    "MORNING_START",
    "MORNING_TITLE",
    "QUIET_END",
    "QUIET_START",
    "build_brief",
]
