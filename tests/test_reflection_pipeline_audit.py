"""Audit regressions for the self-improvement reflection pipeline (2026-12-28).

Covers the shared failure/correction predicates, the directed-correction
lessons rule, policy pauses not counted as failures, no-op constitution
amendments, structured meta-counsel branching, deduped governance proposals,
bounded logs, repeated-reflection freshness, the concurrency lock, and the
"model error is not a suggested fix" rule.
"""

import json
import threading

from core.counsel.constitution import ConstitutionManager
from core.reflection_signals import (
    head_failed,
    is_directed_correction,
    payload_failed,
    payload_strong_failed,
    result_failed,
)
from core.self_improvement import SelfImprovement, tool_turn_failure
from core.self_improvement_controller import SelfImprovementController


def test_directed_correction_predicate():
    for text in (
        "what went wrong with the build?",
        "fix the wrong path in the config",
        "as I said, run the tests first",
        "the output has incorrect values",
        "no, not sure yet",
        "no, not now",
        "check whether the code is wrong?",
        "is the answer wrong?",
        "I meant to ask about the docs",
        "You are rover in Personal Space.",
    ):
        assert is_directed_correction(text) is False, text

    for text in (
        "You're wrong about that",
        "you were wrong",
        "that's incorrect",
        "This is wrong",
        "That's not right",
        "that's not what I asked",
        "No, not that file",
        "I meant the other folder",
        "your answer is wrong",
        "the output is incorrect",
        "You misunderstood",
        "stop doing that",
    ):
        assert is_directed_correction(text) is True, text


def test_payload_failure_predicates_and_policy_pauses():
    for payload in (
        {"ok": False},
        {"success": False},
        {"status": "error"},
        {"status": "failed"},
        {"error_message": "disk full"},
        {"error": "File not found"},
        {"returncode": 1},
        {"exit_code": 2},
        {"error_code": "TOOL_ERROR"},
        {"timed_out": True},
        {"cancelled": True},
    ):
        assert payload_failed(payload) is True, payload

    for payload in (
        {"ok": True, "stdout": "error handler fixed; 0 failed tests"},
        {"returncode": 0, "stderr": "warning: error text in log"},
        {"error_code": "APPROVAL_REQUIRED", "error": "approval_required"},
        {"error_code": "POLICY_DENIED", "error": "policy_denied"},
        {"error": "acknowledgement_required", "acknowledgement_required": True},
        {"approval_required": True, "error": "needs approval"},
    ):
        assert payload_failed(payload) is False, payload
        assert result_failed(payload) is False, payload

    # A bare quoted "error" is weak: it never overrides explicit failed:false.
    assert payload_failed({"error": "quoted"}) is True
    assert payload_strong_failed({"error": "quoted"}) is False
    assert payload_strong_failed({"ok": False}) is True
    assert payload_strong_failed({"status": "error"}) is True
    assert payload_strong_failed({"returncode": 1}) is True
    assert payload_strong_failed({"error_code": "APPROVAL_REQUIRED"}) is False


def test_head_failed_clipped_json():
    ok = '{"ok": true, "matches": ["error", "failed", "timeout"]'
    assert head_failed(ok) is False
    assert head_failed('{"error": "boom", "matches": [', strong_only=True) is False
    assert head_failed('{"ok": false, "matches": [') is True
    assert head_failed('{"error": "boom", "matches": [') is True


def test_tool_turn_failure_policy_pause_and_strong_override():
    pause = {
        "role": "tool",
        "tool": "file_write",
        "content": 'file_write result: {"error_code": "APPROVAL_REQUIRED", "error": "approval_required"}',
    }
    assert tool_turn_failure(pause)[0] is False

    pause_result = {
        "role": "tool",
        "tool": "file_write",
        "result": {"error_code": "POLICY_DENIED", "error": "policy_denied: blocked"},
    }
    assert tool_turn_failure(pause_result)[0] is False

    # Explicit failed:false cannot hide a strong structured failure.
    stale_flag = {
        "role": "tool",
        "tool": "shell_execute",
        "failed": False,
        "content": 'shell_execute result: {"ok": false, "error": "File not found"}',
    }
    assert tool_turn_failure(stale_flag)[0] is True

    # Explicit failed:false still wins over a bare quoted "error" key.
    quoted = {
        "role": "tool",
        "tool": "web_search",
        "failed": False,
        "content": 'web_search result: {"error": "this text was a search result"}',
    }
    assert tool_turn_failure(quoted)[0] is False

    structured = {"role": "tool", "tool": "browser_click", "result": {"status": "error", "message": "timeout"}}
    assert tool_turn_failure(structured)[0] is True

    missing_tool = {"role": "tool", "content": '{"error": "denied"}'}
    failed, name, _ = tool_turn_failure(missing_tool)
    assert failed is True and name == "unknown"


def test_registry_looks_like_error_uses_structured_fields():
    from core.tool_registry import ToolRegistry

    assert ToolRegistry._looks_like_error({"ok": False, "stdout": ""}) is True
    assert ToolRegistry._looks_like_error({"returncode": 1}) is True
    assert ToolRegistry._looks_like_error({"status": "error"}) is True
    assert ToolRegistry._looks_like_error({"error_code": "APPROVAL_REQUIRED", "error": "approval_required"}) is False
    assert ToolRegistry._looks_like_error({"ok": True, "stdout": "error log clean"}) is False


def test_lessons_distill_user_correction_is_directed_only(tmp_path):
    from core.reasoning.lessons import LessonsStore

    store = LessonsStore(str(tmp_path / "memory.db"))
    assert store.distill_user_correction("what went wrong with the build?") is None
    assert store.distill_user_correction("as I said, run the tests") is None
    assert store.distill_user_correction("Please summarize the doc") is None
    assert store.distill_user_correction("check whether the code is wrong?") is None
    res = store.distill_user_correction("That's wrong, the price is 49 not 99")
    assert res and res.get("success")


def test_constitution_noop_amendment_does_not_bump_version(tmp_path):
    manager = ConstitutionManager(str(tmp_path / "constitution.json"))
    v0 = manager.current_version()
    amendment = {
        "id": "amend_noop",
        "target": "rule",
        "rule_key": "reconvene_on_failures",
        "change": "1",
        "reason": "test",
    }
    first = manager.propose(amendment, source="reflection")
    assert first.get("success") and first.get("version") == v0 + 1
    assert not first.get("unchanged")
    log_before = manager.log_path.read_text(encoding="utf-8").count("amendment_applied")

    again = {
        "id": "amend_noop_2",
        "target": "rule",
        "rule_key": "reconvene_on_failures",
        "change": "1",
        "reason": "same value again",
    }
    second = manager.propose(again, source="reflection")
    assert second.get("success") and second.get("unchanged") is True
    assert second.get("version") == v0 + 1
    assert manager.current_version() == v0 + 1
    assert manager.log_path.read_text(encoding="utf-8").count("amendment_applied") == log_before
    assert not (tmp_path / "constitution_v3.json").exists()


def test_meta_reflection_branches_on_structured_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("ROVER_DATA_DIR", str(tmp_path))
    from core.counsel import meta as meta_module

    manager = ConstitutionManager(str(tmp_path / "constitution.json"))
    monkeypatch.setattr(meta_module, "constitution", manager)
    meta = meta_module.MetaCounsel()
    critic_before = next(m["persona"] for m in manager.load()["members"] if m["role"] == "critic")
    rule_before = manager.load()["rules"]["reconvene_on_failures"]

    # A tool failure that merely quotes the word "wrong" is not a user correction.
    only_tool = {
        "mistakes": ['Tool web_search failed: page said "wrong"'],
        "user_corrections": [],
        "tool_failures": [{"tool": "web_search", "content": "wrong"}],
        "tool_failures_count": 1,
    }
    meta.propose_from_reflection(only_tool)
    doc = manager.load()
    assert doc["members"][[m["role"] for m in doc["members"]].index("critic")]["persona"] == critic_before
    assert doc["rules"]["reconvene_on_failures"] != rule_before
    rule_after = doc["rules"]["reconvene_on_failures"]

    # A real correction with no tool failure only touches the critic prompt.
    only_correction = {
        "mistakes": ["User correction: no, not that file"],
        "user_corrections": [{"user_said": "no, not that file"}],
        "tool_failures": [],
        "tool_failures_count": 0,
    }
    meta.propose_from_reflection(only_correction)
    doc = manager.load()
    assert doc["members"][[m["role"] for m in doc["members"]].index("critic")]["persona"] != critic_before
    assert doc["rules"]["reconvene_on_failures"] == rule_after


def test_controller_record_reflection_dedupes_repeated_mistakes(tmp_path):
    controller = SelfImprovementController(tmp_path / "evolution.jsonl")
    reflection = {"mistakes": ["Tool browser failed: timeout"]}
    improvements = [{"mistake": "Tool browser failed: timeout", "suggested_fix": "retry with fallback"}]

    first = controller.record_reflection(reflection, improvements)
    assert first["proposals"] == 1
    assert first["skipped_duplicates"] == 0

    second = controller.record_reflection(reflection, improvements)
    assert second["proposals"] == 0
    assert second["skipped_duplicates"] == 1
    assert controller.status()["proposals"] == 1
    assert len(controller.history(100)) == 1


def test_controller_history_is_bounded(tmp_path):
    controller = SelfImprovementController(tmp_path / "evolution.jsonl")
    controller._history_path.write_text(
        "\n".join(json.dumps({"row": i}) for i in range(600)) + "\n", encoding="utf-8"
    )
    controller._append_history({"row": "last"})
    lines = controller._history_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 500
    assert json.loads(lines[-1])["row"] == "last"
    assert not controller._history_path.with_suffix(".json.tmp").exists()


def test_evolution_ledger_is_bounded(tmp_path):
    from core.evolution import ChangeAssessment, ChangeDecision, ChangeProposal, EvolutionLedger

    ledger = EvolutionLedger(tmp_path / "ledger.jsonl", max_lines=20)
    policy = __import__("core.evolution", fromlist=["EvolutionPolicy"]).EvolutionPolicy()
    for i in range(25):
        proposal = ChangeProposal(
            title=f"Change {i}",
            description="Add robust parsing and regression handling",
            files=["core/parser.py", "tests/test_parser.py"],
            tests=["pytest tests/test_parser.py"],
        )
        assessment = policy.assess(proposal)
        ledger.append(proposal, assessment)
    lines = ledger.path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 20
    assert json.loads(lines[0])["proposal"]["title"] == "Change 5"
    assert json.loads(lines[-1])["proposal"]["title"] == "Change 24"
    assert not (tmp_path / "ledger.jsonl.tmp").exists()


def test_search_how_to_improve_llm_error_is_not_an_improvement(monkeypatch):
    from core import models as models_module
    from tools import web_search as web_search_module

    monkeypatch.setattr(web_search_module, "web_search", lambda query, max_results=2: [])

    class BoomGateway:
        def chat(self, *args, **kwargs):
            raise RuntimeError("quota exceeded")

    monkeypatch.setattr(models_module, "get_model_gateway", lambda: BoomGateway())
    si = SelfImprovement.__new__(SelfImprovement)
    result = si.search_how_to_improve({"mistakes": ["Tool shell_execute failed: boom"]})
    assert result["improvements_searched"] == []
    assert result["improvements_count"] == 0
    assert len(result["errors"]) == 1
    assert "quota exceeded" in result["errors"][0]["error"]
    assert "Add error handling" not in json.dumps(result)


def test_run_idle_reflection_dedupes_seen_mistakes_and_locks(tmp_path, monkeypatch):
    monkeypatch.setenv("ROVER_DATA_DIR", str(tmp_path))
    from core.counsel import meta as meta_module
    from core.reasoning import lessons as lessons_module
    from core import self_improvement_controller as controller_module

    calls = {"search": 0, "fix": 0, "governance": 0, "meta": 0, "lessons": 0}

    class FakeController:
        def record_reflection(self, reflection, improvements):
            calls["governance"] += 1
            return {"proposals": 1}

    class FakeMeta:
        def propose_from_reflection(self, reflection, improvements_result):
            calls["meta"] += 1

    class FakeLessons:
        def distill_reflection(self, reflection):
            calls["lessons"] += 1

    monkeypatch.setattr(controller_module, "self_improvement_controller", FakeController())
    monkeypatch.setattr(meta_module, "meta_counsel", FakeMeta())
    monkeypatch.setattr(lessons_module, "lessons_store", FakeLessons())

    si = SelfImprovement()

    def fake_search(reflection):
        calls["search"] += 1
        return {
            "improvements_searched": [
                {"mistake": reflection["mistakes"][0], "suggested_fix": "use a fallback tool"}
            ]
        }

    def fake_fix(improvements, task_id=None):
        calls["fix"] += 1
        return {"fixes_applied": [{"mistake": improvements[0]["mistake"], "fix": "use a fallback tool"}]}

    si.search_how_to_improve = fake_search
    si.fix_itself_in_background = fake_fix

    trajectory = [
        {
            "role": "tool",
            "tool": "shell_execute",
            "content": 'shell_execute result: {"ok": false, "error": "boom"}',
        }
    ]
    first = si.run_idle_reflection(trajectory=trajectory, force=True)
    assert first["status"] == "completed"
    assert calls == {"search": 1, "fix": 1, "governance": 1, "meta": 1, "lessons": 1}
    assert len(si._load_history()) == 1
    assert si._load_seen(), "processed mistakes must be remembered"

    # The same trajectory reflected again must not re-search or re-propose.
    second = si.run_idle_reflection(trajectory=trajectory, force=True)
    assert second["status"] == "completed"
    assert calls == {"search": 1, "fix": 1, "governance": 1, "meta": 1, "lessons": 1}
    assert len(si._load_history()) == 1
    assert second["reflection"]["mistakes_count"] == 0

    # Last reflection persists across restarts.
    restarted = SelfImprovement()
    assert restarted.last_reflection is not None
    assert restarted.last_reflection["status"] == "completed"

    # Even force=True cannot overlap a running reflection.
    assert si._run_lock.acquire(blocking=False)
    try:
        busy = si.run_idle_reflection(trajectory=trajectory, force=True)
    finally:
        si._run_lock.release()
    assert busy["status"] == "already_reflecting"
    assert si.is_reflecting is False

    # A worker while another reflection holds the lock gets already_reflecting.
    outcomes = []
    assert si._run_lock.acquire(blocking=False)
    try:
        worker = threading.Thread(
            target=lambda: outcomes.append(si.run_idle_reflection(trajectory=trajectory, force=True))
        )
        worker.start()
        worker.join(timeout=10)
    finally:
        si._run_lock.release()
    assert not worker.is_alive()
    assert outcomes and outcomes[0]["status"] == "already_reflecting"
