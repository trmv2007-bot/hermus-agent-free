#!/usr/bin/env python3
"""Run the test suite in isolated batches, and carry pytest's status to the step.

Why this exists
---------------
The hosted test step used to be::

    python -m pytest ... | tee /tmp/pytest.log

A pipeline reports the status of its *last* command, so the step reported
``tee``'s status. At 0ec07a3f the log said "15 failed, 2511 passed, 57 skipped"
and the job concluded success. The check could not fail.

This runner removes the pipe entirely. Each batch writes a JUnit XML file and a
plain log, and the process exits nonzero when any batch's pytest did. It also
gives every batch a fresh ``HERMUS_HOME`` / ``HERMUS_DATA_DIR`` pair, created
here in the job, because the suite cannot share one home: ``memory.db``,
permission records and onboarding state written by one suite leak into another,
and a shared home was how the malformed-database failures were produced.

Batches are chosen from the test files at run time, so adding a test file does
not silently leave it out. Browser tests run as their own batch. The remaining
files are dealt round-robin into ``--batches`` groups; every group still runs in
pytest's normal order and in its own home.

The step summary is written here, so a green run still says how many tests ran
and every skip is counted with its reason. A genuinely unrunnable test is
allowed to skip, but it is never silent and never deselected.

The browser batch is required in the hosted job (``--require-browser``): if it
was not built, produced no JUnit cases, or any test skipped because the
Playwright/Chromium runtime was missing, the run fails. Every batch also has a
deadline (``--browser-timeout`` / ``--batch-timeout``); a batch that passes it
is stopped with its process tree and named with its log, like a crash. A batch
that exits nonzero without a failing test case is a failed run, named by batch,
exit status and log — a native segfault that reads as "1735 passed" is exactly
the green this exists to prevent.
"""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from xml.parsers import expat

REPO = Path(__file__).resolve().parents[1]


@dataclass
class Case:
    nodeid: str
    outcome: str
    message: str = ""
    time: float = 0.0


@dataclass
class BatchResult:
    name: str
    paths: list[str]
    returncode: int = 0
    duration: float = 0.0
    log: Path | None = None
    xml: Path | None = None
    cases: list[Case] = field(default_factory=list)
    error: str = ""
    corrupt_databases: list[str] = field(default_factory=list)
    timeout: float = 0.0
    timed_out: bool = False
    required_failure: str = ""

    @property
    def failed(self) -> bool:
        return (
            self.returncode != 0
            or bool(self.error)
            or bool(self.corrupt_databases)
            or self.timed_out
            or bool(self.required_failure)
        )

    def counts(self) -> dict[str, int]:
        out = {"tests": len(self.cases), "failed": 0, "errors": 0, "skipped": 0, "passed": 0}
        for case in self.cases:
            if case.outcome == "failed":
                out["failed"] += 1
            elif case.outcome == "error":
                out["errors"] += 1
            elif case.outcome == "skipped":
                out["skipped"] += 1
            else:
                out["passed"] += 1
        return out


def _test_files() -> list[str]:
    root = REPO / "tests"
    if not root.is_dir():
        return []
    return sorted(str(path.relative_to(REPO)).replace(os.sep, "/") for path in root.glob("test_*.py"))


def build_batches(groups: int, *, include_browser: bool = True) -> list[tuple[str, list[str]]]:
    """The browser suite on its own, then the rest dealt round-robin."""
    batches: list[tuple[str, list[str]]] = []
    browser = REPO / "tests" / "browser"
    if include_browser and browser.is_dir():
        batches.append(("browser", ["tests/browser"]))
    files = _test_files()
    if files:
        count = max(1, groups)
        split: list[list[str]] = [[] for _ in range(count)]
        for index, name in enumerate(files):
            split[index % count].append(name)
        for index, paths in enumerate(split, start=1):
            if paths:
                batches.append((f"unit-{index}", paths))
    return batches


def parse_junit(path: Path) -> list[Case]:
    """Read pytest's JUnit XML into one record per test case.

    Expat is used directly instead of ``xml.etree.ElementTree.parse`` so the
    reader can refuse the features that turn XML into a file-read primitive:
    a document type declaration, an entity declaration, or an attempt to fetch
    an external entity raises before any element is built. pytest never emits
    any of them, so a report that does is not trusted.
    """
    try:
        raw = path.read_bytes()
    except OSError:
        return []

    cases: list[Case] = []
    stack: list[str] = []
    current: dict[str, str] | None = None

    def start(name: str, attrs: dict[str, str]) -> None:
        nonlocal current
        stack.append(name)
        if name == "testcase":
            current = {
                "classname": attrs.get("classname") or "",
                "name": attrs.get("name") or "",
                "time": attrs.get("time") or "0",
                "outcome": "passed",
                "message": "",
            }
            cases.append(current)
        elif current is not None and len(stack) >= 2 and stack[-2] == "testcase":
            mapped = {"failure": "failed", "error": "error", "skipped": "skipped"}.get(name)
            if mapped:
                current["outcome"] = mapped
                current["message"] = attrs.get("message") or ""

    def end(name: str) -> None:
        nonlocal current
        stack.pop()
        if name == "testcase":
            current = None

    def characters(data: str) -> None:
        if current is not None and current["outcome"] != "passed" and not current["message"].strip():
            current["message"] += data

    def refuse(*_args) -> None:
        raise ValueError("JUnit reports must not declare a DTD or an entity")

    parser = expat.ParserCreate()
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = characters
    parser.StartDoctypeDeclHandler = refuse
    parser.EntityDeclHandler = refuse
    parser.ExternalEntityRefHandler = lambda *_args: 0
    parser.SkippedEntityHandler = refuse
    try:
        parser.Parse(raw, True)
    except (expat.ExpatError, ValueError):
        return []

    out: list[Case] = []
    for item in cases:
        nodeid = f"{item['classname']}::{item['name']}" if item["classname"] else item["name"]
        try:
            duration = float(item["time"])
        except ValueError:
            duration = 0.0
        out.append(
            Case(
                nodeid=nodeid,
                outcome=item["outcome"],
                message=" ".join(item["message"].split()),
                time=duration,
            )
        )
    return out


def _stop_tree(process: subprocess.Popen) -> None:
    """Stop a batch and everything it started.

    pytest's own exit is not enough: a gateway or a model stub it spawned can
    keep the output pipe open past the deadline. On POSIX the batch leads its
    own session, so the whole group can be killed; on Windows ``taskkill /T``
    walks the child tree.
    """
    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
        else:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        try:
            process.kill()
        except OSError:
            pass


def exit_status(returncode: int) -> str:
    """Name a return code, including the signal that killed pytest."""
    if returncode >= 0:
        return f"exit status {returncode}"
    number = -returncode
    try:
        name = signal.Signals(number).name
    except ValueError:  # pragma: no cover - a platform without this signal
        name = f"signal {number}"
    return f"exit status {returncode} ({name})"


def batch_environment(
    name: str,
    home: Path,
    guard_log: Path,
    *,
    db_guard: bool,
    inherited: dict[str, str] | None = None,
) -> dict[str, str]:
    """The exact environment one batch's pytest gets.

    A browser test starts real gateways. The unit job's sandbox/model policy and
    a developer's pooled key are not part of the room it tests: a gateway that
    inherits them can answer from another endpoint and make the same tree pass
    on one machine and fail on the runner. The browser fixtures set the home,
    model and local endpoint they intend to use; nothing else from the caller's
    ``HERMUS_*`` environment belongs in that decision. Unit batches keep the
    job's values because some of them are the thing under test.
    """
    env = dict(os.environ if inherited is None else inherited)
    if name == "browser":
        env = {key: value for key, value in env.items() if not key.startswith("HERMUS_")}
    # Both variables are set in the same command, on purpose: a home without a
    # data dir falls back to the checkout's data/ and cross-contaminates runs.
    env["HERMUS_HOME"] = str(home)
    env["HERMUS_DATA_DIR"] = str(home / "data")
    env["HERMUS_NO_DOTENV"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    env.pop("HERMUS_ALLOW_REAL_HOME", None)
    if db_guard:
        env["HERMUS_DB_GUARD"] = "1"
        env["HERMUS_DB_GUARD_LOG"] = str(guard_log)
    else:
        env.pop("HERMUS_DB_GUARD", None)
        env.pop("HERMUS_DB_GUARD_LOG", None)
    return env


def run_batch(
    name: str,
    paths: list[str],
    results: Path,
    keep: bool,
    db_guard: bool = False,
    timeout: float = 0.0,
) -> BatchResult:
    """One pytest invocation with its own home, XML file, log and deadline."""
    result = BatchResult(name=name, paths=paths, timeout=timeout)
    home = Path(tempfile.mkdtemp(prefix=f"hermus-ci-{name}-"))
    log_path = results / f"{name}.log"
    xml_path = results / f"{name}.xml"
    guard_log = results / f"{name}.db-guard.log"
    env = batch_environment(name, home, guard_log, db_guard=db_guard)
    command = [
        sys.executable,
        "-m",
        "pytest",
        *paths,
        "-q",
        "--tb=short",
        "-rf",
        f"--junitxml={xml_path}",
    ]
    session_kwargs = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    started = time.monotonic()
    process: subprocess.Popen | None = None
    expired = threading.Event()

    def expire() -> None:
        if process is not None and process.poll() is None:
            expired.set()
            _stop_tree(process)

    timer = threading.Timer(timeout, expire) if timeout > 0 else None
    if timer is not None:
        timer.daemon = True
        timer.start()
    try:
        with log_path.open("w", encoding="utf-8", errors="replace") as log:
            log.write("$ " + " ".join(command) + "\n")
            log.write(f"HERMUS_HOME={env['HERMUS_HOME']}\nHERMUS_DATA_DIR={env['HERMUS_DATA_DIR']}\n")
            if timeout > 0:
                log.write(f"timeout={timeout:.0f}s\n")
            log.write("\n")
            log.flush()
            process = subprocess.Popen(
                command,
                cwd=str(REPO),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                **session_kwargs,
            )
            assert process.stdout is not None
            for line in process.stdout:
                sys.stdout.write(line)
                log.write(line)
            result.returncode = process.wait()
            if expired.is_set() and result.returncode != 0:
                result.timed_out = True
                result.error = f"the batch exceeded its {timeout:.0f}s timeout; its process tree was stopped"
                log.write(f"\n{result.error}\n")
    except OSError as exc:
        result.error = str(exc)
        result.returncode = 1
    finally:
        if timer is not None:
            timer.cancel()
        if process is not None and process.poll() is None:
            _stop_tree(process)
            process.wait()
        result.duration = time.monotonic() - started
        result.log = log_path
        result.xml = xml_path if xml_path.exists() else None
        if result.xml is not None:
            result.cases = parse_junit(result.xml)
        if guard_log.exists():
            result.corrupt_databases = [
                line for line in guard_log.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip()
            ]
        if not keep:
            shutil.rmtree(home, ignore_errors=True)
    return result


def first_line(text: str, limit: int = 300) -> str:
    line = " ".join(str(text or "").split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def require_browser_ran(results: list[BatchResult]) -> BatchResult:
    """Make the required job prove the browser module executed.

    A laptop without browsers may skip the module; the hosted job may not. No
    browser batch, an empty JUnit report, every test skipped, or any skip whose
    reason is a missing Playwright/Chromium is a failure of the job's contract.
    Other skips stay the test's own business and are counted in the summary.
    """
    browser = next((batch for batch in results if batch.name == "browser"), None)
    if browser is None:
        missing = BatchResult(name="browser", paths=[])
        missing.required_failure = "the browser batch was not built, so tests/browser never ran"
        return missing
    counts = browser.counts()
    runtime_skips = [
        case
        for case in browser.cases
        if case.outcome == "skipped" and ("chromium unavailable" in case.message or "playwright not installed" in case.message)
    ]
    if counts["tests"] == 0:
        reason = "the browser batch produced no JUnit test cases"
        if browser.returncode:
            reason += f"; pytest {exit_status(browser.returncode)}"
        browser.required_failure = reason
    elif runtime_skips:
        browser.required_failure = (
            f"the browser runtime was unavailable: {len(runtime_skips)} of {counts['tests']} tests skipped — "
            f"{first_line(runtime_skips[0].message)}"
        )
    elif counts["tests"] - counts["skipped"] == 0:
        browser.required_failure = f"the browser batch executed no tests: all {counts['tests']} skipped"
    return browser


def browser_summary(results: list[BatchResult], *, required: bool = False) -> str:
    """One line that says whether the browser suite really executed."""
    browser = next((batch for batch in results if batch.name == "browser"), None)
    if browser is None or not browser.paths:
        if required:
            return "**Browser suite: not run.** No browser batch was built; the required job fails."
        return "Browser suite: not run (this run asked for no browser batch)."
    counts = browser.counts()
    executed = counts["tests"] - counts["skipped"]
    parts = [f"Browser suite: {executed} of {counts['tests']} executed, {counts['skipped']} skipped, {browser.duration:.0f}s"]
    if browser.timeout > 0:
        parts.append(f"timeout {browser.timeout:.0f}s")
    line = ", ".join(parts) + "."
    if browser.required_failure:
        line += f" **FAILED: {first_line(browser.required_failure)}**"
    elif browser.failed:
        line += " **FAILED** (see its log)."
    elif executed == 0:
        line += " No browser test executed in this run."
    else:
        line += " Chromium ran."
    return line


def summary_markdown(results: list[BatchResult], elapsed: float, *, required_browser: bool = False) -> str:
    totals = {"tests": 0, "failed": 0, "errors": 0, "skipped": 0, "passed": 0}
    for batch in results:
        for key, value in batch.counts().items():
            totals[key] += value
    verdict = "failed" if any(batch.failed for batch in results) else "passed"
    lines = [
        f"## Pytest - {verdict}",
        "",
        (
            f"{totals['passed']} passed, {totals['failed']} failed, {totals['errors']} errors, "
            f"{totals['skipped']} skipped in {elapsed:.0f}s across {len(results)} isolated batches."
        ),
        "",
        browser_summary(results, required=required_browser),
        "",
        "| batch | result | tests | failed | errors | skipped | seconds |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for batch in results:
        counts = batch.counts()
        state = "FAIL" if batch.failed else "pass"
        lines.append(
            f"| {batch.name} | {state} | {counts['tests']} | {counts['failed']} | "
            f"{counts['errors']} | {counts['skipped']} | {batch.duration:.0f} |"
        )

    failures = [(batch.name, case) for batch in results for case in batch.cases if case.outcome in ("failed", "error")]
    corrupt = [line for batch in results for line in batch.corrupt_databases]
    if corrupt:
        lines.extend(["", "### Corrupt product database", "", "A test left a SQLite database malformed; the batch is failed."])
        lines.extend(f"- `{line}`" for line in corrupt)

    if failures or any(batch.failed for batch in results):
        lines.extend(["", "### Failed", ""])
        for batch_name, case in failures:
            lines.append(f"- `{case.nodeid}` — {first_line(case.message)}")
        for batch in results:
            if not batch.failed:
                continue
            counts = batch.counts()
            case_failures = counts["failed"] + counts["errors"]
            log_name = batch.log.name if batch.log is not None else "missing log"
            if batch.required_failure:
                lines.append(
                    f"- batch `{batch.name}` did not satisfy its required contract: "
                    f"{first_line(batch.required_failure)} — log `{log_name}` in the `pytest-results` artifact"
                )
            if batch.timed_out:
                lines.append(
                    f"- batch `{batch.name}` timed out after {batch.timeout:.0f}s and its process tree was stopped; "
                    f"{counts['tests']} tests recorded, {case_failures} failed or errored — "
                    f"log `{log_name}` in the `pytest-results` artifact"
                )
            elif batch.error:
                lines.append(
                    f"- batch `{batch.name}` could not run ({exit_status(batch.returncode)}): "
                    f"{first_line(batch.error)} — log `{log_name}` in the `pytest-results` artifact"
                )
            elif batch.returncode != 0 and case_failures == 0:
                lines.append(
                    f"- batch `{batch.name}` exited with {exit_status(batch.returncode)} after "
                    f"{batch.duration:.0f}s without a failing test case; the run fails — "
                    f"log `{log_name}` in the `pytest-results` artifact"
                )
            if batch.corrupt_databases and not (batch.timed_out or batch.error):
                lines.append(f"- batch `{batch.name}` left {len(batch.corrupt_databases)} corrupt database record(s); see above")

    skipped = [(batch.name, case) for batch in results for case in batch.cases if case.outcome == "skipped"]
    if skipped:
        by_reason: dict[str, list[str]] = {}
        for _batch_name, case in skipped:
            by_reason.setdefault(first_line(case.message) or "no reason recorded", []).append(case.nodeid)
        lines.extend(["", f"### Skipped ({len(skipped)})", "", "| reason | count |", "|---|---:|"])
        for reason, nodes in sorted(by_reason.items(), key=lambda item: (-len(item[1]), item[0])):
            lines.append(f"| {reason} | {len(nodes)} |")
        lines.extend(["", "<details><summary>Every skipped test</summary>", ""])
        for reason, nodes in sorted(by_reason.items()):
            lines.append(f"- **{reason}**")
            lines.extend(f"  - `{node}`" for node in nodes)
        lines.extend(["", "</details>"])

    lines.extend(
        [
            "",
            "### Environment",
            "",
            f"- Python {platform.python_version()} on {platform.platform()}",
            f"- SQLite {sqlite_version()}",
            "- Batch homes: one fresh temporary home per batch, removed after it ran",
        ]
    )
    return "\n".join(lines) + "\n"


def sqlite_version() -> str:
    try:
        import sqlite3

        return sqlite3.sqlite_version
    except Exception:  # noqa: BLE001 - reporting must never fail the run
        return "unavailable"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batches", type=int, default=3, help="groups for the non-browser test files (default: 3)")
    parser.add_argument(
        "--results-dir",
        default=os.environ.get("HERMUS_CI_RESULTS") or "",
        help="where JUnit XML and logs are written (default: a temporary directory)",
    )
    parser.add_argument("--keep-homes", action="store_true", help="leave the per-batch HERMUS_HOME on disk for inspection")
    parser.add_argument(
        "--db-guard",
        action="store_true",
        help="check the product memory database after every test and name the first test that leaves it corrupt",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="skip the browser batch (for a local run while another thread owns the browser stub)",
    )
    parser.add_argument(
        "--require-browser",
        action="store_true",
        help="fail unless the browser batch really executed (the hosted job passes this)",
    )
    parser.add_argument(
        "--batch-timeout",
        type=float,
        default=900.0,
        help="seconds one non-browser batch may run before its process tree is stopped (0: no limit; default 900)",
    )
    parser.add_argument(
        "--browser-timeout",
        type=float,
        default=900.0,
        help="seconds the browser batch may run before its process tree is stopped (0: no limit; default 900)",
    )
    args = parser.parse_args(argv)
    if args.no_browser and args.require_browser:
        parser.error("--require-browser cannot be combined with --no-browser")

    results_dir = Path(args.results_dir) if args.results_dir else Path(tempfile.mkdtemp(prefix="hermus-ci-results-"))
    results_dir.mkdir(parents=True, exist_ok=True)
    batches = build_batches(max(1, args.batches), include_browser=not args.no_browser)
    if not batches:
        print("no test files found under tests/", file=sys.stderr)
        return 2

    started = time.monotonic()
    results: list[BatchResult] = []
    for name, paths in batches:
        timeout = args.browser_timeout if name == "browser" else args.batch_timeout
        limit = f", timeout {timeout:.0f}s" if timeout > 0 else ""
        print(f"\n===== batch {name}: {len(paths)} path(s){limit} =====", flush=True)
        results.append(run_batch(name, paths, results_dir, keep=args.keep_homes, db_guard=args.db_guard, timeout=timeout))
    if args.require_browser:
        browser = require_browser_ran(results)
        if not any(batch is browser for batch in results):
            results.append(browser)
    elapsed = time.monotonic() - started

    summary = summary_markdown(results, elapsed, required_browser=args.require_browser)
    print("\n" + summary, flush=True)
    summary_path = results_dir / "summary.md"
    summary_path.write_text(summary, encoding="utf-8")
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as handle:
            handle.write(summary)
    print(f"results: {results_dir}", flush=True)

    return 0 if all(not batch.failed for batch in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
