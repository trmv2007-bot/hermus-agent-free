#!/usr/bin/env python3
"""Run the dependency audit CI runs, with a dated exception list it can read.

The security job used to run ``pip-audit -r requirements.txt`` directly. When
the advisory database gains a finding on a transitive package that has no fixed
version, that step turns every pull request red — including ones that never
touch a dependency — and the usual ways out (``|| true``, dropping
``-r requirements.txt``, ``--ignore-vuln`` for an id regardless of package or
version, ``continue-on-error``) stop the audit from failing at all.

This runs the same audit and adds one narrow mechanism: an advisory is excused
only when ``.github/audit-exceptions.json`` carries an entry that matches *all
of* the advisory id (or one of its aliases), the package **and** the installed
version, and whose ``review_by`` date has not passed. Everything else fails the
job: a new id, the same id on another package, a different version of the same
package, an expired entry, or an unreadable exception file.

Run it the way CI does::

    python scripts/dependency_audit.py

Exit codes: 0 = no unlisted advisory, 1 = an advisory is not covered by an
unexpired exception, 2 = the audit could not be run (unresolvable tree, missing
pip-audit, or an unreadable exception file).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import textwrap
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REQUIREMENTS = ROOT / "requirements.txt"
DEFAULT_EXCEPTIONS = ROOT / ".github" / "audit-exceptions.json"

EXIT_OK = 0
EXIT_UNLISTED = 1
EXIT_CANNOT_AUDIT = 2

REQUIRED_FIELDS = ("id", "package", "version", "reason", "written", "review_by")


class AuditToolError(Exception):
    """pip-audit itself could not produce a result."""


class ExceptionFileError(Exception):
    """The exception file exists but cannot be trusted."""


@dataclass(frozen=True)
class ExcusedAdvisory:
    """One advisory that is allowed to be present, for one package version."""

    id: str
    package: str
    version: str
    written: date
    review_by: date
    reason: str
    evidence: str = ""

    def covers(self, package: str, version: str, vuln: dict[str, Any]) -> bool:
        ids = {vuln.get("id"), *vuln.get("aliases", [])}
        return canonical(self.package) == canonical(package) and self.version == version and self.id in ids

    def expired(self, today: date) -> bool:
        return today > self.review_by


def canonical(name: str) -> str:
    """PEP 503 normalisation, so ``ruamel.yaml`` and ``ruamel_yaml`` agree."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _date(entry: dict[str, Any], field: str, where: str) -> date:
    raw = entry.get(field)
    try:
        return date.fromisoformat(str(raw))
    except (TypeError, ValueError):
        raise ExceptionFileError(f"{where}: {field}={raw!r} is not an ISO date (YYYY-MM-DD)") from None


def load_exceptions(path: Path) -> list[ExcusedAdvisory]:
    """Read the exception file. Absent means no exceptions; malformed is fatal.

    A missing file is not an error — an audit with nothing excused is the
    strictest possible audit. A file that exists but cannot be understood is an
    error, because silently ignoring a mistyped entry would excuse nothing while
    looking like it excused something.
    """
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ExceptionFileError(f"{path}: cannot be read as JSON ({exc})") from None
    entries = payload.get("exceptions") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        raise ExceptionFileError(f"{path}: expected an object with an 'exceptions' list")

    loaded: list[ExcusedAdvisory] = []
    for index, entry in enumerate(entries):
        where = f"{path}[exceptions][{index}]"
        if not isinstance(entry, dict):
            raise ExceptionFileError(f"{where}: expected an object")
        missing = [field for field in REQUIRED_FIELDS if not str(entry.get(field) or "").strip()]
        if missing:
            raise ExceptionFileError(f"{where}: missing {', '.join(missing)}")
        loaded.append(
            ExcusedAdvisory(
                id=str(entry["id"]).strip(),
                package=str(entry["package"]).strip(),
                version=str(entry["version"]).strip(),
                written=_date(entry, "written", where),
                review_by=_date(entry, "review_by", where),
                reason=str(entry["reason"]).strip(),
                evidence=str(entry.get("evidence") or "").strip(),
            )
        )
    return loaded


def run_pip_audit(requirements: Path) -> dict[str, Any]:
    """``pip-audit -r requirements.txt`` as JSON, or AuditToolError."""
    command = [
        sys.executable,
        "-m",
        "pip_audit",
        "-r",
        str(requirements),
        "-f",
        "json",
        "--aliases",
        "--progress-spinner",
        "off",
    ]
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=900, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise AuditToolError(f"could not run pip-audit: {exc}") from None
    output = (proc.stdout or "").strip()
    if not output:
        detail = (proc.stderr or "").strip().splitlines()[-3:]
        raise AuditToolError(
            "pip-audit produced no JSON (exit {code}): {detail}".format(
                code=proc.returncode, detail=" | ".join(detail) or "no output"
            )
        )
    try:
        return json.loads(output)
    except json.JSONDecodeError as exc:
        raise AuditToolError(f"pip-audit output was not JSON ({exc})") from None


def _advisories(payload: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    found: list[tuple[str, str, dict[str, Any]]] = []
    for dependency in payload.get("dependencies") or []:
        if dependency.get("skip_reason") or "version" not in dependency:
            continue  # skipped dependency: pip-audit could not resolve it, nothing to judge
        for vuln in dependency.get("vulns") or []:
            found.append((str(dependency["name"]), str(dependency["version"]), vuln))
    return found


def _block(indent: str, label: str, text: str) -> None:
    """One wrapped, indented paragraph — a reader judges the exception from this log."""
    wrapped = textwrap.fill(" ".join(text.split()), width=104, subsequent_indent=" " * (len(indent) + len(label) + 2))
    print(f"{indent}{label}: {wrapped}")


def audit(
    requirements: Path = DEFAULT_REQUIREMENTS,
    exceptions_path: Path = DEFAULT_EXCEPTIONS,
    *,
    today: date | None = None,
    runner: Callable[[Path], dict[str, Any]] = run_pip_audit,
) -> int:
    today = today or date.today()
    try:
        excused = load_exceptions(exceptions_path)
    except ExceptionFileError as exc:
        print(f"dependency audit: FAILED — {exc}", file=sys.stderr)
        return EXIT_CANNOT_AUDIT
    try:
        payload = runner(requirements)
    except AuditToolError as exc:
        print(f"dependency audit: FAILED — {exc}", file=sys.stderr)
        return EXIT_CANNOT_AUDIT

    advisories = _advisories(payload)
    covered: list[tuple[str, str, dict[str, Any], ExcusedAdvisory]] = []
    unlisted: list[tuple[str, str, dict[str, Any]]] = []
    expired_hits: list[tuple[str, str, dict[str, Any], ExcusedAdvisory]] = []

    for package, version, vuln in advisories:
        matches = [entry for entry in excused if entry.covers(package, version, vuln)]
        live = [entry for entry in matches if not entry.expired(today)]
        if live:
            covered.append((package, version, vuln, live[0]))
        else:
            unlisted.append((package, version, vuln))
            expired_hits.extend((package, version, vuln, entry) for entry in matches)

    print(f"dependency audit: {Path(requirements).name}, exceptions from {exceptions_path}")
    print(f"  advisories reported: {len(advisories)}, excused: {len(covered)}, unlisted: {len(unlisted)}")
    for package, version, vuln, entry in covered:
        print(
            f"  EXCUSED  {package} {version}  {vuln.get('id')}  "
            f"(written {entry.written.isoformat()}, review by {entry.review_by.isoformat()})"
        )
        _block("           ", "why", entry.reason)
        if entry.evidence:
            _block("           ", "evidence", entry.evidence)
    for package, version, vuln, entry in expired_hits:
        print(
            f"  EXPIRED  {package} {version}  {vuln.get('id')}: exception written {entry.written.isoformat()} "
            f"expired on {entry.review_by.isoformat()} — re-date it or remove the dependency"
        )
    if unlisted:
        for package, version, vuln in unlisted:
            fixed = ", ".join(vuln.get("fix_versions") or []) or "no fix published"
            print(f"  FAIL     {package} {version}  {vuln.get('id')}  ({fixed})")
        print(
            f"dependency audit: FAILED — {len(unlisted)} advisory(ies) not covered by an unexpired "
            f"exception in {exceptions_path}",
            file=sys.stderr,
        )
        return EXIT_UNLISTED

    print("dependency audit: no unlisted advisories")
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--requirements", type=Path, default=DEFAULT_REQUIREMENTS)
    parser.add_argument("--exceptions", type=Path, default=DEFAULT_EXCEPTIONS)
    args = parser.parse_args(argv)
    return audit(args.requirements, args.exceptions, runner=run_pip_audit)


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
