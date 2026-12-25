"""Read-only "how you use Rover this week" report over the stores Rover already writes.

Nothing is captured, cached or stored here, and nothing makes a network call:
every number is computed from local files on request. A missing, empty or
broken file degrades to an empty section ("no data yet"), never an exception.

Sources (all optional):

* ``data/jobs/jobs.jsonl``                  turns, status, duration, busiest hours, failed-turn errors
* ``data/memory.db`` -> ``token_usage``     tokens and cost per model (sqlite opened read-only)
* ``<ROVER_HOME>/usage/usage_events.jsonl`` ratings (counts only, via ``usage_log.read_events``)
* ``<ROVER_HOME>/logs/permissions.jsonl``   top tools and their decision split
* ``<ROVER_HOME>/memory/approval_requests.json``  approval counts and the oldest pending age
* ``<ROVER_HOME>/logs/runtime_issues.jsonl``     runtime error clusters
* ``<ROVER_HOME>/checkpoints|logs|memory|usage`` and ``data/jobs``  storage sizes

Privacy: the report never carries message or prompt text. A queued row in
``jobs.jsonl`` also holds ``data.text`` (the full prompt); only an allowlist of
scalar fields is copied out of each row and ``data`` is never kept, so no
prompt can reach the result. Rating notes are excluded too - only counts by
rating, tag and day.

Window: ``days`` calendar days ending today in local time (``days=7`` is today
plus the six days before it). ``now`` pins the clock for tests; ``home`` and
``data_dir`` override the resolved roots for tests. Cost is printed as
"free (not metered)" when the stored cost is zero or the row is flagged free,
never as a fabricated dollar amount.

The approval files are read directly (not through ``ApprovalStore``) because
that class creates directories on construction and this module must stay
strictly read-only.
"""

from __future__ import annotations

import collections
import json
import os
import sqlite3
import statistics
from datetime import datetime, time as dtime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Iterator

from core import usage_log
from core.config import config

MIN_DAYS = 1
MAX_DAYS = 90
TOP_TOOL_COUNT = 5
TOP_ERRORS = 3
ERROR_TEXT_MAX = 60
NAME_MAX = 64
MAX_LINES = 200_000
FREE_LABEL = "free (not metered)"

#: (report name, root, subdirectory) - sizes in bytes, missing dirs are "no data yet".
STORAGE_TARGETS: tuple[tuple[str, str, str], ...] = (
    ("checkpoints", "home", "checkpoints"),
    ("logs", "home", "logs"),
    ("memory", "home", "memory"),
    ("usage", "home", "usage"),
    ("data/jobs", "data", "jobs"),
)


# --------------------------------------------------------------------- paths
def default_home() -> Path:
    """Rover home (``ROVER_HOME`` aware), resolved on every call so tests isolate."""
    return Path(usage_log.usage_dir()).expanduser().parent


def default_data_dir() -> Path:
    """The ``data/`` tree (``ROVER_DATA_DIR`` aware), resolved on every call."""
    try:
        return Path(config.data_dir)
    except Exception:
        return Path(__file__).resolve().parent.parent / "data"


# -------------------------------------------------------------------- helpers
def _local_tz() -> tzinfo:
    return datetime.now().astimezone().tzinfo or timezone.utc


def _now_for(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now().astimezone()
    return now if now.tzinfo is not None else now.astimezone()


def _parse_ts(value: Any, tz: tzinfo) -> datetime | None:
    """ISO string (or epoch seconds) to an aware datetime in ``tz``; None when unreadable."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=tz)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        return stamp.replace(tzinfo=tz)
    return stamp.astimezone(tz)


def _iter_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    """Yield dict rows line by line, skipping a truncated/corrupt tail; never raises."""
    try:
        if not path.is_file():
            return
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for index, line in enumerate(fh):
                if index >= MAX_LINES:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if isinstance(row, dict):
                    yield row
    except OSError:
        return


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value:  # NaN
        return None
    return float(value)


def _clean_error(value: Any) -> str:
    """Plain single-line error text capped at ``ERROR_TEXT_MAX`` characters."""
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:ERROR_TEXT_MAX]


def human_bytes(count: Any) -> str:
    """1536 -> '1.5 KB'; whole bytes stay exact ('41 B')."""
    try:
        size = float(max(0, int(count)))
    except (TypeError, ValueError):
        return "0 B"
    if size < 1024:
        return f"{int(size)} B"
    for unit in ("KB", "MB", "GB", "TB"):
        size /= 1024.0
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}"
    return f"{size:.1f} TB"


# ---------------------------------------------------------------------- turns
def _read_jobs(jobs_path: Path, cutoff: datetime, end: datetime, tz: tzinfo) -> tuple[dict[str, dict], dict[str, dict]]:
    """Collect in-window runtime turns and their finished events; ``data`` is never touched."""
    queued: dict[str, dict[str, Any]] = {}
    finished: dict[str, dict[str, Any]] = {}
    for row in _iter_jsonl(jobs_path):
        event = row.get("event")
        job_id = row.get("job_id")
        if not isinstance(job_id, str) or not job_id:
            continue
        if event == "queued":
            if row.get("kind") != "runtime.turn":
                continue
            stamp = _parse_ts(row.get("ts"), tz)
            if stamp is None or stamp < cutoff or stamp > end:
                continue
            queued[job_id] = {"ts": stamp}
        elif event == "finished":
            stamp = _parse_ts(row.get("ts"), tz)
            status = row.get("status")
            duration = _number(row.get("duration_ms"))
            finished[job_id] = {
                "ts": stamp,
                "status": status if isinstance(status, str) else "",
                "duration_ms": duration if duration is not None and duration >= 0 else None,
                "error": _clean_error(row.get("error")),
            }
    return queued, finished


def _turns_section(
    queued: dict[str, dict[str, Any]],
    finished: dict[str, dict[str, Any]],
    start_day: Any,
    days: int,
) -> tuple[dict[str, Any], collections.Counter]:
    per_day: dict[str, dict[str, Any]] = {}
    for offset in range(days):
        day = (start_day + timedelta(days=offset)).isoformat()
        per_day[day] = {"day": day, "turns": 0, "succeeded": 0, "failed": 0, "cancelled": 0, "unfinished": 0}

    total = succeeded = failed = cancelled = unfinished = 0
    durations: list[float] = []
    hours: collections.Counter[int] = collections.Counter()
    turn_errors: collections.Counter[str] = collections.Counter()

    for job_id, info in queued.items():
        stamp = info["ts"]
        slot = per_day.get(stamp.date().isoformat())
        if slot is None:
            continue
        total += 1
        slot["turns"] += 1
        hours[stamp.hour] += 1
        done = finished.get(job_id)
        status = done["status"] if done else ""
        if status == "succeeded":
            succeeded += 1
            slot["succeeded"] += 1
        elif status == "failed":
            failed += 1
            slot["failed"] += 1
            if done and done["error"]:
                turn_errors[done["error"]] += 1
        elif status == "cancelled":
            cancelled += 1
            slot["cancelled"] += 1
        else:
            unfinished += 1
            slot["unfinished"] += 1
        if done and done["duration_ms"] is not None:
            durations.append(done["duration_ms"])

    median_ms = int(round(statistics.median(durations))) if durations else None
    busiest = None
    if hours:
        best_start, best_count = 0, -1
        for start in range(24):
            count = sum(hours[(start + step) % 24] for step in range(3))
            if count > best_count:
                best_start, best_count = start, count
        best_end = (best_start + 3) % 24
        busiest = {
            "start_hour": best_start,
            "end_hour": best_end,
            "label": f"{best_start:02d}:00 to {best_end:02d}:00",
            "turns": best_count,
        }

    section = {
        "total": total,
        "succeeded": succeeded,
        "failed": failed,
        "cancelled": cancelled,
        "unfinished": unfinished,
        "median_duration_ms": median_ms,
        "per_day": [per_day[key] for key in sorted(per_day)],
        "busiest": busiest,
    }
    return section, turn_errors


# --------------------------------------------------------------------- models
def _capture_label(usage_rows: int, turns: int) -> str:
    rows_word = "row" if usage_rows == 1 else "rows"
    turns_word = "turn" if turns == 1 else "turns"
    if turns == 0:
        return f"{usage_rows} usage {rows_word} recorded" if usage_rows else "no usage recorded yet"
    return f"{usage_rows} usage {rows_word} recorded across {turns} {turns_word}"


def _models_section(memory_db: Path, cutoff: datetime, end: datetime, tz: tzinfo) -> tuple[list[dict[str, Any]], int]:
    """Read ``token_usage`` read-only and roll it up per model; returns (models, usage rows in window)."""
    if not memory_db.is_file():
        return [], 0
    by_model: dict[str, dict[str, Any]] = {}
    usage_rows = 0
    try:
        uri = memory_db.resolve().as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            cur = con.execute(
                "SELECT timestamp, model, prompt_tokens, completion_tokens, total_tokens, cost, is_free FROM token_usage"
            )
            for raw_ts, model, prompt, completion, total, cost, is_free in cur.fetchall():
                stamp = _parse_ts(raw_ts, tz)
                if stamp is None or stamp < cutoff or stamp > end:
                    continue
                name = str(model or "").strip()[:NAME_MAX] or "unknown model"
                slot = by_model.setdefault(
                    name,
                    {
                        "model": name,
                        "turns": 0,
                        "prompt_tokens": 0,
                        "completion_tokens": 0,
                        "total_tokens": 0,
                        "cost": 0.0,
                        "all_free": True,
                    },
                )
                prompt_n = max(0, int(_number(prompt) or 0))
                completion_n = max(0, int(_number(completion) or 0))
                total_n = max(0, int(_number(total) or 0))
                cost_n = max(0.0, _number(cost) or 0.0)
                slot["turns"] += 1
                slot["prompt_tokens"] += prompt_n
                slot["completion_tokens"] += completion_n
                slot["total_tokens"] += total_n
                slot["cost"] += cost_n
                # A row counts as free when flagged free or its cost is zero; cost label
                # follows the same rule so an unmetered pooled row never prints "$0.00".
                slot["all_free"] = slot["all_free"] and (bool(is_free) or cost_n == 0.0)
                usage_rows += 1
        finally:
            con.close()
    except Exception:
        return [], 0

    models: list[dict[str, Any]] = []
    for slot in by_model.values():
        cost = round(slot["cost"], 6)
        free = bool(slot["all_free"]) or slot["cost"] <= 0.0
        models.append(
            {
                "model": slot["model"],
                "turns": slot["turns"],
                "prompt_tokens": slot["prompt_tokens"],
                "completion_tokens": slot["completion_tokens"],
                "total_tokens": slot["total_tokens"],
                "cost": cost,
                "cost_label": FREE_LABEL if free else f"${cost:.4f}",
            }
        )
    models.sort(key=lambda item: (-item["total_tokens"], -item["turns"], item["model"]))
    return models, usage_rows


# -------------------------------------------------------------------- ratings
def _ratings_section(cutoff: datetime, tz: tzinfo) -> dict[str, Any]:
    """Counts only: last rating per run id inside the window; no notes ever leave here."""
    latest: dict[str, tuple[dict[str, Any], datetime]] = {}
    for event in usage_log.read_events(None):
        if event.get("kind") != "rating":
            continue
        run_id = event.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            continue
        stamp = _parse_ts(event.get("ts"), tz)
        if stamp is None or stamp < cutoff:
            continue
        latest[run_id] = (event, stamp)

    up = down = 0
    by_tag: collections.Counter[str] = collections.Counter()
    by_day: dict[str, dict[str, int]] = {}
    for event, stamp in latest.values():
        rating = event.get("rating")
        if rating not in ("up", "down"):
            continue
        if rating == "up":
            up += 1
        else:
            down += 1
        for tag in event.get("tags") or []:
            if isinstance(tag, str):
                by_tag[tag] += 1
        slot = by_day.setdefault(stamp.date().isoformat(), {"up": 0, "down": 0})
        slot[rating] += 1
    return {
        "up": up,
        "down": down,
        "by_tag": dict(sorted(by_tag.items(), key=lambda kv: (-kv[1], kv[0]))),
        "by_day": {key: by_day[key] for key in sorted(by_day)},
    }


# ---------------------------------------------------------------------- tools
def _tools_section(permissions_path: Path, cutoff: datetime, end: datetime, tz: tzinfo) -> list[dict[str, Any]]:
    counts: collections.Counter[str] = collections.Counter()
    decisions: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    for row in _iter_jsonl(permissions_path):
        stamp = _parse_ts(row.get("ts"), tz)
        if stamp is None or stamp < cutoff or stamp > end:
            continue
        tool = row.get("tool")
        if not isinstance(tool, str) or not tool.strip():
            continue
        name = tool.strip()[:NAME_MAX]
        counts[name] += 1
        decision = row.get("decision")
        if isinstance(decision, str) and decision in ("ask", "deny", "allow"):
            decisions[name][decision] += 1
    top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_TOOL_COUNT]
    return [
        {
            "tool": name,
            "count": count,
            "ask": decisions[name]["ask"],
            "deny": decisions[name]["deny"],
            "allow": decisions[name]["allow"],
        }
        for name, count in top
    ]


# ------------------------------------------------------------------ approvals
def _approvals_section(requests_path: Path, now: datetime) -> dict[str, Any]:
    out: dict[str, Any] = {
        "pending": 0,
        "expired": 0,
        "oldest_age_hours": None,
        "oldest_created_at": None,
        "approved": 0,
        "denied": 0,
        "total": 0,
        "present": False,
    }
    try:
        if not requests_path.is_file():
            return out
        raw = json.loads(requests_path.read_text(encoding="utf-8"))
    except Exception:
        return out
    requests = raw.get("requests", []) if isinstance(raw, dict) else raw
    if not isinstance(requests, list):
        return out
    out["present"] = True
    tz = now.tzinfo or _local_tz()
    try:
        from core.approval import request_expiry
    except Exception:  # noqa: BLE001 - a missing approval module leaves cards actionable
        request_expiry = None  # type: ignore[assignment]
    oldest: datetime | None = None
    for item in requests:
        if not isinstance(item, dict):
            continue
        out["total"] += 1
        status = item.get("status")
        if status == "approved":
            out["approved"] += 1
        elif status == "denied":
            out["denied"] += 1
        elif status == "pending":
            # A card past its TTL can no longer be approved: report it as
            # expired instead of claiming it is still waiting for a person.
            expired = False
            if request_expiry is not None:
                try:
                    expired = bool(request_expiry(item, now=now).get("expired"))
                except Exception:  # noqa: BLE001
                    expired = False
            if expired:
                out["expired"] += 1
                continue
            out["pending"] += 1
            created = _parse_ts(item.get("created_at"), tz)
            if created is not None and (oldest is None or created < oldest):
                oldest = created
    if oldest is not None:
        out["oldest_created_at"] = oldest.isoformat(timespec="seconds")
        out["oldest_age_hours"] = round(max(0.0, (now - oldest).total_seconds() / 3600.0), 1)
    return out


def _runtime_error_counts(issues_path: Path, cutoff: datetime, end: datetime, tz: tzinfo) -> collections.Counter[str]:
    counts: collections.Counter[str] = collections.Counter()
    for row in _iter_jsonl(issues_path):
        stamp = _parse_ts(row.get("ts"), tz)
        if stamp is None or stamp < cutoff or stamp > end:
            continue
        text = _clean_error(row.get("error"))
        if text:
            counts[text] += 1
    return counts


def _clusters(turn_errors: collections.Counter[str], runtime_errors: collections.Counter[str]) -> list[dict[str, Any]]:
    merged: collections.Counter[str] = collections.Counter()
    merged.update(turn_errors)
    merged.update(runtime_errors)
    out: list[dict[str, Any]] = []
    for text, count in sorted(merged.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_ERRORS]:
        in_turns = turn_errors.get(text, 0) > 0
        in_runtime = runtime_errors.get(text, 0) > 0
        source = "both" if in_turns and in_runtime else ("turns" if in_turns else "runtime")
        out.append({"text": text, "count": count, "source": source})
    return out


# -------------------------------------------------------------------- storage
def _dir_size(path: Path) -> tuple[int, int, bool]:
    """(bytes, file count, exists) walking without following links; unreadable entries skipped."""
    try:
        if not path.is_dir():
            return 0, 0, False
    except OSError:
        return 0, 0, False
    total = 0
    files = 0
    stack = [str(path)]
    while stack:
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                            files += 1
                    except OSError:
                        continue
        except OSError:
            continue
    return total, files, True


def _storage_section(home_path: Path, data_path: Path) -> tuple[list[dict[str, Any]], bool]:
    rows: list[dict[str, Any]] = []
    any_present = False
    for name, root, sub in STORAGE_TARGETS:
        base = home_path if root == "home" else data_path
        size_bytes, files, exists = _dir_size(base / sub)
        any_present = any_present or exists
        rows.append(
            {
                "name": name,
                "bytes": size_bytes,
                "human": human_bytes(size_bytes),
                "files": files,
                "present": exists,
            }
        )
    return rows, any_present


# -------------------------------------------------------------------- report
def _report_days(days: Any) -> int:
    if isinstance(days, bool):
        raise ValueError("days must be between 1 and 90")
    try:
        value = int(days)
    except (TypeError, ValueError):
        raise ValueError("days must be between 1 and 90") from None
    if value != days or not (MIN_DAYS <= value <= MAX_DAYS):
        raise ValueError("days must be between 1 and 90")
    return value


def build_report(
    days: int = 7,
    now: datetime | None = None,
    *,
    home: str | os.PathLike[str] | None = None,
    data_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Build the weekly usage report over existing local data; never raises on missing files."""
    window_days = _report_days(days)
    now_dt = _now_for(now)
    tz = now_dt.tzinfo or _local_tz()
    start_day = now_dt.date() - timedelta(days=window_days - 1)
    cutoff = datetime.combine(start_day, dtime.min, tzinfo=tz)
    home_path = Path(home).expanduser() if home is not None else default_home()
    data_path = Path(data_dir).expanduser() if data_dir is not None else default_data_dir()

    jobs_path = data_path / "jobs" / "jobs.jsonl"
    memory_db = data_path / "memory.db"
    requests_path = home_path / "memory" / "approval_requests.json"
    permissions_path = home_path / "logs" / "permissions.jsonl"
    issues_path = home_path / "logs" / "runtime_issues.jsonl"

    # Turns + turn error clusters + busiest hours (one pass over jobs.jsonl).
    turn_errors: collections.Counter[str] = collections.Counter()
    try:
        queued, finished = _read_jobs(jobs_path, cutoff, now_dt, tz)
        turns, turn_errors = _turns_section(queued, finished, start_day, window_days)
    except Exception:
        turns = _turns_section({}, {}, start_day, window_days)[0]

    # Models + cost; capture stats say how many turns actually reported usage.
    models: list[dict[str, Any]] = []
    usage_rows = 0
    try:
        models, usage_rows = _models_section(memory_db, cutoff, now_dt, tz)
    except Exception:
        models, usage_rows = [], 0
    capture = {"usage_rows": usage_rows, "turns": turns["total"], "label": _capture_label(usage_rows, turns["total"])}

    # Ratings: counts only.
    try:
        ratings = _ratings_section(cutoff, tz)
    except Exception:
        ratings = {"up": 0, "down": 0, "by_tag": {}, "by_day": {}}

    # Tools.
    try:
        top_tools = _tools_section(permissions_path, cutoff, now_dt, tz)
    except Exception:
        top_tools = []

    # Approvals.
    try:
        approvals = _approvals_section(requests_path, now_dt)
    except Exception:
        approvals = {
            "pending": 0,
            "expired": 0,
            "oldest_age_hours": None,
            "oldest_created_at": None,
            "approved": 0,
            "denied": 0,
            "total": 0,
            "present": False,
        }

    # Errors: failed turns + runtime issues, capped plain text clusters.
    try:
        runtime_errors = _runtime_error_counts(issues_path, cutoff, now_dt, tz)
        errors = _clusters(turn_errors, runtime_errors)
    except Exception:
        errors = []

    # Storage sizes.
    try:
        storage, storage_present = _storage_section(home_path, data_path)
    except Exception:
        storage, storage_present = (
            [{"name": name, "bytes": 0, "human": human_bytes(0), "files": 0, "present": False} for name, _r, _s in STORAGE_TARGETS],
            False,
        )

    flags = {
        "turns": turns["total"] == 0,
        "models": not models,
        "ratings": (ratings["up"] + ratings["down"]) == 0,
        "tools": not top_tools,
        "approvals": approvals["total"] == 0,
        "errors": not errors,
        "storage": not storage_present,
    }
    flags["all"] = all(flags.values())

    return {
        "window_days": window_days,
        "generated_at": now_dt.isoformat(timespec="seconds"),
        "turns": turns,
        "models": models,
        "capture": capture,
        "ratings": ratings,
        "top_tools": top_tools,
        "approvals": approvals,
        "errors": errors,
        "storage": storage,
        "empty": flags,
    }


def count_answered_turns(
    days: int = usage_log.RETENTION_DAYS,
    now: datetime | None = None,
    *,
    home: str | os.PathLike[str] | None = None,
    data_dir: str | os.PathLike[str] | None = None,
) -> int:
    """Succeeded runtime turns in recent local history (the survey's "8 replies" gate).

    Counts allowlisted job fields only - a queued ``data.text`` is never read.
    Missing or broken files mean 0, never an exception.
    """
    try:
        window_days = max(1, min(int(days), usage_log.RETENTION_DAYS))
    except (TypeError, ValueError):
        window_days = usage_log.RETENTION_DAYS
    now_dt = _now_for(now)
    tz = now_dt.tzinfo or _local_tz()
    start_day = now_dt.date() - timedelta(days=window_days - 1)
    cutoff = datetime.combine(start_day, dtime.min, tzinfo=tz)
    data_path = Path(data_dir).expanduser() if data_dir is not None else default_data_dir()
    try:
        queued, finished = _read_jobs(data_path / "jobs" / "jobs.jsonl", cutoff, now_dt, tz)
    except Exception:
        return 0
    return sum(1 for job_id in queued if (finished.get(job_id) or {}).get("status") == "succeeded")
