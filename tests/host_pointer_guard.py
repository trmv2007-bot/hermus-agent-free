"""The patient for ``test_pointer_guard_host.py``: a takeover that gets killed.

Not a test module (pytest collects ``test_*.py``). This process does what a real
takeover does — arm the parachute, press a button, hold or drag — onto a window
it opens itself, so the kill test never lands a click on anything of the
person's. It prints one JSON line per stage and then waits to be killed.
"""

from __future__ import annotations

import json
import os
import sys
import time
import tkinter as tk

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from core import hold_guard  # noqa: E402
from core.presence_cursor import Win32Backend  # noqa: E402

#: Where the scratch window is placed, and so where the press goes.
WINDOW = (140, 140, 300, 200)


def _window() -> tk.Tk:
    root = tk.Tk()
    root.title("rover-hold-guard-scratch")
    root.geometry(f"{WINDOW[2]}x{WINDOW[3]}+{WINDOW[0]}+{WINDOW[1]}")
    root.attributes("-topmost", True)
    tk.Label(root, text="scratch").pack(fill="both", expand=True)
    root.update()
    return root


def main() -> None:
    mode = sys.argv[1] if len(sys.argv) > 1 else "hold"
    root = _window()
    backend = Win32Backend()

    if mode == "takeover":
        # The whole product path: refusal rules, then arm, then press.
        from core import presence_cursor
        from core.computer.input_guard import declare_interactive

        declare_interactive("hold-guard-host-test", allow_in_tests=True)
        before = backend.position()
        target = (WINDOW[0] + WINDOW[2] // 2, WINDOW[1] + WINDOW[3] // 2)
        result = presence_cursor.takeover("click", target, dry_run=False)
        print(
            json.dumps(
                {
                    "armed": True,
                    "guard_available": presence_cursor.capability()["guard"],
                    "outcome": result.report.outcome,
                    "sentence": result.report.sentence,
                    "pointer_returned": list(result.pointer_returned) if result.pointer_returned else None,
                    "before": list(before),
                }
            ),
            flush=True,
        )
        root.update()
        root.destroy()
        return

    started = time.perf_counter()
    guard = None if os.environ.get("NO_GUARD") == "1" else hold_guard.arm()
    print(
        json.dumps(
            {
                "armed": guard is not None,
                "arm_ms": round((time.perf_counter() - started) * 1000, 1),
                "guard_pid": guard.pid if guard else None,
            }
        ),
        flush=True,
    )

    target = (WINDOW[0] + WINDOW[2] // 2, WINDOW[1] + WINDOW[3] // 2)
    backend.move(target[0], target[1])
    time.sleep(0.06)

    if mode == "arm-only":
        # Armed and never pressed: the guard owes nothing and must send nothing.
        print(json.dumps({"pressed": False}), flush=True)
        time.sleep(10)
        return

    if guard:
        guard.press("left")  # recorded before the button goes down
    backend.down("left")
    print(json.dumps({"pressed": True, "at": list(target)}), flush=True)

    if mode == "press-edge":
        time.sleep(10)
    elif mode == "drag":
        for step in range(1, 500):
            backend.move(target[0] + step * 2, target[1] + step)
            time.sleep(0.008)
    elif mode == "return":
        time.sleep(0.05)
        backend.up("left")
        if guard:
            guard.released()
        print(json.dumps({"returned_home": True}), flush=True)
        time.sleep(10)
    else:
        time.sleep(10)
    root.destroy()


if __name__ == "__main__":
    main()
