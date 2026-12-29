"""Two releases of dual naming: ``ROVER_*`` first, ``rover_*`` and ``rover_*`` still honoured.

The product has been renamed twice. It reads ``ROVER_`` now; an existing machine
carries earlier names in a shell profile, a service unit, or a pooled API key the
KeyPool was configured with. A rename that made those stop working would break an
install that is working, so for this release every spelling is read:

* ``ROVER_*`` always wins when it is set;
* otherwise ``rover_*`` is used, and failing that ``rover_*``;
* the legacy name that was actually used is copied to its ``ROVER_`` name and
  recorded;
* the recorded names become exactly one warning line, printed once per process.

The copy happens in ``os.environ``, so everything downstream - pydantic
settings, ``os.getenv`` calls, a child process - sees one spelling only.
"""

from __future__ import annotations

import os
import sys
from collections.abc import MutableMapping

#: Newest first: the first prefix present for a setting is the one that counts.
PREFIXES = ("ROVER_", "rover_", "rover_")
CURRENT_PREFIX = PREFIXES[0]
LEGACY_PREFIXES = PREFIXES[1:]

#: Legacy names whose value the process is actually running on, oldest first.
_legacy_in_effect: list[str] = []
_notice_printed = False


def install_env_aliases(env: MutableMapping[str, str] | None = None) -> list[str]:
    """Copy every unpaired legacy variable to its ``ROVER_*`` name; return what was mapped.

    Idempotent and cheap enough to call on every config read: a setting the
    newest prefix already carries is left alone, because the new name wins.
    """
    source = os.environ if env is None else env
    candidates: dict[str, list[tuple[int, str]]] = {}
    for key in list(source):
        for rank, prefix in enumerate(LEGACY_PREFIXES):
            if key.startswith(prefix) and len(key) > len(prefix):
                candidates.setdefault(key[len(prefix) :], []).append((rank, key))
                break

    mapped: list[str] = []
    for suffix, keys in sorted(candidates.items()):
        current = CURRENT_PREFIX + suffix
        if current in source:
            continue
        # Rank 0 is rover_, rank 1 is rover_: the newer name is the one in effect.
        legacy = min(keys)[1]
        source[current] = source[legacy]
        mapped.append(legacy)
        if legacy not in _legacy_in_effect:
            _legacy_in_effect.append(legacy)
    return mapped


def legacy_names() -> list[str]:
    """The legacy variables the environment is still running on."""
    return list(_legacy_in_effect)


def legacy_notice() -> str:
    """The one line a person sees, or an empty string when no legacy name is used."""
    if not _legacy_in_effect:
        return ""
    names = ", ".join(_legacy_in_effect)
    plural = "settings" if len(_legacy_in_effect) > 1 else "setting"
    them = "them" if len(_legacy_in_effect) > 1 else "it"
    return (
        f"Rover is reading {len(_legacy_in_effect)} {plural} under an older name ({names}). "
        f"Rename {them} to the ROVER_ prefix to silence this; the old names stop working in a later release."
    )


def print_legacy_notice(stream=None) -> bool:
    """Print the notice at most once per process. Returns whether it printed."""
    global _notice_printed
    line = legacy_notice()
    if not line or _notice_printed:
        return False
    _notice_printed = True
    (stream or sys.stderr).write(line + "\n")
    return True


def reset_for_tests() -> None:
    """Forget what was recorded, so one test cannot leak a warning into the next."""
    global _notice_printed
    _legacy_in_effect.clear()
    _notice_printed = False
