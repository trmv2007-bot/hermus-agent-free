"""A process that plays the *target application* in the crash tests.

The automation process dying is one failure shape; the application the action is
working on dying is another, and the journal has to tell the truth about both. So
these tests run a real second process and really kill it:

    python _target_app.py writer <path> <marker> [payload_bytes]

``writer`` truncates ``path``, writes half of ``payload``, records its pid in
``marker`` and then waits to be killed — leaving a partial file that belongs to
the application, not to the action that was journaled over it.

    python _target_app.py window <marker> [title]

``window`` stands in for an application that owns a window: it records its pid and
title, then holds until it is killed. The crash tests never send real input to the
desktop; the window backend is a fake that reads this process's liveness, so the
target really dies while nothing touches the person's screen.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        raise SystemExit(f"usage: {Path(argv[0]).name} writer|window <marker> [...]")
    mode, marker = argv[1], argv[2]
    if mode == "writer":
        if len(argv) < 4:
            raise SystemExit("writer needs a path")
        path = Path(argv[3])
        payload = ("TARGET APPLICATION PAYLOAD " * 400).encode("utf-8")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as handle:
            handle.write(payload[: len(payload) // 2])
            handle.flush()
            Path(marker).write_text(str(os.getpid()), encoding="utf-8")
            time.sleep(120)
    elif mode == "window":
        title = argv[3] if len(argv) > 3 else "Untitled - Notepad"
        Path(marker).write_text(f"{os.getpid()}\n{title}", encoding="utf-8")
        time.sleep(120)
    else:
        raise SystemExit(f"unknown mode {mode!r}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
