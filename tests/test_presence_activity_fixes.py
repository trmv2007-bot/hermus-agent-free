"""Realtime/presence follow-ups: telemetry feed, approval rail state, and presence.

Covers the pending audit items that are cheap to prove by execution:
presence stays "working" while another run is active, touch() stops rewriting
the presence file once per streamed token, and the detail line names the tool.
"""

from __future__ import annotations

import json

from core.presence import PresenceManager


def _stored(path):
    return json.loads(path.read_text(encoding="utf-8"))["presence"]


# ---------------------------------------------------------------------------
# presence: concurrent runs (#7)
# ---------------------------------------------------------------------------
def test_finish_turn_stays_working_while_another_run_is_active(tmp_path):
    from core.run_events import run_bus

    presence = PresenceManager(tmp_path / "presence.json")
    run_bus.start("run_first", label="first")
    run_bus.start("run_second", label="second")

    presence.begin_turn("first task", session_id="s1", run_id="run_first")
    presence.finish_turn(goal="first task", response="done", session_id="s1", run_id="run_first")
    cur = presence.current()
    assert cur["state"] == "working", "a finished turn must not write idle over the other run"
    assert cur["run_id"] == "run_second"
    assert cur["detail"] == "another task is still active"
    assert not cur.get("active_goal")

    # The queue closes the first run shortly after its turn returns.
    run_bus.finish("run_first", "finished")
    run_bus.finish("run_second", "finished")
    presence.finish_turn(goal="second task", response="done", session_id="s2", run_id="run_second")
    cur = presence.current()
    assert cur["state"] == "idle" and cur["detail"] == "ready"
    assert not cur.get("run_id")


def test_finish_turn_ignores_its_own_still_registered_run(tmp_path):
    from core.run_events import run_bus

    presence = PresenceManager(tmp_path / "presence.json")
    # The gateway finishes the RunBus entry after agent.chat returns, so the
    # turn's own run is normally still "running" when finish_turn runs.
    run_bus.start("run_self", label="self")
    presence.begin_turn("solo task", session_id="s1", run_id="run_self")
    presence.finish_turn(goal="solo task", response="done", session_id="s1", run_id="run_self")
    cur = presence.current()
    assert cur["state"] == "idle"
    assert not cur.get("run_id")


# ---------------------------------------------------------------------------
# presence: touch() throttling (#8)
# ---------------------------------------------------------------------------
def test_touch_throttles_disk_rewrites_while_detail_is_unchanged(tmp_path, monkeypatch):
    path = tmp_path / "presence.json"
    manager = PresenceManager(path)
    saves = []
    real_save = manager._save_locked

    def counting_save():
        saves.append(1)
        real_save()

    monkeypatch.setattr(manager, "_save_locked", counting_save)

    # First touch changes the visible detail ("ready" -> "thinking") so it saves.
    manager.touch(detail="thinking", user_id="u1")
    assert len(saves) == 1
    assert _stored(path)["detail"] == "thinking"

    # 50 streamed tokens: last_seen moves in memory, the disk is left alone.
    for _ in range(50):
        manager.touch(detail="thinking", user_id="u1")
    assert len(saves) == 1, "one atomic rewrite per streamed token is the bug"
    in_memory = manager.current()
    assert in_memory["detail"] == "thinking"
    assert manager._dirty is True, "the unsaved last_seen is handed to the next save"
    manager.flush()
    assert _stored(path)["last_seen"] == in_memory["last_seen"]

    # A changed detail saves immediately.
    manager.touch(detail="working · grep", user_id="u1")
    assert len(saves) == 3  # flush + changed detail
    assert _stored(path)["detail"] == "working · grep"

    # Same detail after the throttle window saves again (last_seen catches up).
    manager._last_touch_save -= manager.TOUCH_SAVE_SECONDS + 1
    manager.touch(detail="working · grep", user_id="u1")
    assert len(saves) == 4
    assert _stored(path)["last_seen"] == manager.current()["last_seen"]


# ---------------------------------------------------------------------------
# presence: detail names the tool, tool_result keeps it (#9)
# ---------------------------------------------------------------------------
def test_presence_detail_names_the_tool_and_survives_its_result(tmp_path, monkeypatch):
    from core.agent import RoverAgent
    from core import presence as presence_mod

    manager = PresenceManager(tmp_path / "presence.json")
    monkeypatch.setattr(presence_mod, "get_presence", lambda: manager)
    agent = RoverAgent(model="mock/mock", mode="agent")
    seen = []

    def fake_impl(user_message, *, on_event=None, stream=False, should_cancel=None, steer_source=None):
        on_event("tool_call", {"step": 1, "tool": "grep_files", "args": {}})
        seen.append(manager.current()["detail"])
        on_event("tool_result", {"step": 1, "tool": "grep_files", "ms": 3, "error": False})
        seen.append(manager.current()["detail"])
        on_event("llm_delta", {"step": 1, "text": "thinking about it"})
        seen.append(manager.current()["detail"])
        on_event("tool_call", {"step": 2, "tool": "read_file", "args": {}})
        seen.append(manager.current()["detail"])
        return {"response": "done", "steps": 2}

    monkeypatch.setattr(agent, "_chat_impl", fake_impl)
    result = agent.chat("find the config", stream=False)
    assert result["response"] == "done"
    assert seen == [
        "working · grep_files",
        "working · grep_files",
        "thinking",
        "working · read_file",
    ]
    assert manager.current()["state"] == "idle"
