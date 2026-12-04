"""A request either fits the free tier or is refused before it is sent.

HOME-283 measured the wall: Pollinations Classic allows 16,000 characters
counting messages and tools, and the product's default turn was 31,872 — 413
before any tool could run. These tests pin the three things that make a free
tier usable:

  * the default request for the hosted model fits, measured on the exact wire
    body rather than asserted;
  * the compact prompt is smaller and keeps the honest self-model and the
    "only a tool result proves an action" rule;
  * a request that cannot fit is refused with the tier and the number, and the
    HTTP client is never called.
"""

from __future__ import annotations

import json

import pytest

from core.request_budget import (
    RequestTooLargeError,
    budget_for,
    fit_request,
    measure_request,
    wire_tools,
)

OBJECTIVE = (
    "Make me a note in a scratch folder with today's date and these words: HERMUS was here, then tell me how many bytes it is."
)


def _tool(name: str, description: str = "x") -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        },
    }


# --- the default hosted turn fits -----------------------------------------


def test_default_hosted_request_fits_the_16000_char_tier():
    """The test that must fail if the shipped default exceeds the free cap."""
    from core.agent import HermusAgent

    agent = HermusAgent(model="pollinations/openai-fast", mode="agent")
    prompt = agent._build_system_prompt(OBJECTIVE)
    tools = agent._tools_for_turn(OBJECTIVE)
    size = measure_request(
        [{"role": "system", "content": prompt}, {"role": "user", "content": OBJECTIVE}],
        tools,
        agent.llm.provider,
    )
    budget = budget_for(agent.llm.provider)
    assert budget is not None and budget.max_chars == 16_000
    assert size.total_chars <= budget.max_chars, (
        f"the default {agent.model_name} request is {size.total_chars:,} characters; the tier allows {budget.max_chars:,}"
    )
    # The text-protocol tier sends no schemas; the tool list is inside the
    # prompt. Sending both would spend the budget twice.
    assert size.tools == 0
    assert wire_tools(tools, agent.llm.provider) == []
    assert "TOOLS:" in prompt and "expand_tools" in prompt


def test_compact_prompt_is_smaller_and_keeps_the_honest_rules(monkeypatch):
    from core.agent import HermusAgent
    from core.config import config

    agent = HermusAgent(model="pollinations/openai-fast", mode="agent")
    monkeypatch.setattr(config, "prompt_compact_mode", "off", raising=False)
    full = agent._build_system_prompt(OBJECTIVE)
    monkeypatch.setattr(config, "prompt_compact_mode", "on", raising=False)
    compact = agent._build_system_prompt(OBJECTIVE)

    assert len(compact) < len(full)
    assert len(compact) < 6_000, f"the compact prompt is {len(compact):,} characters"
    # What makes it Hermus survives: the self-model, the no-false-action rule,
    # the date it must write, and the discovery route for hidden tools.
    assert "You are Hermus" in compact
    assert "Only a tool result" in compact
    assert "Today is" in compact
    assert "expand_tools" in compact
    # What goes is per-machine state, not identity.
    assert "Shared Dashboard" not in compact
    assert "Curated Memory:" not in compact


# --- fitting and refusing --------------------------------------------------


def test_a_fitting_request_is_returned_unchanged():
    messages = [{"role": "system", "content": "small"}, {"role": "user", "content": OBJECTIVE}]
    fitted = fit_request(messages, [], "pollinations")
    assert fitted.size.total_chars < 16_000
    assert fitted.messages == messages
    assert not fitted.changed


def test_tools_are_disclosed_when_they_alone_overflow_the_tier(monkeypatch):
    # A native-tool tier with a cap: schemas go on the wire and count.
    import core.request_budget as budget_mod

    monkeypatch.setattr(budget_mod, "uses_text_tool_protocol", lambda _provider: False)
    messages = [{"role": "system", "content": "small"}, {"role": "user", "content": OBJECTIVE}]
    tools = [_tool(f"file_{name}") for name in ("read", "write", "edit")]
    tools += [_tool(f"extra_{index}", "z" * 900) for index in range(20)]
    fitted = fit_request(messages, tools, "pollinations")
    assert fitted.size.total_chars <= 16_000
    assert fitted.tools_dropped, "the non-core schemas should have been hidden"
    names = [tool["function"]["name"] for tool in fitted.tools]
    assert "file_write" in names and "expand_tools" in names
    assert "extra_0" not in names


def test_core_tools_that_cannot_fit_are_refused_with_the_number(monkeypatch):
    import core.request_budget as budget_mod

    monkeypatch.setattr(budget_mod, "uses_text_tool_protocol", lambda _provider: False)
    messages = [{"role": "system", "content": "small"}, {"role": "user", "content": OBJECTIVE}]
    tools = [
        _tool(name, "z" * 4_000)
        for name in ("file_read", "file_write", "file_edit", "shell_execute", "computer_action", "computer_capability")
    ]
    with pytest.raises(RequestTooLargeError) as caught:
        fit_request(messages, tools, "pollinations")
    sentence = str(caught.value)
    assert "16,000" in sentence
    assert "Pollinations" in sentence
    assert "Nothing was sent" in sentence


def test_an_oversized_request_is_refused_with_the_number():
    huge = [{"role": "system", "content": "x" * 20_000}, {"role": "user", "content": OBJECTIVE}]
    with pytest.raises(RequestTooLargeError) as caught:
        fit_request(huge, [], "pollinations")
    sentence = str(caught.value)
    assert "16,000" in sentence
    assert "20," in sentence or "21," in sentence
    assert "Nothing was sent" in sentence


# --- the client never sends a known 413 ------------------------------------


def test_free_llm_sends_a_request_that_fits(monkeypatch):
    from core import ladder, openai_compat
    from core.llm import FreeLLM

    ladder.reset()
    calls: list[dict] = []

    def fake_chat(**kwargs):
        calls.append(kwargs)
        return openai_compat.CompatResponse(
            content="ok",
            tool_calls=[],
            usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            latency_ms=1,
        )

    monkeypatch.setattr(openai_compat, "chat_completions", fake_chat)
    llm = FreeLLM(model="pollinations/openai-fast", base_url="https://text.pollinations.ai/openai")
    response = llm.chat([{"role": "user", "content": "hello"}])
    assert response.content == "ok"
    assert len(calls) == 1
    wire = json.dumps(calls[0]["messages"], ensure_ascii=False)
    assert len(wire) < 16_000


def test_free_llm_refuses_an_oversized_request_without_calling_http(monkeypatch):
    from core import ladder, openai_compat
    from core.llm import FreeLLM

    ladder.reset()
    calls: list[dict] = []

    def should_not_run(**kwargs):
        calls.append(kwargs)
        raise AssertionError("a request known to exceed the tier was sent")

    monkeypatch.setattr(openai_compat, "chat_completions", should_not_run)
    llm = FreeLLM(model="pollinations/openai-fast", base_url="https://text.pollinations.ai/openai")
    response = llm.chat([{"role": "system", "content": "x" * 20_000}, {"role": "user", "content": OBJECTIVE}])

    assert calls == []
    assert "16,000" in response.content
    assert "Nothing was sent" in response.content


# --- the text protocol is parsed ------------------------------------------


def test_text_tool_calls_are_parsed_from_a_prose_reply():
    from core.openai_compat import _parse_text_tool_calls

    content = (
        json.dumps({"tool": "file_write", "arguments": {"path": "note.txt", "content": "HERMUS was here"}})
        + json.dumps({"tool": "file_read", "arguments": {"path": "note.txt"}})
        + " It is 15 bytes."
    )
    remaining, calls = _parse_text_tool_calls(content)
    assert [call["name"] for call in calls] == ["file_write", "file_read"]
    assert calls[0]["arguments"]["path"] == "note.txt"
    assert remaining == "It is 15 bytes."


def test_a_json_answer_is_not_mistaken_for_a_tool_call():
    from core.openai_compat import _parse_text_tool_calls

    content = '{"answer": 42, "unit": "bytes"}'
    remaining, calls = _parse_text_tool_calls(content)
    assert calls == []
    assert remaining == content


def test_a_chat_only_tier_completes_a_file_objective_end_to_end(monkeypatch, tmp_path):
    """The free-tier path, driven through the real loop and the real parser.

    Pollinations Classic returns no native tool calls. This fake speaks exactly
    what the endpoint returned when probed: two JSON calls in one prose reply,
    then a final sentence. The loop must execute the write and the read, and the
    answer must match the bytes on disk.
    """
    from core import ladder, openai_compat
    from core.agent import HermusAgent
    from core.config import config

    ladder.reset()
    monkeypatch.setattr(config, "counsel_enabled", False, raising=False)
    monkeypatch.setattr(config, "router2_enabled", False, raising=False)
    monkeypatch.setattr(config, "skill_forge_enabled", False, raising=False)

    target = tmp_path / "note.txt"
    content = "2026-12-04 HERMUS was here"
    replies = [
        json.dumps({"tool": "file_write", "arguments": {"path": str(target), "content": content}})
        + json.dumps({"tool": "file_read", "arguments": {"path": str(target)}})
        + f" It is {len(content)} bytes.",
        f"The note is on disk and it is {len(content)} bytes.",
    ]
    seen: list[str] = []

    def fake_chat(**kwargs):
        seen.append(json.dumps(kwargs["messages"], ensure_ascii=False))
        content = replies[min(len(seen) - 1, len(replies) - 1)]
        return openai_compat._parse_chat_response(
            kwargs["provider"],
            kwargs["model"],
            kwargs["messages"],
            status_code=200,
            headers={},
            text=content,
            data={"choices": [{"message": {"content": content}}]},
            latency_ms=1,
            text_protocol=True,
        )

    monkeypatch.setattr(openai_compat, "chat_completions", fake_chat)
    agent = HermusAgent(model="pollinations/openai-fast", mode="agent")
    result = agent.chat(
        f"Make me a note at {target.as_posix()} with today's date and these words: HERMUS was here, "
        "then tell me how many bytes it is."
    )

    assert target.exists(), "the file was not written"
    assert target.read_text(encoding="utf-8") == content
    assert target.stat().st_size == len(content)
    assert str(len(content)) in str(result.get("response") or "")
    assert seen, "the model was never called"
    assert all(len(body) < 16_000 for body in seen), [len(body) for body in seen]


def test_text_protocol_stream_still_delivers_the_answer(monkeypatch):
    """The streaming contract survives the text protocol.

    ``stream_chat_completions`` suppresses token deltas for a chat-only
    provider because the reply is mostly tool-call JSON. The subscriber must
    still get the parsed answer once, or a caller that iterates ``chat_stream``
    (the first-run hello, the CLI) sees an empty turn and reports that the
    model returned nothing.
    """
    from core import openai_compat
    from core.llm import FreeLLM

    llm = FreeLLM(model="pollinations/openai-fast")
    monkeypatch.setattr(
        llm,
        "_stream_target",
        lambda require_tools=False: {
            "provider": "pollinations",
            "model": "openai-fast",
            "api_key": "",
            "base_url": "",
        },
    )
    monkeypatch.setattr(llm, "_free_slot", lambda provider, model: None)
    monkeypatch.setattr(
        openai_compat,
        "stream_chat_completions",
        lambda **kwargs: openai_compat.CompatResponse("the answer"),
    )

    pieces: list[str] = []
    resp = llm.stream_chat([{"role": "user", "content": "hi"}], on_delta=pieces.append)

    assert resp.content == "the answer"
    assert "".join(pieces) == "the answer"
    assert list(llm.chat_stream([{"role": "user", "content": "hi"}])) == ["the answer"]
