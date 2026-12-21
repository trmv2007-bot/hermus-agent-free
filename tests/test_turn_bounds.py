"""Bounds on a turn: every path that used to wait forever now ends and says so.

Three measured hangs on this machine drove these (2026-11-27):

* a council member's model call blocked in ``requests`` while
  ``CouncilSession.proposals`` waited on ``as_completed`` with no deadline, so
  ``run()`` never returned;
* the inline ``POST /command`` awaited the whole turn with no deadline at all;
* ``RoverAgent._backend_available`` called Ollama "available" whenever the
  server answered, even for a model that was never pulled, so a mission spent
  minutes walking 404s instead of reporting the honest blocker.

Offline: every model here is a stub.
"""

from __future__ import annotations

import time

import pytest


# --------------------------------------------------------------- council budget
class _SlowLLM:
    """A member whose model never answers in time."""

    def __init__(self, delay: float = 2.0):
        self.delay = delay

    def chat(self, messages, tools=None):
        time.sleep(self.delay)

        class _Resp:
            content = "late"
            tool_calls = []

        return _Resp()


def test_council_budget_ends_a_session_whose_members_stall(monkeypatch):
    from core.counsel.council import CouncilSession

    session = CouncilSession(
        "Research the best free password manager and outline a migration plan.",
        model="mock/mock",
        difficulty=4,
        max_members=3,
        max_rounds=2,
        execute=False,
        timeout_seconds=0.6,
    )
    monkeypatch.setattr(CouncilSession, "_member_llm", lambda self, member: _SlowLLM())

    started = time.monotonic()
    summary = session.run()
    elapsed = time.monotonic() - started

    assert summary["timed_out"] is True, summary
    assert elapsed < 3.0, f"a 0.6s budget must not hold the turn for {elapsed:.1f}s"
    # It still owes the person an answer, made from what it has.
    assert summary["final_answer"]
    assert any("budget" in t["content"].lower() for t in session.transcript)


def test_council_member_calls_carry_the_remaining_budget():
    """A member call started late may not outlive the budget by a socket timeout."""
    from core.counsel.council import CouncilSession

    session = CouncilSession("Plan a two-step task.", model="mock/mock", difficulty=3, max_members=3, max_rounds=1, execute=False)
    session.convene()
    assert session.members
    member = session.members[0]

    llm = session._member_llm(member)
    assert 5 <= llm.request_timeout <= 120

    session.deadline = 0.0  # budget already spent
    assert session._member_llm(member).request_timeout == 5


def test_an_unpinned_council_still_discovers_fleet_members(monkeypatch):
    """Only a model the caller named may override discovery."""
    from core.counsel import members as members_mod
    from core.counsel.council import CouncilSession

    discovered = [{"provider": "groq", "model": "llama-3.3-70b", "key": "k", "base_url": "", "name": "groq"}]
    monkeypatch.setattr(members_mod, "_discover_workers", lambda: discovered)

    unpinned = CouncilSession("Plan a two-step task.", difficulty=3, max_members=3, max_rounds=1, execute=False)
    unpinned.convene()
    assert {m.model for m in unpinned.members} == {"groq/llama-3.3-70b"}

    pinned = CouncilSession("Plan a two-step task.", model="mock/mock", difficulty=3, max_members=3, max_rounds=1, execute=False)
    pinned.convene()
    assert {m.model for m in pinned.members} == {"mock/mock"}


def test_a_plan_cut_short_by_the_budget_is_not_reported_done():
    from core.counsel.council import CouncilSession
    from core.reasoning.scaffold import Plan, PlanStep

    session = CouncilSession("Plan a two-step task.", model="mock/mock", difficulty=3, max_members=3, max_rounds=1)
    session.convene()
    session.plan = Plan(
        goal=session.goal,
        steps=[PlanStep(goal="one", action="investigate"), PlanStep(goal="two", action="investigate")],
        strategy="council",
        difficulty=session.difficulty,
        session_id=session.session_id,
    )
    session.deadline = 0.0  # the clock is already spent when execution starts
    session.execute()

    assert session.plan.status == "partial"


def test_a_replanned_plan_cut_short_by_the_budget_is_not_done(monkeypatch):
    """A plan whose step list shrinks mid-run must still read as partial.

    `_mini_reconvene` rebinds `plan.steps`, so comparing the executed count to the
    list's length afterwards reports a cut-short plan as done.
    """
    from core.counsel.council import CouncilSession
    from core.reasoning.scaffold import Plan, PlanStep

    session = CouncilSession("Plan a task.", model="mock/mock", difficulty=3, max_members=3, max_rounds=1)
    session.convene()
    session.plan = Plan(
        goal=session.goal,
        steps=[PlanStep(goal=f"step {i}", action="investigate") for i in range(4)],
        strategy="council",
        difficulty=session.difficulty,
        session_id=session.session_id,
    )

    calls = {"n": 0}

    def out_of_time() -> bool:
        calls["n"] += 1
        if calls["n"] >= 3:
            session.plan.steps = session.plan.steps[:1]  # what a replan does
            return True
        return False

    monkeypatch.setattr(session, "_out_of_time", out_of_time)
    session.execute()

    assert len(session.step_results) >= len(session.plan.steps), "the loop must have run further than the shrunk list"
    assert session.plan.status == "partial"


def test_council_budget_does_not_shorten_a_healthy_session():
    from core.counsel.council import CouncilSession

    session = CouncilSession(
        "List two python libraries for web scraping.",
        model="mock/mock",
        difficulty=3,
        max_members=3,
        max_rounds=2,
        execute=False,
        timeout_seconds=60,
    )
    summary = session.run()
    assert summary["timed_out"] is False
    assert summary["final_answer"]


# ------------------------------------------------------------ inline /command
def test_inline_command_returns_an_explicit_timeout(monkeypatch):
    """A turn that outlives its budget answers 504 with a reason, not silence."""
    from starlette.testclient import TestClient

    import core.runtime as runtime
    from core.config import config
    from gateway.gateway import app

    def _never_returns(*a, **kw):
        time.sleep(3)
        return {"response": "too late"}

    monkeypatch.setattr(runtime, "execute", _never_returns)
    monkeypatch.setattr(config, "gateway_queue_timeout", 0.5)

    with TestClient(app) as client:
        resp = client.post("/command", json={"platform": "cli", "user_id": "bound", "text": "hello"})

    assert resp.status_code == 504, resp.text
    body = resp.json()
    assert body["timeout"] is True
    assert "budget" in body["error"]
    assert body["run_id"]

    # The thread cannot be killed, so the run's cooperative cancel flag must be
    # set: that is what stops the agent loop at its next step boundary.
    from core.run_events import run_bus

    assert run_bus.is_cancelled(body["run_id"]) is True


# ------------------------------------------------------- honest backend check
def test_ollama_serves_normalises_bare_names():
    from core.agent import _ollama_serves

    tags = {"llama3.1:latest", "lfm2.5:8b", "sparkllm/spark-x2.6-4b:q4_k_m"}
    assert _ollama_serves(tags, "llama3.1")
    assert _ollama_serves(tags, "Llama3.1:latest")
    assert _ollama_serves(tags, "lfm2.5:8b")
    assert _ollama_serves(tags, "SparkLLM/Spark-X2.6-4B:q4_k_m")
    # A namespace that was stripped, or a model never pulled, is not servable.
    assert not _ollama_serves(tags, "Spark-X2.6-4B:q4_k_m")
    assert not _ollama_serves(tags, "llama3.1:8b")


def test_backend_unavailable_when_the_model_was_never_pulled(monkeypatch):
    import requests

    from core import agent as agent_mod
    from core.config import config

    class _Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"models": [{"name": "lfm2.5:8b"}, {"name": "moondream:latest"}]}

    class _LLM:
        provider = "ollama"
        model_name = "llama3.1:8b"

    class _Agent:
        llm = _LLM()

    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp())
    monkeypatch.setattr(config, "ollama_base_url", "http://ollama.test")

    agent = _Agent()
    assert agent_mod.RoverAgent._backend_available(agent) is False
    # The refusal says which model is missing and how to fix it.
    assert "llama3.1:8b" in agent._backend_detail
    assert "ollama pull llama3.1:8b" in agent._backend_detail

    _LLM.model_name = "lfm2.5:8b"
    assert agent_mod.RoverAgent._backend_available(_Agent()) is True


def test_a_hosted_key_keeps_the_backend_usable_without_the_local_model(monkeypatch):
    """An unpulled local tag is only a dead end when there is nowhere else to go."""
    import requests

    from core import agent as agent_mod
    from core import multi_key

    class _Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"models": [{"name": "moondream:latest"}]}

    class _LLM:
        provider = "ollama"
        model_name = "llama3.1:8b"

    class _Agent:
        llm = _LLM()

    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp())
    monkeypatch.setattr(multi_key.multi_key_manager, "get_all_entries", lambda: [{"provider": "groq", "key": "gsk_test"}])
    monkeypatch.setattr(agent_mod, "discover_runtime_bundles", lambda **kw: [], raising=False)

    assert agent_mod.RoverAgent._backend_available(_Agent()) is True


def test_a_pooled_binding_without_a_pooled_key_is_not_a_backend(monkeypatch):
    """pooled/pooled-model with no key must not look reachable to a mission.

    The binding resolves even when no rung answered, so without this check a
    mission spent nine steps and two repairs and then reported
    repairs_exhausted instead of the honest "No model backend" blocker.
    """
    from core import agent as agent_mod
    from core import brain

    class _LLM:
        provider = "pooled"
        model_name = "pooled-model"

    class _Agent:
        llm = _LLM()

    monkeypatch.setattr(brain, "pooled_credential", lambda: ("", ""))
    assert agent_mod.RoverAgent._backend_available(_Agent()) is False

    monkeypatch.setattr(brain, "pooled_credential", lambda: ("kp_test", "your environment"))
    assert agent_mod.RoverAgent._backend_available(_Agent()) is True


def test_namespaced_model_names_survive_the_provider_split():
    from core.llm import FreeLLM

    namespaced = FreeLLM(model="SparkLLM/Spark-X2.6-4B:q4_k_m", provider="ollama")
    assert namespaced.model_name == "SparkLLM/Spark-X2.6-4B:q4_k_m"

    prefixed = FreeLLM(model="ollama/llama3.1:8b", provider="ollama")
    assert prefixed.model_name == "llama3.1:8b"


@pytest.mark.parametrize("requested", ["mock/mock"])
def test_council_honours_an_explicit_model(requested):
    """An explicit model is the caller's choice, not a suggestion."""
    from core.counsel.council import CouncilSession

    session = CouncilSession("Plan a two-step task.", model=requested, difficulty=3, max_members=3, max_rounds=1, execute=False)
    session.convene()
    assert session.members
    assert {m.model for m in session.members} == {requested}
