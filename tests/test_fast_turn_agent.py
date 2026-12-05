"""The fast turn through the real agent loop, with a model that cannot bill.

Both directions matter: a greeting must reach the model with a short prompt and
no tools, and an answer that asks for a tool must not be shown as the answer —
the full turn runs instead.
"""

from __future__ import annotations

import pytest

from core.agent import HermusAgent
from core.llm import LLMResponse


@pytest.fixture(autouse=True)
def _session_memory_stub(monkeypatch):
    """Keep these turns out of the session database.

    The point of this file is the prompt and the fallback, not persistence, and
    a test that writes the shared home's SQLite file can hand the next test a
    half-written database. Production keeps writing memory; the test does not.
    """
    import core.agent as agent_module

    monkeypatch.setattr(agent_module.memory, "add_session_message", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(agent_module.memory, "add_token_usage", lambda *a, **k: None, raising=False)


class _ScriptedLLM:
    """A model whose answer depends on how much context it was given."""

    provider = "ollama"
    last_tools_disabled_reason = None
    last_route = None

    def __init__(self, short: str, full: str | None = None):
        self.short = short
        self.full = full or short
        self.calls: list[dict] = []

    def _pick(self, messages):
        """The short prompt is the signal: the full agent prompt is enormous."""
        return self.short if len(messages[0]["content"]) < 700 else self.full

    def stream_chat(self, messages, tools=None, on_delta=None):
        self.calls.append({"messages": messages, "tools": tools})
        text = self._pick(messages)
        if on_delta and text:
            on_delta(text)
        return LLMResponse(text, [], usage={"prompt_tokens": 1, "completion_tokens": 1})

    def chat(self, messages, tools=None):
        self.calls.append({"messages": messages, "tools": tools})
        return LLMResponse(self._pick(messages), [], usage={})


def test_a_greeting_reaches_the_model_with_a_short_prompt_and_no_tools():
    agent = HermusAgent(model="ollama/fake", mode="chat")
    fake = _ScriptedLLM("Hello — good to see you.")
    agent.llm = fake
    events: list[str] = []

    result = agent._chat_impl(
        "say hello in one sentence",
        on_event=lambda event_type, data=None: events.append(event_type),
        stream=True,
    )

    assert result["fast"] is True
    assert result["response"] == "Hello — good to see you."
    assert fake.calls, "the model was never asked"
    first = fake.calls[0]
    assert first["tools"] is None, "the cheap turn must not carry a tool catalogue"
    system = first["messages"][0]["content"]
    assert len(system) < 700, f"the short prompt grew: {len(system)} chars"
    assert "fast_turn" in events and "llm_delta" in events and "turn_finished" in events


def test_an_answer_that_asks_for_a_tool_runs_the_full_turn_instead():
    agent = HermusAgent(model="ollama/fake", mode="chat")
    fake = _ScriptedLLM(
        '{"tool": "file_read", "arguments": {"path": "C:/notes.txt"}}',
        "I read the note: it says hello.",
    )
    agent.llm = fake
    events: list[str] = []

    result = agent._chat_impl(
        "what is 17 times 23",
        on_event=lambda event_type, data=None: events.append(event_type),
        stream=True,
    )

    assert not result.get("fast"), "a tool request was answered as if it were an answer"
    assert result["response"] == "I read the note: it says hello."
    assert "fast_turn_fallback" in events
    assert any(len(call["messages"][0]["content"]) > 700 for call in fake.calls), "the full turn never ran"
