"""What actually goes on the wire to an OpenAI-compatible provider.

A tool call travels through this repo as ``{"name", "arguments", "id"}``. Strict
providers validate the nested ``function`` object and answer a flat call with
HTTP 422, which killed the second round of every tool-using turn on the free
tier while Ollama, being lenient, never showed it.
"""

from __future__ import annotations

import json

from core.openai_compat import _normalize_messages, _provider_tool_calls


def test_a_flat_tool_call_is_sent_in_the_shape_a_provider_validates():
    out = _normalize_messages(
        [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"name": "file_read", "arguments": {"path": "a.txt"}, "id": "c1"}],
            }
        ]
    )
    call = out[0]["tool_calls"][0]
    assert call["id"] == "c1"
    assert call["type"] == "function"
    assert call["function"]["name"] == "file_read"
    assert json.loads(call["function"]["arguments"]) == {"path": "a.txt"}
    assert "name" not in call and "arguments" not in call


def test_an_already_nested_tool_call_keeps_its_arguments():
    out = _normalize_messages(
        [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "c2", "type": "function", "function": {"name": "shell_execute", "arguments": '{"cmd": "dir"}'}}
                ],
            }
        ]
    )
    call = out[0]["tool_calls"][0]
    assert call["function"] == {"name": "shell_execute", "arguments": '{"cmd": "dir"}'}


def test_a_tool_result_keeps_the_call_it_answers():
    out = _normalize_messages([{"role": "tool", "tool_call_id": "c1", "content": "TOKEN-7731"}])
    assert out[0]["tool_call_id"] == "c1"
    assert out[0]["content"] == "TOKEN-7731"


def test_a_call_without_an_id_gets_one_so_the_result_can_be_matched():
    out = _normalize_messages([{"role": "assistant", "content": "", "tool_calls": [{"name": "file_read", "arguments": {}}]}])
    assert out[0]["tool_calls"][0]["id"].startswith("call_")


def test_a_malformed_tool_calls_value_does_not_crash_the_encoder():
    """The wire layer encodes what it can; a provider rejects the rest cleanly."""
    assert _provider_tool_calls(5) == []
    assert _provider_tool_calls(None) == []
    assert _provider_tool_calls(["not a call", {"name": "file_read", "arguments": {}}])[0]["function"]["name"] == "file_read"

def test_glued_argument_objects_become_separate_tool_calls():
    """Small/pooled models sometimes put two calls' arguments in one string."""
    from core.openai_compat import _parse_tool_calls

    msg = {
        "tool_calls": [
            {
                "id": "c1",
                "function": {
                    "name": "shell_execute",
                    "arguments": '{"command":"dir A"}{"command":"dir B"}',
                },
            }
        ]
    }
    calls = _parse_tool_calls(msg)
    assert [c["name"] for c in calls] == ["shell_execute", "shell_execute"]
    assert [c["arguments"] for c in calls] == [{"command": "dir A"}, {"command": "dir B"}]
    assert calls[0]["id"] == "c1" and calls[1]["id"] == "c1_1"


def test_argument_arrays_and_malformed_json_are_handled():
    from core.openai_compat import _decode_argument_objects, _parse_tool_calls

    assert _decode_argument_objects('[{"command":"a"},{"command":"b"}]') == [{"command": "a"}, {"command": "b"}]
    assert _decode_argument_objects(' {"command":"a"} \n {"command":"b"} ') == [{"command": "a"}, {"command": "b"}]
    assert _decode_argument_objects("not json at all") == []
    calls = _parse_tool_calls(
        {"tool_calls": [{"id": "c9", "function": {"name": "file_read", "arguments": "not json at all"}}]}
    )
    assert calls[0]["arguments"] == {"raw": "not json at all"}
    # A single object stays one call, as before.
    single = _parse_tool_calls(
        {"tool_calls": [{"id": "c2", "function": {"name": "file_read", "arguments": '{"path":"a.txt"}'}}]}
    )
    assert len(single) == 1 and single[0]["arguments"] == {"path": "a.txt"}

