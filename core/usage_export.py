"""Local usage export with a redaction pass (feedback design, Slice 3).

Two read-only builders over the same data as the "this week" report, plus one
writer that saves the text under ``<ROVER_HOME>/exports/``:

* ``redact(text)``         pure, unit-tested scrub of secrets, home paths and e-mails
* ``build_export_text()``  markdown or JSON built ONLY from aggregate report fields
  and owner-typed feedback notes (never ``jobs.jsonl`` ``data.text``, sessions,
  trajectories, awareness, memories, ``.env`` or key files)
* ``save_export()``        writes ``rover-usage-YYYY-MM-DD.md|json`` and keeps the
  newest 10 exports in the folder

Every rendered document - markdown and JSON strings alike - goes through
``redact`` so a pasted key or home path in a feedback note never leaves the PC
verbatim. Nothing here makes a network call, and nothing is ever copied to the
clipboard.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from core import usage_log, usage_report

REDACTED = "[redacted]"
PATH_LABEL = "[path]"
EMAIL_LABEL = "[email]"
FORMATS = ("md", "json")
MAX_EXPORTS = 10
EXPORT_PREFIX = "rover-usage-"
NOTE_LIMIT = 20
FOOTER_NOTE = "Generated locally by Rover. Nothing was uploaded."

#: Plain sentence fragments shown in the preview, the file footer and the UI lists.
INCLUDES: tuple[str, ...] = (
    "turn counts, durations and error counts",
    "model names, tokens and cost labels",
    "tool names and decision counts",
    "approval counts and storage sizes",
    "your ratings, tags and the feedback notes you typed",
    "your survey answer, if you gave one",
)
EXCLUDED: tuple[str, ...] = (
    "your messages and prompts",
    "Rover's replies",
    "file paths",
    "keys and passwords",
    "window titles",
    "memories and sessions",
)


class ExportError(RuntimeError):
    """A plain, safe-to-show failure when the export file could not be written."""


# ------------------------------------------------------------------ redaction
_USER = r"[^\\/\s\"'<>|:,;)\]]+"
_PEM_BLOCK = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)"
)
#: Ordered: credential shapes first, then identifiers in paths, then the catch-all run.
_SECRET_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (_PEM_BLOCK, REDACTED),
    (re.compile(r"(?i)\bBearer\s+\S+"), REDACTED),
    (re.compile(r"sk-[A-Za-z0-9_-]{8,}"), REDACTED),
    (re.compile(r"(?:ghp_|gho_|ghs_|ghu_)[A-Za-z0-9]{10,}"), REDACTED),
    (re.compile(r"github_pat_[A-Za-z0-9_]{10,}"), REDACTED),
    (re.compile(r"AKIA[0-9A-Z]{12,}"), REDACTED),
    (re.compile(r"xox[baprs]-[A-Za-z0-9-]{8,}"), REDACTED),
    (re.compile(r"(?i)(?<![A-Za-z0-9])(token|key|secret|password)\s*=\s*[^\s&]+"), r"\1=" + REDACTED),
)

_PATH_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    # Home folders collapse to ~ so the user name disappears; ~/.rover stays as is.
    (re.compile(r"C:[\\/]Users[\\/]" + _USER, re.IGNORECASE), "~"),
    (re.compile(r"/home/" + _USER), "~"),
    (re.compile(r"/Users/" + _USER), "~"),
    # Remaining Windows paths (extended-length prefix and UNC shares first).
    (re.compile(r"\\\\\?\\[^\s\"'<>|]+"), PATH_LABEL),
    (re.compile(r"\\\\[A-Za-z0-9_.-]+\\[^\s\"'<>|]+"), PATH_LABEL),
    (re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:\\[^\s\"'<>|]*"), PATH_LABEL),
)

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
#: Any long unbroken token run (hex hashes, base64 blobs, opaque keys).
_LONG_RUN = re.compile(r"(?<![A-Za-z0-9+/=_-])[A-Za-z0-9+/=_-]{32,}(?![A-Za-z0-9+/=_-])")


def redact(text: Any) -> str:
    """Scrub credentials, home paths and e-mails from ``text``; pure and idempotent."""
    if text is None:
        return ""
    out = str(text)
    for pattern, replacement in _SECRET_RULES:
        out = pattern.sub(replacement, out)
    for pattern, replacement in _PATH_RULES:
        out = pattern.sub(replacement, out)
    out = _EMAIL_RE.sub(EMAIL_LABEL, out)
    out = _LONG_RUN.sub(REDACTED, out)
    return out


def _redact_tree(value: Any) -> Any:
    """Apply ``redact`` to every string inside a JSON-shaped structure."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [_redact_tree(item) for item in value]
    if isinstance(value, tuple):
        return [_redact_tree(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _redact_tree(item) for key, item in value.items()}
    return value


# ------------------------------------------------------------------- builders
def default_home() -> Path:
    """Rover home (``ROVER_HOME`` aware), resolved on every call so tests isolate."""
    return usage_report.default_home()


def exports_dir(home: str | os.PathLike[str] | None = None) -> Path:
    base = Path(home).expanduser() if home is not None else default_home()
    return base / "exports"


def _format_name(fmt: Any) -> str:
    name = str(fmt or "").strip().lower()
    if name not in FORMATS:
        raise ValueError("format must be md or json")
    return name


def _feedback_notes(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Latest rating per run id inside the window, with the owner-typed notes (newest 20)."""
    window_days = int(report.get("window_days") or 7)
    generated = usage_report._parse_ts(report.get("generated_at"), usage_report._local_tz())
    tz = generated.tzinfo if generated is not None and generated.tzinfo else usage_report._local_tz()
    cutoff = None
    if generated is not None:
        from datetime import time as dtime, timedelta

        start_day = generated.date() - timedelta(days=window_days - 1)
        cutoff = datetime.combine(start_day, dtime.min, tzinfo=tz)

    latest: dict[str, dict[str, Any]] = {}
    for event in usage_log.read_events(None):
        if event.get("kind") != "rating":
            continue
        run_id = event.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            continue
        stamp = usage_report._parse_ts(event.get("ts"), tz)
        if stamp is None or (cutoff is not None and stamp < cutoff):
            continue
        latest[run_id] = event

    notes: list[tuple[str, int, dict[str, Any]]] = []
    for index, event in enumerate(latest.values()):
        note = event.get("note")
        if not isinstance(note, str) or not note:
            continue
        tags = [tag for tag in (event.get("tags") or []) if isinstance(tag, str)]
        notes.append(
            (
                str(event.get("ts") or ""),
                index,
                {
                    "ts": str(event.get("ts") or ""),
                    "rating": str(event.get("rating") or ""),
                    "tags": tags,
                    "note": note,
                },
            )
        )
    notes.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [entry for _ts, _index, entry in notes[:NOTE_LIMIT]]


def _survey_line() -> dict[str, Any]:
    state = usage_log.survey_state()
    return {"version": state["version"], "answer": state["answer"]}


def _plural(count: int, one: str, many: str | None = None) -> str:
    return one if count == 1 else (many or one + "s")


def _render_markdown(report: dict[str, Any], notes: list[dict[str, Any]], survey: dict[str, Any]) -> str:
    days = report.get("window_days")
    lines: list[str] = [
        "# Rover usage export",
        "",
        f"Generated: {report.get('generated_at', '')}",
        f"Window: last {days} {_plural(int(days or 0), 'day')}",
        "",
        "## Turns",
    ]
    turns = report.get("turns") or {}
    total = int(turns.get("total") or 0)
    if not total:
        lines.append(f"No turns in the last {days} days.")
    else:
        head = f"{total} {_plural(total, 'turn')}: {int(turns.get('succeeded') or 0)} succeeded, {int(turns.get('failed') or 0)} failed"
        if int(turns.get("cancelled") or 0):
            head += f", {int(turns['cancelled'])} cancelled"
        if int(turns.get("unfinished") or 0):
            head += f", {int(turns['unfinished'])} still open"
        if turns.get("median_duration_ms") is not None:
            head += f", median {int(turns['median_duration_ms'])} ms"
        lines.append(head + ".")
        for day in turns.get("per_day") or []:
            if int(day.get("turns") or 0):
                lines.append(f"- {day.get('day')}: {int(day['turns'])} {_plural(int(day['turns']), 'turn')}, {int(day.get('failed') or 0)} failed")
        busiest = turns.get("busiest")
        if isinstance(busiest, dict) and busiest.get("label"):
            lines.append(f"Busiest three hours: {busiest['label']}.")

    lines.extend(["", "## Models and cost"])
    models = report.get("models") or []
    if not models:
        lines.append("No model usage recorded yet.")
    else:
        for model in models:
            lines.append(
                "- {name}: {turns} {turn_word}, {tokens} tokens, {cost}".format(
                    name=model.get("model") or "unknown model",
                    turns=int(model.get("turns") or 0),
                    turn_word=_plural(int(model.get("turns") or 0), "turn"),
                    tokens=int(model.get("total_tokens") or 0),
                    cost=model.get("cost_label") or "",
                )
            )
        capture = report.get("capture") or {}
        if capture.get("label"):
            lines.append(f"{capture['label']}. Token capture is partial: only turns that reported usage appear here.")

    lines.extend(["", "## Feedback"])
    ratings = report.get("ratings") or {}
    up = int(ratings.get("up") or 0)
    down = int(ratings.get("down") or 0)
    if not up and not down:
        lines.append("No ratings in this window.")
    else:
        lines.append(f"Helpful {up}, not helpful {down}.")
        by_tag = ratings.get("by_tag") or {}
        if by_tag:
            lines.append("Tags: " + ", ".join(f"{tag} x{int(count)}" for tag, count in by_tag.items()) + ".")
    if notes:
        lines.append("Notes you typed:")
        for entry in notes:
            day = str(entry.get("ts") or "")[:10]
            lines.append(f"- {day} [{entry.get('rating')}] \"{entry.get('note')}\"")
    else:
        lines.append("No notes typed in this window.")
    lines.append(f"Survey answer: {survey.get('answer') or 'not answered'}.")

    lines.extend(["", "## Tools you reach for"])
    tools = report.get("top_tools") or []
    if not tools:
        lines.append("No tool decisions recorded yet.")
    else:
        for tool in tools:
            lines.append(
                "- {name}: {count} {uses} (ask {ask}, allow {allow}, deny {deny})".format(
                    name=tool.get("tool") or "",
                    count=int(tool.get("count") or 0),
                    uses=_plural(int(tool.get("count") or 0), "use"),
                    ask=int(tool.get("ask") or 0),
                    allow=int(tool.get("allow") or 0),
                    deny=int(tool.get("deny") or 0),
                )
            )

    lines.extend(["", "## Approvals"])
    approvals = report.get("approvals") or {}
    lines.append(
        "Waiting {pending}, approved {approved}, denied {denied}, total {total}.".format(
            pending=int(approvals.get("pending") or 0),
            approved=int(approvals.get("approved") or 0),
            denied=int(approvals.get("denied") or 0),
            total=int(approvals.get("total") or 0),
        )
    )

    lines.extend(["", "## What broke"])
    errors = report.get("errors") or []
    if not errors:
        lines.append("No errors recorded in this window.")
    else:
        for cluster in errors:
            lines.append(f"- x{int(cluster.get('count') or 0)} \"{cluster.get('text') or ''}\"")

    lines.extend(["", "## Storage on this PC"])
    storage = report.get("storage") or []
    present = [item for item in storage if isinstance(item, dict) and item.get("present")]
    if not present:
        lines.append("No data yet.")
    else:
        for item in storage:
            if not item.get("present"):
                lines.append(f"- {item.get('name')}: not created yet")
            else:
                lines.append(
                    f"- {item.get('name')}: {item.get('human') or '0 B'}, {int(item.get('files') or 0)} {_plural(int(item.get('files') or 0), 'file')}"
                )

    lines.extend(
        [
            "",
            "---",
            FOOTER_NOTE,
            f"Date: {str(report.get('generated_at', ''))[:10]} · Window: {days} {_plural(int(days or 0), 'day')}",
            "Included: " + "; ".join(INCLUDES) + ".",
            "Excluded: " + "; ".join(EXCLUDED) + ".",
            "",
        ]
    )
    return "\n".join(lines)


def build_export_text(
    days: int = 7,
    format: str = "md",
    *,
    now: datetime | None = None,
    home: str | os.PathLike[str] | None = None,
    data_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Build the redacted export text; writes nothing and never raises on missing stores."""
    fmt = _format_name(format)
    report = usage_report.build_report(days=days, now=now, home=home, data_dir=data_dir)
    window_days = int(report["window_days"])
    notes = _feedback_notes(report)
    survey = _survey_line()

    if fmt == "json":
        doc: dict[str, Any] = dict(report)
        doc.pop("empty", None)
        doc["feedback"] = {
            "up": int((report.get("ratings") or {}).get("up") or 0),
            "down": int((report.get("ratings") or {}).get("down") or 0),
            "by_tag": (report.get("ratings") or {}).get("by_tag") or {},
            "notes": notes,
            "survey": survey,
        }
        doc["footer"] = {
            "note": FOOTER_NOTE,
            "date": str(report.get("generated_at", ""))[:10],
            "days": window_days,
            "included": list(INCLUDES),
            "excluded": list(EXCLUDED),
        }
        # Every string value is redacted BEFORE serialising (JSON escapes
        # backslashes, so a second pass over the dumped text would miss paths
        # and mangle them). Keys and numbers carry nothing sensitive.
        text = json.dumps(_redact_tree(doc), ensure_ascii=False, indent=2) + "\n"
    else:
        text = redact(_render_markdown(report, notes, survey))

    return {
        "text": text,
        "includes": list(INCLUDES),
        "excluded": list(EXCLUDED),
        "bytes": len(text.encode("utf-8")),
    }


# --------------------------------------------------------------------- saving
def _prune_exports(folder: Path, keep: int = MAX_EXPORTS) -> None:
    try:
        files = [p for p in folder.iterdir() if p.is_file() and p.name.startswith(EXPORT_PREFIX)]
    except OSError:
        return
    stamped: list[tuple[int, str, Path]] = []
    for path in files:
        try:
            stamped.append((path.stat().st_mtime_ns, path.name, path))
        except OSError:
            continue
    stamped.sort(key=lambda item: (item[0], item[1]), reverse=True)
    for _mtime, _name, path in stamped[keep:]:
        try:
            path.unlink()
        except OSError:
            continue


def save_export(
    days: int = 7,
    format: str = "md",
    *,
    now: datetime | None = None,
    home: str | os.PathLike[str] | None = None,
    data_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Write the export under ``<home>/exports`` and keep the newest 10 files.

    Returns ``{"path": ..., "bytes": ...}``; raises ``ExportError`` with a plain
    message when the folder or file cannot be written.
    """
    fmt = _format_name(format)
    built = build_export_text(days=days, format=fmt, now=now, home=home, data_dir=data_dir)
    now_dt = usage_report._now_for(now)
    folder = exports_dir(home)
    target = folder / f"{EXPORT_PREFIX}{now_dt.date().isoformat()}.{fmt}"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_bytes(built["text"].encode("utf-8"))
        os.replace(tmp, target)
    except OSError as exc:
        raise ExportError(f"Could not save the export: {exc.strerror or 'the folder is not writable'}") from None
    _prune_exports(folder, MAX_EXPORTS)
    return {"path": str(target), "bytes": built["bytes"]}
