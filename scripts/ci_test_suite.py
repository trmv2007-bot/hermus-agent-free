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
"""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree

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

    @property
    def failed(self) -> bool:
        return self.returncode != 0 or bool(self.error)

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

    The file is written by the pytest process in this job, but it is still an
    XML document read by CI. A DOCTYPE or ENTITY declaration is how an XML file
    asks the parser to expand entities (including local files in some parsers),
    and pytest never emits one, so a document that carries one is not parsed.
    """
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    head = raw[:65536].lower()
    if b"<!doctype" in head or b"<!entity" in head:
        return []
    try:
        tree = ElementTree.fromstring(raw)
    except ElementTree.ParseError:
        return []
    cases: list[Case] = []
    for case in tree.iter("testcase"):
        classname = case.get("classname") or ""
        name = case.get("name") or ""
        nodeid = f"{classname}::{name}" if classname else name
        outcome = "passed"
        message = ""
        child = next(iter(case), None)
        if child is not None:
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "failure":
                outcome = "failed"
            elif tag == "error":
                outcome = "error"
            elif tag == "skipped":
                outcome = "skipped"
            message = (child.get("message") or child.text or "").strip()
        try:
            duration = float(case.get("time") or 0.0)
        except ValueError:
            duration = 0.0
        cases.append(Case(nodeid=nodeid, outcome=outcome, message=message, time=duration))
    return cases


def run_batch(name: str, paths: list[str], results: Path, keep: bool) -> BatchResult:
    """One pytest invocation with its own home, XML file and log."""
    result = BatchResult(name=name, paths=paths)
    home = Path(tempfile.mkdtemp(prefix=f"hermus-ci-{name}-"))
    log_path = results / f"{name}.log"
    xml_path = results / f"{name}.xml"
    env = dict(os.environ)
    # Both variables are set in the same command, on purpose: a home without a
    # data dir falls back to the checkout's data/ and cross-contaminates runs.
    env["HERMUS_HOME"] = str(home)
    env["HERMUS_DATA_DIR"] = str(home / "data")
    env["HERMUS_NO_DOTENV"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    env.pop("HERMUS_ALLOW_REAL_HOME", None)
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
    started = time.monotonic()
    try:
        with log_path.open("w", encoding="utf-8", errors="replace") as log:
            log.write("$ " + " ".join(command) + "\n")
            log.write(f"HERMUS_HOME={env['HERMUS_HOME']}\nHERMUS_DATA_DIR={env['HERMUS_DATA_DIR']}\n\n")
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
            )
            assert process.stdout is not None
            for line in process.stdout:
                sys.stdout.write(line)
                log.write(line)
            result.returncode = process.wait()
    except OSError as exc:
        result.error = str(exc)
        result.returncode = 1
    finally:
        result.duration = time.monotonic() - started
        result.log = log_path
        result.xml = xml_path if xml_path.exists() else None
        if result.xml is not None:
            result.cases = parse_junit(result.xml)
        if not keep:
            shutil.rmtree(home, ignore_errors=True)
    return result


def first_line(text: str, limit: int = 300) -> str:
    line = " ".join(str(text or "").split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def summary_markdown(results: list[BatchResult], elapsed: float) -> str:
    totals = {"tests": 0, "failed": 0, "errors": 0, "skipped": 0, "passed": 0}
    for batch in results:
        for key, value in batch.counts().items():
            totals[key] += value
    verdict = "failed" if any(batch.failed for batch in results) else "passed"
    lines = [
        f"## Pytest — {verdict}",
        "",
        (
            f"{totals['passed']} passed, {totals['failed']} failed, {totals['errors']} errors, "
            f"{totals['skipped']} skipped in {elapsed:.0f}s across {len(results)} isolated batches."
        ),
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
    if failures:
        lines.extend(["", "### Failed", ""])
        for batch_name, case in failures:
            lines.append(f"- `{case.nodeid}` — {first_line(case.message)}")
        for batch in results:
            if batch.error:
                lines.append(f"- batch `{batch.name}` could not run: {first_line(batch.error)}")
    elif any(batch.failed for batch in results):
        lines.extend(["", "### Failed", "", "A batch exited nonzero without a failing test case; see its log artifact."])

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
        "--no-browser",
        action="store_true",
        help="skip the browser batch (for a local run while another thread owns the browser stub)",
    )
    args = parser.parse_args(argv)

    results_dir = Path(args.results_dir) if args.results_dir else Path(tempfile.mkdtemp(prefix="hermus-ci-results-"))
    results_dir.mkdir(parents=True, exist_ok=True)
    batches = build_batches(max(1, args.batches), include_browser=not args.no_browser)
    if not batches:
        print("no test files found under tests/", file=sys.stderr)
        return 2

    started = time.monotonic()
    results: list[BatchResult] = []
    for name, paths in batches:
        print(f"\n===== batch {name}: {len(paths)} path(s) =====", flush=True)
        results.append(run_batch(name, paths, results_dir, keep=args.keep_homes))
    elapsed = time.monotonic() - started

    summary = summary_markdown(results, elapsed)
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
