"""One-time copy of an older home into the Rover home.

The home folder is where the product keeps memory, onboarding, undo, profiles
and credentials. It has been ``~/.rover`` and then ``~/.rover``; it is
``~/.rover`` now. A person who has been using the product has real data in the
old folder, so on the first Rover start:

* the old folder is **copied**, never moved and never deleted - it stays exactly
  as it was, so going back is possible and nothing can be lost;
* ``~/.rover`` wins over ``~/.rover`` when both exist, because it is newer;
* a target that holds real data is **refused**, not merged over;
* a target that exists but holds no onboarding record, no memory rows and no
  sessions is **migrated into**, keeping any file in it that is newer - a stray
  empty database is not a reason to make a person's memories disappear;
* the copy prints one line naming both folders.

Every outcome returns a sentence. A migration that says nothing is the bug this
module exists to prevent: an empty ``~/.rover`` skeleton once made the first
Rover start skip a fully populated ``~/.rover`` and come up pretending to be a
fresh install.

A real home is not always small: his is 143,886 files and three quarters of a
gigabyte, so the copy takes minutes. It says so while it works - one plain line
naming the folders and the file count, at least every :data:`HEARTBEAT_S` - and
never a progress bar. The work is staged in a folder of its own per attempt, so
a second attempt cannot reuse a half-copied staging folder, and a copy that has
already finished is never thrown away: if something creates the target while the
copy runs, the finished copy is kept and the line says where.

The pair is resolved from the environment so a run can be pointed at two
temporary folders: ``ROVER_HOME`` is the target, ``rover_HOME`` / ``rover_HOME``
name an old home explicitly. A run that names only ``ROVER_HOME`` is an
alternate home (a test, a second profile) and is never handed the person's real
data.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CURRENT_HOME_ENV = "ROVER_HOME"
#: Newest first: the home a person used most recently is the one to copy from.
LEGACY_HOMES = (("rover_HOME", ".rover"), ("rover_HOME", ".rover"))
DEFAULT_CURRENT = ".rover"

#: How often a long copy says what it is doing. One line, never a bar.
HEARTBEAT_S = 15.0

#: The outcomes a migration can have. Every one of them carries a sentence.
STATE_PENDING = "pending"
STATE_COPIED = "copied"
STATE_MERGED = "merged"
STATE_REFUSED = "refused"
STATE_NOTHING = "nothing"
STATE_FAILED = "failed"
STATE_ADOPTED = "adopted"

#: A SQLite file at the top of a home (or in ``memory/``) is where the product
#: keeps its rows. Deeper copies - the checkpoints tree - are backups, not the
#: home's own data, and counting them would make a skeleton look full.
SQLITE_SUFFIXES = (".sqlite3", ".db")

_done = False
_report: dict[str, Any] | None = None


@dataclass(frozen=True)
class HomeReading:
    """What one home actually holds, measured rather than inferred from size."""

    path: Path
    #: ``None`` until a caller asks for the walk; every start must stay cheap.
    files: int | None = None
    memory_rows: int = 0
    sessions: int = 0
    onboarding: bool = False

    @property
    def meaningful(self) -> bool:
        """True when this home has something a person would miss."""
        return self.onboarding or self.memory_rows > 0 or self.sessions > 0

    @property
    def rank(self) -> tuple[int, int]:
        """Which home is fuller: rows first, then sessions. Files are noise."""
        return (self.memory_rows, self.sessions)

    def summary(self) -> str:
        files = f"{self.files:,} file{'s' if self.files != 1 else ''}" if self.files is not None else "file count not measured"
        rows = f"{self.memory_rows:,} memory row{'s' if self.memory_rows != 1 else ''}"
        sessions = f"{self.sessions:,} session{'s' if self.sessions != 1 else ''}"
        return f"{files}, {rows}, {sessions}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "files": self.files,
            "memory_rows": self.memory_rows,
            "sessions": self.sessions,
            "onboarding": self.onboarding,
            "meaningful": self.meaningful,
        }


def _env_path(name: str) -> Path | None:
    raw = (os.environ.get(name) or "").strip()
    return Path(raw).expanduser() if raw else None


def legacy_home() -> Path | None:
    """The older home to copy from: named explicitly, else the newest that exists."""
    for name, _ in LEGACY_HOMES:
        named = _env_path(name)
        if named is not None:
            return named
    for _, folder in LEGACY_HOMES:
        candidate = Path.home() / folder
        if candidate.is_dir():
            return candidate
    return None


def current_home() -> Path:
    """Where Rover keeps its data."""
    return _env_path(CURRENT_HOME_ENV) or Path.home() / DEFAULT_CURRENT


def _may_migrate() -> bool:
    """Only the default pair, or a pair named explicitly, is ever migrated."""
    return any(os.environ.get(name) for name, _ in LEGACY_HOMES) or not os.environ.get(CURRENT_HOME_ENV)


def _same_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return left == right


def _has_entries(path: Path) -> bool:
    try:
        return any(path.iterdir())
    except OSError:
        return False


def _count_files(path: Path) -> int:
    total = 0
    for _, _, files in os.walk(path):
        total += len(files)
    return total


def _has_onboarding(path: Path) -> bool:
    """A file that exists but says ``{}`` is not a record; unreadable data is."""
    candidate = path / "onboarding.json"
    try:
        raw = candidate.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if not raw.strip():
        return False
    try:
        data = json.loads(raw)
    except ValueError:
        return True
    return bool(data)


def _database_files(home: Path) -> list[Path]:
    found: list[Path] = []
    for folder in (home, home / "memory"):
        try:
            for entry in sorted(folder.iterdir()):
                if entry.is_file() and entry.suffix.lower() in SQLITE_SUFFIXES:
                    found.append(entry)
        except OSError:
            continue
    return found


def _known_table_rows(connection: sqlite3.Connection, name: str) -> int:
    """Rows in one of the product's home tables; every statement is a literal."""
    try:
        if name == "embeddings":
            return int(connection.execute('SELECT COUNT(*) FROM "embeddings"').fetchone()[0])
        if name == "executive_events":
            return int(connection.execute('SELECT COUNT(*) FROM "executive_events"').fetchone()[0])
        if name == "executive_goals":
            return int(connection.execute('SELECT COUNT(*) FROM "executive_goals"').fetchone()[0])
        if name == "executive_state":
            return int(connection.execute('SELECT COUNT(*) FROM "executive_state"').fetchone()[0])
        if name == "kv":
            return int(connection.execute('SELECT COUNT(*) FROM "kv"').fetchone()[0])
        if name == "memories":
            return int(connection.execute('SELECT COUNT(*) FROM "memories"').fetchone()[0])
        if name == "memory_access":
            return int(connection.execute('SELECT COUNT(*) FROM "memory_access"').fetchone()[0])
        if name == "memory_tombstones":
            return int(connection.execute('SELECT COUNT(*) FROM "memory_tombstones"').fetchone()[0])
        if name == "skill_usage":
            return int(connection.execute('SELECT COUNT(*) FROM "skill_usage"').fetchone()[0])
    except sqlite3.Error:
        return 0
    return 0


def _sqlite_rows(path: Path) -> int:
    """Rows in every user table of one SQLite file; unreadable counts as zero."""
    try:
        uri = path.resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=1.0)
    except (OSError, sqlite3.Error):
        return 0
    try:
        names = [
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")
        ]
        total = 0
        for name in names:
            total += _known_table_rows(connection, str(name))
        return total
    except sqlite3.Error:
        return 0
    finally:
        connection.close()


def _read_home(path: Path | None, *, deep: bool = False) -> HomeReading:
    """Measure a home; the file walk is opt-in because a real one is huge."""
    if path is None:
        return HomeReading(Path(""))
    try:
        if not path.is_dir():
            return HomeReading(path)
    except OSError:
        return HomeReading(path)
    rows = sum(_sqlite_rows(candidate) for candidate in _database_files(path))
    return HomeReading(
        path=path,
        files=_count_files(path) if deep else None,
        memory_rows=rows,
        sessions=_count_files(path / "sessions"),
        onboarding=_has_onboarding(path),
    )


def _as_minutes(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes, rest = divmod(int(seconds), 60)
    return f"{minutes}m {rest:02d}s"


def _copy_tree(source: Path, staging: Path, target: Path, *, stream=None, heartbeat_s: float | None = None) -> int:
    """Copy ``source`` into ``staging``, saying how far it has got; return the file count.

    ``shutil.copytree`` cannot report progress, and a first start on a large home
    printed nothing for five minutes, which reads as a hang. One plain line every
    :data:`HEARTBEAT_S` is the whole fix: it names both folders and the files
    copied so far, so a person can tell work from a wedge.
    """
    interval = HEARTBEAT_S if heartbeat_s is None else heartbeat_s
    out = stream or sys.stderr
    started = time.monotonic()
    last = started
    copied = 0
    staging.mkdir(parents=True, exist_ok=True)
    for folder, _dirs, files in os.walk(source):
        relative = os.path.relpath(folder, source)
        target_dir = staging if relative == "." else staging / relative
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in files:
            shutil.copy2(Path(folder) / name, target_dir / name)
            copied += 1
            now = time.monotonic()
            if interval >= 0 and now - last >= interval:
                last = now
                out.write(
                    f"Rover is still copying your data from {source} into {target}: "
                    f"{copied:,} files so far ({_as_minutes(now - started)}).\n"
                )
                if hasattr(out, "flush"):
                    out.flush()
    return copied


def _keep_target_version(target_file: Path, staged_file: Path) -> bool:
    """Whether an existing target file is worth keeping over the source copy.

    Newer wins, because a file the person's own Rover wrote must not be replaced
    by an older copy. The one exception is a SQLite file: an empty skeleton is
    often newer than the populated old home, and letting its timestamp win would
    throw away every memory row it was supposed to receive.
    """
    try:
        if target_file.stat().st_mtime <= staged_file.stat().st_mtime:
            return False
    except OSError:
        return False
    if target_file.suffix.lower() in SQLITE_SUFFIXES:
        return _sqlite_rows(target_file) >= _sqlite_rows(staged_file)
    return True


def _merge_target_into_staging(target: Path, staging: Path) -> int:
    """Copy the target's own files into the staged copy; return how many were kept."""
    kept = 0
    for folder, _dirs, files in os.walk(target):
        relative = os.path.relpath(folder, target)
        destination_dir = staging if relative == "." else staging / relative
        for name in files:
            existing = Path(folder) / name
            destination = destination_dir / name
            try:
                if destination.exists():
                    if destination.is_dir() or not _keep_target_version(existing, destination):
                        continue
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(existing, destination)
            except OSError:
                continue
            kept += 1
    return kept


def _publish(staging: Path, target: Path) -> str | None:
    """Move the finished copy into place; return why it could not, or ``None``.

    The target may appear while the copy runs - a stray start, another shell, a
    service - and on Windows the rename then fails with ``WinError 5``. The copy
    underneath that rename is complete work, so it is kept whatever happens: an
    empty target folder is filled entry by entry, and a target with data is left
    alone rather than merged over.
    """
    if target.exists():
        if not target.is_dir() or _has_entries(target):
            return "appeared"
        try:
            for entry in list(staging.iterdir()):
                shutil.move(str(entry), str(target / entry.name))
            staging.rmdir()
        except OSError as exc:
            return str(exc) or "the empty target folder could not be filled"
        return None
    try:
        staging.replace(target)
    except OSError as exc:
        return str(exc) or "the target could not be replaced"
    return None


def _publish_merged(staging: Path, target: Path, backup: Path) -> str | None:
    """Put the merged copy in place, keeping the previous target at ``backup``.

    The previous target is renamed aside first - it is the only copy of anything
    this run did not merge - and restored if the new copy cannot take its place.
    """
    moved = False
    try:
        if target.exists():
            target.replace(backup)
            moved = True
        staging.replace(target)
    except OSError as exc:
        if moved and not target.exists():
            try:
                backup.replace(target)
            except OSError:
                pass
        return str(exc) or "the merged home could not be published"
    # The previous target is kept, not deleted: it is the undo record for a
    # merge, and a person can always put it back by renaming it over the home.
    return None


def _record(
    state: str,
    notice: str,
    *,
    source: Path | None,
    target: Path,
    source_reading: HomeReading | None,
    target_reading: HomeReading | None,
    degraded: bool = False,
    speak: bool | None = None,
    copied: int = 0,
    kept: int = 0,
    command: str = "",
) -> str:
    global _report
    attention = state in (STATE_COPIED, STATE_MERGED, STATE_FAILED, STATE_ADOPTED) or (state == STATE_REFUSED and degraded)
    if speak is not None:
        attention = speak
    _report = {
        "state": state,
        "notice": notice,
        "degraded": bool(degraded),
        "attention": bool(attention),
        "source": source_reading.as_dict() if source_reading is not None else None,
        "target": target_reading.as_dict() if target_reading is not None else None,
        "homes": {"source": str(source) if source is not None else "", "target": str(target)},
        "copied": copied,
        "kept": kept,
        "command": command,
    }
    return notice


def _nothing(
    message: str,
    *,
    source: Path | None,
    target: Path,
    source_reading: HomeReading | None,
    target_reading: HomeReading | None,
    speak: bool = False,
) -> str:
    return _record(
        STATE_NOTHING,
        message,
        source=source,
        target=target,
        source_reading=source_reading,
        target_reading=target_reading,
        speak=speak,
    )


def migrate_legacy_home() -> str:
    """Resolve the home once; return the one sentence that says what happened.

    Idempotent for the life of the process and cheap after the first call. The
    sentence is returned for every outcome, including ``nothing``; :func:`notice`
    decides which outcomes are also worth printing at startup.
    """
    global _done
    if _done and _report is not None:
        return str(_report["notice"])
    _done = True

    target = current_home()
    source = legacy_home()
    target_reading = _read_home(target)
    source_reading = _read_home(source)

    if not _may_migrate():
        return _nothing(
            f"Nothing to migrate: {target} is an alternate home, so no older home was copied into it.",
            source=source,
            target=target,
            source_reading=source_reading,
            target_reading=target_reading,
            speak=False,
        )
    if source is None:
        return _nothing(
            f"Nothing to migrate: no older home was found, so Rover started with a clean home at {target}.",
            source=None,
            target=target,
            source_reading=None,
            target_reading=target_reading,
            speak=not _has_entries(target),
        )
    if _same_path(source, target):
        return _nothing(
            f"Nothing to migrate: {target} is the only home on this machine.",
            source=source,
            target=target,
            source_reading=source_reading,
            target_reading=target_reading,
            speak=False,
        )
    if not _has_entries(source):
        return _nothing(
            f"Nothing to migrate: the older home {source} is empty, so Rover started with a clean home at {target}.",
            source=source,
            target=target,
            source_reading=source_reading,
            target_reading=target_reading,
            speak=not _has_entries(target),
        )
    if source_reading.meaningful and target_reading.meaningful:
        # Both homes have something to lose; only now is the file walk worth it,
        # because the refusal sentence names both counts.
        source_reading = _read_home(source, deep=True)
        target_reading = _read_home(target, deep=True)
        command = f'rover home adopt --from "{source}"'
        if source_reading.rank > target_reading.rank:
            line = (
                f"Rover did not copy {source} ({source_reading.summary()}) into {target} "
                f"({target_reading.summary()}) because {target} already has data; nothing was changed. "
                f"To use the older home instead, run: {command}"
            )
            return _record(
                STATE_REFUSED,
                line,
                source=source,
                target=target,
                source_reading=source_reading,
                target_reading=target_reading,
                degraded=True,
                command=command,
            )
        line = (
            f"Nothing was copied: {target} ({target_reading.summary()}) already holds at least as much as "
            f"{source} ({source_reading.summary()}), so the older home was left untouched."
        )
        return _record(
            STATE_REFUSED,
            line,
            source=source,
            target=target,
            source_reading=source_reading,
            target_reading=target_reading,
            degraded=False,
            speak=False,
            command=command,
        )
    if target.exists() and not target.is_dir():
        line = (
            f"Rover did not copy {source} into {target} because {target} is a file, not a folder. "
            f"Nothing was changed and your old folder is untouched."
        )
        return _record(
            STATE_FAILED,
            line,
            source=source,
            target=target,
            source_reading=source_reading,
            target_reading=target_reading,
        )

    # A target that existed before this attempt is empty of meaningful data and
    # is merged into; one that appears during the copy is a race, and the finished
    # copy is kept beside it instead of being written over.
    target_existed = target.exists()

    # Staged under a name this attempt owns: an interrupted copy leaves a folder
    # nobody will mistake for a home, and a second attempt never inherits it.
    staging = target.with_name(f"{target.name}.incoming-{os.getpid()}")
    shutil.rmtree(staging, ignore_errors=True)
    try:
        copied = _copy_tree(source, staging, target)
    except OSError as exc:
        shutil.rmtree(staging, ignore_errors=True)
        line = (
            f"Rover could not copy your data from {source} to {target} ({exc}). "
            "Nothing was changed: the old folder is untouched and still holds your data."
        )
        return _record(
            STATE_FAILED,
            line,
            source=source,
            target=target,
            source_reading=source_reading,
            target_reading=target_reading,
            copied=0,
        )

    if target_existed:
        try:
            kept = _merge_target_into_staging(target, staging)
        except OSError as exc:
            shutil.rmtree(staging, ignore_errors=True)
            line = (
                f"Rover read {source} but could not merge it into {target} ({exc}). "
                f"Nothing was changed: {target} and your old folder are untouched."
            )
            return _record(
                STATE_FAILED,
                line,
                source=source,
                target=target,
                source_reading=source_reading,
                target_reading=target_reading,
                copied=copied,
            )
        backup = target.with_name(f"{target.name}.before-merge-{os.getpid()}")
        problem = _publish_merged(staging, target, backup)
        if problem is not None:
            line = (
                f"Rover copied {copied} file{'s' if copied != 1 else ''} from {source} but could not move the "
                f"merged home into {target} ({problem}). The copy is in {staging}; {target} and your old folder "
                "are untouched."
            )
            return _record(
                STATE_FAILED,
                line,
                source=source,
                target=target,
                source_reading=source_reading,
                target_reading=target_reading,
                copied=copied,
                kept=kept,
            )
        line = (
            f"Rover copied {copied} file{'s' if copied != 1 else ''} from {source} into {target}, which held no "
            f"onboarding, memories or sessions, and kept {kept} file{'s' if kept != 1 else ''} that "
            f"{'was' if kept == 1 else 'were'} already there and newer or not in the old home. "
            "Your old folder is untouched and stays there as a fallback."
        )
        if backup.exists():
            line += f" The previous Rover home is kept at {backup}."
        return _record(
            STATE_MERGED,
            line,
            source=source,
            target=target,
            source_reading=source_reading,
            target_reading=_read_home(target),
            copied=copied,
            kept=kept,
        )

    problem = _publish(staging, target)
    if problem == "appeared":
        line = (
            f"Rover finished copying {copied} file{'s' if copied != 1 else ''} from {source}, but {target} "
            f"appeared while it was copying, so the copy is kept in {staging} instead. Nothing was lost: "
            f"your old folder {source} is untouched and both folders are on disk."
        )
        return _record(
            STATE_FAILED,
            line,
            source=source,
            target=target,
            source_reading=source_reading,
            target_reading=target_reading,
            copied=copied,
        )
    if problem is not None:
        line = (
            f"Rover copied {copied} file{'s' if copied != 1 else ''} from {source} but could not move the copy "
            f"into {target} ({problem}). The copy is in {staging} and {target}; your old folder is untouched."
        )
        return _record(
            STATE_FAILED,
            line,
            source=source,
            target=target,
            source_reading=source_reading,
            target_reading=target_reading,
            copied=copied,
        )

    line = (
        f"Rover copied {copied} file{'s' if copied != 1 else ''} from {source} into {target}. "
        f"Your old folder is untouched and stays there as a fallback."
    )
    return _record(
        STATE_COPIED,
        line,
        source=source,
        target=target,
        source_reading=source_reading,
        target_reading=_read_home(target),
        copied=copied,
    )


def adopt_home(source: Path | str) -> str:
    """Explicitly choose an older home: copy it in, keeping the current one aside.

    This is the command the refusal names. It is the only path that may replace a
    home that already holds data, and it is reversible: the previous home is
    renamed to ``<target>.before-adopt-<timestamp>`` before anything is copied,
    and put back if the copy cannot be published. The source is never changed.
    """
    global _done
    chosen = Path(source).expanduser()
    target = current_home()
    source_reading = _read_home(chosen)
    target_reading = _read_home(target)

    if not chosen.is_dir():
        line = f"Rover did not adopt {chosen}: it is not a folder. Nothing was changed."
        return _record(
            STATE_FAILED,
            line,
            source=chosen,
            target=target,
            source_reading=source_reading,
            target_reading=target_reading,
        )
    if not _has_entries(chosen):
        line = f"Rover did not adopt {chosen}: it is empty. Nothing was changed."
        return _record(
            STATE_FAILED,
            line,
            source=chosen,
            target=target,
            source_reading=source_reading,
            target_reading=target_reading,
        )
    if _same_path(chosen, target):
        line = f"Rover already uses {target}; there is nothing to adopt."
        return _record(
            STATE_NOTHING,
            line,
            source=chosen,
            target=target,
            source_reading=source_reading,
            target_reading=target_reading,
            speak=True,
        )
    try:
        chosen.resolve().relative_to(target.resolve())
    except (OSError, ValueError):
        pass
    else:
        line = f"Rover did not adopt {chosen}: it is inside the current home {target}. Nothing was changed."
        return _record(
            STATE_FAILED,
            line,
            source=chosen,
            target=target,
            source_reading=source_reading,
            target_reading=target_reading,
        )

    staging = target.with_name(f"{target.name}.incoming-{os.getpid()}")
    shutil.rmtree(staging, ignore_errors=True)
    try:
        copied = _copy_tree(chosen, staging, target)
    except OSError as exc:
        shutil.rmtree(staging, ignore_errors=True)
        line = f"Rover could not copy {chosen} into {target} ({exc}). Nothing was changed."
        return _record(
            STATE_FAILED,
            line,
            source=chosen,
            target=target,
            source_reading=source_reading,
            target_reading=target_reading,
        )

    backup: Path | None = None
    if target.exists():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = target.with_name(f"{target.name}.before-adopt-{stamp}")
        index = 2
        while backup.exists():
            backup = target.with_name(f"{target.name}.before-adopt-{stamp}-{index}")
            index += 1
        try:
            target.replace(backup)
        except OSError as exc:
            shutil.rmtree(staging, ignore_errors=True)
            line = f"Rover could not set the current home {target} aside ({exc}), so nothing was adopted. Nothing was changed."
            return _record(
                STATE_FAILED,
                line,
                source=chosen,
                target=target,
                source_reading=source_reading,
                target_reading=target_reading,
            )
    try:
        staging.replace(target)
    except OSError as exc:
        if backup is not None and not target.exists():
            try:
                backup.replace(target)
            except OSError:
                pass
        shutil.rmtree(staging, ignore_errors=True)
        line = f"Rover copied {chosen} but could not publish it as {target} ({exc}). Nothing was changed."
        return _record(
            STATE_FAILED,
            line,
            source=chosen,
            target=target,
            source_reading=source_reading,
            target_reading=target_reading,
        )

    kept = f" The previous home is kept at {backup}." if backup is not None else ""
    line = (
        f"Rover now uses {chosen}: copied {copied} file{'s' if copied != 1 else ''} into {target}."
        f"{kept} The old folder is untouched."
    )
    _done = True
    return _record(
        STATE_ADOPTED,
        line,
        source=chosen,
        target=target,
        source_reading=source_reading,
        target_reading=_read_home(target),
        copied=copied,
        command=str(chosen),
    )


def status() -> dict[str, Any]:
    """The whole outcome as plain data: state, sentence, counts, command."""
    if _report is None:
        return {
            "state": STATE_PENDING,
            "notice": "",
            "degraded": False,
            "attention": False,
            "source": None,
            "target": None,
            "homes": {"source": "", "target": ""},
            "copied": 0,
            "kept": 0,
            "command": "",
        }
    return copy.deepcopy(_report)


def status_payload() -> dict[str, Any]:
    """``status()`` in a shape ``/api/status`` and the first screen can serialise."""
    return status()


def describe() -> dict[str, Any]:
    """Status with both file counts filled in, for an explicit command.

    The dashboard polls ``/api/status``, so that payload never walks a 143,000
    file home; a person who runs ``rover home status`` asked for the number.
    """
    report = status()
    for key in ("source", "target"):
        data = report.get(key)
        if not isinstance(data, dict) or not data.get("path"):
            continue
        path = Path(str(data["path"]))
        data["files"] = _count_files(path) if path.is_dir() else 0
    return report


def notice() -> str | None:
    """The line for a previous call, for the CLI to print once.

    Only an outcome a person needs to see is printed here. ``status()`` still
    carries the sentence for every outcome, and ``rover home status`` prints it.
    """
    if _report is None:
        return None
    return str(_report["notice"]) if _report.get("attention") else None


def reset_for_tests() -> None:
    """Allow another migration in the same process."""
    global _done, _report
    _done = False
    _report = None
