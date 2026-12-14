"""The guard's own contract: it releases, it never presses, and it owes nothing
when it was not told of a press.

The kill tests live in ``test_pointer_guard_host.py`` (they need a real desktop
and a real ``taskkill``); these are the parts that can be proved without one.
"""

from __future__ import annotations

import inspect
import re
import sys

import pytest

from core import hold_guard


# ------------------------------------------------------------------ no presses
def test_the_guard_can_only_send_a_mouse_up():
    # The whole safety argument is that this process cannot press anything. That
    # is a property of the source: one SendInput, and its flags are the two
    # mouse-up flags.
    source = inspect.getsource(hold_guard)
    assert source.count("SendInput(") == 1, "the guard must have exactly one place that emits input"
    assert "MOUSEEVENTF_LEFTDOWN" not in source
    assert "MOUSEEVENTF_RIGHTDOWN" not in source
    assert not re.search(r"SetWindowsHookEx|SetWinEventHook|RegisterHotKey", source), "it installs no hook"
    body = inspect.getsource(hold_guard._send_button_up)
    assert "MOUSEEVENTF_LEFTUP" in body and "MOUSEEVENTF_RIGHTUP" in body


def test_the_guard_recognises_no_command_that_presses():
    state = hold_guard._GuardState()
    for line in ("down left", "press down", "click", "leftdown", "press middle", ""):
        state.feed(line)
        assert state.button is None, f"{line!r} must not record a press"


# ------------------------------------------------------------------- the state
def test_a_press_is_recorded_and_only_the_release_clears_it():
    state = hold_guard._GuardState()
    state.feed("press left")
    assert state.button == "left"
    state.feed("press right")
    assert state.button == "right", "a second press replaces the first: one button at a time"
    state.feed("up")
    assert state.button is None


def test_exit_is_its_own_command():
    state = hold_guard._GuardState()
    state.feed("exit")
    assert state.exit_requested and state.button is None


class _Recorder:
    def __init__(self, down: bool):
        self.down = down
        self.sent: list[str] = []

    def is_down(self, button: str) -> bool:
        return self.down

    def send(self, button: str) -> bool:
        self.sent.append(button)
        return True


@pytest.fixture()
def recorder(monkeypatch):
    def make(down: bool) -> _Recorder:
        rec = _Recorder(down)
        monkeypatch.setattr(hold_guard, "_button_is_down", rec.is_down)
        monkeypatch.setattr(hold_guard, "_send_button_up", rec.send)
        return rec

    return make


def test_a_guard_that_never_armed_a_press_owes_nothing(recorder):
    rec = recorder(True)
    assert hold_guard._release_owed(hold_guard._GuardState()) == 0
    assert rec.sent == [], "no press of ours was recorded, so no up is sent"


def test_a_recorded_press_that_is_not_down_owes_nothing(recorder):
    # Died between recording the press and the SendInput landing: an up here
    # would be an input we did not earn.
    rec = recorder(False)
    state = hold_guard._GuardState()
    state.feed("press left")
    assert hold_guard._release_owed(state) == 0
    assert rec.sent == []


def test_a_recorded_press_that_is_down_is_released_once(recorder):
    rec = recorder(True)
    state = hold_guard._GuardState()
    state.feed("press left")
    assert hold_guard._release_owed(state) == 3
    assert rec.sent == ["left"], "exactly one up, for exactly the button we pressed"


def test_only_the_button_we_pressed_is_released(recorder):
    rec = recorder(True)
    state = hold_guard._GuardState()
    state.feed("press right")
    hold_guard._release_owed(state)
    assert rec.sent == ["right"]


# --------------------------------------------------------------- parent's end
@pytest.mark.skipif(sys.platform != "win32", reason="a guard is a Windows process")
def test_arming_proves_it_is_watching_this_process_and_disarms_cleanly():
    if not hold_guard.available():
        pytest.skip("no guard on this platform")
    guard = hold_guard.arm()
    assert guard is not None, "a live parent must always get an armed guard"
    try:
        assert guard.pid > 0
        assert guard.alive(), "the parent must be able to check the parachute before pressing"
        guard.press("left")
        guard.released()
    finally:
        guard.disarm()
    assert not guard.alive()
    with pytest.raises(hold_guard.GuardError):
        guard.press("left")


@pytest.mark.skipif(sys.platform != "win32", reason="a guard is a Windows process")
def test_a_disarmed_guard_does_not_hold_the_process_open():
    # No orphan and no lingering handle: a second arm after a disarm works.
    if not hold_guard.available():
        pytest.skip("no guard on this platform")
    first = hold_guard.arm()
    assert first is not None
    first.disarm()
    second = hold_guard.arm()
    assert second is not None, "arming must not depend on a previous guard being reaped"
    second.disarm()
