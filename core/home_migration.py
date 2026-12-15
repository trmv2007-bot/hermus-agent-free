"""One-time copy of an older home into the Rover home.

The home folder is where the product keeps memory, onboarding, undo, profiles
and credentials. It has been ``~/.hermus`` and then ``~/.cato``; it is
``~/.rover`` now. A person who has been using the product has real data in the
old folder, so on the first Rover start:

* the old folder is **copied**, never moved and never deleted - it stays exactly
  as it was, so going back is possible and nothing can be lost;
* ``~/.cato`` wins over ``~/.hermus`` when both exist, because it is newer;
* a target that already holds data is **refused**, not merged over;
* the copy prints one line naming both folders.

A real home is not always small: his is 143,886 files and three quarters of a
gigabyte, so the copy takes minutes. It says so while it works - one plain line
naming the folders and the file count, at least every :data:`HEARTBEAT_S` - and
never a progress bar. The work is staged in a folder of its own per attempt, so
a second attempt cannot reuse a half-copied staging folder, and a copy that has
already finished is never thrown away: if something creates the target while the
copy runs, the finished copy is kept and the line says where.

The pair is resolved from the environment so a run can be pointed at two
temporary folders: ``ROVER_HOME`` is the target, ``CATO_HOME`` / ``HERMUS_HOME``
name an old home explicitly. A run that names only ``ROVER_HOME`` is an
alternate home (a test, a second profile) and is never handed the person's real
data.
"""

from __future__ import annotations

import os
import shutil
import sys
import time
from pathlib import Path

CURRENT_HOME_ENV = "ROVER_HOME"
#: Newest first: the home a person used most recently is the one to copy from.
LEGACY_HOMES = (("CATO_HOME", ".cato"), ("HERMUS_HOME", ".hermus"))
DEFAULT_CURRENT = ".rover"

#: How often a long copy says what it is doing. One line, never a bar.
HEARTBEAT_S = 15.0

_done = False
_notice: str | None = None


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


def migrate_legacy_home() -> str | None:
    """Copy the old home once; return the one line to show, or ``None``.

    Idempotent for the life of the process and cheap after the first call.
    """
    global _done, _notice
    if _done:
        return _notice
    _done = True

    target = current_home()
    source = legacy_home()
    if source is None or source == target or not _has_entries(source):
        return None
    if _has_entries(target):
        return None
    if not _may_migrate():
        return None

    # Staged under a name this attempt owns: an interrupted copy leaves a folder
    # nobody will mistake for a home, and a second attempt never inherits it.
    staging = target.with_name(f"{target.name}.incoming-{os.getpid()}")
    shutil.rmtree(staging, ignore_errors=True)
    try:
        copied = _copy_tree(source, staging, target)
    except OSError as exc:
        shutil.rmtree(staging, ignore_errors=True)
        _notice = (
            f"Rover could not copy your data from {source} to {target} ({exc}). "
            "Nothing was changed: the old folder is untouched and still holds your data."
        )
        return _notice

    problem = _publish(staging, target)
    if problem == "appeared":
        _notice = (
            f"Rover finished copying {copied} file{'s' if copied != 1 else ''} from {source}, but {target} "
            f"appeared while it was copying, so the copy is kept in {staging} instead. Nothing was lost: "
            f"your old folder {source} is untouched and both folders are on disk."
        )
        return _notice
    if problem is not None:
        _notice = (
            f"Rover copied {copied} file{'s' if copied != 1 else ''} from {source} but could not move the copy "
            f"into {target} ({problem}). The copy is in {staging} and {target}; your old folder is untouched."
        )
        return _notice

    _notice = (
        f"Rover copied {copied} file{'s' if copied != 1 else ''} from {source} into {target}. "
        f"Your old folder is untouched and stays there as a fallback."
    )
    return _notice


def notice() -> str | None:
    """The line for a previous call, for the CLI to print once."""
    return _notice


def reset_for_tests() -> None:
    """Allow another migration in the same process."""
    global _done, _notice
    _done = False
    _notice = None
