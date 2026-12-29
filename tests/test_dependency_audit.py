"""The dependency audit keeps failing on anything its exception list does not name.

The defect: ``pip-audit -r requirements.txt`` went red on an advisory with no
fixed version, so every pull request turned red including ones that never touch
a dependency — and the tempting fixes (``|| true``, ``--ignore-vuln`` for an id
regardless of package or version, ``continue-on-error``) are ways of deleting the
check. These tests pin the replacement's contract: an advisory is excused only
for the exact package version in ``.github/audit-exceptions.json``, only before
its review date, and only by id or a published alias. Everything else fails.
"""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from scripts import dependency_audit as dep_audit  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
FOUR = ("PYSEC-2026-4403", "PYSEC-2026-4404", "PYSEC-2026-4405", "PYSEC-2026-4406")
PILLOW = "GHSA-rr9w-vmjp-9cg9"
DAY = date(2026, 12, 20)


def vuln(advisory_id: str, *aliases: str) -> dict:
    return {"id": advisory_id, "fix_versions": [], "aliases": list(aliases)}


def payload(*vulns: dict, package: str = "orjson", version: str = "3.13.0") -> dict:
    dependencies = [{"name": package, "version": version, "vulns": list(vulns)}] if vulns else []
    return {"dependencies": dependencies, "fixes": []}


def entry(advisory_id: str = "PYSEC-2026-4403", **overrides) -> dict:
    fields = {
        "id": advisory_id,
        "package": "orjson",
        "version": "3.13.0",
        "written": "2026-12-12",
        "review_by": "2027-03-12",
        "reason": "test fixture",
    }
    fields.update(overrides)
    return fields


def exception_file(tmp_path: Path, *entries: dict) -> Path:
    path = tmp_path / "audit-exceptions.json"
    path.write_text(json.dumps({"exceptions": list(entries)}), encoding="utf-8")
    return path


def run(tmp_path: Path, data: dict, exceptions: Path | None = None, *, today: date = DAY) -> int:
    return dep_audit.audit(
        Path("requirements.txt"),
        exceptions if exceptions is not None else exception_file(tmp_path),
        today=today,
        runner=lambda _requirements: data,
    )


def test_a_new_unlisted_advisory_fails_the_job(tmp_path, capsys):
    """The whole point: the database gains a fifth advisory and CI goes red."""
    code = run(tmp_path, payload(vuln("PYSEC-2026-9999")), exception_file(tmp_path, entry()))

    assert code == dep_audit.EXIT_UNLISTED
    printed = capsys.readouterr()
    assert "PYSEC-2026-9999" in printed.out
    assert "FAILED" in printed.err


def test_the_four_listed_advisories_are_excused(tmp_path):
    data = payload(*(vuln(advisory) for advisory in FOUR))

    assert run(tmp_path, data, exception_file(tmp_path, *(entry(a) for a in FOUR))) == dep_audit.EXIT_OK


def test_a_listed_id_on_another_package_still_fails(tmp_path):
    data = payload(vuln("PYSEC-2026-4403"), package="msgspec", version="0.23.0")

    assert run(tmp_path, data, exception_file(tmp_path, entry())) == dep_audit.EXIT_UNLISTED


def test_a_different_version_of_the_same_package_still_fails(tmp_path):
    """An exception is for the tree that was reviewed, not for the package forever."""
    data = payload(vuln("PYSEC-2026-4403"), version="3.13.1")

    assert run(tmp_path, data, exception_file(tmp_path, entry())) == dep_audit.EXIT_UNLISTED


def test_an_expired_exception_stops_applying(tmp_path, capsys):
    code = run(tmp_path, payload(vuln("PYSEC-2026-4403")), exception_file(tmp_path, entry()), today=date(2027, 3, 13))

    assert code == dep_audit.EXIT_UNLISTED
    printed = capsys.readouterr()
    assert "EXPIRED" in printed.out
    assert "2027-03-12" in printed.out


def test_an_advisory_reported_under_an_alias_is_still_excused(tmp_path):
    """pip-audit may surface the GHSA id; it is the same published flaw."""
    data = payload(vuln("GHSA-8w9h-qcf8-jg86", "CVE-2026-111182", "PYSEC-2026-4403"))

    assert run(tmp_path, data, exception_file(tmp_path, entry())) == dep_audit.EXIT_OK


def test_a_missing_exception_file_excuses_nothing(tmp_path):
    code = dep_audit.audit(
        Path("requirements.txt"),
        tmp_path / "absent.json",
        today=DAY,
        runner=lambda _requirements: payload(vuln("PYSEC-2026-4403")),
    )

    assert code == dep_audit.EXIT_UNLISTED


def test_a_malformed_exception_file_fails_the_job_instead_of_excusing_it(tmp_path, capsys):
    broken = tmp_path / "audit-exceptions.json"
    broken.write_text('{"exceptions": [', encoding="utf-8")

    assert run(tmp_path, payload(), broken) == dep_audit.EXIT_CANNOT_AUDIT
    assert "cannot be read as JSON" in capsys.readouterr().err


def test_an_entry_missing_its_review_date_fails_the_job(tmp_path, capsys):
    incomplete = entry()
    del incomplete["review_by"]

    assert run(tmp_path, payload(), exception_file(tmp_path, incomplete)) == dep_audit.EXIT_CANNOT_AUDIT
    assert "review_by" in capsys.readouterr().err


def test_an_audit_that_cannot_run_fails_the_job(tmp_path):
    def broken(_requirements):
        raise dep_audit.AuditToolError("pip-audit produced no JSON")

    code = dep_audit.audit(Path("requirements.txt"), exception_file(tmp_path), today=DAY, runner=broken)

    assert code == dep_audit.EXIT_CANNOT_AUDIT


def test_a_clean_tree_passes(tmp_path):
    assert run(tmp_path, payload(), exception_file(tmp_path)) == dep_audit.EXIT_OK


def test_the_command_line_returns_the_unlisted_exit_code(tmp_path, monkeypatch):
    """The behaviour CI actually reads is the process exit code."""
    monkeypatch.setattr(dep_audit, "run_pip_audit", lambda _requirements: payload(vuln("PYSEC-2026-9999")))
    exceptions = exception_file(tmp_path, entry())

    assert dep_audit.main(["--requirements", "requirements.txt", "--exceptions", str(exceptions)]) == dep_audit.EXIT_UNLISTED


def test_the_shipped_exception_file_names_exactly_the_orjson_and_pillow_advisories():
    """The file in the tree is the review: four orjson ids on 3.13.0, one Pillow id on 13.0.0, dated."""
    path = ROOT / ".github" / "audit-exceptions.json"
    entries = dep_audit.load_exceptions(path)

    assert [e.id for e in entries] == [*FOUR, PILLOW]
    assert {(e.package, e.version) for e in entries} == {("orjson", "3.13.0"), ("pillow", "13.0.0")}
    for excused in entries:
        assert excused.review_by > excused.written
        assert excused.reason and len(excused.reason) > 40


def test_the_security_job_runs_the_audit_and_cannot_be_softened():
    """A later edit that disables the check has to fail this test first."""
    workflow = (ROOT / ".github" / "workflows" / "security.yml").read_text(encoding="utf-8")

    assert "python scripts/dependency_audit.py" in workflow
    assert "continue-on-error" not in workflow
    assert "|| true" not in workflow
    assert "--ignore-vuln" not in workflow
