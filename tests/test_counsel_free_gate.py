"""The council only convenes voices that can answer for free right now.

A council is many model calls behind one question. Without a preflight, one
member on a dead provider, a spent allowance or a refused key is enough to turn
the whole turn into a long silence — and a member with no credential is how the
transport's fallback reaches whatever key the machine happens to carry.

Every test here is offline: the local probe, the ladder's verdicts, the
free-tier board and the member transport are all injected.
"""

from __future__ import annotations

import time

import pytest

from core import free_tier, ladder
from core.counsel import quota
from core.counsel.members import CounselMember


def _member(role="chair", name=None, model="mock/mock", api_key=""):
    return CounselMember(
        role=role,
        name=name or role,
        persona=f"You are the {role}.",
        model=model,
        api_key=api_key,
        provider=str(model).split("/", 1)[0],
    )


@pytest.fixture(autouse=True)
def _clean_gate(monkeypatch):
    """No test inherits the machine's keys, health marks or route."""
    monkeypatch.setattr(free_tier, "down_reason", lambda provider: "")
    monkeypatch.setattr(free_tier, "reset_health", lambda: free_tier._down.clear())
    free_tier.reset_health()
    free_tier.clear_notices()
    monkeypatch.setattr(ladder, "reason_for", lambda ref: "")
    monkeypatch.setattr(ladder, "credential_rejected", lambda provider, key: "")
    monkeypatch.setattr(ladder, "current_downgrade", lambda: {"active": False})
    monkeypatch.setattr(ladder, "plan", lambda *a, **k: [])
    yield
    free_tier.reset_health()


# ------------------------------------------------------------------ check


def test_mock_is_always_a_voice_and_is_never_queued():
    verdict = quota.check("mock/mock")
    assert verdict.available is True
    assert verdict.tier == "stub"


def test_local_requires_a_serving_runtime_and_a_pulled_model(monkeypatch):
    from core import brain

    monkeypatch.setattr(
        brain,
        "local_status",
        lambda force=False: {"ollama": {"installed": True, "serving": False, "models": []}},
    )
    down = quota.check("ollama/llama3.1:8b")
    assert down.available is False
    assert "not serving" in down.reason
    assert "ollama serve" in down.reason

    monkeypatch.setattr(
        brain,
        "local_status",
        lambda force=False: {"ollama": {"installed": True, "serving": True, "models": ["lfm2.5:8b"]}},
    )
    wrong = quota.check("ollama/llama3.1:8b")
    assert wrong.available is False
    assert "not pulled" in wrong.reason
    assert "ollama pull llama3.1:8b" in wrong.reason

    # A bare name matches the :latest tag Ollama serves it as.
    monkeypatch.setattr(
        brain,
        "local_status",
        lambda force=False: {"ollama": {"installed": True, "serving": True, "models": ["llama3.1:latest"]}},
    )
    assert quota.check("ollama/llama3.1").available is True


def test_keyless_is_skipped_when_marked_down_or_busy(monkeypatch):
    monkeypatch.setattr(free_tier, "down_reason", lambda provider: "402 free limit reached" if provider == "pollinations" else "")
    verdict = quota.check("pollinations/openai-fast")
    assert verdict.available is False
    assert "402 free limit reached" in verdict.reason

    monkeypatch.setattr(free_tier, "down_reason", lambda provider: "")
    monkeypatch.setattr(ladder, "reason_for", lambda ref: "was busy (429)")
    busy = quota.check("pollinations/openai-fast")
    assert busy.available is False
    assert "429" in busy.reason


def test_keyless_wait_is_bounded_and_the_preflight_does_not_spend_the_slot(monkeypatch):
    board = free_tier.Board(clock=lambda: 0.0)
    monkeypatch.setattr(free_tier, "board", board)
    fresh = quota.check("pollinations/openai-fast", max_wait=quota.DEFAULT_MAX_WAIT)
    assert fresh.available is True
    # Reading the board did not consume the token: the first real request goes now.
    assert board.reserve("pollinations", "openai-fast").waiting is False

    # The next request must wait 60s on this one-a-minute tier. The default wait
    # a voice may be told is 30s, so the member is skipped with the plain reason
    # instead of being queued.
    waits = []
    monkeypatch.setattr(time, "sleep", lambda seconds: waits.append(seconds))
    waited = quota.check("pollinations/openai-fast", max_wait=quota.DEFAULT_MAX_WAIT)
    assert waited.available is False
    assert "1 reply every 45 seconds" in waited.reason
    assert "longer than a council voice may wait" in waited.reason
    assert waits == [], "preflight must not sleep"

    # With a ceiling that covers the wait the voice is admitted and told how long.
    patient = quota.check("pollinations/openai-fast", max_wait=120)
    assert patient.available is True
    assert patient.wait_seconds == pytest.approx(60.0, abs=1.0)


def test_keyed_free_tier_needs_a_key_it_has_not_refused(monkeypatch):
    from core import key_sources

    monkeypatch.setattr(key_sources, "sources", lambda provider: [])
    missing = quota.check("groq/openai/gpt-oss-120b")
    assert missing.available is False
    assert "GROQ_API_KEY" in missing.reason

    monkeypatch.setattr(key_sources, "sources", lambda provider: [("k", "your environment")])
    assert quota.check("groq/openai/gpt-oss-120b").available is True

    monkeypatch.setattr(ladder, "credential_rejected", lambda provider, key: "401 invalid key")
    refused = quota.check("groq/openai/gpt-oss-120b")
    assert refused.available is False
    assert "refused the configured key" in refused.reason


def test_a_paid_provider_is_not_a_voice_unless_pinned(monkeypatch):
    from core import key_sources

    monkeypatch.setattr(key_sources, "sources", lambda provider: [("sk-paid", "your environment")])
    not_free = quota.check("openai/gpt-4o-mini")
    assert not_free.available is False
    assert "not a free tier" in not_free.reason
    # A caller who explicitly named the model gets it; the free-first rule is for
    # automatic member assignment, not a person's choice.
    assert quota.check("openai/gpt-4o-mini", pinned=True).available is True


def test_pooled_requires_a_key_and_honours_a_refusal(monkeypatch):
    from core import key_sources

    monkeypatch.setattr(key_sources, "sources", lambda provider: [])
    assert quota.check("pooled/pooled-model").available is False
    monkeypatch.setattr(key_sources, "sources", lambda provider: [("kp", "your environment")])
    assert quota.check("pooled/pooled-model").available is True
    monkeypatch.setattr(ladder, "credential_rejected", lambda provider, key: "401")
    assert quota.check("pooled/pooled-model").available is False


def test_a_configured_rung_that_failed_while_a_backup_answered_is_skipped(monkeypatch):
    failed = "pooled/pooled-model"
    monkeypatch.setattr(
        ladder,
        "current_downgrade",
        lambda: {
            "active": True,
            "failed": {"ref": failed, "plain": "did not answer"},
            "fix": "start the pooled gateway",
            "answering": {"ref": "pollinations/openai-fast"},
        },
    )
    verdict = quota.check(failed, key="kp")
    assert verdict.available is False
    assert "did not answer" in verdict.reason
    assert "start the pooled gateway" in verdict.reason


# ------------------------------------------------------------------ council


class _FakeLLM:
    """A transport that answers immediately and records what was asked."""

    def __init__(self, calls: list, reply: str = "one step"):
        self.calls = calls
        self.reply = reply
        self.request_timeout = 120

    def chat(self, messages, tools=None):
        self.calls.append(messages)

        class _Resp:
            content = self.reply
            tool_calls = []

        return _Resp()


def test_all_available_runs_the_whole_roster(monkeypatch):
    from core.counsel import council as council_mod
    from core.counsel.council import CouncilSession

    roster = [
        _member("chair", "chair", "groq/openai/gpt-120b", api_key="k"),
        _member("critic", "critic", "mock/mock"),
    ]
    monkeypatch.setattr(council_mod, "build_roster", lambda doc, max_members, model=None: list(roster))
    calls: list = []
    monkeypatch.setattr(CouncilSession, "_member_llm", lambda self, member: _FakeLLM(calls, "1. do the thing"))

    session = CouncilSession("Plan a two-step task.", difficulty=3, max_members=3, max_rounds=1, execute=False)
    summary = session.run()

    assert summary["refused"] is False
    assert [m["model"] for m in summary["members"]] == ["groq/openai/gpt-120b", "mock/mock"]
    assert summary["skipped_members"] == []
    assert calls, "available members must actually be called"
    assert summary["final_answer"]


def test_unavailable_members_are_skipped_with_a_plain_reason(monkeypatch):
    from core import brain
    from core.counsel import council as council_mod
    from core.counsel.council import CouncilSession

    monkeypatch.setattr(
        brain,
        "local_status",
        lambda force=False: {"ollama": {"installed": True, "serving": False, "models": []}},
    )
    monkeypatch.setattr(free_tier, "down_reason", lambda provider: "402 free limit reached" if provider == "pollinations" else "")
    roster = [
        _member("chair", "chair", "groq/openai/gpt-120b", api_key="k"),
        _member("researcher", "researcher", "pollinations/openai-fast"),
        _member("critic", "critic", "ollama/llama3.1:8b"),
    ]
    monkeypatch.setattr(council_mod, "build_roster", lambda doc, max_members, model=None: list(roster))
    calls: list = []
    monkeypatch.setattr(CouncilSession, "_member_llm", lambda self, member: _FakeLLM(calls, "1. do the thing"))

    session = CouncilSession("Plan a task.", difficulty=3, max_members=3, max_rounds=1, execute=False)
    summary = session.run()

    assert summary["refused"] is False
    assert [m["model"] for m in summary["members"]] == ["groq/openai/gpt-120b"]
    skipped = {row["model"]: row["reason"] for row in summary["skipped_members"]}
    assert set(skipped) == {"pollinations/openai-fast", "ollama/llama3.1:8b"}
    assert "402 free limit reached" in skipped["pollinations/openai-fast"]
    assert "not serving" in skipped["ollama/llama3.1:8b"]
    # The smaller council is named in the transcript, honestly.
    assert any("voice(s) skipped" in turn["content"] for turn in session.transcript)
    assert calls, "the available member must still run"
    # Every call went to the one model that was allowed.
    assert {m["model"] for m in summary["members"]} == {"groq/openai/gpt-120b"}


def test_no_voice_available_refuses_in_one_sentence_with_zero_calls(monkeypatch):
    from core import brain, key_sources
    from core.counsel import council as council_mod
    from core.counsel.council import CouncilSession

    monkeypatch.setattr(
        brain,
        "local_status",
        lambda force=False: {"ollama": {"installed": True, "serving": False, "models": []}},
    )
    monkeypatch.setattr(free_tier, "down_reason", lambda provider: "out of allowance" if provider == "pollinations" else "")
    monkeypatch.setattr(key_sources, "sources", lambda provider: [("sk", "your environment")] if provider == "openai" else [])
    monkeypatch.setattr(quota, "fallback_ref", lambda **kwargs: "")
    roster = [
        _member("chair", "chair", "pooled/pooled-model"),
        _member("critic", "critic", "ollama/llama3.1:8b"),
        _member("researcher", "researcher", "pollinations/openai-fast"),
        _member("synthesizer", "synthesizer", "openai/gpt-4o-mini"),
    ]
    monkeypatch.setattr(council_mod, "build_roster", lambda doc, max_members, model=None: list(roster))

    made = []

    def explode(self, member):
        made.append(member.model)
        raise AssertionError("a refused council must not build a member transport")

    monkeypatch.setattr(CouncilSession, "_member_llm", explode)

    session = CouncilSession("Plan a task.", difficulty=3, max_members=4, max_rounds=2, execute=True)
    started = time.monotonic()
    summary = session.run()
    elapsed = time.monotonic() - started

    assert elapsed < 2.0, f"refusal must be immediate, took {elapsed:.1f}s"
    assert made == [], "zero member calls on refusal"
    assert summary["refused"] is True
    assert summary["members"] == []
    assert summary["plan"] is None
    assert summary["step_results"] == []
    assert len(summary["skipped_members"]) == 4
    answer = summary["final_answer"]
    assert "did not run" in answer
    assert "free quota" in answer
    assert "Nothing was sent to a paid provider" in answer
    assert "out of allowance" in answer
    assert "not serving" in answer
    # The sentence caps its detail; the full list is in the summary.
    assert any("not a free tier" in row["reason"] for row in summary["skipped_members"])


def test_a_refused_session_does_not_sleep_or_call_even_when_convene_is_called_alone(monkeypatch):
    from core import key_sources
    from core.counsel import council as council_mod
    from core.counsel.council import CouncilSession

    monkeypatch.setattr(key_sources, "sources", lambda provider: [])
    monkeypatch.setattr(quota, "fallback_ref", lambda **kwargs: "")
    roster = [_member("chair", "chair", "openai/gpt-4o-mini")]
    monkeypatch.setattr(council_mod, "build_roster", lambda doc, max_members, model=None: list(roster))

    sleeps = []
    monkeypatch.setattr(time, "sleep", lambda seconds: sleeps.append(seconds))
    session = CouncilSession("Plan a task.", difficulty=3, max_members=2, max_rounds=1, execute=False)
    session.convene()
    assert session.refused is True
    assert session.members == []
    assert session.debaters == []
    assert sleeps == []


def test_unpinned_roster_with_nothing_usable_is_re_pointed_at_a_free_rung(monkeypatch):
    from core import key_sources
    from core.config import config
    from core.counsel import council as council_mod
    from core.counsel.council import CouncilSession

    monkeypatch.setattr(config, "model", "pooled/pooled-model")
    monkeypatch.setattr(quota, "fallback_ref", lambda **kwargs: "mock/mock")

    def fake_roster(doc, max_members, model=None):
        chosen = model or "openai/gpt-4o-mini"
        return [_member("chair", "chair", chosen)]

    monkeypatch.setattr(key_sources, "sources", lambda provider: [("sk", "your environment")])
    monkeypatch.setattr(council_mod, "build_roster", fake_roster)

    session = CouncilSession("Plan a task.", difficulty=3, max_members=2, max_rounds=1, execute=False)
    session.convene()
    assert session.refused is False
    assert session.reassigned == "mock/mock"
    assert [m.model for m in session.members] == ["mock/mock"]


def test_a_member_that_never_answers_is_abandoned_at_the_council_deadline(monkeypatch):
    """A stalled call (or a long free-tier queue inside the transport) cannot hold the turn."""
    from core.counsel.council import CouncilSession

    class _Stall:
        request_timeout = 120

        def chat(self, messages, tools=None):
            time.sleep(10)
            raise AssertionError("this reply is too late to matter")

    monkeypatch.setattr(CouncilSession, "_member_llm", lambda self, member: _Stall())
    session = CouncilSession(
        "Plan a two-step task.",
        model="mock/mock",
        difficulty=3,
        max_members=2,
        max_rounds=1,
        execute=False,
        timeout_seconds=0.5,
    )
    started = time.monotonic()
    summary = session.run()
    elapsed = time.monotonic() - started

    assert elapsed < 3.0, f"a 0.5s budget must not wait on a stalled member for {elapsed:.1f}s"
    assert summary["timed_out"] is True
    assert summary["final_answer"]
