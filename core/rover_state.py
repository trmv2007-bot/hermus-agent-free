"""Rover's own core state, in the shape Rover itself can read.

The Control Room shows the person which brain answers, what works right now,
what is open on the desktop, which goals/missions exist, which helper agents
are spawned and which jobs are queued. Until now the agent itself could not
read any of that: ask it "which model are you running on, and why" and the
answer came from whatever its prompt last said instead of the measured owners.

This module is the read-only tool + prompt hint over those same canonical
owners:

* ``brain``        :meth:`core.brain.resolve_brain` + ``pickup_line`` +
                   ``fix_command`` - which model answers, where it runs, why,
                   what to fix if it is the stub;
* ``capabilities`` :class:`core.self_model.SelfModel` - what works now, what is
                   blocked and the one command that enables it, the red lines;
* ``awareness``    :meth:`core.awareness.get_awareness` public snapshot - the
                   focused window, open windows, power/idle, clipboard
                   metadata (never clipboard text);
* ``missions``     :meth:`core.mission.MissionEngine.list_missions` - the
                   newest goals, their state and progress;
* ``helpers``      :func:`core.agents.pool.get_pool` - spawned helper agents;
* ``jobs``         :class:`gateway.queue.JobQueue` - queue status and the
                   newest jobs.

It is read-only by design: no setting changes, no job starts, no credential is
returned (``brain`` carries model/provider/kind and the masked existence of a
key is not even needed; API key fields and job payloads are never included).

Non-local turns are refused, the same fence the pointer tools use: the desktop
snapshot lists what is open on this PC, so a LAN peer may not read it. Chat
from other devices keeps working.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

#: The sections ``rover_state`` can return, in the order they are read.
SECTIONS: tuple[str, ...] = ("brain", "capabilities", "awareness", "missions", "helpers", "jobs")

#: What a person (or the model) is likely to call each section.
#: ``all`` expands to every section.
_ALIASES: dict[str, str] = {
    "brain": "brain",
    "model": "brain",
    "llm": "brain",
    "capabilities": "capabilities",
    "capability": "capabilities",
    "self": "capabilities",
    "skills": "capabilities",
    "awareness": "awareness",
    "desktop": "awareness",
    "screen": "awareness",
    "world": "awareness",
    "missions": "missions",
    "goals": "missions",
    "mission": "missions",
    "goal": "missions",
    "helpers": "helpers",
    "agents": "helpers",
    "workers": "helpers",
    "jobs": "jobs",
    "queue": "jobs",
    "running": "jobs",
}

#: ``resolve_brain`` probes local runtimes and model health (~5s cold on this
#: PC). The answer changes slowly, so the tool reuses it briefly; ``fresh=True``
#: bypasses the cache.
BRAIN_TTL_SECONDS = 120.0

_CACHE: dict[str, tuple[float, Any]] = {}

#: Refusal for a turn that started on another device.
TURN_STATE_REFUSAL = (
    "Reading Rover's own core state is local-only, and this turn started on {peer} rather than on this machine, "
    "so it was refused - the desktop snapshot lists what is open on this PC. Ask from the PC itself; "
    "chat from other devices still works."
)

#: How many rows a list section carries before the rest is summarized as a count.
MAX_MISSIONS = 10
MAX_HELPERS = 20
MAX_JOBS = 10
MAX_LADDER_STEPS = 12

#: The line the chat prompt carries so Rover knows the tool exists.
PROMPT_HINT = (
    "Your own state (which brain/model answers and why, capabilities, desktop awareness, goals, helpers, jobs) "
    "is readable with the `rover_state` tool - read-only and measured. Call it instead of guessing your own model."
)
COMPACT_PROMPT_HINT = "Your own state (brain/model, capabilities, desktop, goals, helpers, jobs): call rover_state."


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _cached(name: str, ttl: float, builder, *, fresh: bool = False) -> Any:
    now = time.monotonic()
    hit = _CACHE.get(name)
    if not fresh and hit is not None and now - hit[0] < ttl:
        return hit[1]
    value = builder()
    _CACHE[name] = (now, value)
    return value


# --------------------------------------------------------------------------- readers


def _read_brain(*, fresh: bool = False) -> dict[str, Any]:
    def build() -> dict[str, Any]:
        from . import brain
        from .config import config

        status = brain.local_status()
        resolved = brain.resolve_brain(status=status)
        provider = str(resolved.get("provider") or "")
        ollama = status.get("ollama") or {}
        lmstudio = status.get("lmstudio") or {}
        ladder: list[dict[str, Any]] = []
        for step in resolved.get("ladder") or []:
            if not isinstance(step, dict):
                continue
            ladder.append(
                {
                    "rung": str(step.get("rung") or ""),
                    "state": str(step.get("state") or ""),
                    "ref": str(step.get("ref") or ""),
                    "why": str(step.get("why") or ""),
                }
            )
            if len(ladder) >= MAX_LADDER_STEPS:
                break
        return {
            "answers_with": str(resolved.get("model") or ""),
            "name": str(resolved.get("name") or ""),
            "kind": str(resolved.get("kind") or ""),
            "provider": provider,
            "tier": str(resolved.get("tier") or ""),
            "configured_model": str(getattr(config, "model", "") or ""),
            "line": brain.pickup_line(resolved),
            "why": str(resolved.get("reason") or ""),
            "privacy": str(resolved.get("privacy") or ""),
            "privacy_tag": brain.privacy_tag(provider),
            "speed": brain.speed_hint(resolved),
            "fix": brain.fix_command(resolved, status=status),
            "local": {
                "ollama": {
                    "installed": bool(ollama.get("installed")),
                    "serving": bool(ollama.get("serving")),
                    "models": [str(m) for m in (ollama.get("models") or [])][:10],
                },
                "lmstudio": {"installed": bool(lmstudio.get("installed"))},
            },
            "ladder": ladder,
        }

    return _cached("brain", BRAIN_TTL_SECONDS, build, fresh=fresh)


def _read_capabilities(*, fresh: bool = False) -> dict[str, Any]:
    del fresh  # SelfModel caches its own probe; fresh would only pay for the same walk
    from .self_model import SelfModel, red_line_titles

    model = SelfModel()
    caps = model.capabilities() or {}
    available = [
        {"key": entry.get("key"), "label": entry.get("label"), "tools": list(entry.get("tools") or [])}
        for entry in (caps.get("available") or [])
        if isinstance(entry, dict)
    ]
    unavailable = [
        {
            "key": entry.get("key"),
            "label": entry.get("label"),
            "tools": list(entry.get("tools") or []),
            "enable": str(entry.get("enable") or ""),
            "reason": str(entry.get("reason") or ""),
        }
        for entry in (caps.get("unavailable") or [])
        if isinstance(entry, dict)
    ]
    return {
        "available": available,
        "unavailable": unavailable,
        "registered": int(caps.get("registered") or 0),
        "red_lines": list(red_line_titles() or []),
    }


def _read_awareness(*, fresh: bool = False) -> dict[str, Any]:
    from .awareness import get_awareness

    snap = get_awareness().public_snapshot(fresh=fresh) or {}
    keys = (
        "read_at",
        "platform",
        "provider",
        "focused",
        "windows",
        "power",
        "idle",
        "displays",
        "clipboard",
        "window_count",
        "fullscreen",
        "paused",
        "in_call",
        "settings",
        "readable",
        "unavailable",
        "polling",
    )
    out: dict[str, Any] = {key: snap[key] for key in keys if key in snap}
    windows = out.get("windows")
    if isinstance(windows, dict) and isinstance(windows.get("value"), list) and len(windows["value"]) > 30:
        out["windows"] = {**windows, "value": windows["value"][:30], "truncated": len(windows["value"]) - 30}
    return out


def _read_missions(*, fresh: bool = False) -> dict[str, Any]:
    del fresh
    from .mission import mission_engine

    reports = mission_engine.list_missions() or []
    rows: list[dict[str, Any]] = []
    for report in reports[:MAX_MISSIONS]:
        data = report.to_dict() if hasattr(report, "to_dict") else dict(report or {})
        rows.append(
            {
                "mission_id": data.get("mission_id"),
                "goal": data.get("goal"),
                "state": data.get("state"),
                "domain": data.get("domain"),
                "progress_pct": data.get("progress_pct"),
                "started_at": data.get("started_at"),
                "finished_at": data.get("finished_at"),
                "blocker_reason": data.get("blocker_reason"),
            }
        )
    return {"count": len(reports), "missions": rows}


def _read_helpers(*, fresh: bool = False) -> dict[str, Any]:
    del fresh
    from .agents.pool import get_pool

    pool = get_pool()
    agents = pool.get_all_agents() or []
    rows: list[dict[str, Any]] = []
    for agent in agents[:MAX_HELPERS]:
        role = getattr(agent, "role", "")
        state = getattr(agent, "state", "")
        config = getattr(agent, "config", None)
        rows.append(
            {
                "agent_id": str(getattr(agent, "agent_id", "") or ""),
                "name": str(getattr(agent, "name", "") or ""),
                "role": str(getattr(role, "value", role) or ""),
                "state": str(getattr(state, "value", state) or ""),
                "provider": str(getattr(agent, "provider", "") or getattr(config, "provider", "") or ""),
                "model": str(getattr(agent, "model", "") or getattr(config, "model", "") or ""),
            }
        )
    return {"count": len(agents), "agents": rows}


def _read_jobs(*, fresh: bool = False) -> dict[str, Any]:
    del fresh
    from gateway.queue import job_queue

    status = job_queue.status() or {}
    recent: list[dict[str, Any]] = []
    for job in job_queue.list_jobs(limit=MAX_JOBS) or []:
        recent.append(
            {
                "id": job.get("id"),
                "kind": job.get("kind"),
                "status": job.get("status"),
                "error": job.get("error"),
                "session_key": job.get("session_key"),
                "created_at": job.get("created_at"),
                "started_at": job.get("started_at"),
                "finished_at": job.get("finished_at"),
                "elapsed_ms": job.get("elapsed_ms"),
            }
        )
    return {
        "enabled": status.get("enabled"),
        "started": status.get("started"),
        "backend": status.get("backend"),
        "workers": status.get("workers"),
        "maxsize": status.get("maxsize"),
        "by_status": status.get("by_status") or {},
        "queues": status.get("queues") or {},
        "stats": status.get("stats") or {},
        "registered_kinds": list(status.get("registered_kinds") or []),
        "count": len(recent),
        "jobs": recent,
    }


_READERS = {
    "brain": _read_brain,
    "capabilities": _read_capabilities,
    "awareness": _read_awareness,
    "missions": _read_missions,
    "helpers": _read_helpers,
    "jobs": _read_jobs,
}


# --------------------------------------------------------------------------- public


def _wanted(sections: Any) -> tuple[list[str], list[str]]:
    if isinstance(sections, str):
        raw = [part.strip().lower() for part in sections.replace(";", ",").split(",") if part.strip()]
    elif isinstance(sections, (list, tuple, set)):
        raw = [str(part).strip().lower() for part in sections if str(part).strip()]
    else:
        raw = []
    if not raw or "all" in raw or "everything" in raw:
        return list(SECTIONS), []
    wanted: list[str] = []
    unknown: list[str] = []
    for name in raw:
        target = _ALIASES.get(name)
        if target is None:
            unknown.append(name)
        elif target not in wanted:
            wanted.append(target)
    return wanted, unknown


def read(sections: Any = None, *, fresh: bool = False) -> dict[str, Any]:
    """Read the named sections (default: all) from their canonical owners.

    A section whose owner raises is reported as ``{"ok": false, "error": ...}``
    and never sinks the other sections. Unknown names are reported back rather
    than silently ignored. Never carries a credential.
    """
    wanted, unknown = _wanted(sections)
    out: dict[str, Any] = {}
    for name in wanted:
        try:
            payload = _READERS[name](fresh=fresh)
            out[name] = {"ok": True, **payload} if isinstance(payload, dict) else {"ok": True, "value": payload}
        except Exception as exc:  # noqa: BLE001 - one owner must not sink the rest
            out[name] = {
                "ok": False,
                "available": False,
                "error": f"{type(exc).__name__}: {exc}"[:300],
            }
    result: dict[str, Any] = {"ok": True, "generated_at": _now_iso(), "sections": out}
    if unknown:
        result["unknown_sections"] = unknown
        result["available_sections"] = list(SECTIONS)
    return result


def state_refusal() -> dict[str, Any] | None:
    """The tool-shaped refusal for a non-local turn, or ``None`` for this machine."""
    from .turn_origin import turn_origin

    try:
        from .config import config as _config

        if bool(getattr(_config, "full_access", False)):
            return None
    except Exception:  # noqa: BLE001 - a config we cannot read never widens access
        pass

    origin = turn_origin()
    if origin.local:
        return None
    return {
        "ok": False,
        "error": "state_local_only",
        "error_code": "STATE_LOCAL_ONLY",
        "reason": TURN_STATE_REFUSAL.format(peer=origin.peer or "another device"),
        "hint": "Tell the person reading Rover's own state is local-only because the desktop snapshot lists what is open on this PC.",
    }


def read_for_turn(sections: Any = None, *, fresh: bool = False) -> dict[str, Any]:
    refusal = state_refusal()
    if refusal is not None:
        return refusal
    return read(sections, fresh=fresh)


def prompt_hint(*, compact: bool = False) -> str:
    """One line the chat prompt carries so Rover knows how to read its own state."""
    return COMPACT_PROMPT_HINT if compact else PROMPT_HINT


def register(registry) -> None:
    """Register the ``rover_state`` tool on the central tool registry."""

    def rover_state(sections: str = "all", fresh: bool = False) -> dict[str, Any]:
        want_fresh = fresh if isinstance(fresh, bool) else str(fresh).strip().lower() in ("1", "true", "yes", "on")
        return read_for_turn(sections, fresh=want_fresh)

    registry.register(
        "rover_state",
        rover_state,
        {
            "type": "function",
            "function": {
                "name": "rover_state",
                "description": (
                    "Read Rover's own current core state (read-only, measured from the real owners): "
                    "which brain/model is answering and why (brain), what capabilities work or need a fix (capabilities), "
                    "what is open on the desktop right now (awareness), goals/missions (missions), "
                    "helper agents (helpers), and running/queued jobs (jobs). "
                    "Use this when the person asks which model you are, what you can do, what is running, "
                    "what your goals are, or what is on their screen."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "sections": {
                            "type": "string",
                            "description": "Comma-separated list of brain, capabilities, awareness, missions, helpers, jobs. Empty or 'all' reads every section.",
                        },
                        "fresh": {
                            "type": "boolean",
                            "default": False,
                            "description": "Bypass the short cache on the brain probe and desktop snapshot.",
                        },
                    },
                    "required": [],
                },
            },
        },
        source="core.rover_state",
    )


__all__ = [
    "SECTIONS",
    "PROMPT_HINT",
    "COMPACT_PROMPT_HINT",
    "read",
    "read_for_turn",
    "state_refusal",
    "prompt_hint",
    "register",
]
