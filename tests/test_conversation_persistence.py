"""The Room's old lines survive a reload, a restart and a Stop.

Before: ConversationManager held turns in a plain dict with a 30-turn deque,
so every gateway restart wiped the room, and a stopped run dropped its answer
(the stop event popped the scratch record before the answer arrived). Now the
turns are written beside the other data, first sight of an old session is
rebuilt from the job journal, and only the actual end of a run records it.
"""

from __future__ import annotations

import json
import uuid

from core.conversation import ConversationManager
from core.run_events import run_bus


def _manager(tmp_path, **kwargs):
    return ConversationManager(storage_dir=tmp_path / "conversations", **kwargs)


def test_turns_survive_a_new_manager_on_the_same_storage(tmp_path):
    first = _manager(tmp_path)
    first.add_turn("room_a", "user", "hello there")
    first.add_turn("room_a", "assistant", "hi - what do you need?")
    first._sink_remove()

    again = _manager(tmp_path)
    try:
        turns = again.snapshot("room_a")["turns"]
        assert [(t["role"], t["text"]) for t in turns] == [
            ("user", "hello there"),
            ("assistant", "hi - what do you need?"),
        ]
        again.add_turn("room_a", "user", "second question")
    finally:
        again._sink_remove()

    third = _manager(tmp_path)
    try:
        texts = [t["text"] for t in third.snapshot("room_a")["turns"]]
        assert texts == ["hello there", "hi - what do you need?", "second question"]
    finally:
        third._sink_remove()


def test_evicted_sessions_are_read_back_from_disk(tmp_path):
    manager = _manager(tmp_path, max_sessions=20)
    try:
        for i in range(21):
            manager.add_turn(f"room_{i}", "user", f"question {i}")
        # The first session was pushed out of memory by the 21st; asking again
        # reloads it instead of handing back an empty room.
        assert manager.snapshot("room_0")["turns"][0]["text"] == "question 0"
    finally:
        manager._sink_remove()


def _journal_line(**fields):
    return json.dumps(fields)


def test_journal_rebuilds_an_old_session_when_no_file_exists(tmp_path):
    journal = tmp_path / "jobs.jsonl"
    lines = [
        "not json at all",
        # Written out of order on purpose: the rebuild orders by timestamp.
        _journal_line(ts="2026-12-15T00:14:56+05:30", job_id="job_b", event="queued", kind="runtime.turn",
                      run_id="run_b", data={"text": "second question", "session_id": "room_old", "platform": "web"}),
        _journal_line(ts="2026-12-15T00:14:51+05:30", job_id="job_a", event="queued", kind="runtime.turn",
                      run_id="run_a", data={"text": "first question", "session_id": "room_old", "platform": "web"}),
        _journal_line(ts="2026-12-15T00:14:55+05:30", job_id="job_a", event="agent_response",
                      data={"text": "first answer", "job_id": "job_a"}),
        _journal_line(ts="2026-12-15T00:15:00+05:30", job_id="job_a", event="finished", status="succeeded"),
        _journal_line(ts="2026-12-15T00:15:01+05:30", job_id="job_c", event="queued", kind="runtime.turn",
                      run_id="run_c", data={"text": "other room", "session_id": "room_other"}),
        _journal_line(ts="2026-12-15T00:15:02+05:30", job_id="job_d", event="queued", kind="agent.job",
                      run_id="run_d", data={"text": "not a chat turn", "session_id": "room_old"}),
    ]
    journal.write_text("\n".join(lines) + "\n", encoding="utf-8")

    manager = _manager(tmp_path, journal_path=journal)
    try:
        turns = manager.snapshot("room_old")["turns"]
        assert [(t["role"], t["text"]) for t in turns] == [
            ("user", "first question"),
            ("assistant", "first answer"),
            ("user", "second question"),
        ]
        assert turns[1]["run_id"] == "run_a"
        # The backfill was written down, so a later process needs only the file.
        stored = json.loads(next((tmp_path / "conversations").glob("room_old*.json")).read_text(encoding="utf-8"))
        assert [t["role"] for t in stored["turns"]] == ["user", "assistant", "user"]
    finally:
        manager._sink_remove()

    journal.unlink()
    later = _manager(tmp_path, journal_path=journal)
    try:
        assert [t["text"] for t in later.snapshot("room_old")["turns"]] == [
            "first question",
            "first answer",
            "second question",
        ]
    finally:
        later._sink_remove()


def test_same_second_answer_stays_before_the_next_question(tmp_path):
    """Journal stamps are whole seconds: a fast reply and follow-up share one."""
    journal = tmp_path / "jobs.jsonl"
    lines = [
        _journal_line(ts="2026-12-15T00:14:56+05:30", job_id="job_a", event="queued", kind="runtime.turn",
                      run_id="run_a", data={"text": "first question", "session_id": "room_fast"}),
        _journal_line(ts="2026-12-15T00:14:56+05:30", job_id="job_b", event="queued", kind="runtime.turn",
                      run_id="run_b", data={"text": "second question", "session_id": "room_fast"}),
        _journal_line(ts="2026-12-15T00:14:56+05:30", job_id="job_a", event="agent_response",
                      data={"text": "first answer", "job_id": "job_a"}),
        _journal_line(ts="2026-12-15T00:14:56+05:30", job_id="job_b", event="agent_response",
                      data={"text": "second answer", "job_id": "job_b"}),
    ]
    journal.write_text("\n".join(lines) + "\n", encoding="utf-8")

    manager = _manager(tmp_path, journal_path=journal)
    try:
        turns = manager.snapshot("room_fast")["turns"]
        assert [(t["role"], t["text"]) for t in turns] == [
            ("user", "first question"),
            ("assistant", "first answer"),
            ("user", "second question"),
            ("assistant", "second answer"),
        ]
    finally:
        manager._sink_remove()


def test_once_written_the_file_is_the_record_not_the_journal(tmp_path):
    """A new line after a backfill is appended to the recovered turns, never duplicated."""
    journal = tmp_path / "jobs.jsonl"
    journal.write_text(
        _journal_line(ts="2026-12-15T00:14:51+05:30", job_id="job_a", event="queued", kind="runtime.turn",
                      run_id="run_a", data={"text": "old question", "session_id": "room_kept"})
        + "\n",
        encoding="utf-8",
    )
    first = _manager(tmp_path, journal_path=journal)
    first.add_turn("room_kept", "user", "written already")
    first._sink_remove()
    assert [t["text"] for t in first.snapshot("room_kept")["turns"]] == ["old question", "written already"]

    # The journal is gone (or rotated): the file alone still has the room.
    journal.unlink()
    second = _manager(tmp_path, journal_path=journal)
    try:
        assert [t["text"] for t in second.snapshot("room_kept")["turns"]] == ["old question", "written already"]
    finally:
        second._sink_remove()


def _asked(manager: ConversationManager) -> tuple[str, str]:
    session_id = f"room_{uuid.uuid4().hex[:8]}"
    run_id = f"run_{uuid.uuid4().hex[:8]}"
    manager.get_or_create(session_id, user_id="local", platform="web")
    manager.add_turn(session_id, "user", "open the notes and summarise them")
    manager.attach_run(session_id, run_id)
    return session_id, run_id


def test_a_stopped_run_still_records_the_answer_it_finished_with(tmp_path):
    manager = _manager(tmp_path)
    try:
        session_id, run_id = _asked(manager)
        # Stop is pressed before the model has said anything.
        run_bus.publish(run_id, "cancel_requested", {"job_id": "job_x"})
        assert run_id in manager._live, "a stop request is not the end of the run"
        run_bus.publish(run_id, "agent_response", {"text": "Here is what I had so far."})
        # finish() emits run_error and run_finished for a cancelled run.
        run_bus.publish(run_id, "run_error", {"error": "cancelled"})
        run_bus.publish(run_id, "run_finished", {"status": "cancelled"})

        turns = manager.snapshot(session_id)["turns"]
        assert [(t["role"], t["text"]) for t in turns] == [
            ("user", "open the notes and summarise them"),
            ("assistant", "Here is what I had so far."),
        ]
        assert run_id not in manager._live
        kinds = [n["type"] for n in manager.notifications(session_id)]
        assert "cancel_requested" in kinds and "run_finished" in kinds
    finally:
        manager._sink_remove()


def test_one_run_attached_to_two_sessions_records_the_answer_in_both(tmp_path):
    manager = _manager(tmp_path)
    try:
        first = "room_one"
        second = "room_two"
        run_id = f"run_{uuid.uuid4().hex[:8]}"
        for sid, text in ((first, "first room question"), (second, "second room question")):
            manager.get_or_create(sid, user_id="local", platform="web")
            manager.add_turn(sid, "user", text)
            manager.attach_run(sid, run_id)
        run_bus.publish(run_id, "agent_response", {"text": "Shared answer."})
        run_bus.publish(run_id, "run_finished", {"status": "finished"})

        for sid in (first, second):
            turns = manager.snapshot(sid)["turns"]
            assert [(t["role"], t["text"]) for t in turns][-1] == ("assistant", "Shared answer.")
    finally:
        manager._sink_remove()


def test_a_steer_does_not_lose_the_answer_of_its_run(tmp_path):
    manager = _manager(tmp_path)
    try:
        session_id, run_id = _asked(manager)
        run_bus.publish(run_id, "steer_applied", {"instruction": "be brief"})
        run_bus.publish(run_id, "agent_response", {"text": "Short answer."})
        run_bus.publish(run_id, "run_finished", {"status": "finished"})
        turns = manager.snapshot(session_id)["turns"]
        assert [t["role"] for t in turns] == ["user", "assistant"]
        assert turns[-1]["text"] == "Short answer."
    finally:
        manager._sink_remove()
