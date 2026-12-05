#!/usr/bin/env python3
"""The complete required suite, in the two processes gate 7 needs.

    python scripts/gate_suite.py                  # both parts, in order
    python scripts/gate_suite.py --only unit      # everything except the speech model
    python scripts/gate_suite.py --only voice     # just tests/test_voice_live.py

Why two processes and not one `pytest -q`:

``tests/test_voice_live.py`` loads faster-whisper, which is native code. On this
PC that module has taken the interpreter down twice inside a full-suite run —
once as ``RuntimeError: mkl_malloc: failed to allocate memory`` inside
``ctranslate2.encode`` and once as ``Windows fatal exception: access violation``
during the model load — and neither is catchable from Python: the second leaves
no Python frame at all, so the run dies and takes every result with it.

Measured before choosing, 20 runs of the module alone: 6 with no model resident,
6 with one resident (free RAM down to 348 MB), 5 while the GPU was generating.
All 20 passed, peak RSS 452-500 MB, in every state. So the module is not failing
on its own footprint, and no timeout or memory setting makes it safe inside a
process that is already carrying 2,400 tests. Running it in its own process is
what turns a possible native crash into one failed module instead of a lost run.

Nothing is skipped or deselected: the same tests run, and this script's exit code
is the gate's.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

#: The module whose native model may take the interpreter down.
VOICE_MODULE = "tests/test_voice_live.py"


def run(args: list[str]) -> int:
    started = time.time()
    print(f"\n== hermus gate suite: {' '.join(args)}", flush=True)
    proc = subprocess.run([sys.executable, "-u", "-m", "pytest", "-q", *args], cwd=str(ROOT))
    print(f"== exit {proc.returncode} in {time.time() - started:.0f}s", flush=True)
    return int(proc.returncode)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", choices=("unit", "voice"), help="run one part instead of both")
    options = parser.parse_args()

    parts: list[list[str]] = []
    if options.only in (None, "unit"):
        parts.append(["--ignore=" + VOICE_MODULE])
    if options.only in (None, "voice"):
        parts.append([VOICE_MODULE])

    failures = 0
    for part in parts:
        failures += 1 if run(part) else 0
    print(f"\n== {len(parts)} part(s), {failures} failed part(s)", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
