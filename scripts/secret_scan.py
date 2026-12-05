#!/usr/bin/env python3
"""Fail the security job on a committed credential, without failing on fixtures.

The old step was ``! grep -RInE '<broad assignment regex>' ... || true``. The
``|| true`` made it unable to fail, and the broad regex flagged test fixtures and
adjacent JavaScript string concatenations, so making it strict without changing
it would have turned every run red for lines that contain no secret.

This scan separates two questions:

* A credential-shaped token is a finding **anywhere**, tests included. These
  patterns are prefix/length-specific enough that ordinary fixtures do not match.
* A hardcoded ``api_key = "..."`` assignment is a finding **outside tests**. Test
  fixtures are allowed to contain fake keys; production source is not.

Findings print the path, line and pattern name, never the matched text, so the
job log cannot become the leak.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

TOKEN_PATTERNS = (
    ("private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("GitHub token", re.compile(r"ghp_[A-Za-z0-9]{30,}")),
    ("GitHub fine-grained token", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("AWS access key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("Google API key", re.compile(r"AIza[0-9A-Za-z_-]{35}")),
    ("Slack token", re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}")),
    ("OpenAI-style key", re.compile(r"sk-[A-Za-z0-9_-]{32,}")),
)

ASSIGNMENT_PATTERN = re.compile(r"(api[_-]?key|secret|password|token)\s*[:=]\s*[\"'][A-Za-z0-9_./+=-]{20,}[\"']")

SCAN_EVERYWHERE = ("core", "gateway", "tools", "tests", "hermus_cli", "scheduler", "android_companion")
SCAN_PRODUCTION = ("core", "gateway", "tools", "hermus_cli", "scheduler", "android_companion")

SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", ".mypy_cache", ".ruff_cache", ".pytest_cache", "data"}


def _files(roots: tuple[str, ...]):
    for name in roots:
        root = ROOT / name
        if not root.is_dir():
            continue
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix in {".pyc", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf"}:
                continue
            if any(part in SKIP_DIRS for part in path.parts):
                continue
            yield path


def _lines(path: Path):
    try:
        yield from path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return


def main() -> int:
    findings: list[str] = []

    for path in _files(SCAN_EVERYWHERE):
        for number, line in enumerate(_lines(path), start=1):
            for name, pattern in TOKEN_PATTERNS:
                if pattern.search(line):
                    findings.append(f"{path.relative_to(ROOT)}:{number}: {name}")
                    break

    production = list(_files(SCAN_PRODUCTION))
    for path in production:
        for number, line in enumerate(_lines(path), start=1):
            if ASSIGNMENT_PATTERN.search(line):
                findings.append(f"{path.relative_to(ROOT)}:{number}: hardcoded credential assignment outside tests")
                break

    if findings:
        sys.stderr.write("credential-shaped strings committed:" + chr(10))
        for finding in findings:
            sys.stderr.write("  " + finding + chr(10))
        sys.stderr.write("the matched value is not printed; remove it and rotate the credential" + chr(10))
        return 1
    sys.stderr.write("secret scan: no credential-shaped strings found" + chr(10))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
