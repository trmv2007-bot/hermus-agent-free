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

    def position(self) -> tuple[int, int]:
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

    def up(self, button: str = "left") -> None:
        self.events.append(("up", button))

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


@pytest.fixture(autouse=True)
def fast_travel(monkeypatch):
    """Two tuning constants, so the suite does not wait a second per leg."""
    monkeypatch.setattr(policy, "TRAVEL_MS", 40)
    monkeypatch.setattr(policy, "RETURN_MS", 30)
    monkeypatch.setattr(presence_cursor, "DRAG_MS", 40)
    monkeypatch.setattr(presence_cursor, "TICK_MS", 2)


def run(action="click", *, backend=None, bridge=None, observation=HARMLESS, drag_to=None):
    backend = backend or FakeBackend()
    bridge = bridge or FakeBridge()
    result = presence_cursor.takeover(
        action,
        (800.0, 600.0),
        drag_to=drag_to,
        bridge_dep=bridge,
        backend_dep=backend,
        dry_run=False,
        observation_dep=observation,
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
