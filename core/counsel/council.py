"""CouncilSession — the council of AIs: convene, talk, vote, plan, execute, review.

Lifecycle (bounded and audited):
  1. convene()      — governor's difficulty decides roster size + rounds
  2. proposals()    — every member drafts its approach IN PARALLEL (own model/key)
  3. deliberate()   — members read each other's proposals and respond (Critic must
                      attach a concrete objection or explicit approval)
  4. vote()         — Judge scores proposals 0-10; Chair breaks ties
  5. finalize_plan()— Chair (or fallback) turns the winning proposal into a
                      structured Plan saved to data/counsel/plans/
  6. execute()      — plan steps run with real tools; failures trigger a bounded
                      mini-reconvene (Chair + Critic) to replan
  7. synthesize()   — Synthesizer answers the task from the execution results (not the plan)
  8. review()       — transcript saved; Meta-Counsel (meta.py) proposes self-upgrades

Everything degrades gracefully: any member/model failure falls back to text, and
any structural failure still yields a plain answer — the council never bricks a task.
"""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime

from core.log import get_logger

from ..config import config
from ..llm import FreeLLM
from ..memory import memory
from ..reasoning.governor import governor
from ..reasoning.scaffold import Plan, PlanStep
from ..tool_select import EXPAND_TOOL_NAME, select_tools
from . import quota
from .constitution import constitution
from .members import CounselMember, build_roster, describe_roster

logger = get_logger(__name__)

COUNCIL_DIR = "data/counsel"

# Roles that participate in debate (judge only votes; meta only reviews)
DEBATE_ROLES = ("chair", "researcher", "researcher2", "critic", "synthesizer")


def _full_access() -> bool:
    """ROVER_FULL_ACCESS: fail closed, so a missing flag never lifts a limit."""
    try:
        return bool(getattr(config, "full_access", False))
    except Exception:
        return False


# How long the session waits on one member call. Full access lifts the wait
# cap to match the member's lifted socket timeout so the 900 s clamp is usable.
_COUNCIL_WAIT_CAP = 600.0
_FULL_ACCESS_WAIT_CAP = 900.0


def _council_wait_cap() -> float:
    return _FULL_ACCESS_WAIT_CAP if _full_access() else _COUNCIL_WAIT_CAP


# Full access lifts the constitution's small execution defaults (2 replans,
# 3 tool rounds per step) so a hard task can keep going. "Lifted" used to mean
# 1000 of each with no deadline, and a difficulty-4 explanation turn then looped
# on plan step 1 for 79 member calls and 10+ minutes before the process was
# killed. These finite values are the full-access default; ROVER_COUNSEL_MAX_REPLANS
# and ROVER_COUNSEL_TOOL_ROUNDS override them (in either access mode) when > 0.
_FULL_ACCESS_MAX_REPLANS = 6
_FULL_ACCESS_TOOL_ROUNDS = 8


class CouncilSession:
    def __init__(
        self,
        goal: str,
        session_id: str | None = None,
        model: str | None = None,
        difficulty: int | None = None,
        max_members: int | None = None,
        max_rounds: int | None = None,
        execute: bool = True,
        timeout_seconds: float | None = None,
        on_event=None,
        should_cancel=None,
    ):
        self.goal = (goal or "").strip()
        if not self.goal:
            raise ValueError("CouncilSession needs a goal")
        # Progress goes to the caller's run stream through on_event; the turn's
        # own cancel flag is polled between member calls so a cancelled council
        # stops instead of holding the job thread open. Both are optional so the
        # CLI and unit tests can build a session with neither.
        self.on_event = on_event
        self.should_cancel = should_cancel
        self._cancelled = False
        self._finished_emitted = False
        self._started_at = time.monotonic()
        # Token usage across every answered member call, folded into the turn's
        # telemetry so a council turn reports what it spent instead of zero.
        self._usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        self._model_calls = 0
        self.session_id = session_id or f"council_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        self.model = model or config.model
        # Whether the caller chose this model. `self.model` always has a value,
        # so the distinction has to be remembered here: only a real pin may
        # override fleet discovery in `build_roster`.
        self.model_pinned = bool(model)
        self.difficulty = difficulty or governor.classify_difficulty(self.goal)
        budget = governor.budget(self.difficulty)
        self.max_members = max_members or max(3, budget["max_members"])
        self.max_rounds = max_rounds or budget["max_rounds"]
        self.execute_plan_flag = execute
        # The budget that makes a council a bounded part of a turn. Every model
        # call has its own socket timeout, but members × rounds × fallback rungs
        # multiply into hours, and a turn the person is waiting on must end.
        if _full_access() and timeout_seconds is None:
            # Full access removes the council's wall-clock cap by default:
            # deadline None is read as unbudgeted by _remaining() (a per-call
            # hang guard stays). ROVER_COUNSEL_FULL_ACCESS_TIMEOUT > 0 opts back
            # into a deadline without turning full access off.
            override = float(getattr(config, "counsel_full_access_timeout", 0.0) or 0.0)
            if override > 0:
                self.timeout_seconds = override
                self.deadline = time.monotonic() + override
            else:
                self.timeout_seconds = float("inf")
                self.deadline = None
        else:
            self.timeout_seconds = float(
                timeout_seconds if timeout_seconds is not None else getattr(config, "counsel_timeout", 240.0)
            )
            self.deadline = time.monotonic() + self.timeout_seconds
        self.timed_out = False
        self.doc = constitution.load()
        self.members: list[CounselMember] = []
        self.debaters: list[CounselMember] = []
        self.transcript: list[dict] = []
        self.proposal_texts: dict[str, str] = {}
        self.votes: list[dict] = []
        self.plan: Plan | None = None
        self.step_results: list[dict] = []
        self.final_answer: str = ""
        self.replanned = False
        self.errors: list[str] = []
        # Free-quota preflight (quota.py): voices kept, voices skipped and why,
        # whether the session refused before spending a single call, and the free
        # rung the roster was re-pointed at when discovery found nothing usable.
        self.skipped: list[dict] = []
        self.refused = False
        self.reassigned = ""
        self.task_id: str | None = None
        self.rules = self.doc.get("rules", {})
        self.budget_doc = self.doc.get("budget", {})

    # ---------------------------------------------------------------- tracking

    def _track_start(self):
        try:
            from ..task_tracker import task_tracker

            self.task_id = task_tracker.add_task(
                task_id=self.session_id,
                task_type="council",
                description=self.goal[:100],
                model=",".join(m.model for m in self.members),
                agent=",".join(m.name for m in self.members),
            )
            for m in self.members:
                task_tracker.add_agent(
                    f"{self.session_id}_{m.role}",
                    m.name,
                    m.model,
                    persona=m.persona[:60],
                    task=self.goal[:100],
                )
        except Exception:
            self.task_id = None

    def _elapsed_ms(self) -> int:
        try:
            return int(max(0.0, time.monotonic() - self._started_at) * 1000)
        except Exception:
            return 0

    def _emit(self, event_type: str, data: dict | None = None) -> None:
        """Report council progress on the run's own event stream (never raises)."""
        callback = getattr(self, "on_event", None)
        if callback is None:
            return
        try:
            payload = dict(data or {})
            payload.setdefault("session_id", self.session_id)
            payload.setdefault("council", True)
            callback(event_type, payload)
        except Exception:
            pass

    def _emit_finished(self) -> None:
        if getattr(self, "_finished_emitted", False):
            return
        self._finished_emitted = True
        self._emit(
            "council_finished",
            {
                "timed_out": bool(self.timed_out),
                "cancelled": bool(self._cancelled),
                "refused": bool(self.refused),
                "steps_done": len(self.step_results),
                "steps_total": len(self.plan.steps) if self.plan else 0,
                "transcript_turns": len(self.transcript),
                "answer_chars": len(self.final_answer or ""),
                "errors": len(self.errors),
                "elapsed_ms": self._elapsed_ms(),
            },
        )

    def _track(self, progress: str):
        try:
            from ..task_tracker import task_tracker

            task_tracker.update_task(self.task_id, progress=progress)
        except Exception:
            pass
        self._emit(
            "council_progress",
            {
                "message": str(progress)[:300],
                "steps_done": len(self.step_results),
                "steps_total": len(self.plan.steps) if self.plan else 0,
                "elapsed_ms": self._elapsed_ms(),
            },
        )

    def _track_done(self, result: str):
        try:
            from ..task_tracker import task_tracker

            if self.task_id:
                task_tracker.complete_task(self.task_id, status="done", result=result[:200])
            for m in self.members:
                task_tracker.remove_agent(f"{self.session_id}_{m.role}", final_status="done")
        except Exception:
            pass

    # ---------------------------------------------------------------- lifecycle

    def _remaining(self) -> float:
        deadline = getattr(self, "deadline", None)
        if deadline is None:
            # A session built by hand (a unit test of one method) has no clock;
            # treat it as unbudgeted rather than inventing one.
            return float("inf")
        return max(0.0, deadline - time.monotonic())

    def _caller_cancelled(self) -> bool:
        """True once the caller's cancel flag is set (recorded once)."""
        if getattr(self, "_cancelled", False):
            return True
        check = getattr(self, "should_cancel", None)
        if check is None:
            return False
        try:
            if not check():
                return False
        except Exception:
            return False
        self._cancelled = True
        logger.info("[⚖️ Counsel] cancelled by the caller; finishing with what it has")
        self._add_turn("system", "Council cancelled before finishing; keeping the work completed so far.")
        self._emit("council_progress", {"message": "cancelled", "elapsed_ms": self._elapsed_ms()})
        return True

    def _out_of_time(self) -> bool:
        """Whether the council's budget is spent or the caller cancelled (records it once)."""
        if self._caller_cancelled():
            return True
        if self._remaining() > 0:
            return False
        if not self.timed_out:
            self.timed_out = True
            logger.warning(f"[⚖️ Counsel] budget of {self.timeout_seconds:.0f}s spent; finishing with what it has")
            self._add_turn(
                "system", f"Council budget of {self.timeout_seconds:.0f}s spent; finishing with the work completed so far."
            )
        return True

    def run(self) -> dict:
        """Full council lifecycle. Returns a summary dict (never raises)."""
        try:
            logger.info(f"\n[⚖️ Counsel] Convening council for: {self.goal[:120]}")
            logger.info(
                f"[⚖️ Counsel] difficulty={self.difficulty} | max_members={self.max_members} | rounds={self.max_rounds} | execute={self.execute_plan_flag}"
            )

            self._emit(
                "council_started",
                {
                    "goal": self.goal[:200],
                    "difficulty": self.difficulty,
                    "max_members": self.max_members,
                    "max_rounds": self.max_rounds,
                    "timeout_seconds": None if self.timeout_seconds == float("inf") else self.timeout_seconds,
                },
            )
            self.convene()
            if self.refused:
                # The preflight already answered: no voice has free quota, so no
                # member call, no vote and no synthesis is attempted. The turn
                # gets one sentence instead of a long silence.
                self.save()
                self._emit_finished()
                return self.summary()
            if not self._out_of_time():
                self.proposals()
            if not self._out_of_time():
                self.deliberate()
            if not self._out_of_time():
                self.vote()
            if not self._out_of_time():
                self.finalize_plan()
            if self.execute_plan_flag and not self._out_of_time():
                self.execute()
            # One synthesis call, even when the budget is gone: the turn still
            # owes the person an answer, made of whatever the council produced.
            self.synthesize()
            self.save()

            summary = self.summary()
            self._emit_finished()
            if not self.timed_out and not self._cancelled:
                self._maybe_review(summary)
            return summary
        except Exception as e:
            self.errors.append(str(e))
            logger.error(f"[⚖️ Counsel] Fatal error: {e}")
            self.final_answer = self.final_answer or (
                f"Council could not complete ({e}). Partial transcript:\n"
                + "\n".join(f"{t.get('agent', '?')}: {t.get('content', '')[:200]}" for t in self.transcript[-6:])
            )
            self._emit_finished()
            return self.summary()

    def convene(self):
        self.members = build_roster(self.doc, self.max_members, model=self.model if self.model_pinned else None)
        self._gate_roster()
        self.debaters = [m for m in self.members if m.role in DEBATE_ROLES]
        logger.info(f"[⚖️ Counsel] Roster: {describe_roster(self.members)}")
        self._add_turn("system", f"Council convened. Roster: {describe_roster(self.members)}")
        if self.skipped:
            self._add_turn(
                "system",
                f"{len(self.skipped)} voice(s) skipped for now: "
                + "; ".join(f"{row['name']} ({row['model']}): {row['reason']}" for row in self.skipped[:4]),
            )
        self._track_start()
        self._track("Convened; drafting proposals")

    def _gate_roster(self):
        """Keep only the voices whose provider has free quota available right now.

        A council is many calls behind one question, so a member on a down
        provider, a spent allowance or a refused key does not make the answer
        worse — it makes the turn silent, and it is how a keyed fallback can spend
        a paid credential. The preflight reads measurements the product already
        keeps (no request, no sleep) and drops those voices with the reason.

        An unpinned roster with nothing left is re-pointed at the first free rung
        that can answer; only when that is empty too does the session refuse.
        """
        max_wait = min(quota.DEFAULT_MAX_WAIT, max(5.0, self._remaining() / 8))
        pinned = self.model if self.model_pinned else None
        allowed, skipped = quota.gate(self.members, pinned_ref=pinned, max_wait=max_wait)
        if not allowed and not self.model_pinned:
            fallback = quota.fallback_ref(max_wait=max_wait)
            if fallback and fallback != self.model:
                self.reassigned = fallback
                self.model = fallback
                allowed, skipped = quota.gate(
                    build_roster(self.doc, self.max_members, model=fallback),
                    pinned_ref=fallback,
                    max_wait=max_wait,
                )
                if allowed:
                    logger.info(f"[⚖️ Counsel] Roster had no free voice; re-pointed at {fallback}")
        self.members = allowed
        self.skipped = skipped
        if not allowed:
            self.refused = True
            self.final_answer = quota.refusal_sentence(skipped)
            logger.warning(f"[⚖️ Counsel] {self.final_answer}")
            self._add_turn("system", self.final_answer)

    # ---------------------------------------------------------------- talk

    def _add_turn(self, agent: str, content: str, round_num: int = 0, extra: dict | None = None):
        turn = {
            "agent": agent,
            "role": "council",
            "content": (content or "")[:2000],
            "round": round_num,
            "timestamp": datetime.now().isoformat(),
            **(extra or {}),
        }
        self.transcript.append(turn)
        try:
            from ..dashboard_events import publish

            publish(
                "counsel_turn",
                {
                    "session_id": self.session_id,
                    "agent": agent,
                    "role": (extra or {}).get("role", "council"),
                    "round": round_num,
                    "content": (content or "")[:400],
                    "model": (extra or {}).get("model", ""),
                },
            )
        except Exception:
            pass
        self._emit(
            "council_turn",
            {
                "agent": str(agent),
                "role": str((extra or {}).get("role", "council")),
                "round": int(round_num or 0),
                "chars": len(content or ""),
                "preview": (content or "")[:240],
                "model": str((extra or {}).get("model", "") or ""),
            },
        )
        return turn

    def _member_llm(self, member: CounselMember) -> FreeLLM:
        llm = member.llm()
        # The council's deadline is the real bound. A member's own socket
        # timeout is 120 s by default, so a call started near the end of the
        # budget could outlive it by that much; clamp it to what is left.
        cap = 120.0 if not _full_access() else 900.0
        llm.request_timeout = int(min(cap, max(5.0, self._remaining())))
        return llm

    def _govern(self, member: CounselMember, messages: list[dict], user_text: str = "") -> list[dict]:
        """Full turn governance for a member: budget + cascade memory + swarm mail.

        Counsel used to hand-build a prompt and call ``llm.chat`` directly, so the
        council ran outside the harness: no token budget on a prompt that carries
        the whole transcript, no memory, no swarm mail, and no session record for
        the Control Room.
        """
        from ..harness import governed_turn

        prep = governed_turn(
            self.session_id,
            user_text or self.goal,
            messages,
            model=str(member.model or ""),
        )
        return prep.get("messages") or messages

    def _budget(self, member: CounselMember, messages: list[dict]) -> list[dict]:
        """Budget-only governance for a member call whose contract is strict JSON.

        Proposals/plans/votes must come back as JSON. Appending a memory block to
        the system message is how such a call starts answering in prose, so those
        calls get the token budget and nothing else.
        """
        from ..harness import governed_call

        return governed_call(messages, session_id=self.session_id, model=str(member.model or ""))

    def _chat(
        self,
        member: CounselMember,
        messages: list[dict],
        user_text: str = "",
        *,
        strict: bool = False,
        tools: list[dict] | None = None,
    ):
        """One governed member call, bounded by what is left of the council's budget.

        A member's call can queue behind a free endpoint's published allowance,
        and that wait happens inside the transport, not in this session's loop —
        the socket timeout does not cover it. So the call runs on a daemon thread
        and the session stops waiting at its own deadline: a member that has not
        answered is recorded as timed out instead of holding the whole turn open.
        """
        llm = self._member_llm(member)
        wait_cap = _council_wait_cap()
        timeout = self._remaining()
        if timeout != float("inf"):
            timeout = min(wait_cap, max(1.0, timeout))
        else:
            timeout = wait_cap

        box: dict = {}
        done = threading.Event()

        def call():
            try:
                # Prose turns get the full governance block; JSON-contract calls
                # get the token budget only. Both happen in the function that sends.
                prepared = self._budget(member, messages) if strict else self._govern(member, messages, user_text)
                box["response"] = llm.chat(prepared, tools=tools) if tools is not None else llm.chat(prepared)
            except BaseException as exc:  # noqa: BLE001 - handed back to the caller below
                box["error"] = exc
            finally:
                done.set()

        threading.Thread(target=call, name=f"council-{member.name}", daemon=True).start()
        if getattr(self, "should_cancel", None) is None:
            # No cancel source (CLI, unit tests): one wait of exactly the budget.
            finished = done.wait(timeout)
        else:
            # The turn can be stopped while a member is still answering: wait in
            # short slices and stop the moment the caller's cancel flag is set
            # instead of holding the turn open for the rest of the 900 s cap.
            finished = False
            give_up_at = time.monotonic() + timeout
            while True:
                left = give_up_at - time.monotonic()
                if left <= 0:
                    break
                if done.wait(min(0.25, left)):
                    finished = True
                    break
                if self._caller_cancelled():
                    raise TimeoutError(f"{member.name} cancelled by the caller")
        if not finished:
            self.timed_out = True
            self._add_turn(
                "system",
                f"{member.name} did not answer within the council budget; the council moved on.",
            )
            raise TimeoutError(f"{member.name} did not answer within the council budget")
        if "error" in box:
            raise box["error"]
        response = box.get("response")
        self._record_usage(response)
        return response

    def _record_usage(self, response) -> None:
        """Count one answered member call and fold its token usage.

        A member response may be a streamed object whose usage is a dict, an
        object without usage (cache hit, test double) or something unexpected;
        usage accounting must never be what fails a council.
        """
        # Lazy defaults: some callers (tests) build a session with __new__ and
        # set only the fields they need, so usage tracking must not assume __init__.
        self._model_calls = int(getattr(self, "_model_calls", 0) or 0) + 1
        usage = getattr(response, "usage", None)
        if not isinstance(usage, dict):
            return
        try:
            prompt = int(usage.get("prompt_tokens") or 0)
            completion = int(usage.get("completion_tokens") or 0)
            total = int(usage.get("total_tokens") or (prompt + completion))
        except (TypeError, ValueError):
            return
        totals = getattr(self, "_usage", None)
        if not isinstance(totals, dict):
            totals = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
            self._usage = totals
        totals["prompt_tokens"] += prompt
        totals["completion_tokens"] += completion
        totals["total_tokens"] += total

    def _turn(self, member: CounselMember, messages: list[dict], user_text: str = ""):
        """One governed member turn (prose in, prose out)."""
        return self._chat(member, messages, user_text)

    def _call(self, member: CounselMember, messages: list[dict]):
        """One governed member call under a strict output contract."""
        return self._chat(member, messages, strict=True)


    def _base_messages(self, member: CounselMember, extra_system: str = "") -> list[dict]:
        rules_text = json.dumps(self.rules, indent=1)[:600]
        system = (
            f"{member.persona}\n\n"
            f"You are {member.name} on the Rover Council. Task: {self.goal}\n"
            f"Other members: {describe_roster([m for m in self.members if m.name != member.name])}\n"
            f"Council rules:\n{rules_text}\n\n"
            "Rules of engagement:\n"
            "- Collaborate, do not compete. Build on ideas, disagree with evidence.\n"
            "- Be concise but concrete. No filler.\n"
            "- If you can use tools, prefer evidence over opinion.\n"
            f"{extra_system}"
        )
        return [{"role": "system", "content": system}]

    def proposals(self):
        """Round 1: every debater drafts its approach in parallel.

        Bounded by the council's remaining budget: a member whose model is still
        generating when the clock runs out is recorded as timed out instead of
        holding the whole council (and the turn behind it) open.
        """
        logger.info(f"[⚖️ Counsel] Proposals from {len(self.debaters)} members (parallel)...")

        def draft(m: CounselMember) -> dict:
            ask = "Propose your approach (3-6 concrete steps)."
            messages = self._base_messages(
                m,
                extra_system="\nYour task NOW: propose your approach to the task. End with 'PROPOSAL:' plus 3-6 concrete steps.",
            )
            messages.append({"role": "user", "content": f"Task: {self.goal}\n\n{ask}"})
            try:
                resp = self._turn(m, messages, f"Task: {self.goal}\n\n{ask}")
                return {"member": m.name, "role": m.role, "content": resp.content or ""}
            except Exception as e:
                return {"member": m.name, "role": m.role, "content": f"(proposal failed: {e})"}

        ex = ThreadPoolExecutor(max_workers=max(2, len(self.debaters)))
        futures = {ex.submit(draft, m): m for m in self.debaters}
        pending = set(futures)
        try:
            # Poll in short slices rather than as_completed(timeout=...): under
            # full access the remaining budget is unbounded, so a cancel pressed
            # while members draft (each up to the 900 s wait cap) has to be seen
            # here, not only after every member has answered.
            while pending and not self._out_of_time():
                done, pending = wait(pending, timeout=0.25, return_when=FIRST_COMPLETED)
                for f in done:
                    r = f.result()
                    self.proposal_texts[r["member"]] = r["content"]
                    self._add_turn(
                        r["member"], r["content"], round_num=1, extra={"role": r["role"], "model": self._model_for(r["member"])}
                    )
                    logger.info(f"\n[👤 {r['member']}] {r['content'][:280]}...")
            if pending:
                for f in pending:
                    m = futures[f]
                    why = "was cancelled before answering" if self._cancelled else "did not answer within the council budget"
                    self.proposal_texts.setdefault(m.name, f"({m.name} {why})")
        finally:
            # Never wait on a member that is still generating: `run` promised to
            # be bounded, and ThreadPoolExecutor.__exit__ joins every worker.
            ex.shutdown(wait=False, cancel_futures=True)

    def _model_for(self, name: str) -> str:
        for m in self.members:
            if m.name == name:
                return m.model
        return self.model

    def deliberate(self):
        """Rounds 2..N: members read each other and respond; critic must take a side."""
        if self.max_rounds < 2 or len(self.debaters) < 2:
            return
        for round_num in range(2, self.max_rounds + 1):
            if self._out_of_time():
                return
            logger.info(f"\n[⚖️ Counsel] Deliberation round {round_num}/{self.max_rounds}")
            self._track(f"Deliberation round {round_num}/{self.max_rounds}")
            for member in self.debaters:
                if self._out_of_time():
                    return
                history = self._recent_transcript_text(limit=8)
                critic_rule = ""
                if member.role == "critic" and self.rules.get("critic_must_attach_evidence", True):
                    critic_rule = (
                        "\nYou MUST end with either 'OBJECTION:' and one concrete problem, or 'APPROVAL:' and your reason."
                    )
                ask = f"Task: {self.goal}\n\nWhat the council said so far:\n{history}\n\nYour turn as {member.name}:"
                messages = self._base_messages(
                    member,
                    extra_system=f"\nDeliberation round {round_num}. Build on what others said. {critic_rule}",
                )
                messages.append({"role": "user", "content": ask})
                try:
                    resp = self._turn(member, messages, ask)
                    content = resp.content or ""
                except Exception as e:
                    content = f"(deliberation failed: {e})"
                self._add_turn(member.name, content, round_num=round_num, extra={"model": member.model})
                logger.info(f"\n[👤 {member.name} R{round_num}] {content[:280]}...")

            # Early convergence check: if Critic expressed explicit approval / no objections, conclude early
            critic_turns = [t for t in self.transcript if t.get("round") == round_num and "critic" in t.get("agent", "").lower()]
            if critic_turns:
                c_content = critic_turns[-1].get("content", "").upper()
                if "APPROVAL:" in c_content or "NO_OBJECTIONS" in c_content or "NO OBJECTIONS" in c_content:
                    logger.info(f"[⚖️ Counsel] Critic approved; consensus reached early in round {round_num}.")
                    self._add_turn("system", f"Early consensus reached in round {round_num}.", round_num=round_num)
                    break

    def _recent_transcript_text(self, limit: int = 8, max_len: int = 250) -> str:
        return "\n".join(f"[{t['agent']} R{t['round']}]: {t['content'][:max_len]}" for t in self.transcript[-limit:])

    # ---------------------------------------------------------------- vote + plan

    def vote(self):
        """Judge scores proposals; majority/chair confirm the winner."""
        judge = next((m for m in self.members if m.role == "judge"), None)
        if not judge or not self.proposal_texts:
            return
        logger.info("\n[⚖️ Counsel] Judge scoring proposals...")
        proposals_text = "\n\n".join(f"[{name}]:\n{content[:800]}" for name, content in self.proposal_texts.items())
        ask = f"Task: {self.goal}\n\nProposals:\n{proposals_text[:3000]}\n\nScore them."
        messages = [
            {
                "role": "system",
                "content": judge.persona
                + '\nYou score each proposal 0-10. Return ONLY JSON: {"scores": {"<member>": 0-10}, "winner": "<member>", "reason": "..."}',
            },
            {"role": "user", "content": ask},
        ]
        try:
            resp = self._call(judge, messages)
            parsed = self._parse_vote_json(resp.content or "")
            if parsed:
                self.votes = [
                    {
                        "judge": judge.name,
                        "scores": parsed["scores"],
                        "winner": parsed["winner"],
                        "reason": parsed["reason"][:400],
                    }
                ]
                self._add_turn(judge.name, json.dumps(parsed)[:800], round_num=99, extra={"model": judge.model})
                logger.info(f"[👤 {judge.name}] winner={parsed['winner']} scores={parsed['scores']}")
                return
        except Exception as e:
            logger.error(f"[⚖️ Counsel] Judge failed ({e}) - skipping formal vote")

    def _parse_vote_json(self, content: str) -> dict | None:
        import re

        text = content.strip()
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
        try:
            data = json.loads(text)
        except Exception:
            m = re.search(r"\{.*\}", text, re.S)
            if not m:
                return None
            try:
                data = json.loads(m.group(0))
            except Exception:
                return None
        if not isinstance(data, dict) or not isinstance(data.get("scores"), dict):
            return None
        winner = data.get("winner")
        if winner not in self.proposal_texts:
            winner = (
                max(data["scores"], key=lambda k: data["scores"].get(k, 0)) if data["scores"] else next(iter(self.proposal_texts))
            )
        return {"scores": data["scores"], "winner": winner, "reason": str(data.get("reason", ""))}

    def winner_proposal(self) -> str:
        if self.votes and self.votes[0].get("winner") in self.proposal_texts:
            return self.proposal_texts[self.votes[0]["winner"]]
        # No formal vote -> majority text pick: longest concrete proposal
        if self.proposal_texts:
            return max(self.proposal_texts.values(), key=lambda c: len(c))
        return self.goal

    def finalize_plan(self):
        """Chair turns the winning proposal into a structured Plan."""
        chair = next((m for m in self.members if m.role == "chair"), self.members[0] if self.members else None)
        winner_text = self.winner_proposal()
        plan = None
        if chair:
            messages = [
                {
                    "role": "system",
                    "content": (
                        "You are the Chair of the Rover Council. Produce the final council plan.\n"
                        'Return ONLY JSON: {"steps": [{"goal": "...", "action": "concrete action", "verify": "how to check"}]}\n'
                        "3-6 steps, concrete and tool-friendly. No markdown."
                    ),
                },
                {
                    "role": "user",
                    "content": f"Task: {self.goal}\n\nWinning proposal:\n{winner_text[:2000]}\n\nVotes: {json.dumps(self.votes)[:400]}\n\nFinal plan JSON:",
                },
            ]
            try:
                resp = self._call(chair, messages)
                from ..reasoning.scaffold import PlanBuilder

                steps = PlanBuilder._parse_steps(resp.content or "", limit=None if _full_access() else 8)
                if steps:
                    plan = Plan(
                        goal=self.goal, steps=steps, strategy="council", difficulty=self.difficulty, session_id=self.session_id
                    )
            except Exception as e:
                logger.error(f"[⚖️ Counsel] Chair plan parse failed ({e}) - fallback")
        if plan is None:
            # Fallback: bullets of the winning proposal become steps
            plan = self._fallback_plan(winner_text)
        plan.status = "active"
        self.plan = plan
        path = plan.save(config.resolve_path(f"{COUNCIL_DIR}/plans/{self.session_id}.json"))
        logger.info(f"\n[📋 Counsel] Plan saved to {path}")
        logger.info(plan.to_prompt())
        self._add_turn("chair", plan.to_prompt(), round_num=98, extra={"plan": True})

    def _fallback_plan(self, winner_text: str) -> Plan:
        import re

        bullets = [
            re.sub(r"^\s*(\d+[\.\):]|[-*])\s+", "", ln).strip()
            for ln in winner_text.splitlines()
            if re.match(r"^\s*(\d+[\.\):]|[-*])\s+", ln)
        ]
        from ..reasoning.scaffold import PlanBuilder

        steps = None
        if len(bullets) >= 2:
            steps = [PlanStep(goal=b[:200], action="investigate") for b in bullets[:6]]
        else:
            parts = re.split(r"(?<=[.!?])\s+|\band then\b|\bthen\b|;", winner_text)
            parts = [p.strip() for p in parts if p and len(p.strip()) > 15]
            if len(parts) >= 2:
                steps = [PlanStep(goal=p[:200], action="investigate") for p in parts[:6]]
        if steps is None:
            # Winning text too thin (e.g. degenerate model stub) -> plan from the goal
            steps = PlanBuilder._heuristic_steps(self.goal)
        return Plan(goal=self.goal, steps=steps, strategy="council", difficulty=self.difficulty, session_id=self.session_id)

    # ---------------------------------------------------------------- execute

    def execute(self):
        if not self.plan or not self.plan.steps:
            logger.warning("[⚖️ Counsel] No plan steps to execute")
            return
        executor = next((m for m in self.members if m.role in ("chair", "synthesizer")), self.members[0])
        logger.info(f"\n[⚙️ Counsel] Executing {len(self.plan.steps)} plan steps (executor: {executor.name})")
        self._track(f"Executing {len(self.plan.steps)} steps")

        from ..tool_registry import tool_registry

        tool_registry.load()
        all_tools = tool_registry.get_definitions(allowed={"all"})
        failures = 0
        replans = 0
        reconvene_threshold = int(self.rules.get("reconvene_on_failures", 2))
        max_replans = int(self.rules.get("max_replans", 2))
        tool_rounds_cap = int(self.budget_doc.get("execution_tool_rounds_per_step", 3))
        if _full_access():
            # Full access keeps executing past the small constitution defaults,
            # but the caps stay finite: 1000 of each let one turn loop for 10+
            # minutes on step 1. ROVER_COUNSEL_* below can raise or lower them.
            max_replans = _FULL_ACCESS_MAX_REPLANS
            tool_rounds_cap = _FULL_ACCESS_TOOL_ROUNDS
        try:
            configured_replans = int(getattr(config, "counsel_max_replans", 0) or 0)
            configured_rounds = int(getattr(config, "counsel_tool_rounds", 0) or 0)
        except (TypeError, ValueError):
            configured_replans = configured_rounds = 0
        if configured_replans > 0:
            max_replans = configured_replans
        if configured_rounds > 0:
            tool_rounds_cap = configured_rounds
        self._emit(
            "council_progress",
            {
                "message": f"executing {len(self.plan.steps)} steps",
                "phase": "execute",
                "max_replans": max_replans,
                "tool_rounds": tool_rounds_cap,
                "steps_total": len(self.plan.steps),
                "elapsed_ms": self._elapsed_ms(),
            },
        )

        cut_short = False
        for idx, step in enumerate(self.plan.steps):
            if self._out_of_time():
                # Remember it here: `_mini_reconvene` can rebind `plan.steps`, so
                # comparing the executed count to the plan's length afterwards
                # would call a cut-short plan done.
                cut_short = True
                break
            step.status = "active"
            # Per-step tool selection. The full catalog is ~18.3K tokens and this
            # call happens once per step *per tool round*, so sending everything
            # multiplies fast. `expand_tools` recovers a wrong guess mid-step.
            tools = select_tools(all_tools, f"{step.goal} {step.action}")
            messages = [
                {
                    "role": "system",
                    "content": (
                        f"You are the Rover council executor ({executor.persona[:120]}).\n"
                        "Execute this ONE plan step using tools if needed. When the step is done, "
                        "state DONE followed by the result. Be concrete and cite what you actually obtained."
                    ),
                },
                {
                    "role": "user",
                    "content": f"Plan step {idx + 1}/{len(self.plan.steps)}:\nGoal: {step.goal}\nAction: {step.action}\nVerify: {step.verify or 'n/a'}",
                },
            ]
            observations = []
            step_failed = False
            step_tool_failed = False
            self._emit(
                "council_progress",
                {
                    "message": f"step {idx + 1} of {len(self.plan.steps)}: {step.goal}"[:300],
                    "phase": "step",
                    "step": idx + 1,
                    "steps_total": len(self.plan.steps),
                    "rounds_cap": tool_rounds_cap,
                    "elapsed_ms": self._elapsed_ms(),
                },
            )
            for _round in range(tool_rounds_cap):
                if self._out_of_time():
                    cut_short = True
                    break
                try:
                    # Tool observations append to this list every round; the
                    # harness is what keeps the loop inside the token budget.
                    resp = self._chat(executor, messages, step.goal, tools=tools)
                except Exception as e:
                    observations.append(f"executor error: {e}")
                    step_failed = True
                    break
                if not resp.tool_calls:
                    break
                for tc in resp.tool_calls:
                    if self._out_of_time():
                        # Stopped between calls of the same response.
                        cut_short = True
                        break
                    tname = tc.get("name")
                    targs = tc.get("arguments") or {}
                    if isinstance(targs, str):
                        try:
                            targs = json.loads(targs)
                        except Exception:
                            targs = {}
                    tool_failed = False
                    try:
                        logger.info(f"[⚙️ {tname}({json.dumps(targs)[:120]})]")
                        if tname == EXPAND_TOOL_NAME:
                            # The subset missed something this step needs. Widen
                            # for the remaining rounds of this step.
                            tools = list(all_tools)
                            observations.append(f"tool {tname} -> full tool catalog now available")
                            messages.append(
                                {"role": "user", "content": "Full tool catalog is now available. Call the tool you needed."}
                            )
                            continue
                        # §5 canonical path: execute through the ToolGateway so policy,
                        # audit and tracing stay centralized.
                        from ..tools import gateway_result_dict, get_tool_gateway

                        cres = get_tool_gateway().execute(tname, targs, actor="counsel")
                        result = gateway_result_dict(cres)
                        text = json.dumps(result, default=str, ensure_ascii=False)[:600]
                        tool_failed = not bool(getattr(cres, "ok", True))
                        if tool_failed:
                            step_tool_failed = True
                    except Exception as e:
                        result = {"error": str(e)}
                        text = f"error: {e}"
                        failures += 1
                        tool_failed = True
                        step_tool_failed = True
                    # Lessons loop (Phase 3): only a failed tool call becomes a
                    # lesson; the words "error"/"failed" inside successful
                    # output are not a failure.
                    try:
                        if tool_failed:
                            from ..reasoning.lessons import lessons_store

                            lessons_store.distill_tool_failure(
                                tname, text[:160], args=targs, task=f"{self.goal} {step.goal}"
                            )
                    except Exception:
                        pass
                    observations.append(f"tool {tname} -> {text}")
                    step.evidence.append(f"{tname}: {text[:150]}")
                    messages.append({"role": "user", "content": f"Tool {tname} returned: {text}"})

            if not cut_short and (bool(getattr(self, "timed_out", False)) or self._caller_cancelled()):
                # Budget spent or cancel pressed during the last call/round.
                # Reads the flags already recorded by _chat instead of calling
                # _out_of_time() again, so the per-step poll count is unchanged.
                cut_short = True

            if cut_short:
                # Budget spent or caller cancelled inside the tool loop: the
                # step did not finish, so it is neither done nor failed and the
                # plan stops here instead of starting the next step.
                self._emit(
                    "council_progress",
                    {
                        "message": f"stopped at step {idx + 1} of {len(self.plan.steps)}",
                        "phase": "cut_short",
                        "step": idx + 1,
                        "steps_total": len(self.plan.steps),
                        "elapsed_ms": self._elapsed_ms(),
                    },
                )
                break

            result_text = observations[-1][:800] if observations else "no tools used"
            # A step fails on an executor error or a tool call that actually
            # failed (structured flag), not on the words "error"/"failed"
            # appearing inside successful output.
            if step_failed or step_tool_failed:
                step.status = "failed"
                failures += 1
                self.step_results.append({"step": idx + 1, "goal": step.goal, "status": "failed", "evidence": step.evidence})
            else:
                step.status = "done"
                self.step_results.append({"step": idx + 1, "goal": step.goal, "status": "done", "evidence": step.evidence})
            self._add_turn("executor", f"Step {idx + 1} [{step.status}]: {result_text}", round_num=97, extra={"step": idx + 1})

            # Mini-reconvene: too many failures -> Chair+Critic replan remaining steps
            if failures >= reconvene_threshold and replans < max_replans and idx + 1 < len(self.plan.steps):
                replans += 1
                self.replanned = True
                logger.error(f"[⚖️ Counsel] {failures} failures -> mini-reconvene #{replans} to replan remaining steps")
                self._mini_reconvene(idx + 1, executor)

        self.plan.status = "partial" if cut_short else ("done" if failures == 0 else "done_with_failures")
        self._track(f"Execution finished: {len(self.step_results)} steps, {failures} failures")

    def _mini_reconvene(self, from_step: int, executor: CounselMember):
        chair = next((m for m in self.members if m.role == "chair"), executor)
        critic = next((m for m in self.members if m.role == "critic"), None)
        remaining = "\n".join(f"{i + 1}. {s.goal}" for i, s in enumerate(self.plan.steps[from_step:], start=from_step))
        prompt = (
            f"Task: {self.goal}\n\nSteps {from_step + 1}.. of the plan are failing.\nRemaining steps:\n{remaining}\n\n"
            'Propose revised remaining steps: return ONLY JSON {"steps": [{"goal": "...", "action": "...", "verify": "..."}]}'
        )
        for member in [chair, critic] if critic else [chair]:
            if not member:
                continue
            if self._out_of_time():
                return
            try:
                resp = self._call(
                    member,
                    [
                        {
                            "role": "system",
                            "content": member.persona
                            + "\nYou are replanning failed council steps. Be pragmatic; prefer simpler actions and fallback tools.",
                        },
                        {"role": "user", "content": prompt},
                    ],
                )
                from ..reasoning.scaffold import PlanBuilder

                steps = PlanBuilder._parse_steps(resp.content or "", limit=None if _full_access() else 8)
                if steps:
                    new_steps = list(self.plan.steps[:from_step]) + steps
                    # Full access keeps every revised step; normal mode stays bounded.
                    self.plan.steps = new_steps if _full_access() else new_steps[:8]
                    self._add_turn(member.name, f"REPLAN: {json.dumps([s.to_dict() for s in steps])[:600]}", round_num=96)
                    logger.info(f"[⚖️ Counsel] Replanned by {member.name}: {len(steps)} new steps")
                    return
            except Exception as e:
                logger.error(f"[⚖️ Counsel] mini-reconvene failed ({e})")

    # ---------------------------------------------------------------- final answer

    def _answer_is_plan_only(self, text: str) -> bool:
        """A plan/proposal or an "I cannot access your PC" refusal is not an answer."""
        try:
            from ..result_first import asks_for_how, claims_no_access, looks_like_plan_only

            if claims_no_access(text):
                return True
            return looks_like_plan_only(text) and not asks_for_how(self.goal)
        except Exception:
            return False

    def _evidence_answer(self) -> str:
        """A results-only answer built from what the executed steps actually returned."""
        done = [r for r in self.step_results if r.get("status") == "done" and r.get("evidence")]
        failed = [r for r in self.step_results if r.get("status") != "done"]
        lines: list[str] = []
        if done:
            lines.append("What I found:")
            for r in done:
                for item in (r.get("evidence") or [])[:2]:
                    lines.append(f"- {str(item)[:300]}")
            if failed:
                lines.append("Could not determine: " + "; ".join(str(r.get("goal") or "")[:120] for r in failed[:3]))
        else:
            detail = ""
            if failed:
                last = ": ".join(
                    f"{str(r.get('goal') or '')[:100]} ({str((r.get('evidence') or ['no evidence'])[-1])[:140]})"
                    for r in failed[:3]
                )
                detail = " What failed: " + last
            lines.append("I could not obtain a verified result for this yet." + detail)
        return "\n".join(lines).strip()

    def synthesize(self):
        synth = next((m for m in self.members if m.role == "synthesizer"), self.members[0] if self.members else None)
        plan_text = self.plan.to_prompt() if self.plan else "(no plan)"
        results_text = (
            "\n".join(
                f"Step {r['step']} [{r['status']}]: {'; '.join(r['evidence'][:3]) or 'no evidence'}" for r in self.step_results
            )
            or "(no execution)"
        )
        try:
            from ..result_first import asks_for_how

            how_to = asks_for_how(self.goal)
        except Exception:
            how_to = False
        if how_to:
            answer_mode = (
                "Answer with the explanation/steps the person asked for, grounded in the execution results. "
                "Be complete and clear, no filler."
            )
        else:
            answer_mode = (
                "Answer the person's task with what was actually found or done — concrete findings, paths, "
                "names, numbers from the execution results. Do NOT return a plan, a proposal, or a list of "
                "steps to try: the person asked for the result, not instructions. If evidence is missing, "
                "say what could not be determined and why; never invent. Be complete and clear, no filler."
            )
        if synth and not self._out_of_time():
            # Results only: including the plan here is what made the synthesizer
            # echo "PROPOSAL: 1. Use ls ..." back as the final answer.
            messages = [
                {
                    "role": "system",
                    "content": synth.persona + "\n" + answer_mode,
                },
                {
                    "role": "user",
                    "content": f"Task: {self.goal}\n\nExecution results (the only facts you may cite):\n{results_text[:4000]}\n\nFinal answer:",
                },
            ]
            try:
                resp = self._turn(synth, messages, f"Task: {self.goal}\n\nProduce the final answer.")
                candidate = (resp.content or "").strip()
                if candidate and not self._answer_is_plan_only(candidate):
                    self.final_answer = candidate
            except Exception as e:
                # A cancel that lands mid-synthesis is not a council error.
                if not getattr(self, "_cancelled", False):
                    self.errors.append(str(e))
        if not self.final_answer:
            if how_to:
                self.final_answer = f"Council plan:\n{plan_text}\n\nExecution:\n{results_text}"
            else:
                self.final_answer = self._evidence_answer()
        # Preserve minority dissents / critical objections if raised during deliberations
        objections = [
            t["content"].strip()
            for t in self.transcript
            if "critic" in t.get("agent", "").lower() and "OBJECTION:" in t.get("content", "")
        ]
        if objections and "risk" not in self.final_answer.lower() and "objection" not in self.final_answer.lower():
            summary_obs = "\n".join(f"- {o[:180]}" for o in objections[:2])
            self.final_answer += f"\n\n### ⚠️ Risks & Objections Considered:\n{summary_obs}"

        self._add_turn("synthesizer", self.final_answer, round_num=95)
        logger.info(f"\n[✅ Counsel] Final answer ({len(self.final_answer)} chars)")

    # ---------------------------------------------------------------- persistence

    def save(self):
        base = config.resolve_path(COUNCIL_DIR)
        sessions_dir = base / "sessions"
        transcripts_dir = base / "transcripts"
        for d in (sessions_dir, transcripts_dir):
            d.mkdir(parents=True, exist_ok=True)
        (sessions_dir / f"{self.session_id}.json").write_text(json.dumps(self.summary(), indent=2), encoding="utf-8")
        with open(transcripts_dir / f"{self.session_id}.jsonl", "w", encoding="utf-8") as f:
            for t in self.transcript:
                f.write(json.dumps(t) + "\n")
        try:
            memory.add_session_message(self.session_id, "user", self.goal, metadata={"kind": "council"})
            memory.add_session_message(self.session_id, "assistant", self.final_answer[:2000], metadata={"kind": "council"})
        except Exception:
            pass
        self._track_done(self.final_answer)

    def summary(self) -> dict:
        return {
            "session_id": self.session_id,
            "goal": self.goal,
            "difficulty": self.difficulty,
            "max_members": self.max_members,
            "max_rounds": self.max_rounds,
            "members": [{"name": m.name, "role": m.role, "model": m.model} for m in self.members],
            "skipped_members": list(self.skipped),
            "refused": self.refused,
            "reassigned": self.reassigned,
            "proposals": {k: v[:400] for k, v in self.proposal_texts.items()},
            "votes": self.votes,
            "plan": self.plan.to_dict() if self.plan else None,
            "step_results": self.step_results,
            "replanned": self.replanned,
            "timed_out": self.timed_out,
            "cancelled": bool(self._cancelled),
            "final_answer": self.final_answer[:4000],
            "transcript_turns": len(self.transcript),
            "errors": self.errors,
            "usage": dict(getattr(self, "_usage", None) or {}),
            "model_calls": int(getattr(self, "_model_calls", 0) or 0),
            "timestamp": datetime.now().isoformat(),
        }

    def _maybe_review(self, summary: dict):
        """Meta-Counsel reviews the session and proposes self-upgrades (Phase 2)."""
        if not config.counsel_auto_review:
            return
        try:
            from .meta import meta_counsel

            def review():
                try:
                    meta_counsel.review_session(summary)
                except Exception as e:
                    logger.error(f"[🕯️ Meta-Counsel] review failed: {e}")

            threading.Thread(target=review, daemon=True).start()
        except Exception:
            pass
