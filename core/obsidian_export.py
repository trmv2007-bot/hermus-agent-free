"""Obsidian vault export + safe import of personal memory (roadmap item 18).

The owner lives in Obsidian, so Rover writes plain Markdown files into a
``Rover/`` folder inside a vault the person chooses. Nothing is written until
the chooser confirms: the default is a dry-run preview that validates the vault
and lists the files, and only an explicit apply touches the disk.

Export (read-only over the stores Rover already owns; every store is read
directly because the store classes create folders or databases on construction):

* ``Rover/Briefs/<YYYY-MM-DD>.md``  morning brief + evening digest for that local day
* ``Rover/Notes.md``                captured notes, newest first
* ``Rover/Memory.md``               About you, pinned, important and recent memories
* ``Rover/Goals.md``                open tasks + goals in progress / blocked / recently done
* ``Rover/Learned.md``              lessons and generated skills (never proposals)

Writes go under ``<vault>/Rover/`` only, through
:func:`core.atomic_io.atomic_write_text` (idempotent: an unchanged file is
skipped), after validating that the vault exists and that every target stays
inside it with no symlink in the way. Missing, empty or corrupt stores degrade
to an honest "Nothing saved yet." line - they never raise and never create a
store.

Import is parse-only here: :func:`parse_import` turns inbox Markdown text into
plain one-line entries, stripping YAML frontmatter, code fences, HTML comments
and Markdown link syntax. It never executes anything and never writes memory.
:func:`read_inbox` reads ``<vault>/Rover/Inbox/*.md`` (and ``Rover/Import.md``)
for the caller to preview and import deliberately.

No network, no model, no environment secrets.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping
from datetime import date, datetime, time as dtime
from pathlib import Path
from typing import Any

from core import brief, learned_report, usage_report
from core.atomic_io import atomic_write_text
from core.notes import Notes

EXPORT_ROOT = "Rover"
BRIEFS_DIR = f"{EXPORT_ROOT}/Briefs"
INBOX_DIR = f"{EXPORT_ROOT}/Inbox"
INBOX_FILE = f"{EXPORT_ROOT}/Import.md"

NOTES_LIMIT = 500
MEMORY_LIMIT = 500
MEMORY_PINNED_LIMIT = 20
MEMORY_IMPORTANT_LIMIT = 10
MEMORY_IMPORTANT_MIN = 8.0
MEMORY_RECENT_LIMIT = 10
TASK_LIMIT = 100
GOAL_LIMIT = 100
GOAL_DONE_LIMIT = 10
LEARNED_LIMIT = 50

LINE_MAX = 300
TITLE_MAX = 200
ABOUT_MAX = 2000
MAX_VAULT_PATH = 1024

IMPORT_FILES_LIMIT = 100
IMPORT_ITEMS_LIMIT = 200
IMPORT_FILE_MAX = 200_000
IMPORT_TEXT_MAX = 2000

_DONE_TASK_STATES = {"done", "completed", "cancelled"}
_DONE_GOAL_STATES = {"completed", "done"}
_PRIORITY_ORDER = {"urgent": 0, "high": 1, "normal": 2, "low": 3}

_CODE_FENCE = re.compile(r"^\s*(```|~~~)")
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$")
_WIKILINK = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")
_MDLINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_RULE = re.compile(r"^\s*(?:[-*_=]{3,}|[|:\-\s]{3,})\s*$")


# --------------------------------------------------------------------- helpers
def _one_line(value: Any, cap: int = LINE_MAX) -> str:
    """One plain line, no control characters, capped with three dots."""
    raw = "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in str(value or ""))
    text = " ".join(raw.split())
    if len(text) <= cap:
        return text
    return text[: cap - 3].rstrip() + "..."


def _flag(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes"}
    return bool(value)


def _as_float(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _block(value: Any, cap: int = ABOUT_MAX) -> str:
    """Plain multi-line text: LF only, no control chars, trailing spaces trimmed."""
    raw = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    raw = "".join(ch for ch in raw if ch in "\n\t" or (ord(ch) >= 32 and ord(ch) != 127))
    lines = [line.rstrip() for line in raw.split("\n")]
    text = "\n".join(lines).strip()
    if len(text) > cap:
        text = text[:cap].rstrip()
    return text


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def _local_tz(now: datetime | None) -> Any:
    now_dt = usage_report._now_for(now)
    return now_dt, now_dt.tzinfo or usage_report._local_tz()


def _frontmatter(title: str, local_date: str, tags: tuple[str, ...]) -> list[str]:
    tag_text = ", ".join(["rover", *tags])
    return [
        "---",
        f'title: "{_one_line(title, 120)}"',
        f"date: {local_date}",
        "source: rover",
        f"tags: [{tag_text}]",
        "---",
        "",
    ]


def _document(title_h1: str, local_date: str, tags: tuple[str, ...], body: list[str]) -> str:
    lines = _frontmatter(title_h1, local_date, tags)
    lines.append(f"# {title_h1}")
    lines.append("")
    lines.extend(body)
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines) + "\n"


def _default_roots(
    data_dir: str | Path | None,
    home: str | Path | None,
    skills_dir: str | Path | None,
) -> tuple[Path, Path, Path]:
    """Resolved data/home/skills roots; never creates a folder.

    When the caller passes an explicit ``data_dir`` or ``home`` (tests, a CLI
    scratch run) the skills folder defaults under that home instead of the
    repository's own ``skills/``, so an isolated export never reads the checkout.
    """
    explicit = data_dir is not None or home is not None
    try:
        data_path = Path(data_dir).expanduser() if data_dir is not None else usage_report.default_data_dir()
    except Exception:  # noqa: BLE001 - an unusable path is an empty store, never a crash
        data_path = Path("data")
    try:
        home_path = Path(home).expanduser() if home is not None else usage_report.default_home()
    except Exception:  # noqa: BLE001
        home_path = Path("~/.rover").expanduser()
    if skills_dir is not None:
        skills_path = Path(skills_dir).expanduser()
    elif explicit:
        skills_path = home_path / "skills"
    else:
        try:
            from core.config import config

            skills_path = Path(config.resolve_path(config.skills_dir))
        except Exception:  # noqa: BLE001
            skills_path = home_path / "skills"
    return data_path, home_path, skills_path


# ---------------------------------------------------------------------- brief
def _brief_body(day: date, now_dt: datetime, data_path: Path, home_path: Path) -> list[str]:
    tz = now_dt.tzinfo
    sections: list[str] = []
    for kind, stamp in (
        ("morning", datetime.combine(day, dtime(7, 0), tzinfo=tz)),
        ("evening", datetime.combine(day, dtime(18, 30), tzinfo=tz)),
    ):
        try:
            item = brief.build_brief(now=stamp, data_dir=data_path, home=home_path)
        except Exception:  # noqa: BLE001 - one unreadable store must never fail the export
            continue
        if not isinstance(item, dict) or item.get("kind") != kind:
            continue
        lines = [_one_line(line) for line in (item.get("lines") or []) if _one_line(line)]
        if not lines:
            continue
        if sections:
            sections.append("")
        sections.append(f"## {brief.MORNING_TITLE if kind == 'morning' else brief.EVENING_TITLE}")
        sections.append("")
        sections.extend(f"- {line}" for line in lines)
    if not sections:
        return ["Nothing new yet."]
    return sections


# ---------------------------------------------------------------------- notes
def _notes_body(data_path: Path, tz: Any, local_date: str) -> list[str]:
    try:
        rows = Notes(data_path / "notes.json").list(limit=NOTES_LIMIT)
    except Exception:  # noqa: BLE001
        rows = []
    lines: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        text = _one_line(row.get("text"), 400)
        if not text:
            continue
        stamp = usage_report._parse_ts(row.get("created_at"), tz)
        when = f" ({stamp.date().isoformat()})" if stamp is not None else ""
        lines.append(f"- {text}{when}")
    if not lines:
        return [f"Nothing saved yet as of {local_date}."]
    return [f"_{len(lines)} note{'s' if len(lines) != 1 else ''}, newest first._", "", *lines]


# --------------------------------------------------------------------- memory
def _read_memories(db_path: Path) -> list[dict[str, Any]]:
    """Read the typed memories table read-only; a missing/corrupt DB is no rows."""
    try:
        if not db_path.is_file():
            return []
        uri = db_path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
    except (OSError, sqlite3.Error, ValueError):
        return []
    try:
        conn.row_factory = sqlite3.Row
        cur = conn.execute("SELECT * FROM memories ORDER BY id DESC LIMIT ?", (MEMORY_LIMIT,))
        return [dict(row) for row in cur.fetchall()]
    except sqlite3.Error:
        return []
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def _memory_body(data_path: Path, tz: Any) -> list[str]:
    about = ""
    model = _read_json(data_path / "user_model.json")
    if isinstance(model, dict) and isinstance(model.get("about_you"), str):
        about = _block(model.get("about_you"), ABOUT_MAX)

    rows: list[dict[str, Any]] = []
    for row in _read_memories(data_path / "memory2.db"):
        if _flag(row.get("archived")):
            continue
        content = _one_line(row.get("content"), 400)
        if not content:
            continue
        rows.append({"row": row, "content": content})

    blocks: list[str] = []
    seen: set[str] = set()
    if about:
        blocks.extend(["## About you", "", about])

    def _section(title: str, picked: list[tuple[str, str]]) -> None:
        if not picked:
            return
        if blocks:
            blocks.append("")
        blocks.extend([f"## {title}", ""])
        blocks.extend(f"- {line}" for _key, line in picked)
        for key, _line in picked:
            seen.add(key)

    def _take(lines: list[tuple[str, str]], limit: int) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        keys: set[str] = set()
        for key, line in lines:
            if key in seen or key in keys:
                continue
            keys.add(key)
            out.append((key, line))
            if len(out) >= limit:
                break
        return out

    def _ident(entry: dict[str, Any]) -> str:
        return entry["content"].lower()

    pinned = [
        (_ident(e), f"{e['content']} ({_one_line(e['row'].get('kind') or 'memory', 30)})")
        for e in rows
        if _flag(e["row"].get("pinned"))
    ]
    _section("Pinned", _take(pinned, MEMORY_PINNED_LIMIT))

    by_importance = sorted(rows, key=lambda e: (_as_float(e["row"].get("importance")), int(_as_float(e["row"].get("id")))), reverse=True)
    important = [
        (_ident(e), f"{e['content']} (importance {_as_float(e['row'].get('importance')):g})")
        for e in by_importance
        if not _flag(e["row"].get("pinned")) and _as_float(e["row"].get("importance")) >= MEMORY_IMPORTANT_MIN
    ]
    _section("Important", _take(important, MEMORY_IMPORTANT_LIMIT))

    recent: list[tuple[str, str]] = []
    for e in rows:
        if _flag(e["row"].get("pinned")):
            continue
        stamp = usage_report._parse_ts(e["row"].get("ts"), tz)
        when = f" ({stamp.date().isoformat()})" if stamp is not None else ""
        recent.append((_ident(e), f"{e['content']}{when}"))
    _section("Recent", _take(recent, MEMORY_RECENT_LIMIT))

    if not blocks:
        return ["Nothing saved yet."]
    return blocks


# ---------------------------------------------------------------------- goals
def _goals_body(data_path: Path, home_path: Path, local_date: str) -> list[str]:
    blocks: list[str] = []

    raw_tasks = _read_json(data_path / "personal_os.json")
    open_tasks: list[dict[str, Any]] = []
    if isinstance(raw_tasks, list):
        for row in raw_tasks:
            if not isinstance(row, dict):
                continue
            title = _one_line(row.get("title"), TITLE_MAX)
            if not title:
                continue
            status = str(row.get("status") or "open").strip().lower()
            if status in _DONE_TASK_STATES:
                continue
            open_tasks.append({**row, "_title": title})

    def _task_key(row: dict[str, Any]) -> tuple[int, str, float]:
        priority = _PRIORITY_ORDER.get(str(row.get("priority") or "normal").strip().lower(), 2)
        return (priority, str(row.get("due") or "9999"), _as_float(row.get("created_at")))

    open_tasks.sort(key=_task_key)
    if open_tasks:
        lines: list[str] = []
        for row in open_tasks[:TASK_LIMIT]:
            bits: list[str] = []
            priority = _one_line(row.get("priority"), 20).lower()
            if priority and priority != "normal":
                bits.append(f"priority: {priority}")
            due = _one_line(row.get("due"), 40)
            if due:
                bits.append(f"due: {due}")
            project = _one_line(row.get("project"), 60)
            if project:
                bits.append(f"project: {project}")
            area = _one_line(row.get("area"), 40)
            if area and area.lower() != "general":
                bits.append(f"area: {area}")
            lines.append(f"- {row['_title']}" + (f" ({', '.join(bits)})" if bits else ""))
        blocks.extend(["## Open tasks", ""])
        if len(open_tasks) > len(lines):
            blocks.extend([f"_Showing {len(lines)} of {len(open_tasks)} open tasks._", ""])
        blocks.extend(lines)

    missions_path = home_path / "missions"
    active: list[tuple[str, str]] = []
    blocked: list[tuple[str, str]] = []
    done: list[tuple[str, str, str]] = []
    try:
        mission_files = sorted(missions_path.glob("*.json")) if missions_path.is_dir() else []
    except OSError:
        mission_files = []
    for path in mission_files:
        raw = _read_json(path)
        if not isinstance(raw, dict):
            continue
        state = str(raw.get("state") or "").strip().lower()
        goal = _one_line(raw.get("goal") or raw.get("title") or raw.get("mission_id"), TITLE_MAX)
        if not goal:
            continue
        if state == "blocked":
            reason = _one_line(raw.get("blocker_reason"), 120)
            blocked.append((goal, f"- {goal} (blocked" + (f": {reason}" if reason else "") + ")"))
        elif state in brief._ACTIVE_GOAL_STATES:
            active.append((goal, f"- {goal} (state: {state})"))
        elif state in _DONE_GOAL_STATES:
            finished = _one_line(raw.get("finished_at"), 40)
            when = f" (done {finished[:10]})" if finished else " (done)"
            done.append((finished, goal, f"- {goal}{when}"))

    def _goal_section(title: str, lines: list[str]) -> None:
        if not lines:
            return
        if blocks:
            blocks.append("")
        blocks.extend([f"## {title}", "", *lines[:GOAL_LIMIT]])

    _goal_section("Goals in progress", [line for _key, line in active])
    _goal_section("Blocked goals", [line for _key, line in blocked])
    done.sort(key=lambda item: (item[0], item[1]), reverse=True)
    _goal_section("Recently completed goals", [line for _when, _goal, line in done[:GOAL_DONE_LIMIT]])

    if not blocks:
        return [f"Nothing saved yet as of {local_date}."]
    return blocks


# -------------------------------------------------------------------- learned
def _learned_body(data_path: Path, skills_path: Path) -> list[str]:
    try:
        report = learned_report.build_learned(
            limit=LEARNED_LIMIT,
            memory_db=data_path / "memory.db",
            skills_dir=skills_path,
            personal_space_path=data_path / "personal_space.json",
        )
    except Exception:  # noqa: BLE001
        report = {}
    lessons = report.get("lessons") if isinstance(report, dict) else []
    skills = report.get("skills") if isinstance(report, dict) else []
    counts = report.get("counts") if isinstance(report, dict) else {}
    if not isinstance(lessons, list):
        lessons = []
    if not isinstance(skills, list):
        skills = []
    if not isinstance(counts, dict):
        counts = {}

    blocks: list[str] = []
    lesson_lines: list[str] = []
    for row in lessons:
        if not isinstance(row, dict):
            continue
        text = _one_line(row.get("text") or row.get("title"), 400)
        if not text:
            continue
        category = _one_line(row.get("category"), 40) or "general"
        lesson_lines.append(f"- [{category}] {text}")
    if lesson_lines:
        blocks.extend(["## Lessons", ""])
        total = int(_as_float(counts.get("lessons")))
        if total > len(lesson_lines):
            blocks.extend([f"_Showing {len(lesson_lines)} of {total} lessons._", ""])
        blocks.extend(lesson_lines)

    skill_lines: list[str] = []
    for row in skills:
        if not isinstance(row, dict):
            continue
        title = _one_line(row.get("title") or row.get("name"), TITLE_MAX)
        if not title:
            continue
        description = _one_line(row.get("description"), 300)
        bits: list[str] = []
        status = _one_line(row.get("status"), 30)
        if status:
            bits.append(f"status: {status}")
        runs = int(_as_float(row.get("runs")))
        if runs > 0:
            successes = int(_as_float(row.get("successes")))
            bits.append(f"{successes} of {runs} runs succeeded")
        line = f"- {title}" + (f": {description}" if description else "")
        if bits:
            line += f" ({', '.join(bits)})"
        skill_lines.append(line)
    if skill_lines:
        if blocks:
            blocks.append("")
        blocks.extend(["## Skills", ""])
        total = int(_as_float(counts.get("skills")))
        if total > len(skill_lines):
            blocks.extend([f"_Showing {len(skill_lines)} of {total} skills._", ""])
        blocks.extend(skill_lines)

    if not blocks:
        return ["Nothing learned yet."]
    return blocks


# ---------------------------------------------------------------------- build
def build_export(
    now: datetime | None = None,
    *,
    data_dir: str | Path | None = None,
    home: str | Path | None = None,
    skills_dir: str | Path | None = None,
) -> dict[str, str]:
    """Build the export in memory: relative ``.md`` path -> Markdown text.

    Fixed order and deterministic local-date filenames. Strictly read-only over
    the stores; missing or corrupt stores render an honest empty line.
    """
    now_dt, tz = _local_tz(now)
    day = now_dt.date()
    local_date = day.isoformat()
    data_path, home_path, skills_path = _default_roots(data_dir, home, skills_dir)

    briefs = _document(
        f"Briefs - {local_date}", local_date, ("briefs",), _brief_body(day, now_dt, data_path, home_path)
    )
    notes = _document("Notes", local_date, ("notes",), _notes_body(data_path, tz, local_date))
    memory = _document("Memory", local_date, ("memory",), _memory_body(data_path, tz))
    goals = _document("Goals", local_date, ("goals",), _goals_body(data_path, home_path, local_date))
    learned = _document("Learned", local_date, ("learned",), _learned_body(data_path, skills_path))

    return {
        f"{BRIEFS_DIR}/{local_date}.md": briefs,
        f"{EXPORT_ROOT}/Notes.md": notes,
        f"{EXPORT_ROOT}/Memory.md": memory,
        f"{EXPORT_ROOT}/Goals.md": goals,
        f"{EXPORT_ROOT}/Learned.md": learned,
    }


# --------------------------------------------------------------------- export
def resolve_vault(vault_dir: str | Path) -> Path:
    """Resolve an existing vault folder; reject empty, overlong or traversal paths."""
    if not isinstance(vault_dir, (str, Path)):
        raise ValueError("Choose your Obsidian vault folder.")
    raw = str(vault_dir).strip()
    if not raw:
        raise ValueError("Choose your Obsidian vault folder.")
    if len(raw) > MAX_VAULT_PATH:
        raise ValueError("That vault path is too long.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError("That vault path contains characters that are not allowed.")
    path = Path(raw)
    if any(part == ".." for part in path.parts):
        raise ValueError("The vault path cannot contain '..'.")
    try:
        expanded = path.expanduser()
        if not expanded.exists() or not expanded.is_dir():
            raise ValueError("That Obsidian vault folder does not exist.")
        vault = expanded.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("That Obsidian vault folder does not exist.") from exc
    if not vault.is_dir():
        raise ValueError("That Obsidian vault folder does not exist.")
    return vault


def _safe_target(vault: Path, rel: str) -> Path:
    """Resolve one export path, refusing links and anything outside the vault."""
    if not isinstance(rel, str) or not rel:
        raise ValueError("Export paths must stay inside the chosen vault.")
    raw_parts = re.split(r"[\\/]+", rel)
    rel_path = Path(rel)
    parts = rel_path.parts
    if (
        rel_path.is_absolute()
        or not parts
        or any(part in {"", ".", ".."} for part in parts)
        or any(part in {".", ".."} for part in raw_parts)
    ):
        raise ValueError("Export paths must stay inside the chosen vault.")
    current = vault
    for part in parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise ValueError("The Rover folder in that vault contains a link, so nothing was written.")
        if current.exists() and not current.is_dir():
            raise ValueError("A file is in the way of the Rover folder in that vault.")
    final = current / parts[-1]
    if final.is_symlink():
        raise ValueError("An export file in that vault is a link, so it was left alone.")
    if final.exists() and not final.is_file():
        raise ValueError("A folder is in the way of an export file in that vault.")
    try:
        final.resolve(strict=False).relative_to(vault)
    except (OSError, ValueError) as exc:
        raise ValueError("Export paths must stay inside the chosen vault.") from exc
    return final


def export_to_vault(
    vault_dir: str | Path,
    *,
    now: datetime | None = None,
    data_dir: str | Path | None = None,
    home: str | Path | None = None,
    skills_dir: str | Path | None = None,
    apply: bool = False,
    dry_run: bool | None = None,
) -> dict[str, Any]:
    """Preview or write the export into ``<vault>/Rover/``.

    Writes only when ``apply`` is true and ``dry_run`` is not explicitly true.
    Dry-run validates the vault and every target without touching the disk.
    Files are written atomically; a file whose bytes are already identical is
    skipped, so repeating an export is idempotent. Unrelated vault files are
    never read, moved or deleted.
    """
    vault = resolve_vault(vault_dir)
    files = build_export(now, data_dir=data_dir, home=home, skills_dir=skills_dir)

    targets: list[tuple[str, Path, str, str]] = []
    planned: list[dict[str, Any]] = []
    for rel, text in files.items():
        dest = _safe_target(vault, rel)
        data = text.encode("utf-8")
        action = "create"
        if dest.exists():
            try:
                existing = dest.read_bytes()
            except OSError as exc:
                raise OSError("An existing export file could not be read.") from exc
            action = "unchanged" if existing == data else "update"
        planned.append({"path": rel, "bytes": len(data), "action": action})
        targets.append((rel, dest, text, action))

    effective_apply = bool(apply) and dry_run is not True
    written: list[str] = []
    skipped: list[str] = []
    if effective_apply:
        for rel, dest, text, action in targets:
            if action == "unchanged":
                skipped.append(rel)
                continue
            atomic_write_text(dest, text, encoding="utf-8")
            written.append(rel)
    else:
        skipped = [rel for rel, _dest, _text, action in targets if action == "unchanged"]

    return {
        "vault": str(vault),
        "folder": EXPORT_ROOT,
        "dry_run": not effective_apply,
        "applied": effective_apply,
        "count": len(planned),
        "planned": planned,
        "written": written,
        "skipped": skipped,
    }


# --------------------------------------------------------------------- import
def _strip_frontmatter(text: str) -> str:
    if text.startswith("\ufeff"):
        text = text.lstrip("\ufeff")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines and lines[0].strip() == "---":
        for index in range(1, len(lines)):
            if lines[index].strip() in {"---", "..."}:
                return "\n".join(lines[index + 1 :])
    return "\n".join(lines)


def _plain_line(value: str) -> str:
    """Strip Obsidian/Markdown link syntax; keep the human-visible label only."""
    text = _WIKILINK.sub(lambda m: (m.group(2) or m.group(1) or "").strip(), value)
    text = _MDLINK.sub(lambda m: (m.group(1) or "").strip(), text)
    return _one_line(text, IMPORT_TEXT_MAX)


def _decode(text: Any) -> str | None:
    if isinstance(text, bytes):
        if b"\x00" in text:
            return None
        try:
            return text.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if isinstance(text, str):
        if "\x00" in text:
            return None
        return text
    return None


def parse_import(files: Mapping[str, str | bytes] | None) -> list[dict[str, str]]:
    """Pure import parser: ``{filename: markdown}`` -> ``[{title, text, source}]``.

    Only Markdown files are read; binary or NUL-containing content is skipped.
    YAML frontmatter, code fences and HTML comments are dropped; heading lines
    become the entry title for the lines under them, and bullets/numbered list
    items/plain lines become one-line entries. Nothing is executed, fetched or
    written.
    """
    if not isinstance(files, Mapping):
        return []
    entries: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw_name, raw_text in list(files.items())[:IMPORT_FILES_LIMIT]:
        name = str(raw_name or "")
        path = Path(name)
        if path.suffix.lower() not in {".md", ".markdown"}:
            continue
        text = _decode(raw_text)
        if text is None or len(text) > IMPORT_FILE_MAX:
            continue
        body = _HTML_COMMENT.sub("", _strip_frontmatter(text))
        title = _one_line(path.stem, 120) or "Imported note"
        heading = ""
        titled_by_heading = False
        in_fence = False
        for line in body.split("\n"):
            if _CODE_FENCE.match(line):
                in_fence = not in_fence
                continue
            if in_fence or _RULE.match(line):
                continue
            match_heading = _HEADING.match(line)
            if match_heading:
                heading = _one_line(match_heading.group(2), 120)
                if heading and not titled_by_heading:
                    title = heading
                    titled_by_heading = True
                continue
            match_bullet = _BULLET.match(line)
            candidate = match_bullet.group(1) if match_bullet else line
            plain = _plain_line(candidate)
            if len(plain) < 2:
                continue
            key = plain.lower()
            if key in seen:
                continue
            seen.add(key)
            entries.append(
                {
                    "title": heading or title,
                    "text": plain,
                    "source": path.name,
                }
            )
            if len(entries) >= IMPORT_ITEMS_LIMIT:
                return entries
    return entries


def read_inbox(vault_dir: str | Path) -> dict[str, str]:
    """Read Markdown files from ``<vault>/Rover/Inbox/`` and ``Rover/Import.md``.

    Read-only: symlinks and files outside the vault are ignored. Missing folders
    give an empty mapping.
    """
    try:
        vault = resolve_vault(vault_dir)
    except ValueError:
        return {}
    candidates: list[Path] = []
    inbox = vault / EXPORT_ROOT / "Inbox"
    try:
        if inbox.is_dir() and not inbox.is_symlink():
            candidates.extend(sorted(inbox.glob("*.md"))[:IMPORT_FILES_LIMIT])
    except OSError:
        pass
    single = vault / EXPORT_ROOT / "Import.md"
    if single.is_file() and not single.is_symlink():
        candidates.append(single)
    files: dict[str, str] = {}
    for path in candidates[:IMPORT_FILES_LIMIT]:
        try:
            if path.is_symlink():
                continue
            path.resolve(strict=True).relative_to(vault)
            if path.stat().st_size > IMPORT_FILE_MAX:
                continue
            files[path.name] = path.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue
    return files


__all__ = [
    "BRIEFS_DIR",
    "EXPORT_ROOT",
    "INBOX_DIR",
    "INBOX_FILE",
    "build_export",
    "export_to_vault",
    "parse_import",
    "read_inbox",
    "resolve_vault",
]
