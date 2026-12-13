"""One release of dual naming: ``CATO_*`` first, every ``HERMUS_*`` still honoured.

The product used to read its settings from ``HERMUS_`` variables. It reads
``CATO_`` now, and an existing machine is full of the old names - a shell
profile, a service unit, a pooled API key the KeyPool was configured with. A
rename that made those stop working would break an install that is working, so
for one release both spellings are read:

* ``CATO_*`` always wins when both are set;
* a ``HERMUS_*`` variable is copied to its ``CATO_`` name when that name is
  unset, and its name is recorded;
* the recorded names become exactly one warning line, printed once per process.

The copy happens in ``os.environ``, so everything downstream - pydantic
settings, ``os.getenv`` calls, a child process - sees one spelling only.
"""

from __future__ import annotations

import os
import sys
from collections.abc import MutableMapping

LEGACY_PREFIX = "HERMUS_"
CURRENT_PREFIX = "CATO_"

#: Legacy names whose value the process is actually running on, oldest first.
_legacy_in_effect: list[str] = []
_notice_printed = False


def install_env_aliases(env: MutableMapping[str, str] | None = None) -> list[str]:
    """Copy every unpaired ``HERMUS_*`` to its ``CATO_*`` name; return what was mapped.

    Idempotent and cheap enough to call on every config read: a name already
    paired with a ``CATO_*`` value is left alone, because the new name wins.
    """
    source = os.environ if env is None else env
    mapped: list[str] = []
    for key in sorted(source):
        if not key.startswith(LEGACY_PREFIX):
            continue
        current = CURRENT_PREFIX + key[len(LEGACY_PREFIX) :]
        if current in source:
            continue
        source[current] = source[key]
        mapped.append(key)
        if key not in _legacy_in_effect:
            _legacy_in_effect.append(key)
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
    return (
        f"Cato is reading {len(_legacy_in_effect)} {plural} under the old HERMUS_ prefix ({names}). "
        "Rename it to CATO_ to silence this; the old name stops working in a later release."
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
