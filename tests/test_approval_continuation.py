"""A model-chosen mutating step must survive its approval card.

The desktop gate's multi-step proof failed before this because the first ASK
ended the turn: the person approved and the action ran, but the model that chose
the workflow was never resumed to choose the next step. These tests pin the
repair: a green-zone ASK creates a real card with a matching grant, a resolved
retry records its result on the request, and the agent loop observes that result
and continues (or observes a denial and continues without a write).
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

from core.agent import RoverAgent
from core.approval import ApprovalRequest, await_resolution
from core.config import config
from core.llm import LLMResponse
from core.permissions import permission_manager


class _Store:
    def __init__(self, request, retry=None):
        self.request = request
        self.retry = retry

    def get_request(self, request_id):
        return self.request if request_id == self.request.id else None

    def get_retry_result(self, request_id):
        return self.retry


def _request(status="pending", retry_state="none"):
    return ApprovalRequest(
        id="approval_test",
        tool="file_write",
        args_redacted={},
        safety={"zone": "green"},
        status=status,
        retry_state=retry_state,
    )


def test_await_resolution_returns_approved_retry_and_denied(tmp_path):
    approved = _request(status="approved", retry_state="done")
    out = await_resolution(_Store(approved, retry={"ok": True, "output": {"success": True}}), "approval_test", 1.0, poll=0.01)
    assert out["state"] == "approved"
    assert out["retry"]["ok"] is True

    denied = _request(status="denied")
    denied.resolution = "gate 3 deny path: this must not write"
    out = await_resolution(_Store(denied), "approval_test", 1.0, poll=0.01)
    assert out["state"] == "denied"
    assert "must not write" in out["reason"]


def test_await_resolution_times_out_without_an_answer():
    out = await_resolution(_Store(_request()), "approval_test", 0.05, poll=0.01)
    assert out["state"] == "timeout"


def test_green_ask_under_ask_policy_creates_a_card_a_grant_and_one_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ask_policy", "ask")
    note = tmp_path / "note.txt"
    args = {"path": str(note), "content": "2026-12-04 ROVER was here"}

    info = permission_manager.check("file_write", args=args)
    assert info["decision"] == "ask"
    request = info.get("approval_request") or {}
    assert request, "a green ASK must arrive as a card under ROVER_ASK_POLICY=ask"
    assert "ROVER was here" in request["summary"]

    resolved = permission_manager.approval_resolve(request["id"], "approve", notes="gate 3: the person approved this exact write")
    assert resolved["success"] is True
    assert resolved["grant"]["zone"] == "green"

    retried = permission_manager.approval_retry(request["id"])
    assert retried["success"] is True
    assert note.read_bytes() == b"2026-12-04 ROVER was here"
    assert permission_manager.approvals.get_request(request["id"]).retry_state == "done"

    # The grant was single-use; the same call now needs a new card instead of
    # matching the spent approval.
    again = permission_manager.check("file_write", args=args)
    assert again["decision"] == "ask"
    assert (again.get("approval_request") or {}).get("id") != request["id"]


def test_a_denied_green_ask_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ask_policy", "ask")
    note = tmp_path / "denied.txt"
    args = {"path": str(note), "content": "must not exist"}

    info = permission_manager.check("file_write", args=args)
    request = info.get("approval_request") or {}
    assert request
    permission_manager.approval_resolve(request["id"], "deny", notes="gate 3 deny path: this must not write")

    retried = permission_manager.approval_retry(request["id"])
    assert retried["success"] is False
    assert not note.exists()


class _FakeLLM:
    provider = "fake"
    model_name = "fake"
    last_tools_disabled_reason = None

    def __init__(self, note: Path, deny: bool):
        self.note = note
        self.deny = deny
        self.calls = 0

    def chat(self, messages, tools=None, **kwargs):
        self.calls += 1
        if self.calls == 1:
            return LLMResponse(
                "",
                tool_calls=[
                    {
                        "name": "file_write",
                        "arguments": {"path": str(self.note), "content": "2026-12-04 ROVER was here"},
                    }
                ],
            )
        if self.deny:
            return LLMResponse("The write was denied; no file was created.")
        return LLMResponse("Done. The note is 26 bytes.")


def _resolve_when_it_arrives(decision: str):
    def run():
        deadline = time.time() + 15
        while time.time() < deadline:
            pending = permission_manager.approval_pending()
            if pending:
                request = pending[-1]
                permission_manager.approval_resolve(request["id"], decision, notes=f"gate 3 {decision} path")
                if decision == "approve":
                    permission_manager.approval_retry(request["id"])
                return
            time.sleep(0.05)
        raise AssertionError("no approval card appeared")

    return run


def _run_agent(note: Path, deny: bool):
    agent = RoverAgent(model="ollama/fake", mode="agent")
    agent.llm = _FakeLLM(note, deny=deny)
    agent.max_steps = 8
    events: list[str] = []
    thread = threading.Thread(target=_resolve_when_it_arrives("deny" if deny else "approve"), daemon=True)
    thread.start()
    result = agent._chat_impl(
        f"Make me a note at {note} with today's date and the words ROVER was here, then tell me how many bytes it is.",
        on_event=lambda event_type, data=None: events.append(event_type),
        stream=False,
    )
    thread.join(timeout=5)
    return result, events


def test_agent_continues_after_an_approved_step_and_stops_at_a_denial(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ask_policy", "ask")
    monkeypatch.setattr(config, "approval_wait_seconds", 10)
    # This test is about the approval loop, not the deliberation layer: a
    # refinement call would route to a real provider on the developer's PC.
    monkeypatch.setattr(config, "think_enabled", False)
    monkeypatch.setattr(config, "router2_enabled", False)

    note = tmp_path / "approved.txt"
    result, events = _run_agent(note, deny=False)
    assert note.read_bytes() == b"2026-12-04 ROVER was here"
    assert "26" in str(result.get("response")), result.get("response")
    assert "approval_required" in events
    assert "approval_resolved" in events
    assert result.get("status") == "done"

    note2 = tmp_path / "denied.txt"
    denied, denied_events = _run_agent(note2, deny=True)
    assert not note2.exists()
    assert "approval_resolved" in denied_events
    assert "denied" in str(denied.get("response")).lower()
    assert denied.get("status") == "done"


class _FakeMouse:
    name = "fake-mouse"

    def available(self):
        return {"available": True, "error": None}

    def move(self, x, y):
        return {"ok": True}

    def click(self, x, y, button="left"):
        return {"ok": True}


class _FakeKeyboard:
    name = "fake-keyboard"

    def __init__(self):
        self.typed: list[str] = []

    def available(self):
        return {"available": True, "error": None}

    def type_text(self, text, interval=0.0):
        self.typed.append(text)
        return {"ok": True}

    def press(self, key):
        return {"ok": True}

    def hotkey(self, *keys):
        return {"ok": True}


class _FakeWindows:
    name = "fake-windows"

    def available(self):
        return {"available": True, "error": None}

    def foreground(self):
        return {"ok": True, "title": "note.txt - Notepad", "hwnd": 1, "pid": 1}

    def open_application(self, name, path=None):
        return {"ok": True}

    def focus_window(self, name):
        return {"ok": True}

    def list_windows(self):
        return {"ok": True, "windows": ["note.txt - Notepad"]}


class _AckLLM:
    provider = "fake"
    model_name = "fake"
    last_tools_disabled_reason = None

    def __init__(self):
        self.calls = 0

    def chat(self, messages, tools=None, **kwargs):
        self.calls += 1
        if self.calls == 1:
            return LLMResponse(
                "",
                tool_calls=[{"name": "computer_action", "arguments": {"action": "type", "args": {"text": "ROVER gate 3"}}}],
            )
        return LLMResponse("Typed ROVER gate 3; the acknowledgement was accepted and the keystroke landed.")


def _accept_cards_and_acknowledgements(
    seen_approvals: set[str], seen_acknowledgements: set[str], stop: threading.Event
):
    from core.acknowledgement import get_acknowledgements

    deadline = time.time() + 15
    # Stop when the agent turn under test finishes: the loop reads the global
    # permission manager, so a thread left polling after its test would resolve
    # or retry cards that belong to whatever test runs next.
    while time.time() < deadline and not stop.is_set():
        for request in permission_manager.approval_pending():
            if request["id"] in seen_approvals:
                continue
            seen_approvals.add(request["id"])
            permission_manager.approval_resolve(request["id"], "approve", notes="ack continuation test")
            permission_manager.approval_retry(request["id"])
        for ack in get_acknowledgements().pending():
            if ack["id"] in seen_acknowledgements:
                continue
            seen_acknowledgements.add(ack["id"])
            get_acknowledgements().accept(ack["id"], ack["phrase"], accepted_by="ack continuation test")
        time.sleep(0.02)


def test_an_accepted_acknowledgement_resumes_the_exact_type_call(tmp_path, monkeypatch):
    """A type card, then its named acknowledgement, then the keystroke lands."""
    import core.computer.tools as computer_tools
    from core.computer.controller import ComputerActionController

    monkeypatch.setattr(config, "ask_policy", "ask")
    monkeypatch.setattr(config, "approval_wait_seconds", 10)
    monkeypatch.setattr(config, "think_enabled", False)
    monkeypatch.setattr(config, "router2_enabled", False)

    keyboard = _FakeKeyboard()
    windows = _FakeWindows()
    controller = ComputerActionController(mouse=_FakeMouse(), keyboard=keyboard, window_manager=windows)
    controller.expected_window = {"name": "note.txt - Notepad", "pid": 1}
    monkeypatch.setattr(computer_tools, "ComputerActionController", lambda: controller)

    seen_approvals: set[str] = set()
    seen_acknowledgements: set[str] = set()
    stop = threading.Event()
    thread = threading.Thread(
        target=_accept_cards_and_acknowledgements,
        args=(seen_approvals, seen_acknowledgements, stop),
        daemon=True,
    )
    thread.start()

    agent = RoverAgent(model="ollama/fake", mode="agent")
    agent.llm = _AckLLM()
    agent.max_steps = 8
    events: list[str] = []
    try:
        result = agent._chat_impl(
            "Type ROVER gate 3 into the note, and accept the named confirmation when it appears.",
            on_event=lambda event_type, data=None: events.append(event_type),
            stream=False,
        )
    finally:
        stop.set()
    thread.join(timeout=5)

    assert keyboard.typed == ["ROVER gate 3"]
    assert "acknowledgement_required" in events
    assert "acknowledgement_resolved" in events
    assert result.get("status") == "done", result
