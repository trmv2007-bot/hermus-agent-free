"""Retention tests for the gateway job queue (memory, restart replay, result files).

The Running now tab must not fill up with finished jobs after a restart, the
in-memory job map must stay bounded, and ``data/jobs/results/`` must not grow
forever — while finished jobs remain discoverable through the durable log and
their stored result.

Offline, tmp_path-based. Run: pytest tests/test_queue_retention.py
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time

from gateway.queue import (
    STATUS_CANCELLED,
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_INTERRUPTED,
    JobQueue,
)

TERMINAL = (STATUS_DONE, STATUS_FAILED, STATUS_CANCELLED)


def _drive(coro):
    """Run an async block to completion on a fresh loop (the queue binds to it)."""
    return asyncio.run(coro)


def _queue(tmp_path, name="jobs.jsonl", **kwargs):
    q = JobQueue(workers=5, maxsize=50, default_timeout=10, persist=str(tmp_path / name), **kwargs)
    q.retry_backoff = 0.05
    return q


async def _wait_terminal(q, ids, timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if all(q.status(j)["status"] in (*TERMINAL, STATUS_INTERRUPTED) for j in ids):
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"jobs did not settle: {[(j, q.status(j)['status']) for j in ids]}")


async def _wait_running(q, ids, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if all(q.status(j)["status"] == "running" for j in ids):
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"jobs never reached running: {[(j, q.status(j)['status']) for j in ids]}")


def test_keep_finished_trims_oldest_finished_but_never_active(tmp_path):
    """At most keep_finished terminal jobs stay in memory; active ones are never dropped."""
    q = _queue(tmp_path, keep_finished=2)
    gate = threading.Event()

    def blocker(ctx):
        gate.wait(5)
        return {"blocked": ctx.payload.get("n")}

    def quick(ctx):
        return {"n": ctx.payload.get("n")}

    q.register("t.block", blocker)
    q.register("t.quick", quick)

    async def main():
        await q.start()
        blockers = [q.submit("t.block", {"n": i}, session_key=f"B{i}") for i in range(3)]
        await _wait_running(q, [b.id for b in blockers])

        quick_jobs = []
        for i in range(5):
            job = q.submit("t.quick", {"n": i}, session_key="Q")
            quick_jobs.append(job)
            # settle one at a time so finish order == submission order
            await _wait_terminal(q, [job.id])

        # 5 finished + 3 running (> keep_finished=2): only the newest 2 finished stay
        finished_in_mem = [jid for jid, j in q.jobs.items() if j.status in TERMINAL]
        assert len(finished_in_mem) == 2, finished_in_mem
        assert set(finished_in_mem) == {quick_jobs[-1].id, quick_jobs[-2].id}
        # every active job is still in memory despite exceeding the finished cap
        assert set(q.jobs) == set(finished_in_mem) | {b.id for b in blockers}
        # _order and list_jobs agree with the trimmed memory
        assert set(q._order) == set(q.jobs)
        assert {r["id"] for r in q.list_jobs(limit=50)} == set(q.jobs)
        overview = q.status()
        assert overview["keep_finished"] == 2
        assert overview["by_status"].get("running") == 3
        assert overview["by_status"].get("succeeded", 0) == 2
        # dropped from memory, still answerable from the log + results dir
        assert q.status(quick_jobs[0].id)["status"] == "succeeded"
        assert q.result(quick_jobs[0].id) == {"n": 0}
        assert q.result(quick_jobs[3].id) == {"n": 3}
        # dedupe keys of dropped jobs are released
        assert quick_jobs[0].id not in q.jobs

        gate.set()
        await _wait_terminal(q, [b.id for b in blockers])
        await q.stop()
        return blockers, quick_jobs

    blockers, quick_jobs = _drive(main())
    assert len([j for j in q.jobs.values() if j.status in TERMINAL]) == 2


def test_keep_finished_zero_drops_finished_immediately(tmp_path):
    q = _queue(tmp_path, name="zero.jsonl", keep_finished=0)
    q.register("t.ok", lambda ctx: {"ok": True})

    async def main():
        await q.start()
        job = q.submit("t.ok", {}, session_key="Z")
        await _wait_terminal(q, [job.id])
        await q.stop()
        return job

    job = _drive(main())
    assert job.id not in q.jobs
    assert q.list_jobs(limit=50) == []
    assert q.status(job.id)["status"] == "succeeded"
    assert q.result(job.id) == {"ok": True}


def test_restart_does_not_rehydrate_finished_jobs(tmp_path):
    """After restart only unfinished work is loaded; finished jobs stay in the log."""
    q = _queue(tmp_path, name="restart.jsonl", keep_finished=20)
    q.register("t.ok", lambda ctx: {"answer": ctx.payload.get("tag")})

    async def run_first():
        await q.start()
        ids = []
        for tag in ("one", "two", "three"):
            job = q.submit("t.ok", {"tag": tag}, session_key=f"S-{tag}")
            ids.append(job.id)
            await _wait_terminal(q, [job.id])
        await q.stop()
        return ids

    old_ids = _drive(run_first())
    log_path = tmp_path / "restart.jsonl"
    assert log_path.exists()

    # an orphaned running job from a crashed process, appended to the same log
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "ts": "2026-01-01T00:00:00+00:00",
                    "job_id": "job_orphan0001",
                    "event": "started",
                    "kind": "agent.chat",
                    "session_key": "web:u",
                    "run_id": "run_orphan",
                    "status": "running",
                }
            )
            + "\n"
        )

    q2 = _queue(tmp_path, name="restart.jsonl", keep_finished=20)
    q2.register("t.ok", lambda ctx: {})

    async def run_second():
        info = await q2.start()
        await q2.stop()
        return info

    info = _drive(run_second())

    # finished jobs are NOT in memory and NOT in list_jobs (Running now stays clean)
    assert set(q2.jobs) == {"job_orphan0001"}, set(q2.jobs)
    assert [r["id"] for r in q2.list_jobs(limit=50)] == ["job_orphan0001"]
    # the orphan is recovered as interrupted
    assert q2.status("job_orphan0001")["status"] == "interrupted"
    recovered = info["recovered"]
    assert recovered["interrupted"] == 1, recovered
    assert recovered["recovered"] == 1, recovered
    assert recovered["jobs"] == 4, recovered

    # history is still readable from the log + results dir
    rows = q2.recent_jobs(10)
    assert {r.get("id") for r in rows} >= set(old_ids), rows
    assert any(r.get("status") == "succeeded" for r in rows), rows
    for jid in old_ids:
        assert q2.status(jid)["status"] == "succeeded"
    assert q2.result(old_ids[0]) == {"answer": "one"}
    assert q2.result(old_ids[2]) == {"answer": "three"}


def test_result_files_pruned_to_keep_results(tmp_path):
    q = _queue(tmp_path, name="prune.jsonl", keep_results=3)
    results = tmp_path / "results"
    results.mkdir(parents=True, exist_ok=True)
    unrelated = results / "notes.json"
    unrelated.write_text('{"keep": true}', encoding="utf-8")
    other_ext = results / "job_notjson.txt"
    other_ext.write_text("x", encoding="utf-8")

    # 8 old job_*.json files with increasing mtimes (oldest -> newest)
    base = time.time() - 500
    names = []
    for i in range(8):
        p = results / f"job_{i:010x}.json"
        p.write_text(json.dumps({"job_id": p.stem, "result": {"i": i}}), encoding="utf-8")
        os.utime(p, (base + i * 10, base + i * 10))
        names.append(p.name)

    q.register("t.ok", lambda ctx: {"ok": True})

    async def main():
        await q.start()  # startup prune trims the accumulated backlog
        job = q.submit("t.ok", {}, session_key="P")
        await _wait_terminal(q, [job.id])
        await q.stop()
        return job

    job = _drive(main())

    job_files = sorted(p.name for p in results.iterdir() if p.name.startswith("job_") and p.name.endswith(".json"))
    assert len(job_files) == 3, job_files
    # newest kept: just-finished job + two newest of the backlog
    assert f"{job.id}.json" in job_files
    assert names[-1] in job_files and names[-2] in job_files
    assert names[0] not in job_files and names[1] not in job_files
    # unrelated files are never touched
    assert unrelated.exists() and unrelated.read_text(encoding="utf-8") == '{"keep": true}'
    assert other_ext.exists()


def test_result_files_restart_prune_only_removes_job_json(tmp_path):
    q = _queue(tmp_path, name="restartprune.jsonl", keep_results=2)
    results = tmp_path / "results"
    results.mkdir(parents=True, exist_ok=True)
    (results / "notes.json").write_text("{}", encoding="utf-8")
    base = time.time() - 100
    for i in range(5):
        p = results / f"job_{i:010x}.json"
        p.write_text("{}", encoding="utf-8")
        os.utime(p, (base + i, base + i))

    async def main():
        await q.start()
        await q.stop()

    _drive(main())
    remaining = sorted(p.name for p in results.iterdir())
    assert remaining == ["job_0000000003.json", "job_0000000004.json", "notes.json"], remaining


def test_retention_defaults_and_env_aliases(monkeypatch):
    from core.config import Config

    defaults = Config()
    assert defaults.gateway_queue_keep_finished == 20
    assert defaults.gateway_queue_keep_results == 100

    monkeypatch.setenv("ROVER_QUEUE_KEEP_FINISHED", "7")
    monkeypatch.setenv("ROVER_QUEUE_KEEP_RESULTS", "42")
    custom = Config()
    assert custom.gateway_queue_keep_finished == 7
    assert custom.gateway_queue_keep_results == 42


def test_finalize_is_idempotent_and_never_reannounces(tmp_path, monkeypatch):
    q = _queue(tmp_path, name="idem.jsonl")
    q.register("t.quick", lambda ctx: {"n": 1})

    async def main():
        await q.start()
        job = q.submit("t.quick", {"n": 1}, session_key="I")
        await _wait_terminal(q, [job.id])
        done_before = q.stats_counts["succeeded"]
        seen = []
        monkeypatch.setattr(q, "_record", lambda *a, **k: seen.append("record"))
        monkeypatch.setattr(q.bus, "publish", lambda *a, **k: seen.append("publish"))
        monkeypatch.setattr(q.bus, "finish", lambda *a, **k: seen.append("finish"))
        from gateway import queue as queue_mod

        monkeypatch.setattr(queue_mod, "_emit_lifecycle_event", lambda *a, **k: seen.append("lifecycle"))
        q._finalize(job, STATUS_DONE, result={"response": "again"})
        q._finalize(job, STATUS_FAILED, error="again")
        assert seen == [], "a second finalize never re-publishes, re-counts or re-announces"
        assert q.stats_counts["succeeded"] == done_before
        assert job.status == STATUS_DONE
        assert job.result == {"n": 1}
        await q.stop()

    _drive(main())
