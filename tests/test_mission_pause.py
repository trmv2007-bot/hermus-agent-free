"""Pausing a running goal: stop between steps, stay resumable, resume later.

A pause is cooperative: the step already executing finishes, later steps do
no work, and the mission reports ``paused`` (never failed, never done).
Resuming picks the mission up again from the step it had not run yet.
"""

from __future__ import annotations

import asyncio

import pytest

from core.mission import MissionEngine, MissionReport, MissionState, mission_engine
from gateway.realtime import mission_pause_api


def _stored(engine: MissionEngine, mission_id: str, state: str) -> MissionReport:
    report = MissionReport(mission_id=mission_id, goal="test goal", state=state)
    engine._save_mission(report)
    return report


def test_pause_rejects_unknown_completed_failed_and_blocked_goals(tmp_path):
    engine = MissionEngine(storage_dir=tmp_path / "missions")
    with pytest.raises(ValueError, match="not found"):
        engine.pause_mission("msn_missing")

    for state, word in (("completed", "already completed"), ("failed", "FAILED"), ("cancelled", "already cancelled")):
        _stored(engine, f"msn_{state}", state)
        with pytest.raises(ValueError, match=word):
            engine.pause_mission(f"msn_{state}")

    _stored(engine, "msn_blocked", "blocked")
    with pytest.raises(ValueError, match="blocked, not running"):
        engine.pause_mission("msn_blocked")


def test_pause_on_a_running_goal_stores_the_reason_and_second_pause_is_idempotent(tmp_path):
    engine = MissionEngine(storage_dir=tmp_path / "missions")
    _stored(engine, "msn_running", MissionState.EXECUTING.value)
    out = engine.pause_mission("msn_running")
    assert out.state == MissionState.PAUSED.value
    assert out.blocker_reason == "Paused by you - resume when ready."
    again = engine.pause_mission("msn_running")
    assert again.state == MissionState.PAUSED.value
    assert again.blocker_reason == "Paused by you - resume when ready."


def test_paused_state_is_resumable_and_never_terminal(tmp_path):
    engine = MissionEngine(storage_dir=tmp_path / "missions")
    report = _stored(engine, "msn_resumable", MissionState.PAUSED.value)
    assert report.is_resumable() is True
    assert report.is_terminal() is False
    assert "paused" in MissionReport.RESUMABLE_STATES


def test_mid_run_pause_stops_after_the_running_step_and_resume_completes(tmp_path):
    calls = {"n": 0}

    def executor(node, parent_ctx):
        calls["n"] += 1
        scope = engine._tls.scope
        mid = scope.mission_id
        if calls["n"] == 1:
            # The person presses pause while step one is executing.
            engine.pause_mission(mid)
            return {"success": True, "output": "step one finished", "evidence": [{"check": "step", "status": "passed"}]}
        target = scope.mission_workspace_root(mid) / "deliverable.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("def ok():\n    return True\n", encoding="utf-8")
        return {
            "success": True,
            "output": "Implemented and executed cleanly. 8 tests passed in 0.04s.",
            "evidence": [{"check": "test_suite", "status": "passed"}],
        }

    engine = MissionEngine(executor=executor, storage_dir=tmp_path / "missions")
    report = engine.start_mission(
        goal="Build a tiny verified helper module",
        requirements=["Valid syntax", "Pass unit tests"],
        domain="generic",
        budget_steps=15,
    )

    assert report.state == MissionState.PAUSED.value
    assert report.blocker_reason == "Paused by you - resume when ready."
    assert calls["n"] == 1, "later steps must do no work once paused"
    assert report.finished_at is None
    reloaded = engine.get_mission(report.mission_id)
    assert reloaded is not None and reloaded.state == "paused"
    assert reloaded.is_resumable() is True

    resumed = engine.resume_mission(report.mission_id)
    assert calls["n"] > 1, "resume runs the remaining steps"
    assert resumed.state != MissionState.PAUSED.value
    assert resumed.progress_pct >= 100


def test_pause_route_returns_200_404_or_409(monkeypatch):
    good = MissionReport(mission_id="msn_ok", goal="g", state="paused")
    monkeypatch.setattr(mission_engine, "pause_mission", lambda mid: good)
    monkeypatch.setattr(mission_engine, "get_mission", lambda mid: good)
    out = asyncio.run(mission_pause_api("msn_ok"))
    assert out["state"] == "paused"

    def blocked(mid):
        raise ValueError(f"Mission {mid} is blocked, not running; resolve the blocker and resume it")

    monkeypatch.setattr(mission_engine, "pause_mission", blocked)
    resp = asyncio.run(mission_pause_api("msn_blocked"))
    assert resp.status_code == 409
    assert b"blocked, not running" in resp.body

    monkeypatch.setattr(mission_engine, "get_mission", lambda mid: None)
    resp = asyncio.run(mission_pause_api("msn_missing"))
    assert resp.status_code == 404


def test_gateway_and_cli_expose_pause_and_the_dashboard_offers_it():
    from pathlib import Path

    realtime = Path("gateway/realtime.py").read_text(encoding="utf-8")
    assert '@router.post("/missions/{mission_id}/pause")' in realtime
    room = Path("gateway/static/control-room.js").read_text(encoding="utf-8")
    assert "data-mission-pause" in room
    assert '"/pause"' in room
    assert "s === \"paused\"" in room
    assert "jobWaitReason" in room
    assert "job-wait" in room
