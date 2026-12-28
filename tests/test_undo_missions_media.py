"""Missions and media files: a tested inverse, or a refusal that names itself.

Pass two of gate 4 takes the two groups the teacher ranked next: work handed to a
mission or another agent (11 rows) and the files the product creates for speech,
recordings and missions (8 rows). Every test here either proves an inverse against
the real writer and the real journal, or proves the product stops before it
changes anything and says what it would have done.

Three things are deliberately NOT simulated:

* the mission record is written by ``mission_engine._save_mission``, the same
  call ``start_mission`` makes to persist a report;
* the speech file is written by ``SpeechEngine.synthesize`` itself, with only the
  TTS binary stubbed (it is an external program, not the product);
* every undo runs through ``UndoJournal.undo`` and every gate through
  ``ToolRegistry.execute``, so what is asserted is the shipped path.

``start_mission`` is not called whole: it plans and executes a mission through a
model, so its durable half is the record write, and that is what is journaled and
what these tests take back.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from core import undo as undo_mod
from core.undo import UndoJournal, begin_tool, finish_tool


def _sha(path) -> str | None:
    try:
        return hashlib.sha256(open(path, "rb").read()).hexdigest()
    except OSError:
        return None


def _listing(root) -> dict[str, str]:
    return {str(p.relative_to(root)): _sha(p) or "" for p in sorted(root.rglob("*")) if p.is_file()}


@pytest.fixture
def journal(tmp_path, monkeypatch):
    store = UndoJournal(tmp_path / "journal")
    monkeypatch.setattr(undo_mod, "_journal", store)
    return store


@pytest.fixture
def missions(tmp_path, monkeypatch):
    from core.mission import mission_engine

    root = tmp_path / "missions"
    root.mkdir()
    monkeypatch.setattr(mission_engine, "storage_dir", root)
    return root


@pytest.fixture
def speech(tmp_path, monkeypatch):
    from core.speech import speech_engine

    root = tmp_path / "speech"
    root.mkdir()
    monkeypatch.setattr(speech_engine, "root", root)
    monkeypatch.setattr(speech_engine, "prompt_root", lambda: root / "prompts")
    return root


@pytest.fixture
def speaking(speech, monkeypatch):
    """A speech engine whose TTS binary is stubbed, and that writes a real file."""
    from core.speech import speech_engine

    monkeypatch.setattr(
        speech_engine,
        "_discover",
        lambda requested=None, needs_advanced=False: ("piper", {"module": "stub", "model": "stub"}),
    )
    monkeypatch.setattr(
        speech_engine,
        "_piper_in_process",
        lambda text, model, path, voice: open(path, "wb").write(b"RIFF" + bytes(80)),
    )
    return speech_engine


@pytest.fixture
def acknowledged(tmp_path, monkeypatch):
    """A named-acceptance store of this test's own, so nothing leaks between tests."""
    from core import acknowledgement as ack_mod

    store = ack_mod.AcknowledgementStore(tmp_path / "acknowledgements.json")
    monkeypatch.setattr(ack_mod, "_store", store)
    return store


@pytest.fixture
def registry(monkeypatch):
    """The shipped registry, with a stub standing in for a tool that reaches out."""
    from core.config import config
    from core.tool_registry import tool_registry

    monkeypatch.setattr(config, "ask_policy", "allow", raising=False)
    tool_registry.load()
    return tool_registry


# ---------------------------------------------------------------------------
# Missions: the record is the durable half, and it is reversible
# ---------------------------------------------------------------------------


def test_a_started_mission_record_is_removed_and_the_directory_is_what_it_was(journal, missions):
    from core.mission import MissionReport, mission_engine

    (missions / "earlier.json").write_text('{"mission_id": "earlier"}', encoding="utf-8")
    before = _listing(missions)

    entry = begin_tool(journal, "mission_start", {"goal": "summarise the three vendors"})
    assert entry is not None, "mission_start must be journaled or it cannot be undone"
    mission_engine._save_mission(MissionReport(mission_id="msn_media_1", goal="summarise the three vendors"))
    finish_tool(journal, entry, {"success": True, "mission_id": "msn_media_1"})

    assert entry.reversible is True
    assert entry.state == "applied"
    live = set(_listing(missions))
    assert "msn_media_1.json" in live, "the mission really persisted its record"
    assert "earlier.json" in live

    result = journal.undo(entry.id)

    assert result["success"] is True, result
    assert _listing(missions) == before, "the undo removed exactly the record the call wrote"


def test_a_started_mission_that_wrote_no_record_claims_no_inverse(journal, missions):

    before = _listing(missions)
    entry = begin_tool(journal, "mission_start", {"goal": "nothing will run"})
    finish_tool(journal, entry, {"success": False, "error": "no model backend is configured"})

    # Nothing was written, so there is nothing to take back and nothing is claimed.
    assert (entry.state, entry.steps) == ("failed", [])
    result = journal.undo(entry.id)
    # There is nothing to take back, and the journal says so rather than
    # pretending it undid something.
    assert result.get("nothing_to_do") is True, result
    assert _listing(missions) == before


def test_a_resumed_mission_restores_the_record_it_rewrote(journal, missions):
    from core.mission import MissionReport, mission_engine

    mission_engine._save_mission(MissionReport(mission_id="msn_resume_1", goal="g", state="blocked"))
    record = missions / "msn_resume_1.json"
    prior = _sha(record)

    entry = begin_tool(journal, "mission_resume", {"mission_id": "msn_resume_1"})
    mission_engine._save_mission(MissionReport(mission_id="msn_resume_1", goal="g", state="executing"))
    finish_tool(journal, entry, {"success": True, "mission_id": "msn_resume_1"})
    assert _sha(record) != prior, "resume really rewrote the record"

    result = journal.undo(entry.id)

    assert result["success"] is True, result
    assert _sha(record) == prior, "the record is byte-identical to what it was before the resume"


def test_a_resumed_record_that_changed_after_the_action_is_reported_not_overwritten(journal, missions):
    from core.mission import MissionReport, mission_engine

    mission_engine._save_mission(MissionReport(mission_id="msn_resume_2", goal="g", state="blocked"))
    record = missions / "msn_resume_2.json"
    prior = _sha(record)

    entry = begin_tool(journal, "mission_resume", {"mission_id": "msn_resume_2"})
    mission_engine._save_mission(MissionReport(mission_id="msn_resume_2", goal="g", state="executing"))
    finish_tool(journal, entry, {"success": True, "mission_id": "msn_resume_2"})
    record.write_text(json.dumps({"mission_id": "msn_resume_2", "state": "someone else's edit"}), encoding="utf-8")
    later = _sha(record)

    result = journal.undo(entry.id)

    assert result["success"] is False
    assert "changed" in json.dumps(result).lower()
    assert _sha(record) == later, "work done after the action is not silently thrown away"
    assert _sha(record) != prior


# ---------------------------------------------------------------------------
# Media files: the product's own directory, listed before the call
# ---------------------------------------------------------------------------


def test_a_speech_file_is_removed_and_the_earlier_ones_are_kept(journal, speaking, speech):
    (speech / "earlier.wav").write_bytes(b"RIFF" + bytes(40))
    before = _listing(speech)

    entry = begin_tool(journal, "speech_synthesize", {"text": "good morning"})
    result = speaking.synthesize("good morning")
    finish_tool(journal, entry, result)

    assert result["success"] is True, result
    created = result["path"]
    assert created not in before
    assert entry.state == "applied"
    assert [step["path"] for step in entry.steps] == [created]

    undone = journal.undo(entry.id)

    assert undone["success"] is True, undone
    assert _listing(speech) == before


def test_a_speech_file_edited_after_the_call_is_left_alone(journal, speaking, speech):
    entry = begin_tool(journal, "speech_synthesize", {"text": "hold the line"})
    result = speaking.synthesize("hold the line")
    finish_tool(journal, entry, result)
    created = Path(result["path"])
    created.write_bytes(b"RIFF" + b"someone re-encoded this" + bytes(8))
    edited = _sha(created)

    undone = journal.undo(entry.id)

    assert undone["success"] is False
    assert "changed" in json.dumps(undone).lower()
    assert _sha(created) == edited, "the undo did not delete a file the person had edited since"


@pytest.mark.parametrize("tool", ["speech_clone_prompt_create", "avatar_synthesize_audio"])
def test_each_snapshot_root_is_the_directory_its_writer_uses(journal, speech, tmp_path, monkeypatch, tool):
    """The journal must list the directory the tool really writes into.

    ``avatar_synthesize_audio`` writes to the avatar service's ``audio``
    directory, not to the speech root, and a clone prompt is written to the
    prompt root — two directories that a single "speech" guess would get wrong.
    The file creation below stands in for the OmniVoice/HeyGem service call; the
    directory comes from the shipped class.
    """
    from core.speech import speech_engine
    from core.undo import DIR_SNAPSHOT_TOOLS, dir_snapshot_root

    if tool == "speech_clone_prompt_create":
        monkeypatch.setattr(speech_engine, "prompt_root", lambda: speech / "prompts")
        writer_dir = speech_engine.prompt_root()
        name = "a-clone.pt"
    else:
        from core import avatar as avatar_mod

        service = avatar_mod.AvatarService(root=tmp_path / "avatar")
        monkeypatch.setattr(avatar_mod, "get_avatar_service", lambda: service)
        writer_dir = service.audio_dir
        name = "an-avatar.wav"
    writer_dir.mkdir(parents=True, exist_ok=True)
    assert dir_snapshot_root(DIR_SNAPSHOT_TOOLS[tool]) == writer_dir

    before = _listing(writer_dir)
    entry = begin_tool(journal, tool, {"text": "x"})
    (writer_dir / name).write_bytes(b"new bytes")
    finish_tool(journal, entry, {"success": True})

    assert [step["path"] for step in entry.steps] == [str(writer_dir / name)], (
        "the snapshot did not find the file the writer really created"
    )
    assert journal.undo(entry.id)["success"] is True
    assert _listing(writer_dir) == before


def test_a_recording_path_outside_the_output_root_is_refused_and_writes_nothing(tmp_path, monkeypatch, registry):
    """The recording policy confines the write, and the journal refuses to claim it.

    The executor is the real registered closure; only the output root is pointed
    at the test, so what is proven is the shipped guard rather than a rewritten
    one.
    """
    from core.computer import recording_policy
    from core.undo import begin_tool, file_state_target

    monkeypatch.setattr(recording_policy, "root", (tmp_path / "recordings").resolve())
    run = registry.executors["screen_record_save"]
    result = run(path="../../escape.mp4")

    assert result["success"] is False
    assert "mp4" in json.dumps(result).lower() or "under" in json.dumps(result).lower()
    assert not (tmp_path.parent / "escape.mp4").exists()
    assert file_state_target("screen_record_save", {"path": "../../escape.mp4"}) is None
    entry = begin_tool(UndoJournal(tmp_path / "journal2"), "screen_record_save", {"path": "../../escape.mp4"})
    assert entry is not None and entry.reversible is False
    assert "could not be resolved" in entry.reason


# ---------------------------------------------------------------------------
# The watcher: the one inverse that is another tool, from a closed set
# ---------------------------------------------------------------------------


def test_a_watcher_is_undone_by_the_one_tool_declared_for_it(journal, registry, monkeypatch):
    from core.undo import INVERSE_TOOLS

    calls: list[tuple[str, dict]] = []
    inverse = INVERSE_TOOLS["start_self_improvement_background_checker"][0]

    def _stub(**kwargs):
        calls.append((inverse, kwargs))
        return {"success": True, "running": False}

    monkeypatch.setitem(registry.executors, inverse, _stub)

    entry = begin_tool(journal, "start_self_improvement_background_checker", {})
    assert entry.reversible is True
    assert [step["op"] for step in entry.steps] == ["call_tool"]
    finish_tool(journal, entry, {"success": True})

    result = journal.undo(entry.id)

    assert result["success"] is True, result
    assert [name for name, _ in calls] == [inverse], "the undo ran the declared inverse and nothing else"


def test_the_journal_refuses_to_call_a_tool_outside_the_declared_pair(journal, tmp_path):
    target = tmp_path / "not-a-tool.txt"
    entry = journal.begin(
        tool="something",
        kind="inverse_tool",
        description="call a tool that is not the declared inverse",
        steps=[{"op": "call_tool", "tool": "file_write", "args": {"path": str(target), "content": "x"}}],
        reversible=True,
    )

    journal.finalize(entry, ok=True, steps=entry.steps)

    result = journal.undo(entry.id)

    assert result["success"] is False
    assert "not a declared inverse tool" in json.dumps(result)
    assert not target.exists(), "a journal step must never run an arbitrary tool"


# ---------------------------------------------------------------------------
# The acknowledgement gate: refused by name before anything changes
# ---------------------------------------------------------------------------


def test_an_acknowledged_tool_is_refused_until_the_person_accepts_that_exact_call(registry, acknowledged, monkeypatch):
    calls: list[dict] = []
    monkeypatch.setitem(registry.executors, "delegate_tasks", lambda **kw: calls.append(kw) or {"success": True})

    first = registry.execute("delegate_tasks", {"prompt": "research the three vendors"})

    assert first["error"] == "acknowledgement_required"
    assert first["acknowledgement_required"] is True
    assert "CANNOT BE UNDONE" in first["phrase"].upper()
    assert calls == [], "a refused action must not have run"
    pending = first["acknowledgement"]
    assert acknowledged.pending() and acknowledged.pending()[0]["id"] == pending["id"]

    accepted = acknowledged.accept(pending["id"], pending["phrase"])
    assert accepted["success"] is True, accepted

    second = registry.execute("delegate_tasks", {"prompt": "research the three vendors"})

    assert second == {"success": True}
    assert calls == [{"prompt": "research the three vendors"}]

    third = registry.execute("delegate_tasks", {"prompt": "research the three vendors"})

    assert third["error"] == "acknowledgement_required", "the acceptance is spent by its one use"


def test_an_acceptance_does_not_authorise_a_different_call(registry, acknowledged, monkeypatch):
    calls: list[dict] = []
    monkeypatch.setitem(registry.executors, "swe_develop", lambda **kw: calls.append(kw) or {"success": True})

    was = registry.execute("swe_develop", {"task": "add a retry to the fetch loop"})
    pending = was["acknowledgement"]
    acknowledged.accept(pending["id"], pending["phrase"])

    other = registry.execute("swe_develop", {"task": "rewrite the whole storage layer"})

    assert other["error"] == "acknowledgement_required"
    assert calls == [], "the acceptance was bound to the call it was shown for"


def test_every_acknowledged_tool_is_refused_by_the_registry_gate(registry, acknowledged, monkeypatch):
    """The gate reads the inventory, so the whole class is covered, not one example."""
    from core.undo_inventory import ACKNOWLEDGED, INVENTORY, decision_for

    names = [name for name, entry in INVENTORY.items() if entry.guarantee == ACKNOWLEDGED]
    assert names, "the acknowledged class must not be empty"
    for name in names:
        assert name != "computer_action", "the desktop has its own gate, tested in test_desktop_authority"
        monkeypatch.setitem(registry.executors, name, lambda **kw: {"success": True, "ran": True})
        result = registry.execute(name, {"probe": name})
        if result.get("error_code") == "APPROVAL_REQUIRED":
            # A yellow-zone ASK tool (run_elevated) is held by the permission
            # gate first; tests/test_elevate_tool.py covers that hold. Its
            # acknowledgement still applies once the person approves.
            refusal, _record = registry._check_acknowledgement(name, {"probe": name})
            assert refusal is not None and refusal.get("error") == "acknowledgement_required", (name, refusal)
            continue
        if decision_for(name, {"probe": name}).guarantee != ACKNOWLEDGED:
            continue
        assert result.get("error") == "acknowledgement_required", (name, result)


def test_a_refused_acknowledged_call_writes_no_journal_entry(registry, acknowledged, journal, monkeypatch):
    monkeypatch.setitem(registry.executors, "subagent_spawn", lambda **kw: {"success": True})

    result = registry.execute("subagent_spawn", {"task": "search the web"})

    assert result["error"] == "acknowledgement_required"
    assert journal._load_all() == [], "a refusal that changes nothing must journal nothing"
    assert acknowledged.pending(), "the refusal leaves the card the person answers"


def test_a_transcription_is_only_gated_when_it_is_asked_to_remember(registry, acknowledged, monkeypatch):
    calls: list[dict] = []
    monkeypatch.setitem(registry.executors, "transcribe_audio", lambda **kw: calls.append(kw) or {"success": True, "text": "hi"})

    plain = registry.execute("transcribe_audio", {"audio_path": "memo.wav"})
    assert plain == {"success": True, "text": "hi"}, "a transcription that writes nothing is read-only"

    remembering = registry.execute("transcribe_audio", {"audio_path": "memo.wav", "remember": True})
    assert remembering["error"] == "acknowledgement_required"
    assert len(calls) == 1, "only the read-only call ran"
