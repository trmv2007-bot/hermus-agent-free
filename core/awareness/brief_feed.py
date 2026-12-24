"""PC signals for the Room brief, read from the awareness journal only.

The brief never touches the desktop itself: no window handle, no clipboard, no
battery call and no new sample. It only reads the 24-hour rolling journal that
``core/awareness`` already writes while the person has awareness enabled, and
turns it into at most two plain lines:

* how long Rover saw the person at the PC (today in the evening digest,
  yesterday in the morning brief);
* a low-battery note when the latest power reading in that window was on
  battery at or below the configured threshold.

Window titles, app names, clipboard hashes and clipboard contents never appear
in a brief line. Nothing here writes, creates or samples anything: when the
journal is missing or cleared, when there is not enough data, or when the
person turned awareness off or paused it in ``data/awareness/settings.json``,
the result is no lines.

A snapshot is a plain mapping so tests and callers can inject one instead of
reading disk::

    {"active_minutes": 125.0, "on_ac": False, "percent": 18}

``active_minutes`` is the observed active time in the window the caller asked
about (today for the evening digest, yesterday for the morning brief).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from .journal import AwarenessJournal

DEFAULT_BATTERY_WARN_PERCENT = 20
SETTINGS_DIRNAME = "awareness"
JOURNAL_FILENAME = "journal.jsonl"
SETTINGS_FILENAME = "settings.json"


def _read_settings(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _warn_percent(settings: Mapping[str, Any]) -> int:
    raw = settings.get("battery_warn_percent")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return DEFAULT_BATTERY_WARN_PERCENT
    return max(1, min(90, int(raw)))


def format_duration(minutes: float) -> str:
    """Plain duration: ``45 minutes``, ``1 hour``, ``3 hours`` (whole hours, rounded down)."""
    whole = int(minutes)
    if whole < 60:
        return f"{max(1, whole)} minute" + ("" if whole == 1 else "s")
    hours = max(1, whole // 60)
    return f"{hours} hour" + ("" if hours == 1 else "s")


def lines_from_snapshot(kind: str, snapshot: Mapping[str, Any] | None) -> list[str]:
    """At most two plain lines for ``kind`` (morning/evening); [] when no data."""
    if not isinstance(snapshot, Mapping):
        return []
    lines: list[str] = []

    percent = snapshot.get("percent")
    on_ac = snapshot.get("on_ac")
    raw_warn = snapshot.get("battery_warn_percent", DEFAULT_BATTERY_WARN_PERCENT)
    try:
        warn = max(1, min(90, int(raw_warn)))
    except (TypeError, ValueError):
        warn = DEFAULT_BATTERY_WARN_PERCENT
    if (
        on_ac is False
        and isinstance(percent, (int, float))
        and not isinstance(percent, bool)
        and percent <= warn
    ):
        lines.append(f"Battery is at {int(percent)}% and not charging.")

    minutes = snapshot.get("active_minutes")
    if isinstance(minutes, (int, float)) and not isinstance(minutes, bool) and minutes >= 1:
        duration = format_duration(float(minutes))
        if kind == "morning":
            lines.append(f"Yesterday you were at the PC for {duration}.")
        else:
            lines.append(f"You have been at the PC for {duration} today.")
    return lines


def collect(
    data_path: str | Path,
    *,
    now: datetime,
    day_start: datetime,
    kind: str,
) -> dict[str, Any] | None:
    """Read the journal for the window the brief cares about; ``None`` when unaware.

    ``day_start`` is local midnight of ``now``; the evening digest reads
    ``[day_start, now)`` and the morning brief reads yesterday's full day.
    """
    folder = Path(data_path) / SETTINGS_DIRNAME
    settings = _read_settings(folder / SETTINGS_FILENAME)
    if settings.get("enabled") is False or settings.get("paused") is True:
        return None
    journal_path = folder / JOURNAL_FILENAME
    try:
        if not journal_path.is_file():
            return None
    except OSError:
        return None
    if kind == "morning":
        start = day_start.timestamp() - 86400.0
        end = day_start.timestamp()
    else:
        start = day_start.timestamp()
        end = now.timestamp()
    if end <= start:
        return None
    aggregate = AwarenessJournal(journal_path).activity_between(start, end)
    power = aggregate.get("last_power") or {}
    return {
        "active_minutes": float(aggregate.get("active_minutes") or 0.0),
        "on_ac": power.get("on_ac"),
        "percent": power.get("percent"),
        "battery_warn_percent": _warn_percent(settings),
    }


def brief_lines(
    data_path: str | Path,
    *,
    now: datetime,
    day_start: datetime,
    kind: str,
) -> list[str]:
    """The plain PC lines for the Room brief; [] whenever data or consent is absent."""
    try:
        return lines_from_snapshot(kind, collect(data_path, now=now, day_start=day_start, kind=kind))
    except Exception:  # noqa: BLE001 - the brief must never fail because of this feed
        return []


__all__ = ["DEFAULT_BATTERY_WARN_PERCENT", "brief_lines", "collect", "format_duration", "lines_from_snapshot"]
