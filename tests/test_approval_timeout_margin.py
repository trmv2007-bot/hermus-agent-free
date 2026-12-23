"""An approval wait must not be killed by the job timeout.

The agent waits up to ``approval_wait_seconds`` for a person to answer an
approval card. The /jobs queue default timeout was the same 300s, so the job
was cancelled at the exact moment the agent would have answered "Waiting for
approval before continuing": the run failed with a TimeoutError and the
approval card was orphaned - from the chat it just looked stuck. A
runtime.turn job submitted without an explicit timeout now gets the queue
budget plus the approval wait plus a buffer; an explicit timeout still wins.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from core.config import config


def test_turn_timeout_leaves_room_for_the_approval_wait(monkeypatch):
    from gateway.realtime import _turn_timeout

    monkeypatch.setattr(config, "gateway_queue_timeout", 300.0)
    monkeypatch.setattr(config, "approval_wait_seconds", 300)
    assert _turn_timeout() == 630.0
    assert _turn_timeout() > 300.0 + 300.0, "the job must outlive the approval wait"


def test_turn_timeout_scales_with_config(monkeypatch):
    from gateway.realtime import _turn_timeout

    monkeypatch.setattr(config, "gateway_queue_timeout", 10.0)
    monkeypatch.setattr(config, "approval_wait_seconds", 0)
    assert _turn_timeout() == 40.0


def test_submit_job_gives_a_runtime_turn_room_for_approval(monkeypatch):
    from gateway import realtime
    from gateway.queue import job_queue

    captured = {}

    def fake_submit(kind, body, **kwargs):
        captured.update({"kind": kind, "timeout": kwargs.get("timeout")})
        return SimpleNamespace(id="job_t", run_id="run_t", status="queued", kind=kind)

    monkeypatch.setattr(job_queue, "submit", fake_submit)
    monkeypatch.setattr(config, "gateway_queue_timeout", 300.0)
    monkeypatch.setattr(config, "approval_wait_seconds", 300)

    out = asyncio.run(realtime.submit_job({"kind": "runtime.turn", "payload": {"text": "open notepad and type hello"}}))
    assert captured["timeout"] == 630.0
    assert out["job_id"] == "job_t"

    asyncio.run(realtime.submit_job({"kind": "runtime.turn", "payload": {"text": "x"}, "timeout": 42}))
    assert captured["timeout"] == 42, "an explicit timeout still wins"

    asyncio.run(realtime.submit_job({"kind": "agent.chat", "payload": {"text": "x"}}))
    assert captured["timeout"] is None, "other job kinds keep the queue default"


def test_stream_command_gives_a_runtime_turn_room_for_approval(monkeypatch):
    from gateway import realtime
    from gateway.queue import job_queue

    captured = {}

    def fake_submit(kind, body, **kwargs):
        captured.update({"kind": kind, "timeout": kwargs.get("timeout")})
        return SimpleNamespace(id="job_s", run_id="run_s", status="queued", kind=kind)

    monkeypatch.setattr(job_queue, "submit", fake_submit)
    monkeypatch.setattr(config, "gateway_queue_timeout", 300.0)
    monkeypatch.setattr(config, "approval_wait_seconds", 300)

    asyncio.run(realtime.stream_command({"text": "open notepad"}))
    assert captured["timeout"] == 630.0


def test_computer_run_returns_the_task_id_it_started(monkeypatch):
    import re

    from gateway import routes_computer

    started = {}

    class FakeThread:
        def __init__(self, target=None, daemon=None, **kwargs):
            started["target"] = target
            started["daemon"] = daemon

        def start(self):
            started["started"] = True

    monkeypatch.setattr(routes_computer, "_permission_guard", lambda *a, **k: None)
    monkeypatch.setattr(routes_computer.threading, "Thread", FakeThread)

    out = asyncio.run(routes_computer.computer_run({"task": "open notepad"}))
    assert out["success"] is True and out["started"] is True
    assert out["dry_run"] is True, "dry run stays the default"
    task_id = out["task_id"]
    assert task_id, "the caller must get a handle to poll, not null"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}-open-notepad", task_id), task_id
    assert started["started"] is True and callable(started["target"])

    given = asyncio.run(routes_computer.computer_run({"task": "open notepad", "task_id": "my-task-id"}))
    assert given["task_id"] == "my-task-id", "an explicit task id is kept"
