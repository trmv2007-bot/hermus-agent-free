"""The pointer takeover: refusals, the curve, the interrupt, and the report.

None of these tests may move the real pointer. The engine is driven through its
own seams (a fake backend, a fake bridge, an injected observation), and the one
test that would need a desktop asserts the *refusal* instead.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import presence_cursor
from gateway import routes_presence_overlay
from presence_app import cursor as policy
from presence_app.bridge import reset_presence_bridge


# --------------------------------------------------------------------- fakes
class FakeBackend(presence_cursor._Backend):
    """Records what the engine did to it. No desktop, no pointer."""

    def __init__(self, position: tuple[int, int] = (100, 100)):
        self._position = position
        self.events: list[tuple[str, object]] = []
        self.escape_after: int | None = None
        self.drift_after: int | None = None
        self.moves = 0
        self.log: list = []

    def position(self) -> tuple[int, int]:
        self.log.append("backend:position")
        return self._position

    def move(self, x: float, y: float) -> None:
        self.moves += 1
        self._position = (int(round(x)), int(round(y)))
        self.events.append(("move", self._position))
        if self.drift_after is not None and self.moves >= self.drift_after:
            # The person's hand took the pointer: it is no longer where we put it.
            self._position = (self._position[0] + 40, self._position[1] + 40)

    def down(self, button: str = "left") -> None:
        self.events.append(("down", button))
        self.log.append("backend:down")

    def up(self, button: str = "left") -> None:
        self.events.append(("up", button))
        self.log.append("backend:up")

    def escape_pressed(self) -> bool:
        return self.escape_after is not None and self.moves >= self.escape_after


class FakeBridge:
    def __init__(self, displays=None):
        self.cursors: list[dict] = []
        self.states: list[str] = []
        self.said: list[str] = []
        self.displays = displays if displays is not None else [{"index": 0, "bounds": {"x": 0, "y": 0, "w": 1920, "h": 1080}}]

    def snapshot(self):
        return {"displays": self.displays}

    def cursor(self, payload):
        self.cursors.append(dict(payload))
        return {"ok": True, "cursor": dict(payload)}

    def set_state(self, state, **kwargs):
        self.states.append(state)
        return {"ok": True}

    def say(self, text, **kwargs):
        self.said.append(text)
        return {"ok": True}


HARMLESS = policy.Observation(
    window_title="notes.txt - Notepad",
    process="notepad.exe",
    class_name="Notepad",
    uia_available=True,
    focused_is_password=False,
    focused_name="Text editor",
    terminal=False,
)


class FakeGuard:
    """The parachute's parent end, recorded as a sequence of protocol writes.

    ``log`` is a shared list so a test can prove *when* the guard was told
    something relative to what the backend did.
    """

    def __init__(self, log: list | None = None):
        self.log = log if log is not None else []
        self.writes: list[str] = []
        self.alive = True
        self.disarmed = False

    def ensure(self) -> None:
        if not self.alive:
            raise presence_cursor.hold_guard.GuardError("gone")

    def press(self, button: str = "left") -> None:
        self.ensure()
        self.writes.append(f"press {button}")
        self.log.append(f"guard:press {button}")

    def released(self) -> None:
        if self.alive:
            self.writes.append("up")
            self.log.append("guard:up")

    def disarm(self) -> None:
        self.disarmed = True
        if self.alive:
            self.writes.append("exit")


@pytest.fixture(autouse=True)
def fake_guard(monkeypatch):
    """A real guard is spawned per takeover otherwise: this suite's seam."""
    made: list[FakeGuard] = []

    def factory():
        guard = FakeGuard()
        made.append(guard)
        return guard

    monkeypatch.setattr(presence_cursor, "_arm_guard", factory, raising=False)
    monkeypatch.setattr(presence_cursor, "_takeover_lock", lambda: _FreeLock(), raising=False)
    yield made


class _FreeLock:
    """A lock nobody else holds, so policy tests do not fight the real mutex."""

    scope = "test"

    def acquire(self) -> bool:
        return True

    def release(self) -> None:
        pass


@pytest.fixture(autouse=True)
def fast_travel(monkeypatch):
    """Two tuning constants, so the suite does not wait a second per leg."""
    monkeypatch.setattr(policy, "TRAVEL_MS", 40)
    monkeypatch.setattr(policy, "RETURN_MS", 30)
    monkeypatch.setattr(presence_cursor, "DRAG_MS", 40)
    monkeypatch.setattr(presence_cursor, "TICK_MS", 2)


def run(
    action="click", *, backend=None, bridge=None, observation=HARMLESS, drag_to=None, to=(800.0, 600.0), drag_observation=None
):
    backend = backend or FakeBackend()
    bridge = bridge or FakeBridge()
    extra = {} if drag_observation is None else {"drag_observation_dep": drag_observation}
    result = presence_cursor.takeover(
        action,
        to,
        drag_to=drag_to,
        bridge_dep=bridge,
        backend_dep=backend,
        dry_run=False,
        observation_dep=observation,
        **extra,
    )
    return result, backend, bridge


# ------------------------------------------------------------------ refusals
def test_refuses_secure_desktop_without_moving_the_pointer():
    result, backend, bridge = run(observation=policy.Observation(secure_desktop=True, window_title="User Account Control"))
    assert result.report.outcome == policy.OUTCOME_REFUSED
    assert "permission" in result.report.sentence.lower()
    assert backend.moves == 0, "a refusal must not move the person's pointer"
    assert bridge.said, "the person is told why, in the bubble"


def test_refuses_a_password_field():
    obs = policy.Observation(
        window_title="Sign in to your account",
        process="chrome.exe",
        uia_available=True,
        focused_is_password=True,
        focused_name="Password",
    )
    refusal = policy.refusal_for(obs)
    assert refusal is not None and refusal.reason == policy.REASON_CREDENTIAL_FIELD
    assert "password" in refusal.sentence.lower()


def test_refuses_a_credential_by_name_even_when_the_tree_cannot_say():
    obs = policy.Observation(window_title="Windows Security", process="explorer.exe", focused_is_password=None)
    refusal = policy.refusal_for(obs)
    assert refusal is not None and refusal.reason == policy.REASON_CREDENTIAL_FIELD


def test_refuses_a_terminal_with_a_destructive_command_typed():
    obs = policy.Observation(
        window_title="Windows PowerShell",
        process="windowsterminal.exe",
        terminal=True,
        terminal_text="PS C:\\Users\\rishi> git reset --hard origin/main",
    )
    refusal = policy.refusal_for(obs)
    assert refusal is not None and refusal.reason == policy.REASON_TERMINAL_DESTRUCTIVE
    assert "destructive" in refusal.sentence.lower()


def test_refuses_a_terminal_it_cannot_read():
    obs = policy.Observation(window_title="Command Prompt", process="cmd.exe", terminal=True, terminal_text=None)
    refusal = policy.refusal_for(obs)
    assert refusal is not None and refusal.reason == policy.REASON_TERMINAL_DESTRUCTIVE
    assert "can't read" in refusal.sentence.lower()


def test_a_harmless_terminal_is_allowed():
    obs = policy.Observation(
        window_title="Windows Terminal",
        process="windowsterminal.exe",
        terminal=True,
        terminal_text="PS C:\\Users\\rishi> ls",
    )
    assert policy.refusal_for(obs) is None


def test_refuses_when_nothing_can_be_named_back():
    assert policy.refusal_for(policy.Observation(window_title="", focused_name="")) is not None


def test_destructive_matching_is_case_insensitive():
    assert policy.destructive_command("RM -RF /tmp/x") == "rm -rf"
    assert policy.destructive_command("echo hello") is None


# -------------------------------------------------------------------- the path
def test_travel_starts_and_ends_exactly_on_its_endpoints():
    path = policy.travel((0.0, 0.0), (100.0, 50.0), 400)
    assert path.at(0) == pytest.approx((0.0, 0.0))
    assert path.at(400) == pytest.approx((100.0, 50.0))
    assert path.at(9_999) == pytest.approx((100.0, 50.0))
    midpoint = path.at(200)
    assert 0 < midpoint[0] < 100


def test_easing_matches_the_renderer_contract():
    # gateway/static/presence/app.js implements the same curve; a drift here
    # leaves the character trailing its own hotspot.
    assert policy.ease_in_out_cubic(0.0) == 0.0
    assert policy.ease_in_out_cubic(0.5) == pytest.approx(0.5)
    assert policy.ease_in_out_cubic(1.0) == pytest.approx(1.0)
    js = (__import__("pathlib").Path(__file__).parent.parent / "gateway" / "static" / "presence" / "app.js").read_text()
    assert "easeInOutCubic" in js
    for name in policy.EASINGS:
        assert name == "inout-cubic"
    assert "4 * t * t * t" in js


def test_home_point_matches_the_renderer_dock():
    # Measured on the live window: centroid (1809, 968) on a 1920x1080 display.
    x, y = policy.home_point({"bounds": {"x": 0, "y": 0, "w": 1920, "h": 1080}})
    assert (round(x), round(y)) == (1808, 968)


def test_a_point_off_every_display_is_refused():
    result, backend, _ = run()
    result, backend, bridge = None, None, None
    backend = FakeBackend()
    result = presence_cursor.takeover(
        "click",
        (99_999.0, 99_999.0),
        bridge_dep=FakeBridge(),
        backend_dep=backend,
        dry_run=False,
        observation_dep=HARMLESS,
    )
    assert result.report.outcome == policy.OUTCOME_REFUSED
    assert backend.moves == 0


# ------------------------------------------------------------------- behaviour
def test_a_click_moves_and_returns_the_pointer_and_leaves_no_button_down():
    start = (100, 100)
    backend = FakeBackend(position=start)
    bridge = FakeBridge()
    result, backend, bridge = run(backend=backend, bridge=bridge)
    assert result.report.outcome == policy.OUTCOME_DONE
    assert backend.position() == start, "the pointer must come back exactly where it was"
    assert_no_button_left_down(backend.events)
    assert bridge.cursors and bridge.cursors[0]["mode"] == "take"
    assert bridge.cursors[-1]["mode"] == "home"
    assert "back in the corner" in result.report.sentence


def assert_no_button_left_down(events):
    """The invariant that matters: every press is followed by a release."""
    pressed = False
    for kind, _ in events:
        if kind == "down":
            assert not pressed, "pressed a button while one was already down"
            pressed = True
        elif kind == "up":
            assert pressed, "released a button that was never pressed"
            pressed = False
    assert not pressed, "the takeover ended with a mouse button still down"


def test_escape_before_the_press_touches_no_button():
    backend = FakeBackend(position=(100, 100))
    backend.escape_after = 4  # during the travel leg, before anything is pressed
    result, backend, bridge = run("drag", backend=backend, bridge=FakeBridge(), drag_to=(1200.0, 500.0))
    assert result.report.outcome == policy.OUTCOME_INTERRUPTED
    assert [kind for kind, _ in backend.events].count("down") == 0
    assert "gave the pointer back" in result.report.sentence


def test_escape_mid_drag_releases_the_button_and_restores_the_pointer():
    start = (100, 100)
    backend = FakeBackend(position=start)
    backend.escape_after = 25  # past the 20-step travel leg: the drag is under way
    bridge = FakeBridge()
    result, backend, bridge = run("drag", backend=backend, bridge=bridge, drag_to=(1200.0, 500.0))
    assert result.report.outcome == policy.OUTCOME_INTERRUPTED
    assert result.extra["interrupted_by"] == "you pressed Esc"
    kinds = [kind for kind, _ in backend.events]
    assert "down" in kinds, "the drag really was under way when Esc landed"
    assert_no_button_left_down(backend.events)
    assert backend.position() == start
    assert "gave the pointer back" in result.report.sentence


def test_the_persons_own_mouse_movement_interrupts_mid_drag():
    start = (100, 100)
    backend = FakeBackend(position=start)
    backend.drift_after = 3
    result, backend, bridge = run("drag", backend=backend, bridge=FakeBridge(), drag_to=(1200.0, 500.0))
    assert result.report.outcome == policy.OUTCOME_INTERRUPTED
    assert result.extra["interrupted_by"] == "you moved the mouse"
    assert_no_button_left_down(backend.events)


def test_a_drag_that_completes_reports_what_it_did():
    backend = FakeBackend(position=(100, 100))
    result, backend, bridge = run("drag", backend=backend, bridge=FakeBridge(), drag_to=(1200.0, 500.0))
    assert result.report.outcome == policy.OUTCOME_DONE
    assert "Dragged" in result.report.sentence
    assert result.report.changes, "a drag says what changed, even when it is 'nothing I can see'"


def test_real_input_disabled_means_nothing_happens():
    backend = FakeBackend()
    result = presence_cursor.takeover(
        "click",
        (800.0, 600.0),
        bridge_dep=FakeBridge(),
        backend_dep=backend,
        observation_dep=HARMLESS,
    )
    assert result.report.outcome == policy.OUTCOME_FAILED
    assert backend.moves == 0


def test_the_hold_watchdog_releases_a_stuck_button():
    backend = FakeBackend()
    hold = presence_cursor._Hold(backend)
    hold.press("left")
    assert hold.held
    assert hold.release() is True
    assert not hold.held
    assert backend.events[-1][0] == "up"


# ------------------------------------------------------------------- the routes
@pytest.fixture()
def overlay_client():
    reset_presence_bridge()
    app = FastAPI()
    app.include_router(routes_presence_overlay.router)
    yield TestClient(app)
    reset_presence_bridge()


def test_cursor_route_accepts_a_leg_and_rejects_rubbish(overlay_client):
    ok = overlay_client.post(
        "/api/presence/cursor",
        json={"mode": "take", "from": [10, 20], "to": [300, 400], "duration_ms": 420, "radius": 18},
    )
    assert ok.status_code == 200
    body = ok.json()
    assert body["cursor"]["mode"] == "take"
    assert body["cursor"]["c1"], "the bridge owns the curve, so the renderer cannot drift from it"

    assert overlay_client.post("/api/presence/cursor", json={"mode": "take", "from": [1], "to": [2, 3]}).status_code == 400
    assert overlay_client.post("/api/presence/cursor", json={"mode": "sideways", "from": [1, 2], "to": [3, 4]}).status_code == 400
    assert overlay_client.post("/api/presence/cursor", json={"mode": "take", "from": ["a", "b"], "to": [3, 4]}).status_code == 400


def test_cursor_route_can_stand_down(overlay_client):
    overlay_client.post("/api/presence/cursor", json={"mode": "take", "from": [1, 2], "to": [3, 4]})
    off = overlay_client.post("/api/presence/cursor", json={"mode": "off"})
    assert off.status_code == 200
    assert off.json()["cursor"] is None


def test_frame_stats_are_kept_one_leg_at_a_time(overlay_client):
    post = overlay_client.post
    first = post("/api/presence/frames", json={"leg": "take", "frames": 26, "worst_gap_ms": 21.5, "elapsed_ms": 430})
    assert first.status_code == 200
    assert first.json()["last"]["worst_gap_ms"] == 21.5
    post("/api/presence/frames", json={"leg": "home", "frames": 22, "worst_gap_ms": 17.0, "elapsed_ms": 380})
    latest = overlay_client.get("/api/presence/frames").json()["last"]
    assert latest["leg"] == "home", "only the newest leg is kept"
    assert post("/api/presence/frames", json={"leg": "take", "frames": "many"}).status_code == 400


# ------------------------------------------------- the person's hand, really
class BlindWatcher:
    """A watcher that never trips, so the engine's own hand check is under test."""

    tolerance = 6
    steps = 0

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def expect(self, x, y) -> None:
        self.steps += 1

    def tripped(self):
        return None


def test_a_hand_between_steps_stops_the_walk_even_when_the_watcher_is_blind():
    # The 8 ms watcher can sample either side of a fast move, and our own next
    # step overwrites the pointer: the read before every step is what makes the
    # person's hand win reliably.
    backend = FakeBackend(position=(100, 100))
    backend.drift_after = 25
    result = presence_cursor.takeover(
        "drag",
        (800.0, 600.0),
        drag_to=(1200.0, 500.0),
        bridge_dep=FakeBridge(),
        backend_dep=backend,
        dry_run=False,
        interrupt_dep=BlindWatcher(),
        observation_dep=HARMLESS,
    )
    assert result.report.outcome == policy.OUTCOME_INTERRUPTED
    assert result.extra["interrupted_by"] == "you moved the mouse"
    assert_no_button_left_down(backend.events)


def test_the_hold_watchdog_taking_the_button_back_stops_the_drag(monkeypatch):
    class StolenHold(presence_cursor._Hold):
        @property
        def held(self) -> bool:
            return False

    monkeypatch.setattr(presence_cursor, "_hold_for", lambda backend: StolenHold(backend))
    backend = FakeBackend(position=(100, 100))
    result, backend, _ = run("drag", backend=backend, bridge=FakeBridge(), drag_to=(1200.0, 500.0))
    assert result.report.outcome == policy.OUTCOME_INTERRUPTED
    assert "busy" in result.report.sentence
    assert_no_button_left_down(backend.events)


def test_a_pointer_that_never_reaches_the_target_is_not_pressed():
    class LazyBackend(FakeBackend):
        def position(self):
            x, y = self._position
            return (x + 5, y + 5)

    backend = LazyBackend(position=(100, 100))
    result, backend, _ = run(backend=backend, bridge=FakeBridge())
    assert result.report.outcome == policy.OUTCOME_INTERRUPTED
    assert "reach that spot" in result.report.sentence
    assert [kind for kind, _ in backend.events].count("down") == 0, "no press without the pointer on target"


def test_the_watcher_accepts_a_step_it_commanded_a_moment_ago():
    class Still:
        pos = (0, 0)

        def position(self):
            return self.pos

        def escape_pressed(self):
            return False

    watcher = presence_cursor.Interrupt(Still(), tick_ms=2)
    watcher.expect(100, 100)
    watcher.expect(108, 100)
    watcher.expect(116, 100)
    assert watcher._ours((100, 100)), "a step behind is still our own motion"
    assert not watcher._ours((400, 400))


# ------------------------------------------------ the window under the point
def test_a_terminal_under_the_point_is_refused_even_when_another_app_has_focus():
    obs = policy.Observation(
        window_title="notes.txt - Notepad",
        process="notepad.exe",
        class_name="Notepad",
        focused_name="Text editor",
        point_title="Scratch Terminal",
        point_process="WindowsTerminal.exe",
        point_class="CASCADIA_HOSTING_WINDOW_CLASS",
        terminal_text="PS C:/Users/rishi> git reset --hard origin/main",
    )
    refusal = policy.refusal_for(obs)
    assert refusal is not None and refusal.reason == policy.REASON_TERMINAL_DESTRUCTIVE


def test_the_window_under_the_point_can_name_the_target():
    obs = policy.Observation(window_title="", focused_name="", point_title="Scratch Pad 7", point_process="python.exe")
    assert obs.named_target() == "Scratch Pad 7"
    assert policy.refusal_for(obs) is None


def test_a_secure_process_under_the_point_is_refused():
    obs = policy.Observation(
        window_title="notes.txt - Notepad",
        process="notepad.exe",
        focused_name="Text editor",
        point_process="LogonUI.exe",
    )
    refusal = policy.refusal_for(obs)
    assert refusal is not None and refusal.reason == policy.REASON_SECURE_DESKTOP


# ------------------------------------------------------- reading a terminal
class _TextRange:
    def __init__(self, text):
        self.text = text

    def GetText(self, limit=-1):  # noqa: N802 - the COM method's real name
        return self.text


class _TextPattern:
    def __init__(self, text):
        self.DocumentRange = _TextRange(text)


def test_the_terminal_text_is_read_from_the_text_pattern():
    text = presence_cursor._terminal_text(object(), pattern_of=lambda element: _TextPattern("PS> git reset --hard"))
    assert text == "PS> git reset --hard"
    assert policy.destructive_command(text) == "git reset --hard"


def test_a_terminal_that_was_read_and_is_empty_is_allowed():
    assert presence_cursor._terminal_text(object(), pattern_of=lambda element: _TextPattern("")) == ""
    obs = policy.Observation(window_title="Command Prompt", process="cmd.exe", terminal=True, terminal_text="")
    assert policy.refusal_for(obs) is None


def test_an_unreadable_terminal_still_fails_closed():
    assert presence_cursor._terminal_text(None) is None
    assert presence_cursor._terminal_text(object(), pattern_of=lambda element: None) is None

    def boom(element):
        raise RuntimeError("no pattern")

    assert presence_cursor._terminal_text(object(), pattern_of=boom) is None


def test_an_interrupted_walk_leaves_the_pointer_where_the_person_put_it():
    backend = FakeBackend(position=(100, 100))
    backend.drift_after = 25
    result = presence_cursor.takeover(
        "drag",
        (800.0, 600.0),
        drag_to=(1200.0, 500.0),
        bridge_dep=FakeBridge(),
        backend_dep=backend,
        dry_run=False,
        interrupt_dep=BlindWatcher(),
        observation_dep=HARMLESS,
    )
    assert result.report.outcome == policy.OUTCOME_INTERRUPTED
    assert backend.position() != (100, 100), "the person's own move must not be undone"
    assert result.pointer_returned is None, "nothing was put back, so nothing is claimed"


# --------------------------------------------------------- the parachute (O1)
def test_no_press_without_a_parachute(monkeypatch):
    # If the guard cannot be armed, the takeover must refuse in a plain
    # sentence rather than press: no press without something that can let go.
    monkeypatch.setattr(presence_cursor, "_arm_guard", lambda: None)
    result, backend, bridge = run()
    assert result.report.outcome == policy.OUTCOME_REFUSED
    assert result.extra["refusal"]["reason"] == policy.REASON_NO_PARACHUTE
    assert "couldn't start the little process" in result.report.sentence
    assert backend.moves == 0, "arming is refused before the pointer moves"
    assert "down" not in [kind for kind, _ in backend.events]


def test_the_parachute_is_told_about_the_press_before_the_button_goes_down(monkeypatch):
    # The ordering is the whole guarantee: a kill between the record and the
    # press costs one spurious mouse-up, a kill after the press with nothing
    # recorded costs a button down for good.
    log: list = []
    backend = FakeBackend(position=(100, 100))
    backend.log = log
    monkeypatch.setattr(presence_cursor, "_arm_guard", lambda: FakeGuard(log))
    result, backend, _ = run(backend=backend)
    assert result.report.outcome == policy.OUTCOME_DONE
    pressed = log.index("guard:press left")
    down = log.index("backend:down")
    assert pressed < down, "the guard learns of the press before it lands"
    assert log.index("backend:up") < log.index("guard:up"), "and of the release only after it landed"


def test_a_guard_that_dies_mid_action_stops_the_next_press(monkeypatch):
    class DyingGuard(FakeGuard):
        def press(self, button: str = "left") -> None:
            if self.writes:
                self.alive = False
            super().press(button)

    monkeypatch.setattr(presence_cursor, "_arm_guard", lambda: DyingGuard())
    backend = FakeBackend(position=(100, 100))
    result, backend, _ = run("double_click", backend=backend)
    assert result.report.outcome == policy.OUTCOME_REFUSED
    assert result.extra["refusal"]["reason"] == policy.REASON_NO_PARACHUTE
    assert [kind for kind, _ in backend.events].count("down") == 1, "the second press never went out"
    assert_no_button_left_down(backend.events)


def test_one_guard_per_takeover_and_it_is_disarmed_afterwards(fake_guard):
    result, _, _ = run()
    assert result.report.outcome == policy.OUTCOME_DONE
    assert len(fake_guard) == 1, "never a resident process, never pooled"
    assert fake_guard[0].disarmed, "an armed guard left behind is an orphan"
    assert fake_guard[0].writes[-1] == "exit"


def test_a_refused_takeover_arms_no_parachute(fake_guard):
    # A normal run arms exactly one; a refusal arms none, because it refuses
    # before it touches anything.
    run()
    assert len(fake_guard) == 1
    run(observation=policy.Observation(secure_desktop=True, window_title="User Account Control"))
    assert len(fake_guard) == 1, "a refusal happens before anything is spawned"


# ----------------------------------------------------------- one at a time (O2)
class _BusyLock:
    scope = "Global"

    def acquire(self) -> bool:
        return False

    def release(self) -> None:
        raise AssertionError("a lock that was never taken is never released")


def test_a_second_takeover_refuses_instead_of_crossing(monkeypatch):
    monkeypatch.setattr(presence_cursor, "_takeover_lock", lambda: _BusyLock())
    result, backend, bridge = run("drag", drag_to=(1200.0, 500.0))
    assert result.report.outcome == policy.OUTCOME_REFUSED
    assert result.extra["refusal"]["reason"] == policy.REASON_POINTER_BUSY
    assert "someone else is using it" in result.report.sentence
    assert "you moved the mouse" not in result.report.sentence, "the loser does not blame a hand that never moved"
    assert backend.moves == 0
    assert bridge.said, "the person is told, in the bubble"


def test_the_start_point_is_read_only_after_the_lock_is_held(monkeypatch):
    # The old crossing put the pointer back to a start it read while the other
    # takeover was already moving it; the lock must come first.
    log: list = []
    backend = FakeBackend(position=(100, 100))
    backend.log = log

    class CountingLock:
        scope = "Global"

        def acquire(self) -> bool:
            log.append("lock:acquire")
            return True

        def release(self) -> None:
            log.append("lock:release")

    monkeypatch.setattr(presence_cursor, "_takeover_lock", lambda: CountingLock())
    run(backend=backend)
    assert log[0] == "lock:acquire"
    first_read = log.index("backend:position")
    assert log.index("lock:acquire") < first_read
    assert log.index("lock:release") > first_read


# ---------------------------------------------------- an elevated target (O3)
def test_an_elevated_window_under_the_point_is_refused():
    obs = policy.Observation(
        window_title="notes.txt - Notepad",
        process="notepad.exe",
        focused_name="Text editor",
        point_title="Task Manager",
        point_process="Taskmgr.exe",
        point_elevated=True,
    )
    refusal = policy.refusal_for(obs)
    assert refusal is not None and refusal.reason == policy.REASON_ELEVATED_TARGET
    assert "administrator" in refusal.sentence.lower()


def test_an_elevated_target_is_refused_before_the_pointer_moves():
    obs = policy.Observation(
        window_title="Scratch Pad", focused_name="Scratch Pad", point_process="Taskmgr.exe", point_elevated=True
    )
    result, backend, _ = run(observation=obs)
    assert result.report.outcome == policy.OUTCOME_REFUSED, "a click UIPI would drop is not a click"
    assert backend.moves == 0
    assert "administrator" in result.report.sentence.lower()


def test_an_unelevated_target_is_still_clicked():
    obs = policy.Observation(
        window_title="Scratch Pad", focused_name="Scratch Pad", point_process="notepad.exe", point_elevated=False
    )
    result, _, _ = run(observation=obs)
    assert result.report.outcome == policy.OUTCOME_DONE


# ------------------------------------------------------- the drop point (O5)
FORBIDDEN_END = policy.Observation(
    window_title="notes.txt - Notepad",
    process="notepad.exe",
    class_name="Notepad",
    focused_name="Text editor",
    terminal=False,
    point_title="Scratch Terminal",
    point_process="WindowsTerminal.exe",
    point_class="CASCADIA_HOSTING_WINDOW_CLASS",
    terminal_text="PS C:/Users/rishi> git reset --hard origin/main",
)


def test_a_drag_that_ends_on_a_forbidden_target_is_refused_before_pressing():
    result, backend, _ = run("drag", drag_to=(1200.0, 500.0), drag_observation=FORBIDDEN_END)
    assert result.report.outcome == policy.OUTCOME_REFUSED
    assert result.extra["refusal"]["reason"] == policy.REASON_TERMINAL_DESTRUCTIVE
    assert [kind for kind, _ in backend.events].count("down") == 0, "no button is pressed for a drop we refuse"
    assert backend.moves == 0


def test_a_drag_that_ends_off_every_display_is_refused():
    result, backend, _ = run("drag", drag_to=(99_999.0, 99_999.0))
    assert result.report.outcome == policy.OUTCOME_REFUSED
    assert result.extra["refusal"]["reason"] == policy.REASON_OUT_OF_BOUNDS
    assert backend.moves == 0


def test_a_drag_to_a_harmless_place_still_runs():
    result, _, _ = run("drag", drag_to=(1200.0, 500.0), drag_observation=HARMLESS)
    assert result.report.outcome == policy.OUTCOME_DONE
    assert "Dragged" in result.report.sentence
