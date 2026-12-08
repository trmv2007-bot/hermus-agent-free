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
9 with one loaded (free RAM down to 348 MB), 5 while the GPU was generating.
All 20 passed, peak RSS 452-500 MB, in every state. So the module is not failing
on its own footprint, and no timeout or memory setting makes it safe inside a
process that is already carrying 2,450 tests. Running it in its own process is
what turns a possible native crash into one failed module instead of a lost run.

Nothing is skipped or deselected: the same tests run, and this script's exit code
is the gate's.

A part that hangs is also a failure, not silence: each part has a wall-clock
bound (default 2400 s for the suite, 600 s for the speech module) and is killed
and counted as failed when it passes it. A run that never ends is not evidence.
The bounds are set from the measured healthy band — a clean full run on this PC
has taken 24-30 minutes and the speech module 30-60 seconds — so 2400 s is about
1.3x the slowest healthy run: wide enough for a bad day, narrow enough that a
stall cannot pass for a slow one.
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


def run(args: list[str], timeout: int) -> int:
    started = time.time()
    print(f"\n== hermus gate suite: {' '.join(args)} (bound {timeout}s)", flush=True)
    proc = subprocess.Popen([sys.executable, "-u", "-m", "pytest", "-q", *args], cwd=str(ROOT))
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        # pytest has children (browser drivers, harness subprocesses); a bare
        # kill would leave them holding ports after the run is declared failed.
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
        else:
            proc.kill()
        proc.wait()
        print(f"== timed out after {timeout}s; the part is killed and counted as failed", flush=True)
        code = 1
    print(f"== exit {code} in {time.time() - started:.0f}s", flush=True)
    return int(code)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", choices=("unit", "voice"), help="run one part instead of both")
    parser.add_argument("--unit-timeout", type=int, default=2400, help="wall-clock bound for the suite (seconds)")
    parser.add_argument("--voice-timeout", type=int, default=600, help="wall-clock bound for the speech module (seconds)")
    options = parser.parse_args()

    parts: list[tuple[list[str], int]] = []
    if options.only in (None, "unit"):
        parts.append((["--ignore=" + VOICE_MODULE], int(options.unit_timeout)))
    if options.only in (None, "voice"):
        parts.append(([VOICE_MODULE], int(options.voice_timeout)))

    failures = 0
    for args, timeout in parts:
        failures += 1 if run(args, timeout) else 0
    print(f"\n== {len(parts)} part(s), {failures} failed part(s)", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
