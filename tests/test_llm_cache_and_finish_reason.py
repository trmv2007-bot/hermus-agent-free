"""Cache-key collision, output-limit truncation and turn telemetry.

The reflexion reviser used to be handed the critic's cached text as its
"revised" answer, because the LLM cache key only looked at the last message's
first 200 characters, its count, the model and the key suffix. A reply that
the provider stopped at its output limit (finish_reason="length") was shown as
if it were complete. Both are pinned here, plus the turn telemetry that tells
the footer and the job result which model answered, how long it took, how
many tokens it spent and whether the answer was cut off.
"""

from __future__ import annotations

import json
import time

from core.agent import _blank_usage, _fold_usage, _truncation_note
from core.cache import make_llm_key
from core.llm import LLMResponse, _clone_llm_response, _from_compat
from core.openai_compat import _parse_chat_response


# ------------------------------------------------------------------ cache key


def test_cache_key_changes_with_the_system_prompt():
    critic = [
        {"role": "system", "content": "You are a strict quality critic."},
        {"role": "user", "content": "Task: x\n\nDraft answer:\n" + "A" * 400},
    ]
    reviser = [
        {"role": "system", "content": "You are a careful reviser."},
        {"role": "user", "content": "Task: x\n\nDraft answer:\n" + "A" * 400},
    ]
    assert make_llm_key("pooled", "pooled-model", critic) != make_llm_key("pooled", "pooled-model", reviser)


def test_cache_key_covers_body_beyond_the_first_200_characters():
    head = "T" * 250
    first = [{"role": "user", "content": head + "one"}]
    second = [{"role": "user", "content": head + "two"}]
    assert first[0]["content"][:200] == second[0]["content"][:200]
    assert len(first) == len(second)
    assert make_llm_key("pooled", "pooled-model", first) != make_llm_key("pooled", "pooled-model", second)


def test_cache_key_covers_temperature_and_key_suffix():
    messages = [{"role": "user", "content": "hello"}]
    base = make_llm_key("pooled", "m", messages)
    assert base != make_llm_key("pooled", "m", messages, temperature=0.1)
    assert base != make_llm_key("pooled", "m", messages, key_suffix="abcdef")
    assert base == make_llm_key("pooled", "m", messages)


def test_cached_response_is_cloned_before_handout():
    original = LLMResponse("hi", usage={"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5})
    original.finish_reason = "stop"
    clone = _clone_llm_response(original)
    clone.content = "changed"
    clone.usage["total_tokens"] = 99
    assert original.content == "hi"
    assert original.usage["total_tokens"] == 5
    assert clone.finish_reason == "stop"


# ------------------------------------------------- finish_reason / max_tokens


def _parse(finish_reason="length", model="served-model"):
    data = {
        "model": model,
        "choices": [{"message": {"content": "partial"}, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
    }
    return _parse_chat_response(
        "openai",
        "asked",
        [{"role": "user", "content": "hi"}],
        status_code=200,
        headers={},
        text=json.dumps(data),
        data=data,
        latency_ms=5,
    )


def test_parse_keeps_finish_reason_and_returned_model():
    parsed = _parse()
    assert parsed.finish_reason == "length"
    assert parsed.model == "served-model"
    llm = _from_compat(parsed, "openai", "asked")
    assert llm.finish_reason == "length"
    assert llm.truncated is True
    assert llm.model == "served-model"
    assert llm.provider == "openai"
    stopped = _from_compat(_parse("stop"), "openai", "asked")
    assert stopped.finish_reason == "stop" and stopped.truncated is False


class _JsonResp:
    status_code = 200
    headers = {"Content-Type": "application/json"}

    def __init__(self, payload):
        self._payload = payload
        self.text = json.dumps(payload)
        self.content = self.text.encode()

    def json(self):
        return self._payload


def test_chat_completions_forwards_max_tokens_and_reads_finish_reason(monkeypatch):
    from core import openai_compat

    seen = {}
    payload = {
        "model": "served-model",
        "choices": [{"message": {"content": "ok"}, "finish_reason": "length"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }

    def fake_post(url, headers=None, json=None, timeout=None, stream=False):
        seen["body"] = json
        return _JsonResp(payload)

    monkeypatch.setattr(openai_compat.requests, "post", fake_post)
    resp = openai_compat.chat_completions(
        provider="openai",
        model="asked",
        messages=[{"role": "user", "content": "hi"}],
        api_key="k",
        base_url="http://example.invalid/v1",
        max_tokens=4321,
    )
    assert seen["body"]["max_tokens"] == 4321
    assert resp.finish_reason == "length"

    openai_compat.chat_completions(
        provider="openai",
        model="asked",
        messages=[{"role": "user", "content": "hi"}],
        api_key="k",
        base_url="http://example.invalid/v1",
        max_tokens=None,
    )
    assert "max_tokens" not in seen["body"]


class _StreamResp:
    status_code = 200
    headers = {"Content-Type": "text/event-stream"}
    text = ""

    def __init__(self, lines):
        self._lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_content(self, chunk_size=1024):
        yield ("\n".join(self._lines) + "\n").encode()


def test_stream_chat_forwards_max_tokens_and_records_finish_reason(monkeypatch):
    from core import openai_compat

    seen = {}
    lines = [
        'data: {"model":"served-stream","choices":[{"delta":{"content":"Hel"}}]}',
        'data: {"model":"served-stream","choices":[{"delta":{"content":"lo"},"finish_reason":"length"}]}',
        "data: [DONE]",
    ]

    def fake_post(url, headers=None, json=None, timeout=None, stream=False):
        seen["body"] = json
        return _StreamResp(lines)

    monkeypatch.setattr(openai_compat.requests, "post", fake_post)
    deltas = []
    resp = openai_compat.stream_chat_completions(
        provider="openai",
        model="asked",
        messages=[{"role": "user", "content": "hi"}],
        api_key="k",
        base_url="http://example.invalid/v1",
        max_tokens=2048,
        on_delta=deltas.append,
    )
    assert seen["body"]["max_tokens"] == 2048
    assert resp.content == "Hello"
    assert resp.finish_reason == "length"
    assert resp.model == "served-stream"
    assert deltas == ["Hel", "lo"]


def test_free_llm_output_limit_uses_instance_then_config_then_off(monkeypatch):
    from core.llm import FreeLLM

    llm = FreeLLM.__new__(FreeLLM)
    llm.max_tokens = None
    monkeypatch.setattr("core.llm.config.max_tokens", 4096, raising=False)
    assert llm._output_limit() == 4096
    llm.max_tokens = 0
    assert llm._output_limit() is None
    llm.max_tokens = 123
    assert llm._output_limit() == 123
    llm.max_tokens = None
    monkeypatch.setattr("core.llm.config.max_tokens", 0, raising=False)
    assert llm._output_limit() is None


# ------------------------------------------------------------- truncation/usage


def test_truncation_note_only_for_length_and_names_the_limit():
    assert _truncation_note("stop") == ""
    assert _truncation_note("") == ""
    note = _truncation_note("length", 16384)
    assert "cut off" in note and "16384" in note
    assert "cut off" in _truncation_note("LENGTH")


def test_fold_usage_sums_across_calls_in_one_turn():
    total = _blank_usage()
    _fold_usage(total, {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})
    _fold_usage(total, {"prompt_tokens": 20, "completion_tokens": 7})
    _fold_usage(total, None)
    assert total == {"prompt_tokens": 30, "completion_tokens": 12, "total_tokens": 42}


# --------------------------------------------------------- agent turn telemetry


def test_fast_turn_marks_truncation_and_returns_telemetry(monkeypatch):
    from core.agent import RoverAgent

    agent = RoverAgent.__new__(RoverAgent)
    agent.trajectory = []
    agent.session_id = "test_telemetry_fast"
    agent.model_name = "pooled-model"
    agent.max_steps = 3
    agent.tools = {}
    agent.project = None
    agent.llm = type(
        "L",
        (),
        {
            "provider": "pooled",
            "model_name": "pooled-model",
            "last_route": {"provider": "pooled", "model": "pooled-model", "tier": "hosted"},
        },
    )()
    monkeypatch.setattr("core.agent.memory.add_session_message", lambda *a, **k: None)
    monkeypatch.setattr("core.agent.memory.add_token_usage", lambda *a, **k: None)

    resp = LLMResponse(
        "partial answer",
        usage={"prompt_tokens": 50, "completion_tokens": 30, "total_tokens": 80},
    )
    resp.finish_reason = "length"
    resp.model = "served-upstream"
    events = []
    result = agent._finish_fast_turn(
        "hi", "partial answer", resp, lambda ev, data: events.append((ev, data)), started=time.monotonic() - 0.05
    )
    assert "cut off" in result["response"]
    tele = result["telemetry"]
    assert tele["truncated"] is True
    assert tele["finish_reason"] == "length"
    assert tele["total_tokens"] == 80
    assert tele["prompt_tokens"] == 50 and tele["completion_tokens"] == 30
    assert tele["returned_model"] == "served-upstream"
    assert tele["configured_model"] == "pooled/pooled-model"
    assert tele["strategy"] == "fast_chat"
    assert tele["elapsed_ms"] >= 0
    finished = [data for ev, data in events if ev == "turn_finished"]
    assert finished and finished[0]["telemetry"] == tele


def test_loop_turn_carries_usage_finish_reason_and_telemetry(monkeypatch):
    from core.agent import RoverAgent
    from core.embeddings import embedding_store
    from core.reasoning.governor import governor

    # The turn's recall path probes Ollama for embeddings; with no Ollama on
    # this test box that probe waits out its full timeout. Keep the store on
    # its local hash backend so the turn is fast and offline.
    monkeypatch.setattr(embedding_store, "_ensure_backend", lambda *a, **k: None)
    monkeypatch.setattr(embedding_store, "_backend", "hash")
    monkeypatch.setattr(embedding_store, "_dim", 64)

    agent = RoverAgent(model="mock/mock", mode="agent", session_id="test_telemetry_loop")
    calls = []

    def fake_chat(messages, tools=None):
        calls.append(1)
        resp = LLMResponse(
            "A complete final answer.",
            usage={"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
        )
        resp.finish_reason = "length"
        resp.model = "served-loop"
        return resp

    monkeypatch.setattr(agent.llm, "chat", fake_chat)
    monkeypatch.setattr("core.agent.config.router2_enabled", False, raising=False)
    monkeypatch.setattr("core.agent.config.skill_forge_enabled", False, raising=False)
    monkeypatch.setattr("core.agent.config.autonomous_enabled", False, raising=False)
    monkeypatch.setattr("core.agent.config.fast_chat_enabled", False, raising=False)
    monkeypatch.setattr(type(governor), "should_use_council", lambda *a, **k: False)
    monkeypatch.setattr(type(governor), "strategy_for", lambda *a, **k: "none")
    monkeypatch.setattr(type(governor), "should_plan_first", lambda *a, **k: False)
    monkeypatch.setattr(type(governor), "step_budget", lambda *a, **k: 2)

    events = []
    result = agent._chat_impl("say something", on_event=lambda ev, data: events.append((ev, data)))

    assert result["response"].startswith("A complete final answer.")
    assert "cut off" in result["response"]
    tele = result["telemetry"]
    assert tele["truncated"] is True
    assert tele["finish_reason"] == "length"
    assert tele["total_tokens"] == 120
    assert tele["returned_model"] == "served-loop"
    assert tele["steps"] == 1
    assert tele["strategy"] == "none"
    finished = [data for ev, data in events if ev == "turn_finished"]
    assert finished and finished[-1]["telemetry"] == tele


def test_council_turn_reports_its_member_token_usage(monkeypatch):
    from core.agent import RoverAgent
    from core.counsel.council import CouncilSession
    from core.embeddings import embedding_store
    from core.reasoning.governor import governor

    monkeypatch.setattr(embedding_store, "_ensure_backend", lambda *a, **k: None)
    monkeypatch.setattr(embedding_store, "_backend", "hash")
    monkeypatch.setattr(embedding_store, "_dim", 64)

    agent = RoverAgent(model="mock/mock", mode="agent", session_id="test_telemetry_council")
    # The bound backend is the offline mock; the council branch only asks
    # whether it can answer, and this test supplies the council result itself.
    monkeypatch.setattr(RoverAgent, "_backend_available", lambda self: True)
    monkeypatch.setattr("core.agent.config.fast_chat_enabled", False, raising=False)
    monkeypatch.setattr("core.agent.config.router2_enabled", False, raising=False)
    monkeypatch.setattr("core.agent.config.skill_forge_enabled", False, raising=False)
    monkeypatch.setattr("core.agent.config.autonomous_enabled", False, raising=False)
    monkeypatch.setattr(type(governor), "should_use_council", lambda *a, **k: True)
    monkeypatch.setattr(
        type(governor),
        "council_config",
        lambda *a, **k: {"difficulty": 4, "max_members": 3, "max_rounds": 1},
    )

    def fake_run(self):
        return {
            "session_id": "council_test_usage",
            "final_answer": "A council answer.",
            "members": [],
            "votes": [],
            "replanned": False,
            "step_results": [],
            "transcript_turns": 7,
            "usage": {"prompt_tokens": 300, "completion_tokens": 40, "total_tokens": 340},
            "model_calls": 5,
        }

    monkeypatch.setattr(CouncilSession, "run", fake_run)

    events = []
    result = agent._chat_impl("hard enough question", on_event=lambda ev, data: events.append((ev, data)))

    assert result["response"] == "A council answer."
    tele = result["telemetry"]
    assert tele["strategy"] == "council"
    assert tele["prompt_tokens"] == 300
    assert tele["completion_tokens"] == 40
    assert tele["total_tokens"] == 340
    assert tele["steps"] == 7
    finished = [data for ev, data in events if ev == "turn_finished"]
    assert finished and finished[-1]["telemetry"]["total_tokens"] == 340
