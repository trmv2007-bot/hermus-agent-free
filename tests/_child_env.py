"""One environment for a child process: its own home *and* its own data dir.

A child that inherits the session's ``HERMUS_DATA_DIR`` writes the session's
``memory.db`` while the parent process — and any sibling child — also has it
open. SQLite before 3.51.3 can lose a committed transaction when two
connections on one WAL database write/checkpoint at the same instant, so a
test that spawns a worker must hand it both variables, not only ``HERMUS_HOME``.
"""

from __future__ import annotations

import os
from pathlib import Path


def child_env(home: str | Path, **extra: str) -> dict[str, str]:
    """The current environment, retargeted at ``home`` for a child process."""
    home = Path(home)
    (home / "data").mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "HERMUS_HOME": str(home), "HERMUS_DATA_DIR": str(home / "data")}
    env.update({str(key): str(value) for key, value in extra.items()})
    return env
