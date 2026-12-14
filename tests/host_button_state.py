"""Read the real logical button state from a process that is not the patient.

Used by ``test_pointer_guard_host.py`` so "the button is up" is a measurement
from outside the process under test, not a claim the test makes about itself.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json

VK_LBUTTON = 0x01
VK_RBUTTON = 0x02


def read() -> dict:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetAsyncKeyState.restype = ctypes.c_short
    point = wt.POINT()
    user32.GetCursorPos(ctypes.byref(point))
    return {
        "L": bool(user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000),
        "R": bool(user32.GetAsyncKeyState(VK_RBUTTON) & 0x8000),
        "pos": [int(point.x), int(point.y)],
    }


if __name__ == "__main__":
    print(json.dumps(read()))
