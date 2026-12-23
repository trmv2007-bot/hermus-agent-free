"""Regression pins for two real-run computer bugs found live (2026-12-23):

1. Replanner crash: ``PlanNode(..., terminal=True)`` — PlanNode has no such
   field. Dry-run never replanned, so it slipped through until a real run.
2. ``duplicate state name(s): OPEN_APP_1`` — when the first step failed, the
   agent put the failed step in BOTH plan_so_far and remaining_plan (the
   ``past_plan or list(plan)`` fallback fired on the empty list), so the
   rebuilt graph contained the same state twice and the state machine
   refused to run.

Also pins the fallback planner gap: "open notepad and type hello" must emit
BOTH steps (previously only the open step was planned — unquoted "type X"
never matched).
"""

from __future__ import annotations

from unittest.mock import MagicMock

from core.computer.planner import ComputerPlanner
from core.computer.replanner import AdaptiveReplanner, ReplanContext
from core.computer.state_machine import VisualStateMachine


def _replan(plan_so_far, remaining_plan):
    replanner = AdaptiveReplanner()
    ctx = ReplanContext(
        original_task="open notepad and type hello from rover",
        current_state="OPEN_APP_1",
        expected_state="Notepad",
        observed_state={"active_application": None, "active_window": "Explorer"},
        world_state=MagicMock(),
        plan_so_far=list(plan_so_far),
        remaining_plan=list(remaining_plan),
        failure_reason="state OPEN_APP_1 failed",
    )
    return replanner.replan(ctx)


OPEN_STEP = {"name": "OPEN_APP_1", "action": {"kind": "open_application", "name": "notepad"}}
TYPE_STEP = {"name": "TYPE_TEXT_2", "action": {"kind": "type_text", "text": "hello from rover"}}


def test_replan_after_first_step_failure_has_no_duplicate_states():
    graph, _deltas = _replan(plan_so_far=[OPEN_STEP], remaining_plan=[TYPE_STEP])
    assert graph is not None
    states = VisualStateMachine.plan_to_states(graph.to_plan())
    names = [s.name for s in states]
    assert len(names) == len(set(names)), names
    assert "OPEN_APP_1" in names
    assert "TYPE_TEXT_2" in names


def test_replan_survives_caller_handing_failed_step_in_both_lists():
    # Defence in depth: even if a caller repeats the bug, the rebuilt graph
    # must not contain duplicate state names.
    graph, _deltas = _replan(plan_so_far=[OPEN_STEP], remaining_plan=[OPEN_STEP, TYPE_STEP])
    assert graph is not None
    names = [n.name for n in graph.nodes]
    assert names.count("OPEN_APP_1") == 1, names


def test_replan_never_replaces_type_step_with_vision_observe():
    # Live failure 2026-12-23: TYPE_TEXT_2 failed (acknowledgement refusal),
    # replanning REPLACED it with REFRESH_TARGET_OBSERVATION (wait_until
    # "observe") which dies instantly with no vision model configured — the
    # typing never happened. Target-update replans must INSERT (focus,
    # then retry the original step), never replace the failed step.
    replanner = AdaptiveReplanner()
    ctx = ReplanContext(
        original_task="open notepad and type hello from rover",
        current_state="TYPE_TEXT_2",
        expected_state="The text hello from rover is visible in the focused field",
        observed_state={"active_application": None, "active_window": "Explorer"},
        world_state=MagicMock(),
        plan_so_far=[OPEN_STEP, TYPE_STEP],
        remaining_plan=[],
        failure_reason="state TYPE_TEXT_2 failed",
    )
    graph, deltas = replanner.replan(ctx)
    assert graph is not None, deltas
    names = [n.name for n in graph.nodes]
    assert "TYPE_TEXT_2" in names, names
    type_node = next(n for n in graph.nodes if n.name == "TYPE_TEXT_2")
    assert (type_node.action or {}).get("kind") == "type_text"
    assert (type_node.action or {}).get("text") == "hello from rover"


def test_replan_acknowledgement_refusal_is_no_replan():
    # A type_text refusal that names its own remedy ("accept that, by name")
    # must surface the acknowledgement, not loop through replans that
    # eventually replace the real step with a vision-only observe step.
    replanner = AdaptiveReplanner()
    ctx = ReplanContext(
        original_task="open notepad and type hello from rover",
        current_state="TYPE_TEXT_2",
        expected_state="The text hello from rover is visible in the focused field",
        observed_state={"active_application": None, "active_window": "Explorer"},
        world_state=MagicMock(),
        plan_so_far=[OPEN_STEP, TYPE_STEP],
        remaining_plan=[],
        failure_reason=(
            "action: type_text on the live desktop cannot be undone. It runs "
            "only after you accept that, by name, for this one action."
        ),
    )
    graph, deltas = replanner.replan(ctx)
    assert graph is None, graph
    assert deltas == []


def test_fallback_planner_emits_open_and_type_steps():
    planner = ComputerPlanner()
    graph = planner._fallback_graph("open notepad and type hello from rover", None)
    kinds = [(n.action or {}).get("kind") for n in graph.nodes]
    assert kinds == ["open_application", "type_text"], kinds
    assert graph.nodes[1].action["text"] == "hello from rover"
    # on_success chain must end at SUCCESS, never point at itself.
    assert graph.nodes[-1].on_success == "SUCCESS"
    assert all(n.on_success != n.name for n in graph.nodes)


def test_fallback_planner_bare_type_short_text():
    planner = ComputerPlanner()
    graph = planner._fallback_graph("open notepad and type hello", None)
    texts = [(n.action or {}).get("text") for n in graph.nodes if (n.action or {}).get("kind") == "type_text"]
    assert texts == ["hello"], texts


def test_fallback_planner_quoted_type_still_works():
    planner = ComputerPlanner()
    graph = planner._fallback_graph('open notepad and type "hello world"', None)
    texts = [(n.action or {}).get("text") for n in graph.nodes if (n.action or {}).get("kind") == "type_text"]
    assert texts == ["hello world"], texts


# --- verifier gating (no vision model) -------------------------------------
# Live failure 2026-12-23: open_application succeeded but the window had not
# rendered when BEFORE/AFTER were captured (diff ~0), pixel-only verification
# hard-failed, and the LLM repair engine invented a "click the desktop" step
# that could never run. Pixel change must not gate an otherwise-executed
# action; no-change still must.

from core.computer.verifier import ScreenVerifier


def _solid_frame(value: int):
    # Recorder frames carry raw PNG bytes in "data" (encoding="png"); the
    # verifier's decode_frame expects exactly that, not base64.
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (value, value, value)).save(buf, format="PNG")
    return {"data": buf.getvalue(), "encoding": "png"}


def test_pixel_change_proceeds_unverified_without_vision_model():
    verifier = ScreenVerifier()  # no vision model
    before = _solid_frame(10)
    after = _solid_frame(240)
    result = verifier.verify(before, after, "The notepad application window is visible")
    assert result["ok"] is True, result
    assert result["matched"] is False  # semantic goal NOT proven
    assert result["verified"] is False
    assert result["changed"] is True


def test_no_pixel_change_still_fails_without_vision_model():
    verifier = ScreenVerifier()
    frame = _solid_frame(128)
    result = verifier.verify(frame, frame, "window visible")
    assert result["ok"] is False, result
    assert result["changed"] is False


def test_vision_model_match_still_gates():
    verifier = ScreenVerifier(vision_model=lambda frame, expected: {"matched": True, "detail": "ok", "confidence": 0.9})
    result = verifier.verify(_solid_frame(10), _solid_frame(240), "window visible")
    assert result["ok"] is True and result["matched"] is True


def test_vision_model_mismatch_still_fails_even_with_pixel_change():
    verifier = ScreenVerifier(vision_model=lambda frame, expected: {"matched": False, "detail": "not there"})
    result = verifier.verify(_solid_frame(10), _solid_frame(240), "window visible")
    assert result["ok"] is False and result["matched"] is False


# --- frame provider wiring ---------------------------------------------------
# Live failure: controller.frame_provider was never set by ComputerAgent, so
# click_target died with "no frame provider configured for the controller".

from core.computer.computer_agent import ComputerAgent
from core.computer.controller import ComputerActionController
from core.computer.recorder import ScreenRecorder


def test_agent_wires_frame_provider_into_controller():
    controller = ComputerActionController()
    assert controller.frame_provider is None
    recorder = ScreenRecorder()
    agent = ComputerAgent(controller=controller, recorder=recorder)
    assert controller.frame_provider is not None
    frame = controller.frame_provider()
    assert frame is not None and isinstance(frame, dict)


# --- open_application settle wait --------------------------------------------
# Live failure 2026-12-23: launching Notepad succeeded but the window had not
# rendered/focused when AFTER was captured (diff 0.0006 at 0.2s, 0.0024 at
# 3.2s vs threshold 0.02), so verification hard-failed a working launch and
# the state machine retried open_application 3x. The controller must poll
# the foreground until the launched window owns it (bounded), on real
# backends only — never on dry-run.

from core.computer.controller import ComputerActionController
from core.computer.window_manager import WindowBackend


class FakeWindowBackend(WindowBackend):
    name = "fake"

    def __init__(self, appear_after: int = 2):
        self.calls = 0
        self.appear_after = appear_after

    def open_application(self, name, path=None):
        self.calls = 0
        return {"ok": True, "name": name, "dry_run": False}

    def foreground(self):
        if self.calls >= self.appear_after:
            return {"ok": True, "title": f"{self._want} - Notepad", "pid": 4242}
        return {"ok": True, "title": "Explorer", "pid": 1111}

    def focus_window(self, name):
        return {"ok": True}

    def list_windows(self):
        # Controller now polls the window LIST (a launched window is visible
        # there long before it owns the foreground on this machine).
        self.calls += 1
        titles = [f"{self._want} - Notepad"] if self.calls >= self.appear_after else ["Explorer"]
        return {"ok": True, "windows": titles}

    def close_application(self, name):
        return {"ok": True}


def test_open_application_waits_for_foreground_and_records_pid():
    from core.computer.mouse import DryRunMouse
    from core.computer.keyboard import DryRunKeyboard

    backend = FakeWindowBackend(appear_after=3)
    backend._want = "notepad"
    controller = ComputerActionController(
        mouse=DryRunMouse(), keyboard=DryRunKeyboard(), window_manager=backend
    )
    result = controller.open_application("notepad")
    assert result.get("ok") is True, result
    assert controller.expected_window.get("pid") == 4242, controller.expected_window
    assert backend.calls >= 3


def test_open_application_dry_run_never_polls():
    from core.computer.mouse import DryRunMouse
    from core.computer.keyboard import DryRunKeyboard
    from core.computer.window_manager import DryRunWindowBackend

    backend = DryRunWindowBackend()
    controller = ComputerActionController(
        mouse=DryRunMouse(), keyboard=DryRunKeyboard(), window_manager=backend
    )
    result = controller.open_application("notepad")
    assert result.get("ok") is True, result
    assert controller.expected_window.get("name") == "notepad"


# --- open_application window-evidence verification ---------------------------
# Live failure 2026-12-23 (3rd run): the settle poll only checked the
# FOREGROUND window. On this machine a freshly launched Notepad never became
# foreground within 3s (12 identical Untitled windows accumulated), so every
# attempt timed out, pixel-diff stayed ~0.0003, and the task failed 3/3 while
# Notepad sat open on screen. The poll must match the window LIST, and the
# state machine must accept the controller's window evidence for
# open_application instead of re-judging mean pixel diff.

from core.computer.state_machine import VisualStateMachine


def test_open_application_accepts_window_evidence_over_pixel_diff():
    machine = VisualStateMachine()
    executed = {
        "ok": True,
        "action": "open_application",
        "args": {"name": "notepad"},
        "detail": "Open application notepad",
    }
    # Identical frames (diff 0) must NOT fail a launch the window list proved.
    result = machine._verify_action(object(), object(), "The notepad application window is visible", executed)
    assert result["ok"] is True, result
    assert result.get("window_evidence") is True


def test_open_application_failure_still_fails():
    machine = VisualStateMachine()
    executed = {"ok": False, "action": "open_application", "args": {"name": "notepad"}, "error": "boom"}
    result = machine._verify_action(object(), object(), "window visible", executed)
    assert result["ok"] is False, result


def test_open_application_poll_matches_window_list_not_only_foreground():
    from core.computer.mouse import DryRunMouse
    from core.computer.keyboard import DryRunKeyboard

    class ListedBackend(WindowBackend):
        name = "fake"

        def __init__(self):
            self.polls = 0

        def open_application(self, name, path=None):
            return {"ok": True, "name": name, "dry_run": False}

        def list_windows(self):
            self.polls += 1
            titles = ["Untitled - Notepad"] if self.polls >= 2 else ["Explorer"]
            return {"ok": True, "windows": titles, "dry_run": False}

        def foreground(self):
            return {"ok": True, "title": "Explorer", "pid": 1111}

        def focus_window(self, name):
            return {"ok": True}

        def close_application(self, name):
            return {"ok": True}

    backend = ListedBackend()
    controller = ComputerActionController(
        mouse=DryRunMouse(), keyboard=DryRunKeyboard(), window_manager=backend
    )
    result = controller.open_application("notepad")
    assert result.get("ok") is True, result
    assert controller.expected_window.get("title") == "Untitled - Notepad", controller.expected_window
    assert backend.polls >= 2


# --- focus-activate + acknowledgement ordering -------------------------------
# Live failure 2026-12-23 (final run): open_application ok, then type_text
# attempt 1 consumed the accepted "type" acknowledgement in _gate and was
# then refused by _focus_evidence (foreground was Chromium, not the just-
# launched Notepad); attempts 2/3 demanded a fresh ack and burned out, so
# the text never landed. Two fixes pinned here:
#  * _perform checks focus evidence BEFORE the gate, so a focus refusal
#    never spends the one-shot acknowledgement.
#  * _focus_evidence activates the declared target window and re-reads
#    once when the target exists but is not foreground yet.

from core.computer.keyboard import KeyboardBackend
from core.computer.mouse import MouseBackend


class FakeKeyboard(KeyboardBackend):
    name = "fake"

    def __init__(self):
        self.typed = []

    def type_text(self, text, interval=0.0):
        self.typed.append(text)
        return {"ok": True, "dry_run": False}

    def press(self, key):
        return {"ok": True, "dry_run": False}

    def hotkey(self, *keys):
        return {"ok": True, "dry_run": False}


class FakeMouse(MouseBackend):
    name = "fake"

    def move_to(self, x, y):
        return {"ok": True, "dry_run": False}

    def click(self, x, y, button="left", clicks=1):
        return {"ok": True, "dry_run": False}

    def scroll(self, amount, x=None, y=None):
        return {"ok": True, "dry_run": False}


class FocusActivateBackend(WindowBackend):
    """Window exists in the list but is not foreground until activated."""

    name = "fake"

    def __init__(self):
        self.activated = False

    def open_application(self, name, path=None):
        return {"ok": True, "name": name, "dry_run": False}

    def list_windows(self):
        return {"ok": True, "windows": ["Untitled - Notepad", "rover - Chromium"]}

    def foreground(self):
        if self.activated:
            return {"ok": True, "title": "Untitled - Notepad", "pid": 4242}
        return {"ok": True, "title": "rover - Chromium", "pid": 1111}

    def focus_window(self, name):
        self.activated = True
        return {"ok": True, "name": name, "dry_run": False}

    def close_application(self, name):
        return {"ok": True}


def _accepted_type_store(text: str = "hello from rover"):
    """Temp ack store with the one-shot 'type' ack already accepted."""
    import tempfile
    import pathlib

    from core.acknowledgement import AcknowledgementStore

    tmp = pathlib.Path(tempfile.mkdtemp())
    store = AcknowledgementStore(path=tmp / "acks.json")
    args = {"text": text, "interval": 0.0}
    req = store.request("computer_action", "type", args)
    accepted = store.accept(req["id"], req["phrase"])
    assert accepted["success"] is True, accepted
    return store


def test_type_text_activates_target_window_before_focus_check():
    # Focus-activate happens before the ack spend (order fix), so with the
    # ack pre-accepted the typing lands; without it the refusal must still
    # name the acknowledgement (not the focus) — proving the order.
    import core.acknowledgement as ack_mod

    backend = FocusActivateBackend()
    keyboard = FakeKeyboard()
    controller = ComputerActionController(mouse=FakeMouse(), keyboard=keyboard, window_manager=backend)
    controller.expected_window = {"name": "notepad", "pid": None, "title": "Untitled - Notepad"}

    store = _accepted_type_store()
    original = ack_mod.get_acknowledgements
    ack_mod.get_acknowledgements = lambda: store
    try:
        result = controller.type_text("hello from rover")
    finally:
        ack_mod.get_acknowledgements = original

    assert result.get("ok") is True, result
    assert keyboard.typed == ["hello from rover"], keyboard.typed
    assert backend.activated is True


def test_focus_refusal_does_not_spend_acknowledgement():
    # A window that can never be activated: type refuses on focus, and the
    # accepted one-shot ack must survive untouched for the next attempt.
    class NeverFocusBackend(FocusActivateBackend):
        def focus_window(self, name):
            return {"ok": False, "error": "cannot activate", "dry_run": False}

        def foreground(self):
            return {"ok": True, "title": "rover - Chromium", "pid": 1111}

    store = _accepted_type_store()
    args = {"text": "hello from rover", "interval": 0.0}

    backend = NeverFocusBackend()
    controller = ComputerActionController(mouse=FakeMouse(), keyboard=FakeKeyboard(), window_manager=backend)
    controller.expected_window = {"name": "notepad", "pid": None, "title": "Untitled - Notepad"}

    import core.acknowledgement as ack_mod

    original = ack_mod.get_acknowledgements
    ack_mod.get_acknowledgements = lambda: store
    try:
        result = controller.type_text("hello from rover")
    finally:
        ack_mod.get_acknowledgements = original

    assert result.get("ok") is False, result
    assert "foreground" in str(result.get("error") or result.get("detail") or "").lower() or result.get("focus"), result
    # The one-shot ack was NOT spent by the focus refusal.
    assert store.consume("computer_action", "type", args) is not None


# --- Windows foreground steal (background process) ---------------------------
# Live failure 2026-12-23 (final run): open ok, type refused 3/3 with
# "foreground window is 'rover - Chromium', not 'notepad'". pygetwindow's
# activate() silently no-ops from the background gateway process (Windows
# foreground lock) and even raises a bogus success error. The remedy is
# restore + activate + the attached-thread SetForegroundWindow sequence.

from unittest.mock import patch


def test_pygetwindow_focus_restores_activates_and_forces_foreground_on_windows():
    from core.computer.window_manager import PyGetWindowBackend

    class FakeGwWindow:
        title = "Untitled - Notepad"
        _h1128 = 12345

        def __init__(self):
            self.calls = []

        def restore(self):
            self.calls.append("restore")

        def activate(self):
            self.calls.append("activate")
            raise RuntimeError("Error code from Windows: 0 - The operation completed successfully.")

    win = FakeGwWindow()
    backend = PyGetWindowBackend.__new__(PyGetWindowBackend)
    backend._gw = type("GW", (), {"getAllWindows": staticmethod(lambda: [win])})()
    backend._error = None

    with patch("core.computer.window_manager.platform.system", return_value="Windows"), patch(
        "core.computer.window_manager._windows_force_foreground", return_value=True
    ) as forced:
        result = backend.focus_window("notepad")

    assert result["ok"] is True, result
    assert win.calls == ["restore", "activate"], win.calls
    forced.assert_called_once_with(12345)


def test_pygetwindow_focus_skips_force_off_windows():
    from core.computer.window_manager import PyGetWindowBackend

    class FakeGwWindow:
        title = "Untitled - Notepad"
        _h1128 = 12345

        def restore(self):
            pass

        def activate(self):
            pass

    win = FakeGwWindow()
    backend = PyGetWindowBackend.__new__(PyGetWindowBackend)
    backend._gw = type("GW", (), {"getAllWindows": staticmethod(lambda: [win])})()
    backend._error = None

    with patch("core.computer.window_manager.platform.system", return_value="Linux"), patch(
        "core.computer.window_manager._windows_force_foreground", return_value=True
    ) as forced:
        result = backend.focus_window("notepad")

    assert result["ok"] is True, result
    forced.assert_not_called()


def test_windows_force_foreground_noop_off_windows():
    from core.computer.window_manager import _windows_force_foreground

    with patch("core.computer.window_manager.platform.system", return_value="Linux"):
        assert _windows_force_foreground(12345) is False
    assert _windows_force_foreground(0) is False


# --- repair engine must not invent steps for no-visual-change ----------------
# Live failure: the LLM repair plan was a single "click_target desktop" step
# that could never execute (no vision grounding), and its failure killed a
# task whose original action had actually worked. With use_llm off by
# default, no-visual-change falls through to bounded retry.

# --- instant commands (Freefall pattern) --------------------------------------
# Simple one-step requests must not need a model call: "open notepad",
# "scroll down", "press ctrl+l" match a small grammar first and become
# ordinary plan nodes. Multi-clause tasks and tasky "type ..." still go to
# the planner. Browser-only shortcuts refuse outside a browser.

from core.computer import instant as _instant


def test_instant_open_notepad():
    plan = _instant.match_plan("open notepad")
    assert plan is not None
    assert plan.nodes[0]["action"] == {"kind": "open_application", "name": "notepad"}


def test_instant_scroll_and_pages():
    down = _instant.match_plan("scroll down")
    assert down is not None and down.nodes[0]["action"]["amount"] == 9
    pages = _instant.match_plan("scroll up 2 pages")
    assert pages is not None and pages.nodes[0]["action"]["amount"] == -60
    page_key = _instant.match_plan("page down")
    assert page_key is not None and page_key.nodes[0]["action"] == {"kind": "press_key", "key": "pagedown"}


def test_instant_press_and_hotkeys():
    assert _instant.match_plan("press ctrl+l").nodes[0]["action"] == {"kind": "hotkey", "keys": ["ctrl", "l"]}
    assert _instant.match_plan("press enter").nodes[0]["action"] == {"kind": "press_key", "key": "enter"}
    assert _instant.match_plan("zoom in").nodes[0]["action"] == {"kind": "hotkey", "keys": ["ctrl", "="]}
    assert _instant.match_plan("next tab").nodes[0]["action"] == {"kind": "hotkey", "keys": ["ctrl", "tab"]}
    assert _instant.match_plan("undo").nodes[0]["action"] == {"kind": "hotkey", "keys": ["ctrl", "z"]}


def test_instant_browser_only_shortcuts_gate_on_app():
    assert _instant.match_plan("reload", app="Google Chrome") is not None
    assert _instant.match_plan("reload", app="Notepad") is None
    assert _instant.match_plan("find", app="rover - Chromium") is not None
    assert _instant.match_plan("find", app="Untitled - Notepad") is None


def test_instant_type_rules():
    assert _instant.match_plan('type "quoted text"').nodes[0]["action"]["text"] == "quoted text"
    # Tasky unquoted type goes to the model, per Freefall.
    assert _instant.match_plan("type a reply to Anna") is None
    # Multi-clause tasks never match instant; the planner decomposes them.
    assert _instant.match_plan("open notepad and type hello from rover") is None


def test_instant_click_needs_pointer():
    assert _instant.match_plan("click") is None
    with_pointer = _instant.match_plan("click", pointer=(100.0, 200.0))
    assert with_pointer is not None
    assert with_pointer.nodes[0]["action"] == {"kind": "click", "x": 100.0, "y": 200.0}


def test_planner_uses_instant_before_model():
    planner = ComputerPlanner()
    graph = planner.plan_graph("open notepad")
    assert graph.source == "instant", graph.source
    assert graph.nodes[0].action["kind"] == "open_application"
    assert graph.nodes[0].name == "INSTANT_OPEN_1"


def test_is_browser_titles():
    assert _instant.is_browser("GitHub - Google Chrome") is True
    assert _instant.is_browser("Untitled - Notepad") is False
    assert _instant.is_browser(None) is False


# --- UIA element tables (Freefall elements.py pattern) ------------------------
# click_target used to depend entirely on a vision model. The UIA fast path
# matches named elements from the accessibility tree and re-reads the element
# right before acting; a moved/renamed/gone element refuses as stale instead
# of misclicking at old coordinates.

from core.computer import uia_elements


def _fake_table():
    table = uia_elements.ElementTable(window_title="Untitled - Notepad")
    table.elements = {
        1: uia_elements.ElementRecord(1, "WindowControl", "Untitled - Notepad", 26, 26, 812, 789),
        2: uia_elements.ElementRecord(2, "DocumentControl", "Text editor", 32, 101, 800, 676),
        3: uia_elements.ElementRecord(3, "ButtonControl", "File", 36, 68, 41, 32),
        4: uia_elements.ElementRecord(4, "ButtonControl", "Save", 500, 68, 60, 32),
        5: uia_elements.ElementRecord(5, "ButtonControl", "Save As", 500, 110, 70, 32),
        6: uia_elements.ElementRecord(6, "MenuItemControl", "Edit", 85, 68, 44, 32),
    }
    return table


def test_uia_find_candidates_exact_name_beats_substring():
    table = _fake_table()
    hits = uia_elements.find_candidates(table, "the Save button")
    assert hits and hits[0].name == "Save", [h.name for h in hits]


def test_uia_find_candidates_role_hint():
    table = _fake_table()
    hits = uia_elements.find_candidates(table, "File menu")
    names = [h.name for h in hits]
    assert "File" in names, names


def test_uia_table_lines_and_describe():
    table = _fake_table()
    lines = table.lines()
    assert any('#4 button "Save"' in ln for ln in lines), lines
    assert table.get(4).center == (530, 84)


def test_uia_recheck_stale_when_element_gone():
    table = _fake_table()
    with patch.object(uia_elements, "build_table_from_handle", return_value=_fake_table()):
        check = uia_elements.recheck(table, 4)
    assert check["ok"] is True, check  # rebuilt from same table: fresh

    moved = _fake_table()
    moved_el = moved.elements[4]
    moved.elements[4] = uia_elements.ElementRecord(4, moved_el.role, moved_el.name, 900, 300, 60, 32)
    with patch.object(uia_elements, "build_table_from_handle", return_value=moved):
        check = uia_elements.recheck(table, 4)
    assert check["ok"] is False and check["stale"] is True, check
    assert "moved" in check["reason"]


def test_uia_recheck_stale_when_missing():
    table = _fake_table()
    with patch.object(uia_elements, "build_table_from_handle", return_value=uia_elements.ElementTable()):
        check = uia_elements.recheck(table, 4)
    assert check["ok"] is False and check["stale"] is True, check


def test_uia_empty_table_is_honest():
    empty = uia_elements.ElementTable()
    assert uia_elements.find_candidates(empty, "Save button") == []
    assert len(empty) == 0


def _browser_table():
    # Live case: Chromium held focus and its "View site information" button
    # partial-matched the word "View". UIA returned that instead of Notepad's
    # actual View menu item, so three "successful" invokes changed nothing.
    table = uia_elements.ElementTable(window_title="rover - Chromium", hwnd=101)
    table.elements = {
        1: uia_elements.ElementRecord(1, "ButtonControl", "View site information", 126, 51, 24, 24),
    }
    return table


def test_uia_search_windows_prefers_exact_menu_match_over_foreground_partial():
    browser = _browser_table()
    notepad = _fake_table()
    notepad.hwnd = 202
    notepad.elements[7] = uia_elements.ElementRecord(7, "MenuItemControl", "View", 129, 68, 44, 32)
    tables = {101: browser, 202: notepad}
    with patch.object(uia_elements, "visible_window_handles", return_value=[101, 202]), patch.object(
        uia_elements, "build_table", side_effect=lambda hwnd=None, **kw: tables[hwnd]
    ):
        found = uia_elements.search_windows("View menu")
    assert found is not None
    table, element = found
    assert table.window_title == "Untitled - Notepad"
    assert element.name == "View" and element.role == "MenuItemControl"


def test_uia_role_mismatched_partial_is_not_a_candidate():
    browser = _browser_table()
    # Asked for a menu: a button whose name merely starts with "View" is not
    # an acceptable stand-in (it produced an invoke + zero screen change).
    assert uia_elements.find_candidates(browser, "View menu") == []
    # Without a role word the same partial still matches.
    hits = uia_elements.find_candidates(browser, "View")
    assert [h.name for h in hits] == ["View site information"]


def test_click_target_refuses_stale_uia_element():
    # The click must not land when the element moved between find and click.
    controller = ComputerActionController(mouse=FakeMouse(), keyboard=FakeKeyboard(), window_manager=FocusActivateBackend())
    table = _fake_table()
    controller._uia_table = table
    save = table.elements[4]

    detection = {
        "found": True,
        "x": float(save.cx),
        "y": float(save.cy),
        "confidence": 0.9,
        "source": "uia",
        "element": save.to_dict(),
    }
    moved = _fake_table()
    moved.elements[4] = uia_elements.ElementRecord(4, save.role, save.name, 1200, 400, 60, 32)
    with patch.object(ComputerActionController, "find_on_screen", return_value=detection), patch.object(
        uia_elements, "build_table_from_handle", return_value=moved
    ):
        result = controller.click_target("Save button")
    assert result.get("ok") is False, result
    assert result.get("stale_target") is True, result


def test_typed_text_never_in_action_record():
    # Freefall typed_text rule: durable records keep length, never content.
    controller = ComputerActionController(mouse=FakeMouse(), keyboard=FakeKeyboard(), window_manager=FocusActivateBackend())
    controller.expected_window = {"name": "notepad", "pid": None, "title": "Untitled - Notepad"}
    record = controller._record(
        "type_text",
        "Type text (11 chars)",
        {"text": "secret-code", "interval": 0.0},
        {"allowed": True, "decision": "allow", "risk": "low"},
        backend_result={"ok": True, "dry_run": False},
    )
    assert "text" not in record["args"], record["args"]
    assert record["args"]["text_chars"] == 11
    assert "secret-code" not in str(record)


from core.computer.repair import RepairEngine


def test_repair_engine_default_does_not_use_llm():
    engine = RepairEngine(llm=None)
    assert engine.use_llm is False
    plan = engine.create_plan(
        "verification: screen changed (no semantic vision model; goal state unverified)",
        "The notepad application window is visible",
        {"spec": {"kind": "open_application", "name": "notepad"}, "result": {"ok": True}, "verification": {"ok": True}},
    )
    assert plan.steps == [], plan.steps
    assert plan.retry_original is True


# --- skill recall must not swap the target ---------------------------------
# Live failure: after learning "click the Edit menu", the task "click the
# View menu" recalled that skill (bag-of-words overlap: click + menu) and
# invoked Edit instead. The plan source said skill:click-the-edit-menu and
# the action targeted "Edit menu" — the wrong element entirely.


def _skill_store_with_edit_skill(tmp_path):
    from core.computer.skills import ComputerSkillStore

    store = ComputerSkillStore(str(tmp_path / "skills"))
    store.save_skill(
        "click the Edit menu",
        [{"name": "CLICK_TARGET_1", "action": {"kind": "click_target", "target": "Edit menu"}, "expected": "Edit menu open"}],
        duration=1.0,
    )
    return store


def test_skill_recall_rejects_swapped_target(tmp_path):
    store = _skill_store_with_edit_skill(tmp_path)
    # Same task (case/whitespace) still recalls.
    assert store.recall("click the Edit menu") is not None
    # Swapped distinguishing word must NOT replay the Edit procedure.
    assert store.recall("click the View menu") is None
    assert store.recall("click the File menu") is None
    # An added clause is not a substitution either — the task is longer, so
    # do not blindly replay a single-target skill for it.
    assert store.recall("bake a cake") is None


def test_planner_does_not_replay_skill_for_swapped_target(tmp_path):
    import json

    from core.computer.planner import ComputerPlanner

    store = _skill_store_with_edit_skill(tmp_path)

    class _NoLLM:
        def chat(self, *a, **kw):
            raise RuntimeError("no llm in test")

    planner = ComputerPlanner(llm=_NoLLM(), skills=store)
    graph = planner.plan_graph("click the View menu")
    raw = json.dumps(graph.to_dict(), default=str)
    assert "click-the-edit-menu" not in raw, raw
    assert "Edit menu" not in raw, raw

    # The exact learned task still uses the learned procedure.
    exact = planner.plan_graph("click the Edit menu")
    assert exact.source == "skill:click-the-edit-menu", exact.source

# --- three rules: UIA grounding, instant-first, screenshot-as-check --------
# 1. ComputerAgent.run must try the instant grammar before any screenshot or
#    vision call: "open notepad" / "reload" need no model and no quota.
# 2. ComputerPlanner must not resolve the model gateway at construction.
# 3. The agent tool path exposes click_target (UIA first, vision fallback),
#    and it is refused from a turn that came from another device.


class _ExplodingAnalyzer:
    """Vision is present (truthy slot) but must not be called for instant tasks."""

    def __init__(self) -> None:
        self.vision_model = object()
        self.observe_calls = 0

    def observe_world(self, frame):
        self.observe_calls += 1
        raise AssertionError("initial vision observation ran for an instant command")

    def evaluate_transition(self, *args, **kwargs):
        raise AssertionError("vision verification ran without an injected verifier")


class _AlwaysOkVerifier:
    change_threshold = 0.02

    def verify(self, before, after, expected, **kwargs):
        return {"ok": True, "matched": True, "changed": True, "diff": 1.0, "detail": "ok", "confidence": 1.0}


def _dry_controller(foreground_title=None):
    from core.computer.controller import ComputerActionController
    from core.computer.keyboard import DryRunKeyboard
    from core.computer.mouse import DryRunMouse
    from core.computer.window_manager import DryRunWindowBackend, WindowBackend

    class _ForegroundBackend(WindowBackend):
        name = "fake_windows"

        def available(self):
            return {"available": True, "error": None}

        def foreground(self):
            return {"ok": True, "title": foreground_title or "", "hwnd": 1, "pid": 2, "dry_run": False}

        def list_windows(self):
            return {"ok": True, "windows": [foreground_title] if foreground_title else [], "dry_run": False}

        def open_application(self, name, path=None):
            return {"ok": True, "dry_run": True}

        def close_application(self, name):
            return {"ok": True, "dry_run": True}

        def focus_window(self, name):
            return {"ok": True, "dry_run": True}

    backend = _ForegroundBackend() if foreground_title is not None else DryRunWindowBackend()
    return ComputerActionController(
        mouse=DryRunMouse(), keyboard=DryRunKeyboard(), window_manager=backend
    )


def _instant_agent(tmp_path, controller):
    from PIL import Image

    from core.computer import RecordingPolicy, ScreenRecorder, WorldState
    from core.computer.computer_agent import ComputerAgent
    from core.computer.recorder import CallableSource
    from core.computer.skills import ComputerSkillStore

    recorder = ScreenRecorder(source=CallableSource(lambda: Image.new("RGB", (64, 48), "white")), fps=20, max_seconds=20)
    analyzer = _ExplodingAnalyzer()
    agent = ComputerAgent(
        controller=controller,
        recorder=recorder,
        analyzer=analyzer,
        verifier=_AlwaysOkVerifier(),
        policy=RecordingPolicy(str(tmp_path / "recordings")),
        skills=ComputerSkillStore(str(tmp_path / "skills")),
        learn_skills=False,
        max_retries=0,
    )
    return agent, analyzer


def test_agent_instant_run_skips_vision_and_llm(tmp_path):
    agent, analyzer = _instant_agent(tmp_path, _dry_controller())
    with patch("core.computer.planner.get_model_gateway", side_effect=AssertionError("gateway resolved for instant task")):
        result = agent.run("open notepad", task_id="instant-open")
    assert result["success"] is True, result.get("error")
    assert analyzer.observe_calls == 0
    checkpoint = agent.task_store.load("instant-open")
    assert checkpoint.plan[0]["name"] == "INSTANT_OPEN_1"
    assert checkpoint.graph.get("source") == "instant"
    assert checkpoint.plan[0]["action"] == {"kind": "open_application", "name": "notepad"}


def test_agent_instant_browser_shortcut_uses_free_foreground_title(tmp_path):
    agent, analyzer = _instant_agent(tmp_path, _dry_controller(foreground_title="rover - Chromium"))
    with patch("core.computer.planner.get_model_gateway", side_effect=AssertionError("gateway resolved for instant task")):
        result = agent.run("reload", task_id="instant-reload")
    assert result["success"] is True, result.get("error")
    assert analyzer.observe_calls == 0
    checkpoint = agent.task_store.load("instant-reload")
    assert checkpoint.graph.get("source") == "instant"
    assert checkpoint.plan[0]["action"] == {"kind": "hotkey", "keys": ["ctrl", "r"]}


def test_browser_only_shortcut_refuses_outside_browser_even_with_seeded_title(tmp_path):
    # Foreground is Notepad: "reload" is not a browser shortcut, so the task
    # is not instant and the planner is consulted (here the gateway explodes,
    # proving the planner path is reached rather than a wrong instant plan).
    agent, analyzer = _instant_agent(tmp_path, _dry_controller(foreground_title="Untitled - Notepad"))
    agent._seed_foreground_world()
    assert agent.world_state.active_window == "Untitled - Notepad"
    with patch("core.computer.planner.get_model_gateway", side_effect=AssertionError("gateway resolved")):
        assert agent.planner_engine.instant_graph("reload", agent.world_state) is None
        # The same free title still lets a plain instant command match.
        assert agent.planner_engine.instant_graph("open notepad", agent.world_state) is not None


def test_planner_does_not_resolve_gateway_at_construction():
    with patch("core.computer.planner.get_model_gateway", side_effect=AssertionError("gateway resolved eagerly")):
        planner = ComputerPlanner()
        graph = planner.instant_graph("open notepad")
    assert graph is not None and graph.source == "instant"


def test_planner_llm_is_lazy_and_settable():
    fake = MagicMock()
    planner = ComputerPlanner(llm=fake)
    assert planner.llm is fake
    sentinel = object()
    with patch("core.computer.planner.get_model_gateway") as gateway:
        gateway.return_value.llm.return_value = sentinel
        lazy = ComputerPlanner()
        gateway.assert_not_called()
        assert lazy.llm is sentinel
        gateway.assert_called_once()
        lazy.llm = fake
        assert lazy.llm is fake


def _computer_action_tool():
    import core.computer.tools as computer_tools

    class _Registry:
        def __init__(self):
            self.tools = {}

        def register(self, name, fn, definition, source=""):
            self.tools[name] = fn

    registry = _Registry()
    computer_tools.register_computer_tools(registry)
    return computer_tools, registry.tools["computer_action"]


def test_click_target_tool_routes_to_controller_with_frame_provider(monkeypatch):
    computer_tools, action = _computer_action_tool()

    class _FakeCtl:
        def __init__(self):
            self.frame_provider = None
            self.target = None

        def backend_capability(self):
            return {"available": True, "reason": ""}

        def click_target(self, target):
            self.target = target
            return {"ok": True, "action": "click_target", "target": target}

    ctl = _FakeCtl()
    monkeypatch.setattr(computer_tools, "ComputerActionController", lambda: ctl)
    result = action("click_target", {"query": "Save button"})
    assert result["ok"] is True and result["action"] == "click_target"
    assert ctl.target == "Save button"
    assert callable(ctl.frame_provider), "vision fallback needs a frame provider"

    # Alias spelling the model uses ("element"/"label") resolves the same way.
    again = action("click_target", {"label": "Edit menu"})
    assert again["ok"] is True and ctl.target == "Edit menu"


def test_click_target_tool_is_local_only(monkeypatch):
    from core.turn_origin import TurnOrigin, turn_from

    computer_tools, action = _computer_action_tool()
    built = {"count": 0}

    class _NeverBuilt:
        def __init__(self):
            built["count"] += 1
            raise AssertionError("controller must not be built for a refused pointer action")

    monkeypatch.setattr(computer_tools, "ComputerActionController", _NeverBuilt)
    with turn_from(TurnOrigin(peer="192.168.1.50", channel="http")):
        result = action("click_target", {"target": "Start"})
    assert result["ok"] is False
    assert result["error"] == "pointer_local_only"
    assert built["count"] == 0
    assert "local-only" in result["reason"]
