#!/usr/bin/env python3
"""Temporary shim: the command is called `cato` now.

Kept so an existing shortcut or a script that still says `hermus` keeps
working for a release. The notice goes to stderr, so the command's own stdout
stays the same for anything parsing it. Removed in a later release.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

NOTICE = "The name changed: hermus is now cato. This alias is temporary - use `cato`."

sys.stderr.write(NOTICE + "\n")

from cato_cli import main  # noqa: E402

if __name__ == "__main__":
    main()
