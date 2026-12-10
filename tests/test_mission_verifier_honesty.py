"""A mission may only report success it has actually seen.

The 8 Dec audit found the worst failure in the product: a mission that wrote
nothing reported ``100%`` progress, ``Behavioral: 100%`` and a completed state.
The mechanism was a chain of empty-set passes — every layer scored "nothing to
check" as a perfect score:

* ``GenericVerifier`` treated any non-empty model prose as a verified output;
* ``PythonVerifier`` scored 1.0 with no Python files to parse;
* the critic's code review returned 100 ("nothing submitted for review");
* ``verify_outcome`` counted the verifier's own ``marker_scan: clean`` record as
  "executable proof";
* ``MissionEngine`` then reported ``Produced 0 verified deliverables`` and set
  ``progress_pct = 100`` from completed DAG nodes (steps attempted).

These tests lock the rule: no verified deliverable, no completion; the
percentage comes from deliverables whose bytes are on disk, never from steps
attempted.
"""

from __future__ import annotations

from pathlib import Path

from core.critic import CriticVerdict, critic_manager
from core.mission import MissionEngine, MissionState
from core.verifier_registry import GenericVerifier, PythonVerifier


def test_mission_with_no_deliverable_does_not_complete_or_claim_success(tmp_path):
    def plan_only_executor(node, parent_ctx):
        # What a model does when it mistakes its plan for the work: prose, no
        # tools, no files, no executed test.
        return {
            "success": True,
            "output": "Plan: I will write the report, run the tests and verify the result.",
            "evidence": [{"stage": node.role, "status": "executed"}],
        }

    engine = MissionEngine(executor=plan_only_executor, storage_dir=tmp_path / "missions")
    report = engine.start_mission(
        goal="Create a report at report.md",
        requirements=["Create report.md"],
        domain="generic",
        budget_steps=8,
        max_repairs=1,
    )

    assert report.state != MissionState.COMPLETED.value
    assert report.progress_pct < 100
    assert report.artifacts == []
    assert "Behavioral: 100%" not in report.final_proof
    assert "Produced 0 verified deliverables" not in report.final_proof
    for requirement in report.requirements:
        assert requirement.satisfied is False


def test_generic_verifier_does_not_treat_prose_as_proof(tmp_path):
    result = GenericVerifier().verify(
        {
            "task": "Create a report at report.md",
            "workspace_dir": str(tmp_path),
            "output": "Plan: I will write the report to report.md.",
            "artifacts": [],
        }
    )

    assert result.verified is False
    assert result.behavioral_score < 1.0
    assert result.errors


def test_python_verifier_with_nothing_to_parse_is_not_verified(tmp_path):
    result = PythonVerifier().verify(
        {
            "task": "Write a Python module",
            "workspace_dir": str(tmp_path),
            "files_modified": [],
            "output": "No errors.",
        }
    )

    assert result.verified is False
    assert result.structural_verified is False
    assert any("no python" in error.lower() for error in result.errors)


def test_critic_does_not_approve_an_empty_submission():
    review = critic_manager.review_code("Create a report", {}, ["Create report.md"])
    assert review.verdict != CriticVerdict.APPROVED.value
    assert review.score < 80

    outcome = critic_manager.verify_outcome(
        task="Create a report",
        execution_log="Plan: I will write the report.",
        artifacts=[],
        requirements=["Create report.md"],
        verification_evidence=[{"type": "behavioral", "check": "marker_scan", "status": "clean"}],
    )
    assert outcome.verdict == CriticVerdict.REJECTED.value


def test_a_missing_or_empty_file_is_not_a_deliverable(tmp_path):
    def broken_artifact_executor(node, parent_ctx):
        # A claim of an artifact is not the artifact. The path never exists.
        if node.role == "coder":
            return {
                "success": True,
                "output": "Wrote report.md with the findings.",
                "artifacts": [str(tmp_path / "report.md")],
            }
        return {"success": True, "output": f"stage {node.role} finished", "artifacts": []}

    engine = MissionEngine(executor=broken_artifact_executor, storage_dir=tmp_path / "missions")
    report = engine.start_mission(
        goal="Create a report at report.md",
        requirements=["Create report.md"],
        domain="generic",
        budget_steps=8,
        max_repairs=1,
    )

    assert report.state != MissionState.COMPLETED.value
    assert report.progress_pct < 100
    empty = tmp_path / "empty.md"
    empty.write_bytes(b"")
    assert empty.exists() and empty.stat().st_size == 0


def test_only_a_readable_file_counts_toward_the_percentage(tmp_path):
    """The completion percentage is measured, not narrated.

    A real deliverable makes the mission complete; an empty file and a
    directory named like a file are not deliverables and do not count.
    """

    def deliverable_executor(node, parent_ctx):
        if node.role == "coder":
            scope = engine._tls.scope
            root = scope.mission_workspace_root(scope.mission_id)
            (root / "report.md").write_text("# Report\n\nReal bytes on disk.\n", encoding="utf-8")
            (root / "empty.md").write_bytes(b"")
            (root / "folder.md").mkdir(exist_ok=True)
            return {"success": True, "output": "Wrote report.md"}
        return {"success": True, "output": f"stage {node.role} finished"}

    engine = MissionEngine(executor=deliverable_executor, storage_dir=tmp_path / "missions")
    report = engine.start_mission(
        goal="Create a report at report.md",
        requirements=["Create report.md"],
        domain="generic",
        budget_steps=12,
        max_repairs=1,
    )

    names = [Path(p).name for p in report.artifacts]
    assert "report.md" in names
    assert "empty.md" not in names
    assert "folder.md" not in names
    assert report.state == MissionState.COMPLETED.value
    assert report.progress_pct == 100
