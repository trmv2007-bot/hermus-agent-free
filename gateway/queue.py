"""Async gateway job queue — the FastAPI layer never runs an agent inline.

Problem: ``POST /command`` used to ``await asyncio.to_thread(agent.chat(...))``,
so one webhook = one blocked request for as long as the tool loop takes (minutes,
for a research-heavy task). Telegram retries, Discord reconnects, the dashboard
spinner hangs, and N concurrent users need N busy threads with no cap.

This module decouples intake from execution:

* ``submit()`` returns a job id **immediately** (p99 intake = microseconds).
* Workers run the actual agent turn in a bounded thread pool.
* **Session lanes**: jobs for the same ``platform:user`` run in submission order
  (an agent's memory must not interleave), while different users run in
  parallel — bounded by ``ROVER_QUEUE_WORKERS`` so the box stays responsive.
* Every state change is published to the run bus (SSE/WebSocket) and appended to
  a durable JSONL log, so a restart can show what it lost instead of silently
  dropping work.
* Cooperative cancellation + per-job timeout: a cancelled/timed-out job tells the
  agent loop to stop at its next step boundary (``should_cancel``) rather than
  being abandoned in a thread that outlives the request.
* Optional Redis Streams transport (``gateway_queue_backend=redis``) for
  multi-process workers; falls back to in-process lanes when redis is absent.

Handlers are registered by kind: ``runtime.turn`` (canonical, auto-classified
chat-or-mission), ``agent.chat``, ``agent.autonomous``, ``mission.start``,
``swe.develop``, ``research.deep``, ``subagent.delegate``, ``channel.reply``,
``memory.sweep`` … so new async work never needs a new endpoint. All
work kinds execute through the universal mission runtime (``core.runtime``).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from core.config import config
from core.contracts.jobs import Job as _ContractJob
from core.log import get_logger
from core.run_events import RunBus, run_bus
from core.turn_origin import TurnOrigin, reset_turn_origin, set_turn_origin, turn_origin

logger = get_logger(__name__)

JobHandler = Callable[["JobContext"], Any]

STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_DONE = "succeeded"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"
STATUS_INTERRUPTED = "interrupted"

#: Statuses a job never leaves again. Only these count toward the in-memory
#: ``keep_finished`` retention cap; active jobs are never dropped by it.
_TERMINAL_STATUSES = (STATUS_DONE, STATUS_FAILED, STATUS_CANCELLED)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


# Per-thread job context: while a handler (and the agent it runs) is executing on
# the queue, the current job's correlation IDs are exposed so that work the agent
# spawns (e.g. a delegated sub-agent) inherits the parent run/mission/task ids.
_ctxt_tls = threading.local()


def set_current_job_context(job: Job) -> None:
    _ctxt_tls.job_id = job.id
    _ctxt_tls.run_id = job.run_id
    _ctxt_tls.mission_id = getattr(job, "mission_id", None) or ""
    _ctxt_tls.task_id = (job.payload or {}).get("parent_task_id") or str(job.id)


def clear_current_job_context() -> None:
    for k in ("job_id", "run_id", "mission_id", "task_id"):
        if hasattr(_ctxt_tls, k):
            delattr(_ctxt_tls, k)


def current_job_context() -> dict[str, str]:
    """Correlation IDs of the job currently executing on this thread (if any)."""
    return {
        "job_id": getattr(_ctxt_tls, "job_id", ""),
        "run_id": getattr(_ctxt_tls, "run_id", ""),
        "mission_id": getattr(_ctxt_tls, "mission_id", ""),
        "task_id": getattr(_ctxt_tls, "task_id", ""),
    }


def _lifecycle_event_type(status: str) -> str:
    """Map a queue status to the canonical job lifecycle event name."""
    return {
        STATUS_QUEUED: "job.queued",
        STATUS_RUNNING: "job.started",
        STATUS_DONE: "job.completed",
        STATUS_FAILED: "job.failed",
        STATUS_CANCELLED: "job.cancelled",
    }.get(status, f"job.{status}")


def _emit_lifecycle_event(
    job: Job, event_type: str, *, status: str = "", error: str = "", extra: dict[str, Any] | None = None
) -> None:
    """Mirror a queue lifecycle transition onto the canonical EventBus.

    The JobQueue already publishes to its per-run ``RunBus`` (drives SSE/WebSocket
    consumers). This ALSO publishes a ``job.lifecycle`` envelope to the canonical
    :class:`core.events.bus.EventBus` with the job/run/mission correlation IDs so
    the single authoritative, replayable event source sees every job transition
    (created/queued/started/progress/completed/failed/cancelled/timeout/retry) —
    required for control-room state and post-hoc audit. Never raises.
    """
    env = None
    payload = job.payload or {}
    mission_id = getattr(job, "mission_id", None) or payload.get("mission_id") or None
    try:
        from core.contracts import EventEnvelope
        from core.events import get_bus

        env = EventEnvelope(
            run_id=job.run_id,
            mission_id=str(mission_id) if mission_id else None,
            source="jobqueue",
            type="job.lifecycle",
            command=event_type,
            target=str(job.id),
            args_redacted={**(extra or {}), "kind": job.kind, "attempt": job.attempt, "session_key": job.session_key},
            status=status or job.status,
            error_code=str(error)[:400] if error else None,
        )
        get_bus().publish(env)
    except Exception:
        env = None
    # Fan the same transition out on the dashboard bus (Control Room telemetry
    # and the Room rail listen there). The canonical envelope above already
    # carries the durable record, so this is a mirror, not a second publish.
    try:
        from core.dashboard_events import dashboard_event_bus

        dashboard_event_bus.mirror(
            event_type,
            {
                **(extra or {}),
                "status": status or job.status,
                "job_id": job.id,
                "run_id": job.run_id,
                "mission_id": str(mission_id) if mission_id else "",
                "kind": job.kind,
                "attempt": job.attempt,
                "max_attempts": job.max_attempts,
                "session_key": job.session_key,
                "error": str(error)[:400] if error else "",
            },
            event_id=getattr(env, "event_id", None) if env is not None else None,
        )
    except Exception:
        pass


@dataclass
class Job(_ContractJob):
    """One job = one canonical ``core.contracts.jobs.Job`` plus queue runtime state.

    The durable/lease/recovery fields come from the single §14 Job contract
    (``type``, ``attempt``, ``idempotency_key``, ``lease_owner``, ``heartbeat_at``,
    ``next_run_at``, ``mission_id``, ``result_ref`` …). The queue only adds the
    operational fields it needs to schedule and report. The legacy queue attribute
    names (``kind``, ``attempts``, ``dedupe_key``, ``error``) are kept as aliases
    so the live realtime/SSE consumers and the internal executor stay unchanged.
    """

    session_key: str = ""
    run_id: str = ""
    #: Where the request that created this job came from (see core.turn_origin).
    #: Captured at submit because a queued turn outlives the request that asked.
    origin: dict[str, str] = field(default_factory=dict)
    max_attempts: int = 1
    timeout: float = 0.0
    # wall-clock epoch used for timing; the contract's ``created_at`` stays the
    # canonical durable ISO timestamp.
    created_ts: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    result: dict[str, Any] | None = None
    created: str = field(default_factory=_now)

    # -- legacy queue attribute aliases (map onto the canonical contract) -----
    @property
    def kind(self) -> str:
        return self.type

    @kind.setter
    def kind(self, value: str) -> None:
        self.type = value

    @property
    def attempts(self) -> int:
        return self.attempt

    @attempts.setter
    def attempts(self, value: int) -> None:
        self.attempt = value

    @property
    def error(self) -> str:
        return self.error_message or ""

    @error.setter
    def error(self, value: str) -> None:
        self.error_message = value

    @property
    def dedupe_key(self) -> str:
        return self.idempotency_key or ""

    @dedupe_key.setter
    def dedupe_key(self, value: str) -> None:
        self.idempotency_key = value

    def brief(self) -> dict[str, Any]:
        # Explicit dict, NOT asdict(): this preserves the exact external shape the
        # realtime/SSE + route consumers already read, regardless of subclassing.
        d: dict[str, Any] = {
            "id": self.id,
            "kind": self.kind,
            "payload": self.payload,
            "status": self.status,
            "session_key": self.session_key,
            "run_id": self.run_id,
            "priority": self.priority,
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "timeout": self.timeout,
            "created_at": self.created_ts,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "next_run_at": self.next_run_at,
            "error": self.error,
            "dedupe_key": self.dedupe_key,
            "created": self.created,
        }
        d["has_result"] = self.result is not None
        if self.started_at and self.finished_at:
            d["elapsed_ms"] = int((self.finished_at - self.started_at) * 1000)
        elif self.started_at:
            d["elapsed_ms"] = int((time.time() - self.started_at) * 1000)
        else:
            d["elapsed_ms"] = None
        d["duration_ms"] = int(((self.finished_at or time.time()) - (self.started_at or self.created_ts)) * 1000)
        d["wait_ms"] = int(((self.started_at or time.time()) - self.created_ts) * 1000)
        return d


class JobContext:
    """What a handler gets: the payload, an emitter, and cancellation."""

    def __init__(self, job: Job, bus: RunBus, queue: JobQueue):
        self.job = job
        self._bus = bus
        self._queue = queue
        self.id = job.id
        self.kind = job.kind
        self.payload = job.payload
        self.run_id = job.run_id

    @property
    def emit(self) -> Callable[[str, dict[str, Any]], None]:
        return self._queue.emit_for(self.job)

    def should_cancel(self) -> bool:
        return self._bus.is_cancelled(self.run_id) or self.job.status == STATUS_CANCELLED

    def pending_steers(self) -> list[str]:
        """Drain mid-run steering instructions queued via POST /run/steer."""
        return self._bus.pending_steers(self.run_id)

    def log(self, message: str, level: str = "info") -> None:
        self.emit("log", {"level": level, "message": str(message)[:1000]})


class Lane:
    """One serialized FIFO of jobs (normally one per platform:user)."""

    def __init__(self, key: str):
        self.key = key
        self.pending: deque[Job] = deque()
        self.running = False
        self.task: asyncio.Task | None = None


class JobQueue:
    def __init__(
        self,
        *,
        workers: int | None = None,
        maxsize: int | None = None,
        default_timeout: float | None = None,
        bus: RunBus | None = None,
        persist: str | None = None,
        backend: str | None = None,
        keep_finished: int | None = None,
        keep_results: int | None = None,
    ):
        self.workers = int(workers if workers is not None else getattr(config, "gateway_queue_workers", 4))
        self.maxsize = int(maxsize if maxsize is not None else getattr(config, "gateway_queue_maxsize", 500))
        # Retention: at most ``keep_finished`` terminal jobs stay in memory
        # (the durable log still has every job for status/result/history), and
        # at most ``keep_results`` newest job_*.json files stay in results_dir.
        self.keep_finished = max(
            0,
            int(keep_finished if keep_finished is not None else getattr(config, "gateway_queue_keep_finished", 20)),
        )
        self.keep_results = max(
            0,
            int(keep_results if keep_results is not None else getattr(config, "gateway_queue_keep_results", 100)),
        )
        self.default_timeout = float(
            default_timeout if default_timeout is not None else getattr(config, "gateway_queue_timeout", 300)
        )
        self.bus = bus or run_bus
        self.enabled = bool(getattr(config, "gateway_queue_enabled", True))
        self.backend = str(backend or getattr(config, "gateway_queue_backend", "inprocess")).lower()
        self.handlers: dict[str, JobHandler] = {}
        self.jobs: dict[str, Job] = {}
        self._order: deque[str] = deque(maxlen=self.maxsize)
        self._lanes: dict[str, Lane] = {}
        self._recent_keys: dict[str, str] = {}  # dedupe key -> job id
        self._sem: asyncio.Semaphore | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._started = False
        self._stopped = False
        # Queue-owned drain flag. It is deliberately NOT the process-wide
        # lifecycle flag: a queue instance knows when *it* is shutting down,
        # and a freshly constructed queue (tests, an in-process restart) starts
        # accepting work again.
        self._draining = False
        self.retry_backoff = float(getattr(config, "gateway_queue_retry_backoff", 1.5) or 1.5)
        self.cancel_grace = float(getattr(config, "gateway_queue_cancel_grace", 15) or 15)
        self.persist_path = Path(persist or config.resolve_path(str(getattr(config, "gateway_jobs_log", "data/jobs/jobs.jsonl"))))
        self.results_dir = self.persist_path.parent / "results"
        self.stats_counts = {"submitted": 0, "succeeded": 0, "failed": 0, "cancelled": 0, "retried": 0, "rejected": 0}
        self._redis = None

    # ------------------------------------------------------------------ wiring
    def register(self, kind: str, handler: JobHandler, *, overwrite: bool = True) -> None:
        if kind in self.handlers and not overwrite:
            return
        self.handlers[kind] = handler

    def handler(self, kind: str) -> JobHandler | None:
        return self.handlers.get(kind)

    async def start(self) -> dict[str, Any]:
        """Bind to the running loop; recover the durable log; spin up lanes on demand."""
        if not self.enabled:
            info = self.status()
            info["note"] = "queue disabled by config — /command and webhooks run inline"
            logger.warning("[Queue] disabled (gateway_queue_enabled=0) — inline execution")
            return info
        self._loop = asyncio.get_running_loop()
        self._sem = asyncio.Semaphore(max(1, self.workers))
        self._started = True
        self._stopped = False
        self._draining = False
        recovered = self._load_durable_log()
        # Trim any result-file backlog left by earlier runs (or a lower cap).
        self._prune_results()
        if self.backend == "redis":
            try:
                from gateway.redis_backend import RedisStreamsConsumer, redis_available

                ok, detail = redis_available()
                if not ok:
                    logger.info(f"[Queue] redis backend unavailable ({detail}) → in-process lanes")
                    self._redis = None
                else:
                    self._redis = RedisStreamsConsumer(self)
                    info = await self._redis.start()
                    logger.info(f"[Queue] redis streams attached ({detail}) {info or ''}")
            except Exception as e:
                logger.error(f"[Queue] redis backend failed ({e}) → in-process lanes")
                self._redis = None
        info = self.status()
        info["recovered"] = recovered
        logger.warning(
            f"[Queue] workers={self.workers} timeout={self.default_timeout}s backend={self.backend} enabled={self.enabled}"
        )
        return info

    async def stop(self, drain_timeout: float = 5.0) -> None:
        # Refuse new work for the rest of this instance's life: jobs accepted
        # now would only be cancelled by the drain that is about to run.
        self._draining = True
        self._stopped = True
        if self._redis is not None:
            try:
                await self._redis.stop()
            except Exception:
                pass
        pending = [t for lane in self._lanes.values() if lane.task for t in [lane.task] if not t.done()]
        if pending and drain_timeout > 0:
            try:
                await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=drain_timeout)
            except asyncio.TimeoutError:
                for t in pending:
                    t.cancel()
        self._started = False

    # ------------------------------------------------------------------ intake
    def emit_for(self, job: Job) -> Callable[[str, dict[str, Any]], None]:
        def emit(event_type: str, data: dict[str, Any] | None = None) -> None:
            try:
                payload = dict(data or {})
                payload.setdefault("job_id", job.id)
                self.bus.publish(job.run_id, event_type, payload)
                self._record({"job_id": job.id, "event": event_type, "data": _trim(payload)})
            except Exception:
                pass

        return emit

    def _refuse_if_draining(self, kind: str) -> None:
        """Reject new work once this queue has begun shutting down.

        A drain is a promise that in-flight jobs may finish; a job accepted
        now would only be cancelled a moment later, so refusing it here (503,
        retryable) is both honest and cheap for the caller — and it matches
        the 503 ``/readyz`` already advertises.
        """
        if not self._draining:
            return
        from core.errors import UnavailableError

        raise UnavailableError(
            f"gateway is shutting down; not accepting new '{kind}' work",
            details={"kind": kind},
        )

    def submit(
        self,
        kind: str,
        payload: dict[str, Any] | None = None,
        *,
        session_key: str = "",
        priority: int = 0,
        timeout: float | None = None,
        max_attempts: int | None = None,
        dedupe_key: str = "",
        job_id: str | None = None,
        run_id: str | None = None,
        origin: dict[str, str] | None = None,
    ) -> Job:
        """Enqueue a job. Synchronous on purpose: FastAPI handlers, channel
        callbacks and the CLI all share one entry point, and nothing here blocks.

        Raises :class:`core.errors.UnavailableError` while the gateway is
        draining for shutdown: accepting new work during a drain would let
        jobs start that the shutdown is about to cancel, and it contradicts
        the 503 that ``/readyz`` already advertises.
        """
        payload = dict(payload or {})
        self._refuse_if_draining(kind)
        if kind not in self.handlers:
            raise KeyError(f"no handler registered for job kind '{kind}' (known: {sorted(self.handlers)})")
        if len(self.jobs) >= self.maxsize * 2:
            # keep memory bounded; oldest finished jobs are dropped first
            self._evict_old()
        session_key = session_key or str(payload.get("session_key") or "default")
        effective_timeout = float(timeout if timeout is not None else self.default_timeout)
        if timeout is None and bool(getattr(config, "full_access", False)):
            # Full-access turns lift step and wall-clock budgets; the queue's
            # default job timeout must not kill one mid-task. Only an explicit
            # timeout from a caller still bounds the job.
            effective_timeout = 0.0
        job = Job(
            id=job_id or f"job_{uuid.uuid4().hex[:10]}",
            type=kind,
            payload=payload,
            session_key=session_key,
            run_id=run_id or f"run_{uuid.uuid4().hex[:8]}",
            priority=int(priority),
            timeout=effective_timeout,
            max_attempts=max(1, int(max_attempts if max_attempts is not None else 1)),
            idempotency_key=dedupe_key,
            origin=dict(origin) if origin is not None else turn_origin().as_dict(),
        )
        # Carry the parent mission/task correlation ID so lifecycle events are traceable.
        if payload.get("mission_id"):
            job.mission_id = str(payload.get("mission_id"))
        _emit_lifecycle_event(job, "job.created", status=STATUS_QUEUED)
        if dedupe_key and dedupe_key in self._recent_keys:
            existing_id = self._recent_keys[dedupe_key]
            existing = self.jobs.get(existing_id)
            if existing and existing.status in (STATUS_QUEUED, STATUS_RUNNING):
                self._record({"job_id": job.id, "event": "deduped", "into": existing_id})
                return existing
        self.jobs[job.id] = job
        self._order.append(job.id)
        if dedupe_key:
            self._recent_keys[dedupe_key] = job.id
        self.stats_counts["submitted"] += 1
        self.bus.start(job.run_id, label=f"{kind}:{job.id}")
        self._record(
            {
                "job_id": job.id,
                "event": "queued",
                "kind": kind,
                "session_key": session_key,
                "run_id": job.run_id,
                "data": _trim(payload),
            }
        )
        self.bus.publish(job.run_id, "job_queued", {"job_id": job.id, "kind": kind, "session_key": session_key})
        _emit_lifecycle_event(job, "job.queued", status=STATUS_QUEUED)
        self._kick(job)
        return job

    def _kick(self, job: Job) -> None:
        lane = self._lanes.get(job.session_key)
        if lane is None:
            lane = Lane(job.session_key)
            self._lanes[job.session_key] = lane
        if job.priority:
            # priority > 0 → insert ahead of the FIFO tail but after running work
            insert_at = len(lane.pending)
            while insert_at > 0 and lane.pending[insert_at - 1].priority < job.priority:
                insert_at -= 1
            lane.pending.insert(insert_at, job)
        else:
            lane.pending.append(job)
        if not lane.running and self._started and self._loop is not None:
            lane.running = True
            lane.task = self._loop.create_task(self._drain_lane(lane))

    def _lane_ready(self) -> bool:
        return self._started and self._loop is not None and not self._stopped

    async def _drain_lane(self, lane: Lane) -> None:
        try:
            while lane.pending:
                if self._stopped:
                    for job in list(lane.pending):
                        lane.pending.remove(job)
                        self._finalize(job, STATUS_CANCELLED, error="gateway shutting down")
                    break
                job = lane.pending.popleft()
                if self._sem is not None:
                    await self._sem.acquire()
                try:
                    await self._execute(job)
                finally:
                    if self._sem is not None:
                        self._sem.release()
        finally:
            lane.running = False
            if not lane.pending:
                self._lanes.pop(lane.key, None)

    # --------------------------------------------------------------- execution
    async def _execute(self, job: Job) -> None:
        handler = self.handlers.get(job.kind)
        job.status = STATUS_RUNNING
        job.attempts += 1  # attempts == times executed (1-based)
        job.started_at = time.time()
        job.next_run_at = None
        ctx = JobContext(job, self.bus, self)
        self.bus.publish(
            job.run_id,
            "job_started",
            {"job_id": job.id, "kind": job.kind, "attempt": job.attempts, "max_attempts": job.max_attempts},
        )
        _emit_lifecycle_event(job, "job.started", status=STATUS_RUNNING, extra={"attempt": job.attempts})
        self._record({"job_id": job.id, "event": "started", "attempt": job.attempts})
        try:
            if handler is None:
                raise KeyError(f"handler for '{job.kind}' disappeared")
            # Exactly one invocation per attempt — a tool loop must never run twice.
            # Async handlers run on the loop; blocking handlers run in the pool so
            # the gateway stays responsive while a job is mid-tool-call.
            if inspect.iscoroutinefunction(handler):
                pending = asyncio.ensure_future(_call_with_context(handler, ctx))
                result = await (asyncio.wait_for(pending, timeout=job.timeout) if job.timeout else pending)
            else:
                fut = self._loop.run_in_executor(None, _call_with_context, handler, ctx)
                if job.timeout:
                    try:
                        result = await asyncio.wait_for(asyncio.shield(fut), timeout=job.timeout)
                    except asyncio.TimeoutError:
                        # Ask politely first: the handler polls ctx.should_cancel()
                        # (and the agent loop polls the run bus) and unwinds itself.
                        ctx.emit("cancel_requested", {"reason": f"job timeout after {job.timeout}s"})
                        self.bus.cancel(job.run_id)
                        _emit_lifecycle_event(job, "job.timeout", status=STATUS_RUNNING, error=f"timed out after {job.timeout}s")
                        try:
                            result = await asyncio.wait_for(fut, timeout=self.cancel_grace)
                        except asyncio.CancelledError:
                            raise
                        except Exception as inner:
                            raise TimeoutError(
                                f"job exceeded {job.timeout}s and stopped with: {type(inner).__name__}: {inner}"
                            ) from inner
                else:
                    result = await fut
            if not isinstance(result, dict):
                result = {"result": result}
            job.result = result
            self._finalize(job, STATUS_DONE)
        except asyncio.CancelledError:
            self._finalize(job, STATUS_CANCELLED, error="cancelled")
            raise
        except Exception as e:
            retriable = job.attempts < max(1, job.max_attempts) and not isinstance(e, _NO_RETRY_ERRORS)
            if retriable:
                self.stats_counts["retried"] += 1
                delay = min(30.0, self.retry_backoff**job.attempts)
                # When the retry is due: the jobs table uses it for the wait reason.
                job.next_run_at = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
                self.bus.publish(
                    job.run_id, "job_retry", {"job_id": job.id, "error": str(e)[:400], "attempt": job.attempts, "in": delay}
                )
                _emit_lifecycle_event(
                    job,
                    "job.retry",
                    status=STATUS_QUEUED,
                    error=f"{type(e).__name__}: {e}",
                    extra={"attempt": job.attempts, "in": delay},
                )
                self._record({"job_id": job.id, "event": "retry", "error": str(e)[:400]})
                job.status = STATUS_QUEUED
                if self._loop is not None:
                    self._loop.call_later(delay, self._requeue, job)
                return
            self._finalize(job, STATUS_FAILED, error=f"{type(e).__name__}: {e}")
        except BaseException as e:  # noqa: BLE001 - never let a lane die silently
            self._finalize(job, STATUS_FAILED, error=f"{type(e).__name__}: {e}")

    def _requeue(self, job: Job) -> None:
        if self._stopped:
            self._finalize(job, STATUS_INTERRUPTED, error="shutdown before retry")
            return
        self._kick(job)

    def _finalize(self, job: Job, status: str, result: dict[str, Any] | None = None, error: str = "") -> None:
        if job.status in (*_TERMINAL_STATUSES, STATUS_INTERRUPTED):
            # Already finalized (done / failed / cancelled / interrupted): never
            # re-publish events, re-count stats or re-announce the same job.
            return
        job.status = status
        job.finished_at = time.time()
        job.next_run_at = None
        if result is not None:
            job.result = result
        if error:
            job.error = str(error)[:2000]
        if status == STATUS_DONE:
            self.stats_counts["succeeded"] += 1
        elif status == STATUS_FAILED:
            self.stats_counts["failed"] += 1
        elif status == STATUS_CANCELLED:
            self.stats_counts["cancelled"] += 1
        self._persist_result(job)
        self._record(
            {
                "job_id": job.id,
                "event": "finished",
                "status": status,
                "error": job.error[:500],
                "duration_ms": job.brief()["duration_ms"],
            }
        )
        self.bus.publish(
            job.run_id,
            "job_finished",
            {
                "job_id": job.id,
                "status": status,
                "error": job.error[:500],
                "duration_ms": job.brief()["duration_ms"],
                "result_preview": _trim(job.result or {}),
            },
        )
        # The run must be terminal on the RunBus BEFORE the lifecycle event
        # reaches the canonical EventBus. The presence kernel derives the
        # terminal state from that lifecycle event and asks the RunBus whether
        # anything is still active — finishing afterwards meant the kernel
        # always saw this very run as "running" and presence latched at
        # "working / another task is still active" forever.
        try:
            self.bus.finish(
                job.run_id,
                "finished" if status == STATUS_DONE else status,
                result=job.result,
                error=job.error if status == STATUS_FAILED else "",
            )
        except Exception:
            pass
        _emit_lifecycle_event(
            job,
            _lifecycle_event_type(status),
            status=status,
            error=job.error if status == STATUS_FAILED else "",
            extra={"duration_ms": job.brief()["duration_ms"]},
        )
        # Background work that finished (mission, research, computer task, ...)
        # tells the person through the floating overlay: a few-word title, a
        # short summary bubble, and - for jobs only - a spoken summary. Never
        # inside a test run (would spawn Electron / touch shared bridge state).
        try:
            if not os.getenv("PYTEST_CURRENT_TEST"):
                from core import presence_notify

                presence_notify.notify_job_done(job)
        except Exception:
            pass
        # Drop the oldest finished jobs from memory once over the retention cap;
        # started/running/queued jobs are never touched here.
        self._trim_finished()

    # ------------------------------------------------------------------ control
    def cancel(self, job_id: str) -> dict[str, Any]:
        job = self.jobs.get(job_id)
        if not job:
            return {"cancelled": False, "error": f"unknown job '{job_id}'"}
        if job.status in (STATUS_DONE, STATUS_FAILED, STATUS_CANCELLED):
            return {"cancelled": False, "job_id": job_id, "status": job.status, "reason": "already terminal"}
        if job.status == STATUS_QUEUED and job in (
            self._lanes.get(job.session_key).pending if self._lanes.get(job.session_key) else []
        ):
            lane = self._lanes[job.session_key]
            try:
                lane.pending.remove(job)
            except ValueError:
                pass
            self._finalize(job, STATUS_CANCELLED, error="cancelled before start")
            return {"cancelled": True, "job_id": job_id, "stage": "queued"}
        self.bus.cancel(job.run_id)
        self.bus.publish(job.run_id, "cancel_requested", {"job_id": job_id})
        _emit_lifecycle_event(job, "job.cancel_requested", status=STATUS_RUNNING, error="cancel requested (cooperative)")
        return {"cancelled": True, "job_id": job_id, "stage": "cooperative", "note": "agent will stop at its next step boundary"}

    def status(self, job_id: str | None = None) -> dict[str, Any]:
        if job_id:
            job = self.jobs.get(job_id)
            if not job:
                recovered = self._lookup_logged_job(job_id)
                if recovered is not None:
                    recovered["found"] = True
                    return recovered
                # NOTE: ``found`` is explicit on purpose. Every Job.brief()
                # carries an ``error`` field (empty string on success), so a
                # caller cannot use `"error" in payload` to detect an unknown
                # job — that mistake made /jobs/{id} answer 404 for jobs that
                # had already succeeded, breaking the dashboard's poll loop.
                return {"error": f"unknown job '{job_id}'", "job_id": job_id, "found": False}
            out = job.brief()
            out["found"] = True
            out["result"] = _trim(job.result or {}, limit=6000) if job.status == STATUS_DONE else None
            out["result_path"] = str(self.results_dir / f"{job.id}.json") if job.status == STATUS_DONE else None
            out["events"] = self.bus.history(job.run_id, limit=20)
            out["run"] = self.bus.snapshot(job.run_id)
            return out
        by_status: dict[str, int] = {}
        for j in self.jobs.values():
            by_status[j.status] = by_status.get(j.status, 0) + 1
        return {
            "found": True,
            "enabled": self.enabled,
            "started": self._started,
            "backend": self.backend,
            "workers": self.workers,
            "maxsize": self.maxsize,
            "keep_finished": self.keep_finished,
            "default_timeout": self.default_timeout,
            "registered_kinds": sorted(self.handlers),
            "by_status": by_status,
            "queues": {k: len(v.pending) for k, v in self._lanes.items() if v.pending},
            "stats": self.stats_counts,
            "log": str(self.persist_path),
        }

    def list_jobs(self, *, limit: int = 50, status: str | None = None, session_key: str | None = None) -> list[dict[str, Any]]:
        rows = [self.jobs[i].brief() for i in reversed(list(self._order)) if i in self.jobs]
        if status:
            rows = [r for r in rows if r["status"] == status]
        if session_key:
            rows = [r for r in rows if r.get("session_key") == session_key]
        return rows[: max(1, int(limit))]

    def events(self, job_id: str, *, after: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        job = self.jobs.get(job_id)
        if not job:
            return []
        return self.bus.history(job.run_id, after=after, limit=limit)

    def _lookup_logged_job(self, job_id: str) -> dict[str, Any] | None:
        """Answer for a job from a previous process (read from the durable log)."""
        try:
            if not self.persist_path.exists():
                return None
            found: dict[str, Any] | None = None
            for line in reversed(self.persist_path.read_text(errors="ignore", encoding="utf-8").splitlines()[-4000:]):
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("job_id") != job_id:
                    continue
                if found is None:
                    found = dict(rec)
                    found.setdefault("status", "running")
                if rec.get("event") == "finished":
                    found["status"] = rec.get("status") or "succeeded"
                    found["error"] = rec.get("error") or ""
                    found["duration_ms"] = rec.get("duration_ms")
                    break
                if rec.get("event") == "started":
                    found["status"] = "interrupted"
            if found is None:
                return None
            result_file = self.results_dir / f"{job_id}.json"
            found["job_id"] = job_id
            found["recovered"] = True
            if result_file.exists():
                try:
                    found["result"] = _trim(json.loads(result_file.read_text(encoding="utf-8")), limit=4000)
                except Exception:
                    pass
            found.setdefault("payload", {})
            found["result_path"] = str(result_file) if result_file.exists() else None
            return found
        except Exception:
            return None

    def result(self, job_id: str) -> dict[str, Any] | None:
        job = self.jobs.get(job_id)
        if job and job.result is not None:
            return job.result
        path = self.results_dir / f"{job_id}.json"
        if path.exists():
            try:
                stored = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                return None
            # the on-disk record is a small envelope; callers want the payload
            if isinstance(stored, dict) and "result" in stored and stored.get("job_id") == job_id:
                return stored["result"]
            return stored
        return None

    # ---------------------------------------------------------------- durability
    def _record(self, line: dict[str, Any]) -> None:
        try:
            self.persist_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.persist_path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": _now(), **line}, default=str) + "\n")
        except Exception:
            pass

    def _persist_result(self, job: Job) -> None:
        if job.result is None:
            return
        try:
            self.results_dir.mkdir(parents=True, exist_ok=True)
            (self.results_dir / f"{job.id}.json").write_text(
                json.dumps(
                    {"job_id": job.id, "kind": job.kind, "status": job.status, "finished": _now(), "result": job.result},
                    default=str,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception:
            return
        # Keep the results directory bounded; only runs when over the cap.
        self._prune_results()

    def _prune_results(self) -> None:
        """Keep at most ``keep_results`` newest ``job_*.json`` result files.

        Only regular files named ``job_*.json`` inside ``results_dir`` are ever
        considered — anything else (notes, other agents' files) is left alone.
        Oldest are removed first by mtime; errors are swallowed like the rest
        of the persistence code. ``keep_results == 0`` keeps none.
        """
        try:
            if not self.results_dir.is_dir():
                return
            files = []
            for entry in self.results_dir.iterdir():
                if entry.name.startswith("job_") and entry.name.endswith(".json") and entry.is_file():
                    try:
                        files.append((entry.stat().st_mtime, entry.name, entry))
                    except OSError:
                        continue
            excess = len(files) - self.keep_results
            if excess <= 0:
                return
            files.sort(key=lambda item: (item[0], item[1]))
            for _mtime, _name, path in files[:excess]:
                try:
                    path.unlink()
                except OSError:
                    pass
        except Exception:
            pass

    def set_log_path(self, path) -> Path:
        """Relocate the durable log + results dir (tests, or moving state off a small disk)."""
        self.persist_path = Path(path)
        self.results_dir = self.persist_path.parent / "results"
        try:
            self.results_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        return self.persist_path

    @staticmethod
    def read_records(path, tail: int = 4000) -> tuple[dict[str, dict[str, Any]], list[str], int]:
        """Fold the append-only log into ``({job_id: latest record}, submission order, lines seen)``.

        Shared by restart recovery and the CLI, so both agree on what a job's
        state was — including jobs that finished in another process.
        """
        latest: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        path = Path(path)
        if not path.exists():
            return latest, order, 0
        try:
            lines = path.read_text(errors="ignore", encoding="utf-8").splitlines()[-max(1, int(tail)) :]
        except Exception:
            return latest, order, 0
        for line in lines:
            try:
                rec = json.loads(line)
            except Exception:
                continue
            jid = rec.get("job_id")
            if not jid:
                continue
            if jid not in latest:
                order.append(jid)
            prev = latest.get(jid) or {}
            event = rec.get("event")
            merged = {**prev, **rec}
            if event == "queued":
                merged["status"] = STATUS_QUEUED
            elif event == "started":
                merged["status"] = STATUS_RUNNING
            elif event == "retry":
                merged["status"] = STATUS_QUEUED
            elif event == "deduped":
                merged["status"] = prev.get("status") or STATUS_QUEUED
                merged["deduped_into"] = rec.get("into")
            elif event == "finished":
                merged["status"] = rec.get("status") or STATUS_DONE
                merged["duration_ms"] = rec.get("duration_ms")
            latest[jid] = merged
        return latest, order, len(lines)

    def read_log(self, path=None, limit: int = 50, *, include_live: bool = True) -> list[dict[str, Any]]:
        """Log-shaped rows, newest first, merging disk history with live state."""
        latest, _order = self.read_records(Path(path) if path else self.persist_path)[:2]
        rows: dict[str, dict[str, Any]] = dict(latest)
        if include_live:
            for jid, job in self.jobs.items():
                rows[jid] = {
                    **rows.get(jid, {}),
                    **job.brief(),
                    "finished": job.finished_at or 0.0,
                    "result_brief": _brief_result(job.result),
                }
        out = sorted(rows.values(), key=_row_time, reverse=True)
        out = out[: max(1, int(limit))]
        # Log rows carry ``job_id``; live rows carry ``id``. Expose both so
        # callers merging live + log rows see one stable key.
        for row in out:
            if "id" not in row and row.get("job_id"):
                row["id"] = row["job_id"]
        return out

    def _load_durable_log(self, *, replay_limit: int = 50) -> dict[str, Any]:
        """Rehydrate unfinished jobs from the append-only log after a restart.

        Only jobs that were still queued/running when the previous process
        stopped are loaded into memory — as ``interrupted`` so they are not
        silently lost. Finished jobs are NOT rehydrated: the durable log and
        ``results/`` already answer for them via ``status()``, ``result()``,
        ``recent_jobs()`` and ``rover jobs list``, and loading them would make
        the live queue (``list_jobs`` / Running now) look busy after restart.
        """
        latest, order, seen = self.read_records(self.persist_path)
        if not latest:
            return {"seen": 0, "interrupted": 0, "recovered": 0, "jobs": 0}

        interrupted = 0
        recovered = 0
        for jid in order[-replay_limit:]:
            rec = latest[jid]
            status = rec.get("status") or STATUS_INTERRUPTED
            if status not in (STATUS_QUEUED, STATUS_RUNNING):
                continue  # already finished (or interrupted) in a previous process
            if rec.get("deduped_into"):
                continue  # a deduped submission never ran; its target owns the work
            status = STATUS_INTERRUPTED
            interrupted += 1
            if jid in self.jobs:
                continue
            job = Job(
                id=jid,
                type=str(rec.get("kind") or "unknown"),
                session_key=str(rec.get("session_key") or "default"),
                run_id=str(rec.get("run_id") or jid),
                status=status,
                error_message=str(rec.get("error") or "") or "interrupted by gateway restart",
            )
            self.jobs[job.id] = job
            self._order.append(job.id)
            recovered += 1
        return {"seen": seen, "interrupted": interrupted, "recovered": recovered, "jobs": len(latest)}

    def _drop_job(self, jid: str) -> None:
        """Remove one job from the in-memory maps (log + result file untouched)."""
        try:
            self._order.remove(jid)
        except ValueError:
            pass
        job = self.jobs.pop(jid, None)
        if job and job.dedupe_key and self._recent_keys.get(job.dedupe_key) == jid:
            self._recent_keys.pop(job.dedupe_key, None)

    def _trim_finished(self) -> None:
        """Keep at most ``keep_finished`` finished jobs in memory.

        Active jobs (queued/running/retrying) are never dropped, even when they
        outnumber the cap. The oldest terminal jobs (by submission order) go
        first; the durable log and results dir still answer for them.
        """
        finished = [
            jid for jid in self._order if (job := self.jobs.get(jid)) is not None and job.status in _TERMINAL_STATUSES
        ]
        excess = len(finished) - self.keep_finished
        if excess <= 0:
            return
        for jid in finished[:excess]:
            self._drop_job(jid)

    def _evict_old(self) -> None:
        for _ in range(200):
            victim = None
            for jid in list(self._order)[:]:
                job = self.jobs.get(jid)
                if job and job.status in _TERMINAL_STATUSES:
                    victim = jid
                    break
            if victim is None:
                break
            self._drop_job(victim)
        self.stats_counts["rejected"] += 1

    def recent_jobs(self, limit: int = 10) -> list[dict[str, Any]]:
        """Most recent jobs (any status), log-shaped for the CLI and ``GET /jobs``.

        Live jobs first, then whatever the durable log remembers — a restart must
        not make the queue look empty.
        """
        out: list[dict[str, Any]] = []
        seen: set = set()
        for jid in reversed(list(self._order)):
            job = self.jobs.get(jid)
            if job is None:
                continue
            d = job.brief()
            d["finished"] = job.finished_at or 0.0
            d["result_brief"] = _brief_result(job.result)
            out.append(d)
            seen.add(jid)
            if len(out) >= max(1, int(limit)):
                return out
        for row in self.read_log(limit=max(1, int(limit)) * 2):
            if row.get("job_id") in seen:
                continue
            out.append(row)
            if len(out) >= max(1, int(limit)):
                break
        return out[: max(1, int(limit))]

    def recent_completed(self, limit: int = 10) -> list[dict[str, Any]]:
        return [row for row in self.recent_jobs(limit * 3) if row.get("status") == STATUS_DONE][:limit]


class CancelledError_(Exception):  # noqa: N801, N818 - trailing underscore avoids clashing with asyncio.CancelledError; public marker name
    """Marker handlers can raise to stop a job without triggering a retry."""


try:  # the agent loop raises this when a run is cancelled mid-step
    from core.run_hooks import CancelledRun as _CancelledRun
except Exception:  # pragma: no cover
    _CancelledRun = None

_NO_RETRY_ERRORS: tuple = tuple(e for e in (asyncio.CancelledError, CancelledError_, _CancelledRun) if e is not None)


def _row_time(row: dict[str, Any]) -> float:
    """Sortable timestamp for a log row: epoch floats and ISO strings both occur.

    Live jobs carry ``time.time()`` floats, the JSONL log carries ISO-8601 — a
    restart merges the two, so sorting must not assume one shape.
    """
    from datetime import datetime

    for key in ("finished", "finished_at", "created", "created_at", "ts", "at"):
        value = row.get(key)
        if value is None or value == "":
            continue
        if isinstance(value, (int, float)):
            return float(value)
        try:
            return datetime.fromisoformat(str(value)).timestamp()
        except Exception:
            try:
                return float(value)
            except Exception:
                continue
    return 0.0


def _call_with_context(handler: JobHandler, ctx: JobContext) -> Any:
    """Run a sync handler in a worker thread; supports ``emit=`` kwarg handlers.

    While the handler runs, the job's correlation IDs are exposed on this thread so
    any work the handler (or the agent it runs) spawns inherits the parent run /
    mission / task ids — the delegation path reads them via :func:`current_job_context`.
    """
    try:
        sig = inspect.signature(handler)
        params = sig.parameters
    except (TypeError, ValueError):
        params = {}
    set_current_job_context(ctx.job)
    # A turn that was queued keeps the origin of the request that queued it, so a
    # pointer tool it calls still knows it was asked from another device.
    origin_token = set_turn_origin(TurnOrigin.from_dict(getattr(ctx.job, "origin", None)))
    try:
        if "emit" in params and "ctx" not in params:
            return handler(ctx.payload, emit=ctx.emit)
        if "ctx" in params:
            return handler(ctx)
        if params and next(iter(params.values())).kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            first = next(iter(params.values()))
            if first.name in ("payload", "job"):
                return handler(ctx.payload)
        return handler(ctx)
    finally:
        reset_turn_origin(origin_token)
        clear_current_job_context()


def _trim(data: Any, limit: int = 1500) -> Any:
    """Shrink big payloads for logs/events without losing the shape."""
    if isinstance(data, str):
        return data[:limit] + ("…[truncated]" if len(data) > limit else "")
    if isinstance(data, dict):
        out = {}
        for k, v in list(data.items())[:24]:
            if isinstance(v, (dict, list)):
                txt = json.dumps(v, default=str)
                out[k] = _trim(v, limit // 2) if len(txt) > limit else v
            elif isinstance(v, str) and len(v) > limit:
                out[k] = _trim(v, limit)
            else:
                out[k] = v
        return out
    if isinstance(data, list):
        head = [_trim(x, limit // 2) for x in data[:8]]
        if len(data) > 8:
            head.append(f"…{len(data) - 8} more")
        return head
    return data


def _brief_result(result: dict[str, Any] | None, limit: int = 160) -> str:
    """One-line summary of a job result for `rover jobs list` / listings."""
    if not isinstance(result, dict):
        return str(result or "")[:limit]
    for key in ("response", "answer", "final_answer", "summary", "text", "error"):
        val = result.get(key)
        if isinstance(val, str) and val.strip():
            return " ".join(val.split())[:limit]
    bits = []
    if result.get("steps") is not None:
        bits.append(f"steps={result.get('steps')}")
    if result.get("tool_calls") is not None:
        bits.append(f"tools={len(result.get('tool_calls') or [])}")
    if result.get("children") is not None:
        bits.append(f"children={result.get('succeeded')}/{result.get('children')}")
    keys = [k for k in result if k not in {"steps", "tool_calls", "children", "succeeded"}][:4]
    if keys:
        bits.append("keys=" + ",".join(keys))
    return " ".join(bits)[:limit]


job_queue = JobQueue()
