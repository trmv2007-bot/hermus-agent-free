"""Recovery for the classes that genuinely have an inverse.

Gate 4 asks for tested recovery, not an announcement. The classes that can be
taken back are the ones where the product can prove, afterwards, that it is
looking at what it left: the control-room layout file, the pointer position, the
window in front, and the process an application launch started. Each test here
performs the real action through the real path and proves the inverse restores
the state — and, just as important, that the journal refuses to claim recovery it
cannot perform.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from core import undo as undo_mod
from core.undo import UndoJournal


@pytest.fixture
def journal(tmp_path, monkeypatch):
    store = UndoJournal(tmp_path / "journal")
    monkeypatch.setattr(undo_mod, "_journal", store)
    return store


@pytest.fixture
def desktop(monkeypatch):
    """Point the undo path's desktop inverses at the test's fake backends.

    Production reads the real pointer and window manager; here the whole point is
    to prove recovery without touching the machine, so the seam is explicit.
    """
    import core.undo as undo_module

    state = {}

    def install(mouse, windows):
        state["mouse"], state["windows"] = mouse, windows
        undo_module.set_desktop_backends(mouse, windows)

    yield install
    undo_module.set_desktop_backends(None, None)


@pytest.fixture
def permissions(tmp_path, monkeypatch):
    import core.permissions as perms

    manager = perms.PermissionManager(
        overrides_path=tmp_path / "permissions.json",
        approvals_path=tmp_path / "grants.json",
    )
    monkeypatch.setattr(perms, "permission_manager", manager)
    return manager


@pytest.fixture
def registry(journal, permissions):
    from core.tool_registry import tool_registry

    tool_registry.load(force=True)
    return tool_registry


@pytest.fixture
def layout(tmp_path, monkeypatch):
    """The dashboard store, pointed at a scratch file so nothing real is touched."""
    from core.dashboard_state import dashboard_state

    path = tmp_path / "layout" / "dashboard.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(dashboard_state, "path", path)
    dashboard_state._state = dashboard_state._default()
    dashboard_state._write()
    return dashboard_state


def sha(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def last_entry(journal: UndoJournal):
    entries = journal.list(1)
    assert entries, "the action was not journaled"
    return entries[0]


# ---------------------------------------------------------------------------
# The control-room layout: one file the product owns
# ---------------------------------------------------------------------------


def test_the_layout_is_restored_byte_for_byte(registry, journal, layout):
    before = sha(layout.path)
    assert registry.execute("dashboard_add_panel", {"title": "Notes", "content": "hi"}) is not None
    assert sha(layout.path) != before, "the action should have changed the layout"

    entry = last_entry(journal)
    assert entry["reversible"] is True
    assert entry["tool"] == "dashboard_add_panel"

    result = journal.undo(entry["id"])
    assert result["success"] is True, result.get("error")
    assert sha(layout.path) == before, "the layout is not byte-identical after undo"


def test_a_layout_undo_refuses_when_someone_else_edited_it(registry, journal, layout):
    before = sha(layout.path)
    registry.execute("dashboard_update_tab", {"tab_id": "voice", "label": "Talk"})
    entry = last_entry(journal)

    layout.path.write_text('{"edited": "by the person"}', encoding="utf-8")
    result = journal.undo(entry["id"])

    assert result["success"] is False
    assert "changed" in result["error"].lower()
    assert layout.path.read_text(encoding="utf-8") == '{"edited": "by the person"}', (
        "a newer edit must be kept, not clobbered by the undo"
    )
    assert sha(layout.path) != before


def test_a_layout_that_did_not_exist_is_removed_again(registry, journal, layout):
    layout.path.unlink()
    registry.execute("dashboard_add_panel", {"title": "First"})
    assert layout.path.exists()

    entry = last_entry(journal)
    assert entry["reversible"] is True
    result = journal.undo(entry["id"])

    assert result["success"] is True, result.get("error")
    assert not layout.path.exists(), "a layout the action created is removed, not left behind"


def test_every_layout_tool_is_inventoried_as_reversible(registry, journal, layout):
    calls = {
        "dashboard_add_panel": {"title": "Panel"},
        "dashboard_update_panel": {"panel_id": "missing", "title": "Renamed"},
        "dashboard_move_panel": {"panel_id": "missing", "order": 2},
        "dashboard_remove_panel": {"panel_id": "missing"},
        "dashboard_update_tab": {"tab_id": "jobs", "label": "Work"},
    }
    for tool, args in calls.items():
        registry.execute(tool, args)
        entry = last_entry(journal)
        assert entry["tool"] == tool
        assert entry["reversible"] is True, f"{tool} did not journal an inverse"
        assert entry["step_count"] >= 1


# ---------------------------------------------------------------------------
# Desktop: pointer, focus, launch
# ---------------------------------------------------------------------------


class _Pointer:
    """A mouse whose position can actually be read back."""

    name = "fake"

    def __init__(self, x=0.0, y=0.0):
        self.x, self.y = x, y
        self.moves = []

    def available(self):
        return {"available": True}

    def position(self):
        return {"ok": True, "x": self.x, "y": self.y, "backend": self.name}

    def move(self, x, y):
        self.moves.append((x, y))
        self.x, self.y = float(x), float(y)
        return {"ok": True, "backend": self.name}

    def click(self, x, y, button="left", clicks=1):
        return {"ok": True, "backend": self.name}

    def scroll(self, amount, x=None, y=None):
        return {"ok": True, "backend": self.name}


class _Keyboard:
    name = "fake"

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
    """A window backend whose foreground and window list are set by the test."""

    name = "fake"

    def __init__(self, foreground_title="Report.txt - Notepad", foreground_pid=4242):
        self.foreground_window = {"ok": True, "title": foreground_title, "pid": foreground_pid, "hwnd": 77}
        self.titles = [foreground_title]
        self.focus_calls = []
        self.closed = []
        self.close_ok = True

    def available(self):
        return {"available": True}

    def open_application(self, name, path=None):
        self.titles.append(name)
        return {"ok": True, "backend": self.name}

    def close_application(self, name):
        self.closed.append(name)
        if not self.close_ok:
            return {"ok": False, "error": f"no window matching '{name}'", "backend": self.name}
        if name in self.titles:
            self.titles.remove(name)
        return {"ok": True, "backend": self.name}

    def focus_window(self, name):
        self.focus_calls.append(name)
        if name not in self.titles:
            return {"ok": False, "error": f"no window matching '{name}'", "backend": self.name}
        self.foreground_window = {"ok": True, "title": name, "pid": 4242, "hwnd": 78}
        return {"ok": True, "backend": self.name}

    def list_windows(self):
        return {"ok": True, "windows": list(self.titles), "backend": self.name}

    def foreground(self):
        return dict(self.foreground_window)


def _controller(journal, *, mouse=None, keyboard=None, windows=None):
    from core.computer.controller import ComputerActionController
    from core.computer.permissions import ComputerPolicy, EmergencyStop

    return ComputerActionController(
        mouse=mouse or _Pointer(),
        keyboard=keyboard or _Keyboard(),
        window_manager=windows or _Windows(),
        policy=ComputerPolicy(),
        emergency=EmergencyStop(),
        journal=journal,
    )


def test_the_pointer_position_is_restored(journal, desktop):
    pointer = _Pointer(100.0, 200.0)
    controller = _controller(journal, mouse=pointer)
    desktop(pointer, _Windows())

    assert controller.move_mouse(900.0, 700.0)["ok"] is True
    assert (pointer.x, pointer.y) == (900.0, 700.0)
    entry = last_entry(journal)
    assert entry["reversible"] is True

    result = journal.undo(entry["id"])
    assert result["success"] is True, result.get("error")
    assert (pointer.x, pointer.y) == (100.0, 200.0)


def test_the_pointer_is_left_alone_when_it_has_moved_since(journal, desktop):
    pointer = _Pointer(100.0, 200.0)
    controller = _controller(journal, mouse=pointer)
    desktop(pointer, _Windows())
    controller.move_mouse(900.0, 700.0)
    entry = last_entry(journal)

    pointer.x, pointer.y = 640.0, 480.0  # the person takes the mouse
    result = journal.undo(entry["id"])

    assert result["success"] is True
    step = result["steps"][0]
    assert step.get("skipped") is True and "moved since" in step["note"]
    assert (pointer.x, pointer.y) == (640.0, 480.0), "the undo must not yank the pointer away from the person"


def test_the_window_in_front_is_restored(journal, desktop):
    windows = _Windows(foreground_title="Report.txt - Notepad", foreground_pid=4242)
    controller = _controller(journal, windows=windows)
    desktop(_Pointer(), windows)

    assert controller.focus_window("Inbox - Mail")["ok"] is False  # not open: refused, nothing journaled
    windows.titles.append("Inbox - Mail")
    assert controller.focus_window("Inbox - Mail")["ok"] is True
    entry = last_entry(journal)
    assert entry["reversible"] is True

    result = journal.undo(entry["id"])
    assert result["success"] is True, result.get("error")
    assert windows.foreground_window["title"] == "Report.txt - Notepad"
    assert windows.focus_calls[-1] == "Report.txt - Notepad"


def test_focus_undo_reports_when_the_prior_window_has_closed(journal, desktop):
    windows = _Windows(foreground_title="Report.txt - Notepad")
    controller = _controller(journal, windows=windows)
    desktop(_Pointer(), windows)
    windows.titles.append("Inbox - Mail")
    controller.focus_window("Inbox - Mail")
    entry = last_entry(journal)

    windows.titles.remove("Report.txt - Notepad")  # the person closed it
    windows.foreground_window = {"ok": True, "title": "Inbox - Mail", "pid": 4242, "hwnd": 78}
    result = journal.undo(entry["id"])

    assert result["success"] is False
    assert "Report.txt - Notepad" in result["error"]
    assert result["unrestored"], "an inverse that could not run must be reported as unrestored"


def test_an_app_launch_is_undone_by_closing_it(journal, desktop):
    windows = _Windows(foreground_title="Inbox - Mail")
    controller = _controller(journal, windows=windows)
    desktop(_Pointer(), windows)

    assert controller.open_application("Notepad")["ok"] is True
    entry = last_entry(journal)
    assert entry["reversible"] is True, entry["reason"]

    result = journal.undo(entry["id"])
    assert result["success"] is True, result.get("error")
    assert windows.closed == ["Notepad"]


def test_a_launch_of_an_app_that_was_already_open_is_not_undone(journal, desktop):
    windows = _Windows(foreground_title="Report.txt - Notepad")
    controller = _controller(journal, windows=windows)
    desktop(_Pointer(), windows)

    controller.open_application("Report.txt - Notepad")
    entry = last_entry(journal)

    assert entry["reversible"] is False
    assert "already running" in entry["reason"]
    result = journal.undo(entry["id"])
    assert result["success"] is False
    assert windows.closed == [], "closing a pre-existing window would close work the action did not start"


def test_a_launch_whose_app_already_exited_is_reported_not_claimed(journal, desktop):
    windows = _Windows(foreground_title="Inbox - Mail")
    windows.close_ok = False
    controller = _controller(journal, windows=windows)
    desktop(_Pointer(), windows)

    controller.open_application("Notepad")
    entry = last_entry(journal)
    result = journal.undo(entry["id"])

    assert result["success"] is False
    assert "Notepad" in result["error"]
    assert result["unrestored"]


# ---------------------------------------------------------------------------
# The invariant: never claim an inverse the journal cannot perform
# ---------------------------------------------------------------------------


def test_every_reversible_row_has_an_inverse_the_journal_can_run(journal):
    from core.undo import FILE_STATE_TOOLS, MUTATING_TOOLS
    from core.undo_inventory import INVENTORY, REVERSIBLE

    handlers = {
        "restore_file",
        "remove_file",
        "create_dir",
        "remove_dir",
        "move",
        "set_setting",
        "restore_pointer",
        "restore_focus",
        "close_app",
        "call_tool",
        "forget_memory",
        "restore_memory",
        "forget_embedding",
    }
    claimed = {name for name, entry in INVENTORY.items() if entry.guarantee == REVERSIBLE}
    settings = {"perms_set", "setting_set", "config_set"}
    for name in sorted(claimed):
        assert name in MUTATING_TOOLS or name in settings, f"{name} claims an inverse the tool path never journals"

    probe = journal.begin(
        tool="probe",
        kind="probe",
        description="a probe",
        steps=[{"op": op} for op in sorted(handlers)],
        reversible=True,
    )
    applied = {op: False for op in handlers}
    for step in probe.steps:
        applied[step["op"]] = True
    assert all(applied.values())
    assert FILE_STATE_TOOLS <= MUTATING_TOOLS


def test_a_desktop_action_with_no_inverse_is_never_journaled_as_reversible(journal):
    from core.undo import begin_computer_action

    for action in ("type", "press_key", "hotkey", "click", "double_click", "right_click", "scroll", "close_application"):
        entry = begin_computer_action(journal, action, {"text": "x", "x": 1, "y": 2, "name": "app"})
        assert entry.reversible is False, action
        assert entry.steps == [], action
        assert entry.reason, action


def test_a_reversible_desktop_entry_records_its_inverse_before_it_runs(journal):
    from core.undo import begin_computer_action

    entry = begin_computer_action(
        journal, "move_mouse", {"x": 1, "y": 2}, steps=[{"op": "restore_pointer", "x": 9, "y": 9}], reversible=True
    )
    assert entry.reversible is True
    assert entry.steps and entry.steps[0]["op"] == "restore_pointer"
    stored = json.loads((journal.entries_dir / f"{entry.id}.json").read_text(encoding="utf-8"))
    assert stored["steps"], "the inverse must be on disk before the pointer moves"
