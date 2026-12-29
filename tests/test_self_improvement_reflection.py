"""Self-improvement reflection must read structured tool results, not substrings.

Regression: a successful tool result whose output merely quoted the words
"error" or "failed" was logged as "Tool unknown failed: ..." and turned into
bogus lessons. Real failures lost their tool name, and an empty trajectory
injected a fake "Tool web_search failed: timeout".
"""

import json

from core.self_improvement import SelfImprovement, tool_turn_failure


def _reflect(trajectory):
    # reflect_on_trajectory touches no instance state; avoid the file-backed init.
    return SelfImprovement.__new__(SelfImprovement).reflect_on_trajectory(trajectory)


def test_successful_result_quoting_error_is_not_a_failure():
    turns = [
        {
            "role": "tool",
            "tool": "rover_state",
            "content": 'rover_state result: {"ok": true, "note": "error handler fixed; 0 failed tests"}',
        },
        {
            "role": "tool",
            "content": 'shell_execute result: {"ok": true, "returncode": 0, "stdout": "3 passed, error log clean"}',
        },
        {
            "role": "tool",
            "tool": "mcp_list_servers",
            "content": 'mcp_list_servers result: {"servers": [{"name": "failed-job-monitor"}]}',
        },
    ]
    reflection = _reflect(turns)
    assert reflection["mistakes_count"] == 0
    assert reflection["tool_failures_count"] == 0
    assert reflection["mistakes"] == []


def test_real_failures_are_flagged_with_their_tool_name():
    turns = [
        {
            "role": "tool",
            "content": 'file_read result: {"error": "File not found: user_model.json", "status": "error"}',
        },
        {"role": "tool", "content": 'shell_execute result: {"success": false, "stderr": "boom"}'},
        {"role": "tool", "tool": "browser_click", "content": '{"status": "error", "message": "timeout"}'},
        {"role": "tool", "content": 'shell_execute result: {"returncode": 1, "stdout": ""}'},
    ]
    reflection = _reflect(turns)
    assert reflection["tool_failures_count"] == 4
    names = [f["tool"] for f in reflection["tool_failures"]]
    assert names == ["file_read", "shell_execute", "browser_click", "shell_execute"]
    assert all("unknown" not in m for m in reflection["mistakes"])


def test_explicit_flags_win_over_output_text():
    ok_turn = {
        "role": "tool",
        "tool": "web_search",
        "failed": False,
        "content": 'web_search result: {"error": "this text was a search result"}',
    }
    assert tool_turn_failure(ok_turn)[0] is False

    bad_turn = {"role": "tool", "tool": "web_search", "failed": True, "content": 'web_search result: {"ok": true}'}
    failed, name, _detail = tool_turn_failure(bad_turn)
    assert failed is True and name == "web_search"

    bad_flag = {"role": "tool", "tool": "shell_execute", "ok": False, "content": "fine looking output"}
    assert tool_turn_failure(bad_flag)[0] is True


def test_legacy_plain_text_failure_and_tool_name_recovery():
    failed, name, detail = tool_turn_failure(
        {"role": "tool", "content": "Tool web_search failed: timeout"}
    )
    assert failed is True
    assert name == "web_search"
    assert detail == "timeout"

    from_calls = {
        "role": "tool",
        "content": '{"error": "denied"}',
        "tool_calls": [{"function": {"name": "shell_execute"}}],
    }
    failed, name, _ = tool_turn_failure(from_calls)
    assert failed is True and name == "shell_execute"


def test_truncated_json_marks_only_leading_failure_fields():
    ok = 'grep result: {"ok": true, "matches": ["error", "failed", "timeout"]'
    failed, name, _ = tool_turn_failure({"role": "tool", "content": ok})
    assert failed is False and name == "grep"

    bad = 'shell_execute result: {"error": "command not found", "error_code": "TOOL_ERROR"'
    failed, name, _ = tool_turn_failure({"role": "tool", "content": bad})
    assert failed is True and name == "shell_execute"


def test_empty_trajectory_has_no_fabricated_failure():
    reflection = _reflect([])
    assert reflection["mistakes_count"] == 0
    assert reflection["tool_failures_count"] == 0
    assert "web_search" not in json.dumps(reflection)


def test_user_correction_needs_correction_phrasing():
    mention = _reflect([{"role": "user", "content": "fix the bug it found in itself, there is an error in the table"}])
    assert mention["user_corrections"] == []
    assert mention["mistakes"] == []

    correction = _reflect([{"role": "user", "content": "No, that is not what I asked, you were wrong"}])
    assert len(correction["user_corrections"]) == 1
    assert correction["mistakes"][0].startswith("User correction:")

def test_bare_wrong_incorrect_or_said_is_not_a_user_correction():
    # Ordinary requests that mention a wrong value, an incorrect output or
    # "as I said" are not corrections and must never become reflection lessons.
    for text in (
        "what went wrong with the build?",
        "fix the wrong path in the config",
        "as I said, run the tests first",
        "the output has incorrect values",
        "no, not sure yet",
        "You are rover in Personal Space. The owner has not given you a new request.",
    ):
        reflection = _reflect([{"role": "user", "content": text}])
        assert reflection["user_corrections"] == [], text
        assert reflection["mistakes"] == [], text


def test_directed_correction_phrasing_still_counts():
    for text in (
        "You're wrong about that",
        "that's incorrect",
        "That's not right",
        "No, not that file",
        "I meant the other folder",
        "the answer is wrong",
    ):
        reflection = _reflect([{"role": "user", "content": text}])
        assert len(reflection["user_corrections"]) == 1, text
        assert reflection["mistakes"][0].startswith("User correction:"), text
