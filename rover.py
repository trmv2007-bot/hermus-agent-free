#!/usr/bin/env python3
"""Rover - CLI Entry Point.

Thin shim: the implementation lives in :mod:`rover_cli` (one module per
command group). Kept at this path so ``./rover``, ``./bin/rover``,
``python rover.py`` and existing muscle memory keep working.
"""

import sys
from pathlib import Path

# Ensure imports work when invoked as `python rover.py` (bin/rover also sets PYTHONPATH).
sys.path.insert(0, str(Path(__file__).parent))

# A rover_* variable becomes its ROVER_* name before any module can read a
# setting, so nothing imports with half a configuration.
from core.env_alias import install_env_aliases  # noqa: E402

install_env_aliases()

from rover_cli import main  # noqa: E402

if __name__ == "__main__":
    main()
