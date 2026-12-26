"""computer_task approvals say what will happen on the PC (#12).

The route guard used to receive only a task string, so a benchmark card said
"computer task: computer benchmark" and resume/delegate cards said only
"resume"/"delegate". These tests pin the richer deterministic guard args, the
explicit computer_task summary branch, and delegate replay of the approved plan.
"""

from __future__ import annotations

import time

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from core.approval import _summarize
from core.computer import approval_retry
from core.computer.task_store import TaskCheckpoint, TaskStore
from gateway import routes_computer

LOCAL = ("127.0.0.1", 51000)


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(routes_computer.router)
    return TestClient(app, client=LOCAL)


def _capture_guard(monkeypatch) -> list[dict]:
    seen: list[dict] = []

    def fake_guard(tool, args=None):
        seen.append({"tool": tool, "args": dict(args or {})})
        return JSONResponse({"success": False, "error": "denied for this test"}, status_code=403)

    monkeypatch.setattr(routes_computer, "_permission_guard", fake_guard)
    return seen


# ------------------------------------------------------------------ summaries
def test_summary_for_run_names_task_and_live_vs_dry_run():
    live = _summarize("computer_task", {"task": "open notepad", "task_id": "t-1", "action": "run", "dry_run": False})
    assert "Run computer task" in live
    assert "open notepad" in live
    assert "live desktop" in live
    dry = _summarize("computer_task", {"task": "open notepad", "action": "run", "dry_run": True})
    assert "Plan computer task" in dry and "dry run" in dry


def test_summary_for_resume_names_task_status_and_remaining_steps():
    summary = _summarize(
        "computer_task",
        {
            "task_id": "2026-12-26-open-notepad",
            "task": "open notepad and type hello",
            "action": "resume",
            "dry_run": False,
            "checkpoint_status": "interrupted",
            "remaining_steps": 3,
        },
    )
    assert "Resume computer task" in summary
    assert "open notepad and type hello" in summary
    assert "2026-12-26-open-notepad" in summary
    assert "last status interrupted" in summary
    assert "3 step(s) left" in summary
    assert "live desktop" in summary


def test_summary_for_delegate_lists_plan_units_and_dry_run_marker():
    summary = _summarize(
        "computer_task",
        {
            "task": "tidy downloads",
            "action": "delegate",
            "dry_run": True,
            "plan_units": [
                {"unit_id": "u1", "role": "researcher", "task": "list files"},
                {"unit_id": "u2", "role": "coder", "task": "write sort script"},
            ],
        },
    )
    assert 'Delegate computer task "tidy downloads"' in summary
    assert "2 step(s)" in summary
    assert "researcher: list files" in summary
    assert "coder: write sort script" in summary
    assert "(dry run)" in summary


def test_summary_for_benchmark_shows_limits_and_mode():
    summary = _summarize(
        "computer_task",
        {
            "task": "computer benchmark",
            "action": "benchmark",
            "dry_run": False,
            "max_tasks": 5,
            "max_difficulty": 2,
            "categories": ["browser", "desktop"],
        },
    )
    assert summary.startswith("Run computer benchmark")
    assert "at most 5 tasks" in summary
    assert "difficulty <= 2" in summary
    assert "categories: browser, desktop" in summary
    assert "live" in summary
    assert "dry run" not in summary


def test_summary_masks_secrets_in_task_text():
    summary = _summarize(
        "computer_task",
        {"task": "type sk-abcdef1234567890 into the box", "action": "run", "dry_run": False},
    )
    assert "sk-abcdef1234567890" not in summary
    assert "redacted" in summary


# ----------------------------------------------------------------- route args
def test_run_guard_args_record_action(monkeypatch):
    seen = _capture_guard(monkeypatch)
    response = _client().post("/computer/run", json={"task": "open notepad", "dry_run": False})
    assert response.status_code == 403
    args = seen[0]["args"]
    assert seen[0]["tool"] == "computer_task"
    assert args["action"] == "run"
    assert args["task"] == "open notepad"
    assert args["dry_run"] is False
    assert args["task_id"]


def test_resume_guard_args_come_from_the_checkpoint(tmp_path, monkeypatch):
    store = TaskStore(str(tmp_path))
    store.save(
        TaskCheckpoint(
            task_id="t-resume",
            task="open notepad and type hello",
            status="interrupted",
            pending_states=["click notepad", "type hello"],
        )
    )
    monkeypatch.setattr("core.computer.TaskStore", lambda *a, **k: store)
    seen = _capture_guard(monkeypatch)
    response = _client().post("/computer/resume/t-resume", json={"dry_run": False})
    assert response.status_code == 403
    args = seen[0]["args"]
    assert args["action"] == "resume"
    assert args["task_id"] == "t-resume"
    assert args["task"] == "open notepad and type hello"
    assert args["checkpoint_status"] == "interrupted"
    assert args["remaining_steps"] == 2
    assert args["dry_run"] is False


def test_delegate_guard_args_include_the_normalized_plan(monkeypatch):
    seen = _capture_guard(monkeypatch)
    payload = {
        "task": "  tidy downloads  ",
        "dry_run": False,
        "no_wait": True,
        "timeout": 30,
        "plan": {
            "units": [
                {"unit_id": "u1", "role": "researcher", "task": "list files", "payload": {"dir": "~/Downloads"}},
                {"unit_id": "u2", "role": "coder", "task": "write script", "depends_on": ["u1"], "agent": "coder"},
            ]
        },
    }
    response = _client().post("/computer/delegate", json=payload)
    assert response.status_code == 403
    args = seen[0]["args"]
    assert args["action"] == "delegate"
    assert args["task"] == "tidy downloads"
    assert args["dry_run"] is False
    assert args["wait"] is False
    assert args["timeout"] == 30.0
    assert [u["unit_id"] for u in args["plan_units"]] == ["u1", "u2"]
    assert args["plan_units"][0]["payload"] == {"dir": "~/Downloads"}
    assert args["plan_units"][1]["depends_on"] == ["u1"]
    # No raw payload keys leak into the guard args (preview/plan_only bypass).
    assert "plan" not in args and "no_wait" not in args and "preview" not in args


# ---------------------------------------------------------------- replay path
def test_approved_delegate_replays_the_approved_plan_units(monkeypatch):
    recorded: dict = {}

    class FakeDelegator:
        def execute(self, plan, wait=True, timeout_per_unit=180.0, dry_run=True):
            recorded.update({"plan": plan, "wait": wait, "timeout": timeout_per_unit, "dry_run": dry_run})
            return {"ok": True}

    monkeypatch.setattr("core.computer.MultiAgentDelegator", FakeDelegator)
    out = approval_retry.start_approved_computer_task(
        {
            "action": "delegate",
            "task": "tidy downloads",
            "dry_run": True,
            "wait": False,
            "timeout": 12.0,
            "plan_units": [
                {"unit_id": "u1", "role": "researcher", "task": "list files", "depends_on": [], "agent": None, "payload": {"dir": "~/Downloads"}}
            ],
        }
    )
    assert out["ok"] is True and out["action"] == "delegate"
    deadline = time.time() + 3.0
    while "plan" not in recorded and time.time() < deadline:
        time.sleep(0.01)
    plan = recorded["plan"]
    assert plan.task == "tidy downloads"
    assert [u.unit_id for u in plan.units] == ["u1"]
    assert plan.units[0].payload == {"dir": "~/Downloads"}
    assert recorded["wait"] is False
    assert recorded["timeout"] == 12.0
    assert recorded["dry_run"] is True


def test_approved_delegate_without_plan_units_falls_back_to_planning(monkeypatch):
    recorded: dict = {}

    class FakeDelegator:
        def plan(self, task):
            return {"task": task}

        def execute(self, plan, wait=True, timeout_per_unit=180.0, dry_run=True):
            recorded.update({"plan": plan, "wait": wait, "timeout": timeout_per_unit, "dry_run": dry_run})
            return {"ok": True}

    monkeypatch.setattr("core.computer.MultiAgentDelegator", FakeDelegator)
    out = approval_retry.start_approved_computer_task({"action": "delegate", "task": "tidy downloads", "dry_run": True})
    assert out["ok"] is True
    deadline = time.time() + 3.0
    while "plan" not in recorded and time.time() < deadline:
        time.sleep(0.01)
    assert recorded["plan"] == {"task": "tidy downloads"}
    assert recorded["wait"] is True
    assert recorded["timeout"] == 180.0