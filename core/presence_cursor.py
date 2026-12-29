"""The avatar *is* the pointer: it leaves the dock, becomes the cursor, does the
thing, and comes back.

This is the Win32 half of :mod:`presence_app.cursor` (which owns the policy: what
is refused and what the person is told). Here live only the things that need a
desktop: reading what is under the point, sending real input, and noticing that
the person wants it back.

The four guarantees, and where each one is enforced:

* **The pointer comes back exactly where it was.** ``_Takeover`` records the
  position before it moves anything and puts it back on every exit path,
  including the aborted ones. ``finally``, ``atexit`` and the hold watchdog are
  three independent backstops for the same promise.
* **A button is never left down.** Every ``down()`` sets ``_held``; every exit
  path calls ``release()``; the watchdog thread releases after
  ``MAX_HOLD_MS`` even if the action thread is wedged.
* **Esc, or the person's own hand, stops it mid-action.** A watcher polls the
  physical pointer and the Esc key every ``TICK_MS``; a mismatch between where
  we put the pointer and where it is means a human moved it, and that wins.
* **It refuses before it touches.** Observation happens while the pointer is
  still where the person left it, so a refusal costs them nothing.

Nothing here raises to a caller: the controller calls this on an agent thread,
and a cosmetic feature may never fail a real action.
"""

from __future__ import annotations

import atexit
import ctypes
import os
import sys
import threading
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from core import hold_guard
from core.computer.input_guard import real_input_enabled
from core.log import get_logger
from presence_app import cursor as policy

logger = get_logger(__name__)


def _full_access() -> bool:
    """Whether full-access (OS agent) mode is on for this process."""
    try:
        from core.config import config as _config

        return bool(getattr(_config, "full_access", False))
    except Exception:  # noqa: BLE001 - a config we cannot read never widens access
        return False


#: How often the watcher looks for Esc / a hand on the mouse.
TICK_MS = 8
#: Two consecutive disagreements before a hand on the mouse counts, so the
#: in-flight millisecond of a SendInput is not read as a person.
DRIFT_CONFIRMATIONS = 2
#: Our commanded position and the real one may differ by this much without it
#: counting as the person moving the mouse (SendInput is asynchronous).
DRIFT_TOLERANCE_PX = 6
#: How long we keep a button down before the watchdog takes it back, whatever
#: the action thread is doing.
MAX_HOLD_MS = 4_000
#: A drag is a movement the person can see; give it time to read.
DRAG_MS = 360
#: Slack on the visual leg so the renderer finishes its animation in peace.
CURSOR_TTL_SLACK_MS = 260

VK_ESCAPE = 0x1B
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79


# --------------------------------------------------------------------- win32
if sys.platform == "win32":  # pragma: no cover - exercised on the host, not in CI
    import ctypes.wintypes as wt

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wt.LONG),
            ("dy", wt.LONG),
            ("mouseData", wt.DWORD),
            ("dwFlags", wt.DWORD),
            ("time", wt.DWORD),
            ("dwExtraInfo", ctypes.POINTER(wt.ULONG)),
        ]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT)]

    class _INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", wt.DWORD), ("u", _INPUTUNION)]

    _user32 = ctypes.windll.user32
    _kernel32 = ctypes.windll.kernel32
else:  # pragma: no cover
    _user32 = None
    _kernel32 = None


def _supported() -> bool:
    return sys.platform == "win32"


# ------------------------------------------------------------------- backend
class _Backend:
    """The only object that touches the real pointer.

    A thin seam so the tests can drive the whole takeover (interrupt ordering,
    release-on-abort, restored position) without a desktop.
    """

    def position(self) -> tuple[int, int]:
        raise NotImplementedError

    def move(self, x: float, y: float) -> None:
        raise NotImplementedError

    def down(self, button: str = "left") -> None:
        raise NotImplementedError

    def up(self, button: str = "left") -> None:
        raise NotImplementedError

    def escape_pressed(self) -> bool:
        raise NotImplementedError


class Win32Backend(_Backend):
    """SendInput with absolute virtual-desktop coordinates.

    pyautogui is deliberately not used: it sleeps between events (a visible
    stutter), and it owns its own fail-safe tweening. The takeover needs to own
    every millisecond of the travel and to know exactly when the button is down.
    """

    def position(self) -> tuple[int, int]:
        point = wt.POINT()
        _user32.GetCursorPos(ctypes.byref(point))
        return (int(point.x), int(point.y))

    def _absolute(self, x: float, y: float) -> tuple[int, int]:
        vx = _user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
        vy = _user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
        vw = max(1, _user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
        vh = max(1, _user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
        nx = int(round((float(x) - vx) * 65535.0 / max(1, vw - 1)))
        ny = int(round((float(y) - vy) * 65535.0 / max(1, vh - 1)))
        return (max(0, min(65535, nx)), max(0, min(65535, ny)))

    def _send(self, flags: int, x: float | None = None, y: float | None = None) -> None:
        event = _INPUT()
        event.type = 0  # INPUT_MOUSE
        event.mi = _MOUSEINPUT()
        if x is not None and y is not None:
            nx, ny = self._absolute(x, y)
            event.mi.dx = nx
            event.mi.dy = ny
            flags |= MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
        event.mi.dwFlags = flags
        _user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(_INPUT))

    def move(self, x: float, y: float) -> None:
        self._send(MOUSEEVENTF_MOVE, x, y)

    def down(self, button: str = "left") -> None:
        self._send(MOUSEEVENTF_LEFTDOWN if button == "left" else MOUSEEVENTF_RIGHTDOWN)

    def up(self, button: str = "left") -> None:
        self._send(MOUSEEVENTF_LEFTUP if button == "left" else MOUSEEVENTF_RIGHTUP)

    def escape_pressed(self) -> bool:
        return bool(_user32.GetAsyncKeyState(VK_ESCAPE) & 0x8000)

    def foreground(self) -> int:
        return int(_user32.GetForegroundWindow() or 0)

    def window_text(self, hwnd: int) -> str:
        buf = ctypes.create_unicode_buffer(512)
        _user32.GetWindowTextW(hwnd, buf, 512)
        return buf.value

    def class_name(self, hwnd: int) -> str:
        buf = ctypes.create_unicode_buffer(256)
        _user32.GetClassNameW(hwnd, buf, 256)
        return buf.value

    def process_name(self, hwnd: int) -> str:
        pid = wt.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return ""
        handle = _kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            size = wt.DWORD(1024)
            buf = ctypes.create_unicode_buffer(1024)
            if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value)
            return ""
        finally:
            _kernel32.CloseHandle(handle)

    def window_at(self, x: float, y: float) -> int:
        """The top-level window under a screen point, whoever owns it and focus.

        The click is delivered to the window under the point, not to the
        foreground window, so the refusal rules must read the same window the
        button would hit.
        """
        hwnd = _user32.WindowFromPoint(wt.POINT(int(x), int(y)))
        root = _user32.GetAncestor(hwnd, 2) if hwnd else 0  # GA_ROOT
        return int(root or hwnd or 0)

    def process_elevated(self, hwnd: int) -> bool | None:
        """Whether the window's process runs with more authority than ours.

        UIPI drops injected input aimed at a higher-integrity window and gives
        the sender no error, so a click there "succeeds" and does nothing. That
        is why this is asked before the press, and why being unable to ask at
        all counts as yes: an access-denied token query is the same barrier that
        would swallow the input.
        """
        pid = wt.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return None
        handle = _kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return True if ctypes.get_last_error() == 5 else None  # ERROR_ACCESS_DENIED
        try:
            token = wt.HANDLE()
            if not ctypes.windll.advapi32.OpenProcessToken(handle, 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
                return None
            try:
                elevated = wt.DWORD(0)
                needed = wt.DWORD(0)
                if not ctypes.windll.advapi32.GetTokenInformation(
                    token,
                    20,
                    ctypes.byref(elevated),
                    ctypes.sizeof(elevated),
                    ctypes.byref(needed),  # TokenElevation
                ):
                    return None
                return bool(elevated.value)
            finally:
                _kernel32.CloseHandle(token)
        finally:
            _kernel32.CloseHandle(handle)

    def input_desktop_name(self) -> str:
        """Name of the desktop that currently receives input ("Default" normally)."""
        hdesk = _user32.OpenInputDesktop(0, False, 0x0001)  # DESKTOP_READOBJECTS
        if not hdesk:
            return ""
        try:
            needed = wt.DWORD(0)
            _user32.GetUserObjectInformationW(hdesk, 2, None, 0, ctypes.byref(needed))  # UOI_NAME
            if not needed.value:
                return ""
            buf = ctypes.create_unicode_buffer(needed.value // ctypes.sizeof(ctypes.c_wchar) + 1)
            if _user32.GetUserObjectInformationW(hdesk, 2, buf, needed.value, ctypes.byref(needed)):
                return buf.value
            return ""
        finally:
            _user32.CloseDesktop(hdesk)


def backend() -> _Backend | None:
    """The real backend, or None where there is no desktop to drive."""
    return Win32Backend() if _supported() else None


# ----------------------------------------------------------------- observation
def _uia_probe(x: float | None, y: float | None) -> dict[str, Any]:
    """What the accessibility tree says about the point (and the focused element).

    Optional: pywinauto is a documented optional dependency, so a machine
    without it reports ``uia_available: False`` and the policy fails closed on
    anything that needed the answer.
    """
    result: dict[str, Any] = {"uia_available": False}
    if not _supported():
        return result
    try:
        from pywinauto.uia_defines import IUIA  # type: ignore
    except Exception as exc:  # noqa: BLE001 - an optional dependency, by design
        logger.debug(f"[cursor] UIA unavailable: {exc}")
        return result
    try:
        iuia = IUIA()
        element = None
        if x is not None and y is not None:
            point = wt.POINT(int(x), int(y))
            element = iuia.iuia.ElementFromPoint(point)
        if element is None:
            element = iuia.iuia.GetFocusedElement()
        if element is None:
            return result
        result["uia_available"] = True
        try:
            result["focused_is_password"] = bool(element.CurrentIsPassword)
        except Exception:  # noqa: BLE001
            result["focused_is_password"] = None
        try:
            result["focused_name"] = str(element.CurrentName or "")
        except Exception:  # noqa: BLE001
            result["focused_name"] = ""
        try:
            value = element.GetCurrentPropertyValue(0x3003)  # UIA_ValueValuePropertyId
            result["focused_value"] = "" if value is None else str(value)[:400]
        except Exception:  # noqa: BLE001
            result["focused_value"] = ""
        result["_element"] = element
    except Exception as exc:  # noqa: BLE001 - a probe may never break the action
        logger.debug(f"[cursor] UIA probe failed: {exc}")
    return result


UIA_TEXT_PATTERN_ID = 10014


def _uia_text_pattern(element: Any) -> Any:
    """The UIA TextPattern of an element, through the type library."""
    from comtypes.gen.UIAutomationClient import IUIAutomationTextPattern  # type: ignore

    pattern = element.GetCurrentPattern(UIA_TEXT_PATTERN_ID)
    if not pattern:
        return None
    return pattern.QueryInterface(IUIAutomationTextPattern)


def _terminal_text(element: Any, *, pattern_of: Any = None) -> str | None:
    """The readable text of a console window, or None when it cannot be read.

    Windows Terminal and conhost both expose the screen text through the UIA
    TextPattern; that is the only source that carries the command line, and
    pywinauto's wrapper layer does not reach it from a raw element. Anything
    unexpected returns None, which the policy treats as "do not touch this
    terminal". An empty screen is *not* unreadable: it returns ``""``, so a
    terminal that was read and has nothing in it is allowed.
    """
    if element is None:
        return None
    try:
        pattern = (pattern_of or _uia_text_pattern)(element)
        if pattern is None:
            return None
        text = pattern.DocumentRange.GetText(-1)
        return "" if text is None else str(text)
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[cursor] terminal text unavailable: {exc}")
        return None


def observe(backend_: _Backend | None = None, x: float | None = None, y: float | None = None) -> policy.Observation:
    """Read the machine's current foreground truth. Never raises."""
    backend_ = backend_ or backend()
    if backend_ is None or not isinstance(backend_, Win32Backend):
        return policy.Observation(secure_desktop=False, window_title="", uia_available=False)
    try:
        hwnd = backend_.foreground()
        desktop = backend_.input_desktop_name()
        secure = hwnd == 0 or (desktop not in ("", "Default"))
        title = backend_.window_text(hwnd) if hwnd else ""
        klass = backend_.class_name(hwnd) if hwnd else ""
        process = backend_.process_name(hwnd) if hwnd else ""
        # The button goes to the window under the point, not to the foreground
        # one, so a takeover must read that window too: otherwise a click can
        # land in an unfocused terminal or credential prompt that the rules
        # never saw.
        point_hwnd = 0
        if x is not None and y is not None:
            window_at = getattr(backend_, "window_at", None)
            if window_at is not None:
                try:
                    point_hwnd = window_at(x, y)
                except Exception:  # noqa: BLE001
                    point_hwnd = 0
        point_title = backend_.window_text(point_hwnd) if point_hwnd else ""
        point_class = backend_.class_name(point_hwnd) if point_hwnd else ""
        point_process = backend_.process_name(point_hwnd) if point_hwnd else ""
        point_elevated = None
        if point_hwnd:
            probe_elevated = getattr(backend_, "process_elevated", None)
            if probe_elevated is not None:
                try:
                    point_elevated = probe_elevated(point_hwnd)
                except Exception:  # noqa: BLE001
                    point_elevated = None
        probe = _uia_probe(x, y)
        terminal = policy.is_terminal(process, klass) or policy.is_terminal(point_process, point_class)
        text = _terminal_text(probe.get("_element")) if terminal else None
        return policy.Observation(
            window_title=title,
            process=process,
            class_name=klass,
            secure_desktop=bool(secure),
            uia_available=bool(probe.get("uia_available")),
            focused_is_password=probe.get("focused_is_password"),
            focused_name=str(probe.get("focused_name") or ""),
            focused_value=str(probe.get("focused_value") or ""),
            terminal=terminal,
            terminal_text=text,
            point_title=point_title,
            point_process=point_process,
            point_class=point_class,
            point_elevated=point_elevated,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[cursor] observation failed: {exc}")
        return policy.Observation(secure_desktop=True, uia_available=False)


# ------------------------------------------------------------------ interrupt
class Interrupt:
    """Watches for the person taking the pointer back, between every step.

    Esc is read with ``GetAsyncKeyState`` rather than a global keyboard hook: the
    watcher then owns nothing that could outlive the action, and a tap is caught
    by an 8 ms poll. A human hand on the mouse shows up as the real pointer being
    somewhere we did not put it.
    """

    def __init__(
        self,
        backend_: _Backend,
        *,
        tick_ms: int | None = None,
        tolerance: int = DRIFT_TOLERANCE_PX,
        window_ms: int = 60,
    ):
        self._backend = backend_
        self._tick = max(2, int(TICK_MS if tick_ms is None else tick_ms)) / 1000.0
        self._drift_votes = 0
        self._tolerance = tolerance
        self._window = max(0, int(window_ms)) / 1000.0
        self._expected: tuple[float, float] | None = None
        self._expected_at = 0.0
        self._recent: deque[tuple[float, tuple[float, float]]] = deque(maxlen=16)
        self._steps = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.reason: str | None = None
        self.escalate_on_esc = True

    @property
    def tolerance(self) -> int:
        """How far the pointer may sit from where we put it and still be ours."""
        return self._tolerance

    def start(self) -> None:
        self._stop.clear()
        self.reason = None
        self._thread = threading.Thread(target=self._run, name="rover-pointer-interrupt", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=0.5)
            self._thread = None

    @property
    def steps(self) -> int:
        """How many pointer positions this takeover has set (for the report)."""
        return self._steps

    def expect(self, x: float, y: float) -> None:
        """Tell the watcher where we just put the pointer."""
        self._expected = (float(x), float(y))
        self._expected_at = time.perf_counter()
        self._recent.append((self._expected_at, self._expected))
        self._steps += 1

    def _ours(self, actual: tuple[int, int]) -> bool:
        """Whether the pointer is somewhere we commanded it, recently.

        A stalled action thread can run several of its 8 ms steps in a burst, so
        the newest commanded point can be two or three steps behind the real
        pointer. Anything we sent in the last few ticks counts as ours; a hand
        that moved the pointer elsewhere does not.
        """
        now = time.perf_counter()
        for when, (x, y) in reversed(self._recent):
            if now - when > self._window:
                continue
            if abs(actual[0] - x) <= self._tolerance and abs(actual[1] - y) <= self._tolerance:
                return True
        return False

    def clear_expected(self) -> None:
        self._expected = None
        self._recent.clear()

    def tripped(self) -> str | None:
        return self.reason

    def _run(self) -> None:
        while not self._stop.is_set():
            if self.escalate_on_esc and self._backend.escape_pressed():
                self.reason = "you pressed Esc"
                return
            expected = self._expected
            if expected is not None and (time.perf_counter() - self._expected_at) > self._tick * 0.75:
                try:
                    actual = self._backend.position()
                except Exception:  # noqa: BLE001
                    actual = expected
                drifted = not self._ours(actual)
                # One vote is the millisecond SendInput takes to land; two in a
                # row is a hand on the mouse.
                self._drift_votes = self._drift_votes + 1 if drifted else 0
                if self._drift_votes >= DRIFT_CONFIRMATIONS:
                    self.reason = "you moved the mouse"
                    return
            else:
                self._drift_votes = 0
            time.sleep(self._tick)


# ---------------------------------------------------------------- hold safety
class _Hold:
    """The one place that knows a button might be down right now.

    ``release()`` is called from ``finally``, from ``atexit`` and from the
    watchdog. Sending a mouse-up when nothing is held is harmless; sending it
    late is the data-loss bug this class exists to prevent.

    A guard makes the promise survive the process: ``press()`` records the press
    with it *before* the button goes down, and ``release()`` clears it after the
    up has landed, so a process that dies in between leaves the guard knowing a
    button may be down. When the guard is gone, the press is refused —
    ``GuardError`` — rather than sent without a parachute.
    """

    def __init__(self, backend_: _Backend):
        self._backend = backend_
        self._lock = threading.Lock()
        self._button: str | None = None
        self._since = 0.0
        self._watchdog: threading.Thread | None = None
        self._stop = threading.Event()
        self._guard: Any = None

    def attach(self, guard: Any) -> None:
        self._guard = guard

    @property
    def held(self) -> bool:
        with self._lock:
            return self._button is not None

    def press(self, button: str = "left") -> None:
        guard = self._guard
        if guard is not None:
            guard.press(button)
        with self._lock:
            self._button = button
            self._since = time.perf_counter()
        self._backend.down(button)
        if self._watchdog is None:
            self._stop.clear()
            self._watchdog = threading.Thread(target=self._watch, name="rover-pointer-hold", daemon=True)
            self._watchdog.start()

    def release(self) -> bool:
        with self._lock:
            button, self._button = self._button, None
        if button is None:
            return False
        try:
            self._backend.up(button)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[cursor] mouse-up failed: {exc}")
            try:
                self._backend.up(button)
            except Exception:  # noqa: BLE001
                pass
        guard = self._guard
        if guard is not None:
            guard.released()
        self._stop.set()
        self._watchdog = None
        return True

    def _watch(self) -> None:
        while not self._stop.is_set():
            time.sleep(0.05)
            with self._lock:
                button, since = self._button, self._since
            if button is not None and (time.perf_counter() - since) * 1000.0 > MAX_HOLD_MS:
                logger.warning("[cursor] hold watchdog released a stuck button")
                self.release()
                return


_active_hold: _Hold | None = None


def _hold_for(backend_: _Backend) -> _Hold:
    global _active_hold
    if _active_hold is None or _active_hold._backend is not backend_:
        _active_hold = _Hold(backend_)
        atexit.register(_release_active_hold)
    return _active_hold


def _release_active_hold() -> None:
    global _active_hold
    if _active_hold is not None:
        try:
            _active_hold.release()
        except Exception:  # noqa: BLE001
            pass


# ------------------------------------------------------------- one at a time
class _PointerLock:
    """One takeover at a time across every process on the machine.

    Two takeovers used to cross: each had its own hold and its own watcher, the
    loser aborted with a reason that was not true ("you moved the mouse"), and a
    winner could put the pointer back to a start it read while the other one was
    already moving it. A named mutex is the smallest thing that arbitrates them,
    and the loser refuses in its own words instead of lying about a hand.

    ``Global\\`` covers every session on the machine; a person's two installs
    share one anyway, and if a restricted token cannot create a Global object
    the session-local ``Local\\`` name still arbitrates them.
    """

    NAMES = ("Global\\rover-pointer-takeover", "Local\\rover-pointer-takeover")

    def __init__(self) -> None:
        self._handle = 0
        self.scope = ""

    def acquire(self) -> bool:
        if _kernel32 is None:
            return True
        for name in self.NAMES:
            handle = _kernel32.CreateMutexW(None, False, name)
            if not handle:
                continue
            result = _kernel32.WaitForSingleObject(ctypes.c_void_p(handle), 0)
            # WAIT_ABANDONED means the process that held it died holding it; the
            # mutex is ours and no other takeover is running.
            if result in (0x00000000, 0x00000080):
                self._handle = int(handle)
                self.scope = name.split("\\", 1)[0]
                return True
            _kernel32.CloseHandle(ctypes.c_void_p(handle))
            return False
        return True

    def release(self) -> None:
        if not self._handle:
            return
        try:
            _kernel32.ReleaseMutex(ctypes.c_void_p(self._handle))
        finally:
            _kernel32.CloseHandle(ctypes.c_void_p(self._handle))
            self._handle = 0


def _takeover_lock() -> _PointerLock:
    return _PointerLock()


def _arm_guard() -> Any:
    """Spawn the parachute. ``None`` means there is none, so nothing may press."""
    try:
        return hold_guard.arm()
    except Exception as exc:  # noqa: BLE001 - a missing parachute is a refusal, not a crash
        logger.warning(f"[cursor] could not arm the hold guard: {exc}")
        return None


# ------------------------------------------------------------------- takeover
@dataclass
class _Leg:
    start: tuple[float, float]
    end: tuple[float, float]
    duration_ms: int


class _AbortedError(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class _ParachuteGoneError(_AbortedError):
    """The guard died, so no button may be pressed for the rest of this action."""


def _bridge(dependency: Any = None):
    if dependency is not None:
        return dependency
    try:
        from presence_app.bridge import get_presence_bridge

        return get_presence_bridge()
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[cursor] no bridge: {exc}")
        return None


def _displays(bridge: Any) -> list[dict[str, Any]]:
    try:
        return list((bridge.snapshot() or {}).get("displays") or [])
    except Exception:  # noqa: BLE001
        return []


def _primary(displays: list[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    for entry in displays:
        if entry.get("index") == 0:
            return entry
    return displays[0] if displays else None


def _near(point: tuple[float, float], candidates: Any, tolerance: float) -> bool:
    for candidate in candidates:
        if candidate is None:
            continue
        if abs(point[0] - candidate[0]) <= tolerance and abs(point[1] - candidate[1]) <= tolerance:
            return True
    return False


def _walk(leg: _Leg, backend_: _Backend, interrupt: Interrupt, *, step_ms: int | None = None) -> int:
    """Move the real pointer along ``leg``; raise :class:`_AbortedError` on an interrupt.

    Before each step the pointer is read. The feature's pointer is always on the
    leg's curve, so a pointer that is off the curve by more than the drift
    tolerance was moved by the person — even when the watcher's 8 ms sample
    missed it and our own next step would overwrite it. Comparing against the
    whole curve (rather than the previous step) keeps a busy machine that lets
    SendInput lag two steps behind from being read as a hand.
    """
    step_ms = int(TICK_MS if step_ms is None else step_ms)
    path = policy.travel(leg.start, leg.end, leg.duration_ms)
    steps = max(1, int(leg.duration_ms / max(1, step_ms)))
    tolerance = getattr(interrupt, "tolerance", DRIFT_TOLERANCE_PX)
    curve = [path.at(index * step_ms) for index in range(steps + 1)]
    begin = time.perf_counter()
    for index in range(steps + 1):
        deadline = begin + (index * step_ms) / 1000.0
        point = curve[index]
        try:
            actual = backend_.position()
        except Exception:  # noqa: BLE001
            actual = None
        if actual is not None and not _near((float(actual[0]), float(actual[1])), curve, tolerance):
            raise _AbortedError("you moved the mouse")
        backend_.move(point[0], point[1])
        interrupt.expect(point[0], point[1])
        reason = interrupt.tripped()
        if reason:
            raise _AbortedError(reason)
        remaining = deadline + step_ms / 1000.0 - time.perf_counter()
        if remaining > 0:
            time.sleep(min(remaining, step_ms / 1000.0))
    reason = interrupt.tripped()
    if reason:
        raise _AbortedError(reason)
    return steps


def _settle_at(backend_: _Backend, target: tuple[float, float], *, deadline_ms: int = 80) -> bool:
    """Make sure the pointer is really on the target before a button is pressed.

    SendInput is queued: the last step of a travel can still be in flight when
    the press is sent, which would land the click a few pixels short of the
    character. Re-sending the position until the OS agrees costs well under a
    frame and makes "it clicks where it points" true.
    """
    end = time.perf_counter() + deadline_ms / 1000.0
    while True:
        try:
            actual = backend_.position()
        except Exception:  # noqa: BLE001
            return False
        if abs(actual[0] - target[0]) <= 2 and abs(actual[1] - target[1]) <= 2:
            return True
        if time.perf_counter() >= end:
            return False
        backend_.move(target[0], target[1])
        time.sleep(0.004)


def _point_ok(x: float, y: float, displays: list[Mapping[str, Any]]) -> bool:
    if not displays:
        return True
    return policy.on_any_display(x, y, displays)


def _cursor_visual(bridge: Any, leg: _Leg, *, radius: float, label: str, phase: str) -> None:
    if bridge is None:
        return
    try:
        bridge.cursor(
            {
                "mode": phase,
                "from": [round(leg.start[0], 1), round(leg.start[1], 1)],
                "to": [round(leg.end[0], 1), round(leg.end[1], 1)],
                "duration_ms": leg.duration_ms,
                "radius": round(radius, 1),
                "label": label,
                "ttl_ms": leg.duration_ms + CURSOR_TTL_SLACK_MS,
            }
        )
    except Exception as exc:  # noqa: BLE001 - the visual may never break the action
        logger.debug(f"[cursor] cursor visual failed: {exc}")


def _settle(interrupt: Interrupt | None) -> None:
    if interrupt is not None:
        interrupt.stop()


def takeover(
    action: str,
    to: tuple[float, float],
    *,
    drag_to: tuple[float, float] | None = None,
    label: str = "",
    bridge_dep: Any = None,
    backend_dep: _Backend | None = None,
    dry_run: bool | None = None,
    interrupt_dep: Interrupt | None = None,
    observation_dep: policy.Observation | None = None,
    drag_observation_dep: policy.Observation | None = None,
) -> policy.TakeoverResult:
    """Run one takeover end to end and report it.

    ``action`` is one of ``click``, ``double_click``, ``right_click`` or
    ``drag`` (which needs ``drag_to``). Everything is refused, aborted or
    reported — there is no path that raises.
    """
    started = time.perf_counter()
    backend_ = backend_dep or backend()
    bridge = _bridge(bridge_dep)

    if backend_ is None:
        return policy.TakeoverResult(
            report=policy.ActionReport(
                outcome=policy.OUTCOME_FAILED,
                sentence="I can't move the pointer on this machine.",
                detail="no desktop backend",
            )
        )

    real = real_input_enabled() if dry_run is None else not dry_run
    if not real:
        return policy.TakeoverResult(
            report=policy.ActionReport(
                outcome=policy.OUTCOME_FAILED,
                sentence="This process is not allowed to use your pointer, so I didn't try.",
                detail="real input is disabled for this process",
            )
        )

    displays = _displays(bridge)
    if not _point_ok(to[0], to[1], displays):
        refusal = policy.Refusal(
            policy.REASON_OUT_OF_BOUNDS, policy.REFUSAL_SENTENCES[policy.REASON_OUT_OF_BOUNDS], f"{to[0]:.0f},{to[1]:.0f}"
        )
        return _refused(refusal, bridge)

    observation = observation_dep or observe(backend_, to[0], to[1])
    refusal = None if _full_access() else policy.refusal_for(observation, action=action)
    if refusal is not None:
        return _refused(refusal, bridge)

    if drag_to is not None:
        # A drag is judged at both ends: the rules are given a start point, but
        # the drop decides where the button comes up, so the end point is the
        # one that can land on something the rules forbid.
        if not _point_ok(drag_to[0], drag_to[1], displays):
            refusal = policy.Refusal(
                policy.REASON_OUT_OF_BOUNDS,
                policy.REFUSAL_SENTENCES[policy.REASON_OUT_OF_BOUNDS],
                f"drop {drag_to[0]:.0f},{drag_to[1]:.0f}",
            )
            return _refused(refusal, bridge)
        end_observation = drag_observation_dep
        if end_observation is None:
            # An injected start observation means a caller (a test) owns the
            # machine's truth for this run, so the same one answers for the end;
            # a real run always reads the drop point.
            end_observation = observe(backend_, drag_to[0], drag_to[1]) if observation_dep is None else observation_dep
        end_refusal = None if _full_access() else policy.refusal_for(end_observation, action=action)
        if end_refusal is not None:
            return _refused(end_refusal, bridge)

    lock = _takeover_lock()
    if not lock.acquire():
        refusal = policy.Refusal(policy.REASON_POINTER_BUSY, policy.REFUSAL_SENTENCES[policy.REASON_POINTER_BUSY])
        return _refused(refusal, bridge)

    guard = None
    try:
        guard = _arm_guard()
        if guard is None:
            refusal = policy.Refusal(
                policy.REASON_NO_PARACHUTE, policy.REFUSAL_SENTENCES[policy.REASON_NO_PARACHUTE], "guard did not arm"
            )
            return _refused(refusal, bridge)
        from core import presence_notify

        presence_notify.begin_interaction("taking the pointer")
        try:
            return _run_locked(
                action,
                to,
                drag_to=drag_to,
                label=label,
                bridge=bridge,
                backend_=backend_,
                observation=observation,
                interrupt_dep=interrupt_dep,
                guard=guard,
                started=started,
            )
        finally:
            presence_notify.end_interaction("cursor")
    finally:
        if guard is not None:
            guard.disarm()
        lock.release()


def _run_locked(
    action: str,
    to: tuple[float, float],
    *,
    drag_to: tuple[float, float] | None,
    label: str,
    bridge: Any,
    backend_: _Backend,
    observation: policy.Observation,
    interrupt_dep: Interrupt | None,
    guard: Any,
    started: float,
) -> policy.TakeoverResult:
    """The action itself, with the lock held and the parachute armed."""
    displays = _displays(bridge)
    primary = _primary(displays)
    home = policy.home_point(primary)
    radius = policy.cursor_radius(primary)
    start = backend_.position()
    hold = _hold_for(backend_)
    hold.attach(guard)
    watcher = interrupt_dep or Interrupt(backend_)
    watcher.start()
    interrupted: str | None = None
    parachute_gone = False
    changes: list[str] = []
    try:
        _cursor_visual(bridge, _Leg(start=home, end=to, duration_ms=policy.TRAVEL_MS), radius=radius, label=label, phase="take")
        if bridge is not None:
            try:
                bridge.set_state("acting", rationale=action)
            except Exception:  # noqa: BLE001
                pass
        _walk(_Leg(start=start, end=to, duration_ms=policy.TRAVEL_MS), backend_, watcher)

        if not _settle_at(backend_, to):
            # The pointer never agreed with the target (another app owns the
            # foreground, or the point moved under us). Pressing here would
            # click something we never chose.
            raise _AbortedError("I couldn't reach that spot")
        try:
            hold.press("right" if action == "right_click" else "left")
        except hold_guard.GuardError as exc:
            raise _ParachuteGoneError("the guard died") from exc
        # Apps start a drag on movement after the press, not on the press; a
        # 25 ms settle plus a 2 px nudge is what makes a text selection a
        # selection rather than a click.
        time.sleep(0.025)
        backend_.move(to[0] + 2, to[1])
        watcher.expect(to[0] + 2, to[1])
        if not hold.held:
            # The hold watchdog took the button back while we were settling, so
            # the machine was blocked; continuing would report an action that
            # did not happen.
            raise _AbortedError("the machine was busy, so I let go")
        if action == "double_click":
            hold.release()
            time.sleep(0.04)
            try:
                hold.press("left")
            except hold_guard.GuardError as exc:
                raise _ParachuteGoneError("the guard died") from exc
            hold.release()
        elif drag_to is not None:
            _walk(_Leg(start=to, end=drag_to, duration_ms=DRAG_MS), backend_, watcher)
            if not hold.held:
                raise _AbortedError("the machine was busy, so I let go")
            hold.release()
            change = _selection_change(observation, backend_, drag_to)
            if change:
                changes.append(change)
        elif action == "click":
            time.sleep(0.06)  # a real click is not instantaneous
        hold.release()
        if action != "drag":
            change = _click_change(observation)
            if change:
                changes.append(change)
    except _ParachuteGoneError:
        parachute_gone = True
    except _AbortedError as abort:
        interrupted = abort.reason
    except Exception as exc:  # noqa: BLE001 - report, never raise
        logger.debug(f"[cursor] takeover failed: {exc}")
        hold.release()
        _settle(watcher)
        _return_home(backend_, bridge, start, home, radius, from_point=to)
        return policy.TakeoverResult(
            report=policy.ActionReport(
                outcome=policy.OUTCOME_FAILED,
                sentence=policy.returned_home_sentence("Something went wrong and I stopped."),
                detail=str(exc)[:200],
            ),
            pointer_returned=start,
            elapsed_ms=int((time.perf_counter() - started) * 1000),
        )
    finally:
        hold.release()
        hold.attach(None)
        _settle(watcher)

    if parachute_gone:
        _return_home(backend_, bridge, start, home, radius, from_point=to)
        return _refused(
            policy.Refusal(
                policy.REASON_NO_PARACHUTE,
                policy.REFUSAL_SENTENCES[policy.REASON_NO_PARACHUTE],
                "guard died before the press",
            ),
            bridge,
            elapsed_ms=int((time.perf_counter() - started) * 1000),
        )

    if interrupted:
        # The person's hand is on the pointer now: putting it back where they
        # left it would overwrite the move they just made, so the character
        # walks home and the pointer stays under their hand.
        _return_home(
            backend_,
            bridge,
            start,
            home,
            radius,
            from_point=to,
            restore=interrupted != "you moved the mouse",
        )
        report = policy.ActionReport(
            outcome=policy.OUTCOME_INTERRUPTED,
            sentence=policy.returned_home_sentence(policy.interrupted_sentence(interrupted)),
            changes=tuple(changes),
        )
        return policy.TakeoverResult(
            report=report,
            pointer_returned=start if interrupted != "you moved the mouse" else None,
            steps=watcher.steps,
            elapsed_ms=int((time.perf_counter() - started) * 1000),
            extra={"interrupted_by": interrupted},
        )

    _return_home(backend_, bridge, start, home, radius, from_point=to)
    base = policy.drag_sentence(observation, changes) if action == "drag" else policy.click_sentence(observation, action)
    if not changes:
        changes = [_no_visible_change(observation, action)]
    report = policy.ActionReport(
        outcome=policy.OUTCOME_DONE,
        sentence=policy.returned_home_sentence(base),
        changes=tuple(changes),
    )
    return policy.TakeoverResult(
        report=report,
        pointer_returned=start,
        steps=watcher.steps,
        elapsed_ms=int((time.perf_counter() - started) * 1000),
    )


def _return_home(
    backend_: _Backend,
    bridge: Any,
    start: tuple[int, int],
    home: tuple[float, float],
    radius: float,
    *,
    from_point: tuple[float, float],
    restore: bool = True,
) -> None:
    """Put the pointer back where the person left it, and walk the character home.

    ``restore=False`` walks the character home and leaves the pointer alone:
    used when the person took it back mid-action, because their newest move is
    newer than the position recorded at the start.
    """
    try:
        _cursor_visual(
            bridge,
            _Leg(start=from_point, end=home, duration_ms=policy.RETURN_MS),
            radius=radius,
            label="",
            phase="home",
        )
        if restore:
            backend_.move(float(start[0]), float(start[1]))
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[cursor] return failed: {exc}")


def _selection_change(before: policy.Observation, backend_: _Backend, drag_to: tuple[float, float]) -> str:
    """What a drag selected, when the app will say; nothing when it will not."""
    after = observe(backend_, drag_to[0], drag_to[1])
    if after.focused_value and after.focused_value != before.focused_value:
        delta = len(after.focused_value) - len(before.focused_value)
        if delta > 0:
            return f"{after.focused_value[:60]!r} is in that field now"
        return f"that field changed ({delta:+d} characters)"
    return ""


def _click_change(before: policy.Observation) -> str:
    after = observe()
    if after.window_title and after.window_title != before.window_title:
        return f'the window is now called "{after.window_title[:60]}"'
    if after.focused_value and after.focused_value != before.focused_value:
        return "the focused field changed"
    return ""


def _no_visible_change(obs: policy.Observation, action: str) -> str:
    """Say plainly that the result is invisible to us, rather than implying none."""
    name = obs.named_target() or "that app"
    if action == "drag":
        return f"the selection is inside {name}, which does not report what it selected"
    if not obs.uia_available:
        return f"nothing I can see, because {name} does not report its contents to me"
    return f"nothing I can see, because {name} reports no value there"


def _refused(refusal: policy.Refusal, bridge: Any, *, elapsed_ms: int = 0) -> policy.TakeoverResult:
    if bridge is not None:
        try:
            bridge.say(refusal.sentence, ttl_ms=5_200)
            bridge.set_state("idle", rationale="refused: " + refusal.reason)
            from core import presence_notify

            presence_notify.reveal_interaction("refused: " + str(refusal.reason), ttl_s=5.2)
        except Exception:  # noqa: BLE001
            pass
    return policy.TakeoverResult(
        report=policy.ActionReport(outcome=policy.OUTCOME_REFUSED, sentence=refusal.sentence, detail=refusal.detail),
        extra={"refusal": refusal.as_dict()},
        elapsed_ms=elapsed_ms,
    )


# ----------------------------------------------------------------------- api
def click(x: float, y: float, *, action: str = "click", label: str = "", bridge: Any = None) -> policy.TakeoverResult:
    return takeover(action, (float(x), float(y)), label=label, bridge_dep=bridge)


def drag(x: float, y: float, to_x: float, to_y: float, *, label: str = "", bridge: Any = None) -> policy.TakeoverResult:
    return takeover("drag", (float(x), float(y)), drag_to=(float(to_x), float(to_y)), label=label, bridge_dep=bridge)


def capability() -> dict[str, Any]:
    """Honest answer to "can this machine do it", for the CLI and the report."""
    backend_ = backend()
    return {
        "platform": sys.platform,
        "supported": backend_ is not None,
        "real_input": bool(real_input_enabled()),
        "uia": _uia_probe(None, None).get("uia_available", False),
        "guard": hold_guard.available(),
    }


__all__ = [
    "DRAG_MS",
    "DRIFT_CONFIRMATIONS",
    "DRIFT_TOLERANCE_PX",
    "MAX_HOLD_MS",
    "TICK_MS",
    "Interrupt",
    "Win32Backend",
    "backend",
    "capability",
    "click",
    "drag",
    "observe",
    "takeover",
]
