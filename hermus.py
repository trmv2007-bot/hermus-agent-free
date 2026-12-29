#!/usr/bin/env python3
"""Temporary shim: the command is called `rover` now.

Kept so an existing shortcut or a script that still says `rover` keeps
working for a release. The notice goes to stderr, so the command's own stdout
stays the same for anything parsing it. Removed in a later release.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

NOTICE = "The name changed: hermus is now rover. This alias is temporary - use `rover`. Always run `rover` instead."

sys.stderr.write(NOTICE + "\n")

from rover_cli import main  # noqa: E402

if __name__ == "__main__":
    main()
