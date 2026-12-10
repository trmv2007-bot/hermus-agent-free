"""A home-relative path resolves, and a policy refusal is an answer.

HOME-336 measured the room on 2026-12-08: "List the files in my Downloads
folder" called ``file_read {"path": "~/Downloads"}``, got ``File not found``
because ``~`` was never expanded, fell back to a denied ``shell_execute``, and
spent another three minutes in a council run that proposed granting itself the
permission. These tests pin the three fixes in that path.
"""

from __future__ import annotations

import asyncio
import time

from core.paths import resolve_tool_args, resolve_user_path


def test_home_relative_path_is_expanded_and_prose_is_not(tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))

    resolved = resolve_user_path("~/Downloads")
    assert resolved == str((tmp_path / "Downloads").resolve())
    assert resolve_tool_args({"path": "~/Downloads"})["path"] == resolved
    # Prose and commands are not paths, even when they start with the shorthand.
    assert resolve_tool_args({"content": "~ rough notes"})["content"] == "~ rough notes"
    assert resolve_tool_args({"command": "ls ~/Downloads"})["command"] == "ls ~/Downloads"


def test_a_missing_home_path_names_the_path_it_tried(tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))

    from tools.file_tools import file_read

    result = file_read("~/Downloads")
    assert "error" in result
    assert str((tmp_path / "Downloads").resolve()) in result["error"]
    assert "~/Downloads" in result["error"]


def test_file_read_lists_a_home_folder_through_the_shorthand(tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    folder = tmp_path / "Downloads"
    folder.mkdir()
    (folder / "note.txt").write_text("hi", encoding="utf-8")

    from tools.file_tools import file_read

    result = file_read("~/Downloads")
    assert result["type"] == "directory"
    assert result["path"] == str(folder.resolve())
    assert any(item.endswith("note.txt") for item in result["files"])


def test_read_only_file_tools_are_classified_not_unknown():
    """An unclassified tool defaults to ASK; that is what started the fight.

    Private folders (Downloads) stay a yellow ASK under the safety policy — the
    fix is not to loosen that, it is that ``file_read`` is now a known
    read-only capability, allowed for ordinary paths and never needing a shell.
    """
    from core.permissions import DEFAULT_POLICY, Decision, Risk, permission_manager

    for tool in ("file_read", "file_search"):
        risk, decision, _caps = DEFAULT_POLICY[tool]
        assert risk == Risk.READ, tool
        assert decision == Decision.ALLOW, tool
        assert permission_manager.classify(tool, {"path": "README.md"})["default"] == Decision.ALLOW.value, tool


def test_a_refusal_is_a_sentence_a_person_can_act_on():
    from core.permissions import approval_sentence

    denied = approval_sentence("shell_execute", decision="deny")
    assert "shell" in denied.lower()
    assert "read" in denied.lower(), "it must name the read-only route that needs no permission"
    assert "hermus perms set" not in denied, "the CLI incantation is not a person's answer"
    assert len(denied) < 220

    asked = approval_sentence("shell_execute", decision="ask", pending=True)
    assert "approve" in asked.lower() and "approvals" in asked.lower()
    assert "hermus perms set" not in asked


def test_a_refusal_builds_a_blocked_receipt_that_is_not_repaired():
    from core.thinking.receipt import build_receipt

    receipt = build_receipt(
        "List the files in my Downloads folder",
        [
            {
                "tool": "file_read",
                "result": {"error": "File not found: C:/Users/x/Downloads", "error_code": "FILE_NOT_FOUND"},
            },
            {
                "tool": "shell_execute",
                "result": {
                    "error": "Opening shell commands is switched off for this room",
                    "plain": "Opening shell commands is switched off for this room — turn it on under Permissions, "
                    "or ask me to read or list the folder with the file tool instead.",
                    "error_code": "POLICY_DENIED",
                    "permission": {"decision": "deny"},
                },
            },
        ],
        "Opening shell commands is switched off for this room.",
    )
    assert receipt.verdict == "blocked"
    assert receipt.repair_required is False, "a refusal must not spawn a repair turn (and a council)"
    assert receipt.changed is False, "a refused command changed nothing"


def test_a_denied_shell_listing_is_answered_by_the_file_tool(tmp_path):
    from core.agent import HermusAgent, _listing_target, _refusal_of

    folder = tmp_path / "Downloads"
    folder.mkdir()
    (folder / "a.txt").write_text("x", encoding="utf-8")

    refusal = _refusal_of(
        {
            "error_code": "POLICY_DENIED",
            "plain": "Opening shell commands is switched off for this room.",
            "permission": {"decision": "deny"},
        }
    )
    assert refusal is not None and refusal["decision"] == "deny"
    assert _refusal_of({"error_code": "FILE_NOT_FOUND", "error": "File not found: x"}) is None

    agent = HermusAgent.__new__(HermusAgent)

    def execute_tool(name, args):
        from tools.file_tools import file_read

        assert name == "file_read"
        return file_read(args["path"])

    agent._execute_tool = execute_tool
    assert _listing_target(f'ls "{folder}"') == str(folder)
    assert _listing_target("ls -la ~/Downloads | head") is None

    answer = agent._read_only_alternative("shell_execute", {"command": f'ls "{folder}"'}, refusal)
    assert answer is not None
    assert "a.txt" in answer
    assert "read-only file tool" in answer
    assert "switched off" in answer


def test_file_not_found_is_not_a_missing_capability():
    from core.tools.gateway import _classify_registry_result

    ok, _raw, meta = _classify_registry_result({"error": "File not found: C:/Users/x/Downloads"})
    assert ok is False
    assert meta["error_code"] == "FILE_NOT_FOUND"

    ok, _raw, meta = _classify_registry_result({"error": "Unknown tool nope", "available_sample": []})
    assert meta["error_code"] == "TOOL_NOT_FOUND"

    ok, _raw, meta = _classify_registry_result(
        {
            "error": "Permission DENIED for tool 'shell_execute'",
            "error_message": "Opening shell commands is switched off for this room.",
            "permission": {"decision": "deny"},
            "plain": "Opening shell commands is switched off for this room.",
        }
    )
    assert meta["error_code"] == "POLICY_DENIED"
    assert meta["error_message"].startswith("Opening shell commands")


def test_onboarding_state_does_not_block_the_event_loop(monkeypatch):
    from gateway import routes_onboarding

    def slow_payload():
        time.sleep(0.25)
        return {"ok": True}

    monkeypatch.setattr(routes_onboarding, "state_payload", slow_payload)
    monkeypatch.setattr(routes_onboarding, "_state_cache", None)

    async def scenario():
        ticks = 0

        async def ticker():
            nonlocal ticks
            for _ in range(6):
                await asyncio.sleep(0.02)
                ticks += 1

        task = asyncio.create_task(ticker())
        body = await routes_onboarding.onboarding_state()
        await task
        return body, ticks

    body, ticks = asyncio.run(scenario())
    assert body == {"ok": True}
    assert ticks >= 4, "the loop must keep serving while the state payload is built"
