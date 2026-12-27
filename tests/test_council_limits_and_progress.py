"""Council execution caps, cooperative cancel and run-stream progress.

Under full access the council used to lift its plan-execution caps to 1000
replans and 1000 tool rounds per step with no deadline; a difficulty-4 turn
then ran 79 member calls on step 1 for 10+ minutes. These tests pin the finite
full-access defaults, the ROVER_COUNSEL_* overrides, the constitution caps in
normal mode, cancel between member calls, the optional full-access deadline
and the council_* events the Room shows while the council works.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from core.config import config
from core.counsel import council as council_mod
from core.counsel.council import CouncilSession
from core.reasoning.scaffold import Plan, PlanStep
from core.tool_registry import tool_registry
from core.tool_select import EXPAND_TOOL_NAME

GOAL = "explain why async helps IO"


def _full_access(monkeypatch, value: bool = True):
    monkeypatch.setattr(config, "full_access", value, raising=False)


def _reset_counsel(monkeypatch, *, replans: int = 0, rounds: int = 0, timeout: float = 0.0):
    monkeypatch.setattr(config, "counsel_max_replans", replans, raising=False)
    monkeypatch.setattr(config, "counsel_tool_rounds", rounds, raising=False)
    monkeypatch.setattr(config, "counsel_full_access_timeout", timeout, raising=False)


def _session(**kw):
    kw.setdefault("model", "mock/mock")
    kw.setdefault("difficulty", 4)
    kw.setdefault("max_members", 1)
    kw.setdefault("max_rounds", 1)
    kw.setdefault("execute", False)
    return CouncilSession(GOAL, **kw)


def _wire_executor(session, monkeypatch, *, on_call=None):
    """Fake the executor's model: every call asks for the tool expander.

    `execute()` keeps looping while a response carries tool calls, so a fake
    that always returns the expander drives the loop to its cap without
    running any real tool.
    """
    member = SimpleNamespace(name="chair", role="chair", model="mock/mock", persona="p", llm=lambda: None)
    session.members = [member]
    session.debaters = [member]
    session.plan = Plan(
        goal=GOAL,
        steps=[PlanStep(goal="first"), PlanStep(goal="second")],
        strategy="council",
        session_id=session.session_id,
    )
    monkeypatch.setattr(tool_registry, "load", lambda *a, **k: None)
    monkeypatch.setattr(tool_registry, "get_definitions", lambda *a, **k: [])
    calls = []

    def fake_chat(member_, messages, user_text="", *, strict=False, tools=None):
        calls.append({"goal": user_text, "tools": tools})
        if on_call is not None:
            on_call(len(calls))
        return SimpleNamespace(
            content="DONE: looked",
            tool_calls=[{"name": EXPAND_TOOL_NAME, "arguments": {}}],
            model="mock/mock",
        )

    monkeypatch.setattr(session, "_chat", fake_chat)
    return calls


def test_full_access_tool_rounds_are_finite_by_default(monkeypatch):
    _full_access(monkeypatch, True)
    _reset_counsel(monkeypatch)
    session = _session()
    calls = _wire_executor(session, monkeypatch)

    session.execute()

    rounds = council_mod._FULL_ACCESS_TOOL_ROUNDS
    assert rounds == 8
    assert len(calls) == 2 * rounds
    assert session.plan.status == "done"
    assert [r["status"] for r in session.step_results] == ["done", "done"]


def test_config_overrides_the_council_caps_in_full_access(monkeypatch):
    _full_access(monkeypatch, True)
    _reset_counsel(monkeypatch, replans=3, rounds=2)
    events = []
    session = _session(on_event=lambda t, d: events.append((t, d)))
    calls = _wire_executor(session, monkeypatch)

    session.execute()

    assert len(calls) == 2 * 2
    execute_events = [d for t, d in events if t == "council_progress" and d.get("phase") == "execute"]
    assert len(execute_events) == 1
    assert execute_events[0]["tool_rounds"] == 2
    assert execute_events[0]["max_replans"] == 3

    # ROVER_COUNSEL_TOOL_ROUNDS alone raises the rounds and keeps the built-in replan cap.
    _reset_counsel(monkeypatch, replans=0, rounds=5)
    events2 = []
    session2 = _session(on_event=lambda t, d: events2.append((t, d)))
    calls2 = _wire_executor(session2, monkeypatch)
    session2.execute()
    assert len(calls2) == 2 * 5
    execute2 = [d for t, d in events2 if t == "council_progress" and d.get("phase") == "execute"]
    assert execute2[0]["max_replans"] == council_mod._FULL_ACCESS_MAX_REPLANS


def test_normal_mode_keeps_the_constitution_caps(monkeypatch):
    _full_access(monkeypatch, False)
    _reset_counsel(monkeypatch)
    events = []
    session = _session(on_event=lambda t, d: events.append((t, d)))
    session.rules = {"max_replans": 2, "reconvene_on_failures": 2}
    session.budget_doc = {"execution_tool_rounds_per_step": 3}
    calls = _wire_executor(session, monkeypatch)

    session.execute()

    assert len(calls) == 2 * 3
    execute_events = [d for t, d in events if t == "council_progress" and d.get("phase") == "execute"]
    assert execute_events[0]["tool_rounds"] == 3
    assert execute_events[0]["max_replans"] == 2


def test_cancel_stops_execution_between_calls(monkeypatch):
    _full_access(monkeypatch, True)
    _reset_counsel(monkeypatch)
    state = {"cancel": False}
    events = []
    session = _session(
        on_event=lambda t, d: events.append((t, d)),
        should_cancel=lambda: state["cancel"],
    )
    calls = _wire_executor(session, monkeypatch, on_call=lambda n: state.__setitem__("cancel", n >= 2))

    session.execute()

    assert len(calls) == 2, "the council must not start another call once cancelled"
    assert session.plan.status == "partial"
    assert session.step_results == []
    assert session.summary()["cancelled"] is True
    assert any(t == "council_progress" and d.get("phase") == "cut_short" for t, d in events)
    assert any(t == "council_progress" and d.get("message") == "cancelled" for t, d in events)


def test_full_access_deadline_is_open_by_default_and_can_be_bounded(monkeypatch):
    _full_access(monkeypatch, True)
    _reset_counsel(monkeypatch, timeout=0.0)
    open_session = _session()
    assert open_session.deadline is None
    assert open_session.timeout_seconds == float("inf")

    _reset_counsel(monkeypatch, timeout=45.0)
    bounded = _session()
    assert bounded.timeout_seconds == 45.0
    assert bounded.deadline is not None
    assert 0 < bounded._remaining() <= 45.0


def test_council_progress_events_are_emitted_on_the_run_stream(monkeypatch):
    _full_access(monkeypatch, True)
    _reset_counsel(monkeypatch)
    events = []
    session = _session(on_event=lambda t, d: events.append((t, d)))

    session._track("Deliberation round 2/3")
    session._add_turn("critic", "OBJECTION: x", round_num=2, extra={"model": "mock/mock"})
    session._emit_finished()

    assert [t for t, _ in events] == ["council_progress", "council_turn", "council_finished"]
    for _, d in events:
        assert d["session_id"] == session.session_id
        assert d["council"] is True
    progress = events[0][1]
    assert progress["message"] == "Deliberation round 2/3"
    assert progress["steps_done"] == 0 and progress["steps_total"] == 0
    turn = events[1][1]
    assert turn["agent"] == "critic" and turn["round"] == 2 and turn["model"] == "mock/mock"
    finished = events[2][1]
    assert finished["cancelled"] is False and finished["timed_out"] is False
    assert finished["steps_done"] == 0 and finished["steps_total"] == 0
    assert finished["elapsed_ms"] >= 0


def test_run_events_are_json_safe_when_the_full_access_budget_is_open(monkeypatch):
    _full_access(monkeypatch, True)
    _reset_counsel(monkeypatch)
    events = []
    session = _session(on_event=lambda t, d: events.append((t, d)))
    monkeypatch.setattr(session, "convene", lambda *a, **k: setattr(session, "refused", True))
    monkeypatch.setattr(session, "save", lambda: None)

    result = session.run()

    assert result["refused"] is True
    assert [t for t, _ in events] == ["council_started", "council_finished"]
    started = events[0][1]
    assert started["timeout_seconds"] is None, "an unbounded budget must not be sent as Infinity"
    assert started["goal"] == GOAL
    for _, d in events:
        json.dumps(d, allow_nan=False)


def test_a_broken_event_sink_never_breaks_the_council(monkeypatch):
    _full_access(monkeypatch, True)
    _reset_counsel(monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("stream closed")

    session = _session(on_event=boom)
    session._track("working")
    session._add_turn("critic", "OBJECTION: x", round_num=1)
    session._emit_finished()
    assert any(t["agent"] == "critic" for t in session.transcript)


def test_a_pre_cancelled_session_skips_proposals_and_synthesis_calls(monkeypatch):
    _full_access(monkeypatch, True)
    _reset_counsel(monkeypatch)
    events = []
    session = _session(on_event=lambda t, d: events.append((t, d)), should_cancel=lambda: True)
    member = SimpleNamespace(name="chair", role="chair", model="mock/mock", persona="p", llm=lambda: None)

    def fake_convene():
        session.members = [member]
        session.debaters = [member]

    monkeypatch.setattr(session, "convene", fake_convene)
    monkeypatch.setattr(session, "save", lambda: None)
    calls = []
    monkeypatch.setattr(session, "_chat", lambda *a, **k: calls.append(a) or SimpleNamespace(content="x", tool_calls=[]))

    result = session.run()

    assert calls == [], "a cancelled council must not call a model"
    assert result["cancelled"] is True
    assert result["final_answer"]
    finished = [d for t, d in events if t == "council_finished"]
    assert len(finished) == 1 and finished[0]["cancelled"] is True


def test_chat_wait_stops_promptly_when_cancelled_mid_call(monkeypatch):
    _full_access(monkeypatch, True)
    _reset_counsel(monkeypatch)
    session = _session(should_cancel=lambda: True)
    member = SimpleNamespace(name="chair", role="chair", model="mock/mock", persona="p")

    class _SlowLLM:
        def chat(self, messages, tools=None):
            time.sleep(2.0)
            return SimpleNamespace(content="late", tool_calls=[])

    monkeypatch.setattr(session, "_member_llm", lambda m: _SlowLLM())
    monkeypatch.setattr(session, "_govern", lambda member, messages, user_text="": messages)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        session._chat(member, [{"role": "user", "content": "hi"}], "hi")
    elapsed = time.monotonic() - started

    assert elapsed < 1.5, f"cancel must interrupt the wait, took {elapsed:.2f}s"
    assert session._cancelled is True
    assert session.timed_out is False


def test_cancel_stops_between_tool_calls_in_one_response(monkeypatch):
    import core.tools as tools_mod

    _full_access(monkeypatch, True)
    _reset_counsel(monkeypatch)
    state = {"cancel": False}
    session = _session(should_cancel=lambda: state["cancel"])
    member = SimpleNamespace(name="chair", role="chair", model="mock/mock", persona="p", llm=lambda: None)
    session.members = [member]
    session.debaters = [member]
    session.plan = Plan(goal=GOAL, steps=[PlanStep(goal="first")], strategy="council", session_id=session.session_id)
    monkeypatch.setattr(tool_registry, "load", lambda *a, **k: None)
    monkeypatch.setattr(tool_registry, "get_definitions", lambda *a, **k: [])
    executed = []

    class _Gateway:
        def execute(self, name, args, actor=""):
            executed.append(name)
            state["cancel"] = True  # the cancel lands while the first tool runs
            return {"ok": True}

    monkeypatch.setattr(tools_mod, "get_tool_gateway", lambda: _Gateway())
    monkeypatch.setattr(tools_mod, "gateway_result_dict", lambda res: res)
    calls = []

    def fake_chat(member_, messages, user_text="", *, strict=False, tools=None):
        calls.append(user_text)
        return SimpleNamespace(
            content="",
            tool_calls=[{"name": "alpha", "arguments": {}}, {"name": "beta", "arguments": {}}],
            model="mock/mock",
        )

    monkeypatch.setattr(session, "_chat", fake_chat)
    session.execute()

    assert calls == ["first"]
    assert executed == ["alpha"], "the second tool call in the same response must not run after cancel"
    assert session.plan.status == "partial"
    assert session.step_results == []


def test_council_finished_is_emitted_once(monkeypatch):
    _full_access(monkeypatch, True)
    _reset_counsel(monkeypatch)
    events = []
    session = _session(on_event=lambda t, d: events.append((t, d)))

    session._emit_finished()
    session._emit_finished()

    assert [t for t, _ in events] == ["council_finished"]


def test_council_usage_is_folded_and_reported(monkeypatch):
    _full_access(monkeypatch, True)
    _reset_counsel(monkeypatch)
    session = _session()
    member = SimpleNamespace(name="chair", role="chair", model="mock/mock", persona="p")
    responses = [
        SimpleNamespace(content="a", tool_calls=[], usage={"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}),
        SimpleNamespace(content="b", tool_calls=[], usage={"prompt_tokens": 50, "completion_tokens": 10}),
        SimpleNamespace(content="c", tool_calls=[], usage=None),
    ]

    class _LLM:
        def __init__(self):
            self.i = 0

        def chat(self, messages, tools=None):
            resp = responses[self.i]
            self.i += 1
            return resp

    llm = _LLM()
    monkeypatch.setattr(session, "_member_llm", lambda m: llm)
    monkeypatch.setattr(session, "_govern", lambda member, messages, user_text="": messages)

    for _ in range(3):
        session._chat(member, [{"role": "user", "content": "hi"}], "hi")

    assert session._model_calls == 3
    assert session._usage == {"prompt_tokens": 150, "completion_tokens": 30, "total_tokens": 180}
    summary = session.summary()
    assert summary["usage"] == {"prompt_tokens": 150, "completion_tokens": 30, "total_tokens": 180}
    assert summary["model_calls"] == 3


def _wire_single_tool_step(session, monkeypatch, gateway_result):
    """Fake the executor to call one tool (alpha) on step 1, then stop."""
    member = SimpleNamespace(name="chair", role="chair", model="mock/mock", persona="p", llm=lambda: None)
    session.members = [member]
    session.debaters = [member]
    session.plan = Plan(goal=GOAL, steps=[PlanStep(goal="first")], strategy="council", session_id=session.session_id)
    monkeypatch.setattr(tool_registry, "load", lambda *a, **k: None)
    monkeypatch.setattr(tool_registry, "get_definitions", lambda *a, **k: [])
    tool_calls = {"n": 0}

    class _Gateway:
        def execute(self, name, args, actor=""):
            return gateway_result

    import core.tools as tools_mod

    monkeypatch.setattr(tools_mod, "get_tool_gateway", lambda: _Gateway())
    rounds = {"n": 0}

    def fake_chat(member_, messages, user_text="", *, strict=False, tools=None):
        rounds["n"] += 1
        if rounds["n"] == 1:
            return SimpleNamespace(
                content="", tool_calls=[{"name": "alpha", "arguments": {}}], model="mock/mock"
            )
        return SimpleNamespace(content="DONE: looked", tool_calls=[], model="mock/mock")

    monkeypatch.setattr(session, "_chat", fake_chat)
    return tool_calls


def test_executor_success_quoting_error_is_not_a_failed_step_or_lesson(monkeypatch):
    from core.reasoning import lessons as lessons_mod

    _full_access(monkeypatch, True)
    _reset_counsel(monkeypatch)
    session = _session()
    ok_result = SimpleNamespace(ok=True, output={"ok": True, "note": "error handler fixed; 0 failed tests"})
    _wire_single_tool_step(session, monkeypatch, ok_result)
    distilled = []
    monkeypatch.setattr(
        lessons_mod.lessons_store,
        "distill_tool_failure",
        lambda *a, **k: distilled.append((a, k)),
        raising=False,
    )

    session.execute()

    assert [r["status"] for r in session.step_results] == ["done"]
    assert distilled == [], "successful output mentioning error/failed is not a lesson"


def test_executor_failed_tool_marks_step_failed_and_records_lesson(monkeypatch):
    from core.reasoning import lessons as lessons_mod

    _full_access(monkeypatch, True)
    _reset_counsel(monkeypatch)
    session = _session()
    bad_result = SimpleNamespace(
        ok=False, output=None, error_message="permission denied", error_code="PERMISSION_DENIED", evidence_refs=[], duration_ms=1
    )
    _wire_single_tool_step(session, monkeypatch, bad_result)
    distilled = []
    monkeypatch.setattr(
        lessons_mod.lessons_store,
        "distill_tool_failure",
        lambda *a, **k: distilled.append((a, k)),
        raising=False,
    )

    session.execute()

    assert [r["status"] for r in session.step_results] == ["failed"]
    assert len(distilled) == 1
    assert distilled[0][0][0] == "alpha"
