"""Gate 5: a desktop action needs the person's exact approval, and input is aimed.

These tests pin the contract a real desktop run proved on 2026-12-04:

* a keystroke, click or launch is a *yellow* GUI action and always waits for the
  person, even under ``HERMUS_ASK_POLICY=allow``;
* an approval is bound to the exact arguments that were shown and is consumed
  once, so it cannot authorise a different action;
* the controller re-reads the live foreground before every keyboard action and
  refuses when the window is not the one it opened (a modal dialog owned by that
  window still passes).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.approval import ApprovalGrant, ApprovalRequest, args_digest
from core.computer.controller import ComputerActionController
from core.computer.permissions import ComputerPolicy, EmergencyStop
from core.computer.remote import RemoteApprovalGate
from core.computer.window_manager import DryRunWindowBackend
from core.permissions import Decision, PermissionManager
from core.safety_policy import assess_tool_action
from core.undo import ABORTED, UndoJournal

NOTE = "HERMUS gate 5 note 2026-12-04"
DESKTOP_TYPE = {"action": "type", "args": {"text": NOTE, "expect": "note.txt"}}


class FakeMouse:
    name = "fake_mouse"
    calls: list[dict]

    def __init__(self) -> None:
        self.calls = []

    def available(self) -> dict:
        return {"available": True}

    def move(self, x, y):  # noqa: ANN001
        self.calls.append({"action": "move", "x": x, "y": y})
        return {"ok": True}

    def click(self, x, y, button="left", clicks=1):  # noqa: ANN001
        self.calls.append({"action": "click", "x": x, "y": y, "button": button, "clicks": clicks})
        return {"ok": True}

    def scroll(self, amount, x=None, y=None):  # noqa: ANN001
        self.calls.append({"action": "scroll", "amount": amount})
        return {"ok": True}


class FakeKeyboard:
    name = "fake_keyboard"

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def available(self) -> dict:
        return {"available": True}

    def type_text(self, text: str, interval: float = 0.0) -> dict:
        self.calls.append({"action": "type_text", "text": text})
        return {"ok": True, "text": text, "interval": interval}

    def press(self, key: str) -> dict:
        self.calls.append({"action": "press", "key": key})
        return {"ok": True, "key": key}

    def hotkey(self, *keys: str) -> dict:
        self.calls.append({"action": "hotkey", "keys": list(keys)})
        return {"ok": True, "keys": list(keys)}


class FakeWindow(DryRunWindowBackend):
    name = "fake_window"

    def __init__(self, title: str = "Captain CO | Capy", pid: int = 999) -> None:
        super().__init__()
        self.foreground_value = {"ok": True, "title": title, "hwnd": 1, "pid": pid, "dry_run": False}
        self.activated: list[str] = []

    def available(self) -> dict:
        return {"available": True, "error": None}

    def foreground(self) -> dict:
        return dict(self.foreground_value)

    def set_foreground(self, title: str, pid: int = 999) -> None:
        self.foreground_value = {"ok": True, "title": title, "hwnd": 1, "pid": pid, "dry_run": False}

    def focus_window(self, name: str) -> dict:
        self.activated.append(name)
        return {"ok": True, "name": name, "dry_run": False}

    def open_application(self, name: str, path: str | None = None) -> dict:
        return {"ok": True, "name": name, "path": path, "dry_run": False}


def _controller(tmp_path: Path) -> tuple[ComputerActionController, FakeKeyboard, FakeWindow]:
    keyboard = FakeKeyboard()
    window = FakeWindow()
    controller = ComputerActionController(
        mouse=FakeMouse(),
        keyboard=keyboard,
        window_manager=window,
        policy=ComputerPolicy(),
        emergency=EmergencyStop(),
        journal=UndoJournal(tmp_path / "undo"),
    )
    return controller, keyboard, window


@pytest.fixture(autouse=True)
def acknowledgements(tmp_path, monkeypatch):
    """The named acceptance, in a scratch store.

    These fakes are not the dry-run backend, so the controller treats them as a
    live desktop — and a keystroke on a live desktop has to be accepted by name
    before it can be attempted at all. Each test that expects the foreground gate
    to answer therefore accepts its one exact call first.
    """
    from core.acknowledgement import AcknowledgementStore
    import core.acknowledgement as module

    store = AcknowledgementStore(tmp_path / "acknowledgements.json")
    monkeypatch.setattr(module, "_store", store)
    return store


def _accept(store, action: str, args: dict) -> None:
    request = store.request("computer_action", action, args, "")
    assert store.accept(request["id"], request["phrase"])["success"] is True


# -- classification ------------------------------------------------------


def test_desktop_input_is_a_yellow_action_and_a_read_only_probe_is_not():
    typing = assess_tool_action("computer_action", DESKTOP_TYPE)
    assert typing.zone == "yellow"
    assert any("live screen" in reason for reason in typing.reasons)

    probing = assess_tool_action("computer_action", {"action": "find_on_screen", "args": {"target": "Install"}})
    assert probing.zone == "green"


def test_permission_manager_asks_with_the_exact_text_and_an_argument_digest(tmp_path):
    manager = PermissionManager(tmp_path / "permissions.json", tmp_path / "grants.json")
    check = manager.check("computer_action", args=DESKTOP_TYPE)

    assert check["decision"] == Decision.ASK.value
    assert check["risk"] == "gui"
    request = check["approval_request"]
    assert request["summary"] == f'Type "{NOTE}" in note.txt'
    assert request["args_redacted"] == DESKTOP_TYPE
    assert request["args_digest"] == args_digest(request["args_redacted"])


def test_tool_registry_blocks_a_gui_ask_even_when_the_ask_policy_is_allow(tmp_path, monkeypatch):
    import core.permissions as permissions_module
    from core.tool_registry import ToolRegistry

    manager = PermissionManager(tmp_path / "permissions.json", tmp_path / "grants.json")
    monkeypatch.setattr(permissions_module, "permission_manager", manager)
    registry = ToolRegistry()

    blocked = registry._check_permission("computer_action", DESKTOP_TYPE)
    assert blocked is not None
    assert blocked["ok"] is False
    assert blocked["approval_required"] is True
    assert blocked["permission"]["decision"] == Decision.ASK.value

    # Explicit dry-run sends nothing to the desktop, so it stays the offline path.
    assert registry._check_permission("computer_action", {**DESKTOP_TYPE, "allow_dry_run": True}) is None


# -- one approval, one exact action --------------------------------------


def test_approval_is_bound_to_the_exact_action_and_consumed_once(tmp_path):
    manager = PermissionManager(tmp_path / "permissions.json", tmp_path / "grants.json")
    check = manager.check("computer_action", args=DESKTOP_TYPE)
    request = check["approval_request"]

    resolved = manager.approvals.resolve_request(
        request["id"],
        "approve",
        purpose="gate 5 cleanup",
        notes="gate 5: this exact note",
    )
    grant = resolved["grant"]
    assert grant["args_digest"] == request["args_digest"]
    assert grant["max_uses"] == 1
    assert grant["notes"] == "gate 5: this exact note"
    assert grant["purpose"] == "gate 5 cleanup"

    safety = check["safety"]
    assert manager.approvals.allowed("computer_action", DESKTOP_TYPE, safety, consume=True) is not None
    assert manager.approvals.allowed("computer_action", DESKTOP_TYPE, safety, consume=True) is None
    other = {"action": "type", "args": {"text": "something else", "expect": "note.txt"}}
    assert manager.approvals.allowed("computer_action", other, safety, consume=True) is None


def test_a_request_with_a_redacted_secret_still_authorises_its_own_raw_call():
    args = {"action": "type", "args": {"text": NOTE, "token": "ghp_live_sample"}}
    request = ApprovalRequest.create("computer_action", args, {"zone": "yellow"})
    assert request.args_redacted["args"]["token"] == "<redacted>"
    grant = ApprovalGrant.create(
        "gate 5 secret",
        tool="computer_action",
        args_digest=request.args_digest,
        max_uses=1,
    )
    safety = {"zone": "yellow", "red_lines": []}
    ok, reason = grant.matches("computer_action", args, safety)
    assert ok, reason
    ok, _reason = grant.matches("computer_action", {"action": "type", "args": {"text": NOTE, "token": "ghp_other"}}, safety)
    assert not ok


def test_deny_grants_nothing_and_the_retry_refuses(tmp_path):
    manager = PermissionManager(tmp_path / "permissions.json", tmp_path / "grants.json")
    check = manager.check("computer_action", args=DESKTOP_TYPE)
    request = check["approval_request"]

    resolved = manager.approvals.resolve_request(request["id"], "deny", notes="not on my desktop")
    assert resolved["grant"] is None
    assert manager.approvals.allowed("computer_action", DESKTOP_TYPE, check["safety"]) is None
    retry = manager.approval_retry(request["id"])
    assert retry["success"] is False
    assert "denied, not approved" in retry["error"]


def test_remote_gate_authorises_the_exact_call_once_after_approval():
    gate = RemoteApprovalGate()
    gate.set_enabled(True)
    decision = gate.check("type_text", {"text": NOTE}, risk="medium")
    assert decision["pending"] is True
    gate.approve(decision["prompt_id"], by="test", reason="gate 5 note")
    assert gate.check("type_text", {"text": NOTE}, risk="medium")["allowed"] is True
    assert gate.check("type_text", {"text": NOTE}, risk="medium")["pending"] is True
    assert gate.check("type_text", {"text": "other"}, risk="medium")["pending"] is True


class ExplodingPermissions:
    def check(self, *args, **kwargs):  # noqa: ANN002, ANN003
        raise RuntimeError("permission backend down")


def test_an_unreadable_permission_gate_refuses_the_action(tmp_path):
    mouse = FakeMouse()
    controller = ComputerActionController(
        mouse=mouse,
        keyboard=FakeKeyboard(),
        window_manager=FakeWindow(),
        policy=ComputerPolicy(),
        permissions=ExplodingPermissions(),
        emergency=EmergencyStop(),
        journal=UndoJournal(tmp_path / "undo"),
    )
    record = controller.click(10, 20)
    assert record["ok"] is False
    assert "permission check unavailable" in record["error"]
    assert mouse.calls == []


# -- foreground guard ----------------------------------------------------


def test_keyboard_refuses_when_the_foreground_is_not_the_opened_window(tmp_path, acknowledgements):
    controller, keyboard, window = _controller(tmp_path)
    controller.expected_window = {"name": "note.txt", "pid": 123}
    window.set_foreground("Captain CO | Capy", pid=999)
    _accept(acknowledgements, "type", {"text": "hello", "interval": 0.0})

    record = controller.type_text("hello")
    assert record["ok"] is False
    assert "foreground window is 'Captain CO | Capy'" in record["error"]
    assert keyboard.calls == []
    assert record["focus"]["ok"] is False
    assert record["focus"]["expected"] == "note.txt"


def test_keyboard_requires_a_declared_target_even_if_the_window_matches(tmp_path, acknowledgements):
    controller, keyboard, window = _controller(tmp_path)
    window.set_foreground("note.txt - Notepad", pid=123)
    _accept(acknowledgements, "type", {"text": "hello", "interval": 0.0})

    record = controller.type_text("hello")
    assert record["ok"] is False
    assert "no input target declared" in record["error"]
    assert keyboard.calls == []


def test_keyboard_records_the_window_it_checked_and_sends_only_then(tmp_path, acknowledgements):
    controller, keyboard, window = _controller(tmp_path)
    controller.expected_window = {"name": "note.txt", "pid": 123}
    window.set_foreground("note.txt - Notepad", pid=123)
    _accept(acknowledgements, "type", {"text": "hello", "interval": 0.0, "expect": "note.txt"})

    record = controller.type_text("hello", expect="note.txt")
    assert record["ok"] is True
    assert keyboard.calls == [{"action": "type_text", "text": "hello"}]
    assert record["focus"]["matched_by"] == "title"
    assert record["focus"]["title"] == "note.txt - Notepad"


def test_modal_save_dialog_of_the_same_process_is_an_allowed_target(tmp_path, acknowledgements):
    controller, keyboard, window = _controller(tmp_path)
    controller.expected_window = {"name": "note.txt", "pid": 123}
    window.set_foreground("Save As", pid=123)
    _accept(acknowledgements, "type", {"text": r"C:\Temp\note.txt", "interval": 0.0, "expect": "note.txt"})

    record = controller.type_text(r"C:\Temp\note.txt", expect="note.txt")
    assert record["ok"] is True
    assert record["focus"]["matched_by"] == "pid"
    assert record["focus"]["title"] == "Save As"


def test_an_explicit_target_pid_authorises_a_modal_dialog(tmp_path, acknowledgements):
    controller, keyboard, window = _controller(tmp_path)
    window.set_foreground("Save As", pid=123)
    _accept(
        acknowledgements,
        "type",
        {"text": "C:/Temp/note.txt", "interval": 0.0, "expect": "note.txt", "expect_pid": 123},
    )

    record = controller.type_text("C:/Temp/note.txt", expect="note.txt", expect_pid=123)
    assert record["ok"] is True
    assert record["focus"]["matched_by"] == "pid"
    assert record["focus"]["pid"] == 123
    assert keyboard.calls == [{"action": "type_text", "text": "C:/Temp/note.txt"}]


def test_a_different_process_with_the_same_title_is_refused(tmp_path, acknowledgements):
    controller, keyboard, window = _controller(tmp_path)
    controller.expected_window = {"name": "note.txt", "pid": 123}
    window.set_foreground("note.txt - Notepad", pid=456)
    _accept(acknowledgements, "type", {"text": "hello", "interval": 0.0, "expect": "note.txt"})

    record = controller.type_text("hello", expect="note.txt")
    assert record["ok"] is False
    assert "pid 456" in record["error"]
    assert keyboard.calls == []


def test_a_refused_keystroke_is_journaled_as_aborted_not_applied(tmp_path, acknowledgements):
    controller, _keyboard, window = _controller(tmp_path)
    controller.expected_window = {"name": "note.txt", "pid": 123}
    window.set_foreground("Capy", pid=999)
    _accept(acknowledgements, "type", {"text": "hello", "interval": 0.0, "expect": "note.txt"})

    record = controller.type_text("hello", expect="note.txt")
    assert record["ok"] is False
    journal = controller._journal()
    entry = journal.get(record["undo_id"])
    assert entry.state == ABORTED
    assert "foreground window is" in entry.error
