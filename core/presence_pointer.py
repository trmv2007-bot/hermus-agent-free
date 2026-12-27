"""The computer-use seam: make the floating character point before ROVER acts.

Every desktop action in ROVER flows through
:meth:`core.computer.controller.ComputerActionController._perform`, which is the
one place that knows an action is *about* to land and where. This module turns
that moment into a presence point, and holds three hard rules:

* **Never raise.** The controller calls :func:`announce` on the agent's worker
  thread; an exception here would fail a real action for a cosmetic reason, so
  everything is caught and logged once at debug level.
* **Rover uses his own cursor.** Before an action lands, the floating
  character leaves its dock and travels to the spot (a ``take`` cursor leg for
  the overlay), pins itself there while the real input runs (a ``hold`` leg),
  and walks home once the action is done and a short dwell has passed. The
  person's native pointer is put back where they left it after a real click,
  so the arrow they see acting is the character's, not theirs. The real click
  still goes through the controller's own backend untouched.
* **Never block without a watcher.** With no renderer connected the cursor
  state is still written but the seam does not sleep for a walk nobody sees.
  When the overlay is live the reach costs its travel time (~120-260 ms), so
  the character arrives before the click; ``ROVER_PRESENCE_LEAD_MS`` can ask
  for a longer lead. ``ROVER_PRESENCE_AUTOSTART=0`` stops the seam from
  starting the installed overlay shell, and ``ROVER_PRESENCE_RESTORE_POINTER=0``
  leaves the native pointer where the backend put it.
* **Never lie about the target.** A click has a coordinate, so the point is the
  cursor. Typing has no coordinate, so the point is the focused window - and if
  that cannot be measured, nothing is pointed at, because a guessed rectangle is
  worse than no rectangle.

Set ``ROVER_PRESENCE_POINTER=0`` to unhook the controller entirely.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from typing import Any

from core.log import get_logger

logger = get_logger(__name__)

CLICK_ACTIONS = frozenset({"click", "double_click", "right_click", "move_mouse"})
TEXT_ACTIONS = frozenset({"type_text", "press_key", "hotkey"})
#: Actions whose real backend moves the native pointer to do its job. After
#: these, the seam can put the person's pointer back where they left it.
POINTER_ACTIONS = frozenset({"click", "double_click", "right_click", "scroll", "click_target"})

_VERBS = {
    "click": "Click",
    "click_target": "Click",
    "double_click": "Double-click",
    "right_click": "Right-click",
    "move_mouse": "Move here",
    "scroll": "Scroll here",
    "type_text": "Type here",
    "press_key": "Keyboard",
    "hotkey": "Keyboard",
}

#: The ring around a click point, in screen pixels (physical on Windows).
CLICK_RECT_W = 96.0
CLICK_RECT_H = 56.0
#: A point outlives a normal action by a couple of seconds so it can be seen.
POINT_TTL_MS = 4_000
#: Below this, the person is typing: a subtitle must wait for them to stop.
TYPING_HOLD_MS = 700

#: Rover's own cursor: the orb leaves its dock, lands on the action, holds while
#: the real input runs, and only then walks home.
CURSOR_TRAVEL_MS = 260
CURSOR_MIN_TRAVEL_MS = 120
CURSOR_RETURN_MS = 360
#: How long the character stays on the spot after an action before going home.
#: Fast sequences (click, type, key) reuse the same cursor without a round trip.
CURSOR_DWELL_MS = 650
#: The hold outlives any single action; the controller always reports a result.
CURSOR_HOLD_TTL_MS = 15_000
#: Shell launch attempts are retried at most this often while one keeps failing.
_ENSURE_RETRY_S = 45.0
#: How far the native pointer may be from where a click put it and still be
#: considered ours to put back (a person who moved it is left alone).
_POINTER_RESTORE_TOLERANCE = 64.0

_lock = threading.RLock()
_cursor_place: tuple[float, float] | None = None
_cursor_generation = 0
_home_timer: threading.Timer | None = None
_pointer_before: dict[str, Any] | None = None
_last_ensure_attempt = 0.0


def _flag(name: str, default: str = "1") -> bool:
    return str(os.getenv(name, default)).strip().lower() not in ("0", "false", "off", "no")


def enabled() -> bool:
    """Global kill switch, honoured on every call (env may change at runtime)."""
    return _flag("ROVER_PRESENCE_POINTER", "1")


def autostart_enabled() -> bool:
    """Whether an installed presence shell may be started by the seam itself."""
    return _flag("ROVER_PRESENCE_AUTOSTART", "1")


def restore_pointer_enabled() -> bool:
    """Whether the person's native pointer is put back after a real click."""
    return _flag("ROVER_PRESENCE_RESTORE_POINTER", "1")


def lead_ms() -> int:
    """Optional wait before a pointed action, so the arrow beats the click."""
    try:
        value = int(float(os.getenv("ROVER_PRESENCE_LEAD_MS", "0")))
    except (TypeError, ValueError):
        return 0
    return max(0, min(2_000, value))


def _label_for(action: str, args: dict[str, Any]) -> str:
    verb = _VERBS.get(action, action.replace("_", " ").title())
    if action == "click" and isinstance(args.get("button"), str) and args["button"] != "left":
        return f"{args['button'].title()}-click"
    return verb


def focused_window_rect() -> dict[str, float] | None:
    """Bounding box of the foreground window, in screen pixels, on Windows.

    Returns None anywhere else, and on any failure — a missing rectangle is
    reported as "no target to point at", not as a zero-size rect.
    """
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        width = float(rect.right - rect.left)
        height = float(rect.bottom - rect.top)
        if width < 8 or height < 8:
            return None
        return {"x": float(rect.left), "y": float(rect.top), "w": width, "h": height}
    except Exception:  # noqa: BLE001 - a cosmetic probe must never break control
        return None


def target_for(action: str, args: dict[str, Any]) -> dict[str, Any] | None:
    """Pure mapping from a controller action to a presence point (or None)."""
    if not isinstance(args, dict):
        return None
    if (
        action in CLICK_ACTIONS
        or action == "click_target"
        or (action == "scroll" and args.get("x") is not None and args.get("y") is not None)
    ):
        if args.get("x") is None or args.get("y") is None:
            return None
        label = _label_for(action, args)
        try:
            x, y = float(args["x"]), float(args["y"])
        except (TypeError, ValueError):
            return None
        return {
            "rect": {"x": x - CLICK_RECT_W / 2, "y": y - CLICK_RECT_H / 2, "w": CLICK_RECT_W, "h": CLICK_RECT_H},
            "label": label,
            "action": action,
            "point": True,
        }
    if action in TEXT_ACTIONS:
        rect = focused_window_rect()
        if rect is None:
            return None
        rect = {**rect, "w": min(rect["w"], 520.0), "h": min(rect["h"], 120.0)}
        return {"rect": rect, "label": _label_for(action, args), "action": action, "point": False}
    return None


def _primary_display(displays: list[Any]) -> dict[str, Any] | None:
    for entry in displays:
        if isinstance(entry, dict) and entry.get("index") == 0:
            return entry
    return displays[0] if displays and isinstance(displays[0], dict) else None


def _cursor_geometry(displays: list[Any]) -> tuple[tuple[float, float], float]:
    """Dock point and cursor radius in the renderer's DIP space."""
    from presence_app import cursor as cursor_policy

    primary = _primary_display(displays)
    return cursor_policy.home_point(primary), cursor_policy.cursor_radius(primary)


def _live_clients(snapshot: dict[str, Any] | None) -> int:
    try:
        return int((snapshot or {}).get("clients") or 0)
    except (TypeError, ValueError):
        return 0


def _ensure_visible() -> None:
    """Start the floating character if its runtime is installed and it is not up.

    An invisible cursor is the same as no cursor: the person cannot tell that
    ROVER is the one driving the desktop. Never installs anything; rate-limited
    so a runtime that fails to start is not respawned on every click.
    """
    global _last_ensure_attempt
    if not autostart_enabled():
        return
    if os.getenv("PYTEST_CURRENT_TEST"):
        # Never spawn a desktop app from inside a test run.
        return
    try:
        from presence_app import shell

        if shell.shell_running():
            return
        now = time.monotonic()
        if _last_ensure_attempt and now - _last_ensure_attempt < _ENSURE_RETRY_S:
            return
        _last_ensure_attempt = now
        result = shell.ensure_shell(retry_seconds=_ENSURE_RETRY_S)
        if not result.get("ok"):
            logger.debug(f"[presence] shell autostart skipped: {result.get('error')}")
    except Exception as exc:  # noqa: BLE001 - a cosmetic helper may never break an action
        logger.debug(f"[presence] shell autostart failed: {exc}")


def _emit_cursor(
    bridge: Any,
    *,
    mode: str,
    start: tuple[float, float],
    end: tuple[float, float],
    duration_ms: int,
    radius: float,
    label: str = "",
    ttl_ms: int | None = None,
) -> bool:
    try:
        bridge.cursor(
            {
                "mode": mode,
                "from": [round(float(start[0]), 1), round(float(start[1]), 1)],
                "to": [round(float(end[0]), 1), round(float(end[1]), 1)],
                "duration_ms": int(duration_ms),
                "radius": round(float(radius), 1),
                "label": str(label or ""),
                "ttl_ms": int(ttl_ms if ttl_ms is not None else duration_ms + 400),
            }
        )
        return True
    except Exception as exc:  # noqa: BLE001 - the visual may never break the action
        logger.debug(f"[presence] cursor {mode} failed: {exc}")
        return False


def _move_cursor_to(bridge: Any, snapshot: dict[str, Any], target: dict[str, Any]) -> int:
    """Walk ROVER's own cursor to the action target; return ms waited for it.

    The target is the DIP centre of the point the bridge just produced (so a
    physical pixel on a scaled or secondary display lands where the ring is).
    With a renderer connected the reach is waited out, then the cursor is held
    on the spot with a long TTL while the real action runs. With no renderer the
    state is written but nothing sleeps for a walk nobody can see.
    """
    global _cursor_place, _cursor_generation, _home_timer
    point = snapshot.get("point") or {}
    try:
        end = (
            float(point.get("x", 0.0)) + float(point.get("w", 0.0)) / 2.0,
            float(point.get("y", 0.0)) + float(point.get("h", 0.0)) / 2.0,
        )
    except (TypeError, ValueError):
        return 0
    home, radius = _cursor_geometry(list(snapshot.get("displays") or []))
    label = str(target.get("label") or "")
    live = _live_clients(snapshot) > 0
    with _lock:
        _cursor_generation += 1
        if _home_timer is not None:
            _home_timer.cancel()
            _home_timer = None
        start = _cursor_place if _cursor_place is not None else home
        span = abs(end[0] - start[0]) + abs(end[1] - start[1])
        duration = int(max(CURSOR_MIN_TRAVEL_MS, min(CURSOR_TRAVEL_MS, CURSOR_MIN_TRAVEL_MS + span * 0.25)))
        if not _emit_cursor(
            bridge, mode="take", start=start, end=end, duration_ms=duration, radius=radius, label=label
        ):
            return 0
        _cursor_place = end
    waited = 0
    if live:
        waited = duration + 20
        time.sleep(waited / 1000.0)
    with _lock:
        _emit_cursor(
            bridge,
            mode="hold",
            start=end,
            end=end,
            duration_ms=1,
            radius=radius,
            label=label,
            ttl_ms=CURSOR_HOLD_TTL_MS,
        )
    return waited


def _pointer_position() -> tuple[float, float] | None:
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        point = wintypes.POINT()
        if ctypes.windll.user32.GetCursorPos(ctypes.byref(point)):
            return (float(point.x), float(point.y))
    except Exception:  # noqa: BLE001 - a probe may never break the action
        return None
    return None


def _set_pointer(x: float, y: float) -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.user32.SetCursorPos(int(round(x)), int(round(y)))
    except Exception:  # noqa: BLE001
        pass


def _remember_pointer(action: str, args: dict[str, Any]) -> None:
    """Record the person's pointer and the physical target before the action."""
    global _pointer_before
    _pointer_before = None
    if str(action) not in POINTER_ACTIONS or not restore_pointer_enabled():
        return
    try:
        if args.get("x") is None or args.get("y") is None:
            return
        target = (float(args["x"]), float(args["y"]))
    except (TypeError, ValueError):
        return
    try:
        before = _pointer_position()
    except Exception:  # noqa: BLE001 - a probe may never break the action
        return
    if before is None:
        return
    _pointer_before = {"from": before, "target": target}


def _restore_pointer() -> None:
    """Put the person's native pointer back where the real click took it from.

    Only when it is still sitting at the action's target (within a small
    tolerance): if the person has moved it themselves since, their move wins.
    """
    global _pointer_before
    remembered = _pointer_before
    _pointer_before = None
    if not remembered or not restore_pointer_enabled():
        return
    try:
        current = _pointer_position()
        if current is None:
            return
        target = remembered["target"]
        if abs(current[0] - target[0]) > _POINTER_RESTORE_TOLERANCE or abs(current[1] - target[1]) > _POINTER_RESTORE_TOLERANCE:
            return
        _set_pointer(*remembered["from"])
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[presence] pointer restore failed: {exc}")


def _walk_home(bridge: Any, generation: int) -> None:
    """Return ROVER's cursor to its dock once nothing else is acting."""
    global _cursor_place
    try:
        with _lock:
            if generation != _cursor_generation or _cursor_place is None:
                return
            start = _cursor_place
            snapshot = bridge.snapshot() or {}
            home, radius = _cursor_geometry(list(snapshot.get("displays") or []))
            if _emit_cursor(
                bridge,
                mode="home",
                start=start,
                end=home,
                duration_ms=CURSOR_RETURN_MS,
                radius=radius,
                ttl_ms=CURSOR_RETURN_MS + 400,
            ):
                _cursor_place = None
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[presence] cursor home failed: {exc}")


def _schedule_home(bridge: Any) -> None:
    global _cursor_generation, _home_timer
    with _lock:
        _cursor_generation += 1
        generation = _cursor_generation
        if _home_timer is not None:
            _home_timer.cancel()
            _home_timer = None
        if _cursor_place is None:
            return
        timer = threading.Timer(CURSOR_DWELL_MS / 1000.0, _walk_home, args=(bridge, generation))
        timer.daemon = True
        timer.name = "rover-presence-cursor-home"
        _home_timer = timer
        timer.start()


def announce(action: str, args: dict[str, Any] | None = None, *, source: str = "computer") -> dict[str, Any] | None:
    """Point at and walk ROVER's own cursor to an action that is about to land.

    Returns the point entry when something was located (useful for tests and
    for the demo), else None. Never raises. Sleeps only when a renderer is
    watching the cursor walk (or an explicit lead is configured).
    """
    if not enabled():
        return None
    try:
        target = target_for(str(action), args or {})
        if target is None or not target.get("rect"):
            return None
        from presence_app.bridge import get_presence_bridge
        from presence_app.geometry import PresencePayloadError

        bridge = get_presence_bridge()
        _ensure_visible()
        try:
            from core import presence_notify

            presence_notify.reveal_interaction(
                "pointing at " + str(target.get("label") or target.get("action") or "the screen"),
                ttl_s=POINT_TTL_MS / 1000.0,
            )
        except Exception:  # noqa: BLE001 - a reveal is best-effort
            pass
        try:
            snapshot = bridge.point(target["rect"], label=target["label"], ttl_ms=POINT_TTL_MS, space="physical", source=source)
        except PresencePayloadError as exc:
            logger.debug(f"[presence] dropped point for {action}: {exc}")
            return None
        bridge.set_state("acting", ttl_ms=POINT_TTL_MS, rationale=target["action"], reveal=True)
        waited = _move_cursor_to(bridge, snapshot, target)
        lead = lead_ms()
        if lead > waited:
            time.sleep((lead - waited) / 1000.0)
        _remember_pointer(str(action), args or {})
        return snapshot.get("point")
    except Exception as exc:  # noqa: BLE001 - telemetry may never break an action
        logger.debug(f"[presence] announce failed for {action}: {exc}")
        return None


def announce_result(action: str, result: dict[str, Any] | None = None, source: str = "computer") -> None:
    """Tell the character how the action ended and send its cursor home after a beat."""
    if not enabled():
        return
    try:
        from presence_app.bridge import get_presence_bridge

        bridge = get_presence_bridge()
        _restore_pointer()
        if isinstance(result, dict) and result.get("ok") is False:
            bridge.set_state("error", ttl_ms=1_600, rationale=str(result.get("detail") or result.get("error") or action)[:80])
        elif bridge.snapshot().get("state") == "acting":
            bridge.set_state("thinking", ttl_ms=1_200, rationale="action complete")
        _schedule_home(bridge)
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[presence] result announce failed: {exc}")


def is_typing(idle_ms: int | None) -> bool:
    """True while the person's keyboard has been used within the hold window."""
    return idle_ms is not None and idle_ms < TYPING_HOLD_MS


__all__ = [
    "CLICK_ACTIONS",
    "CLICK_RECT_H",
    "CLICK_RECT_W",
    "CURSOR_DWELL_MS",
    "CURSOR_MIN_TRAVEL_MS",
    "CURSOR_RETURN_MS",
    "CURSOR_TRAVEL_MS",
    "POINTER_ACTIONS",
    "POINT_TTL_MS",
    "TEXT_ACTIONS",
    "TYPING_HOLD_MS",
    "announce",
    "announce_result",
    "autostart_enabled",
    "enabled",
    "focused_window_rect",
    "is_typing",
    "lead_ms",
    "restore_pointer_enabled",
    "target_for",
]
