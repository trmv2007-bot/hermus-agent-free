"""The parachute, proved by killing the process for real.

These are host tests: they drive the real pointer and kill real processes, so
they are off unless ``ROVER_GUARD_HOSTTEST=1`` is set out loud, and they are only
run on Windows. The press always lands on a scratch window this test opens, at
a place this test chooses, so nothing of the person's is clicked.

Each test asserts the same three things:

1. the button really was down before the kill (otherwise the test proves
   nothing),
2. the button is up afterwards and the harness gave no help,
3. the guard is gone — a release that leaves a process behind is a leak, not a
   parachute.

The control test is the one that fails without the fix: the same presses, no
guard, and the button stays down until this test releases it by hand.
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
WORKER = os.path.join(HERE, "host_pointer_guard.py")
READER = os.path.join(HERE, "host_button_state.py")

VK_LBUTTON = 0x01
MOUSEEVENTF_LEFTUP = 0x0004

pytestmark = [
    pytest.mark.skipif(sys.platform != "win32", reason="a Windows pointer and a Windows kill"),
    pytest.mark.skipif(
        os.environ.get("ROVER_GUARD_HOSTTEST") != "1",
        reason="real kills and real button presses need ROVER_GUARD_HOSTTEST=1",
    ),
]


def _button_down() -> bool:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetAsyncKeyState.restype = ctypes.c_short
    return bool(user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000)


def _button_down_elsewhere() -> bool:
    """The same read, from a process that is not this one."""
    out = subprocess.run([sys.executable, READER], capture_output=True, text=True, timeout=20)
    return bool(json.loads(out.stdout)["L"])


def _release_by_hand() -> None:
    """The harness's own LEFTUP: only ever used to undo the control test."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", ctypes.c_long),
            ("dy", ctypes.c_long),
            ("mouseData", ctypes.c_ulong),
            ("dwFlags", ctypes.c_ulong),
            ("time", ctypes.c_ulong),
            ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
        ]

    class UNION(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT)]

    class INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", ctypes.c_ulong), ("u", UNION)]

    for _ in range(3):
        event = INPUT()
        event.type = 0
        event.mi = MOUSEINPUT()
        event.mi.dwFlags = MOUSEEVENTF_LEFTUP
        user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(INPUT))
        time.sleep(0.05)


def _alive(pid: int) -> bool:
    if not pid:
        return False
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}"], capture_output=True, text=True).stdout
    return str(pid) in out


class Patient:
    """One worker process, killed with ``/T`` so the tree sweep is what is tested."""

    def __init__(self, mode: str, *, guard: bool = True):
        env = dict(os.environ)
        if not guard:
            env["NO_GUARD"] = "1"
        self.proc = subprocess.Popen(
            [sys.executable, WORKER, mode],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
        self.armed = json.loads(self.proc.stdout.readline().decode().strip())
        self.started = json.loads(self.proc.stdout.readline().decode().strip())

    def kill(self) -> str:
        result = subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)], capture_output=True, text=True, timeout=30)
        return result.stdout.strip()

    def wait_exit(self, timeout: float = 10.0) -> None:
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def wait_for_press(timeout_ms: int = 800) -> bool:
    """SendInput is asynchronous: give the event a moment to land in the queue."""
    began = time.perf_counter()
    while (time.perf_counter() - began) * 1000 < timeout_ms:
        if _button_down():
            return True
        time.sleep(0.01)
    return False


def wait_for_release(timeout_ms: int = 3_000) -> tuple[int | None, bool]:
    """When the button came up on its own, and whether it ever read down again."""
    began = time.perf_counter()
    came_up = None
    while (time.perf_counter() - began) * 1000 < timeout_ms:
        down = _button_down()
        if came_up is None and not down:
            came_up = int((time.perf_counter() - began) * 1000)
        if came_up is not None and (time.perf_counter() - began) * 1000 > came_up + 250:
            return came_up, False
        time.sleep(0.01)
    return came_up, False


@pytest.fixture(autouse=True)
def never_leave_a_button_down():
    """A failed assertion must not leave the machine with a stuck button."""
    yield
    if _button_down():
        _release_by_hand()


@pytest.mark.parametrize(
    ("mode", "label"),
    [("press-edge", "killed at the press edge"), ("drag", "killed mid-drag"), ("return", "killed on the return")],
)
def test_a_killed_takeover_never_leaves_the_button_down(mode, label):
    patient = Patient(mode)
    try:
        assert patient.armed["armed"] is True, f"{label}: the guard did not arm"
        assert wait_for_press(), f"{label}: the test must prove the button was down first"

        output = patient.kill()
        came_up, down_again = wait_for_release()

        assert came_up is not None, f"{label}: the button was still down 3 s after the kill"
        assert not down_again
        assert not _button_down_elsewhere(), f"{label}: a separate process still reads the button down"
        assert not _alive(patient.armed["guard_pid"]), f"{label}: the guard outlived its job"
        assert "terminated" in output
    finally:
        patient.wait_exit()


def test_without_a_guard_the_button_stays_down():
    # The control: the same presses with nothing to catch the fall. This is the
    # defect the guard exists for, and it is what the fix has to beat.
    patient = Patient("press-edge", guard=False)
    try:
        assert patient.armed["armed"] is False
        assert wait_for_press(), "the test must prove the button was down before the kill"
        patient.kill()
        time.sleep(0.8)
        assert _button_down_elsewhere(), "without a guard nothing lets go: the defect, reproduced"
    finally:
        _release_by_hand()
        patient.wait_exit()


def _guards_running() -> int:
    """How many hold-guard processes exist right now, whoever started them."""
    script = "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Select-Object -ExpandProperty CommandLine"
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout
    except Exception:  # noqa: BLE001
        return -1
    return sum(1 for line in out.splitlines() if "hold_guard.py" in line)


def test_a_real_takeover_arms_and_disarms_its_parachute():
    # The whole product path, not the pieces: a real click on the scratch
    # window, with a real guard, and no guard process left afterwards.
    before = _guards_running()
    if before < 0:
        pytest.skip("cannot count processes on this machine")
    out = subprocess.run(
        [sys.executable, WORKER, "takeover"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert out.returncode == 0, out.stderr[-800:]
    result = json.loads(out.stdout.strip().splitlines()[-1])
    assert result["guard_available"] is True
    assert result["outcome"] == "done", result["sentence"]
    assert result["pointer_returned"] == result["before"], "the pointer came back where it was"
    assert not _button_down_elsewhere(), "a button was left down by a clean takeover"
    assert _guards_running() == before, "an armed guard outlived the takeover"


def test_a_guard_that_never_armed_a_press_sends_nothing():  # The narrowing: the guard releases only what it was told we pressed. Armed
    # and killed with nothing pressed, it must not emit an input at all — a
    # blind LEFTUP here would lift a drag the person is holding themselves.
    patient = Patient("arm-only")
    guard_pid = patient.armed["guard_pid"]
    try:
        assert not _button_down(), "nothing was pressed, so nothing may be down"
        patient.kill()
        went_down = False
        for _ in range(60):
            if _button_down():
                went_down = True
            time.sleep(0.01)
        assert not went_down, "the guard pressed something, which it must never do"
        assert not _button_down_elsewhere()
        assert not _alive(guard_pid), "the guard outlived its job"
    finally:
        patient.wait_exit()
