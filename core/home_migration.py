"""One-time copy of a HERMUS-era home into the Cato home.

The home folder is where the product keeps memory, onboarding, undo, profiles
and credentials. It used to be ``~/.hermus``; it is ``~/.cato`` now. A person
who has been using the product has real data in the old folder, so on the first
Cato start:

* the old folder is **copied**, never moved and never deleted - it stays exactly
  as it was, so going back is possible and nothing can be lost;
* a target that already holds data is **refused**, not merged over;
* the copy prints one line naming what was copied and where the old data stays.

The pair is resolved from the environment so a run can be pointed at two
temporary folders: ``CATO_HOME`` is the target, ``HERMUS_HOME`` the old home.
With neither set the pair is ``~/.hermus`` -> ``~/.cato``. A run that sets
``CATO_HOME`` alone is an alternate home (a test, a second profile) and is never
handed the person's real data.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

LEGACY_HOME_ENV = "HERMUS_HOME"
CURRENT_HOME_ENV = "CATO_HOME"
DEFAULT_LEGACY = ".hermus"
DEFAULT_CURRENT = ".cato"

_done = False
_notice: str | None = None


def legacy_home() -> Path:
    """Where the HERMUS-era data lives."""
    raw = (os.environ.get(LEGACY_HOME_ENV) or "").strip()
    return Path(raw).expanduser() if raw else Path.home() / DEFAULT_LEGACY


def current_home() -> Path:
    """Where Cato keeps its data."""
    raw = (os.environ.get(CURRENT_HOME_ENV) or "").strip()
    return Path(raw).expanduser() if raw else Path.home() / DEFAULT_CURRENT


def _may_migrate() -> bool:
    """Only the default pair, or a pair named explicitly, is ever migrated.

    After :func:`core.env_alias.install_env_aliases`, a lone ``HERMUS_HOME``
    appears as both names with the same value, which resolves to "source is the
    target" and copies nothing. A lone ``CATO_HOME`` means a caller chose a
    different home on purpose; the person's real folder must not follow it there.
    """
    return bool(os.environ.get(LEGACY_HOME_ENV)) or not os.environ.get(CURRENT_HOME_ENV)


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

    source, target = legacy_home(), current_home()
    if source == target or not source.is_dir() or not _has_entries(source):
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
            f"Cato could not copy your data from {source} to {target} ({exc}). "
            "Nothing was changed: the old folder is untouched and still holds your data."
        )
        return _notice

    copied = _count_files(target)
    _notice = (
        f"Cato copied {copied} file{'s' if copied != 1 else ''} from {source} into {target}. "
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
