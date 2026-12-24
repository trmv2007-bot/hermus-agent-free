"""Local, append-only usage events: explicit feedback the machine cannot infer.

One JSONL file under the Rover home (never the repo's ``data/``):

    <ROVER_HOME>/usage/usage_events.jsonl
    <ROVER_HOME>/usage/settings.json      {"enabled": true, "survey_version": "v1"}

Closed set of kinds and allowlisted keys; ``record()`` drops anything else.
Nothing here is ever shown to the model, nothing makes a network call, and
every failure is swallowed: telemetry must never break a turn.

* ``rating``    -- a click on Helpful / Not helpful for one run id
* ``turn_mark`` -- client-measured time-to-first-token (no text)
* ``ui_survey`` -- the one-time "how does this feel" answer

Retention: events older than 180 days are dropped on the first append of a
process (and by ``prune()`` on demand). Size cap: the file rotates to
``usage_events.jsonl.1`` at 1 MB so the pair never exceeds ~2 MB.
"""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

KINDS = ("rating", "turn_mark", "ui_survey")
RATINGS = ("up", "down")
SURFACES = ("room", "mission")
TAGS = ("wrong", "too_long", "didnt_do_it", "slow", "unsafe", "confusing")
SURVEY_ANSWERS = ("useful", "too_complicated", "not_sure", "dismissed")

EVENTS_NAME = "usage_events.jsonl"
SETTINGS_NAME = "settings.json"
DEFAULT_SETTINGS: dict[str, Any] = {"enabled": True, "survey_version": "v1", "survey_answers": {}}
SURVEY_MIN_REPLIES = 8

RUN_ID_RE = re.compile(r"(?:run|job)_[a-z0-9]{4,32}")
JOB_ID_RE = re.compile(r"(?:run|job)_[a-z0-9]{4,32}")
TIER_RE = re.compile(r"[a-z0-9_\-]{1,32}")
VERSION_RE = re.compile(r"[a-z0-9]{1,8}")

NOTE_MAX = 280
TAG_MAX = 3
RETENTION_DAYS = 180
MAX_BYTES = 1024 * 1024

_LOCK = threading.RLock()
_PRUNED: set[str] = set()


# ------------------------------------------------------------------ helpers
def _now() -> datetime:
    return datetime.now().astimezone()


def _now_iso() -> str:
    return _now().isoformat(timespec="seconds")


def usage_dir() -> Path:
    """``<ROVER_HOME>/usage`` -- resolved on every call so tests isolate cleanly."""
    raw = os.environ.get("ROVER_HOME")
    if raw:
        return Path(raw).expanduser() / "usage"
    try:
        from core.workspace import workspace

        return Path(workspace.base_dir).expanduser() / "usage"
    except Exception:
        return Path("~/.rover").expanduser() / "usage"


def events_path() -> Path:
    return usage_dir() / EVENTS_NAME


def settings_path() -> Path:
    return usage_dir() / SETTINGS_NAME


def valid_run_id(value: Any) -> bool:
    return isinstance(value, str) and RUN_ID_RE.fullmatch(value) is not None


def valid_job_id(value: Any) -> bool:
    return isinstance(value, str) and JOB_ID_RE.fullmatch(value) is not None


def _clean_note(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    line = re.sub(r"[\x00-\x1f\x7f]+", " ", value)
    line = re.sub(r"\s+", " ", line).strip()
    return line[:NOTE_MAX]


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.astimezone()
    return stamp


def _now_for(now: datetime | None) -> datetime:
    if now is None:
        return _now()
    return now if now.tzinfo is not None else now.astimezone()


# ----------------------------------------------------------------- settings
def get_settings() -> dict[str, Any]:
    """Read ``usage/settings.json``; a missing or broken file means defaults."""
    out: dict[str, Any] = {**DEFAULT_SETTINGS, "survey_answers": {}}
    try:
        path = settings_path()
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if isinstance(raw.get("enabled"), bool):
                    out["enabled"] = raw["enabled"]
                if isinstance(raw.get("survey_version"), str):
                    version = raw["survey_version"].strip()
                    if VERSION_RE.fullmatch(version):
                        out["survey_version"] = version
                answers = raw.get("survey_answers")
                if isinstance(answers, dict):
                    for version, answer in answers.items():
                        if isinstance(version, str) and VERSION_RE.fullmatch(version) and answer in SURVEY_ANSWERS:
                            out["survey_answers"][version] = answer
    except Exception:
        pass
    return out


def _write_settings(data: dict[str, Any]) -> None:
    """Replace ``settings.json`` atomically; never raises."""
    try:
        path = settings_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass


def _ensure_settings() -> None:
    try:
        path = settings_path()
        if not path.exists():
            _write_settings({**DEFAULT_SETTINGS, "survey_answers": {}})
    except Exception:
        pass


def update_settings(*, enabled: bool | None = None, survey_version: str | None = None) -> dict[str, Any]:
    """Persist an opt-out or survey version change; returns the new settings."""
    with _LOCK:
        current = get_settings()
        if enabled is not None:
            current["enabled"] = bool(enabled)
        if isinstance(survey_version, str) and VERSION_RE.fullmatch(survey_version.strip()):
            current["survey_version"] = survey_version.strip()
        _write_settings(current)
        return current


def current_survey_version(settings: dict[str, Any] | None = None) -> str:
    data = settings if settings is not None else get_settings()
    version = data.get("survey_version") or "v1"
    return version if isinstance(version, str) and VERSION_RE.fullmatch(version) else "v1"


def survey_state() -> dict[str, Any]:
    """Has the current survey version been answered or dismissed?

    The answer is stored in two places: the append-only event log and
    ``settings.json`` (``survey_answers``), so an old answer survives retention
    pruning and rotation. Any recorded answer, including ``dismissed``, counts.
    """
    settings = get_settings()
    version = current_survey_version(settings)
    answer = settings["survey_answers"].get(version)
    if answer not in SURVEY_ANSWERS:
        answer = None
        latest = latest_by_run("ui_survey")
        row = latest.get(version)
        if isinstance(row, dict) and row.get("answer") in SURVEY_ANSWERS:
            answer = row["answer"]
    return {"version": version, "answered": answer is not None, "answer": answer}


def reset_survey() -> str:
    """Forget the current survey answer by moving to the next unasked version."""
    with _LOCK:
        settings = get_settings()
        used = set(settings["survey_answers"]) | set(latest_by_run("ui_survey"))
        current = current_survey_version(settings)
        candidate = "v1"
        match = re.fullmatch(r"v(\d+)", current)
        if match:
            number = int(match.group(1))
            while f"v{number}" in used:
                number += 1
            candidate = f"v{number}"
        else:
            while candidate in used:
                match = re.fullmatch(r"v(\d+)", candidate)
                candidate = f"v{(int(match.group(1)) + 1) if match else 2}"
        settings["survey_version"] = candidate
        _write_settings(settings)
        return candidate


# ------------------------------------------------------------------ cleaning
def _clean(kind: str, fields: dict[str, Any]) -> dict[str, Any] | None:
    """Return only allowlisted, validated keys for ``kind`` or None to drop it."""
    if kind == "rating":
        run_id = fields.get("run_id")
        if not valid_run_id(run_id):
            return None
        rating = fields.get("rating")
        if rating not in RATINGS:
            return None
        surface = fields.get("surface") or "room"
        if surface not in SURFACES:
            return None
        out: dict[str, Any] = {"run_id": run_id, "surface": surface, "rating": rating}
        job_id = fields.get("job_id")
        if valid_job_id(job_id):
            out["job_id"] = job_id
        tags = fields.get("tags")
        clean_tags: list[str] = []
        if isinstance(tags, (list, tuple)):
            for tag in tags:
                if tag in TAGS and tag not in clean_tags:
                    clean_tags.append(tag)
        if clean_tags:
            out["tags"] = clean_tags[:TAG_MAX]
        note = _clean_note(fields.get("note"))
        if note:
            out["note"] = note
        return out

    if kind == "turn_mark":
        run_id = fields.get("run_id")
        if not valid_run_id(run_id):
            return None
        out = {"run_id": run_id}
        for key in ("ttft_ms", "total_ms"):
            value = fields.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            out[key] = int(max(0, min(600_000, round(value))))
        tier = fields.get("tier")
        if isinstance(tier, str) and TIER_RE.fullmatch(tier):
            out["tier"] = tier
        return out

    if kind == "ui_survey":
        version = fields.get("version")
        if not isinstance(version, str) or VERSION_RE.fullmatch(version) is None:
            return None
        answer = fields.get("answer")
        if answer not in SURVEY_ANSWERS:
            return None
        out = {"version": version, "answer": answer}
        note = _clean_note(fields.get("note"))
        if note:
            out["note"] = note
        return out

    return None


# ------------------------------------------------------------- file scanning
def _event_files() -> list[Path]:
    main = events_path()
    old = main.with_name(main.name + ".1")
    return [old, main]


def _scan(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        if not path.exists():
            return rows
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if isinstance(row, dict) and row.get("kind") in KINDS:
                    rows.append(row)
    except Exception:
        pass
    return rows


def read_events(days: int | float | None = None) -> list[dict[str, Any]]:
    """All readable events, oldest file first; ``days`` keeps a recent window."""
    try:
        cutoff = None
        if days is not None:
            cutoff = _now() - timedelta(days=float(days))
        out: list[dict[str, Any]] = []
        for path in _event_files():
            for row in _scan(path):
                if cutoff is not None:
                    stamp = _parse_ts(row.get("ts"))
                    if stamp is None or stamp < cutoff:
                        continue
                out.append(row)
        return out
    except Exception:
        return []


def latest_by_run(kind: str = "rating") -> dict[str, dict[str, Any]]:
    """Last event per key: ``run_id`` for ratings/marks, ``version`` for surveys."""
    key_field = "version" if kind == "ui_survey" else "run_id"
    latest: dict[str, dict[str, Any]] = {}
    for row in read_events(None):
        if row.get("kind") != kind:
            continue
        key = row.get(key_field)
        if isinstance(key, str) and key:
            latest[key] = row
    return latest


def _prune_file(path: Path, cutoff: datetime) -> int:
    dropped = 0
    if not path.exists():
        return 0
    keep: list[str] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                text = line.strip()
                if not text:
                    continue
                try:
                    row = json.loads(text)
                except (ValueError, TypeError):
                    row = None
                stamp = _parse_ts(row.get("ts")) if isinstance(row, dict) else None
                if stamp is None or stamp < cutoff:
                    dropped += 1
                else:
                    keep.append(json.dumps(row, ensure_ascii=False, separators=(",", ":")))
        if dropped:
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(("\n".join(keep) + "\n") if keep else "", encoding="utf-8")
            os.replace(tmp, path)
    except Exception:
        return 0
    return dropped


def prune(now: datetime | None = None, days: int = RETENTION_DAYS) -> int:
    """Drop events older than ``days`` from both files; returns rows removed."""
    try:
        cutoff = _now_for(now) - timedelta(days=max(1, int(days)))
        with _LOCK:
            return sum(_prune_file(path, cutoff) for path in _event_files())
    except Exception:
        return 0


# ------------------------------------------------------------------- writer
def _rotate_if_needed(path: Path, incoming: int) -> None:
    try:
        size = path.stat().st_size if path.exists() else 0
    except OSError:
        size = 0
    if size <= 0 or size + incoming <= MAX_BYTES:
        return
    old = path.with_name(path.name + ".1")
    try:
        if old.exists():
            old.unlink()
    except OSError:
        pass
    os.replace(path, old)


def record(kind: str, **fields: Any) -> bool:
    """Append one allowlisted event. Returns True when a line was written.

    Never raises: a telemetry failure is a dropped event, not a broken turn.
    The ``enabled`` opt-out stops ``turn_mark`` (timing marks captured without a
    click); explicit ratings and survey answers the owner sends are still
    accepted while it is off, and the export/report keep reading old events.
    A survey answer is also mirrored into ``settings.json`` so it is asked once.
    """
    try:
        if kind not in KINDS:
            return False
        clean = _clean(kind, fields)
        if clean is None:
            return False
        if kind == "turn_mark" and not get_settings().get("enabled", True):
            return False
        row = {"ts": _now_iso(), "kind": kind, **clean}
        line = (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with _LOCK:
            directory = usage_dir()
            directory.mkdir(parents=True, exist_ok=True)
            _ensure_settings()
            path = directory / EVENTS_NAME
            key = str(path)
            if key not in _PRUNED:
                _PRUNED.add(key)
                prune()
            _rotate_if_needed(path, len(line))
            with path.open("ab") as fh:
                fh.write(line)
            if kind == "ui_survey":
                # Persist the one-time state in settings.json too, so retention
                # pruning or rotation can never make the survey ask again.
                data = get_settings()
                data["survey_answers"][clean["version"]] = clean["answer"]
                _write_settings(data)
        return True
    except Exception:
        return False
