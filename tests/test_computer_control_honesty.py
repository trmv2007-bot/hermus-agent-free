"""Computer-control honest capability tests (§14).

Labels:
* unit/integration — verify the truthful ``computer_control_unavailable`` reporting:
  no silent dry-run fallback pretending real control. These run whether or not a
  display/pyautogui is present and are NOT evidence of real control.
* host-E2E guarded — a real control test that is SKIPPED unless pyautogui + a real
  display are available; it is never "passed" on a mock.
"""

from __future__ import annotations

import pytest


def _has_pyautogui():
    try:
        import pyautogui  # noqa: F401

        return True
    except Exception:
        return False


def _has_display():
    import os

    value = str(os.environ.get("DISPLAY") or "").strip()
    # A placeholder is not a display: CI images and dev boxes sometimes set
    # DISPLAY to a word like "needs-to-be-defined", which proves nothing.
    return bool(value) and ":" in value


def test_computer_tools_registered():
    from core.tool_registry import tool_registry

    tool_registry.load(force=True)
    names = set(tool_registry.list_tools()["tools"])
    assert "computer_capability" in names
    assert "computer_action" in names


def test_computer_capability_is_honest(tmp_path):
    """detect_computer_capability reports real availability, never fabricates it."""
    from core.computer import detect_computer_capability

    cap = detect_computer_capability()
    assert "available" in cap and "reason" in cap and "backends" in cap
    assert cap["dry_run_only"] is (not cap["available"])
    assert cap["reason"], "unavailability must carry a reason"
    # If pyautogui is absent, availability MUST be false with a reason. The
    # reason may come from either layer that makes it false: the missing module
    # or the default-deny input guard, which refuses real input to any test
    # process even where pyautogui is installed. Both are the truth; the test
    # used to pin only the pyautogui wording and failed in CI, where the guard's
    # answer is the one that wins.
    if not _has_pyautogui():
        assert cap["available"] is False
        reason = cap["reason"].lower()
        assert any(
            marker in reason for marker in ("pyautogui", "display", "real input disabled", "computer control unavailable")
        ), cap["reason"]


def test_computer_action_reports_unavailable_on_fallback(tmp_path):
    """Without pyautogui, a real action must report computer_control_unavailable."""
    if _has_pyautogui() and not _has_display():
        pytest.skip("real pyautogui present but no display — not a real control path")
    from core.tool_registry import tool_registry

    tool_registry.load(force=True)
    if _has_pyautogui() and _has_display():
        pytest.skip("real control available — covered by host-E2E test")
    args = {"action": "click", "args": {"x": 5, "y": 5}}
    first = tool_registry.execute("computer_action", args)
    # A GUI action always asks the person before it can touch a desktop, even a
    # desktop this machine cannot reach; approving it is how the guard's own
    # answer becomes observable. The product deliberately puts that approval
    # first (test_real_input_guard pins the same order), so this test walks the
    # path instead of expecting the capability probe to pre-empt the gate.
    if first.get("approval_required"):
        from core.permissions import permission_manager

        request = first["permission"]["approval_request"]
        approved = permission_manager.approvals.resolve_request(request["id"], "approve", notes="fallback test")
        assert approved.get("grant"), approved
    r = tool_registry.execute("computer_action", args)
    assert r.get("ok") is False
    assert r.get("error") == "computer_control_unavailable"
    assert r.get("reason")


def test_computer_action_explicit_dry_run_works_offline():
    """Explicit allow_dry_run=True is the offline audit/verify mode (ok=True, dry_run=True).

    RIS-12: on a machine where pyautogui *is* installed this used to inject real
    keystrokes into whichever window had focus. The real-input guard means a test
    process can never reach the host, and the reported backend proves it stayed
    offline instead of asserting it.
    """
    from core.computer.input_guard import real_input_enabled
    from core.tool_registry import tool_registry

    tool_registry.load(force=True)
    r = tool_registry.execute("computer_action", {"action": "type", "args": {"text": "hello world"}, "allow_dry_run": True})
    assert r.get("ok") is True
    assert r.get("dry_run") is True
    assert r.get("backend") == "dry_run"
    assert real_input_enabled() is False


def test_computer_action_missing_args_is_an_error():
    from core.tool_registry import tool_registry

    tool_registry.load(force=True)
    r = tool_registry.execute("computer_action", {"action": "click", "allow_dry_run": True})
    assert r.get("ok") is False
    assert r.get("error") == "missing_args"
    assert r.get("required") == ["x", "y"]
    assert r.get("missing") == ["x", "y"]
    assert r.get("received") == []
    assert "requires" in r["reason"] and "received" in r["reason"]


def test_computer_action_accepts_natural_application_and_file_path(tmp_path, monkeypatch):
    """The model's obvious words run the approved action; they do not fail as missing_args."""
    import core.computer.tools as computer_tools
    from core.computer.controller import ComputerActionController
    from core.computer.keyboard import DryRunKeyboard
    from core.computer.mouse import DryRunMouse
    from core.computer.window_manager import DryRunWindowBackend
    from core.tool_registry import tool_registry

    ctl = ComputerActionController(mouse=DryRunMouse(), keyboard=DryRunKeyboard(), window_manager=DryRunWindowBackend())
    monkeypatch.setattr(computer_tools, "ComputerActionController", lambda: ctl)
    tool_registry.load(force=True)
    note = str(tmp_path / "note.txt")
    r = tool_registry.execute(
        "computer_action",
        {
            "action": "open_application",
            "args": {"application": "notepad", "file_path": note},
            "allow_dry_run": True,
        },
    )
    assert r.get("ok") is True, r
    assert r.get("dry_run") is True
    assert r.get("backend") == "dry_run"
    assert r.get("args", {}).get("name") == "notepad"
    assert str(r.get("args", {}).get("path") or "").endswith("note.txt")


def test_controller_backend_capability_lists_backends():
    from core.computer.controller import ComputerActionController
    from core.computer.keyboard import DryRunKeyboard
    from core.computer.mouse import DryRunMouse
    from core.computer.window_manager import DryRunWindowBackend

    # Explicit dry-run injection is OK and must be reported as dry_run, not fake real.
    ctl = ComputerActionController(mouse=DryRunMouse(), keyboard=DryRunKeyboard(), window_manager=DryRunWindowBackend())
    cap = ctl.backend_capability()
    assert cap["available"] is False
    assert cap["dry_run_only"] is True
    assert set(cap["backends"].keys()) == {"mouse", "keyboard", "window"}


# ---------------------------------------------------------------------------
# Host E2E (real control; skipped without pyautogui + display)
# ---------------------------------------------------------------------------
def _real_input_opted_in():
    import os

    return str(os.environ.get("HERMUS_REAL_INPUT") or "").strip().lower() in {"1", "on", "true", "yes"}


@pytest.mark.skipif(
    not (_has_pyautogui() and _has_display() and _real_input_opted_in()),
    reason="real control needs pyautogui, a display, and HERMUS_REAL_INPUT=on (the guard is default-deny)",
)
def test_host_e2e_computer_real_control():
    """Real host control: capability available, click + type work on the live desktop.

    Deliberately opt-in: the real-input guard refuses to hand a test process the
    pointer unless HERMUS_REAL_INPUT=on is set out loud. Never run on a mock."""
    from core.computer.input_guard import declare_interactive

    assert declare_interactive("host-e2e", allow_in_tests=True) is True
    from core.computer import detect_computer_capability

    cap = detect_computer_capability()
    assert cap["available"] is True, cap
    from core.tool_registry import tool_registry

    tool_registry.load(force=True)
    r = tool_registry.execute("computer_action", {"action": "move_mouse", "args": {"x": 50, "y": 50}})
    assert r.get("ok") is True


def test_open_application_remembers_the_window_for_the_next_type(monkeypatch, tmp_path):
    """The controller is rebuilt per call; the opened window must survive to the keystroke."""
    import core.computer.tools as computer_tools
    from core.acknowledgement import get_acknowledgements
    from core.computer.controller import ComputerActionController
    from core.tool_registry import tool_registry

    class Keyboard:
        name = "fake-keyboard"

        def __init__(self):
            self.typed = []

        def available(self):
            return {"available": True, "error": None}

        def type_text(self, text, interval=0.0):
            self.typed.append(text)
            return {"ok": True}

    class Windows:
        name = "fake-windows"

        def available(self):
            return {"available": True, "error": None}

        def foreground(self):
            return {"ok": True, "title": "note.txt - Notepad", "hwnd": 1, "pid": 1}

        def open_application(self, name, path=None):
            return {"ok": True}

        def list_windows(self):
            return {"ok": True, "windows": ["note.txt - Notepad"]}

    class Mouse:
        name = "fake-mouse"

        def available(self):
            return {"available": True, "error": None}

    from core.permissions import permission_manager

    monkeypatch.setattr(permission_manager, "check", lambda *a, **k: {"decision": "allow"})
    keyboard = Keyboard()
    monkeypatch.setattr(
        computer_tools,
        "ComputerActionController",
        lambda: ComputerActionController(mouse=Mouse(), keyboard=keyboard, window_manager=Windows()),
    )
    tool_registry.load(force=True)
    note = str(tmp_path / "note.txt")
    opened = tool_registry.execute(
        "computer_action",
        {"action": "open_application", "args": {"name": "notepad", "path": note}},
    )
    assert opened.get("ok") is True, opened
    first = tool_registry.execute("computer_action", {"action": "type", "args": {"text": "HERMUS gate 3"}})
    assert first.get("acknowledgement_required") is True, first
    ack = first["acknowledgement"]
    assert get_acknowledgements().accept(ack["id"], ack["phrase"]).get("success") is True
    second = tool_registry.execute("computer_action", {"action": "type", "args": {"text": "HERMUS gate 3"}})
    assert second.get("ok") is True, second
    assert keyboard.typed == ["HERMUS gate 3"]
