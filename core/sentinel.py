"""Sentinel — the always-alert core (the FAIRY half of JARVIS × FAIRY).

The ambient loop polls every 15-30s and only observes. The sentinel is the
*instant* layer: it subscribes to the canonical EventBus and reacts **inline**
in the publisher's thread (``EventBus.publish`` fans out synchronously), so a
critical event is acted on in milliseconds — not at the next tick.

Safety contract (same invariants as the roadmap): the sentinel NEVER executes
tools itself. It can only:

* publish its own ``sentinel.decision`` events on the bus,
* enqueue jobs through the canonical JobQueue (the same path proactive rules
  use — approval / red-line / emergency-stop stay authoritative upstream),
* send notifications through configured channels (Telegram, desktop
  ``notify-send``, and always the local ``alerts.jsonl`` file),
* write attention digests / learned-rule proposals into memory + files
  (the "learning about my things" loop).

Decision per event — ``ignore`` / ``note`` / ``enqueue`` / ``alert`` — from a
salience score in [0, 1]: base weight by event type, +severity, +failure
status, +novelty (fingerprint dedupe so repeats don't re-alert), and a boost
when the event overlaps the user's current focus/goals (personal context).
Optionally, events above the triage threshold get a one-shot LLM triage
("should FAIRY act on this right now?") using any configured model
(``--model auto`` / role / provider/model / mock/mock — same resolution as the
harness). Unparseable or offline LLM replies fall back to ``note`` — never to
an automatic action.

Rule learning: when the sentinel acts (alert/enqueue) on the same event pattern
``rule_propose_after`` times, it writes a *proposal* to
``data/sentinel/proposed_rules.json`` and emits ``sentinel.rule_proposed``.
Proposals are never enabled by themselves — a human approves them with
``rover sentinel approve <id>``, which adds a durable, opt-in
``ProactiveAutomation`` rule.

The same class drives the harness: ``run_sentinel_task`` feeds a task's events
through an isolated sentinel and writes ``sentinel_decisions.jsonl`` /
``enqueued.jsonl`` / ``alerts.jsonl`` into the task workspace, so suite checks
can verify the always-on behavior itself (see ``harness/suites/sentinel.json``
and ``rover harness run sentinel``).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import config
from .log import get_logger

logger = get_logger(__name__)

# Base salience weights, matched by event-type prefix (most specific first).
BASE_WEIGHTS: list[tuple[str, float]] = [
    ("incident", 0.95),
    ("command.failed", 0.8),
    ("job.failed", 0.8),
    ("mission.failed", 0.85),
    ("error", 0.75),
    ("approval.required", 0.65),
    ("attention.raised", 0.7),
    ("watchdog", 0.6),
    ("harness.regression", 0.85),
    ("harness.run.failed", 0.55),
    ("harness.run.completed", 0.2),
    ("circuit", 0.55),
    ("signal", 0.45),
    ("attention.cleared", 0.15),
    ("state.changed", 0.08),
    ("presence", 0.05),
    ("heartbeat", 0.02),
]
DEFAULT_WEIGHT = 0.2

SEVERITY_BONUS = {"critical": 0.3, "high": 0.2, "warn": 0.1, "warning": 0.1, "info": 0.0, "low": 0.0}
FAILED_STATUS_BONUS = 0.15
FOCUS_BOOST = 0.2

#: The type the sentinel publishes for each decision it makes.
DECISION_EVENT_TYPE = "sentinel.decision"

#: Decisions log rotation: a size cap and the generations kept behind it. The log
#: is the person's audit trail and nothing else reads it for volume, so the cap is
#: generous - one machine produced ~0.35 MB a day of real decisions, and a
#: duplicate row per decision doubled that: 8 MiB is about a month per file and
#: 8 kept files are most of a year, for a capped ~72 MB.
DECISIONS_MAX_BYTES = 8 * 1024 * 1024
DECISIONS_KEEP = 8

#: Episodic memory rows written by :meth:`Sentinel.consolidate` all start with
#: this prefix; retention keeps only the newest ``digest_keep`` of them.
DIGEST_PREFIX = "[sentinel] digest "
DIGEST_KEEP_DEFAULT = 25


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _cfg(name: str, default: Any) -> Any:
    """Config value with env override (ROVER_SENTINEL_*)."""
    env = os.environ.get(f"ROVER_SENTINEL_{name.upper()}")
    if env is not None:
        try:
            return type(default)(env)
        except Exception:
            return default
    return getattr(config, f"sentinel_{name}", default)


def thresholds() -> dict[str, float]:
    return {
        "alert": float(_cfg("alert_threshold", 0.75)),
        "enqueue": float(_cfg("enqueue_threshold", 0.5)),
        "note": float(_cfg("note_threshold", 0.25)),
        "triage": float(_cfg("llm_triage_threshold", 0.45)),
    }


def envelope_from_dict(d: dict[str, Any]):
    """Build a canonical EventEnvelope from a plain dict (suite/CLI friendly)."""
    from .contracts.events import EventEnvelope

    d = dict(d or {})
    args = d.pop("args", None)
    if args is not None and "args_redacted" not in d:
        d["args_redacted"] = args if isinstance(args, dict) else {"value": args}
    allowed = {f for f in EventEnvelope.__dataclass_fields__}  # type: ignore[attr-defined]
    return EventEnvelope(**{k: v for k, v in d.items() if k in allowed})


def _base_weight(event_type: str) -> float:
    t = str(event_type or "")
    for prefix, w in BASE_WEIGHTS:
        if t == prefix or t.startswith(prefix + ".") or t.startswith(prefix):
            return w
    return DEFAULT_WEIGHT


def focus_keywords() -> list[str]:
    """Keywords from the user's current focus/goals (personal context)."""
    try:
        from .personal_context import PersonalContext

        snap = PersonalContext().snapshot()
        words: list[str] = []
        if snap.current_focus:
            words.append(str(snap.current_focus))
        for g in snap.goals or []:
            words.append(str(g.get("title") if isinstance(g, dict) else g))
        kw = []
        for w in words:
            kw.extend(t.strip().lower() for t in w.split() if len(t.strip()) >= 4)
        return kw
    except Exception:
        return []


def _decisions_rotation() -> tuple[int, int]:
    """(max bytes before rotation, generations kept), overridable from the env."""

    def _positive(name: str, default: int) -> int:
        raw = (os.environ.get(name) or "").strip()
        try:
            value = int(raw)
        except ValueError:
            return default
        return value if value > 0 else default

    return (
        _positive("ROVER_SENTINEL_DECISIONS_MAX_BYTES", DECISIONS_MAX_BYTES),
        _positive("ROVER_SENTINEL_DECISIONS_KEEP", DECISIONS_KEEP),
    )


def rotate_decisions_log(path: str | Path, keep: int) -> Path | None:
    """Rename a full decisions log aside, keeping ``keep`` generations.

    The live file is renamed whole, never truncated, so a reader tailing it and a
    writer mid-append both keep an intact file. Numbered names make "the newest
    rotation" and "the oldest one still kept" unambiguous: ``.1`` is the newest.
    Returns where the rows went, or ``None`` when the rename cannot happen right
    now (Windows refuses to rename a file another process holds open) - the rows
    stay in the live file and the next write tries again.
    """
    p = Path(path)
    if keep < 1 or not p.is_file():
        return None
    try:
        p.with_name(f"{p.name}.{keep}").unlink(missing_ok=True)
        for i in range(keep - 1, 0, -1):
            older = p.with_name(f"{p.name}.{i}")
            if older.is_file():
                os.replace(older, p.with_name(f"{p.name}.{i + 1}"))
        os.replace(p, p.with_name(f"{p.name}.1"))
    except OSError:
        return None
    return p.with_name(f"{p.name}.1")


def rotated_decisions_paths(path: str | Path, keep: int) -> list[Path]:
    """The kept rotations, newest first (``.1`` holds the most recent rows)."""
    p = Path(path)
    return [p.with_name(f"{p.name}.{i}") for i in range(1, keep + 1)]


def read_decisions_tail(limit: int, path: str | Path | None = None) -> list[dict[str, Any]]:
    """The newest decision rows, oldest first, carried across rotated files.

    Rotation must not blank the Control Room's "last decisions" view the moment a
    file fills, so a tail that runs out of the live file continues into the
    rotations, newest first, until the caller has what it asked for.
    """
    p = Path(path) if path is not None else config.resolve_path("data/sentinel/decisions.jsonl")
    rows: list[dict[str, Any]] = []
    for candidate in [p, *rotated_decisions_paths(p, _decisions_rotation()[1])]:
        if len(rows) >= limit:
            break
        try:
            lines = [ln for ln in candidate.read_text(encoding="utf-8").splitlines() if ln.strip()]
        except (OSError, UnicodeDecodeError):
            continue
        for line in reversed(lines):
            try:
                rows.append(json.loads(line))
            except ValueError:
                rows.append({"raw": line[:200]})
            if len(rows) >= limit:
                break
    rows.reverse()
    return rows


class _OpenRecorder:
    """A decisions recorder that keeps its log open and rotates it by size.

    Two things a long-lived handle has to survive: this log being rotated by
    another process (a CLI `sentinel run` beside the daemon), and this process
    filling it. The first is detected by file identity - our handle to an
    archived file is re-opened on the live path - and the second closes the
    handle, renames the file whole and re-opens, because Windows will not let us
    rename a file we are holding open.
    """

    def __init__(self, path: Path, *, max_bytes: int, keep: int):
        self.path = path
        self.max_bytes = max_bytes
        self.keep = keep
        self._lock = threading.Lock()
        self._handle = path.open("a", encoding="utf-8")
        self._identity = self._stat_identity()

    def _stat_identity(self) -> tuple[int, int] | None:
        try:
            st = self.path.stat()
        except OSError:
            return None
        return (st.st_dev, st.st_ino)

    def _close_handle(self) -> None:
        try:
            self._handle.close()
        except (OSError, ValueError):
            pass

    def _reopen(self) -> None:
        self._close_handle()
        self._handle = self.path.open("a", encoding="utf-8")
        self._identity = self._stat_identity()

    def _maintain(self) -> None:
        try:
            st = self.path.stat()
        except OSError:
            self._reopen()
            return
        if (st.st_dev, st.st_ino) != self._identity:
            self._reopen()
            return
        if st.st_size >= self.max_bytes:
            self._close_handle()
            rotate_decisions_log(self.path, self.keep)
            self._reopen()

    def __call__(self, decision: dict) -> None:
        line = json.dumps(decision, default=str) + "\n"
        with self._lock:
            try:
                self._maintain()
                self._handle.write(line)
                self._handle.flush()
            except (OSError, ValueError):
                # A recorder is observability; it never breaks the event path.
                pass

    def close(self) -> None:
        with self._lock:
            self._close_handle()


def default_recorder(
    path: str | Path,
    *,
    keep_open: bool = False,
    max_bytes: int | None = None,
    keep: int | None = None,
) -> Callable[[dict], None]:
    """Append JSON lines to a file (daemon default: data/sentinel/decisions.jsonl).

    ``keep_open`` holds one handle instead of opening and closing the file per
    decision. The sentinel decides on every bus event, and the open/close pair
    landed on the thread that published the event. Each row is still written and
    flushed before the call returns, so an abrupt kill loses exactly what the
    per-decision open lost: nothing that was already recorded.

    Past ``max_bytes`` the file is rotated: renamed whole to ``.1``, each older
    generation shifted one place, only the generation past ``keep`` dropped. A
    decision log that grows without bound stops being readable by the person it
    is kept for, and it was 3.6 MB in eleven days of one machine's use.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    default_max, default_keep = _decisions_rotation()
    limit = max_bytes if max_bytes is not None else default_max
    retain = keep if keep is not None else default_keep

    if not keep_open:

        def _rec(decision: dict) -> None:
            try:
                if p.is_file() and p.stat().st_size >= limit:
                    rotate_decisions_log(p, retain)
            except OSError:
                pass
            with p.open("a", encoding="utf-8") as f:
                f.write(json.dumps(decision, default=str) + "\n")

        return _rec

    return _OpenRecorder(p, max_bytes=limit, keep=retain)


def proposals_path() -> Path:
    return config.resolve_path("data/sentinel/proposed_rules.json")


def list_proposals() -> list[dict[str, Any]]:
    p = proposals_path()
    try:
        rows = json.loads(p.read_text(encoding="utf-8"))
        return rows if isinstance(rows, list) else []
    except Exception:
        return []


def approve_proposal(proposal_id: str) -> dict[str, Any]:
    """Human-approved: turn a sentinel proposal into a durable proactive rule."""
    from .proactive import ProactiveAutomation

    proposals = list_proposals()
    prop = next((p for p in proposals if p.get("id") == proposal_id), None)
    if prop is None:
        return {"ok": False, "error": f"proposal '{proposal_id}' not found"}
    if prop.get("approved"):
        return {"ok": False, "error": "already approved", "rule_id": prop.get("rule_id")}
    automation = ProactiveAutomation()
    rule = automation.add_rule(
        name=prop["name"],
        event_type=prop["event_type"],
        action_type="runtime.turn",
        task=prop["task"],
        enabled=True,
        cooldown_seconds=float(prop.get("cooldown_seconds", 60)),
        filters=prop.get("filters") or None,
    )
    prop["approved"] = True
    prop["rule_id"] = rule.id
    proposals_path().write_text(json.dumps(proposals, indent=2, default=str), encoding="utf-8")
    return {"ok": True, "rule_id": rule.id, "proposal": prop}


class Sentinel:
    """Event-driven alert/act core. Injectable deps make it testable + harnessable."""

    #: How long a focus-keyword read may be reused (see :meth:`_focus_words`).
    FOCUS_CACHE_SECONDS = 5.0

    def __init__(
        self,
        *,
        bus=None,
        enqueue: Callable[[str, dict], Any] | None = None,
        notify: Callable[[str, str], Any] | None = None,
        llm: Any = None,
        model: str | None = None,
        use_llm_triage: bool = True,
        recorder: Callable[[dict], None] | None = None,
        focus_provider: Callable[[], list[str]] | None = None,
        alert_threshold: float | None = None,
        enqueue_threshold: float | None = None,
        note_threshold: float | None = None,
        triage_threshold: float | None = None,
        proposals: str | Path | None = None,
        rule_propose_after: int | None = None,
        digest_keep: int | None = None,
    ) -> None:
        self.bus = bus
        self._enqueue = enqueue
        self._notify = notify
        self.llm = llm
        self.model = model
        self.use_llm_triage = use_llm_triage and llm is not None
        self._recorder = recorder
        self._focus_provider = focus_provider or focus_keywords
        self._focus_cache: tuple[float, list[str]] | None = None
        th = thresholds()
        self.alert_threshold = alert_threshold if alert_threshold is not None else th["alert"]
        self.enqueue_threshold = enqueue_threshold if enqueue_threshold is not None else th["enqueue"]
        self.note_threshold = note_threshold if note_threshold is not None else th["note"]
        self.triage_threshold = triage_threshold if triage_threshold is not None else th["triage"]
        self._proposals_path = Path(proposals) if proposals else proposals_path()
        self.rule_propose_after = int(rule_propose_after if rule_propose_after is not None else _cfg("rule_propose_after", 3))
        self.digest_keep = max(
            1,
            int(digest_keep if digest_keep is not None else _cfg("digest_keep", DIGEST_KEEP_DEFAULT)),
        )
        #: signature of the last digest memory this instance saved (dedupe)
        self._last_digest_sig: tuple[Any, ...] | None = None
        self._pattern_counts: dict[str, int] = {}
        self._lock = threading.RLock()
        self._seen: set[str] = set()
        self.decisions: list[dict[str, Any]] = []

    # ------------------------------------------------------------ salience

    def _fingerprint(self, env) -> str:
        payload = json.dumps(env.args_redacted or {}, sort_keys=True, default=str)[:300]
        raw = f"{env.type}|{env.command}|{env.status}|{payload}"
        return hashlib.sha1(raw.encode()).hexdigest()[:16]

    def _pattern(self, env) -> str:
        return f"{env.type}|{env.command}"

    def _focus_words(self) -> list[str]:
        """The user's focus keywords, refreshed at most every FOCUS_CACHE_SECONDS.

        Salience runs once per bus event and reading a person's focus goes to the
        memory store; the words change on a human timescale, so the read is
        cached rather than repeated on the publisher's thread per event.
        """
        now = time.monotonic()
        cached = self._focus_cache
        if cached is not None and now - cached[0] < self.FOCUS_CACHE_SECONDS:
            return cached[1]
        try:
            words = list(self._focus_provider())
        except Exception:
            words = []
        self._focus_cache = (now, words)
        return words

    def salience(self, env) -> dict[str, Any]:
        reasons: list[str] = []
        score = _base_weight(env.type)
        reasons.append(f"base[{env.type}]={score:.2f}")
        args = env.args_redacted or {}
        sev = str(args.get("severity") or env.error_code or "").lower()
        if sev in SEVERITY_BONUS and SEVERITY_BONUS[sev]:
            score += SEVERITY_BONUS[sev]
            reasons.append(f"severity[{sev}]=+{SEVERITY_BONUS[sev]:.2f}")
        if str(env.status or "").lower() in ("failed", "error"):
            score += FAILED_STATUS_BONUS
            reasons.append(f"status[failed]=+{FAILED_STATUS_BONUS:.2f}")
        blob = json.dumps(args, default=str).lower()
        hits = [k for k in self._focus_words() if k and k in blob]
        if hits:
            score += FOCUS_BOOST
            reasons.append(f"focus_match={hits[:3]} +{FOCUS_BOOST:.2f}")
        return {"score": round(min(1.0, score), 3), "reasons": reasons}

    # ------------------------------------------------------------ decisions

    def _default_enqueue(self, kind: str, payload: dict) -> Any:
        from gateway.queue import job_queue

        return job_queue.submit(kind, payload, session_key="sentinel").brief()

    def _default_notify(self, text: str, severity: str) -> Any:
        """Notify chain: always log locally -> Telegram if configured -> desktop notify-send."""
        result: dict[str, Any] = {"ok": False, "channel": "none"}
        try:
            default_recorder(config.resolve_path("data/sentinel/alerts.jsonl"))(
                {"text": text, "severity": severity, "ts": _now_iso()}
            )
            result["logged"] = True
        except Exception:
            pass
        try:
            from gateway.channels import get_telegram_chat_id, get_telegram_token, telegram_send_message

            token = get_telegram_token()
            chat_id = get_telegram_chat_id()
            if token and chat_id:
                r = telegram_send_message(chat_id, f"⚡ ROVER sentinel [{severity}]: {text}", token=token)
                result.update(ok=True, channel="telegram", telegram=r)
                return result
        except Exception as e:
            result["telegram_error"] = f"{type(e).__name__}: {e}"
        try:
            # desktop push only makes sense in a graphical session; headless
            # (tests, systemd without DISPLAY) skips it instantly.
            if shutil.which("notify-send") and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
                subprocess.run(
                    ["notify-send", "ROVER sentinel", f"[{severity}] {text[:200]}"],
                    timeout=5,
                    capture_output=True,
                )
                result.update(ok=True, channel="notify-send")
                return result
        except Exception as e:
            result["notify_send_error"] = f"{type(e).__name__}: {e}"
        if result.get("logged"):
            result.update(ok=True, channel="alerts.jsonl")
        else:
            result["reason"] = "no telegram config, no notify-send, log failed"
        return result

    def _llm_triage(self, env, score: float) -> dict[str, Any]:
        """One-shot LLM decision, hard-bounded in time. Falls back to a
        conservative note on any failure or timeout — triage must never stall
        the event path (offline hosts would otherwise block on network)."""
        from concurrent.futures import ThreadPoolExecutor

        timeout_s = float(_cfg("triage_timeout_seconds", 4))
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                fut = pool.submit(self._llm_triage_call, env, score)
                return fut.result(timeout=timeout_s)
        except Exception as e:
            reason = f"llm triage {'timed out' if 'TimeoutError' in type(e).__name__ else 'failed'}: {type(e).__name__}"
            return {"action": "note", "reason": reason, "llm": True}

    def _llm_triage_call(self, env, score: float) -> dict[str, Any]:
        try:
            from .harness.verify import _extract_json  # reuse the harness JSON extractor

            prompt = (
                "You are FAIRY, the proactive sentinel of ROVER. Decide whether the assistant "
                "should act on this event RIGHT NOW. Reply with ONLY a JSON object: "
                '{"act": true|false, "action": "alert"|"enqueue"|"note"|"ignore", "reason": "..."}. '
                f"Event type: {env.type}. Command: {env.command}. Status: {env.status}. "
                f"Args: {json.dumps(env.args_redacted or {}, default=str)[:600]}. Salience: {score}."
            )
            from .harness import governed_call

            resp = self.llm.chat(governed_call([{"role": "user", "content": prompt}], session_id="sentinel.triage"))
            obj = _extract_json(getattr(resp, "content", "") or "")
            if isinstance(obj, dict) and "action" in obj:
                action = str(obj.get("action") or "note").lower()
                if action not in ("alert", "enqueue", "note", "ignore"):
                    action = "note"
                return {"action": action, "reason": str(obj.get("reason") or "")[:200], "llm": True}
            return {"action": "note", "reason": "llm reply not parseable; conservative note", "llm": True}
        except Exception as e:
            return {"action": "note", "reason": f"llm triage failed: {type(e).__name__}", "llm": True}

    # ------------------------------------------------------------ rule learning

    def _note_pattern(self, env, action: str) -> dict[str, Any] | None:
        """Count acted-on patterns; propose a durable rule after N occurrences."""
        # alert/enqueue/note all count: a de-escalated repeat is still a
        # recurring pattern the human may want as a durable rule.
        if action not in ("alert", "enqueue", "note"):
            return None
        pat = self._pattern(env)
        with self._lock:
            self._pattern_counts[pat] = self._pattern_counts.get(pat, 0) + 1
            count = self._pattern_counts[pat]
            if count < self.rule_propose_after:
                return None
            try:
                existing_rows = json.loads(self._proposals_path.read_text(encoding="utf-8"))
                existing_rows = existing_rows if isinstance(existing_rows, list) else []
            except Exception:
                existing_rows = []
            if pat in {p.get("pattern") for p in existing_rows}:
                return None
            proposal = {
                "id": f"prop_{hashlib.sha1(pat.encode()).hexdigest()[:10]}",
                "pattern": pat,
                "event_type": str(env.type),
                "name": f"sentinel: {env.type} {env.command}".strip()[:80],
                "task": f"Handle repeated {env.type} '{env.command}' (seen {count}x) — sentinel proposal, approve to enable",
                "action_type": "runtime.turn",
                "cooldown_seconds": 300,
                "count": count,
                "approved": False,
                "ts": _now_iso(),
            }
            try:
                existing_rows.append(proposal)
                self._proposals_path.parent.mkdir(parents=True, exist_ok=True)
                self._proposals_path.write_text(json.dumps(existing_rows, indent=2, default=str), encoding="utf-8")
            except Exception as e:
                logger.warning(f"[Sentinel] could not persist rule proposal: {e}")
                return None
        if self.bus is not None and not str(env.type).startswith("sentinel."):
            try:
                self.bus.publish(
                    envelope_from_dict(
                        {
                            "type": "sentinel.rule_proposed",
                            "command": "rule_proposal",
                            "status": "succeeded",
                            "args": {"proposal_id": proposal["id"], "pattern": pat, "count": count},
                        }
                    )
                )
            except Exception:
                pass
        logger.info(f"[Sentinel] rule proposal: {pat} (seen {count}x) — approve with: rover sentinel approve {proposal['id']}")
        return proposal

    def handle_event(self, env) -> dict[str, Any]:
        """React to one event inline. Returns the decision record.

        The decision event is published AFTER the lock is released: bus.publish
        dispatches inline and this handler is itself a subscriber, so publishing
        under the lock can deadlock across threads.

        A decision event coming back around the bus is not a decision. It is the
        audit trail's own output, so it gets no second row: recording it once per
        decision is what keeps the log an account of what the sentinel decided
        rather than a copy of itself.
        """
        if str(getattr(env, "type", "")) == DECISION_EVENT_TYPE:
            return {
                "event_id": getattr(env, "event_id", ""),
                "type": str(getattr(env, "type", "")),
                "command": getattr(env, "command", ""),
                "status": getattr(env, "status", ""),
                "salience": 0.0,
                "reasons": ["own_decision_event"],
                "action": "ignore",
                "duplicate": False,
                "model": self.model or "",
                "ts": _now_iso(),
                "recorded": False,
            }
        to_publish = None
        with self._lock:
            fp = self._fingerprint(env)
            sal = self.salience(env)
            score = sal["score"]
            is_dup = fp in self._seen
            self._seen.add(fp)

            if score >= self.alert_threshold:
                action = "alert"
            elif score >= self.enqueue_threshold:
                action = "enqueue"
            elif score >= self.triage_threshold and self.use_llm_triage:
                t = self._llm_triage(env, score)
                action = t["action"]
                sal["reasons"].append(f"llm_triage={action} ({t.get('reason', '')[:80]})")
            elif score >= self.note_threshold:
                action = "note"
            else:
                action = "ignore"
            if is_dup and action in ("alert", "enqueue"):
                action = "note"  # repeats de-escalate; never re-alert the same event
                sal["reasons"].append("duplicate->de-escalated")

            decision = {
                "event_id": getattr(env, "event_id", ""),
                "type": env.type,
                "command": env.command,
                "status": env.status,
                "salience": score,
                "reasons": sal["reasons"],
                "action": action,
                "duplicate": is_dup,
                "model": self.model or "",
                "ts": _now_iso(),
            }
            enqueued = None
            notified = None
            if action in ("alert", "enqueue"):
                text = f"{env.type} {env.command}".strip() or env.type
                payload = {
                    "text": f"[sentinel:{action}] {text} — {json.dumps(env.args_redacted or {}, default=str)[:300]}",
                    "task": f"Handle {text}",
                    "platform": "sentinel",
                    "user_id": "sentinel",
                    "trigger": {"type": env.type, "salience": score, "event_id": decision["event_id"]},
                }
                enqueue = self._enqueue or self._default_enqueue
                try:
                    enqueued = enqueue("sentinel", payload)
                except Exception as e:
                    enqueued = {"ok": False, "error": f"{type(e).__name__}: {e}"}
                    decision["enqueue_error"] = str(enqueued.get("error"))[:200]
                decision["enqueued"] = enqueued
                if action == "alert":
                    notify = self._notify or self._default_notify
                    try:
                        notified = notify(text, str((env.args_redacted or {}).get("severity") or "high"))
                    except Exception as e:
                        notified = {"ok": False, "error": f"{type(e).__name__}: {e}"}
                    decision["notified"] = notified

            proposal = self._note_pattern(env, action)
            if proposal:
                decision["rule_proposal"] = proposal["id"]

            self.decisions.append(decision)
            if len(self.decisions) > 500:
                self.decisions = self.decisions[-500:]
            # every decision is recorded (observability contract); only the
            # log line is downgraded for ignores (high-volume lifecycle events)
            if self._recorder:
                try:
                    self._recorder(decision)
                except Exception:
                    pass
            if self.bus is not None and not str(env.type).startswith("sentinel."):
                # never republish our own decision events (would recurse);
                # published after the lock is released (inline bus dispatch)
                to_publish = envelope_from_dict(
                    {
                        "type": "sentinel.decision",
                        "command": f"sentinel.{action}",
                        "status": "succeeded",
                        "args": {
                            "action": action,
                            "salience": score,
                            "event_type": env.type,
                            "event_id": decision["event_id"],
                        },
                    }
                )
        if to_publish is not None:
            try:
                self.bus.publish(to_publish)
            except Exception:
                pass
        if action == "ignore":
            logger.debug(f"[Sentinel] ignore salience={score} type={env.type} cmd={env.command}")
        else:
            logger.info(f"[Sentinel] {action} salience={score} type={env.type} cmd={env.command}")
        return decision

    # ------------------------------------------------------------ lifecycle

    def subscribe(self):
        """Register on the bus (inline reactions). Returns self."""
        if self.bus is None:
            from .events import get_bus

            self.bus = get_bus()
        self.bus.subscribe()(self.handle_event)
        return self

    def consolidate(self, limit: int = 200, *, deep: bool = False) -> dict[str, Any]:
        """Distill recent bus events into memory — 'learning about my things'.

        ``deep=True`` (the "night shift") additionally turns repeated failures
        into durable lessons via the canonical LessonsStore.
        """
        if self.bus is None:
            return {"ok": False, "reason": "no bus"}
        try:
            events = self.bus.recent(limit=limit)
        except Exception:
            events = []
        by_type: dict[str, int] = {}
        failures: list[str] = []
        for e in events:
            t = getattr(e, "type", "?")
            by_type[t] = by_type.get(t, 0) + 1
            if str(getattr(e, "status", "")).lower() in ("failed", "error"):
                failures.append(f"{t} {getattr(e, 'command', '')}".strip())
        digest = {
            "ts": _now_iso(),
            "events": len(events),
            "by_type": dict(sorted(by_type.items(), key=lambda kv: -kv[1])[:15]),
            "failures": len(failures),
            "sentinel_decisions": sum(1 for d in self.decisions if d["action"] in ("alert", "enqueue")),
        }
        # A digest memory is only worth writing when something changed: an empty
        # bus and a repeat of the last saved digest would just pile up noise
        # rows. Real trouble (failures / sentinel actions) is always recorded.
        sig = (
            digest["events"],
            digest["failures"],
            digest["sentinel_decisions"],
            tuple(sorted(digest["by_type"].items())),
        )
        has_trouble = digest["failures"] > 0 or digest["sentinel_decisions"] > 0
        if digest["events"] == 0:
            digest["memory_skipped"] = "empty"
        elif sig == self._last_digest_sig and not has_trouble:
            digest["memory_skipped"] = "unchanged"
        else:
            try:
                from .memory import get_memory

                mem = get_memory()
                res = mem.remember(
                    "episodic",
                    f"{DIGEST_PREFIX}{digest['ts']}: {digest['events']} events; "
                    f"top types {digest['by_type']}; {digest['failures']} failure(s); "
                    f"sentinel acted {digest['sentinel_decisions']} time(s).",
                )
                digest["memory"] = res
                failed = isinstance(res, dict) and (res.get("ok") is False or res.get("success") is False)
                if not failed:
                    self._last_digest_sig = sig
                    try:
                        removed = self._prune_digest_memories(mem)
                        if removed:
                            digest["digests_pruned"] = len(removed)
                    except Exception:
                        pass
            except Exception as e:
                digest["memory"] = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        if deep:
            # night shift also sweeps memory: stale context stops polluting prompts
            try:
                from .memory import get_memory

                sweep = getattr(get_memory(), "sweep", None)
                if callable(sweep):
                    rep = sweep(dry_run=False)
                    if isinstance(rep, dict):
                        digest["decay"] = {k: (len(v) if isinstance(v, list) else v) for k, v in rep.items() if k != "dry_run"}
                    else:
                        digest["decay"] = rep
            except Exception as e:
                digest["decay_error"] = f"{type(e).__name__}: {e}"
        if deep and failures:
            try:
                from .reasoning.lessons import LessonsStore

                store = LessonsStore()
                seen = set()
                added = 0
                for f in failures[:20]:
                    if f in seen:
                        continue
                    seen.add(f)
                    r = store.add(
                        lesson=f"Recurring failure observed by sentinel: {f}", category="sentinel", source="sentinel-consolidate"
                    )
                    added += 1 if (r or {}).get("success", True) else 0
                digest["lessons_added"] = added
            except Exception as e:
                digest["lessons_error"] = f"{type(e).__name__}: {e}"
        return digest

    def _prune_digest_memories(self, mem: Any) -> list[Any]:
        """Forget all but the newest ``self.digest_keep`` sentinel digest rows.

        Never raises: the memory object may be a minimal fake (no ``all`` /
        ``forget``) and retention is housekeeping, not part of the digest.
        Returns the ids that were forgotten.
        """
        forget = getattr(mem, "forget", None)
        lister = getattr(mem, "all", None)
        if not callable(forget) or not callable(lister):
            return []
        keep = self.digest_keep
        limit = max(200, keep * 4)
        try:
            rows = lister(kind="episodic", limit=limit)
        except TypeError:
            rows = lister(limit=limit)
        digests = []
        for r in rows or []:
            if not isinstance(r, dict) or r.get("id") is None:
                continue
            if str(r.get("content") or "").startswith(DIGEST_PREFIX):
                digests.append(r)
        # The store returns rows newest-first (ts DESC); sort anyway so the
        # newest `keep` rows are kept regardless of the backend's ordering.

        def _k(r: dict[str, Any]) -> tuple[str, int]:
            try:
                rid = int(r.get("id"))
            except Exception:
                rid = 0
            return (str(r.get("ts") or ""), rid)

        digests.sort(key=_k, reverse=True)
        removed: list[Any] = []
        for r in digests[keep:]:
            try:
                forget(r["id"], reason="sentinel-digest-retention")
                removed.append(r["id"])
            except Exception:
                continue
        return removed

    def serve(self, *, consolidate_every_s: float | None = None, stop: Callable[[], bool] | None = None) -> None:
        """Subscribe and idle; periodically consolidate. Runs until stop() is true."""
        self.subscribe()
        every = consolidate_every_s if consolidate_every_s is not None else float(_cfg("consolidate_seconds", 300))
        logger.info(f"[Sentinel] alert core running — inline on EventBus, consolidating every {every}s")
        last = time.time()
        try:
            while True:
                if stop is not None and stop():
                    break
                time.sleep(0.25)
                if every > 0 and time.time() - last >= every:
                    last = time.time()
                    try:
                        self.consolidate()
                    except Exception as e:
                        logger.warning(f"[Sentinel] consolidate failed: {e}")
        finally:
            # never leave a stale handler on a shared (e.g. global) bus
            try:
                if self.bus is not None:
                    self.bus.unsubscribe(self.handle_event)
            except Exception:
                pass
            # ...and close a recorder that holds its log open.
            try:
                if callable(getattr(self._recorder, "close", None)):
                    self._recorder.close()  # type: ignore[union-attr]
            except Exception:
                pass


def build_llm(model_spec: str | None):
    """Resolve a flexible model spec and build the canonical LLM client (or None)."""
    from .harness.models import resolve_model_spec
    from .models import get_model_gateway

    res = resolve_model_spec(model_spec or "auto")
    if not res.get("ok"):
        return None, res
    try:
        return get_model_gateway().llm(model=res["ref"]), res
    except Exception:
        return None, res


# --------------------------------------------------------------------------- harness driver


def run_sentinel_task(task, workspace, *, model: str | None = None) -> dict[str, Any]:
    """Drive one sentinel harness task: feed its events through an isolated sentinel.

    Writes ``sentinel_decisions.jsonl`` / ``enqueued.jsonl`` / ``alerts.jsonl`` into
    the task workspace so suite checks can verify side effects with file checks.
    """
    from .events.bus import EventBus

    ws = Path(workspace)
    ws.mkdir(parents=True, exist_ok=True)
    bus = EventBus(log_path=ws / "events.jsonl")

    enqueued: list[dict] = []
    alerts: list[dict] = []

    def _enqueue(kind: str, payload: dict) -> dict:
        rec = {"kind": kind, "payload": payload, "ts": _now_iso()}
        enqueued.append(rec)
        return {"ok": True, "job": rec}

    def _notify(text: str, severity: str) -> dict:
        rec = {"text": text, "severity": severity, "ts": _now_iso()}
        alerts.append(rec)
        return {"ok": True}

    dec_path = ws / "sentinel_decisions.jsonl"
    recorder = default_recorder(dec_path)

    llm, res = (None, {"ok": False, "note": "no model"})
    use_triage = bool(getattr(task, "use_llm_triage", False))
    if use_triage:
        llm, res = build_llm(model)

    sentinel = Sentinel(
        bus=bus,
        enqueue=_enqueue,
        notify=_notify,
        llm=llm,
        model=(res.get("ref") if res.get("ok") else model),
        use_llm_triage=use_triage,
        recorder=recorder,
        focus_provider=lambda: focus_keywords(),
        proposals=ws / "proposed_rules.json",
    )

    events = list(getattr(task, "events", None) or [])
    if getattr(task, "event", None):
        events.insert(0, task.event)
    for ev in events:
        # handle directly (not via bus.publish) so decisions[] has exactly one
        # entry per input event; the input + decision events are still logged
        env = envelope_from_dict(ev)
        bus.publish(envelope_from_dict({"type": "harness.input", "command": env.type, "args": dict(env.args_redacted or {})}))
        sentinel.handle_event(env)

    for name, rows in (("enqueued.jsonl", enqueued), ("alerts.jsonl", alerts)):
        with (ws / name).open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, default=str) + "\n")

    response = json.dumps(
        {
            "decisions": sentinel.decisions,
            "enqueued": enqueued,
            "alerts": alerts,
            "proposals": (
                json.loads((ws / "proposed_rules.json").read_text(encoding="utf-8"))
                if (ws / "proposed_rules.json").is_file()
                else []
            ),
            "model_resolution": res,
        },
        default=str,
    )
    return {
        "response": response,
        "steps": len(events),
        "tool_calls": ["sentinel.handle_event"] * len(events),
        "tool_results": [{"tool": "sentinel.handle_event", "result": d} for d in sentinel.decisions],
        "decisions": sentinel.decisions,
    }
