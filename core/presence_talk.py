"""When the room answers, the character shows you what it is talking about.

One class of reference, resolved without reading a single screen pixel: a window
that is *open on the person's desktop right now* and that the answer names. When
exactly one window matches, the character leaves its dock, settles next to that
window with the ring on it, says one sentence, holds while the answer is read,
and walks home. When nothing matches — or two windows tie — it stays where it is
and the record says why.

Design rules carried over from the pointer slice:

* **Never guess.** :mod:`presence_app.references` decides; this module only
  obeys. A tie is not broken, it is refused.
* **Never interrupt.** No focus change, no input, no modal: this indiroverr only
  draws in the overlay that is already click-through.
* **Never outstay.** The hold is bounded and the character returns on its own.
* **Never raise.** It runs on a daemon thread after the answer is already on its
  way to the room, so a cosmetic failure can never fail a turn.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from collections.abc import Callable, Iterable
from typing import Any

from core.log import get_logger
from presence_app import cursor as cursor_policy
from presence_app import references

logger = get_logger(__name__)

#: How long the character takes to reach the window it is pointing at.
TRAVEL_MS = 520
#: How long it stays there before walking home. Long enough to read the sentence
#: twice, short enough that it is gone before it becomes scenery.
HOLD_MS = 2_600
#: The ring's own life, so it never outlives the journey by more than a moment.
POINT_TTL_MS = HOLD_MS + 900
#: The character is a little larger than a true cursor here: it is gesturing.
TALK_RADIUS = 22.0
#: Windows this small are decoration, not subjects.
MIN_WINDOW_PX = 160


def enabled() -> bool:
    """A person can turn the whole behaviour off without uninstalling anything."""
    return str(os.getenv("ROVER_PRESENCE_TALK", "1")).strip().lower() not in ("0", "false", "off", "no")


# ------------------------------------------------------------------- windows
_OVERLAY_TITLES = ("rover · presence", "rover - presence")


def _is_our_overlay(title: str, rect: dict[str, float]) -> bool:
    """The floating character itself, and anything as big as the whole screen."""
    return (title or "").strip().lower() in _OVERLAY_TITLES


def open_windows(limit: int = 48) -> list[references.WindowRef]:
    """Top-level windows a person could plausibly be looking at, in z-order."""
    if sys.platform != "win32":
        return []
    try:
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32
        found: list[references.WindowRef] = []
        enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)

        def _visit(hwnd, _lparam):
            if len(found) >= limit:
                return False
            try:
                if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                    return True
                length = user32.GetWindowTextLengthW(hwnd)
                if not length:
                    return True
                buffer = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buffer, length + 1)
                title = buffer.value
                rect = wt.RECT()
                if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    return True
                width = rect.right - rect.left
                height = rect.bottom - rect.top
                if width < MIN_WINDOW_PX or height < 120:
                    return True
                geometry = {"x": float(rect.left), "y": float(rect.top), "w": float(width), "h": float(height)}
                # A window whose top-left is off every screen is a ghost of a
                # hidden app, not something the person is looking at.
                if rect.right < 0 or rect.bottom < 0:
                    return True
                if _is_our_overlay(title, geometry):
                    return True
                found.append(
                    references.WindowRef(
                        title=title,
                        process=_process_of(int(hwnd)),
                        rect=geometry,
                        hwnd=int(hwnd),
                    )
                )
            except Exception:  # noqa: BLE001 - one odd window never stops the walk
                return True
            return True

        user32.EnumWindows(enum_proc(_visit), 0)
        return found
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[talk] window enumeration failed: {exc}")
        return []


def _process_of(hwnd: int) -> str:
    try:
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        handle = kernel32.OpenProcess(0x1000, False, pid.value)
        if not handle:
            return ""
        try:
            size = wt.DWORD(1024)
            buffer = ctypes.create_unicode_buffer(1024)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                return os.path.basename(buffer.value)
            return ""
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return ""


def anchor_for(rect: dict[str, float], *, inset: float = 64.0) -> tuple[float, float]:
    """Where the character settles: inside the window's bottom-right corner.

    The bottom-right is nearest the dock, so the walk is short and the character
    never crosses the thing it is pointing at to get there.
    """
    x = float(rect.get("x") or 0) + float(rect.get("w") or 0) - inset
    y = float(rect.get("y") or 0) + float(rect.get("h") or 0) - inset
    return (x, y)


# ------------------------------------------------------------------ indiroverr
def _bridge():
    try:
        from presence_app.bridge import get_presence_bridge

        return get_presence_bridge()
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[talk] no bridge: {exc}")
        return None


def _home(bridge: Any) -> tuple[float, float]:
    try:
        snapshot = bridge.snapshot() or {}
        displays = snapshot.get("displays") or []
        primary = next((d for d in displays if d.get("index") == 0), displays[0] if displays else None)
        return cursor_policy.home_point(primary)
    except Exception:  # noqa: BLE001
        return cursor_policy.home_point(None)


def indicate(answer: str, *, bridge: Any = None, windows: Iterable[references.WindowRef] | None = None) -> dict[str, Any]:
    """Point at what the answer is about, or say honestly why it will not.

    Returns the record the caller logs: what was matched, what the sentence was,
    and — when nothing was pointed at — the reason.
    """
    record: dict[str, Any] = {"ok": True, "pointed": False}
    if not enabled():
        return {**record, "reason": "presence talk disabled"}
    text = (answer or "").strip()
    if not text:
        return {**record, "reason": "empty answer"}

    bridge = bridge if bridge is not None else _bridge()
    if bridge is None:
        return {**record, "reason": "no presence bridge"}

    pool = list(windows) if windows is not None else open_windows()
    reference, why = references.resolve(text, pool)
    record["why"] = why
    record["windows_seen"] = len(pool)
    if reference is None:
        logger.info(f"[talk] not pointing: {why.get('reason')} (of {len(pool)} windows)")
        return {**record, "reason": why.get("reason", "no reference")}

    home = _home(bridge)
    target = anchor_for(dict(reference.window.rect))
    record.update(
        {
            "pointed": True,
            "term": reference.term,
            "window": reference.window.as_dict(),
            "sentence": reference.sentence,
            "home": list(home),
            "target": list(target),
        }
    )
    try:
        try:
            from core import presence_notify

            presence_notify.reveal_interaction(
                "talking about " + str(reference.term or "a window"),
                ttl_s=(TRAVEL_MS + HOLD_MS) / 1000.0 + 1.5,
            )
        except Exception:  # noqa: BLE001 - a reveal is best-effort
            pass
        bridge.set_state("speaking", rationale=f"talking about {reference.term}"[:80])
        bridge.cursor(
            {
                "mode": "take",
                "from": [round(home[0], 1), round(home[1], 1)],
                "to": [round(target[0], 1), round(target[1], 1)],
                "duration_ms": TRAVEL_MS,
                "radius": TALK_RADIUS,
                "ttl_ms": TRAVEL_MS + 300,
            }
        )
        time.sleep(TRAVEL_MS / 1000.0 + 0.05)
        # Stay on the target while the sentence is up: the travel leg's own TTL
        # is short, and without this the character would snap back to the dock
        # mid-sentence while its ring was still on the window.
        bridge.cursor(
            {
                "mode": "hold",
                "from": [round(target[0], 1), round(target[1], 1)],
                "to": [round(target[0], 1), round(target[1], 1)],
                "duration_ms": 1,
                "radius": TALK_RADIUS,
                "ttl_ms": HOLD_MS + 600,
            }
        )
        try:
            bridge.point(dict(reference.window.rect), label=reference.term, ttl_ms=POINT_TTL_MS, space="physical")
        except Exception as exc:  # noqa: BLE001 - a ring is optional, the walk is not
            logger.debug(f"[talk] ring failed: {exc}")
        bridge.say(reference.sentence, ttl_ms=POINT_TTL_MS)
        time.sleep(HOLD_MS / 1000.0)
        bridge.cursor(
            {
                "mode": "home",
                "from": [round(target[0], 1), round(target[1], 1)],
                "to": [round(home[0], 1), round(home[1], 1)],
                "duration_ms": 420,
                "radius": TALK_RADIUS,
                "ttl_ms": 420 + 300,
            }
        )
        time.sleep(0.15)
        bridge.retract()
        bridge.set_state("idle", rationale="finished pointing")
    except Exception as exc:  # noqa: BLE001 - the answer already shipped
        logger.debug(f"[talk] indication failed: {exc}")
        record["ok"] = False
        record["error"] = str(exc)[:160]
    return record


def after_answer(answer: str, *, on_record: Callable[[dict[str, Any]], None] | None = None) -> None:
    """Point at the answer's subject without delaying the answer itself."""
    if not enabled() or not (answer or "").strip():
        return

    def _run() -> None:
        try:
            record = indicate(answer)
            if on_record is not None:
                on_record(record)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[talk] after_answer failed: {exc}")

    threading.Thread(target=_run, name="rover-presence-talk", daemon=True).start()


__all__ = [
    "HOLD_MS",
    "TALK_RADIUS",
    "TRAVEL_MS",
    "after_answer",
    "anchor_for",
    "enabled",
    "indicate",
    "open_windows",
]
