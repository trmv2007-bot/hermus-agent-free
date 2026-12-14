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

The pair is resolved from the environment so a run can be pointed at two
temporary folders: ``ROVER_HOME`` is the target, ``CATO_HOME`` / ``HERMUS_HOME``
name an old home explicitly. A run that names only ``ROVER_HOME`` is an
alternate home (a test, a second profile) and is never handed the person's real
data.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

CURRENT_HOME_ENV = "ROVER_HOME"
#: Newest first: the home a person used most recently is the one to copy from.
LEGACY_HOMES = (("CATO_HOME", ".cato"), ("HERMUS_HOME", ".hermus"))
DEFAULT_CURRENT = ".rover"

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

    # Copied aside and published by one rename: an interrupted copy leaves the
    # target absent, so the next start simply tries again instead of meeting a
    # half-written home that looks like data it must not touch.
    staging = target.with_name(target.name + ".incoming")
    shutil.rmtree(staging, ignore_errors=True)
    try:
        shutil.copytree(source, staging)
        staging.replace(target)
    except OSError as exc:
        shutil.rmtree(staging, ignore_errors=True)
        _notice = (
            f"Rover could not copy your data from {source} to {target} ({exc}). "
            "Nothing was changed: the old folder is untouched and still holds your data."
        )
        return _notice

    copied = _count_files(target)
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
