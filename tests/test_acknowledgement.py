"""An action that cannot be undone is refused until the person says so by name.

Transparency is not recovery, and a generic approval is not acceptance of
irrevocability. These tests pin the contract for the one class that has no
inverse — keystrokes and pointer events inside a foreign application:

* it is refused by default, and nothing reaches the desktop;
* it runs only with an acknowledgement that names the action and must be typed
  exactly, is bound to that one call, and is spent by one use;
* the generic approval does not unlock it;
* the journal records who accepted what.
"""

from __future__ import annotations

import pytest

from core.acknowledgement import AcknowledgementStore, phrase_for
from core.undo import UndoJournal


@pytest.fixture
def journal(tmp_path, monkeypatch):
    store = UndoJournal(tmp_path / "journal")
    monkeypatch.setattr("core.undo._journal", store)
    return store


@pytest.fixture
def acknowledgements(tmp_path, monkeypatch):
    store = AcknowledgementStore(tmp_path / "acknowledgements.json")
    import core.acknowledgement as module

    monkeypatch.setattr(module, "_store", store)
    return store


class _Mouse:
    name = "fake-real"

    def __init__(self):
        self.clicks = []

    def available(self):
        return {"available": True}

    def position(self):
        return {"ok": True, "x": 5.0, "y": 6.0}

    def move(self, x, y):
        return {"ok": True}

    def click(self, x, y, button="left", clicks=1):
        self.clicks.append((x, y, button, clicks))
        return {"ok": True, "backend": self.name}

    def scroll(self, amount, x=None, y=None):
        return {"ok": True}


class _Keyboard:
    name = "fake-real"

    def __init__(self):
        self.events = []

    def available(self):
        return {"available": True}

    def type_text(self, text, interval=0.0):
        self.events.append(("type", text))
        return {"ok": True, "backend": self.name}

    def press(self, key):
        self.events.append(("press", key))
        return {"ok": True, "backend": self.name}

    def hotkey(self, *keys):
        self.events.append(("hotkey", keys))
        return {"ok": True, "backend": self.name}


class _Windows:
    name = "fake-real"

    def __init__(self):
        self.foreground_window = {"ok": True, "title": "Notes.txt - Notepad", "pid": 11, "hwnd": 12}

    def available(self):
        return {"available": True}

    def open_application(self, name, path=None):
        return {"ok": True}

    def close_application(self, name):
        return {"ok": True}

    def focus_window(self, name):
        return {"ok": True}

    def list_windows(self):
        return {"ok": True, "windows": ["Notes.txt - Notepad"]}

    def foreground(self):
        return dict(self.foreground_window)


def _controller(journal):
    from core.computer.controller import ComputerActionController
    from core.computer.permissions import ComputerPolicy, EmergencyStop

    keyboard = _Keyboard()
    mouse = _Mouse()
    controller = ComputerActionController(
        mouse=mouse,
        keyboard=keyboard,
        window_manager=_Windows(),
        policy=ComputerPolicy(),
        emergency=EmergencyStop(),
        journal=journal,
    )
    controller.expected_window = {"name": "Notepad", "pid": 11}
    return controller, keyboard, mouse


def _last(journal):
    entries = journal.list(1)
    assert entries, "the attempted action was not journaled"
    return journal.get(entries[0]["id"])


# ---------------------------------------------------------------------------


def test_an_irreversible_action_is_refused_and_nothing_reaches_the_desktop(journal, acknowledgements):
    controller, keyboard, _mouse = _controller(journal)

    record = controller.type_text("hello")

    assert record["ok"] is False
    assert record["decision"] == "acknowledge"
    assert record["acknowledgement_required"] is True
    assert keyboard.events == [], "a refused keystroke must not reach the window"
    assert acknowledgements.pending(), "the refusal must leave a request the person can accept"

    entry = _last(journal)
    assert entry.state == "aborted"
    assert entry.meta.get("acknowledgement_required")


def test_the_confirmation_names_the_action(journal, acknowledgements):
    phrases = {action: phrase_for(action) for action in ("type", "click", "press_key", "close_application")}
    assert phrases["type"] == "TYPE CANNOT BE UNDONE"
    assert phrases["click"] == "CLICK CANNOT BE UNDONE"
    assert phrases["press_key"] == "PRESS KEY CANNOT BE UNDONE"
    assert len(set(phrases.values())) == len(phrases), "each action needs its own words"


def test_the_wrong_phrase_does_not_accept_it(journal, acknowledgements):
    controller, keyboard, _mouse = _controller(journal)
    controller.type_text("hello")
    request = acknowledgements.pending()[0]

    for wrong in ("yes", "TYPE CANNOT BE UNDONE!", "type cannot be undone", ""):
        result = acknowledgements.accept(request["id"], wrong)
        assert result["success"] is False, wrong
        assert "exactly" in result["error"]
    assert keyboard.events == []
    assert controller.type_text("hello")["ok"] is False


def test_the_exact_phrase_accepts_one_call(journal, acknowledgements):
    controller, keyboard, _mouse = _controller(journal)
    controller.type_text("hello")
    request = acknowledgements.pending()[0]

    assert acknowledgements.accept(request["id"], request["phrase"])["success"] is True
    record = controller.type_text("hello")

    assert record["ok"] is True
    assert record["decision"] == "acknowledged"
    assert keyboard.events == [("type", "hello")]


def test_an_acceptance_is_spent_by_one_action(journal, acknowledgements):
    controller, keyboard, _mouse = _controller(journal)
    controller.type_text("hello")
    request = acknowledgements.pending()[0]
    acknowledgements.accept(request["id"], request["phrase"])

    assert controller.type_text("hello")["ok"] is True
    again = controller.type_text("hello")

    assert again["ok"] is False and again["decision"] == "acknowledge"
    assert keyboard.events == [("type", "hello")], "the second call must not reuse the first acceptance"


def test_an_acceptance_for_one_call_does_not_unlock_another(journal, acknowledgements):
    controller, keyboard, _mouse = _controller(journal)
    controller.type_text("hello")
    request = acknowledgements.pending()[0]
    acknowledgements.accept(request["id"], request["phrase"])

    other = controller.type_text("something else")

    assert other["ok"] is False
    assert keyboard.events == []


def test_a_generic_approval_does_not_unlock_it(journal, acknowledgements):
    """The named acceptance is a different question from the ordinary approval."""
    controller, keyboard, _mouse = _controller(journal)

    class _ApprovedEverything:
        def __init__(self):
            self.asked = []

        def check(self, action, args, risk=None):
            self.asked.append(action)
            return {"allowed": True, "pending": False, "reason": "approved"}

    approval = _ApprovedEverything()
    controller.approval = approval
    record = controller.type_text("hello")

    assert approval.asked, "the ordinary approval gate should have been consulted"
    assert record["ok"] is False and record["decision"] == "acknowledge"
    assert keyboard.events == []


def test_the_journal_records_who_accepted_what(journal, acknowledgements):
    controller, _keyboard, _mouse = _controller(journal)
    controller.type_text("hello")
    request = acknowledgements.pending()[0]
    acknowledgements.accept(request["id"], request["phrase"], accepted_by="Rishi")

    controller.type_text("hello")
    entry = _last(journal)

    recorded = entry.meta.get("acknowledged") or {}
    assert recorded.get("id") == request["id"]
    assert recorded.get("phrase") == request["phrase"]
    assert recorded.get("accepted_by") == "Rishi"
    assert recorded.get("accepted_at")
    assert recorded.get("summary", "").startswith("type")

    history = acknowledgements.recent(5)
    used = [item for item in history if item["id"] == request["id"]][0]
    assert used["entry_id"] == entry.id, "the acceptance must point at the journal entry it authorised"


def test_an_expired_acceptance_does_not_unlock(journal, tmp_path, monkeypatch):
    store = AcknowledgementStore(tmp_path / "ack.json", ttl_seconds=0)
    import core.acknowledgement as module

    monkeypatch.setattr(module, "_store", store)
    controller, keyboard, _mouse = _controller(journal)
    controller.type_text("hello")
    request = store.pending()
    assert request == [], "a zero-length acknowledgement is never pending"

    fresh = store.request("computer_action", "type", {"text": "hello", "interval": 0.0, "expect": "Notepad"})
    assert store.accept(fresh["id"], fresh["phrase"])["success"] is False
    assert keyboard.events == []


def test_declining_keeps_it_refused(journal, acknowledgements):
    controller, keyboard, _mouse = _controller(journal)
    controller.type_text("hello")
    request = acknowledgements.pending()[0]

    assert acknowledgements.decline(request["id"])["success"] is True
    assert controller.type_text("hello")["ok"] is False
    assert keyboard.events == []
    still_pending = [item["id"] for item in acknowledgements.pending()]
    assert request["id"] not in still_pending, "a declined request is not pending again"


def test_a_click_is_refused_the_same_way(journal, acknowledgements):
    controller, _keyboard, mouse = _controller(journal)
    record = controller.click(30, 40)

    assert record["ok"] is False and record["decision"] == "acknowledge"
    assert mouse.clicks == []
    request = acknowledgements.pending()[0]
    assert request["action"] == "click" and request["phrase"] == "CLICK CANNOT BE UNDONE"


def test_a_dry_run_needs_no_acceptance_because_nothing_is_sent(tmp_path, monkeypatch):
    """The acceptance guards a real change; a dry run changes nothing."""
    from core.computer.controller import ComputerActionController
    from core.computer.keyboard import DryRunKeyboard
    from core.computer.mouse import DryRunMouse
    from core.computer.permissions import ComputerPolicy, EmergencyStop
    from core.computer.window_manager import DryRunWindowBackend

    store = UndoJournal(tmp_path / "journal")
    monkeypatch.setattr("core.undo._journal", store)
    controller = ComputerActionController(
        mouse=DryRunMouse(),
        keyboard=DryRunKeyboard(),
        window_manager=DryRunWindowBackend(),
        policy=ComputerPolicy(),
        emergency=EmergencyStop(),
        journal=store,
    )
    record = controller.type_text("hello")

    assert record["ok"] is True
    assert record.get("journal") == "dry_run"
    entry = store.get(record["undo_id"])
    assert entry.state == "aborted", "a dry run must never be journaled as an applied action"
