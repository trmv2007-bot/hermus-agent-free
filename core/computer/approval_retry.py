"""Retry an approved ``computer_task`` at the route level, not the ToolGateway.

``computer_task`` is the permission-guard name the computer routes use; it has
no ToolRegistry executor because the routes own the work (a background task, a
resume, delegation, a benchmark). An approval retry for it starts the same work
the matching route would, once, from the stored redacted args.
"""

from __future__ import annotations

import threading
from typing import Any


def _task_id_for(task: str, task_id: str | None) -> str | None:
    """The same id ``/computer/run`` generates when the caller left it null."""
    if task_id:
        return str(task_id)
    if not task:
        return None
    from datetime import datetime

    from .computer_agent import _slug

    return f"{datetime.now().strftime('%Y-%m-%d')}-{_slug(task)}"


def _invalid(message: str) -> dict[str, Any]:
    return {"ok": False, "status": "error", "error_code": "INVALID_ARGS", "error_message": message}


def start_approved_computer_task(args: dict[str, Any] | None) -> dict[str, Any]:
    """Start the computer work the approved request was for.

    Mirrors the routes:
    * ``run`` (default, when no action was recorded): ``/computer/run``
    * ``resume``: ``/computer/resume/{task_id}``
    * ``delegate``: ``/computer/delegate``
    * ``benchmark``: ``/computer/benchmark/run``

    The work runs in a daemon thread and the return value says plainly that it
    started; it never claims the task finished.
    """
    args = dict(args or {})
    action = str(args.get("action") or "run").strip().lower()
    task = str(args.get("task") or "").strip()

    if action == "run":
        if not task:
            return _invalid("task is required")
        dry_run = bool(args.get("dry_run", True))
        task_id = _task_id_for(task, args.get("task_id"))

        def _run() -> None:
            result = None
            failure = ""
            try:
                from core.computer import ComputerAgent

                result = ComputerAgent().run(task, task_id=task_id, dry_run=dry_run)
            except Exception as exc:  # noqa: BLE001
                failure = f"run failed: {exc}"
                from core.computer.events import publish

                publish("task_interrupted", {"task_id": task_id or task, "reason": failure})
            if not dry_run:
                # No queue job exists for an approved retry: announce the finish
                # here with the same bubble + voice the queue job would use.
                try:
                    from core import presence_notify

                    presence_notify.notify_computer_result(
                        result if isinstance(result, dict) else {"success": False, "error": failure, "task": task},
                        task=task,
                    )
                except Exception:  # noqa: BLE001
                    pass

        threading.Thread(target=_run, daemon=True).start()
        return {
            "ok": True,
            "success": True,
            "started": True,
            "action": "run",
            "task": task,
            "task_id": task_id,
            "dry_run": dry_run,
            "note": "task running in background; watch the Computer page",
        }

    if action == "resume":
        task_id = str(args.get("task_id") or "").strip()
        if not task_id:
            return _invalid("task_id is required to resume")
        from core.computer import TaskStore

        if TaskStore().load(task_id) is None:
            return {
                "ok": False,
                "status": "error",
                "error_code": "TASK_NOT_FOUND",
                "error_message": f"task '{task_id}' not found",
            }
        dry_run = bool(args.get("dry_run", True))

        def _resume() -> None:
            result = None
            failure = ""
            try:
                from core.computer import ComputerAgent

                result = ComputerAgent().resume(task_id, dry_run=dry_run)
            except Exception as exc:  # noqa: BLE001
                failure = f"resume failed: {exc}"
                from core.computer.events import publish

                publish("task_interrupted", {"task_id": task_id, "reason": failure})
            if not dry_run:
                try:
                    from core import presence_notify

                    presence_notify.notify_computer_result(
                        result if isinstance(result, dict) else {"success": False, "error": failure, "task": task},
                        task=task,
                    )
                except Exception:  # noqa: BLE001
                    pass

        threading.Thread(target=_resume, daemon=True).start()
        return {
            "ok": True,
            "success": True,
            "started": True,
            "action": "resume",
            "task_id": task_id,
            "dry_run": dry_run,
            "note": "resume running in background; watch the Computer page",
        }

    if action == "delegate":
        if not task:
            return _invalid("task is required")
        dry_run = bool(args.get("dry_run", True))
        wait = bool(args.get("wait", True))
        try:
            timeout = float(args.get("timeout", 180.0) or 180.0)
        except (TypeError, ValueError):
            timeout = 180.0
        raw_units = args.get("plan_units")
        approved_units = [u for u in raw_units if isinstance(u, dict) and u.get("unit_id")] if isinstance(raw_units, list) else []

        def _delegate() -> None:
            try:
                from core.computer import DelegationPlan, MultiAgentDelegator, WorkUnit

                delegator = MultiAgentDelegator()
                if approved_units:
                    plan = DelegationPlan(
                        task=task,
                        units=[
                            WorkUnit(
                                unit_id=str(u.get("unit_id")),
                                role=str(u.get("role", "generic")),
                                task=str(u.get("task", "")),
                                depends_on=list(u.get("depends_on") or []),
                                agent=u.get("agent"),
                                payload=dict(u.get("payload") or {}),
                            )
                            for u in approved_units
                        ],
                    )
                else:
                    plan = delegator.plan(task)
                delegator.execute(plan, wait=wait, timeout_per_unit=timeout, dry_run=dry_run)
            except Exception as exc:  # noqa: BLE001
                from core.computer.events import publish

                publish("task_interrupted", {"task_id": "delegation", "reason": f"delegation failed: {exc}"})

        threading.Thread(target=_delegate, daemon=True).start()
        return {
            "ok": True,
            "success": True,
            "started": True,
            "action": "delegate",
            "task": task,
            "task_id": None,
            "dry_run": dry_run,
            "note": "delegation running in background",
        }

    if action == "benchmark":
        dry_run = bool(args.get("dry_run", False))

        def _benchmark() -> None:
            try:
                from core.computer.benchmark import run_benchmark

                run_benchmark(
                    dry_run=dry_run,
                    max_tasks=int(args.get("max_tasks", 0) or 0),
                    categories=args.get("categories"),
                    max_difficulty=int(args.get("max_difficulty", 3) or 3),
                )
            except Exception as exc:  # noqa: BLE001
                from core.computer.events import publish

                publish("task_interrupted", {"task_id": "benchmark", "reason": f"benchmark failed: {exc}"})

        threading.Thread(target=_benchmark, daemon=True).start()
        return {
            "ok": True,
            "success": True,
            "started": True,
            "action": "benchmark",
            "dry_run": dry_run,
            "note": "benchmark running in background",
        }

    return {
        "ok": False,
        "status": "error",
        "error_code": "UNKNOWN_ACTION",
        "error_message": f"unsupported computer task action '{action}'",
    }
