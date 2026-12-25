"""Rover's own cursor: the character walks to the action, holds, comes home, and
the person's native pointer is put back where they left it. Plus the overlay
auto-show guard that makes the cursor visible at all."""

from __future__ import annotations

from pathlib import Path

import pytest

from core import presence_pointer
from presence_app import shell
from presence_app.bridge import get_presence_bridge, reset_presence_bridge

# Captured before the autouse fixture swaps _ensure_visible to a no-op.
_REAL_ENSURE_VISIBLE = presence_pointer._ensure_visible


class FakeTimer:
    """Stand-in for threading.Timer: records the walk-home without waiting."""

    created: list = []

    def __init__(self, interval, fn, args=(), kwargs=None):
        self.interval = interval
        self.fn = fn
        self.args = args
        self.kwargs = kwargs or {}
        self.cancelled = False
        self.started = False
        self.daemon = False
        self.name = ""
        FakeTimer.created.append(self)

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled = True

    def fire(self):
        if not self.cancelled:
            self.fn(*self.args, **self.kwargs)


@pytest.fixture(autouse=True)
def clean_seam(monkeypatch):
    reset_presence_bridge()
    FakeTimer.created = []
    monkeypatch.setattr(presence_pointer, "focused_window_rect", lambda: None)
    monkeypatch.setattr(presence_pointer, "_ensure_visible", lambda: None)
    monkeypatch.setattr(presence_pointer, "_pointer_position", lambda: None)
    monkeypatch.setattr(presence_pointer, "_set_pointer", lambda x, y: None)
    monkeypatch.setattr(presence_pointer, "_last_ensure_attempt", 0.0)
    monkeypatch.setattr(presence_pointer.threading, "Timer", FakeTimer)
    presence_pointer._cursor_place = None
    presence_pointer._cursor_generation = 0
    presence_pointer._home_timer = None
    presence_pointer._pointer_before = None
    yield
    if presence_pointer._home_timer is not None:
        presence_pointer._home_timer.cancel()
    presence_pointer._home_timer = None
    presence_pointer._cursor_place = None
    presence_pointer._pointer_before = None
    reset_presence_bridge()


def _record_cursor(monkeypatch, bridge=None):
    """Capture every cursor leg the seam emits, in order."""
    bridge = bridge or get_presence_bridge()
    legs = []
    original = bridge.cursor

    def recording(payload):
        if isinstance(payload, dict):
            legs.append(dict(payload))
        return original(payload)

    monkeypatch.setattr(bridge, "cursor", recording)
    return legs


# --------------------------------------------------------------------- targets
def test_click_target_with_a_located_point_becomes_a_click_point():
    target = presence_pointer.target_for("click_target", {"target": "Save", "x": 400, "y": 300})
    assert target is not None
    assert target["label"] == "Click"
    rect = target["rect"]
    assert rect["x"] + rect["w"] / 2 == 400 and rect["y"] + rect["h"] / 2 == 300


# --------------------------------------------------------------------- cursor legs
def test_announce_places_rover_cursor_on_the_target_and_does_not_sleep_unwatched(monkeypatch):
    sleeps = []
    monkeypatch.setattr(presence_pointer.time, "sleep", lambda s: sleeps.append(s))
    bridge = get_presence_bridge()
    legs = _record_cursor(monkeypatch, bridge)
    point = presence_pointer.announce("click", {"x": 640, "y": 480, "button": "left"})
    assert point is not None
    assert [leg["mode"] for leg in legs] == ["take", "hold"], "reach out, then pin on the spot while the click lands"
    home = list(presence_pointer._cursor_geometry([])[0])
    take, hold = legs
    assert take["from"] == home and take["to"] == [640.0, 480.0]
    assert take["label"] == "Click"
    assert hold["from"] == [640.0, 480.0] and hold["to"] == [640.0, 480.0]
    assert hold["ttl_ms"] == presence_pointer.CURSOR_HOLD_TTL_MS
    cursor = bridge.snapshot()["cursor"]
    assert cursor is not None and cursor["mode"] == "hold"
    assert sleeps == [], "no renderer is watching, so nobody pays for a walk they cannot see"


def test_announce_waits_for_the_walk_when_a_renderer_is_watching(monkeypatch):
    sleeps = []
    monkeypatch.setattr(presence_pointer.time, "sleep", lambda s: sleeps.append(s))
    bridge = get_presence_bridge()
    bridge.enter()
    try:
        presence_pointer.announce("click", {"x": 640, "y": 480})
        assert len(sleeps) == 1
        waited_ms = sleeps[0] * 1000.0
        assert presence_pointer.CURSOR_MIN_TRAVEL_MS <= waited_ms <= presence_pointer.CURSOR_TRAVEL_MS + 20
        snapshot = bridge.snapshot()
        assert snapshot["cursor"]["mode"] == "hold"
        assert snapshot["cursor"]["to"] == [640.0, 480.0]
    finally:
        bridge.leave()


def test_explicit_lead_still_extends_the_wait(monkeypatch):
    sleeps = []
    monkeypatch.setattr(presence_pointer.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setenv("ROVER_PRESENCE_LEAD_MS", "500")
    presence_pointer.announce("click", {"x": 640, "y": 480})
    assert sleeps == [pytest.approx(0.5)]


def test_a_second_action_reuses_the_cursor_and_then_walks_home(monkeypatch):
    monkeypatch.setattr(presence_pointer.time, "sleep", lambda s: None)
    bridge = get_presence_bridge()
    legs = _record_cursor(monkeypatch, bridge)
    presence_pointer.announce("click", {"x": 100, "y": 100})
    presence_pointer.announce_result("click", {"ok": True})
    assert len(FakeTimer.created) == 1, "home is deferred, not immediate"
    timer = FakeTimer.created[0]
    assert timer.interval == pytest.approx(presence_pointer.CURSOR_DWELL_MS / 1000.0)
    assert timer.daemon is True and timer.started is True

    presence_pointer.announce("click", {"x": 500, "y": 500})
    assert timer.cancelled is True, "a new action bumps the pending walk-home"
    takes = [leg for leg in legs if leg["mode"] == "take"]
    assert len(takes) == 2
    assert takes[0]["to"] == [100.0, 100.0]
    assert takes[1]["from"] == [100.0, 100.0], "the cursor starts from where it already is"
    assert takes[1]["to"] == [500.0, 500.0]
    presence_pointer.announce_result("click", {"ok": True})
    assert len(FakeTimer.created) == 2
    FakeTimer.created[0].fire()
    assert bridge.snapshot()["cursor"]["mode"] == "hold", "a stale timer must not pull the cursor away"
    assert [leg["mode"] for leg in legs].count("home") == 0

    FakeTimer.created[1].fire()
    homes = [leg for leg in legs if leg["mode"] == "home"]
    assert len(homes) == 1
    home = bridge.snapshot()["cursor"]
    assert home["mode"] == "home"
    assert home["to"] == list(presence_pointer._cursor_geometry([])[0])
    assert home["from"] == [500.0, 500.0]
    assert presence_pointer._cursor_place is None
    assert presence_pointer._home_timer is not None


def test_no_home_timer_without_a_placed_cursor(monkeypatch):
    presence_pointer.announce_result("click", {"ok": True})
    assert FakeTimer.created == []


# --------------------------------------------------------------------- pointer restore
def test_announce_result_puts_the_persons_pointer_back_when_it_is_still_on_the_target(monkeypatch):
    positions = iter([(900.0, 700.0), (640.0, 480.0)])
    moved = []
    monkeypatch.setattr(presence_pointer, "_pointer_position", lambda: next(positions))
    monkeypatch.setattr(presence_pointer, "_set_pointer", lambda x, y: moved.append((x, y)))
    presence_pointer.announce("click", {"x": 640, "y": 480})
    presence_pointer.announce_result("click", {"ok": True})
    assert moved == [(900.0, 700.0)]
    presence_pointer.announce_result("click", {"ok": True})
    assert moved == [(900.0, 700.0)], "a result is only repaired once"


def test_a_pointer_the_person_moved_is_left_alone(monkeypatch):
    positions = iter([(900.0, 700.0), (1500.0, 200.0)])
    moved = []
    monkeypatch.setattr(presence_pointer, "_pointer_position", lambda: next(positions))
    monkeypatch.setattr(presence_pointer, "_set_pointer", lambda x, y: moved.append((x, y)))
    presence_pointer.announce("click", {"x": 640, "y": 480})
    presence_pointer.announce_result("click", {"ok": True})
    assert moved == []


def test_pointer_restore_can_be_turned_off(monkeypatch):
    moved = []
    monkeypatch.setenv("ROVER_PRESENCE_RESTORE_POINTER", "0")
    monkeypatch.setattr(presence_pointer, "_pointer_position", lambda: (640.0, 480.0))
    monkeypatch.setattr(presence_pointer, "_set_pointer", lambda x, y: moved.append((x, y)))
    presence_pointer.announce("click", {"x": 640, "y": 480})
    presence_pointer.announce_result("click", {"ok": True})
    assert moved == []
    assert presence_pointer.restore_pointer_enabled() is False


def test_a_keyboard_action_never_touches_the_native_pointer(monkeypatch):
    moved = []
    monkeypatch.setattr(presence_pointer, "_pointer_position", lambda: (5.0, 5.0))
    monkeypatch.setattr(presence_pointer, "_set_pointer", lambda x, y: moved.append((x, y)))
    presence_pointer._remember_pointer("type_text", {"x": 10, "y": 10})
    assert presence_pointer._pointer_before is None
    presence_pointer._restore_pointer()
    assert moved == []


def test_pointer_probe_failure_never_breaks_the_action(monkeypatch):
    def boom():
        raise RuntimeError("no desktop")

    monkeypatch.setattr(presence_pointer, "_pointer_position", boom)
    monkeypatch.setattr(presence_pointer, "_set_pointer", boom)
    # _remember_pointer catches nothing itself, so the seam's outer try must.
    assert presence_pointer.announce("click", {"x": 640, "y": 480}) is not None
    presence_pointer.announce_result("click", {"ok": True})


# --------------------------------------------------------------------- autostart
def test_ensure_visible_never_spawns_a_shell_from_a_test(monkeypatch):
    calls = []
    monkeypatch.setenv("ROVER_PRESENCE_AUTOSTART", "1")
    monkeypatch.setattr(shell, "shell_running", lambda: False)
    monkeypatch.setattr(shell, "ensure_shell", lambda retry_seconds=45.0: calls.append(retry_seconds) or {"ok": True})
    assert "PYTEST_CURRENT_TEST" in __import__("os").environ
    _REAL_ENSURE_VISIBLE()
    assert calls == []


def test_ensure_visible_launches_once_outside_tests_and_cools_down(monkeypatch):
    calls = []
    clock = [1_000.0]
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("ROVER_PRESENCE_AUTOSTART", "1")
    monkeypatch.setattr(shell, "shell_running", lambda: False)
    monkeypatch.setattr(shell, "ensure_shell", lambda retry_seconds=45.0: calls.append(retry_seconds) or {"ok": True})
    monkeypatch.setattr(presence_pointer.time, "monotonic", lambda: clock[0])
    _REAL_ENSURE_VISIBLE()
    _REAL_ENSURE_VISIBLE()
    assert len(calls) == 1, "a shell that fails to come up is not respawned on every click"
    clock[0] += presence_pointer._ENSURE_RETRY_S + 1.0
    _REAL_ENSURE_VISIBLE()
    assert len(calls) == 2


def test_ensure_visible_skips_when_a_shell_is_already_running(monkeypatch):
    calls = []
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(shell, "shell_running", lambda: True)
    monkeypatch.setattr(shell, "ensure_shell", lambda retry_seconds=45.0: calls.append(1) or {"ok": True})
    _REAL_ENSURE_VISIBLE()
    assert calls == []


def test_autostart_can_be_turned_off(monkeypatch):
    calls = []
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("ROVER_PRESENCE_AUTOSTART", "0")
    monkeypatch.setattr(shell, "shell_running", lambda: False)
    monkeypatch.setattr(shell, "ensure_shell", lambda retry_seconds=45.0: calls.append(1) or {"ok": True})
    assert presence_pointer.autostart_enabled() is False
    _REAL_ENSURE_VISIBLE()
    assert calls == []


# --------------------------------------------------------------------- shell.ensure_shell
def test_ensure_shell_starts_the_installed_runtime_once_and_cools_down(monkeypatch):
    launches = []
    clock = [500.0]
    monkeypatch.setattr(shell, "_last_ensure_attempt", 0.0)
    monkeypatch.setattr(shell, "shell_running", lambda: False)
    monkeypatch.setattr(shell, "electron_binary", lambda: Path("fake-electron.exe"))
    monkeypatch.setattr(
        shell, "launch_shell", lambda url, token=None: launches.append((url, token)) or {"ok": True, "pid": 4321, "url": url}
    )
    monkeypatch.setattr(shell.time, "monotonic", lambda: clock[0])
    first = shell.ensure_shell("http://127.0.0.1:8000", "tok")
    assert first["ok"] is True and first["already"] is False and first["pid"] == 4321
    assert len(launches) == 1
    url, token = launches[0]
    assert url.startswith("http://127.0.0.1:8000/presence/overlay") and token == "tok"
    second = shell.ensure_shell("http://127.0.0.1:8000", "tok")
    assert second["ok"] is False and len(launches) == 1, "cooldown blocks a spawn loop"
    clock[0] += shell.ENSURE_RETRY_SECONDS + 1.0
    third = shell.ensure_shell("http://127.0.0.1:8000", "tok")
    assert third["ok"] is True and len(launches) == 2


def test_ensure_shell_reports_already_running(monkeypatch):
    launches = []
    monkeypatch.setattr(shell, "shell_running", lambda: True)
    monkeypatch.setattr(shell, "launch_shell", lambda *a, **k: launches.append(1) or {"ok": True})
    result = shell.ensure_shell("http://127.0.0.1:8000", None)
    assert result["ok"] is True and result["already"] is True
    assert launches == []


def test_ensure_shell_never_installs_an_absent_runtime(monkeypatch):
    launches = []
    monkeypatch.setattr(shell, "_last_ensure_attempt", 0.0)
    monkeypatch.setattr(shell, "shell_running", lambda: False)
    monkeypatch.setattr(shell, "electron_binary", lambda: None)
    monkeypatch.setattr(shell, "launch_shell", lambda *a, **k: launches.append(1) or {"ok": True})
    result = shell.ensure_shell("http://127.0.0.1:8000", None)
    assert result["ok"] is False and result["already"] is False
    assert launches == []


def test_ensure_shell_swallows_launch_failures(monkeypatch):
    monkeypatch.setattr(shell, "_last_ensure_attempt", 0.0)
    monkeypatch.setattr(shell, "shell_running", lambda: False)
    monkeypatch.setattr(shell, "electron_binary", lambda: Path("fake-electron.exe"))

    def boom(*a, **k):
        raise OSError("spawn refused")

    monkeypatch.setattr(shell, "launch_shell", boom)
    result = shell.ensure_shell("http://127.0.0.1:8000", None)
    assert result["ok"] is False and "spawn refused" in result["error"]


# --------------------------------------------------------------------- controller wiring
def test_click_target_hands_the_located_point_to_the_seam(monkeypatch):
    from core.computer import controller as controller_module
    from core.computer import uia_elements
    from core.computer.controller import ComputerActionController
    from core.computer.keyboard import DryRunKeyboard
    from core.computer.mouse import DryRunMouse
    from core.computer.window_manager import DryRunWindowBackend

    announced = []
    results = []
    monkeypatch.setattr(controller_module, "_presence_announce", lambda action, args: announced.append((action, dict(args))))
    monkeypatch.setattr(controller_module, "_presence_result", lambda action, result: results.append((action, dict(result))))
    controller = ComputerActionController(
        mouse=DryRunMouse(),
        keyboard=DryRunKeyboard(),
        window_manager=DryRunWindowBackend(),
        approval=None,
    )
    monkeypatch.setattr(
        controller,
        "find_on_screen",
        lambda target: {
            "found": True,
            "source": "uia",
            "x": 10.0,
            "y": 20.0,
            "element": {"n": 1, "cx": 410.0, "cy": 310.0},
        },
    )
    controller._uia_table = type("Table", (), {"window_title": "Demo", "hwnd": 1})()
    monkeypatch.setattr(uia_elements, "build_table_from_handle", lambda title, hwnd: object())
    monkeypatch.setattr(uia_elements, "recheck_table", lambda old, fresh, n: {"ok": True, "live": {"cx": 410.0, "cy": 310.0}})
    monkeypatch.setattr(uia_elements, "invoke_element", lambda table, n: {"ok": True})

    result = controller.click_target("Save")
    assert result.get("ok") is True
    assert announced and announced[0][0] == "click_target"
    assert announced[0][1]["x"] == 410.0 and announced[0][1]["y"] == 310.0
    assert announced[0][1]["target"] == "Save"
    assert results and results[0][0] == "click_target"
