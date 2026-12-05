"""The cheap conversational turn, and the ways it must give the turn back.

Measured on the pooled endpoint (2026-12-05): the full agent prompt reaches its
first token in 4.05 s at the median, a 122-character prompt in 1.73 s — so a
greeting takes the short road. These tests pin the gate (what counts as small
talk), the prompt it builds, and the two ways a cheap answer is not used: it
asks for a tool, or it is empty.
"""

from __future__ import annotations

import gzip

from core.fast_turn import (
    build_messages,
    is_simple_conversation,
    looks_like_tool_request,
    small_system,
)


def test_small_talk_takes_the_short_road():
    for text in (
        "what is 17 times 23",
        "say hello in one sentence",
        "who wrote Dune?",
        "tell me a joke",
        "in two sentences, tell me what the moon is like",
    ):
        assert is_simple_conversation(text), text


def test_work_shaped_messages_keep_the_full_turn():
    for text in (
        "read my notes and summarise them",
        "check system health and tell me if anything needs attention",
        "open chrome and search for flights",
        "what is the weather in Pune today",
        "what did we talk about yesterday",
        "what can you do?",
        r"see C:\Users\rishi\notes.txt",
        "look at https://example.com",
        "run `git status`",
        "remind me to call my sister at six",
    ):
        assert not is_simple_conversation(text), text


def test_an_empty_or_huge_message_is_not_small_talk():
    assert not is_simple_conversation("")
    assert not is_simple_conversation("hello " * 60)


def test_the_short_prompt_stays_small_and_keeps_the_name():
    system = small_system("Rishi")
    assert "Rishi" in system
    assert len(system) < 700, "the short prompt has to be short to be worth it"


def test_build_messages_carries_the_recent_exchange_and_nothing_machine_shaped():
    trajectory = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "tool", "content": "file_read result: secret"},
    ]
    messages = build_messages(trajectory, "how are you", "Rishi")
    assert messages[0]["role"] == "system"
    assert messages[-1] == {"role": "user", "content": "how are you"}
    assert [m["role"] for m in messages[1:-1]] == ["user", "assistant"]
    assert all(m["role"] != "tool" for m in messages)


def test_an_answer_that_asks_for_a_tool_is_not_an_answer():
    assert looks_like_tool_request('{"tool": "file_read", "arguments": {"path": "x"}}')
    assert looks_like_tool_request("I can't access your files from here.")
    assert looks_like_tool_request("")
    assert not looks_like_tool_request("It is 391.")
    assert not looks_like_tool_request("Hello — good to see you.")


def _gzip_response(payload: bytes):
    class _Resp:
        headers = {}

        def __init__(self, body):
            self.content = body
            self.text = body.decode("utf-8", "replace")

        def iter_content(self, chunk_size=1024):  # noqa: ARG002 - requests' shape
            for at in range(0, len(self.content), 7):
                yield self.content[at : at + 7]

    return _Resp(payload)


def test_a_gzip_body_without_its_header_is_decoded():
    """A loopback router can forward gzip bytes unlabelled; a 200 with no events
    used to become "(No response generated)" instead of an answer."""
    from core.openai_compat import _decode_response_text, _iter_stream_lines

    body = gzip.compress(b'data: {"choices":[{"delta":{"content":"Hi"}}]}\n\ndata: [DONE]\n\n')
    resp = _gzip_response(body)
    lines = list(_iter_stream_lines(resp))
    assert any('"content":"Hi"' in line for line in lines), lines
    assert any(line.strip() == "data: [DONE]" for line in lines), lines
    assert '"content":"Hi"' in _decode_response_text(resp)


def test_a_plain_body_is_left_alone():
    from core.openai_compat import _iter_stream_lines

    resp = _gzip_response(b'data: {"ok":true}\n\ndata: [DONE]\n\n')
    lines = list(_iter_stream_lines(resp))
    assert any('"ok":true' in line for line in lines), lines
