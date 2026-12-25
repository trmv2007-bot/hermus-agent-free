"""Phase 14 conversational control plane.

Conversation sessions sit above the canonical runtime. They provide bounded
follow-up context, active-run steering/cancellation, and durable notification
metadata without creating a second execution engine.

A turn's *thinking* — the plan it followed, the receipt that proves what it
changed, the tier it was routed to and why — rides along on the assistant turn
it belongs to. The replay path (``GET /conversation/{id}``) therefore returns
what the room showed live, so a reload redraws the plan and the receipt from the
server rather than from memory in the page.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .run_events import run_bus


@dataclass
class ConversationTurn:
    role: str
    text: str
    ts: float = field(default_factory=time.time)
    run_id: str | None = None
    #: the plan / receipt / routing record the turn carried, when it had one
    thinking: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        if out.get("thinking") is None:
            out.pop("thinking", None)
        return out


@dataclass
class ConversationSession:
    session_id: str
    user_id: str = "anonymous"
    platform: str = "api"
    turns: deque[ConversationTurn] = field(default_factory=lambda: deque(maxlen=200))
    active_run_id: str | None = None
    notifications: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=50))
    interrupted: bool = False
    updated_at: float = field(default_factory=time.time)

    def snapshot(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "user_id": self.user_id,
            "platform": self.platform,
            "turns": [t.to_dict() for t in self.turns],
            "active_run_id": self.active_run_id,
            "notifications": list(self.notifications),
            "interrupted": self.interrupted,
            "updated_at": self.updated_at,
        }


class ConversationManager:
    """Thread-safe conversational state and run-control facade.

    When ``storage_dir`` is given, every session's turns are written to one
    JSON file under it (``<session>.json``) and read back lazily the first
    time that session is asked for again, so a reload or a gateway restart does
    not wipe the conversation the room replays.
    """

    def __init__(
        self,
        *,
        max_sessions: int = 200,
        storage_dir: str | os.PathLike[str] | None = None,
        turns_per_session: int = 200,
        journal_path: str | os.PathLike[str] | None = None,
    ):
        self._sessions: dict[str, ConversationSession] = {}
        self._lock = threading.RLock()
        self._max_sessions = max(20, int(max_sessions))
        self._storage_dir = Path(storage_dir) if storage_dir else None
        self._turns_maxlen = max(2, int(turns_per_session))
        self._journal_path = Path(journal_path) if journal_path else None
        self._journal_cache: tuple[tuple[str, int, int], dict[str, list[dict[str, Any]]]] | None = None
        #: per-run scratch for the turn's thinking, dropped when the run ends
        self._live: dict[str, dict[str, Any]] = {}
        self._sink_remove = run_bus.add_sink(self._on_run_event)

    def get_or_create(
        self, session_id: str | None = None, *, user_id: str = "anonymous", platform: str = "api"
    ) -> ConversationSession:
        sid = str(session_id or "").strip() or f"conv_{uuid.uuid4().hex[:10]}"
        with self._lock:
            session = self._sessions.get(sid)
            if session is None:
                if len(self._sessions) >= self._max_sessions:
                    oldest = min(self._sessions.values(), key=lambda s: s.updated_at)
                    self._sessions.pop(oldest.session_id, None)
                session = self._load_session(sid)
                if session is None:
                    # First sight after an upgrade (or a wiped file): the job
                    # journal still remembers what was asked and answered.
                    session = self._backfill_session(sid)
                if session is not None:
                    if user_id and session.user_id == "anonymous":
                        session.user_id = str(user_id)
                    if platform and session.platform in ("", "api"):
                        session.platform = str(platform)
                else:
                    session = ConversationSession(
                        session_id=sid,
                        user_id=str(user_id),
                        platform=str(platform),
                        turns=deque(maxlen=self._turns_maxlen),
                    )
                self._sessions[sid] = session
            else:
                if user_id and session.user_id == "anonymous":
                    session.user_id = str(user_id)
                if platform:
                    session.platform = str(platform)
            session.updated_at = time.time()
            return session

    # ---------------------------------------------------------- on-disk record

    def _session_file(self, session_id: str) -> Path:
        raw = str(session_id)
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", raw)[:80] or "session"
        if safe != raw:
            safe = f"{safe}-{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:10]}"
        return self._storage_dir / f"{safe}.json"

    def _load_session(self, session_id: str) -> ConversationSession | None:
        """A session written by an earlier process, or None when absent/unreadable."""
        if self._storage_dir is None:
            return None
        try:
            path = self._session_file(session_id)
            if not path.is_file():
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("session_id") != session_id:
            return None
        session = ConversationSession(
            session_id=session_id,
            user_id=str(data.get("user_id") or "anonymous"),
            platform=str(data.get("platform") or "api"),
            turns=deque(maxlen=self._turns_maxlen),
        )
        raw_turns = data.get("turns")
        if isinstance(raw_turns, list):
            for item in raw_turns[-self._turns_maxlen :]:
                if not isinstance(item, dict):
                    continue
                role = _text(item.get("role"), 24).strip()
                text = _text(item.get("text"), 4000).strip()
                if not role or not text:
                    continue
                thinking = item.get("thinking") if isinstance(item.get("thinking"), dict) else None
                try:
                    ts = float(item.get("ts") or time.time())
                except (TypeError, ValueError):
                    ts = time.time()
                run_id = _text(item.get("run_id"), 80).strip() or None
                session.turns.append(
                    ConversationTurn(role, text, ts=ts, run_id=run_id, thinking=thinking or None)
                )
        try:
            session.updated_at = float(data.get("updated_at") or time.time())
        except (TypeError, ValueError):
            session.updated_at = time.time()
        return session

    def _persist(self, session: ConversationSession) -> None:
        """Write the session's turns beside the other data, lossily never fatally."""
        directory = self._storage_dir
        if directory is None:
            return
        try:
            directory.mkdir(parents=True, exist_ok=True)
            path = self._session_file(session.session_id)
            payload = {
                "session_id": session.session_id,
                "user_id": session.user_id,
                "platform": session.platform,
                "updated_at": session.updated_at,
                "turns": [turn.to_dict() for turn in session.turns],
            }
            tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        except (OSError, TypeError, ValueError):
            pass

    def _journal_file(self) -> Path | None:
        if self._journal_path is not None:
            return self._journal_path
        return _default_journal_path()

    def _journal_index(self) -> dict[str, list[dict[str, Any]]]:
        """Every session the job journal can rebuild, cached until the file changes."""
        path = self._journal_file()
        if path is None:
            return {}
        try:
            info = path.stat()
        except OSError:
            return {}
        stamp = (str(path), info.st_mtime_ns, info.st_size)
        with self._lock:
            cached = self._journal_cache
            if cached is not None and cached[0] == stamp:
                return cached[1]
        index = _read_journal(path)
        with self._lock:
            self._journal_cache = (stamp, index)
        return index

    def _backfill_session(self, session_id: str) -> ConversationSession | None:
        """Rebuild a session the job journal still remembers when no file exists yet."""
        if self._storage_dir is None:
            return None
        turns = self._journal_index().get(session_id)
        if not turns:
            return None
        session = ConversationSession(
            session_id=session_id,
            turns=deque(maxlen=self._turns_maxlen),
        )
        for turn in turns[-self._turns_maxlen :]:
            session.turns.append(
                ConversationTurn(
                    str(turn["role"]),
                    str(turn["text"])[:4000],
                    ts=float(turn.get("ts") or 0.0),
                    run_id=turn.get("run_id") or None,
                )
            )
        session.updated_at = float(turns[-1].get("ts") or time.time())
        self._persist(session)
        return session

    def add_turn(self, session_id: str, role: str, text: str, *, run_id: str | None = None) -> dict[str, Any]:
        session = self.get_or_create(session_id)
        value = str(text or "").strip()
        if not value:
            return session.snapshot()
        with self._lock:
            session.turns.append(ConversationTurn(str(role), value[:4000], run_id=run_id))
            session.updated_at = time.time()
            self._persist(session)
        return session.snapshot()

    def context(self, session_id: str, *, limit: int = 12) -> list[dict[str, Any]]:
        session = self.get_or_create(session_id)
        with self._lock:
            return [t.to_dict() for t in list(session.turns)[-max(1, min(30, int(limit))) :]]

    def attach_run(self, session_id: str, run_id: str) -> dict[str, Any]:
        session = self.get_or_create(session_id)
        with self._lock:
            session.active_run_id = str(run_id)
            session.interrupted = False
            session.updated_at = time.time()
            self._listen(run_id)
        run_bus.publish(run_id, "conversation_attached", {"session_id": session_id})
        return session.snapshot()

    def steer(self, session_id: str, instruction: str) -> dict[str, Any]:
        session = self.get_or_create(session_id)
        run_id = session.active_run_id
        if not run_id:
            return {"ok": False, "error": "no_active_run", "session_id": session_id}
        ok = run_bus.steer(run_id, instruction)
        if ok:
            self.add_turn(session_id, "steering", instruction, run_id=run_id)
            return {"ok": True, "session_id": session_id, "run_id": run_id, "action": "steer"}
        return {"ok": False, "error": "run_not_active", "session_id": session_id, "run_id": run_id}

    def interrupt(self, session_id: str, *, reason: str = "user_interrupt") -> dict[str, Any]:
        session = self.get_or_create(session_id)
        run_id = session.active_run_id
        if not run_id:
            session.interrupted = True
            return {"ok": True, "session_id": session_id, "action": "interrupt", "run_id": None}
        cancelled = run_bus.cancel(run_id)
        with self._lock:
            session.interrupted = True
            session.updated_at = time.time()
        return {
            "ok": bool(cancelled),
            "session_id": session_id,
            "run_id": run_id,
            "action": "interrupt",
            "reason": str(reason)[:200],
        }

    def notifications(self, session_id: str, *, consume: bool = False) -> list[dict[str, Any]]:
        session = self.get_or_create(session_id)
        with self._lock:
            items = list(session.notifications)
            if consume:
                session.notifications.clear()
            return items

    def snapshot(self, session_id: str) -> dict[str, Any]:
        return self.get_or_create(session_id).snapshot()

    # ------------------------------------------------------------ the record

    def _listen(self, run_id: str) -> None:
        """Start collecting this run's thinking; bounded so a dead run cannot leak."""
        while len(self._live) >= self._max_sessions * 2:
            self._live.pop(next(iter(self._live)), None)
        self._live[str(run_id)] = {"answer": "", "thinking": {}}
        # The job is submitted before the session claims it, so the first events
        # can already be on the bus: replay them rather than lose the plan.
        for event in run_bus.history(run_id, limit=400):
            event_type = event.get("type")
            if event_type in _THINKING_EVENTS or event_type == "agent_response":
                self._absorb(run_id, event_type, event.get("data") or {})

    def _absorb(self, run_id: str, event_type: str, data: dict[str, Any]) -> None:
        """Fold one run event into the turn's thinking record, ignoring the rest.

        Every value is coerced rather than trusted: the record is a convenience,
        and a producer that emits a malformed step or receipt must cost that one
        field rather than the whole turn's thinking.
        """
        if not isinstance(data, dict):
            return
        with self._lock:
            live = self._live.get(run_id)
            if live is None:
                return
            thinking: dict[str, Any] = live["thinking"]
            if event_type == "agent_response":
                text = _text(data.get("text"), 4000).strip()
                if text:
                    live["answer"] = text
            elif event_type == "plan_ready":
                thinking["plan"] = {"goal": _text(data.get("goal"), 300).strip(), "steps": self._steps(data.get("steps"))}
            elif event_type == "plan_finished":
                plan = thinking.setdefault("plan", {"goal": "", "steps": []})
                plan["steps"] = self._steps(data.get("steps"))
            elif event_type == "plan_step":
                plan = thinking.get("plan")
                steps = plan.get("steps") if isinstance(plan, dict) else None
                number = _number(data.get("step"))
                if steps and 0 < number <= len(steps):
                    step = steps[number - 1]
                    step["status"] = _text(data.get("status") or step.get("status") or "planned", 12)
                    note = data.get("evidence")
                    if isinstance(note, str) and note:
                        step["evidence"] = [*step.get("evidence", []), _text(note, 120)][-3:]
            elif event_type == "receipt":
                thinking["receipt"] = self._receipt(data)
            elif event_type == "routing_decision":
                thinking["routing"] = {
                    "tier": _text(data.get("tier"), 24),
                    "model": _text(data.get("model"), 120),
                    "reason": _text(data.get("reason"), 300),
                }

    @classmethod
    def _steps(cls, value: Any) -> list[dict[str, Any]]:
        if not isinstance(value, (list, tuple)):
            return []
        return [cls._step(step) for step in value if isinstance(step, dict)][:8]

    @staticmethod
    def _step(step: dict[str, Any]) -> dict[str, Any]:
        """The four fields a rail needs, and nothing that reads like a log."""
        return {
            "n": _number(step.get("n")),
            "goal": _text(step.get("goal"), 200),
            "action": _text(step.get("action"), 24),
            "label": _text(step.get("label") or step.get("action"), 24),
            "status": _text(step.get("status") or "pending", 12),
        }

    @staticmethod
    def _receipt(data: dict[str, Any]) -> dict[str, Any]:
        """Keep what a person is shown: the verdict and the citable evidence."""
        evidence = []
        items = data.get("evidence") if isinstance(data.get("evidence"), (list, tuple)) else []
        for item in items[:4]:
            if not isinstance(item, dict):
                continue
            info = item.get("data") if isinstance(item.get("data"), dict) else {}
            evidence.append(
                {
                    "kind": _text(item.get("kind"), 12),
                    "ok": bool(item.get("ok")),
                    "detail": _text(item.get("detail"), 300),
                    "data": {
                        key: (value if isinstance(value, (int, float, bool)) else _text(value, 300))
                        for key, value in info.items()
                        if key in ("path", "sha256", "size", "command", "returncode", "url", "tool")
                    },
                }
            )
        problems = data.get("problems")
        if not isinstance(problems, (list, tuple)):
            problems = [problems] if problems else []
        return {
            "verified": bool(data.get("verified")),
            "verdict": _text(data.get("verdict"), 32),
            "changed": bool(data.get("changed")),
            "claim": _text(data.get("claim"), 300),
            "problems": [_text(problem, 240) for problem in list(problems)[:3]],
            "evidence": evidence,
        }

    def _on_run_event(self, run_id: str, event: dict[str, Any]) -> None:
        event_type = event.get("type")
        data = event.get("data")
        if not isinstance(data, dict):
            data = {}
        if event_type in _THINKING_EVENTS or event_type == "agent_response":
            self._absorb(run_id, event_type, data)
        if event_type not in {"run_finished", "run_error", "cancel_requested", "steer_applied"}:
            return
        with self._lock:
            # A stop request is not the end of the run: the answer is still
            # produced afterwards, so the scratch entry has to survive it.
            live = self._live.get(run_id)
            sessions = [s for s in self._sessions.values() if s.active_run_id == run_id]
            for session in sessions:
                if event_type == "run_finished":
                    session.active_run_id = None
                if event_type in {"run_finished", "run_error"}:
                    self._record_answer(session, run_id, live or {})
                if event_type in {"run_finished", "run_error", "cancel_requested"}:
                    session.notifications.append(
                        {
                            "run_id": run_id,
                            "type": event_type,
                            "data": dict(data),
                            "ts": event.get("ts"),
                        }
                    )
                session.updated_at = time.time()
            if event_type in {"run_finished", "run_error"}:
                self._live.pop(run_id, None)

    def _record_answer(self, session: ConversationSession, run_id: str, live: dict[str, Any]) -> None:
        """The answer the person heard, with the plan and receipt it carried."""
        if not isinstance(live, dict):
            return
        recorded = live.get("recorded_sessions")
        if not isinstance(recorded, set):
            recorded = set()
            live["recorded_sessions"] = recorded
        if session.session_id in recorded:
            return
        answer = _text(live.get("answer"), 4000).strip()
        if not answer:
            return
        recorded.add(session.session_id)
        recorded = live.get("thinking") if isinstance(live.get("thinking"), dict) else {}
        thinking = {key: value for key, value in recorded.items() if value}
        session.turns.append(
            ConversationTurn(
                "assistant",
                answer[:4000],
                run_id=run_id,
                thinking=thinking or None,
            )
        )
        self._persist(session)


#: the run events that carry a turn's thinking
_THINKING_EVENTS = frozenset({"plan_ready", "plan_step", "plan_finished", "receipt", "routing_decision"})


def _text(value: Any, limit: int) -> str:
    """A bounded string from anything a producer sent, never a raise."""
    try:
        return str(value or "")[:limit]
    except Exception:
        return ""


def _number(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _read_journal(path: Path) -> dict[str, list[dict[str, Any]]]:
    """Rebuild each session's turns from the gateway's job journal.

    A ``runtime.turn`` job's ``queued`` line carries the person's line and its
    session id; its ``agent_response`` line carries what was answered, joined on
    ``job_id``. Turns come back in time order, and a question with no answer yet
    is kept so a stopped turn still shows what was asked.
    """
    queued: dict[str, dict[str, Any]] = {}
    answers: dict[str, tuple[float, str]] = {}
    order: list[str] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(item, dict):
                    continue
                job_id = _text(item.get("job_id"), 80).strip()
                if not job_id:
                    continue
                event = item.get("event")
                data = item.get("data") if isinstance(item.get("data"), dict) else {}
                if event == "queued":
                    if str(item.get("kind") or "") != "runtime.turn" or job_id in queued:
                        continue
                    sid = _text(data.get("session_id"), 160).strip()
                    text = _text(data.get("text"), 4000).strip()
                    if not sid or not text:
                        continue
                    queued[job_id] = {
                        "session_id": sid,
                        "text": text,
                        "ts": _parse_ts(item.get("ts")),
                        "run_id": _text(item.get("run_id"), 80).strip() or None,
                        "seq": len(order),
                    }
                    order.append(job_id)
                elif event == "agent_response":
                    text = _text(data.get("text"), 4000).strip()
                    if text and job_id not in answers:
                        answers[job_id] = (_parse_ts(item.get("ts")), text)
    except OSError:
        return {}
    index: dict[str, list[dict[str, Any]]] = {}
    for job_id in order:
        entry = queued[job_id]
        asked = float(entry["ts"])
        seq = int(entry["seq"])
        turns = index.setdefault(entry["session_id"], [])
        turns.append(
            {
                "role": "user",
                "text": entry["text"],
                "ts": asked,
                "run_id": entry["run_id"],
                "_key": (asked, seq * 2),
            }
        )
        answered = answers.get(job_id)
        if answered is not None:
            at, text = answered
            # The journal stamps whole seconds, so an answer and the next
            # question can share a second. Keep equal seconds and let the
            # per-question sequence below put the answer before the next ask.
            at = max(at, asked)
            turns.append(
                {
                    "role": "assistant",
                    "text": text,
                    "ts": at,
                    "run_id": entry["run_id"],
                    "_key": (at, seq * 2 + 1),
                }
            )
    for turns in index.values():
        turns.sort(key=lambda turn: turn["_key"])
        for turn in turns:
            turn.pop("_key", None)
    return index


def _parse_ts(value: Any) -> float:
    """An ISO stamp or epoch number as seconds; an unreadable one sorts first."""
    if isinstance(value, (int, float)):
        return float(value)
    text = _text(value, 64).strip()
    if not text:
        return 0.0
    try:
        return float(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0.0


def _default_journal_path() -> Path | None:
    """The gateway's durable job journal (``data/jobs/jobs.jsonl``)."""
    try:
        from .config import config as _config

        return Path(_config.data_dir) / "jobs" / "jobs.jsonl"
    except Exception:
        return None


def _default_storage_dir() -> Path | None:
    """Where the room's conversations live between restarts (``data/conversations``)."""
    try:
        from .config import config as _config

        return Path(_config.data_dir) / "conversations"
    except Exception:
        return None


conversation_manager = ConversationManager(storage_dir=_default_storage_dir())

__all__ = ["ConversationTurn", "ConversationSession", "ConversationManager", "conversation_manager"]
