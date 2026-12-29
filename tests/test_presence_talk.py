"""What the answer is about: resolution rules and the indiroverr's promise.

The point of these tests is the *refusal* side as much as the match: a wrong
point is worse than no point, so ambiguity, short terms and unnameable windows
are all asserted to produce no movement at all.
"""

from __future__ import annotations

import pytest

from core import presence_talk
from presence_app import references


def window(title: str, process: str = "app.exe", rect=(100, 100, 800, 600), hwnd: int = 1) -> references.WindowRef:
    return references.WindowRef(
        title=title,
        process=process,
        rect={"x": float(rect[0]), "y": float(rect[1]), "w": float(rect[2]), "h": float(rect[3])},
        hwnd=hwnd,
    )


NOTEPAD = window("notes.txt - Notepad", "notepad.exe", (120, 160, 700, 500), 11)
BROWSER = window("Capy — a thread", "chrome.exe", (0, 0, 1920, 1080), 22)
CODE = window("gateway.py - Visual Studio Code", "code.exe", (40, 40, 1200, 800), 33)


# --------------------------------------------------------------------- naming
def test_the_answer_can_name_a_window_by_its_application():
    ref, why = references.resolve("I opened Notepad and typed the line.", [NOTEPAD, BROWSER])
    assert ref is not None
    assert ref.window.hwnd == NOTEPAD.hwnd
    assert why["reason"] == "named"


def test_the_answer_can_name_a_window_by_its_document_title():
    ref, _ = references.resolve('The file "notes.txt" is the one you meant.', [NOTEPAD, BROWSER])
    assert ref is not None and ref.window.hwnd == NOTEPAD.hwnd


def test_matching_is_case_insensitive_and_whole_word():
    ref, _ = references.resolve("you mean NOTEPAD", [NOTEPAD])
    assert ref is not None
    ref, why = references.resolve("the notepadplusplusisgreat plugin", [NOTEPAD])
    assert ref is None and why["reason"] == "no window named"


def test_short_words_never_name_a_window():
    tiny = window("cmd - Prompt", "cmd.exe")
    ref, why = references.resolve("use the cmd", [tiny])
    assert ref is None, "a three-letter word is a sentence, not a window"


def test_system_and_our_own_windows_are_never_targets():
    ref, _ = references.resolve("Program Manager is where it lives", [window("Program Manager", "explorer.exe")])
    assert ref is None
    overlay = window("ROVER · presence", "electron.exe", (0, 0, 1920, 1080))
    ref, _ = references.resolve("ROVER presence", [overlay])
    assert ref is None


def test_a_tie_between_two_windows_is_refused_not_guessed():
    one = window("Report - Editor", "editor.exe", hwnd=1)
    two = window("Report - Viewer", "viewer.exe", hwnd=2)
    ref, why = references.resolve("I updated the Report for you.", [one, two])
    assert ref is None
    assert why["reason"] == "more than one window matches"
    assert len(why["candidates"]) == 2


def test_the_longer_name_wins_when_one_window_is_named_more_specifically():
    ref, why = references.resolve("the notes.txt file", [NOTEPAD, window("Notepad", "notepad.exe", hwnd=99)])
    assert ref is not None and why["term"] == "notes.txt"


def test_tiny_or_untitled_windows_are_not_subjects():
    assert references.usable(window("", "x.exe")) is False
    assert references.usable(window("Tiny", "x.exe", (0, 0, 40, 40))) is False
    assert references.usable(NOTEPAD) is True


def test_the_sentence_names_the_window_in_the_persons_words():
    sentence = references.sentence_for(NOTEPAD)
    assert "notes.txt - Notepad" in sentence
    assert sentence.endswith(".")


# ---------------------------------------------------------------- the journey
class FakeBridge:
    def __init__(self):
        self.calls: list[tuple[str, object]] = []

    def snapshot(self):
        return {"displays": [{"index": 0, "bounds": {"x": 0, "y": 0, "w": 1920, "h": 1080}}]}

    def set_state(self, state, **kwargs):
        self.calls.append(("state", state))

    def cursor(self, payload):
        self.calls.append(("cursor", payload["mode"]))

    def point(self, rect, **kwargs):
        self.calls.append(("point", dict(rect)))

    def say(self, text, **kwargs):
        self.calls.append(("say", text))

    def retract(self):
        self.calls.append(("retract", None))


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(presence_talk, "TRAVEL_MS", 20)
    monkeypatch.setattr(presence_talk, "HOLD_MS", 20)
    monkeypatch.setattr(presence_talk, "POINT_TTL_MS", 40)


def test_a_named_window_is_pointed_at_and_the_character_walks_home():
    bridge = FakeBridge()
    record = presence_talk.indicate("I typed that into Notepad.", bridge=bridge, windows=[NOTEPAD, BROWSER])
    assert record["pointed"] is True
    kinds = [kind for kind, _ in bridge.calls]
    legs = [value for kind, value in bridge.calls if kind == "cursor"]
    assert legs == ["take", "hold", "home"], "out, stay while the sentence is up, then home"
    assert ("cursor", "take") == bridge.calls[kinds.index("cursor")]
    assert "point" in kinds and "say" in kinds
    assert "retract" in kinds, "the ring is taken down when it is done"
    assert bridge.calls[-1] == ("state", "idle"), "and it settles back to resting"
    assert kinds.index("retract") < len(kinds) - 1


def test_an_answer_that_names_nothing_leaves_the_character_where_it_is():
    bridge = FakeBridge()
    record = presence_talk.indicate("Two plus two is four.", bridge=bridge, windows=[NOTEPAD, BROWSER])
    assert record["pointed"] is False
    assert record["reason"] == "no window named"
    assert bridge.calls == [], "no movement, no subtitle, no ring"


def test_an_ambiguous_answer_does_not_move_either():
    bridge = FakeBridge()
    one = window("Report - Editor", "editor.exe", hwnd=1)
    two = window("Report - Viewer", "viewer.exe", hwnd=2)
    record = presence_talk.indicate("Your Report is ready.", bridge=bridge, windows=[one, two])
    assert record["pointed"] is False
    assert record["reason"] == "more than one window matches"
    assert bridge.calls == []


def test_the_kill_switch_does_nothing_at_all(monkeypatch):
    monkeypatch.setenv("ROVER_PRESENCE_TALK", "0")
    bridge = FakeBridge()
    record = presence_talk.indicate("Notepad is open.", bridge=bridge, windows=[NOTEPAD])
    assert record["pointed"] is False
    assert bridge.calls == []


def test_the_anchor_sits_inside_the_window_near_the_dock():
    x, y = presence_talk.anchor_for({"x": 100.0, "y": 100.0, "w": 800.0, "h": 600.0})
    assert 100 < x < 900 and 100 < y < 700
    assert x > 500 and y > 400, "it settles at the bottom-right corner, nearest the dock"


def test_after_answer_never_raises_on_a_broken_bridge(monkeypatch):
    class Broken:
        def snapshot(self):
            raise RuntimeError("no bridge")

    monkeypatch.setattr(presence_talk, "_bridge", lambda: Broken())
    presence_talk.after_answer("Notepad is open.")  # must not raise


def test_a_queued_turn_holds_points_until_the_answer_and_then_talks(monkeypatch):
    from gateway import handlers

    events: list[tuple[str, str]] = []

    class TurnBridge:
        def begin_turn(self):
            events.append(("begin", ""))

        def end_turn(self):
            events.append(("end", ""))

    class Ctx:
        payload = {"text": "move the mouse pointer", "prefer": "auto"}

        def emit(self, *_args, **_kwargs):
            return None

    monkeypatch.setattr("presence_app.bridge.get_presence_bridge", lambda: TurnBridge())
    monkeypatch.setattr(
        handlers,
        "_runtime_execute",
        lambda _ctx, **_kwargs: (events.append(("run", "")), {"response": "I moved the pointer."})[1],
    )
    monkeypatch.setattr(presence_talk, "after_answer", lambda answer: events.append(("answer", answer)))

    result = handlers.make_runtime_turn_handler(lambda *_args, **_kwargs: None)(Ctx())

    assert result["response"] == "I moved the pointer."
    assert [name for name, _ in events] == ["begin", "run", "end", "answer"]
    assert events[-1][1] == "I moved the pointer."
