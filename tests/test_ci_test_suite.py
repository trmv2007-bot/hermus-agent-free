"""The batch runner's browser and crash contracts.

Two holes are pinned here. The hosted ``test`` job stayed green while all 48
``tests/browser`` tests skipped because the job installed no Chromium, so a room
regression could reach ``main`` unseen. And a batch that died of a native crash
reported ``1735 passed, 0 failed`` in the summary; only the process exit code
kept it honest, and the summary never named the batch or its log. The required
job now proves the browser module executed, and a nonzero exit without a failing
test is a named failure in the summary and the step.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from scripts import ci_test_suite as runner  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def test_browser_suite_is_its_own_first_batch():
    batches = runner.build_batches(3)

    assert batches[0] == ("browser", ["tests/browser"])
    assert [name for name, _paths in batches[1:]] == ["unit-1", "unit-2", "unit-3"]


def test_the_browser_batch_can_be_left_out_for_a_local_unit_run():
    batches = runner.build_batches(3, include_browser=False)

    assert [name for name, _paths in batches] == ["unit-1", "unit-2", "unit-3"]


def test_the_hosted_job_installs_and_requires_the_pinned_browser():
    workflow = (ROOT / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")
    dev_pin = re.search(r"^playwright==([0-9.]+)$", (ROOT / "requirements-dev.txt").read_text(encoding="utf-8"), re.M)
    workflow_pin = re.search(r'PLAYWRIGHT_VERSION:\s*"([0-9.]+)"', workflow)

    assert dev_pin is not None
    assert workflow_pin is not None
    assert dev_pin.group(1) == workflow_pin.group(1)
    assert "playwright install --with-deps chromium" in workflow
    assert "ci_test_suite.py" in workflow
    assert "--require-browser" in workflow


def test_the_browser_batch_does_not_inherit_the_unit_jobs_hermus_environment(tmp_path):
    inherited = {
        "PATH": "/bin",
        "HERMUS_SANDBOX": "local",
        "HERMUS_SANDBOX_NETWORK": "false",
        "HERMUS_ASK_POLICY": "allow",
        "HERMUS_POOLED_API_KEY": "a-developers-key",
        "HERMUS_MODEL": "pooled/pooled-model",
    }
    guard = tmp_path / "browser.db-guard.log"

    browser = runner.batch_environment("browser", tmp_path / "home", guard, db_guard=True, inherited=inherited)
    unit = runner.batch_environment("unit-1", tmp_path / "home", guard, db_guard=True, inherited=inherited)

    assert "HERMUS_SANDBOX" not in browser
    assert "HERMUS_SANDBOX_NETWORK" not in browser
    assert "HERMUS_ASK_POLICY" not in browser
    assert "HERMUS_POOLED_API_KEY" not in browser
    assert "HERMUS_MODEL" not in browser
    assert browser["HERMUS_HOME"] == str(tmp_path / "home")
    assert browser["HERMUS_DATA_DIR"] == str(tmp_path / "home" / "data")
    assert browser["HERMUS_DB_GUARD"] == "1"
    assert unit["HERMUS_SANDBOX"] == "local"
    assert unit["HERMUS_MODEL"] == "pooled/pooled-model"
    assert "HERMUS_POOLED_API_KEY" in unit


def test_a_nonzero_batch_without_a_failing_case_is_named_with_its_log():
    result = runner.BatchResult(
        name="unit-1",
        paths=["tests/test_example.py"],
        returncode=-11,
        duration=119,
        log=Path("/tmp/hermus-ci-results/unit-1.log"),
        cases=[runner.Case(nodeid="tests/test_example.py::test_ok", outcome="passed")],
    )

    summary = runner.summary_markdown([result], 119)

    assert "## Pytest - failed" in summary
    assert "batch `unit-1` exited with exit status -11 (SIGSEGV)" in summary
    assert "without a failing test case; the run fails" in summary
    assert "log `unit-1.log` in the `pytest-results` artifact" in summary


def test_a_batch_that_times_out_is_a_failure_with_its_log():
    result = runner.BatchResult(
        name="browser",
        paths=["tests/browser"],
        returncode=-9,
        duration=600,
        timeout=600,
        timed_out=True,
        error="the batch exceeded its 600s timeout; its process tree was stopped",
        log=Path("/tmp/hermus-ci-results/browser.log"),
    )

    summary = runner.summary_markdown([result], 600, required_browser=True)

    assert "batch `browser` timed out after 600s" in summary
    assert "log `browser.log` in the `pytest-results` artifact" in summary
    assert "Browser suite: 0 of 0 executed" in summary
    assert "**FAILED" in summary


def test_require_browser_fails_when_every_browser_test_skipped_for_a_missing_runtime():
    cases = [
        runner.Case(
            nodeid=f"tests/browser/test_room.py::test_{index}",
            outcome="skipped",
            message="chromium unavailable: Executable doesn't exist at /home/runner/.cache/ms-playwright",
        )
        for index in range(48)
    ]
    browser = runner.BatchResult(
        name="browser",
        paths=["tests/browser"],
        duration=4,
        log=Path("/tmp/hermus-ci-results/browser.log"),
        cases=cases,
    )

    assert runner.require_browser_ran([browser]) is browser
    assert browser.failed

    summary = runner.summary_markdown([browser], 4, required_browser=True)
    assert "**FAILED: the browser runtime was unavailable: 48 of 48 tests skipped" in summary
    assert "did not satisfy its required contract" in summary


def test_require_browser_fails_when_no_browser_batch_was_built():
    browser = runner.require_browser_ran([])

    assert browser.failed
    summary = runner.summary_markdown([browser], 1, required_browser=True)
    assert "**Browser suite: not run.**" in summary
    assert "the required job fails" in summary


def test_require_browser_accepts_a_real_run_and_counts_a_legitimate_skip():
    browser = runner.BatchResult(
        name="browser",
        paths=["tests/browser"],
        duration=212,
        log=Path("/tmp/hermus-ci-results/browser.log"),
        cases=[
            runner.Case(nodeid="tests/browser/test_room.py::test_room", outcome="passed"),
            runner.Case(
                nodeid="tests/browser/test_room.py::test_voice",
                outcome="skipped",
                message="needs a real Ollama install",
            ),
        ],
    )

    assert runner.require_browser_ran([browser]) is browser
    assert not browser.failed

    summary = runner.summary_markdown([browser], 212, required_browser=True)
    assert "Browser suite: 1 of 2 executed, 1 skipped, 212s." in summary
    assert "Chromium ran." in summary
    assert "**FAILED" not in summary


def test_no_browser_and_require_browser_cannot_be_combined():
    try:
        runner.main(["--no-browser", "--require-browser"])
    except SystemExit as exc:
        assert exc.code == 2
    else:  # pragma: no cover - argparse always exits
        raise AssertionError("--no-browser with --require-browser must be refused")


def test_a_batch_past_its_deadline_is_stopped_and_named(tmp_path):
    test_file = tmp_path / "test_hang.py"
    test_file.write_text("import time\n\ndef test_hang():\n    time.sleep(30)\n", encoding="utf-8")

    result = runner.run_batch("browser", [str(test_file)], tmp_path, keep=False, timeout=2.0)

    assert result.timed_out
    assert result.failed
    assert result.log is not None and result.log.exists()
    log_text = result.log.read_text(encoding="utf-8", errors="replace")
    assert "timeout=2s" in log_text
    assert "the batch exceeded its 2s timeout" in log_text

    summary = runner.summary_markdown([result], result.duration, required_browser=True)
    assert "batch `browser` timed out after 2s" in summary
