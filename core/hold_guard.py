"""The parachute: a process-independent release for a held mouse button.

**The defect this exists to prevent.** ``taskkill /F`` — or a crash, or a power
cut — while a button is held left ``VK_LBUTTON`` logically down system-wide.
Measured on this PC: the button was still down 8.9 s after the process died, a
real drag continued under the cursor, and only an explicit ``LEFTUP`` released
it. ``finally``, ``atexit`` and the in-process hold watchdog are all code in the
process that no longer exists, so nothing inside it can help.

**The guard.** A small process, spawned and armed *before* the first press,
whose whole life is one ``WaitForSingleObject`` on the parent's handle. When the
parent dies it sends a single mouse-up for the button the parent recorded as
down, and exits. It never presses anything, it never installs a hook, and it
never touches any input but that one button.

Why a launcher sits in between
    ``taskkill /T /F`` sweeps a process tree by process lineage, and it reaches
    a ``DETACHED_PROCESS | CREATE_BREAKAWAY_FROM_JOB`` child just the same
    (measured: a detached, breakaway child was terminated by the same tree
    kill). Lineage is fixed when a process is created, so the only way out is to
    have the guard born from a parent that has already exited: the launcher
    spawns the guard and dies at once, leaving the guard's inherited-pid field
    pointing at a pid that no longer exists and cannot be walked to. Measured:
    the guard survived ``taskkill /T /F`` of the whole original tree.

Why the release is narrowed, and where it cannot be
    A blind ``LEFTUP`` would lift a drag the person is holding themselves. The
    ruling is to release anyway — a button of ours stuck down corrupts every
    click that follows, while lifting a press of theirs costs one gesture they
    can repeat — and to narrow it as far as honesty allows. So the guard
    releases only when *both* hold: the parent recorded a press of its own that
    never came back up, and the button is logically down right now. It never
    sends an up it did not earn. What the guard **cannot** distinguish is *who*
    is holding a button that it was told the parent pressed: a person who
    presses the left button during that same window is indistinguishable from
    the parent's own press, and their drag ends when the parent dies.

Why it cannot be talked into pressing
    The guard recognises exactly three commands (``press <button>``, ``up``,
    ``exit``); none of them sends a button-down. A press is only ever recorded
    as state, and the only input the process can emit is one of the two
    mouse-up flags for the button that state names.

Nothing here imports the product: the guard must start in a process whose only
job is to outlive its parent, on a machine where the rest of the product may be
too broken to import.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import threading
import time

__all__ = ["ARM_TIMEOUT_MS", "GuardError", "HoldGuard", "arm", "available", "own_creation_time"]

#: How long the parent will wait for a guard to say it is armed. Below this the
#: probe is fast; above it, the takeover is refused rather than pressed.
ARM_TIMEOUT_MS = 4_000
#: How long a guard waits for a command before looking at its parent again.
_POLL_MS = 10
#: An armed guard that is told nothing at all for this long gives up. It is a
#: second parachute in case the pipe outlives the parent (a grandchild that
#: inherited the write end would keep it open) and nothing else reports the
#: death.
_IDLE_EXIT_MS = 60_000

VK_LBUTTON = 0x01
VK_RBUTTON = 0x02
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTUP = 0x0010

SYNCHRONIZE = 0x00100000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
ERROR_BROKEN_PIPE = 109
STD_INPUT_HANDLE = -10
STD_OUTPUT_HANDLE = -11


class GuardError(RuntimeError):
    """The guard is not there, so no button may be pressed."""


# ------------------------------------------------------------------ win32 glue
if sys.platform == "win32":  # pragma: no cover - the host, not CI
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _user32 = ctypes.WinDLL("user32", use_last_error=True)

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", ctypes.c_long),
            ("dy", ctypes.c_long),
            ("mouseData", ctypes.c_ulong),
            ("dwFlags", ctypes.c_ulong),
            ("time", ctypes.c_ulong),
            ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
        ]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT)]

    class _INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", ctypes.c_ulong), ("u", _INPUTUNION)]

    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong)]
else:  # pragma: no cover
    _kernel32 = None
    _user32 = None


def _handle_still_alive(handle: int) -> bool:
    return _kernel32.WaitForSingleObject(ctypes.c_void_p(handle), 0) == WAIT_TIMEOUT


def _creation_time_of(handle: int) -> int:
    created, exited, kernel, user = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
    if not _kernel32.GetProcessTimes(
        ctypes.c_void_p(handle),
        ctypes.byref(created),
        ctypes.byref(exited),
        ctypes.byref(kernel),
        ctypes.byref(user),
    ):
        return 0
    return (created.dwHighDateTime << 32) | created.dwLowDateTime


def own_creation_time() -> int:
    """This process's creation stamp, so the guard can prove it has the right
    process and not a recycled pid."""
    if _kernel32 is None:
        return 0
    try:
        return _creation_time_of(_kernel32.GetCurrentProcess())
    except Exception:  # noqa: BLE001
        return 0


def _open_process(pid: int) -> int:
    handle = _kernel32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    return int(handle or 0)


def _close(handle: int) -> None:
    try:
        _kernel32.CloseHandle(ctypes.c_void_p(handle))
    except Exception:  # noqa: BLE001
        pass


def _send_button_up(button: str) -> bool:
    """Send exactly one mouse-up. The only input this module can emit."""
    event = _INPUT()
    event.type = 0  # INPUT_MOUSE
    event.mi = _MOUSEINPUT()
    event.mi.dwFlags = MOUSEEVENTF_LEFTUP if button == "left" else MOUSEEVENTF_RIGHTUP
    sent = _user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(_INPUT))
    return bool(sent)


def _button_is_down(button: str) -> bool:
    vk = VK_LBUTTON if button == "left" else VK_RBUTTON
    return bool(_user32.GetAsyncKeyState(vk) & 0x8000)


# ------------------------------------------------------------------- guard side
class _GuardState:
    """The parent's recorded presses, as the guard understands them.

    A press is recorded *before* the parent's ``SendInput`` and cleared after
    its own mouse-up, so a kill in between leaves the guard knowing a button may
    be down. That ordering is the deliberate trade: dying between the record and
    the press costs one spurious mouse-up, which the logical-state check below
    then suppresses anyway.
    """

    def __init__(self) -> None:
        self.button: str | None = None
        self.exit_requested = False

    def feed(self, line: str) -> None:
        parts = (line or "").strip().split()
        if not parts:
            return
        verb = parts[0].lower()
        button = parts[1].lower() if len(parts) > 1 else ""
        if verb == "press" and button in ("left", "right"):
            self.button = button
        elif verb == "up":
            self.button = None
        elif verb == "exit":
            self.exit_requested = True


class _Pipe:
    """Non-blocking reads off the guard's stdin, and a broken-pipe answer."""

    def __init__(self) -> None:
        self._buffer = ""
        self._handle = int(_kernel32.GetStdHandle(STD_INPUT_HANDLE) or 0)
        self.broken = False

    def drain(self) -> list[str]:
        """Every complete line written since the last drain; never blocks."""
        available = ctypes.c_ulong(0)
        chunk = ctypes.create_string_buffer(4096)
        while True:
            read = ctypes.c_ulong(0)
            if not _kernel32.PeekNamedPipe(ctypes.c_void_p(self._handle), None, 0, None, ctypes.byref(available), None):
                if ctypes.get_last_error() == ERROR_BROKEN_PIPE:
                    self.broken = True
                return self._lines()
            if not available.value:
                return self._lines()
            if not _kernel32.ReadFile(ctypes.c_void_p(self._handle), chunk, min(available.value, 4096), ctypes.byref(read), None):
                if ctypes.get_last_error() == ERROR_BROKEN_PIPE:
                    self.broken = True
                return self._lines()
            if not read.value:
                return self._lines()
            self._buffer += chunk.raw[: read.value].decode("utf-8", "replace")

    def _lines(self) -> list[str]:
        lines: list[str] = []
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            lines.append(line)
        return lines


def _announce(text: str) -> None:
    try:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
    except Exception:  # noqa: BLE001 - nobody is listening; the caller's check is the pipe
        pass


def _guard_main(parent_pid: int, started_at: int) -> int:
    """Wait for the parent to die, then let go of what it was holding.

    Exit codes, so the parent's own check and a person reading a log both get the
    truth: 0 nothing was owed, 2 never armed, 3 a button was released.
    """
    handle = _open_process(parent_pid)
    if not handle:
        _announce("REFUSED parent-gone")
        return 2
    if started_at and _creation_time_of(handle) != started_at:
        _close(handle)
        _announce("REFUSED parent-mismatch")
        return 2

    state = _GuardState()
    pipe = _Pipe()
    _announce(f"ARMED {os.getpid()}")

    last_heard = time.monotonic()
    while True:
        for line in pipe.drain():
            state.feed(line)
            last_heard = time.monotonic()
        if state.exit_requested:
            _close(handle)
            return 0
        if pipe.broken or not _handle_still_alive(handle):
            # Whatever was written before the end arrives in the pipe buffer;
            # drain it once more so the last command is not lost to the race.
            for line in pipe.drain():
                state.feed(line)
            _close(handle)
            return _release_owed(state)
        if (time.monotonic() - last_heard) * 1000.0 > _IDLE_EXIT_MS:
            _close(handle)
            return 0
        time.sleep(_POLL_MS / 1000.0)


def _release_owed(state: _GuardState) -> int:
    """The whole decision: one button, only if we recorded it and it is down."""
    if state.button is None:
        return 0
    if not _button_is_down(state.button):
        # The parent died between recording the press and its SendInput landing,
        # or the button came up some other way. Sending an up here would be an
        # input we did not earn.
        return 0
    return 3 if _send_button_up(state.button) else 0


# ------------------------------------------------------------------ parent side
class HoldGuard:
    """The parent's end of the parachute: armed once, used, disarmed.

    ``press``/``released`` are cheap pipe writes (a few microseconds); the fair
    cost is one spawn per takeover at ``arm`` time.
    """

    def __init__(self, pid: int, stdin, stdout, launcher: subprocess.Popen | None) -> None:
        self.pid = int(pid)
        self._stdin = stdin
        self._stdout = stdout
        self._launcher = launcher
        self._handle = 0
        self._lock = threading.Lock()
        self._closed = False
        self._handle = _open_process(self.pid)

    # -- liveness
    def alive(self) -> bool:
        """Whether the guard process is still there to catch a fall."""
        with self._lock:
            if self._closed or not self._handle:
                return False
            if _handle_still_alive(self._handle):
                return True
        return False

    def ensure(self) -> None:
        """Raise :class:`GuardError` unless a press may be sent right now."""
        if not self.alive():
            raise GuardError("the hold guard is gone")

    # -- protocol
    def _write(self, line: str) -> None:
        with self._lock:
            if self._closed or self._stdin is None:
                raise GuardError("the hold guard is gone")
            try:
                os.write(self._stdin.fileno(), (line + "\n").encode("utf-8"))
            except (OSError, ValueError) as exc:
                raise GuardError("the hold guard is gone") from exc

    def press(self, button: str = "left") -> None:
        """Record a press *before* the button goes down."""
        self.ensure()
        self._write(f"press {button}")

    def released(self) -> None:
        """Record the parent's own release, after the mouse-up landed."""
        try:
            self._write("up")
        except GuardError:
            pass

    def disarm(self) -> None:
        """Exit quietly: the parent is done and owes no release."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                if self._stdin is not None:
                    os.write(self._stdin.fileno(), b"exit\n")
            except (OSError, ValueError):
                pass
            stdin, self._stdin = self._stdin, None
        for stream in (stdin, self._stdout):
            try:
                if stream is not None:
                    stream.close()
            except Exception:  # noqa: BLE001
                pass
        if self._handle:
            _close(self._handle)
            self._handle = 0

    def __enter__(self) -> HoldGuard:
        return self

    def __exit__(self, *_exc) -> None:
        self.disarm()


def available() -> bool:
    """Whether this platform can run a guard at all (checked without spawning)."""
    return sys.platform == "win32" and _kernel32 is not None


def arm(timeout_ms: int = ARM_TIMEOUT_MS) -> HoldGuard | None:
    """Spawn and arm a guard for this process. ``None`` means no parachute.

    The return value is only ever a guard that has *proved* it is watching this
    process: it opened our handle, matched our creation stamp and wrote its
    acknowledgement. Anything else is a ``None`` and no press.
    """
    if sys.platform != "win32" or _kernel32 is None:
        return None
    script = os.path.abspath(__file__)
    flags = subprocess.CREATE_NO_WINDOW
    try:
        launcher = subprocess.Popen(
            [
                sys.executable,
                script,
                "--launch",
                "--parent-pid",
                str(os.getpid()),
                "--started-at",
                str(own_creation_time()),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
    except Exception:  # noqa: BLE001
        return None

    ack: dict[str, bytes] = {}

    def read_ack() -> None:
        try:
            ack["line"] = launcher.stdout.readline() if launcher.stdout else b""
        except Exception:  # noqa: BLE001
            ack["line"] = b""

    reader = threading.Thread(target=read_ack, name="rover-guard-arm", daemon=True)
    reader.start()
    reader.join(timeout_ms / 1000.0)
    line = (ack.get("line") or b"").decode("utf-8", "replace").strip()
    parts = line.split()
    if len(parts) != 2 or parts[0] != "ARMED" or not parts[1].isdigit():
        _abandon(launcher)
        return None
    try:
        launcher.wait(timeout=1.0)
    except Exception:  # noqa: BLE001 - the launcher exits at once; a slow one is not fatal
        pass
    return HoldGuard(int(parts[1]), launcher.stdin, launcher.stdout, launcher)


def _abandon(launcher: subprocess.Popen) -> None:
    """Arming failed: close the pipe (the guard sees a broken pipe and leaves)
    and make sure the launcher cannot leave one behind."""
    for stream in (launcher.stdin, launcher.stdout):
        try:
            if stream is not None:
                stream.close()
        except Exception:  # noqa: BLE001
            pass
    try:
        if launcher.poll() is None:
            launcher.kill()
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------- bootstrap
def _launch(parent_pid: int, started_at: int) -> int:
    """Spawn the guard and exit, so the guard is not in our killer's tree."""
    subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "--guard", "--parent-pid", str(parent_pid), "--started-at", str(started_at)],
        stdin=sys.stdin.fileno(),
        stdout=sys.stdout.fileno(),
        close_fds=False,
        creationflags=(
            subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP
            | 0x01000000  # CREATE_BREAKAWAY_FROM_JOB: our own job, if any
            | subprocess.CREATE_NO_WINDOW
        ),
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--guard" not in args and "--launch" not in args:
        print("usage: hold_guard.py --guard|--launch --parent-pid N [--started-at FILE-64]", file=sys.stderr)
        return 64
    try:
        parent_pid = int(args[args.index("--parent-pid") + 1])
    except (ValueError, IndexError):
        return 64
    started_at = 0
    if "--started-at" in args:
        try:
            started_at = int(args[args.index("--started-at") + 1])
        except (ValueError, IndexError):
            started_at = 0
    if sys.platform != "win32":
        return 65
    if "--launch" in args:
        return _launch(parent_pid, started_at)
    return _guard_main(parent_pid, started_at)


if __name__ == "__main__":  # pragma: no cover - a spawned process
    raise SystemExit(main())
